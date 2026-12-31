from __future__ import annotations

from dataclasses import dataclass, field, replace
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from concurrent.futures import Future
from collections import Counter, deque
from itertools import groupby
import math
import os
import random
import re
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4
from xml.etree import ElementTree

from controller.device_action_result import DeviceActionResult
from controller.device_runtime_context import DeviceRuntimeContext, utc_now
from controller.feed_action_contract import (
    FINGERPRINT_CATEGORIES,
    IDENTITY_CATEGORIES,
    action_binding,
    action_business_authorized,
    confirmation_method_for,
    dwell_source_for,
    effective_page_family,
    feed_action_allowed,
    raw_page_category,
)
from controller.heartbeat import WorkerHeartbeat
from controller.parameter_sampler import DeviceParameterProfile, ParameterSampler
from controller.page_observation_adapter import (
    PageObservationAdapter,
    _large_clickable_overlay_present,
    _risk_structure_present,
)
from controller.observation_rate_controller import ObservationRateConfig, ObservationRateController
from controller.page_observation_result import PageObservationResult, latency_stats
from controller.task_recovery_policy import TaskRecoveryPolicy
from controller.adb_resource_manager import AdbPriority, ResourceQueueFull
from field_extractor import confirm_genuine_caption_absence, normalize_count
from page_policy import is_feed_only_scrollable_page
from task_guard_policy import TaskContext, evaluate_task_page
from ui_fingerprint import parse_bounds

WallClock = Callable[[], str]
MonotonicClock = Callable[[], float]
PidProvider = Callable[[], int]
HeartbeatSink = Callable[[WorkerHeartbeat], bool | None]
InstanceValidator = Callable[[str, str], bool]

_COMMENT_POST_INPUT_SETTLE_WINDOW_SECONDS = 8.0
_COMMENT_POST_SEND_CONFIRM_MAX_BURST_REQUESTS = 3
_COMMENT_POST_SEND_CONFIRM_WINDOW_SECONDS = 3.0
_RECOVERY_PURPOSE_UNEXPECTED_PAGE = "unexpected_page"
_RECOVERY_PURPOSE_OWNED_COMMENT_EXIT = "owned_comment_exit"
_HARD_DEVICE_OBSERVATION_ERROR_CODES = frozenset({
    "device_offline",
    "device_disconnected",
    "adb_device_offline",
    "device_unauthorized",
})


@dataclass(frozen=True)
class _ActionCompletionNotice:
    future: Future
    operation_id: str
    worker_instance_id: str
    task_generation: int
    completed_monotonic: float


class _PlanExecutionPrevented(RuntimeError):
    def __init__(self, reason: str, *, soft: bool = False, reusable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.soft = soft
        self.reusable = reusable


@dataclass
class _ValidatedSwipeLease:
    issuer: object
    fingerprint: tuple[Any, ...]
    binding: dict[str, Any]
    created_monotonic: float
    hard_max_age_ms: int
    soft_queue_wait_ms: int
    safety_margin_ms: int
    max_reuse_count: int
    reuse_count: int = 0
    consumed: bool = False
    invalidated: bool = False
    invalidation_reason: str = ""


def _swipe_plan_fingerprint(plan: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(plan.get(name) for name in (
        "start_x", "start_y", "end_x", "end_y", "duration_ms",
        "gesture_style", "screen_width", "screen_height", "source",
        "validation_status", "serial", "worker_instance_id", "operation_id",
        "task_generation", "connection_generation", "session_generation",
        "observation_generation", "page_revision", "page_family",
        "interaction_scope",
        "screen_width", "screen_height", "action_binding_method",
        "action_binding_value", "video_identity",
        "plan_created_monotonic", "action_type", "cache_invalidation_reason",
    ))


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def is_successful_full_confirmation(observation: PageObservationResult, confidence_threshold: float) -> bool:
    page = str(observation.page_type or "")
    raw = str(observation.raw_page_type or "")
    confidence = observation.classification_confidence
    if confidence is None:
        confidence = observation.confidence
    confidence_ok = isinstance(confidence, (int, float)) and not isinstance(confidence, bool) and float(confidence) >= confidence_threshold
    binding_method, binding_value = _observation_action_binding(observation)
    capability_ok = bool(
        binding_method == "content_structure_fingerprint"
        and binding_value
        and observation.page_family in {"feed_interstitial", "feed_video"}
        and observation.page_confidence >= max(.80, confidence_threshold)
        and observation.vertical_feed_container_present
        and observation.bottom_feed_navigation_present
        and observation.safe_swipe_supported
    )
    foreground_ok = (observation.foreground_known and observation.foreground_ok) or page in {"desktop", "other_app"}
    return bool(
        observation.source == "full_observe"
        and observation.result_category == "success"
        and observation.fresh
        and not observation.error_code
        and not observation.error_message
        and not observation.timed_out
        and not observation.cancelled
        and not observation.transient
        and foreground_ok
        and page not in {"", "unknown", "ambiguous", "loading", "not_checked"}
        and not raw.startswith("ambiguous_")
        and (observation.classification_decisive or confidence_ok or capability_ok)
    )


def _observation_action_binding(observation: PageObservationResult) -> tuple[str, str]:
    return action_binding(
        page_family=str(observation.page_family or ""),
        video_identity=str(observation.video_identity_signature or ""),
        content_structure_fingerprint=str(
            observation.content_structure_fingerprint or ""
        ),
        action_binding_method=str(observation.action_binding_method or ""),
        action_binding_value=str(observation.action_binding_value or ""),
    )


def _task_recoverable_comment_observation(
    observation: PageObservationResult,
    task_intent: str,
) -> PageObservationResult:
    raw_page_type = str(observation.raw_page_type or "")
    if not (
        observation.page_family == "risk_blocked"
        and raw_page_type in {"comment_panel", "comment_panel_degraded"}
        and observation.classification_decisive
        and observation.source == "full_observe"
        and observation.result_category == "success"
        and observation.fresh
        and observation.foreground_known
        and observation.foreground_ok
        and not observation.transient
        and not observation.cancelled
        and not observation.timed_out
        and not observation.error_code
        and not observation.blocking_overlay_present
        and observation.diagnostic_raw_xml
        and not _risk_structure_present(
            observation.diagnostic_raw_xml,
            plain_edittext_is_risk=False,
            active_edittext_is_risk=False,
        )
    ):
        return observation
    task_decision = evaluate_task_page(
        raw_page_type,
        TaskContext(task_type=task_intent),
    )
    if not (
        task_decision.recoverable
        and task_decision.action == "back_current_serial"
    ):
        return observation
    return replace(
        observation,
        page_type="comment",
        page_family="recoverable_child",
        ready=True,
        editable_field_present=False,
        risk_control_present=False,
        safe_swipe_supported=False,
        allow_dwell=False,
        allow_scroll=False,
        interaction_scope="none",
        interaction_block_reason="task_recoverable_comment_panel",
        safe_back_supported=True,
        recovery_action="back_once",
        reason=task_decision.reason,
    )


def _comment_composer_is_only_blocking_overlay(
    raw_xml: str, *, active_composer: Mapping[str, Any] | None = None,
) -> bool:
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return False
    bounded = [
        (node, parse_bounds(node.attrib.get("bounds")))
        for node in root.iter()
    ]
    bounded = [(node, rect) for node, rect in bounded if rect is not None]
    if not bounded:
        return False
    screen_width = max(rect[2] for _node, rect in bounded)
    screen_height = max(rect[3] for _node, rect in bounded)
    if screen_width <= 0 or screen_height <= 0:
        return False
    parent_by_id = {
        id(child): parent
        for parent in root.iter()
        for child in list(parent)
    }
    if active_composer is not None:
        # Only the transaction's already identified editor is expected UI.
        # Keep its ancestors, tools and siblings for the residual risk scan.
        matches = [node for node, rect in bounded if (
            str(node.attrib.get("class") or "").endswith("EditText")
            and node.attrib.get("resource-id") == active_composer.get("resource_id")
            and rect == active_composer.get("bounds")
            and _comment_branch_signature(node, parent_by_id)
            == tuple(active_composer.get("branch_signature") or ())
        )]
        if len(matches) != 1 or list(matches[0]):
            return False
        parent = parent_by_id.get(id(matches[0]))
        if parent is None:
            return False
        parent.remove(matches[0])
        bounded = [(node, rect) for node, rect in bounded if node is not matches[0]]
    bottom_edittexts = [
        node
        for node, rect in bounded
        if str(node.attrib.get("class") or "").endswith("EditText")
        and node.attrib.get("password", "false") == "false"
        and rect[1] >= screen_height * .75
        and rect[3] <= screen_height
    ]
    if len(bottom_edittexts) != 1 and not (active_composer is not None and not bottom_edittexts):
        return False
    composer_candidates = []
    ancestor = parent_by_id.get(id(bottom_edittexts[0])) if bottom_edittexts else None
    while ancestor is not None:
        rect = parse_bounds(ancestor.attrib.get("bounds"))
        class_name = str(ancestor.attrib.get("class") or "").lower()
        if rect is not None and (
            "layout" in class_name or class_name.endswith("viewgroup")
        ):
            left, top, right, bottom = rect
            clickable = []
            comment_tools = []
            for descendant in list(ancestor.iter())[1:]:
                child_rect = parse_bounds(descendant.attrib.get("bounds"))
                if (
                    descendant.attrib.get("clickable") != "true"
                    or child_rect is None
                    or not (
                        left <= child_rect[0] < child_rect[2] <= right
                        and top <= child_rect[1] < child_rect[3] <= bottom
                    )
                ):
                    continue
                clickable.append(descendant)
                semantics = " ".join((
                    str(descendant.attrib.get("resource-id") or ""),
                    str(descendant.attrib.get("text") or ""),
                    str(descendant.attrib.get("content-desc") or ""),
                )).lower()
                padded = f" {semantics} "
                if any(marker in padded for marker in (
                    "插入图片", "表情", " mention ", " at ", ":id/bgl",
                )):
                    comment_tools.append(descendant)
            if (
                left <= screen_width * .10
                and right >= screen_width * .90
                and top >= screen_height * .72
                and bottom <= screen_height
                and bottom - top <= screen_height * .25
                and len(clickable) >= 3
                and len(comment_tools) >= 2
            ):
                composer_candidates.append((ancestor, rect))
        ancestor = parent_by_id.get(id(ancestor))
    if not composer_candidates and active_composer is None:
        return False
    if composer_candidates:
        composer = composer_candidates[0][0]
        parent = parent_by_id.get(id(composer))
        if parent is None:
            return False
        parent.remove(composer)
    residual_xml = ElementTree.tostring(root, encoding="unicode")
    return bool(
        not _risk_structure_present(residual_xml)
        and not _large_clickable_overlay_present(
            residual_xml,
            screen_width,
            screen_height,
            feed_skeleton_present=True,
        )
    )


def _comment_total_count_from_xml(raw_xml: str) -> int | None:
    """Read only evidenced panel headers; visible rows are never a total."""
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return None
    parents = {child: parent for parent in root.iter() for child in parent}
    counts = []
    for node in root.iter():
        attrs = node.attrib
        if not (
            attrs.get("resource-id") in {
                "com.ss.android.ugc.aweme:id/exf",
                "com.ss.android.ugc.aweme:id/evr",
                "com.ss.android.ugc.aweme:id/ew6",
            }
            and attrs.get("class") == "android.widget.TextView"
            and attrs.get("package") == "com.ss.android.ugc.aweme"
            and (bounds := parse_bounds(attrs.get("bounds"))) is not None
            and 0 <= bounds[0] < bounds[2]
            and 0 <= bounds[1] < bounds[3]
        ):
            continue
        match = re.fullmatch(r"评论 ([0-9]+|[0-9]+\.[0-9]万)", attrs.get("text", ""))
        if not match:
            continue
        ancestor = node
        while ancestor is not None:
            if (
                ancestor.get("enabled", "true") != "true"
                or ancestor.get("visible-to-user", "true") != "true"
                or ancestor.get("class", "").endswith(("RecyclerView", "EditText"))
            ):
                break
            ancestor = parents.get(ancestor)
        if ancestor is not None:
            continue
        try:
            counts.append(normalize_count(match[1])["normalized"])
        except (ValueError, OverflowError):
            return None
    return counts[0] if len(counts) == 1 else None


def _comment_row_structure(
    row: ElementTree.Element,
    container_bounds: tuple[int, int, int, int],
) -> tuple[ElementTree.Element, ElementTree.Element] | None:
    def contained(inner, outer) -> bool:
        return bool(
            inner is not None
            and outer[0] <= inner[0] < inner[2] <= outer[2]
            and outer[1] <= inner[1] < inner[3] <= outer[3]
        )

    row_bounds = parse_bounds(row.attrib.get("bounds"))
    if not contained(row_bounds, container_bounds):
        return None
    valid_nodes = [
        node for node in row.iter()
        if node.attrib.get("enabled", "true") == "true"
        and node.attrib.get("visible-to-user", "true") == "true"
        and contained(parse_bounds(node.attrib.get("bounds")), row_bounds)
    ]
    texts = [
        node for node in valid_nodes
        if str(node.attrib.get("resource-id") or "").endswith(":id/content")
        and str(node.attrib.get("text") or "").strip()
    ]
    positives = [
        node for node in valid_nodes
        if str(node.attrib.get("content-desc") or "").strip().startswith("赞")
    ]
    return (texts[0], positives[0]) if len(texts) == len(positives) == 1 else None


def _comment_like_candidates_from_xml(
    raw_xml: str,
    *,
    keyword_enabled: bool,
    keywords: tuple[str, ...] | list[str],
    excludes: tuple[str, ...] | list[str],
) -> list[dict[str, Any]]:
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return []
    containers = [
        node for node in root.iter()
        if str(node.attrib.get("class") or "").endswith("RecyclerView")
        and node.attrib.get("enabled", "true") == "true"
        and node.attrib.get("visible-to-user", "true") == "true"
        and (bounds := parse_bounds(node.attrib.get("bounds"))) is not None
        and any(_comment_row_structure(row, bounds) is not None for row in list(node))
    ]
    if len(containers) != 1:
        return []
    keyword_pool = tuple(str(item).strip() for item in keywords if str(item).strip())
    candidates: list[dict[str, Any]] = []
    container_bounds = parse_bounds(containers[0].attrib.get("bounds"))
    for row in list(containers[0]):
        structure = _comment_row_structure(row, container_bounds)
        if structure is None:
            continue
        text_node, positive = structure
        row_bounds = parse_bounds(row.attrib.get("bounds"))
        positive_desc = str(positive.attrib.get("content-desc") or "").strip()
        if (
            positive.attrib.get("selected") == "true"
            or positive.attrib.get("checked") == "true"
            or ("已选中" in positive_desc and "未选中" not in positive_desc)
        ):
            continue
        text = str(text_node.attrib.get("text") or "").strip()
        folded = text.casefold()
        matched_keyword = next(
            (item for item in keyword_pool if item.casefold() in folded),
            "",
        )
        if keyword_enabled:
            if not matched_keyword:
                continue
        elif not text:
            continue
        like_bounds = parse_bounds(positive.attrib.get("bounds"))
        candidates.append({
            "text": text,
            "row_bounds": row_bounds,
            "like_bounds": like_bounds,
            "matched_keyword": matched_keyword,
        })
    return candidates


def _comment_xml_geometry(raw_xml: str) -> tuple[ElementTree.Element, tuple[int, int]] | None:
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return None
    bounds = [
        rect for node in root.iter()
        if (rect := parse_bounds(node.attrib.get("bounds"))) is not None
    ]
    if not bounds:
        return None
    return root, (max(rect[2] for rect in bounds), max(rect[3] for rect in bounds))


def _comment_branch_signature(
    node: ElementTree.Element,
    parent_by_id: Mapping[int, ElementTree.Element],
) -> tuple[tuple[str, str], ...]:
    signature = []
    current = parent_by_id.get(id(node))
    while current is not None:
        resource_id = str(current.attrib.get("resource-id") or "")
        if resource_id:
            signature.append((
                str(current.attrib.get("class") or ""),
                resource_id,
            ))
        current = parent_by_id.get(id(current))
    return tuple(signature)


def _comment_branch_signature_suffix(
    signature: Sequence[Sequence[str]],
) -> str:
    return ">".join(
        str(item[1]).rsplit("/", 1)[-1]
        for item in tuple(signature)[:3]
        if len(item) == 2 and str(item[1])
    )


def _comment_composer_from_xml(raw_xml: str) -> dict[str, Any] | None:
    parsed = _comment_xml_geometry(raw_xml)
    if parsed is None:
        return None
    root, screen_size = parsed
    width, height = screen_size
    parent_by_id = {
        id(child): parent for parent in root.iter() for child in list(parent)
    }
    candidates = []
    for node in root.iter():
        rect = parse_bounds(node.attrib.get("bounds"))
        resource_id = str(node.attrib.get("resource-id") or "")
        focused_composer = bool(
            node.attrib.get("focused") == "true"
            and node.attrib.get("focusable", "true") == "true"
        )
        if not (
            rect is not None
            and str(node.attrib.get("class") or "").endswith("EditText")
            and resource_id
            and node.attrib.get("password", "false") == "false"
            and node.attrib.get("enabled", "true") == "true"
            and node.attrib.get("visible-to-user", "true") == "true"
            and 0 <= rect[0] < rect[2] <= width
            and 0 <= rect[1] < rect[3] <= height
            and (height * .72 <= rect[1] or focused_composer)
        ):
            continue
        candidates.append({
            "bounds": rect,
            "resource_id": resource_id,
            "text": str(node.attrib.get("text") or ""),
            "screen_size": screen_size,
            "focused": focused_composer,
            "branch_signature": _comment_branch_signature(node, parent_by_id),
        })
    return candidates[0] if len(candidates) == 1 else None


def _comment_active_composer_from_xml(
    raw_xml: str,
    expected_resource_id: str,
    initial_branch_signature: Sequence[Sequence[str]],
    *,
    active_branch_signature: Sequence[Sequence[str]] = (),
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    initial_signature = tuple(
        (str(item[0]), str(item[1]))
        for item in initial_branch_signature
        if len(item) == 2 and str(item[1])
    )
    active_signature = tuple(
        (str(item[0]), str(item[1]))
        for item in active_branch_signature
        if len(item) == 2 and str(item[1])
    )
    diagnostic: dict[str, Any] = {
        "composer_lookup_mode": "active_composer",
        "composer_phase": "active",
        "expected_resource_id_suffix": str(expected_resource_id).rsplit("/", 1)[-1][-40:],
        "candidate_count": 0,
        "focused_candidate_count": 0,
        "selected_focused": False,
        "composer_bounds": [],
        "composer_rejection_reason": "",
        "initial_branch_signature_suffix": _comment_branch_signature_suffix(
            initial_signature
        ),
        "active_branch_signature_suffix": _comment_branch_signature_suffix(
            active_signature
        ),
    }
    parsed = _comment_xml_geometry(raw_xml)
    if parsed is None:
        diagnostic["composer_rejection_reason"] = "invalid_xml"
        return None, diagnostic
    if not expected_resource_id or not initial_signature:
        diagnostic["composer_rejection_reason"] = "missing_initial_identity"
        return None, diagnostic
    root, screen_size = parsed
    width, height = screen_size
    parent_by_id = {
        id(child): parent for parent in root.iter() for child in list(parent)
    }
    candidates = []
    for node in root.iter():
        rect = parse_bounds(node.attrib.get("bounds"))
        if not (
            rect is not None
            and str(node.attrib.get("class") or "").endswith("EditText")
            and str(node.attrib.get("resource-id") or "") == expected_resource_id
            and node.attrib.get("password", "false") == "false"
            and node.attrib.get("enabled", "true") == "true"
            and node.attrib.get("visible-to-user", "true") == "true"
            and 0 <= rect[0] < rect[2] <= width
            and 0 <= rect[1] < rect[3] <= height
        ):
            continue
        candidates.append({
            "bounds": rect,
            "resource_id": expected_resource_id,
            "text": str(node.attrib.get("text") or ""),
            "screen_size": screen_size,
            "focused": bool(
                node.attrib.get("focused") == "true"
                and node.attrib.get("focusable", "true") == "true"
            ),
            "branch_signature": _comment_branch_signature(node, parent_by_id),
        })
    focused = [item for item in candidates if item["focused"]]
    diagnostic["candidate_count"] = len(candidates)
    diagnostic["focused_candidate_count"] = len(focused)
    selected = None
    if active_signature:
        matches = [
            item for item in candidates
            if item["branch_signature"] == active_signature
        ]
        if len(matches) == 1:
            selected = matches[0]
        else:
            diagnostic["composer_rejection_reason"] = (
                "active_branch_not_found" if not matches
                else "active_branch_ambiguous"
            )
    elif len(candidates) >= 2:
        if len(focused) == 1:
            selected = focused[0]
        else:
            diagnostic["composer_rejection_reason"] = "active_focused_not_unique"
    elif len(candidates) == 1:
        candidate = candidates[0]
        if candidate["focused"] or candidate["branch_signature"] != initial_signature:
            selected = candidate
        else:
            diagnostic["composer_phase"] = "collapsed"
            diagnostic["composer_rejection_reason"] = "initial_collapsed_only"
    else:
        diagnostic["composer_rejection_reason"] = "resource_id_not_found"
    if selected is None:
        return None, diagnostic
    diagnostic.update({
        "selected_focused": bool(selected["focused"]),
        "composer_bounds": list(selected["bounds"]),
        "active_branch_signature_suffix": _comment_branch_signature_suffix(
            selected["branch_signature"]
        ),
    })
    return selected, diagnostic


def _comment_send_button_from_xml(
    raw_xml: str,
    composer: Mapping[str, Any],
    *,
    branch_signature: Sequence[Sequence[str]] | None = None,
) -> dict[str, Any] | None:
    parsed = _comment_xml_geometry(raw_xml)
    if parsed is None:
        return None
    root, screen_size = parsed
    composer_bounds = composer.get("bounds")
    if not isinstance(composer_bounds, tuple) or len(composer_bounds) != 4:
        return None
    width, height = screen_size
    composer_height = composer_bounds[3] - composer_bounds[1]
    parent_by_id = {
        id(child): parent for parent in root.iter() for child in list(parent)
    }
    def send_candidates(
        semantic_root: ElementTree.Element,
        scope_ids: set[int] | None,
    ) -> list[dict[str, Any]]:
        candidates = []
        for semantic_node in semantic_root.iter():
            semantic_rect = parse_bounds(semantic_node.attrib.get("bounds"))
            semantics = {
                str(semantic_node.attrib.get("text") or "").strip(),
                str(semantic_node.attrib.get("content-desc") or "").strip(),
            }
            matched_semantics = semantics.intersection({"发送", "发布"})
            if (
                semantic_rect is None
                or not matched_semantics
                or semantic_node.attrib.get("enabled", "true") != "true"
                or semantic_node.attrib.get("visible-to-user", "true") != "true"
            ):
                continue
            clickable = semantic_node
            if scope_ids is None:
                for _depth in range(3):
                    if clickable.attrib.get("clickable") == "true":
                        break
                    clickable = parent_by_id.get(id(clickable))
                    if clickable is None:
                        break
            else:
                while clickable.attrib.get("clickable") != "true":
                    clickable = parent_by_id.get(id(clickable))
                    if clickable is None or id(clickable) not in scope_ids:
                        break
            if clickable is None or clickable.attrib.get("clickable") != "true":
                continue
            rect = parse_bounds(clickable.attrib.get("bounds"))
            if rect is None:
                continue
            descendant_semantics = {
                str(descendant.attrib.get(key) or "").strip()
                for descendant in clickable.iter()
                for key in ("text", "content-desc")
            }
            conflicting_semantics = any(
                value.startswith("@")
                or any(
                    token in value
                    for token in ("返回", "关闭", "图片", "相册", "表情", "语音评论", "麦克风")
                )
                for value in descendant_semantics
                if value
            )
            if not (
                rect[0] <= semantic_rect[0] < semantic_rect[2] <= rect[2]
                and rect[1] <= semantic_rect[1] < semantic_rect[3] <= rect[3]
                and rect[1] >= composer_bounds[1] - composer_height
                and rect[3]
                <= composer_bounds[3] + max(composer_height * 3, int(height * .12))
                and 0 <= rect[0] < rect[2] <= width
                and 0 <= rect[1] < rect[3] <= height
                and rect[0] >= width * .5
                and rect[2] - rect[0] <= width * .4
                and rect[3] - rect[1] <= max(composer_height * 2, height * .15)
                and clickable.attrib.get("enabled", "true") == "true"
                and clickable.attrib.get("visible-to-user", "true") == "true"
                and not conflicting_semantics
            ):
                continue
            candidates.append({
                "bounds": rect,
                "screen_size": screen_size,
                "semantics": next(iter(matched_semantics)),
                "resource_id": str(clickable.attrib.get("resource-id") or ""),
                "class_name": str(clickable.attrib.get("class") or ""),
            })
        return candidates

    if branch_signature is None:
        candidates = send_candidates(root, None)
        return candidates[0] if len(candidates) == 1 else None
    expected_signature = tuple(
        (str(item[0]), str(item[1]))
        for item in branch_signature
        if len(item) == 2 and str(item[1])
    )
    composer_resource_id = str(composer.get("resource_id") or "")
    composer_nodes = [
        node for node in root.iter()
        if str(node.attrib.get("resource-id") or "") == composer_resource_id
        and tuple(parse_bounds(node.attrib.get("bounds")) or ()) == composer_bounds
        and _comment_branch_signature(node, parent_by_id) == expected_signature
    ]
    if len(composer_nodes) != 1:
        return None
    current = parent_by_id.get(id(composer_nodes[0]))
    while current is not None:
        matching_composers = [
            node for node in current.iter()
            if str(node.attrib.get("resource-id") or "") == composer_resource_id
            and str(node.attrib.get("class") or "").endswith("EditText")
            and node.attrib.get("enabled", "true") == "true"
            and node.attrib.get("visible-to-user", "true") == "true"
        ]
        if len(matching_composers) != 1:
            return None
        candidates = send_candidates(
            current,
            {id(node) for node in current.iter()},
        )
        if len(candidates) > 1:
            return None
        if candidates:
            return candidates[0]
        current = parent_by_id.get(id(current))
    return None


def _comment_row_exact_text_count(raw_xml: str, content: str) -> int | None:
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return None
    containers = []
    for node in root.iter():
        container_bounds = parse_bounds(node.attrib.get("bounds"))
        if not (
            str(node.attrib.get("class") or "").endswith("RecyclerView")
            and node.attrib.get("enabled", "true") == "true"
            and node.attrib.get("visible-to-user", "true") == "true"
            and container_bounds is not None
        ):
            continue
        for row in list(node):
            if _comment_row_structure(row, container_bounds) is not None:
                containers.append((node, container_bounds))
                break
    if len(containers) != 1:
        return None
    container, container_bounds = containers[0]

    matches = 0
    for row in list(container):
        structure = _comment_row_structure(row, container_bounds)
        if structure is not None and str(structure[0].attrib.get("text") or "") == content:
            matches += 1
    return matches


def _comment_post_confirmed_from_xml(
    raw_xml: str,
    content: str,
    *,
    prior_row_count: int | None = 0,
) -> bool:
    if not content:
        return False
    current_row_count = _comment_row_exact_text_count(raw_xml, content)
    return bool(
        prior_row_count is not None
        and current_row_count is not None
        and current_row_count > prior_row_count
    )


def _comment_like_selected_from_xml(
    raw_xml: str,
    target: Mapping[str, Any],
) -> bool | None:
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return None
    expected_row = tuple(target.get("row_bounds") or ())
    expected_like = tuple(target.get("like_bounds") or ())
    expected_text = str(target.get("text") or "")
    containers = [
        node for node in root.iter()
        if str(node.attrib.get("class") or "").endswith("RecyclerView")
        and node.attrib.get("enabled", "true") == "true"
        and node.attrib.get("visible-to-user", "true") == "true"
        and (bounds := parse_bounds(node.attrib.get("bounds"))) is not None
        and any(_comment_row_structure(row, bounds) is not None for row in list(node))
    ]
    if len(containers) != 1:
        return None
    matches = []
    container_bounds = parse_bounds(containers[0].attrib.get("bounds"))
    for row in list(containers[0]):
        if tuple(parse_bounds(row.attrib.get("bounds")) or ()) != expected_row:
            continue
        structure = _comment_row_structure(row, container_bounds)
        if (
            structure is not None
            and str(structure[0].attrib.get("text") or "").strip() == expected_text
            and tuple(parse_bounds(structure[1].attrib.get("bounds")) or ()) == expected_like
        ):
            matches.append(structure[1])
    if len(matches) != 1:
        return None
    positive = matches[0]
    description = str(positive.attrib.get("content-desc") or "").strip()
    if (
        positive.attrib.get("selected") == "true"
        or positive.attrib.get("checked") == "true"
        or ("已选中" in description and "未选中" not in description)
    ):
        return True
    if (
        positive.attrib.get("selected", "false") == "false"
        and positive.attrib.get("checked", "false") == "false"
        and ("未选中" in description or description.startswith("赞"))
    ):
        return False
    return None


def _type_comment_characters(
    controller: Any,
    serial: str,
    text: str,
    *,
    should_continue: Callable[[], bool],
    cancel_event: threading.Event,
    random_source: random.Random,
    interval_seconds: tuple[float, float] = (.02, .05),
    manage_text_input_session: bool = True,
) -> tuple[bool, str]:
    supports_text = getattr(controller, "supports_text", None)
    input_text = getattr(controller, "input_text", None)
    if (
        not text
        or not callable(supports_text)
        or not callable(input_text)
        or not supports_text(text)
    ):
        return False, "input_capability_unavailable"
    begin_text_input = getattr(controller, "begin_text_input", None)
    finish_text_input = getattr(controller, "finish_text_input", None)
    unicode_input = any(not character.isascii() for character in text)
    if unicode_input and manage_text_input_session and (
        not callable(begin_text_input) or not callable(finish_text_input)
    ):
        return False, "input_capability_unavailable"
    prepared = False
    try:
        if unicode_input and manage_text_input_session:
            prepared = bool(begin_text_input(serial))
            if not prepared:
                return False, "input_capability_unavailable"
        low, high = (max(0.0, float(value)) for value in interval_seconds)
        if low > high:
            low, high = high, low
        for index, character in enumerate(text):
            if cancel_event.is_set() or not should_continue():
                return False, "typing_cancelled"
            result = input_text(serial, character)
            if not bool(getattr(result, "ok", False)):
                return False, "character_input_failed"
            if index + 1 < len(text):
                delay = random_source.uniform(low, high)
                if delay > 0 and cancel_event.wait(delay):
                    return False, "typing_cancelled"
        return True, "typed"
    finally:
        if prepared and callable(finish_text_input):
            finish_text_input(serial)


def _task_owned_comment_page_expected(
    observation: PageObservationResult,
    *,
    active_composer: Mapping[str, Any] | None = None,
) -> bool:
    raw_xml = str(observation.diagnostic_raw_xml or "")
    diagnostic_safe = bool(
        not raw_xml
        or not _risk_structure_present(
            raw_xml,
            plain_edittext_is_risk=False,
            active_edittext_is_risk=False,
        )
    )
    overlay_safe = bool(
        not observation.blocking_overlay_present
        or (
            raw_xml
            and _comment_composer_is_only_blocking_overlay(raw_xml, active_composer=active_composer)
        )
    )
    return bool(
        observation.raw_page_type in {"comment_panel", "comment_panel_degraded"}
        and diagnostic_safe
        and overlay_safe
        and (
            (
                observation.page_type == "comment"
                and observation.page_family == "recoverable_child"
                and observation.ready
            )
            or (
                observation.classification_decisive
                and observation.page_type == "risk_page"
                and observation.page_family == "risk_blocked"
                and not observation.ready
                and raw_xml
                and (
                    observation.editable_field_present
                    or observation.risk_control_present
                )
            )
        )
    )


def _transition_confirmation_binding(observation: PageObservationResult) -> tuple[str, str]:
    """Return binding evidence used only to confirm the previous swipe."""
    method, value = _observation_action_binding(observation)
    if method and value:
        return method, value
    category = raw_page_category(str(observation.raw_page_type or ""))
    if category in IDENTITY_CATEGORIES and observation.video_identity_signature:
        return "video_identity", str(observation.video_identity_signature)
    if (
        category in FINGERPRINT_CATEGORIES
        and observation.content_structure_fingerprint
        and observation.transition_fingerprint_supported
        and observation.vertical_feed_container_present
        and observation.bottom_feed_navigation_present
    ):
        return "content_structure_fingerprint", str(observation.content_structure_fingerprint)
    return "", ""


def is_transition_confirmation_observation(
    observation: PageObservationResult,
    confidence_threshold: float,
    *,
    current_generation: int | None = None,
) -> bool:
    """Check evidence that a Fresh Full reached a new feed destination.

    This deliberately does not require action safety or readiness.  Those are
    Destination Handoff's next-step authorization inputs, not transition proof.
    """
    confidence = observation.classification_confidence
    if confidence is None:
        confidence = observation.confidence
    confidence_ok = (
        isinstance(confidence, (int, float))
        and not isinstance(confidence, bool)
        and float(confidence) >= confidence_threshold
    )
    binding_method, binding_value = _transition_confirmation_binding(observation)
    category = raw_page_category(str(observation.raw_page_type or ""))
    identity_ok = bool(
        binding_method == "video_identity"
        and category in IDENTITY_CATEGORIES
        and observation.video_identity_signature
        and observation.video_signature
        and observation.video_signature_full
        and observation.video_signature_confidence >= confidence_threshold
        and confidence_ok
    )
    fingerprint_ok = bool(
        binding_method == "content_structure_fingerprint"
        and category in FINGERPRINT_CATEGORIES
        and binding_value == observation.content_structure_fingerprint
        and observation.transition_fingerprint_supported
        and observation.vertical_feed_container_present
        and observation.bottom_feed_navigation_present
        and confidence_ok
    )
    return bool(
        observation.source == "full_observe"
        and observation.result_category == "success"
        and observation.fresh
        and observation.foreground_known
        and observation.foreground_ok
        and not observation.error_code
        and not observation.error_message
        and not observation.timed_out
        and not observation.cancelled
        and not observation.transient
        and not observation.blocking_overlay_present
        and not observation.editable_field_present
        and not observation.risk_control_present
        and (current_generation is None or observation.observation_generation == current_generation)
        and (identity_ok or fingerprint_ok)
    )


def is_benign_feed_anomaly_observation(
    observation: PageObservationResult,
    *,
    current_generation: int,
    current_worker_instance_id: str,
    current_task_generation: int,
    current_connection_generation: int,
    allow_blocking_overlay: bool = False,
) -> bool:
    """Recognize a Fresh Full Feed anomaly without authorizing any action."""
    raw_xml = str(observation.diagnostic_raw_xml or "")
    return bool(
        observation.source == "full_observe"
        and observation.result_category == "success"
        and observation.fresh
        and not observation.transient
        and not observation.cancelled
        and not observation.timed_out
        and not observation.error_code
        and not observation.error_message
        and observation.foreground_known
        and observation.foreground_ok
        and observation.worker_instance_id == current_worker_instance_id
        and observation.observation_generation == current_generation
        and (
            not observation.task_generation
            or observation.task_generation == current_task_generation
        )
        and (
            not observation.connection_generation
            or observation.connection_generation == current_connection_generation
        )
        and raw_page_category(observation.raw_page_type)
        in (IDENTITY_CATEGORIES | {"commercial_feed"})
        and is_feed_only_scrollable_page(observation.page_type)
        and observation.vertical_feed_container_present
        and observation.bottom_feed_navigation_present
        and (allow_blocking_overlay or not observation.blocking_overlay_present)
        and not observation.editable_field_present
        and not observation.risk_control_present
        and raw_xml
        and not _risk_structure_present(
            raw_xml,
            plain_edittext_is_risk=True,
            active_edittext_is_risk=True,
        )
    )


def classify_post_swipe_transition(
    before: PageObservationResult | None,
    observation: PageObservationResult,
    confidence_threshold: float,
    *,
    current_generation: int,
    current_worker_instance_id: str,
    current_task_generation: int,
    current_connection_generation: int,
    allow_blocking_overlay: bool = False,
) -> str:
    """Classify post-swipe state using existing binding and Feed safety evidence."""
    if not is_benign_feed_anomaly_observation(
        observation,
        current_generation=current_generation,
        current_worker_instance_id=current_worker_instance_id,
        current_task_generation=current_task_generation,
        current_connection_generation=current_connection_generation,
        allow_blocking_overlay=allow_blocking_overlay,
    ):
        return "HARD_RISK"
    before_binding = _transition_confirmation_binding(before) if before else ("", "")
    after_binding = _transition_confirmation_binding(observation)
    strict_new_item_evidence = bool(
        before_binding[0]
        and after_binding[0]
        and before_binding != after_binding
        and observation.ready
        and observation.safe_swipe_supported
        and is_transition_confirmation_observation(
            observation,
            confidence_threshold,
            current_generation=current_generation,
        )
    )
    transition_pending = bool(
        not strict_new_item_evidence
        and (
            observation.page_transition_window
            or observation.is_page_change_full
            or observation.quick_signature_changed
            or not observation.ready
        )
    )
    if transition_pending:
        return "PARTIAL_TRANSITION"
    if (
        before_binding[0]
        and before_binding == after_binding
        and observation.ready
    ):
        return "STABLE_OLD_ITEM"
    if (
        before_binding[0]
        and after_binding[0]
        and before_binding != after_binding
        and is_transition_confirmation_observation(
            observation,
            confidence_threshold,
            current_generation=current_generation,
        )
    ):
        return "STABLE_NEW_ITEM"
    return "PARTIAL_TRANSITION"


def _trusted_video_signature(
    observation: PageObservationResult | None,
    confidence_threshold: float,
) -> tuple[str, ...]:
    return (
        (observation.video_signature, observation.video_signature_full)
        if observation and observation.video_signature and observation.video_signature_full
        and observation.video_signature_confidence >= confidence_threshold else ()
    )


def interstitial_transition_evidence(
    before: PageObservationResult,
    after: PageObservationResult,
) -> dict[str, object]:
    changed: list[str] = []
    if (
        before.content_structure_fingerprint
        and after.content_structure_fingerprint
        and before.content_structure_fingerprint != after.content_structure_fingerprint
    ):
        changed.append("content_structure_fingerprint")
    revision_freshness = bool(
        int(before.page_revision or 0) > 0
        and int(after.page_revision or 0) > 0
        and int(before.page_revision) != int(after.page_revision)
    )
    after_binding_method, after_binding_value = _transition_confirmation_binding(after)
    before_category = raw_page_category(str(before.raw_page_type or ""))
    after_category = raw_page_category(str(after.raw_page_type or ""))
    capable = bool(
        after_binding_method == "content_structure_fingerprint"
        and after_binding_value
        and after_binding_value == after.content_structure_fingerprint
        and before.content_structure_fingerprint
        and before_category in FINGERPRINT_CATEGORIES
        and after_category in FINGERPRINT_CATEGORIES
        and before.safe_swipe_supported
        and after.transition_fingerprint_supported
        and after.vertical_feed_container_present
        and after.bottom_feed_navigation_present
    )
    return {
        "confirmed": capable and changed == ["content_structure_fingerprint"],
        "confirmation_method": confirmation_method_for(
            str(after.page_family or ""),
            after_binding_method,
        ),
        "changed_evidence": changed,
        "page_revision_freshness_only": revision_freshness,
        "before_fingerprint": before.content_structure_fingerprint,
        "after_fingerprint": after.content_structure_fingerprint,
        "before_page_revision": int(before.page_revision or 0),
        "after_page_revision": int(after.page_revision or 0),
    }


def is_action_safe_observation(
    observation: PageObservationResult,
    *,
    current_generation: int,
    page_change_pending: bool = False,
    session_invalidated: bool = False,
    signature_confidence_threshold: float = .70,
    action_type: str = "scroll",
    current_worker_instance_id: str | None = None,
    current_task_generation: int | None = None,
    current_connection_generation: int | None = None,
    current_session_generation: int | None = None,
) -> bool:
    """Strict feed-only action gate; Quick/cached/stale results never authorize actions."""
    scroll_only_action = feed_action_allowed("scroll_only", action_type)
    runtime_binding_current = bool(
        current_worker_instance_id is not None
        and current_task_generation is not None
        and current_connection_generation is not None
        and current_session_generation is not None
        and observation.worker_instance_id == current_worker_instance_id
        and observation.task_generation == current_task_generation
        and observation.connection_generation == current_connection_generation
        and observation.session_generation == current_session_generation
    )
    common = bool(
        observation.source == "full_observe"
        and observation.result_category == "success"
        and observation.fresh
        and observation.foreground_known
        and observation.foreground_ok
        and is_feed_only_scrollable_page(
            observation.page_type,
            allow_dwell=observation.page_policy_allow_dwell,
            allow_scroll=observation.page_policy_allow_scroll,
        )
        and observation.ready
        and observation.allow_scroll
        and feed_action_allowed(observation.interaction_scope, action_type)
        and not observation.error_code
        and not observation.timed_out
        and not observation.cancelled
        and not page_change_pending
        and not session_invalidated
        and current_generation > 0
        and observation.observation_generation == current_generation
        and (scroll_only_action or runtime_binding_current)
    )
    if not common:
        return False
    binding_method, binding_value = _observation_action_binding(observation)
    return action_business_authorized(
        raw_page_type=observation.raw_page_type,
        page_family=observation.page_family,
        action_binding_method=binding_method,
        action_binding_value=binding_value,
        video_signature=observation.video_signature,
        video_signature_full=observation.video_signature_full,
        video_identity_signature=observation.video_identity_signature,
        video_signature_confidence=observation.video_signature_confidence,
        signature_confidence_threshold=signature_confidence_threshold,
        content_structure_fingerprint=observation.content_structure_fingerprint,
        page_confidence=observation.page_confidence,
        safe_swipe_supported=observation.safe_swipe_supported,
        transition_fingerprint_supported=observation.transition_fingerprint_supported,
        vertical_feed_container_present=observation.vertical_feed_container_present,
        bottom_feed_navigation_present=observation.bottom_feed_navigation_present,
        blocking_overlay_present=observation.blocking_overlay_present,
        editable_field_present=observation.editable_field_present,
        risk_control_present=observation.risk_control_present,
        interaction_scope=observation.interaction_scope,
        action_type=action_type,
    )


def _ratio_range(config: Mapping[str, Any], name: str) -> tuple[float, float] | None:
    value = config.get(name)
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        low, high = float(value[0]), float(value[1])
    except (TypeError, ValueError):
        return None
    if not 0 <= low <= high <= 1:
        return None
    return low, high


def _duration_range(config: Mapping[str, Any]) -> tuple[int, int] | None:
    value = config.get("duration_ms")
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    try:
        low, high = int(value[0]), int(value[1])
    except (TypeError, ValueError):
        return None
    if low < 80 or low > high or high > 350:
        return None
    return low, high


def _point_in_rect(x: float, y: float, rect: list[int]) -> bool:
    return rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]


def build_safe_double_tap_point(
    business_summary: Mapping[str, Any],
    rng: random.Random,
) -> tuple[int, int] | None:
    """Sample one fresh point from FieldExtractor's validated double-tap regions."""
    safety = business_summary.get("gesture_safety")
    safety = dict(safety) if isinstance(safety, Mapping) else {}
    try:
        width = int(business_summary.get("screen_width") or 0)
        height = int(business_summary.get("screen_height") or 0)
        minimum_distance = int(safety.get("double_tap_min_control_distance_px") or 0)
    except (TypeError, ValueError):
        return None
    if not (
        width > 0
        and height > 0
        and safety.get("supported")
        and safety.get("double_tap_region_available")
        and safety.get("interaction_target_reliable")
        and safety.get("source") == "dynamic"
    ):
        return None
    forbidden = [
        list(zone.get("absolute") or [])
        for zone in safety.get("forbidden_zones") or []
        if isinstance(zone, Mapping)
        and len(zone.get("absolute") or []) == 4
    ]
    regions: list[list[int]] = []
    for item in business_summary.get("safe_double_tap_regions") or []:
        if not isinstance(item, Mapping) or item.get("source") != "dynamic":
            continue
        try:
            rect = [int(value) for value in item.get("absolute") or []]
            distance = int(item.get("minimum_distance_to_controls") or 0)
        except (TypeError, ValueError):
            continue
        if not (
            len(rect) == 4
            and 0 <= rect[0] < rect[2] <= width
            and 0 <= rect[1] < rect[3] <= height
            and distance >= minimum_distance
            and not any(
                not (
                    rect[2] < zone[0]
                    or zone[2] < rect[0]
                    or rect[3] < zone[1]
                    or zone[3] < rect[1]
                )
                for zone in forbidden
            )
        ):
            continue
        regions.append(rect)
    if not regions:
        return None
    left, top, right, bottom = rng.choice(regions)
    point = rng.randint(left, right - 1), rng.randint(top, bottom - 1)
    return None if any(_point_in_rect(*point, zone) for zone in forbidden) else point


def _sample_like_tap_sequence(rng: random.Random) -> tuple[int, tuple[int, ...]]:
    tap_count = rng.randint(2, 9)
    return tap_count, (
        40,
        *(rng.randint(50, 80) for _ in range(tap_count - 2)),
    )


def trusted_comment_tap_point(
    business_summary: Mapping[str, Any],
) -> tuple[int, int] | None:
    """Return the center of one unambiguous, reliable FieldExtractor comment target."""
    states = business_summary.get("field_states")
    states = dict(states) if isinstance(states, Mapping) else {}
    ambiguous = set(business_summary.get("ambiguous_fields") or [])
    bounds = business_summary.get("comment_button_bounds")
    bounds = dict(bounds) if isinstance(bounds, Mapping) else {}
    try:
        width = int(business_summary.get("screen_width") or 0)
        height = int(business_summary.get("screen_height") or 0)
        rect = [int(value) for value in bounds.get("absolute") or []]
    except (TypeError, ValueError):
        return None
    if not (
        states.get("comment_button") == "present"
        and "comment_button" not in ambiguous
        and bounds.get("interaction_target_reliable") is True
        and not bounds.get("ambiguity_reason")
        and len(rect) == 4
        and width > 0
        and height > 0
        and 0 <= rect[0] < rect[2] <= width
        and 0 <= rect[1] < rect[3] <= height
    ):
        return None
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def trusted_favorite_tap_point(
    business_summary: Mapping[str, Any],
) -> tuple[int, int] | None:
    """Return the center of one unambiguous, reliable FieldExtractor favorite target."""
    states = business_summary.get("field_states")
    states = dict(states) if isinstance(states, Mapping) else {}
    ambiguous = set(business_summary.get("ambiguous_fields") or [])
    bounds = business_summary.get("favorite_button_bounds")
    bounds = dict(bounds) if isinstance(bounds, Mapping) else {}
    try:
        width = int(business_summary.get("screen_width") or 0)
        height = int(business_summary.get("screen_height") or 0)
        rect = [int(value) for value in bounds.get("absolute") or []]
    except (TypeError, ValueError):
        return None
    if not (
        states.get("favorite_button") == "present"
        and "favorite_button" not in ambiguous
        and bounds.get("interaction_target_reliable") is True
        and not bounds.get("ambiguity_reason")
        and len(rect) == 4
        and width > 0
        and height > 0
        and 0 <= rect[0] < rect[2] <= width
        and 0 <= rect[1] < rect[3] <= height
    ):
        return None
    return (rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2


def _segment_intersects_rect(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    rect: list[int],
) -> bool:
    """Liang-Barsky intersection, including edges and endpoints."""
    delta_x, delta_y = end_x - start_x, end_y - start_y
    p = (-delta_x, delta_x, -delta_y, delta_y)
    q = (start_x - rect[0], rect[2] - start_x, start_y - rect[1], rect[3] - start_y)
    lower, upper = 0.0, 1.0
    for divisor, distance in zip(p, q):
        if divisor == 0:
            if distance < 0:
                return False
            continue
        ratio = distance / divisor
        if divisor < 0:
            lower = max(lower, ratio)
        else:
            upper = min(upper, ratio)
        if lower > upper:
            return False
    return True


def _point_rect_distance(x: float, y: float, rect: list[int]) -> float:
    dx = max(rect[0] - x, x - rect[2], 0.0)
    dy = max(rect[1] - y, y - rect[3], 0.0)
    return (dx * dx + dy * dy) ** 0.5


def _point_segment_distance(
    point_x: float,
    point_y: float,
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
) -> float:
    delta_x, delta_y = end_x - start_x, end_y - start_y
    length_sq = delta_x * delta_x + delta_y * delta_y
    if length_sq <= 0:
        return ((point_x - start_x) ** 2 + (point_y - start_y) ** 2) ** 0.5
    ratio = max(0.0, min(1.0, ((point_x - start_x) * delta_x + (point_y - start_y) * delta_y) / length_sq))
    nearest_x, nearest_y = start_x + ratio * delta_x, start_y + ratio * delta_y
    return ((point_x - nearest_x) ** 2 + (point_y - nearest_y) ** 2) ** 0.5


def _segment_rect_distance(
    start_x: float,
    start_y: float,
    end_x: float,
    end_y: float,
    rect: list[int],
) -> float:
    if _segment_intersects_rect(start_x, start_y, end_x, end_y, rect):
        return 0.0
    distances = [
        _point_rect_distance(start_x, start_y, rect),
        _point_rect_distance(end_x, end_y, rect),
    ]
    for point_x, point_y in (
        (rect[0], rect[1]),
        (rect[2], rect[1]),
        (rect[2], rect[3]),
        (rect[0], rect[3]),
    ):
        distances.append(_point_segment_distance(point_x, point_y, start_x, start_y, end_x, end_y))
    return min(distances)


def _plan_blocking_roles(
    plan: Mapping[str, Any],
    zones: list[dict[str, Any]],
) -> list[str]:
    try:
        start_x, start_y = int(plan["start_x"]), int(plan["start_y"])
        end_x, end_y = int(plan["end_x"]), int(plan["end_y"])
    except (KeyError, TypeError, ValueError):
        return []
    roles: set[str] = set()
    for zone in zones:
        try:
            rect = [int(value) for value in zone["absolute"]]
        except (KeyError, TypeError, ValueError):
            continue
        if (
            _point_in_rect(start_x, start_y, rect)
            or _point_in_rect(end_x, end_y, rect)
            or _segment_intersects_rect(start_x, start_y, end_x, end_y, rect)
        ):
            roles.update(str(role) for role in (zone.get("roles") or []) if role)
    return sorted(roles)


def _safe_gesture_parts(
    business_summary: Mapping[str, Any],
) -> tuple[int, int, Mapping[str, Any], list[dict[str, Any]]]:
    try:
        width = int(business_summary.get("screen_width") or 0)
        height = int(business_summary.get("screen_height") or 0)
    except (TypeError, ValueError):
        return 0, 0, {}, []
    safety = business_summary.get("gesture_safety")
    if not isinstance(safety, Mapping):
        return width, height, {}, []
    zones = [
        dict(zone)
        for zone in (safety.get("forbidden_zones") or [])
        if isinstance(zone, Mapping)
        and isinstance(zone.get("absolute"), (list, tuple))
        and len(zone["absolute"]) == 4
    ]
    return width, height, safety, zones


_FALLBACK_RELAXED_ROLES = frozenset({"author_name", "caption", "music"})


def _gesture_zones_for_mode(
    zones: list[dict[str, Any]],
    plan_mode: str,
) -> list[dict[str, Any]]:
    if plan_mode != "fallback":
        return zones
    return [
        zone for zone in zones
        if not (
            {str(role) for role in (zone.get("roles") or [])}
            and {str(role) for role in (zone.get("roles") or [])} <= _FALLBACK_RELAXED_ROLES
        )
    ]


def validate_safe_swipe_plan(
    plan: Mapping[str, Any],
    business_summary: Mapping[str, Any],
    config: Mapping[str, Any],
) -> tuple[bool, str]:
    width, height, safety, zones = _safe_gesture_parts(business_summary)
    plan_mode = str(plan.get("plan_mode") or "strict")
    if plan_mode not in {"strict", "fallback"}:
        return False, "plan_mode_invalid"
    zones = _gesture_zones_for_mode(zones, plan_mode)
    if width <= 0 or height <= 0:
        return False, "screen_bounds_unavailable"
    if not safety.get("supported"):
        return False, str(safety.get("unsupported_reason") or "gesture_safety_unsupported")
    try:
        start_x, start_y = int(plan["start_x"]), int(plan["start_y"])
        end_x, end_y = int(plan["end_x"]), int(plan["end_y"])
        duration = int(plan["duration_ms"])
        plan_width, plan_height = int(plan["screen_width"]), int(plan["screen_height"])
    except (KeyError, TypeError, ValueError):
        return False, "plan_fields_invalid"
    if (plan_width, plan_height) != (width, height):
        return False, "plan_screen_mismatch"
    if not (0 <= start_x < width and 0 <= end_x < width and 0 <= start_y < height and 0 <= end_y < height):
        return False, "plan_out_of_screen"
    if end_y >= start_y:
        return False, "plan_not_upward"
    try:
        minimum = float(config.get("minimum_distance_ratio", 0.0) or 0.0)
        maximum = float(config.get("maximum_distance_ratio", 0.0) or 0.0)
    except (TypeError, ValueError):
        return False, "plan_distance_config_invalid"
    distance_ratio = (start_y - end_y) / height
    if not 0 < minimum <= maximum <= 1 or not minimum <= distance_ratio <= maximum:
        return False, "plan_distance_invalid"
    styles = config.get("styles")
    style = str(plan.get("gesture_style") or "")
    style_config = styles.get(style) if isinstance(styles, Mapping) else None
    duration_range = _duration_range(style_config) if isinstance(style_config, Mapping) else None
    if duration_range is None or not duration_range[0] <= duration <= duration_range[1]:
        return False, "plan_duration_invalid"
    for zone in zones:
        try:
            rect = [int(value) for value in zone["absolute"]]
        except (TypeError, ValueError):
            return False, "forbidden_zone_invalid"
        if _point_in_rect(start_x, start_y, rect):
            return False, "start_in_forbidden_zone"
        if _point_in_rect(end_x, end_y, rect):
            return False, "end_in_forbidden_zone"
        if _segment_intersects_rect(start_x, start_y, end_x, end_y, rect):
            return False, "path_intersects_forbidden_zone"
    return True, ""


def _safe_sampling_regions(
    width: int,
    height: int,
    zones: list[dict[str, Any]],
    minimum_distance_ratio: float,
) -> tuple[list[dict[str, Any]], int, int]:
    app_left, app_top, app_right, app_bottom = 0, 0, width - 1, height - 1
    edge_zone_reject_count = 0
    for zone in zones:
        roles = {str(role) for role in (zone.get("roles") or [])}
        try:
            left, top, right, bottom = (int(value) for value in zone["absolute"])
        except (KeyError, TypeError, ValueError):
            continue
        if "system_top" in roles:
            updated = max(app_top, bottom + 1)
            edge_zone_reject_count += int(updated != app_top)
            app_top = updated
        if "system_bottom" in roles:
            updated = min(app_bottom, top - 1)
            edge_zone_reject_count += int(updated != app_bottom)
            app_bottom = updated
        if "system_left" in roles:
            updated = max(app_left, right + 1)
            edge_zone_reject_count += int(updated != app_left)
            app_left = updated
        if "system_right" in roles:
            updated = min(app_right, left - 1)
            edge_zone_reject_count += int(updated != app_right)
            app_right = updated
    feasible_top = max(app_top, app_top + int(round(minimum_distance_ratio * height)))
    if app_left >= app_right or feasible_top >= app_bottom:
        return [], edge_zone_reject_count, 0

    def band_edges(low: int, high: int, count: int) -> list[int]:
        span = high - low + 1
        return [low + (span * index) // count for index in range(count)] + [high + 1]

    def subtract(rect: tuple[int, int, int, int], cut: list[int]) -> list[tuple[int, int, int, int]]:
        left, top, right, bottom = rect
        cut_left = max(left, cut[0])
        cut_top = max(top, cut[1])
        cut_right = min(right, cut[2])
        cut_bottom = min(bottom, cut[3])
        if cut_left > cut_right or cut_top > cut_bottom:
            return [rect]
        parts = []
        if top < cut_top:
            parts.append((left, top, right, cut_top - 1))
        if cut_bottom < bottom:
            parts.append((left, cut_bottom + 1, right, bottom))
        if left < cut_left:
            parts.append((left, cut_top, cut_left - 1, cut_bottom))
        if cut_right < right:
            parts.append((cut_right + 1, cut_top, right, cut_bottom))
        return [part for part in parts if part[0] <= part[2] and part[1] <= part[3]]

    def merge_adjacent(
        pieces: list[tuple[int, int, int, int]],
    ) -> list[tuple[int, int, int, int]]:
        while True:
            horizontal = []
            for (_top, _bottom), rows in groupby(
                sorted(pieces, key=lambda rect: (rect[1], rect[3], rect[0], rect[2])),
                key=lambda rect: (rect[1], rect[3]),
            ):
                for rect in rows:
                    if horizontal and horizontal[-1][1] == rect[1] and horizontal[-1][3] == rect[3] and rect[0] <= horizontal[-1][2] + 1:
                        previous = horizontal[-1]
                        horizontal[-1] = (previous[0], previous[1], max(previous[2], rect[2]), previous[3])
                    else:
                        horizontal.append(rect)
            vertical = []
            for (_left, _right), columns in groupby(
                sorted(horizontal, key=lambda rect: (rect[0], rect[2], rect[1], rect[3])),
                key=lambda rect: (rect[0], rect[2]),
            ):
                for rect in columns:
                    if vertical and vertical[-1][0] == rect[0] and vertical[-1][2] == rect[2] and rect[1] <= vertical[-1][3] + 1:
                        previous = vertical[-1]
                        vertical[-1] = (previous[0], previous[1], previous[2], max(previous[3], rect[3]))
                    else:
                        vertical.append(rect)
            if len(vertical) == len(pieces):
                return vertical
            pieces = vertical

    x_edges = band_edges(app_left, app_right, 7)
    y_edges = band_edges(feasible_top, app_bottom, 3)
    x_weights = (0.25, 0.65, 1.25, 1.75, 1.25, 0.65, 0.25)
    y_weights = (0.55, 1.0, 0.65)
    business_zones = []
    for zone in zones:
        roles = {str(role) for role in (zone.get("roles") or [])}
        if any(role.startswith("system_") for role in roles):
            continue
        try:
            business_zones.append([int(value) for value in zone["absolute"]])
        except (KeyError, TypeError, ValueError):
            continue
    regions: list[dict[str, Any]] = []
    for y_band in range(3):
        for x_band in range(7):
            pieces = [(
                x_edges[x_band], y_edges[y_band],
                x_edges[x_band + 1] - 1, y_edges[y_band + 1] - 1,
            )]
            for cut in business_zones:
                pieces = [part for piece in pieces for part in subtract(piece, cut)]
                if not pieces:
                    break
            for rect in merge_adjacent(pieces):
                area = (rect[2] - rect[0] + 1) * (rect[3] - rect[1] + 1)
                if area < 16:
                    continue
                regions.append({
                    "rect": rect,
                    "area": area,
                    "x_band": x_band,
                    "y_band": y_band,
                    "base_weight": float(area * x_weights[x_band] * y_weights[y_band]),
                })
    truncated_count = max(0, len(regions) - 192)
    if truncated_count:
        rank = lambda row: (-float(row["base_weight"]), -int(row["area"]), row["rect"])
        selected = []
        for band in sorted({(int(row["y_band"]), int(row["x_band"])) for row in regions}):
            selected.append(min(
                (row for row in regions if (int(row["y_band"]), int(row["x_band"])) == band),
                key=rank,
            ))
        selected_ids = {id(row) for row in selected}
        selected.extend(sorted(
            (row for row in regions if id(row) not in selected_ids),
            key=lambda row: (rank(row), int(row["y_band"]), int(row["x_band"])),
        )[:192 - len(selected)])
        regions = selected
    regions.sort(key=lambda row: (int(row["y_band"]), int(row["x_band"]), row["rect"]))
    for index, region in enumerate(regions):
        region["id"] = f"region-{index:03d}"
    return regions, edge_zone_reject_count, truncated_count


def _deterministic_vertical_corridors(
    width: int,
    height: int,
    zones: list[dict[str, Any]],
) -> list[tuple[int, int, int, int]]:
    """Return vertical free-space corridors induced by rectangle boundaries."""
    rectangles: list[tuple[int, int, int, int]] = []
    x_edges = {0, width}
    for zone in zones:
        try:
            left, top, right, bottom = (int(value) for value in zone["absolute"])
        except (KeyError, TypeError, ValueError):
            continue
        left, right = max(0, left), min(width - 1, right)
        top, bottom = max(0, top), min(height - 1, bottom)
        if left > right or top > bottom:
            continue
        rectangles.append((left, top, right, bottom))
        x_edges.update((left, right + 1))

    corridors: list[tuple[int, int, int, int]] = []
    ordered_edges = sorted(x_edges)
    for left, next_left in zip(ordered_edges, ordered_edges[1:]):
        right = next_left - 1
        if left > right:
            continue
        representative_x = (left + right) // 2
        blocked = sorted(
            (top, bottom)
            for zone_left, top, zone_right, bottom in rectangles
            if zone_left <= representative_x <= zone_right
        )
        merged: list[tuple[int, int]] = []
        for top, bottom in blocked:
            if merged and top <= merged[-1][1] + 1:
                merged[-1] = (merged[-1][0], max(merged[-1][1], bottom))
            else:
                merged.append((top, bottom))
        free_top = 0
        for blocked_top, blocked_bottom in merged:
            if free_top < blocked_top:
                corridors.append((left, right, free_top, blocked_top - 1))
            free_top = max(free_top, blocked_bottom + 1)
        if free_top < height:
            corridors.append((left, right, free_top, height - 1))
    return corridors


def build_safe_swipe_plan(
    business_summary: Mapping[str, Any],
    rng: random.Random,
    config: Mapping[str, Any],
    *,
    recent_plans: tuple[tuple[int, int, int, int, int], ...] = (),
    seed_summary: str = "per_serial_rng",
    diagnostics: dict[str, Any] | None = None,
    plan_mode: str = "strict",
) -> dict[str, Any] | None:
    width, height, safety, zones = _safe_gesture_parts(business_summary)
    if plan_mode not in {"strict", "fallback"}:
        if diagnostics is not None:
            diagnostics["plan_reason"] = "plan_mode_invalid"
        return None
    zones = _gesture_zones_for_mode(zones, plan_mode)
    if width <= 0 or height <= 0 or not safety.get("supported") or not zones:
        if diagnostics is not None:
            diagnostics.update({
                "plan_reason": str(safety.get("unsupported_reason") or "gesture_safety_unsupported"),
                "sampling_strategy": (
                    "relaxed_center_biased_regions_v1"
                    if plan_mode == "fallback"
                    else "weighted_safe_regions_v1"
                ),
                "safe_region_count": 0,
                "weighted_region_count": 0,
                "selected_region_id": "",
                "selected_region_weight": 0.0,
                "plan_generation_attempt_count": 0,
                "plan_generation_rejected_count": 0,
                "plan_reject_reason_counts": {},
                "forbidden_role_block_counts": {},
                "edge_zone_reject_count": 0,
                "safe_region_truncated_count": 0,
                "recent_similar_plan_reject_count": 0,
                "candidate_channel_count": 0,
                "evaluated_path_count": 0,
                "blocked_channel_count": 0,
                "blocking_roles": [],
                "channel_search_strategy": "deterministic_vertical_corridors_v1",
            })
        return None
    raw_jitter = config.get("horizontal_jitter_ratio")
    if isinstance(raw_jitter, (list, tuple)) and len(raw_jitter) == 2:
        try:
            jitter = (float(raw_jitter[0]), float(raw_jitter[1]))
            if not -0.25 <= jitter[0] <= jitter[1] <= 0.25:
                jitter = None
        except (TypeError, ValueError):
            jitter = None
    else:
        jitter = None
    styles = config.get("styles")
    if not jitter or not isinstance(styles, Mapping):
        return None
    valid_styles = []
    for name in ("fast", "normal", "slow"):
        style_config = styles.get(name)
        if not isinstance(style_config, Mapping):
            continue
        if _duration_range(style_config) and _ratio_range(style_config, "distance_ratio"):
            valid_styles.append((name, style_config))
    if len(valid_styles) != 3:
        return None
    try:
        minimum_distance_ratio = float(config.get("minimum_distance_ratio", 0.0) or 0.0)
        maximum_distance_ratio = float(config.get("maximum_distance_ratio", 0.0) or 0.0)
    except (TypeError, ValueError):
        return None
    if not 0 < minimum_distance_ratio <= maximum_distance_ratio <= 1:
        return None
    regions, edge_zone_count, truncated_count = _safe_sampling_regions(
        width, height, zones, minimum_distance_ratio
    )
    base_diagnostics = {
        "sampling_strategy": (
            "relaxed_center_biased_regions_v1"
            if plan_mode == "fallback"
            else "weighted_safe_regions_v1"
        ),
        "safe_region_count": len(regions),
        "weighted_region_count": len(regions),
        "selected_region_id": "",
        "selected_region_weight": 0.0,
        "plan_generation_attempt_count": 0,
        "plan_generation_rejected_count": 0,
        "plan_reject_reason_counts": {},
        "forbidden_role_block_counts": {},
        "edge_zone_reject_count": edge_zone_count,
        "safe_region_truncated_count": truncated_count,
        "recent_similar_plan_reject_count": 0,
        "candidate_channel_count": len(regions),
        "evaluated_path_count": 0,
        "blocked_channel_count": 0,
        "blocking_roles": [],
        "channel_search_strategy": "deterministic_vertical_corridors_v1",
    }
    if not regions:
        if diagnostics is not None:
            diagnostics.update(base_diagnostics, plan_reason="no_safe_region")
        return None

    reject_reasons: Counter[str] = Counter()
    blocked_roles: Counter[str] = Counter()
    corridors = _deterministic_vertical_corridors(width, height, zones)
    channels_by_region: dict[str, list[dict[str, Any]]] = {}
    evaluated_path_count = 0
    blocked_channel_count = 0
    for region in regions:
        region_left, region_top, region_right, region_bottom = region["rect"]
        for corridor_left, corridor_right, free_top, free_bottom in corridors:
            channel_left = max(region_left, corridor_left)
            channel_right = min(region_right, corridor_right)
            if channel_left > channel_right:
                continue
            for style_name, style_config in valid_styles:
                duration_range = _duration_range(style_config)
                distance_range = _ratio_range(style_config, "distance_ratio")
                assert duration_range and distance_range
                effective_minimum = max(minimum_distance_ratio, distance_range[0])
                effective_maximum = min(maximum_distance_ratio, distance_range[1])
                minimum_distance = math.ceil(effective_minimum * height)
                maximum_distance = math.floor(effective_maximum * height)
                start_top = max(region_top, free_top + minimum_distance)
                start_bottom = min(region_bottom, free_bottom)
                if minimum_distance > maximum_distance or start_top > start_bottom:
                    continue
                evaluated_path_count += 1
                canonical_x = (channel_left + channel_right) // 2
                canonical_start_y = start_bottom
                canonical_plan: dict[str, Any] = {
                    "start_x": canonical_x,
                    "start_y": canonical_start_y,
                    "end_x": canonical_x,
                    "end_y": canonical_start_y - minimum_distance,
                    "duration_ms": duration_range[0],
                    "gesture_style": style_name,
                    "selected_region_id": region["id"],
                    "selected_region_weight": round(float(region["base_weight"]), 2),
                    "screen_width": width,
                    "screen_height": height,
                    "minimum_forbidden_distance": 0,
                    "seed_summary": seed_summary[:32],
                    "source": "dynamic",
                    "plan_mode": plan_mode,
                    "validation_status": "pending",
                }
                valid, reason = validate_safe_swipe_plan(
                    canonical_plan, business_summary, config
                )
                if not valid:
                    blocked_channel_count += 1
                    reject_reasons[reason] += 1
                    roles = _plan_blocking_roles(canonical_plan, zones)
                    blocked_roles.update(roles)
                    continue
                channels_by_region.setdefault(str(region["id"]), []).append({
                    "region": region,
                    "left": channel_left,
                    "right": channel_right,
                    "free_top": free_top,
                    "start_top": start_top,
                    "start_bottom": start_bottom,
                    "minimum_distance": minimum_distance,
                    "maximum_distance": maximum_distance,
                    "style_name": style_name,
                    "duration_range": duration_range,
                    "canonical_plan": canonical_plan,
                })

    candidate_channel_count = sum(map(len, channels_by_region.values()))
    base_diagnostics.update({
        "candidate_channel_count": candidate_channel_count,
        "evaluated_path_count": evaluated_path_count,
        "blocked_channel_count": blocked_channel_count,
    })
    if not candidate_channel_count:
        if diagnostics is not None:
            diagnostics.update(
                base_diagnostics,
                plan_reason="all_candidates_blocked",
                plan_generation_attempt_count=evaluated_path_count,
                plan_generation_rejected_count=blocked_channel_count,
                plan_reject_reason_counts=dict(sorted(reject_reasons.items())),
                forbidden_role_block_counts=dict(sorted(blocked_roles.items())),
                blocking_roles=sorted(blocked_roles),
            )
        return None

    eligible_regions = [
        region for region in regions if str(region["id"]) in channels_by_region
    ]
    region_weights = []
    for region in eligible_regions:
        left, top, right, bottom = region["rect"]
        weight = float(region["base_weight"])
        for recent_plan in recent_plans:
            if (
                left - int(.08 * width) <= recent_plan[0] <= right + int(.08 * width)
                and top - int(.08 * height) <= recent_plan[1] <= bottom + int(.08 * height)
            ):
                weight *= .25
        region_weights.append(weight)

    recent_similar_reject_count = 0
    last_valid: tuple[dict[str, Any], dict[str, Any], float, int] | None = None
    selection_limit = max(1, min(128, candidate_channel_count))
    for selection_attempt in range(1, selection_limit + 1):
        region_index = rng.choices(
            range(len(eligible_regions)), weights=region_weights, k=1
        )[0]
        region = eligible_regions[region_index]
        selected_weight = region_weights[region_index]
        channel = rng.choice(channels_by_region[str(region["id"])])
        start_x = rng.randint(int(channel["left"]), int(channel["right"]))
        start_y = rng.randint(int(channel["start_top"]), int(channel["start_bottom"]))
        maximum_distance = min(
            int(channel["maximum_distance"]), start_y - int(channel["free_top"])
        )
        distance = rng.randint(int(channel["minimum_distance"]), maximum_distance)
        end_x, end_y = start_x, start_y - distance
        duration = rng.randint(*channel["duration_range"])
        plan = dict(
            channel["canonical_plan"],
            start_x=start_x,
            start_y=start_y,
            end_x=end_x,
            end_y=end_y,
            duration_ms=duration,
            selected_region_weight=round(float(selected_weight), 2),
        )
        valid, reason = validate_safe_swipe_plan(plan, business_summary, config)
        if not valid:
            reject_reasons[reason] += 1
            blocked_roles.update(_plan_blocking_roles(plan, zones))
            continue
        token = (start_x, start_y, end_x, end_y, duration)
        last_valid = plan, region, selected_weight, selection_attempt
        similar = any(
            abs(start_x - recent_plan[0]) <= .10 * width
            and abs(start_y - recent_plan[1]) <= .08 * height
            and abs(end_x - recent_plan[2]) <= .10 * width
            and abs(end_y - recent_plan[3]) <= .08 * height
            for recent_plan in recent_plans
        )
        if token in recent_plans or (similar and rng.random() < .75):
            reject_reasons["recent_similar_plan"] += 1
            recent_similar_reject_count += 1
            continue
        break

    if last_valid is not None:
        plan, region, selected_weight, selection_attempt = last_valid
        distances = [
            _segment_rect_distance(
                int(plan["start_x"]), int(plan["start_y"]),
                int(plan["end_x"]), int(plan["end_y"]),
                [int(value) for value in zone["absolute"]],
            )
            for zone in zones
        ]
        plan["minimum_forbidden_distance"] = round(min(distances), 2) if distances else 0.0
        plan["validation_status"] = "valid"
        if diagnostics is not None:
            diagnostics.update(
                base_diagnostics,
                plan_reason="",
                selected_region_id=region["id"],
                selected_region_weight=round(float(selected_weight), 2),
                plan_generation_attempt_count=selection_attempt,
                plan_generation_rejected_count=selection_attempt - 1,
                plan_reject_reason_counts=dict(sorted(reject_reasons.items())),
                forbidden_role_block_counts=dict(sorted(blocked_roles.items())),
                recent_similar_plan_reject_count=recent_similar_reject_count,
                blocking_roles=sorted(blocked_roles),
            )
        return plan
    if diagnostics is not None:
        diagnostics.update(
            base_diagnostics,
            plan_reason="all_candidates_blocked",
            plan_generation_attempt_count=selection_limit,
            plan_generation_rejected_count=selection_limit,
            plan_reject_reason_counts=dict(sorted(reject_reasons.items())),
            forbidden_role_block_counts=dict(sorted(blocked_roles.items())),
            recent_similar_plan_reject_count=recent_similar_reject_count,
            blocking_roles=sorted(blocked_roles),
        )
    return None


@dataclass(frozen=True)
class DeviceWorkerConfig:
    session_seed: str
    parameter_profile: Mapping[str, Any] = field(default_factory=dict)
    current_task_intent: str = "feed_scroll"
    process_mode: str = "mock"
    config_version: str = ""
    config_fingerprint: str = ""
    config_snapshot: Mapping[str, Any] = field(default_factory=dict)
    sampled_parameters: Mapping[str, Any] = field(default_factory=dict)
    heartbeat_interval_sec: float = 1.0
    observation_enabled: bool = False
    observation_interval_sec: float = 1.0
    observation_timeout_sec: float = 2.0
    foreground_timeout_sec: float = 1.0
    normal_retry_sec: float = 0.0
    error_retry_sec: float = 0.0
    unknown_debounce_count: int = 3
    ambiguous_debounce_count: int = 2
    error_debounce_count: int = 3
    page_observer: Any | None = None
    policy_evaluator: Any | None = None
    instance_validator: InstanceValidator | None = None
    foreground_fast_interval_sec: float = .8
    foreground_full_verify_interval_sec: float = 10.0
    bootstrap_full_observe_interval_sec: float = .6
    burst_full_observe_interval_sec: float = .6
    stable_full_observe_interval_sec: float = 2.5
    max_burst_observations: int = 3
    stable_confirmation_count: int = 2
    degraded_stable_confirmation_count: int = 3
    stable_confidence_threshold: float = .8
    max_result_staleness_sec: float = 3.0
    error_backoff_initial_sec: float = 1.0
    error_backoff_max_sec: float = 6.0
    max_full_observe_per_device_per_minute: int = 30
    page_change_confirmation_deadline_sec: float = 5.0
    action_enabled: bool = False
    action_resource_manager: Any | None = None
    scroll_controller: Any | None = None
    action_guard: Any | None = None
    recovery_action_executor: Any | None = None
    app_recovery_executor: Any | None = None
    recoverable_stage_window_sec: float = 8.0
    feed_anomaly_max_completion_swipes: int = 2
    app_recovery_cooldown_sec: float = 30.0
    app_recovery_max_attempts_per_task: int = 3
    dwell_seconds_range: tuple[float, float] = (3.0, 65.0)
    interstitial_dwell_ms_range: tuple[int, int] = (1000, 6000)
    runtime_duration_seconds: float = 0.0
    action_start_delay_seconds: float = 0.0
    action_poll_interval_sec: float = 0.2
    post_swipe_confirmation_timeout_sec: float = 5.0
    resume_pending_action_settle_timeout_sec: float = 5.0
    post_swipe_foreground_evidence_max_age_sec: float = 2.0
    action_signature_confidence_threshold: float = .70
    dynamic_safe_gesture_enabled: bool = False
    safe_gesture_config: Mapping[str, Any] = field(default_factory=dict)
    max_swipes: int = 0
    task_generation: int = 0
    connection_generation: int = 0


@dataclass
class DeviceWorkerState:
    serial: str
    device_status: str = "idle"
    worker_phase: str = "idle"
    current_page_type: str = "unknown"
    current_task_intent: str = "feed_scroll"
    page_guard_action: str = "none"
    round_index: int = 0
    heartbeat_sequence: int = 0
    last_success_time: str | None = None
    last_error: str | None = None
    cooldown_until: float | None = None
    quarantine_reason: str | None = None
    stopped: bool = False
    stop_reason: str | None = None
    stop_stage: str | None = None
    trigger_source: str | None = None


class DeviceWorker:
    """Per-device lifecycle, observation, and optional feed-only action state machine."""

    def __init__(self, serial: str, config: DeviceWorkerConfig, *, heartbeat_sink: HeartbeatSink | None = None, wall_clock: WallClock = _utc_timestamp, monotonic_clock: MonotonicClock = time.monotonic, pid_provider: PidProvider = os.getpid) -> None:
        if config.process_mode != "mock":
            raise ValueError("DeviceWorker only supports process_mode='mock'")
        normalized = str(serial).strip()
        if not normalized:
            raise ValueError("serial is required")
        self.config = config
        self.state = DeviceWorkerState(serial=normalized, current_task_intent=config.current_task_intent)
        self._wall_clock, self._monotonic_clock, self._pid_provider = wall_clock, monotonic_clock, pid_provider
        self._heartbeat_sink = heartbeat_sink
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._page_observer = config.page_observer or (PageObservationAdapter() if config.observation_enabled else None)
        self._policy_evaluator = config.policy_evaluator or TaskRecoveryPolicy()
        self._instance_validator = config.instance_validator
        self._rate = ObservationRateController(ObservationRateConfig(fast_interval=config.foreground_fast_interval_sec, full_verify_interval=config.foreground_full_verify_interval_sec, bootstrap_interval=config.bootstrap_full_observe_interval_sec, burst_interval=config.burst_full_observe_interval_sec, stable_interval=config.stable_full_observe_interval_sec, max_burst=config.max_burst_observations, stable_confirmation_count=config.stable_confirmation_count, degraded_stable_confirmation_count=config.degraded_stable_confirmation_count, stable_confidence_threshold=config.stable_confidence_threshold, max_result_staleness=config.max_result_staleness_sec, error_backoff_initial=config.error_backoff_initial_sec, error_backoff_max=config.error_backoff_max_sec, max_full_per_minute=config.max_full_observe_per_device_per_minute))
        self.parameter_profile: DeviceParameterProfile = ParameterSampler(config.parameter_profile).sample(normalized, config.session_seed)
        self.context = DeviceRuntimeContext(
            serial=normalized,
            worker_instance_id=uuid4().hex,
            config_version=config.config_version,
            config_fingerprint=config.config_fingerprint,
            config_snapshot=dict(config.config_snapshot),
            sampled_parameters=dict(config.sampled_parameters) or self.parameter_profile.to_dict(),
            current_task="feed-only",
            task_generation=int(config.task_generation),
            action_enabled=bool(config.action_enabled),
            observation_generation=1 if config.action_enabled else 0,
        )
        self._worker_started_at = self._wall_clock()
        low, high = (float(value) for value in config.dwell_seconds_range)
        if low < 0 or low > high:
            raise ValueError("dwell_seconds_range must be non-negative [min, max]")
        self._dwell_range = (low, high)
        interstitial_low, interstitial_high = config.interstitial_dwell_ms_range
        if (
            isinstance(interstitial_low, bool)
            or isinstance(interstitial_high, bool)
            or not isinstance(interstitial_low, int)
            or not isinstance(interstitial_high, int)
            or interstitial_low <= 0
            or interstitial_low > interstitial_high
            or interstitial_high > 60_000
        ):
            raise ValueError("interstitial_dwell_ms_range must be integer milliseconds inside [1, 60000]")
        self._interstitial_dwell_ms_range = (interstitial_low, interstitial_high)
        settle_timeout = float(config.resume_pending_action_settle_timeout_sec)
        if not 0.01 <= settle_timeout <= 60.0:
            raise ValueError("resume_pending_action_settle_timeout_sec must be 0.01..60 seconds")
        self._resume_pending_action_settle_timeout_sec = settle_timeout
        sampled_seed = self.context.sampled_parameters.get("seed", config.session_seed)
        action_seed = ParameterSampler.derive_seed(
            normalized,
            f"{config.session_seed}|{sampled_seed}|task:{config.task_generation}|feed-items",
        )
        self._action_rng = random.Random(action_seed)
        self._gesture_seed_summary = f"{action_seed & 0xFFFFFFFF:08x}"
        try:
            history_limit = int(config.safe_gesture_config.get("history_limit", 32) or 32)
        except (TypeError, ValueError):
            history_limit = 32
        self._gesture_history: deque[tuple[int, int, int, int, int]] = deque(maxlen=max(1, min(128, history_limit)))
        self._pending_gesture_token: tuple[int, int, int, int, int] | None = None
        self._plan_lease_issuer = object()
        self._pending_plan_lease: _ValidatedSwipeLease | None = None
        self._pending_swipe_plan: dict[str, Any] | None = None
        self._pending_scroll_callback: Callable[[], Any] | None = None
        self._latest_full_binding: dict[str, Any] = {}
        self._caption_recheck_binding: dict[str, Any] | None = None
        self._fallback_execution_item_index = -1
        self._feed_action_lifecycle_index = 0
        self._last_item_feedback_lifecycle_index = -1
        self._scheduled_interaction_lifecycle_index = -1
        self._scheduled_feed_interaction = ""
        self._active_feed_interaction = ""
        self._feed_interaction_plan: dict[str, Any] = {}
        self._feed_interaction_history: set[tuple[str, str]] = set()
        def sampled_comment_range(
            key: str,
            default: tuple[float, float],
            *,
            integer: bool = False,
        ) -> tuple[float, float] | tuple[int, int]:
            value = self.context.sampled_parameters.get(key)
            if not isinstance(value, (list, tuple)) or len(value) != 2:
                return default
            low, high = float(value[0]), float(value[1])
            if low < 0 or low > high:
                raise ValueError(f"{key} must be non-negative [min, max]")
            if integer:
                if not low.is_integer() or not high.is_integer():
                    raise ValueError(f"{key} must use integer bounds")
                return int(low), int(high)
            return low, high

        self._comment_stay_seconds_range = sampled_comment_range(
            "comment.stay_seconds_range", (0.0, 0.0)
        )
        self._comment_scroll_count_range = sampled_comment_range(
            "comment.scroll_count_range", (0, 0), integer=True
        )
        self._comment_scroll_interval_seconds_range = sampled_comment_range(
            "comment.scroll_interval_seconds_range", (0.0, 0.0)
        )
        self._comment_browse_session: dict[str, Any] = {}
        self._comment_scroll_future: Future | None = None
        self._comment_scroll_submission: tuple[Any, ...] | None = None
        self._comment_scroll_cancel_event = threading.Event()
        self._comment_business_future: Future | None = None
        self._comment_business_submission: dict[str, Any] | None = None
        self._comment_business_cancel_event = threading.Event()
        self._transition_before_observation: PageObservationResult | None = None
        self._transition_stable_candidate: PageObservationResult | None = None
        self._feed_anomaly_episode_id = ""
        self._feed_anomaly_episode_sequence = 0
        self._degraded_stable_reset_used = False
        self._action_resource = config.action_resource_manager
        self._scroll_controller = config.scroll_controller
        self._action_guard = config.action_guard
        self._recovery_action_executor = config.recovery_action_executor
        self._app_recovery_executor = config.app_recovery_executor
        self.context.app_recovery_budget_remaining = max(
            0, int(config.app_recovery_max_attempts_per_task)
        )
        self._action_phase = "observation"
        self._phase_before_pause = "observation"
        self._resume_recheck = False
        self._resume_suspension: dict[str, Any] = {}
        self._action_future: Future | None = None
        self._suspended_action_future: Future | None = None
        self._action_cancel_event = threading.Event()
        self._action_wakeup_condition = threading.Condition()
        self._wakeup_sequence = 0
        self._completion_notices: deque[_ActionCompletionNotice] = deque()
        self._pending_completion_notice: _ActionCompletionNotice | None = None
        self._completion_notice_tokens: deque[tuple[int, str, str, int]] = deque(maxlen=32)
        self._completion_notice_token_set: set[tuple[int, str, str, int]] = set()
        self._action_submission: tuple[str, str, int] | None = None
        self._recovery_future: Future | None = None
        self._recovery_submission: tuple[str, int, int, str, str] | None = None
        self._recovery_notice: tuple[Future, tuple[str, int, int, str, str]] | None = None
        self._recovery_cancel_event = threading.Event()
        self._transient_feed_overlay_recovery_active = False
        self._pending_quick_stable_feed_context = False
        self._last_scroll_result: Any | None = None
        self._action_page_before = "not_checked"
        self._action_raw_page_before = "not_checked"
        self._action_timing: dict[str, float] = {}
        self._terminal_action_results: dict[str, DeviceActionResult] = {}
        self._action_task_generation = self.context.task_generation
        self._dwell_last_tick = self._monotonic_clock()
        self._action_started_monotonic = 0.0
        self._confirmation_deadline = 0.0
        self._destination_handoff: dict[str, Any] = {}
        self._destination_handoff_outcome = ""
        action_created_monotonic = self._monotonic_clock()
        startup_delay = max(0.0, float(config.action_start_delay_seconds))
        self._action_not_before = action_created_monotonic + startup_delay
        self.context.startup_delay_planned_seconds = startup_delay
        self.context.startup_delay_elapsed_seconds = 0.0
        self.context.startup_delay_remaining_seconds = startup_delay
        self._session_deadline = (
            self._action_not_before + max(0.0, float(config.runtime_duration_seconds))
            if float(config.runtime_duration_seconds) > 0 else 0.0
        )
        if self._session_deadline:
            self.context.session_remaining_seconds = max(
                0.0,
                self._session_deadline - self._monotonic_clock(),
            )
            self.context.session_deadline_at = (
                datetime.now(timezone.utc) + timedelta(seconds=float(config.action_start_delay_seconds) + float(config.runtime_duration_seconds))
            ).isoformat(timespec="milliseconds")

    @property
    def worker_instance_id(self) -> str:
        return self.context.worker_instance_id

    def _result(self, action: str, success: bool, state: str, message: str = "", error_code: str = "") -> DeviceActionResult:
        now = self._wall_clock()
        result = DeviceActionResult(self.state.serial, self.worker_instance_id, action, success, state, message, now, now, 0, self.context.current_page, self.context.current_page, error_code)
        self.context.last_action_result = result.to_dict(); self.context.updated_at = now
        return result

    def _set_lifecycle(self, lifecycle: str, desired: str | None = None, action: str | None = None) -> None:
        self.context.lifecycle_state = lifecycle
        if desired is not None: self.context.desired_state = desired
        if action is not None: self.context.current_action = action
        self.context.updated_at = self._wall_clock()
        self.state.device_status = "paused" if lifecycle in {"paused", "waiting_manual"} else "stopped" if lifecycle == "stopped" else "completed" if lifecycle == "completed" else "running" if lifecycle in {"ready", "starting"} else "idle"
        self.state.worker_phase = lifecycle

    def _begin_suspension_locked(self, reason: str) -> None:
        if self.context.suspension_started_monotonic > 0:
            return
        now = self._monotonic_clock()
        if self._comment_browse_session.get("active"):
            self._tick_comment_browse_locked(now)
            self._finish_comment_text_input_locked()
        if self._action_phase == "dwelling" and self.context.dwell_source == "feed_interstitial_ms":
            self._refresh_interstitial_dwell_locked(now)
        phase = self._action_phase
        command_was_sent = bool(
            self._action_timing.get("command_success_completed")
            or phase in {"swiping", "confirming", "interacting", "interaction_confirming"}
            or (self._action_future is not None and self._action_future.running())
            or (
                self._comment_business_future is not None
                and self._comment_business_future.running()
            )
        )
        self._phase_before_pause = phase
        self.context.suspended_action_phase = phase
        self.context.suspension_reason = str(reason)
        self.context.suspension_started_monotonic = now
        self.context.session_remaining_seconds = (
            max(0.0, self._session_deadline - now)
            if self._session_deadline
            else 0.0
        )
        self.context.command_was_sent = command_was_sent
        self.context.suspended_command_was_sent = command_was_sent
        self.context.suspended_dwell_planned_seconds = self.context.dwell_planned_seconds
        self.context.suspended_dwell_elapsed_seconds = self.context.dwell_elapsed_seconds
        self.context.suspended_dwell_remaining_seconds = self.context.dwell_remaining_seconds
        self.context.suspended_dwell_planned_ms = self.context.dwell_planned_ms
        self.context.suspended_dwell_elapsed_ms = self.context.dwell_elapsed_ms
        self.context.suspended_dwell_remaining_ms = self.context.dwell_remaining_ms
        self.context.suspended_dwell_source = self.context.dwell_source
        self.context.suspended_page_family = self.context.page_family
        self.context.suspended_action_binding_method = self.context.current_action_binding_method
        self.context.suspended_action_binding_value = self.context.current_action_binding_value
        self.context.suspended_action_operation_id = self.context.action_operation_id
        self.context.suspended_confirmation_method = self.context.confirmation_method

    def _end_suspension_locked(self) -> None:
        started = float(self.context.suspension_started_monotonic or 0.0)
        if started <= 0:
            return
        now = self._monotonic_clock()
        suspension_elapsed = max(0.0, now - started)
        if self._session_deadline and self.context.lifecycle_state not in {"stopped", "completed"}:
            self._session_deadline += suspension_elapsed
            self.context.session_deadline_at = (
                datetime.now(timezone.utc)
                + timedelta(seconds=self.context.session_remaining_seconds)
            ).isoformat(timespec="milliseconds")
        if (
            self._phase_before_pause == "pre_swipe_observe"
            and "pre_swipe_observe_started" in self._action_timing
        ):
            self._action_timing["pre_swipe_observe_started"] += suspension_elapsed
        self.context.suspension_started_monotonic = 0.0

    def _clear_suspension_snapshot_locked(self) -> None:
        self.context.suspended_action_phase = ""
        self.context.suspension_reason = ""
        self.context.suspension_started_monotonic = 0.0
        self.context.suspended_command_was_sent = False
        self.context.suspended_dwell_planned_seconds = 0.0
        self.context.suspended_dwell_elapsed_seconds = 0.0
        self.context.suspended_dwell_remaining_seconds = 0.0
        self.context.suspended_dwell_planned_ms = 0
        self.context.suspended_dwell_elapsed_ms = 0
        self.context.suspended_dwell_remaining_ms = 0
        self.context.suspended_dwell_source = ""
        self.context.suspended_page_family = ""
        self.context.suspended_action_binding_method = ""
        self.context.suspended_action_binding_value = ""
        self.context.suspended_action_operation_id = ""
        self.context.suspended_confirmation_method = ""

    def _discard_suspended_action_locked(self) -> None:
        self._action_cancel_event.set()
        if self._action_future is not None:
            if self._action_future.running():
                self._suspended_action_future = self._action_future
            else:
                self._action_future.cancel()
        self._action_future = None
        self._action_submission = None
        self._pending_completion_notice = None
        self._completion_notices.clear()
        self._pending_gesture_token = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        if self._pending_plan_lease is not None:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = "worker_resumed"
        self._pending_plan_lease = None
        self._transition_before_observation = None
        self._transition_stable_candidate = None
        self._scheduled_feed_interaction = ""
        self._active_feed_interaction = ""
        self._clear_destination_handoff_locked()
        self._clear_caption_recheck_locked()
        self.context.action_operation_id = ""

    def _prepare_resume_reobserve_locked(self) -> bool:
        self._end_suspension_locked()
        self._invalidate_observation_locked("worker_resumed")
        self._rate.reset()
        self._rate.force_full("BURST")
        self.context.current_observation_mode = self._rate.mode
        self.context.pause_event.clear()
        self.context.waiting_manual = False
        self.context.consecutive_observe_failures = self.context.consecutive_unknown_count = 0
        self.context.consecutive_ambiguous_count = self.context.consecutive_observe_error_count = 0
        self.context.recovery_count = self.context.recovery_attempt_count = 0
        self.context.recovery_budget_remaining = 2
        self.context.same_page_streak = 0
        self.context.last_recovery_signature = ""
        self.context.recovery_stop_reason = ""
        self._transient_feed_overlay_recovery_active = False
        needs_recheck = bool(self.config.observation_enabled and self._page_observer is not None)
        self._resume_recheck = needs_recheck
        if self.config.action_enabled:
            self._set_action_phase_locked("pre_swipe_observe", "resume_reobserve")
        else:
            self.context.action_phase = self._action_phase
        self.context.next_observe_at = 0.0
        self._dwell_last_tick = self._monotonic_clock()
        self._set_lifecycle(
            "starting" if needs_recheck else "ready",
            "ready",
            "resume_reobserve" if needs_recheck else "ready",
        )
        return needs_recheck

    def start(self) -> DeviceActionResult:
        with self._lock:
            if self.context.lifecycle_state in {"ready", "running", "paused"}:
                return self._result("worker_started", True, self.context.lifecycle_state, "worker already started")
            if self.context.stop_event.is_set():
                return self._result("worker_failed", False, "failed", "worker already stopped", "worker_stopped")
            self._set_lifecycle("starting", "ready", "worker_started")
            invalidate_cache = getattr(self._page_observer, "invalidate_cache", None)
            if callable(invalidate_cache):
                invalidate_cache(self.state.serial, "worker_started")
            self.context.started_at = self._wall_clock()
            self._set_lifecycle("ready", "ready", "waiting_business_action")
            if not self._publish_heartbeat():
                self.context.last_error = "initial_heartbeat_rejected"
                self.context.last_historical_error = self.context.last_error
                self._set_lifecycle("failed", "stopped", "worker_start_failed")
                return self._result("worker_failed", False, "failed", "initial heartbeat was rejected", "initial_heartbeat_rejected")
            try:
                self._thread = threading.Thread(target=self._run, name=f"device-worker-{self.state.serial}", daemon=True)
                self._thread.start()
            except Exception as exc:
                self.context.last_error = f"thread_start_failed: {type(exc).__name__}: {exc}"
                self.context.last_historical_error = self.context.last_error
                self._set_lifecycle("failed", "stopped", "worker_start_failed")
                self._publish_heartbeat()
                return self._result("worker_failed", False, "failed", self.context.last_error, "thread_start_failed")
            return self._result("worker_started", True, "ready", "Worker 已就绪")

    def pause(self) -> DeviceActionResult:
        suspended_terminal: DeviceActionResult | None = None
        with self._lock:
            if self.context.lifecycle_state == "stopped": return self._result("worker_paused", True, "stopped", "worker already stopped")
            if self.context.lifecycle_state == "paused": return self._result("worker_paused", True, "paused", "worker already paused")
            if self.context.waiting_manual:
                self._invalidate_observation_locked("worker_paused")
                self._set_lifecycle("waiting_manual", "paused", "waiting_manual")
                return self._result("worker_paused", True, "waiting_manual", "worker already waiting manual")
            self._begin_suspension_locked("manual_pause")
            self._clear_destination_handoff_locked()
            if self._action_phase in {"confirming", "interaction_confirming"}:
                interaction = bool(self._active_feed_interaction)
                suspended_terminal = self._record_feed_action_result_locked(
                    False,
                    "cancelled",
                    "interaction confirmation cancelled by pause"
                    if interaction else "post-swipe confirmation cancelled by pause",
                    error_code="interaction_confirmation_cancelled"
                    if interaction else "post_swipe_cancelled",
                    command_success=True,
                    cancelled=True,
                )
            self.context.pause_event.set(); self.context.paused_at = self._wall_clock(); self._set_lifecycle("paused", "paused", "paused")
            if self._phase_before_pause in {"confirming", "interaction_confirming"}:
                self._set_action_phase_locked("paused", "paused")
            else:
                self.context.action_phase = "paused"
            if self._action_phase in {"swipe_queued", "interaction_queued"}:
                self._action_cancel_event.set()
                interaction = bool(self._active_feed_interaction)
                suspended_terminal = self._record_feed_action_result_locked(
                    False,
                    "cancelled",
                    "interaction was cancelled before dispatch"
                    if interaction else "swipe was cancelled before dispatch",
                    error_code="interaction_cancelled_before_dispatch"
                    if interaction else "swipe_cancelled_before_dispatch",
                    cancelled=True,
                )
            if self._recovery_future is not None:
                self._recovery_cancel_event.set()
                if not self._recovery_future.running():
                    self._recovery_future.cancel()
            if self._comment_scroll_future is not None:
                self._comment_scroll_cancel_event.set()
                if not self._comment_scroll_future.running():
                    self._comment_scroll_future.cancel()
            if (
                self._comment_business_future is not None
                or self._comment_browse_session.get("comment_business_busy")
            ):
                self._comment_business_cancel_event.set()
                if (
                    self._comment_business_future is not None
                    and not self._comment_business_future.running()
                ):
                    self._comment_business_future.cancel()
                    self._comment_business_future = None
                self._comment_business_submission = None
                business_kind = str(
                    self._comment_browse_session.get("comment_business_kind") or ""
                )
                result_key = (
                    "comment_like_result"
                    if business_kind == "like"
                    else "comment_post_result"
                )
                self._comment_browse_session[result_key] = "cancelled:pause"
                self._comment_browse_session["comment_business_busy"] = False
                self._comment_browse_session["comment_business_kind"] = ""
                self._comment_browse_session["comment_last_tick"] = self._monotonic_clock()
            self._invalidate_observation_locked("worker_paused")
        self._signal_worker()
        self._wait_observation_idle()
        with self._lock:
            self._publish_heartbeat()
            result = self._result("worker_paused", True, "paused", "Worker 已暂停")
            if suspended_terminal is not None:
                self.context.last_action_result = suspended_terminal.to_dict()
            return result

    def resume(self) -> DeviceActionResult:
        with self._lock:
            if self.context.lifecycle_state == "stopped": return self._result("worker_resumed", False, "stopped", "worker already stopped", "worker_stopped")
            if (
                self.context.recovery_stop_reason == "resume_pending_action_timeout"
                and self._suspended_action_future is not None
            ):
                return self._result(
                    "worker_resumed",
                    True,
                    "waiting_manual",
                    "旧动作仍未结束，请停止任务后重新启动",
                )
            if not self.context.pause_event.is_set() and not self.context.waiting_manual: return self._result("worker_resumed", True, self.context.lifecycle_state, "worker already ready")
            self._resume_suspension = {
                "phase": self.context.suspended_action_phase,
                "reason": self.context.suspension_reason,
                "command_was_sent": self.context.suspended_command_was_sent,
                "dwell_planned_seconds": self.context.suspended_dwell_planned_seconds,
                "dwell_elapsed_seconds": self.context.suspended_dwell_elapsed_seconds,
                "dwell_remaining_seconds": self.context.suspended_dwell_remaining_seconds,
                "dwell_planned_ms": self.context.suspended_dwell_planned_ms,
                "dwell_elapsed_ms": self.context.suspended_dwell_elapsed_ms,
                "dwell_remaining_ms": self.context.suspended_dwell_remaining_ms,
                "dwell_source": self.context.suspended_dwell_source,
                "page_family": self.context.suspended_page_family,
                "action_binding_method": self.context.suspended_action_binding_method,
                "action_binding_value": self.context.suspended_action_binding_value,
                "action_operation_id": self.context.suspended_action_operation_id,
                "confirmation_method": self.context.suspended_confirmation_method,
            }
            self._discard_suspended_action_locked()
            if (
                self._comment_browse_session.get("active")
                and self._suspended_action_future is None
            ):
                self._end_suspension_locked()
                self._invalidate_observation_locked("comment_worker_resumed")
                self._rate.reset()
                self._rate.force_full("BURST")
                self.context.current_observation_mode = self._rate.mode
                self.context.pause_event.clear()
                self.context.waiting_manual = False
                self._resume_recheck = bool(
                    self.config.observation_enabled and self._page_observer is not None
                )
                self._comment_browse_session["comment_last_tick"] = self._monotonic_clock()
                self._set_action_phase_locked(
                    "comment_resume_observe", "comment_resume_observe"
                )
                self.context.next_observe_at = 0.0
                self._set_lifecycle("starting", "ready", "comment_resume_observe")
                needs_recheck = self._resume_recheck
                result_state = "rechecking" if needs_recheck else "ready"
                result_message = "正在重新完整检查评论区"
            elif self._suspended_action_future is not None:
                now = self._monotonic_clock()
                self.context.suspended_future_settle_started_monotonic = now
                self.context.suspended_future_settle_deadline_monotonic = (
                    now + self._resume_pending_action_settle_timeout_sec
                )
                self.context.suspended_future_settle_elapsed_ms = 0
                self.context.suspended_future_settle_timeout = False
                self.context.suspended_future_settle_timeout_seconds = (
                    self._resume_pending_action_settle_timeout_sec
                )
                self.context.pause_event.clear()
                self.context.waiting_manual = False
                self._set_action_phase_locked(
                    "resume_pending_action_settlement",
                    "resume_pending_action_settlement",
                )
                self._set_lifecycle(
                    "starting",
                    "ready",
                    "resume_pending_action_settlement",
                )
                needs_recheck = True
                result_state = "settling"
                result_message = "继续任务：旧动作仍在结算，任务时间保持冻结"
            else:
                needs_recheck = self._prepare_resume_reobserve_locked()
                result_state = "rechecking" if needs_recheck else "ready"
                result_message = "正在重新完整检查页面" if needs_recheck else "worker ready"
            self._publish_heartbeat()
        self._signal_worker()
        with self._lock:
            return self._result(
                "worker_resumed",
                True,
                result_state,
                result_message,
            )

    def stop(self, timeout: float = 2.0) -> DeviceActionResult:
        pending_atomic_action = False
        with self._lock:
            if self.context.lifecycle_state == "stopped": return self._result("worker_stopped", True, "stopped", "worker already stopped")
            pending_atomic_action = bool(
                (self._action_future is not None and self._action_future.running())
                or (
                    self._suspended_action_future is not None
                    and not self._suspended_action_future.done()
                )
                or (
                    self._comment_business_future is not None
                    and self._comment_business_future.running()
                )
                or self.context.command_was_sent
            )
            if self._action_phase in {"confirming", "interaction_confirming"}:
                interaction = bool(self._active_feed_interaction)
                self._record_feed_action_result_locked(
                    False,
                    "cancelled",
                    "interaction confirmation cancelled by stop"
                    if interaction else "post-swipe confirmation cancelled by stop",
                    error_code="interaction_confirmation_cancelled"
                    if interaction else "post_swipe_cancelled",
                    command_success=True,
                    cancelled=True,
                )
            self._set_lifecycle("stopping", "stopped", "stopping"); self.context.stop_event.set(); self.context.pause_event.clear(); self.context.task_generation += 1
            self._clear_destination_handoff_locked()
            self._clear_caption_recheck_locked()
            self._action_cancel_event.set()
            self._recovery_cancel_event.set()
            self._comment_scroll_cancel_event.set()
            self._comment_business_cancel_event.set()
            if self._recovery_future is not None and not self._recovery_future.running():
                self._recovery_future.cancel()
            if self._action_future and not self._action_future.running():
                self._action_future.cancel()
            if self._comment_scroll_future is not None and not self._comment_scroll_future.running():
                self._comment_scroll_future.cancel()
            if self._comment_business_future is not None and not self._comment_business_future.running():
                self._comment_business_future.cancel()
            self._invalidate_observation_locked("worker_stopped")
            thread = self._thread
        self._signal_worker()
        self._wait_observation_idle(min(1.0, max(0.0, timeout)))
        if thread and thread is not threading.current_thread(): thread.join(max(0.0, timeout))
        finish_text_input = getattr(self._scroll_controller, "finish_text_input", None)
        if callable(finish_text_input):
            finish_text_input(self.state.serial)
        with self._lock:
            if thread and thread.is_alive():
                self.context.last_error = "stop_timeout"; self._set_lifecycle("failed", "stopped", "stop_timeout")
                self.context.last_historical_error = self.context.last_error
                self._publish_heartbeat(); return self._result("worker_failed", False, "failed", "Worker stop timeout", "stop_timeout")
            self.context.stopped_at = self._wall_clock(); self._set_lifecycle("stopped", "stopped", "stopped")
            self.context.last_error = None; self.state.last_error = None
            self.context.waiting_manual = False
            self.context.action_operation_id = ""
            self.context.recovery_count = self.context.recovery_attempt_count = 0
            self.context.recovery_budget_remaining = 2
            self.context.same_page_streak = 0
            self.context.last_recovery_signature = ""
            self.context.recovery_action = "wait_manual"
            self.context.recovery_stop_reason = ""
            self._resume_recheck = False
            self._pending_swipe_plan = None
            self._pending_plan_lease = None
            self._pending_gesture_token = None
            self._pending_scroll_callback = None
            self._pending_completion_notice = None
            self._action_submission = None
            self._action_future = None
            self._suspended_action_future = None
            self._completion_notices.clear()
            self._recovery_future = None
            self._recovery_submission = None
            self._recovery_notice = None
            self._comment_scroll_future = None
            self._comment_scroll_submission = None
            self._comment_business_future = None
            self._comment_business_submission = None
            self._comment_browse_session = {}
            self._transient_feed_overlay_recovery_active = False
            self._transition_before_observation = None
            self._transition_stable_candidate = None
            self._scheduled_interaction_lifecycle_index = -1
            self._scheduled_feed_interaction = ""
            self._active_feed_interaction = ""
            self._feed_interaction_plan = {}
            self._feed_interaction_history.clear()
            self._latest_full_binding = {}
            self._resume_suspension = {}
            self._session_deadline = 0.0
            self._confirmation_deadline = 0.0
            self.context.session_deadline_at = None
            self.context.session_remaining_seconds = 0.0
            self.context.dwell_planned_seconds = 0.0
            self.context.dwell_elapsed_seconds = 0.0
            self.context.dwell_remaining_seconds = 0.0
            self.context.dwell_planned_ms = 0
            self.context.dwell_elapsed_ms = 0
            self.context.dwell_remaining_ms = 0
            self.context.dwell_deadline_monotonic = 0.0
            self.context.dwell_source = ""
            self.context.dwell_started_at = None
            self.context.current_action_binding_method = ""
            self.context.current_action_binding_value = ""
            self.context.command_was_sent = False
            self._clear_suspension_snapshot_locked()
            self.context.suspended_future_settle_started_monotonic = 0.0
            self.context.suspended_future_settle_deadline_monotonic = 0.0
            self.context.suspended_future_settle_elapsed_ms = 0
            self.context.suspended_future_settle_timeout = False
            self.context.suspended_future_settle_timeout_seconds = 0.0
            self.context.safe_gesture_diagnostics["safe_retry_count"] = 0
            self._action_timing = {}
            self.state.stopped, self.state.stop_reason, self.state.stop_stage = True, "requested", "device_worker"
            self._publish_heartbeat()
            message = (
                "Worker 已停止；底层原子ADB可能已在停止前发送"
                if pending_atomic_action
                else "Worker 已停止"
            )
            return self._result("worker_stopped", True, "stopped", message)

    def _signal_worker(self) -> None:
        """Wake the Worker without an Event.clear race or callback-side state mutation."""
        with self._action_wakeup_condition:
            self._wakeup_sequence += 1
            self._action_wakeup_condition.notify_all()

    def _enqueue_completion_notice(self, notice: _ActionCompletionNotice) -> None:
        if self.context.stop_event.is_set():
            return
        with self._action_wakeup_condition:
            self._completion_notices.append(notice)
            self._wakeup_sequence += 1
            self._action_wakeup_condition.notify_all()

    def _enqueue_recovery_notice(
        self,
        future: Future,
        submission: tuple[str, int, int, str, str],
    ) -> None:
        with self._action_wakeup_condition:
            if self.context.stop_event.is_set():
                return
            self._recovery_notice = (future, submission)
            self._wakeup_sequence += 1
            self._action_wakeup_condition.notify_all()

    def _wait_for_worker_wakeup(self, sequence: int, timeout: float) -> int:
        with self._action_wakeup_condition:
            if not self.context.stop_event.is_set() and self._wakeup_sequence == sequence:
                self._action_wakeup_condition.wait(timeout)
            return self._wakeup_sequence

    def _remember_completion_notice_token_locked(self, token: tuple[int, str, str, int]) -> None:
        if len(self._completion_notice_tokens) == self._completion_notice_tokens.maxlen:
            expired = self._completion_notice_tokens.popleft()
            self._completion_notice_token_set.discard(expired)
        self._completion_notice_tokens.append(token)
        self._completion_notice_token_set.add(token)

    def _drain_completion_notices_locked(self) -> None:
        with self._action_wakeup_condition:
            notices = list(self._completion_notices)
            self._completion_notices.clear()
            self.context.wakeup_sequence = self._wakeup_sequence
        for notice in notices:
            token = (id(notice.future), notice.operation_id, notice.worker_instance_id, notice.task_generation)
            if token in self._completion_notice_token_set:
                self.context.completion_notice_duplicate_count += 1
                continue
            self._remember_completion_notice_token_locked(token)
            if notice.future is not self._action_future:
                self.context.completion_notice_stale_count += 1
                continue
            if (notice.operation_id, notice.worker_instance_id, notice.task_generation) != self._action_submission:
                self.context.completion_notice_stale_count += 1
                continue
            if self._pending_completion_notice is not None:
                self.context.completion_notice_duplicate_count += 1
                continue
            self._pending_completion_notice = notice

    def _stop_recovery_locked(self, reason: str) -> None:
        self._begin_suspension_locked(reason)
        self.context.recovery_action = "wait_manual"
        self.context.recovery_stop_reason = reason
        self.context.waiting_manual = True
        self.context.paused_at = self._wall_clock()
        self.context.pause_event.set()
        self._set_lifecycle("waiting_manual", "paused", "waiting_manual")

    def _emit_recovery_event_locked(self, stage: str, message: str) -> None:
        stage = str(stage or "")
        message = str(message or "")
        if (
            stage == self.context.recovery_event_stage
            and message == self.context.recovery_event_message
        ):
            return
        self.context.recovery_event_sequence += 1
        self.context.recovery_event_stage = stage
        self.context.recovery_event_message = message
        self.context.updated_at = self._wall_clock()

    def _start_recoverable_wait_locked(
        self,
        *,
        kind: str,
        stage: str,
        continuity_key: str,
        message: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = self._monotonic_clock()
        current = self.context.recoverable_task_context
        same_stage = bool(
            current
            and current.get("kind") == kind
            and current.get("stage") == stage
            and current.get("continuity_key") == continuity_key
        )
        if same_stage:
            return current
        deadline = now + max(.1, float(self.config.recoverable_stage_window_sec))
        if self._session_deadline:
            deadline = min(deadline, self._session_deadline)
        context = {
            "kind": str(kind),
            "stage": str(stage),
            "continuity_key": str(continuity_key),
            "started_monotonic": now,
            "deadline_monotonic": deadline,
            "message": str(message),
        }
        if metadata:
            context.update(dict(metadata))
        self.context.recoverable_task_context = context
        self.context.recovery_action = "wait_then_recover"
        self._confirmation_deadline = 0.0
        self._emit_recovery_event_locked(stage, message)
        # Lightweight probes may continue, but one decisive Full is enough at the
        # absolute deadline. Observation generations/revisions never reset it.
        self.context.next_observe_at = now + max(
            .05, float(self.config.foreground_fast_interval_sec)
        )
        self._rate.next_full_at = deadline
        return context

    def _recoverable_wait_due_locked(self, kind: str | None = None) -> bool:
        context = self.context.recoverable_task_context
        return bool(
            context
            and (kind is None or context.get("kind") == kind)
            and self._monotonic_clock()
            >= float(context.get("deadline_monotonic") or float("inf"))
        )

    def _clear_recoverable_wait_locked(self, *, emit_stage: str = "", message: str = "") -> None:
        self.context.recoverable_task_context = {}
        if emit_stage:
            self._emit_recovery_event_locked(emit_stage, message)

    def _abandon_item_for_app_recovery_locked(self) -> None:
        self._finish_comment_text_input_locked()
        self._comment_browse_session = {}
        self._feed_interaction_plan = {}
        self._scheduled_feed_interaction = ""
        self._active_feed_interaction = ""
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._pending_gesture_token = None
        self._pending_plan_lease = None
        self._transition_before_observation = None
        self._transition_stable_candidate = None
        self._latest_full_binding = {}
        self._clear_caption_recheck_locked()
        self._clear_destination_handoff_locked()
        self.context.current_video_signature = ""
        self.context.current_video_signature_full = ""
        self.context.current_video_identity_signature = ""
        self.context.current_action_binding_method = ""
        self.context.current_action_binding_value = ""
        self._last_item_feedback_lifecycle_index = -1

    def _start_swipe_command_wait_locked(
        self,
        error_code: str,
        message: str,
    ) -> None:
        binding_method = str(self.context.current_action_binding_method or "")
        binding_value = str(self.context.current_action_binding_value or "")
        continuity = str(
            self.context.action_operation_id
            or f"{self.worker_instance_id}:{self.context.task_generation}:swipe_command"
        )
        self._pending_gesture_token = None
        if self._pending_plan_lease is not None:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = error_code
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._record_feed_action_result_locked(
            False,
            "failed",
            message,
            error_code=error_code,
        )
        abandoned = self._abandon_feed_interaction_plan_locked(
            "abandoned_swipe_command_failed"
        )
        self._transition_before_observation = None
        self._transition_stable_candidate = None
        self.context.command_was_sent = False
        self.context.last_historical_error = f"{error_code}: {message}"[:400]
        self.context.last_error = None
        self.state.last_error = None
        self.context.waiting_manual = False
        self.context.pause_event.clear()
        self._start_recoverable_wait_locked(
            kind="swipe_command",
            stage="swipe_command_wait",
            continuity_key=continuity,
            message="推荐页滑动命令失败，等待8秒确认页面后自动恢复",
            metadata={
                "binding_method": binding_method,
                "binding_value": binding_value,
                "failure_code": str(error_code),
                "abandoned_interaction_plan": abandoned,
            },
        )
        self._set_interaction_scope_none_locked("swipe_command_recovery")
        self._set_action_phase_locked("pre_swipe_observe", "swipe_command_wait")

    def _is_hard_app_recovery_failure(self, result: Any) -> bool:
        evidence = " ".join(
            str(getattr(result, name, "") or "")
            for name in ("state", "message", "stderr", "stdout", "error", "reason")
        )
        evidence = f"{evidence} {result}".lower()
        return any(marker in evidence for marker in (
            "device_offline", "device offline", "offline", "unauthorized",
            "disconnected", "other_app", "other app", "risk_control",
            "captcha", "password", "payment", "login", "permission",
        ))

    def _enter_app_recovery_cooldown_locked(
        self,
        reason: str,
        message: str,
        *,
        submit_failure_count: int = 0,
    ) -> None:
        now = self._monotonic_clock()
        cooldown_until = float(self.context.app_recovery_cooldown_until or 0.0)
        if cooldown_until <= now:
            cooldown_until = now + max(
                30.0, float(self.config.app_recovery_cooldown_sec)
            )
            self.context.app_recovery_cooldown_until = cooldown_until
        self.context.recovery_action = "app_recovery_cooldown"
        self._set_action_phase_locked(
            "app_recovery_cooldown", "app_recovery_cooldown"
        )
        self.context.next_observe_at = float("inf")
        self.context.recoverable_task_context = {
            "kind": "app_recovery",
            "stage": "app_recovery_cooldown",
            "continuity_key": str(reason),
            "started_monotonic": now,
            "deadline_monotonic": cooldown_until,
            "message": str(message),
            "submit_failure_count": max(0, int(submit_failure_count)),
        }
        self._emit_recovery_event_locked("app_recovery_cooldown", message)

    def _isolate_after_app_budget_locked(self, reason: str) -> None:
        self.context.app_recovery_isolated = True
        self.context.app_recovery_budget_remaining = 0
        self.context.recovery_action = "isolate_serial_until_task_deadline"
        self._set_action_phase_locked("app_recovery_isolated", "app_recovery_isolated")
        self.context.next_observe_at = float("inf")
        self._emit_recovery_event_locked(
            "app_recovery_isolated",
            "应用恢复预算已用尽，仅隔离当前设备到任务截止，不进入人工等待",
        )
        self.context.recoverable_task_context = {
            "kind": "app_recovery",
            "stage": "app_recovery_isolated",
            "continuity_key": str(reason),
            "started_monotonic": self._monotonic_clock(),
            "deadline_monotonic": self._session_deadline,
            "message": self.context.recovery_event_message,
        }

    def _queue_app_recovery_locked(self, reason: str) -> bool:
        if self._recovery_future is not None or self.context.app_recovery_isolated:
            return False
        now = self._monotonic_clock()
        if self._session_deadline and now >= self._session_deadline:
            self._complete_action_session_locked("runtime_expired")
            return False
        maximum = max(0, int(self.config.app_recovery_max_attempts_per_task))
        attempts = int(self.context.app_recovery_attempt_count)
        if attempts >= maximum:
            self._isolate_after_app_budget_locked(reason)
            return False
        cooldown_until = float(self.context.app_recovery_cooldown_until or 0.0)
        if now < cooldown_until:
            current = self.context.recoverable_task_context
            self._enter_app_recovery_cooldown_locked(
                reason,
                "应用恢复处于30秒冷却，冷却后自动继续",
                submit_failure_count=int(current.get("submit_failure_count") or 0),
            )
            return False
        if self._action_resource is None or self._app_recovery_executor is None:
            self._isolate_after_app_budget_locked("app_recovery_executor_unavailable")
            return False
        current = self.context.recoverable_task_context
        previous_submit_failures = (
            int(current.get("submit_failure_count") or 0)
            if current.get("kind") == "app_recovery"
            and current.get("continuity_key") == str(reason)
            else 0
        )
        submission = (
            self.worker_instance_id,
            self.context.task_generation,
            self.context.observation_generation,
            str(reason),
            "app_recovery",
        )
        self._recovery_cancel_event = threading.Event()
        try:
            future = self._action_resource.submit(
                self.state.serial,
                AdbPriority.WORKER,
                lambda: self._app_recovery_executor.recover_douyin(
                    self.state.serial, self._recovery_cancel_event
                ),
                self._recovery_cancel_event,
            )
        except (ResourceQueueFull, RuntimeError) as exc:
            submit_failures = previous_submit_failures + 1
            if submit_failures >= max(1, maximum):
                self._isolate_after_app_budget_locked(
                    f"app_recovery_submit_failed:{type(exc).__name__}"
                )
            else:
                self._abandon_item_for_app_recovery_locked()
                self._enter_app_recovery_cooldown_locked(
                    reason,
                    "应用恢复资源繁忙，进入30秒冷却后自动重试",
                    submit_failure_count=submit_failures,
                )
            return False
        attempts += 1
        cooldown = max(30.0, float(self.config.app_recovery_cooldown_sec))
        self.context.app_recovery_attempt_count = attempts
        self.context.app_recovery_budget_remaining = max(0, maximum - attempts)
        self.context.app_recovery_cooldown_until = now + cooldown
        self._abandon_item_for_app_recovery_locked()
        self._recovery_future = future
        self._recovery_submission = submission
        self._recovery_notice = None
        self.context.recovery_action = "app_recovery"
        self._set_action_phase_locked("app_recovery_queued", "app_recovery_queued")
        message = f"推荐页持续异常，执行应用恢复 {attempts}/{maximum}"
        self.context.recoverable_task_context = {
            "kind": "app_recovery",
            "stage": "app_recovery_queued",
            "continuity_key": str(reason),
            "started_monotonic": now,
            "deadline_monotonic": self._session_deadline,
            "message": message,
            "attempt": attempts,
            "budget_remaining": self.context.app_recovery_budget_remaining,
        }
        self._emit_recovery_event_locked("app_recovery_queued", message)
        self.context.next_observe_at = float("inf")
        future.add_done_callback(
            lambda done, token=submission: self._enqueue_recovery_notice(done, token)
        )
        return True

    def _queue_recovery_locked(
        self,
        observation: PageObservationResult,
        *,
        purpose: str = _RECOVERY_PURPOSE_UNEXPECTED_PAGE,
    ) -> bool:
        if self._recovery_future is not None:
            return True
        recoverable = self.context.recoverable_task_context
        if (
            recoverable.get("kind") == "app_recovery"
            and recoverable.get("stage") in {
                "app_recovery_cooldown", "app_recovery_isolated",
            }
        ):
            self._queue_app_recovery_locked(
                str(recoverable.get("continuity_key") or "app_recovery_retry")
            )
            return False
        if (
            not observation.safe_back_supported
            or observation.page_family != "recoverable_child"
            or self._action_resource is None
            or self._recovery_action_executor is None
        ):
            self._stop_recovery_locked("recovery_executor_unavailable")
            return False
        signature = str(observation.content_structure_fingerprint or observation.raw_page_type or "")
        submission = (
            self.worker_instance_id,
            self.context.task_generation,
            self.context.observation_generation,
            signature,
            purpose,
        )
        self._recovery_cancel_event = threading.Event()
        try:
            future = self._action_resource.submit(
                self.state.serial,
                AdbPriority.WORKER,
                lambda: self._recovery_action_executor.back_once(self.state.serial),
                self._recovery_cancel_event,
            )
        except (ResourceQueueFull, RuntimeError) as exc:
            self._abandon_item_for_app_recovery_locked()
            self._queue_app_recovery_locked(
                f"recovery_queue_failed:{type(exc).__name__}"
            )
            return False
        self._recovery_future = future
        self._recovery_submission = submission
        self._recovery_notice = None
        self.context.recovery_action = "back_once"
        self.context.current_action = "recovery_back_queued"
        self.context.next_observe_at = float("inf")
        future.add_done_callback(
            lambda done, token=submission: self._enqueue_recovery_notice(done, token)
        )
        return True

    def _poll_recovery_future_locked(self) -> None:
        future = self._recovery_future
        notice = self._recovery_notice
        if future is None or not future.done() or notice is None:
            return
        expected_submission = self._recovery_submission
        self._recovery_future = None
        self._recovery_submission = None
        self._recovery_notice = None
        noticed_future, submission = notice
        stale = bool(
            noticed_future is not future
            or submission != expected_submission
            or submission[:3] != (
                self.worker_instance_id,
                self.context.task_generation,
                self.context.observation_generation,
            )
            or self.context.stop_event.is_set()
            or self.context.pause_event.is_set()
            or (self._instance_validator is not None and not self._instance_validator(self.state.serial, self.worker_instance_id))
        )
        # Queue time cannot replace the spacing between actual recovery attempts.
        # A paused observation may reject the result while retaining its cooldown cost.
        if (
            noticed_future is future
            and submission == expected_submission
            and submission[:2] == (self.worker_instance_id, self.context.task_generation)
            and submission[4] == "app_recovery"
            and not future.cancelled()
        ):
            self.context.app_recovery_cooldown_until = max(
                float(self.context.app_recovery_cooldown_until or 0.0),
                self._monotonic_clock() + max(30.0, float(self.config.app_recovery_cooldown_sec)),
            )
        if stale:
            return
        try:
            result = future.result()
        except Exception as exc:
            if expected_submission and expected_submission[4] == "app_recovery":
                if self._is_hard_app_recovery_failure(exc):
                    self._stop_recovery_locked("app_recovery_hard_risk")
                elif self.context.app_recovery_budget_remaining <= 0:
                    self._isolate_after_app_budget_locked(
                        f"app_recovery_failed:{type(exc).__name__}"
                    )
                else:
                    self._enter_app_recovery_cooldown_locked(
                        expected_submission[3],
                        "应用恢复失败，进入30秒冷却后自动重试",
                    )
                return
            if self._is_hard_app_recovery_failure(exc):
                self._stop_recovery_locked(
                    f"recovery_back_failed:{type(exc).__name__}"
                )
            else:
                self._abandon_item_for_app_recovery_locked()
                self._queue_app_recovery_locked(
                    f"recovery_back_failed:{type(exc).__name__}"
                )
            return
        purpose = submission[4]
        if purpose == "app_recovery":
            if bool(getattr(result, "success", False)):
                self.context.recovery_count += 1
                self.context.same_page_streak = 0
                self.context.recovery_action = "bootstrap_full_reobserve"
                self.context.recovery_stop_reason = ""
                self.context.page_fresh = False
                self.context.page_ready = False
                self._invalidate_observation_locked("app_recovery_completed")
                self._rate.reset()
                self._rate.force_full("BOOTSTRAP")
                self.context.current_observation_mode = self._rate.mode
                self.context.next_observe_at = 0.0
                self._clear_recoverable_wait_locked(
                    emit_stage="app_recovery_succeeded",
                    message="应用恢复完成，从全新推荐页重新观察并生成新计划",
                )
                self._set_action_phase_locked("observation", "app_recovery_bootstrap")
                return
            if self._is_hard_app_recovery_failure(result):
                self._stop_recovery_locked("app_recovery_hard_risk")
                return
            if self.context.app_recovery_budget_remaining <= 0:
                self._isolate_after_app_budget_locked("app_recovery_failed")
            else:
                self._enter_app_recovery_cooldown_locked(
                    submission[3],
                    "应用恢复失败，进入30秒冷却后自动重试",
                )
            return
        if int(getattr(result, "returncode", 1) or 0) != 0:
            if self._is_hard_app_recovery_failure(result):
                self._stop_recovery_locked(
                    f"recovery_back_return_code:{getattr(result, 'returncode', 'unknown')}"
                )
            else:
                self._abandon_item_for_app_recovery_locked()
                self._queue_app_recovery_locked(
                    f"recovery_back_return_code:{getattr(result, 'returncode', 'unknown')}"
                )
            return
        signature = submission[3]
        if purpose != _RECOVERY_PURPOSE_OWNED_COMMENT_EXIT:
            self.context.recovery_count += 1
            self.context.recovery_attempt_count += 1
            self.context.recovery_budget_remaining = max(0, 2 - self.context.recovery_attempt_count)
            self.context.last_recovery_signature = signature
        self.context.same_page_streak = 0
        self.context.recovery_action = "full_reobserve"
        self.context.recovery_stop_reason = ""
        self.context.page_fresh = False
        self.context.page_ready = False
        self._invalidate_observation_locked("recovery_back_completed")
        self._rate.reset()
        self._rate.force_full("BURST")
        self.context.current_observation_mode = self._rate.mode
        self.context.next_observe_at = 0.0
        if self.config.action_enabled:
            if (
                self._comment_browse_session.get("active")
                and self._action_phase == "comment_back_queued"
            ):
                self._set_action_phase_locked(
                    "comment_return_observe", "comment_return_observe"
                )
            else:
                self._set_action_phase_locked("pre_swipe_observe", "recovery_full_reobserve")

    def _run(self) -> None:
        interval = max(0.05, min(float(self.config.heartbeat_interval_sec or 1.0), float(self.config.foreground_fast_interval_sec or 1.0)))
        if self.config.action_enabled:
            interval = max(0.05, min(interval, float(self.config.action_poll_interval_sec or .2)))
        wakeup_sequence = 0
        while not self.context.stop_event.is_set():
            wakeup_sequence = self._wait_for_worker_wakeup(wakeup_sequence, interval)
            if self.context.stop_event.is_set():
                break
            with self._lock:
                now = self._monotonic_clock()
                self._update_action_resource_diagnostics_locked()
                self._poll_recovery_future_locked()
                if self.config.action_enabled:
                    self._drain_completion_notices_locked()
                    if not self.context.pause_event.is_set() and not self.context.waiting_manual:
                        self._poll_action_future_locked()
                if self.context.waiting_manual:
                    waiting_action = (
                        "resume_pending_action_timeout"
                        if self.context.recovery_stop_reason == "resume_pending_action_timeout"
                        else "waiting_manual"
                    )
                    self._set_lifecycle("waiting_manual", "paused", waiting_action)
                    self.context.action_phase = "waiting_manual"
                    self._publish_heartbeat()
                    continue
                if self.context.pause_event.is_set():
                    self._set_lifecycle("paused", "paused", "paused")
                    self.context.action_phase = "paused"
                    self._publish_heartbeat()
                    continue
                if self.config.action_enabled:
                    suspended_future = self._suspended_action_future
                    if suspended_future is not None:
                        settle_started = float(
                            self.context.suspended_future_settle_started_monotonic or now
                        )
                        self.context.suspended_future_settle_elapsed_ms = max(
                            0,
                            int((now - settle_started) * 1000),
                        )
                        if not suspended_future.done():
                            deadline = float(
                                self.context.suspended_future_settle_deadline_monotonic or 0.0
                            )
                            if deadline and now >= deadline:
                                self.context.suspended_future_settle_timeout = True
                                self.context.waiting_manual = True
                                self.context.recovery_stop_reason = "resume_pending_action_timeout"
                                self._set_action_phase_locked(
                                    "waiting_manual",
                                    "resume_pending_action_timeout",
                                )
                                self._set_lifecycle(
                                    "waiting_manual",
                                    "paused",
                                    "resume_pending_action_timeout",
                                )
                            self._publish_heartbeat()
                            continue
                        try:
                            suspended_future.result()
                        except Exception:
                            pass
                        self._suspended_action_future = None
                        self.context.suspended_future_settle_deadline_monotonic = 0.0
                        self.context.suspended_future_settle_timeout = False
                        self._prepare_resume_reobserve_locked()
                    self.context.session_remaining_seconds = max(0.0, self._session_deadline - now) if self._session_deadline else 0.0
                    if self._recovery_future is None and self._session_deadline and now >= self._session_deadline and self._action_phase not in {"swipe_queued", "swiping", "confirming", "interaction_queued", "interacting", "interaction_confirming"}:
                        self._complete_action_session_locked("runtime_expired")
                        self._publish_heartbeat()
                        return
                    self._tick_action_locked(now)
                    if self._action_phase == "completed":
                        self._publish_heartbeat()
                        return
                if self.context.lifecycle_state != "failed":
                    self._set_lifecycle("ready", "ready", self.context.current_action if self.config.action_enabled else "waiting_business_action")
                should_observe = bool(self._page_observer and self.config.observation_enabled and time.monotonic() >= self.context.next_observe_at)
                if (
                    self._recovery_future is not None
                    or self._comment_scroll_future is not None
                    or self._comment_business_future is not None
                ):
                    should_observe = False
                if should_observe and self._action_phase in {"swipe_queued", "swiping", "interaction_queued", "interacting"} and self._action_future:
                    self.context.pending_action_observation_suppressed_count += 1
                    should_observe = False
                instance_id = self.worker_instance_id
                if not should_observe:
                    self._publish_heartbeat()
                    continue
            self.context.next_observe_at = time.monotonic() + max(0.05, float(self.config.foreground_fast_interval_sec or interval))
            token_aware = bool(getattr(self._page_observer, "supports_observation_tokens", False))
            invalid_baseline = self.context.current_page in {"", "desktop", "other_app", "unknown", "ambiguous", "loading", "risk_page", "not_checked"}
            needs_baseline = self._rate.mode == "BOOTSTRAP" or not self._rate.last_full_at or not self.context.page_fresh or invalid_baseline
            action_force_full = self.config.action_enabled and self._action_phase in {
                "pre_swipe_observe", "confirming", "interaction_confirming",
                "comment_scroll_observe", "comment_scroll_confirm",
                "comment_exit_observe", "comment_return_observe", "comment_resume_observe",
                "comment_like_confirm", "comment_post_input_confirm",
                "comment_post_input_settle", "comment_post_send_confirm",
            }
            full_observe = (action_force_full or needs_baseline or self.context.page_change_confirmation_pending or self._rate.should_full_observe()) if token_aware else True
            recoverable = self.context.recoverable_task_context
            if (
                token_aware
                and recoverable
                and self._monotonic_clock()
                < float(recoverable.get("deadline_monotonic") or 0.0)
                and not self.context.page_change_confirmation_pending
                and recoverable.get("stage") not in {
                    "app_recovery_queued", "app_recovery_cooldown",
                    "app_recovery_isolated",
                }
            ):
                full_observe = False
            full_verify = self._rate.should_full_verify() if token_aware else False
            self._observe_once(instance_id, full_observe=full_observe, full_verify=full_verify)

    def _observe_once(self, instance_id: str, *, full_observe: bool = True, full_verify: bool = False) -> None:
        with self._lock:
            request_id = uuid4().hex
            generation = self.context.observation_generation
            lifecycle = self.context.lifecycle_state
            action_phase = self._action_phase
            action_operation_id = self.context.action_operation_id
            action_task_generation = self.context.task_generation
            current_stable_feed_context = bool(
                self.context.page_fresh
                and self.context.page_ready
                and self.context.foreground_known
                and self.context.foreground_ok
                and self.context.page_family in {"feed_video", "feed_interstitial"}
                and self.context.vertical_feed_container_present
                and self.context.bottom_feed_navigation_present
                and not self.context.blocking_overlay_present
                and not self.context.editable_field_present
                and not self.context.risk_control_present
                and self.context.safe_swipe_supported
            )
            previous_stable_feed_context = bool(
                current_stable_feed_context
                or (full_observe and self._pending_quick_stable_feed_context)
            )
            transient_feed_overlay_recovery_active = self._transient_feed_overlay_recovery_active
            action_post_swipe = bool(
                action_phase in {"confirming", "interaction_confirming"}
                and action_operation_id
            )
            feed_swipe_transition_context = bool(
                action_phase == "confirming"
                and action_operation_id
                and self.context.command_was_sent
                and self._action_timing.get("command_success_completed")
            )
            last_action_result = (
                self.context.action_result_history[-1]
                if self.context.action_result_history
                else {}
            )
            current_action_binding = self._current_action_binding_locked()
            item_feedback_terminal = bool(
                str(last_action_result.get("action") or "") in {
                    "like_double_tap", "favorite_tap", "like", "favorite",
                }
                and str(last_action_result.get("state") or "")
                in {"interaction_confirming", "command_success", "confirmed"}
                and not bool(last_action_result.get("cancelled"))
                and not bool(last_action_result.get("stale_result_rejected"))
                and bool(action_operation_id)
                and str(last_action_result.get("operation_id") or "")
                == action_operation_id
                and int(last_action_result.get("task_generation") or 0)
                == self.context.task_generation
                and self._last_item_feedback_lifecycle_index
                == self._feed_action_lifecycle_index
                and (
                    str(last_action_result.get("action_binding_method") or ""),
                    str(last_action_result.get("action_binding_value") or ""),
                )
                == current_action_binding
                and all(current_action_binding)
            )
            # Production is frozen on the safe uncompressed Full XML strategy.
            # Optional hierarchy candidates remain available only in the explicit benchmark.
            action_verify_fast_dump = False
            if action_post_swipe:
                submitted = self._monotonic_clock()
                self._action_timing["post_swipe_request_submitted"] = submitted
                if self._transition_stable_candidate is not None:
                    first_applied = self._action_timing.get(
                        "first_post_swipe_full_applied",
                        0.0,
                    )
                    if first_applied:
                        delay_ms = max(0, int(round((submitted - first_applied) * 1000)))
                        self._action_timing["stable_recheck_delay_ms"] = float(delay_ms)
                        self.context.stable_recheck_delay_ms = delay_ms
                applied = self._action_timing.get("result_applied", 0.0)
                completed = self._action_timing.get("future_completed", 0.0)
                if applied:
                    self._action_timing["worker_apply_to_post_swipe_submit_ms"] = float(max(0, int((submitted - applied) * 1000)))
                    self.context.worker_apply_to_post_swipe_submit_ms = int(self._action_timing["worker_apply_to_post_swipe_submit_ms"])
                if completed:
                    self._action_timing["future_callback_to_post_swipe_submit_ms"] = float(max(0, int((submitted - completed) * 1000)))
                    self.context.future_callback_to_post_swipe_submit_ms = int(self._action_timing["future_callback_to_post_swipe_submit_ms"])
            evidence_age = max(0.0, self._monotonic_clock() - self._action_timing.get("pre_swipe_full_completed", 0.0)) if self._action_timing.get("pre_swipe_full_completed") else float("inf")
            reuse_foreground = bool(
                action_post_swipe
                and self.context.page_fresh
                and self.context.page_ready
                and self.context.current_page == "feed"
                and self.context.foreground_known
                and self.context.foreground_ok
                and not self.context.page_change_confirmation_pending
                and not self.context.observation_diagnostics.get("session_invalidated")
                and evidence_age <= max(.1, float(self.config.post_swipe_foreground_evidence_max_age_sec))
            )
            command_completed = self._action_timing.get("command_success_completed", 0.0)
            milliseconds_since_swipe_command = (
                max(0, int((self._monotonic_clock() - command_completed) * 1000))
                if action_post_swipe and command_completed else 0
            )
            if self.context.stop_event.is_set() or self.context.pause_event.is_set() or self.context.waiting_manual:
                return
            self.context.active_observation_request_id = request_id
        fresh_full_result = False
        transient_feed_overlay_candidate = False
        transient_feed_overlay_requires_full = False
        transient_feed_overlay_authorized = False
        item_feedback_overlay_observed = False
        try:
            if getattr(self._page_observer, "supports_observation_tokens", False):
                priority = "P0" if self.context.page_change_confirmation_pending or action_post_swipe else "P1" if self._rate.mode in {"BOOTSTRAP", "BURST", "ERROR_BACKOFF"} else "P2" if self._rate.last_full_at and time.monotonic() - self._rate.last_full_at >= self.config.max_result_staleness_sec else "P3"
                baseline_valid = self.context.page_fresh and self.context.current_page not in {"", "desktop", "other_app", "unknown", "ambiguous", "loading", "risk_page", "not_checked"}
                observation = self._page_observer.observe(
                    self.state.serial, instance_id, float(self.config.observation_timeout_sec),
                    observation_request_id=request_id, observation_generation=generation,
                    full_observe=full_observe, full_verify=full_verify,
                    observation_mode=self._rate.mode, observation_priority=priority,
                    last_page_family=self.context.current_page if baseline_valid else "",
                    stable_identity=self.context.raw_page_type if baseline_valid else "",
                    action_post_swipe=action_post_swipe,
                    action_operation_id=action_operation_id,
                    action_task_generation=action_task_generation,
                    task_generation=self.context.task_generation,
                    connection_generation=self.config.connection_generation,
                    action_verify_fast_dump=action_verify_fast_dump,
                    reuse_foreground_evidence=reuse_foreground,
                    allow_memory_cache=False,
                    fresh_required=True,
                    foreground_evidence={
                        "package": self.context.foreground_package,
                        "activity": self.context.foreground_activity,
                        "known": self.context.foreground_known,
                        "ok": self.context.foreground_ok,
                        "age_seconds": evidence_age,
                        "milliseconds_since_swipe_command": milliseconds_since_swipe_command,
                    },
                )
            else:
                observation = self._page_observer.observe(self.state.serial, instance_id, float(self.config.observation_timeout_sec))
            clean_observation_result = bool(
                observation.fresh
                and not observation.transient
                and not observation.cancelled
                and not observation.timed_out
                and not observation.error_code
            )
            fresh_full_result = bool(
                full_observe
                and observation.source == "full_observe"
                and clean_observation_result
            )
            current_full_trusted_feed_base = bool(
                fresh_full_result
                and observation.page_family in {"feed_video", "feed_interstitial"}
            )
            overlay_context_authorized = bool(
                transient_feed_overlay_recovery_active
                or current_full_trusted_feed_base
                or (previous_stable_feed_context and not action_post_swipe)
            )
            transient_feed_overlay_candidate = bool(
                clean_observation_result
                and overlay_context_authorized
                and raw_page_category(observation.raw_page_type) != "known_non_feed"
                and observation.foreground_known
                and observation.foreground_ok
                and observation.page_family in {
                    "feed_video", "feed_interstitial",
                    "recoverable_child", "unknown_blocked", "risk_blocked",
                }
                and observation.vertical_feed_container_present
                and observation.bottom_feed_navigation_present
                and observation.blocking_overlay_present
                and bool(observation.content_structure_fingerprint)
            )
            transient_feed_overlay_requires_full = bool(
                transient_feed_overlay_candidate and not fresh_full_result
            )
            transient_feed_overlay_authorized = bool(
                fresh_full_result
                and transient_feed_overlay_candidate
                and observation.page_family in {
                    "feed_video", "feed_interstitial",
                    "recoverable_child", "unknown_blocked",
                }
                and not observation.editable_field_present
                and not observation.risk_control_present
                and not observation.safe_swipe_supported
                and (
                    transient_feed_overlay_recovery_active
                    or feed_swipe_transition_context
                    or action_phase == "observation"
                    or (action_phase == "dwelling" and not item_feedback_terminal)
                )
            )
            item_feedback_overlay_observed = bool(
                fresh_full_result
                and transient_feed_overlay_candidate
                and not transient_feed_overlay_authorized
                and item_feedback_terminal
                and not observation.editable_field_present
                and not observation.risk_control_present
                and not observation.safe_swipe_supported
            )
            if transient_feed_overlay_authorized:
                observation = replace(
                    observation,
                    page_family="recoverable_child",
                    ready=False,
                    safe_swipe_supported=False,
                    allow_dwell=False,
                    allow_scroll=False,
                    interaction_scope="none",
                    interaction_block_reason="transient_feed_overlay",
                    safe_back_supported=True,
                    recovery_action="back_once",
                    reason="transient_feed_overlay",
                )
            observation = _task_recoverable_comment_observation(
                observation,
                self.state.current_task_intent,
            )
            counters = self._next_observation_counters(observation)
            decision = self._policy_evaluator.decide(self.context, observation, counters=counters, thresholds=self._observation_thresholds())
        except Exception as exc:
            observation = PageObservationResult(self.state.serial, instance_id, self._wall_clock(), 0, False, False, None, None, "unknown", "unknown", error_code="observe_failed", error_message=f"{type(exc).__name__}: {exc}", result_category="error", observation_request_id=request_id, observation_generation=generation)
            counters = self._next_observation_counters(observation)
            decision = TaskRecoveryPolicy().decide(self.context, observation, counters=counters, thresholds=self._observation_thresholds())
        with self._lock:
            current = (
                self.worker_instance_id == instance_id
                and self.context.active_observation_request_id == request_id
                and self.context.observation_generation == generation
                and self.context.lifecycle_state == lifecycle
                and not self.context.stop_event.is_set()
                and not self.context.pause_event.is_set()
                and not self.context.waiting_manual
                and (not observation.observation_request_id or observation.observation_request_id == request_id)
                and (
                    observation.observation_generation == generation
                    if self.config.action_enabled
                    else observation.observation_generation in {0, generation}
                )
                and (self._instance_validator is None or self._instance_validator(self.state.serial, instance_id))
            )
            if not current:
                same_post_swipe_operation = bool(
                    action_phase == "confirming"
                    and action_operation_id
                    and self._action_phase == "confirming"
                    and self.context.action_operation_id == action_operation_id
                    and self.context.task_generation == action_task_generation
                    and self.worker_instance_id == instance_id
                    and self._action_timing.get("command_success_completed")
                    and not self.context.stop_event.is_set()
                    and not self.context.pause_event.is_set()
                    and not self.context.waiting_manual
                )
                if same_post_swipe_operation:
                    self.context.stale_action_result_count += 1
                    if self._confirmation_reobserving_locked():
                        if self.context.active_observation_request_id == request_id:
                            self.context.active_observation_request_id = ""
                        self._set_interaction_scope_none_locked("page_change_pending")
                        self._rate.force_full("BURST")
                        self.context.next_observe_at = 0.0
                        return
                    self.context.active_observation_request_id = ""
                    self._fail_action_locked(
                        "post_swipe_stale_result",
                        "stale post-swipe Full Observe result was rejected",
                        command_success=True,
                        stale_result_rejected=True,
                    )
                return
            self.context.active_observation_request_id = ""
            self.context.last_applied_observation_request_id = request_id
            if fresh_full_result and observation.diagnostic_raw_xml:
                self.context.last_full_raw_xml = observation.diagnostic_raw_xml
                self.context.last_full_raw_xml_observation_request_id = request_id
                self.context.last_full_raw_xml_generation = generation
                self.context.last_full_raw_xml_observed_at = observation.observed_at
            if fresh_full_result:
                self._pending_quick_stable_feed_context = False
            if transient_feed_overlay_requires_full:
                actual_full = observation.source == "full_observe" and observation.error_code not in {"observation_skipped", "quick_probe_timeout", "quick_probe_protocol_timeout"}
                self._rate.record(observation, full_observe=full_observe or actual_full, full_verify=full_verify)
                self._rate.force_full("BURST")
                self._transient_feed_overlay_recovery_active = True
                self.context.current_observation_mode = self._rate.mode
                self.context.page_fresh = False
                self.context.page_ready = False
                self._set_interaction_scope_none_locked("transient_feed_overlay_full_required")
                self.context.last_policy_decision = "wait"
                self.context.last_policy_reason = "transient_feed_overlay_full_required"
                self.context.current_action = "transient_feed_overlay_full_required"
                self.context.next_observe_at = 0.0
                self._publish_heartbeat()
                return
            if transient_feed_overlay_authorized:
                self._transient_feed_overlay_recovery_active = True
            elif fresh_full_result:
                self._transient_feed_overlay_recovery_active = False
            worker_apply_monotonic = self._monotonic_clock()
            if action_post_swipe:
                self._action_timing["observation_worker_applied"] = worker_apply_monotonic
                self._action_timing["observation_completed"] = float(observation.observation_completed_monotonic or worker_apply_monotonic)
                self._record_post_swipe_full_observation_locked(
                    observation,
                    worker_apply_monotonic,
                )
            actual_full = observation.source == "full_observe" and observation.error_code not in {"observation_skipped", "quick_probe_timeout", "quick_probe_protocol_timeout"}
            self._rate.record(observation, full_observe=full_observe or actual_full, full_verify=full_verify)
            if observation.error_code in {"page_change_detected", "quick_probe_uncertain", "quick_probe_timeout", "quick_probe_protocol_timeout", "session_connect_timeout", "session_connect_failed"}: self._rate.force_full("BURST")
            now_mono = time.monotonic()
            if observation.error_code == "page_change_detected":
                if observation.source == "quick_probe" and current_stable_feed_context:
                    self._pending_quick_stable_feed_context = True
                if not self.context.page_change_confirmation_pending:
                    deadline = max(.1, float(self.config.page_change_confirmation_deadline_sec))
                    self.context.page_change_detected_at = self._wall_clock()
                    self.context.page_change_detected_monotonic = now_mono
                    self.context.page_change_confirmation_deadline_monotonic = now_mono + deadline
                    self.context.page_change_confirmation_deadline_at = (datetime.now(timezone.utc) + timedelta(seconds=deadline)).isoformat(timespec="milliseconds")
                    self.context.page_change_confirmation_request_id = request_id
                self.context.page_change_confirmation_pending = True
                self.context.page_fresh = False
                self.context.interaction_scope = "none"
                self.context.interaction_block_reason = "page_change_pending"
                self.context.last_full_trigger_reason = "quick_signature_changed"
            interval_reader = getattr(self._page_observer, "recommended_stable_interval", None)
            if callable(interval_reader): self._rate.apply_stable_interval(interval_reader())
            self.context.current_observation_mode = self._rate.mode
            diagnostics = getattr(self._page_observer, "diagnostics_for_serial", None)
            if callable(diagnostics): self.context.observation_diagnostics = dict(diagnostics(self.state.serial) or {})
            if observation.foreground_known:
                self.context.foreground_known = True
                self.context.foreground_ok = observation.foreground_ok
                self.context.foreground_package = observation.foreground_package
                self.context.foreground_activity = observation.foreground_activity
                activity = str(observation.foreground_activity or "")
                invalid_pages = {"", "desktop", "other_app", "unknown", "ambiguous", "loading", "risk_page", "not_checked"}
                trusted_splash_page = (
                    self.context.page_fresh
                    and self.context.current_page not in invalid_pages
                    and bool(self.context.observation_diagnostics.get("has_full_baseline"))
                    and bool(self.context.observation_diagnostics.get("agent_session_available"))
                    and bool(self.context.observation_diagnostics.get("session_cached"))
                    and not bool(self.context.observation_diagnostics.get("session_invalidated"))
                )
                if observation.foreground_ok and (self.context.current_page in {"desktop", "other_app"} or ("SplashActivity" in activity and not trusted_splash_page)):
                    self.context.page_fresh = False; self.context.page_ready = False
                    self.context.interaction_scope = "none"
                    self.context.interaction_block_reason = "foreground_transition"
                    if "SplashActivity" in activity:
                        self.context.current_page = "loading"; self.context.raw_page_type = "foreground_transition"
            if observation.transient or observation.cancelled:
                self.context.interaction_scope = "none"
                self.context.interaction_block_reason = str(
                    observation.error_code or "observation_not_fresh"
                )
                if self.config.action_enabled:
                    self._handle_action_unconfirmed_locked(observation)
                    if self.context.waiting_manual:
                        self._publish_heartbeat()
                        return
                if self.context.page_change_confirmation_pending and now_mono >= self.context.page_change_confirmation_deadline_monotonic:
                    self.context.page_change_confirmation_deadline_missed = True
                    self.context.page_change_capacity_insufficient = bool(observation.capacity_limited or observation.capacity_insufficient)
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.last_error = None
                self.state.last_error = None
                self.context.current_action = "观察已取消" if observation.cancelled else "Quick Probe 暂时不可用" if observation.error_code in {"quick_probe_timeout", "quick_probe_cooldown"} else "页面变化，正在确认" if self.context.page_change_confirmation_pending else "容量不足，延迟确认" if observation.capacity_limited else "稳定观察" if observation.error_code == "observation_skipped" else "等待完整确认"
                if self.config.action_enabled and self._action_phase != "observation":
                    self.context.current_action = self._action_phase
                self.context.next_observe_at = time.monotonic() + max(.05, float(self.config.foreground_fast_interval_sec))
                self._publish_heartbeat()
                return
            initial_action_safe_confirmation = bool(
                self.config.action_enabled
                and action_phase == "observation"
                and self.context.dwell_item_index == 0
                and fresh_full_result
                and is_action_safe_observation(
                    observation,
                    current_generation=self.context.observation_generation,
                    page_change_pending=self.context.page_change_confirmation_pending,
                    session_invalidated=bool(
                        self.context.observation_diagnostics.get(
                            "session_invalidated"
                        )
                    ),
                    signature_confidence_threshold=(
                        self.config.action_signature_confidence_threshold
                    ),
                )
            )
            confirmed = bool(
                (fresh_full_result and transient_feed_overlay_candidate)
                or initial_action_safe_confirmation
                or is_successful_full_confirmation(observation, float(self.config.stable_confidence_threshold))
            )
            if not confirmed:
                self.context.interaction_scope = "none"
                self.context.interaction_block_reason = str(
                    observation.error_code or "full_confirmation_required"
                )
                if self.config.action_enabled:
                    self._handle_action_unconfirmed_locked(observation)
                if self.context.page_change_confirmation_pending and now_mono >= self.context.page_change_confirmation_deadline_monotonic:
                    self.context.page_change_confirmation_deadline_missed = True
                    self.context.page_change_capacity_insufficient = bool(observation.capacity_limited or observation.capacity_insufficient)
                self.context.last_observed_at = observation.observed_at
                self.context.last_observe_elapsed_ms = observation.elapsed_ms
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = "页面变化，正在确认" if self.context.page_change_confirmation_pending else decision.decision
                if self.config.action_enabled and self._action_phase != "observation":
                    self.context.current_action = self._action_phase
                self.context.last_error = (observation.error_message or observation.error_code or None) if observation.result_category == "error" or observation.timed_out else None
                if self.context.last_error:
                    self.context.last_historical_error = self.context.last_error
                self.context.consecutive_unknown_count = counters["unknown"]
                self.context.consecutive_ambiguous_count = counters["ambiguous"]
                self.context.consecutive_observe_error_count = counters["error"]
                self.context.consecutive_observe_failures = counters["error"]
                self.context.next_observe_at = time.monotonic() + max(.05, float(self.config.foreground_fast_interval_sec))
                self.state.last_error = self.context.last_error
                self._publish_heartbeat()
                return
            if self.context.page_change_confirmation_pending:
                self.context.page_change_confirmation_latency_ms = max(1, int(max(0.0, now_mono - self.context.page_change_detected_monotonic) * 1000))
                self.context.page_change_confirmation_deadline_missed = False
                self.context.page_change_confirmation_completed_at = self._wall_clock()
                self.context.last_confirmed_page = observation.page_type
                self.context.page_change_confirmation_pending = False
                self.context.page_change_capacity_insufficient = False
                self.context.page_change_confirmation_request_id = ""
                self.context.page_change_confirmation_deadline_at = None
                self.context.page_change_confirmation_deadline_monotonic = 0.0
            else:
                self.context.last_confirmed_page = observation.page_type
            owned_comment_observation = bool(
                self.config.action_enabled
                and self._allowed_owned_comment_observation_locked(observation)
            )
            if owned_comment_observation:
                decision = replace(
                    decision,
                    decision="wait",
                    reason="owned_comment_browse",
                    page_allowed=True,
                    should_wait=True,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=False,
                    requires_manual=False,
                    risk_level="normal",
                    recovery_action="wait",
                )
                observation = replace(
                    observation,
                    page_type="comment",
                    page_family="recoverable_child",
                    ready=True,
                    blocking_overlay_present=False,
                    editable_field_present=False,
                    risk_control_present=False,
                    safe_swipe_supported=False,
                    allow_dwell=False,
                    allow_scroll=False,
                    interaction_scope="none",
                    interaction_block_reason="owned_comment_browse",
                    safe_back_supported=True,
                    recovery_action="wait",
                    reason="owned_comment_browse",
                )
                self.context.last_confirmed_page = observation.page_type
            self.context.page_fresh = True
            self.context.raw_page_type = observation.raw_page_type
            self.context.live_room_subtype = observation.live_room_subtype
            self.context.current_page = observation.page_type
            self.context.page_family = effective_page_family(
                observation.raw_page_type,
                observation.page_family,
            )
            self.context.page_confidence = observation.page_confidence or observation.confidence
            self.context.vertical_feed_container_present = observation.vertical_feed_container_present
            self.context.bottom_feed_navigation_present = observation.bottom_feed_navigation_present
            self.context.blocking_overlay_present = observation.blocking_overlay_present
            self.context.editable_field_present = observation.editable_field_present
            self.context.risk_control_present = observation.risk_control_present
            self.context.safe_swipe_supported = observation.safe_swipe_supported
            self._apply_observation_interaction_scope_locked(observation)
            self.context.safe_back_supported = observation.safe_back_supported
            self.context.transition_identity_supported = observation.transition_identity_supported
            self.context.transition_fingerprint_supported = observation.transition_fingerprint_supported
            self.context.recovery_action = decision.recovery_action
            self.context.page_capability_reason = observation.reason
            self.context.content_structure_fingerprint = observation.content_structure_fingerprint
            self.context.content_structure_fingerprint_compute_ms = observation.content_structure_fingerprint_compute_ms
            self.context.classification_confidence = observation.classification_confidence
            self.context.confidence_source = observation.confidence_source
            self.context.stable_confirmation_count = self._rate.stable_count
            self.context.page_ready = observation.ready
            self.context.page_evidence_summary = observation.evidence_summary
            self.context.foreground_known = observation.foreground_known
            self.context.foreground_ok = observation.foreground_ok
            self.context.foreground_package = observation.foreground_package
            self.context.foreground_activity = observation.foreground_activity
            self.context.last_observed_at = observation.observed_at
            self.context.last_observe_elapsed_ms = observation.elapsed_ms
            self.context.last_policy_decision = decision.decision
            self.context.last_policy_reason = decision.reason
            self.context.current_action = decision.decision
            self.context.waiting_manual = decision.stop_waiting_manual
            resume_recheck = self._resume_recheck
            self.context.last_error = None
            self.context.consecutive_unknown_count = counters["unknown"]
            self.context.consecutive_ambiguous_count = counters["ambiguous"]
            self.context.consecutive_observe_error_count = counters["error"]
            self.context.consecutive_observe_failures = counters["error"]
            if (
                fresh_full_result
                and observation.page_family in {"feed_video", "feed_interstitial"}
                and observation.ready
                and observation.foreground_known
                and observation.foreground_ok
                and not observation.blocking_overlay_present
                and not observation.editable_field_present
                and not observation.risk_control_present
                and self._action_phase not in {"confirming", "interaction_confirming"}
            ):
                self._reset_recovery_episode_locked("fresh_safe_feed")
                if self.context.recoverable_task_context.get("kind") == "feed_overlay":
                    self._clear_recoverable_wait_locked(
                        emit_stage="feed_overlay_recovered",
                        message="反馈遮罩已消失，继续当前推荐页",
                    )
                if self._feed_anomaly_episode_id:
                    incident = self.context.feed_anomaly_incident
                    if incident.get("final_outcome") == "BENIGN_FAIL_FORWARD":
                        self._feed_anomaly_episode_id = ""
                    else:
                        self._finalize_feed_anomaly_locked("SAFE_FEED_REOBSERVED")
            benign_policy_fail_forward = bool(
                transient_feed_overlay_authorized
                and self._benign_feed_anomaly_locked(
                    observation,
                    allow_blocking_overlay=True,
                )
            )
            if benign_policy_fail_forward:
                original_policy_reason = decision.reason
                self._handle_benign_feed_overlay_locked(
                    observation,
                    policy_reason=original_policy_reason,
                )
                decision = replace(
                    decision,
                    decision="wait",
                    reason="recoverable_feed_overlay_wait",
                    page_allowed=True,
                    should_wait=True,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=False,
                    requires_manual=False,
                    risk_level="normal",
                    recovery_action=self.context.recovery_action,
                )
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = self._action_phase
                self.context.waiting_manual = False
                self.context.recovery_action = decision.recovery_action
            elif item_feedback_overlay_observed:
                self._handle_benign_feed_overlay_locked(
                    observation,
                    policy_reason="item_feedback_overlay",
                )
                feedback_recovery_action = self.context.recovery_action or "wait"
                self._set_interaction_scope_none_locked("item_feedback_overlay")
                decision = replace(
                    decision,
                    decision="wait",
                    reason="item_feedback_overlay_wait",
                    page_allowed=True,
                    should_wait=True,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=False,
                    requires_manual=False,
                    risk_level="normal",
                    recovery_action=feedback_recovery_action,
                )
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = self._action_phase
                self.context.waiting_manual = False
                self.context.recovery_action = feedback_recovery_action
                self._rate.force_full("BURST")
            recovery_requested = decision.recovery_action == "back_once"
            interaction_handled_before_recovery = bool(
                self.config.action_enabled
                and recovery_requested
                and self._action_phase == "interaction_confirming"
            )
            if interaction_handled_before_recovery:
                self._handle_action_observation_locked(observation)
            recovery_queued = self._queue_recovery_locked(observation) if recovery_requested else False
            if decision.reason == "recovery_page_unchanged":
                self.context.same_page_streak += 1
            elif observation.content_structure_fingerprint != self.context.last_recovery_signature:
                self.context.same_page_streak = 0
            if (
                self.config.action_enabled
                and not recovery_requested
                and not interaction_handled_before_recovery
                and not benign_policy_fail_forward
                and not item_feedback_overlay_observed
            ):
                self._handle_action_observation_locked(observation)
            ordinary_recovery_active = bool(
                (
                    self._action_phase in {
                        "app_recovery_queued", "app_recovery_cooldown",
                        "app_recovery_isolated",
                    }
                    or self.context.recoverable_task_context.get("kind") in {
                        "swipe_command", "pre_swipe_not_ready",
                    }
                )
                and not observation.risk_control_present
                and not observation.editable_field_present
                and observation.page_family != "risk_blocked"
                and raw_page_category(observation.raw_page_type) != "known_non_feed"
                and not (observation.foreground_known and not observation.foreground_ok)
                and observation.error_code not in _HARD_DEVICE_OBSERVATION_ERROR_CODES
            )
            if self._destination_handoff_outcome == "failed":
                failure_reason = self.context.recovery_stop_reason or "destination_handoff_failed"
                decision = replace(
                    decision,
                    decision="wait",
                    reason=failure_reason,
                    page_allowed=False,
                    should_wait=False,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=True,
                    requires_manual=True,
                    risk_level="high",
                    recovery_action="wait_manual",
                )
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = self._action_phase
                self.context.waiting_manual = True
                self.context.recovery_action = decision.recovery_action
            elif ordinary_recovery_active:
                decision = replace(
                    decision,
                    decision="wait",
                    reason="ordinary_failure_recovery",
                    page_allowed=True,
                    should_wait=True,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=False,
                    requires_manual=False,
                    risk_level="normal",
                    recovery_action=self.context.recovery_action,
                )
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = self._action_phase
                self.context.waiting_manual = False
            elif decision.stop_waiting_manual and (
                self._destination_handoff_wait_allowed_locked(observation)
                or self._post_swipe_incomplete_confirmation_wait_allowed_locked(observation)
            ):
                decision = replace(
                    decision,
                    decision="wait",
                    reason="post_swipe_destination_pending",
                    page_allowed=True,
                    should_wait=True,
                    would_scroll=False,
                    would_back=False,
                    would_restart_app=False,
                    stop_waiting_manual=False,
                    requires_manual=False,
                    risk_level="normal",
                    recovery_action="wait",
                )
                self.context.last_policy_decision = decision.decision
                self.context.last_policy_reason = decision.reason
                self.context.current_action = self._action_phase
                self.context.waiting_manual = False
                self.context.recovery_action = decision.recovery_action
            if decision.stop_waiting_manual:
                self._begin_suspension_locked(decision.reason)
                self._resume_recheck = False
                self.context.recovery_stop_reason = decision.reason
                self.context.observation_generation += 1
                self.context.active_observation_request_id = ""
                self.context.waiting_manual = True
                self.context.paused_at = self._wall_clock()
                self.context.pause_event.set()
                self._set_lifecycle("waiting_manual", "paused", "waiting_manual")
                self._cancel_observation_deferred("worker_paused")
            elif self._action_phase in {
                "app_recovery_queued", "app_recovery_cooldown",
                "app_recovery_isolated",
            }:
                self.context.next_observe_at = float("inf")
                self._set_lifecycle("ready", "ready", self._action_phase)
            elif recovery_requested:
                self._resume_recheck = False
                if recovery_queued:
                    self._set_lifecycle("ready", "ready", "recovery_back_queued")
            elif resume_recheck:
                self._resume_recheck = False
                self._set_lifecycle("ready", "ready", self.context.current_action)
            elif decision.should_wait:
                self.context.next_observe_at = time.monotonic() + max(.05, float(self.config.foreground_fast_interval_sec))
            else:
                self.context.next_observe_at = time.monotonic() + max(.05, float(self.config.foreground_fast_interval_sec))
            self._apply_observation_interaction_scope_locked(observation)
            self.state.current_page_type = observation.page_type
            self.state.page_guard_action = decision.decision
            self.state.last_error = self.context.last_error
            self._publish_heartbeat()

    def _set_action_phase_locked(self, phase: str, current_action: str | None = None) -> None:
        previous_phase = self._action_phase
        self._action_phase = phase
        if phase == "pre_swipe_observe" and previous_phase != phase:
            self._action_timing["pre_swipe_observe_started"] = self._monotonic_clock()
        elif phase != "pre_swipe_observe":
            self._action_timing.pop("pre_swipe_observe_started", None)
        self.context.action_phase = phase
        if current_action is not None:
            self.context.current_action = current_action
        self.context.updated_at = self._wall_clock()

    def _set_interaction_scope_none_locked(self, reason: str) -> None:
        self.context.interaction_scope = "none"
        self.context.interaction_block_reason = str(reason or "interaction_scope_latched")

    def _apply_observation_interaction_scope_locked(
        self,
        observation: PageObservationResult,
    ) -> None:
        if (
            self._action_phase in {"confirming", "interaction_confirming"}
            or self.context.current_action == "fallback_reobserve"
            or self.context.waiting_manual
        ):
            self._set_interaction_scope_none_locked(
                "page_change_pending"
                if self._action_phase in {"confirming", "interaction_confirming"}
                else self.context.interaction_block_reason or "waiting_manual"
            )
            return
        self.context.interaction_scope = observation.interaction_scope
        self.context.interaction_block_reason = observation.interaction_block_reason

    def _full_binding_for_observation_locked(
        self,
        observation: PageObservationResult,
    ) -> dict[str, Any]:
        method, value = _observation_action_binding(observation)
        business = observation.feed_business_summary or {}
        return {
            "serial": observation.serial,
            "worker_instance_id": observation.worker_instance_id,
            "task_generation": self.context.task_generation,
            "connection_generation": self.config.connection_generation,
            "session_generation": int(observation.session_generation or 0),
            "observation_generation": int(observation.observation_generation or 0),
            "page_revision": int(observation.page_revision or 0),
            "page_family": str(observation.page_family or ""),
            "interaction_scope": str(observation.interaction_scope or "none"),
            "screen_width": int(business.get("screen_width") or 0),
            "screen_height": int(business.get("screen_height") or 0),
            "action_binding_method": method,
            "action_binding_value": value,
            "video_identity": str(observation.video_identity_signature or ""),
        }

    def _current_action_binding_locked(self) -> tuple[str, str]:
        method = str(self.context.current_action_binding_method or "")
        value = str(self.context.current_action_binding_value or "")
        if method and value:
            return method, value
        identity = str(
            self.context.identity_before
            or self.context.current_video_identity_signature
            or ""
        )
        return ("video_identity", identity) if identity else ("", "")

    def _same_safe_structural_feed_continuity_locked(
        self,
        before: PageObservationResult | None,
        observation: PageObservationResult,
        *,
        allow_live_preview_page_change_full: bool = False,
    ) -> bool:
        if before is None:
            return False
        before_binding = _observation_action_binding(before)
        observed_binding = _observation_action_binding(observation)
        runtime_current = bool(
            before.worker_instance_id
            == observation.worker_instance_id
            == self.worker_instance_id
            and before.task_generation
            == observation.task_generation
            == self.context.task_generation
            and before.connection_generation
            == observation.connection_generation
            == self.config.connection_generation
            and before.observation_generation
            == observation.observation_generation
            == self.context.observation_generation
        )
        if not runtime_current:
            return False
        safe_kwargs = {
            "current_generation": self.context.observation_generation,
            "page_change_pending": self.context.page_change_confirmation_pending,
            "session_invalidated": bool(
                self.context.observation_diagnostics.get("session_invalidated")
            ),
            "signature_confidence_threshold": self.config.action_signature_confidence_threshold,
        }
        same_binding = bool(
            before_binding == observed_binding
            and before_binding[0] in {"video_identity", "content_structure_fingerprint"}
            and before_binding[1]
        )
        same_capability = bool(
            before.raw_page_type == observation.raw_page_type
            and before.interaction_scope == observation.interaction_scope
        )
        same_structure = bool(
            before.content_structure_fingerprint
            and before.content_structure_fingerprint
            == observation.content_structure_fingerprint
        )
        same_live_preview_full = bool(
            allow_live_preview_page_change_full
            and same_capability
            and observation.raw_page_type == "live_preview_in_feed"
            and observation.interaction_scope == "scroll_only"
            and before.source == observation.source == "full_observe"
        )
        return bool(
            before.page_type == observation.page_type
            and before.page_family
            == observation.page_family
            in {"feed_video", "feed_interstitial"}
            and before.interaction_scope in {"full", "scroll_only"}
            and observation.interaction_scope in {"full", "scroll_only"}
            and (same_capability or same_binding)
            and (
                before_binding[0] == observed_binding[0] == "video_identity"
                and before_binding[1] == observed_binding[1]
                and bool(before_binding[1])
                or before_binding[0]
                == observed_binding[0]
                == "content_structure_fingerprint"
                and bool(before_binding[1])
                and bool(observed_binding[1])
                or same_structure
            )
            and not observation.quick_signature_changed
            and (not observation.is_page_change_full or same_live_preview_full)
            and not observation.page_transition_window
            and is_action_safe_observation(before, **safe_kwargs)
            and is_action_safe_observation(observation, **safe_kwargs)
        )

    def _structural_dwell_binding_change_locked(
        self,
        observation: PageObservationResult,
    ) -> str:
        before = self._transition_before_observation
        before_binding = (
            _observation_action_binding(before) if before is not None else ("", "")
        )
        observed_binding = _observation_action_binding(observation)
        eligible = bool(
            self._same_safe_structural_feed_continuity_locked(
                before,
                observation,
                allow_live_preview_page_change_full=True,
            )
            and before_binding != observed_binding
        )
        if not eligible:
            candidate = self._transition_stable_candidate
            candidate_binding = (
                _observation_action_binding(candidate)
                if candidate is not None
                else ("", "")
            )
            self._transition_stable_candidate = None
            diagnostics = dict(self.context.safe_gesture_diagnostics)
            diagnostics.update({
                "dwell_binding_decision": "reset",
                "dwell_binding_reason": "safe_structural_continuity_not_proven",
                "dwell_binding_before": before_binding[1],
                "dwell_binding_candidate": candidate_binding[1],
                "dwell_binding_latest": observed_binding[1],
                "dwell_binding_page_revision_before": int(
                    before.page_revision or 0
                ) if before is not None else 0,
                "dwell_binding_page_revision_latest": int(
                    observation.page_revision or 0
                ),
            })
            self.context.safe_gesture_diagnostics = diagnostics
            return "reset"

        diagnostics = dict(self.context.safe_gesture_diagnostics)
        if self.context.dwell_source == "feed_interstitial_ms":
            self._apply_current_video_locked(observation)
            self._transition_before_observation = observation
            self._transition_stable_candidate = None
            diagnostics.update({
                "dwell_binding_decision": "preserve_safe_structural_continuity",
                "dwell_binding_reason": "same_safe_feed_context_without_page_change_signal",
                "dwell_binding_before": before_binding[1],
                "dwell_binding_latest": observed_binding[1],
                "dwell_binding_at_pre_swipe": (
                    observed_binding[1]
                    if self._action_phase == "pre_swipe_observe"
                    else str(diagnostics.get("dwell_binding_at_pre_swipe") or "")
                ),
                "dwell_binding_page_revision_before": int(before.page_revision or 0),
                "dwell_binding_page_revision_latest": int(observation.page_revision or 0),
                "fingerprint_changed_during_dwell": True,
                "dwell_binding_churn_preserve_count": int(
                    diagnostics.get("dwell_binding_churn_preserve_count") or 0
                ) + 1,
            })
            self.context.safe_gesture_diagnostics = diagnostics
            return "preserve"

        candidate = self._transition_stable_candidate
        candidate_binding = (
            _observation_action_binding(candidate) if candidate is not None else ("", "")
        )
        diagnostics.update({
            "dwell_binding_before": before_binding[1],
            "dwell_binding_candidate": candidate_binding[1],
            "dwell_binding_latest": observed_binding[1],
            "dwell_binding_page_revision_before": int(before.page_revision or 0),
            "dwell_binding_page_revision_latest": int(observation.page_revision or 0),
        })
        if candidate is None:
            self._transition_stable_candidate = observation
            diagnostics["dwell_binding_decision"] = "await_stable_change"
            self.context.safe_gesture_diagnostics = diagnostics
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
            return "wait"
        if candidate_binding == observed_binding:
            self._transition_stable_candidate = None
            if (
                observation.raw_page_type
                in {"home_feed_video_degraded", "home_feed_degraded"}
                and not self._degraded_stable_reset_used
            ):
                diagnostics["dwell_binding_decision"] = "reset_stable_change"
                diagnostics["dwell_binding_stable_reset_count"] = int(
                    diagnostics.get("dwell_binding_stable_reset_count") or 0
                ) + 1
                self.context.safe_gesture_diagnostics = diagnostics
                return "reset_stable"
            stable_change_preserved = True
        else:
            stable_change_preserved = False

        if self._action_phase == "pre_swipe_observe":
            self._apply_current_video_locked(observation)
            self._transition_before_observation = observation
            self._transition_stable_candidate = None
        else:
            self._start_dwell_locked(observation, preserve_remaining=True)
        diagnostics = dict(self.context.safe_gesture_diagnostics)
        diagnostics.update({
            "dwell_binding_decision": (
                "preserve_after_stable_reset"
                if stable_change_preserved
                else "preserve_unstable_churn"
            ),
            "dwell_binding_before": before_binding[1],
            "dwell_binding_candidate": candidate_binding[1],
            "dwell_binding_latest": observed_binding[1],
            "dwell_binding_page_revision_before": int(before.page_revision or 0),
            "dwell_binding_page_revision_latest": int(observation.page_revision or 0),
        })
        preserve_count_key = (
            "dwell_binding_stable_preserve_count"
            if stable_change_preserved
            else "dwell_binding_churn_preserve_count"
        )
        diagnostics[preserve_count_key] = int(
            diagnostics.get(preserve_count_key) or 0
        ) + 1
        self.context.safe_gesture_diagnostics = diagnostics
        return "preserve"

    def _clear_caption_recheck_locked(self) -> None:
        self._caption_recheck_binding = None
        diagnostics = dict(self.context.safe_gesture_diagnostics)
        diagnostics["caption_recheck_pending"] = False
        self.context.safe_gesture_diagnostics = diagnostics

    def _refresh_interstitial_dwell_locked(self, now: float) -> None:
        deadline = float(self.context.dwell_deadline_monotonic or 0.0)
        planned_ms = max(0, int(self.context.dwell_planned_ms or 0))
        remaining_ms = (
            max(0, int(math.ceil((deadline - now) * 1000)))
            if deadline > 0
            else max(0, int(self.context.dwell_remaining_ms or 0))
        )
        remaining_ms = min(planned_ms, remaining_ms)
        elapsed_ms = max(0, planned_ms - remaining_ms)
        self.context.dwell_elapsed_ms = elapsed_ms
        self.context.dwell_remaining_ms = remaining_ms
        self.context.dwell_planned_seconds = planned_ms / 1000.0
        self.context.dwell_elapsed_seconds = elapsed_ms / 1000.0
        self.context.dwell_remaining_seconds = remaining_ms / 1000.0

    def _assign_feed_interaction_plan_locked(
        self,
        observation: PageObservationResult,
        *,
        due_start_elapsed_seconds: float = 0.0,
    ) -> dict[str, Any]:
        self._feed_interaction_plan = {}
        if observation.page_family != "feed_video" or observation.interaction_scope != "full":
            self.context.safe_gesture_diagnostics["interaction_plan_status"] = "not_created_scope_not_full"
            return self._feed_interaction_plan
        binding_method, binding_value = _observation_action_binding(observation)
        if not binding_method or not binding_value or (binding_method, binding_value) in self._feed_interaction_history:
            self.context.safe_gesture_diagnostics["interaction_plan_status"] = (
                "already_processed_binding" if binding_method and binding_value else "not_created_no_binding"
            )
            return self._feed_interaction_plan
        business_plan = self.context.sampled_parameters.get("business_plan")
        business_plan = dict(business_plan) if isinstance(business_plan, Mapping) else {}

        def assigned(field: str) -> bool:
            try:
                probability = max(0, min(10_000, int(business_plan.get(field) or 0)))
            except (TypeError, ValueError):
                probability = 0
            return bool(
                probability
                and self._action_rng.randint(1, 10_000) <= probability
            )

        comment_assigned = assigned("comment_panel_probability_basis_points")
        like_assigned = assigned("like_probability_basis_points")
        favorite_assigned = assigned("favorite_probability_basis_points")
        dwell_planned = max(0.0, float(self.context.dwell_planned_seconds or 0.0))
        due_start = min(dwell_planned, max(0.0, due_start_elapsed_seconds))
        like_due = self._action_rng.uniform(due_start, dwell_planned) if like_assigned else None
        favorite_due = (
            self._action_rng.uniform(due_start, dwell_planned)
            if favorite_assigned else None
        )
        comment_due = (
            self._action_rng.uniform(due_start, dwell_planned)
            if comment_assigned else None
        )
        self._feed_interaction_plan = {
            "lifecycle_index": self._feed_action_lifecycle_index,
            "binding_method": binding_method,
            "binding_value": binding_value,
            "comment_assigned": comment_assigned,
            "comment_executed": False,
            "comment_due_elapsed_seconds": comment_due,
            "comment_actual_elapsed_seconds": None,
            "like_assigned": like_assigned,
            "like_executed": False,
            "like_due_elapsed_seconds": like_due,
            "like_actual_elapsed_seconds": None,
            "favorite_assigned": favorite_assigned,
            "favorite_executed": False,
            "favorite_due_elapsed_seconds": favorite_due,
            "favorite_actual_elapsed_seconds": None,
            "point": None,
            "tap_count": None,
            "tap_gaps_planned_ms": None,
            "double_tap_interval_planned_ms": None,
            "double_tap_interval_actual_ms": None,
        }
        self._scheduled_interaction_lifecycle_index = self._feed_action_lifecycle_index
        self.context.safe_gesture_diagnostics["interaction_plan_status"] = (
            "created_pending" if comment_assigned or like_assigned or favorite_assigned
            else "not_assigned_by_probability"
        )
        return self._feed_interaction_plan

    def _feed_interaction_plan_matches_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        plan = self._feed_interaction_plan
        return bool(
            plan
            and _observation_action_binding(observation)
            == (
                str(plan.get("binding_method") or ""),
                str(plan.get("binding_value") or ""),
            )
        )

    def _next_feed_interaction_locked(
        self,
        *,
        comment_due: bool | None = None,
        like_due: bool | None = None,
        favorite_due: bool | None = None,
    ) -> str:
        plan = self._feed_interaction_plan
        if not plan:
            return ""
        elapsed = float(self.context.dwell_elapsed_seconds or 0.0)
        if comment_due is None:
            due = plan.get("comment_due_elapsed_seconds")
            comment_due = due is not None and elapsed >= float(due)
        if like_due is None:
            due = plan.get("like_due_elapsed_seconds")
            like_due = due is not None and elapsed >= float(due)
        if favorite_due is None:
            due = plan.get("favorite_due_elapsed_seconds")
            favorite_due = due is not None and elapsed >= float(due)
        if comment_due and plan.get("comment_assigned") and not plan.get("comment_executed"):
            return "open_comment"
        if like_due and plan.get("like_assigned") and not plan.get("like_executed"):
            return "like_double_tap"
        if (
            favorite_due
            and plan.get("favorite_assigned")
            and not plan.get("favorite_executed")
        ):
            return "favorite_tap"
        return ""

    def _finish_feed_interaction_locked(self, action: str) -> None:
        if action == "open_comment":
            self._feed_interaction_plan["comment_executed"] = True
        elif action == "like_double_tap":
            self._feed_interaction_plan["like_executed"] = True
        elif action == "favorite_tap":
            self._feed_interaction_plan["favorite_executed"] = True
        assigned = [kind for kind in ("comment", "like", "favorite")
                    if self._feed_interaction_plan.get(kind + "_assigned")]
        if assigned and all(self._feed_interaction_plan.get(kind + "_executed") for kind in assigned):
            self.context.safe_gesture_diagnostics["interaction_plan_status"] = "completed"

    def _continue_feed_timeline_locked(
        self,
        observation: PageObservationResult,
        *,
        start_reason: str,
        require_plan_match: bool = False,
    ) -> None:
        if (
            not self._scheduled_feed_interaction
            and (
                not require_plan_match
                or self._feed_interaction_plan_matches_locked(observation)
            )
        ):
            self._scheduled_feed_interaction = self._next_feed_interaction_locked()
        if self._scheduled_feed_interaction:
            self._submit_feed_interaction_locked(observation)
        elif float(self.context.dwell_remaining_seconds or 0.0) > 0.0:
            self._start_dwell_locked(
                observation,
                preserve_remaining=True,
                start_reason=start_reason,
            )
        else:
            self._submit_swipe_locked(observation)

    def _pending_open_comment_ownership_locked(
        self,
        observation: PageObservationResult,
    ) -> dict[str, Any] | None:
        pending_source = self._pending_swipe_plan
        if not isinstance(pending_source, Mapping):
            return None
        pending = dict(pending_source)
        operation_id = str(pending.get("operation_id") or "")
        parent_binding = (
            str(pending.get("action_binding_method") or ""),
            str(pending.get("action_binding_value") or ""),
        )
        try:
            generations_match = bool(
                int(pending.get("task_generation") or 0)
                == self.context.task_generation
                and int(pending.get("connection_generation") or 0)
                == self.config.connection_generation
                and int(pending.get("session_generation") or 0)
                == int(observation.session_generation or 0)
            )
        except (TypeError, ValueError):
            return None
        if not (
            pending.get("action_type") == "open_comment"
            and operation_id
            and operation_id == str(self.context.action_operation_id or "")
            and pending.get("serial") == self.state.serial
            and pending.get("worker_instance_id") == self.worker_instance_id
            and generations_match
            and all(parent_binding)
            and parent_binding == self._current_action_binding_locked()
            and parent_binding
            == (
                str(self._feed_interaction_plan.get("binding_method") or ""),
                str(self._feed_interaction_plan.get("binding_value") or ""),
            )
            and self._action_timing.get("command_success_completed")
        ):
            return None
        return pending

    def _activate_comment_browse_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        pending = self._pending_open_comment_ownership_locked(observation)
        if pending is None:
            return False
        parent_binding = (
            str(pending.get("action_binding_method") or ""),
            str(pending.get("action_binding_value") or ""),
        )
        now = self._monotonic_clock()
        base_comment_dwell = self._action_rng.uniform(*self._comment_stay_seconds_range)
        comment_total = _comment_total_count_from_xml(str(observation.diagnostic_raw_xml or ""))
        scroll_low, scroll_high = self._comment_scroll_count_range
        if comment_total is None or comment_total < 50:
            cap = 1 if comment_total is None or comment_total < 15 else 3 if comment_total < 36 else 5
            scroll_high = min(scroll_high, cap)
            scroll_low = min(scroll_low, scroll_high)
        scroll_target = self._action_rng.randint(scroll_low, scroll_high)
        browse_segments = [
            self._action_rng.uniform(*self._comment_scroll_interval_seconds_range)
            for _index in range(scroll_target + 1)
        ] if scroll_target > 0 else []
        scroll_due_seconds = []
        cumulative_due = 0.0
        for segment in browse_segments[:-1]:
            cumulative_due += segment
            scroll_due_seconds.append(cumulative_due)
        comment_dwell = max(base_comment_dwell, sum(browse_segments))
        next_scroll_due = scroll_due_seconds[0] if scroll_due_seconds else None
        business_plan = self.context.sampled_parameters.get("business_plan")
        business_plan = dict(business_plan) if isinstance(business_plan, Mapping) else {}

        def assigned(field: str) -> bool:
            try:
                probability = max(0, min(10_000, int(business_plan.get(field) or 0)))
            except (TypeError, ValueError):
                probability = 0
            return bool(
                probability
                and self._action_rng.randint(1, 10_000) <= probability
            )

        like_assigned = assigned("comment_like_probability_basis_points")
        post_assigned = assigned("comment_probability_basis_points")
        comment_contents = tuple(
            str(item).strip()
            for item in self.context.sampled_parameters.get("comment.contents", ())
            if str(item).strip()
        )
        post_content = (
            self._action_rng.choice(comment_contents)
            if post_assigned and comment_contents else ""
        )
        self._comment_browse_session = {
            "active": True,
            "serial": self.state.serial,
            "worker_instance_id": self.worker_instance_id,
            "operation_id": str(pending.get("operation_id") or ""),
            "task_generation": self.context.task_generation,
            "connection_generation": self.config.connection_generation,
            "session_generation": int(observation.session_generation or 0),
            "parent_binding_method": parent_binding[0],
            "parent_binding_value": parent_binding[1],
            "parent_video_identity": str(pending.get("video_identity") or ""),
            "feed_lifecycle_index": self._feed_action_lifecycle_index,
            "video_dwell_planned_seconds": self.context.dwell_planned_seconds,
            "video_dwell_elapsed_seconds": self.context.dwell_elapsed_seconds,
            "video_dwell_remaining_seconds": self.context.dwell_remaining_seconds,
            "video_dwell_planned_ms": self.context.dwell_planned_ms,
            "video_dwell_elapsed_ms": self.context.dwell_elapsed_ms,
            "video_dwell_remaining_ms": self.context.dwell_remaining_ms,
            "video_dwell_source": self.context.dwell_source,
            "comment_dwell_planned_seconds": comment_dwell,
            "comment_dwell_elapsed_seconds": 0.0,
            "comment_dwell_remaining_seconds": comment_dwell,
            "comment_last_tick": now,
            "comment_total_count": comment_total,
            "comment_scroll_target": scroll_target,
            "comment_scroll_executed": 0,
            "comment_next_scroll_due_seconds": next_scroll_due,
            "comment_browse_segments_seconds": browse_segments,
            "comment_scroll_due_seconds": scroll_due_seconds,
            "latest_page_revision": int(observation.page_revision or 0),
            "latest_observation_generation": int(observation.observation_generation or 0),
            "latest_raw_xml": str(observation.diagnostic_raw_xml or ""),
            "comment_like_assigned": like_assigned,
            "comment_like_attempted": False,
            "comment_like_succeeded": False,
            "comment_keyword_like_enabled": bool(
                self.context.sampled_parameters.get("comment.keyword_like_enabled", False)
            ),
            "comment_like_keywords": tuple(
                self.context.sampled_parameters.get("comment.like_keywords", ())
            ),
            "comment_exclude_words": tuple(
                self.context.sampled_parameters.get("comment.exclude_words", ())
            ),
            "comment_post_assigned": post_assigned,
            "comment_post_attempted": False,
            "comment_post_succeeded": False,
            "comment_post_content": post_content,
            "comment_post_initial_composer_resource_id": "",
            "comment_post_initial_composer_branch_signature": (),
            "comment_post_active_composer_resource_id": "",
            "comment_post_active_composer_branch_signature": (),
            "comment_post_ime_active": False,
            "comment_post_settle_attempt": 0,
            "comment_post_settle_deadline": 0.0,
            "comment_exit_back_attempts": 0,
            "comment_business_abandoned": False,
            "comment_send_trace": [],
            "comment_send_trace_keys": set(),
        }
        if post_assigned:
            self._record_comment_send_trace_locked(
                "post_assigned",
                content_length=len(post_content), content_preview=post_content[:20],
                scroll_target=scroll_target, scroll_executed=0,
                scroll_next_due=next_scroll_due, action_phase="comment_browsing",
                scroll_phase="comment_browsing", scroll_future_present=False,
                scroll_future_running=False,
            )
        self.context.waiting_manual = False
        self._set_action_phase_locked("comment_browsing", "comment_browsing")
        return True

    def _record_comment_business_result_locked(
        self,
        action: str,
        success: bool,
        state: str,
        message: str,
        *,
        error_code: str = "",
        command_success: bool = False,
        confirmation_success: bool = False,
        runtime_log_summary: Mapping[str, Any] | None = None,
    ) -> DeviceActionResult:
        timestamp = _utc_timestamp()
        session = self._comment_browse_session
        result = DeviceActionResult(
            serial=self.state.serial,
            worker_instance_id=self.worker_instance_id,
            action=action,
            success=success,
            state=state,
            message=message,
            started_at=timestamp,
            completed_at=timestamp,
            before_page="comment",
            after_page="comment",
            error_code=error_code,
            operation_id=str(session.get("operation_id") or ""),
            task_generation=self.context.task_generation,
            command_success=command_success,
            confirmation_success=confirmation_success,
            observation_generation=self.context.observation_generation,
            raw_page_before="comment_panel",
            raw_page_after="comment_panel",
            action_binding_method="comment_session",
            action_binding_value=str(session.get("operation_id") or ""),
            runtime_log_summary=(
                dict(runtime_log_summary) if runtime_log_summary is not None else None
            ),
        )
        self.context.last_action_result = result.to_dict()
        if action in {"comment_post_input", "comment_post"}:
            self.context.action_result_history = (
                self.context.action_result_history + [result.to_dict()]
            )[-50:]
        return result

    def _finish_comment_text_input_locked(self) -> bool:
        session = self._comment_browse_session
        if not session.pop("comment_post_ime_active", False):
            return True
        self._comment_business_cancel_event.set()
        finish_text_input = getattr(
            self._scroll_controller,
            "finish_text_input",
            None,
        )
        if not callable(finish_text_input):
            session["comment_post_ime_cleanup"] = "unavailable"
            return False
        try:
            result = finish_text_input(self.state.serial)
        except Exception as exc:
            session["comment_post_ime_cleanup"] = f"failed:{type(exc).__name__}"
            return False
        session["comment_post_ime_cleanup"] = "restored"
        return result is not False

    def _record_comment_send_trace_locked(
        self,
        stage: str,
        *,
        attempt: int | None = None,
        **fields: object,
    ) -> None:
        session = self._comment_browse_session
        if not session.get("active"):
            return
        operation_id = str(session.get("operation_id") or "")
        business_operation_id = str((self._comment_business_submission or {}).get("operation_id") or "")
        key = (operation_id, business_operation_id, str(stage), attempt)
        seen = session.setdefault("comment_send_trace_keys", set())
        if key in seen:
            return
        seen.add(key)
        session.setdefault("comment_send_trace", []).append({
            "event": "COMMENT_SEND_TRACE", "stage": str(stage),
            "serial": self.state.serial, "comment_operation_id": operation_id,
            "business_operation_id": business_operation_id, "attempt": attempt,
            **fields,
        })

    def _finish_comment_business_locked(self, reason: str) -> None:
        session = self._comment_browse_session
        if not session.get("active"):
            return
        ime_before = bool(session.get("comment_post_ime_active"))
        cleanup_result = self._finish_comment_text_input_locked()
        if session.get("comment_post_assigned"):
            self._record_comment_send_trace_locked(
                "terminal",
                result="success" if session.get("comment_post_succeeded") else "failed",
                content=str(session.get("comment_post_content") or ""),
                reason=str(session.get("comment_post_result") or reason),
                ime_active_before_cleanup=ime_before,
                ime_cleanup_result=cleanup_result,
                scroll_executed=int(session.get("comment_scroll_executed") or 0),
                scroll_target=int(session.get("comment_scroll_target") or 0),
                action_phase_after="comment_browsing",
            )
        session["comment_business_busy"] = False
        session["comment_business_kind"] = ""
        session["comment_last_tick"] = self._monotonic_clock()
        if not self.context.stop_event.is_set() and not self.context.pause_event.is_set():
            self._set_action_phase_locked("comment_browsing", reason)

    def _fail_comment_post_send_confirm_locked(self) -> None:
        session = self._comment_browse_session
        session["comment_post_succeeded"] = False
        session["comment_post_result"] = "failed:not_confirmed"
        self._record_comment_business_result_locked(
            "comment_post",
            False,
            "failed",
            "✗ 发表评论 · 发送未确认",
            error_code="comment_post_not_confirmed",
            command_success=True,
            confirmation_success=False,
        )
        self._finish_comment_business_locked("✗ 发表评论 · 发送未确认")
        session["comment_business_abandoned"] = True
        self._set_action_phase_locked("comment_exit_observe", "comment_exit_observe")
        self._rate.force_full("BURST")
        self.context.next_observe_at = 0.0

    def _fail_comment_post_input_settle_timeout_locked(self) -> None:
        session = self._comment_browse_session
        diag = dict(session.get("comment_send_diag") or {})
        diag.update({
            "event": "COMMENT_SEND_DIAG",
            "stage": "settle_timeout",
            "settle_attempt": int(session.get("comment_post_settle_attempt") or 0),
            "ime_active": bool(session.get("comment_post_ime_active")),
        })
        session["comment_send_diag"] = diag
        session["comment_post_result"] = "failed:input_not_confirmed"
        self._record_comment_business_result_locked(
            "comment_post",
            False,
            "failed",
            "发表评论 · 输入框稳定超时",
            error_code="comment_post_input_not_confirmed",
            command_success=True,
            runtime_log_summary=diag,
        )
        self._finish_comment_business_locked("发表评论 · 输入框稳定超时")
        session["comment_business_abandoned"] = True
        self._clear_recoverable_wait_locked(
            emit_stage="comment_post_skipped",
            message="评论输入或发送目标仍不可用，已放弃本次评论并恢复父推荐页",
        )
        if not self.context.stop_event.is_set() and not self.context.pause_event.is_set():
            self._set_action_phase_locked("comment_exit_observe", "comment_exit_observe")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0

    def _queue_comment_business_locked(
        self,
        observation: PageObservationResult,
        kind: str,
        target: Mapping[str, Any],
    ) -> bool:
        if self._comment_business_future is not None:
            return True
        phase_for_kind = {
            "like": "comment_like_queued",
            "post_input": "comment_post_input_queued",
            "post_send": "comment_post_send_queued",
        }
        phase = phase_for_kind.get(kind)
        if phase is None or self._action_resource is None or self._scroll_controller is None:
            if kind == "post_send":
                self._record_comment_send_trace_locked(
                    "post_send_not_submitted", reason="action_resource_unavailable"
                )
            return False
        session = self._comment_browse_session
        submission = {
            "kind": kind,
            "operation_id": uuid4().hex,
            "worker_instance_id": self.worker_instance_id,
            "task_generation": self.context.task_generation,
            "observation_generation": self.context.observation_generation,
            "page_revision": int(observation.page_revision or 0),
            "connection_generation": self.config.connection_generation,
            "session_generation": int(observation.session_generation or 0),
            "comment_operation_id": str(session.get("operation_id") or ""),
            "target": dict(target),
        }
        self._comment_business_cancel_event = threading.Event()
        self._comment_business_submission = submission
        session.update({
            "latest_page_revision": submission["page_revision"],
            "latest_observation_generation": submission["observation_generation"],
            "latest_raw_xml": str(observation.diagnostic_raw_xml or ""),
            "comment_business_busy": True,
            "comment_business_kind": kind,
            "comment_last_tick": self._monotonic_clock(),
        })
        if kind == "post_send":
            session["comment_send_diag"] = {
                "event": "COMMENT_SEND_DIAG",
                "stage": "target_confirmed",
                "settle_attempt": int(session.get("comment_post_settle_attempt") or 0),
                "composer_exact": True,
                "send_available": True,
                "ime_active": bool(session.get("comment_post_ime_active")),
                "queued_bounds": list(target.get("bounds") or ()),
                "queued_observation_generation": submission["observation_generation"],
                "queued_page_revision": submission["page_revision"],
                "tap_dispatched": False,
            }
            self._set_action_phase_locked(
                phase,
                "发表评论 · 发送目标已确认",
            )
        else:
            self._set_action_phase_locked(phase, phase)

        def current_submission() -> tuple[bool, str, dict[str, Any]]:
            with self._lock:
                current_session_generation = int((
                    self.context.observation_diagnostics.get("session_generation")
                    if "session_generation" in self.context.observation_diagnostics
                    else session.get("session_generation")
                ) or 0)
                latest_observation_generation = int(
                    session.get("latest_observation_generation") or 0
                )
                latest_page_revision = int(session.get("latest_page_revision") or 0)
                if kind == "post_send":
                    observation_current = bool(
                        self.context.observation_generation
                        == latest_observation_generation
                        and latest_observation_generation
                        >= submission["observation_generation"]
                        and latest_page_revision >= submission["page_revision"]
                    )
                else:
                    observation_current = bool(
                        self.context.observation_generation
                        == latest_observation_generation
                        == submission["observation_generation"]
                        and latest_page_revision == submission["page_revision"]
                    )
                active_submission = self._comment_business_submission
                active_operation_id = str(
                    active_submission.get("operation_id")
                    if isinstance(active_submission, Mapping) else ""
                )
                checks = {
                    "active": bool(session.get("active")),
                    "operation_id": bool(
                        active_submission == submission
                        and active_operation_id == submission["operation_id"]
                    ),
                    "action_phase": self._action_phase == phase,
                    "stop": not self.context.stop_event.is_set(),
                    "pause": not self.context.pause_event.is_set(),
                    "cancelled": not self._comment_business_cancel_event.is_set(),
                    "worker_instance_id": bool(
                        self.worker_instance_id
                        == session.get("worker_instance_id")
                        == submission["worker_instance_id"]
                    ),
                    "task_generation": bool(
                        self.context.task_generation
                        == session.get("task_generation")
                        == submission["task_generation"]
                    ),
                    "connection_generation": bool(
                        self.config.connection_generation
                        == session.get("connection_generation")
                        == submission["connection_generation"]
                    ),
                    "session_generation": bool(
                        current_session_generation
                        == int(session.get("session_generation") or 0)
                        == submission["session_generation"]
                    ),
                    "observation_generation": observation_current,
                    "page_revision": bool(
                        latest_page_revision >= submission["page_revision"]
                        if kind == "post_send"
                        else latest_page_revision == submission["page_revision"]
                    ),
                    "comment_operation_id": bool(
                        str(session.get("operation_id") or "")
                        == submission["comment_operation_id"]
                        == str(self.context.action_operation_id or "")
                    ),
                }
                diagnostic = {
                    "event": "COMMENT_SEND_DIAG",
                    "stage": "dispatch_current",
                    "current_submission": all(checks.values()),
                    "mismatches": [name for name, matched in checks.items() if not matched],
                    "operation_id": {
                        "queued": submission["operation_id"],
                        "current": active_operation_id,
                    },
                    "worker_instance_id": {
                        "queued": submission["worker_instance_id"],
                        "session": str(session.get("worker_instance_id") or ""),
                        "current": self.worker_instance_id,
                    },
                    "task_generation": {
                        "queued": submission["task_generation"],
                        "session": int(session.get("task_generation") or 0),
                        "current": self.context.task_generation,
                    },
                    "connection_generation": {
                        "queued": submission["connection_generation"],
                        "session": int(session.get("connection_generation") or 0),
                        "current": self.config.connection_generation,
                    },
                    "session_generation": {
                        "queued": submission["session_generation"],
                        "session": int(session.get("session_generation") or 0),
                        "current": current_session_generation,
                    },
                    "observation_generation": {
                        "queued": submission["observation_generation"],
                        "latest": latest_observation_generation,
                        "current": self.context.observation_generation,
                    },
                    "page_revision": {
                        "queued": submission["page_revision"],
                        "latest": latest_page_revision,
                    },
                    "action_phase": {"queued": phase, "current": self._action_phase},
                    "comment_operation_id": {
                        "queued": submission["comment_operation_id"],
                        "session": str(session.get("operation_id") or ""),
                        "current": str(self.context.action_operation_id or ""),
                    },
                    "queued_bounds": list(submission["target"].get("bounds") or ()),
                    "tap_dispatched": False,
                }
                if kind == "post_send":
                    session["comment_send_diag"] = dict(diagnostic)
                return (
                    bool(diagnostic["current_submission"]),
                    str(session.get("latest_raw_xml") or ""),
                    diagnostic,
                )

        def final_snapshot_current(
            expected_raw_xml: str,
            expected_diagnostic: Mapping[str, Any],
        ) -> tuple[bool, dict[str, Any]]:
            with self._lock:
                current, final_raw_xml, diagnostic = current_submission()
                snapshot_current = bool(
                    final_raw_xml == expected_raw_xml
                    and diagnostic["observation_generation"]
                    == expected_diagnostic["observation_generation"]
                    and diagnostic["page_revision"] == expected_diagnostic["page_revision"]
                )
                if not current or not snapshot_current:
                    diagnostic["stage"] = "pre_tap_stale"
                    if not snapshot_current:
                        diagnostic["mismatches"].append("snapshot_version")
                    if kind == "post_send":
                        session["comment_send_diag"] = dict(diagnostic)
                return current and snapshot_current, diagnostic

        def tap(bounds: tuple[int, int, int, int], screen_size: tuple[int, int]):
            tap_point = getattr(self._scroll_controller, "tap_point", None)
            if not callable(tap_point):
                return None
            left, top, right, bottom = bounds
            return tap_point(
                self.state.serial,
                (left + right) // 2,
                (top + bottom) // 2,
                screen_size=screen_size,
            )

        def result_ok(result: Any) -> bool:
            if result is None:
                return False
            if hasattr(result, "ok"):
                return bool(result.ok)
            return int(getattr(result, "returncode", 1) or 0) == 0

        def business_result(
            success: bool,
            reason: str,
            *,
            command_result: Any = None,
            diagnostic: Mapping[str, Any] | None = None,
        ) -> DeviceActionResult:
            timestamp = _utc_timestamp()
            command_elapsed_ms = max(
                0,
                int(float(getattr(command_result, "elapsed_seconds", 0.0) or 0.0) * 1000),
            )
            return DeviceActionResult(
                serial=self.state.serial,
                worker_instance_id=self.worker_instance_id,
                action={
                    "like": "comment_like",
                    "post_input": "comment_post_input",
                    "post_send": "comment_post_send",
                }[kind],
                success=success,
                state="command_success" if success else "failed",
                message=reason,
                started_at=timestamp,
                completed_at=timestamp,
                before_page="comment",
                after_page="comment",
                error_code="" if success else reason,
                operation_id=str(submission["operation_id"]),
                task_generation=int(submission["task_generation"]),
                command_success=success,
                confirmation_success=False,
                observation_generation=int(
                    (diagnostic or {}).get("observation_generation", {}).get(
                        "latest",
                        submission["observation_generation"],
                    )
                ),
                raw_page_before="comment_panel",
                raw_page_after="comment_panel",
                action_binding_method="comment_session",
                action_binding_value=str(submission["comment_operation_id"]),
                command_used=str(getattr(command_result, "command_used", "") or ""),
                command_elapsed_ms=command_elapsed_ms,
                command_return_code=getattr(command_result, "return_code", None),
                runtime_log_summary=dict(diagnostic) if diagnostic is not None else None,
            )

        def execute_comment_business() -> DeviceActionResult:
            current, latest_raw_xml, dispatch_diagnostic = current_submission()
            if kind in {"post_input", "post_send"}:
                with self._lock:
                    self._record_comment_send_trace_locked(
                        f"{kind}_callback_start",
                        current_submission=current,
                        mismatch_fields=list(dispatch_diagnostic.get("mismatches") or ()),
                        queued_generation=submission["observation_generation"],
                        latest_generation=dispatch_diagnostic.get("observation_generation", {}).get("latest"),
                        context_generation=self.context.observation_generation,
                        queued_revision=submission["page_revision"],
                        latest_revision=dispatch_diagnostic.get("page_revision", {}).get("latest"),
                        action_phase=self._action_phase,
                    )
            if not current:
                if kind == "post_send":
                    return business_result(
                        False,
                        "comment_send_submission_stale",
                        diagnostic=dispatch_diagnostic,
                    )
                raise _PlanExecutionPrevented("comment_business_stale", soft=True)
            action_target = submission["target"]
            bounds = tuple(action_target.get("bounds") or ())
            screen_size = tuple(action_target.get("screen_size") or ())
            if len(bounds) != 4 or len(screen_size) != 2:
                return business_result(False, "comment_target_invalid")
            if kind == "like":
                candidates = _comment_like_candidates_from_xml(
                    latest_raw_xml,
                    keyword_enabled=bool(session.get("comment_keyword_like_enabled")),
                    keywords=session.get("comment_like_keywords") or (),
                    excludes=session.get("comment_exclude_words") or (),
                )
                matched = [
                    item for item in candidates
                    if tuple(item.get("row_bounds") or ())
                    == tuple(action_target.get("row_bounds") or ())
                    and tuple(item.get("like_bounds") or ()) == bounds
                    and str(item.get("text") or "") == str(action_target.get("text") or "")
                ]
                if len(matched) != 1:
                    return business_result(False, "comment_like_target_stale")
                current, final_diagnostic = final_snapshot_current(latest_raw_xml, dispatch_diagnostic)
                if not current:
                    return business_result(False, "comment_business_stale", diagnostic=final_diagnostic)
                clicked = tap(bounds, screen_size)
                clicked_ok = result_ok(clicked)
                return business_result(
                    clicked_ok,
                    "comment_like_tapped" if clicked_ok else "comment_like_tap_failed",
                )
            if kind == "post_input":
                content = str(action_target.get("content") or "")
                unicode_input = any(not character.isascii() for character in content)
                begin_text_input = getattr(
                    self._scroll_controller,
                    "begin_text_input",
                    None,
                )
                finish_text_input = getattr(
                    self._scroll_controller,
                    "finish_text_input",
                    None,
                )
                prepared = False
                handed_off = False
                try:
                    if unicode_input:
                        with self._lock:
                            self._record_comment_send_trace_locked(
                                "ime_prepare_start", unicode=True
                            )
                        if (
                            not callable(begin_text_input)
                            or not callable(finish_text_input)
                            or not begin_text_input(self.state.serial)
                        ):
                            with self._lock:
                                self._record_comment_send_trace_locked(
                                    "ime_prepare_failed", unicode=True,
                                    reason="input_capability_unavailable",
                                )
                            return business_result(
                                False,
                                "input_capability_unavailable",
                            )
                        prepared = True
                        with self._lock:
                            session["comment_post_ime_active"] = True
                            self._record_comment_send_trace_locked(
                                "ime_prepare_success", unicode=True
                            )
                        current, latest_raw_xml, dispatch_diagnostic = current_submission()
                        if not current:
                            raise _PlanExecutionPrevented(
                                "comment_business_stale",
                                soft=True,
                            )
                    composer = _comment_composer_from_xml(latest_raw_xml)
                    if composer is None or tuple(composer["bounds"]) != bounds:
                        return business_result(False, "comment_composer_stale")
                    with self._lock:
                        self._record_comment_send_trace_locked(
                            "composer_target", bounds=list(bounds),
                            center=[(bounds[0] + bounds[2]) // 2, (bounds[1] + bounds[3]) // 2],
                        )
                    current, final_diagnostic = final_snapshot_current(latest_raw_xml, dispatch_diagnostic)
                    if not current:
                        return business_result(False, "comment_business_stale", diagnostic=final_diagnostic)
                    focused = tap(bounds, screen_size)
                    with self._lock:
                        self._record_comment_send_trace_locked(
                            "composer_tap_result", ok=result_ok(focused),
                            return_code=getattr(focused, "return_code", None),
                            command_used=str(getattr(focused, "command_used", "") or ""),
                        )
                    if not result_ok(focused):
                        return business_result(False, "comment_composer_tap_failed")

                    def should_continue() -> bool:
                        current, _raw_xml, _diagnostic = current_submission()
                        return current

                    with self._lock:
                        self._record_comment_send_trace_locked(
                            "typing_start", length=len(content), unicode=unicode_input,
                            ime_active=bool(session.get("comment_post_ime_active")),
                        )
                    typed, reason = _type_comment_characters(
                        self._scroll_controller,
                        self.state.serial,
                        content,
                        should_continue=should_continue,
                        cancel_event=self._comment_business_cancel_event,
                        random_source=self._action_rng,
                        manage_text_input_session=False,
                    )
                    handed_off = typed
                    with self._lock:
                        self._record_comment_send_trace_locked(
                            "typing_complete" if typed else "typing_failed",
                            success=typed, typed_chars=len(content) if typed else 0,
                            expected_chars=len(content), reason=reason,
                            ime_active=bool(session.get("comment_post_ime_active")),
                        )
                    return business_result(typed, reason)
                finally:
                    if prepared and not handed_off:
                        with self._lock:
                            self._finish_comment_text_input_locked()
            expected_resource_id = str(
                action_target.get("active_composer_resource_id") or ""
            )
            expected_branch_signature = tuple(
                action_target.get("active_composer_branch_signature") or ()
            )
            initial_branch_signature = tuple(
                action_target.get("initial_composer_branch_signature") or ()
            )
            composer, composer_lookup = _comment_active_composer_from_xml(
                latest_raw_xml,
                expected_resource_id,
                initial_branch_signature,
                active_branch_signature=expected_branch_signature,
            )
            content = str(action_target.get("content") or "")
            send = (
                _comment_send_button_from_xml(
                    latest_raw_xml,
                    composer,
                    branch_signature=composer.get("branch_signature"),
                )
                if composer is not None and str(composer.get("text") or "") == content else None
            )
            with self._lock:
                self._record_comment_send_trace_locked(
                    "post_send_revalidate",
                    composer_available=composer is not None,
                    composer_exact=bool(composer and str(composer.get("text") or "") == content),
                    send_available=send is not None, queued_bounds=list(bounds),
                    current_bounds=list(send.get("bounds") or ()) if send else [],
                    bounds_rebound=bool(send and tuple(send.get("bounds") or ()) != bounds),
                    send_branch="active",
                    **composer_lookup,
                )
            if composer is None or str(composer.get("text") or "") != content:
                dispatch_diagnostic["stage"] = "composer_content_changed"
                with self._lock:
                    self._record_comment_send_trace_locked(
                        "post_send_revalidate_failed", reason="composer_content_changed"
                    )
                return business_result(
                    False,
                    "comment_composer_content_changed",
                    diagnostic=dispatch_diagnostic,
                )
            if send is None:
                dispatch_diagnostic["stage"] = "send_not_available"
                with self._lock:
                    self._record_comment_send_trace_locked(
                        "post_send_revalidate_failed", reason="send_not_available"
                    )
                return business_result(
                    False,
                    "send_not_available",
                    diagnostic=dispatch_diagnostic,
                )
            current_bounds = tuple(send.get("bounds") or ())
            current_screen_size = tuple(send.get("screen_size") or ())
            if len(current_bounds) != 4 or len(current_screen_size) != 2:
                dispatch_diagnostic["stage"] = "send_not_available"
                with self._lock:
                    self._record_comment_send_trace_locked(
                        "post_send_revalidate_failed", reason="invalid_bounds"
                    )
                return business_result(
                    False,
                    "send_not_available",
                    diagnostic=dispatch_diagnostic,
                )
            pre_send_row_count = _comment_row_exact_text_count(
                latest_raw_xml,
                content,
            )
            if pre_send_row_count is None:
                dispatch_diagnostic["stage"] = "comment_row_baseline_unavailable"
                with self._lock:
                    self._record_comment_send_trace_locked(
                        "post_send_revalidate_failed",
                        reason="comment_row_baseline_unavailable",
                    )
                return business_result(
                    False,
                    "comment_row_baseline_unavailable",
                    diagnostic=dispatch_diagnostic,
                )
            dispatch_diagnostic.update({
                "stage": "tap_dispatched",
                "current_bounds": list(current_bounds),
                "bounds_rebound": current_bounds != bounds,
                "pre_send_exact_row_count": pre_send_row_count,
                "tap_point": [
                    (current_bounds[0] + current_bounds[2]) // 2,
                    (current_bounds[1] + current_bounds[3]) // 2,
                ],
                "tap_dispatched": True,
            })
            with self._lock:
                current, final_diagnostic = final_snapshot_current(latest_raw_xml, dispatch_diagnostic)
                if not current:
                    return business_result(
                        False,
                        "comment_send_submission_stale",
                        diagnostic=final_diagnostic,
                    )
                session["comment_post_pre_send_row_count"] = pre_send_row_count
                session["comment_send_diag"] = dict(dispatch_diagnostic)
                self._record_comment_send_trace_locked(
                    "tap_dispatch", bounds=list(current_bounds),
                    x=(current_bounds[0] + current_bounds[2]) // 2,
                    y=(current_bounds[1] + current_bounds[3]) // 2,
                    screen_width=current_screen_size[0], screen_height=current_screen_size[1],
                    scroll_future_present=self._comment_scroll_future is not None,
                    pre_send_exact_row_count=pre_send_row_count,
                    send_branch="active",
                )
            clicked = tap(current_bounds, current_screen_size)
            clicked_ok = result_ok(clicked)
            dispatch_diagnostic.update({
                "stage": "command_success" if clicked_ok else "command_failed",
                "command_used": str(getattr(clicked, "command_used", "") or ""),
                "command_return_code": getattr(clicked, "return_code", None),
            })
            with self._lock:
                session["comment_send_diag"] = dict(dispatch_diagnostic)
                self._record_comment_send_trace_locked(
                    "tap_result", ok=clicked_ok,
                    command_used=str(getattr(clicked, "command_used", "") or ""),
                    return_code=getattr(clicked, "return_code", None),
                    elapsed_ms=max(0, int(float(getattr(clicked, "elapsed_seconds", 0.0) or 0.0) * 1000)),
                )
            return business_result(
                clicked_ok,
                "comment_send_tapped" if clicked_ok else "comment_send_tap_failed",
                command_result=clicked,
                diagnostic=dispatch_diagnostic,
            )

        try:
            future = self._action_resource.submit(
                self.state.serial,
                AdbPriority.WORKER,
                execute_comment_business,
                self._comment_business_cancel_event,
            )
        except (ResourceQueueFull, RuntimeError) as exc:
            if kind == "post_input":
                self._record_comment_send_trace_locked(
                    "post_input_submit_failed", reason=type(exc).__name__
                )
            elif kind == "post_send":
                self._record_comment_send_trace_locked(
                    "post_send_not_submitted", reason=type(exc).__name__
                )
            self._comment_business_submission = None
            self._finish_comment_business_locked(f"comment_{kind}_deferred")
            return False
        self._comment_business_future = future
        if kind == "post_input":
            self._record_comment_send_trace_locked(
                "post_input_submitted",
                business_operation_id=str(submission["operation_id"]),
                worker_instance_id=self.worker_instance_id[:8],
                task_generation=submission["task_generation"],
                connection_generation=submission["connection_generation"],
                session_generation=submission["session_generation"],
                observation_generation=submission["observation_generation"],
                page_revision=submission["page_revision"],
                composer_bounds=list(target.get("bounds") or ()),
                comment_scroll_future_present=self._comment_scroll_future is not None,
                action_phase=self._action_phase,
            )
        elif kind == "post_send":
            self._record_comment_send_trace_locked(
                "post_send_submitted",
                business_operation_id=str(submission["operation_id"]),
                comment_operation_id=str(submission["comment_operation_id"]),
                queued_bounds=list(target.get("bounds") or ()),
                queued_observation_generation=submission["observation_generation"],
                queued_page_revision=submission["page_revision"],
                scroll_future_present=self._comment_scroll_future is not None,
                resource_future_present=future is not None,
            )
        if kind == "like":
            session["comment_like_attempted"] = True
            session["comment_like_target"] = dict(target)
        elif kind == "post_input":
            session["comment_post_attempted"] = True
        future.add_done_callback(lambda _done: self._signal_worker())
        return True

    def _poll_comment_business_future_locked(self) -> None:
        future = self._comment_business_future
        if future is None or not future.done():
            return
        submission = self._comment_business_submission
        self._comment_business_future = None
        self._comment_business_submission = None
        session = self._comment_browse_session
        if not session.get("active") or submission is None:
            return
        kind = str(submission.get("kind") or "")
        if (
            self.context.stop_event.is_set()
            or self.context.pause_event.is_set()
            or submission.get("worker_instance_id") != self.worker_instance_id
            or submission.get("task_generation") != self.context.task_generation
        ):
            session[f"comment_{'like' if kind == 'like' else 'post'}_result"] = "cancelled"
            self._finish_comment_business_locked(f"comment_{kind}_cancelled")
            return
        try:
            result = future.result()
        except Exception as exc:
            result = None
            failure_reason = type(exc).__name__
        else:
            failure_reason = str(getattr(result, "message", "") or "command_failed")
            if isinstance(result, DeviceActionResult):
                self.context.last_action_result = result.to_dict()
                if result.action in {"comment_post_input", "comment_post_send"}:
                    self.context.action_result_history = (
                        self.context.action_result_history + [result.to_dict()]
                    )[-50:]
        if not isinstance(result, DeviceActionResult) or not result.success:
            if kind == "post_input":
                self._record_comment_send_trace_locked(
                    "post_input_future_result", success=False,
                    message=failure_reason,
                    command_return_code=getattr(result, "command_return_code", None),
                    action_phase_before=self._action_phase,
                )
            elif kind == "post_send":
                self._record_comment_send_trace_locked(
                    "post_send_future_result", success=False,
                    message=failure_reason,
                    return_code=getattr(result, "command_return_code", None),
                )
            result_key = "comment_like_result" if kind == "like" else "comment_post_result"
            session[result_key] = f"failed:{failure_reason}"
            self._finish_comment_business_locked(f"comment_{kind}_failed")
            if kind in {"post_input", "post_send"}:
                session["comment_business_abandoned"] = True
                self._set_action_phase_locked("comment_exit_observe", "comment_exit_observe")
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
            return
        self._invalidate_observation_locked(f"comment_{kind}_completed")
        self._rate.force_full("BURST")
        self.context.next_observe_at = 0.0
        if kind == "post_input":
            session["comment_post_settle_attempt"] = 0
            recoverable = self._start_recoverable_wait_locked(
                kind="comment_input",
                stage="comment_input_wait",
                continuity_key=str(session.get("operation_id") or "comment_input"),
                message="评论输入框或发送目标波动，等待8秒；恢复则继续同一文本",
            )
            session["comment_post_settle_deadline"] = float(
                recoverable["deadline_monotonic"]
            )
            self._record_comment_send_trace_locked(
                "post_input_future_result", success=True,
                message=str(result.message or ""),
                command_return_code=result.command_return_code,
                action_phase_before=self._action_phase,
            )
            self._record_comment_send_trace_locked(
                "input_full_wait", settle_attempt=0,
                deadline_remaining_ms=int(_COMMENT_POST_INPUT_SETTLE_WINDOW_SECONDS * 1000),
                ime_active=bool(session.get("comment_post_ime_active")),
            )
        elif kind == "post_send":
            session["comment_post_send_confirm_attempt"] = 0
            session["comment_post_send_confirm_deadline"] = (
                self._monotonic_clock() + _COMMENT_POST_SEND_CONFIRM_WINDOW_SECONDS
            )
            self._record_comment_send_trace_locked(
                "post_send_future_result", success=True,
                message=str(result.message or ""),
                return_code=result.command_return_code,
            )
            self._record_comment_send_trace_locked(
                "send_confirm_wait",
                deadline_remaining_ms=int(
                    _COMMENT_POST_SEND_CONFIRM_WINDOW_SECONDS * 1000
                ),
            )
        next_phase = {
            "like": "comment_like_confirm",
            "post_input": "comment_post_input_confirm",
            "post_send": "comment_post_send_confirm",
        }[kind]
        self._set_action_phase_locked(
            next_phase,
            (
                "发表评论 · 发送 Tap 已下发"
                if kind == "post_send"
                else "发表评论 · 等待输入框稳定 0/3"
                if kind == "post_input"
                else next_phase
            ),
        )

    def _maybe_start_comment_business_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = self._comment_browse_session
        if (
            self._action_phase != "comment_browsing"
            or self._comment_business_future is not None
            or not self._owned_comment_panel_observation_locked(observation)
        ):
            return False
        if session.get("comment_like_assigned") and not session.get("comment_like_attempted"):
            candidates = _comment_like_candidates_from_xml(
                str(observation.diagnostic_raw_xml or ""),
                keyword_enabled=bool(session.get("comment_keyword_like_enabled")),
                keywords=session.get("comment_like_keywords") or (),
                excludes=session.get("comment_exclude_words") or (),
            )
            if candidates:
                target = dict(self._action_rng.choice(candidates))
                geometry = _comment_xml_geometry(str(observation.diagnostic_raw_xml or ""))
                if geometry is not None:
                    target.update({
                        "bounds": tuple(target["like_bounds"]),
                        "screen_size": geometry[1],
                    })
                    if self._queue_comment_business_locked(observation, "like", target):
                        return True
            elif not session.get("comment_keyword_like_enabled"):
                session["comment_like_attempted"] = True
                session["comment_like_result"] = "failed:no_safe_comment"
        if session.get("comment_post_assigned") and not session.get("comment_post_attempted"):
            content = str(session.get("comment_post_content") or "")
            composer = _comment_composer_from_xml(str(observation.diagnostic_raw_xml or ""))
            supports_text = getattr(self._scroll_controller, "supports_text", None)
            self._record_comment_send_trace_locked(
                "post_input_prepare",
                post_assigned=bool(session.get("comment_post_assigned")),
                post_attempted=bool(session.get("comment_post_attempted")),
                comment_business_busy=bool(session.get("comment_business_busy")),
                comment_business_future_present=self._comment_business_future is not None,
                comment_scroll_future_present=self._comment_scroll_future is not None,
                scroll_due_now=bool(session.get("comment_next_scroll_due_seconds") is not None),
                composer_available=composer is not None, source=observation.source,
                composer_phase="collapsed",
                candidate_count=1 if composer is not None else 0,
                focused_candidate_count=1 if composer and composer.get("focused") else 0,
                selected_focused=bool(composer and composer.get("focused")),
                initial_branch_signature_suffix=(
                    _comment_branch_signature_suffix(
                        composer.get("branch_signature") or ()
                    ) if composer else ""
                ),
                active_branch_signature_suffix="",
                observation_generation=observation.observation_generation,
                page_revision=observation.page_revision,
            )
            if not content:
                session["comment_post_attempted"] = True
                session["comment_post_result"] = "failed:empty_comment_pool"
            elif composer is None:
                session["comment_post_attempted"] = True
                session["comment_post_result"] = "failed:composer_unavailable"
            elif not callable(supports_text) or not supports_text(content):
                session["comment_post_attempted"] = True
                session["comment_post_result"] = "failed:input_capability_unavailable"
                self.context.current_action = "✗ 发表评论 · 输入能力不可用"
                self._record_comment_business_result_locked(
                    "comment_post",
                    False,
                    "skipped",
                    self.context.current_action,
                    error_code="input_capability_unavailable",
                )
            else:
                branch_signature = tuple(composer.get("branch_signature") or ())
                resource_id = str(composer.get("resource_id") or "")
                if not resource_id or not branch_signature:
                    session["comment_post_attempted"] = True
                    session["comment_post_result"] = "failed:composer_identity_unavailable"
                else:
                    session["comment_post_initial_composer_resource_id"] = resource_id
                    session["comment_post_initial_composer_branch_signature"] = branch_signature
                    target = {
                        "bounds": tuple(composer["bounds"]),
                        "screen_size": tuple(composer["screen_size"]),
                        "content": content,
                        "initial_composer_resource_id": resource_id,
                        "initial_composer_branch_signature": branch_signature,
                    }
                    if self._queue_comment_business_locked(observation, "post_input", target):
                        return True
            if session.get("comment_post_result") in {
                "failed:empty_comment_pool",
                "failed:composer_unavailable",
                "failed:input_capability_unavailable",
                "failed:composer_identity_unavailable",
            }:
                self._record_comment_send_trace_locked(
                    "terminal",
                    result="failed",
                    content=content,
                    reason=str(session.get("comment_post_result") or "failed"),
                )
        return False

    def _tick_comment_browse_locked(self, now: float) -> bool:
        session = self._comment_browse_session
        if not session.get("active"):
            return False
        self._poll_comment_business_future_locked()
        self._poll_comment_scroll_future_locked()
        if self._action_phase in {
            "comment_post_input_confirm",
            "comment_post_input_settle",
        }:
            deadline = float(session.get("comment_post_settle_deadline") or 0.0)
            if deadline and now >= deadline:
                self._fail_comment_post_input_settle_timeout_locked()
                return True
        if self._action_phase == "comment_post_send_confirm":
            deadline = float(
                session.get("comment_post_send_confirm_deadline") or 0.0
            )
            if deadline and now >= deadline:
                self._fail_comment_post_send_confirm_locked()
                return True
        if session.get("comment_business_busy"):
            session["comment_last_tick"] = now
            return True
        last_tick = float(session.get("comment_last_tick") or now)
        elapsed_delta = max(0.0, now - last_tick)
        planned = float(session.get("comment_dwell_planned_seconds") or 0.0)
        elapsed = min(
            planned,
            float(session.get("comment_dwell_elapsed_seconds") or 0.0) + elapsed_delta,
        )
        session["comment_last_tick"] = now
        session["comment_dwell_elapsed_seconds"] = elapsed
        session["comment_dwell_remaining_seconds"] = max(0.0, planned - elapsed)
        if elapsed >= planned:
            queued_future = self._comment_scroll_future
            queued_cancelled = False
            if self._action_phase == "comment_scroll_queued" and (
                queued_future is None or not queued_future.running()
            ):
                self._comment_scroll_cancel_event.set()
                queued_cancelled = queued_future is None or queued_future.cancel()
                if queued_cancelled:
                    self._comment_scroll_future = None
                    self._comment_scroll_submission = None
                    session["comment_next_scroll_due_seconds"] = None
            if self._action_phase == "comment_browsing" or queued_cancelled:
                self._set_action_phase_locked("comment_exit_observe", "comment_exit_observe")
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
        elif self._action_phase == "comment_browsing":
            next_due = session.get("comment_next_scroll_due_seconds")
            if (
                next_due is not None
                and int(session.get("comment_scroll_executed") or 0)
                < int(session.get("comment_scroll_target") or 0)
                and elapsed >= float(next_due)
            ):
                self._set_action_phase_locked(
                    "comment_scroll_observe", "comment_scroll_observe"
                )
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
        return True

    def _build_comment_scroll_plan_locked(
        self,
        observation: PageObservationResult,
    ) -> dict[str, Any] | None:
        raw_xml = str(observation.diagnostic_raw_xml or "")
        if not raw_xml:
            return None
        try:
            root = ElementTree.fromstring(raw_xml)
        except ElementTree.ParseError:
            return None
        nodes_with_bounds = [
            (node, parse_bounds(node.attrib.get("bounds")))
            for node in root.iter()
        ]
        bounded = [(node, rect) for node, rect in nodes_with_bounds if rect is not None]
        if not bounded:
            return None
        screen_width = max(rect[2] for _node, rect in bounded)
        screen_height = max(rect[3] for _node, rect in bounded)
        containers = []
        for node, rect in bounded:
            class_name = str(node.attrib.get("class") or "")
            if not (
                class_name.endswith("RecyclerView")
                and node.attrib.get("scrollable") == "true"
                and node.attrib.get("enabled", "true") == "true"
                and node.attrib.get("visible-to-user", "true") == "true"
                and 0 <= rect[0] < rect[2] <= screen_width
                and 0 <= rect[1] < rect[3] <= screen_height
            ):
                continue
            children = []
            for child in list(node):
                child_rect = parse_bounds(child.attrib.get("bounds"))
                if child_rect is None:
                    continue
                if (
                    rect[0] <= child_rect[0] < child_rect[2] <= rect[2]
                    and rect[1] <= child_rect[1] < child_rect[3] <= rect[3]
                    and child.attrib.get("enabled", "true") == "true"
                    and child.attrib.get("visible-to-user", "true") == "true"
                ):
                    children.append(child_rect)
            if len(children) >= 2:
                containers.append((node, rect, children))
        if not containers:
            return None
        container, container_rect, children = max(
            containers,
            key=lambda item: (item[1][2] - item[1][0]) * (item[1][3] - item[1][1]),
        )
        heights = sorted(rect[3] - rect[1] for rect in children)
        median_height = heights[len(heights) // 2]
        substantial = [
            rect for rect in children if (rect[3] - rect[1]) * 2 >= median_height
        ]
        if len(substantial) < 2:
            return None
        top_item, bottom_item = substantial[0], substantial[-1]
        x_low = max(container_rect[0], top_item[0], bottom_item[0])
        x_high = min(container_rect[2], top_item[2], bottom_item[2])
        if x_low >= x_high:
            return None
        forbidden_rects = []
        for descendant in container.iter():
            attrs = descendant.attrib
            rect = parse_bounds(attrs.get("bounds"))
            if rect is None or rect in substantial:
                continue
            class_name = str(attrs.get("class") or "")
            content_desc = str(attrs.get("content-desc") or "").strip()
            if not (
                class_name.endswith("EditText")
                or attrs.get("focused") == "true"
                or attrs.get("password") == "true"
                or attrs.get("clickable") == "true"
                or content_desc.startswith(("赞", "踩"))
            ):
                continue
            left, top = max(x_low, rect[0]), max(container_rect[1], rect[1])
            right, bottom = min(x_high, rect[2]), min(container_rect[3], rect[3])
            if left < right and top < bottom:
                forbidden_rects.append((left, top, right, bottom))

        point_margin = max(6, min(20, screen_width // 100))
        minimum_segment_width = max(24, screen_width // 20)
        y_margin = max(4, min(20, median_height // 8))
        start_range = (
            max(container_rect[1], top_item[1]) + y_margin,
            min(container_rect[3], bottom_item[3]) - y_margin - 1,
        )
        end_range = (
            max(container_rect[1], top_item[1]) + y_margin,
            min(container_rect[3], top_item[3]) - y_margin - 1,
        )
        minimum_distance = 80
        maximum_distance = (container_rect[3] - container_rect[1]) * 3 // 4
        maximum_x_drift = screen_width // 8
        if start_range[0] > start_range[1] or end_range[0] > end_range[1]:
            return None

        def safe_segments_at(y: int) -> list[tuple[int, int]]:
            segments = [(x_low, x_high)]
            for left, top, right, bottom in forbidden_rects:
                if not top <= y <= bottom:
                    continue
                next_segments = []
                for segment_left, segment_right in segments:
                    if right <= segment_left or left >= segment_right:
                        next_segments.append((segment_left, segment_right))
                        continue
                    if segment_left < left:
                        next_segments.append((segment_left, left))
                    if right < segment_right:
                        next_segments.append((right, segment_right))
                segments = next_segments
            return [
                (left + point_margin, right - point_margin - 1)
                for left, right in segments
                if right - left >= minimum_segment_width
                and left + point_margin <= right - point_margin - 1
            ]

        sampled_point: tuple[int, int, int, int] | None = None
        for _attempt in range(128):
            distance_high = min(maximum_distance, start_range[1] - end_range[0])
            if minimum_distance > distance_high:
                return None
            distance = self._action_rng.randint(minimum_distance, distance_high)
            start_low = max(start_range[0], end_range[0] + distance)
            if start_low > start_range[1]:
                continue
            start_y = self._action_rng.randint(start_low, start_range[1])
            end_y = start_y - distance
            start_segments = safe_segments_at(start_y)
            end_segments = safe_segments_at(end_y)
            if not start_segments or not end_segments:
                continue
            start_left, start_right = self._action_rng.choice(start_segments)
            start_x = self._action_rng.randint(start_left, start_right)
            end_segments = [
                (max(left, start_x - maximum_x_drift), min(right, start_x + maximum_x_drift))
                for left, right in end_segments
                if max(left, start_x - maximum_x_drift) <= min(right, start_x + maximum_x_drift)
            ]
            if not end_segments:
                continue
            end_left, end_right = self._action_rng.choice(end_segments)
            end_x = self._action_rng.randint(end_left, end_right)
            sampled_point = start_x, start_y, end_x, end_y
            break
        if sampled_point is None:
            return None
        start_x, start_y, end_x, end_y = sampled_point
        # Sample duration only after the existing safe geometry is final.
        quick_flick = (
            (start_y - end_y) * 20 >= (container_rect[3] - container_rect[1]) * 3
            and self._action_rng.random() < .20
        )
        return {
            "start_x": start_x,
            "start_y": start_y,
            "end_x": end_x,
            "end_y": end_y,
            "duration_ms": self._action_rng.randint(120, 200) if quick_flick else self._action_rng.randint(280, 420),
            "gesture_style": "comment_browse",
            "screen_width": screen_width,
            "screen_height": screen_height,
            "source": "dynamic",
            "validation_status": "valid",
            "serial": self.state.serial,
            "worker_instance_id": self.worker_instance_id,
            "operation_id": uuid4().hex,
            "task_generation": self.context.task_generation,
            "connection_generation": self.config.connection_generation,
            "session_generation": int(observation.session_generation or 0),
            "observation_generation": int(observation.observation_generation or 0),
            "page_revision": int(observation.page_revision or 0),
            "page_family": str(observation.page_family or ""),
            "interaction_scope": "none",
            "action_binding_method": "comment_session",
            "action_binding_value": str(
                self._comment_browse_session.get("operation_id") or ""
            ),
            "video_identity": str(
                self._comment_browse_session.get("parent_video_identity") or ""
            ),
            "plan_created_monotonic": self._monotonic_clock(),
            "action_type": "comment_scroll",
            "cache_invalidation_reason": "before_comment_scroll_dispatch",
        }

    def _complete_comment_scroll_locked(self) -> None:
        session = self._comment_browse_session
        if not session.get("active"):
            return
        executed = int(session.get("comment_scroll_executed") or 0) + 1
        target = int(session.get("comment_scroll_target") or 0)
        session["comment_scroll_executed"] = executed
        session["comment_next_scroll_due_seconds"] = None
        if executed >= target:
            return
        due_schedule = session.get("comment_scroll_due_seconds") or ()
        if executed < len(due_schedule):
            session["comment_next_scroll_due_seconds"] = float(due_schedule[executed])

    def _queue_comment_scroll_locked(
        self,
        observation: PageObservationResult,
        plan: Mapping[str, Any],
    ) -> bool:
        if self._comment_scroll_future is not None:
            return True
        if self._action_resource is None or self._scroll_controller is None:
            self._comment_browse_session["comment_next_scroll_due_seconds"] = None
            self._set_action_phase_locked("comment_browsing", "comment_scroll_unavailable")
            return False
        operation_id = str(plan.get("operation_id") or "")
        submission = (
            operation_id,
            self.worker_instance_id,
            self.context.task_generation,
            self.context.observation_generation,
            int(observation.page_revision or 0),
            self.config.connection_generation,
            int(observation.session_generation or 0),
            str(self._comment_browse_session.get("operation_id") or ""),
        )
        self._comment_scroll_cancel_event = threading.Event()
        self._comment_scroll_submission = submission
        self._comment_browse_session.update({
            "latest_page_revision": int(observation.page_revision or 0),
            "latest_observation_generation": int(observation.observation_generation or 0),
            "latest_raw_xml": str(observation.diagnostic_raw_xml or ""),
        })

        def execute_comment_scroll():
            with self._lock:
                session = self._comment_browse_session
                now = self._monotonic_clock()
                planned = float(session.get("comment_dwell_planned_seconds") or 0.0)
                elapsed = min(
                    planned,
                    float(session.get("comment_dwell_elapsed_seconds") or 0.0)
                    + max(0.0, now - float(session.get("comment_last_tick") or now)),
                )
                remaining = max(0.0, planned - elapsed)
                current_session_generation = int((
                    self.context.observation_diagnostics.get("session_generation")
                    if "session_generation" in self.context.observation_diagnostics
                    else session.get("session_generation")
                ) or 0)
                current = bool(
                    session.get("active")
                    and self._comment_scroll_submission == submission
                    and self._action_phase == "comment_scroll_queued"
                    and not self.context.stop_event.is_set()
                    and not self.context.pause_event.is_set()
                    and not self._comment_scroll_cancel_event.is_set()
                    and self.state.serial == session.get("serial")
                    and self.worker_instance_id == session.get("worker_instance_id") == submission[1]
                    and str(plan.get("operation_id") or "") == submission[0]
                    and str(session.get("operation_id") or "") == submission[7]
                    and str(plan.get("action_binding_value") or "") == submission[7]
                    and self.context.task_generation == session.get("task_generation") == submission[2]
                    and self.config.connection_generation
                    == session.get("connection_generation")
                    == submission[5]
                    and current_session_generation
                    == int(session.get("session_generation") or 0)
                    == submission[6]
                    and self.context.observation_generation == submission[3]
                    and int(session.get("latest_observation_generation") or 0) == submission[3]
                    and int(session.get("latest_page_revision") or 0) == submission[4]
                    and float(session.get("comment_dwell_elapsed_seconds") or 0.0) < planned
                    and float(session.get("comment_dwell_remaining_seconds") or 0.0) > 0.0
                    and elapsed < planned
                    and remaining > 0.0
                )
            if not current:
                raise _PlanExecutionPrevented("comment_scroll_stale", soft=True)
            return self._scroll_controller.scroll_next(self.state.serial, dict(plan))

        try:
            future = self._action_resource.submit(
                self.state.serial,
                AdbPriority.WORKER,
                execute_comment_scroll,
                self._comment_scroll_cancel_event,
            )
        except (ResourceQueueFull, RuntimeError):
            self._comment_scroll_submission = None
            self._comment_browse_session["comment_next_scroll_due_seconds"] = None
            self._set_action_phase_locked("comment_browsing", "comment_scroll_deferred")
            return False
        self._comment_scroll_future = future
        self._set_action_phase_locked("comment_scroll_queued", "comment_scroll_queued")
        future.add_done_callback(lambda _done: self._signal_worker())
        return True

    def _poll_comment_scroll_future_locked(self) -> None:
        future = self._comment_scroll_future
        if future is None or not future.done():
            return
        submission = self._comment_scroll_submission
        self._comment_scroll_future = None
        self._comment_scroll_submission = None
        if not self._comment_browse_session.get("active"):
            return
        if (
            submission is None
            or self.context.stop_event.is_set()
            or self.context.pause_event.is_set()
            or submission[1] != self.worker_instance_id
            or submission[2] != self.context.task_generation
        ):
            return
        try:
            result = future.result()
        except Exception:
            self._comment_browse_session["comment_next_scroll_due_seconds"] = None
            self._set_action_phase_locked("comment_browsing", "comment_scroll_skipped")
            return
        if not bool(getattr(result, "ok", False)):
            self._comment_browse_session["comment_next_scroll_due_seconds"] = None
            self._set_action_phase_locked("comment_browsing", "comment_scroll_failed")
            return
        self._complete_comment_scroll_locked()
        self._invalidate_observation_locked("comment_scroll_completed")
        self._rate.force_full("BURST")
        self.context.next_observe_at = 0.0
        self._set_action_phase_locked("comment_scroll_confirm", "comment_scroll_confirm")

    def _remember_feed_interaction_locked(self) -> None:
        binding = self._current_action_binding_locked()
        if binding[0] and binding[1]:
            self._feed_interaction_history.add(binding)
            if len(self._feed_interaction_history) > 256:
                self._feed_interaction_history.pop()

    def _start_dwell_locked(
        self,
        observation: PageObservationResult,
        *,
        preserve_remaining: bool = False,
        stable_binding_reset: bool = False,
        new_action_lifecycle: bool = True,
        start_reason: str = "",
    ) -> None:
        self._clear_caption_recheck_locked()
        if self.context.action_operation_id in self._terminal_action_results:
            self.context.action_operation_id = ""
        now = self._monotonic_clock()
        if not preserve_remaining:
            if new_action_lifecycle:
                self._degraded_stable_reset_used = stable_binding_reset
                self._feed_action_lifecycle_index += 1
            elif not stable_binding_reset:
                self._feed_action_lifecycle_index += 1
            elif stable_binding_reset:
                self._degraded_stable_reset_used = True
            if new_action_lifecycle or not stable_binding_reset:
                self.context.safe_gesture_diagnostics["safe_retry_count"] = 0
            self.context.dwell_item_index += 1
            dwell_source = dwell_source_for(str(observation.page_family or ""))
            if dwell_source == "feed_interstitial_ms":
                dwell_ms = ParameterSampler.sample_integer_milliseconds(
                    self._action_rng,
                    self._interstitial_dwell_ms_range,
                )
                self.context.dwell_planned_ms = dwell_ms
                self.context.dwell_elapsed_ms = 0
                self.context.dwell_remaining_ms = dwell_ms
                self.context.dwell_deadline_monotonic = now + dwell_ms / 1000.0
                self.context.dwell_source = "feed_interstitial_ms"
                self.context.dwell_planned_seconds = dwell_ms / 1000.0
                self.context.dwell_elapsed_seconds = 0.0
                self.context.dwell_remaining_seconds = dwell_ms / 1000.0
            else:
                dwell = self._action_rng.uniform(*self._dwell_range)
                self.context.dwell_planned_seconds = dwell
                self.context.dwell_elapsed_seconds = 0.0
                self.context.dwell_remaining_seconds = dwell
                self.context.dwell_planned_ms = max(0, int(math.ceil(dwell * 1000)))
                self.context.dwell_elapsed_ms = 0
                self.context.dwell_remaining_ms = self.context.dwell_planned_ms
                self.context.dwell_deadline_monotonic = 0.0
                self.context.dwell_source = "feed_video"
            self.context.dwell_started_at = self._wall_clock()
        elif self.context.dwell_source == "feed_interstitial_ms":
            self.context.dwell_deadline_monotonic = (
                now + max(0, int(self.context.dwell_remaining_ms or 0)) / 1000.0
            )
            self._refresh_interstitial_dwell_locked(now)
        self.context.current_video_signature = observation.video_signature
        self.context.current_video_signature_full = observation.video_signature_full
        self.context.current_video_identity_signature = observation.video_identity_signature
        self.context.current_video_signature_confidence = observation.video_signature_confidence
        binding_method, binding_value = _observation_action_binding(observation)
        self.context.current_action_binding_method = binding_method
        self.context.current_action_binding_value = binding_value
        diagnostics = dict(self.context.safe_gesture_diagnostics)
        if not preserve_remaining:
            diagnostics.update({
                "dwell_start_reason": str(
                    start_reason
                    or (
                        "stable_binding_change"
                        if stable_binding_reset
                        else "new_action_lifecycle"
                        if new_action_lifecycle
                        else "binding_change"
                    )
                ),
                "dwell_start_count": int(diagnostics.get("dwell_start_count") or 0) + 1,
                "dwell_binding_initial": binding_value,
                "dwell_binding_latest": binding_value,
                "dwell_binding_at_pre_swipe": "",
                "fingerprint_changed_during_dwell": False,
            })
        elif start_reason:
            diagnostics["dwell_start_reason"] = start_reason
        self.context.safe_gesture_diagnostics = diagnostics
        self.context.command_was_sent = False
        self.context.signature_before = observation.video_signature
        self.context.signature_before_full = observation.video_signature_full
        self.context.identity_before = observation.video_identity_signature
        self.context.signature_before_confidence = observation.video_signature_confidence
        self.context.confirmation_method = confirmation_method_for(
            str(observation.page_family or ""),
            binding_method,
        )
        if (
            not preserve_remaining
            and self._scheduled_interaction_lifecycle_index
            != self._feed_action_lifecycle_index
        ):
            self._assign_feed_interaction_plan_locked(observation)
            self._scheduled_feed_interaction = ""
        self._transition_before_observation = observation
        self._transition_stable_candidate = None
        self._action_page_before = observation.page_type
        self._action_raw_page_before = observation.raw_page_type
        self.context.signature_after = ""
        self.context.signature_after_full = ""
        self.context.identity_after = ""
        self.context.signature_after_confidence = 0.0
        self._dwell_last_tick = now
        self._set_action_phase_locked(
            "dwelling",
            "interstitial_dwell_ms"
            if self.context.dwell_source == "feed_interstitial_ms"
            else "dwelling",
        )

    def _apply_current_video_locked(self, observation: PageObservationResult) -> None:
        self.context.current_video_signature = observation.video_signature
        self.context.current_video_signature_full = observation.video_signature_full
        self.context.current_video_identity_signature = observation.video_identity_signature
        self.context.current_video_signature_confidence = observation.video_signature_confidence
        binding_method, binding_value = _observation_action_binding(observation)
        self.context.current_action_binding_method = binding_method
        self.context.current_action_binding_value = binding_value

    def _tick_action_locked(self, now: float) -> None:
        if self.context.task_generation != self._action_task_generation:
            self.context.stale_action_result_count += 1
            self._fail_action_locked("swipe_result_stale", "task generation changed; pending dwell/action was discarded", stale_result_rejected=True)
            return
        recoverable = self.context.recoverable_task_context
        if self.context.app_recovery_isolated:
            self.context.next_observe_at = float("inf")
            return
        if (
            self._action_phase == "app_recovery_cooldown"
            and recoverable
            and now >= float(recoverable.get("deadline_monotonic") or float("inf"))
        ):
            self._queue_app_recovery_locked(
                str(recoverable.get("continuity_key") or "app_recovery_retry")
            )
            return
        if (
            self._action_phase == "item_action_wait"
            and recoverable.get("kind") == "item_action"
            and now >= float(recoverable.get("deadline_monotonic") or float("inf"))
        ):
            action = str(recoverable.get("action") or self._active_feed_interaction)
            self._finish_feed_interaction_locked(action)
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._clear_recoverable_wait_locked(
                emit_stage="item_action_skipped",
                message="当前操作仍不可用，已仅跳过该操作并继续当前任务",
            )
            self._set_action_phase_locked("pre_swipe_observe", "item_action_skipped")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
            return
        if (
            recoverable
            and now >= float(recoverable.get("deadline_monotonic") or float("inf"))
            and not recoverable.get("deadline_full_requested")
            and recoverable.get("stage") not in {
                "app_recovery_queued", "app_recovery_cooldown",
                "app_recovery_isolated", "item_action_wait",
            }
        ):
            recoverable["deadline_full_requested"] = True
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
        if self._tick_comment_browse_locked(now):
            return
        if (
            self._destination_handoff
            and now >= float(self._destination_handoff.get("deadline_monotonic") or 0.0)
        ):
            self._recover_destination_capability_timeout_locked(
                "destination capability remained unavailable within absolute handoff deadline",
            )
            return
        if self._action_phase == "observation" and self.context.current_action == "startup_delay":
            planned = self.context.startup_delay_planned_seconds
            remaining = max(0.0, self._action_not_before - now)
            self.context.startup_delay_remaining_seconds = remaining
            self.context.startup_delay_elapsed_seconds = min(
                planned, max(0.0, planned - remaining)
            )
            if now >= self._action_not_before:
                self.context.current_action = "observation"
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
        elif self._action_phase == "dwelling":
            if self.context.dwell_source == "feed_interstitial_ms":
                self._refresh_interstitial_dwell_locked(now)
                expired = self.context.dwell_remaining_ms <= 0
            else:
                elapsed = max(0.0, now - self._dwell_last_tick)
                self._dwell_last_tick = now
                self.context.dwell_elapsed_seconds = min(
                    self.context.dwell_planned_seconds,
                    self.context.dwell_elapsed_seconds + elapsed,
                )
                self.context.dwell_remaining_seconds = max(
                    0.0,
                    self.context.dwell_planned_seconds - self.context.dwell_elapsed_seconds,
                )
                self.context.dwell_elapsed_ms = max(
                    0,
                    int(self.context.dwell_elapsed_seconds * 1000),
                )
                self.context.dwell_remaining_ms = max(
                    0,
                    int(math.ceil(self.context.dwell_remaining_seconds * 1000)),
                )
                expired = self.context.dwell_remaining_seconds <= 0
            like_due = bool(
                self.context.dwell_source == "feed_video"
                and self._feed_interaction_plan.get("like_assigned")
                and not self._feed_interaction_plan.get("like_executed")
                and self._feed_interaction_plan.get("like_due_elapsed_seconds") is not None
                and float(self.context.dwell_elapsed_seconds or 0.0)
                >= float(self._feed_interaction_plan["like_due_elapsed_seconds"])
            )
            favorite_due = bool(
                self.context.dwell_source == "feed_video"
                and self._feed_interaction_plan.get("favorite_assigned")
                and not self._feed_interaction_plan.get("favorite_executed")
                and self._feed_interaction_plan.get("favorite_due_elapsed_seconds") is not None
                and float(self.context.dwell_elapsed_seconds or 0.0)
                >= float(self._feed_interaction_plan["favorite_due_elapsed_seconds"])
            )
            comment_due = bool(
                self.context.dwell_source == "feed_video"
                and self._feed_interaction_plan.get("comment_assigned")
                and not self._feed_interaction_plan.get("comment_executed")
                and self._feed_interaction_plan.get("comment_due_elapsed_seconds") is not None
                and float(self.context.dwell_elapsed_seconds or 0.0)
                >= float(self._feed_interaction_plan["comment_due_elapsed_seconds"])
            )
            if expired or comment_due or like_due or favorite_due:
                self._scheduled_feed_interaction = self._next_feed_interaction_locked(
                    comment_due=comment_due,
                    like_due=like_due,
                    favorite_due=favorite_due,
                )
                self._set_action_phase_locked("pre_swipe_observe", "pre_swipe_observe")
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
        elif self._action_phase == "swipe_queued" and self._action_future and self._action_future.running():
            self._set_action_phase_locked("swiping", "swiping")
        elif self._action_phase == "interaction_queued" and self._action_future and self._action_future.running():
            self._set_action_phase_locked("interacting", self._active_feed_interaction)
        elif self._action_phase == "interaction_confirming" and self._confirmation_deadline and now >= self._confirmation_deadline:
            self._finish_feed_interaction_locked(self._active_feed_interaction)
            self._record_feed_action_result_locked(
                False,
                "failed",
                "Fresh Full interaction confirmation timed out",
                error_code="interaction_confirmation_timeout",
                command_success=True,
            )
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._confirmation_deadline = 0.0
            self._set_action_phase_locked("pre_swipe_observe", "interaction_timeout_reobserve")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
        elif self._action_phase == "confirming" and self._confirmation_deadline and now >= self._confirmation_deadline:
            if self._fallback_recovery_allowed_locked():
                self._enter_action_reobserve_locked(
                    "post_swipe_observe_timeout",
                    "post-swipe Full Observe did not reach a terminal result before deadline",
                    adb_sent=True,
                )
            elif self._confirmation_reobserving_locked():
                self._fail_action_locked(
                    "post_swipe_observe_timeout",
                    "post-swipe Fresh Full reobserve did not reach a reliable result before deadline",
                    command_success=True,
                )
            elif self._post_swipe_reobserve_safe_locked():
                self._enter_action_reobserve_locked(
                    "post_swipe_observe_timeout",
                    "post-swipe Full Observe did not reach a terminal result before deadline",
                    adb_sent=True,
                    preserve_confirmation=True,
                )
            else:
                self._fail_action_locked("post_swipe_observe_timeout", "post-swipe Full Observe did not reach a terminal result before deadline", command_success=True)

    def _retry_pre_swipe_incomplete_locked(self, observation: PageObservationResult) -> bool:
        retryable = bool(
            self._action_phase in {"dwelling", "pre_swipe_observe"}
            and observation.observation_generation == self.context.observation_generation
            and observation.source == "full_observe"
            and observation.fresh
            and observation.result_category == "success"
            and not observation.ready
            and observation.foreground_known
            and observation.foreground_ok
            and not observation.blocking_overlay_present
            and not observation.editable_field_present
            and not observation.risk_control_present
            and not observation.error_code
            and not observation.error_message
            and (
                observation.page_type == "loading"
                or (
                    is_feed_only_scrollable_page(
                        observation.page_type,
                        allow_dwell=observation.page_policy_allow_dwell,
                        allow_scroll=observation.page_policy_allow_scroll,
                    )
                    and observation.vertical_feed_container_present
                    and observation.bottom_feed_navigation_present
                )
            )
        )
        if retryable:
            if self._action_phase == "pre_swipe_observe":
                continuity = (
                    f"{self.worker_instance_id}:{self.context.task_generation}:"
                    f"{self._feed_action_lifecycle_index}:pre_swipe"
                )
                self._start_recoverable_wait_locked(
                    kind="pre_swipe_not_ready",
                    stage="pre_swipe_not_ready_wait",
                    continuity_key=continuity,
                    message="推荐页暂不可操作，等待8秒后进入有限自动恢复",
                )
                if self._recoverable_wait_due_locked("pre_swipe_not_ready"):
                    self._abandon_feed_interaction_plan_locked(
                        "abandoned_pre_swipe_not_ready"
                    )
                    self._queue_app_recovery_locked("pre_swipe_not_ready_timeout")
                    return True
            self._set_interaction_scope_none_locked("page_change_pending")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
        return retryable

    def _handle_action_unconfirmed_locked(self, observation: PageObservationResult) -> None:
        if (
            self._destination_handoff
            and observation.error_code in _HARD_DEVICE_OBSERVATION_ERROR_CODES
        ):
            self._fail_destination_handoff_locked(
                "device_disconnected",
                observation.error_message or "device disconnected",
            )
            return
        if self._action_phase not in {"dwelling", "pre_swipe_observe", "confirming"}:
            return
        post_swipe = self._action_phase == "confirming"
        unsafe_page = any((
            observation.blocking_overlay_present,
            observation.editable_field_present,
            observation.risk_control_present,
        ))
        retryable_post_swipe_incomplete = bool(
            post_swipe
            and observation.observation_generation == self.context.observation_generation
            and not unsafe_page
            and (not observation.foreground_known or observation.foreground_ok)
            and (
                observation.result_category == "transient"
                or (
                    observation.source == "full_observe"
                    and observation.fresh
                    and observation.result_category == "success"
                    and not observation.ready
                    and observation.foreground_known
                    and observation.foreground_ok
                    and not observation.error_code
                    and not observation.error_message
                    and (
                        observation.page_type == "loading"
                        or self._post_swipe_incomplete_confirmation_wait_allowed_locked(
                            observation
                        )
                    )
                )
            )
        )
        binding_method, _binding_value = _observation_action_binding(observation)
        if post_swipe and observation.source == "full_observe":
            self.context.signature_after = observation.video_signature
            self.context.signature_after_full = observation.video_signature_full
            self.context.identity_after = observation.video_identity_signature
            self.context.signature_after_confidence = observation.video_signature_confidence
        if observation.error_code in _HARD_DEVICE_OBSERVATION_ERROR_CODES:
            self._fail_action_locked("device_disconnected", observation.error_message or "device disconnected", command_success=post_swipe)
        elif post_swipe and observation.cancelled:
            self._record_feed_action_result_locked(
                False, "cancelled", observation.error_message or "post-swipe Full Observe was cancelled",
                error_code="post_swipe_cancelled", command_success=True, cancelled=True,
            )
            self._begin_suspension_locked("post_swipe_cancelled")
            self.context.waiting_manual = True
            self.context.pause_event.set()
            self._set_action_phase_locked("waiting_manual", "waiting_manual")
            self._set_lifecycle("waiting_manual", "paused", "waiting_manual")
        elif post_swipe and observation.timed_out:
            if self._fallback_recovery_allowed_locked(observation):
                self._enter_action_reobserve_locked(
                    "post_swipe_observe_timeout",
                    observation.error_message or "post-swipe Full Observe timed out",
                    adb_sent=True,
                )
            elif self._confirmation_reobserving_locked():
                self._fail_action_locked(
                    "post_swipe_observe_timeout",
                    observation.error_message or "post-swipe Fresh Full reobserve timed out",
                    command_success=True,
                )
            elif self._post_swipe_reobserve_safe_locked(observation):
                self._enter_action_reobserve_locked(
                    "post_swipe_observe_timeout",
                    observation.error_message or "post-swipe Full Observe timed out",
                    adb_sent=True,
                    preserve_confirmation=True,
                )
            else:
                self._fail_action_locked("post_swipe_observe_timeout", observation.error_message or "post-swipe Full Observe timed out", command_success=True)
        elif retryable_post_swipe_incomplete:
            self._set_interaction_scope_none_locked("page_change_pending")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
            return
        elif self._retry_pre_swipe_incomplete_locked(observation):
            return
        elif post_swipe and observation.source == "full_observe" and not observation.fresh:
            self._fail_action_locked("post_swipe_not_fresh", "post-swipe Full Observe result is not fresh", command_success=True)
        elif observation.source != "full_observe":
            return
        elif observation.foreground_known and not observation.foreground_ok:
            code = "post_swipe_foreground_lost" if post_swipe else "unsafe_page"
            self._fail_action_locked(code, "foreground changed before action confirmation", command_success=post_swipe)
        elif post_swipe and (observation.risk_control_present or observation.blocking_overlay_present or observation.editable_field_present):
            self.context.action_on_unsafe_page_count += 1
            self._fail_action_locked("post_swipe_wrong_page", f"action blocked on page={observation.page_type}", command_success=True)
        elif observation.result_category == "success" and not is_feed_only_scrollable_page(observation.page_type) and observation.page_type != "unknown":
            self.context.action_on_unsafe_page_count += 1
            code = "post_swipe_wrong_page" if post_swipe else "unsafe_page"
            self._fail_action_locked(code, f"action blocked on page={observation.page_type}", command_success=post_swipe)
        elif (
            observation.result_category == "success"
            and binding_method == "content_structure_fingerprint"
            and not observation.safe_swipe_supported
        ):
            self._fail_action_locked(
                "transition_unconfirmed",
                "interstitial page capability is insufficient for transition confirmation",
                command_success=post_swipe,
            )
        elif observation.result_category == "success" and binding_method == "video_identity" and is_feed_only_scrollable_page(observation.page_type) and not observation.video_signature:
            self._fail_action_locked("signature_unavailable", "feed video signature is unavailable", command_success=post_swipe)
        elif observation.result_category == "success" and binding_method == "video_identity" and is_feed_only_scrollable_page(observation.page_type) and not observation.video_signature_full:
            self._fail_action_locked("signature_unavailable", "feed full video signature is unavailable", command_success=post_swipe)
        elif observation.result_category == "success" and binding_method == "video_identity" and is_feed_only_scrollable_page(observation.page_type) and not observation.video_identity_signature:
            self._fail_action_locked("signature_unavailable", "feed stable video identity is unavailable", command_success=post_swipe)
        elif observation.result_category == "success" and binding_method == "video_identity" and is_feed_only_scrollable_page(observation.page_type) and observation.video_signature_confidence < self.config.action_signature_confidence_threshold:
            self._fail_action_locked("signature_low_confidence", "feed video signature confidence is below action threshold", command_success=post_swipe)

    def _is_comment_panel_confirmation_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        expected_session_generation = int(
            self._action_timing.get("session_generation_before", 0.0) or 0
        )
        return bool(
            self._active_feed_interaction == "open_comment"
            and self._action_phase == "interaction_confirming"
            and observation.serial == self.state.serial
            and observation.worker_instance_id == self.worker_instance_id
            and observation.observation_generation == self.context.observation_generation
            and observation.task_generation == self.context.task_generation
            and observation.connection_generation == self.config.connection_generation
            and int(observation.session_generation or 0) == expected_session_generation
            and observation.source == "full_observe"
            and observation.result_category == "success"
            and observation.fresh
            and observation.foreground_known
            and observation.foreground_ok
            and not observation.transient
            and not observation.cancelled
            and not observation.timed_out
            and not observation.error_code
            and self._pending_open_comment_ownership_locked(observation) is not None
            and _task_owned_comment_page_expected(observation)
        )

    def _owned_comment_panel_observation_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = self._comment_browse_session
        if not session.get("active"):
            return False
        owned = bool(
            observation.serial == self.state.serial == session.get("serial")
            and observation.worker_instance_id
            == self.worker_instance_id
            == session.get("worker_instance_id")
            and bool(session.get("operation_id"))
            and str(session.get("operation_id"))
            == str(self.context.action_operation_id or "")
            and observation.task_generation
            == self.context.task_generation
            == session.get("task_generation")
            and observation.connection_generation
            == self.config.connection_generation
            == session.get("connection_generation")
            and int(observation.session_generation or 0)
            == int(session.get("session_generation") or 0)
            and observation.source == "full_observe"
            and observation.result_category == "success"
            and observation.fresh
            and observation.foreground_known
            and observation.foreground_ok
            and not observation.transient
            and not observation.cancelled
            and not observation.timed_out
            and not observation.error_code
        )
        if not owned:
            return False
        if _task_owned_comment_page_expected(observation):
            return True
        if not (
            self._action_phase in {
                "comment_post_input_confirm", "comment_post_input_settle",
                "comment_post_send_queued", "comment_post_send_confirm",
            }
            and session.get("comment_post_assigned")
            and session.get("comment_post_attempted")
            and not session.get("comment_post_result")
            and observation.raw_page_type == "comment_panel"
            and observation.observation_generation == self.context.observation_generation
            and not self.context.pause_event.is_set()
            and not self.context.stop_event.is_set()
            and not self._comment_business_cancel_event.is_set()
            and not self.context.observation_diagnostics.get("session_invalidated")
            and int(self.context.observation_diagnostics.get("session_generation", observation.session_generation) or 0)
            == int(session.get("session_generation") or 0)
        ):
            return False
        composer, _diagnostic = _comment_active_composer_from_xml(
            str(observation.diagnostic_raw_xml or ""),
            str(session.get("comment_post_active_composer_resource_id")
                or session.get("comment_post_initial_composer_resource_id") or ""),
            tuple(session.get("comment_post_initial_composer_branch_signature") or ()),
            active_branch_signature=tuple(session.get("comment_post_active_composer_branch_signature") or ()),
        )
        # This authorizes the existing bounded settle, not a Send. The original
        # transaction still requires a unique current send target and final check.
        return bool(
            composer is not None
            and session.get("comment_post_content")
            and composer.get("text") == session.get("comment_post_content")
            and _task_owned_comment_page_expected(observation, active_composer=composer)
        )

    def _allowed_owned_comment_observation_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        return bool(
            self._is_comment_panel_confirmation_locked(observation)
            or self._owned_comment_panel_observation_locked(observation)
        )

    def _handle_interaction_confirmation_locked(
        self,
        observation: PageObservationResult,
    ) -> None:
        action = self._active_feed_interaction
        if action == "open_comment" and self._is_comment_panel_confirmation_locked(observation):
            if not self._activate_comment_browse_locked(observation):
                self._fail_action_locked(
                    "comment_session_ownership_invalid",
                    "comment panel confirmation did not match the dispatched open_comment ownership",
                    command_success=True,
                )
                return
            self._finish_feed_interaction_locked(action)
            self._record_feed_action_result_locked(
                True,
                "confirmed",
                "comment panel confirmed by the current classifier contract",
                command_success=True,
                confirmation_success=True,
                observation=observation,
            )
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._confirmation_deadline = 0.0
            self._maybe_start_comment_business_locked(observation)
            return

        current_session_generation = int((
            self.context.observation_diagnostics.get("session_generation")
            if "session_generation" in self.context.observation_diagnostics
            else observation.session_generation
        ) or 0)
        safe = is_action_safe_observation(
            observation,
            current_generation=self.context.observation_generation,
            page_change_pending=self.context.page_change_confirmation_pending,
            session_invalidated=bool(
                self.context.observation_diagnostics.get("session_invalidated")
            ),
            signature_confidence_threshold=self.config.action_signature_confidence_threshold,
            action_type=action,
            current_worker_instance_id=self.worker_instance_id,
            current_task_generation=self.context.task_generation,
            current_connection_generation=self.config.connection_generation,
            current_session_generation=current_session_generation,
        )
        same_binding = bool(
            _observation_action_binding(observation)
            == self._current_action_binding_locked()
        )
        if action in {"like_double_tap", "favorite_tap"} and safe and same_binding:
            self._finish_feed_interaction_locked(action)
            if action == "like_double_tap":
                result_tap_count = getattr(self._last_scroll_result, "tap_count", None)
                result_tap_gaps = getattr(
                    self._last_scroll_result, "tap_gaps_planned_ms", None
                )
                if result_tap_count is not None:
                    self._feed_interaction_plan["tap_count"] = int(result_tap_count)
                if result_tap_gaps is not None:
                    self._feed_interaction_plan["tap_gaps_planned_ms"] = list(
                        result_tap_gaps
                    )
                self._feed_interaction_plan["double_tap_interval_actual_ms"] = getattr(
                    self._last_scroll_result,
                    "double_tap_interval_actual_ms",
                    None,
                )
            self._record_feed_action_result_locked(
                False,
                "command_success",
                (
                    "double tap command succeeded; reliable business confirmation is unavailable"
                    if action == "like_double_tap"
                    else "favorite tap command succeeded; reliable business confirmation is unavailable"
                ),
                error_code="business_confirmation_unavailable",
                command_success=True,
                confirmation_success=False,
                observation=observation,
            )
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._confirmation_deadline = 0.0
            self._continue_feed_timeline_locked(
                observation,
                start_reason=f"{action}_completed_resume_dwell",
            )
            return
        if action == "open_comment" and safe and same_binding:
            self._finish_feed_interaction_locked(action)
            self._record_feed_action_result_locked(
                False,
                "failed",
                "Fresh Full did not classify a comment panel",
                error_code="comment_panel_not_confirmed",
                command_success=True,
                observation=observation,
            )
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._confirmation_deadline = 0.0
            self._continue_feed_timeline_locked(
                observation,
                start_reason="open_comment_not_confirmed_resume_dwell",
            )
            return
        self._finish_feed_interaction_locked(action)
        self._record_feed_action_result_locked(
            False,
            "failed",
            f"{action or 'interaction'} Fresh Full confirmation was unsafe",
            error_code="interaction_confirmation_unsafe",
            command_success=True,
            observation=observation,
        )
        self._active_feed_interaction = ""
        self._scheduled_feed_interaction = ""
        self._confirmation_deadline = 0.0
        self._set_action_phase_locked("observation", "interaction_confirmation_failed")

    def _comment_parent_observation_is_safe_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = self._comment_browse_session
        session_current = bool(
            observation.serial == session.get("serial")
            and observation.worker_instance_id == session.get("worker_instance_id")
            and bool(session.get("operation_id"))
            and str(session.get("operation_id"))
            == str(self.context.action_operation_id or "")
            and observation.task_generation == session.get("task_generation")
            and observation.connection_generation == session.get("connection_generation")
            and int(observation.session_generation or 0)
            == int(session.get("session_generation") or 0)
        )
        return bool(
            session_current
            and is_action_safe_observation(
                observation,
                current_generation=self.context.observation_generation,
                page_change_pending=self.context.page_change_confirmation_pending,
                session_invalidated=bool(
                    self.context.observation_diagnostics.get("session_invalidated")
                ),
                signature_confidence_threshold=self.config.action_signature_confidence_threshold,
                action_type="open_comment",
                current_worker_instance_id=self.worker_instance_id,
                current_task_generation=self.context.task_generation,
                current_connection_generation=self.config.connection_generation,
                current_session_generation=int(session.get("session_generation") or 0),
            )
        )

    def _comment_parent_is_confirmed_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = self._comment_browse_session
        expected_binding = (
            str(session.get("parent_binding_method") or ""),
            str(session.get("parent_binding_value") or ""),
        )
        return bool(
            expected_binding[0]
            and _observation_action_binding(observation) == expected_binding
            and self._comment_parent_observation_is_safe_locked(observation)
        )

    def _restore_parent_video_after_comment_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = dict(self._comment_browse_session)
        safe_parent_observation = self._comment_parent_observation_is_safe_locked(
            observation
        )
        same_parent = self._comment_parent_is_confirmed_locked(observation)
        self._comment_browse_session = {}
        if same_parent:
            self.context.dwell_planned_seconds = float(
                session.get("video_dwell_planned_seconds") or 0.0
            )
            self.context.dwell_elapsed_seconds = float(
                session.get("video_dwell_elapsed_seconds") or 0.0
            )
            self.context.dwell_remaining_seconds = float(
                session.get("video_dwell_remaining_seconds") or 0.0
            )
            self.context.dwell_planned_ms = int(
                session.get("video_dwell_planned_ms") or 0
            )
            self.context.dwell_elapsed_ms = int(
                session.get("video_dwell_elapsed_ms") or 0
            )
            self.context.dwell_remaining_ms = int(
                session.get("video_dwell_remaining_ms") or 0
            )
            self.context.dwell_source = str(session.get("video_dwell_source") or "")
            self._start_dwell_locked(
                observation,
                preserve_remaining=True,
                start_reason="comment_return_same_parent",
            )
            return True
        self._feed_interaction_plan = {}
        self._scheduled_feed_interaction = ""
        self._active_feed_interaction = ""
        if safe_parent_observation:
            self._start_dwell_locked(
                observation,
                start_reason="comment_return_parent_mismatch",
            )
        return False

    def _leave_comment_panel_early_locked(
        self,
        observation: PageObservationResult,
    ) -> None:
        self._finish_comment_text_input_locked()
        self._comment_browse_session["comment_next_scroll_due_seconds"] = None
        restored = self._restore_parent_video_after_comment_locked(observation)
        next_phase = "dwelling" if self._action_phase == "dwelling" else "observation"
        reason = (
            "comment_panel_left_early"
            if restored else "comment_panel_left_early_unbound"
        )
        self._set_action_phase_locked(next_phase, reason)

    def _queue_comment_exit_back_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        session = self._comment_browse_session
        attempts = int(session.get("comment_exit_back_attempts") or 0)
        if attempts >= 1:
            self._queue_app_recovery_locked("comment_exit_not_confirmed_after_one_back")
            return False
        previous_phase = self._action_phase
        recoverable = self.context.recoverable_task_context
        if recoverable.get("kind") == "comment_exit":
            recoverable["stage"] = "comment_back_queued"
            recoverable["message"] = "评论区仍未自然退出，执行唯一一次安全返回"
            self._emit_recovery_event_locked(
                "comment_back_queued", "评论区仍未自然退出，执行唯一一次安全返回"
            )
        self._set_action_phase_locked("comment_back_queued", "comment_back_queued")
        owned_recovery_observation = replace(
            observation,
            page_type="comment",
            page_family="recoverable_child",
            ready=True,
            safe_back_supported=True,
            recovery_action="back_once",
        )
        if self._queue_recovery_locked(
            owned_recovery_observation,
            purpose=_RECOVERY_PURPOSE_OWNED_COMMENT_EXIT,
        ):
            session["comment_exit_back_attempts"] = attempts + 1
            return True
        if (
            not self.context.waiting_manual
            and self._action_phase not in {
                "app_recovery_queued", "app_recovery_cooldown",
                "app_recovery_isolated",
            }
        ):
            self._set_action_phase_locked(previous_phase, "comment_back_deferred")
        return False

    def _handle_comment_browse_observation_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        if not self._comment_browse_session.get("active"):
            return False
        phase = self._action_phase
        owned_comment = self._owned_comment_panel_observation_locked(observation)
        if owned_comment:
            self._comment_browse_session.update({
                "latest_page_revision": int(observation.page_revision or 0),
                "latest_observation_generation": int(observation.observation_generation or 0),
                "latest_raw_xml": str(observation.diagnostic_raw_xml or ""),
            })
        business_phases = {
            "comment_like_queued", "comment_like_confirm",
            "comment_post_input_queued", "comment_post_input_confirm",
            "comment_post_input_settle",
            "comment_post_send_queued", "comment_post_send_confirm",
        }
        if phase in business_phases and observation.source != "full_observe":
            return True
        if (
            phase in {"comment_post_input_queued", "comment_post_send_queued"}
            and observation.source == "full_observe"
            and not owned_comment
        ):
            self._comment_business_cancel_event.set()
            self._comment_browse_session["comment_post_result"] = (
                "cancelled:ownership_lost"
            )
            self._leave_comment_panel_early_locked(observation)
            return True
        if phase == "comment_like_confirm":
            if not owned_comment:
                self._leave_comment_panel_early_locked(observation)
                return True
            target = self._comment_browse_session.get("comment_like_target") or {}
            confirmed = _comment_like_selected_from_xml(
                str(observation.diagnostic_raw_xml or ""),
                target,
            )
            self._comment_browse_session["comment_like_succeeded"] = confirmed is True
            self._comment_browse_session["comment_like_result"] = (
                "success" if confirmed is True else "failed:not_confirmed"
            )
            matched_keyword = str(target.get("matched_keyword") or "")
            text = str(target.get("text") or "")[:80]
            like_message = (
                f"✓ 点赞评论 · 关键词={matched_keyword} · 文本={text}"
                if confirmed is True and matched_keyword
                else "✓ 点赞评论 · 随机评论"
                if confirmed is True
                else "✗ 点赞评论 · 未确认"
            )
            self._record_comment_business_result_locked(
                "comment_like",
                confirmed is True,
                "confirmed" if confirmed is True else "failed",
                like_message,
                error_code="" if confirmed is True else "comment_like_not_confirmed",
                command_success=True,
                confirmation_success=confirmed is True,
            )
            self._finish_comment_business_locked(like_message)
            self._maybe_start_comment_business_locked(observation)
            return True
        if phase in {"comment_post_input_confirm", "comment_post_input_settle"}:
            if not owned_comment:
                self._comment_business_cancel_event.set()
                self._comment_browse_session["comment_post_result"] = (
                    "cancelled:ownership_lost"
                )
                self._leave_comment_panel_early_locked(observation)
                return True
            content = str(self._comment_browse_session.get("comment_post_content") or "")
            raw_xml = str(observation.diagnostic_raw_xml or "")
            session = self._comment_browse_session
            active_resource_id = str(
                session.get("comment_post_active_composer_resource_id") or ""
            )
            active_branch_signature = tuple(
                session.get("comment_post_active_composer_branch_signature") or ()
            )
            composer, composer_lookup = _comment_active_composer_from_xml(
                raw_xml,
                active_resource_id or str(
                    session.get("comment_post_initial_composer_resource_id") or ""
                ),
                tuple(
                    session.get("comment_post_initial_composer_branch_signature") or ()
                ),
                active_branch_signature=active_branch_signature,
            )
            if composer is not None and not active_branch_signature:
                active_resource_id = str(composer.get("resource_id") or "")
                active_branch_signature = tuple(
                    composer.get("branch_signature") or ()
                )
                session["comment_post_active_composer_resource_id"] = active_resource_id
                session["comment_post_active_composer_branch_signature"] = (
                    active_branch_signature
                )
            attempt = int(session.get("comment_post_settle_attempt") or 0) + 1
            session["comment_post_settle_attempt"] = attempt
            composer_text = (
                str(composer.get("text") or "") if composer is not None else None
            )
            composer_exact = bool(
                composer_text is not None and composer_text == content
            )
            composer_prefix = bool(
                composer_text is not None and content.startswith(composer_text)
            )
            send = (
                _comment_send_button_from_xml(
                    raw_xml,
                    composer,
                    branch_signature=composer.get("branch_signature"),
                )
                if composer_exact else None
            )
            deadline = float(session.get("comment_post_settle_deadline") or 0.0)
            deadline_expired = bool(
                deadline and self._monotonic_clock() >= deadline
            )
            composer_changed = bool(
                composer_text and not composer_prefix
            )
            session["comment_send_diag"] = {
                "event": "COMMENT_SEND_DIAG",
                "stage": (
                    "composer_content_changed"
                    if composer_changed
                    else "settle_timeout"
                    if deadline_expired
                    else "composer_unavailable"
                    if composer is None
                    else "composer_prefix"
                    if not composer_exact
                    else "send_not_available"
                    if send is None
                    else "target_confirmed"
                ),
                "settle_attempt": attempt,
                "composer_available": composer is not None,
                "composer_exact": composer_exact,
                "composer_prefix": composer_prefix,
                "send_available": send is not None,
                "ime_active": bool(session.get("comment_post_ime_active")),
                **composer_lookup,
            }
            composer_text_state = (
                "missing" if composer is None else "exact" if composer_exact
                else "prefix" if composer_prefix else "empty" if not composer_text
                else "changed"
            )
            self._record_comment_send_trace_locked(
                "input_settle", attempt=attempt, source=observation.source,
                fresh=observation.source == "full_observe", owned_comment=owned_comment,
                composer_available=composer is not None,
                composer_text_state=composer_text_state, send_available=send is not None,
                ime_active=bool(session.get("comment_post_ime_active")),
                observation_generation=observation.observation_generation,
                page_revision=observation.page_revision,
                deadline_remaining_ms=max(0, int((deadline - self._monotonic_clock()) * 1000)) if deadline else 0,
                **composer_lookup,
            )
            if composer_changed:
                session["comment_post_result"] = "failed:composer_content_changed"
                self._record_comment_business_result_locked(
                    "comment_post",
                    False,
                    "failed",
                    "发表评论 · 内容变化，取消发送",
                    error_code="comment_post_composer_content_changed",
                    command_success=True,
                    runtime_log_summary=session.get("comment_send_diag"),
                )
                self._finish_comment_business_locked(
                    "发表评论 · 内容变化，取消发送"
                )
                return True
            if send is None or deadline_expired:
                if deadline_expired:
                    self._fail_comment_post_input_settle_timeout_locked()
                else:
                    self._set_action_phase_locked(
                        "comment_post_input_settle",
                        (
                            "发表评论 · 等待发送按钮稳定，等待8秒"
                            if composer_exact
                            else "发表评论 · 等待输入框稳定，等待8秒"
                        ),
                    )
                    self.context.next_observe_at = self._monotonic_clock() + max(
                        .05, float(self.config.foreground_fast_interval_sec)
                    )
                return True
            target = {
                "bounds": tuple(send["bounds"]),
                "screen_size": tuple(send["screen_size"]),
                "content": content,
                "active_composer_resource_id": str(
                    session.get("comment_post_active_composer_resource_id") or ""
                ),
                "active_composer_branch_signature": tuple(
                    session.get("comment_post_active_composer_branch_signature") or ()
                ),
                "initial_composer_branch_signature": tuple(
                    session.get("comment_post_initial_composer_branch_signature") or ()
                ),
            }
            self._record_comment_send_trace_locked(
                "send_target_confirmed", send_bounds=list(target["bounds"]),
                send_center=[(target["bounds"][0] + target["bounds"][2]) // 2, (target["bounds"][1] + target["bounds"][3]) // 2],
                settle_attempt=attempt, source=observation.source,
                observation_generation=observation.observation_generation,
                page_revision=observation.page_revision,
                comment_scroll_future_present=self._comment_scroll_future is not None,
                comment_business_future_present=self._comment_business_future is not None,
                send_branch="active",
            )
            if not self._queue_comment_business_locked(observation, "post_send", target):
                self._comment_browse_session["comment_post_result"] = "failed:send_deferred"
                self._finish_comment_business_locked("comment_post_send_deferred")
            else:
                self._clear_recoverable_wait_locked(
                    emit_stage="comment_send_target_recovered",
                    message="评论发送目标已恢复，继续同一文本的安全发送",
                )
                self._record_comment_business_result_locked(
                    "comment_post_input",
                    True,
                    "confirmed",
                    "✓ 发表评论 · 输入完成，发送目标已确认",
                    command_success=True,
                    confirmation_success=True,
                    runtime_log_summary=self._comment_browse_session.get(
                        "comment_send_diag"
                    ),
                )
            return True
        if phase == "comment_post_send_confirm":
            if not owned_comment:
                self._leave_comment_panel_early_locked(observation)
                return True
            content = str(self._comment_browse_session.get("comment_post_content") or "")
            attempt = int(
                self._comment_browse_session.get(
                    "comment_post_send_confirm_attempt"
                ) or 0
            ) + 1
            self._comment_browse_session["comment_post_send_confirm_attempt"] = attempt
            confirmed = _comment_post_confirmed_from_xml(
                str(observation.diagnostic_raw_xml or ""),
                content,
                prior_row_count=self._comment_browse_session.get(
                    "comment_post_pre_send_row_count"
                ),
            )
            self._record_comment_send_trace_locked(
                "send_confirmed" if confirmed else "send_not_confirmed",
                attempt=attempt,
                composer_present=_comment_composer_from_xml(str(observation.diagnostic_raw_xml or "")) is not None,
                new_exact_row_count=_comment_row_exact_text_count(str(observation.diagnostic_raw_xml or ""), content),
                prior_exact_row_count=self._comment_browse_session.get("comment_post_pre_send_row_count"),
            )
            deadline = float(
                self._comment_browse_session.get(
                    "comment_post_send_confirm_deadline"
                ) or 0.0
            )
            if not confirmed:
                if not deadline or self._monotonic_clock() >= deadline:
                    self._fail_comment_post_send_confirm_locked()
                elif attempt <= _COMMENT_POST_SEND_CONFIRM_MAX_BURST_REQUESTS:
                    self._rate.force_full("BURST")
                    self.context.next_observe_at = 0.0
                return True
            self._comment_browse_session["comment_post_succeeded"] = True
            self._comment_browse_session["comment_post_result"] = "success"
            post_message = "发表评论 · 已发送"
            self._record_comment_business_result_locked(
                "comment_post",
                True,
                "confirmed",
                post_message,
                error_code="",
                command_success=True,
                confirmation_success=True,
            )
            self._finish_comment_business_locked(
                post_message
            )
            self._maybe_start_comment_business_locked(observation)
            return True
        if phase in {
            "comment_browsing", "comment_scroll_observe", "comment_scroll_confirm",
        } and observation.source != "full_observe":
            return True
        if phase == "comment_browsing" and not owned_comment:
            self._leave_comment_panel_early_locked(observation)
            return True
        if phase == "comment_browsing" and self._maybe_start_comment_business_locked(observation):
            return True
        if phase == "comment_scroll_observe":
            if not owned_comment:
                self._leave_comment_panel_early_locked(observation)
                return True
            plan = self._build_comment_scroll_plan_locked(observation)
            if plan is None:
                self._comment_browse_session["comment_next_scroll_due_seconds"] = None
                self._set_action_phase_locked("comment_browsing", "comment_scroll_no_safe_region")
                return True
            self._queue_comment_scroll_locked(observation, plan)
            return True
        if phase == "comment_scroll_confirm":
            if owned_comment:
                self._set_action_phase_locked("comment_browsing", "comment_browsing")
                self._maybe_start_comment_business_locked(observation)
            else:
                self._leave_comment_panel_early_locked(observation)
            return True
        if phase == "comment_exit_observe":
            if owned_comment:
                session = self._comment_browse_session
                continuity = str(session.get("operation_id") or "comment_exit")
                recoverable = self.context.recoverable_task_context
                if not (
                    recoverable.get("kind") == "comment_exit"
                    and recoverable.get("continuity_key") == continuity
                ):
                    self._start_recoverable_wait_locked(
                        kind="comment_exit",
                        stage="comment_overlay_wait",
                        continuity_key=continuity,
                        message="评论区仍在当前任务内，等待8秒自然恢复",
                    )
                elif self._recoverable_wait_due_locked("comment_exit"):
                    if self._session_deadline and self._monotonic_clock() >= self._session_deadline:
                        self._complete_action_session_locked("runtime_expired")
                    else:
                        self._queue_comment_exit_back_locked(observation)
                return True
            restored = self._restore_parent_video_after_comment_locked(observation)
            if restored:
                self._clear_recoverable_wait_locked(
                    emit_stage="comment_parent_recovered",
                    message="已安全返回父推荐页，继续原任务",
                )
            if not restored and self._action_phase != "dwelling":
                self._set_action_phase_locked("observation", "comment_left_without_back")
            return True
        if phase in {"comment_return_observe", "comment_resume_observe"}:
            if phase == "comment_resume_observe" and owned_comment:
                self._comment_browse_session["comment_last_tick"] = self._monotonic_clock()
                self._set_action_phase_locked("comment_browsing", "comment_browsing")
                self._maybe_start_comment_business_locked(observation)
                return True
            if phase == "comment_return_observe" and owned_comment:
                if self._comment_browse_session.get("comment_business_abandoned"):
                    self._clear_recoverable_wait_locked()
                    self._queue_app_recovery_locked(
                        "comment_business_abandoned_parent_not_recovered"
                    )
                    return True
                self._clear_recoverable_wait_locked(
                    emit_stage="comment_overlay_continued",
                    message="一次安全返回后仍是原评论事务，继续当前评论任务",
                )
                self._comment_browse_session["comment_last_tick"] = self._monotonic_clock()
                self._set_action_phase_locked("comment_browsing", "comment_browsing")
                self._maybe_start_comment_business_locked(observation)
                return True
            if (
                phase == "comment_return_observe"
                and not self._comment_parent_is_confirmed_locked(observation)
            ):
                if (
                    observation.risk_control_present
                    or (observation.foreground_known and not observation.foreground_ok)
                    or observation.page_family == "risk_blocked"
                ):
                    self._stop_recovery_locked("comment_parent_hard_risk")
                else:
                    self._queue_app_recovery_locked("comment_parent_not_confirmed")
                return True
            restored = self._restore_parent_video_after_comment_locked(observation)
            if restored:
                self._clear_recoverable_wait_locked(
                    emit_stage="comment_parent_recovered",
                    message="已安全返回父推荐页，继续原任务",
                )
            if not restored and self._action_phase != "dwelling":
                self._set_action_phase_locked("observation", "comment_parent_mismatch")
            return True
        return phase in {
            "comment_browsing", "comment_scroll_queued", "comment_back_queued",
            *business_phases,
        }

    def _handle_action_observation_locked(self, observation: PageObservationResult) -> None:
        self._destination_handoff_outcome = ""
        if raw_page_category(observation.raw_page_type) == "known_non_feed":
            return  # Preserve the existing Policy stop; no recovery may consume this page.
        if observation.source == "full_observe":
            self._latest_full_binding = self._full_binding_for_observation_locked(observation)
        if self._handle_comment_browse_observation_locked(observation):
            return
        if observation.source == "full_observe" and isinstance(observation.feed_business_summary, dict):
            business_summary = dict(observation.feed_business_summary)
            if self._action_phase == "confirming":
                previous_safety = self.context.feed_business_summary.get("gesture_safety")
                current_safety = business_summary.get("gesture_safety")
                previous_safety = dict(previous_safety) if isinstance(previous_safety, Mapping) else {}
                current_safety = dict(current_safety) if isinstance(current_safety, Mapping) else {}
                for key in ("swipe_plan_available", "validation_result", "plan_reason", "current_plan_reusable"):
                    if key in previous_safety:
                        current_safety[key] = previous_safety[key]
                business_summary["gesture_safety"] = current_safety
            self.context.feed_business_summary = business_summary
        if self._action_phase == "interaction_confirming":
            self._handle_interaction_confirmation_locked(observation)
            return
        if self._action_phase == "item_action_wait":
            recoverable = self.context.recoverable_task_context
            if self._recoverable_wait_due_locked("item_action"):
                self._tick_action_locked(self._monotonic_clock())
                return
            if (
                observation.risk_control_present
                or (observation.foreground_known and not observation.foreground_ok)
                or observation.page_family == "risk_blocked"
            ):
                self._fail_action_locked(
                    "hard_risk_during_item_action_wait",
                    "hard-risk evidence appeared while waiting for an optional action",
                )
                return
            if (
                observation.source == "full_observe"
                and recoverable.get("retry_allowed")
                and is_action_safe_observation(
                    observation,
                    current_generation=self.context.observation_generation,
                    page_change_pending=self.context.page_change_confirmation_pending,
                    session_invalidated=bool(
                        self.context.observation_diagnostics.get("session_invalidated")
                    ),
                    signature_confidence_threshold=self.config.action_signature_confidence_threshold,
                )
            ):
                self._submit_feed_interaction_locked(observation)
                if self._action_phase in {"interaction_queued", "interacting"}:
                    self._clear_recoverable_wait_locked(
                        emit_stage="item_action_recovered",
                        message="当前操作已恢复，继续执行原任务计划",
                    )
            return
        safe = is_action_safe_observation(
            observation,
            current_generation=self.context.observation_generation,
            page_change_pending=self.context.page_change_confirmation_pending,
            session_invalidated=bool(self.context.observation_diagnostics.get("session_invalidated")),
            signature_confidence_threshold=self.config.action_signature_confidence_threshold,
        )
        recoverable = self.context.recoverable_task_context
        if recoverable.get("kind") == "swipe_command":
            hard_failure = bool(
                observation.risk_control_present
                or observation.editable_field_present
                or observation.page_family == "risk_blocked"
                or (observation.foreground_known and not observation.foreground_ok)
                or observation.error_code in _HARD_DEVICE_OBSERVATION_ERROR_CODES
            )
            if hard_failure:
                self._fail_action_locked(
                    "hard_risk_during_swipe_recovery",
                    "hard-risk evidence appeared while recovering a failed swipe command",
                )
                return
            previous_binding = (
                str(recoverable.get("binding_method") or ""),
                str(recoverable.get("binding_value") or ""),
            )
            observed_binding = _observation_action_binding(observation)
            if (
                safe
                and observed_binding[0]
                and observed_binding[1]
                and observed_binding != previous_binding
            ):
                self._clear_recoverable_wait_locked(
                    emit_stage="swipe_command_recovered",
                    message="推荐页已自然切换，按新内容重新生成任务计划",
                )
                self._start_dwell_locked(
                    observation,
                    start_reason="swipe_command_natural_recovery",
                )
                return
            if not self._recoverable_wait_due_locked("swipe_command"):
                self._set_interaction_scope_none_locked("swipe_command_recovery")
                return
            self._queue_app_recovery_locked("swipe_command_not_recovered")
            return
        if recoverable.get("kind") == "pre_swipe_not_ready" and safe:
            self._clear_recoverable_wait_locked(
                emit_stage="pre_swipe_ready",
                message="推荐页已恢复可操作，继续当前任务",
            )
        transition_pending = bool(
            observation.page_transition_window
            or observation.is_page_change_full
            or observation.quick_signature_changed
            or not observation.ready
        )
        incident = self.context.feed_anomaly_incident
        if (
            self._action_phase == "observation"
            and self._feed_anomaly_episode_id
            and isinstance(incident, Mapping)
            and incident.get("final_outcome") == "BENIGN_FAIL_FORWARD"
            and transition_pending
        ):
            self._set_interaction_scope_none_locked("page_change_pending")
            self.context.current_action = "feed_anomaly_reobserve"
            self._rate.force_full("BURST")
            backoff_ms = self._safe_gesture_config_int(
                "no_safe_path_backoff_ms", 500, 50, 10000
            )
            self.context.next_observe_at = (
                self._monotonic_clock() + backoff_ms / 1000.0
            )
            return
        if (
            safe
            and not transition_pending
            and self._action_phase not in {"confirming", "interaction_confirming"}
            and observation.page_family in {"feed_video", "feed_interstitial"}
        ):
            self._reset_recovery_episode_locked("fresh_safe_feed")
            if self._feed_anomaly_episode_id:
                if incident.get("final_outcome") == "BENIGN_FAIL_FORWARD":
                    self._feed_anomaly_episode_id = ""
                else:
                    self._finalize_feed_anomaly_locked("SAFE_FEED_REOBSERVED")
        if not safe and self._retry_pre_swipe_incomplete_locked(observation):
            return
        if self._action_phase == "observation":
            if self._destination_handoff:
                handoff_status = self._advance_destination_handoff_locked(
                    observation,
                    safe=safe,
                )
                if handoff_status == "ready":
                    self._start_dwell_locked(
                        observation,
                        start_reason="destination_handoff_ready",
                    )
                    return
                if handoff_status in {"pending", "recovering", "failed"}:
                    return
            if self._monotonic_clock() < self._action_not_before:
                self.context.current_action = "startup_delay"
                remaining = max(0.0, self._action_not_before - self._monotonic_clock())
                self.context.startup_delay_remaining_seconds = remaining
                self.context.startup_delay_elapsed_seconds = min(
                    self.context.startup_delay_planned_seconds,
                    max(
                        0.0,
                        self.context.startup_delay_planned_seconds - remaining,
                    ),
                )
            elif safe:
                self.context.startup_delay_remaining_seconds = 0.0
                self.context.startup_delay_elapsed_seconds = (
                    self.context.startup_delay_planned_seconds
                )
                self._start_dwell_locked(
                    observation,
                    start_reason="initial_safe_observation",
                )
            else:
                code = self._signature_error_code(observation)
                if code:
                    self.context.action_on_unsafe_page_count += 1
                    self._fail_action_locked(code, "feed video signature cannot authorize action")
            return
        if self._action_phase == "dwelling":
            if not safe:
                self.context.action_on_unsafe_page_count += 1
                code = self._signature_error_code(observation) or "unsafe_page"
                self._fail_action_locked(code, f"dwell stopped on page={observation.page_type}")
            elif _observation_action_binding(observation) != self._current_action_binding_locked():
                binding_decision = self._structural_dwell_binding_change_locked(observation)
                if binding_decision in {"reset", "reset_stable"}:
                    self._start_dwell_locked(
                        observation,
                        stable_binding_reset=binding_decision == "reset_stable",
                        new_action_lifecycle=False,
                        start_reason=(
                            "stable_binding_change"
                            if binding_decision == "reset_stable"
                            else "unsafe_or_changed_feed_context"
                        ),
                    )
            else:
                # An earlier scroll-only Full may have had no interaction plan.
                # Complete that same lifecycle once, without restarting its clock.
                if (
                    not self._feed_interaction_plan
                    and self._scheduled_interaction_lifecycle_index != self._feed_action_lifecycle_index
                    and observation.page_family == "feed_video"
                    and observation.interaction_scope == "full"
                    and not self.context.pause_event.is_set()
                    and not self.context.stop_event.is_set()
                    and self.context.dwell_remaining_seconds
                    > max(0.0, self._monotonic_clock() - self._dwell_last_tick)
                ):
                    self._assign_feed_interaction_plan_locked(
                        observation,
                        due_start_elapsed_seconds=self.context.dwell_elapsed_seconds
                        + max(0.0, self._monotonic_clock() - self._dwell_last_tick),
                    )
                if self._same_safe_structural_feed_continuity_locked(
                    self._transition_before_observation,
                    observation,
                ):
                    self._transition_before_observation = observation
                if self._transition_stable_candidate is not None:
                    self._transition_stable_candidate = None
                elif self._caption_recheck_binding is None:
                    business_summary = dict(observation.feed_business_summary or {})
                    caption_evidence = business_summary.get("caption_evidence")
                    caption_evidence = dict(caption_evidence) if isinstance(caption_evidence, Mapping) else {}
                    field_states = business_summary.get("field_states")
                    field_states = dict(field_states) if isinstance(field_states, Mapping) else {}
                    caption_state = str(caption_evidence.get("state") or field_states.get("caption") or "")
                    if caption_state == "temporarily_incomplete":
                        self._caption_recheck_binding = {
                            "serial": observation.serial,
                            "worker_instance_id": observation.worker_instance_id,
                            "task_generation": self.context.task_generation,
                            "connection_generation": self.config.connection_generation,
                            "observation_generation": observation.observation_generation,
                            "session_generation": observation.session_generation,
                            "page_revision": observation.page_revision,
                            "video_identity": observation.video_identity_signature,
                        }
                        diagnostics = dict(self.context.safe_gesture_diagnostics)
                        diagnostics.update({
                            "caption_recheck_pending": True,
                            "caption_recheck_count": 1,
                            "caption_evidence_state": caption_state,
                        })
                        self.context.safe_gesture_diagnostics = diagnostics
            return
        if self._action_phase == "pre_swipe_observe":
            if not safe:
                self.context.action_on_unsafe_page_count += 1
                code = self._signature_error_code(observation) or "unsafe_page"
                self._fail_action_locked(code, f"action blocked on page={observation.page_type}")
                return
            continuity_before = self._transition_before_observation
            observed_binding = _observation_action_binding(observation)
            if self._resume_recheck:
                suspension = dict(self._resume_suspension)
                same_binding = bool(
                    observed_binding[0]
                    and observed_binding[1]
                    and observed_binding
                    == (
                        str(suspension.get("action_binding_method") or ""),
                        str(suspension.get("action_binding_value") or ""),
                    )
                    and observation.page_family == suspension.get("page_family")
                )
                suspended_phase = str(suspension.get("phase") or "")
                command_was_sent = bool(suspension.get("command_was_sent"))
                self._resume_recheck = False
                self._resume_suspension = {}
                if (
                    suspended_phase == "dwelling"
                    and not command_was_sent
                    and same_binding
                ):
                    self.context.dwell_planned_seconds = float(
                        suspension.get("dwell_planned_seconds") or 0.0
                    )
                    self.context.dwell_elapsed_seconds = float(
                        suspension.get("dwell_elapsed_seconds") or 0.0
                    )
                    self.context.dwell_remaining_seconds = float(
                        suspension.get("dwell_remaining_seconds") or 0.0
                    )
                    self.context.dwell_planned_ms = int(
                        suspension.get("dwell_planned_ms") or 0
                    )
                    self.context.dwell_elapsed_ms = int(
                        suspension.get("dwell_elapsed_ms") or 0
                    )
                    self.context.dwell_remaining_ms = int(
                        suspension.get("dwell_remaining_ms") or 0
                    )
                    self.context.dwell_source = str(
                        suspension.get("dwell_source") or ""
                    )
                    self._clear_suspension_snapshot_locked()
                    self._start_dwell_locked(
                        observation,
                        preserve_remaining=True,
                        start_reason="resume_same_binding",
                    )
                    return
                if (
                    command_was_sent
                    or suspended_phase in {"swipe_queued", "swiping", "confirming"}
                    or not same_binding
                ):
                    self._clear_suspension_snapshot_locked()
                    self._start_dwell_locked(
                        observation,
                        start_reason="resume_requires_new_dwell",
                    )
                    return
                self._clear_suspension_snapshot_locked()
            elif observed_binding != self._current_action_binding_locked():
                binding_decision = self._structural_dwell_binding_change_locked(observation)
                if binding_decision in {"reset", "reset_stable"}:
                    self._start_dwell_locked(
                        observation,
                        stable_binding_reset=binding_decision == "reset_stable",
                        new_action_lifecycle=False,
                        start_reason=(
                            "stable_binding_change"
                            if binding_decision == "reset_stable"
                            else "unsafe_or_changed_feed_context"
                        ),
                    )
                if binding_decision != "preserve":
                    return
            elif self._transition_stable_candidate is not None:
                self._transition_stable_candidate = None
            business_summary = dict(observation.feed_business_summary or {})
            caption_evidence = business_summary.get("caption_evidence")
            caption_evidence = dict(caption_evidence) if isinstance(caption_evidence, Mapping) else {}
            field_states = business_summary.get("field_states")
            field_states = dict(field_states) if isinstance(field_states, Mapping) else {}
            caption_state = str(caption_evidence.get("state") or field_states.get("caption") or "")
            if self._caption_recheck_binding is not None:
                binding = self._caption_recheck_binding
                changed = []
                for name, actual in (
                    ("serial", observation.serial),
                    ("worker_instance_id", observation.worker_instance_id),
                    ("task_generation", self.context.task_generation),
                    ("connection_generation", self.config.connection_generation),
                    ("observation_generation", observation.observation_generation),
                    ("session_generation", observation.session_generation),
                    ("page_revision", observation.page_revision),
                ):
                    if binding.get(name) != actual:
                        changed.append(name)
                if changed:
                    same_live_preview_action = bool(
                        continuity_before is not None
                        and continuity_before.raw_page_type
                        == observation.raw_page_type
                        == "live_preview_in_feed"
                        and continuity_before.page_family
                        == observation.page_family
                        == "feed_video"
                        and continuity_before.interaction_scope
                        == observation.interaction_scope
                        == "scroll_only"
                        and continuity_before.safe_swipe_supported
                        and observation.safe_swipe_supported
                        and not continuity_before.live_room_subtype
                        and not observation.live_room_subtype
                        and _observation_action_binding(continuity_before)
                        == observed_binding
                        and bool(observed_binding[1])
                        and continuity_before.content_structure_fingerprint
                        == observation.content_structure_fingerprint
                        and bool(observation.content_structure_fingerprint)
                    )
                    revalidated_structural_continuity = bool(
                        set(changed) <= {"session_generation", "page_revision"}
                        and self._same_safe_structural_feed_continuity_locked(
                            continuity_before,
                            observation,
                            allow_live_preview_page_change_full=(
                                same_live_preview_action
                            ),
                        )
                    )
                    if not revalidated_structural_continuity:
                        self._clear_caption_recheck_locked()
                        self._fail_action_locked(
                            "safe_gesture_recheck_binding_changed",
                            f"caption recheck binding changed: {','.join(changed)}",
                        )
                        return
                    diagnostics = dict(self.context.safe_gesture_diagnostics)
                    diagnostics["caption_recheck_rebound_fields"] = list(changed)
                    diagnostics["caption_recheck_rebind_count"] = int(
                        diagnostics.get("caption_recheck_rebind_count") or 0
                    ) + 1
                    self.context.safe_gesture_diagnostics = diagnostics
                self._clear_caption_recheck_locked()
                if caption_state == "temporarily_incomplete":
                    business_summary = confirm_genuine_caption_absence(business_summary)
                    observation = replace(observation, feed_business_summary=business_summary)
                    self.context.feed_business_summary = business_summary
                    confirmed_evidence = business_summary.get("caption_evidence")
                    confirmed_evidence = dict(confirmed_evidence) if isinstance(confirmed_evidence, Mapping) else {}
                    confirmed_states = business_summary.get("field_states")
                    confirmed_states = dict(confirmed_states) if isinstance(confirmed_states, Mapping) else {}
                    caption_state = str(confirmed_evidence.get("state") or confirmed_states.get("caption") or "")
                    diagnostics = dict(self.context.safe_gesture_diagnostics)
                    diagnostics["caption_evidence_state"] = caption_state
                    self.context.safe_gesture_diagnostics = diagnostics
            elif caption_state == "temporarily_incomplete":
                self._caption_recheck_binding = {
                    "serial": observation.serial,
                    "worker_instance_id": observation.worker_instance_id,
                    "task_generation": self.context.task_generation,
                    "connection_generation": self.config.connection_generation,
                    "observation_generation": observation.observation_generation,
                    "session_generation": observation.session_generation,
                    "page_revision": observation.page_revision,
                    "video_identity": observation.video_identity_signature,
                }
                diagnostics = dict(self.context.safe_gesture_diagnostics)
                diagnostics.update({
                    "caption_recheck_pending": True,
                    "caption_recheck_count": 1,
                    "caption_evidence_state": caption_state,
                })
                self.context.safe_gesture_diagnostics = diagnostics
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
                return
            if self.context.current_action == "interaction_timeout_reobserve":
                self._continue_feed_timeline_locked(
                    observation,
                    start_reason="interaction_timeout_resume_dwell",
                    require_plan_match=True,
                )
            else:
                if (
                    not self._scheduled_feed_interaction
                    and self._feed_interaction_plan_matches_locked(observation)
                ):
                    self._scheduled_feed_interaction = self._next_feed_interaction_locked()
                if self._scheduled_feed_interaction:
                    self._submit_feed_interaction_locked(observation)
                else:
                    self._submit_swipe_locked(observation)
            return
        if self._action_phase == "confirming":
            anomaly_success_outcome = ""
            self.context.signature_after = observation.video_signature
            self.context.signature_after_full = observation.video_signature_full
            self.context.identity_after = observation.video_identity_signature
            self.context.signature_after_confidence = observation.video_signature_confidence
            transition_outcome = classify_post_swipe_transition(
                self._transition_before_observation,
                observation,
                self.config.action_signature_confidence_threshold,
                current_generation=self.context.observation_generation,
                current_worker_instance_id=self.worker_instance_id,
                current_task_generation=self.context.task_generation,
                current_connection_generation=self.config.connection_generation,
                allow_blocking_overlay=False,
            )
            diagnostics = dict(self.context.safe_gesture_diagnostics)
            diagnostics["post_swipe_transition_outcome"] = transition_outcome
            self.context.safe_gesture_diagnostics = diagnostics
            if transition_outcome == "PARTIAL_TRANSITION":
                self._handle_partial_transition_locked(
                    observation,
                    allow_blocking_overlay=False,
                )
                return
            if transition_outcome == "STABLE_OLD_ITEM":
                self._record_feed_anomaly_locked(
                    observation,
                    kind="post_swipe_stable_old_item",
                    transition_outcome=transition_outcome,
                )
                self._handle_partial_transition_locked(
                    observation,
                    allow_blocking_overlay=False,
                )
                return
            if transition_outcome == "STABLE_NEW_ITEM":
                anomaly_success_outcome = (
                    "POST_SWIPE_COMPLETION_RECOVERED"
                    if self._action_timing.get("completion_swipe_attempted")
                    else "RECOVERED_AFTER_SETTLE"
                )
            elif self._feed_anomaly_episode_id:
                self._finalize_feed_anomaly_locked("HARD_RISK")
            transition_confirmation_ok = is_transition_confirmation_observation(
                observation,
                self.config.action_signature_confidence_threshold,
                current_generation=self.context.observation_generation,
            )
            if not transition_confirmation_ok and not observation.ready:
                self._handle_action_unconfirmed_locked(observation)
                return
            if not transition_confirmation_ok and not safe:
                self.context.action_on_unsafe_page_count += 1
                code = self._signature_error_code(observation)
                if not code and observation.foreground_known and not observation.foreground_ok:
                    code = "post_swipe_foreground_lost"
                elif not code and not observation.fresh:
                    code = "post_swipe_not_fresh"
                elif not code:
                    code = "post_swipe_wrong_page"
                self._fail_action_locked(
                    code,
                    f"post-swipe page={observation.page_type}",
                    command_success=True,
                )
                return
            before = self._transition_before_observation
            signature_threshold = self.config.action_signature_confidence_threshold
            after_signature = _trusted_video_signature(observation, signature_threshold)
            before_signature = _trusted_video_signature(before, signature_threshold)
            signatures_trusted = bool(before_signature and after_signature)
            signature_transition = bool(
                self._transition_stable_candidate is None
                and signatures_trusted
                and after_signature != before_signature
            )
            binding_method, binding_value = _transition_confirmation_binding(observation)
            identity_transition = bool(
                binding_method == "video_identity"
                and binding_value
                and binding_value == observation.video_identity_signature
            )
            structural_transition = bool(
                binding_method == "content_structure_fingerprint"
                and binding_value
                and binding_value == observation.content_structure_fingerprint
            )
            if identity_transition:
                self.context.confirmation_method = "video_identity"
                if (
                    self.context.identity_before
                    and observation.video_identity_signature
                    == self.context.identity_before
                ):
                    if self._fallback_recovery_allowed_locked(observation):
                        self._enter_action_reobserve_locked(
                            "swipe_no_change",
                            "post-swipe Full Observe did not detect a new video",
                            adb_sent=True,
                        )
                    elif self._confirmation_reobserving_locked():
                        self._enter_action_reobserve_locked(
                            "swipe_no_change",
                            "post-swipe Full reobserve confirmed the original safe video",
                            adb_sent=True,
                        )
                    else:
                        self._fail_action_locked(
                            "swipe_no_change",
                            "post-swipe Full Observe did not detect a new video",
                            command_success=True,
                        )
                    return
            elif structural_transition:
                if self._transition_stable_candidate is None:
                    if before is None:
                        self._fail_action_locked(
                            "transition_unconfirmed",
                            "pre-swipe transition evidence is unavailable",
                            command_success=True,
                        )
                        return
                    evidence = interstitial_transition_evidence(before, observation)
                    self._action_timing["before_fingerprint"] = str(
                        evidence["before_fingerprint"] or ""
                    )
                    self._action_timing["first_after_fingerprint"] = str(
                        evidence["after_fingerprint"] or ""
                    )
                    self._action_timing["page_revision_freshness_only"] = float(
                        bool(evidence["page_revision_freshness_only"])
                    )
                    if (
                        signatures_trusted and after_signature == before_signature
                        or not signatures_trusted and not evidence["confirmed"]
                    ):
                        self._fail_action_locked(
                            "transition_unconfirmed",
                            "trusted content signature did not change"
                            if signatures_trusted else
                            f"content structure transition evidence insufficient: {','.join(evidence['changed_evidence']) or 'none'}",
                            command_success=True,
                        )
                        return
                    self.context.confirmation_method = str(
                        evidence["confirmation_method"]
                    )
                    if not signature_transition:
                        self._transition_stable_candidate = observation
                        self._rate.force_full("BURST")
                        self.context.next_observe_at = self._monotonic_clock() + min(
                            .25,
                            max(.05, float(self.config.action_poll_interval_sec)),
                        )
                        return
                candidate = self._transition_stable_candidate
                self._action_timing["stable_after_fingerprint"] = (
                    "" if signature_transition else str(
                        observation.content_structure_fingerprint or ""
                    )
                )
                stable = signature_transition or bool(
                    _transition_confirmation_binding(candidate)[0]
                    == "content_structure_fingerprint"
                    and candidate.page_family == observation.page_family
                    and _transition_confirmation_binding(candidate)[0]
                    == "content_structure_fingerprint"
                    and _transition_confirmation_binding(candidate)[1]
                    == observation.content_structure_fingerprint
                    and is_transition_confirmation_observation(
                        observation,
                        self.config.action_signature_confidence_threshold,
                        current_generation=self.context.observation_generation,
                    )
                )
                if not stable:
                    self._fail_action_locked(
                        "transition_unconfirmed",
                        "content structure transition did not remain stable on recheck",
                        command_success=True,
                    )
                    return
                started = self._action_timing.get("command_success_completed", 0.0)
                if started:
                    total_ms = max(
                        1,
                        int(round((self._monotonic_clock() - started) * 1000)),
                    )
                    self._action_timing["interstitial_confirmation_total_ms"] = float(total_ms)
                    self.context.interstitial_confirmation_total_ms = total_ms
            else:
                if not observation.ready:
                    self._handle_action_unconfirmed_locked(observation)
                    return
                self.context.action_on_unsafe_page_count += 1
                code = self._signature_error_code(observation) or "transition_unconfirmed"
                self._fail_action_locked(
                    code,
                    (
                        f"post-swipe page={observation.page_type}"
                        if not safe
                        else "post-swipe Full Observe has no authorized transition evidence"
                    ),
                    command_success=True,
                )
                return
            self._transition_stable_candidate = None
            self.context.successful_swipe_count += 1
            self.context.confirmation_success_count += 1
            self._apply_current_video_locked(observation)
            self._record_feed_action_result_locked(
                success=True,
                state="confirmed",
                message=(
                    "swipe command and interstitial transition confirmed"
                    if self.context.confirmation_method == "interstitial_transition"
                    else "swipe command and content structure transition confirmed"
                    if self.context.confirmation_method == "content_structure_transition"
                    else "swipe command and video change confirmed"
                ),
                command_success=True,
                confirmation_success=True,
                signature_after=observation.video_signature,
                observation=observation,
            )
            if anomaly_success_outcome:
                self._finalize_feed_anomaly_locked(anomaly_success_outcome)
                self._clear_recoverable_wait_locked(
                    emit_stage="feed_transition_recovered",
                    message="推荐页已恢复，按新内容重新生成任务计划",
                )
            if (self.config.max_swipes and self.context.successful_swipe_count >= int(self.config.max_swipes)) or (self._session_deadline and self._monotonic_clock() >= self._session_deadline):
                self._complete_action_session_locked("max_swipes" if self.config.max_swipes and self.context.successful_swipe_count >= int(self.config.max_swipes) else "runtime_expired")
            else:
                if safe:
                    self._start_dwell_locked(
                        observation,
                        start_reason="post_swipe_confirmed",
                    )
                else:
                    binding_method, binding_value = _transition_confirmation_binding(observation)
                    self._start_destination_handoff_locked(
                        observation,
                        binding_method=binding_method,
                        binding_value=binding_value,
                    )
                    self._set_action_phase_locked("observation", "post_swipe_destination_pending")
                    self._set_interaction_scope_none_locked("page_not_ready")
                    self._rate.force_full("BURST")
                    self.context.next_observe_at = 0.0

    def _clear_destination_handoff_locked(self) -> None:
        self._destination_handoff = {}
        self._destination_handoff_outcome = ""

    def _start_destination_handoff_locked(
        self,
        observation: PageObservationResult,
        *,
        binding_method: str,
        binding_value: str,
    ) -> None:
        self._destination_handoff = {
            "binding_method": str(binding_method or ""),
            "binding_value": str(binding_value or ""),
            "serial": self.state.serial,
            "worker_instance_id": self.worker_instance_id,
            "task_generation": int(self.context.task_generation),
            "connection_generation": int(self.config.connection_generation),
            "session_generation": int(observation.session_generation or 0),
            "observation_generation": int(self.context.observation_generation),
            "operation_id": str(self.context.action_operation_id or ""),
            "started_monotonic": float(self._monotonic_clock()),
            "pending_full_count": 1,
            "max_pending_fulls": max(1, int(self.config.max_burst_observations)),
            "deadline_monotonic": float(self._monotonic_clock()) + max(
                .05, float(self.config.post_swipe_confirmation_timeout_sec)
            ),
        }
        self._destination_handoff_outcome = "pending"

    def _destination_handoff_wait_allowed_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        return bool(
            self._destination_handoff
            and self._destination_handoff_outcome == "pending"
            and self._destination_handoff_binding_matches_locked(observation)
            and observation.foreground_known
            and observation.foreground_ok
            and not observation.blocking_overlay_present
            and not observation.editable_field_present
            and not observation.risk_control_present
        )

    def _fail_destination_handoff_locked(
        self,
        error_code: str,
        message: str,
    ) -> None:
        self._pending_gesture_token = None
        if self._pending_plan_lease is not None and not self._pending_plan_lease.consumed:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = (
                self._pending_plan_lease.invalidation_reason or error_code
            )
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._clear_caption_recheck_locked()
        self._clear_destination_handoff_locked()
        self._destination_handoff_outcome = "failed"
        self._begin_suspension_locked(error_code)
        self.context.last_error = f"{error_code}: {message}"[:400]
        self.context.last_historical_error = self.context.last_error
        self.state.last_error = self.context.last_error
        self.context.recovery_stop_reason = error_code
        self.context.last_policy_reason = error_code
        self.context.waiting_manual = True
        self.context.pause_event.set()
        self._set_action_phase_locked("waiting_manual", "waiting_manual")
        self._set_interaction_scope_none_locked(error_code)
        self._set_lifecycle("waiting_manual", "paused", "waiting_manual")

    def _recover_destination_capability_timeout_locked(self, message: str) -> None:
        self.context.last_historical_error = (
            f"destination_capability_timeout: {message}"[:400]
        )
        self.context.last_error = None
        self.state.last_error = None
        self.context.recovery_stop_reason = ""
        self.context.last_policy_reason = "destination_capability_recovery"
        self.context.waiting_manual = False
        self.context.pause_event.clear()
        self._abandon_feed_interaction_plan_locked(
            "abandoned_destination_capability_timeout"
        )
        self._clear_destination_handoff_locked()
        self._queue_app_recovery_locked("destination_capability_timeout")

    def _destination_handoff_binding_matches_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        handoff = self._destination_handoff
        if not handoff:
            return False
        if str(observation.serial or "") != str(handoff.get("serial") or ""):
            return False
        if str(observation.worker_instance_id or "") != str(handoff.get("worker_instance_id") or ""):
            return False
        if int(self.context.task_generation) != int(handoff.get("task_generation") or 0):
            return False
        if int(self.config.connection_generation) != int(handoff.get("connection_generation") or 0):
            return False
        if int(observation.session_generation or 0) != int(handoff.get("session_generation") or 0):
            return False
        if int(observation.observation_generation or 0) != int(handoff.get("observation_generation") or 0):
            return False
        if str(self.context.action_operation_id or "") != str(handoff.get("operation_id") or ""):
            return False
        method, value = _transition_confirmation_binding(observation)
        return bool(
            method == handoff.get("binding_method")
            and value
            and value == handoff.get("binding_value")
        )

    def _advance_destination_handoff_locked(
        self,
        observation: PageObservationResult,
        *,
        safe: bool,
    ) -> str:
        if not self._destination_handoff:
            return "inactive"
        handoff = self._destination_handoff
        if not self._destination_handoff_binding_matches_locked(observation):
            self._fail_destination_handoff_locked(
                "destination_changed",
                "post-swipe destination binding changed before capability became ready",
            )
            return "failed"
        if observation.blocking_overlay_present or observation.editable_field_present or observation.risk_control_present:
            self._fail_destination_handoff_locked(
                "post_swipe_wrong_page",
                f"action blocked on destination page={observation.page_type}",
            )
            return "failed"
        if not observation.foreground_known or not observation.foreground_ok:
            self._fail_destination_handoff_locked(
                "post_swipe_foreground_lost",
                "foreground changed while destination handoff was pending",
            )
            return "failed"
        now = self._monotonic_clock()
        if now >= float(handoff.get("deadline_monotonic") or 0.0):
            self._recover_destination_capability_timeout_locked(
                "destination capability remained unavailable within absolute handoff deadline",
            )
            return "recovering"
        if observation.source != "full_observe" or observation.result_category != "success":
            self._destination_handoff_outcome = "pending"
            return "pending"
        if not observation.fresh:
            self._fail_destination_handoff_locked(
                "post_swipe_not_fresh",
                "destination handoff received a stale Full Observe result",
            )
            return "failed"
        if safe:
            self._clear_destination_handoff_locked()
            self._destination_handoff_outcome = "ready"
            return "ready"
        if int(handoff.get("pending_full_count") or 0) >= int(handoff.get("max_pending_fulls") or 1):
            self._recover_destination_capability_timeout_locked(
                "destination capability remained unavailable within bounded Fresh Full handoff budget",
            )
            return "recovering"
        handoff["pending_full_count"] = int(handoff.get("pending_full_count") or 0) + 1
        self._destination_handoff_outcome = "pending"
        self._set_interaction_scope_none_locked("page_not_ready")
        self._rate.force_full("BURST")
        self.context.next_observe_at = 0.0
        return "pending"

    def _safe_gesture_config_int(self, name: str, default: int, low: int, high: int) -> int:
        try:
            return max(low, min(high, int(self.config.safe_gesture_config.get(name, default))))
        except (TypeError, ValueError):
            return default

    def _estimate_action_wait_locked(self) -> int:
        fallback = self._safe_gesture_config_int("queue_estimated_service_ms", 300, 1, 5000)
        estimate = getattr(self._action_resource, "estimate_wait_ms", None)
        if callable(estimate):
            try:
                return max(0, int(estimate(
                    self.state.serial,
                    AdbPriority.WORKER,
                    fallback_service_ms=fallback,
                )))
            except (TypeError, ValueError, RuntimeError):
                pass
        diagnostics = getattr(self._action_resource, "diagnostics", None)
        row = dict(diagnostics() or {}) if callable(diagnostics) else {}
        active = int(row.get("active") or 0)
        pending = int(row.get("pending") or 0)
        limit = max(1, int(row.get("limit") or 1))
        service = max(1, int(row.get("resource_execution_ms_avg") or fallback))
        return service if active >= limit or pending > active else 0

    def _invalidate_pending_plan_locked(
        self,
        reason: str,
        *,
        changed_fields: list[str] | None = None,
    ) -> None:
        lease = self._pending_plan_lease
        if lease is not None:
            lease.invalidated = True
            lease.invalidation_reason = reason
        diagnostics = self.context.safe_gesture_diagnostics
        diagnostics["plan_invalidation_reason"] = reason
        diagnostics["page_binding_changed_fields"] = list(changed_fields or [])[:12]

    def _defer_safe_action_locked(
        self,
        reason: str,
        message: str,
        *,
        video_identity: str = "",
        page_revision: int | None = None,
        runtime_operation_id: str = "",
        observation: PageObservationResult | None = None,
        no_safe_path: bool = False,
    ) -> bool:
        diagnostics = self.context.safe_gesture_diagnostics
        diagnostics["soft_no_safe_path_count"] = int(diagnostics.get("soft_no_safe_path_count") or 0) + 1
        lease_binding = self._pending_plan_lease.binding if self._pending_plan_lease is not None else {}
        if no_safe_path:
            identity = str(
                video_identity
                or (observation.video_identity_signature if observation is not None else "")
                or self.context.current_video_identity_signature
                or self._latest_full_binding.get("video_identity")
                or lease_binding.get("video_identity")
                or ""
            )
            fingerprint = str(
                (observation.content_structure_fingerprint if observation is not None else "")
                or self.context.current_action_binding_value
                or ""
            )
            failure_binding = {
                "item_key": (
                    f"video:{identity}"
                    if identity
                    else f"structural:{self._feed_action_lifecycle_index}"
                ),
                "video_identity": identity,
                "content_structure_fingerprint": fingerprint,
                "page_revision": int(
                page_revision
                if page_revision is not None
                else self._latest_full_binding.get(
                    "page_revision",
                    lease_binding.get("page_revision", 0),
                ) or 0
                ),
                "failure_class": "no_safe_path",
            }
            previous_binding = diagnostics.get("consecutive_no_safe_path_binding")
            previous_binding = previous_binding if isinstance(previous_binding, Mapping) else {}
            same_item = bool(
                previous_binding.get("item_key") == failure_binding["item_key"]
                and previous_binding.get("failure_class") == "no_safe_path"
            )
            consecutive = (
                int(diagnostics.get("consecutive_no_safe_path_count") or 0) + 1
                if same_item else 1
            )
            diagnostics["consecutive_no_safe_path_count"] = consecutive
            diagnostics["consecutive_no_safe_path_binding"] = failure_binding
            diagnostics["failure_class"] = "no_safe_path"
            diagnostics["last_no_safe_path_reason"] = reason
            diagnostics["safe_retry_count"] = min(
                consecutive,
                max(0, self._safe_gesture_config_int("no_safe_path_manual_threshold", 3, 1, 20) - 1),
            )
        threshold = self._safe_gesture_config_int("no_safe_path_manual_threshold", 3, 1, 20)
        self._pending_gesture_token = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        if self._pending_plan_lease is not None:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = reason
        self._pending_plan_lease = None
        self._clear_caption_recheck_locked()
        diagnostics = self.context.safe_gesture_diagnostics
        fallback_enabled = bool(
            self.config.safe_gesture_config.get("fallback_enabled", False)
        )
        fallback_already_used = bool(
            fallback_enabled
            and self._fallback_execution_item_index
            == self._feed_action_lifecycle_index
        )
        if (
            no_safe_path
            and int(diagnostics["consecutive_no_safe_path_count"]) >= threshold
            and fallback_enabled
            and not fallback_already_used
        ):
            diagnostics.update({
                "fallback_enabled": True,
                "fallback_triggered": True,
                "fallback_reason": reason,
                "plan_mode": "fallback",
                "safe_retry_count": max(0, threshold - 1),
            })
            return True
        if no_safe_path and int(diagnostics["consecutive_no_safe_path_count"]) >= threshold:
            diagnostics.update({
                "fallback_enabled": fallback_enabled,
                "fallback_triggered": False,
                "fallback_reason": reason,
                "plan_mode": "strict",
            })
            if not fallback_already_used:
                self._fail_action_locked(
                    "safe_gesture_unavailable",
                    f"{reason}: {message}",
                )
                return False
            self._set_interaction_scope_none_locked("safe_gesture_reobserve")
        self._record_feed_action_result_locked(
            False,
            "deferred",
            f"{reason}: {message}",
            runtime_operation_id=runtime_operation_id,
        )
        self.context.last_historical_error = f"{reason}: {message}"[:400]
        self.context.last_error = None
        self.context.waiting_manual = False
        backoff_ms = self._safe_gesture_config_int(
            "no_safe_path_backoff_ms",
            max(50, int(float(self.config.safe_gesture_config.get("no_safe_path_backoff_seconds", .5) or .5) * 1000)),
            50,
            10000,
        )
        now = self._monotonic_clock()
        self._rate.force_full("BURST")
        self._rate.next_full_at = now + (backoff_ms / 1000.0)
        self.context.next_observe_at = now + (backoff_ms / 1000.0)
        self._set_action_phase_locked("pre_swipe_observe", "safe_gesture_reobserve")
        return False

    def _confirmation_reobserving_locked(self) -> bool:
        return bool(
            self._action_phase == "confirming"
            and self._action_timing.get("confirmation_reobserve_count")
        )

    def _benign_feed_anomaly_locked(
        self,
        observation: PageObservationResult,
        *,
        allow_blocking_overlay: bool = False,
    ) -> bool:
        return is_benign_feed_anomaly_observation(
            observation,
            current_generation=self.context.observation_generation,
            current_worker_instance_id=self.worker_instance_id,
            current_task_generation=self.context.task_generation,
            current_connection_generation=self.config.connection_generation,
            allow_blocking_overlay=allow_blocking_overlay,
        )

    def _reset_recovery_episode_locked(self, reason: str) -> None:
        if not (
            self.context.recovery_count
            or self.context.recovery_attempt_count
            or self.context.last_recovery_signature
            or self.context.recovery_stop_reason
        ):
            return
        self.context.recovery_count = 0
        self.context.recovery_attempt_count = 0
        self.context.recovery_budget_remaining = 2
        self.context.same_page_streak = 0
        self.context.last_recovery_signature = ""
        self.context.recovery_stop_reason = ""
        diagnostics = dict(self.context.safe_gesture_diagnostics)
        diagnostics["recovery_episode_reset_reason"] = reason
        self.context.safe_gesture_diagnostics = diagnostics

    def _abandon_feed_interaction_plan_locked(self, reason: str) -> dict[str, Any]:
        abandoned = deepcopy(self._feed_interaction_plan)
        if abandoned:
            abandoned["status"] = reason
            binding = (
                str(abandoned.get("binding_method") or ""),
                str(abandoned.get("binding_value") or ""),
            )
            if binding[0] and binding[1]:
                self._feed_interaction_history.add(binding)
        self._feed_interaction_plan = {}
        self._scheduled_feed_interaction = ""
        self._active_feed_interaction = ""
        self._scheduled_interaction_lifecycle_index = self._feed_action_lifecycle_index
        diagnostics = dict(self.context.safe_gesture_diagnostics)
        diagnostics.update({
            "interaction_plan_status": reason,
            "abandoned_interaction_plan": abandoned,
        })
        self.context.safe_gesture_diagnostics = diagnostics
        return abandoned

    def _record_feed_anomaly_locked(
        self,
        observation: PageObservationResult,
        *,
        kind: str,
        transition_outcome: str,
        policy_reason: str = "",
        export_ready: bool = False,
    ) -> dict[str, Any]:
        if not self._feed_anomaly_episode_id:
            self._feed_anomaly_episode_sequence += 1
            self._feed_anomaly_episode_id = (
                f"{self.worker_instance_id}:{self.context.task_generation}:"
                f"{self._feed_anomaly_episode_sequence}"
            )
        incident = deepcopy(self.context.feed_anomaly_incident)
        if incident.get("episode_id") != self._feed_anomaly_episode_id:
            original_plan = deepcopy(
                self.context.safe_gesture_diagnostics.get("last_plan") or {}
            )
            before = self._transition_before_observation
            pre_binding = _transition_confirmation_binding(before) if before else ("", "")
            incident = {
                "episode_id": self._feed_anomaly_episode_id,
                "started_at": self._wall_clock(),
                "timestamp": self._wall_clock(),
                "worker_started_at": self._worker_started_at,
                "serial": self.state.serial,
                "worker_instance_id": self.worker_instance_id,
                "worker_pid": self._pid_provider(),
                "task_generation": self.context.task_generation,
                "connection_generation": self.config.connection_generation,
                "previous_worker_instance_id": "",
                "worker_recreated": bool(self.context.task_generation > 1),
                "action_start_delay_seconds": (
                    self.context.startup_delay_planned_seconds
                ),
                "action_not_before_remaining_seconds": (
                    self.context.startup_delay_remaining_seconds
                ),
                "startup_phase": (
                    "waiting"
                    if self.context.startup_delay_remaining_seconds > 0
                    else "complete"
                ),
                "startup_elapsed_seconds": (
                    self.context.startup_delay_elapsed_seconds
                ),
                "current_action_phase": self._action_phase,
                "current_action": self.context.current_action,
                "original_operation_id": self.context.action_operation_id,
                "original_action_timing": deepcopy(self._action_timing),
                "original_swipe_plan": original_plan,
                "original_swipe": {
                    "start_x": original_plan.get("start_x"),
                    "start_y": original_plan.get("start_y"),
                    "end_x": original_plan.get("end_x"),
                    "end_y": original_plan.get("end_y"),
                    "duration_ms": original_plan.get("duration_ms"),
                    "command_started": self._action_timing.get("started"),
                    "command_completed": self._action_timing.get("completed"),
                    "adb_return_code": getattr(
                        self._last_scroll_result, "return_code", None
                    ),
                },
                "pre_binding": {
                    "method": pre_binding[0], "value": pre_binding[1],
                },
                "previous_binding": {
                    "method": pre_binding[0], "value": pre_binding[1],
                },
                "last_trusted_raw_page_type": str(
                    before.raw_page_type if before else observation.raw_page_type
                ),
                "last_trusted_interaction_scope": str(
                    before.interaction_scope if before else observation.interaction_scope
                ),
                "last_trusted_binding": {
                    "method": pre_binding[0], "value": pre_binding[1],
                },
                "pre_signature": str(before.video_signature if before else ""),
                "pre_content_fingerprint": str(
                    before.content_structure_fingerprint if before else ""
                ),
                "feed_interaction_plan": deepcopy(self._feed_interaction_plan),
                "dwell": {
                    "planned_seconds": self.context.dwell_planned_seconds,
                    "elapsed_seconds": self.context.dwell_elapsed_seconds,
                    "remaining_seconds": self.context.dwell_remaining_seconds,
                    "source": self.context.dwell_source,
                },
                "action_history": [
                    deepcopy(item) for item in self.context.action_result_history[-16:]
                ],
                "transition_history": [],
                "completion_swipe_count": 0,
                "completion_swipe_attempted": False,
                "completion_swipe": {},
            }
        transition_history = list(incident.get("transition_history") or [])
        transition_row = {
            "observed_at": observation.observed_at,
            "observation_request_id": observation.observation_request_id,
            "observation_generation": observation.observation_generation,
            "page_revision": observation.page_revision,
            "outcome": transition_outcome,
        }
        if not transition_history or transition_history[-1] != transition_row:
            transition_history.append(transition_row)
        post_binding = _transition_confirmation_binding(observation)
        reason = {
            "post_swipe_partial_transition": "POST_SWIPE_PARTIAL_TRANSITION",
            "post_swipe_stable_old_item": "POST_SWIPE_STABLE_OLD_ITEM",
            "recoverable_feed_overlay": "BENIGN_FEED_ANOMALY_FAIL_FORWARD",
        }.get(kind, kind.upper())
        if (
            transition_outcome == "PARTIAL_TRANSITION"
            and self._action_timing.get("completion_swipe_attempted")
        ):
            reason = "POST_SWIPE_COMPLETION_FAILED"
        raw_xml = str(observation.diagnostic_raw_xml or "")
        incident.update({
            "kind": kind,
            "reason": reason,
            "updated_at": self._wall_clock(),
            "active": True,
            "export_ready": bool(export_ready),
            "transition_outcome": transition_outcome,
            "final_transition_outcome": transition_outcome,
            "transition_history": transition_history[-8:],
            "post_binding": {
                "method": post_binding[0], "value": post_binding[1],
            },
            "current_binding": {
                "method": post_binding[0], "value": post_binding[1],
            },
            "post_signature": observation.video_signature,
            "post_content_fingerprint": observation.content_structure_fingerprint,
            "raw_page_type": observation.raw_page_type,
            "current_page": observation.page_type,
            "page_family": observation.page_family,
            "interaction_scope": observation.interaction_scope,
            "foreground_known": observation.foreground_known,
            "foreground_ok": observation.foreground_ok,
            "vertical_feed_container_present": observation.vertical_feed_container_present,
            "bottom_feed_navigation_present": observation.bottom_feed_navigation_present,
            "blocking_overlay_present": observation.blocking_overlay_present,
            "editable_field_present": observation.editable_field_present,
            "risk_control_present": observation.risk_control_present,
            "safe_swipe_supported": observation.safe_swipe_supported,
            "policy_decision": self.context.last_policy_decision,
            "policy_reason": policy_reason or self.context.last_policy_reason,
            "recovery_attempt_count": self.context.recovery_attempt_count,
            "recovery_budget_remaining": self.context.recovery_budget_remaining,
            "last_recovery_signature": self.context.last_recovery_signature,
            "action_binding_method": _observation_action_binding(observation)[0],
            "action_binding_value": _observation_action_binding(observation)[1],
            "observation_request_id": observation.observation_request_id,
            "observation_generation": observation.observation_generation,
            "page_revision": observation.page_revision,
            "session_generation": observation.session_generation,
            "last_error": self.context.last_error or "",
            "last_historical_error": self.context.last_historical_error or "",
            "raw_xml_available": bool(raw_xml),
            "raw_xml_character_count": len(raw_xml),
            "raw_xml": raw_xml,
        })
        if not incident.get("first_confirmation"):
            incident["first_confirmation"] = {
                "raw_page_type": observation.raw_page_type,
                "page_type": observation.page_type,
                "page_family": observation.page_family,
                "ready": observation.ready,
                "interaction_scope": observation.interaction_scope,
                "transition_outcome": transition_outcome,
            }
        self.context.feed_anomaly_incident = incident
        return incident

    def _finalize_feed_anomaly_locked(self, outcome: str) -> None:
        if not self._feed_anomaly_episode_id:
            return
        incident = deepcopy(self.context.feed_anomaly_incident)
        incident.update({
            "active": False,
            "export_ready": True,
            "final_outcome": outcome,
            "reason": outcome,
            "final_transition_outcome": (
                "STABLE_NEW_ITEM"
                if outcome in {
                    "RECOVERED_AFTER_SETTLE",
                    "POST_SWIPE_COMPLETION_RECOVERED",
                    "SAFE_FEED_REOBSERVED",
                }
                else "HARD_RISK" if outcome == "HARD_RISK"
                else incident.get("transition_outcome")
            ),
            "updated_at": self._wall_clock(),
        })
        self.context.feed_anomaly_incident = incident
        self._feed_anomaly_episode_id = ""

    def _fail_forward_feed_anomaly_locked(
        self,
        observation: PageObservationResult,
        *,
        kind: str,
        transition_outcome: str,
        policy_reason: str = "",
    ) -> None:
        incident = self._record_feed_anomaly_locked(
            observation,
            kind=kind,
            transition_outcome=transition_outcome,
            policy_reason=policy_reason,
            export_ready=True,
        )
        abandoned = self._abandon_feed_interaction_plan_locked(
            "abandoned_context_changed"
        )
        incident = deepcopy(self.context.feed_anomaly_incident)
        incident.update({
            "active": False,
            "export_ready": True,
            "final_outcome": "BENIGN_FAIL_FORWARD",
            "reason": (
                "POST_SWIPE_COMPLETION_FAILED"
                if self._action_timing.get("completion_swipe_attempted")
                else "BENIGN_FEED_ANOMALY_FAIL_FORWARD"
            ),
            "final_transition_outcome": transition_outcome,
            "abandoned_interaction_plan": abandoned,
        })
        self.context.feed_anomaly_incident = incident
        if self._pending_plan_lease is not None:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = "feed_anomaly_fail_forward"
        self._pending_gesture_token = None
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._transition_before_observation = None
        self._transition_stable_candidate = None
        self._confirmation_deadline = 0.0
        self._clear_destination_handoff_locked()
        self.context.action_operation_id = ""
        self.context.command_was_sent = False
        self.context.last_error = None
        self.state.last_error = None
        self.context.waiting_manual = False
        self.context.pause_event.clear()
        self.context.recovery_action = "wait"
        self.context.recovery_stop_reason = ""
        self.context.last_policy_decision = "wait"
        self.context.last_policy_reason = "feed_anomaly_fail_forward"
        self._set_interaction_scope_none_locked("feed_anomaly_reobserve")
        self._set_action_phase_locked("observation", "feed_anomaly_reobserve")
        self._rate.force_full("BURST")
        backoff_ms = self._safe_gesture_config_int(
            "no_safe_path_backoff_ms", 500, 50, 10000
        )
        self.context.next_observe_at = self._monotonic_clock() + backoff_ms / 1000.0

    def _handle_benign_feed_overlay_locked(
        self,
        observation: PageObservationResult,
        *,
        policy_reason: str = "",
    ) -> None:
        if self._recovery_future is not None and (
            self._recovery_submission is not None
            and self._recovery_submission[4] == "app_recovery"
        ):
            self.context.recovery_action = "app_recovery"
            return
        incident = self._record_feed_anomaly_locked(
            observation,
            kind="recoverable_feed_overlay",
            transition_outcome="PARTIAL_TRANSITION",
            policy_reason=policy_reason,
        )
        continuity = str(incident.get("episode_id") or self._feed_anomaly_episode_id)
        recoverable = self.context.recoverable_task_context
        if not (
            recoverable.get("kind") == "feed_overlay"
            and recoverable.get("continuity_key") == continuity
        ):
            self._start_recoverable_wait_locked(
                kind="feed_overlay",
                stage="feed_overlay_wait",
                continuity_key=continuity,
                message="推荐页出现普通遮罩波动，等待8秒自动恢复",
            )
            return
        if not self._recoverable_wait_due_locked("feed_overlay"):
            self.context.recovery_action = "wait_then_recover"
            return
        if self._session_deadline and self._monotonic_clock() >= self._session_deadline:
            self._complete_action_session_locked("runtime_expired")
            return
        if recoverable.get("stage") == "feed_overlay_wait" and (
            observation.safe_back_supported
            and self._action_resource is not None
            and self._recovery_action_executor is not None
        ):
            recoverable["stage"] = "feed_overlay_back_queued"
            recoverable["message"] = "推荐页遮罩仍在，执行一次安全返回后重新确认"
            self._emit_recovery_event_locked(
                "feed_overlay_back_queued",
                "推荐页遮罩仍在，执行一次安全返回后重新确认",
            )
            if self._queue_recovery_locked(observation):
                return
        incident = deepcopy(self.context.feed_anomaly_incident)
        incident["export_ready"] = True
        incident["final_outcome"] = "APP_RECOVERY_REQUIRED"
        self.context.feed_anomaly_incident = incident
        self._queue_app_recovery_locked("persistent_benign_feed_overlay")

    def _handle_partial_transition_locked(
        self,
        observation: PageObservationResult,
        *,
        allow_blocking_overlay: bool,
    ) -> None:
        incident = self._record_feed_anomaly_locked(
            observation,
            kind="post_swipe_partial_transition",
            transition_outcome="PARTIAL_TRANSITION",
        )
        continuity = str(incident.get("episode_id") or self._feed_anomaly_episode_id)
        recoverable = self.context.recoverable_task_context
        if not (
            recoverable.get("kind") == "feed_transition"
            and recoverable.get("continuity_key") == continuity
        ):
            self._start_recoverable_wait_locked(
                kind="feed_transition",
                stage="feed_natural_wait",
                continuity_key=continuity,
                message="推荐页切换未完整，先自然等待8秒",
            )
            self._set_action_phase_locked("confirming", "feed_natural_wait")
            return
        if not self._recoverable_wait_due_locked("feed_transition"):
            return
        if self._session_deadline and self._monotonic_clock() >= self._session_deadline:
            self._complete_action_session_locked("runtime_expired")
            return
        completion_count = int(incident.get("completion_swipe_count") or 0)
        maximum = max(0, int(self.config.feed_anomaly_max_completion_swipes))
        if completion_count >= maximum:
            incident = deepcopy(self.context.feed_anomaly_incident)
            incident.update({
                "active": False,
                "export_ready": True,
                "final_outcome": "APP_RECOVERY_REQUIRED",
                "reason": "POST_SWIPE_COMPLETION_EXHAUSTED",
            })
            self.context.feed_anomaly_incident = incident
            self._queue_app_recovery_locked("persistent_partial_feed_transition")
            return
        current_session_generation = int(
            self.context.observation_diagnostics.get(
                "session_generation", observation.session_generation
            )
            or 0
        )
        completion_safe = bool(
            not allow_blocking_overlay
            and is_action_safe_observation(
                observation,
                current_generation=self.context.observation_generation,
                page_change_pending=False,
                session_invalidated=bool(
                    self.context.observation_diagnostics.get("session_invalidated")
                ),
                signature_confidence_threshold=self.config.action_signature_confidence_threshold,
                action_type="scroll",
                current_worker_instance_id=self.worker_instance_id,
                current_task_generation=self.context.task_generation,
                current_connection_generation=self.config.connection_generation,
                current_session_generation=current_session_generation,
            )
        )
        if not completion_safe:
            incident = deepcopy(self.context.feed_anomaly_incident)
            incident.update({"export_ready": True, "final_outcome": "APP_RECOVERY_REQUIRED"})
            self.context.feed_anomaly_incident = incident
            self._queue_app_recovery_locked("partial_feed_without_safe_completion")
            return
        original_operation_id = str(incident.get("original_operation_id") or "")
        abandoned = (
            self._abandon_feed_interaction_plan_locked("abandoned_context_changed")
            if completion_count == 0
            else deepcopy(incident.get("abandoned_interaction_plan") or {})
        )
        self._transition_before_observation = observation
        self._submit_swipe_locked(observation)
        if self.context.waiting_manual:
            return
        self._action_timing.update({
            "completion_swipe_attempted": float(completion_count + 1),
            "feed_completion_swipe": float(completion_count + 1),
            "original_operation_id": original_operation_id,
        })
        incident = deepcopy(self.context.feed_anomaly_incident)
        incident.update({
            "completion_swipe_count": completion_count + 1,
            "completion_swipe_attempted": True,
            "completion_operation_id": self.context.action_operation_id,
            "completion_swipe_plan": deepcopy(
                self.context.safe_gesture_diagnostics.get("last_plan") or {}
            ),
            "completion_swipe": deepcopy(
                self.context.safe_gesture_diagnostics.get("last_plan") or {}
            ),
            "abandoned_interaction_plan": abandoned,
            "export_ready": False,
        })
        self.context.feed_anomaly_incident = incident

    def _post_swipe_incomplete_confirmation_wait_allowed_locked(
        self,
        observation: PageObservationResult,
    ) -> bool:
        """Allow bounded reobserve without authorizing the next feed action."""
        return bool(
            self._action_phase == "confirming"
            and self.context.action_operation_id
            and self.context.command_was_sent
            and self._action_timing.get("command_success_completed")
            and observation.observation_generation == self.context.observation_generation
            and (not observation.task_generation or observation.task_generation == self.context.task_generation)
            and (
                not observation.connection_generation
                or observation.connection_generation == self.config.connection_generation
            )
            and observation.serial == self.state.serial
            and observation.worker_instance_id == self.worker_instance_id
            and not observation.ready
            and raw_page_category(observation.raw_page_type) in IDENTITY_CATEGORIES
            and is_feed_only_scrollable_page(observation.page_type)
            and observation.vertical_feed_container_present
            and observation.bottom_feed_navigation_present
            and not observation.blocking_overlay_present
            and not observation.editable_field_present
            and not observation.risk_control_present
            and is_successful_full_confirmation(
                observation,
                self.config.action_signature_confidence_threshold,
            )
        )

    def _post_swipe_reobserve_safe_locked(
        self,
        observation: PageObservationResult | None = None,
    ) -> bool:
        if (
            self.context.blocking_overlay_present
            or self.context.editable_field_present
            or self.context.risk_control_present
            or bool(self.context.observation_diagnostics.get("session_invalidated"))
            or (self.context.foreground_known and not self.context.foreground_ok)
        ):
            return False
        candidate_page = (
            observation.page_type
            if observation is not None and observation.page_type not in {"", "unknown", "ambiguous", "loading", "not_checked"}
            else self.context.current_page
        )
        if not is_feed_only_scrollable_page(candidate_page):
            return False
        if observation is None:
            return True
        return not bool(
            observation.error_code in _HARD_DEVICE_OBSERVATION_ERROR_CODES
            or observation.error_code == "session_invalidated"
            or observation.blocking_overlay_present
            or observation.editable_field_present
            or observation.risk_control_present
            or (observation.foreground_known and not observation.foreground_ok)
            or (
                observation.result_category == "success"
                and not is_feed_only_scrollable_page(observation.page_type)
            )
        )

    def _fallback_recovery_allowed_locked(
        self,
        observation: PageObservationResult | None = None,
    ) -> bool:
        diagnostics = self.context.safe_gesture_diagnostics
        plan = diagnostics.get("last_plan")
        plan = plan if isinstance(plan, Mapping) else {}
        plan_mode = str(plan.get("plan_mode") or diagnostics.get("plan_mode") or "strict")
        return bool(
            self.config.safe_gesture_config.get("fallback_enabled", False)
            and diagnostics.get("fallback_used")
            and plan_mode == "fallback"
            and self._action_timing.get("command_success_completed")
            and self._post_swipe_reobserve_safe_locked(observation)
        )

    def _enter_action_reobserve_locked(
        self,
        reason: str,
        message: str,
        *,
        adb_sent: bool,
        preserve_confirmation: bool = False,
    ) -> None:
        active_operation_id = self.context.action_operation_id
        self._pending_gesture_token = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._pending_plan_lease = None
        self._transition_stable_candidate = None
        self._clear_caption_recheck_locked()
        self._record_feed_action_result_locked(
            False,
            "deferred",
            message,
            error_code=reason,
            command_success=adb_sent,
            runtime_operation_id=(
                active_operation_id
                or f"fallback-reobserve-{self._feed_action_lifecycle_index}"
            ),
        )
        self.context.last_historical_error = f"{reason}: {message}"[:400]
        self.context.last_error = None
        self.state.last_error = None
        self.context.waiting_manual = False
        self.context.pause_event.clear()
        self._set_interaction_scope_none_locked("page_change_pending")
        backoff_ms = self._safe_gesture_config_int(
            "no_safe_path_backoff_ms",
            max(50, int(float(self.config.safe_gesture_config.get("no_safe_path_backoff_seconds", .5) or .5) * 1000)),
            50,
            10000,
        )
        next_observe_at = self._monotonic_clock() + (backoff_ms / 1000.0)
        self._rate.force_full("BURST")
        self._rate.next_full_at = next_observe_at
        self.context.next_observe_at = next_observe_at
        self._confirmation_deadline = 0.0
        if preserve_confirmation:
            self._action_timing["confirmation_reobserve_count"] = float(
                int(self._action_timing.get("confirmation_reobserve_count", 0.0)) + 1
            )
            self._confirmation_deadline = next_observe_at + max(
                .05,
                float(self.config.post_swipe_confirmation_timeout_sec),
            )
            self._set_action_phase_locked("confirming", "post_swipe_reobserve")
        else:
            self._set_action_phase_locked("pre_swipe_observe", "fallback_reobserve")

    def _authorize_pending_plan_at_resource_start_locked(self, now: float) -> dict[str, Any]:
        def record_prevented() -> None:
            diagnostics = self.context.safe_gesture_diagnostics
            diagnostics["adb_submission_prevented_count"] = int(
                diagnostics.get("adb_submission_prevented_count") or 0
            ) + 1

        plan = self._pending_swipe_plan
        lease = self._pending_plan_lease
        if plan is None or lease is None:
            self._invalidate_pending_plan_locked("plan_lease_missing")
            record_prevented()
            raise _PlanExecutionPrevented("plan_lease_missing")
        if lease.issuer is not self._plan_lease_issuer:
            self._invalidate_pending_plan_locked("plan_lease_untrusted")
            record_prevented()
            raise _PlanExecutionPrevented("plan_lease_untrusted")
        if lease.consumed:
            self._invalidate_pending_plan_locked("plan_already_consumed")
            record_prevented()
            raise _PlanExecutionPrevented("plan_already_consumed")
        if lease.invalidated:
            record_prevented()
            raise _PlanExecutionPrevented(lease.invalidation_reason or "plan_invalidated")
        if _swipe_plan_fingerprint(plan) != lease.fingerprint:
            self._invalidate_pending_plan_locked("plan_payload_changed")
            record_prevented()
            raise _PlanExecutionPrevented("plan_payload_changed")

        expected = lease.binding
        current_binding_method, current_binding_value = self._current_action_binding_locked()
        actual = {
            "serial": self.state.serial,
            "worker_instance_id": self.worker_instance_id,
            "operation_id": self.context.action_operation_id,
            "task_generation": self.context.task_generation,
            "connection_generation": self.config.connection_generation,
            "observation_generation": self.context.observation_generation,
            "page_family": self.context.page_family,
            "interaction_scope": self.context.interaction_scope,
            "action_binding_method": current_binding_method,
            "action_binding_value": current_binding_value,
            "video_identity": self.context.current_video_identity_signature,
        }
        changed = [
            name for name, value in actual.items()
            if expected.get(name) != value
        ]
        for name in (
            "serial", "worker_instance_id", "task_generation",
            "connection_generation", "session_generation",
            "observation_generation", "page_revision", "page_family",
            "interaction_scope",
            "screen_width", "screen_height", "action_binding_method",
            "action_binding_value", "video_identity",
        ):
            if name in self._latest_full_binding and expected.get(name) != self._latest_full_binding.get(name):
                changed.append(name)
        diagnostics_for_serial = getattr(self._page_observer, "diagnostics_for_serial", None)
        if callable(diagnostics_for_serial):
            observation_diagnostics = dict(diagnostics_for_serial(self.state.serial) or {})
            if (
                "session_generation" in observation_diagnostics
                and int(observation_diagnostics.get("session_generation") or 0)
                != int(expected.get("session_generation") or 0)
            ):
                changed.append("session_generation")
        cache_diagnostics = getattr(self._page_observer, "cache_diagnostics", None)
        if callable(cache_diagnostics):
            cache_row = dict(cache_diagnostics(self.state.serial) or {})
            expected_consumed_revision = int(expected.get("page_revision") or 0) + 1
            expected_invalidation_reason = str(
                expected.get("cache_invalidation_reason")
                or "before_swipe_dispatch"
            )
            if (
                int(cache_row.get("page_revision") or 0) != expected_consumed_revision
                or int(cache_row.get("entry_count") or 0) != 0
                or int(cache_row.get("inflight_count") or 0) != 0
                or str(cache_row.get("last_invalidation_reason") or "")
                != expected_invalidation_reason
            ):
                changed.append("page_revision")
        if (
            self.context.stop_event.is_set()
            or self.context.pause_event.is_set()
            or self.context.waiting_manual
            or self.context.lifecycle_state in {"paused", "waiting_manual", "stopped", "failed", "completed"}
            or self._action_phase not in {
                "swipe_queued", "swiping", "interaction_queued", "interacting",
            }
        ):
            changed.append("worker_lifecycle")
        changed = list(dict.fromkeys(changed))
        if changed:
            reason_by_field = {
                "worker_instance_id": "worker_instance_changed",
                "task_generation": "task_generation_changed",
                "connection_generation": "connection_generation_changed",
                "session_generation": "session_generation_changed",
                "observation_generation": "observation_generation_changed",
                "page_revision": "page_revision_changed",
                "page_family": "page_family_changed",
                "interaction_scope": "interaction_scope_changed",
                "video_identity": "video_identity_changed",
                "action_binding_method": "action_binding_changed",
                "action_binding_value": (
                    "video_identity_changed"
                    if expected.get("action_binding_method") == "video_identity"
                    else "content_structure_fingerprint_changed"
                ),
                "worker_lifecycle": "worker_lifecycle_changed",
            }
            reason = next((reason_by_field[name] for name in changed if name in reason_by_field), "page_binding_changed")
            self._invalidate_pending_plan_locked(reason, changed_fields=changed)
            record_prevented()
            raise _PlanExecutionPrevented(reason)

        age_ms = max(0, int(round((now - lease.created_monotonic) * 1000)))
        actual_wait_ms = max(
            0,
            int(round((now - self._action_timing.get("queue_submitted", now)) * 1000)),
        )
        diagnostics = self.context.safe_gesture_diagnostics
        diagnostics["actual_resource_wait_ms"] = actual_wait_ms
        remaining_budget_ms = lease.hard_max_age_ms - age_ms - lease.safety_margin_ms
        diagnostics["plan_current_age_ms"] = age_ms
        diagnostics["remaining_execution_budget_ms"] = remaining_budget_ms
        diagnostics["available_execution_budget_ms"] = remaining_budget_ms
        if age_ms >= lease.hard_max_age_ms:
            self._invalidate_pending_plan_locked("plan_hard_age_exceeded")
            record_prevented()
            raise _PlanExecutionPrevented("plan_hard_age_exceeded")
        if remaining_budget_ms <= 0:
            self._invalidate_pending_plan_locked("plan_execution_budget_exhausted")
            record_prevented()
            raise _PlanExecutionPrevented("plan_execution_budget_exhausted")
        if actual_wait_ms > lease.soft_queue_wait_ms:
            lease.reuse_count += 1
            diagnostics["plan_reuse_count"] = lease.reuse_count
        lease.consumed = True
        if plan.get("plan_mode") == "fallback":
            self._fallback_execution_item_index = self._feed_action_lifecycle_index
            diagnostics["fallback_used"] = True
        diagnostics["plan_invalidation_reason"] = ""
        diagnostics["page_binding_changed_fields"] = []
        diagnostics["consecutive_no_safe_path_count"] = 0
        diagnostics["consecutive_no_safe_path_binding"] = {}
        return dict(plan)

    def _queue_pending_plan_locked(self) -> bool:
        diagnostics = self.context.safe_gesture_diagnostics
        lease = self._pending_plan_lease
        callback = self._pending_scroll_callback
        interaction = bool(self._active_feed_interaction)
        if self.config.dynamic_safe_gesture_enabled and lease is None:
            diagnostics["adb_submission_prevented_count"] = int(
                diagnostics.get("adb_submission_prevented_count") or 0
            ) + 1
            self._invalidate_pending_plan_locked("plan_lease_missing")
            self._fail_action_locked(
                "safe_gesture_plan_invalidated",
                "plan_lease_missing: dynamic safe swipe has no trusted lease",
            )
            return False
        if callback is None or self._action_submission is None:
            self._invalidate_pending_plan_locked("plan_lease_missing")
            return False
        now = self._monotonic_clock()
        if lease is not None:
            age_ms = max(0, int(round((now - lease.created_monotonic) * 1000)))
            estimated_wait_ms = self._estimate_action_wait_locked()
            available_budget_ms = (
                lease.hard_max_age_ms
                - age_ms
                - estimated_wait_ms
                - lease.safety_margin_ms
            )
            diagnostics.update({
                "plan_age_ms_at_enqueue": age_ms,
                "estimated_queue_wait_ms": estimated_wait_ms,
                "available_execution_budget_ms": available_budget_ms,
                "plan_hard_expiry_ms": lease.hard_max_age_ms,
                "plan_reuse_count": lease.reuse_count,
            })
            if available_budget_ms <= 0:
                diagnostics["adb_submission_prevented_count"] = int(
                    diagnostics.get("adb_submission_prevented_count") or 0
                ) + 1
                self._invalidate_pending_plan_locked("queue_wait_budget_exceeded")
                self._defer_safe_action_locked(
                    "queue_wait_budget_exceeded",
                    "estimated ADB queue wait exceeds the remaining plan budget",
                )
                return False
        self._action_timing["queue_submitted"] = now
        self._set_action_phase_locked(
            "interaction_queued" if interaction else "swipe_queued",
            f"{self._active_feed_interaction}_queued" if interaction else "swipe_queued",
        )
        try:
            future = self._action_resource.submit(
                self.state.serial,
                AdbPriority.WORKER,
                callback,
                self._action_cancel_event,
            )
        except (ResourceQueueFull, RuntimeError) as exc:
            diagnostics["adb_submission_prevented_count"] = int(
                diagnostics.get("adb_submission_prevented_count") or 0
            ) + 1
            reason = "resource_queue_full" if isinstance(exc, ResourceQueueFull) else "resource_submit_failed"
            self._invalidate_pending_plan_locked(reason)
            if interaction:
                self._record_feed_action_result_locked(
                    False,
                    "deferred",
                    f"{type(exc).__name__}: {exc}",
                    error_code=reason,
                )
                self._active_feed_interaction = ""
                self._scheduled_feed_interaction = ""
                self._set_action_phase_locked("pre_swipe_observe", "interaction_reobserve")
                self._rate.force_full("BURST")
                self.context.next_observe_at = 0.0
            else:
                self._defer_safe_action_locked(reason, f"{type(exc).__name__}: {exc}")
            return False
        self._action_future = future
        submission = self._action_submission

        def wake_on_completion(completed_future: Future) -> None:
            self._enqueue_completion_notice(_ActionCompletionNotice(
                future=completed_future,
                operation_id=submission[0],
                worker_instance_id=submission[1],
                task_generation=submission[2],
                completed_monotonic=self._monotonic_clock(),
            ))

        future.add_done_callback(wake_on_completion)
        self._record_feed_action_result_locked(
            False,
            "interaction_queued" if interaction else "swipe_queued",
            f"{self._active_feed_interaction} queued for ADB resource"
            if interaction else "swipe queued for ADB resource",
        )
        return True

    def _skip_feed_interaction_locked(
        self,
        observation: PageObservationResult,
        error_code: str,
        message: str,
    ) -> None:
        self._active_feed_interaction = self._scheduled_feed_interaction
        action = self._active_feed_interaction
        if action in {"like_double_tap", "favorite_tap"} and error_code in {
            "safe_double_tap_unavailable", "favorite_target_unavailable",
        }:
            self._start_item_action_wait_locked(
                action,
                error_code=error_code,
                message=message,
                retry_allowed=True,
                observation=observation,
            )
            return
        self._finish_feed_interaction_locked(action)
        self._record_feed_action_result_locked(
            False,
            "deferred",
            message,
            error_code=error_code,
            runtime_operation_id=str(observation.observation_request_id or ""),
        )
        self._active_feed_interaction = ""
        self._scheduled_feed_interaction = ""
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._continue_feed_timeline_locked(
            observation,
            start_reason=f"{action}_deferred_resume_dwell",
        )

    def _start_item_action_wait_locked(
        self,
        action: str,
        *,
        error_code: str,
        message: str,
        retry_allowed: bool,
        observation: PageObservationResult | None = None,
    ) -> None:
        binding = self._current_action_binding_locked()
        continuity = (
            f"{self._feed_action_lifecycle_index}:{binding[0]}:{binding[1]}:{action}"
        )
        self._active_feed_interaction = action
        self._scheduled_feed_interaction = action
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._record_feed_action_result_locked(
            False,
            "deferred",
            message,
            error_code=error_code,
            runtime_operation_id=str(
                observation.observation_request_id if observation is not None else ""
            ),
        )
        self._start_recoverable_wait_locked(
            kind="item_action",
            stage="item_action_wait",
            continuity_key=continuity,
            message=f"当前操作暂不可用，等待8秒；恢复则执行，否则仅跳过该操作",
            metadata={
                "action": action,
                "retry_allowed": bool(retry_allowed),
                "error_code": error_code,
            },
        )
        self._set_action_phase_locked("item_action_wait", "item_action_wait")

    def _submit_feed_interaction_locked(
        self,
        observation: PageObservationResult,
    ) -> None:
        action = self._scheduled_feed_interaction
        self._active_feed_interaction = action
        if action not in {"like_double_tap", "open_comment", "favorite_tap"}:
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._continue_feed_timeline_locked(
                observation,
                start_reason="invalid_feed_interaction_resume_dwell",
            )
            return
        if not self._action_resource or not self._scroll_controller:
            self._skip_feed_interaction_locked(
                observation,
                "action_dependency_missing",
                "shared action resource or controller is unavailable",
            )
            return
        current_session_generation = int((
            self.context.observation_diagnostics.get("session_generation")
            if "session_generation" in self.context.observation_diagnostics
            else observation.session_generation
        ) or 0)
        if not is_action_safe_observation(
            observation,
            current_generation=self.context.observation_generation,
            page_change_pending=self.context.page_change_confirmation_pending,
            session_invalidated=bool(
                self.context.observation_diagnostics.get("session_invalidated")
            ),
            signature_confidence_threshold=self.config.action_signature_confidence_threshold,
            action_type=action,
            current_worker_instance_id=self.worker_instance_id,
            current_task_generation=self.context.task_generation,
            current_connection_generation=self.config.connection_generation,
            current_session_generation=current_session_generation,
        ):
            self._skip_feed_interaction_locked(
                observation,
                observation.interaction_block_reason
                or f"interaction_scope_{observation.interaction_scope or 'none'}",
                f"{action} was rejected by the current Full interaction contract",
            )
            return

        executor = getattr(
            self._scroll_controller,
            "experimental_tap_sequence"
            if action == "like_double_tap" else "tap_point",
            None,
        )
        unavailable = {
            "like_double_tap": "safe_double_tap_unavailable",
            "open_comment": "comment_target_unavailable",
            "favorite_tap": "favorite_target_unavailable",
        }[action]
        if not callable(executor):
            self._skip_feed_interaction_locked(
                observation,
                unavailable,
                f"{action} has no current trustworthy target",
            )
            return
        business = dict(observation.feed_business_summary or {})
        point = (
            build_safe_double_tap_point(business, self._action_rng)
            if action == "like_double_tap"
            else trusted_favorite_tap_point(business)
            if action == "favorite_tap"
            else trusted_comment_tap_point(business)
        )
        if point is None:
            self._skip_feed_interaction_locked(
                observation,
                unavailable,
                f"{action} has no current trustworthy target",
            )
            return
        operation_id = uuid4().hex
        binding_method, binding_value = _observation_action_binding(observation)
        plan_created = self._monotonic_clock()
        cache_reason = f"before_{action}_dispatch"
        interaction_plan: dict[str, Any] = {
            "start_x": point[0],
            "start_y": point[1],
            "end_x": point[0],
            "end_y": point[1],
            "duration_ms": 0,
            "gesture_style": action,
            "screen_width": int(business.get("screen_width") or 0),
            "screen_height": int(business.get("screen_height") or 0),
            "source": "dynamic",
            "validation_status": "valid",
            "serial": self.state.serial,
            "worker_instance_id": self.worker_instance_id,
            "operation_id": operation_id,
            "task_generation": self.context.task_generation,
            "connection_generation": self.config.connection_generation,
            "session_generation": int(observation.session_generation or 0),
            "observation_generation": int(observation.observation_generation or 0),
            "page_revision": int(observation.page_revision or 0),
            "page_family": str(observation.page_family or ""),
            "interaction_scope": str(observation.interaction_scope or "none"),
            "action_binding_method": binding_method,
            "action_binding_value": binding_value,
            "video_identity": str(observation.video_identity_signature or ""),
            "plan_created_monotonic": plan_created,
            "action_type": action,
            "cache_invalidation_reason": cache_reason,
        }
        if action == "like_double_tap":
            self._feed_interaction_plan.update({
                "like_actual_elapsed_seconds": float(
                    self.context.dwell_elapsed_seconds or 0.0
                ),
                "point": [int(point[0]), int(point[1])],
                "tap_count": None,
                "tap_gaps_planned_ms": None,
                "double_tap_interval_planned_ms": None,
                "double_tap_interval_actual_ms": None,
            })
        elif action == "open_comment":
            self._feed_interaction_plan["comment_actual_elapsed_seconds"] = float(
                self.context.dwell_elapsed_seconds or 0.0
            )
        elif action == "favorite_tap":
            self._feed_interaction_plan.update({
                "favorite_actual_elapsed_seconds": float(
                    self.context.dwell_elapsed_seconds or 0.0
                ),
                "point": [int(point[0]), int(point[1])],
            })
        binding = {
            name: interaction_plan[name] for name in (
                "serial", "worker_instance_id", "operation_id",
                "task_generation", "connection_generation", "session_generation",
                "observation_generation", "page_revision", "page_family",
                "interaction_scope", "screen_width", "screen_height",
                "action_binding_method", "action_binding_value", "video_identity",
                "action_type", "cache_invalidation_reason",
            )
        }
        self._action_cancel_event = threading.Event()
        self._action_submission = (
            operation_id,
            self.worker_instance_id,
            self.context.task_generation,
        )
        self._pending_completion_notice = None
        self.context.action_operation_id = operation_id
        self.context.action_generation += 1
        self.context.signature_before = observation.video_signature
        self.context.signature_before_full = observation.video_signature_full
        self.context.signature_before_confidence = observation.video_signature_confidence
        self.context.identity_before = observation.video_identity_signature
        self.context.current_video_identity_signature = observation.video_identity_signature
        self.context.current_action_binding_method = binding_method
        self.context.current_action_binding_value = binding_value
        self.context.interaction_scope = observation.interaction_scope
        self.context.interaction_block_reason = observation.interaction_block_reason
        self.context.command_was_sent = False
        self.context.confirmation_method = (
            "business_confirmation_unavailable"
            if action in {"like_double_tap", "favorite_tap"}
            else "comment_panel_classifier"
        )
        self._last_scroll_result = None
        self._action_started_monotonic = plan_created
        self._action_timing = {
            "submitted": plan_created,
            "pre_swipe_full_completed": plan_created,
            "session_generation_before": float(observation.session_generation or 0),
            "agent_pid_before": float(observation.agent_pid or 0),
        }
        self._latest_full_binding = self._full_binding_for_observation_locked(observation)
        self._pending_swipe_plan = interaction_plan
        self._pending_plan_lease = _ValidatedSwipeLease(
            issuer=self._plan_lease_issuer,
            fingerprint=_swipe_plan_fingerprint(interaction_plan),
            binding=binding,
            created_monotonic=plan_created,
            hard_max_age_ms=self._safe_gesture_config_int(
                "plan_hard_max_age_ms", 1200, 200, 5000
            ),
            soft_queue_wait_ms=self._safe_gesture_config_int(
                "plan_soft_queue_wait_ms", 350, 20, 3000
            ),
            safety_margin_ms=self._safe_gesture_config_int(
                "queue_safety_margin_ms", 120, 0, 1000
            ),
            max_reuse_count=0,
        )
        consume_cache = getattr(
            self._page_observer,
            "consume_page_cache_for_action",
            None,
        )
        if callable(consume_cache) and not consume_cache(
            self.state.serial,
            self.worker_instance_id,
            task_generation=self.context.task_generation,
            observation_generation=int(observation.observation_generation or 0),
            video_identity=str(observation.video_identity_signature or ""),
            page_family=str(observation.page_family or ""),
            screen_width=int(business.get("screen_width") or 0),
            screen_height=int(business.get("screen_height") or 0),
            action_binding_method=binding_method,
            action_binding_value=binding_value,
            reason=cache_reason,
            connection_generation=self.config.connection_generation,
            session_generation=int(observation.session_generation or 0),
            page_revision=int(observation.page_revision or 0),
        ):
            self._fail_action_locked(
                "interaction_cache_binding_stale",
                f"{action} page cache binding is stale; ADB submission rejected",
            )
            return

        def execute_interaction() -> Any:
            tap_sequence: tuple[int, tuple[int, ...]] | None = None
            with self._lock:
                started = self._monotonic_clock()
                self._action_timing["started"] = started
                if not feed_action_allowed(self.context.interaction_scope, action):
                    raise _PlanExecutionPrevented(
                        self.context.interaction_block_reason
                        or f"interaction_scope_{self.context.interaction_scope or 'none'}"
                    )
                authorized = self._authorize_pending_plan_at_resource_start_locked(
                    started
                )
                if action == "like_double_tap":
                    tap_sequence = _sample_like_tap_sequence(self._action_rng)
                    self._feed_interaction_plan["tap_count"] = tap_sequence[0]
                    self._feed_interaction_plan["tap_gaps_planned_ms"] = list(
                        tap_sequence[1]
                    )
                elif action == "favorite_tap":
                    # Fail closed after the first authorized ADB attempt on this binding.
                    self._feed_interaction_plan["favorite_executed"] = True
            try:
                call_kwargs: dict[str, Any] = {
                    "screen_size": (
                        int(authorized["screen_width"]),
                        int(authorized["screen_height"]),
                    ),
                }
                if tap_sequence is not None:
                    call_kwargs.update(
                        tap_count=tap_sequence[0],
                        gaps_ms=tap_sequence[1],
                    )
                return executor(
                    self.state.serial,
                    int(authorized["start_x"]),
                    int(authorized["start_y"]),
                    **call_kwargs,
                )
            finally:
                with self._lock:
                    self._action_timing["completed"] = self._monotonic_clock()

        self._pending_scroll_callback = execute_interaction
        if self._queue_pending_plan_locked():
            self._remember_feed_interaction_locked()

    def _submit_swipe_locked(self, observation: PageObservationResult) -> None:
        self._pending_gesture_token = None
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        if not self._action_resource or not self._scroll_controller:
            self._fail_action_locked("action_dependency_missing", "action resource or scroll controller is unavailable")
            return
        current_session_generation = int((
            self.context.observation_diagnostics.get("session_generation")
            if "session_generation" in self.context.observation_diagnostics
            else observation.session_generation
        ) or 0)
        if not is_action_safe_observation(
            observation,
            current_generation=self.context.observation_generation,
            page_change_pending=self.context.page_change_confirmation_pending,
            session_invalidated=bool(
                self.context.observation_diagnostics.get("session_invalidated")
            ),
            signature_confidence_threshold=self.config.action_signature_confidence_threshold,
            action_type="scroll",
            current_worker_instance_id=self.worker_instance_id,
            current_task_generation=self.context.task_generation,
            current_connection_generation=self.config.connection_generation,
            current_session_generation=current_session_generation,
        ):
            reason = str(
                observation.interaction_block_reason
                or f"interaction_scope_{observation.interaction_scope or 'none'}"
            )
            self._fail_action_locked(reason, "feed action scope rejected swipe before resource submission")
            return
        current_binding_method, current_binding_value = _observation_action_binding(observation)
        self.context.page_family = str(observation.page_family or self.context.page_family)
        self.context.current_action_binding_method = current_binding_method
        self.context.current_action_binding_value = current_binding_value
        self.context.current_video_identity_signature = observation.video_identity_signature
        self.context.interaction_scope = observation.interaction_scope
        self.context.interaction_block_reason = observation.interaction_block_reason
        swipe_plan: dict[str, Any] | None = None
        gesture_token: tuple[int, int, int, int, int] | None = None
        previous_diagnostics = dict(self.context.safe_gesture_diagnostics)
        if self.config.dynamic_safe_gesture_enabled:
            business_summary = dict(observation.feed_business_summary or {})
            safety = business_summary.get("gesture_safety")
            safety = dict(safety) if isinstance(safety, Mapping) else {}
            planner_diagnostics: dict[str, Any] = {}
            swipe_plan = build_safe_swipe_plan(
                business_summary,
                self._action_rng,
                self.config.safe_gesture_config,
                recent_plans=tuple(self._gesture_history),
                seed_summary=self._gesture_seed_summary,
                diagnostics=planner_diagnostics,
            )
            plan_valid, plan_reason = validate_safe_swipe_plan(
                swipe_plan or {},
                business_summary,
                self.config.safe_gesture_config,
            ) if swipe_plan else (False, "no_valid_safe_swipe_plan")
            if not plan_valid:
                swipe_plan = None
                plan_reason = str(planner_diagnostics.get("plan_reason") or plan_reason)
            safety.update(
                swipe_plan_available=bool(swipe_plan),
                validation_result=bool(plan_valid),
                plan_reason="" if plan_valid else plan_reason,
                current_plan_reusable=bool(swipe_plan),
                sampling_strategy=str(planner_diagnostics.get("sampling_strategy") or ""),
                safe_region_count=int(planner_diagnostics.get("safe_region_count") or 0),
                safe_region_truncated_count=int(planner_diagnostics.get("safe_region_truncated_count") or 0),
                weighted_region_count=int(planner_diagnostics.get("weighted_region_count") or 0),
                selected_region_id=str(planner_diagnostics.get("selected_region_id") or ""),
                selected_region_weight=float(planner_diagnostics.get("selected_region_weight") or 0.0),
                candidate_channel_count=int(planner_diagnostics.get("candidate_channel_count") or 0),
                evaluated_path_count=int(planner_diagnostics.get("evaluated_path_count") or 0),
                blocked_channel_count=int(planner_diagnostics.get("blocked_channel_count") or 0),
                blocking_roles=list(planner_diagnostics.get("blocking_roles") or []),
            )
            business_summary["gesture_safety"] = safety
            self.context.feed_business_summary = business_summary
            self.context.safe_gesture_diagnostics = {
                "source": str(safety.get("source") or "dynamic"),
                "supported": bool(safety.get("supported")),
                "evidence_supported": bool(safety.get("evidence_supported", safety.get("supported"))),
                "avoidance_bounds_supported": bool(safety.get("avoidance_bounds_supported", safety.get("supported"))),
                "swipe_plan_available": bool(swipe_plan),
                "validation_result": bool(plan_valid),
                "plan_reason": "" if plan_valid else plan_reason,
                "current_plan_reusable": bool(swipe_plan),
                "double_tap_region_available": bool(safety.get("double_tap_region_available")),
                "interaction_target_reliable": bool(safety.get("interaction_target_reliable")),
                "unsupported_reason": str(
                    safety.get("unsupported_reason")
                    or safety.get("plan_reason")
                    or ("" if swipe_plan else plan_reason or "no_valid_safe_swipe_plan")
                )[:200],
                "forbidden_zone_count": int(safety.get("forbidden_zone_count") or 0),
                "merged_zone_count": int(safety.get("merged_zone_count") or 0),
                "safe_area_ratio": float(safety.get("safe_area_ratio") or 0.0),
                "lowest_confidence_role": str(safety.get("lowest_confidence_role") or ""),
                "recent_plan_count": len(self._gesture_history),
                "last_plan": dict(swipe_plan or {}),
                "sampling_strategy": str(planner_diagnostics.get("sampling_strategy") or ""),
                "safe_region_count": int(planner_diagnostics.get("safe_region_count") or 0),
                "safe_region_truncated_count": int(planner_diagnostics.get("safe_region_truncated_count") or 0),
                "weighted_region_count": int(planner_diagnostics.get("weighted_region_count") or 0),
                "selected_region_id": str(planner_diagnostics.get("selected_region_id") or ""),
                "selected_region_weight": float(planner_diagnostics.get("selected_region_weight") or 0.0),
                "plan_generation_attempt_count": int(planner_diagnostics.get("plan_generation_attempt_count") or 0),
                "plan_generation_rejected_count": int(planner_diagnostics.get("plan_generation_rejected_count") or 0),
                "plan_reject_reason_counts": dict(planner_diagnostics.get("plan_reject_reason_counts") or {}),
                "forbidden_role_block_counts": dict(planner_diagnostics.get("forbidden_role_block_counts") or {}),
                "edge_zone_reject_count": int(planner_diagnostics.get("edge_zone_reject_count") or 0),
                "recent_similar_plan_reject_count": int(planner_diagnostics.get("recent_similar_plan_reject_count") or 0),
                "candidate_channel_count": int(safety.get("candidate_channel_count") or 0),
                "evaluated_path_count": int(safety.get("evaluated_path_count") or 0),
                "blocked_channel_count": int(safety.get("blocked_channel_count") or 0),
                "blocking_roles": list(safety.get("blocking_roles") or []),
                "plan_created_monotonic": 0.0,
                "plan_age_ms_at_enqueue": 0,
                "estimated_queue_wait_ms": 0,
                "available_execution_budget_ms": 0,
                "actual_resource_wait_ms": 0,
                "plan_current_age_ms": 0,
                "remaining_execution_budget_ms": 0,
                "plan_hard_expiry_ms": self._safe_gesture_config_int("plan_hard_max_age_ms", 1200, 200, 5000),
                "queue_safety_margin_ms": self._safe_gesture_config_int("queue_safety_margin_ms", 120, 0, 1000),
                "plan_reuse_count": 0,
                "plan_invalidation_reason": "",
                "page_binding_changed_fields": [],
                "soft_no_safe_path_count": int(previous_diagnostics.get("soft_no_safe_path_count") or 0),
                "consecutive_no_safe_path_count": int(previous_diagnostics.get("consecutive_no_safe_path_count") or 0),
                "consecutive_no_safe_path_binding": dict(
                    previous_diagnostics.get("consecutive_no_safe_path_binding") or {}
                ),
                "adb_submission_prevented_count": int(previous_diagnostics.get("adb_submission_prevented_count") or 0),
                "caption_evidence_state": str(
                    (business_summary.get("caption_evidence") or {}).get("state") or ""
                ) if isinstance(business_summary.get("caption_evidence"), Mapping) else "",
                "caption_recheck_count": int(previous_diagnostics.get("caption_recheck_count") or 0),
                "caption_recheck_pending": False,
                "safe_retry_count": int(previous_diagnostics.get("safe_retry_count") or 0),
                "failure_class": str(previous_diagnostics.get("failure_class") or "none"),
                "fallback_enabled": bool(self.config.safe_gesture_config.get("fallback_enabled", False)),
                "fallback_triggered": False,
                "fallback_used": False,
                "fallback_reason": "",
                "plan_mode": "strict",
            }
            for key in (
                "dwell_binding_decision",
                "dwell_binding_reason",
                "dwell_binding_initial",
                "dwell_binding_latest",
                "dwell_binding_at_pre_swipe",
                "fingerprint_changed_during_dwell",
                "dwell_start_reason",
                "dwell_start_count",
                "dwell_binding_churn_preserve_count",
                "dwell_binding_stable_reset_count",
                "dwell_binding_stable_preserve_count",
                "caption_recheck_rebound_fields",
                "caption_recheck_rebind_count",
            ):
                if key in previous_diagnostics:
                    self.context.safe_gesture_diagnostics[key] = previous_diagnostics[key]
            if swipe_plan is None:
                reason = str(plan_reason or self.context.safe_gesture_diagnostics["unsupported_reason"])
                self.context.safe_gesture_diagnostics["adb_submission_prevented_count"] += 1
                if bool(safety.get("supported")) and reason in {
                    "all_candidates_blocked", "no_valid_safe_swipe_plan", "no_safe_region",
                }:
                    self.context.safe_gesture_diagnostics["plan_invalidation_reason"] = reason
                    fallback_requested = self._defer_safe_action_locked(
                        reason,
                        "dynamic safe swipe found no valid path in this observation",
                        video_identity=str(observation.video_identity_signature or ""),
                        page_revision=int(observation.page_revision or 0),
                        runtime_operation_id=str(observation.observation_request_id or ""),
                        observation=observation,
                        no_safe_path=True,
                    )
                    if fallback_requested:
                        fallback_diagnostics: dict[str, Any] = {}
                        swipe_plan = build_safe_swipe_plan(
                            business_summary,
                            self._action_rng,
                            self.config.safe_gesture_config,
                            recent_plans=tuple(self._gesture_history),
                            seed_summary=self._gesture_seed_summary,
                            diagnostics=fallback_diagnostics,
                            plan_mode="fallback",
                        )
                        fallback_valid, fallback_reason = validate_safe_swipe_plan(
                            swipe_plan or {},
                            business_summary,
                            self.config.safe_gesture_config,
                        ) if swipe_plan else (False, "no_valid_safe_swipe_plan")
                        if not fallback_valid:
                            fallback_reason = str(
                                fallback_diagnostics.get("plan_reason")
                                or fallback_reason
                            )
                            self.context.safe_gesture_diagnostics.update({
                                "fallback_reason": fallback_reason,
                            })
                            self._enter_action_reobserve_locked(
                                "fallback_no_safe_path",
                                f"{fallback_reason}: fallback safe swipe found no path through hard safety zones",
                                adb_sent=False,
                            )
                            return
                        self.context.safe_gesture_diagnostics.update({
                            "swipe_plan_available": True,
                            "validation_result": True,
                            "plan_reason": "",
                            "current_plan_reusable": True,
                            "last_plan": dict(swipe_plan),
                            "sampling_strategy": str(fallback_diagnostics.get("sampling_strategy") or ""),
                            "safe_region_count": int(fallback_diagnostics.get("safe_region_count") or 0),
                            "weighted_region_count": int(fallback_diagnostics.get("weighted_region_count") or 0),
                            "selected_region_id": str(fallback_diagnostics.get("selected_region_id") or ""),
                            "selected_region_weight": float(fallback_diagnostics.get("selected_region_weight") or 0.0),
                            "plan_generation_attempt_count": int(fallback_diagnostics.get("plan_generation_attempt_count") or 0),
                            "plan_generation_rejected_count": int(fallback_diagnostics.get("plan_generation_rejected_count") or 0),
                            "plan_reject_reason_counts": dict(fallback_diagnostics.get("plan_reject_reason_counts") or {}),
                            "forbidden_role_block_counts": dict(fallback_diagnostics.get("forbidden_role_block_counts") or {}),
                            "edge_zone_reject_count": int(fallback_diagnostics.get("edge_zone_reject_count") or 0),
                            "recent_similar_plan_reject_count": int(fallback_diagnostics.get("recent_similar_plan_reject_count") or 0),
                            "plan_mode": "fallback",
                        })
                        safety.update(
                            swipe_plan_available=True,
                            validation_result=True,
                            plan_reason="",
                            current_plan_reusable=True,
                        )
                        business_summary["gesture_safety"] = safety
                        self.context.feed_business_summary = business_summary
                    else:
                        return
                else:
                    self._fail_action_locked(
                        "safe_gesture_unavailable",
                        f"dynamic safe swipe rejected before ADB submission: {reason}",
                    )
                    return
            gesture_token = (
                int(swipe_plan["start_x"]),
                int(swipe_plan["start_y"]),
                int(swipe_plan["end_x"]),
                int(swipe_plan["end_y"]),
                int(swipe_plan["duration_ms"]),
            )
        operation_id = uuid4().hex
        self._action_cancel_event = threading.Event()
        self._action_submission = (operation_id, self.worker_instance_id, self.context.task_generation)
        self._pending_completion_notice = None
        self.context.action_operation_id = operation_id
        self.context.action_generation += 1
        self.context.signature_before = observation.video_signature
        self.context.signature_before_full = observation.video_signature_full
        self.context.signature_before_confidence = observation.video_signature_confidence
        self.context.identity_before = observation.video_identity_signature
        self.context.current_video_identity_signature = observation.video_identity_signature
        self.context.signature_after = ""
        self.context.signature_after_full = ""
        self.context.signature_after_confidence = 0.0
        self.context.identity_after = ""
        self.context.swipe_attempt_count += 1
        self._last_scroll_result = None
        self._action_started_monotonic = self._monotonic_clock()
        self._action_timing = {
            "submitted": self._action_started_monotonic,
            "pre_swipe_full_completed": self._action_started_monotonic,
            "session_generation_before": float(observation.session_generation or self.context.observation_diagnostics.get("session_generation") or 0),
            "agent_pid_before": float(observation.agent_pid or self.context.observation_diagnostics.get("baseline_agent_pid") or 0),
        }
        self.context.post_swipe_full_count = 0
        self.context.first_post_swipe_full_ms = 0
        self.context.stable_recheck_delay_ms = 0
        self.context.stable_recheck_full_ms = 0
        self.context.interstitial_confirmation_total_ms = 0
        self.context.hierarchy_rpc_ms_each = []
        self.context.fingerprint_local_compute_ms_each = []
        self._latest_full_binding = self._full_binding_for_observation_locked(observation)
        if swipe_plan is not None:
            plan_created = self._monotonic_clock()
            binding_method, binding_value = _observation_action_binding(observation)
            business = observation.feed_business_summary or {}
            swipe_plan.update(
                serial=self.state.serial,
                worker_instance_id=self.worker_instance_id,
                operation_id=operation_id,
                task_generation=self.context.task_generation,
                connection_generation=self.config.connection_generation,
                session_generation=int(observation.session_generation or 0),
                page_revision=int(observation.page_revision or 0),
                observation_generation=int(observation.observation_generation or 0),
                page_family=str(observation.page_family or ""),
                interaction_scope=str(observation.interaction_scope or "none"),
                screen_width=int(business.get("screen_width") or 0),
                screen_height=int(business.get("screen_height") or 0),
                action_binding_method=binding_method,
                action_binding_value=binding_value,
                video_identity=str(observation.video_identity_signature or ""),
                plan_created_monotonic=plan_created,
            )
            binding = {
                name: swipe_plan[name] for name in (
                    "serial", "worker_instance_id", "operation_id",
                    "task_generation", "connection_generation", "session_generation",
                    "observation_generation", "page_revision", "page_family",
                    "interaction_scope",
                    "screen_width", "screen_height", "action_binding_method",
                    "action_binding_value", "video_identity",
                )
            }
            self._pending_swipe_plan = swipe_plan
            self._pending_plan_lease = _ValidatedSwipeLease(
                issuer=self._plan_lease_issuer,
                fingerprint=_swipe_plan_fingerprint(swipe_plan),
                binding=binding,
                created_monotonic=plan_created,
                hard_max_age_ms=self._safe_gesture_config_int("plan_hard_max_age_ms", 1200, 200, 5000),
                soft_queue_wait_ms=self._safe_gesture_config_int("plan_soft_queue_wait_ms", 350, 20, 3000),
                safety_margin_ms=self._safe_gesture_config_int("queue_safety_margin_ms", 120, 0, 1000),
                max_reuse_count=self._safe_gesture_config_int("max_plan_reuse_count", 1, 0, 1),
            )
            self.context.safe_gesture_diagnostics["plan_created_monotonic"] = plan_created
            self.context.safe_gesture_diagnostics["last_plan"] = dict(swipe_plan)
        if self._pending_plan_lease is not None:
            now = self._monotonic_clock()
            age_ms = max(0, int(round((now - self._pending_plan_lease.created_monotonic) * 1000)))
            estimate_ms = self._estimate_action_wait_locked()
            budget_ms = (
                self._pending_plan_lease.hard_max_age_ms
                - age_ms
                - estimate_ms
                - self._pending_plan_lease.safety_margin_ms
            )
            self.context.safe_gesture_diagnostics.update({
                "plan_age_ms_at_enqueue": age_ms,
                "estimated_queue_wait_ms": estimate_ms,
                "available_execution_budget_ms": budget_ms,
            })
            if budget_ms <= 0:
                self.context.safe_gesture_diagnostics["adb_submission_prevented_count"] += 1
                self._invalidate_pending_plan_locked("queue_wait_budget_exceeded")
                self._defer_safe_action_locked(
                    "queue_wait_budget_exceeded",
                    "estimated ADB queue wait exceeds the remaining plan budget",
                )
                return
        consume_cache = getattr(self._page_observer, "consume_page_cache_for_action", None)
        if callable(consume_cache) and not consume_cache(
            self.state.serial, self.worker_instance_id,
            task_generation=self.context.task_generation,
            observation_generation=int(observation.observation_generation or 0),
            video_identity=str(observation.video_identity_signature or ""),
            page_family=str(observation.page_family or ""),
            screen_width=int((observation.feed_business_summary or {}).get("screen_width") or 0),
            screen_height=int((observation.feed_business_summary or {}).get("screen_height") or 0),
            action_binding_method=_observation_action_binding(observation)[0],
            action_binding_value=_observation_action_binding(observation)[1],
            reason="before_swipe_dispatch",
            connection_generation=self.config.connection_generation,
            session_generation=int(observation.session_generation or 0),
            page_revision=int(observation.page_revision or 0),
        ):
            self.context.safe_gesture_diagnostics["adb_submission_prevented_count"] += 1
            self._invalidate_pending_plan_locked("page_revision_changed", changed_fields=["page_revision"])
            self._fail_action_locked("safe_gesture_cache_binding_stale", "pre-swipe page cache binding is stale; ADB submission rejected")
            return
        if swipe_plan is not None:
            safety = dict(self.context.feed_business_summary.get("gesture_safety") or {})
            safety["current_plan_reusable"] = False
            self.context.feed_business_summary["gesture_safety"] = safety
            self.context.safe_gesture_diagnostics["current_plan_reusable"] = False
        self._pending_gesture_token = gesture_token

        def execute_scroll() -> Any:
            with self._lock:
                started = self._monotonic_clock()
                self._action_timing["started"] = started
                if not feed_action_allowed(self.context.interaction_scope, "scroll"):
                    raise _PlanExecutionPrevented(
                        self.context.interaction_block_reason
                        or f"interaction_scope_{self.context.interaction_scope or 'none'}"
                    )
                authorized_plan = (
                    self._authorize_pending_plan_at_resource_start_locked(started)
                    if swipe_plan is not None
                    else None
                )
            try:
                if authorized_plan is not None:
                    return self._scroll_controller.scroll_next(
                        self.state.serial,
                        plan=authorized_plan,
                    )
                return self._scroll_controller.scroll_next(self.state.serial)
            finally:
                with self._lock:
                    self._action_timing["completed"] = self._monotonic_clock()

        self._pending_scroll_callback = execute_scroll
        self._queue_pending_plan_locked()

    def _poll_action_future_locked(self) -> None:
        future = self._action_future
        if not future:
            return
        interaction = bool(self._active_feed_interaction)
        if self._action_phase in {"swipe_queued", "interaction_queued"} and (
            future.running() or (future.done() and not future.cancelled())
        ):
            self._record_feed_action_result_locked(
                False,
                "interacting" if interaction else "swiping",
                f"{self._active_feed_interaction} command is executing"
                if interaction else "swipe command is executing",
            )
            self._set_action_phase_locked(
                "interacting" if interaction else "swiping",
                self._active_feed_interaction if interaction else "swiping",
            )
        if not future.done():
            return
        notice = self._pending_completion_notice
        if notice is None:
            return
        submission = self._action_submission
        self._action_future = None
        self._action_submission = None
        self._pending_completion_notice = None
        stale = bool(
            not submission
            or notice.future is not future
            or (notice.operation_id, notice.worker_instance_id, notice.task_generation) != submission
            or submission != (self.context.action_operation_id, self.worker_instance_id, self.context.task_generation)
            or self.context.stop_event.is_set()
            or (self._instance_validator is not None and not self._instance_validator(self.state.serial, self.worker_instance_id))
        )
        if stale:
            if not future.cancelled():
                try:
                    future.result()
                except _PlanExecutionPrevented as exc:
                    if exc.reason in {
                        "worker_instance_changed",
                        "task_generation_changed",
                        "connection_generation_changed",
                        "session_generation_changed",
                        "worker_lifecycle_changed",
                        "plan_lease_untrusted",
                        "plan_payload_changed",
                    }:
                        self._pending_gesture_token = None
                        self._fail_action_locked(
                            "safe_gesture_plan_invalidated",
                            f"{exc.reason}: validated swipe plan was rejected before ADB execution",
                        )
                        return
                except Exception:
                    pass
            self._pending_gesture_token = None
            self.context.stale_action_result_count += 1
            self.context.last_historical_error = "swipe_result_stale: stale action result rejected"
            return
        if future.cancelled():
            self._pending_gesture_token = None
            self._invalidate_pending_plan_locked("worker_lifecycle_changed")
            self._pending_plan_lease = None
            self._pending_swipe_plan = None
            self._pending_scroll_callback = None
            self._record_feed_action_result_locked(
                False,
                "cancelled",
                "interaction was cancelled before dispatch"
                if interaction else "swipe was cancelled before dispatch",
                error_code="interaction_cancelled_before_dispatch"
                if interaction else "swipe_cancelled_before_dispatch",
                cancelled=True,
            )
            self._active_feed_interaction = ""
            self._scheduled_feed_interaction = ""
            self._set_action_phase_locked("pre_swipe_observe", "swipe_cancelled_reobserve")
            self._rate.force_full("BURST")
            self.context.next_observe_at = 0.0
            return
        try:
            result = future.result()
        except _PlanExecutionPrevented as exc:
            self._pending_gesture_token = None
            if exc.soft or exc.reason in {
                "page_revision_changed",
                "observation_generation_changed",
                "video_identity_changed",
                "content_structure_fingerprint_changed",
                "action_binding_changed",
                "page_family_changed",
                "plan_hard_age_exceeded",
                "plan_execution_budget_exhausted",
                "queue_wait_budget_exceeded",
            }:
                self._defer_safe_action_locked(
                    exc.reason,
                    "validated swipe plan became stale before ADB execution",
                )
            else:
                self._fail_action_locked(
                    "safe_gesture_plan_invalidated",
                    f"{exc.reason}: validated swipe plan was rejected before ADB execution",
                )
            return
        except Exception as exc:
            if interaction and self._active_feed_interaction in {
                "like_double_tap", "favorite_tap",
            }:
                self._start_item_action_wait_locked(
                    self._active_feed_interaction,
                    error_code="interaction_command_failed",
                    message=f"{type(exc).__name__}: {exc}",
                    retry_allowed=False,
                )
            elif not interaction:
                self._start_swipe_command_wait_locked(
                    "swipe_command_failed",
                    f"{type(exc).__name__}: {exc}",
                )
            else:
                self._fail_action_locked(
                    "interaction_command_failed",
                    f"{type(exc).__name__}: {exc}",
                )
            return
        applied = self._monotonic_clock()
        self._action_timing["result_applied"] = applied
        future_completed = notice.completed_monotonic
        self._action_timing["future_completed"] = future_completed
        self._action_timing["completion_dispatch_delay_ms"] = float(max(0, int((applied - future_completed) * 1000)))
        self._action_timing["future_callback_to_worker_apply_ms"] = self._action_timing["completion_dispatch_delay_ms"]
        self.context.future_callback_to_worker_apply_ms = int(self._action_timing["completion_dispatch_delay_ms"])
        self.context.command_completion_dispatch_latency_stats = self._append_latency_sample(
            self.context.command_completion_dispatch_latency_stats,
            int(self._action_timing["completion_dispatch_delay_ms"]),
        )
        guard = self._action_guard.evaluate_scroll_result(result, consecutive_failed=1) if self._action_guard else None
        self._last_scroll_result = result
        command_success = bool(getattr(result, "ok", False)) and not bool(getattr(guard, "action_failed", False))
        if not command_success:
            detail = str(
                getattr(guard, "action_failure_type", "")
                or (
                    (
                        "action_timeout" if getattr(result, "timed_out", False) else "action_failed"
                    )
                    if interaction
                    else (
                        "scroll_timeout" if getattr(result, "timed_out", False) else "scroll_failed"
                    )
                )
            )
            failure_message = (
                f"{detail}: {getattr(result, 'message', 'action failed' if interaction else 'scroll failed')}"
            )
            if interaction and self._active_feed_interaction in {
                "like_double_tap", "favorite_tap",
            }:
                self._start_item_action_wait_locked(
                    self._active_feed_interaction,
                    error_code="interaction_command_failed",
                    message=failure_message,
                    retry_allowed=False,
                )
            elif not interaction:
                self._start_swipe_command_wait_locked(
                    "swipe_command_failed", failure_message
                )
            else:
                self._fail_action_locked(
                    "interaction_command_failed",
                    failure_message,
                )
            return
        if interaction:
            self._action_timing["command_success_completed"] = (
                self._action_timing.get("completed", 0.0)
                or self._monotonic_clock()
            )
            self.context.command_was_sent = True
            self.context.command_success_count += 1
            self._record_feed_action_result_locked(
                False,
                "interaction_confirming",
                f"{self._active_feed_interaction} command succeeded; awaiting Fresh Full",
                command_success=True,
            )
            self._invalidate_observation_locked("page_change_pending")
            self._rate.force_full("BURST")
            self._confirmation_deadline = self._monotonic_clock() + max(
                .05,
                float(self.config.post_swipe_confirmation_timeout_sec),
            )
            self.context.next_observe_at = 0.0
            self._set_action_phase_locked(
                "interaction_confirming",
                f"{self._active_feed_interaction}_full_observe",
            )
            return
        if self._pending_gesture_token is not None:
            self._gesture_history.append(self._pending_gesture_token)
            self._pending_gesture_token = None
            self.context.safe_gesture_diagnostics["recent_plan_count"] = len(self._gesture_history)
        self._action_timing["command_success_completed"] = self._action_timing.get("completed", 0.0) or self._monotonic_clock()
        self.context.command_was_sent = True
        self.context.command_success_count += 1
        self._record_feed_action_result_locked(False, "confirming", "swipe command succeeded; awaiting Full confirmation", command_success=True)
        completion_count = int(self._action_timing.get("feed_completion_swipe") or 0)
        if completion_count:
            self._invalidate_observation_locked("feed_completion_swipe_completed")
            self._rate.reset()
            self._start_recoverable_wait_locked(
                kind="feed_transition",
                stage=f"feed_completion_wait_{completion_count}",
                continuity_key=str(
                    self.context.feed_anomaly_incident.get("episode_id")
                    or self._feed_anomaly_episode_id
                ),
                message=(
                    f"推荐页仍未恢复，已补滑{completion_count}/"
                    f"{max(0, int(self.config.feed_anomaly_max_completion_swipes))}，等待8秒确认"
                ),
            )
            self._set_action_phase_locked(
                "confirming", f"feed_completion_wait_{completion_count}"
            )
            return
        self._invalidate_observation_locked("page_change_pending")
        self._rate.force_full("BURST")
        self._confirmation_deadline = self._monotonic_clock() + max(.05, float(self.config.post_swipe_confirmation_timeout_sec))
        self.context.next_observe_at = 0.0
        self._set_action_phase_locked("confirming", "post_swipe_full_observe")

    def _record_post_swipe_full_observation_locked(
        self,
        observation: PageObservationResult,
        applied_monotonic: float,
    ) -> None:
        count = int(self._action_timing.get("post_swipe_full_count", 0.0)) + 1
        self._action_timing["post_swipe_full_count"] = float(count)
        full_ms = max(0, int(observation.full_end_to_end_ms or observation.elapsed_ms or 0))
        hierarchy_each = list(self.context.hierarchy_rpc_ms_each)
        hierarchy_each.append(max(0, int(observation.hierarchy_rpc_ms or 0)))
        fingerprint_each = list(self.context.fingerprint_local_compute_ms_each)
        fingerprint_each.append(
            max(0.0, float(observation.content_structure_fingerprint_compute_ms or 0.0))
        )
        self.context.post_swipe_full_count = count
        self.context.hierarchy_rpc_ms_each = hierarchy_each[:2]
        self.context.fingerprint_local_compute_ms_each = fingerprint_each[:2]
        if count == 1:
            self._action_timing["first_post_swipe_full_ms"] = float(full_ms)
            self._action_timing["first_post_swipe_full_applied"] = applied_monotonic
            self.context.first_post_swipe_full_ms = full_ms
        elif count == 2:
            self._action_timing["stable_recheck_full_ms"] = float(full_ms)
            self.context.stable_recheck_full_ms = full_ms

    def _record_feed_action_result_locked(
        self,
        success: bool,
        state: str,
        message: str,
        *,
        error_code: str = "",
        command_success: bool = False,
        confirmation_success: bool = False,
        signature_after: str = "",
        observation: PageObservationResult | None = None,
        cancelled: bool = False,
        stale_result_rejected: bool = False,
        runtime_operation_id: str = "",
    ) -> DeviceActionResult:
        terminal = state in {"confirmed", "command_success", "failed", "cancelled"}
        if terminal and self.context.action_operation_id in self._terminal_action_results:
            return self._terminal_action_results[self.context.action_operation_id]
        completed = self._wall_clock()
        submitted = self._action_timing.get("submitted", 0.0)
        started = self._action_timing.get("started", 0.0)
        finished = self._action_timing.get("completed", 0.0)
        resource_wait_ms = max(0, int((started - submitted) * 1000)) if submitted and started else 0
        resource_execution_ms = max(0, int((finished - started) * 1000)) if started and finished else max(0, int(float(getattr(self._last_scroll_result, "elapsed_seconds", 0.0) or 0.0) * 1000))
        terminal_classification = (
            "success" if success and state == "confirmed"
            else "unconfirmed" if state == "command_success"
            else "cancelled" if cancelled or state == "cancelled"
            else "failure"
        ) if terminal else ""
        terminal_latency_ms = self._record_post_swipe_terminal_latency_locked(terminal_classification, command_success) if terminal else 0
        binding_method, binding_value = (
            _observation_action_binding(self._transition_before_observation)
            if self._transition_before_observation is not None
            else (
                self.context.current_action_binding_method,
                self.context.current_action_binding_value,
            )
        )
        result = DeviceActionResult(
            serial=self.state.serial,
            worker_instance_id=self.worker_instance_id,
            action=self._active_feed_interaction or "feed_swipe_next",
            success=success,
            state=state,
            message=message,
            started_at=self.context.dwell_started_at or completed,
            completed_at=completed,
            elapsed_ms=max(0, int((self._monotonic_clock() - self._action_started_monotonic) * 1000)) if self._action_started_monotonic else 0,
            before_page=self._action_page_before,
            after_page=self.context.current_page,
            page_family=(
                observation.page_family
                if observation is not None
                else self.context.page_family
            ),
            safe_swipe_supported=bool(
                observation.safe_swipe_supported
                if observation is not None
                else self.context.safe_swipe_supported
            ),
            confirmation_method=self.context.confirmation_method,
            error_code=error_code,
            should_stop=False,
            requires_manual=bool(
                error_code
                and error_code != "business_confirmation_unavailable"
                and not cancelled
                and not stale_result_rejected
            ),
            operation_id=self.context.action_operation_id,
            task_generation=self.context.task_generation,
            command_success=command_success,
            confirmation_success=confirmation_success,
            signature_before=self.context.signature_before,
            signature_after=signature_after or self.context.signature_after,
            signature_before_full=self.context.signature_before_full,
            signature_after_full=(observation.video_signature_full if observation else self.context.signature_after_full),
            identity_before=self.context.identity_before,
            identity_after=(observation.video_identity_signature if observation else self.context.identity_after),
            signature_before_confidence=self.context.signature_before_confidence,
            signature_after_confidence=(observation.video_signature_confidence if observation else self.context.signature_after_confidence),
            page_ready=bool(observation.ready if observation else self.context.page_ready),
            page_fresh=bool(observation.fresh if observation else self.context.page_fresh),
            observation_generation=int(observation.observation_generation if observation else self.context.observation_generation),
            post_swipe_confirmation_latency_ms=(
                terminal_latency_ms
                if terminal_classification == "success"
                else 0
            ),
            post_swipe_terminal_latency_ms=terminal_latency_ms,
            terminal_state=state if terminal else "",
            terminal_error_code=error_code if terminal else "",
            terminal_classification=terminal_classification,
            latency_ms=terminal_latency_ms,
            scheduler_queue_wait_ms=int(observation.scheduler_queue_wait_ms if observation else 0),
            agent_queue_wait_ms=int(observation.agent_queue_wait_ms if observation else 0),
            full_observe_resource_wait_ms=int(observation.full_observe_resource_wait_ms if observation else 0),
            classify_resource_wait_ms=int(observation.classify_resource_wait_ms if observation else 0),
            foreground_execution_ms=int(observation.foreground_execution_ms if observation else 0),
            hierarchy_dump_execution_ms=int(observation.hierarchy_dump_execution_ms if observation else 0),
            page_parse_execution_ms=int(observation.page_parse_execution_ms if observation else 0),
            page_classify_execution_ms=int(observation.page_classify_execution_ms if observation else 0),
            full_end_to_end_ms=int(observation.full_end_to_end_ms if observation else 0),
            command_used=str(getattr(self._last_scroll_result, "command_used", "") or ""),
            command_elapsed_ms=max(0, int(float(getattr(self._last_scroll_result, "elapsed_seconds", 0.0) or 0.0) * 1000)),
            command_return_code=getattr(self._last_scroll_result, "return_code", None),
            raw_page_before=self._action_raw_page_before,
            raw_page_after=self.context.raw_page_type,
            cancelled=cancelled,
            stale_result_rejected=stale_result_rejected,
            error_message=message if error_code else "",
            retry_count=int(self.context.safe_gesture_diagnostics.get("safe_retry_count") or 0),
            resource_wait_ms=resource_wait_ms,
            resource_execution_ms=resource_execution_ms,
            command_future_completed_monotonic=float(self._action_timing.get("future_completed", 0.0)),
            command_result_applied_monotonic=float(self._action_timing.get("result_applied", 0.0)),
            command_completion_dispatch_delay_ms=int(self._action_timing.get("completion_dispatch_delay_ms", 0.0)),
            future_callback_to_worker_apply_ms=int(self._action_timing.get("future_callback_to_worker_apply_ms", 0.0)),
            worker_apply_to_post_swipe_submit_ms=int(self._action_timing.get("worker_apply_to_post_swipe_submit_ms", 0.0)),
            future_callback_to_post_swipe_submit_ms=int(self._action_timing.get("future_callback_to_post_swipe_submit_ms", 0.0)),
            pending_action_observation_suppressed_count=self.context.pending_action_observation_suppressed_count,
            completion_notice_stale_count=self.context.completion_notice_stale_count,
            completion_notice_duplicate_count=self.context.completion_notice_duplicate_count,
            wakeup_sequence=self.context.wakeup_sequence,
            wakeup_lost_count=self.context.wakeup_lost_count,
            post_swipe_request_submitted_monotonic=float(self._action_timing.get("post_swipe_request_submitted", 0.0)),
            post_swipe_agent_acquired_monotonic=float(observation.agent_acquired_monotonic if observation else 0.0),
            post_swipe_full_started_monotonic=float(observation.full_started_monotonic if observation else 0.0),
            observation_complete_to_worker_apply_ms=max(0, int((self._action_timing.get("observation_worker_applied", 0.0) - self._action_timing.get("observation_completed", 0.0)) * 1000)) if self._action_timing.get("observation_worker_applied") and self._action_timing.get("observation_completed") else 0,
            worker_apply_to_terminal_ms=max(0, int((self._monotonic_clock() - self._action_timing.get("observation_worker_applied", 0.0)) * 1000)) if self._action_timing.get("observation_worker_applied") else 0,
            agent_pid=int(observation.agent_pid if observation else 0),
            session_generation_before=int(self._action_timing.get("session_generation_before", 0.0)),
            session_generation_after=int(observation.session_generation if observation else 0),
            agent_reused=bool(observation.agent_reused if observation else False),
            session_reused=bool(observation.session_reused if observation else False),
            post_swipe_fast_path_used=bool(observation.post_swipe_fast_path_used if observation else False),
            post_swipe_fast_path_fallback_reason=str(observation.post_swipe_fast_path_fallback_reason if observation else ""),
            hierarchy_rpc_ms=int(observation.hierarchy_rpc_ms if observation else 0),
            hierarchy_xml_receive_ms=int(observation.hierarchy_xml_receive_ms if observation else 0),
            hierarchy_local_parse_ms=int(observation.hierarchy_local_parse_ms if observation else 0),
            hierarchy_summary_ms=int(observation.hierarchy_summary_ms if observation else 0),
            hierarchy_total_ms=int(observation.hierarchy_total_ms if observation else 0),
            hierarchy_strategy=str(observation.hierarchy_strategy if observation else "uncompressed"),
            hierarchy_compressed=bool(observation.hierarchy_compressed if observation else False),
            hierarchy_max_depth=observation.hierarchy_max_depth if observation else None,
            idle_timeout_applied_ms=int(observation.idle_timeout_applied_ms if observation else 0),
            strategy_calibration_ms=int(observation.strategy_calibration_ms if observation else 0),
            strategy_baseline_ms=int(observation.strategy_baseline_ms if observation else 0),
            strategy_candidate_ms=int(observation.strategy_candidate_ms if observation else 0),
            strategy_selected=str(observation.strategy_selected if observation else "uncompressed"),
            strategy_fallback_reason=str(observation.strategy_fallback_reason if observation else ""),
            hierarchy_strategy_diagnostics=dict(observation.hierarchy_strategy_diagnostics or {}) if observation else {},
            xml_character_count=int(observation.xml_character_count if observation else 0),
            xml_node_count=int(observation.xml_node_count if observation else 0),
            full_trigger_reason=str(observation.full_trigger_reason if observation else ""),
            is_post_swipe_full=bool(observation.is_post_swipe_full if observation else False),
            is_periodic_full=bool(observation.is_periodic_full if observation else False),
            is_page_change_full=bool(observation.is_page_change_full if observation else False),
            serial_inflight_count=int(observation.serial_inflight_count if observation else 0),
            agent_pool_active=int(observation.agent_pool_active if observation else 0),
            agent_pool_waiting=int(observation.agent_pool_waiting if observation else 0),
            observation_overlap=bool(observation.observation_overlap if observation else False),
            strategy_calibration_executed=bool(observation.strategy_calibration_executed if observation else False),
            milliseconds_since_swipe_command=int(observation.milliseconds_since_swipe_command if observation else 0),
            page_transition_window=bool(observation.page_transition_window if observation else False),
            action_binding_method=binding_method,
            action_binding_value=binding_value,
            before_fingerprint=str(self._action_timing.get("before_fingerprint") or ""),
            first_after_fingerprint=str(self._action_timing.get("first_after_fingerprint") or ""),
            stable_after_fingerprint=str(self._action_timing.get("stable_after_fingerprint") or ""),
            page_revision_freshness_only=bool(self._action_timing.get("page_revision_freshness_only")),
            post_swipe_full_count=int(self._action_timing.get("post_swipe_full_count", 0.0)),
            first_post_swipe_full_ms=int(self._action_timing.get("first_post_swipe_full_ms", 0.0)),
            stable_recheck_delay_ms=int(self._action_timing.get("stable_recheck_delay_ms", 0.0)),
            stable_recheck_full_ms=int(self._action_timing.get("stable_recheck_full_ms", 0.0)),
            interstitial_confirmation_total_ms=int(self._action_timing.get("interstitial_confirmation_total_ms", 0.0)),
            hierarchy_rpc_ms_each=tuple(self.context.hierarchy_rpc_ms_each),
            fingerprint_local_compute_ms_each=tuple(self.context.fingerprint_local_compute_ms_each),
        )
        runtime_log_summary = (
            self._build_runtime_log_summary_locked(
                result,
                operation_id=runtime_operation_id,
            )
            if result.action == "feed_swipe_next"
            else self._build_feed_interaction_runtime_log_summary_locked(
                result,
                operation_id=runtime_operation_id,
            )
        )
        if runtime_log_summary is not None:
            result = replace(result, runtime_log_summary=runtime_log_summary)
        self.context.last_action_result = result.to_dict()
        if result.action in {"like_double_tap", "favorite_tap", "like", "favorite"}:
            self._last_item_feedback_lifecycle_index = self._feed_action_lifecycle_index
        self.context.action_result_history = (self.context.action_result_history + [result.to_dict()])[-50:]
        if terminal and result.operation_id:
            self._terminal_action_results[result.operation_id] = result
            while len(self._terminal_action_results) > 256:
                self._terminal_action_results.pop(next(iter(self._terminal_action_results)))
        return result

    def _build_feed_interaction_runtime_log_summary_locked(
        self,
        result: DeviceActionResult,
        *,
        operation_id: str = "",
    ) -> dict[str, Any] | None:
        if (
            result.action not in {"like_double_tap", "open_comment", "favorite_tap"}
            or result.state
            not in {"confirmed", "command_success", "failed", "cancelled", "deferred"}
        ):
            return None
        plan = self._feed_interaction_plan
        comment_due = plan.get("comment_due_elapsed_seconds")
        comment_actual = plan.get("comment_actual_elapsed_seconds")
        due = plan.get("like_due_elapsed_seconds")
        actual = plan.get("like_actual_elapsed_seconds")
        favorite_due = plan.get("favorite_due_elapsed_seconds")
        favorite_actual = plan.get("favorite_actual_elapsed_seconds")
        point = plan.get("point")
        if result.action == "open_comment":
            dispatched = self._pending_swipe_plan or {}
            point = ([dispatched.get("start_x"), dispatched.get("start_y")]
                     if dispatched.get("action_type") == "open_comment"
                     and dispatched.get("operation_id") == (operation_id or result.operation_id)
                     else None)
        if not isinstance(point, list) or len(point) != 2:
            point = None
        return {
            "kind": "feed_interaction",
            "serial": result.serial,
            "operation_id": str(operation_id or result.operation_id or ""),
            "completed_at": result.completed_at,
            "terminal_status": result.state,
            "action": result.action,
            "state": result.state,
            "message": result.message,
            "error_code": result.error_code,
            "video_binding": str(plan.get("binding_value") or ""),
            "dwell_planned_ms": max(0, int(self.context.dwell_planned_ms or 0)),
            "comment_due_ms": (
                max(0, int(round(float(comment_due) * 1000)))
                if comment_due is not None else None
            ),
            "comment_actual_elapsed_ms": (
                max(0, int(round(float(comment_actual) * 1000)))
                if comment_actual is not None else None
            ),
            "like_due_ms": (
                max(0, int(round(float(due) * 1000))) if due is not None else None
            ),
            "like_actual_elapsed_ms": (
                max(0, int(round(float(actual) * 1000)))
                if actual is not None else None
            ),
            "favorite_due_ms": (
                max(0, int(round(float(favorite_due) * 1000)))
                if favorite_due is not None else None
            ),
            "favorite_actual_elapsed_ms": (
                max(0, int(round(float(favorite_actual) * 1000)))
                if favorite_actual is not None else None
            ),
            "point": point,
            "tap_count": plan.get("tap_count"),
            "tap_gaps_planned_ms": plan.get("tap_gaps_planned_ms"),
            "double_tap_interval_planned_ms": plan.get(
                "double_tap_interval_planned_ms"
            ),
            "double_tap_interval_actual_ms": plan.get(
                "double_tap_interval_actual_ms"
            ),
            "adb_rc": getattr(self._last_scroll_result, "return_code", None),
            "adb_elapsed_ms": max(
                0,
                int(
                    float(
                        getattr(self._last_scroll_result, "elapsed_seconds", 0.0)
                        or 0.0
                    )
                    * 1000
                ),
            ),
        }

    def _build_runtime_log_summary_locked(
        self,
        result: DeviceActionResult,
        *,
        operation_id: str = "",
    ) -> dict[str, Any] | None:
        if result.state not in {"confirmed", "failed", "cancelled", "deferred"}:
            return None
        diagnostics = self.context.safe_gesture_diagnostics
        plan = diagnostics.get("last_plan")
        plan = plan if isinstance(plan, Mapping) else {}
        plan_mode = str(plan.get("plan_mode") or diagnostics.get("plan_mode") or "strict")
        binding = diagnostics.get("consecutive_no_safe_path_binding")
        binding = binding if isinstance(binding, Mapping) else {}
        invalidation_reason = str(diagnostics.get("plan_invalidation_reason") or "")
        if result.state == "confirmed":
            status = "executed_confirmed"
            reason = (
                "interstitial_transition_confirmed"
                if result.confirmation_method == "interstitial_transition"
                else "content_structure_transition_confirmed"
                if result.confirmation_method == "content_structure_transition"
                else "video_change_confirmed"
            )
        else:
            reason = str(result.error_code or "")
            if (
                result.state == "deferred"
                and reason not in {
                    "fallback_no_safe_path",
                    "swipe_no_change",
                    "post_swipe_observe_timeout",
                }
            ) or reason == "safe_gesture_plan_invalidated":
                reason = invalidation_reason or reason
            if reason in {
                "page_revision_changed",
                "observation_generation_changed",
                "video_identity_changed",
                "content_structure_fingerprint_changed",
                "action_binding_changed",
                "page_family_changed",
                "plan_hard_age_exceeded",
                "plan_execution_budget_exhausted",
            }:
                status = "invalidated_before_adb"
            elif reason == "queue_wait_budget_exceeded":
                status = "blocked_budget_exhausted"
            elif result.state == "deferred" and reason in {
                "fallback_no_safe_path",
                "swipe_no_change",
                "post_swipe_observe_timeout",
            }:
                status = (
                    "post_swipe_reobserving"
                    if reason == "post_swipe_observe_timeout" and plan_mode != "fallback"
                    else "post_swipe_same_page_recovered"
                    if reason == "swipe_no_change"
                    and plan_mode != "fallback"
                    and self._action_timing.get("confirmation_reobserve_count")
                    else "fallback_reobserving"
                )
            elif reason in {
                "all_candidates_blocked",
                "no_valid_safe_swipe_plan",
                "no_safe_region",
            }:
                status = "blocked_no_safe_path"
            elif reason in {
                "worker_instance_changed",
                "task_generation_changed",
                "connection_generation_changed",
                "session_generation_changed",
                "worker_lifecycle_changed",
                "plan_lease_untrusted",
                "plan_payload_changed",
            }:
                status = "blocked_binding_changed"
            elif result.cancelled or result.state == "cancelled":
                status = "cancelled"
            else:
                status = "failed"
        if reason == "plan_execution_budget_exhausted":
            reason = "remaining_execution_budget_exhausted"
        pre_adb = status in {
            "invalidated_before_adb",
            "blocked_no_safe_path",
            "blocked_budget_exhausted",
            "blocked_binding_changed",
        }
        adb_calls = 0 if pre_adb else int(bool(
            result.command_success
            or result.command_used
            or result.command_return_code is not None
        ))
        identity_confirmation = (
            "skipped" if pre_adb
            else "pass" if result.confirmation_success
            else "fail" if result.command_success
            else "skipped"
        )
        identity_changed: bool | None = (
            True if result.confirmation_success
            else False if result.error_code == "swipe_no_change"
            else None
        )
        no_safe_count = int(diagnostics.get("consecutive_no_safe_path_count") or 0)
        failure_class = str(binding.get("failure_class") or "") if no_safe_count else "none"
        return {
            "serial": result.serial,
            "operation_id": str(operation_id or result.operation_id or ""),
            "terminal_status": status,
            "completed_at": result.completed_at,
            "dwell": {
                "planned_ms": int(self.context.dwell_planned_ms or 0),
                "elapsed_ms": int(self.context.dwell_elapsed_ms or 0),
                "remaining_ms": int(self.context.dwell_remaining_ms or 0),
                "source": str(self.context.dwell_source or ""),
            },
            "swipe": {
                "executed": bool(adb_calls),
                "start": [plan.get("start_x"), plan.get("start_y")] if plan else [],
                "end": [plan.get("end_x"), plan.get("end_y")] if plan else [],
                "duration_ms": int(plan.get("duration_ms") or 0),
                "style": str(plan.get("gesture_style") or ""),
            },
            "plan": {
                "plan_current_age_ms": int(diagnostics.get("plan_current_age_ms") or 0),
                "plan_hard_max_age_ms": int(diagnostics.get("plan_hard_expiry_ms") or 0),
                "queue_safety_margin_ms": int(diagnostics.get("queue_safety_margin_ms") or 0),
                "remaining_execution_budget_ms": int(diagnostics.get("remaining_execution_budget_ms") or 0),
            },
            "performance": {
                "hierarchy_rpc_ms": int(result.hierarchy_rpc_ms or 0),
                "adb_swipe_elapsed_ms": int(result.command_elapsed_ms or 0),
                "post_swipe_confirmation_latency_ms": int(result.post_swipe_confirmation_latency_ms or 0),
                "resource_wait_ms": int(result.resource_wait_ms or 0),
                "post_swipe_full_count": int(result.post_swipe_full_count or 0),
                "first_post_swipe_full_ms": int(result.first_post_swipe_full_ms or 0),
                "stable_recheck_delay_ms": int(result.stable_recheck_delay_ms or 0),
                "stable_recheck_full_ms": int(result.stable_recheck_full_ms or 0),
                "interstitial_confirmation_total_ms": int(result.interstitial_confirmation_total_ms or 0),
                "hierarchy_rpc_ms_each": list(result.hierarchy_rpc_ms_each),
                "fingerprint_local_compute_ms_each": list(result.fingerprint_local_compute_ms_each),
                "confirmation_reobserve_count": int(
                    self._action_timing.get("confirmation_reobserve_count", 0.0)
                ),
            },
            "identity": {
                "before": str(result.identity_before or "")[:8],
                "after": str(result.identity_after or "")[:8],
                "changed": identity_changed,
                "confirmation": identity_confirmation,
                "terminal_classification": str(result.terminal_classification or ""),
            },
            "execution": {
                "status": status,
                "reason": reason or status,
                "adb_calls": adb_calls,
                "page_family": result.page_family,
                "safe_swipe_supported": result.safe_swipe_supported,
                "confirmation_method": result.confirmation_method,
            },
            "transition": {
                "before_fingerprint": result.before_fingerprint,
                "first_after_fingerprint": result.first_after_fingerprint,
                "stable_after_fingerprint": result.stable_after_fingerprint,
                "page_revision_freshness_only": result.page_revision_freshness_only,
            },
            "safe": {
                "consecutive_no_safe_path_count": no_safe_count,
                "failure_class": failure_class or "none",
                "video_identity": str(binding.get("video_identity") or "")[:8],
                "page_revision": int(binding.get("page_revision") or 0),
                "retry_count": int(diagnostics.get("safe_retry_count") or 0),
                "safe_retry_count": int(diagnostics.get("safe_retry_count") or 0),
                "fallback_enabled": bool(diagnostics.get("fallback_enabled")),
                "fallback_triggered": bool(diagnostics.get("fallback_triggered")),
                "fallback_used": bool(diagnostics.get("fallback_used")),
                "fallback_reason": str(diagnostics.get("fallback_reason") or ""),
                "plan_mode": plan_mode,
            },
        }

    @staticmethod
    def _append_latency_sample(current: dict[str, Any], value: int) -> dict[str, Any]:
        samples = list(current.get("samples", []))[-255:] + [value]
        return {**latency_stats(samples), "samples": samples}

    def _record_post_swipe_terminal_latency_locked(self, classification: str, command_success: bool) -> int:
        operation_id = self.context.action_operation_id
        started = self._action_timing.get("command_success_completed", 0.0)
        if not operation_id or not command_success or not started:
            return 0
        latency = max(1, int(round((self._monotonic_clock() - started) * 1000)))
        self.context.post_swipe_terminal_latency_ms = latency
        self.context.post_swipe_all_terminal_latency_stats = self._append_latency_sample(self.context.post_swipe_all_terminal_latency_stats, latency)
        if classification == "success":
            self.context.post_swipe_confirmation_latency_ms = latency
            self.context.post_swipe_success_latency_stats = self._append_latency_sample(self.context.post_swipe_success_latency_stats, latency)
            self.context.post_swipe_confirmation_latency_stats = dict(self.context.post_swipe_success_latency_stats)
            if self.context.confirmation_method in {
                "interstitial_transition",
                "content_structure_transition",
            }:
                self.context.interstitial_confirmation_total_ms = latency
                self._action_timing["interstitial_confirmation_total_ms"] = float(latency)
        else:
            self.context.post_swipe_failure_latency_stats = self._append_latency_sample(self.context.post_swipe_failure_latency_stats, latency)
        return latency

    def _signature_error_code(self, observation: PageObservationResult) -> str:
        if not is_feed_only_scrollable_page(observation.page_type):
            return ""
        if _observation_action_binding(observation)[0] == "content_structure_fingerprint":
            return "" if observation.safe_swipe_supported else "transition_unconfirmed"
        if not observation.video_signature or not observation.video_signature_full or not observation.video_identity_signature:
            return "signature_unavailable"
        if observation.video_signature_confidence < self.config.action_signature_confidence_threshold:
            return "signature_low_confidence"
        return ""

    def _fail_action_locked(self, error_code: str, message: str, *, command_success: bool = False, stale_result_rejected: bool = False) -> None:
        if self.context.action_operation_id in self._terminal_action_results:
            return
        self._pending_gesture_token = None
        if self._pending_plan_lease is not None and not self._pending_plan_lease.consumed:
            self._pending_plan_lease.invalidated = True
            self._pending_plan_lease.invalidation_reason = (
                self._pending_plan_lease.invalidation_reason or error_code
            )
        self._pending_plan_lease = None
        self._pending_swipe_plan = None
        self._pending_scroll_callback = None
        self._clear_caption_recheck_locked()
        self._clear_destination_handoff_locked()
        post_swipe = bool(
            command_success
            or (
                self._action_phase in {"confirming", "interaction_confirming"}
                and self._action_timing.get("command_success_completed")
            )
        )
        self._begin_suspension_locked(error_code)
        self._record_feed_action_result_locked(False, "failed", message, error_code=error_code, command_success=post_swipe, stale_result_rejected=stale_result_rejected)
        self._active_feed_interaction = ""
        self._scheduled_feed_interaction = ""
        self.context.last_error = f"{error_code}: {message}"[:400]
        self.context.last_historical_error = self.context.last_error
        self.state.last_error = self.context.last_error
        self.context.waiting_manual = True
        self.context.pause_event.set()
        self._set_action_phase_locked("waiting_manual", "waiting_manual")
        self._set_interaction_scope_none_locked(
            "page_change_pending" if post_swipe else error_code
        )
        self._set_lifecycle("waiting_manual", "paused", "waiting_manual")

    def _complete_action_session_locked(self, reason: str) -> None:
        self.context.action_completed_reason = reason
        self.context.session_remaining_seconds = 0.0
        self._set_action_phase_locked("completed", "completed")
        self._set_lifecycle("completed", "completed", "completed")

    def _update_action_resource_diagnostics_locked(self) -> None:
        diagnostics = getattr(self._action_resource, "diagnostics", None)
        if callable(diagnostics):
            self.context.action_resource_diagnostics = dict(diagnostics() or {})

    def _observation_thresholds(self) -> dict[str, int]:
        return {"unknown": max(1, int(self.config.unknown_debounce_count)), "ambiguous": max(1, int(self.config.ambiguous_debounce_count)), "error": max(1, int(self.config.error_debounce_count))}

    def _next_observation_counters(self, observation: PageObservationResult) -> dict[str, int]:
        unknown, ambiguous, error = self.context.consecutive_unknown_count, self.context.consecutive_ambiguous_count, self.context.consecutive_observe_error_count
        if observation.transient or observation.cancelled:
            return {"unknown": unknown, "ambiguous": ambiguous, "error": error}
        if observation.timed_out or observation.error_code:
            return {"unknown": 0, "ambiguous": 0, "error": error + 1}
        if observation.page_type == "unknown":
            return {"unknown": unknown + 1, "ambiguous": 0, "error": 0}
        if observation.page_type == "ambiguous":
            return {"unknown": 0, "ambiguous": ambiguous + 1, "error": 0}
        return {"unknown": 0, "ambiguous": 0, "error": 0}

    def _invalidate_observation_locked(self, reason: str) -> None:
        self._clear_destination_handoff_locked()
        self._pending_quick_stable_feed_context = False
        self.context.observation_generation += 1
        self.context.active_observation_request_id = ""
        self._set_interaction_scope_none_locked(reason or "observation_invalidated")
        invalidate_cache = getattr(self._page_observer, "invalidate_cache", None)
        if callable(invalidate_cache):
            invalidate_cache(self.state.serial, reason)
        self._cancel_observation_deferred(reason)

    def _cancel_observation_deferred(self, reason: str = "observation_cancelled") -> None:
        cancel = getattr(self._page_observer, "cancel", None)
        if callable(cancel):
            try: cancel(self.state.serial, self.worker_instance_id, reason)
            except TypeError: cancel(self.state.serial, self.worker_instance_id)

    def _wait_observation_idle(self, timeout: float = 1.0) -> bool:
        wait = getattr(self._page_observer, "wait_for_idle", None)
        return bool(wait(self.state.serial, self.worker_instance_id, timeout)) if callable(wait) else True

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            snapshot = self.context.snapshot()
            session = self._comment_browse_session
            snapshot.update({
                "comment_browse_active": bool(session.get("active")),
                "comment_total_count": session.get("comment_total_count"),
                "comment_dwell_planned_seconds": float(
                    session.get("comment_dwell_planned_seconds") or 0.0
                ),
                "comment_dwell_elapsed_seconds": float(
                    session.get("comment_dwell_elapsed_seconds") or 0.0
                ),
                "comment_dwell_remaining_seconds": float(
                    session.get("comment_dwell_remaining_seconds") or 0.0
                ),
                "comment_scroll_target": int(session.get("comment_scroll_target") or 0),
                "comment_scroll_executed": int(session.get("comment_scroll_executed") or 0),
                "comment_next_scroll_due_seconds": session.get(
                    "comment_next_scroll_due_seconds"
                ),
                "comment_parent_binding_method": str(
                    session.get("parent_binding_method") or ""
                ),
                "comment_parent_binding_value": str(
                    session.get("parent_binding_value") or ""
                ),
                "comment_business_busy": bool(session.get("comment_business_busy")),
                "comment_like_assigned": bool(session.get("comment_like_assigned")),
                "comment_like_attempted": bool(session.get("comment_like_attempted")),
                "comment_like_succeeded": bool(session.get("comment_like_succeeded")),
                "comment_like_result": str(session.get("comment_like_result") or ""),
                "comment_post_assigned": bool(session.get("comment_post_assigned")),
                "comment_post_attempted": bool(session.get("comment_post_attempted")),
                "comment_post_succeeded": bool(session.get("comment_post_succeeded")),
                "comment_post_result": str(session.get("comment_post_result") or ""),
                "comment_send_trace": [
                    dict(item) for item in session.get("comment_send_trace", [])
                    if isinstance(item, Mapping)
                ],
            })
            return snapshot

    def release_feed_anomaly_diagnostic_payload(self, episode_id: str) -> bool:
        """Release exported raw XML without changing the incident identity."""
        with self._lock:
            incident = self.context.feed_anomaly_incident
            if (
                not isinstance(incident, Mapping)
                or str(incident.get("episode_id") or "") != str(episode_id or "")
            ):
                return False
            if "raw_xml" not in incident:
                return True
            released = deepcopy(incident)
            released.pop("raw_xml", None)
            released["raw_xml_released"] = True
            self.context.feed_anomaly_incident = released
            return True

    def heartbeat(self) -> WorkerHeartbeat:
        return self.build_heartbeat()

    def _publish_heartbeat(self) -> bool:
        heartbeat = self.build_heartbeat()
        self.context.last_heartbeat_at = heartbeat.timestamp
        if not self._heartbeat_sink:
            return True
        try:
            accepted = self._heartbeat_sink(heartbeat)
        except Exception as exc:
            self.context.last_error = f"heartbeat_sink_failed: {type(exc).__name__}: {exc}"
            return False
        return accepted is not False

    def step_mock(self, *, complete: bool = True) -> DeviceWorkerState:
        if self.state.stopped: return self.state
        self.state.device_status = "running"; self.state.worker_phase = "mock_busy"; self.state.round_index += 1
        if complete: self.complete_mock_step()
        return self.state

    def complete_mock_step(self) -> DeviceWorkerState:
        self.state.worker_phase = "idle"; self.state.device_status = "idle"; self.state.last_success_time = self._wall_clock(); return self.state

    def update_heartbeat_state(self, **changes: object) -> DeviceWorkerState:
        for field_name, value in changes.items():
            if not hasattr(self.state, field_name): raise AttributeError(f"unknown worker state field: {field_name}")
            setattr(self.state, field_name, value)
        return self.state

    def heartbeat_tick(self) -> WorkerHeartbeat: return self.build_heartbeat()

    def build_heartbeat(self) -> WorkerHeartbeat:
        self.state.heartbeat_sequence += 1
        comment = self._comment_browse_session
        feed_anomaly_incident = deepcopy(self.context.feed_anomaly_incident)
        feed_anomaly_incident.pop("raw_xml", None)
        feed_business_summary = dict(self.context.feed_business_summary)
        feed_business_summary["comment_send_trace"] = [
            dict(item) for item in comment.get("comment_send_trace", [])
            if isinstance(item, Mapping)
        ]
        return WorkerHeartbeat(
            sequence=self.state.heartbeat_sequence, timestamp=self._wall_clock(), monotonic_time=self._monotonic_clock(),
            serial=self.state.serial, worker_pid=self._pid_provider(), device_status=self.state.device_status,
            worker_phase=self.state.worker_phase, current_page_type=self.state.current_page_type,
            current_task_intent=self.state.current_task_intent, page_guard_action=self.state.page_guard_action,
            round_index=self.state.round_index, worker_instance_id=self.worker_instance_id,
            last_success_time=self.state.last_success_time, last_error=self.context.last_error,
            last_historical_error=self.context.last_historical_error, cooldown_until=self.state.cooldown_until,
            quarantine_reason=self.state.quarantine_reason, stopped=self.state.stopped, stop_reason=self.state.stop_reason,
            stop_stage=self.state.stop_stage, trigger_source=self.state.trigger_source,
            lifecycle_state=self.context.lifecycle_state, desired_state=self.context.desired_state,
            current_task=self.context.current_task, current_page=self.context.current_page,
            current_action=self.context.current_action, waiting_manual=self.context.waiting_manual,
            updated_at=self.context.updated_at,
            sampled_parameter_summary={key: self.context.sampled_parameters[key] for key in ("runtime.duration_minutes", "feed.stay_seconds", "feed.interstitial_stay_ms", "feed.like_probability", "seed") if key in self.context.sampled_parameters},
            raw_page_type=self.context.raw_page_type,
            live_room_subtype=self.context.live_room_subtype,
            page_family=self.context.page_family,
            page_confidence=self.context.page_confidence,
            vertical_feed_container_present=self.context.vertical_feed_container_present,
            bottom_feed_navigation_present=self.context.bottom_feed_navigation_present,
            blocking_overlay_present=self.context.blocking_overlay_present,
            editable_field_present=self.context.editable_field_present,
            risk_control_present=self.context.risk_control_present,
            safe_swipe_supported=self.context.safe_swipe_supported,
            interaction_scope=self.context.interaction_scope,
            interaction_block_reason=self.context.interaction_block_reason,
            safe_back_supported=self.context.safe_back_supported,
            transition_identity_supported=self.context.transition_identity_supported,
            transition_fingerprint_supported=self.context.transition_fingerprint_supported,
            recovery_action=self.context.recovery_action,
            page_capability_reason=self.context.page_capability_reason,
            content_structure_fingerprint=self.context.content_structure_fingerprint,
            classification_confidence=self.context.classification_confidence, confidence_source=self.context.confidence_source,
            stable_confirmation_count=self.context.stable_confirmation_count, page_ready=self.context.page_ready,
            last_policy_decision=self.context.last_policy_decision, last_policy_reason=self.context.last_policy_reason,
            foreground_ok=self.context.foreground_ok, current_observation_mode=self.context.current_observation_mode,
            last_observe_elapsed_ms=self.context.last_observe_elapsed_ms,
            observation_diagnostics=dict(self.context.observation_diagnostics), last_confirmed_page=self.context.last_confirmed_page,
            feed_business_summary=feed_business_summary,
            safe_gesture_diagnostics=dict(self.context.safe_gesture_diagnostics),
            feed_anomaly_incident=feed_anomaly_incident,
            recoverable_task_context=deepcopy(self.context.recoverable_task_context),
            recovery_event_sequence=self.context.recovery_event_sequence,
            recovery_event_stage=self.context.recovery_event_stage,
            recovery_event_message=self.context.recovery_event_message,
            app_recovery_attempt_count=self.context.app_recovery_attempt_count,
            app_recovery_budget_remaining=self.context.app_recovery_budget_remaining,
            app_recovery_cooldown_until=self.context.app_recovery_cooldown_until,
            app_recovery_isolated=self.context.app_recovery_isolated,
            page_fresh=self.context.page_fresh, page_change_confirmation_pending=self.context.page_change_confirmation_pending,
            page_change_detected_at=self.context.page_change_detected_at,
            page_change_confirmation_deadline_at=self.context.page_change_confirmation_deadline_at,
            page_change_confirmation_latency_ms=self.context.page_change_confirmation_latency_ms,
            page_change_confirmation_completed_at=self.context.page_change_confirmation_completed_at,
            page_change_confirmation_deadline_missed=self.context.page_change_confirmation_deadline_missed,
            page_change_capacity_insufficient=self.context.page_change_capacity_insufficient,
            last_full_trigger_reason=self.context.last_full_trigger_reason,
            task_generation=self.context.task_generation, action_enabled=self.context.action_enabled,
            action_phase=self.context.action_phase, action_operation_id=self.context.action_operation_id,
            startup_delay_planned_seconds=self.context.startup_delay_planned_seconds,
            startup_delay_elapsed_seconds=self.context.startup_delay_elapsed_seconds,
            startup_delay_remaining_seconds=self.context.startup_delay_remaining_seconds,
            dwell_planned_seconds=self.context.dwell_planned_seconds,
            dwell_elapsed_seconds=self.context.dwell_elapsed_seconds,
            dwell_remaining_seconds=self.context.dwell_remaining_seconds,
            dwell_planned_ms=self.context.dwell_planned_ms,
            dwell_elapsed_ms=self.context.dwell_elapsed_ms,
            dwell_remaining_ms=self.context.dwell_remaining_ms,
            dwell_source=self.context.dwell_source,
            comment_browse_active=bool(comment.get("active")),
            comment_total_count=comment.get("comment_total_count"),
            comment_dwell_planned_seconds=float(
                comment.get("comment_dwell_planned_seconds") or 0.0
            ),
            comment_dwell_elapsed_seconds=float(
                comment.get("comment_dwell_elapsed_seconds") or 0.0
            ),
            comment_dwell_remaining_seconds=float(
                comment.get("comment_dwell_remaining_seconds") or 0.0
            ),
            comment_scroll_target=int(comment.get("comment_scroll_target") or 0),
            comment_scroll_executed=int(comment.get("comment_scroll_executed") or 0),
            comment_next_scroll_due_seconds=comment.get(
                "comment_next_scroll_due_seconds"
            ),
            comment_parent_binding_method=str(
                comment.get("parent_binding_method") or ""
            ),
            comment_parent_binding_value=str(
                comment.get("parent_binding_value") or ""
            ),
            current_video_signature=self.context.current_video_signature[:24],
            current_video_identity_signature=self.context.current_video_identity_signature[:24],
            current_video_signature_confidence=self.context.current_video_signature_confidence,
            signature_before=self.context.signature_before[:24], signature_after=self.context.signature_after[:24],
            identity_before=self.context.identity_before[:24], identity_after=self.context.identity_after[:24],
            post_swipe_confirmation_latency_ms=self.context.post_swipe_confirmation_latency_ms,
            post_swipe_confirmation_latency_stats={key: value for key, value in self.context.post_swipe_confirmation_latency_stats.items() if key != "samples"},
            post_swipe_terminal_latency_ms=self.context.post_swipe_terminal_latency_ms,
            post_swipe_all_terminal_latency_stats={key: value for key, value in self.context.post_swipe_all_terminal_latency_stats.items() if key != "samples"},
            post_swipe_success_latency_stats={key: value for key, value in self.context.post_swipe_success_latency_stats.items() if key != "samples"},
            post_swipe_failure_latency_stats={key: value for key, value in self.context.post_swipe_failure_latency_stats.items() if key != "samples"},
            swipe_attempt_count=self.context.swipe_attempt_count,
            successful_swipe_count=self.context.successful_swipe_count,
            command_success_count=self.context.command_success_count,
            command_completion_dispatch_latency_stats={key: value for key, value in self.context.command_completion_dispatch_latency_stats.items() if key != "samples"},
            future_callback_to_worker_apply_ms=self.context.future_callback_to_worker_apply_ms,
            worker_apply_to_post_swipe_submit_ms=self.context.worker_apply_to_post_swipe_submit_ms,
            future_callback_to_post_swipe_submit_ms=self.context.future_callback_to_post_swipe_submit_ms,
            pending_action_observation_suppressed_count=self.context.pending_action_observation_suppressed_count,
            completion_notice_stale_count=self.context.completion_notice_stale_count,
            completion_notice_duplicate_count=self.context.completion_notice_duplicate_count,
            wakeup_sequence=self.context.wakeup_sequence,
            wakeup_lost_count=self.context.wakeup_lost_count,
            confirmation_success_count=self.context.confirmation_success_count,
            stale_action_result_count=self.context.stale_action_result_count,
            action_on_unsafe_page_count=self.context.action_on_unsafe_page_count,
            action_resource_diagnostics=dict(self.context.action_resource_diagnostics),
            session_remaining_seconds=self.context.session_remaining_seconds,
            suspended_future_settle_elapsed_ms=self.context.suspended_future_settle_elapsed_ms,
            suspended_future_settle_timeout=self.context.suspended_future_settle_timeout,
            suspended_future_settle_timeout_seconds=self.context.suspended_future_settle_timeout_seconds,
            action_completed_reason=self.context.action_completed_reason,
            confirmation_method=self.context.confirmation_method,
            recovery_attempt_count=self.context.recovery_attempt_count,
            recovery_budget_remaining=self.context.recovery_budget_remaining,
            same_page_streak=self.context.same_page_streak,
            last_recovery_signature=self.context.last_recovery_signature,
            recovery_stop_reason=self.context.recovery_stop_reason,
            last_action_result=dict(self.context.last_action_result) if self.context.last_action_result else None,
            action_result_history=[dict(item) for item in self.context.action_result_history],
            observation_request_id=self.context.last_applied_observation_request_id,
            observation_generation=self.context.observation_generation,
            action_binding_method=self.context.current_action_binding_method,
            diagnostic_raw_xml=self.context.last_full_raw_xml if self.context.waiting_manual else "",
            diagnostic_raw_xml_observation_request_id=(
                self.context.last_full_raw_xml_observation_request_id if self.context.waiting_manual else ""
            ),
            diagnostic_raw_xml_generation=(
                self.context.last_full_raw_xml_generation if self.context.waiting_manual else 0
            ),
            diagnostic_raw_xml_observed_at=(
                self.context.last_full_raw_xml_observed_at if self.context.waiting_manual else None
            ),
        )
