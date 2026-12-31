from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
import re
from typing import Any

from adb_device import run_device_adb
from config import AppConfig, DEFAULT_DOUYIN_PACKAGE_ALLOWLIST, load_config


@dataclass(frozen=True)
class AppForegroundState:
    serial: str
    package_name: str | None = None
    activity_name: str | None = None
    is_foreground_known: bool = False
    is_douyin_foreground: bool = False
    matched_package: str | None = None
    raw_source: str = ""
    raw_output: str = ""
    error: str | None = None
    foreground_kind: str = "unknown"
    command_status: str = ""


class AppCurrentProbeTimeout(TimeoutError):
    def __init__(self, serial: str, timeout_seconds: float) -> None:
        self.serial = serial
        self.timeout_seconds = float(timeout_seconds)
        super().__init__(f"serial={serial} u2 app_current timed out after {self.timeout_seconds:.3f}s")


def _timeout(config: AppConfig) -> float:
    app_timeout = float(getattr(config, "app_state_timeout_seconds", 1.2))
    return max(0.1, min(app_timeout, float(config.per_device_timeout_seconds), float(config.default_timeout_seconds)))


def _package_allowlist(_config: AppConfig) -> list[str]:
    return list(DEFAULT_DOUYIN_PACKAGE_ALLOWLIST)


def _matched_package(package_name: str | None, config: AppConfig) -> str | None:
    if not package_name:
        return None
    for package in _package_allowlist(config):
        if package_name == package:
            return package
    return None


def _state(
    serial: str,
    config: AppConfig,
    package_name: str | None,
    activity_name: str | None,
    raw_source: str,
    raw_output: str,
    error: str | None = None,
    command_status: str = "",
) -> AppForegroundState:
    matched = _matched_package(package_name, config)
    lowered = str(package_name or "").lower()
    kind = "douyin" if matched else "desktop" if any(item in lowered for item in ("launcher", "miui.home", "systemui")) else "other_app" if package_name else "unknown"
    return AppForegroundState(
        serial=serial,
        package_name=package_name,
        activity_name=activity_name,
        is_foreground_known=bool(package_name),
        is_douyin_foreground=matched is not None,
        matched_package=matched,
        raw_source=raw_source,
        raw_output=raw_output,
        error=error,
        foreground_kind=kind,
        command_status=command_status or ("foreground_known" if package_name else "parse_failed"),
    )


def _call_with_timeout(func, timeout_seconds: float) -> Any:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(func)
    try:
        return future.result(timeout=timeout_seconds)
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _from_app_current(serial: str, config: AppConfig, device: object | None, *, fatal_timeout: bool = False) -> AppForegroundState | None:
    if device is None or not hasattr(device, "app_current"):
        return None
    try:
        current = _call_with_timeout(lambda: device.app_current(), _timeout(config))
    except FutureTimeoutError:
        if fatal_timeout:
            raise AppCurrentProbeTimeout(serial, _timeout(config))
        return _state(serial, config, None, None, "uiautomator2.app_current", "", "app_current timeout", "u2_app_current_timeout")
    except Exception as exc:
        return _state(serial, config, None, None, "uiautomator2.app_current", "", f"app_current failed: {exc}", "u2_app_current_failed")
    if not isinstance(current, dict):
        return _state(serial, config, None, None, "uiautomator2.app_current", str(current), "app_current returned non-dict")

    package_name = current.get("package") or current.get("packageName")
    activity_name = current.get("activity") or current.get("activityName")
    raw_output = repr(current)
    if not package_name:
        return _state(serial, config, None, None, "uiautomator2.app_current", raw_output, "app_current missing package")
    return _state(serial, config, str(package_name), str(activity_name) if activity_name else None, "uiautomator2.app_current", raw_output)


def parse_foreground_from_dumpsys(text: str) -> tuple[str | None, str | None]:
    foreground_markers = ("mCurrentFocus", "mFocusedApp", "mResumedActivity", "topResumedActivity")
    foreground_lines = [line for line in text.splitlines() if any(marker in line for marker in foreground_markers)]
    focused_text = "\n".join(foreground_lines)
    patterns = [
        r"mCurrentFocus=.*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$/]+)",
        r"mFocusedApp=.*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$/]+)",
        r"mResumedActivity[:=].*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$/]+)",
        r"topResumedActivity=.*?\s([A-Za-z0-9_.]+)/([A-Za-z0-9_.$/]+)",
    ]
    for pattern in patterns:
        match = re.search(pattern, focused_text)
        if not match:
            continue
        package_name = match.group(1)
        activity_name = match.group(2).strip(" }]")
        if activity_name.startswith("."):
            activity_name = package_name + activity_name
        return package_name, activity_name
    return None, None


def _from_adb(serial: str, config: AppConfig) -> AppForegroundState:
    timeout_seconds = _timeout(config)
    source = "adb.dumpsys.window"
    result = run_device_adb(serial, ["shell", "dumpsys", "window"], timeout=timeout_seconds, adb_path=config.adb_path)
    raw_output = "\n".join(item for item in [result.stdout, result.stderr] if item)
    stderr = str(result.stderr or "").replace("\r", " ").replace("\n", " ")[-240:]
    executable = str(result.executable or config.adb_path or "")
    if not result.ok:
        status = "command_timeout" if result.timed_out else "command_failed"
        error = f"stage={source} executable={executable} returncode={result.returncode} timeout={result.timeout_seconds} stderr={stderr}"
        return _state(serial, config, None, None, source, raw_output, error, status)
    package_name, activity_name = parse_foreground_from_dumpsys(raw_output)
    if package_name:
        return _state(serial, config, package_name, activity_name, source, raw_output, command_status="foreground_known")
    error = f"stage={source} executable={executable} returncode={result.returncode} timeout={result.timeout_seconds} stderr={stderr} parse=foreground_package_not_found"
    return _state(serial, config, None, None, source, raw_output, error, "parse_failed")


def get_foreground_app_state(
    serial: str,
    config: AppConfig | None = None,
    device: object | None = None,
    *,
    fallback_to_adb: bool = True,
    fatal_app_current_timeout: bool = False,
) -> AppForegroundState:
    config = config or load_config()
    if device is not None and bool(getattr(config, "app_current_probe_enabled", False)):
        app_current_state = _from_app_current(serial, config, device, fatal_timeout=fatal_app_current_timeout)
        if app_current_state and (app_current_state.is_foreground_known or not fallback_to_adb):
            return app_current_state
    return _from_adb(serial, config)
