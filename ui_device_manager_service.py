from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import asdict, is_dataclass
from datetime import datetime
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable, Iterable

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QFileDialog

from adb_device import CommandResult, run_device_adb
from controller.adb_resource_manager import AdbPriority


_MAX_APK_BYTES = 500 * 1024 * 1024
_BATTERY_CACHE_SECONDS = 20.0


def parse_battery_dump(text: str) -> dict[str, object]:
    source = str(text or "")

    def integer(name: str) -> int | None:
        match = re.search(rf"^\s*{re.escape(name)}\s*:\s*(-?\d+)\s*$", source, re.I | re.M)
        return int(match.group(1)) if match else None

    def boolean(name: str) -> bool | None:
        match = re.search(rf"^\s*{re.escape(name)}\s*:\s*(true|false)\s*$", source, re.I | re.M)
        return match.group(1).lower() == "true" if match else None

    level = integer("level")
    status = integer("status")
    result: dict[str, object] = {
        "battery": level if level is not None and 0 <= level <= 100 else "--",
        "batteryStatus": status,
        "charging": status == 2 if status is not None else None,
        "powered": {
            "ac": boolean("AC powered"),
            "usb": boolean("USB powered"),
            "wireless": boolean("Wireless powered"),
        },
    }
    if level is None or status is None:
        result["error"] = "无法解析设备电量信息"
    return result


def _serials(values: Iterable[object]) -> list[str]:
    return list(dict.fromkeys(str(value).strip() for value in values if str(value).strip()))


def _json_result(value: object) -> dict[str, object]:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, CommandResult):
        return asdict(value)
    return {"success": bool(value), "message": str(value or "")}


