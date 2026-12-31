from __future__ import annotations

from dataclasses import asdict, dataclass
import time
from typing import Any

from scroll_controller import ScrollResult


@dataclass(frozen=True)
class ActionGuardResult:
    serial: str
    action_name: str
    action_started_at: float
    action_elapsed_seconds: float
    action_timeout: bool
    action_failed: bool
    action_failure_type: str
    action_failure_message: str
    next_action: str
    network_check_triggered: bool = False
    network_status_known: bool = False
    network_available: bool | None = None
    network_check_source: str = "not_checked"
    circuit_breaker_triggered: bool = False
    circuit_breaker_reason: str = ""
    affected_serial: str | None = None
    other_devices_continued: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ActionGuard:
    def __init__(self, config: Any) -> None:
        self.config = config

    def evaluate_scroll_result(self, result: ScrollResult, consecutive_failed: int = 0) -> ActionGuardResult:
        started = time.monotonic() - max(0.0, result.elapsed_seconds)
        failure_type = ""
        failed = False
        next_action = "continue"
        if result.timed_out:
            failed = True
            failure_type = "scroll_timeout"
        elif not result.ok:
            failed = True
            failure_type = "scroll_return_code" if result.return_code is not None else "scroll_failed"
        if failed and consecutive_failed >= self.config.scroll_failed_confirm_count:
            next_action = "stop_current_device"
        return ActionGuardResult(
            serial=result.serial,
            action_name="scroll_next",
            action_started_at=started,
            action_elapsed_seconds=result.elapsed_seconds,
            action_timeout=result.timed_out,
            action_failed=failed,
            action_failure_type=failure_type,
            action_failure_message=result.message,
            next_action=next_action,
            network_check_triggered=False,
            circuit_breaker_triggered=next_action == "stop_current_device",
            circuit_breaker_reason="scroll_failed" if next_action == "stop_current_device" else "",
            affected_serial=result.serial if next_action == "stop_current_device" else None,
        )

    def event_failure(self, serial: str, action_name: str, failure_type: str, message: str = "", elapsed: float = 0.0) -> ActionGuardResult:
        network_triggers = {"observe_timeout", "dump_failed", "app_state_failed", "loading_or_blank", "scroll_no_change", "recovery_failed"}
        return ActionGuardResult(
            serial=serial,
            action_name=action_name,
            action_started_at=time.monotonic() - max(0.0, elapsed),
            action_elapsed_seconds=max(0.0, elapsed),
            action_timeout=failure_type.endswith("timeout"),
            action_failed=True,
            action_failure_type=failure_type,
            action_failure_message=message,
            next_action="page_guard",
            network_check_triggered=failure_type in network_triggers,
            network_status_known=False,
            network_available=None,
            network_check_source="event_triggered" if failure_type in network_triggers else "not_checked",
        )

