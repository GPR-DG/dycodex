from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from controller.page_observation_result import PageObservationResult
from page_guard import PageGuard
from page_policy import decide_page_policy
from task_guard_policy import TaskContext, evaluate_task_page


@dataclass(frozen=True)
class TaskRecoveryDecision:
    decision: str
    reason: str
    page_allowed: bool
    should_wait: bool
    would_scroll: bool
    would_back: bool
    would_restart_app: bool
    stop_waiting_manual: bool
    requires_manual: bool
    risk_level: str
    retry_after_seconds: float = 0.0
    recovery_action: str = "none"


class TaskRecoveryPolicy:
    """Pure decision layer; it only describes a possible next action."""

    def __init__(self, config: Any | None = None) -> None:
        self._guard = PageGuard(config)

    def decide(self, context: Any, observation: PageObservationResult, *, counters: dict[str, int] | None = None, thresholds: dict[str, int] | None = None) -> TaskRecoveryDecision:
        counters = counters or {}
        thresholds = thresholds or {"unknown": 3, "ambiguous": 2, "error": 3}
        if observation.transient or observation.cancelled:
            return TaskRecoveryDecision("wait", observation.error_code, False, True, False, False, False, False, False, "normal", 1.0)
        if not observation.foreground_ok:
            if observation.page_type in {"desktop", "other_app"}:
                return TaskRecoveryDecision("would_restart_app", "foreground_not_douyin", False, False, False, False, True, False, False, "high", 1.0)
            return TaskRecoveryDecision("wait", observation.error_code or "foreground_unknown", False, True, False, False, False, False, False, "warning", 1.0)
        if observation.timed_out or observation.error_code:
            if counters.get("error", 0) >= max(1, int(thresholds.get("error", 3))):
                return TaskRecoveryDecision("stop_waiting_manual", observation.error_code or "observe_error", False, False, False, False, False, True, True, "high")
            return TaskRecoveryDecision("wait", observation.error_code or "observe_timeout", False, True, False, False, False, False, False, "warning", 1.0)
        family = str(observation.page_family or "")
        if family in {"risk_blocked", "unknown_blocked"}:
            reason = str(observation.reason or "")
            return TaskRecoveryDecision(
                "stop_waiting_manual",
                reason if family == "unknown_blocked" and reason.endswith("_unsupported") else family,
                False, False, False, False, False, True, True, "high",
                recovery_action="wait_manual",
            )
        if family == "recoverable_child":
            signature = str(observation.content_structure_fingerprint or observation.raw_page_type or "")
            attempts = max(0, int(getattr(context, "recovery_attempt_count", 0) or 0))
            previous = str(getattr(context, "last_recovery_signature", "") or "")
            if attempts >= 2:
                return TaskRecoveryDecision(
                    "stop_waiting_manual", "recovery_exhausted",
                    False, False, False, False, False, True, True, "high",
                    recovery_action="wait_manual",
                )
            if attempts and signature and signature == previous:
                return TaskRecoveryDecision(
                    "stop_waiting_manual", "recovery_page_unchanged",
                    False, False, False, False, False, True, True, "high",
                    recovery_action="wait_manual",
                )
            return TaskRecoveryDecision(
                "would_back", observation.reason or "recoverable_child",
                False, False, False, True, False, False, False, "warning",
                recovery_action="back_once",
            )
        if family in {"feed_video", "feed_interstitial"}:
            if observation.ready and observation.safe_swipe_supported:
                return TaskRecoveryDecision(
                    "would_scroll", observation.reason or family,
                    True, False, True, False, False, False, False, "normal",
                    recovery_action="safe_swipe",
                )
            return TaskRecoveryDecision(
                "wait", "page_not_ready",
                True, True, False, False, False, False, False, "normal", .5,
                recovery_action="wait",
            )
        if observation.page_type in {"unknown", "ambiguous"}:
            key = "unknown" if observation.page_type == "unknown" else "ambiguous"
            if counters.get(key, 0) < max(1, int(thresholds.get(key, 3))):
                return TaskRecoveryDecision("wait", f"{key}_debounce", False, True, False, False, False, False, False, "warning", 1.0)
            page = decide_page_policy(observation.raw_page_type, counters={observation.raw_page_type: counters.get(key, 0)})
            if page.stop_current_device:
                return TaskRecoveryDecision("stop_waiting_manual", page.reason, False, False, False, False, False, True, True, "high")
            return TaskRecoveryDecision("wait", page.reason, False, True, False, False, False, False, False, "warning", 1.0)
        task_context = TaskContext(task_type="feed_scroll")
        task = evaluate_task_page(observation.raw_page_type, task_context)
        if task.stop:
            return TaskRecoveryDecision("stop_waiting_manual", task.reason, False, False, False, False, False, True, True, "high")
        if observation.page_type == "loading":
            return TaskRecoveryDecision("wait", "page_loading", task.allowed, True, False, False, False, False, False, "normal", 0.5)
        if task.allowed:
            if observation.ready:
                return TaskRecoveryDecision("would_scroll", task.reason, True, False, True, False, False, False, False, "normal")
            return TaskRecoveryDecision("wait", "page_not_ready", True, True, False, False, False, False, False, "normal", 0.5)
        if task.action == "back_current_serial":
            return TaskRecoveryDecision("would_back", task.reason, False, False, False, True, False, False, False, "warning")
        if task.action == "app_start_current_serial":
            return TaskRecoveryDecision("would_restart_app", task.reason, False, False, False, False, True, False, False, "high")
        page = decide_page_policy(observation.raw_page_type, counters={observation.raw_page_type: counters.get("error", 0)})
        if page.stop_current_device:
            return TaskRecoveryDecision("stop_waiting_manual", page.reason, False, False, False, False, False, True, True, "high")
        guard = self._guard.evaluate(context.serial, observation.raw_page_type, "worker_observe", task_context=task_context)
        if guard.page_guard_action in {"escape_recovery", "back_current_serial"}:
            return TaskRecoveryDecision("would_back", guard.page_guard_reason or guard.page_guard_trigger_reason, False, False, False, True, False, False, False, "warning")
        return TaskRecoveryDecision("wait", task.reason, False, True, False, False, False, False, False, "warning", 1.0)
