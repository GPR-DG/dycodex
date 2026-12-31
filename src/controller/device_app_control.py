from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
import threading
from typing import Any, Callable, Iterable

from adb_device import CommandResult, run_device_adb
from app_launcher import DouyinAppLauncher
from app_state import AppForegroundState, get_foreground_app_state


@dataclass(frozen=True)
class RecentTask:
    task_id: str
    package: str


@dataclass(frozen=True)
class DeviceTaskResult:
    serial: str
    action: str
    success: bool
    state: str
    package: str = ""
    message: str = ""
    updated_at: str = ""
    details: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def parse_recent_tasks(output: str, allowed_packages: Iterable[str]) -> list[RecentTask]:
    """Extract allowed-package task ids from common dumpsys activity recents formats."""
    allowed = tuple(str(package) for package in allowed_packages if str(package))
    found: list[RecentTask] = []
    seen: set[tuple[str, str]] = set()
    blocks = re.split(r"(?=\b(?:Task\{|Recent\s+#|taskId=|id=|#\d+))", output or "")
    for block in blocks:
        task_ids = re.findall(r"(?:\btaskId\s*=\s*|\bid\s*=\s*|#)(\d+)\b", block)
        if not task_ids:
            continue
        task_id = task_ids[-1]
        for package in allowed:
            if re.search(rf"(?<![\w.]){re.escape(package)}(?![\w.])", block):
                key = (task_id, package)
                if key not in seen:
                    found.append(RecentTask(task_id, package))
                    seen.add(key)
    return found


class DeviceAppControl:
    """Per-device manual Douyin start/stop control with serial-level exclusion."""

    def __init__(
        self,
        adb_path: str | None,
        allowed_packages: Iterable[str],
        launcher_config: dict[str, Any],
        app_config: Any,
        *,
        command_runner: Callable[..., CommandResult] = run_device_adb,
        foreground_getter: Callable[..., AppForegroundState] = get_foreground_app_state,
    ) -> None:
        self.adb_path = adb_path
        self.allowed_packages = tuple(str(item) for item in allowed_packages if str(item))
        self.launcher_config = dict(launcher_config)
        self.app_config = app_config
        self.command_runner = command_runner
        self.foreground_getter = foreground_getter
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._recent_remove_commands: dict[str, tuple[str, ...] | None] = {}
        self._session_packages: dict[str, str] = {}
        self._launchers: dict[str, DouyinAppLauncher] = {}

    def bind_session_package(self, serial: str, package: str | None) -> None:
        if package in self.allowed_packages:
            self._session_packages[serial] = str(package)
        else:
            self._session_packages.pop(serial, None)

    def reset_serial_state(self, serial: str) -> None:
        with self._lock_for(serial):
            self._session_packages.pop(serial, None)
            self._launchers.pop(serial, None)

    def _lock_for(self, serial: str) -> threading.Lock:
        with self._locks_guard:
            return self._locks.setdefault(serial, threading.Lock())

    def _run(self, serial: str, args: list[str], timeout: int = 10) -> CommandResult:
        return self.command_runner(serial, args, timeout=timeout, adb_path=self.adb_path)

    def _launcher_for(self, serial: str) -> DouyinAppLauncher:
        launcher = self._launchers.get(serial)
        if launcher is None:
            launcher = DouyinAppLauncher(
                str(self.adb_path or ""), self.allowed_packages, self.launcher_config,
                command_runner=self.command_runner,
                foreground_getter=lambda target: self.foreground_getter(target, self.app_config),
            )
            self._launchers[serial] = launcher
        return launcher

    def _recent_tasks(self, serial: str) -> tuple[list[RecentTask], CommandResult]:
        result = self._run(serial, ["shell", "dumpsys", "activity", "recents"])
        return parse_recent_tasks(result.stdout, self.allowed_packages), result

    def _recent_remove_command(self, serial: str) -> tuple[str, ...] | None:
        if serial in self._recent_remove_commands:
            return self._recent_remove_commands[serial]
        help_result = self._run(serial, ["shell", "am", "help"])
        help_text = f"{help_result.stdout}\n{help_result.stderr}".lower()
        command = ("shell", "am", "stack", "remove") if "stack remove" in help_text else ("shell", "am", "task", "remove") if "task remove" in help_text else None
        self._recent_remove_commands[serial] = command
        return command

    def start_douyin(self, serial: str, cancelled: threading.Event) -> DeviceTaskResult:
        with self._lock_for(serial):
            if cancelled.is_set():
                return DeviceTaskResult(serial, "start", False, "cancelled", message="启动任务已取消")
            launcher = self._launcher_for(serial)
            result = launcher.start_douyin_for_serial(serial, self._session_packages.get(serial))
            if cancelled.is_set() and not result.success:
                return DeviceTaskResult(serial, "start", False, "cancelled", result.package, "启动任务已取消")
            if result.success:
                final_state = self.foreground_getter(serial, self.app_config)
                if final_state.package_name != result.package:
                    return DeviceTaskResult(serial, "start", False, "failed", result.package, "foreground_verify_failed")
                self._session_packages[serial] = result.package
            return DeviceTaskResult(serial, "start", result.success, "running" if result.success else "failed", result.package, "抖音已进入前台" if result.success else (result.error or "启动失败"))

    def stop_douyin(self, serial: str) -> DeviceTaskResult:
        with self._lock_for(serial):
            details: list[str] = []
            foreground_before = self.foreground_getter(serial, self.app_config)
            launcher = self._launcher_for(serial)
            package = launcher.resolve_package_for_serial(
                serial,
                foreground_package=foreground_before.package_name,
                session_package=self._session_packages.get(serial),
                prefer_session=True,
            )
            if not package:
                return DeviceTaskResult(serial, "stop", False, "failed", message="no_supported_douyin_package")
            home = self._run(serial, ["shell", "input", "keyevent", "HOME"])
            if not home.ok:
                return DeviceTaskResult(serial, "stop", False, "failed", package, home.stderr or home.message)
            details.append("已返回系统桌面")
            stopped = self._run(serial, ["shell", "am", "force-stop", package])
            if not stopped.ok:
                details.append(f"停止失败 {package}")
                return DeviceTaskResult(serial, "stop", False, "failed", package, "停止抖音进程失败", details=tuple(details))
            pid = self._run(serial, ["shell", "pidof", package])
            pid_error = f"{pid.message} {pid.stderr}".lower()
            connection_error = any(marker in pid_error for marker in ("device offline", "unauthorized", "no devices", "device not found", "transport error", "connection closed", "connection error", "server unavailable", "protocol fault"))
            foreground_after = self.foreground_getter(serial, self.app_config)
            if pid.stdout.strip() or connection_error or foreground_after.package_name == package:
                details.append(f"进程或前台仍存在 {package}")
                return DeviceTaskResult(serial, "stop", False, "failed", package, "停止抖音进程失败", details=tuple(details))
            details.append(f"已停止 {package}")
            return DeviceTaskResult(serial, "stop", True, "stopped", package, "已完成停止", details=tuple(details))
