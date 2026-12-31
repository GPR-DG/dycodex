from __future__ import annotations

from dataclasses import asdict, dataclass
from itertools import count
import random
import subprocess
import time
from typing import Any, Callable

from adb_device import find_adb


_RECOVERY_COUNTER = count(1)
_APP_RECOVERY_COUNTER = count(1)


@dataclass(frozen=True)
class RecoveryResult:
    serial: str
    recovery_attempt_id: str
    recovery_type: str
    recovery_reason: str
    recovery_before_page_type: str
    recovery_after_page_type: str
    recovery_back_attempts: int = 0
    recovery_success: bool = False
    recovery_failed_reason: str = ""
    recovery_after_each_back_page_type: list[str] | None = None
    recovery_verify_after_each_back: list[dict[str, Any]] | None = None
    recovery_elapsed_seconds: float = 0.0
    recovery_budget_remaining: int = 0
    next_action: str = "stop_current_device"
    recovery_delay_seconds: float = 0.0
    recovery_back_post_delay_seconds: float = 0.0
    cooldown_after_recovery_seconds: float = 0.0
    random_delay_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AppRecoveryResult:
    serial: str
    app_recovery_attempt_id: str
    app_recovery_reason: str
    app_recovery_action: str
    app_recovery_before_foreground: str
    app_recovery_after_foreground: str
    app_recovery_success: bool
    app_recovery_failed_reason: str = ""
    app_recovery_elapsed_seconds: float = 0.0
    next_action: str = "stop_current_device"
    app_recovery_delay_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FinalSafeExitResult:
    serial: str
    final_safe_exit_triggered: bool
    final_safe_exit_reason: str
    final_safe_exit_action: str
    final_safe_exit_back_attempts: int = 0
    final_safe_exit_force_stop_used: bool = False
    final_safe_exit_success: bool = False
    final_safe_exit_failed_reason: str = ""
    final_safe_exit_before_page_type: str = "unknown"
    final_safe_exit_after_page_type: str = "unknown"
    next_action: str = "quarantine_current_device"
    affected_serial: str = ""
    other_devices_continued: bool = True
    final_safe_exit_back_post_delay_seconds: float = 0.0
    final_safe_exit_elapsed_seconds: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["affected_serial"] = self.affected_serial or self.serial
        return data


