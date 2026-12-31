from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field, fields, replace
from datetime import datetime, timezone
import hashlib
import multiprocessing
import re
import threading
import time
from typing import Any, Callable
from uuid import uuid4
from xml.etree import ElementTree

from app_state import AppForegroundState, get_foreground_app_state
from config import AppConfig, DOUYIN_PAGE_AUTOMATION_PACKAGES, load_config
from controller.feed_action_contract import (
    action_binding,
    action_cacheable_for_result,
    resolve_feed_action_contract,
)
from controller.page_observation_result import PageObservationResult, latency_stats, nearest_rank_value
from controller.observation_agent_pool import ObservationAgentPool
from controller.observation_capacity_planner import ObservationCapacityPlanner
from feed_observer import FeedObserveResult, observe_home_feed_once
from foreground_verifier import verify_foreground
from page_anchor_classifier import LIVE_ENTRY_RESOURCE_MARKERS, resource_has_semantic_marker
from page_classifier import editable_field_state
from ui_fingerprint import parse_bounds
from watchdog_resource_manager import WatchdogResourceManager

ForegroundChecker = Callable[[str, float], AppForegroundState]
Observer = Callable[[str, float, AppForegroundState], FeedObserveResult]

_PAGE_TYPES = {
    "home_feed": "feed", "home_feed_video": "feed", "home_feed_video_degraded": "feed",
    "home_feed_degraded": "feed", "home_feed_ad_overlay": "feed", "home_feed_commercial_card": "feed",
    "comment_panel": "comment", "comment_panel_degraded": "comment", "ambiguous_comment_panel": "ambiguous",
    "profile_page": "profile", "profile_page_degraded": "profile", "ambiguous_profile_page": "ambiguous",
    "search_page": "search", "search_page_degraded": "search", "ambiguous_search_page": "ambiguous",
    "live_room": "live", "true_live_room": "live", "live_room_internal": "live",
    "live_preview_in_feed": "live_preview_in_feed", "home_feed_live_preview_card": "live_preview_in_feed",
    "ad_page": "ad_page", "ad_action_sheet": "ad_action_sheet", "feed_more_action_sheet": "feed_more_action_sheet",
    "shop_page": "shop_page", "settings_page": "settings_page", "publish_page": "publish_page",
    "wallet_page": "wallet_page", "system_popup": "system_popup", "not_douyin_foreground": "not_douyin_foreground",
    "loading_or_blank": "loading", "blank_or_loading_page": "loading",
    "unknown": "unknown", "unknown_page": "unknown", "unknown_high_risk": "risk_page",
    "login_page": "risk_page", "captcha_page": "risk_page", "permission_popup": "risk_page",
}
_TRANSIENT = {
    "foreground_resource_busy", "observe_resource_busy", "page_classify_resource_busy",
    "observation_already_running", "observation_cancelled", "worker_paused", "worker_stopped",
    "device_disconnected", "scheduler_shutdown", "observation_skipped", "observation_agent_busy",
    "capacity_limited", "scheduler_busy", "scheduler_merged", "scheduler_cancelled",
    "page_change_detected", "quick_probe_uncertain", "quick_probe_budget_exhausted", "quick_probe_invalid_selector_plan",
    "quick_probe_timeout", "quick_probe_protocol_timeout", "quick_probe_cooldown", "agent_failure_cooldown",
}
_TIMEOUTS = {"request_start_timeout", "foreground_timeout", "quick_probe_protocol_timeout", "quick_probe_timeout", "session_connect_timeout", "observe_timeout", "adb_command_timeout"}
_REQUEST_MESSAGE_TYPES = {
    "foreground_started", "foreground_complete", "quick_probe_started", "quick_probe_stage", "quick_probe_complete", "quick_probe_unavailable",
    "session_connect_started", "session_connect_complete", "full_observe_started", "hierarchy_dump_started",
    "hierarchy_dump_complete", "page_parse_started", "page_parse_complete", "page_classify_started",
    "page_classify_complete", "observation_complete", "agent_error",
}
_FULL_STAGE_MESSAGES = {
    "full_observe_started", "hierarchy_dump_started", "hierarchy_dump_complete", "page_parse_started",
    "page_parse_complete", "page_classify_started", "page_classify_complete",
}
_QUICK_STABLE_PAGES = {"feed", "comment", "profile", "search", "live", "live_preview_in_feed"}
_LIVE_ROOM_TYPES = {"live_room", "true_live_room", "live_room_internal"}
_FULL_LATENCY_FIELDS = (
    "scheduler_queue_wait_ms", "agent_queue_wait_ms", "full_observe_resource_wait_ms",
    "classify_resource_wait_ms", "hierarchy_dump_execution_ms", "page_parse_execution_ms",
    "page_classify_execution_ms", "full_end_to_end_ms",
)


@dataclass
class _PageCacheState:
    condition: threading.Condition = field(default_factory=lambda: threading.Condition(threading.RLock()))
    page_revision: int = 0
    entry: dict[str, Any] | None = None
    inflight: dict[str, Any] | None = None
    hit_count: int = 0
    miss_count: int = 0
    invalidation_count: int = 0
    stale_reject_count: int = 0
    singleflight_join_count: int = 0
    evict_count: int = 0
    last_invalidation_reason: str = ""
    hierarchy_source: str = ""
    hierarchy_rpc_ms: int = 0
    cache_age_ms: int = 0
    shared_fresh_request_id: str = ""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _page_type(raw: str) -> str:
    return _PAGE_TYPES.get(raw, "ambiguous" if raw.startswith("ambiguous_") else raw)


_RECOVERABLE_PAGES = {
    "comment", "profile", "search", "live",
    "comment_panel", "comment_panel_degraded",
    "profile_page", "profile_page_degraded",
    "search_page", "search_page_degraded",
    "live_room", "true_live_room", "live_room_internal",
    "product_page", "goods_detail",
}
_RISK_PAGES = {
    "risk_page", "login_page", "captcha_page", "permission_popup",
    "account_security", "payment_page", "publish_editor",
}
_KNOWN_UNSUPPORTED_PAGES = {
    "ad_action_sheet", "feed_more_action_sheet", "shop_page", "settings_page",
    "publish_page", "wallet_page", "system_popup", "not_douyin_foreground",
}
_DYNAMIC_NODE_MARKERS = (
    "progress", "progressbar", "seekbar", "countdown", "timer", "duration",
    "like_count", "comment_count", "favorite_count", "share_count",
    "live_online", "online_count", "viewer_count", "audience_count",
    "live_stats", "popularity", "heat",
)
_RISK_STRUCTURE_MARKERS = (
    "captcha", "verification", "verify_input", "sms_code", "login",
    "password", "pay_password", "payment_confirm", "confirm_payment",
    "order_submit", "submit_order", "checkout", "shipping_address_edit",
    "address_edit", "account_security",
    "security_center", "permission", "publish_editor", "post_editor",
)
_OVERLAY_STRUCTURE_MARKERS = (
    "overlay", "dialog", "popup", "modal", "mask", "sheet",
)
_BOUNDS_PATTERN = re.compile(r"\[(\-?\d+),(\-?\d+)\]\[(\-?\d+),(\-?\d+)\]")
_DYNAMIC_LIVE_STATISTIC_PATTERNS = {
    "online": re.compile(
        r"(?:在线\s*\d+(?:\.\d+)?(?:万|w)?\+?\s*人|"
        r"(?:当前\s*)?\d+(?:\.\d+)?(?:万|w)?\+?\s*人?(?:在线|观看))",
        re.IGNORECASE,
    ),
    "likes": re.compile(r"点赞\s*\d+(?:\.\d+)?(?:万|w)?\+?", re.IGNORECASE),
    "heat": re.compile(r"热度\s*\d+(?:\.\d+)?(?:万|w)?\+?", re.IGNORECASE),
    "countdown": re.compile(r"\d{1,2}:\d{2}"),
    "progress": re.compile(r"进度\s*\d+(?:\.\d+)?%", re.IGNORECASE),
}


def _is_dynamic_structure_node(class_name: str, resource_id: str) -> bool:
    lowered_class = class_name.lower()
    return bool(
        any(
            resource_has_semantic_marker(resource_id, marker)
            for marker in _DYNAMIC_NODE_MARKERS
        )
        or any(marker in lowered_class for marker in ("progressbar", "seekbar", "chronometer"))
    )


def _is_live_entry_accessibility_node(attributes: dict[str, str]) -> bool:
    description = str(attributes.get("content-desc") or "").strip().lower()
    resource_id = str(attributes.get("resource-id") or "")
    eligible = (
        str(attributes.get("clickable") or "").lower() == "true"
        or any(
            resource_has_semantic_marker(resource_id, marker)
            for marker in LIVE_ENTRY_RESOURCE_MARKERS
        )
    )
    return bool(eligible and re.match(r"^(?:点击)?进入直播间", description))


def _normalized_content_text(
    value: object,
    *,
    normalize_dynamic_numbers: bool = False,
    normalize_dynamic_statistic: bool = False,
) -> str:
    text = str(value or "").strip().lower()
    dynamic_statistic_role = ""
    if normalize_dynamic_statistic and text:
        dynamic_statistic_role = (
            "online"
            if text.startswith(("在线", "当前"))
            else "likes"
            if text.startswith("点赞")
            else "heat"
            if text.startswith("热度")
            else "progress"
            if text.startswith("进度")
            else "countdown"
            if text[0].isdigit() and ":" in text
            else "online"
            if text[0].isdigit() and text.endswith(("在线", "观看"))
            else ""
        )
        dynamic_pattern = _DYNAMIC_LIVE_STATISTIC_PATTERNS.get(dynamic_statistic_role)
        if (
            dynamic_pattern is None
            or not dynamic_pattern.fullmatch(re.sub(r"\s+", " ", text))
        ):
            dynamic_statistic_role = ""
    if dynamic_statistic_role:
        return f"<dynamic:{dynamic_statistic_role}>"
    if normalize_dynamic_numbers:
        match = re.fullmatch(
            r"((?:点击)?进入直播间)"
            r"[\s,，.。:：;；|·\-]*"
            r"(?:直播中|(?:当前\s*)?\d+(?:\.\d+)?\s*(?:万|w)?\+?\s*人?\s*(?:在线|观看)?)"
            r"[\s,，.。:：;；|·\-]*(按钮)?",
            text,
        )
        if match:
            text = f"{match.group(1)}{',按钮' if match.group(2) else ''}"
    text = re.sub(r"\s+", " ", text)
    return text[:120]


def _content_structure_fingerprint(raw_xml: object) -> str:
    source = str(raw_xml or "")
    if not source:
        return ""
    try:
        root = ElementTree.fromstring(source)
    except ElementTree.ParseError:
        return ""
    tokens: list[str] = []
    for node in root.iter():
        attributes = node.attrib
        class_name = str(attributes.get("class") or "")
        resource_id = str(attributes.get("resource-id") or "")
        if _is_dynamic_structure_node(class_name, resource_id):
            continue
        text = _normalized_content_text(
            attributes.get("text"),
            normalize_dynamic_statistic=True,
        )
        description = _normalized_content_text(
            attributes.get("content-desc"),
            normalize_dynamic_numbers=_is_live_entry_accessibility_node(attributes),
        )
        bounds = str(attributes.get("bounds") or "")
        tokens.append("|".join((class_name[-64:], resource_id[-96:], text, description, bounds)))
        if len(tokens) >= 512:
            break
    if not tokens:
        return ""
    return hashlib.sha256("\n".join(tokens).encode("utf-8", errors="replace")).hexdigest()[:24]