class DeviceManagerService:
    OPEN, CLOSING, CLOSED = "OPEN", "CLOSING", "CLOSED"
    ACTION_PRIORITIES = {
        "install_apk": AdbPriority.START,
        "start_app": AdbPriority.START,
        "stop_app": AdbPriority.STOP,
        "screenshot": AdbPriority.REFRESH,
        "wake": AdbPriority.REFRESH,
        "sleep": AdbPriority.STOP,
        "reboot": AdbPriority.STOP,
    }

    def __init__(
        self,
        scheduler: object,
        *,
        command_runner: Callable[..., CommandResult] = run_device_adb,
        monotonic: Callable[[], float] = time.monotonic,
        screenshot_root: str | Path | None = None,
    ) -> None:
        self.scheduler = scheduler
        self.resource_manager = scheduler.resource_manager
        self.command_runner = command_runner
        self.monotonic = monotonic
        self.screenshot_root = Path(screenshot_root or Path(__file__).resolve().parent / "screenshots" / "device_manager")
        self._cache: dict[str, tuple[float, dict[str, object]]] = {}
        self._selected_apk: Path | None = None
        self._lock = threading.RLock()
        self._lifecycle = self.OPEN

    @property
    def lifecycle_state(self) -> str:
        with self._lock:
            return self._lifecycle

    @property
    def selected_apk_name(self) -> str:
        with self._lock:
            return self._selected_apk.name if self._selected_apk else ""

    def _require_open(self) -> None:
        if self.lifecycle_state != self.OPEN:
            raise RuntimeError("设备管理服务已关闭")

    def _config(self):
        return self.scheduler._config_loader()

    def _timeout(self, fallback: int = 10) -> int:
        return max(1, int(getattr(self._config(), "default_timeout_seconds", fallback) or fallback))

    def _partition_connected(self, serials: Iterable[object]) -> tuple[list[str], list[str]]:
        targets = _serials(serials)
        snapshot = self.scheduler.get_snapshot()
        rows = snapshot.get("devices") if isinstance(snapshot, dict) else []
        connected = {
            str(row.get("serial") or "")
            for row in (rows or [])
            if isinstance(row, dict) and row.get("connectionState") == "device"
        }
        return [serial for serial in targets if serial in connected], [serial for serial in targets if serial not in connected]

    def _await_resource_future(self, future: Future) -> object:
        while True:
            if self.lifecycle_state != self.OPEN:
                future.cancel()
                raise RuntimeError("设备管理服务正在关闭")
            try:
                return future.result(timeout=0.1)
            except FutureTimeoutError:
                continue

    @staticmethod
    def _failed_telemetry(serial: str, observed_at: str, message: str) -> dict[str, object]:
        return {
            "serial": serial,
            "battery": "--",
            "batteryStatus": None,
            "charging": None,
            "powered": {"ac": None, "usb": None, "wireless": None},
            "observedAt": observed_at,
            "error": message,
        }

    def refresh_telemetry(self, serials: Iterable[object], force: bool = False) -> list[dict[str, object]]:
        self._require_open()
        targets = _serials(serials)
        connected, rejected = self._partition_connected(targets)
        rows: list[dict[str, object]] = [self._failed_telemetry(
            serial,
            datetime.now().astimezone().isoformat(timespec="seconds"),
            "设备未连接，未执行 telemetry",
        ) for serial in rejected]
        futures: list[tuple[str, Future]] = []
        now = self.monotonic()
        config = self._config()
        timeout = max(1, int(getattr(config, "default_timeout_seconds", 10) or 10))
        adb_path = getattr(config, "adb_path", None)
        for serial in connected:
            with self._lock:
                cached = self._cache.get(serial)
            if not force and cached and now - cached[0] < _BATTERY_CACHE_SECONDS:
                rows.append(dict(cached[1]))
                continue
            callback = lambda serial=serial: self.command_runner(
                serial,
                ["shell", "dumpsys", "battery"],
                timeout=timeout,
                adb_path=adb_path,
            )
            try:
                futures.append((serial, self.resource_manager.submit(serial, AdbPriority.REFRESH, callback)))
            except Exception as exc:
                rows.append(self._failed_telemetry(
                    serial,
                    datetime.now().astimezone().isoformat(timespec="seconds"),
                    f"telemetry 提交失败（{type(exc).__name__}）",
                ))
        for serial, future in futures:
            observed_at = datetime.now().astimezone().isoformat(timespec="seconds")
            try:
                command = self._await_resource_future(future)
                if not command.ok:
                    row = self._failed_telemetry(serial, observed_at, command.stderr or command.message or "telemetry 获取失败")
                else:
                    row = {"serial": serial, **parse_battery_dump(command.stdout), "observedAt": observed_at}
            except Exception as exc:
                row = self._failed_telemetry(serial, observed_at, f"telemetry 获取失败（{type(exc).__name__}）")
            with self._lock:
                self._cache[serial] = (self.monotonic(), dict(row))
            rows.append(row)
        order = {serial: index for index, serial in enumerate(targets)}
        rows.sort(key=lambda row: order.get(str(row.get("serial") or ""), len(order)))
        return rows

    def select_apk(self, path: str | Path) -> dict[str, object]:
        source = Path(path)
        file_name = source.name
        error = ""
        candidate: Path | None = None
        try:
            candidate = source.expanduser().resolve()
            if candidate.suffix.lower() != ".apk":
                error = "请选择 .apk 文件"
            elif not candidate.is_file():
                error = "APK 文件不存在"
            elif candidate.stat().st_size > _MAX_APK_BYTES:
                error = "APK 文件不能超过 500MB"
        except (OSError, RuntimeError):
            error = "无法读取 APK 文件"
        with self._lock:
            self._selected_apk = candidate if not error else None
        return {
            "fileName": file_name,
            "valid": not error,
            "message": error or "APK 已选择",
        }

    def clear_apk(self) -> dict[str, object]:
        with self._lock:
            self._selected_apk = None
        return {"fileName": "", "valid": False, "message": "未选择 APK"}

    def _run_command(self, serial: str, args: list[str], timeout: int | None = None) -> CommandResult:
        config = self._config()
        return self.command_runner(
            serial,
            args,
            timeout=timeout or max(1, int(getattr(config, "default_timeout_seconds", 10) or 10)),
            adb_path=getattr(config, "adb_path", None),
        )

    @staticmethod
    def _command_summary(serial: str, command: CommandResult, *, public_message: str | None = None, **extra: object) -> dict[str, object]:
        return {
            "serial": serial,
            "success": bool(command.ok),
            "message": public_message if public_message is not None else command.stdout or command.stderr or command.message,
            **extra,
        }

    def _screenshot(self, serial: str) -> dict[str, object]:
        safe_serial = re.sub(r"[^0-9A-Za-z._-]+", "_", serial).strip("._") or "device"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        filename = f"dycodex_{safe_serial}_{stamp}.png"
        remote_dir = "/sdcard/Pictures/Dycodex"
        remote = f"{remote_dir}/{filename}"
        self.screenshot_root.mkdir(parents=True, exist_ok=True)
        local = (self.screenshot_root / filename).resolve()
        directory = self._run_command(serial, ["shell", "mkdir", "-p", remote_dir], timeout=10)
        capture = CommandResult(False, "截图目录创建失败")
        pull = CommandResult(False, "截图未生成")
        media_scan_warning = ""
        if directory.ok:
            capture = self._run_command(serial, ["shell", "screencap", "-p", remote], timeout=20)
        if capture.ok:
            pull = self._run_command(serial, ["pull", remote, str(local)], timeout=60)
            try:
                media_scan = self._run_command(serial, [
                    "shell", "am", "broadcast",
                    "-a", "android.intent.action.MEDIA_SCANNER_SCAN_FILE",
                    "-d", f"file://{remote}",
                ], timeout=10)
                if not media_scan.ok:
                    media_scan_warning = "手机相册媒体索引刷新失败"
            except Exception:
                media_scan_warning = "手机相册媒体索引刷新失败"
        result = directory if not directory.ok else capture if not capture.ok else pull
        if not result.ok:
            local.unlink(missing_ok=True)
        return self._command_summary(
            serial,
            result,
            path=str(local) if result.ok else "",
            phonePath=remote if capture.ok else "",
            phoneSaved=bool(capture.ok),
            **({"mediaScanWarning": media_scan_warning} if media_scan_warning else {}),
        )

    def _callback_for(self, action: str, serial: str, control: object | None) -> Callable[[], object]:
        if action == "install_apk":
            with self._lock:
                apk = self._selected_apk
            if not apk:
                raise ValueError("请先选择有效 APK")
            def install() -> dict[str, object]:
                command = self._run_command(serial, ["install", "-r", str(apk)], timeout=300)
                return self._command_summary(serial, command, public_message="APK 安装完成" if command.ok else "APK 安装失败")
            return install
        if action == "start_app":
            return lambda: _json_result(control.start_douyin(serial, threading.Event()))
        if action == "stop_app":
            return lambda: _json_result(control.stop_douyin(serial))
        if action == "screenshot":
            return lambda: self._screenshot(serial)
        commands = {
            "wake": ["shell", "input", "keyevent", "WAKEUP"],
            "sleep": ["shell", "input", "keyevent", "SLEEP"],
            "reboot": ["reboot"],
        }
        return lambda: self._command_summary(serial, self._run_command(serial, commands[action]))

    def execute_batch(self, action: str, serials: Iterable[object]) -> dict[str, object]:
        self._require_open()
        action = str(action or "")
        if action not in self.ACTION_PRIORITIES:
            raise ValueError(f"不支持的设备操作：{action or '空'}")
        targets = _serials(serials)
        if not targets:
            raise ValueError("请先选择在线设备")
        if action == "install_apk":
            with self._lock:
                apk = self._selected_apk
            if not apk or not self.select_apk(apk)["valid"]:
                raise ValueError("请先选择有效 APK")
        connected, rejected = self._partition_connected(targets)
        control = None
        if action in {"start_app", "stop_app"}:
            control = self.scheduler._control(self._config(), self.scheduler._raw_config_loader())
        futures: list[tuple[str, Future]] = []
        results: list[dict[str, object]] = [
            {"serial": serial, "success": False, "message": "设备未连接，未执行操作"}
            for serial in rejected
        ]
        priority = self.ACTION_PRIORITIES[action]
        for serial in connected:
            try:
                callback = self._callback_for(action, serial, control)
                futures.append((serial, self.resource_manager.submit(serial, priority, callback)))
            except Exception as exc:
                results.append({"serial": serial, "success": False, "message": f"操作提交失败（{type(exc).__name__}）"})
        for serial, future in futures:
            try:
                value = _json_result(self._await_resource_future(future))
                if "success" not in value:
                    value["success"] = bool(value.get("ok"))
                value.setdefault("serial", serial)
                value.setdefault("message", "操作完成" if value["success"] else "操作失败")
                results.append(value)
            except Exception as exc:
                results.append({"serial": serial, "success": False, "message": f"操作失败（{type(exc).__name__}）"})
        order = {serial: index for index, serial in enumerate(targets)}
        results.sort(key=lambda row: order.get(str(row.get("serial") or ""), len(order)))
        return {"action": action, "requestedCount": len(targets), "results": results}

    def begin_shutdown(self) -> None:
        with self._lock:
            if self._lifecycle == self.OPEN:
                self._lifecycle = self.CLOSING

    def finish_shutdown(self) -> None:
        with self._lock:
            self._lifecycle = self.CLOSED

    def shutdown(self) -> None:
        self.begin_shutdown()
        self.finish_shutdown()


