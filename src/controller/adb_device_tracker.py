from __future__ import annotations

from collections.abc import Callable
import inspect
from pathlib import Path
import subprocess
import threading
import time
from typing import Any

from adb_device import AdbDevice, CommandResult, find_adb, list_devices


DeviceCallback = Callable[..., None]
LogCallback = Callable[[str, str], None]


def parse_track_devices_batch(text: str) -> list[AdbDevice]:
    """Parse a complete ``track-devices`` listing, never an individual line."""
    devices: list[AdbDevice] = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        parts = line.strip().split()
        if len(parts) >= 2 and parts[0] != "List" and parts[1] in {"device", "unauthorized", "offline"}:
            devices.append(AdbDevice(serial=parts[0], state=parts[1]))
    return sorted(devices, key=lambda device: device.serial)


def device_fingerprint(devices: list[AdbDevice]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((device.serial, device.state) for device in devices))


class AdbDeviceTracker:
    """Event-driven tracker whose published state is always an atomic ADB snapshot.

    ``adb track-devices`` is a streaming notification transport.  Its textual
    framing is not reliable enough across ADB versions to treat each received
    line as a device list.  A completed notification therefore triggers one
    controlled ``adb devices -l`` read; only that full read is published.
    """

    def __init__(self, adb_path: str | Path | None, *, on_devices: DeviceCallback, on_log: LogCallback | None = None, scanner: Callable[..., tuple[list[AdbDevice], CommandResult]] = list_devices, popen_factory: Callable[..., Any] = subprocess.Popen, monotonic: Callable[[], float] = time.monotonic, sleeper: Callable[[float], None] = time.sleep) -> None:
        self.adb_path = adb_path
        self.on_devices = on_devices
        self.on_log = on_log or (lambda _level, _message: None)
        self.scanner = scanner
        self.popen_factory = popen_factory
        self.monotonic = monotonic
        self.sleeper = sleeper
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._process: Any = None
        self._fingerprint: tuple[tuple[str, str], ...] | None = None
        self._generation = 0
        self._last_output = 0.0
        self._last_error = ""

    def is_running(self) -> bool:
        with self._lock:
            return bool(self._thread and self._thread.is_alive() and self._process and self._process.poll() is None)

    def start(self) -> None:
        with self._lock:
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="adb-device-tracker", daemon=True)
            self._thread.start()
        self.request_snapshot(force_emit=True)

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            process, thread = self._process, self._thread
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except Exception:
                process.kill()
        if thread and thread is not threading.current_thread():
            thread.join(timeout=3)
        with self._lock:
            self._process = None
            self._thread = None

    def _scan(self, source: str) -> tuple[list[AdbDevice], CommandResult]:
        try:
            from controller.adb_resource_manager import AdbPriority
            priority = AdbPriority.REFRESH if source == "refresh" else AdbPriority.DISCOVERY
            return self.scanner(timeout=10, adb_path=self.adb_path, long=True, priority=priority)
        except TypeError:
            return self.scanner(timeout=10, adb_path=self.adb_path, long=True)

    def request_snapshot(self, *, force_emit: bool = False, source: str = "snapshot") -> dict[str, Any]:
        if self._stop.is_set():
            return {"devices": [], "result": CommandResult(False, "设备监听已停止")}
        devices, result = self._scan(source)
        if result.ok:
            self._publish(devices, force_emit, source)
        return {"devices": devices, "result": result}

    def health_check(self) -> bool:
        with self._lock:
            healthy = bool(self._thread and self._thread.is_alive() and self._process and self._process.poll() is None)
            stale = self._last_output and self.monotonic() - self._last_output > 120
        if healthy and not stale:
            return True
        self.request_snapshot(source="health")
        if not healthy:
            self.start()
        return False

    def _notify(self, devices: list[AdbDevice], changed: bool, source: str, generation: int) -> None:
        # Existing lightweight test fakes use the old three-argument callback.
        try:
            inspect.signature(self.on_devices).bind(devices, changed, source, generation)
        except TypeError:
            self.on_devices(devices, changed, source)
        else:
            self.on_devices(devices, changed, source, generation)

    def _publish(self, devices: list[AdbDevice], force_emit: bool, source: str) -> None:
        ordered = sorted(devices, key=lambda device: device.serial)
        fingerprint = device_fingerprint(ordered)
        with self._lock:
            changed = fingerprint != self._fingerprint
            if changed:
                self._fingerprint = fingerprint
                self._generation += 1
            generation = self._generation
            self._last_output = self.monotonic()
        if changed or force_emit:
            self._notify(ordered, changed, source, generation)

    def _confirm_track_event(self) -> None:
        # This is event-triggered, not a periodic poll.  It turns the stream
        # notification into one authoritative full-device snapshot.
        self.request_snapshot(source="tracker")

    def _spawn(self, adb: str, long: bool) -> Any:
        args = [adb, "track-devices", "-l"] if long else [adb, "track-devices"]
        return self.popen_factory(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1, shell=False)

    def _drain_stderr(self, process: Any) -> None:
        try:
            for _line in iter(process.stderr.readline, ""):
                if self._stop.is_set():
                    return
        except Exception:
            return

    def _run_stream(self, process: Any) -> None:
        # Buffer all lines for a listing.  The buffer is intentionally not
        # published: headers/blank lines vary by platform, so publication uses
        # the atomic confirmation above rather than a partial stream batch.
        batch: list[str] = []
        in_batch = False
        for line in iter(process.stdout.readline, ""):
            if self._stop.is_set():
                break
            normalized = line.rstrip("\r\n")
            if normalized.startswith("List of devices attached"):
                if in_batch:
                    self._confirm_track_event()
                batch, in_batch = [], True
            elif in_batch and not normalized.strip():
                self._confirm_track_event()
                batch, in_batch = [], False
            elif in_batch:
                batch.append(normalized)
        if in_batch and batch:
            self._confirm_track_event()

    def _run(self) -> None:
        adb = find_adb(self.adb_path)
        if not adb:
            self.on_log("WARN", "未找到 adb，设备监听未启动")
            return
        delays = (1, 2, 5, 10, 30)
        delay_index = 0
        interrupted = False
        use_long = True
        while not self._stop.is_set():
            try:
                process = self._spawn(adb, use_long)
            except OSError as exc:
                message = f"ADB 设备监听中断，正在尝试恢复：{exc}"
                if message != self._last_error:
                    self._last_error = message
                    self.on_log("WARN", message)
                interrupted = True
                self.sleeper(delays[min(delay_index, len(delays) - 1)])
                delay_index += 1
                continue
            with self._lock:
                self._process = process
            if interrupted:
                self.on_log("INFO", "ADB 设备监听已恢复")
                self._last_error = ""
                interrupted = False
            threading.Thread(target=self._drain_stderr, args=(process,), daemon=True).start()
            self._run_stream(process)
            if self._stop.is_set():
                break
            if use_long and process.poll() not in (None, 0):
                use_long = False
            message = "ADB 设备监听中断，正在尝试恢复"
            if message != self._last_error:
                self._last_error = message
                self.on_log("WARN", message)
            interrupted = True
            self.sleeper(delays[min(delay_index, len(delays) - 1)])
            delay_index += 1
        with self._lock:
            self._process = None
