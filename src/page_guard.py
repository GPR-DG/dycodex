from __future__ import annotations

from dataclasses import asdict, dataclass
import time
from typing import Any

from task_guard_policy import TaskContext, evaluate_task_page, get_task_guard_policy


KNOWN_PAGE_WHITELIST = {
    "home_feed",
    "home_feed_degraded",
    "home_feed_video",
    "home_feed_video_degraded",
    "home_feed_ad_overlay",
    "home_feed_commercial_card",
    "home_feed_live_preview_card",
    "ambiguous_home_feed",
    "live_preview_in_feed",
    "live_room",
    "ad_action_sheet",
    "feed_more_action_sheet",
    "profile_page",
    "profile_page_degraded",
    "ambiguous_profile_page",
    "comment_panel",
    "comment_panel_degraded",
    "ambiguous_comment_panel",
    "search_page",
    "search_page_degraded",
    "ambiguous_search_page",
    "shop_page",
    "settings_page",
    "publish_page",
    "wallet_page",
    "system_popup",
    "loading_or_blank",
    "not_douyin_foreground",
    "desktop",
    "other_app",
    "login_page",
    "captcha_page",
    "permission_popup",
    "unknown",
    "unknown_high_risk",
    "target_profile_page",
    "true_live_room",
    "live_room_internal",
}

TASK_ALLOWED_PAGES = {
    "feed_scroll": {
        "home_feed",
        "home_feed_degraded",
        "home_feed_video",
        "home_feed_video_degraded",
        "home_feed_ad_overlay",
        "home_feed_commercial_card",
        "home_feed_live_preview_card",
        "live_preview_in_feed",
        "ambiguous_home_feed",
    },
    "live_room_task": {
        "home_feed_video",
        "home_feed_video_degraded",
        "live_preview_in_feed",
        "live_room",
    },
    "search_task": {
        "home_feed_video",
        "home_feed_video_degraded",
        "search_page",
        "search_page_degraded",
    },
    "search_flow": {
        "home_feed_video",
        "home_feed_video_degraded",
        "search_page",
        "search_page_degraded",
    },
    "comment_task": {
        "home_feed_video",
        "home_feed_video_degraded",
        "comment_panel",
        "comment_panel_degraded",
    },
    "profile_task": {
        "home_feed_video",
        "home_feed_video_degraded",
        "profile_page",
        "profile_page_degraded",
    },
}

TASK_ATTENTION_PAGES = {
    "feed_scroll": {"ambiguous_home_feed"},
    "search_task": {"search_page_degraded"},
    "search_flow": {"search_page_degraded"},
    "comment_task": {"comment_panel_degraded"},
    "profile_task": {"profile_page_degraded"},
}

ALLOWED_FOR_CURRENT_STEP = {
    "home_feed",
    "home_feed_degraded",
    "home_feed_video",
    "home_feed_video_degraded",
    "home_feed_ad_overlay",
    "home_feed_commercial_card",
    "home_feed_live_preview_card",
    "live_preview_in_feed",
}

FEED_SCROLL_HIGH_PRIORITY_ESCAPE_PAGES = {
    "live_room",
    "search_page",
    "comment_panel",
}

FEED_SCROLL_FORBIDDEN_PAGES = {
    "live_room",
    "search_page",
    "search_page_degraded",
    "ambiguous_search_page",
    "comment_panel",
    "comment_panel_degraded",
    "ambiguous_comment_panel",
    "profile_page",
    "profile_page_degraded",
    "ambiguous_profile_page",
    "shop_page",
    "settings_page",
    "publish_page",
    "wallet_page",
    "system_popup",
    "unknown_high_risk",
    "loading_or_blank",
}

AMBIGUOUS_PAGE_TYPES = {
    "ambiguous_home_feed",
    "ambiguous_search_page",
    "ambiguous_comment_panel",
    "ambiguous_profile_page",
}

DEGRADED_PAGE_TYPES = {
    "home_feed_video_degraded",
    "search_page_degraded",
    "comment_panel_degraded",
    "profile_page_degraded",
}