class DeviceManagerBridge(QObject):
    deviceManagerEvent = Signal(str)

    def __init__(self, scheduler: object) -> None:
        super().__init__()
        self.service = DeviceManagerService(scheduler)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ui-device-manager")
        self._lock = threading.RLock()
        self._futures: set[Future] = set()
        self._pending_actions: dict[str, int] = {}
        self._batch_sequence = 0

    def _emit(self, event: dict[str, object]) -> None:
        if self.service.lifecycle_state != self.service.OPEN:
            return
        self.deviceManagerEvent.emit(json.dumps(event, ensure_ascii=False, default=str))

    def _submit(
        self,
        callback: Callable[[], dict[str, object]],
        result_type: str,
        *,
        context: dict[str, object] | None = None,
        on_done: Callable[[], None] | None = None,
    ) -> None:
        event_context = dict(context or {})
        try:
            self.service._require_open()
            future = self._executor.submit(callback)
        except Exception as exc:
            if on_done:
                on_done()
            self._emit({"type": "device_manager_error", **event_context, "terminal": True, "message": f"设备管理请求失败（{type(exc).__name__}）"})
            return
        with self._lock:
            self._futures.add(future)

        def done(completed: Future) -> None:
            with self._lock:
                self._futures.discard(completed)
            try:
                result = completed.result()
                if on_done:
                    on_done()
                self._emit({"type": result_type, **event_context, **result})
            except Exception as exc:
                if on_done:
                    on_done()
                self._emit({"type": "device_manager_error", **event_context, "terminal": True, "message": f"设备管理请求失败（{type(exc).__name__}）"})

        future.add_done_callback(done)

    @Slot("QVariantList", bool)
    def refreshTelemetry(self, serials, force) -> None:
        targets = _serials(serials)
        self._submit(
            lambda: {"devices": self.service.refresh_telemetry(targets, bool(force)), "force": bool(force)},
            "telemetry_result",
        )

    @Slot(result=str)
    def selectApkFile(self) -> str:
        try:
            self.service._require_open()
            path, _selected_filter = QFileDialog.getOpenFileName(None, "选择 APK 文件", "", "Android APK (*.apk)")
            result = self.service.select_apk(path) if path else self.service.clear_apk()
        except Exception as exc:
            result = {"fileName": "", "valid": False, "message": f"无法选择 APK（{type(exc).__name__}）"}
        self._emit({"type": "apk_selected", **result})
        return str(result.get("fileName") or "")

    @Slot(str, "QVariantList")
    def executeBatch(self, action, serials) -> None:
        action_name = str(action or "")
        targets = _serials(serials)
        if action_name not in self.service.ACTION_PRIORITIES or not targets:
            message = "请先选择在线设备" if not targets else f"不支持的设备操作：{action_name or '空'}"
            self._emit({"type": "device_manager_error", "action": action_name, "message": message})
            return
        with self._lock:
            if action_name in self._pending_actions:
                self._emit({
                    "type": "device_manager_error",
                    "action": action_name,
                    "batchId": self._pending_actions[action_name],
                    "terminal": False,
                    "message": "同类设备操作正在执行",
                })
                return
            self._batch_sequence += 1
            batch_id = self._batch_sequence
            self._pending_actions[action_name] = batch_id

        def release() -> None:
            with self._lock:
                if self._pending_actions.get(action_name) == batch_id:
                    self._pending_actions.pop(action_name, None)

        context = {"action": action_name, "batchId": batch_id}
        self._emit({"type": "batch_started", **context, "requestedCount": len(targets)})
        self._submit(
            lambda: self.service.execute_batch(action_name, targets),
            "batch_complete",
            context=context,
            on_done=release,
        )

    def shutdown(self) -> None:
        self.service.begin_shutdown()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self.service.finish_shutdown()
