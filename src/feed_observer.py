from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
import hashlib
import os
import re
import time
from typing import Any, Callable

from adb_device import find_adb, list_devices
from app_state import AppForegroundState, get_foreground_app_state
from config import AppConfig, load_config
from field_extractor import extract_video_fields
from foreground_verifier import verify_foreground
from page_anchor_classifier import score_page_snapshot
from page_classifier import PageClassification, PageKind, classify_page
from page_policy import decide_page_policy
from page_snapshot import BOTTOM_TAB_TERMS, DOUYIN_PACKAGES, build_page_snapshot
from ui_fingerprint import FingerprintNode, TargetMatch, match_home_feed_controls, parse_bounds, parse_ui_xml
from ui_tree import UITreeRecognizer


TARGET_ORDER = [
    "sidebar_menu",
    "search_button",
    "like_button",
    "comment_button",
    "favorite_button",
    "share_button",
]
ACTION_FAST_FEED_FAMILY = frozenset({
    PageKind.HOME_FEED_VIDEO.value,
    PageKind.HOME_FEED_VIDEO_DEGRADED.value,
})


@dataclass(frozen=True)
class FeedObserveResult:
    serial: str
    timestamp: str
    xml_path: Path | None = None
    is_home_feed: bool = False
    matches: dict[str, TargetMatch] = field(default_factory=dict)
    all_found: bool = False
    has_low_confidence: bool = False
    has_ambiguous: bool = False
    passed: bool = False
    comment_raw_candidates_count: int = 0
    app_state: AppForegroundState | None = None
    package_name: str | None = None
    activity_name: str | None = None
    is_douyin_foreground: bool = False
    foreground_known: bool = False
    signature_fields: list[str] = field(default_factory=list)
    video_signature: str | None = None
    video_signature_full: str | None = None
    video_identity_signature: str | None = None
    video_signature_confidence: float = 0.0
    stop_reason: str | None = None
    message: str = ""
    raw_xml: str | None = None
    app_state_elapsed_seconds: float = 0.0
    dump_elapsed_seconds: float = 0.0
    observe_elapsed_seconds: float = 0.0
    page_type: str = PageKind.UNKNOWN.value
    page_type_reason: str = "unknown"
    is_supported_video_page: bool = False
    is_transient_page: bool = False
    parse_elapsed_seconds: float = 0.0
    classify_elapsed_seconds: float = 0.0
    timeout_stage: str | None = None
    app_state_source: str = "not_checked"
    app_state_timeout: bool = False
    app_state_skipped: bool = False
    app_state_cache_hit: bool = False
    app_state_force_check: bool = False
    current_result_present: bool = False
    result_source: str = "none"
    matched_keywords: list[str] = field(default_factory=list)
    key_text_samples: list[str] = field(default_factory=list)
    home_feed_video_confidence: float = 0.0
    live_room_confidence: float = 0.0
    ad_page_confidence: float = 0.0
    classification_source: str = "rules"
    page_snapshot_summary: dict[str, Any] = field(default_factory=dict)
    home_feed_score: float = 0.0
    live_room_score: float = 0.0
    ad_page_score: float = 0.0
    right_action_rail_score: float = 0.0
    top_nav_score: float = 0.0
    bottom_tab_score: float = 0.0
    content_area_score: float = 0.0
    feed_top_nav_score: float = 0.0
    feed_bottom_tab_score: float = 0.0
    feed_skeleton_score: float = 0.0
    live_preview_score: float = 0.0
    true_live_room_score: float = 0.0
    feed_top_nav_present: bool = False
    feed_bottom_tab_present: bool = False
    feed_skeleton_present: bool = False
    live_preview_markers: list[str] = field(default_factory=list)
    live_room_strong_markers: list[str] = field(default_factory=list)
    controls_found_count: int = 0
    controls_ambiguous_count: int = 0
    controls_low_confidence_count: int = 0
    home_feed_degraded: bool = False
    ambiguous_home_feed: bool = False
    live_preview_in_feed: bool = False
    foreground_evidence: dict[str, Any] = field(default_factory=dict)
    overlay_detected: bool = False
    foreground_uncertain: bool = False
    classification_suspect: bool = False
    suspect_reason: str | None = None
    page_evidence: dict[str, dict[str, Any]] = field(default_factory=dict)
    extracted_fields_summary: dict[str, Any] = field(default_factory=dict)
    right_rail_disambiguation: dict[str, Any] = field(default_factory=dict)
    page_policy_decision: str = ""
    page_policy_reason: str = ""
    page_policy_severity: str = ""
    page_policy_allow_dwell: bool = False
    page_policy_allow_scroll: bool = False
    page_policy_warning_only: bool = False
    page_policy_stop_current_device: bool = False
    page_policy_allow_business_action: bool = False
    page_policy_allow_enter_live: bool = False
    feed_item_changed: str = "unknown"
    feed_item_changed_reason: str = "not_implemented_yet"
    hierarchy_rpc_ms: int = 0
    hierarchy_xml_receive_ms: int = 0
    hierarchy_local_parse_ms: int = 0
    hierarchy_summary_ms: int = 0
    hierarchy_total_ms: int = 0
    hierarchy_strategy: str = "uncompressed"
    hierarchy_compressed: bool = False
    hierarchy_max_depth: int | None = None
    idle_timeout_applied_ms: int = 0


_APP_STATE_CACHE: dict[str, tuple[float, AppForegroundState]] = {}


