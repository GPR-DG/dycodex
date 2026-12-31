from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from copy import deepcopy
from datetime import datetime
import json
import os
import sys
import threading
import time
from pathlib import Path

from PySide6.QtCore import QDir, QLockFile, QObject, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWebChannel import QWebChannel
from PySide6.QtWebEngineCore import QWebEnginePage, QWebEngineSettings
from PySide6.QtWebEngineWidgets import QWebEngineView
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QFileDialog, QMainWindow

from master_scheduler import MasterScheduler
from ui_config_schema import load_ui_config, save_ui_config
from ui_device_manager_service import DeviceManagerBridge
from ui_mirror_manager import ScreenMirrorManager


SINGLE_INSTANCE_SERVER_NAME = "dycodex-ui-single-instance-v1"
_FEED_ANOMALY_CAPTURE_MAX_ATTEMPTS = 3
_FEED_ANOMALY_CAPTURE_RETRY_DELAY_MS = 1000


def resolve_desktop_directory() -> Path:
    """Resolve the current Windows user's real Desktop without creating it."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders",
            ) as key:
                value, _ = winreg.QueryValueEx(key, "Desktop")
            desktop = Path(os.path.expandvars(str(value)))
            if desktop.is_dir():
                return desktop
        except (OSError, ValueError):
            pass
    return Path.home() / "Desktop"


class SingleInstanceGuard(QObject):
    activateRequested = Signal()

    def __init__(self, server_name: str = SINGLE_INSTANCE_SERVER_NAME, *, connect_timeout_ms: int = 500) -> None:
        super().__init__()
        self.server_name = server_name
        self.connect_timeout_ms = max(1, int(connect_timeout_ms))
        safe_name = "".join(character if character.isalnum() or character in "-_." else "_" for character in server_name)
        self._lock = QLockFile(QDir.temp().filePath(f"{safe_name}.lock"))
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._accept_connections)
        self._clients: set[QLocalSocket] = set()
        self._owns_lock = False
        self._owns_endpoint = False

    def _notify_existing(self) -> bool:
        socket = QLocalSocket()
        socket.connectToServer(self.server_name)
        if not socket.waitForConnected(self.connect_timeout_ms):
            socket.abort()
            socket.deleteLater()
            return False
        command = b"activate\n"
        delivered = socket.write(command) == len(command)
        socket.flush()
        if delivered and socket.bytesToWrite():
            socket.waitForBytesWritten(self.connect_timeout_ms)
        socket.disconnectFromServer()
        socket.deleteLater()
        return delivered

    def _become_primary(self) -> bool:
        if self._notify_existing():
            self._release_lock()
            return False
        QLocalServer.removeServer(self.server_name)
        if self._server.listen(self.server_name):
            self._owns_endpoint = True
            return True
        self._notify_existing()
        self._release_lock()
        return False

    def _release_lock(self) -> None:
        if self._owns_lock:
            self._lock.unlock()
            self._owns_lock = False

    def acquire_or_activate(self) -> bool:
        if self._owns_endpoint:
            return True
        if self._lock.tryLock(0):
            self._owns_lock = True
            return self._become_primary()
        deadline = time.monotonic() + max(1.0, self.connect_timeout_ms * 4 / 1000)
        while True:
            if self._notify_existing():
                return False
            self._lock.removeStaleLockFile()
            if self._lock.tryLock(0):
                self._owns_lock = True
                return self._become_primary()
            if time.monotonic() >= deadline:
                return False
            time.sleep(.02)

    def _accept_connections(self) -> None:
        while self._server.hasPendingConnections():
            socket = self._server.nextPendingConnection()
            if socket is None:
                return
            self._clients.add(socket)
            socket.readyRead.connect(lambda current=socket: self._read_command(current))
            socket.disconnected.connect(lambda current=socket: self._drop_client(current))
            self._read_command(socket)

    def _read_command(self, socket: QLocalSocket) -> None:
        if b"activate" in bytes(socket.readAll()).lower():
            self.activateRequested.emit()

    def _drop_client(self, socket: QLocalSocket) -> None:
        self._clients.discard(socket)
        socket.deleteLater()

    def close(self) -> None:
        for socket in tuple(self._clients):
            socket.abort()
            socket.deleteLater()
        self._clients.clear()
        self._server.close()
        self._owns_endpoint = False
        self._release_lock()


class ConsolePage(QWebEnginePage):
    def javaScriptConsoleMessage(self, _level, message, _line_number, _source_id):
        print(message)


class MirrorBackend(QObject):
    mirrorStateChanged = Signal(str, bool)

    def __init__(self) -> None:
        super().__init__()
        self.manager = ScreenMirrorManager(state_callback=self._on_state)

    def _on_state(self, serial: str, ready: bool) -> None:
        self.mirrorStateChanged.emit(serial, ready)

    @Slot(str, result=str)
    def getStreamUrl(self, serial: str) -> str:
        return self.manager.stream_url(serial)

    @Slot("QVariantList")
    def syncOnlineDevices(self, serials) -> None:
        self.manager.sync_online([str(serial) for serial in serials])

    def shutdown(self) -> None:
        self.manager.shutdown()


class SchedulerBridge(QObject):
    taskEvent = Signal(str)
    shutdownComplete = Signal()
    feedAnomalyRetryRequested = Signal(str)
    OPEN, CLOSING, CLOSED = "OPEN", "CLOSING", "CLOSED"

    def __init__(self, mirror_shutdown=None) -> None:
        super().__init__()
        self._mirror_shutdown = mirror_shutdown
        self.scheduler = MasterScheduler(event_sink=self._emit_event)
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ui-task")
        self._pending: set[str] = set()
        self._futures: set[Future] = set()
        self._pending_lock = threading.RLock()
        self._waiting_manual_states: dict[str, bool] = {}
        self._feed_anomaly_episode_ids: dict[str, dict[str, object]] = {}
        self._lifecycle = self.OPEN
        self._shutdown_thread: threading.Thread | None = None
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(60000)
        self._refresh_timer.timeout.connect(self.checkDeviceDiscovery)
        self._refresh_timer.start()
        self.feedAnomalyRetryRequested.connect(self._schedule_feed_anomaly_retry)

    @property
    def lifecycle_state(self) -> str:
        with self._pending_lock: return self._lifecycle

    @property
    def ui_task_count(self) -> int:
        with self._pending_lock: return len(self._futures)

    def _can_accept_operation(self) -> bool:
        with self._pending_lock: return self._lifecycle == self.OPEN

    def _emit_raw_event(self, event: dict) -> None:
        line = event.get("line") if isinstance(event, dict) else None
        if event.get("type") == "log" and isinstance(line, str) and "COMMENT_SEND_TRACE" in line:
            print(line, flush=True)
        if self._can_accept_operation():
            self.taskEvent.emit(json.dumps(event, ensure_ascii=False))

    @staticmethod
    def _waiting_manual_incident(row: dict) -> dict[str, object]:
        field_map = {
            "serial": "serial", "worker_state": "workerState", "action_phase": "actionPhase",
            "current_page": "currentPage", "raw_page_type": "rawPageType", "page_family": "pageFamily",
            "last_policy_decision": "lastPolicyDecision", "last_policy_reason": "lastPolicyReason",
            "last_worker_error": "lastWorkerError", "recovery_stop_reason": "recoveryStopReason",
            "interaction_block_reason": "interactionBlockReason", "operation_id": "actionOperationId",
            "observation_request_id": "observationRequestId", "observation_generation": "observationGeneration",
            "task_generation": "taskGeneration", "action_binding_method": "actionBindingMethod",
            "recovery_action": "recoveryAction", "blocking_overlay_present": "blockingOverlayPresent",
            "risk_control_present": "riskControlPresent", "editable_field_present": "editableFieldPresent",
            "safe_swipe_supported": "safeSwipeSupported", "foreground_ok": "foregroundOk", "page_fresh": "pageFresh",
            "diagnostic_raw_xml": "diagnosticRawXml",
            "diagnostic_raw_xml_observation_request_id": "diagnosticRawXmlObservationRequestId",
            "diagnostic_raw_xml_generation": "diagnosticRawXmlGeneration",
            "diagnostic_raw_xml_observed_at": "diagnosticRawXmlObservedAt",
        }
        incident = {target: deepcopy(row.get(source)) for target, source in field_map.items()}
        incident["waiting_manual"] = True
        incident["timestamp"] = str(row.get("workerUpdatedAt") or datetime.now().astimezone().isoformat(timespec="milliseconds"))
        current_request = str(incident.get("observation_request_id") or "")
        raw_request = str(incident.get("diagnostic_raw_xml_observation_request_id") or "")
        current_generation = int(incident.get("observation_generation") or 0)
        raw_generation = int(incident.get("diagnostic_raw_xml_generation") or 0)
        if not current_request or current_request != raw_request or current_generation != raw_generation:
            incident["diagnostic_raw_xml"] = ""
        operation_id = str(incident.get("operation_id") or "")
        summaries = row.get("runtimeActionSummaries") if isinstance(row.get("runtimeActionSummaries"), list) else []
        action_summary = next((item for item in summaries if isinstance(item, dict) and str(item.get("operation_id") or "") == operation_id), {})
        for key in ("execution_status", "execution_reason", "adb_result", "adb_error", "adb_return_code", "confirmation_result", "terminal_classification", "failure_class"):
            incident[key] = deepcopy(action_summary.get(key))
        return incident

    @staticmethod
    def _incident_log_payload(incident: dict[str, object]) -> str:
        payload = {key: value for key, value in incident.items() if key != "diagnostic_raw_xml"}
        return json.dumps(payload, ensure_ascii=False, default=str)

    def _run_waiting_manual_capture(self, incident: dict[str, object], directory: str) -> None:
        serial = str(incident.get("serial") or "unknown")
        try:
            result = self.scheduler.capture_waiting_manual_diagnostics(incident, directory)
        except Exception as exc:
            self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} waiting_manual故障取证失败：{exc}"})
            return
        if result.get("success"):
            self._emit_raw_event({"type": "log", "line": f"[INFO] 设备{serial} waiting_manual故障取证完成：error={result.get('error_path', '')} controls={result.get('controls_path', '')} screen={result.get('screen_path', '')}"})
            return
        details = "; ".join(str(result.get(key) or "") for key in ("error_write_error", "controls_error", "screen_error") if result.get(key)) or "未知错误"
        self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} waiting_manual故障取证失败：{details}"})

    def _submit_waiting_manual_capture(self, incident: dict[str, object], directory: str) -> None:
        with self._pending_lock:
            if self._lifecycle != self.OPEN:
                return
            try:
                future = self._executor.submit(self._run_waiting_manual_capture, incident, directory)
            except RuntimeError:
                return
            self._futures.add(future)
        def done(done_future: Future) -> None:
            with self._pending_lock:
                self._futures.discard(done_future)
        future.add_done_callback(done)

    def _handle_waiting_manual_edges(self, event: dict) -> None:
        if event.get("type") != "snapshot":
            return
        summary = event.get("summary") if isinstance(event.get("summary"), dict) else {}
        rows = summary.get("devices") if isinstance(summary.get("devices"), list) else []
        for value in rows:
            if not isinstance(value, dict):
                continue
            row = deepcopy(value)
            serial = str(row.get("serial") or row.get("id") or "unknown")
            current = bool(row.get("waitingManual") or row.get("workerState") == "waiting_manual")
            previous = self._waiting_manual_states.get(serial, False)
            self._waiting_manual_states[serial] = current
            if previous and not current:
                self._emit_raw_event({"type": "log", "line": f"[INFO] 设备{serial}退出等待人工"})
                continue
            if previous or not current:
                continue
            incident = self._waiting_manual_incident(row)
            self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial}进入等待人工：{self._incident_log_payload(incident)}"})
            try:
                fields = (load_ui_config().get("ui_parameters") or {}).get("fields") or {}
            except Exception:
                fields = {}
            if not bool(fields.get("diagnostics.waiting_manual_capture_enabled")):
                continue
            directory = str(fields.get("diagnostics.waiting_manual_capture_directory") or "")
            if not directory or not Path(directory).is_dir():
                self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} waiting_manual故障取证目录无效：{directory or '未选择目录'}"})
                continue
            self._submit_waiting_manual_capture(incident, directory)

    def _finish_feed_anomaly_capture_attempt(
        self,
        episode_id: str,
        *,
        success: bool,
    ) -> None:
        schedule_retry = False
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id)
            if status is None:
                return
            status["state"] = (
                "complete"
                if success
                else "retry"
                if int(status.get("attempts") or 0)
                < _FEED_ANOMALY_CAPTURE_MAX_ATTEMPTS
                else "exhausted"
            )
            if status["state"] in {"complete", "exhausted"}:
                status.pop("incident", None)
                status.pop("retry_scheduled", None)
            elif self._lifecycle == self.OPEN and not status.get("retry_scheduled"):
                status["retry_scheduled"] = True
                schedule_retry = True
        if schedule_retry:
            self.feedAnomalyRetryRequested.emit(episode_id)

    def _schedule_feed_anomaly_retry(self, episode_id: str) -> None:
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id)
            if (
                self._lifecycle != self.OPEN
                or status is None
                or status.get("state") != "retry"
                or not status.get("retry_scheduled")
            ):
                return
        QTimer.singleShot(
            _FEED_ANOMALY_CAPTURE_RETRY_DELAY_MS,
            lambda current_episode_id=episode_id: self._retry_feed_anomaly_capture(
                current_episode_id
            ),
        )

    def _retry_feed_anomaly_capture(self, episode_id: str) -> None:
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id)
            if (
                self._lifecycle != self.OPEN
                or status is None
                or status.get("state") != "retry"
                or not status.get("retry_scheduled")
            ):
                return
            status.pop("retry_scheduled", None)
            incident = deepcopy(status.get("incident") or {})
        self._start_feed_anomaly_capture(episode_id, incident)

    def _begin_feed_anomaly_capture_attempt(self, episode_id: str) -> bool:
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id)
            if status is None:
                status = {"state": "retry", "attempts": 0}
                self._feed_anomaly_episode_ids[episode_id] = status
                if len(self._feed_anomaly_episode_ids) > 512:
                    self._feed_anomaly_episode_ids.pop(
                        next(iter(self._feed_anomaly_episode_ids))
                    )
            if status.get("state") in {"pending", "complete", "exhausted"} or status.get("retry_scheduled"):
                return False
            attempts = int(status.get("attempts") or 0)
            if attempts >= _FEED_ANOMALY_CAPTURE_MAX_ATTEMPTS:
                status["state"] = "exhausted"
                return False
            status.update(state="pending", attempts=attempts + 1)
            return True

    def _feed_anomaly_capture_payload(
        self,
        episode_id: str,
        incident: dict[str, object],
    ) -> dict[str, object]:
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id) or {}
            stored = status.get("incident")
            if isinstance(stored, dict) and stored.get("raw_xml"):
                return deepcopy(stored)
        hydrate = getattr(self.scheduler, "feed_anomaly_diagnostic_snapshot", None)
        payload = (
            hydrate(deepcopy(incident))
            if callable(hydrate)
            else deepcopy(incident)
        )
        with self._pending_lock:
            status = self._feed_anomaly_episode_ids.get(episode_id)
            if status is not None:
                status["incident"] = deepcopy(payload)
        return payload

    def _run_feed_anomaly_capture(
        self,
        episode_id: str,
        incident: dict[str, object],
        directory: str,
    ) -> None:
        serial = str(incident.get("serial") or "unknown")
        try:
            result = self.scheduler.capture_feed_anomaly_diagnostics(incident, directory)
        except Exception as exc:
            self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} Feed切换异常包导出失败：{exc}"})
            self._finish_feed_anomaly_capture_attempt(episode_id, success=False)
            return
        if result.get("success"):
            self._emit_raw_event({"type": "log", "line": f"[INFO] 设备{serial} Feed切换异常包已导出：{result.get('package_path', '')}"})
            self._finish_feed_anomaly_capture_attempt(episode_id, success=True)
            return
        self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} Feed切换异常包导出失败：{result.get('error') or '未知错误'}"})
        self._finish_feed_anomaly_capture_attempt(episode_id, success=False)

    def _submit_feed_anomaly_capture(
        self,
        episode_id: str,
        incident: dict[str, object],
        directory: str,
    ) -> bool:
        with self._pending_lock:
            if self._lifecycle != self.OPEN:
                return False
            try:
                future = self._executor.submit(
                    self._run_feed_anomaly_capture,
                    episode_id,
                    incident,
                    directory,
                )
            except RuntimeError:
                return False
            self._futures.add(future)
        def done(done_future: Future) -> None:
            with self._pending_lock:
                self._futures.discard(done_future)
        future.add_done_callback(done)
        return True

    def _start_feed_anomaly_capture(
        self,
        episode_id: str,
        incident: dict[str, object],
    ) -> None:
        if not self._begin_feed_anomaly_capture_attempt(episode_id):
            return
        capture_incident = self._feed_anomaly_capture_payload(episode_id, incident)
        desktop = resolve_desktop_directory()
        if not desktop.is_dir():
            serial = str(incident.get("serial") or "unknown")
            self._emit_raw_event({"type": "log", "line": f"[ERROR] 设备{serial} Feed切换异常包导出失败：桌面目录无效 {desktop}"})
            self._finish_feed_anomaly_capture_attempt(episode_id, success=False)
            return
        if not self._submit_feed_anomaly_capture(
            episode_id,
            capture_incident,
            str(desktop),
        ):
            self._finish_feed_anomaly_capture_attempt(episode_id, success=False)

    def _handle_feed_anomaly_edges(self, event: dict) -> None:
        if event.get("type") != "snapshot":
            return
        summary = event.get("summary") if isinstance(event.get("summary"), dict) else {}
        rows = summary.get("devices") if isinstance(summary.get("devices"), list) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            incident = row.get("feedAnomalyIncident")
            if not isinstance(incident, dict) or not incident.get("export_ready"):
                continue
            episode_id = str(incident.get("episode_id") or "")
            if not episode_id:
                continue
            self._start_feed_anomaly_capture(episode_id, incident)

    def _emit_event(self, event: dict) -> None:
        self._emit_raw_event(event)
        if self._can_accept_operation():
            self._handle_waiting_manual_edges(event)
            self._handle_feed_anomaly_edges(event)

    def _submit(self, pending: str, callback, *args) -> None:
        with self._pending_lock:
            if self._lifecycle != self.OPEN:
                return
            if pending in self._pending:
                self._emit_event({"type": "log", "line": f"[INFO] {pending} 正在执行，忽略重复点击"})
                return
            self._pending.add(pending)
            try:
                future = self._executor.submit(callback, *args)
            except RuntimeError:
                self._pending.discard(pending)
                return
            self._futures.add(future)
        def done(done_future: Future) -> None:
            with self._pending_lock:
                self._pending.discard(pending); self._futures.discard(done_future)
        future.add_done_callback(done)

    def _run(self, operation: str, target_device_ids: list[str] | None = None) -> None:
        try:
            action = {"start": self.scheduler.start_task, "stop": self.scheduler.stop_task, "pause": self.scheduler.pause_task, "resume": self.scheduler.resume_task, "force_refresh": self.scheduler.force_refresh_devices}[operation]
            result = action() if target_device_ids is None else action(target_device_ids)
            self._emit_event({"type": "result", "operation": operation, "summary": result})
            if operation == "force_refresh": self._emit_event({"type": "device_refresh_complete", "success": True, "message": "设备状态已刷新"})
        except Exception as exc:
            self._emit_event({"type": "error", "operation": operation, "message": str(exc)})
            if operation == "force_refresh": self._emit_event({"type": "device_refresh_complete", "success": False, "message": str(exc)})

    @Slot()
    def startTask(self) -> None:
        if self._can_accept_operation(): self._submit("start", self._run, "start")

    @Slot("QVariantList")
    def startSelectedDevices(self, device_ids) -> None:
        if self._can_accept_operation(): self._submit("start", self._run, "start", [str(value) for value in device_ids])

    @Slot()
    def stopTask(self) -> None:
        if self._can_accept_operation(): self._submit("stop", self._run, "stop")

    @Slot("QVariantList")
    def stopSelectedDevices(self, device_ids) -> None:
        if self._can_accept_operation(): self._submit("stop", self._run, "stop", [str(value) for value in device_ids])

    @Slot()
    def pauseTask(self) -> None:
        if self._can_accept_operation(): self._submit("pause", self._run, "pause")

    @Slot("QVariantList")
    def pauseSelectedDevices(self, device_ids) -> None:
        if self._can_accept_operation(): self._submit("pause", self._run, "pause", [str(value) for value in device_ids])

    @Slot()
    def resumeTask(self) -> None:
        if self._can_accept_operation(): self._submit("resume", self._run, "resume")

    @Slot("QVariantList")
    def resumeSelectedDevices(self, device_ids) -> None:
        if self._can_accept_operation(): self._submit("resume", self._run, "resume", [str(value) for value in device_ids])

    @Slot()
    def startDeviceDiscovery(self) -> None:
        if self._can_accept_operation(): self._submit("discovery", self.scheduler.start_device_discovery)

    @Slot()
    def forceRefreshDevices(self) -> None:
        if self._can_accept_operation():
            self._emit_event({"type": "device_refresh_started"})
            self._submit("force_refresh", self._run, "force_refresh")

    @Slot()
    def checkDeviceDiscovery(self) -> None:
        if self._can_accept_operation(): self._submit("health", self.scheduler.check_device_discovery)

    @Slot(result=str)
    def selectDiagnosticDirectory(self) -> str:
        return str(QFileDialog.getExistingDirectory(None, "选择 waiting_manual 故障取证目录", "") or "")

    @Slot(str, result=str)
    def diagnosticDirectoryStatus(self, directory: str) -> str:
        if not directory:
            return "未选择目录"
        return "已设置" if Path(directory).is_dir() else "目录无效"
    @Slot(str)
    def saveConfig(self, payload: str) -> None:
        if self._can_accept_operation(): self._submit("config", self._save_config, payload)

    def _save_config(self, payload: str) -> None:
        try:
            saved = save_ui_config(json.loads(payload))
            self._emit_event({"type": "config_saved", "success": True, "message": "配置保存成功", "config": saved})
        except Exception as exc:
            self._emit_event({"type": "config_saved", "success": False, "message": str(exc)})

    @Slot(str, "QVariantList")
    def saveConfigAndStart(self, payload: str, device_ids) -> None:
        if self._can_accept_operation(): self._submit("save_and_start", self._save_and_start, payload, [str(value) for value in device_ids])

    def _save_and_start(self, payload: str, target_device_ids: list[str]) -> None:
        try:
            saved = save_ui_config(json.loads(payload))
            self._emit_event({"type": "config_saved", "success": True, "message": "配置保存成功", "config": saved})
            self._emit_event({"type": "result", "operation": "start", "summary": self.scheduler.start_task(target_device_ids or None)})
        except Exception as exc:
            self._emit_event({"type": "config_saved", "success": False, "message": str(exc)})

    @Slot()
    def loadConfig(self) -> None:
        if self._can_accept_operation(): self._submit("load_config", self._load_config)

    def _load_config(self) -> None:
        try: self._emit_event({"type": "config_loaded", "config": load_ui_config()})
        except Exception as exc: self._emit_event({"type": "config_loaded", "config": {}, "message": str(exc)})

    def shutdown(self) -> None:
        with self._pending_lock:
            if self._lifecycle != self.OPEN: return
            self._lifecycle = self.CLOSING
        self._refresh_timer.stop()
        self._shutdown_thread = threading.Thread(target=self._shutdown_worker, name="ui-shutdown", daemon=True)
        self._shutdown_thread.start()

    def _shutdown_worker(self) -> None:
        try:
            cancel = getattr(self.scheduler, "cancel", None)
            stop_discovery = getattr(self.scheduler, "stop_device_discovery", None)
            if cancel: cancel()
            if stop_discovery: stop_discovery()
            self._executor.shutdown(wait=True, cancel_futures=True)
            shutdown = getattr(self.scheduler, "shutdown", None)
            if shutdown: shutdown()
        finally:
            if self._mirror_shutdown:
                try: self._mirror_shutdown()
                except Exception: pass
            with self._pending_lock:
                self._pending.clear(); self._futures.clear(); self._lifecycle = self.CLOSED
            self.shutdownComplete.emit()


class MatrixSchedulerWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self._close_ready = False
        self.setWindowTitle("矩阵任务控制台 / Matrix Scheduler UI")
        self.resize(1366, 768); self.setMinimumSize(1180, 680)
        self.view = QWebEngineView(self); self.view.setPage(ConsolePage(self.view))
        self.view.settings().setAttribute(QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls, True)
        self.mirror_backend = MirrorBackend()
        self.bridge = SchedulerBridge(self.mirror_backend.shutdown); self.bridge.shutdownComplete.connect(self._finish_close)
        self.device_manager_bridge = DeviceManagerBridge(self.bridge.scheduler)
        self.channel = QWebChannel(self.view.page()); self.channel.registerObject("backend", self.bridge); self.channel.registerObject("mirrorBackend", self.mirror_backend); self.channel.registerObject("deviceManagerBackend", self.device_manager_bridge); self.view.page().setWebChannel(self.channel)
        self.view.setUrl(QUrl.fromLocalFile(str(Path(__file__).resolve().parent / "ui_web" / "index.html")))
        self.setCentralWidget(self.view)

    def center_on_screen(self) -> None:
        screen = QGuiApplication.primaryScreen()
        if screen:
            frame = self.frameGeometry(); frame.moveCenter(screen.availableGeometry().center()); self.move(frame.topLeft())

    @Slot()
    def activate_from_secondary(self) -> None:
        if self.isMinimized():
            self.showNormal()
        elif not self.isVisible():
            self.show()
        self.raise_()
        self.activateWindow()

    def _finish_close(self) -> None:
        self._close_ready = True; self.close()

    def closeEvent(self, event) -> None:
        if self._close_ready:
            event.accept(); return
        event.ignore(); self.device_manager_bridge.shutdown(); self.bridge.shutdown()


def run_ui(argv=None, *, application_factory=QApplication, guard_factory=SingleInstanceGuard, window_factory=MatrixSchedulerWindow) -> int:
    app = application_factory(list(sys.argv if argv is None else argv))
    guard = guard_factory(SINGLE_INSTANCE_SERVER_NAME)
    if not guard.acquire_or_activate():
        guard.close()
        return 0
    try:
        window = window_factory()
        guard.activateRequested.connect(window.activate_from_secondary)
        window.center_on_screen()
        window.show()
        return int(app.exec())
    finally:
        guard.close()


def main() -> None:
    raise SystemExit(run_ui())


if __name__ == "__main__":
    main()