CONFIRMED_RECOVERY_PAGE_TYPES = {
    "profile_page",
    "comment_panel",
    "search_page",
    "shop_page",
    "settings_page",
    "publish_page",
    "wallet_page",
    "live_room",
    "loading_or_blank",
    "ad_action_sheet",
    "feed_more_action_sheet",
}


@dataclass(frozen=True)
class PageGuardDecision:
    serial: str
    page_guard_triggered: bool
    page_guard_trigger_reason: str
    page_guard_check_type: str
    page_guard_before_page_type: str
    page_guard_after_page_type: str
    page_guard_allowed_for_current_step: bool
    page_guard_known_page: bool
    page_guard_action: str
    page_guard_elapsed_seconds: float
    page_guard_result: str
    page_guard_reason: str = ""
    current_task_intent: str = "feed_scroll"
    allowed_pages_for_current_task: list[str] | None = None
    forbidden_pages_for_current_task: list[str] | None = None
    page_allowed_by_task_intent: bool = False
    page_forbidden_by_task_intent: bool = False
    task_intent_guard_reason: str = ""
    high_priority_escape_page: bool = False
    high_priority_escape_reason: str = ""
    emergency_escape_triggered: bool = False
    emergency_escape_elapsed_seconds: float = 0.0
    page_guard_interrupt_current_task: bool = False
    page_guard_skip_remaining_dwell: bool = False
    network_check_triggered: bool = False
    network_status_known: bool = False
    network_available: bool | None = None
    network_check_source: str = "not_checked"
    pause_due_to_network: bool = False
    resume_after_network: bool = False
    consecutive_confirmation_count: int = 0
    recovery_confirmation_required: int = 2
    soft_check: bool = False
    reobserve_requested: bool = False
    page_confidence: float = 0.0
    matched_anchors: list[str] | None = None
    degraded_or_ambiguous_reason: str = ""
    snapshot_hash: str | None = None
    page_state: str = "confirmed"
    task_intent_source: str = "config_default"
    recovery_triggered: bool = False
    recovery_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class PageGuard:
    """Action-triggered guard with conservative confirmation before recovery."""

    known_page_whitelist = KNOWN_PAGE_WHITELIST
    allowed_for_current_step = ALLOWED_FOR_CURRENT_STEP
    task_allowed_pages = TASK_ALLOWED_PAGES

    def __init__(self, config: Any | None = None) -> None:
        self.config = config
        self._confirmation_state: dict[str, tuple[str, int]] = {}

    def _confirmation_count(self, serial: str, page_type: str) -> int:
        previous_page, previous_count = self._confirmation_state.get(serial, ("", 0))
        count = previous_count + 1 if previous_page == page_type else 1
        self._confirmation_state[serial] = (page_type, count)
        return count

    def _reset_confirmation(self, serial: str) -> None:
        self._confirmation_state.pop(serial, None)

    def evaluate(
        self,
        serial: str,
        page_type: str | None,
        trigger_reason: str,
        check_type: str = "quick",
        before_page_type: str | None = None,
        classification_suspect: bool = False,
        stop_reason: str | None = None,
        failure_type: str | None = None,
        page_confidence: float = 0.0,
        matched_anchors: list[str] | None = None,
        degraded_or_ambiguous_reason: str = "",
        snapshot_hash: str | None = None,
        task_intent_source: str = "config_default",
        task_context: TaskContext | str | None = None,
    ) -> PageGuardDecision:
        started = time.monotonic()
        current = page_type or "unknown"
        if failure_type in {"observe_timeout", "dump_failed", "app_state_failed"} and current == "unknown":
            current = "unknown_high_risk"

        known = current in self.known_page_whitelist
        task_policy = get_task_guard_policy(task_context) if task_context is not None else None
        current_task_intent = (
            task_policy.task_type
            if task_policy
            else str(getattr(self.config, "current_task_intent", "feed_scroll") or "feed_scroll")
        )
        allowed_pages = (
            set(task_policy.allowed_page_types)
            if task_policy
            else set(self.task_allowed_pages.get(current_task_intent, self.task_allowed_pages["feed_scroll"]))
        )
        attention_pages = set(TASK_ATTENTION_PAGES.get(current_task_intent, set()))
        forbidden_pages = (
            set(task_policy.recoverable_page_types | task_policy.stop_page_types)
            if task_policy
            else set(FEED_SCROLL_FORBIDDEN_PAGES)
            if current_task_intent == "feed_scroll"
            else {page for page in self.known_page_whitelist if page not in allowed_pages and page != "unknown"}
        )
        allowed = current in allowed_pages
        forbidden = current in forbidden_pages or (known and not allowed)
        high_priority_escape = current_task_intent == "feed_scroll" and current in FEED_SCROLL_HIGH_PRIORITY_ESCAPE_PAGES
        network_check = failure_type in {
            "observe_timeout",
            "dump_failed",
            "app_state_failed",
            "loading_or_blank",
            "scroll_no_change",
        }

        page_state = "ambiguous" if current in AMBIGUOUS_PAGE_TYPES else "degraded" if current in DEGRADED_PAGE_TYPES else "confirmed"
        required = (
            max(2, int(getattr(self.config, "page_guard_live_room_recovery_confirm_count", 2)))
            if current == "live_room"
            else max(2, int(getattr(self.config, "page_guard_recovery_confirm_count", 2)))
        )
        confirmation_count = self._confirmation_count(serial, current)
        soft_enabled = bool(getattr(self.config, "page_guard_soft_check_enabled", True))

        action = "allow"
        result = "allowed"
        reason = "current_step_allowed"
        task_reason = "task_intent_allowed" if allowed else "task_intent_forbidden"

        task_policy_decision = evaluate_task_page(current, task_context) if task_policy else None
        if task_policy_decision and task_policy_decision.action == "stop_current_device":
            action = "stop_current_serial"
            result = "manual_intervention_required"
            reason = task_policy_decision.reason
            task_reason = task_policy_decision.reason
        elif task_policy_decision and task_policy_decision.action == "app_start_current_serial":
            action = "app_start_current_serial"
            result = "recovery_required"
            reason = task_policy_decision.reason
            task_reason = task_policy_decision.reason
        elif task_policy_decision and task_policy_decision.action == "back_current_serial":
            if soft_enabled and confirmation_count < required and current in CONFIRMED_RECOVERY_PAGE_TYPES:
                action = "soft_check"
                result = "reobserve_required"
                reason = "confirmed_non_target_requires_second_observation"
            else:
                action = "escape_recovery"
                result = "recovery_required"
                reason = task_policy_decision.reason
            task_reason = task_policy_decision.reason
        elif task_policy_decision and task_policy_decision.action == "task_resume_required":
            action = "task_resume_required"
            result = "task_resume_required"
            reason = task_policy_decision.reason
            task_reason = task_policy_decision.reason
        elif task_policy_decision and task_policy_decision.action == "continue_task":
            action = "allow_with_attention" if current in attention_pages or classification_suspect else "allow"
            result = "allowed_with_attention" if action == "allow_with_attention" else "allowed"
            reason = task_policy_decision.reason
            task_reason = task_policy_decision.reason
        elif current in {"login_page", "captcha_page", "permission_popup"}:
            action = "stop_current_serial"
            result = "manual_intervention_required"
            reason = f"high_risk_manual_stop:{current}"
            task_reason = "high_risk_manual_stop"
        elif stop_reason == "not_douyin_foreground" or current in {"not_douyin_foreground", "desktop", "other_app"}:
            action = "app_start_current_serial"
            result = "recovery_required"
            reason = "not_douyin_foreground"
            task_reason = "not_douyin_foreground"
        elif current == "system_popup":
            action = "escape_recovery"
            result = "recovery_required"
            reason = "confirmed_system_popup"
        elif current == "live_preview_in_feed":
            action = "allow" if current_task_intent == "feed_scroll" else "allow_with_attention"
            result = "allowed" if action == "allow" else "allowed_with_attention"
            reason = "live_preview_in_feed_never_recovers"
        elif allowed:
            if current in attention_pages or classification_suspect:
                action = "allow_with_attention"
                result = "allowed_with_attention"
                reason = "task_intent_allowed_with_attention"
                task_reason = "task_intent_allowed_with_attention"
            else:
                action = "allow"
        elif current in AMBIGUOUS_PAGE_TYPES:
            recovery_enabled = bool(getattr(self.config, "page_guard_ambiguous_recovery_enabled", False))
            if recovery_enabled and confirmation_count >= required:
                action = "escape_recovery"
                result = "recovery_required"
                reason = "ambiguous_page_confirmed"
            else:
                action = "soft_check"
                result = "reobserve_required"
                reason = "ambiguous_page_requires_reobserve"
        elif current in DEGRADED_PAGE_TYPES:
            recovery_enabled = bool(getattr(self.config, "page_guard_degraded_recovery_enabled", False))
            if recovery_enabled and confirmation_count >= required:
                action = "escape_recovery"
                result = "recovery_required"
                reason = "degraded_page_confirmed"
            else:
                action = "soft_check"
                result = "reobserve_required"
                reason = "degraded_page_requires_reobserve"
        elif current in {"unknown", "unknown_high_risk"} or not known:
            recovery_enabled = bool(getattr(self.config, "page_guard_unknown_recovery_enabled", False))
            if recovery_enabled and confirmation_count >= required:
                action = "escape_recovery"
                result = "recovery_required"
                reason = "unknown_page_confirmed"
            else:
                action = "soft_check"
                result = "reobserve_required"
                reason = "unknown_page_requires_reobserve"
        elif current in CONFIRMED_RECOVERY_PAGE_TYPES:
            if soft_enabled and confirmation_count < required:
                action = "soft_check"
                result = "reobserve_required"
                reason = "confirmed_non_target_requires_second_observation"
            else:
                action = "escape_recovery"
                result = "recovery_required"
                reason = "confirmed_non_target_page"
        else:
            action = "soft_check"
            result = "reobserve_required"
            reason = "not_allowed_requires_reobserve"

        recovery_triggered = action in {"escape_recovery", "app_start_current_serial", "task_resume_required"}
        interrupt_current_task = (
            action in {"stop_current_serial", "task_resume_required"}
            or recovery_triggered and (forbidden or not known or current in {"not_douyin_foreground", "desktop", "other_app"})
        )
        if action in {"allow", "allow_with_attention"}:
            self._reset_confirmation(serial)

        return PageGuardDecision(
            serial=serial,
            page_guard_triggered=action != "allow" or trigger_reason != "normal",
            page_guard_trigger_reason=trigger_reason,
            page_guard_check_type=check_type,
            page_guard_before_page_type=before_page_type or current,
            page_guard_after_page_type=current,
            page_guard_allowed_for_current_step=allowed,
            page_guard_known_page=known,
            page_guard_action=action,
            page_guard_elapsed_seconds=time.monotonic() - started,
            page_guard_result=result,
            page_guard_reason=reason,
            current_task_intent=current_task_intent,
            allowed_pages_for_current_task=sorted(allowed_pages),
            forbidden_pages_for_current_task=sorted(forbidden_pages),
            page_allowed_by_task_intent=allowed,
            page_forbidden_by_task_intent=forbidden,
            task_intent_guard_reason=task_reason,
            high_priority_escape_page=high_priority_escape,
            high_priority_escape_reason=f"{current_task_intent}:{current}" if high_priority_escape else "",
            emergency_escape_triggered=recovery_triggered and high_priority_escape,
            emergency_escape_elapsed_seconds=time.monotonic() - started if recovery_triggered and high_priority_escape else 0.0,
            page_guard_interrupt_current_task=interrupt_current_task,
            page_guard_skip_remaining_dwell=interrupt_current_task,
            network_check_triggered=network_check,
            network_status_known=False,
            network_available=None,
            network_check_source="triggered_but_unknown" if network_check else "not_checked",
            consecutive_confirmation_count=confirmation_count,
            recovery_confirmation_required=required,
            soft_check=action == "soft_check",
            reobserve_requested=action == "soft_check",
            page_confidence=max(0.0, min(1.0, float(page_confidence))),
            matched_anchors=list(matched_anchors or []),
            degraded_or_ambiguous_reason=degraded_or_ambiguous_reason,
            snapshot_hash=snapshot_hash,
            page_state=page_state,
            task_intent_source=task_intent_source,
            recovery_triggered=recovery_triggered,
            recovery_reason=reason if recovery_triggered else "",
        )
