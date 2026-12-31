from __future__ import annotations

from dataclasses import dataclass
from typing import Any


FEED_PAGE_TYPES = {
    "home_feed",
    "home_feed_degraded",
    "home_feed_video",
    "home_feed_video_degraded",
}
LIVE_PREVIEW_PAGE_TYPES = {"live_preview_in_feed"}
SOFT_WARNING_PAGE_TYPES = {"ambiguous_search_page"}
CONFIRMED_ABNORMAL_PAGE_TYPES = {
    "search_page",
    "profile_page",
    "comment_panel",
    "true_live_room",
    "live_room",
    "live_room_internal",
    "login_page",
    "captcha_page",
    "permission_popup",
    "blank_or_loading_page",
    "loading_or_blank",
}
UNKNOWN_WARNING_PAGE_TYPES = {"unknown", "unknown_page"}
HIGH_RISK_UNKNOWN_PAGE_TYPES = {"unknown_high_risk"}
AMBIGUOUS_SEARCH_STOP_THRESHOLD = 2
UNKNOWN_WARNING_STOP_THRESHOLD = 3
FEED_SCROLL_READY_PAGE_TYPES = (
    FEED_PAGE_TYPES
    | LIVE_PREVIEW_PAGE_TYPES
    | SOFT_WARNING_PAGE_TYPES
    | UNKNOWN_WARNING_PAGE_TYPES
)
FEED_SCROLL_SAFETY_BLOCKLIST = CONFIRMED_ABNORMAL_PAGE_TYPES | HIGH_RISK_UNKNOWN_PAGE_TYPES | {"not_douyin_foreground"}
COUNTER_PAGE_TYPES = SOFT_WARNING_PAGE_TYPES | UNKNOWN_WARNING_PAGE_TYPES
COUNTER_RESET_PAGE_TYPES = FEED_PAGE_TYPES | LIVE_PREVIEW_PAGE_TYPES
OFFLINE_DEVICE_STATUSES = {"offline", "unauthorized", "missing", "disconnected"}
FEED_ONLY_SCROLLABLE_PAGE_TYPES = frozenset({"feed", "live_preview_in_feed"})


def is_feed_only_scrollable_page(
    page_type: str | None,
    *,
    allow_dwell: bool = True,
    allow_scroll: bool = True,
) -> bool:
    return bool(
        page_type in FEED_ONLY_SCROLLABLE_PAGE_TYPES
        and allow_dwell
        and allow_scroll
    )


@dataclass(frozen=True)
class PagePolicyDecision:
    decision: str
    page_type: str
    severity: str
    reason: str
    allow_dwell: bool
    allow_scroll: bool
    allow_business_action: bool = False
    allow_enter_live: bool = False
    stop_current_device: bool = False
    warning_only: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "decision": self.decision,
            "page_type": self.page_type,
            "severity": self.severity,
            "reason": self.reason,
            "allow_dwell": self.allow_dwell,
            "allow_scroll": self.allow_scroll,
            "allow_business_action": self.allow_business_action,
            "allow_enter_live": self.allow_enter_live,
            "stop_current_device": self.stop_current_device,
            "warning_only": self.warning_only,
        }


@dataclass(frozen=True)
class DeviceReadiness:
    serial: str
    ready: bool
    reason: str
    page_type: str
    policy_decision: str
    foreground_ok: bool


def analyze_feed_scroll_ready_page_types(config_ready_types: list[str] | set[str] | None = None) -> dict[str, Any]:
    used_default = not config_ready_types
    configured = set(config_ready_types or FEED_SCROLL_READY_PAGE_TYPES)
    effective = (configured & FEED_SCROLL_READY_PAGE_TYPES) - FEED_SCROLL_SAFETY_BLOCKLIST
    blocked = configured & FEED_SCROLL_SAFETY_BLOCKLIST
    known = FEED_SCROLL_READY_PAGE_TYPES | FEED_SCROLL_SAFETY_BLOCKLIST
    unknown = configured - known
    return {
        "effective_types": sorted(effective),
        "rejected_types": sorted(blocked | unknown),
        "blocked_types": sorted(blocked),
        "unknown_types": sorted(unknown),
        "used_default": used_default,
    }


def get_feed_scroll_ready_page_types(config_ready_types: list[str] | set[str] | None = None) -> set[str]:
    return set(analyze_feed_scroll_ready_page_types(config_ready_types)["effective_types"])


def can_execute_business_action(policy_decision: PagePolicyDecision, action_name: str | None = None) -> bool:
    if policy_decision.stop_current_device or policy_decision.warning_only:
        return False
    if action_name == "enter_live" and not policy_decision.allow_enter_live:
        return False
    return bool(policy_decision.allow_business_action)