def _safe_serial(serial: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", serial)


def _prepare_process_adb_path(config: AppConfig) -> None:
    if not config.adb_path:
        return
    adb_dir = str(config.adb_path.parent)
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if adb_dir not in path_parts:
        os.environ["PATH"] = adb_dir + os.pathsep + os.environ.get("PATH", "")


def _now_text() -> str:
    return datetime.now().isoformat(timespec="milliseconds")


def _save_xml(raw_xml: str | None, log_dir: Path) -> Path | None:
    if not raw_xml:
        return None
    log_dir.mkdir(parents=True, exist_ok=True)
    name = datetime.now().strftime("ui_tree_%Y%m%d_%H%M%S_%f")[:-3]
    xml_path = log_dir / f"{name}.xml"
    xml_path.write_text(raw_xml, encoding="utf-8")
    return xml_path


def _should_save_xml(config: AppConfig, event: str | None) -> bool:
    mode = (config.save_xml_mode or "event").lower()
    if mode == "none":
        return False
    if mode == "all":
        return True
    return event in {"new_video", "not_home_feed", "dump_failed", "app_state_failed", "not_douyin_foreground", "error"}


def save_observe_xml(result: FeedObserveResult, config: AppConfig, event: str | None) -> FeedObserveResult:
    if result.xml_path or not result.raw_xml or not _should_save_xml(config, event):
        return result
    try:
        xml_path = _save_xml(result.raw_xml, config.log_dir / _safe_serial(result.serial))
        return replace(result, xml_path=xml_path)
    except Exception as exc:
        return replace(result, message=f"{result.message}; xml_save_failed={exc}")


def _device_ready(serial: str, config: AppConfig) -> tuple[bool, str | None, str]:
    if not find_adb(config.adb_path):
        return False, "adb_not_found", f"serial={serial} adb not found"
    timeout = min(config.default_timeout_seconds, int(config.per_device_timeout_seconds))
    devices, result = list_devices(timeout=timeout, adb_path=config.adb_path)
    if not result.ok:
        return False, "adb_command_failed", f"serial={serial} adb devices failed: {result.message}"
    for device in devices:
        if device.serial != serial:
            continue
        if device.state == "device":
            return True, None, "device online"
        if device.state == "unauthorized":
            return False, "device_unauthorized", f"serial={serial} unauthorized"
        if device.state == "offline":
            return False, "device_offline", f"serial={serial} offline"
        return False, "adb_command_failed", f"serial={serial} unexpected adb state={device.state}"
    return False, "device_missing", f"serial={serial} missing from adb devices"


def _run_with_timeout(func, timeout_seconds: float) -> Any:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(func)
    timed_out = False
    try:
        return future.result(timeout=timeout_seconds)
    except TimeoutError:
        timed_out = True
        future.cancel()
        raise
    finally:
        # A running RPC cannot be cancelled by Future.cancel(). On timeout the
        # observation Agent process remains the hard isolation boundary.
        executor.shutdown(wait=not timed_out, cancel_futures=True)


def _connect_device(serial: str, config: AppConfig) -> object | None:
    _prepare_process_adb_path(config)
    try:
        import uiautomator2 as u2
    except ModuleNotFoundError:
        return None
    try:
        return _run_with_timeout(lambda: u2.connect(serial), config.per_device_timeout_seconds)
    except Exception:
        return None


def _dump_ui_tree(device: object, config: AppConfig, *, compressed: bool = False, max_depth: int | None = None, strategy_name: str | None = None):
    return _run_with_timeout(
        lambda: UITreeRecognizer(
            device, compressed=compressed, max_depth=max_depth, strategy_name=strategy_name,
        ).detect(),
        config.per_device_timeout_seconds,
    )


def _home_feed_flags(matches: dict[str, TargetMatch]) -> tuple[bool, bool, bool, bool]:
    all_found = all(matches.get(target) and matches[target].status == "FOUND" for target in TARGET_ORDER)
    has_low = any(matches.get(target) and matches[target].status == "LOW_CONFIDENCE" for target in TARGET_ORDER)
    has_ambiguous = any(matches.get(target) and matches[target].status == "AMBIGUOUS" for target in TARGET_ORDER)
    passed = all_found and not has_low and not has_ambiguous
    return all_found, has_low, has_ambiguous, passed


def normalize_signature_text(value: str | None) -> str:
    if not value:
        return ""
    text = re.sub(r"\s+", " ", value.strip())
    text = re.sub(r"\d+(?:\.\d+)?\s*(?:\u4e07|\u4ebf|w|W)?", "<NUM>", text)
    return text


def _is_button_node(node: FingerprintNode) -> bool:
    text = " ".join(value or "" for value in [node.text, node.content_desc, node.resource_id])
    return any(word in text for word in ("\u559c\u6b22", "\u70b9\u8d5e", "\u8bc4\u8bba", "\u6536\u85cf", "\u5206\u4eab", "\u6309\u94ae"))


def _stable_content_fields(nodes: list[FingerprintNode]) -> tuple[list[str], int]:
    fields: list[str] = []
    strong_count = 0
    for node in nodes:
        text = normalize_signature_text(" ".join(value or "" for value in [node.text, node.content_desc]))
        if not text or _is_button_node(node):
            continue
        if len(text) < 2:
            continue
        is_left_body = bool(node.center_ratio and node.center_ratio[0] < 0.78 and node.center_ratio[1] > 0.35)
        is_metadata = any(word in text for word in ("@", "#", "\u4f5c\u8005", "\u6635\u79f0", "\u97f3\u4e50", "\u539f\u58f0", "\u8bdd\u9898"))
        if is_left_body or is_metadata:
            field = f"content:{text}"
            if field not in fields:
                fields.append(field)
                strong_count += 1
    return fields[:20], strong_count


def _control_fields(matches: dict[str, TargetMatch]) -> list[str]:
    fields: list[str] = []
    for target in TARGET_ORDER:
        match = matches.get(target)
        if not match:
            continue
        fields.append(
            "|".join(
                [
                    "control",
                    target,
                    match.resource_id,
                    match.class_name,
                    normalize_signature_text(match.content_desc or match.text),
                ]
            )
        )
    return fields


def _stable_video_identity_fields(nodes: list[FingerprintNode]) -> list[str]:
    fields: list[str] = []
    for node in nodes:
        text = re.sub(r"\s+", " ", " ".join(value or "" for value in (node.text, node.content_desc)).strip())
        if not text or _is_button_node(node):
            continue
        resource_name = str(node.resource_id or "").rsplit("/", 1)[-1].lower()
        is_content_body = bool(node.center_ratio and node.center_ratio[0] < .80 and node.center_ratio[1] > .35)
        if not is_content_body:
            continue
        category = ""
        if resource_name in {"title", "author", "nickname", "user_name", "username"} or (text.startswith("@") and "subtitle" not in resource_name):
            category = "author"
        elif resource_name in {"desc", "description", "caption"}:
            category = "description"
        elif resource_name in {"music", "music_name", "sound", "sound_name"} or text.startswith(("音乐", "原声")):
            category = "music"
        if category:
            field = f"{category}:{text}"
            if field not in fields:
                fields.append(field)
    return fields[:8]


def build_video_signature(raw_xml: str | None, matches: dict[str, TargetMatch]) -> tuple[str | None, str | None, list[str], float, str | None]:
    if not raw_xml:
        return None, None, [], 0.0, None
    nodes = parse_ui_xml(raw_xml)
    content_fields, strong_count = _stable_content_fields(nodes)
    fields = content_fields + _control_fields(matches)
    if not fields:
        return None, None, [], 0.0, None
    payload = "\n".join(sorted(fields))
    full = hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()
    identity_fields = _stable_video_identity_fields(nodes)
    identity = hashlib.sha256("\n".join(sorted(identity_fields)).encode("utf-8", errors="replace")).hexdigest() if identity_fields else None
    if strong_count >= 3:
        confidence = 0.90
    elif strong_count >= 1:
        confidence = 0.70
    else:
        confidence = 0.35
    return full[:16], full, fields, confidence, identity


def _base_result(
    serial: str,
    timestamp: str,
    app_state: AppForegroundState | None = None,
    stop_reason: str | None = None,
    message: str = "",
) -> FeedObserveResult:
    page = PageClassification()
    if stop_reason == "not_douyin_foreground" and app_state:
        page = classify_page(None, app_state=app_state)
    return FeedObserveResult(
        serial=serial,
        timestamp=timestamp,
        app_state=app_state,
        package_name=app_state.package_name if app_state else None,
        activity_name=app_state.activity_name if app_state else None,
        is_douyin_foreground=app_state.is_douyin_foreground if app_state else False,
        foreground_known=app_state.is_foreground_known if app_state else False,
        stop_reason=stop_reason,
        message=message,
        page_type=page.page_type,
        page_type_reason=page.page_type_reason,
        is_supported_video_page=page.is_supported_video_page,
        is_transient_page=page.is_transient_page,
        matched_keywords=list(page.matched_keywords or []),
        key_text_samples=list(page.key_text_samples or []),
        home_feed_video_confidence=page.home_feed_video_confidence,
        live_room_confidence=page.live_room_confidence,
        ad_page_confidence=page.ad_page_confidence,
        classification_source=page.classification_source,
    )


def _stop_reason_for(app_state_failed: bool, not_douyin: bool, controls_passed: bool) -> str | None:
    if app_state_failed:
        return "app_state_failed"
    if not_douyin:
        return "not_douyin_foreground"
    if not controls_passed:
        return "not_home_feed"
    return None


def _stop_reason_for_page(app_state_failed: bool, not_douyin: bool, classification: PageClassification) -> str | None:
    if app_state_failed:
        return "app_state_failed"
    if not_douyin:
        return "not_douyin_foreground"
    if not classification.is_supported_video_page:
        return "not_home_feed"
    return None


def _is_fresh_douyin_app_state(state: AppForegroundState | None) -> bool:
    return bool(state and state.is_foreground_known and state.is_douyin_foreground)


def _timeout_app_state(serial: str, config: AppConfig, elapsed: float) -> AppForegroundState:
    return AppForegroundState(
        serial=serial,
        is_foreground_known=False,
        is_douyin_foreground=False,
        raw_source="timeout",
        raw_output="",
        error=f"app_state soft timeout after {config.app_state_timeout_seconds:.3f}s",
    )


def _get_app_state_fast(
    serial: str,
    config: AppConfig,
    device: object | None,
    force_refresh: bool = False,
    app_state_hint: AppForegroundState | None = None,
) -> tuple[AppForegroundState, float, str, bool, bool, bool]:
    """Return state, elapsed, source, timeout, cache_hit, skipped."""
    if not force_refresh and _is_fresh_douyin_app_state(app_state_hint):
        return app_state_hint, 0.0, "cached", False, True, False

    if not force_refresh and config.app_state_fast_path_enabled:
        skipped = AppForegroundState(
            serial=serial,
            is_foreground_known=False,
            is_douyin_foreground=False,
            raw_source="skipped",
            raw_output="",
            error="app_state skipped by XML-first fast path",
        )
        return skipped, 0.0, "skipped", False, False, True

    start = time.monotonic()
    try:
        state = _run_with_timeout(
            lambda: get_foreground_app_state(serial, config=config, device=device),
            config.app_state_timeout_seconds,
        )
        elapsed = time.monotonic() - start
        source = state.raw_source or "unknown"
        if state.is_foreground_known and state.is_douyin_foreground:
            _APP_STATE_CACHE[serial] = (time.monotonic(), state)
        else:
            _APP_STATE_CACHE.pop(serial, None)
        return state, elapsed, source, False, False, False
    except TimeoutError:
        elapsed = time.monotonic() - start
        return _timeout_app_state(serial, config, elapsed), elapsed, "timeout", True, False, False
    except Exception as exc:
        elapsed = time.monotonic() - start
        state = AppForegroundState(
            serial=serial,
            is_foreground_known=False,
            is_douyin_foreground=False,
            raw_source="error",
            raw_output="",
            error=f"app_state failed: {type(exc).__name__}: {exc}",
        )
        _APP_STATE_CACHE.pop(serial, None)
        return state, elapsed, "error", False, False, False


def _classify_without_app_state(raw_xml: str | None, matches: dict[str, TargetMatch] | None = None) -> PageClassification:
    snapshot = build_page_snapshot("unknown", raw_xml, matches or None)
    scores = score_page_snapshot(snapshot)
    return classify_page(raw_xml, matches=matches, snapshot=snapshot, anchor_scores=scores)


def _snapshot_summary(snapshot) -> dict[str, Any]:
    bottom_bounds = []
    if snapshot.feed_bottom_tab_present:
        for node in snapshot.nodes:
            label = " ".join(
                str(value or "")
                for value in (node.text, node.content_desc, node.resource_id, node.class_name)
            )
            if (
                node.center_ratio
                and node.center_ratio[1] >= .86
                and any(term in label for term in BOTTOM_TAB_TERMS)
            ):
                bounds = parse_bounds(node.bounds)
                if bounds:
                    bottom_bounds.append(bounds)
    bottom_navigation_bounds = (
        [
            min(bounds[0] for bounds in bottom_bounds),
            min(bounds[1] for bounds in bottom_bounds),
            max(bounds[2] for bounds in bottom_bounds),
            max(bounds[3] for bounds in bottom_bounds),
        ]
        if bottom_bounds
        else []
    )
    return {
        "raw_xml_hash": snapshot.raw_xml_hash,
        "node_count": snapshot.node_count,
        "clickable_count": snapshot.clickable_count,
        "text_count": snapshot.text_count,
        "content_desc_count": snapshot.content_desc_count,
        "package_distribution": dict(snapshot.package_distribution),
        "douyin_node_ratio": snapshot.douyin_node_ratio,
        "system_overlay_node_ratio": snapshot.system_overlay_node_ratio,
        "bottom_navigation_bounds": bottom_navigation_bounds,
    }


def action_fast_observation_safety(result: FeedObserveResult) -> tuple[bool, str]:
    if result.page_type not in ACTION_FAST_FEED_FAMILY:
        return False, "page_type_mismatch"
    if not result.is_home_feed or not result.is_supported_video_page:
        return False, "not_standard_home_feed"
    if not result.page_policy_allow_dwell or not result.page_policy_allow_scroll:
        return False, "page_policy_blocked"
    if result.overlay_detected or result.foreground_uncertain or result.classification_suspect:
        return False, "unsafe_foreground_or_classification"
    if result.ambiguous_home_feed or result.live_preview_in_feed:
        return False, "non_standard_feed_variant"
    if not result.video_identity_signature or not result.video_signature_full:
        return False, "stable_identity_missing"
    summary = result.page_snapshot_summary or {}
    packages = summary.get("package_distribution") or {}
    if not any(str(name) in DOUYIN_PACKAGES and int(count or 0) > 0 for name, count in packages.items()):
        return False, "douyin_package_nodes_missing"
    if int(summary.get("node_count") or 0) < 4:
        return False, "node_coverage_too_low"
    raw_xml = str(result.raw_xml or "")
    if not any(re.search(rf"\bpackage=[\"']{re.escape(package)}[\"']", raw_xml) for package in DOUYIN_PACKAGES):
        return False, "package_attribute_missing"
    if float(result.video_signature_confidence or 0.0) < .70:
        return False, "signature_confidence_low"
    return True, ""


def compare_action_hierarchy_parity(reference: FeedObserveResult, candidate: FeedObserveResult) -> tuple[bool, str]:
    """Allow compressed action confirmation only after same-session Full parity."""
    safe, reason = action_fast_observation_safety(reference)
    if not safe:
        return False, f"reference_{reason}"
    safe, reason = action_fast_observation_safety(candidate)
    if not safe:
        return False, reason
    if (
        reference.page_type not in ACTION_FAST_FEED_FAMILY
        or candidate.page_type not in ACTION_FAST_FEED_FAMILY
    ):
        return False, "page_family_mismatch"
    if candidate.video_identity_signature != reference.video_identity_signature:
        return False, "stable_identity_mismatch"
    if candidate.video_signature_full != reference.video_signature_full:
        return False, "full_signature_mismatch"
    if set(reference.signature_fields or ()) - set(candidate.signature_fields or ()):
        return False, "signature_fields_missing"
    required_controls = {name for name, match in (reference.matches or {}).items() if getattr(match, "status", "") == "FOUND"}
    if any(getattr((candidate.matches or {}).get(name), "status", "") != "FOUND" for name in required_controls):
        return False, "core_control_missing"
    summary = candidate.page_snapshot_summary or {}
    reference_nodes = int((reference.page_snapshot_summary or {}).get("node_count") or 0)
    candidate_nodes = int(summary.get("node_count") or 0)
    if candidate_nodes < max(4, reference_nodes // 2):
        return False, "node_coverage_too_low"
    return True, ""


def evaluate_action_hierarchy_candidate(
    reference: FeedObserveResult,
    candidate: FeedObserveResult,
    *,
    minimum_improvement_ms: int = 30,
    maximum_ratio: float = .85,
) -> tuple[bool, str, dict[str, float | int]]:
    """Require both full safety parity and measured dump improvement."""
    baseline_ms = max(0, int(round(float(reference.dump_elapsed_seconds or 0) * 1000)))
    candidate_ms = max(0, int(round(float(candidate.dump_elapsed_seconds or 0) * 1000)))
    improvement_ms = baseline_ms - candidate_ms
    improvement_ratio = (improvement_ms / baseline_ms) if baseline_ms else 0.0
    timing: dict[str, float | int] = {
        "baseline_dump_ms": baseline_ms,
        "candidate_dump_ms": candidate_ms,
        "improvement_ms": improvement_ms,
        "improvement_ratio": round(improvement_ratio, 4),
    }
    parity, reason = compare_action_hierarchy_parity(reference, candidate)
    if not parity:
        return False, reason, timing
    if baseline_ms <= 0 or candidate_ms <= 0:
        return False, "candidate_timing_missing", timing
    faster = candidate_ms <= baseline_ms - max(1, int(minimum_improvement_ms)) or candidate_ms <= baseline_ms * float(maximum_ratio)
    return (True, "", timing) if faster else (False, "candidate_not_faster", timing)

def observe_home_feed_once(
    serial: str,
    config: AppConfig | None = None,
    device: object | None = None,
    check_online: bool = True,
    force_app_state_check: bool = False,
    app_state_hint: AppForegroundState | None = None,
    stage_callback: Callable[[str, dict[str, object]], None] | None = None,
    reuse_fresh_app_state_hint: bool = False,
    hierarchy_compressed: bool = False,
    hierarchy_max_depth: int | None = None,
    hierarchy_strategy: str | None = None,
) -> FeedObserveResult:
    config = config or load_config()
    timestamp = _now_text()
    observe_start = time.monotonic()
    app_state = app_state_hint if _is_fresh_douyin_app_state(app_state_hint) else None
    app_elapsed = 0.0
    app_source = "cached" if app_state else "not_checked"
    app_timeout = False
    app_cache_hit = bool(app_state)
    app_skipped = False
    app_force_check = bool(force_app_state_check)

    def emit(stage: str, **details: object) -> None:
        if stage_callback is None:
            return
        try:
            stage_callback(stage, details)
        except Exception:
            pass

    def finish(result: FeedObserveResult, event: str | None = None) -> FeedObserveResult:
        return save_observe_xml(result, config, event) if event else result

    try:
        if check_online:
            ready, device_stop_reason, device_message = _device_ready(serial, config)
            if not ready:
                _APP_STATE_CACHE.pop(serial, None)
                return replace(
                    _base_result(serial, timestamp, stop_reason=device_stop_reason, message=device_message),
                    observe_elapsed_seconds=time.monotonic() - observe_start,
                    timeout_stage=device_stop_reason,
                    app_state_source="not_checked",
                    current_result_present=True,
                    result_source="current_round",
                )

        active_device = device or _connect_device(serial, config)
        if active_device is None:
            return replace(
                _base_result(serial, timestamp, app_state=app_state, stop_reason="dump_failed", message=f"serial={serial} uiautomator2 connect failed"),
                app_state_elapsed_seconds=app_elapsed,
                observe_elapsed_seconds=time.monotonic() - observe_start,
                app_state_source=app_source,
                app_state_cache_hit=app_cache_hit,
                app_state_force_check=app_force_check,
                current_result_present=True,
                result_source="current_round",
            )

        try:
            dump_start = time.monotonic()
            emit("hierarchy_dump_started", started_monotonic=dump_start)
            tree_result = _dump_ui_tree(
                active_device, config, compressed=hierarchy_compressed,
                max_depth=hierarchy_max_depth, strategy_name=hierarchy_strategy,
            )
            dump_elapsed = time.monotonic() - dump_start
            emit(
                "hierarchy_dump_complete",
                elapsed_ms=int(dump_elapsed * 1000),
                xml_character_count=len(tree_result.raw_xml or ""),
                xml_node_count=int(tree_result.summary.total_nodes),
                hierarchy_rpc_ms=int(tree_result.hierarchy_rpc_ms),
                hierarchy_xml_receive_ms=int(tree_result.hierarchy_xml_receive_ms),
                hierarchy_local_parse_ms=int(tree_result.hierarchy_local_parse_ms),
                hierarchy_summary_ms=int(tree_result.hierarchy_summary_ms),
                hierarchy_total_ms=int(tree_result.hierarchy_total_ms),
                hierarchy_strategy=tree_result.hierarchy_strategy,
                hierarchy_compressed=tree_result.hierarchy_compressed,
                hierarchy_max_depth=tree_result.hierarchy_max_depth,
            )
        except TimeoutError:
            return finish(
                replace(
                    _base_result(serial, timestamp, app_state=app_state, stop_reason="dump_failed", message=f"serial={serial} dump_hierarchy timeout"),
                    app_state_elapsed_seconds=app_elapsed,
                    dump_elapsed_seconds=time.monotonic() - dump_start if 'dump_start' in locals() else 0.0,
                    observe_elapsed_seconds=time.monotonic() - observe_start,
                    app_state_source=app_source,
                    app_state_cache_hit=app_cache_hit,
                    app_state_force_check=app_force_check,
                    timeout_stage="hierarchy_dump",
                    current_result_present=True,
                    result_source="current_round",
                    hierarchy_total_ms=int((time.monotonic() - dump_start) * 1000),
                    hierarchy_strategy=hierarchy_strategy or ("compressed" if hierarchy_compressed else "uncompressed"),
                    hierarchy_compressed=hierarchy_compressed,
                    hierarchy_max_depth=hierarchy_max_depth,
                ),
                "dump_failed",
            )
        except Exception as exc:
            return finish(
                replace(
                    _base_result(serial, timestamp, app_state=app_state, stop_reason="dump_failed", message=f"serial={serial} dump_hierarchy failed: {exc}"),
                    app_state_elapsed_seconds=app_elapsed,
                    observe_elapsed_seconds=time.monotonic() - observe_start,
                    app_state_source=app_source,
                    app_state_cache_hit=app_cache_hit,
                    app_state_force_check=app_force_check,
                    current_result_present=True,
                    result_source="current_round",
                ),
                "dump_failed",
            )

        xml_path = _save_xml(tree_result.raw_xml, config.log_dir / _safe_serial(serial)) if config.save_xml_mode == "all" else None
        if not tree_result.available or not tree_result.raw_xml:
            parse_start = time.monotonic()
            emit("page_parse_started", started_monotonic=parse_start)
            emit("page_parse_complete", elapsed_ms=int((time.monotonic() - parse_start) * 1000), xml_node_count=int(tree_result.summary.total_nodes))
            classify_start = time.monotonic()
            emit("page_classify_started", started_monotonic=classify_start)
            classification = _classify_without_app_state(tree_result.raw_xml)
            force_app_state = bool(config.app_state_force_check_on_abnormal_page)
            app_state, app_elapsed, app_source, app_timeout, app_cache_hit, app_skipped = _get_app_state_fast(
                serial,
                config,
                active_device,
                force_refresh=force_app_state,
                app_state_hint=app_state_hint,
            )
            app_force_check = force_app_state
            if app_state.is_foreground_known and not app_state.is_douyin_foreground:
                classification = classify_page(tree_result.raw_xml, app_state=app_state)
                stop_reason = "not_douyin_foreground"
                message = f"serial={serial} foreground package is not in douyin allowlist"
                event = "not_douyin_foreground"
            else:
                stop_reason = "dump_failed"
                message = f"serial={serial} {tree_result.reason}"
                event = "dump_failed"
            result = FeedObserveResult(
                serial=serial,
                timestamp=timestamp,
                xml_path=xml_path,
                app_state=app_state,
                package_name=app_state.package_name,
                activity_name=app_state.activity_name,
                is_douyin_foreground=app_state.is_douyin_foreground,
                foreground_known=app_state.is_foreground_known,
                stop_reason=stop_reason,
                message=message,
                raw_xml=tree_result.raw_xml,
                app_state_elapsed_seconds=app_elapsed,
                dump_elapsed_seconds=dump_elapsed,
                observe_elapsed_seconds=time.monotonic() - observe_start,
                page_type=classification.page_type,
                page_type_reason=classification.page_type_reason,
                is_supported_video_page=classification.is_supported_video_page,
                is_transient_page=classification.is_transient_page,
                parse_elapsed_seconds=classification.parse_elapsed_seconds,
                classify_elapsed_seconds=classification.classify_elapsed_seconds,
                timeout_stage="app_state_soft_timeout" if app_timeout else None,
                app_state_source=app_source,
                app_state_timeout=app_timeout,
                app_state_skipped=app_skipped,
                app_state_cache_hit=app_cache_hit,
                app_state_force_check=app_force_check,
                current_result_present=True,
                result_source="current_round",
                matched_keywords=list(classification.matched_keywords or []),
                key_text_samples=list(classification.key_text_samples or []),
                home_feed_video_confidence=classification.home_feed_video_confidence,
                live_room_confidence=classification.live_room_confidence,
                ad_page_confidence=classification.ad_page_confidence,
                classification_source=classification.classification_source,
                hierarchy_rpc_ms=int(getattr(tree_result, "hierarchy_rpc_ms", 0)),
                hierarchy_xml_receive_ms=int(getattr(tree_result, "hierarchy_xml_receive_ms", 0)),
                hierarchy_local_parse_ms=int(getattr(tree_result, "hierarchy_local_parse_ms", 0)),
                hierarchy_summary_ms=int(getattr(tree_result, "hierarchy_summary_ms", 0)),
                hierarchy_total_ms=int(getattr(tree_result, "hierarchy_total_ms", 0)),
                hierarchy_strategy=str(getattr(tree_result, "hierarchy_strategy", "uncompressed")),
                hierarchy_compressed=bool(getattr(tree_result, "hierarchy_compressed", False)),
                hierarchy_max_depth=getattr(tree_result, "hierarchy_max_depth", None),
            )
            emit(
                "page_classify_complete",
                elapsed_ms=int((time.monotonic() - classify_start) * 1000),
                classification_result=classification.page_type,
                classification_confidence=float(classification.confidence),
            )
            return finish(result, event)

        parse_start = time.monotonic()
        emit("page_parse_started", started_monotonic=parse_start)
        matches = match_home_feed_controls(tree_result.raw_xml)
        all_found, has_low, has_ambiguous, controls_passed = _home_feed_flags(matches)
        signature, signature_full, signature_fields, signature_confidence, video_identity_signature = build_video_signature(tree_result.raw_xml, matches)
        initial_snapshot = build_page_snapshot(serial, tree_result.raw_xml, matches, app_state, signature)
        emit("page_parse_complete", elapsed_ms=int((time.monotonic() - parse_start) * 1000), xml_node_count=int(initial_snapshot.node_count))
        classify_start = time.monotonic()
        emit("page_classify_started", started_monotonic=classify_start)
        initial_scores = score_page_snapshot(initial_snapshot, scoring_config=config.page_scoring, serial=serial)
        classification = classify_page(tree_result.raw_xml, matches=matches, snapshot=initial_snapshot, anchor_scores=initial_scores, scoring_config=config.page_scoring)
        is_standard_home = bool(controls_passed and classification.is_supported_video_page)

        should_check_app_state = bool(force_app_state_check)
        if not config.app_state_fast_path_enabled:
            should_check_app_state = True
        if not is_standard_home and config.app_state_force_check_on_abnormal_page and not (reuse_fresh_app_state_hint and _is_fresh_douyin_app_state(app_state_hint)):
            should_check_app_state = True
        if is_standard_home and config.app_state_skip_on_home_feed_all_found and not should_check_app_state:
            if app_state is not None:
                app_source = "cached"
                app_cache_hit = True
            else:
                app_state, app_elapsed, app_source, app_timeout, app_cache_hit, app_skipped = _get_app_state_fast(
                    serial,
                    config,
                    active_device,
                    force_refresh=False,
                    app_state_hint=app_state_hint,
                )
        else:
            app_state, app_elapsed, app_source, app_timeout, app_cache_hit, app_skipped = _get_app_state_fast(
                serial,
                config,
                active_device,
                force_refresh=should_check_app_state,
                app_state_hint=app_state_hint,
            )
            app_force_check = should_check_app_state

        final_snapshot = build_page_snapshot(serial, tree_result.raw_xml, matches, app_state, signature)
        force_dumpsys = bool(app_state and app_state.is_foreground_known and not app_state.is_douyin_foreground) or bool(should_check_app_state and not is_standard_home)
        foreground_evidence = verify_foreground(serial, config, app_state, final_snapshot, force_dumpsys=force_dumpsys)
        final_scores = score_page_snapshot(final_snapshot, foreground_evidence, config.page_scoring, serial=serial)
        classification = classify_page(
            tree_result.raw_xml,
            matches=matches,
            app_state=app_state,
            snapshot=final_snapshot,
            anchor_scores=final_scores,
            foreground_evidence=foreground_evidence,
            scoring_config=config.page_scoring,
        )
        business_extract_started = time.monotonic()
        extracted_fields = extract_video_fields(
            final_snapshot,
            video_signature=signature,
            video_identity_signature=video_identity_signature,
            video_identity_confidence=signature_confidence,
        )
        business_extract_ms = int((time.monotonic() - business_extract_started) * 1000)
        extracted_fields_summary = extracted_fields.to_dict()
        extracted_fields_summary["business_extract_execution_ms"] = business_extract_ms
        comment_match = matches.get("comment_button")
        comment_raw = int(comment_match.raw_candidates_count or 0) if comment_match else 0

        app_state_failed = bool(
            app_state
            and not app_state.is_foreground_known
            and not app_timeout
            and not app_skipped
            and app_source not in {"not_checked", "cached"}
        )
        not_douyin = foreground_evidence.final_foreground_status == "not_douyin_foreground"
        if is_standard_home and (app_timeout or app_skipped or app_source in {"not_checked", "cached"}):
            app_state_failed = False
        if foreground_evidence.final_foreground_status in {"overlay_on_douyin", "foreground_uncertain"} and classification.is_supported_video_page:
            not_douyin = False
            app_state_failed = False
        policy = decide_page_policy(
            classification.page_type,
            score=classification.confidence,
            reason=classification.page_type_reason,
        )
        stop_reason = _stop_reason_for_page(app_state_failed, not_douyin, classification)
        if stop_reason is None and policy.stop_current_device:
            stop_reason = "not_douyin_foreground" if classification.page_type == PageKind.NOT_DOUYIN_FOREGROUND.value else "not_home_feed"
        is_home_feed = stop_reason is None and policy.allow_scroll
        result = FeedObserveResult(
            serial=serial,
            timestamp=timestamp,
            xml_path=xml_path,
            is_home_feed=is_home_feed,
            matches=matches,
            all_found=all_found,
            has_low_confidence=has_low,
            has_ambiguous=has_ambiguous,
            passed=is_home_feed and (controls_passed or classification.is_supported_video_page),
            comment_raw_candidates_count=comment_raw,
            app_state=app_state,
            package_name=app_state.package_name if app_state else None,
            activity_name=app_state.activity_name if app_state else None,
            is_douyin_foreground=app_state.is_douyin_foreground if app_state else False,
            foreground_known=app_state.is_foreground_known if app_state else False,
            signature_fields=signature_fields,
            video_signature=signature,
            video_signature_full=signature_full,
            video_identity_signature=video_identity_signature,
            video_signature_confidence=signature_confidence,
            stop_reason=stop_reason,
            message="home_feed" if is_home_feed else f"serial={serial} stop_reason={stop_reason}",
            raw_xml=tree_result.raw_xml,
            app_state_elapsed_seconds=app_elapsed,
            dump_elapsed_seconds=dump_elapsed,
            observe_elapsed_seconds=time.monotonic() - observe_start,
            page_type=classification.page_type,
            page_type_reason=classification.page_type_reason,
            is_supported_video_page=classification.is_supported_video_page,
            is_transient_page=classification.is_transient_page,
            parse_elapsed_seconds=classification.parse_elapsed_seconds,
            classify_elapsed_seconds=classification.classify_elapsed_seconds,
            timeout_stage="app_state_soft_timeout" if app_timeout else None,
            app_state_source=app_source,
            app_state_timeout=app_timeout,
            app_state_skipped=app_skipped,
            app_state_cache_hit=app_cache_hit,
            app_state_force_check=app_force_check,
            current_result_present=True,
            result_source="current_round",
            matched_keywords=list(classification.matched_keywords or []),
            key_text_samples=list(classification.key_text_samples or []),
            home_feed_video_confidence=classification.home_feed_video_confidence,
            live_room_confidence=classification.live_room_confidence,
            ad_page_confidence=classification.ad_page_confidence,
            classification_source=classification.classification_source,
            page_snapshot_summary=_snapshot_summary(final_snapshot),
            home_feed_score=final_scores.home_feed_score,
            live_room_score=final_scores.live_room_score,
            ad_page_score=final_scores.ad_page_score,
            right_action_rail_score=final_scores.right_action_rail_score,
            top_nav_score=final_scores.top_nav_score,
            bottom_tab_score=final_scores.bottom_tab_score,
            content_area_score=final_scores.content_area_score,
            feed_top_nav_score=final_scores.feed_top_nav_score,
            feed_bottom_tab_score=final_scores.feed_bottom_tab_score,
            feed_skeleton_score=final_scores.feed_skeleton_score,
            live_preview_score=final_scores.live_preview_score,
            true_live_room_score=final_scores.true_live_room_score,
            feed_top_nav_present=final_snapshot.feed_top_nav_present,
            feed_bottom_tab_present=final_snapshot.feed_bottom_tab_present,
            feed_skeleton_present=final_snapshot.feed_skeleton_present,
            live_preview_markers=list(final_snapshot.live_preview_markers),
            live_room_strong_markers=list(final_snapshot.live_room_strong_markers),
            controls_found_count=final_snapshot.controls_found_count,
            controls_ambiguous_count=final_snapshot.controls_ambiguous_count,
            controls_low_confidence_count=final_snapshot.controls_low_confidence_count,
            home_feed_degraded=classification.home_feed_degraded,
            ambiguous_home_feed=classification.ambiguous_home_feed,
            live_preview_in_feed=classification.live_preview_in_feed,
            foreground_evidence=foreground_evidence.to_dict(),
            overlay_detected=foreground_evidence.overlay_package_detected,
            foreground_uncertain=foreground_evidence.final_foreground_status == "foreground_uncertain",
            classification_suspect=classification.classification_suspect,
            suspect_reason=classification.suspect_reason,
            page_evidence=dict(final_scores.page_evidence),
            extracted_fields_summary=extracted_fields_summary,
            right_rail_disambiguation=dict(final_snapshot.right_rail_disambiguation),
            page_policy_decision=policy.decision,
            page_policy_reason=policy.reason,
            page_policy_severity=policy.severity,
            page_policy_allow_dwell=policy.allow_dwell,
            page_policy_allow_scroll=policy.allow_scroll,
            page_policy_warning_only=policy.warning_only,
            page_policy_stop_current_device=policy.stop_current_device,
            page_policy_allow_business_action=policy.allow_business_action,
            page_policy_allow_enter_live=policy.allow_enter_live,
            feed_item_changed="unknown",
            feed_item_changed_reason="not_implemented_yet",
            hierarchy_rpc_ms=int(getattr(tree_result, "hierarchy_rpc_ms", 0)),
            hierarchy_xml_receive_ms=int(getattr(tree_result, "hierarchy_xml_receive_ms", 0)),
            hierarchy_local_parse_ms=int(getattr(tree_result, "hierarchy_local_parse_ms", 0)),
            hierarchy_summary_ms=int(getattr(tree_result, "hierarchy_summary_ms", 0)),
            hierarchy_total_ms=int(getattr(tree_result, "hierarchy_total_ms", 0)),
            hierarchy_strategy=str(getattr(tree_result, "hierarchy_strategy", "uncompressed")),
            hierarchy_compressed=bool(getattr(tree_result, "hierarchy_compressed", False)),
            hierarchy_max_depth=getattr(tree_result, "hierarchy_max_depth", None),
        )
        emit(
            "page_classify_complete",
            elapsed_ms=int((time.monotonic() - classify_start) * 1000),
            classification_result=classification.page_type,
            classification_confidence=float(classification.confidence),
        )
        return finish(result, stop_reason)
    except Exception as exc:
        _APP_STATE_CACHE.pop(serial, None)
        result = replace(
            _base_result(serial, timestamp, stop_reason="error", message=f"serial={serial} observe error: {type(exc).__name__}: {exc}"),
            observe_elapsed_seconds=time.monotonic() - observe_start,
            app_state_source="error",
            current_result_present=True,
            result_source="current_round",
        )
        return finish(result, "error")


_video_signature = build_video_signature
