from __future__ import annotations

from dataclasses import dataclass, field
import random
import time
from collections.abc import Iterable
from typing import Any, Callable

from adb_device import CommandResult, run_device_adb
from app_state import AppForegroundState, get_foreground_app_state
from config import DEFAULT_DOUYIN_PACKAGE_ALLOWLIST


@dataclass(frozen=True)
class AppLaunchResult:
    serial: str
    package: str = ""
    strategy: str = ""
    command: str = ""
    return_code: int = -1
    foreground_package_after: str = ""
    foreground_verify_success: bool = False
    page_type_after: str = ""
    success: bool = False
    error: str = ""
    error_type: str = ""
    installed_package_probe: dict[str, bool] = field(default_factory=dict)
    stop_recommended: bool = False
    consecutive_failures: int = 0


class DouyinAppLauncher:
    """Controlled per-serial launcher using the canonical Douyin package registry."""

    def __init__(
        self,
        adb_path: str,
        allowed_packages: Iterable[str],
        config: dict[str, Any],
        *,
        command_runner: Callable[..., CommandResult] = run_device_adb,
        foreground_getter: Callable[..., AppForegroundState] = get_foreground_app_state,
        sleeper: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        page_type_probe: Callable[[str], str] | None = None,
    ) -> None:
        requested = {str(item) for item in allowed_packages}
        self.allowed_packages = tuple(package for package in DEFAULT_DOUYIN_PACKAGE_ALLOWLIST if package in requested)
        wait_range = config["app_start_wait_seconds_range"]
        self.wait_seconds_range = (float(wait_range[0]), float(wait_range[1]))
        self.adb_path = adb_path
        self.config = dict(config)
        self.command_runner = command_runner
        self.foreground_getter = foreground_getter
        self.sleeper = sleeper
        self.monotonic = monotonic
        self.page_type_probe = page_type_probe
        self._attempts: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}
        self._permanent_errors: dict[str, str] = {}
        self._installed_package_probe: dict[str, dict[str, bool]] = {}
        self._consecutive_failures: dict[str, int] = {}

    def _run(self, serial: str, args: list[str], timeout: int = 10) -> CommandResult:
        return self.command_runner(serial, args, timeout=timeout, adb_path=self.adb_path)

    def resolve_package_for_serial(
        self,
        serial: str,
        *,
        foreground_package: str | None = None,
        session_package: str | None = None,
        prefer_session: bool = False,
    ) -> str:
        probes: dict[str, bool] = {}
        for package in self.allowed_packages:
            result = self._run(serial, ["shell", "pm", "path", package])
            probes[package] = bool(result.ok and "package:" in result.stdout)
        self._installed_package_probe[serial] = probes
        candidates = (session_package, foreground_package) if prefer_session else (foreground_package, session_package)
        for package in candidates:
            if package in probes and probes[package]:
                return str(package)
        return next((package for package in self.allowed_packages if probes[package]), "")

    def resolve_launcher_activity(self, serial: str, package: str) -> str:
        result = self._run(serial, ["shell", "cmd", "package", "resolve-activity", "--brief", package])
        if not result.ok:
            return ""
        lines = [line.strip() for line in result.stdout.splitlines() if "/" in line]
        return lines[-1] if lines else ""

    def launch_package(self, serial: str, package: str) -> tuple[str, str, CommandResult]:
        resolved = ""
        if bool(self.config.get("resolve_activity_before_launch", True)):
            resolved = self.resolve_launcher_activity(serial, package)
        if resolved:
            args = ["shell", "am", "start", "-n", resolved]
            result = self._run(serial, args)
            if result.ok or not bool(self.config.get("fallback_to_monkey", True)):
                return "resolved_activity", " ".join(args), result
        args = ["shell", "monkey", "-p", package, "-c", "android.intent.category.LAUNCHER", "1"]
        return "monkey_fallback", " ".join(args), self._run(serial, args)

    def verify_foreground(self, serial: str) -> AppForegroundState:
        return self.foreground_getter(serial)

    def _failed(self, serial: str, *, package: str = "", strategy: str = "", command: str = "", return_code: int = -1, error: str, error_type: str = "transient") -> AppLaunchResult:
        stop_recommended = error_type == "permanent"
        if error_type == "transient":
            failures = self._consecutive_failures.get(serial, 0) + 1
            self._consecutive_failures[serial] = failures
            if failures >= int(self.config["max_consecutive_app_start_failures_per_serial"]):
                error = "max_consecutive_app_start_failures_per_serial"
                error_type = "permanent"
                stop_recommended = True
        failures = self._consecutive_failures.get(serial, 0)
        if error_type == "permanent":
            self._permanent_errors[serial] = error
            self._cooldown_until.pop(serial, None)
        else:
            self._cooldown_until[serial] = self.monotonic() + float(self.config.get("cooldown_seconds", 0.0))
        return AppLaunchResult(
            serial, package, strategy, command, return_code,
            error=error,
            error_type=error_type,
            installed_package_probe=dict(self._installed_package_probe.get(serial, {})),
            stop_recommended=stop_recommended,
            consecutive_failures=failures,
        )

    def start_douyin_for_serial(self, serial: str, session_package: str | None = None) -> AppLaunchResult:
        if not bool(self.config.get("enabled", False)):
            return AppLaunchResult(serial, error="app_start_disabled", error_type="permanent")
        if serial in self._permanent_errors:
            return AppLaunchResult(
                serial,
                error=self._permanent_errors[serial],
                error_type="permanent",
                installed_package_probe=dict(self._installed_package_probe.get(serial, {})),
                stop_recommended=True,
                consecutive_failures=self._consecutive_failures.get(serial, 0),
            )
        now = self.monotonic()
        cooldown_until = self._cooldown_until.get(serial, 0.0)
        if now < cooldown_until:
            return AppLaunchResult(
                serial,
                error="app_start_cooldown",
                error_type="transient",
                consecutive_failures=self._consecutive_failures.get(serial, 0),
            )
        if cooldown_until:
            self._cooldown_until.pop(serial, None)
            self._attempts[serial] = 0
        max_attempts = int(self.config.get("max_app_start_attempts_per_serial", 1))
        if self._attempts.get(serial, 0) >= max_attempts:
            return self._failed(serial, error="max_app_start_attempts_per_serial")
        self._attempts[serial] = self._attempts.get(serial, 0) + 1

        foreground_before = self.verify_foreground(serial)
        package = self.resolve_package_for_serial(
            serial,
            foreground_package=foreground_before.package_name,
            session_package=session_package,
        )
        if not package:
            return self._failed(serial, error="no_supported_douyin_package", error_type="permanent")
        strategy, command, launch_result = self.launch_package(serial, package)
        if not launch_result.ok:
            return self._failed(
                serial,
                package=package,
                strategy=strategy,
                command=command,
                return_code=1,
                error=launch_result.stderr or launch_result.message or "launch_command_failed",
            )

        wait_seconds = random.uniform(*self.wait_seconds_range)
        self.sleeper(wait_seconds)
        timeout = float(self.config.get("foreground_verify_timeout_seconds", 0.0))
        interval = float(self.config.get("foreground_verify_interval_seconds", 1.0))
        deadline = self.monotonic() + timeout
        state = self.verify_foreground(serial)
        while state.package_name != package and self.monotonic() < deadline:
            self.sleeper(interval)
            state = self.verify_foreground(serial)
        verified = state.package_name == package and state.is_douyin_foreground
        page_type = self.page_type_probe(serial) if verified and self.page_type_probe else ""
        if not verified:
            failed = self._failed(
                serial,
                package=package,
                strategy=strategy,
                command=command,
                return_code=0,
                error="foreground_verify_failed",
            )
            return AppLaunchResult(
                **{
                    **failed.__dict__,
                    "foreground_package_after": state.package_name or "",
                    "foreground_verify_success": False,
                    "page_type_after": page_type,
                }
            )
        self._attempts.pop(serial, None)
        self._cooldown_until.pop(serial, None)
        self._permanent_errors.pop(serial, None)
        self._consecutive_failures.pop(serial, None)
        return AppLaunchResult(
            serial=serial,
            package=package,
            strategy=strategy,
            command=command,
            return_code=0,
            foreground_package_after=state.package_name or "",
            foreground_verify_success=True,
            page_type_after=page_type,
            success=True,
            installed_package_probe=dict(self._installed_package_probe.get(serial, {})),
            consecutive_failures=0,
        )