def select_ready_devices_with_rotation(
    ready_devices: list[str],
    max_parallel_devices: int | None,
    selection_offset: int = 0,
) -> tuple[list[str], int]:
    if not max_parallel_devices or max_parallel_devices <= 0 or max_parallel_devices >= len(ready_devices):
        return list(ready_devices), 0
    offset = int(selection_offset or 0) % len(ready_devices)
    selected = (ready_devices[offset:] + ready_devices[:offset])[: int(max_parallel_devices)]
    next_offset = (offset + len(selected)) % len(ready_devices)
    return selected, next_offset


def update_page_counters_by_serial(
    previous_counters: dict[str, dict[str, int]] | None,
    observations: list[dict[str, Any]],
    *,
    observations_are_full_snapshot: bool = True,
) -> tuple[dict[str, dict[str, int]], list[dict[str, Any]]]:
    previous = {str(serial): dict(counters) for serial, counters in (previous_counters or {}).items()}
    next_counters: dict[str, dict[str, int]] = {} if observations_are_full_snapshot else dict(previous)
    events: list[dict[str, Any]] = []
    seen_serials: set[str] = set()

    for item in observations:
        serial = str(item.get("serial") or "").strip()
        if not serial:
            continue
        seen_serials.add(serial)
        page_type = str(item.get("page_type") or "unknown")
        status = str(item.get("device_status") or item.get("status") or "").strip().lower()
        adb_online = bool(item.get("adb_online", True))
        timed_out = bool(item.get("timed_out", False))
        isolated = bool(item.get("isolated", False))

        reset_reason = ""
        if not adb_online or status in OFFLINE_DEVICE_STATUSES:
            reset_reason = status or "adb_not_online"
        elif "foreground_ok" not in item:
            reset_reason = "missing_foreground_ok"
        elif not bool(item.get("foreground_ok")):
            reset_reason = "foreground_not_ok"
        elif timed_out:
            reset_reason = "observe_timeout"
        elif isolated:
            reset_reason = "device_isolated"

        if reset_reason:
            next_counters.pop(serial, None)
            if serial in previous:
                events.append({"serial": serial, "event": "reset", "reason": reset_reason})
            continue

        if page_type in COUNTER_PAGE_TYPES:
            count = int(previous.get(serial, {}).get(page_type, 0)) + 1
            next_counters[serial] = {page_type: count}
            events.append({"serial": serial, "event": "increment", "page_type": page_type, "count": count})
            continue

        if page_type in COUNTER_RESET_PAGE_TYPES and serial in previous:
            next_counters.pop(serial, None)
            events.append({"serial": serial, "event": "reset", "page_type": page_type, "reason": "ready_page"})
            continue

        next_counters.pop(serial, None)

    if observations_are_full_snapshot:
        for serial in sorted(set(previous) - seen_serials):
            events.append({"serial": serial, "event": "reset", "reason": "missing_observation"})

    return next_counters, events


def decide_page_policy(
    page_type: str | None,
    score: float | None = None,
    reason: str | None = None,
    counters: dict[str, int] | None = None,
) -> PagePolicyDecision:
    current = page_type or "unknown"
    counters = counters or {}
    if current == "not_douyin_foreground":
        return PagePolicyDecision(
            "STOP_CURRENT_DEVICE",
            current,
            "hard",
            "foreground_not_douyin",
            False,
            False,
            stop_current_device=True,
        )
    if current in FEED_PAGE_TYPES:
        return PagePolicyDecision(
            "DWELL_FEED",
            current,
            "normal",
            reason or "feed_page_allowed",
            True,
            True,
        )
    if current in LIVE_PREVIEW_PAGE_TYPES:
        return PagePolicyDecision(
            "DWELL_LIVE_PREVIEW",
            current,
            "warning",
            "feed_live_preview_allowed",
            True,
            True,
            warning_only=True,
        )
    if current in SOFT_WARNING_PAGE_TYPES:
        count = int(counters.get(current, 1))
        if count >= AMBIGUOUS_SEARCH_STOP_THRESHOLD:
            return PagePolicyDecision(
                "STOP_CURRENT_DEVICE",
                current,
                "hard",
                "ambiguous_search_page_repeated",
                False,
                False,
                stop_current_device=True,
            )
        return PagePolicyDecision(
            "SOFT_WARNING",
            current,
            "warning",
            "ambiguous_search_page_observe",
            True,
            True,
            warning_only=True,
        )
    if current in UNKNOWN_WARNING_PAGE_TYPES:
        count = int(counters.get(current, 1))
        if count >= UNKNOWN_WARNING_STOP_THRESHOLD:
            return PagePolicyDecision(
                "STOP_CURRENT_DEVICE",
                current,
                "hard",
                "unknown_repeated",
                False,
                False,
                stop_current_device=True,
            )
        return PagePolicyDecision(
            "SOFT_WARNING",
            current,
            "warning",
            "unknown_policy_warning",
            True,
            True,
            warning_only=True,
        )
    if current in HIGH_RISK_UNKNOWN_PAGE_TYPES:
        return PagePolicyDecision(
            "STOP_CURRENT_DEVICE",
            current,
            "hard",
            "high_risk_unknown",
            False,
            False,
            stop_current_device=True,
        )
    if current in CONFIRMED_ABNORMAL_PAGE_TYPES:
        return PagePolicyDecision(
            "STOP_CURRENT_DEVICE",
            current,
            "hard",
            "confirmed_abnormal_page",
            False,
            False,
            stop_current_device=True,
        )
    return PagePolicyDecision(
        "SOFT_WARNING",
        current,
        "warning",
        "unknown_policy_warning",
        True,
        True,
        warning_only=True,
    )