def _large_clickable_overlay_present(
    raw_xml: str,
    width: int,
    height: int,
    *,
    feed_skeleton_present: bool = False,
    trusted_bottom_navigation_bounds: object = None,
) -> bool:
    if width <= 0 or height <= 0 or not raw_xml:
        return False
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return False
    screen_area = width * height
    for node in root.iter():
        attributes = node.attrib
        if str(attributes.get("clickable") or "").lower() != "true":
            continue
        match = _BOUNDS_PATTERN.fullmatch(str(attributes.get("bounds") or ""))
        if not match:
            continue
        left, top, right, bottom = (int(value) for value in match.groups())
        covered = max(0, right - left) * max(0, bottom - top)
        semantics = " ".join(
            str(attributes.get(name) or "")
            for name in ("class", "resource-id", "text", "content-desc", "hint")
        ).lower()
        if (
            covered >= screen_area * .70
            and any(marker in semantics for marker in _OVERLAY_STRUCTURE_MARKERS)
        ):
            return True
    if not feed_skeleton_present:
        return False

    feed_descendants = set()
    feed_roots = set()
    parent_by_id = {
        id(child): parent
        for parent in root.iter()
        for child in parent
    }
    bottom_navigation_descendants = set()
    bottom_navigation_bounds = []
    trusted_bounds = (
        tuple(int(value) for value in trusted_bottom_navigation_bounds)
        if isinstance(trusted_bottom_navigation_bounds, (list, tuple))
        and len(trusted_bottom_navigation_bounds) == 4
        else None
    )
    if (
        trusted_bounds
        and 0 <= trusted_bounds[0] < trusted_bounds[2] <= width
        and 0 <= trusted_bounds[1] < trusted_bounds[3] <= height
    ):
        bottom_navigation_bounds.append(trusted_bounds)
    for node in root.iter():
        attributes = node.attrib
        class_name = str(attributes.get("class") or "").lower()
        resource_id = str(attributes.get("resource-id") or "").lower()
        if "viewpager" in class_name or "verticalviewpager" in resource_id:
            feed_roots.add(id(node))
            feed_descendants.update(id(descendant) for descendant in node.iter())
        if "bottom_tab" in resource_id or "bottomnavigation" in f"{class_name} {resource_id}":
            bounds = parse_bounds(attributes.get("bounds"))
            if bounds:
                bottom_navigation_bounds.append(bounds)
            bottom_navigation_descendants.update(id(descendant) for descendant in node.iter())
    bottom_navigation_bounds = max(
        bottom_navigation_bounds,
        key=lambda bounds: (bounds[2] - bounds[0]) * (bounds[3] - bounds[1]),
        default=None,
    )

    for panel in root.iter():
        class_name = str(panel.attrib.get("class") or "").lower()
        if "layout" not in class_name and not class_name.endswith("viewgroup"):
            continue
        match = _BOUNDS_PATTERN.fullmatch(str(panel.attrib.get("bounds") or ""))
        if not match:
            continue
        left, top, right, bottom = (int(value) for value in match.groups())
        panel_width, panel_height = right - left, bottom - top
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            continue
        panel_area = panel_width * panel_height
        central_panel = bool(
            width * .35 <= panel_width <= width * .92
            and height * .18 <= panel_height <= height * .80
            and screen_area * .10 <= panel_area <= screen_area * .62
            and top >= height * .07
            and bottom <= height * .93
            and left <= width * .55
            and right >= width * .45
        )
        bottom_panel = False
        if bottom_navigation_bounds:
            nav_left, nav_top, nav_right, nav_bottom = bottom_navigation_bounds
            nav_height = nav_bottom - nav_top
            ancestor = parent_by_id.get(id(panel))
            panel_branch = panel
            full_feed_item = None
            while ancestor is not None and id(ancestor) in feed_descendants:
                ancestor_bounds = parse_bounds(ancestor.attrib.get("bounds"))
                if ancestor_bounds and id(ancestor) not in feed_roots:
                    ancestor_left, ancestor_top, ancestor_right, ancestor_bottom = ancestor_bounds
                    if (
                        ancestor_left <= width * .10
                        and ancestor_right >= width * .90
                        and ancestor_top <= height * .15
                        and ancestor_bottom >= height * .85
                        and ancestor_bottom - ancestor_top >= height * .70
                    ):
                        full_feed_item = ancestor
                        break
                panel_branch = ancestor
                ancestor = parent_by_id.get(id(ancestor))
            overlays_full_feed_content = False
            if full_feed_item is not None and panel is panel_branch:
                minimum_overlap_height = min(panel_height * .25, height * .05)
                for sibling in full_feed_item:
                    if sibling is panel_branch:
                        continue
                    sibling_bounds = parse_bounds(sibling.attrib.get("bounds"))
                    if not sibling_bounds:
                        continue
                    sibling_left, sibling_top, sibling_right, sibling_bottom = sibling_bounds
                    sibling_class_name = str(sibling.attrib.get("class") or "").lower()
                    if not list(sibling) and (
                        "surfaceview" in sibling_class_name
                        or "textureview" in sibling_class_name
                    ):
                        continue
                    overlap_width = max(0, min(right, sibling_right) - max(left, sibling_left))
                    overlap_height = max(0, min(bottom, sibling_bottom) - max(top, sibling_top))
                    if (
                        sibling_left <= width * .10
                        and sibling_right >= width * .90
                        and sibling_top <= height * .20
                        and sibling_bottom - sibling_top >= height * .50
                        and overlap_width >= panel_width * .80
                        and overlap_height >= minimum_overlap_height
                    ):
                        overlays_full_feed_content = True
                        break
            feed_internal_bottom_panel = bool(
                id(panel) in feed_descendants
                and (full_feed_item is None or overlays_full_feed_content)
                and left <= width * .10
                and right >= width * .90
                and bottom >= nav_top - nav_height * .15
            )
            bottom_panel = bool(
                (id(panel) not in feed_descendants or feed_internal_bottom_panel)
                and id(panel) not in bottom_navigation_descendants
                and panel_width >= width * .45
                and panel_height <= height * .45
                and panel_area <= screen_area * .35
                and top >= height * .50
                and top < nav_top
                and bottom <= nav_bottom
                and bottom >= nav_top - max(panel_height, nav_height * 2)
                and left < nav_right
                and right > nav_left
                and left <= width * .45
                and right >= width * .55
            )
        if not central_panel and not bottom_panel:
            continue
        clickable_bounds = set()
        direct_clickable_count = 0
        for descendant in list(panel.iter())[1:]:
            if str(descendant.attrib.get("clickable") or "").lower() != "true":
                continue
            child_match = _BOUNDS_PATTERN.fullmatch(str(descendant.attrib.get("bounds") or ""))
            if not child_match:
                continue
            child_bounds = tuple(int(value) for value in child_match.groups())
            child_left, child_top, child_right, child_bottom = child_bounds
            if (
                left <= child_left < child_right <= right
                and top <= child_top < child_bottom <= bottom
                and (child_right - child_left) * (child_bottom - child_top) <= screen_area * .45
            ):
                clickable_bounds.add(child_bounds)
                if parent_by_id.get(id(descendant)) is panel:
                    direct_clickable_count += 1
        if len(clickable_bounds) < 2:
            continue
        if bottom_panel and full_feed_item is not None and direct_clickable_count < 2:
            continue
        ordered_bounds = tuple(clickable_bounds)
        if not any(
            max(0, min(first[2], second[2]) - max(first[0], second[0]))
            * max(0, min(first[3], second[3]) - max(first[1], second[1]))
            < min(
                (first[2] - first[0]) * (first[3] - first[1]),
                (second[2] - second[0]) * (second[3] - second[1]),
            ) * .50
            for index, first in enumerate(ordered_bounds)
            for second in ordered_bounds[index + 1:]
        ):
            continue
        click_left = min(bounds[0] for bounds in clickable_bounds)
        click_top = min(bounds[1] for bounds in clickable_bounds)
        click_right = max(bounds[2] for bounds in clickable_bounds)
        click_bottom = max(bounds[3] for bounds in clickable_bounds)
        clickable_area = sum(
            (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
            for bounds in clickable_bounds
        )
        if (
            clickable_area >= (panel_area * .20 if bottom_panel and not central_panel else screen_area * .02)
            and (
                click_right - click_left >= panel_width * .35
                or click_bottom - click_top >= panel_height * (.35 if bottom_panel and not central_panel else .15)
            )
        ):
            return True
    return False


def _risk_structure_present(
    raw_xml: str,
    *,
    plain_edittext_is_risk: bool = True,
    active_edittext_is_risk: bool = True,
) -> bool:
    if not raw_xml:
        return False
    editable_present, active_editable_present, password_present = editable_field_state(raw_xml)
    if (
        password_present
        or (active_edittext_is_risk and active_editable_present)
        or (plain_edittext_is_risk and editable_present)
    ):
        return True
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return False
    for node in root.iter():
        attributes = node.attrib
        class_name = str(attributes.get("class") or "").lower()
        semantics = f"{class_name} {attributes.get('resource-id') or ''}".lower()
        if any(marker in semantics for marker in _RISK_STRUCTURE_MARKERS):
            return True
    return False


def _page_capability(result: FeedObserveResult | None, raw: str, mapped: str) -> dict[str, object]:
    xml = str(getattr(result, "raw_xml", "") or "")
    xml_lower = xml.lower()
    business = dict(getattr(result, "extracted_fields_summary", {}) or {})
    gesture = business.get("gesture_safety")
    gesture = dict(gesture) if isinstance(gesture, dict) else {}
    width = int(business.get("screen_width") or 0)
    height = int(business.get("screen_height") or 0)
    xml_vertical_feed = "viewpager" in xml_lower or "verticalviewpager" in xml_lower
    xml_bottom_navigation = "bottom_tab" in xml_lower or "bottomnavigation" in xml_lower
    vertical_feed = bool(
        getattr(result, "feed_skeleton_present", False)
        or xml_vertical_feed
    )
    bottom_navigation = bool(
        getattr(result, "feed_bottom_tab_present", False)
        or xml_bottom_navigation
    )
    snapshot_summary = dict(getattr(result, "page_snapshot_summary", {}) or {})
    blocking_overlay = bool(
        getattr(result, "overlay_detected", False)
        or _large_clickable_overlay_present(
            xml,
            width,
            height,
            feed_skeleton_present=vertical_feed and bottom_navigation,
            trusted_bottom_navigation_bounds=snapshot_summary.get("bottom_navigation_bounds"),
        )
    )
    editable_present, active_editable_present, password_present = editable_field_state(xml)
    page_evidence = getattr(result, "page_evidence", {}) or {}
    feed_shell = (
        page_evidence.get("feed_shell_v2", {})
        if isinstance(page_evidence, dict)
        else {}
    )
    feed_shell = feed_shell if isinstance(feed_shell, dict) else {}
    normal_video_evidence_strong = bool(
        feed_shell.get("normal_video_evidence_strong")
    )
    generic_feed_shell_present = bool(
        feed_shell.get("generic_feed_shell_present")
    )
    passive_editable_on_safe_feed = bool(
        raw in {"home_feed_video", "home_feed_video_degraded", "home_feed_degraded"}
        and editable_present
        and not active_editable_present
        and not password_present
        and (
            normal_video_evidence_strong
            or feed_shell.get("normal_video_spine_strong")
            or generic_feed_shell_present
        )
    )
    editable = bool(
        active_editable_present
        or password_present
        or (editable_present and not passive_editable_on_safe_feed)
    )
    risk_structure = _risk_structure_present(
        xml,
        plain_edittext_is_risk=(
            raw not in _LIVE_ROOM_TYPES and not passive_editable_on_safe_feed
        ),
        active_edittext_is_risk=raw not in _LIVE_ROOM_TYPES,
    )
    risk = mapped in _RISK_PAGES or raw in _RISK_PAGES or risk_structure
    identity = str(getattr(result, "video_identity_signature", "") or "")
    if generic_feed_shell_present and raw in {
        "home_feed_video_degraded",
        "home_feed_degraded",
    }:
        identity = ""
    commercial_structure_conflict = bool(
        feed_shell.get("commercial_structure_conflict")
        or feed_shell.get("commercial_evidence_strong")
        or feed_shell.get("ad_overlay_present")
        or feed_shell.get("commercial_card_present")
    )
    classification_confidence = float(
        getattr(result, "home_feed_video_confidence", 0.0) or 0.0
    )
    fingerprint_started = time.perf_counter_ns()
    fingerprint = _content_structure_fingerprint(xml)
    fingerprint_ms = round((time.perf_counter_ns() - fingerprint_started) / 1_000_000, 3)
    safe_regions = gesture.get("safe_regions") or gesture.get("forbidden_zones")
    safe_regions = safe_regions if isinstance(safe_regions, list) else []
    gesture_channel = bool(
        gesture.get("supported")
        and gesture.get("evidence_supported")
        and gesture.get("avoidance_bounds_supported")
        and safe_regions
        and float(gesture.get("safe_area_ratio") or 0.0) > 0.0
        and width > 0
        and height > 0
    )
    recoverable = mapped in _RECOVERABLE_PAGES or raw in _RECOVERABLE_PAGES
    foreground_reliable = bool(
        getattr(result, "foreground_known", False)
        and getattr(result, "is_douyin_foreground", False)
    )
    trusted_live_preview_media_channel = bool(
        raw in {"live_preview_in_feed", "home_feed_live_preview_card"}
        and foreground_reliable
        and vertical_feed
        and bottom_navigation
        and not recoverable
        and not risk
        and not blocking_overlay
        and not editable
        and fingerprint
        and float(gesture.get("safe_area_ratio") or 0.0) > 0.0
        and safe_regions
        and width > 0
        and height > 0
    )
    if not gesture_channel and trusted_live_preview_media_channel:
        gesture.update({
            "supported": True,
            "evidence_supported": True,
            "avoidance_bounds_supported": True,
            "swipe_plan_available": True,
            "unsupported_reason": "",
        })
        business["gesture_safety"] = gesture
        gesture_channel = True
    interstitial_evidence = (
        foreground_reliable,
        vertical_feed,
        bottom_navigation,
        not recoverable,
        not risk,
        not blocking_overlay,
        not editable,
        bool(fingerprint),
        gesture_channel,
    )
    contract = resolve_feed_action_contract(
        raw_page_type=raw,
        mapped_page_type=mapped,
        video_identity=identity,
        content_structure_fingerprint=fingerprint,
        foreground_reliable=foreground_reliable,
        vertical_feed_container_present=vertical_feed,
        bottom_feed_navigation_present=bottom_navigation,
        recoverable=recoverable,
        risk_control_present=risk,
        # Resolve the already-classified base page independently from a transient
        # overlay; the overlay still revokes every current interaction below.
        blocking_overlay_present=False,
        editable_field_present=editable,
        gesture_channel_supported=gesture_channel,
        normal_video_evidence_strong=normal_video_evidence_strong,
        commercial_structure_conflict=commercial_structure_conflict,
        classification_confidence=classification_confidence,
    )
    known_unsupported_reason = f"{raw}_unsupported" if raw in _KNOWN_UNSUPPORTED_PAGES else ""
    family = contract.page_family
    overlay_blocks_feed_family = bool(
        blocking_overlay and family in {"feed_video", "feed_interstitial"}
    )
    safe_swipe = bool(contract.safe_swipe_supported and not overlay_blocks_feed_family)
    safe_back = family == "recoverable_child" and not blocking_overlay and not editable and not risk
    confidence = float(getattr(result, "home_feed_video_confidence", 0.0) or 0.0)
    if family == "feed_interstitial":
        confidence = sum(bool(item) for item in interstitial_evidence) / len(interstitial_evidence)
    elif (
        family == "feed_video"
        and contract.action_binding_method == "content_structure_fingerprint"
    ):
        confidence = sum(bool(item) for item in interstitial_evidence) / len(interstitial_evidence)
    elif family == "recoverable_child":
        confidence = max(confidence, .75)
    elif family == "risk_blocked":
        confidence = max(confidence, .90)
    elif family == "unknown_blocked":
        confidence = min(confidence, .49)
    recovery_action = (
        "safe_swipe" if safe_swipe
        else "back_once" if safe_back
        else "wait_manual"
    )
    return {
        "page_family": family,
        "page_confidence": confidence,
        "vertical_feed_container_present": vertical_feed,
        "bottom_feed_navigation_present": bottom_navigation,
        "blocking_overlay_present": blocking_overlay,
        "editable_field_present": editable,
        "risk_control_present": risk,
        "safe_swipe_supported": safe_swipe,
        "allow_dwell": contract.allow_dwell and not overlay_blocks_feed_family,
        "allow_scroll": contract.allow_scroll and not overlay_blocks_feed_family,
        "interaction_scope": "none" if overlay_blocks_feed_family else contract.interaction_scope,
        "interaction_block_reason": (
            "blocking_overlay_present"
            if overlay_blocks_feed_family
            else known_unsupported_reason or contract.interaction_block_reason
        ),
        "safe_back_supported": safe_back,
        "transition_identity_supported": (
            not overlay_blocks_feed_family
            and contract.action_binding_method == "video_identity"
        ),
        "transition_fingerprint_supported": (
            not overlay_blocks_feed_family
            and contract.action_binding_method == "content_structure_fingerprint"
            and bool(fingerprint)
        ),
        "recovery_action": recovery_action,
        "reason": "blocking_overlay_present" if overlay_blocks_feed_family else known_unsupported_reason or contract.reason,
        "content_structure_fingerprint": fingerprint,
        "content_structure_fingerprint_compute_ms": fingerprint_ms,
        "action_binding_method": "" if overlay_blocks_feed_family else contract.action_binding_method,
        "action_binding_value": "" if overlay_blocks_feed_family else contract.action_binding_value,
        "feed_business_summary": business,
    }


def _request_identity(serial: str, request_id: str, worker_instance_id: str, generation: int) -> dict[str, object]:
    return {"serial": serial, "request_id": request_id, "observation_request_id": request_id, "worker_instance_id": worker_instance_id, "generation": generation}


def _identity_mismatch(message: dict[str, object], *, serial: str, request_id: str, worker_instance_id: str, generation: int, protocol_version: int, message_type: str) -> tuple[str, object, object] | None:
    if message_type not in _REQUEST_MESSAGE_TYPES:
        return None
    expected = _request_identity(serial, request_id, worker_instance_id, generation)
    required = {"serial", "request_id", "worker_instance_id", "generation"} if message_type == "foreground_started" or protocol_version >= 2 else set()
    if protocol_version >= 4:
        required.add("observation_request_id")
    for field, value in expected.items():
        if field not in message and field not in required:
            continue
        actual = message.get(field)
        try:
            matches = int(actual or 0) == int(value) if field == "generation" else str(actual or "") == str(value)
        except (TypeError, ValueError):
            matches = False
        if not matches:
            return field, value, actual
    return None


def _compact_result(serial: str, worker_instance_id: str, started: float, state: AppForegroundState, result: FeedObserveResult | None = None, *, request_id: str = "", generation: int = 0, observation_mode: str = "BOOTSTRAP", error_code: str = "", error_message: str = "") -> dict[str, object]:
    raw = str(getattr(result, "page_type", "unknown") or "unknown")
    mapped = _page_type(raw)
    capability = _page_capability(result, raw, mapped)
    if state.is_douyin_foreground and state.package_name not in DOUYIN_PAGE_AUTOMATION_PACKAGES:
        reason = "douyin_package_feed_automation_unsupported"
        capability.update(
            page_family="unknown_blocked",
            page_confidence=min(float(capability["page_confidence"]), .49),
            safe_swipe_supported=False,
            allow_dwell=False,
            allow_scroll=False,
            interaction_scope="none",
            interaction_block_reason=reason,
            safe_back_supported=False,
            transition_identity_supported=False,
            transition_fingerprint_supported=False,
            recovery_action="wait_manual",
            reason=reason,
            action_binding_method="",
            action_binding_value="",
        )
    if capability["page_family"] in {"feed_video", "feed_interstitial"}:
        mapped = "feed"
    elif capability["page_family"] == "risk_blocked":
        mapped = "risk_page"
    code = error_code or ("observe_timeout" if getattr(result, "timeout_stage", "") else "")
    feed_types = {"home_feed", "home_feed_video", "home_feed_video_degraded", "home_feed_degraded", "home_feed_ad_overlay", "home_feed_commercial_card", "home_feed_live_preview_card", "live_preview_in_feed"}
    live_types = _LIVE_ROOM_TYPES
    ad_types = {"ad_page", "home_feed_ad_overlay", "home_feed_commercial_card"}
    confidence: float | None = None; confidence_source = "none"
    if raw in live_types: confidence = float(getattr(result, "live_room_confidence", 0.0) or 0.0); confidence_source = "live_room_confidence"
    elif raw in ad_types: confidence = float(getattr(result, "ad_page_confidence", 0.0) or 0.0); confidence_source = "ad_page_confidence"
    elif raw in feed_types: confidence = float(getattr(result, "home_feed_video_confidence", 0.0) or 0.0); confidence_source = "home_feed_video_confidence"
    evidence = getattr(result, "page_evidence", {}) or {}; raw_evidence = evidence.get(raw, {}) if isinstance(evidence, dict) else {}
    live_internal = evidence.get("live_room_internal_v0", {}) if isinstance(evidence, dict) else {}
    live_room_subtype = (
        str(live_internal.get("subtype") or "unknown")
        if raw in live_types and isinstance(live_internal, dict)
        else ""
    )
    decisive = bool(getattr(result, "classification_source", "") and (getattr(result, "matched_keywords", None) or raw_evidence.get("matched_features") or raw_evidence.get("strong_evidence_count") or raw_evidence.get("total_score")))
    blocked = mapped in {"unknown", "ambiguous", "loading", "risk_page"} or raw.startswith("ambiguous_") or raw in _KNOWN_UNSUPPORTED_PAGES
    stability_eligible = not blocked and (confidence is not None or decisive)
    cancelled = code in {"observation_cancelled", "worker_paused", "worker_stopped", "device_disconnected", "scheduler_shutdown"}
    partial_feed_transition = bool(
        not code
        and getattr(result, "is_transient_page", False)
        and getattr(result, "page_type_reason", "") == "partial_feed_shell_transition"
    )
    transient = bool(code in _TRANSIENT or partial_feed_transition)
    return {
        "serial": serial, "worker_instance_id": worker_instance_id, "observed_at": _now(),
        "elapsed_ms": int((time.monotonic() - started) * 1000),
        "foreground_known": bool(state.is_foreground_known), "foreground_ok": bool(state.is_douyin_foreground),
        "foreground_package": state.package_name, "foreground_activity": state.activity_name,
        "raw_page_type": raw, "page_type": mapped,
        "live_room_subtype": live_room_subtype,
        "confidence": float(confidence or 0.0), "classification_confidence": confidence,
        "confidence_source": confidence_source, "stability_eligible": stability_eligible,
        "classification_decisive": decisive, "stable_identity": raw,
        "evidence_summary": str(getattr(result, "page_type_reason", "") or getattr(result, "message", "") or "")[:400],
        "ready": bool(capability["safe_swipe_supported"]) and not bool(getattr(result, "is_transient_page", False)),
        "timed_out": code in _TIMEOUTS, "error_code": code,
        "error_message": str(error_message or (getattr(result, "message", "") if code else "") or "")[:400],
        "transient": transient, "cancelled": cancelled,
        "result_category": "cancelled" if cancelled else "transient" if transient else "error" if code else "success",
        "request_id": request_id, "observation_request_id": request_id,
        "generation": generation, "observation_generation": generation,
        "timeout_stage": str(getattr(result, "timeout_stage", "") or ""),
        "age_ms": 0, "source": "full_observe", "fresh": True, "observation_mode": observation_mode,
        "video_signature": str(getattr(result, "video_signature", "") or ""),
        "video_signature_full": str(getattr(result, "video_signature_full", "") or ""),
        "video_identity_signature": str(getattr(result, "video_identity_signature", "") or ""),
        "video_signature_confidence": float(getattr(result, "video_signature_confidence", 0.0) or 0.0),
        "page_policy_allow_dwell": bool(getattr(result, "page_policy_allow_dwell", False)),
        "page_policy_allow_scroll": bool(getattr(result, "page_policy_allow_scroll", False)),
        "feed_business_summary": dict(getattr(result, "extracted_fields_summary", {}) or {}),
        "diagnostic_raw_xml": str(getattr(result, "raw_xml", "") or ""),
        "dump_execution_ms": int(float(getattr(result, "dump_elapsed_seconds", 0.0) or 0.0) * 1000),
        "classify_execution_ms": int(float(getattr(result, "classify_elapsed_seconds", 0.0) or 0.0) * 1000),
        "hierarchy_dump_execution_ms": int(float(getattr(result, "dump_elapsed_seconds", 0.0) or 0.0) * 1000),
        "page_parse_execution_ms": int(float(getattr(result, "parse_elapsed_seconds", 0.0) or 0.0) * 1000),
        "page_classify_execution_ms": int(float(getattr(result, "classify_elapsed_seconds", 0.0) or 0.0) * 1000),
        "full_end_to_end_ms": int(float(getattr(result, "observe_elapsed_seconds", 0.0) or 0.0) * 1000),
        "hierarchy_rpc_ms": int(getattr(result, "hierarchy_rpc_ms", 0) or 0),
        "hierarchy_xml_receive_ms": int(getattr(result, "hierarchy_xml_receive_ms", 0) or 0),
        "hierarchy_local_parse_ms": int(getattr(result, "hierarchy_local_parse_ms", 0) or 0),
        "hierarchy_summary_ms": int(getattr(result, "hierarchy_summary_ms", 0) or 0),
        "hierarchy_total_ms": int(getattr(result, "hierarchy_total_ms", 0) or 0),
        "hierarchy_strategy": str(getattr(result, "hierarchy_strategy", "uncompressed") or "uncompressed"),
        "hierarchy_compressed": bool(getattr(result, "hierarchy_compressed", False)),
        "hierarchy_max_depth": getattr(result, "hierarchy_max_depth", None),
        "idle_timeout_applied_ms": int(getattr(result, "idle_timeout_applied_ms", 0) or 0),
        **capability,
    }


def _default_observation_process(serial: str, worker_instance_id: str, config: AppConfig, _foreground_timeout: float, output: Any, request_id: str = "", generation: int = 0) -> None:
    """Top-level spawn target. Only compact stage/result dicts cross the Pipe."""
    started = time.monotonic()
    identity = _request_identity(serial, request_id, worker_instance_id, generation)
    try:
        output.send({"type": "foreground_started", **identity})
        state = get_foreground_app_state(serial, config)
        evidence = verify_foreground(serial, config, state, None, force_dumpsys=False)
        output.send({
            "type": "foreground_complete", **identity, "foreground_known": bool(state.is_foreground_known),
            "foreground_ok": bool(state.is_douyin_foreground), "package": state.package_name,
            "activity": state.activity_name, "evidence": str(state.error or evidence.reason or "")[:400],
        })
        if not state.is_foreground_known or not state.is_douyin_foreground:
            return
        command = output.recv()
        if not isinstance(command, dict) or command.get("type") != "continue_observation":
            return
        payload = _compact_result(serial, worker_instance_id, started, state, observe_home_feed_once(serial, config, check_online=False, app_state_hint=state), request_id=request_id, generation=generation)
        output.send({"type": "observation_complete", **payload})
    except (EOFError, BrokenPipeError):
        pass
    except BaseException as exc:
        try:
            output.send({"type": "observation_complete", **identity, "observed_at": _now(), "elapsed_ms": int((time.monotonic() - started) * 1000), "foreground_known": False, "foreground_ok": False, "foreground_package": None, "foreground_activity": None, "raw_page_type": "unknown", "page_type": "unknown", "confidence": 0.0, "evidence_summary": "", "ready": False, "timed_out": False, "error_code": "observer_exception", "error_message": f"{type(exc).__name__}: {exc}"[:400], "transient": False, "cancelled": False, "result_category": "error", "observation_generation": generation})
        except (EOFError, BrokenPipeError, OSError):
            pass
    finally:
        output.close()


class PageObservationAdapter:
    """Read-only observation boundary with instance-scoped cancellation and compact IPC."""

    supports_observation_tokens = True

    def __init__(self, *, config: AppConfig | None = None, foreground_checker: ForegroundChecker | None = None, observer: Observer | None = None, resource_manager: WatchdogResourceManager | None = None, foreground_timeout: float | None = None, process_target: Callable[..., None] | None = None, observation_agent_processes: int = 4, agent_pool: ObservationAgentPool | None = None, capacity_planner: ObservationCapacityPlanner | None = None, metrics_sample_window: int = 256, affinity_grace_seconds: float = .05, agent_migration_cooldown_seconds: float = 2.0, max_sessions_per_agent: int = 32, session_idle_ttl_seconds: float = 300.0, agent_acquire_timeout_seconds: float = .8, agent_startup_timeout_seconds: float = 10.0, request_start_timeout_seconds: float = .5, app_current_probe_enabled: bool | None = None, quick_probe_enabled: bool = True, quick_probe_timeout_seconds: float = .8, quick_probe_start_timeout_seconds: float = .5, session_connect_timeout_seconds: float = 5.0, quick_probe_failure_cooldown_seconds: float = 5.0, quick_probe_max_consecutive_failures: int = 1) -> None:
        base_config = config or load_config()
        self.config = replace(base_config, app_current_probe_enabled=bool(app_current_probe_enabled)) if app_current_probe_enabled is not None else base_config
        self._foreground_checker, self._observer = foreground_checker, observer
        self._resources, self._foreground_timeout = resource_manager, foreground_timeout
        self._process_target = process_target or _default_observation_process
        self._agent_pool = None if process_target is not None or foreground_checker is not None or observer is not None else (agent_pool or ObservationAgentPool(observation_agent_processes, affinity_grace_seconds=affinity_grace_seconds, migration_cooldown_seconds=agent_migration_cooldown_seconds, agent_startup_timeout_seconds=agent_startup_timeout_seconds))
        self._capacity = capacity_planner
        self._metrics_window = max(32, min(1024, int(metrics_sample_window)))
        self._max_sessions_per_agent = max(1, min(100, int(max_sessions_per_agent)))
        self._session_idle_ttl_seconds = max(1.0, float(session_idle_ttl_seconds))
        self._agent_acquire_timeout_seconds = max(.01, float(agent_acquire_timeout_seconds))
        self._request_start_timeout_seconds = max(.01, float(request_start_timeout_seconds))
        self._quick_probe_enabled = bool(quick_probe_enabled)
        self._quick_probe_timeout_seconds = max(.01, float(quick_probe_timeout_seconds))
        self._quick_probe_budget_ms = max(1, int(round(self._quick_probe_timeout_seconds * 1000)))
        # 800 ms production budget -> 300 ms startup reserve. Real per-device
        # selector samples then raise/lower this bounded estimate (P95 + 50 ms).
        self._quick_selector_initial_budget_ms = max(50, min(self._quick_probe_budget_ms, int(round(self._quick_probe_budget_ms * .375))))
        self._quick_probe_start_timeout_seconds = max(.01, float(quick_probe_start_timeout_seconds))
        self._session_connect_timeout_seconds = max(.01, float(session_connect_timeout_seconds))
        self._quick_probe_failure_cooldown_seconds = max(.0, float(quick_probe_failure_cooldown_seconds))
        self._quick_probe_max_consecutive_failures = max(1, int(quick_probe_max_consecutive_failures))
        self._lock = threading.RLock()
        self._active: dict[tuple[str, str], dict[str, Any]] = {}
        self._metrics: dict[str, dict[str, Any]] = {}
        self._forgotten_serials: set[str] = set()
        self._cache_by_serial: dict[str, _PageCacheState] = {}
        self._quick_selector_roles = ("page",)
        self._risk_sentinels = ("captcha", "login", "permission")

    @staticmethod
    def _result(payload: dict[str, object]) -> PageObservationResult:
        names = {item.name for item in fields(PageObservationResult)}
        return PageObservationResult(**{key: value for key, value in payload.items() if key in names})  # type: ignore[arg-type]

    def _outcome(self, serial: str, worker_instance_id: str, started: float, code: str, *, request_id: str = "", generation: int = 0, foreground_known: bool = False, foreground_ok: bool = False, package: str | None = None, activity: str | None = None, evidence: str = "") -> PageObservationResult:
        cancelled = code in {"observation_cancelled", "worker_paused", "worker_stopped", "device_disconnected", "scheduler_shutdown"}
        transient = code in _TRANSIENT
        source = "quick_probe" if code.startswith("quick_probe_") or code == "page_change_detected" else "full_observe"
        return PageObservationResult(
            serial, worker_instance_id, _now(), int((time.monotonic() - started) * 1000),
            foreground_known, foreground_ok, package, activity, "unknown", "unknown",
            evidence_summary=evidence[:400], timed_out=code in _TIMEOUTS, error_code=code,
            error_message="" if transient else code, transient=transient, cancelled=cancelled,
            result_category="cancelled" if cancelled else "transient" if transient else "error",
            observation_request_id=request_id, observation_generation=generation,
            end_to_end_ms=int((time.monotonic() - started) * 1000), capacity_limited=code == "capacity_limited",
            quick_timed_out=code == "quick_probe_timeout",
            source=source,
        )

    def _acquire(self, serial: str, pool: str, priority: str = "P1") -> Any:
        return self._resources.acquire(serial, pool, priority=priority, hold=True, defer_on_timeout=False) if self._resources else None

    def _metric(self, serial: str, **values: int) -> None:
        with self._lock:
            if serial in self._forgotten_serials: return
            row = self._metrics.setdefault(serial, {"observation_requests": 0, "observation_process_starts": 0, "u2_connect_count": 0, "u2_app_current_timeout_count": 0, "u2_app_current_failure_count": 0, "u2_session_invalidated_count": 0, "stale_session_prevented_count": 0, "foreground_fast_probe_count": 0, "foreground_full_verify_count": 0, "foreground_u2_fast_count": 0, "foreground_adb_full_count": 0, "foreground_duplicate_prevented_count": 0, "foreground_unknown_count": 0, "foreground_known_count": 0, "foreground_douyin_count": 0, "foreground_not_douyin_count": 0, "agent_protocol_start_timeout_count": 0, "hierarchy_dump_count": 0, "classify_count": 0, "full_observe_count": 0, "quick_probe_count": 0, "quick_selector_calls": 0, "quick_candidate_count": 0, "quick_eligible_count": 0, "quick_blocked_count": 0, "quick_blocked_reason": "", "last_quick_block_reason": "", "quick_blocked_by_splash_count": 0, "quick_allowed_despite_splash_count": 0, "splash_force_full_count": 0, "splash_activity_seen_count": 0, "periodic_full_count": 0, "baseline_full_count": 0, "page_change_full_count": 0, "session_recovery_full_count": 0, "last_full_trigger_reason": "", "quick_probe_timeout_count": 0, "quick_probe_protocol_timeout_count": 0, "quick_probe_unavailable_no_session_count": 0, "quick_probe_forced_full_count": 0, "quick_probe_recovery_full_success_count": 0, "quick_probe_recovery_full_failure_count": 0, "force_full_next_count": 0, "session_connect_count": 0, "session_connect_success_count": 0, "session_connect_failure_count": 0, "session_connect_timeout_count": 0, "session_reconnect_after_invalidation_count": 0, "session_reconnect_success_count": 0, "session_reconnect_failure_count": 0, "session_cache_hit_count": 0, "session_cache_miss_count": 0, "session_generation": 0, "baseline_session_generation": 0, "baseline_worker_instance_id": "", "session_cached": False, "session_invalidated": False, "agent_session_available": False, "has_full_baseline": False, "force_full_next": False, "force_full_reason": "", "last_force_full_reason": "", "last_session_failure_stage": "", "last_session_error_type": "", "last_session_error_message": "", "last_successful_full_page": "", "last_successful_full_at": 0.0, "quick_probe_cooldown_count": 0, "observation_skipped_count": 0, "observation_cache_hit_count": 0, "foreground_timeout_count": 0, "observe_timeout_count": 0, "capacity_limited_count": 0, "last_elapsed_ms": 0, "session_count": 0, "last_quick_signature": "", "last_quick_at": 0.0, "last_full_at": 0.0, "quick_probe_budget_ms": self._quick_probe_budget_ms, "quick_probe_total_elapsed_ms": 0, "quick_probe_remaining_before_page_ms": 0, "quick_probe_page_attempted": False, "quick_probe_page_completed": False, "quick_probe_page_result": None, "quick_probe_page_duration_ms": 0, "quick_probe_remaining_before_risk_ms": 0, "quick_probe_risk_attempted": False, "quick_probe_risk_completed": False, "quick_probe_risk_result": None, "quick_probe_risk_duration_ms": 0, "quick_probe_partial": False, "quick_probe_budget_exhausted": False, "quick_probe_skipped_selector_role": "", "quick_probe_skipped_selector_name": "", "quick_probe_skip_reason": "", "quick_probe_coverage_complete": False, "quick_selector_rotation_index": 0, "quick_failures": 0, "quick_cooldown_until": 0.0, "quick_circuit_state": "closed", "quick_cooldown_level": 0, "quick_cooldown_duration_ms": 0, "quick_recovery_probe_active": False, "quick_recovery_probe_count": 0, "quick_recovery_probe_success_count": 0, "quick_recovery_probe_failure_count": 0, "quick_stable_success_streak": 0, "quick_risk_rotation_index": 0, "quick_risk_sentinel": "", "quick_risk_last_attempted": "", "quick_risk_last_completed": "", "quick_risk_hint_count": 0, "quick_risk_captcha_count": 0, "quick_risk_login_count": 0, "quick_risk_permission_count": 0, "quick_risk_attempted_mask": 0, "quick_risk_completed_mask": 0, "quick_risk_seen_mask": 0, "quick_risk_timeout_counts": {"captcha": 0, "login": 0, "permission": 0}, "quick_risk_coverage_at": 0.0, "quick_selector_page_duration_samples": deque(maxlen=32), "quick_selector_risk_duration_samples": deque(maxlen=32), "elapsed_samples": deque(maxlen=self._metrics_window), "queue_wait_samples": deque(maxlen=self._metrics_window), "session_connect_elapsed_samples": deque(maxlen=self._metrics_window)})
            for key in ("quick_probe_attempt_count", "quick_probe_partial_count", "quick_probe_budget_exhausted_count"):
                row.setdefault(key, 0)
            for key, value in values.items():
                if key == "session_count": row[key] = int(value)
                elif key.endswith("_ms"): row[key] = int(value)
                else: row[key] = int(row.get(key, 0)) + int(value)

    def _set_metric_state(self, serial: str, **values: object) -> None:
        with self._lock:
            self._metric(serial)
            if serial not in self._forgotten_serials:
                self._metrics[serial].update(values)

    def _force_full(self, serial: str, reason: str) -> None:
        with self._lock:
            if serial in self._forgotten_serials: return
            self._metric(serial)
            row = self._metrics.get(serial)
            if row is None: return
            if not row.get("force_full_next"):
                row["quick_probe_forced_full_count"] = int(row.get("quick_probe_forced_full_count") or 0) + 1
                row["force_full_next_count"] = int(row.get("force_full_next_count") or 0) + 1
            row["force_full_next"] = True; row["force_full_reason"] = reason; row["last_force_full_reason"] = reason

    @staticmethod
    def _quick_block_reason(row: dict[str, Any], observation_mode: str, last_page_family: str, worker_instance_id: str = "") -> str:
        page = str(last_page_family or "").lower()
        if observation_mode == "BOOTSTRAP" or not row.get("has_full_baseline"):
            return "no_full_baseline"
        if row.get("force_full_next"):
            return "force_full_next"
        if row.get("session_invalidated"):
            return "session_invalidated"
        if not row.get("agent_session_available") or not row.get("session_cached"):
            return "session_missing"
        baseline_instance = str(row.get("baseline_worker_instance_id") or "")
        if baseline_instance and worker_instance_id and baseline_instance != worker_instance_id:
            return "worker_instance_changed"
        if int(row.get("baseline_session_generation") or 0) != int(row.get("session_generation") or 0):
            return "session_invalidated"
        if not page:
            return "page_not_fresh"
        if page not in _QUICK_STABLE_PAGES or str(row.get("last_successful_full_page") or "").lower() != page:
            return "unsupported_page"
        return ""

    @classmethod
    def _valid_quick_baseline(cls, row: dict[str, Any], observation_mode: str, last_page_family: str, worker_instance_id: str = "") -> bool:
        return not cls._quick_block_reason(row, observation_mode, last_page_family, worker_instance_id)

    def _record_quick_block(self, serial: str, reason: str) -> None:
        self._metric(serial, quick_blocked_count=1)
        self._set_metric_state(serial, quick_blocked_reason=reason, last_quick_block_reason=reason)

    def _minimum_selector_budget_ms(self, row: dict[str, Any], role: str) -> int:
        samples = sorted(row.get(f"quick_selector_{role}_duration_samples") or ())
        estimate = nearest_rank_value(samples, .95) + 50 if samples else self._quick_selector_initial_budget_ms
        upper_bound = max(50, self._quick_probe_budget_ms - 50)
        return max(50, min(upper_bound, int(estimate)))

    def _record_quick_attempt_locked(self, row: dict[str, Any], role: str, sentinel: str = "") -> None:
        row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
        if role != "risk" or sentinel not in self._risk_sentinels:
            return
        full_mask = (1 << len(self._risk_sentinels)) - 1
        if int(row.get("quick_risk_completed_mask") or 0) == full_mask:
            row["quick_risk_attempted_mask"] = 0
            row["quick_risk_completed_mask"] = 0
            row["quick_risk_seen_mask"] = 0
        bit = 1 << self._risk_sentinels.index(sentinel)
        row["quick_risk_last_attempted"] = sentinel
        row["quick_risk_attempted_mask"] = int(row.get("quick_risk_attempted_mask") or 0) | bit
        row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)

    def _record_quick_complete_locked(self, row: dict[str, Any], role: str, sentinel: str = "") -> None:
        if role != "risk" or sentinel not in self._risk_sentinels:
            return
        bit = 1 << self._risk_sentinels.index(sentinel)
        row["quick_risk_last_completed"] = sentinel
        row[f"quick_risk_{sentinel}_count"] = int(row.get(f"quick_risk_{sentinel}_count") or 0) + 1
        row["quick_risk_completed_mask"] = int(row.get("quick_risk_completed_mask") or 0) | bit
        row["quick_risk_seen_mask"] = row["quick_risk_completed_mask"]
        if row["quick_risk_completed_mask"] == (1 << len(self._risk_sentinels)) - 1:
            row["quick_risk_coverage_at"] = time.monotonic()

    def _open_quick_cooldown(self, serial: str, *, recovery_failure: bool = False) -> None:
        with self._lock:
            self._metric(serial)
            row = self._metrics.get(serial)
            if row is None:
                return
            failures = int(row.get("quick_failures") or 0) + 1
            row["quick_failures"] = failures
            if failures < self._quick_probe_max_consecutive_failures and not recovery_failure:
                return
            level = min(4, max(1, int(row.get("quick_cooldown_level") or 0) + int(recovery_failure)))
            delay = min(
                self._quick_probe_failure_cooldown_seconds * 8,
                self._quick_probe_failure_cooldown_seconds * (2 ** (level - 1)),
            )
            row["quick_cooldown_level"] = level
            row["quick_cooldown_duration_ms"] = int(round(delay * 1000))
            row["quick_circuit_state"] = "cooldown"
            row["quick_cooldown_until"] = time.monotonic() + max(0.0, delay)
            row["quick_recovery_probe_active"] = False
            row["quick_stable_success_streak"] = 0
            if recovery_failure:
                row["quick_recovery_probe_failure_count"] = int(row.get("quick_recovery_probe_failure_count") or 0) + 1

    def _finish_quick_success(self, serial: str, *, recovery_probe: bool) -> None:
        with self._lock:
            row = self._metrics.get(serial)
            if row is None:
                return
            if recovery_probe:
                row["quick_recovery_probe_active"] = False
                row["quick_recovery_probe_success_count"] = int(row.get("quick_recovery_probe_success_count") or 0) + 1
                row["quick_circuit_state"] = "recovering"
                row["quick_cooldown_until"] = 0.0
                row["quick_stable_success_streak"] = 1
                row["quick_failures"] = max(0, int(row.get("quick_failures") or 0) - 1)
            elif row.get("quick_circuit_state") == "recovering":
                streak = int(row.get("quick_stable_success_streak") or 0) + 1
                row["quick_stable_success_streak"] = streak
                if streak >= 2:
                    row["quick_circuit_state"] = "closed"
                    row["quick_cooldown_level"] = 0
                    row["quick_failures"] = 0
            else:
                row["quick_failures"] = 0
                row["quick_cooldown_level"] = 0
                row["quick_circuit_state"] = "closed"

    def _defer_unfinished_recovery_probe(self, serial: str) -> None:
        with self._lock:
            row = self._metrics.get(serial)
            if row is None or not row.get("quick_recovery_probe_active"):
                return
            row["quick_recovery_probe_active"] = False
            row["quick_circuit_state"] = "cooldown"
            row["quick_cooldown_until"] = max(
                float(row.get("quick_cooldown_until") or 0.0),
                time.monotonic() + self._quick_probe_failure_cooldown_seconds,
            )

    def _append_elapsed(self, serial: str, elapsed_ms: int, queue_wait_ms: int = 0, *, result: PageObservationResult | None = None) -> None:
        with self._lock:
            if serial in self._forgotten_serials: return
            self._metric(serial)
            row = self._metrics.get(serial)
            if row is None: return
            row["last_elapsed_ms"] = int(elapsed_ms); row["elapsed_samples"].append(int(elapsed_ms)); row["queue_wait_samples"].append(int(queue_wait_ms))
            successful = result is not None and not result.error_code and result.page_type not in {"", "unknown", "ambiguous", "loading", "risk_page", "desktop", "other_app"}
            if successful:
                now = time.monotonic(); recovering = bool(row.get("force_full_next"))
                row["last_full_at"] = now; row["last_successful_full_at"] = now; row["last_successful_full_page"] = result.page_type
                row["baseline_worker_instance_id"] = result.worker_instance_id; row["baseline_session_generation"] = int(row.get("session_generation") or 0)
                row["baseline_agent_pid"] = int(result.agent_pid or 0)
                row["has_full_baseline"] = True; row["force_full_next"] = False; row["force_full_reason"] = ""
                if recovering: row["quick_probe_recovery_full_success_count"] = int(row.get("quick_probe_recovery_full_success_count") or 0) + 1
            elif row.get("force_full_next"):
                row["quick_probe_recovery_full_failure_count"] = int(row.get("quick_probe_recovery_full_failure_count") or 0) + 1

    def _append_full_latency_samples(self, serial: str, result: PageObservationResult) -> None:
        with self._lock:
            if serial in self._forgotten_serials:
                return
            self._metric(serial)
            row = self._metrics.get(serial)
            if row is None:
                return
            for field in _FULL_LATENCY_FIELDS:
                samples = row.setdefault(f"{field}_samples", deque(maxlen=self._metrics_window))
                samples.append(max(0, int(getattr(result, field, 0) or 0)))

    def _observe_pooled(self, serial: str, worker_instance_id: str, timeout: float, foreground_timeout: float, request_id: str, generation: int, *, full_observe: bool, full_verify: bool, observation_mode: str, observation_priority: str, last_page_family: str, stable_identity: str, action_post_swipe: bool = False, action_operation_id: str = "", action_task_generation: int = 0, action_verify_fast_dump: bool = False, reuse_foreground_evidence: bool = False, foreground_evidence: dict[str, object] | None = None) -> PageObservationResult:
        started = time.monotonic(); scheduler_wait_ms = 0; quick_scheduler_wait_ms = 0
        full_reservation = None; quick_reservation = None
        with self._lock:
            metric_row = dict(self._metrics.get(serial) or {})
        quick_candidate = self._quick_probe_enabled and not full_observe
        recovery_probe_requested = False
        if quick_candidate:
            self._metric(serial, quick_candidate_count=1)
            circuit_state = str(metric_row.get("quick_circuit_state") or "closed")
            cooldown_until = float(metric_row.get("quick_cooldown_until") or 0.0)
            if circuit_state == "cooldown" and not metric_row.get("force_full_next"):
                if time.monotonic() < cooldown_until:
                    self._metric(serial, quick_probe_cooldown_count=1)
                    return self._outcome(serial, worker_instance_id, started, "quick_probe_cooldown", request_id=request_id, generation=generation)
                recovery_probe_requested = True
            elif circuit_state == "recovery_probe" and metric_row.get("quick_recovery_probe_active"):
                self._metric(serial, quick_probe_cooldown_count=1)
                return self._outcome(serial, worker_instance_id, started, "quick_probe_cooldown", request_id=request_id, generation=generation)
        quick_block_reason = self._quick_block_reason(metric_row, observation_mode, last_page_family, worker_instance_id) if quick_candidate else ""
        if quick_candidate:
            if quick_block_reason: self._record_quick_block(serial, quick_block_reason)
        effective_full = bool(full_observe or not self._quick_probe_enabled or quick_block_reason)
        run_quick_probe = self._quick_probe_enabled and not effective_full
        trigger = ""
        if effective_full:
            force_reason = str(metric_row.get("force_full_reason") or "")
            if not metric_row.get("has_full_baseline"):
                trigger = "baseline_full"; self._metric(serial, baseline_full_count=1)
            elif action_post_swipe:
                trigger = "post_swipe_full"; self._metric(serial, post_swipe_full_count=1)
            elif observation_priority == "P0" or force_reason in {"page_change_detected", "quick_probe_uncertain", "quick_risk_hint"}:
                trigger = "page_change_full"; self._metric(serial, page_change_full_count=1)
            elif any(item in force_reason for item in ("session", "agent", "u2_", "process", "protocol", "quick_probe_timeout")):
                trigger = "session_recovery_full"; self._metric(serial, session_recovery_full_count=1)
            elif full_observe:
                trigger = "periodic_full"; self._metric(serial, periodic_full_count=1)
            else:
                trigger = "forced_full"
            self._set_metric_state(serial, last_full_trigger_reason=trigger)
        if effective_full and self._capacity:
            p0_wait = min(timeout, 5.0) if observation_priority == "P0" else None
            full_reservation, scheduler_wait_ms, code = self._capacity.reserve(serial, worker_instance_id, observation_priority, timeout=p0_wait)
            if full_reservation is None:
                self._metric(serial, capacity_limited_count=int(code == "capacity_limited"))
                insufficient = bool(self._capacity.diagnostics().get("capacity_insufficient"))
                return replace(self._outcome(serial, worker_instance_id, started, code, request_id=request_id, generation=generation), scheduler_queue_wait_ms=int(scheduler_wait_ms), capacity_insufficient=insufficient)
        if run_quick_probe and self._capacity:
            quick_reservation, quick_scheduler_wait_ms, code = self._capacity.reserve_quick_probe(serial, worker_instance_id)
            if quick_reservation is None:
                return replace(self._outcome(serial, worker_instance_id, started, code, request_id=request_id, generation=generation), quick_probe_resource_wait_ms=int(quick_scheduler_wait_ms))
        recovery_probe = False
        with self._lock:
            duplicate = any(active_serial == serial for active_serial, _ in self._active)
            recovery_probe_denied = False
            if not duplicate and recovery_probe_requested and run_quick_probe:
                row = self._metrics.get(serial)
                if row is None or row.get("quick_recovery_probe_active"):
                    recovery_probe_denied = True
                else:
                    row["quick_recovery_probe_active"] = True
                    row["quick_circuit_state"] = "recovery_probe"
                    recovery_probe = True
        if duplicate or recovery_probe_denied:
            if full_reservation: full_reservation.refund()
            if quick_reservation: quick_reservation.refund()
            code = "observation_already_running" if duplicate else "quick_probe_cooldown"
            if recovery_probe_denied: self._metric(serial, quick_probe_cooldown_count=1)
            return self._outcome(serial, worker_instance_id, started, code, request_id=request_id, generation=generation)
        agent_started = time.monotonic(); agent = self._agent_pool.acquire(self._agent_acquire_timeout_seconds, serial, worker_instance_id) if self._agent_pool else None
        agent_acquired = time.monotonic(); agent_wait_ms = int((agent_acquired - agent_started) * 1000)
        if agent is None:
            if recovery_probe: self._defer_unfinished_recovery_probe(serial)
            if full_reservation: full_reservation.refund()
            if quick_reservation: quick_reservation.refund()
            cooldown_check = getattr(self._agent_pool, "cooldown_active", None)
            code = "agent_failure_cooldown" if callable(cooldown_check) and cooldown_check(serial) else "observation_agent_busy"
            self._metric(serial, observation_agent_busy_count=int(code == "observation_agent_busy"))
            return self._outcome(serial, worker_instance_id, started, code, request_id=request_id, generation=generation)
        key = (serial, worker_instance_id)
        entry = {"serial": serial, "worker_instance_id": worker_instance_id, "observation_request_id": request_id, "observation_generation": generation, "process": agent.process, "parent": agent.connection, "child": None, "agent": agent, "capacity_reservation": full_reservation, "quick_capacity_reservation": quick_reservation, "foreground_token": None, "quick_token": None, "observe_token": None, "classify_token": None, "cancel_reason": "", "started_at": started, "deadline": 0.0, "stage": "queued", "quick_recovery_probe": recovery_probe, "quick_recovery_counted": False, "quick_recovery_handled": False, "quick_selector_rotation_advanced": False, "quick_risk_attempt_recorded": False}
        with self._lock:
            if any(active_serial == serial for active_serial, _ in self._active):
                self._agent_pool.release(agent)
                if full_reservation: full_reservation.refund()
                if quick_reservation: quick_reservation.refund()
                if recovery_probe: self._defer_unfinished_recovery_probe(serial)
                return self._outcome(serial, worker_instance_id, started, "observation_already_running", request_id=request_id, generation=generation)
            self._active[key] = entry
        healthy = True; foreground = None; quick = None; session_cached = True
        baseline_agent_pid = int(metric_row.get("baseline_agent_pid") or 0)
        current_agent_pid = int(getattr(agent.process, "pid", 0) or 0)
        agent_reused = bool(action_post_swipe and baseline_agent_pid and current_agent_pid == baseline_agent_pid)
        fast_path_requested = bool(
            action_post_swipe and action_operation_id and action_task_generation >= 0
            and effective_full and observation_priority == "P0" and reuse_foreground_evidence
            and agent_reused and metric_row.get("has_full_baseline")
            and metric_row.get("agent_session_available") and metric_row.get("session_cached")
            and metric_row.get("hierarchy_fast_dump_verified")
            and not metric_row.get("session_invalidated")
            and str(metric_row.get("baseline_worker_instance_id") or "") == worker_instance_id
            and int(metric_row.get("baseline_session_generation") or 0) == int(metric_row.get("session_generation") or 0)
            and str(metric_row.get("last_successful_full_page") or "") == "feed"
        )
        foreground_started_message = None; foreground_execution_started = 0.0
        protocol_version = int(getattr(agent, "protocol_version", 0))
        failure = {
            "worker_instance_id": worker_instance_id,
            "generation": generation,
            "replacement_reason": "agent_failure",
            "failure_stage": "queued",
            "error_type": "AgentFailure",
            "error_message": "",
            "timeout_seconds": None,
            "protocol_identity_mismatch_field": "",
            "protocol_identity_expected": None,
            "protocol_identity_actual": None,
            "quick_probe_last_stage": "",
            "quick_probe_selector_role": "",
            "quick_probe_selector_index": -1,
            "quick_probe_selector_name": "",
            "quick_probe_stage_elapsed_ms": 0,
            "quick_probe_timeout_total_elapsed_ms": 0,
            "quick_probe_timeout_stage_started_elapsed_ms": 0,
            "quick_probe_timeout_stuck_stage_duration_ms": 0,
        }

        def mark_failure(reason: str, error_type: str, message: str, stage: str | None = None, timeout_seconds: float | None = None) -> None:
            failure.update(replacement_reason=reason, failure_stage=stage or str(entry.get("stage") or "unknown"), error_type=error_type, error_message=str(message)[:400], timeout_seconds=timeout_seconds)

        def send(payload: dict[str, object]) -> None:
            nonlocal healthy
            try:
                agent.send(payload)
            except (EOFError, BrokenPipeError, OSError) as exc:
                healthy = False; mark_failure("ipc_send", type(exc).__name__, str(exc) or "Agent send failed", "ipc_send"); raise

        def current_outcome(code: str, evidence: str = "") -> PageObservationResult:
            message = foreground or {}
            return self._outcome(serial, worker_instance_id, started, code, request_id=request_id, generation=generation, foreground_known=bool(message.get("foreground_known")), foreground_ok=bool(message.get("foreground_ok")), package=str(message.get("package") or "") or None, activity=str(message.get("activity") or "") or None, evidence=evidence)

        def prepare_full(cached: bool) -> PageObservationResult | None:
            nonlocal full_reservation, quick_reservation, scheduler_wait_ms, run_quick_probe
            run_quick_probe = False
            self._release(entry, "quick_token")
            if quick_reservation:
                quick_reservation.refund(); quick_reservation = None; entry["quick_capacity_reservation"] = None
            if full_reservation is None and self._capacity:
                p0_wait = min(timeout, 5.0) if observation_priority == "P0" else None
                full_reservation, scheduler_wait_ms, code = self._capacity.reserve(serial, worker_instance_id, observation_priority, timeout=p0_wait)
                entry["capacity_reservation"] = full_reservation
                if full_reservation is None:
                    self._metric(serial, capacity_limited_count=int(code == "capacity_limited"))
                    send({"type": "skip_observation"})
                    return replace(current_outcome(code), scheduler_queue_wait_ms=int(scheduler_wait_ms), capacity_insufficient=bool(self._capacity.diagnostics().get("capacity_insufficient")))
            entry["observe_token"] = self._acquire(serial, "full_observe_io_pool", observation_priority)
            entry["observe_wait"] = getattr(entry["observe_token"], "waited_seconds", 0.0)
            if entry["observe_token"] and not entry["observe_token"].acquired:
                self._metric(serial, observe_resource_busy_count=1)
                send({"type": "skip_observation"}); return current_outcome("observe_resource_busy")
            entry["classify_token"] = self._acquire(serial, "page_classify_cpu_pool", observation_priority)
            entry["classify_wait"] = getattr(entry["classify_token"], "waited_seconds", 0.0)
            if entry["classify_token"] and not entry["classify_token"].acquired:
                self._metric(serial, page_classify_resource_busy_count=1)
                send({"type": "skip_observation"}); return current_outcome("page_classify_resource_busy")
            if protocol_version >= 3 and not cached:
                send({"type": "continue_observation"}); entry["stage"] = "session_connect_start"; entry["deadline"] = time.monotonic() + self._request_start_timeout_seconds
                return None
            if full_reservation and not full_reservation.commit():
                send({"type": "skip_observation"}); return current_outcome("scheduler_cancelled")
            send({"type": "continue_observation"}); entry["stage"] = "full_observe"; entry["deadline"] = time.monotonic() + timeout
            return None

        try:
            entry["foreground_token"] = self._acquire(serial, "foreground_check_pool", observation_priority)
            entry["foreground_wait"] = getattr(entry["foreground_token"], "waited_seconds", 0.0)
            if entry["foreground_token"] and not entry["foreground_token"].acquired:
                return self._outcome(serial, worker_instance_id, started, "foreground_resource_busy", request_id=request_id, generation=generation)
            execution_started = time.monotonic(); previous_signature = str(self.diagnostics_for_serial(serial).get("last_quick_signature") or "")
            dispatch_started = time.monotonic()
            send({"type": "observe", "serial": serial, "worker_instance_id": worker_instance_id, "config": self.config, "request_id": request_id, "generation": generation, "full_verify": full_verify, "observation_mode": observation_mode, "max_sessions_per_agent": self._max_sessions_per_agent, "session_idle_ttl_seconds": self._session_idle_ttl_seconds, "action_post_swipe": action_post_swipe, "action_operation_id": action_operation_id, "action_task_generation": action_task_generation, "action_verify_fast_dump": bool(action_verify_fast_dump and effective_full), "reuse_foreground_evidence": fast_path_requested, "foreground_evidence": dict(foreground_evidence or {})})
            dispatch_finished = time.monotonic(); protocol_deadline = dispatch_finished + self._request_start_timeout_seconds; foreground_deadline = 0.0
            self._metric(serial, agent_startup_ms=int(getattr(agent, "startup_elapsed_ms", 0)), agent_acquire_wait_ms=agent_wait_ms, request_dispatch_ms=int((dispatch_finished-dispatch_started)*1000))
            entry["stage"] = "request_start"
            while True:
                with self._lock: cancel_reason = str(entry["cancel_reason"])
                if cancel_reason:
                    healthy = False; mark_failure(cancel_reason, "ObservationCancelled", cancel_reason)
                    return current_outcome(cancel_reason)
                deadline = protocol_deadline if foreground_started_message is None else foreground_deadline if foreground is None else entry["deadline"]
                try:
                    available = agent.connection.poll(min(.05, max(0.0, deadline - time.monotonic())))
                except (EOFError, OSError):
                    healthy = False; mark_failure("ipc_receive", "IPCError", "Agent poll failed", "ipc_receive")
                    return current_outcome("ipc_receive")
                if available:
                    try: message = agent.connection.recv()
                    except (EOFError, OSError):
                        healthy = False; mark_failure("ipc_receive", "IPCError", "Agent receive failed", "ipc_receive")
                        return current_outcome("ipc_receive")
                    if not isinstance(message, dict):
                        healthy = False; mark_failure("malformed_observation_result", "ProtocolError", f"Expected dict, got {type(message).__name__}")
                        return current_outcome("malformed_observation_result")
                    message_type = str(message.get("type") or "")
                    mismatch = _identity_mismatch(message, serial=serial, request_id=request_id, worker_instance_id=worker_instance_id, generation=generation, protocol_version=protocol_version, message_type=message_type)
                    if mismatch is not None:
                        field, expected, actual = mismatch
                        healthy = False
                        mark_failure("protocol_identity_mismatch", "ProtocolError", f"Agent message {message_type} identity mismatch: {field} expected={expected!r} actual={actual!r}")
                        failure.update(protocol_identity_mismatch_field=field, protocol_identity_expected=expected, protocol_identity_actual=actual)
                        self._metric(serial, protocol_identity_mismatch_count=1)
                        self._set_metric_state(serial, last_protocol_identity_mismatch_field=field, last_protocol_identity_expected=expected, last_protocol_identity_actual=actual)
                        return current_outcome("malformed_observation_result")
                    if message_type == "quick_probe_complete" and entry.get("stage") == "quick_probe":
                        quick_started = float(entry.get("quick_probe_started_monotonic") or 0.0)
                        quick_completed = float(message.get("completed_monotonic") or 0.0)
                        if quick_started and quick_completed and quick_completed > quick_started + self._quick_probe_timeout_seconds:
                            self._metric(serial, quick_probe_late_complete_count=1)
                            entry["deadline"] = min(float(entry.get("deadline") or 0.0), time.monotonic())
                            continue
                    metrics = message.get("metrics") or {}
                    if isinstance(metrics, dict): self._metric(serial, **{key: int(value) for key, value in metrics.items()})
                    if message_type == "agent_error":
                        stage = str(message.get("failure_stage") or entry.get("stage") or "unknown"); error_message = str(message.get("error_message") or "")
                        session_error_invalidated = bool(message.get("session_invalidated"))
                        if session_error_invalidated:
                            self._set_metric_state(serial, agent_session_available=False, session_cached=False, session_invalidated=True, last_session_failure_stage=stage, last_session_error_type=str(message.get("error_type") or "U2SessionInvalidated"), last_session_error_message=error_message[:400])
                        if message.get("failure_scope") == "serial":
                            self._agent_pool.record_serial_failure(serial)
                            with self._lock:
                                row = self._metrics.get(serial)
                                if row is not None:
                                    row["last_serial_failure_stage"] = stage; row["last_serial_error_type"] = str(message.get("error_type") or "SerialError"); row["last_serial_error_message"] = error_message[:400]
                            if stage == "session_connect":
                                if entry.get("stage") != "session_connect_failure": self._metric(serial, session_connect_failure_count=1)
                                self._set_metric_state(serial, agent_session_available=False, session_cached=False); self._force_full(serial, "u2_session_invalidated" if session_error_invalidated else "session_connect_failed"); code = "session_connect_failed"
                            elif stage == "quick_probe":
                                self._force_full(serial, "u2_session_invalidated" if session_error_invalidated else "quick_probe_failed"); code = "quick_probe_failed"
                            else:
                                if session_error_invalidated: self._force_full(serial, "u2_session_invalidated")
                                code = "observe_failed"
                            return current_outcome(code, error_message)
                        healthy = False
                        reason = "u2_app_current_timeout" if stage == "u2_app_current" and str(message.get("error_type") or "") == "AppCurrentProbeTimeout" else f"agent_error:{stage}"
                        if reason == "u2_app_current_timeout": self._agent_pool.record_serial_failure(serial)
                        mark_failure(reason, str(message.get("error_type") or "AgentError"), error_message or "Agent failed", stage, float(message.get("timeout_seconds")) if message.get("timeout_seconds") is not None else None)
                        return current_outcome("agent_failure", error_message)
                    if message_type == "foreground_started":
                        if foreground_started_message is not None or foreground is not None:
                            healthy = False; mark_failure("duplicate_foreground_started", "ProtocolError", "Duplicate foreground_started")
                            return current_outcome("malformed_observation_result")
                        foreground_started_message = message; foreground_execution_started = time.monotonic(); foreground_deadline = foreground_execution_started + foreground_timeout; entry["stage"] = "foreground"
                        self._metric(serial, foreground_start_wait_ms=int((time.monotonic()-dispatch_finished)*1000)); continue
                    if message_type == "foreground_complete" and foreground_started_message is not None and foreground is None:
                        foreground = message; self._release(entry, "foreground_token")
                        self._metric(serial, foreground_end_to_end_ms=int((time.monotonic()-dispatch_finished)*1000))
                        session_cached = bool(message.get("session_cached")) if protocol_version >= 3 else True
                        session_invalidated = bool(message.get("session_invalidated")) if protocol_version >= 3 else False
                        self._set_metric_state(serial, last_foreground_package=str(message.get("package") or ""), last_foreground_activity=str(message.get("activity") or ""), last_foreground_kind=str(message.get("foreground_kind") or ""), agent_session_available=session_cached, session_cached=session_cached, session_invalidated=session_invalidated)
                        splash_activity = "splashactivity" in str(message.get("activity") or "").lower()
                        if splash_activity: self._metric(serial, splash_activity_seen_count=1)
                        if session_invalidated:
                            self._set_metric_state(serial, last_session_failure_stage=str(message.get("session_failure_stage") or "foreground"), last_session_error_type=str(message.get("session_error_type") or "U2SessionInvalidated"), last_session_error_message=str(message.get("session_error_message") or message.get("evidence") or "")[:400])
                            self._force_full(serial, "u2_session_invalidated")
                        known, ok = bool(message.get("foreground_known")), bool(message.get("foreground_ok"))
                        if not known:
                            send({"type": "skip_observation"}); status = str(message.get("command_status") or "")
                            if status in {"command_timeout", "command_failed"}:
                                self._agent_pool.record_serial_failure(serial); code = "adb_command_timeout" if status == "command_timeout" else "adb_command_failed"
                                return current_outcome(code, str(message.get("evidence") or ""))
                            return current_outcome("foreground_unknown", str(message.get("evidence") or ""))
                        self._agent_pool.clear_serial_failure(serial)
                        if not ok:
                            send({"type": "skip_observation"}); package = str(message.get("package") or "")
                            page = "desktop" if any(item in package.lower() for item in ("launcher", "miui.home", "systemui")) else "other_app"
                            return PageObservationResult(serial, worker_instance_id, _now(), int((time.monotonic()-started)*1000), True, False, package or None, str(message.get("activity") or "") or None, page, page, observation_request_id=request_id, observation_generation=generation)
                        if session_invalidated:
                            if quick_candidate and not quick_block_reason: self._record_quick_block(serial, "session_invalidated")
                            converted = prepare_full(False)
                            if converted: return converted
                            continue
                        if splash_activity:
                            with self._lock: current_row = dict(self._metrics.get(serial) or {})
                            splash_reason = self._quick_block_reason(current_row, observation_mode, last_page_family, worker_instance_id)
                            trusted_splash = not splash_reason and session_cached and not session_invalidated
                            if run_quick_probe and trusted_splash:
                                self._metric(serial, quick_allowed_despite_splash_count=1)
                            elif not trusted_splash:
                                self._metric(serial, splash_force_full_count=1)
                                if quick_candidate:
                                    self._metric(serial, quick_blocked_by_splash_count=1)
                                    if not quick_block_reason: self._record_quick_block(serial, splash_reason or "foreground_transition_unconfirmed")
                                    if run_quick_probe:
                                        self._force_full(serial, "foreground_transition_unconfirmed"); converted = prepare_full(session_cached)
                                        if converted: return converted
                                        continue
                        if run_quick_probe and protocol_version >= 3 and not session_cached:
                            if quick_candidate and not quick_block_reason: self._record_quick_block(serial, "session_missing")
                            self._force_full(serial, "session_missing_before_quick"); converted = prepare_full(False)
                            if converted: return converted
                            continue
                        if run_quick_probe:
                            self._metric(serial, quick_eligible_count=1); self._set_metric_state(serial, quick_blocked_reason="")
                            entry["quick_token"] = self._acquire(serial, "quick_observe_pool", observation_priority)
                            entry["quick_wait"] = getattr(entry["quick_token"], "waited_seconds", 0.0)
                            if entry["quick_token"] and not entry["quick_token"].acquired:
                                send({"type": "skip_observation"}); return current_outcome("quick_probe_uncertain")
                            with self._lock:
                                row = self._metrics.get(serial) or {}
                                selector_role = self._quick_selector_roles[int(row.get("quick_selector_rotation_index") or 0) % len(self._quick_selector_roles)]
                                risk_sentinel = self._risk_sentinels[int(row.get("quick_risk_rotation_index") or 0) % len(self._risk_sentinels)]
                                minimum_selector_budget_ms = self._minimum_selector_budget_ms(row, selector_role)
                            entry["quick_selector_role_plan"] = selector_role
                            entry["quick_risk_sentinel_plan"] = risk_sentinel
                            if recovery_probe and not entry.get("quick_recovery_counted"):
                                self._metric(serial, quick_recovery_probe_count=1)
                                entry["quick_recovery_counted"] = True
                            self._set_metric_state(
                                serial,
                                quick_probe_budget_ms=self._quick_probe_budget_ms,
                                quick_probe_total_elapsed_ms=0,
                                quick_probe_selected_role=selector_role,
                                quick_probe_page_attempted=False,
                                quick_probe_page_completed=False,
                                quick_probe_page_result=None,
                                quick_probe_page_duration_ms=0,
                                quick_probe_remaining_before_page_ms=0,
                                quick_probe_risk_attempted=False,
                                quick_probe_risk_completed=False,
                                quick_probe_risk_result=None,
                                quick_probe_risk_duration_ms=0,
                                quick_probe_remaining_before_risk_ms=0,
                                quick_probe_partial=False,
                                quick_probe_budget_exhausted=False,
                                quick_probe_skipped_selector_role="",
                                quick_probe_skipped_selector_name="",
                                quick_probe_skip_reason="",
                                quick_probe_coverage_complete=False,
                                quick_risk_sentinel=risk_sentinel,
                                quick_probe_minimum_selector_budget_ms=minimum_selector_budget_ms,
                            )
                            send({
                                "type": "run_quick_probe",
                                "previous_quick_signature": previous_signature,
                                "last_page_family": last_page_family,
                                "stable_identity": stable_identity,
                                "risk_sentinel": risk_sentinel,
                                "selector_roles": [selector_role],
                                "quick_probe_budget_ms": self._quick_probe_budget_ms,
                                "minimum_selector_budget_ms": minimum_selector_budget_ms,
                            })
                            if protocol_version >= 3:
                                entry["stage"] = "quick_probe_start"; entry["deadline"] = time.monotonic() + self._quick_probe_start_timeout_seconds
                            else:
                                if quick_reservation and not quick_reservation.commit():
                                    send({"type": "skip_observation"}); return current_outcome("scheduler_cancelled")
                                entry["stage"] = "quick_probe"; entry["deadline"] = time.monotonic() + self._quick_probe_timeout_seconds
                            continue
                        converted = prepare_full(session_cached)
                        if converted: return converted
                        continue
                    if message_type == "quick_probe_started" and foreground is not None and entry["stage"] == "quick_probe_start":
                        if quick_reservation and not quick_reservation.commit():
                            send({"type": "skip_observation"}); return current_outcome("scheduler_cancelled")
                        entry["quick_probe_started_monotonic"] = float(message.get("started_monotonic") or time.monotonic())
                        entry["quick_probe_deadline_monotonic"] = float(
                            message.get("deadline_monotonic")
                            or (entry["quick_probe_started_monotonic"] + self._quick_probe_timeout_seconds)
                        )
                        entry["stage"] = "quick_probe"
                        entry["deadline"] = entry["quick_probe_started_monotonic"] + self._quick_probe_timeout_seconds
                        self._set_metric_state(
                            serial,
                            quick_probe_budget_ms=int(message.get("quick_probe_budget_ms") or self._quick_probe_budget_ms),
                            quick_probe_started_monotonic=float(entry["quick_probe_started_monotonic"]),
                            quick_probe_deadline_monotonic=float(entry["quick_probe_deadline_monotonic"]),
                        )
                        continue
                    if message_type == "quick_probe_stage" and foreground is not None and entry["stage"] == "quick_probe":
                        quick_stage = str(message.get("stage") or "")
                        selector_role = str(message.get("selector_role") or "")
                        selector_index = int(message.get("selector_index", -1))
                        selector_name = str(message.get("selector_name") or "")
                        stage_elapsed_ms = int(message.get("elapsed_ms") or 0)
                        entry["quick_probe_last_stage"] = quick_stage
                        entry["quick_probe_selector_role"] = selector_role
                        entry["quick_probe_selector_index"] = selector_index
                        entry["quick_probe_selector_name"] = selector_name
                        entry["quick_probe_stage_elapsed_ms"] = stage_elapsed_ms
                        quick_started = float(entry.get("quick_probe_started_monotonic") or 0.0)
                        entry["quick_probe_stage_started_monotonic"] = float(
                            message.get("stage_started_monotonic")
                            or (quick_started + stage_elapsed_ms / 1000.0 if quick_started else time.monotonic())
                        )
                        if quick_stage in {"quick_selector_exists_started", "quick_selector_budget_exhausted"} and not entry.get("quick_selector_rotation_advanced"):
                            with self._lock:
                                row = self._metrics.get(serial)
                                if row is not None:
                                    if quick_stage == "quick_selector_exists_started":
                                        self._record_quick_attempt_locked(row, selector_role, selector_name)
                                        row[f"quick_probe_{selector_role}_attempted"] = True
                                        row[f"quick_probe_remaining_before_{selector_role}_ms"] = int(message.get("remaining_budget_ms") or 0)
                                        entry["quick_risk_attempt_recorded"] = selector_role == "risk"
                                    else:
                                        row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
                                        if selector_role == "risk" and selector_name in self._risk_sentinels:
                                            row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                    entry["quick_selector_rotation_advanced"] = True
                        self._set_metric_state(
                            serial,
                            quick_probe_last_stage=quick_stage,
                            quick_probe_last_selector_role=selector_role,
                            quick_probe_last_selector_index=selector_index,
                            quick_probe_last_selector_name=selector_name,
                            quick_probe_last_stage_elapsed_ms=stage_elapsed_ms,
                            quick_probe_last_request_id=request_id,
                            quick_probe_last_worker_instance_id=worker_instance_id,
                            quick_probe_last_generation=generation,
                        )
                        continue
                    if message_type == "quick_probe_unavailable" and foreground is not None and entry["stage"] in {"quick_probe_start", "quick_probe"}:
                        if not isinstance(metrics, dict) or not metrics.get("quick_probe_unavailable_no_session_count"):
                            if message.get("reason") == "session_missing": self._metric(serial, quick_probe_unavailable_no_session_count=1)
                        with self._lock:
                            row = self._metrics.get(serial)
                            role = str(entry.get("quick_selector_role_plan") or "")
                            sentinel = str(entry.get("quick_risk_sentinel_plan") or "")
                            if row is not None and not entry.get("quick_selector_rotation_advanced") and role in self._quick_selector_roles:
                                row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
                                if role == "risk" and sentinel in self._risk_sentinels:
                                    row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                entry["quick_selector_rotation_advanced"] = True
                        invalidated = bool(message.get("session_invalidated"))
                        self._set_metric_state(serial, agent_session_available=False, session_cached=False, session_invalidated=invalidated)
                        if invalidated:
                            self._set_metric_state(serial, last_session_failure_stage=str(message.get("session_failure_stage") or "quick_probe"), last_session_error_type=str(message.get("session_error_type") or "SelectorError"), last_session_error_message=str(message.get("session_error_message") or "")[:400])
                        reason = "session_invalidated" if invalidated else "session_missing"
                        self._record_quick_block(serial, reason); self._force_full(serial, "u2_session_invalidated" if invalidated else "quick_probe_unavailable_no_session")
                        converted = prepare_full(False)
                        if converted: return converted
                        continue
                    if message_type == "session_connect_started" and foreground is not None and entry["stage"] == "session_connect_start":
                        self._metric(serial, session_connect_count=1); entry["stage"] = "session_connect"; entry["deadline"] = time.monotonic() + self._session_connect_timeout_seconds
                        continue
                    if message_type == "session_connect_complete" and foreground is not None and entry["stage"] == "session_connect":
                        elapsed_ms = int(message.get("elapsed_ms") or 0)
                        with self._lock:
                            row = self._metrics.get(serial)
                            if row is not None: row["session_connect_elapsed_samples"].append(elapsed_ms)
                        if not message.get("success"):
                            self._metric(serial, session_connect_failure_count=1); self._set_metric_state(serial, agent_session_available=False, session_cached=False, session_invalidated=True, last_session_failure_stage=str(message.get("session_failure_stage") or "session_connect"), last_session_error_type=str(message.get("session_error_type") or "SessionConnectError"), last_session_error_message=str(message.get("session_error_message") or "")[:400]); self._force_full(serial, "session_connect_failed")
                            entry["stage"] = "session_connect_failure"; entry["deadline"] = time.monotonic() + self._request_start_timeout_seconds
                            continue
                        self._metric(serial, session_connect_success_count=1)
                        with self._lock:
                            row = self._metrics.get(serial)
                            generation_value = int(row.get("session_generation") or 0) + 1 if row is not None else 1
                        self._set_metric_state(serial, agent_session_available=True, session_cached=True, session_invalidated=False, session_generation=generation_value)
                        if full_reservation and not full_reservation.commit():
                            send({"type": "skip_observation"}); return current_outcome("scheduler_cancelled")
                        send({"type": "continue_observation"}); entry["stage"] = "full_observe"; entry["deadline"] = time.monotonic() + timeout
                        continue
                    if message_type in _FULL_STAGE_MESSAGES and foreground is not None:
                        entry["stage"] = message_type.removesuffix("_started").removesuffix("_complete")
                        if message_type == "full_observe_started": entry["full_started_monotonic"] = float(message.get("started_monotonic") or time.monotonic())
                        self._metric(serial, **{f"{message_type}_count": 1})
                        if message_type == "hierarchy_dump_complete":
                            self._set_metric_state(
                                serial,
                                hierarchy_dump_elapsed_ms=int(message.get("elapsed_ms") or 0),
                                xml_character_count=int(message.get("xml_character_count") or 0),
                                xml_node_count=int(message.get("xml_node_count") or 0),
                                hierarchy_rpc_ms=int(message.get("hierarchy_rpc_ms") or 0),
                                hierarchy_xml_receive_ms=int(message.get("hierarchy_xml_receive_ms") or 0),
                                hierarchy_local_parse_ms=int(message.get("hierarchy_local_parse_ms") or 0),
                                hierarchy_summary_ms=int(message.get("hierarchy_summary_ms") or 0),
                                hierarchy_total_ms=int(message.get("hierarchy_total_ms") or 0),
                                hierarchy_strategy=str(message.get("hierarchy_strategy") or "uncompressed"),
                                hierarchy_compressed=bool(message.get("hierarchy_compressed")),
                                hierarchy_max_depth=message.get("hierarchy_max_depth"),
                            )
                        elif message_type == "page_parse_complete":
                            self._set_metric_state(serial, page_parse_elapsed_ms=int(message.get("elapsed_ms") or 0), xml_node_count=int(message.get("xml_node_count") or 0))
                        elif message_type == "page_classify_complete":
                            self._set_metric_state(serial, page_classify_elapsed_ms=int(message.get("elapsed_ms") or 0), classification_result=str(message.get("classification_result") or ""), classification_confidence=float(message.get("classification_confidence") or 0.0))
                        continue
                    if message_type == "quick_probe_complete" and foreground is not None and quick is None and entry["stage"] == "quick_probe":
                        quick = message; self._release(entry, "quick_token")
                        quick_elapsed_ms = int((message.get("metrics") or {}).get("quick_probe_execution_ms") or 0)
                        quick_signature = str(message.get("quick_signature") or "")
                        risk_sentinel = str(message.get("risk_sentinel") or entry.get("quick_risk_sentinel_plan") or "captcha")
                        planned_role = str(entry.get("quick_selector_role_plan") or "")
                        selector_calls = int((message.get("metrics") or {}).get("quick_selector_calls") or 0)
                        detailed = "quick_probe_page_attempted" in message or "quick_probe_risk_attempted" in message
                        page_attempted = bool(message.get("quick_probe_page_attempted")) if detailed else bool(selector_calls >= 2 or planned_role == "page")
                        page_completed = bool(message.get("quick_probe_page_completed")) if detailed else page_attempted
                        risk_attempted = bool(message.get("quick_probe_risk_attempted")) if detailed else bool(selector_calls >= 2 or planned_role == "risk")
                        risk_completed = bool(message.get("quick_probe_risk_completed")) if detailed else risk_attempted
                        page_duration_ms = int(message.get("quick_probe_page_duration_ms") or 0)
                        risk_duration_ms = int(message.get("quick_probe_risk_duration_ms") or 0)
                        partial = bool(message.get("quick_probe_partial"))
                        budget_exhausted = bool(message.get("quick_probe_budget_exhausted"))
                        coverage_complete = bool(message.get("quick_probe_coverage_complete")) if detailed else page_completed and risk_completed
                        skipped_role = str(message.get("quick_probe_skipped_selector_role") or "")
                        skipped_name = str(message.get("quick_probe_skipped_selector_name") or "")
                        skip_reason = str(message.get("quick_probe_skip_reason") or "")
                        with self._lock:
                            row = self._metrics.get(serial)
                            if row is not None:
                                row.setdefault("quick_probe_execution_ms_samples", deque(maxlen=self._metrics_window)).append(quick_elapsed_ms)
                                if not entry.get("quick_selector_rotation_advanced") and (page_attempted or risk_attempted or skipped_role):
                                    role = "risk" if risk_attempted else "page" if page_attempted else skipped_role
                                    sentinel = risk_sentinel if role == "risk" else ""
                                    if role in self._quick_selector_roles:
                                        if role == "risk" and risk_attempted:
                                            self._record_quick_attempt_locked(row, role, sentinel)
                                            entry["quick_risk_attempt_recorded"] = True
                                        else:
                                            row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
                                            if role == "risk" and sentinel in self._risk_sentinels:
                                                row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                        entry["quick_selector_rotation_advanced"] = True
                                if risk_attempted and not entry.get("quick_risk_attempt_recorded"):
                                    self._record_quick_attempt_locked(row, "risk", risk_sentinel)
                                    entry["quick_risk_attempt_recorded"] = True
                                elif skipped_role == "risk" and risk_sentinel in self._risk_sentinels and not entry.get("quick_risk_attempt_recorded"):
                                    row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                if risk_completed:
                                    self._record_quick_complete_locked(row, "risk", risk_sentinel)
                                if page_completed and page_duration_ms > 0:
                                    row["quick_selector_page_duration_samples"].append(page_duration_ms)
                                if risk_completed and risk_duration_ms > 0:
                                    row["quick_selector_risk_duration_samples"].append(risk_duration_ms)
                                row.update(
                                    quick_probe_budget_ms=int(message.get("quick_probe_budget_ms") or self._quick_probe_budget_ms),
                                    quick_probe_total_elapsed_ms=int(message.get("quick_probe_total_elapsed_ms") or quick_elapsed_ms),
                                    quick_probe_remaining_before_page_ms=int(message.get("quick_probe_remaining_before_page_ms") or 0),
                                    quick_probe_page_attempted=page_attempted,
                                    quick_probe_page_completed=page_completed,
                                    quick_probe_page_result=message.get("quick_probe_page_result"),
                                    quick_probe_page_duration_ms=page_duration_ms,
                                    quick_probe_remaining_before_risk_ms=int(message.get("quick_probe_remaining_before_risk_ms") or 0),
                                    quick_probe_risk_attempted=risk_attempted,
                                    quick_probe_risk_completed=risk_completed,
                                    quick_probe_risk_result=message.get("quick_probe_risk_result"),
                                    quick_probe_risk_duration_ms=risk_duration_ms,
                                    quick_probe_partial=partial,
                                    quick_probe_budget_exhausted=budget_exhausted,
                                    quick_probe_skipped_selector_role=skipped_role,
                                    quick_probe_skipped_selector_name=skipped_name,
                                    quick_probe_skip_reason=skip_reason,
                                    quick_probe_coverage_complete=coverage_complete,
                                    quick_risk_sentinel=risk_sentinel,
                                )
                                if message.get("quick_risk_hint"): row["quick_risk_hint_count"] = int(row.get("quick_risk_hint_count") or 0) + 1
                                if quick_signature and page_completed: row["last_quick_signature"] = quick_signature; row["last_quick_at"] = time.monotonic()
                        common = {
                            "quick_signature": quick_signature,
                            "quick_selector_calls": selector_calls,
                            "quick_probe_execution_ms": quick_elapsed_ms,
                            "quick_probe_resource_wait_ms": int(quick_scheduler_wait_ms + (entry.get("quick_wait") or 0)*1000),
                            "agent_queue_wait_ms": agent_wait_ms,
                            "quick_partial": partial,
                            "quick_budget_exhausted": budget_exhausted,
                            "quick_coverage_complete": coverage_complete,
                        }
                        if partial or budget_exhausted:
                            if recovery_probe:
                                self._open_quick_cooldown(serial, recovery_failure=True)
                                entry["quick_recovery_handled"] = True
                            quick_status = str(message.get("quick_probe_status") or "")
                            code = "quick_probe_invalid_selector_plan" if quick_status == "invalid_selector_plan" else "quick_probe_budget_exhausted" if budget_exhausted else "quick_probe_uncertain"
                            self._force_full(serial, code)
                            send({"type": "skip_observation"})
                            return replace(current_outcome(code), **common)
                        if message.get("quick_signature_changed") or message.get("quick_risk_hint") or message.get("quick_probe_uncertain"):
                            if recovery_probe:
                                self._open_quick_cooldown(serial, recovery_failure=True)
                                entry["quick_recovery_handled"] = True
                            send({"type": "skip_observation"}); code = "page_change_detected" if message.get("quick_signature_changed") or message.get("quick_risk_hint") else "quick_probe_uncertain"
                            self._force_full(serial, "quick_risk_hint" if message.get("quick_risk_hint") else code)
                            return replace(current_outcome(code), quick_signature_changed=code == "page_change_detected", **common)
                        self._finish_quick_success(serial, recovery_probe=recovery_probe)
                        if recovery_probe: entry["quick_recovery_handled"] = True
                        send({"type": "skip_observation"}); self._metric(serial, observation_skipped_count=1)
                        return replace(current_outcome("observation_skipped"), **common)
                    if message_type == "observation_complete" and foreground is not None and entry["stage"] in {"full_observe", "page_classify"}:
                        if message.get("session_invalidated"):
                            self._set_metric_state(serial, agent_session_available=False, session_cached=False, session_invalidated=True, last_session_failure_stage=str(message.get("session_failure_stage") or "full_observe"), last_session_error_type=str(message.get("session_error_type") or "U2SessionInvalidated"), last_session_error_message=str(message.get("session_error_message") or "")[:400]); self._force_full(serial, "u2_session_invalidated")
                        elif message.get("session_cached"):
                            self._set_metric_state(serial, agent_session_available=True, session_cached=True, session_invalidated=False)
                        completed_monotonic = time.monotonic(); result = self._result(message); end_ms = int((completed_monotonic-started)*1000); agent_service_ms = int((completed_monotonic-execution_started)*1000); stage_metrics = message.get("metrics") or {}
                        self._set_metric_state(serial, observation_total_elapsed_ms=int(message.get("observation_total_elapsed_ms") or result.elapsed_ms), classification_result=str(message.get("raw_page_type") or ""), classification_confidence=float(message.get("classification_confidence") or 0.0), last_timeout_stage=str(message.get("timeout_stage") or ""), hierarchy_fast_dump_verified=bool(message.get("hierarchy_fast_dump_verified")), hierarchy_fast_dump_parity_reason=str(message.get("hierarchy_fast_dump_parity_reason") or ""), hierarchy_rpc_ms=int(message.get("hierarchy_rpc_ms") or 0), hierarchy_xml_receive_ms=int(message.get("hierarchy_xml_receive_ms") or 0), hierarchy_local_parse_ms=int(message.get("hierarchy_local_parse_ms") or 0), hierarchy_summary_ms=int(message.get("hierarchy_summary_ms") or 0), hierarchy_total_ms=int(message.get("hierarchy_total_ms") or 0), hierarchy_strategy=str(message.get("hierarchy_strategy") or "uncompressed"), hierarchy_compressed=bool(message.get("hierarchy_compressed")), hierarchy_max_depth=message.get("hierarchy_max_depth"), idle_timeout_applied_ms=int(message.get("idle_timeout_applied_ms") or 0), strategy_calibration_ms=int(message.get("strategy_calibration_ms") or 0), strategy_baseline_ms=int(message.get("strategy_baseline_ms") or 0), strategy_candidate_ms=int(message.get("strategy_candidate_ms") or 0), strategy_selected=str(message.get("strategy_selected") or "uncompressed"), strategy_fallback_reason=str(message.get("strategy_fallback_reason") or ""), hierarchy_strategy_diagnostics=dict(message.get("hierarchy_strategy_diagnostics") or {}))
                        if not int(stage_metrics.get("full_observe_count") or 0): self._metric(serial, full_observe_count=1)
                        result = replace(result, scheduler_queue_wait_ms=int(scheduler_wait_ms), agent_queue_wait_ms=agent_wait_ms, foreground_resource_wait_ms=int((entry.get("foreground_wait") or 0)*1000), quick_probe_resource_wait_ms=int((entry.get("quick_wait") or 0)*1000), full_observe_resource_wait_ms=int((entry.get("observe_wait") or 0)*1000), classify_resource_wait_ms=int((entry.get("classify_wait") or 0)*1000), end_to_end_ms=end_ms)
                        dump_ms = int(message.get("hierarchy_dump_elapsed_ms") or stage_metrics.get("dump_execution_ms") or 0)
                        parse_ms = int(message.get("page_parse_elapsed_ms") or 0)
                        classify_ms = int(message.get("page_classify_elapsed_ms") or stage_metrics.get("classify_execution_ms") or 0)
                        full_ms = end_ms
                        with self._lock: session_generation = int((self._metrics.get(serial) or {}).get("session_generation") or 0)
                        result = replace(result, foreground_execution_ms=max(int((foreground.get("metrics") or {}).get("foreground_execution_ms") or 0), int(message.get("foreground_fallback_execution_ms") or 0)), dump_execution_ms=dump_ms, classify_execution_ms=classify_ms, hierarchy_dump_execution_ms=dump_ms, page_parse_execution_ms=parse_ms, page_classify_execution_ms=classify_ms, full_end_to_end_ms=full_ms, request_submitted_monotonic=started, agent_acquired_monotonic=agent_acquired, full_started_monotonic=float(entry.get("full_started_monotonic") or 0.0), observation_completed_monotonic=completed_monotonic, agent_pid=current_agent_pid, session_generation=session_generation, agent_reused=agent_reused, session_reused=bool(action_post_swipe and agent_reused and session_cached and int(metric_row.get("session_generation") or 0) == session_generation), post_swipe_fast_path_used=bool(message.get("post_swipe_fast_path_used")), post_swipe_fast_path_fallback_reason=str(message.get("post_swipe_fast_path_fallback_reason") or ("adapter_preconditions_failed" if action_post_swipe and reuse_foreground_evidence and not fast_path_requested else "")), hierarchy_compressed=bool(message.get("hierarchy_compressed")), hierarchy_fast_dump_verified=bool(message.get("hierarchy_fast_dump_verified")), hierarchy_rpc_ms=int(message.get("hierarchy_rpc_ms") or 0), hierarchy_xml_receive_ms=int(message.get("hierarchy_xml_receive_ms") or 0), hierarchy_local_parse_ms=int(message.get("hierarchy_local_parse_ms") or 0), hierarchy_summary_ms=int(message.get("hierarchy_summary_ms") or 0), hierarchy_total_ms=int(message.get("hierarchy_total_ms") or 0), hierarchy_strategy=str(message.get("hierarchy_strategy") or "uncompressed"), hierarchy_max_depth=message.get("hierarchy_max_depth"), idle_timeout_applied_ms=int(message.get("idle_timeout_applied_ms") or 0), strategy_calibration_ms=int(message.get("strategy_calibration_ms") or 0), strategy_baseline_ms=int(message.get("strategy_baseline_ms") or 0), strategy_candidate_ms=int(message.get("strategy_candidate_ms") or 0), strategy_selected=str(message.get("strategy_selected") or "uncompressed"), strategy_fallback_reason=str(message.get("strategy_fallback_reason") or ""), hierarchy_strategy_diagnostics=dict(message.get("hierarchy_strategy_diagnostics") or {}))
                        with self._lock:
                            serial_inflight = sum(active_serial == serial for active_serial, _instance in self._active)
                        pool_diagnostics = self._agent_pool.diagnostics()
                        calibration_ms = int(message.get("strategy_calibration_ms") or 0)
                        result = replace(
                            result,
                            action_operation_id=action_operation_id,
                            task_generation=action_task_generation,
                            xml_character_count=int(message.get("xml_character_count") or 0),
                            xml_node_count=int(message.get("xml_node_count") or 0),
                            full_trigger_reason=trigger,
                            is_post_swipe_full=trigger == "post_swipe_full",
                            is_periodic_full=trigger == "periodic_full",
                            is_page_change_full=trigger == "page_change_full",
                            serial_inflight_count=serial_inflight,
                            agent_pool_active=int(pool_diagnostics.get("active") or 0),
                            agent_pool_waiting=int(pool_diagnostics.get("waiting") or 0),
                            observation_overlap=serial_inflight > 1,
                            strategy_calibration_executed=calibration_ms > 0,
                            milliseconds_since_swipe_command=int((foreground_evidence or {}).get("milliseconds_since_swipe_command") or 0),
                            # ``action_post_swipe`` is also used for the
                            # confirmation Full of like/favorite/comment
                            # actions.  Only keep the settling window for an
                            # actually unsettled/page-change result; a fresh
                            # ready Full must not inherit a generic action
                            # flag and hide strict new-item evidence.
                            page_transition_window=bool(
                                action_post_swipe
                                and (
                                    not result.ready
                                    or result.quick_signature_changed
                                    or trigger == "page_change_full"
                                )
                            ),
                        )
                        self._append_elapsed(serial, result.elapsed_ms, int(scheduler_wait_ms), result=result); self._agent_pool.record_service(agent, agent_service_ms, int(stage_metrics.get("session_count") or 0), serial=serial)
                        self._append_full_latency_samples(serial, result)
                        if self._capacity: self._capacity.record_service(agent=agent_service_ms/1000, dump=result.dump_execution_ms/1000, classify=result.classify_execution_ms/1000)
                        return result
                    healthy = False; mark_failure("malformed_observation_result", "ProtocolError", f"Unexpected Agent message: {message_type}")
                    return current_outcome("malformed_observation_result")
                if time.monotonic() >= deadline:
                    healthy = False; stage = str(entry.get("stage") or "")
                    if foreground_started_message is None:
                        code = "request_start_timeout"; self._metric(serial, agent_protocol_start_timeout_count=1); mark_failure(code, "TimeoutError", code, "request_start")
                    elif foreground is None:
                        code = "foreground_timeout"; self._metric(serial, foreground_timeout_count=1, foreground_execution_ms=int((time.monotonic()-foreground_execution_started)*1000)); mark_failure(code, "TimeoutError", code, "foreground", foreground_timeout)
                    elif stage == "quick_probe_start":
                        code = "quick_probe_protocol_timeout"; self._metric(serial, quick_probe_protocol_timeout_count=1); self._force_full(serial, code); mark_failure(code, "TimeoutError", code, stage, self._quick_probe_start_timeout_seconds)
                        with self._lock:
                            row = self._metrics.get(serial)
                            role = str(entry.get("quick_selector_role_plan") or "")
                            sentinel = str(entry.get("quick_risk_sentinel_plan") or "")
                            if row is not None and not entry.get("quick_selector_rotation_advanced") and role in self._quick_selector_roles:
                                row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
                                if role == "risk" and sentinel in self._risk_sentinels:
                                    row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                entry["quick_selector_rotation_advanced"] = True
                        self._open_quick_cooldown(serial, recovery_failure=recovery_probe)
                        if recovery_probe: entry["quick_recovery_handled"] = True
                        circuit = self.diagnostics_for_serial(serial)
                        failure.update(
                            quick_circuit_state=str(circuit.get("quick_circuit_state") or ""),
                            quick_cooldown_remaining_ms=int(circuit.get("quick_cooldown_remaining_ms") or 0),
                            quick_risk_last_attempted=str(circuit.get("quick_risk_last_attempted") or ""),
                            quick_risk_attempted_mask=int(circuit.get("quick_risk_attempted_mask") or 0),
                            quick_risk_completed_mask=int(circuit.get("quick_risk_completed_mask") or 0),
                            quick_risk_timeout_counts=dict(circuit.get("quick_risk_timeout_counts") or {}),
                        )
                    elif stage == "quick_probe":
                        timeout_monotonic = time.monotonic()
                        quick_stage = str(entry.get("quick_probe_last_stage") or "quick_probe")
                        selector_role = str(entry.get("quick_probe_selector_role") or entry.get("quick_selector_role_plan") or "")
                        selector_index = int(entry.get("quick_probe_selector_index", -1))
                        selector_name = str(entry.get("quick_probe_selector_name") or (entry.get("quick_risk_sentinel_plan") if selector_role == "risk" else last_page_family) or "")
                        stage_elapsed_ms = int(entry.get("quick_probe_stage_elapsed_ms") or 0)
                        quick_started = float(entry.get("quick_probe_started_monotonic") or timeout_monotonic)
                        stage_started = float(entry.get("quick_probe_stage_started_monotonic") or quick_started)
                        total_elapsed_ms = max(0, int((timeout_monotonic - quick_started) * 1000))
                        stuck_stage_duration_ms = max(0, int((timeout_monotonic - stage_started) * 1000))
                        code = "quick_probe_timeout"; self._metric(serial, quick_probe_timeout_count=1); self._force_full(serial, code); mark_failure(code, "TimeoutError", code, stage, self._quick_probe_timeout_seconds)
                        failure.update(
                            quick_probe_last_stage=quick_stage,
                            quick_probe_selector_role=selector_role,
                            quick_probe_selector_index=selector_index,
                            quick_probe_selector_name=selector_name,
                            quick_probe_stage_elapsed_ms=stage_elapsed_ms,
                            quick_probe_timeout_total_elapsed_ms=total_elapsed_ms,
                            quick_probe_timeout_stage_started_elapsed_ms=stage_elapsed_ms,
                            quick_probe_timeout_stuck_stage_duration_ms=stuck_stage_duration_ms,
                        )
                        self._set_metric_state(
                            serial,
                            quick_probe_timeout_last_stage=quick_stage,
                            quick_probe_timeout_selector_role=selector_role,
                            quick_probe_timeout_selector_index=selector_index,
                            quick_probe_timeout_selector_name=selector_name,
                            quick_probe_timeout_stage_elapsed_ms=stage_elapsed_ms,
                            quick_probe_timeout_total_elapsed_ms=total_elapsed_ms,
                            quick_probe_total_elapsed_ms=total_elapsed_ms,
                            quick_probe_timeout_stage_started_elapsed_ms=stage_elapsed_ms,
                            quick_probe_timeout_stuck_stage_duration_ms=stuck_stage_duration_ms,
                            quick_probe_timeout_request_id=request_id,
                            quick_probe_timeout_worker_instance_id=worker_instance_id,
                            quick_probe_timeout_generation=generation,
                        )
                        with self._lock:
                            row = self._metrics.get(serial)
                            if row is not None:
                                if not entry.get("quick_selector_rotation_advanced") and selector_role in self._quick_selector_roles:
                                    if quick_stage == "quick_selector_exists_started":
                                        self._record_quick_attempt_locked(row, selector_role, selector_name)
                                        entry["quick_risk_attempt_recorded"] = selector_role == "risk"
                                    else:
                                        row["quick_selector_rotation_index"] = (int(row.get("quick_selector_rotation_index") or 0) + 1) % len(self._quick_selector_roles)
                                        if selector_role == "risk" and selector_name in self._risk_sentinels:
                                            row["quick_risk_rotation_index"] = (int(row.get("quick_risk_rotation_index") or 0) + 1) % len(self._risk_sentinels)
                                    entry["quick_selector_rotation_advanced"] = True
                                if selector_role == "risk" and selector_name in self._risk_sentinels:
                                    counts = dict(row.get("quick_risk_timeout_counts") or {})
                                    counts[selector_name] = int(counts.get(selector_name) or 0) + 1
                                    row["quick_risk_timeout_counts"] = counts
                        self._open_quick_cooldown(serial, recovery_failure=recovery_probe)
                        if recovery_probe: entry["quick_recovery_handled"] = True
                        circuit = self.diagnostics_for_serial(serial)
                        failure.update(
                            quick_circuit_state=str(circuit.get("quick_circuit_state") or ""),
                            quick_cooldown_remaining_ms=int(circuit.get("quick_cooldown_remaining_ms") or 0),
                            quick_risk_last_attempted=str(circuit.get("quick_risk_last_attempted") or ""),
                            quick_risk_attempted_mask=int(circuit.get("quick_risk_attempted_mask") or 0),
                            quick_risk_completed_mask=int(circuit.get("quick_risk_completed_mask") or 0),
                            quick_risk_timeout_counts=dict(circuit.get("quick_risk_timeout_counts") or {}),
                        )
                    elif stage in {"session_connect_start", "session_connect", "session_connect_failure"}:
                        code = "session_connect_timeout" if stage == "session_connect" else "session_connect_protocol_timeout"
                        self._metric(serial, session_connect_timeout_count=int(code == "session_connect_timeout")); self._set_metric_state(serial, agent_session_available=False, session_cached=False); self._force_full(serial, code); mark_failure(code, "TimeoutError", code, stage, self._session_connect_timeout_seconds if stage == "session_connect" else self._request_start_timeout_seconds)
                    else:
                        timeout_stage = stage.removesuffix("_started").removesuffix("_complete") or "full_observe"
                        code = "observe_timeout"; self._metric(serial, observe_timeout_count=1); self._set_metric_state(serial, last_timeout_stage=timeout_stage); mark_failure(code, "TimeoutError", code, timeout_stage, timeout)
                    return replace(current_outcome(code), quick_probe_resource_wait_ms=int(quick_scheduler_wait_ms + (entry.get("quick_wait") or 0)*1000))
                if not agent.process.is_alive():
                    healthy = False; mark_failure("process_crashed", "ProcessExit", f"Agent exited with code {agent.process.exitcode}", "process_crashed")
                    return current_outcome("process_crashed")
        except (EOFError, BrokenPipeError, OSError):
            code = "agent_failure" if str(failure.get("replacement_reason") or "").startswith("agent_error:") else "ipc_send"
            return current_outcome(code, str(failure.get("error_message") or ""))
        finally:
            if recovery_probe and not entry.get("quick_recovery_handled"):
                self._defer_unfinished_recovery_probe(serial)
            for name in ("classify_token", "observe_token", "quick_token", "foreground_token"): self._release(entry, name)
            if full_reservation: full_reservation.refund()
            if quick_reservation: quick_reservation.refund()
            with self._lock:
                if self._active.get(key) is entry: self._active.pop(key, None)
            if healthy: self._agent_pool.release(agent)
            else:
                self._set_metric_state(serial, agent_session_available=False, session_cached=False, session_invalidated=True); self._force_full(serial, str(failure.get("replacement_reason") or "agent_replaced"))
                self._agent_pool.cancel(agent, serial=serial, request_id=request_id, **failure)

    @staticmethod
    def _release(entry: dict[str, Any], name: str) -> None:
        token = entry.get(name)
        if token is not None:
            token.release(); entry[name] = None

    def _observe_default(self, serial: str, worker_instance_id: str, timeout: float, foreground_timeout: float, request_id: str, generation: int, observation_priority: str = "P1") -> PageObservationResult:
        started = time.monotonic(); context = multiprocessing.get_context("spawn")
        parent, child = context.Pipe(duplex=True)
        process = context.Process(target=self._process_target, args=(serial, worker_instance_id, self.config, foreground_timeout, child, request_id, generation))
        key = (serial, worker_instance_id)
        entry = {
            "serial": serial, "worker_instance_id": worker_instance_id, "observation_request_id": request_id,
            "observation_generation": generation, "process": process, "parent": parent, "child": child,
            "foreground_token": None, "observe_token": None, "classify_token": None,
            "cancel_reason": "", "started_at": started, "deadline": started + timeout, "stage": "created",
        }
        with self._lock:
            if any(active_serial == serial for active_serial, _ in self._active):
                parent.close(); child.close()
                return self._outcome(serial, worker_instance_id, started, "observation_already_running", request_id=request_id, generation=generation)
            self._active[key] = entry
        try:
            entry["foreground_token"] = self._acquire(serial, "foreground_check_pool", observation_priority)
            if entry["foreground_token"] and not entry["foreground_token"].acquired:
                return self._outcome(serial, worker_instance_id, started, "foreground_resource_busy", request_id=request_id, generation=generation)
            process.start(); child.close(); entry["stage"] = "foreground"
            foreground_deadline = min(entry["deadline"], started + foreground_timeout)
            foreground_started = False
            foreground: dict[str, object] | None = None
            while True:
                with self._lock: cancel_reason = str(entry["cancel_reason"])
                if cancel_reason:
                    return self._outcome(serial, worker_instance_id, started, cancel_reason, request_id=request_id, generation=generation)
                deadline = entry["deadline"] if not foreground_started else foreground_deadline if foreground is None else entry["deadline"]
                if parent.poll(min(.05, max(0.0, deadline - time.monotonic()))):
                    try: message = parent.recv()
                    except EOFError:
                        with self._lock: cancel_reason = str(entry["cancel_reason"])
                        return self._outcome(serial, worker_instance_id, started, cancel_reason or "child_process_crashed", request_id=request_id, generation=generation)
                    if not isinstance(message, dict):
                        return self._outcome(serial, worker_instance_id, started, "malformed_observation_result", request_id=request_id, generation=generation)
                    message_type = message.get("type")
                    if message_type is None:  # Compatibility for injected compact fake child targets.
                        return self._result(message)
                    if message_type == "foreground_started":
                        valid = (
                            not foreground_started
                            and str(message.get("serial") or "") == serial
                            and str(message.get("request_id") or "") == request_id
                            and str(message.get("worker_instance_id") or "") == worker_instance_id
                            and int(message.get("generation") or 0) == generation
                        )
                        if not valid:
                            return self._outcome(serial, worker_instance_id, started, "malformed_observation_result", request_id=request_id, generation=generation)
                        foreground_started = True
                        stage_started = time.monotonic()
                        entry["deadline"] = stage_started + timeout
                        foreground_deadline = min(entry["deadline"], stage_started + foreground_timeout)
                        continue
                    if message_type == "foreground_complete":
                        if foreground is not None:
                            return self._outcome(serial, worker_instance_id, started, "malformed_observation_result", request_id=request_id, generation=generation)
                        foreground = message; entry["stage"] = "resource_acquire"; self._release(entry, "foreground_token")
                        known, ok = bool(message.get("foreground_known")), bool(message.get("foreground_ok"))
                        package, activity, evidence = message.get("package"), message.get("activity"), str(message.get("evidence") or "")
                        if not known:
                            return self._outcome(serial, worker_instance_id, started, "foreground_unknown", request_id=request_id, generation=generation, evidence=evidence)
                        if not ok:
                            page = "desktop" if any(item in str(package or "").lower() for item in ("launcher", "miui.home", "systemui")) else "other_app"
                            return PageObservationResult(serial, worker_instance_id, _now(), int((time.monotonic() - started) * 1000), True, False, str(package or "") or None, str(activity or "") or None, page, page, evidence_summary=evidence[:400], observation_request_id=request_id, observation_generation=generation)
                        entry["observe_token"] = self._acquire(serial, "full_observe_io_pool", observation_priority)
                        if entry["observe_token"] and not entry["observe_token"].acquired:
                            return self._outcome(serial, worker_instance_id, started, "observe_resource_busy", request_id=request_id, generation=generation, foreground_known=True, foreground_ok=True, package=str(package or "") or None, activity=str(activity or "") or None)
                        entry["classify_token"] = self._acquire(serial, "page_classify_cpu_pool", observation_priority)
                        if entry["classify_token"] and not entry["classify_token"].acquired:
                            return self._outcome(serial, worker_instance_id, started, "page_classify_resource_busy", request_id=request_id, generation=generation, foreground_known=True, foreground_ok=True, package=str(package or "") or None, activity=str(activity or "") or None)
                        parent.send({"type": "continue_observation"}); entry["stage"] = "observation"
                        continue
                    if message_type == "observation_complete" and foreground is not None:
                        message.setdefault("observation_request_id", request_id); message.setdefault("observation_generation", generation)
                        return self._result(message)
                    return self._outcome(serial, worker_instance_id, started, "malformed_observation_result", request_id=request_id, generation=generation)
                if time.monotonic() >= deadline:
                    return self._outcome(serial, worker_instance_id, started, "foreground_timeout" if foreground is None else "observe_timeout", request_id=request_id, generation=generation)
                if not process.is_alive() and not parent.poll():
                    with self._lock: cancel_reason = str(entry["cancel_reason"])
                    return self._outcome(serial, worker_instance_id, started, cancel_reason or "child_process_crashed", request_id=request_id, generation=generation)
        finally:
            if process.is_alive(): process.terminate(); process.join(.3)
            if process.is_alive() and hasattr(process, "kill"): process.kill(); process.join(.3)
            for name in ("classify_token", "observe_token", "foreground_token"): self._release(entry, name)
            try: parent.close()
            except OSError: pass
            try: child.close()
            except OSError: pass
            with self._lock:
                if self._active.get(key) is entry: self._active.pop(key, None)

    def _observe_uncached(self, serial: str, worker_instance_id: str, timeout: float, *, observation_request_id: str = "", observation_generation: int = 0, full_observe: bool = True, full_verify: bool = False, observation_mode: str = "BOOTSTRAP", observation_priority: str = "P1", last_page_family: str = "", stable_identity: str = "", action_post_swipe: bool = False, action_operation_id: str = "", action_task_generation: int = 0, action_verify_fast_dump: bool = False, reuse_foreground_evidence: bool = False, foreground_evidence: dict[str, object] | None = None) -> PageObservationResult:
        started = time.monotonic(); total = max(.01, float(timeout)); request_id = observation_request_id or uuid4().hex
        with self._lock: self._forgotten_serials.discard(serial)
        self._metric(serial, observation_requests=1)
        foreground_timeout = min(total, max(.01, float(self._foreground_timeout or total)))
        if self._foreground_checker is None and self._observer is None:
            if self._agent_pool is not None:
                return self._observe_pooled(serial, worker_instance_id, total, foreground_timeout, request_id, observation_generation, full_observe=full_observe, full_verify=full_verify, observation_mode=observation_mode, observation_priority=observation_priority, last_page_family=last_page_family, stable_identity=stable_identity, action_post_swipe=action_post_swipe, action_operation_id=action_operation_id, action_task_generation=action_task_generation, action_verify_fast_dump=action_verify_fast_dump, reuse_foreground_evidence=reuse_foreground_evidence, foreground_evidence=foreground_evidence)
            self._metric(serial, observation_process_starts=1)
            return self._observe_default(serial, worker_instance_id, total, foreground_timeout, request_id, observation_generation, observation_priority)
        foreground_token = self._acquire(serial, "foreground_check_pool", observation_priority)
        if foreground_token and not foreground_token.acquired: return self._outcome(serial, worker_instance_id, started, "foreground_resource_busy", request_id=request_id, generation=observation_generation)
        try:
            state = self._foreground_checker(serial, foreground_timeout) if self._foreground_checker else get_foreground_app_state(serial, self.config)
        except TimeoutError:
            return self._outcome(serial, worker_instance_id, started, "foreground_timeout", request_id=request_id, generation=observation_generation)
        except Exception:
            return self._outcome(serial, worker_instance_id, started, "foreground_unknown", request_id=request_id, generation=observation_generation)
        finally:
            if foreground_token: foreground_token.release()
        if not state.is_foreground_known: return self._outcome(serial, worker_instance_id, started, "foreground_unknown", request_id=request_id, generation=observation_generation)
        if not state.is_douyin_foreground:
            page = "desktop" if any(item in str(state.package_name or "").lower() for item in ("launcher", "miui.home", "systemui")) else "other_app"
            return PageObservationResult(serial, worker_instance_id, _now(), int((time.monotonic() - started) * 1000), True, False, state.package_name, state.activity_name, page, page, observation_request_id=request_id, observation_generation=observation_generation)
        if not full_observe:
            self._metric(serial, observation_skipped_count=1)
            return self._outcome(serial, worker_instance_id, started, "observation_skipped", request_id=request_id, generation=observation_generation, foreground_known=True, foreground_ok=True)
        observe_token = self._acquire(serial, "full_observe_io_pool", observation_priority)
        if observe_token and not observe_token.acquired: return self._outcome(serial, worker_instance_id, started, "observe_resource_busy", request_id=request_id, generation=observation_generation)
        classify_token = self._acquire(serial, "page_classify_cpu_pool", observation_priority)
        if classify_token and not classify_token.acquired:
            if observe_token: observe_token.release()
            return self._outcome(serial, worker_instance_id, started, "page_classify_resource_busy", request_id=request_id, generation=observation_generation)
        try:
            remaining = total - (time.monotonic() - started)
            if remaining <= 0: return self._outcome(serial, worker_instance_id, started, "observe_timeout", request_id=request_id, generation=observation_generation)
            observed = self._observer(serial, remaining, state) if self._observer else observe_home_feed_once(serial, self.config, check_online=False, app_state_hint=state)
            result = self._result(_compact_result(serial, worker_instance_id, started, state, observed, request_id=request_id, generation=observation_generation, observation_mode=observation_mode))
            self._append_elapsed(serial, result.elapsed_ms, result.scheduler_queue_wait_ms, result=result)
            self._append_full_latency_samples(serial, result)
            return result
        except TimeoutError:
            return self._outcome(serial, worker_instance_id, started, "observe_timeout", request_id=request_id, generation=observation_generation)
        except Exception:
            return self._outcome(serial, worker_instance_id, started, "observe_failed", request_id=request_id, generation=observation_generation)
        finally:
            if classify_token: classify_token.release()
            if observe_token: observe_token.release()

    def _cache_state(self, serial: str) -> _PageCacheState:
        with self._lock:
            return self._cache_by_serial.setdefault(serial, _PageCacheState())

    @staticmethod
    def _cache_orientation(width: int, height: int) -> str:
        return "landscape" if width > height else "portrait" if height > width else "square"

    @staticmethod
    def _cache_entry_matches(
        entry: dict[str, Any], *, worker_instance_id: str, task_generation: int,
        connection_generation: int, observation_generation: int,
        session_generation: int | None = None, screen_width: int | None = None,
        screen_height: int | None = None, orientation: str | None = None,
    ) -> bool:
        expected = {
            "worker_instance_id": worker_instance_id,
            "task_generation": int(task_generation),
            "connection_generation": int(connection_generation),
            "observation_generation": int(observation_generation),
        }
        if any(entry.get(key) != value for key, value in expected.items()):
            return False
        if session_generation is not None and int(entry.get("session_generation") or 0) != int(session_generation):
            return False
        if screen_width is not None and int(entry.get("screen_width") or 0) != int(screen_width):
            return False
        if screen_height is not None and int(entry.get("screen_height") or 0) != int(screen_height):
            return False
        if orientation is not None and str(entry.get("orientation") or "") != orientation:
            return False
        return bool(entry.get("valid") and not entry.get("consumed"))

    def get_cached_result(
        self, serial: str, worker_instance_id: str, *, task_generation: int = 0,
        connection_generation: int = 0, observation_generation: int = 0,
        session_generation: int | None = None, screen_width: int | None = None,
        screen_height: int | None = None, orientation: str | None = None,
    ) -> PageObservationResult | None:
        started = time.monotonic()
        state = self._cache_state(serial)
        with state.condition:
            entry = state.entry
            if not entry or not self._cache_entry_matches(
                entry, worker_instance_id=worker_instance_id, task_generation=task_generation,
                connection_generation=connection_generation, observation_generation=observation_generation,
                session_generation=session_generation, screen_width=screen_width,
                screen_height=screen_height, orientation=orientation,
            ):
                state.miss_count += 1
                if entry:
                    state.stale_reject_count += 1
                return None
            state.hit_count += 1
            age_ms = max(0, int((time.monotonic() - float(entry["captured_monotonic"])) * 1000))
            state.hierarchy_source = "memory_cache"
            state.hierarchy_rpc_ms = 0
            state.cache_age_ms = age_ms
            state.shared_fresh_request_id = ""
            return replace(
                entry["result"], fresh=False, hierarchy_source="memory_cache",
                allow_dwell=False, allow_scroll=False, interaction_scope="none",
                interaction_block_reason="stale_observation",
                hierarchy_rpc_ms=0, cache_lookup_ms=max(0, int((time.monotonic() - started) * 1000)),
                cache_age_ms=age_ms,
            )

    def invalidate_cache(self, serial: str, reason: str, *, increment_revision: bool = True) -> int:
        state = self._cache_state(serial)
        with state.condition:
            if state.entry is not None:
                state.entry.update(valid=False, consumed=True, invalidation_reason=str(reason))
                state.entry = None
                state.evict_count += 1
            if state.inflight is not None:
                state.inflight["invalidated"] = True
                state.inflight["invalidation_reason"] = str(reason)
            if increment_revision:
                state.page_revision += 1
            state.invalidation_count += 1
            state.last_invalidation_reason = str(reason)[:160]
            state.condition.notify_all()
            return state.page_revision

    def consume_page_cache_for_action(
        self, serial: str, worker_instance_id: str, *, task_generation: int,
        observation_generation: int, video_identity: str = "", reason: str = "before_swipe_dispatch",
        connection_generation: int = 0, session_generation: int | None = None,
        page_revision: int | None = None,
        page_family: str = "", screen_width: int = 0, screen_height: int = 0,
        action_binding_method: str = "", action_binding_value: str = "",
    ) -> bool:
        state = self._cache_state(serial)
        with state.condition:
            entry = state.entry
            binding_method = str(
                action_binding_method
                or ("video_identity" if video_identity else "")
            )
            binding_value = str(action_binding_value or video_identity or "")
            matches = bool(
                entry
                and binding_method
                and binding_value
                and self._cache_entry_matches(
                    entry, worker_instance_id=worker_instance_id, task_generation=task_generation,
                    connection_generation=connection_generation, observation_generation=observation_generation,
                    session_generation=session_generation,
                )
                and str(entry.get("action_binding_method") or "") == binding_method
                and str(entry.get("action_binding_value") or "") == binding_value
                and (not page_family or str(entry.get("page_family") or "") == str(page_family))
                and (not screen_width or int(entry.get("screen_width") or 0) == int(screen_width))
                and (not screen_height or int(entry.get("screen_height") or 0) == int(screen_height))
                and int(entry.get("page_revision", -1)) == state.page_revision
                and (page_revision is None or int(entry.get("page_revision", -1)) == int(page_revision))
            )
            if not matches:
                state.stale_reject_count += 1
            if entry is not None:
                entry.update(valid=False, consumed=True, invalidation_reason=str(reason))
                state.entry = None
                state.evict_count += 1
            if state.inflight is not None:
                state.inflight["invalidated"] = True
                state.inflight["invalidation_reason"] = str(reason)
            state.page_revision += 1
            state.invalidation_count += 1
            state.last_invalidation_reason = str(reason)[:160]
            state.condition.notify_all()
            return matches

    def _store_cache_result(
        self, state: _PageCacheState, result: PageObservationResult, *,
        worker_instance_id: str, task_generation: int, connection_generation: int,
        observation_generation: int, page_revision: int, request_id: str,
    ) -> int:
        business = result.feed_business_summary or {}
        width, height = int(business.get("screen_width") or 0), int(business.get("screen_height") or 0)
        identity = str(result.video_identity_signature or "")
        family = str(result.page_family or "")
        binding_method, binding_value = action_binding(
            page_family=family,
            video_identity=identity,
            content_structure_fingerprint=str(result.content_structure_fingerprint or ""),
            action_binding_method=str(result.action_binding_method or ""),
            action_binding_value=str(result.action_binding_value or ""),
        )
        contract_cacheable = action_cacheable_for_result(
            raw_page_type=result.raw_page_type,
            page_family=family,
            safe_swipe_supported=result.safe_swipe_supported,
            action_binding_method=binding_method,
            action_binding_value=binding_value,
            video_identity=identity,
            content_structure_fingerprint=str(result.content_structure_fingerprint or ""),
        )
        cacheable = bool(
            result.result_category == "success" and not result.error_code and result.ready
            and result.page_type in {"feed", "live_preview_in_feed"}
            and contract_cacheable and width > 0 and height > 0
        )
        with state.condition:
            inflight = state.inflight
            if not cacheable or state.page_revision != page_revision or (inflight and inflight.get("invalidated")):
                if cacheable:
                    state.stale_reject_count += 1
                return state.page_revision
            current = state.entry
            if current and (
                int(current.get("session_generation") or 0) != int(result.session_generation or 0)
                or str(current.get("page_family") or "") != family
                or str(current.get("action_binding_method") or "") != binding_method
                or str(current.get("action_binding_value") or "") != binding_value
                or int(current.get("screen_width") or 0) != width
                or int(current.get("screen_height") or 0) != height
            ):
                current.update(valid=False, consumed=True, invalidation_reason="page_binding_changed")
                state.entry = None
                state.page_revision += 1
                state.invalidation_count += 1
                state.evict_count += 1
                state.last_invalidation_reason = "page_binding_changed"
                page_revision = state.page_revision
            result = replace(result, page_revision=page_revision)
            state.entry = {
                "serial": result.serial, "worker_instance_id": worker_instance_id,
                "session_generation": int(result.session_generation or 0),
                "task_generation": int(task_generation), "connection_generation": int(connection_generation),
                "page_revision": int(page_revision), "observation_generation": int(observation_generation),
                "video_identity": identity, "screen_width": width, "screen_height": height,
                "page_family": family, "action_binding_method": binding_method,
                "action_binding_value": binding_value,
                "orientation": self._cache_orientation(width, height),
                "captured_monotonic": time.monotonic(), "source_observation_request_id": request_id,
                "valid": True, "consumed": False, "invalidation_reason": "",
                "estimated_bytes": len(str(business).encode("utf-8")), "page_type": result.page_type,
                "result": result,
            }
            return page_revision

    def observe(
        self, serial: str, worker_instance_id: str, timeout: float, *,
        observation_request_id: str = "", observation_generation: int = 0,
        full_observe: bool = True, full_verify: bool = False, observation_mode: str = "BOOTSTRAP",
        observation_priority: str = "P1", last_page_family: str = "", stable_identity: str = "",
        action_post_swipe: bool = False, action_operation_id: str = "", action_task_generation: int = 0,
        action_verify_fast_dump: bool = False, reuse_foreground_evidence: bool = False,
        foreground_evidence: dict[str, object] | None = None, task_generation: int = 0,
        connection_generation: int = 0, allow_memory_cache: bool = False, fresh_required: bool = True,
    ) -> PageObservationResult:
        request_id = observation_request_id or uuid4().hex
        if allow_memory_cache and not fresh_required:
            cached = self.get_cached_result(
                serial, worker_instance_id, task_generation=task_generation,
                connection_generation=connection_generation, observation_generation=observation_generation,
            )
            if cached is not None:
                return replace(cached, observation_request_id=request_id)
        state = self._cache_state(serial)
        owner = True
        page_revision = state.page_revision
        key = (worker_instance_id, int(task_generation), int(connection_generation), int(page_revision), int(observation_generation), bool(full_observe), bool(full_verify), str(observation_mode), bool(action_post_swipe))
        if full_observe:
            with state.condition:
                page_revision = state.page_revision
                key = (worker_instance_id, int(task_generation), int(connection_generation), int(page_revision), int(observation_generation), bool(full_observe), bool(full_verify), str(observation_mode), bool(action_post_swipe))
                inflight = state.inflight
                if inflight is not None:
                    if inflight.get("key") != key:
                        state.miss_count += 1
                        return self._outcome(serial, worker_instance_id, time.monotonic(), "observation_already_running", request_id=request_id, generation=observation_generation)
                    owner = False
                    state.singleflight_join_count += 1
                    deadline = time.monotonic() + max(.01, float(timeout))
                    while not inflight.get("done") and not inflight.get("invalidated") and time.monotonic() < deadline:
                        state.condition.wait(max(.001, deadline - time.monotonic()))
                    if inflight.get("done") and not inflight.get("invalidated") and isinstance(inflight.get("result"), PageObservationResult):
                        shared = inflight["result"]
                        state.hierarchy_source = "singleflight_join"
                        state.hierarchy_rpc_ms = int(shared.hierarchy_rpc_ms or 0)
                        state.shared_fresh_request_id = str(inflight.get("request_id") or "")
                        return replace(
                            shared, observation_request_id=request_id, hierarchy_source="singleflight_join",
                            shared_fresh_request_id=str(inflight.get("request_id") or ""),
                            cache_age_ms=max(0, int((time.monotonic() - float(inflight.get("completed_monotonic") or time.monotonic())) * 1000)),
                        )
                    state.stale_reject_count += 1
                    return self._outcome(serial, worker_instance_id, time.monotonic(), "observation_cancelled" if inflight.get("invalidated") else "observe_timeout", request_id=request_id, generation=observation_generation)
                state.miss_count += 1
                state.inflight = {"key": key, "request_id": request_id, "done": False, "invalidated": False, "result": None}
        try:
            result = self._observe_uncached(
                serial, worker_instance_id, timeout, observation_request_id=request_id,
                observation_generation=observation_generation, full_observe=full_observe,
                full_verify=full_verify, observation_mode=observation_mode,
                observation_priority=observation_priority, last_page_family=last_page_family,
                stable_identity=stable_identity, action_post_swipe=action_post_swipe,
                action_operation_id=action_operation_id, action_task_generation=action_task_generation,
                action_verify_fast_dump=action_verify_fast_dump,
                reuse_foreground_evidence=reuse_foreground_evidence, foreground_evidence=foreground_evidence,
            )
            result = replace(
                result,
                task_generation=task_generation,
                connection_generation=connection_generation,
            )
            result = replace(result, hierarchy_source="fresh_rpc") if full_observe else result
            if full_observe:
                self._set_metric_state(serial, hierarchy_source="fresh_rpc", shared_fresh_request_id="", cache_age_ms=0, cache_lookup_ms=0)
                with state.condition:
                    state.hierarchy_source = "fresh_rpc"
                    state.hierarchy_rpc_ms = int(result.hierarchy_rpc_ms or 0)
                    state.cache_age_ms = 0
                    state.shared_fresh_request_id = ""
            if full_observe:
                page_revision = self._store_cache_result(
                    state, result, worker_instance_id=worker_instance_id,
                    task_generation=task_generation, connection_generation=connection_generation,
                    observation_generation=observation_generation, page_revision=page_revision,
                    request_id=request_id,
                )
                result = replace(result, page_revision=page_revision)
            if result.error_code in {"page_change_detected", "quick_probe_uncertain", "quick_probe_timeout", "quick_probe_protocol_timeout", "session_connect_failed", "session_connect_timeout", "observe_timeout"} or result.page_type in {"risk_page", "comment", "profile", "search", "live", "desktop", "other_app"}:
                self.invalidate_cache(serial, result.error_code or f"unsafe_page:{result.page_type}")
            return result
        finally:
            if full_observe and owner:
                with state.condition:
                    inflight = state.inflight
                    if inflight is not None and inflight.get("request_id") == request_id:
                        if "result" in locals():
                            inflight["result"] = result
                        inflight["completed_monotonic"] = time.monotonic()
                        inflight["done"] = True
                        state.condition.notify_all()
                        state.inflight = None
    def cancel(self, serial: str, worker_instance_id: str | None = None, reason: str = "observation_cancelled") -> bool:
        scheduler_cancelled = self._capacity.cancel(serial, worker_instance_id) if self._capacity else False
        with self._lock:
            matches = [(key, entry) for key, entry in self._active.items() if key[0] == serial and (worker_instance_id is None or key[1] == worker_instance_id)]
            if worker_instance_id is not None and not matches:
                return scheduler_cancelled
            if worker_instance_id is None and len(matches) != 1:
                return scheduler_cancelled
            entry = matches[0][1]
            if entry["cancel_reason"]: return True
            entry["cancel_reason"] = reason
            process, agent = entry["process"], entry.get("agent")
        if agent is not None and self._agent_pool is not None:
            self._agent_pool.cancel(agent, serial=str(entry.get("serial") or serial), request_id=str(entry.get("observation_request_id") or ""), failure_stage=str(entry.get("stage") or "unknown"), error_type="ObservationCancelled", error_message=reason, replacement_reason=reason)
        elif process.is_alive(): process.terminate()
        if self._resources: self._resources.cancel_deferred(serial)
        return True

    def cancel_all(self, reason: str = "scheduler_shutdown") -> int:
        with self._lock: keys = list(self._active)
        return sum(1 for serial, instance_id in keys if self.cancel(serial, instance_id, reason))

    def forget(self, serial: str, worker_instance_id: str | None = None) -> None:
        self.invalidate_cache(serial, "worker_or_device_forgotten")
        with self._lock:
            self._forgotten_serials.add(serial)
            self._cache_by_serial.pop(serial, None)
        if self._agent_pool: self._agent_pool.forget(serial, worker_instance_id)
        if self._capacity: self._capacity.forget(serial, worker_instance_id)
        self.forget_metrics(serial)

    def forget_metrics(self, serial: str) -> None:
        with self._lock: self._metrics.pop(serial, None)

    def recommended_stable_interval(self) -> float:
        return self._capacity.stable_interval() if self._capacity else 0.0

    @staticmethod
    def _metrics_snapshot(row: dict[str, Any]) -> dict[str, object]:
        samples = sorted(row.get("elapsed_samples") or ()); waits = sorted(row.get("queue_wait_samples") or ()); connects = sorted(row.get("session_connect_elapsed_samples") or ()); quick_samples = sorted(row.get("quick_probe_execution_ms_samples") or ()); count = len(samples)
        hidden = {"elapsed_samples", "queue_wait_samples", "session_connect_elapsed_samples", "quick_probe_execution_ms_samples", "quick_selector_page_duration_samples", "quick_selector_risk_duration_samples", "last_elapsed_ms", "last_quick_at", "last_full_at", "last_successful_full_at", "quick_risk_coverage_at", *(f"{field}_samples" for field in _FULL_LATENCY_FIELDS)}
        connect_avg = round(sum(connects)/len(connects), 2) if connects else 0; connect_p95 = nearest_rank_value(connects, .95)
        latency = {field: PageObservationAdapter._latency_stats(row.get(f"{field}_samples") or ()) for field in _FULL_LATENCY_FIELDS}
        payload = {**{key: value for key, value in row.items() if key not in hidden}, "last_observe_elapsed_ms": row.get("last_elapsed_ms", 0), "average_observe_elapsed_ms": round(sum(samples)/count, 2) if count else 0, "p95_observe_elapsed_ms": nearest_rank_value(samples, .95), "metrics_sample_count": count, "queue_wait_average_ms": round(sum(waits)/len(waits), 2) if waits else 0, "queue_wait_p95_ms": nearest_rank_value(waits, .95), "session_connect_average_ms": connect_avg, "session_connect_p95_ms": connect_p95, "session_connect_elapsed_avg": connect_avg, "session_connect_elapsed_p95": connect_p95, "session_connect_elapsed_max": max(connects) if connects else 0, "quick_signature_age_ms": int((time.monotonic()-row.get("last_quick_at", 0))*1000) if row.get("last_quick_at") else 0, "quick_risk_coverage_age_ms": int((time.monotonic()-row.get("quick_risk_coverage_at", 0))*1000) if row.get("quick_risk_coverage_at") else 0, "full_classification_age_ms": int((time.monotonic()-row.get("last_successful_full_at", 0))*1000) if row.get("last_successful_full_at") else 0, "quick_cooldown_remaining_ms": max(0, int((float(row.get("quick_cooldown_until") or 0.0)-time.monotonic())*1000)), "quick_probe_execution_ms_stats": PageObservationAdapter._latency_stats(quick_samples), "quick_selector_page_duration_ms_stats": PageObservationAdapter._latency_stats(row.get("quick_selector_page_duration_samples") or ()), "quick_selector_risk_duration_ms_stats": PageObservationAdapter._latency_stats(row.get("quick_selector_risk_duration_samples") or ()), "latency_stats": latency, **{f"{field}_stats": stats for field, stats in latency.items()}}
        for key in ("capacity_limited_count", "observation_agent_busy_count", "observe_resource_busy_count", "page_classify_resource_busy_count", "protocol_identity_mismatch_count", "session_connect_failure_count"):
            payload.setdefault(key, 0)
        payload["full_timeout_count"] = int(payload.get("observe_timeout_count", 0) or 0)
        return payload

    @staticmethod
    def _latency_stats(values: Any) -> dict[str, object]:
        return latency_stats(values)

    def diagnostics_for_serial(self, serial: str) -> dict[str, object]:
        with self._lock:
            row = self._metrics.get(serial)
            has_cache_state = serial in self._cache_by_serial
            payload = self._metrics_snapshot(dict(row)) if row else {}
        if not row and not has_cache_state:
            return {}
        payload.update(self.cache_diagnostics(serial))
        return payload

    def cache_diagnostics(self, serial: str | None = None) -> dict[str, object]:
        with self._lock:
            states = {key: value for key, value in self._cache_by_serial.items() if serial is None or key == serial}
        rows = []
        for key, state in states.items():
            with state.condition:
                entry = state.entry
                rows.append({
                    "serial": key, "page_revision": state.page_revision,
                    "entry_count": int(entry is not None), "inflight_count": int(state.inflight is not None),
                    "estimated_bytes": int((entry or {}).get("estimated_bytes") or 0),
                    "cache_hit_count": state.hit_count, "cache_miss_count": state.miss_count,
                    "cache_invalidation_count": state.invalidation_count,
                    "stale_cache_reject_count": state.stale_reject_count,
                    "singleflight_join_count": state.singleflight_join_count,
                    "cache_evict_count": state.evict_count,
                    "last_invalidation_reason": state.last_invalidation_reason,
                    "hierarchy_source": state.hierarchy_source,
                    "hierarchy_rpc_ms": state.hierarchy_rpc_ms,
                    "cache_age_ms": state.cache_age_ms,
                    "shared_fresh_request_id": state.shared_fresh_request_id,
                })
        if serial is not None:
            return rows[0] if rows else {"serial": serial, "page_revision": 0, "entry_count": 0, "inflight_count": 0, "estimated_bytes": 0, "cache_hit_count": 0, "cache_miss_count": 0, "cache_invalidation_count": 0, "stale_cache_reject_count": 0, "singleflight_join_count": 0, "cache_evict_count": 0, "last_invalidation_reason": "", "hierarchy_source": "", "hierarchy_rpc_ms": 0, "cache_age_ms": 0, "shared_fresh_request_id": ""}
        return {
            "device_count": len(rows), "entry_count": sum(int(row["entry_count"]) for row in rows),
            "inflight_count": sum(int(row["inflight_count"]) for row in rows),
            "estimated_bytes": sum(int(row["estimated_bytes"]) for row in rows),
            "devices": rows,
        }

    def active_process_count(self, serial: str | None = None, worker_instance_id: str | None = None) -> int:
        with self._lock:
            return sum(1 for (active_serial, active_instance), entry in self._active.items() if entry["process"].is_alive() and (serial is None or active_serial == serial) and (worker_instance_id is None or active_instance == worker_instance_id))

    def wait_for_idle(self, serial: str, worker_instance_id: str, timeout: float = 1.0) -> bool:
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            if self.active_process_count(serial, worker_instance_id) == 0: return True
            time.sleep(.01)
        return self.active_process_count(serial, worker_instance_id) == 0

    def diagnostics(self) -> dict[str, object]:
        with self._lock:
            active = [{"serial": key[0], "worker_instance_id": key[1], "observation_request_id": entry["observation_request_id"], "observation_generation": entry["observation_generation"], "cancel_reason": entry["cancel_reason"], "stage": entry["stage"], "deadline": entry["deadline"]} for key, entry in self._active.items()]
            metrics = {serial: self._metrics_snapshot(dict(row)) for serial, row in self._metrics.items()}
        return {"active_process_count": self.active_process_count(), "active": active, "agents": self._agent_pool.diagnostics() if self._agent_pool else {}, "capacity": self._capacity.diagnostics() if self._capacity else {}, "devices": metrics, "cache": self.cache_diagnostics(), "timeouts": {"foreground_timeout_seconds": self._foreground_timeout, "request_start_timeout_seconds": self._request_start_timeout_seconds, "quick_probe_start_timeout_seconds": self._quick_probe_start_timeout_seconds, "quick_probe_timeout_seconds": self._quick_probe_timeout_seconds, "session_connect_timeout_seconds": self._session_connect_timeout_seconds, "hierarchy_dump_timeout_seconds": float(getattr(self.config, "per_device_timeout_seconds", 0) or 0)}}

    def shutdown(self) -> None:
        self.cancel_all("scheduler_shutdown")
        if self._agent_pool: self._agent_pool.shutdown()
        if self._capacity: self._capacity.shutdown()
        with self._lock: self._metrics.clear(); self._forgotten_serials.clear(); self._cache_by_serial.clear()
