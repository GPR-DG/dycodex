from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
from typing import Callable
from urllib.parse import quote, unquote

import cv2
import scrcpy


FrameEncoder = Callable[[object], bytes | None]
StateCallback = Callable[[str, bool], None]


def _encode_jpeg(frame: object) -> bytes | None:
    ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return encoded.tobytes() if ok else None


class _MirrorSession:
    def __init__(
        self,
        serial: str,
        client_factory: Callable[..., object],
        encoder: FrameEncoder,
        state_callback: StateCallback,
        retry_delay: float,
        retry_delay_max: float,
    ) -> None:
        self.serial = serial
        self._client_factory = client_factory
        self._encoder = encoder
        self._state_callback = state_callback
        self._retry_delay = retry_delay
        self._retry_delay_max = retry_delay_max
        self._stop_event = threading.Event()
        self._lock = threading.RLock()
        self.frame_changed = threading.Condition(self._lock)
        self.latest_jpeg: bytes | None = None
        self.frame_version = 0
        self.ready = False
        self.client: object | None = None
        self.thread = threading.Thread(target=self._run, name=f"mirror-{serial}", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _set_ready(self, ready: bool) -> None:
        changed = False
        with self._lock:
            if self.ready != ready:
                self.ready = ready
                changed = True
        if changed:
            self._state_callback(self.serial, ready)

    def _on_frame(self, frame: object) -> None:
        if frame is None or self._stop_event.is_set():
            return
        try:
            jpeg = self._encoder(frame)
        except Exception:
            return
        if not jpeg:
            return
        with self.frame_changed:
            self.latest_jpeg = jpeg
            self.frame_version += 1
            self.frame_changed.notify_all()
        self._set_ready(True)

    def _run(self) -> None:
        delay = self._retry_delay
        while not self._stop_event.is_set():
            client = None
            try:
                client = self._client_factory(
                    device=self.serial,
                    max_width=640,
                    bitrate=2_000_000,
                    max_fps=12,
                    block_frame=False,
                    stay_awake=False,
                    connection_timeout=3000,
                )
                with self._lock:
                    self.client = client
                client.add_listener(scrcpy.EVENT_FRAME, self._on_frame)
                client.start(threaded=False)
            except Exception:
                pass
            finally:
                self._set_ready(False)
                if client is not None:
                    try:
                        client.stop()
                    except Exception:
                        pass
                with self._lock:
                    if self.client is client:
                        self.client = None
            if self._stop_event.wait(delay):
                break
            delay = min(self._retry_delay_max, max(self._retry_delay, delay * 2))

    def stop(self, wait: bool = True) -> None:
        self._stop_event.set()
        with self.frame_changed:
            client = self.client
            self.frame_changed.notify_all()
        if client is not None:
            try:
                client.stop()
            except Exception:
                pass
        self._set_ready(False)
        if wait and self.thread.is_alive() and self.thread is not threading.current_thread():
            self.thread.join(timeout=5)

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()


class _MirrorHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class ScreenMirrorManager:
    def __init__(
        self,
        client_factory: Callable[..., object] = scrcpy.Client,
        encoder: FrameEncoder = _encode_jpeg,
        state_callback: StateCallback | None = None,
        retry_delay: float = 1.0,
        retry_delay_max: float = 8.0,
    ) -> None:
        self._client_factory = client_factory
        self._encoder = encoder
        self._state_callback = state_callback or (lambda _serial, _ready: None)
        self._retry_delay = retry_delay
        self._retry_delay_max = retry_delay_max
        self._lock = threading.RLock()
        self._sessions: dict[str, _MirrorSession] = {}
        self._retired: list[_MirrorSession] = []
        self._shutdown = threading.Event()
        manager = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                prefix = "/mirror/"
                if not self.path.startswith(prefix) or not self.path.endswith(".mjpg"):
                    self.send_error(404)
                    return
                serial = unquote(self.path[len(prefix):-len(".mjpg")])
                session = manager._get_session(serial)
                if session is None:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.send_header("Pragma", "no-cache")
                self.send_header("Connection", "close")
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.end_headers()
                version = 0
                try:
                    while not manager._shutdown.is_set() and not session.stopped:
                        with session.frame_changed:
                            session.frame_changed.wait_for(
                                lambda: session.frame_version > version or session.stopped or manager._shutdown.is_set(),
                                timeout=1,
                            )
                            if session.stopped or manager._shutdown.is_set():
                                break
                            if session.frame_version <= version or session.latest_jpeg is None:
                                continue
                            frame = session.latest_jpeg
                            version = session.frame_version
                        self.wfile.write(
                            b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                            + str(len(frame)).encode("ascii")
                            + b"\r\n\r\n"
                            + frame
                            + b"\r\n"
                        )
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass

            def log_message(self, _format: str, *_args: object) -> None:
                return

        self._server = _MirrorHTTPServer(("127.0.0.1", 0), Handler)
        self._port = int(self._server.server_address[1])
        self._server_thread = threading.Thread(target=self._server.serve_forever, name="mirror-http", daemon=True)
        self._server_thread.start()

    def _get_session(self, serial: str) -> _MirrorSession | None:
        with self._lock:
            return self._sessions.get(serial)

    def stream_url(self, serial: str) -> str:
        serial = str(serial).strip()
        if not serial:
            return ""
        with self._lock:
            if self._shutdown.is_set():
                return ""
            session = self._sessions.get(serial)
            if session is None:
                session = _MirrorSession(
                    serial,
                    self._client_factory,
                    self._encoder,
                    self._state_callback,
                    self._retry_delay,
                    self._retry_delay_max,
                )
                self._sessions[serial] = session
                session.start()
        return f"http://127.0.0.1:{self._port}/mirror/{quote(serial, safe='')}.mjpg"

    def sync_online(self, serials: list[str]) -> None:
        online = {str(serial).strip() for serial in serials if str(serial).strip()}
        with self._lock:
            removed = [self._sessions.pop(serial) for serial in tuple(self._sessions) if serial not in online]
            self._retired.extend(removed)
        for session in removed:
            session.stop(wait=False)
        self._reap_retired()

    def _reap_retired(self) -> None:
        with self._lock:
            self._retired = [session for session in self._retired if session.thread.is_alive()]

    def latest_frame(self, serial: str) -> bytes | None:
        session = self._get_session(serial)
        if session is None:
            return None
        with session.frame_changed:
            return session.latest_jpeg

    @property
    def session_count(self) -> int:
        with self._lock:
            return len(self._sessions)

    @property
    def server_thread_alive(self) -> bool:
        return self._server_thread.is_alive()

    @property
    def worker_thread_alive(self) -> bool:
        with self._lock:
            sessions = list(self._sessions.values()) + list(self._retired)
        return any(session.thread.is_alive() for session in sessions)

    def shutdown(self) -> None:
        if self._shutdown.is_set():
            return
        self._shutdown.set()
        with self._lock:
            sessions = list(self._sessions.values()) + self._retired
            self._sessions.clear()
            self._retired = []
        for session in sessions:
            session.stop(wait=False)
        for session in sessions:
            session.stop(wait=True)
        self._server.shutdown()
        self._server.server_close()
        if self._server_thread.is_alive() and self._server_thread is not threading.current_thread():
            self._server_thread.join(timeout=5)