class RecoveryController:
    def __init__(self, config: Any, command_runner: Callable[..., subprocess.CompletedProcess] | None = None) -> None:
        self.config = config
        self.command_runner = command_runner or subprocess.run

    def _adb_command(self, serial: str, args: list[str], timeout: float) -> subprocess.CompletedProcess:
        adb = find_adb(self.config.adb_path)
        if not adb:
            raise RuntimeError("adb not found")
        return self.command_runner(
            [adb, "-s", serial, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )

    def _sleep_range(self, low: float, high: float) -> float:
        delay = random.uniform(max(0.0, low), max(low, high))
        if delay > 0:
            time.sleep(delay)
        return delay

    def back_once(self, serial: str) -> subprocess.CompletedProcess:
        """Execute exactly one BACK; verification remains with the caller's fresh Full observe."""
        return self._adb_command(
            serial,
            ["shell", "input", "keyevent", "BACK"],
            timeout=self.config.recovery_action_timeout_seconds,
        )

    def escape_back(
        self,
        serial: str,
        reason: str,
        before_page_type: str,
        verify_callback: Callable[[], Any] | None = None,
        remaining_budget: int = 0,
        max_attempts: int | None = None,
        exhausted_next_action: str = "try_app_recovery",
    ) -> RecoveryResult:
        started = time.monotonic()
        attempt_id = f"escape-{next(_RECOVERY_COUNTER)}"
        max_attempts = max(1, int(max_attempts if max_attempts is not None else self.config.max_back_attempts_per_recovery))
        after_type = before_page_type
        failed_reason = "not_verified"
        total_delay = 0.0
        total_back_post_delay = 0.0
        after_each_back: list[str] = []
        verify_each_back: list[dict[str, Any]] = []
        for attempt in range(1, max_attempts + 1):
            total_delay += self._sleep_range(self.config.back_delay_min_seconds, self.config.back_delay_max_seconds)
            try:
                completed = self._adb_command(serial, ["shell", "input", "keyevent", "BACK"], timeout=self.config.recovery_action_timeout_seconds)
            except Exception as exc:
                failed_reason = f"back_failed:{type(exc).__name__}:{exc}"
                return RecoveryResult(
                    serial=serial,
                    recovery_attempt_id=attempt_id,
                    recovery_type="escape_back",
                    recovery_reason=reason,
                    recovery_before_page_type=before_page_type,
                    recovery_after_page_type=after_type,
                    recovery_back_attempts=attempt,
                    recovery_success=False,
                    recovery_failed_reason=failed_reason,
                    recovery_after_each_back_page_type=after_each_back,
                    recovery_verify_after_each_back=verify_each_back,
                    recovery_elapsed_seconds=time.monotonic() - started,
                    recovery_budget_remaining=remaining_budget,
                    next_action=exhausted_next_action,
                    recovery_delay_seconds=total_delay,
                    recovery_back_post_delay_seconds=total_back_post_delay,
                    random_delay_reason="before_back",
                )
            if completed.returncode != 0:
                failed_reason = f"back_return_code:{completed.returncode}"
                continue
            post_delay = self._sleep_range(
                self.config.recovery_back_post_delay_min_seconds,
                self.config.recovery_back_post_delay_max_seconds,
            )
            total_back_post_delay += post_delay
            total_delay += post_delay
            if verify_callback is None:
                failed_reason = "verify_callback_missing"
                continue
            decision = verify_callback()
            after_type = getattr(decision, "page_guard_after_page_type", after_type)
            after_each_back.append(after_type)
            verify_each_back.append(decision.to_dict() if hasattr(decision, "to_dict") else {"page_type": after_type})
            if getattr(decision, "page_guard_allowed_for_current_step", False):
                return RecoveryResult(
                    serial=serial,
                    recovery_attempt_id=attempt_id,
                    recovery_type="escape_back",
                    recovery_reason=reason,
                    recovery_before_page_type=before_page_type,
                    recovery_after_page_type=after_type,
                    recovery_back_attempts=attempt,
                    recovery_success=True,
                    recovery_failed_reason="",
                    recovery_after_each_back_page_type=after_each_back,
                    recovery_verify_after_each_back=verify_each_back,
                    recovery_elapsed_seconds=time.monotonic() - started,
                    recovery_budget_remaining=remaining_budget,
                    next_action="continue_scroll",
                    recovery_delay_seconds=total_delay,
                    recovery_back_post_delay_seconds=total_back_post_delay,
                    cooldown_after_recovery_seconds=total_delay,
                    random_delay_reason="back_and_verify",
                )
            failed_reason = "verify_not_allowed"
        return RecoveryResult(
            serial=serial,
            recovery_attempt_id=attempt_id,
            recovery_type="escape_back",
            recovery_reason=reason,
            recovery_before_page_type=before_page_type,
            recovery_after_page_type=after_type,
            recovery_back_attempts=max_attempts,
            recovery_success=False,
            recovery_failed_reason=failed_reason,
            recovery_after_each_back_page_type=after_each_back,
            recovery_verify_after_each_back=verify_each_back,
            recovery_elapsed_seconds=time.monotonic() - started,
            recovery_budget_remaining=remaining_budget,
            next_action=exhausted_next_action,
            recovery_delay_seconds=total_delay,
            recovery_back_post_delay_seconds=total_back_post_delay,
            random_delay_reason="back_and_verify",
        )

    def app_recovery(
        self,
        serial: str,
        reason: str,
        before_foreground: str = "unknown",
        force_stop: bool = False,
        verify_callback: Callable[[], Any] | None = None,
    ) -> AppRecoveryResult:
        started = time.monotonic()
        attempt_id = f"app-{next(_APP_RECOVERY_COUNTER)}"
        package = self.config.douyin_package_allowlist[0]
        action = "force_stop_and_start" if force_stop else "start_app"
        try:
            if force_stop:
                self._adb_command(serial, ["shell", "am", "force-stop", package], timeout=self.config.app_start_timeout_seconds)
            self._adb_command(serial, ["shell", "monkey", "-p", package, "1"], timeout=self.config.app_start_timeout_seconds)
            delay = self._sleep_range(self.config.app_recovery_start_wait_min_seconds, self.config.app_recovery_start_wait_max_seconds)
            after_foreground = "unknown"
            success = False
            if verify_callback is not None:
                decision = verify_callback()
                success = bool(getattr(decision, "page_guard_allowed_for_current_step", False))
                after_foreground = getattr(decision, "page_guard_after_page_type", "unknown")
            return AppRecoveryResult(
                serial=serial,
                app_recovery_attempt_id=attempt_id,
                app_recovery_reason=reason,
                app_recovery_action=action,
                app_recovery_before_foreground=before_foreground,
                app_recovery_after_foreground=after_foreground,
                app_recovery_success=success,
                app_recovery_failed_reason="" if success else "verify_not_allowed",
                app_recovery_elapsed_seconds=time.monotonic() - started,
                next_action="continue_scroll" if success else "device_needs_attention",
                app_recovery_delay_seconds=delay,
            )
        except Exception as exc:
            return AppRecoveryResult(
                serial=serial,
                app_recovery_attempt_id=attempt_id,
                app_recovery_reason=reason,
                app_recovery_action=action,
                app_recovery_before_foreground=before_foreground,
                app_recovery_after_foreground="unknown",
                app_recovery_success=False,
                app_recovery_failed_reason=f"{type(exc).__name__}: {exc}",
                app_recovery_elapsed_seconds=time.monotonic() - started,
                next_action="device_needs_attention",
            )

    def final_safe_exit(
        self,
        serial: str,
        reason: str,
        before_page_type: str = "unknown",
        verify_callback: Callable[[], Any] | None = None,
    ) -> FinalSafeExitResult:
        started = time.monotonic()
        max_attempts = max(1, int(self.config.max_back_attempts_per_recovery))
        after_type = before_page_type
        failed_reason = "not_verified"
        total_back_post_delay = 0.0
        for attempt in range(1, max_attempts + 1):
            self._sleep_range(self.config.back_delay_min_seconds, self.config.back_delay_max_seconds)
            try:
                completed = self._adb_command(serial, ["shell", "input", "keyevent", "BACK"], timeout=self.config.recovery_action_timeout_seconds)
            except Exception as exc:
                failed_reason = f"back_failed:{type(exc).__name__}:{exc}"
                break
            if completed.returncode != 0:
                failed_reason = f"back_return_code:{completed.returncode}"
                continue
            total_back_post_delay += self._sleep_range(
                self.config.final_safe_exit_back_post_delay_min_seconds,
                self.config.final_safe_exit_back_post_delay_max_seconds,
            )
            if verify_callback is not None:
                decision = verify_callback()
                after_type = getattr(decision, "page_guard_after_page_type", after_type)
                if getattr(decision, "page_guard_allowed_for_current_step", False):
                    return FinalSafeExitResult(
                        serial=serial,
                        final_safe_exit_triggered=True,
                        final_safe_exit_reason=reason,
                        final_safe_exit_action="back_to_allowed_page",
                        final_safe_exit_back_attempts=attempt,
                        final_safe_exit_success=True,
                        final_safe_exit_before_page_type=before_page_type,
                        final_safe_exit_after_page_type=after_type,
                        next_action="quarantine_current_device",
                        affected_serial=serial,
                        other_devices_continued=True,
                        final_safe_exit_back_post_delay_seconds=total_back_post_delay,
                        final_safe_exit_elapsed_seconds=time.monotonic() - started,
                    )
            failed_reason = "verify_not_allowed"

        package = self.config.douyin_package_allowlist[0]
        try:
            completed = self._adb_command(serial, ["shell", "am", "force-stop", package], timeout=self.config.app_start_timeout_seconds)
            success = completed.returncode == 0
            return FinalSafeExitResult(
                serial=serial,
                final_safe_exit_triggered=True,
                final_safe_exit_reason=reason,
                final_safe_exit_action="force_stop_app",
                final_safe_exit_back_attempts=max_attempts,
                final_safe_exit_force_stop_used=True,
                final_safe_exit_success=success,
                final_safe_exit_failed_reason="" if success else f"force_stop_return_code:{completed.returncode}",
                final_safe_exit_before_page_type=before_page_type,
                final_safe_exit_after_page_type="force_stopped" if success else after_type,
                next_action="quarantine_current_device",
                affected_serial=serial,
                other_devices_continued=True,
                final_safe_exit_back_post_delay_seconds=total_back_post_delay,
                final_safe_exit_elapsed_seconds=time.monotonic() - started,
            )
        except Exception as exc:
            return FinalSafeExitResult(
                serial=serial,
                final_safe_exit_triggered=True,
                final_safe_exit_reason=reason,
                final_safe_exit_action="force_stop_app",
                final_safe_exit_back_attempts=max_attempts,
                final_safe_exit_force_stop_used=True,
                final_safe_exit_success=False,
                final_safe_exit_failed_reason=f"{failed_reason}; force_stop_failed:{type(exc).__name__}:{exc}",
                final_safe_exit_before_page_type=before_page_type,
                final_safe_exit_after_page_type=after_type,
                next_action="quarantine_current_device",
                affected_serial=serial,
                other_devices_continued=True,
                final_safe_exit_back_post_delay_seconds=total_back_post_delay,
                final_safe_exit_elapsed_seconds=time.monotonic() - started,
            )