def evaluate_device_readiness(
    serial: str,
    page_type: str | None,
    *,
    foreground_ok: bool,
    adb_online: bool = True,
    isolated: bool = False,
    timed_out: bool = False,
    counters: dict[str, int] | None = None,
    feed_scroll_ready_page_types: list[str] | set[str] | None = None,
) -> DeviceReadiness:
    if not adb_online:
        return DeviceReadiness(serial, False, "adb_not_online", page_type or "unknown", "EXCLUDED", foreground_ok)
    if isolated:
        return DeviceReadiness(serial, False, "device_isolated", page_type or "unknown", "EXCLUDED", foreground_ok)
    if timed_out:
        return DeviceReadiness(serial, False, "observe_timeout", page_type or "unknown", "EXCLUDED", foreground_ok)
    if not foreground_ok:
        return DeviceReadiness(serial, False, "not_douyin_foreground", page_type or "unknown", "EXCLUDED", foreground_ok)
    policy = decide_page_policy(page_type, counters=counters)
    ready_page_types = get_feed_scroll_ready_page_types(feed_scroll_ready_page_types)
    if (
        not policy.allow_scroll
        or policy.stop_current_device
        or policy.page_type not in ready_page_types
    ):
        return DeviceReadiness(serial, False, policy.reason, policy.page_type, policy.decision, foreground_ok)
    return DeviceReadiness(serial, True, policy.reason, policy.page_type, policy.decision, foreground_ok)


def build_ready_devices(
    observations: list[dict[str, Any]],
    max_parallel_devices: int | None = None,
    selection_offset: int = 0,
    return_next_offset: bool = False,
    counters_by_serial: dict[str, dict[str, int]] | None = None,
    feed_scroll_ready_page_types: list[str] | set[str] | None = None,
) -> tuple[list[str], list[DeviceReadiness]] | tuple[list[str], list[DeviceReadiness], int]:
    counters_by_serial = counters_by_serial or {}
    decisions = [
        evaluate_device_readiness(
            str(item.get("serial") or ""),
            item.get("page_type"),
            foreground_ok=bool(item.get("foreground_ok")),
            adb_online=bool(item.get("adb_online", True)),
            isolated=bool(item.get("isolated", False)),
            timed_out=bool(item.get("timed_out", False)),
            counters=counters_by_serial.get(str(item.get("serial") or "").strip()),
            feed_scroll_ready_page_types=feed_scroll_ready_page_types,
        )
        for item in observations
        if str(item.get("serial") or "").strip()
    ]
    ready = [item.serial for item in decisions if item.ready]
    ready, next_offset = select_ready_devices_with_rotation(ready, max_parallel_devices, selection_offset)
    if return_next_offset:
        return ready, decisions, next_offset
    return ready, decisions


def build_ready_devices_with_state(
    observations: list[dict[str, Any]],
    previous_counters: dict[str, dict[str, int]] | None = None,
    max_parallel_devices: int | None = None,
    selection_offset: int = 0,
    feed_scroll_ready_page_types: list[str] | set[str] | None = None,
    observations_are_full_snapshot: bool = True,
) -> tuple[list[str], list[DeviceReadiness], dict[str, dict[str, int]], int, list[dict[str, Any]]]:
    counters, events = update_page_counters_by_serial(
        previous_counters,
        observations,
        observations_are_full_snapshot=observations_are_full_snapshot,
    )
    ready, decisions, next_offset = build_ready_devices(
        observations,
        max_parallel_devices=max_parallel_devices,
        selection_offset=selection_offset,
        return_next_offset=True,
        counters_by_serial=counters,
        feed_scroll_ready_page_types=feed_scroll_ready_page_types,
    )
    return ready, decisions, counters, next_offset, events
