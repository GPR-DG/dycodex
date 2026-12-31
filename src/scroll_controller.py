from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import base64
import logging
import re
import shlex
import subprocess
import threading
import time
from typing import Mapping

try:
    import uiautomator2
except ImportError:  # pragma: no cover - optional Unicode input runtime
    uiautomator2 = None

from adb_device import find_adb
from config import AppConfig, load_profile_for_resolution


logger = logging.getLogger(__name__)
_UNICODE_IME_ID = "com.github.uiautomator/.AdbKeyboard"


@dataclass(frozen=True)
class ScrollResult:
    serial: str
    ok: bool
    elapsed_seconds: float = 0.0
    message: str = ""
    command_used: str = ""
    timed_out: bool = False
    return_code: int | None = None
    stderr: str = ""
    stdout: str = ""
    double_tap_interval_planned_ms: int | None = None
    double_tap_interval_actual_ms: int | None = None
    tap_count: int | None = None
    tap_gaps_planned_ms: tuple[int, ...] | None = None


class ScrollController:
    def scroll_next(self, serial: str, plan: Mapping[str, object] | None = None) -> ScrollResult:
        raise NotImplementedError


def _parse_wm_size(output: str) -> tuple[int, int] | None:
    def unique_labeled(label: str) -> tuple[int, int] | None:
        matches = {
            (int(width), int(height))
            for width, height in re.findall(
                rf"^\s*{label}\s+size\s*:\s*(\d+)\s*x\s*(\d+)\s*$",
                output or "",
                flags=re.IGNORECASE | re.MULTILINE,
            )
            if int(width) > 0 and int(height) > 0
        }
        return next(iter(matches)) if len(matches) == 1 else None

    override = unique_labeled("Override")
    if override is not None:
        return override
    if re.search(r"^\s*Override\s+size\s*:", output or "", re.IGNORECASE | re.MULTILINE):
        return None

    physical = unique_labeled("Physical")
    if physical is not None:
        return physical
    if re.search(r"^\s*Physical\s+size\s*:", output or "", re.IGNORECASE | re.MULTILINE):
        return None

    plain = re.fullmatch(r"\s*(\d+)\s*x\s*(\d+)\s*", output or "")
    if not plain:
        return None
    size = int(plain.group(1)), int(plain.group(2))
    return size if size[0] > 0 and size[1] > 0 else None


class _UnicodeInputSession:
    def __init__(self, device: object, original_ime: str) -> None:
        self.device = device
        self.original_ime = original_ime

    def restore(self) -> bool:
        if not self.original_ime:
            return False
        try:
            current_ime = str(self.device.current_ime() or "")
        except Exception:
            current_ime = ""
            logger.warning("unicode_ime_restore_probe_failed")
        if current_ime != self.original_ime:
            commands = (
                ["ime", "set", self.original_ime],
                [
                    "settings",
                    "put",
                    "secure",
                    "default_input_method",
                    self.original_ime,
                ],
            )
            for command in commands:
                try:
                    self.device.shell(command)
                except Exception:
                    logger.warning(
                        "unicode_ime_restore_command_failed command=%s",
                        " ".join(command[:2]),
                    )
        try:
            return str(self.device.current_ime() or "") == self.original_ime
        except Exception:
            logger.warning("unicode_ime_restore_verification_failed")
            return False


class _UnicodePrepareState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.users = 0


class AdbSwipeScrollController(ScrollController):
    def __init__(
        self,
        config: AppConfig,
        start_ratio: tuple[float, float] | None = None,
        end_ratio: tuple[float, float] | None = None,
        duration_ms: int = 350,
    ) -> None:
        self.config = config
        self.start_ratio = start_ratio
        self.end_ratio = end_ratio
        self.duration_ms = max(1, int(duration_ms))
        self._size_cache: dict[str, tuple[int, int]] = {}
        self._unicode_sessions: dict[str, _UnicodeInputSession] = {}
        self._unicode_prepare_locks: dict[str, _UnicodePrepareState] = {}
        self._unicode_sessions_lock = threading.RLock()

    def scroll_next(self, serial: str, plan: Mapping[str, object] | None = None) -> ScrollResult:
        started = time.monotonic()
        adb = find_adb(self.config.adb_path)
        if not adb:
            return ScrollResult(serial=serial, ok=False, message="adb not found")
        try:
            fallback_size = None
            if plan is not None:
                try:
                    fallback_size = (int(plan["screen_width"]), int(plan["screen_height"]))
                except (KeyError, TypeError, ValueError):
                    pass
            width, height = self._screen_size(serial, adb, fallback_size=fallback_size)
            if plan is not None:
                x1, y1, x2, y2, duration_ms = self._validated_plan_pixels(plan, width, height)
            else:
                start_ratio, end_ratio = self._ratios_for_size(width, height)
                x1, y1 = self._ratio_to_pixel(start_ratio, width, height)
                x2, y2 = self._ratio_to_pixel(end_ratio, width, height)
                duration_ms = self.duration_ms
            command = [
                adb,
                "-s",
                serial,
                "shell",
                "input",
                "swipe",
                str(x1),
                str(y1),
                str(x2),
                str(y2),
                str(duration_ms),
            ]
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.scroll_command_timeout_seconds,
                check=False,
            )
            elapsed = time.monotonic() - started
            ok = completed.returncode == 0
            return ScrollResult(
                serial=serial,
                ok=ok,
                elapsed_seconds=elapsed,
                message="scroll ok" if ok else "scroll command failed",
                command_used=self._safe_command(command),
                timed_out=False,
                return_code=completed.returncode,
                stdout=completed.stdout,
                stderr=completed.stderr,
            )
        except subprocess.TimeoutExpired as exc:
            return ScrollResult(
                serial=serial,
                ok=False,
                elapsed_seconds=time.monotonic() - started,
                message="scroll command timeout",
                command_used=self._safe_command(exc.cmd if isinstance(exc.cmd, list) else []),
                timed_out=True,
                return_code=None,
                stdout=str(exc.stdout or ""),
                stderr=str(exc.stderr or ""),
            )
        except Exception as exc:
            return ScrollResult(
                serial=serial,
                ok=False,
                elapsed_seconds=time.monotonic() - started,
                message=f"{type(exc).__name__}: {exc}",
                command_used="",
                timed_out=False,
                return_code=None,
            )

    def double_tap(
        self,
        serial: str,
        x: int,
        y: int,
        *,
        screen_size: tuple[int, int],
    ) -> ScrollResult:
        return self._tap_sequence(
            serial,
            x,
            y,
            screen_size=screen_size,
            count=2,
        )

    def experimental_tap_sequence(
        self,
        serial: str,
        x: int,
        y: int,
        *,
        screen_size: tuple[int, int],
        tap_count: int,
        gaps_ms: tuple[int, ...],
    ) -> ScrollResult:
        if type(tap_count) is not int or not 2 <= tap_count <= 9:
            raise ValueError("tap_count must be an integer from 2 through 9")
        gaps = tuple(gaps_ms)
        if len(gaps) != tap_count - 1:
            raise ValueError("gaps_ms must contain one gap per tap boundary")
        if any(type(gap) is not int or gap < 0 for gap in gaps):
            raise ValueError("gaps_ms must contain non-negative integers")
        if gaps[0] != 40:
            raise ValueError("the first tap gap must be 40 ms")
        return self._tap_sequence(
            serial,
            x,
            y,
            screen_size=screen_size,
            count=tap_count,
            gaps_ms=gaps,
            trust_screen_size=True,
        )

    def tap_point(
        self,
        serial: str,
        x: int,
        y: int,
        *,
        screen_size: tuple[int, int],
    ) -> ScrollResult:
        return self._tap_sequence(serial, x, y, screen_size=screen_size, count=1)

    @staticmethod
    def supports_text(text: str) -> bool:
        return bool(text) and all(character.isprintable() for character in text)

    def begin_text_input(self, serial: str) -> bool:
        if uiautomator2 is None:
            return False
        with self._unicode_sessions_lock:
            if serial in self._unicode_sessions:
                return True
        prepare = self._retain_unicode_prepare_state(serial)
        device = None
        original_ime = ""
        try:
            with prepare.lock:
                with self._unicode_sessions_lock:
                    if serial in self._unicode_sessions:
                        return True
                try:
                    device = uiautomator2.connect(serial)
                    if not callable(getattr(device, "_must_broadcast", None)):
                        raise RuntimeError("unicode broadcast backend unavailable")
                    original_ime = str(device.current_ime() or "")
                    if not original_ime or original_ime.casefold() == "null":
                        original_ime = ""
                        raise RuntimeError("original IME unavailable")
                    device.set_input_ime(True)
                    if str(device.current_ime() or "") != _UNICODE_IME_ID:
                        raise RuntimeError("unicode IME not ready")
                    with self._unicode_sessions_lock:
                        self._unicode_sessions[serial] = _UnicodeInputSession(
                            device,
                            original_ime,
                        )
                    return True
                except Exception:
                    if device is not None and original_ime:
                        if not _UnicodeInputSession(device, original_ime).restore():
                            logger.error(
                                "unicode_ime_prepare_rollback_failed serial=%s",
                                serial,
                            )
                    return False
        finally:
            self._release_unicode_prepare_state(serial, prepare)

    def _retain_unicode_prepare_state(self, serial: str) -> _UnicodePrepareState:
        with self._unicode_sessions_lock:
            prepare = self._unicode_prepare_locks.get(serial)
            if prepare is None:
                prepare = _UnicodePrepareState()
                self._unicode_prepare_locks[serial] = prepare
            prepare.users += 1
            return prepare

    def _release_unicode_prepare_state(
        self,
        serial: str,
        prepare: _UnicodePrepareState,
    ) -> None:
        with self._unicode_sessions_lock:
            prepare.users -= 1
            if prepare.users == 0 and serial not in self._unicode_sessions:
                if self._unicode_prepare_locks.get(serial) is prepare:
                    self._unicode_prepare_locks.pop(serial, None)

    def finish_text_input(self, serial: str) -> bool:
        prepare = self._retain_unicode_prepare_state(serial)
        try:
            with prepare.lock:
                with self._unicode_sessions_lock:
                    session = self._unicode_sessions.pop(serial, None)
                if session is None:
                    return True
                restored = session.restore()
                if not restored:
                    logger.error("unicode_ime_restore_failed serial=%s", serial)
                return restored
        finally:
            self._release_unicode_prepare_state(serial, prepare)

    def close(self) -> None:
        with self._unicode_sessions_lock:
            serials = tuple(self._unicode_sessions)
        for serial in serials:
            self.finish_text_input(serial)

    def input_text(self, serial: str, text: str) -> ScrollResult:
        started = time.monotonic()
        if len(text) != 1 or not self.supports_text(text):
            return ScrollResult(serial=serial, ok=False, message="single printable character required")
        if text.isascii():
            adb = find_adb(self.config.adb_path)
            if not adb:
                return ScrollResult(serial=serial, ok=False, message="adb not found")
            remote_value = "%s" if text == " " else text
            command = [adb, "-s", serial, "shell", f"input text {shlex.quote(remote_value)}"]
            try:
                completed = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=self.config.scroll_command_timeout_seconds,
                    check=False,
                )
                return ScrollResult(
                    serial=serial,
                    ok=completed.returncode == 0,
                    elapsed_seconds=time.monotonic() - started,
                    message="input ok" if completed.returncode == 0 else "input command failed",
                    command_used=self._safe_command(command),
                    return_code=completed.returncode,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                )
            except subprocess.TimeoutExpired as exc:
                return ScrollResult(
                    serial=serial,
                    ok=False,
                    elapsed_seconds=time.monotonic() - started,
                    message="input command timeout",
                    command_used=self._safe_command(command),
                    timed_out=True,
                    stdout=str(exc.stdout or ""),
                    stderr=str(exc.stderr or ""),
                )
            except Exception as exc:
                return ScrollResult(
                    serial=serial,
                    ok=False,
                    elapsed_seconds=time.monotonic() - started,
                    message=f"{type(exc).__name__}: {exc}",
                    command_used=self._safe_command(command),
                )

        if not self.begin_text_input(serial):
            return ScrollResult(serial=serial, ok=False, message="unicode input backend unavailable")
        prepare = self._retain_unicode_prepare_state(serial)
        try:
            with prepare.lock:
                with self._unicode_sessions_lock:
                    session = self._unicode_sessions.get(serial)
                if session is None or not self._broadcast_unicode_character(session, text):
                    return ScrollResult(
                        serial=serial,
                        ok=False,
                        message="unicode input backend unavailable",
                    )
                return ScrollResult(
                    serial=serial,
                    ok=True,
                    elapsed_seconds=time.monotonic() - started,
                    message="unicode input ok",
                    command_used="uiautomator2 AdbKeyboard ADB_KEYBOARD_INPUT_TEXT",
                    return_code=0,
                )
        except Exception as exc:
            return ScrollResult(
                serial=serial,
                ok=False,
                elapsed_seconds=time.monotonic() - started,
                message=f"{type(exc).__name__}: {exc}",
                command_used="uiautomator2 AdbKeyboard ADB_KEYBOARD_INPUT_TEXT",
            )
        finally:
            self._release_unicode_prepare_state(serial, prepare)

    @staticmethod
    def _broadcast_unicode_character(
        session: _UnicodeInputSession,
        text: str,
    ) -> bool:
        broadcast = getattr(session.device, "_must_broadcast", None)
        if not callable(broadcast):
            return False
        encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
        broadcast("ADB_KEYBOARD_INPUT_TEXT", {"text": encoded})
        return True

    def _tap_sequence(
        self,
        serial: str,
        x: int,
        y: int,
        *,
        screen_size: tuple[int, int],
        count: int,
        gaps_ms: tuple[int, ...] | None = None,
        trust_screen_size: bool = False,
    ) -> ScrollResult:
        started = time.monotonic()
        adb = find_adb(self.config.adb_path)
        if not adb:
            return ScrollResult(serial=serial, ok=False, message="adb not found")
        command: list[str | Path] = []
        try:
            width, height = self._screen_size(
                serial,
                adb,
                fallback_size=screen_size,
                trust_fallback=trust_screen_size,
            )
            point = int(x), int(y)
            if not (0 <= point[0] < width and 0 <= point[1] < height):
                raise ValueError("tap point is outside the current screen")
            if count >= 2:
                gaps = gaps_ms if gaps_ms is not None else (40,)
                remote_path = "/data/local/tmp/dycodex_double_tap.txt"
                events = [f"Tap({point[0]},{point[1]},0)"]
                for gap in gaps:
                    events.extend((f"UserWait({gap})", f"Tap({point[0]},{point[1]},0)"))
                monkey_script = (
                    "type= user\\n"
                    f"count= {2 * count - 1}\\n"
                    "speed= 1.0\\n"
                    "start data >>\\n"
                    + "\\n".join(events)
                    + "\\n"
                )
                atomic_script = (
                    f"printf '{monkey_script}' > {remote_path}"
                    f" && monkey -f {remote_path} 1 >/dev/null 2>&1"
                    "; action_rc=$?"
                    "; dumpsys input | sed -n"
                    " -e '/^  RecentQueue:/,/PendingEvent:/p'"
                    " -e '/MIUIRecentQueue:/,/^Knock Service State:/p'"
                    f"; rm -f {remote_path}"
                    "; exit $action_rc"
                )
                command = [
                    adb,
                    "-s",
                    serial,
                    "shell",
                    atomic_script,
                ]
            else:
                command = [
                    adb, "-s", serial, "shell", "input", "tap",
                    str(point[0]), str(point[1]),
                ]
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.config.scroll_command_timeout_seconds,
                check=False,
            )
            actual_interval = (
                self._device_double_tap_interval_ms(
                    completed.stdout,
                    tap_count=count,
                )
                if count >= 2
                else None
            )
            if completed.returncode != 0:
                return ScrollResult(
                    serial=serial,
                    ok=False,
                    elapsed_seconds=time.monotonic() - started,
                    message="tap command failed",
                    command_used=self._safe_command(command),
                    return_code=completed.returncode,
                    stdout=completed.stdout,
                    stderr=completed.stderr,
                    double_tap_interval_actual_ms=actual_interval,
                    tap_count=count if gaps_ms is not None else None,
                    tap_gaps_planned_ms=gaps_ms,
                )
            return ScrollResult(
                serial=serial,
                ok=True,
                elapsed_seconds=time.monotonic() - started,
                message="double tap ok" if count == 2 else "tap ok",
                command_used=self._safe_command(command),
                return_code=0,
                double_tap_interval_actual_ms=actual_interval,
                tap_count=count if gaps_ms is not None else None,
                tap_gaps_planned_ms=gaps_ms,
            )
        except subprocess.TimeoutExpired as exc:
            return ScrollResult(
                serial=serial,
                ok=False,
                elapsed_seconds=time.monotonic() - started,
                message="tap command timeout",
                command_used=self._safe_command(
                    exc.cmd if isinstance(exc.cmd, list) else command
                ),
                timed_out=True,
                stdout=str(exc.stdout or ""),
                stderr=str(exc.stderr or ""),
            )
        except Exception as exc:
            return ScrollResult(
                serial=serial,
                ok=False,
                elapsed_seconds=time.monotonic() - started,
                message=f"{type(exc).__name__}: {exc}",
                command_used=self._safe_command(command),
            )

    @staticmethod
    def _device_double_tap_interval_ms(
        output: str,
        *,
        tap_count: int = 2,
    ) -> int | None:
        recent = re.search(
            r"RecentQueue:\s*length=\d+(.*?)\n\s*PendingEvent:",
            output or "",
            flags=re.DOTALL,
        )
        if recent is None:
            return None
        events = re.findall(
            r"MotionEvent\(action=(DOWN|UP)\),\s*age=(\d+)ms",
            recent.group(1),
        )
        event_count = 2 * max(2, int(tap_count))
        sequence = events[-event_count:]
        if len(sequence) == event_count and [
            action for action, _ in sequence
        ] == ["DOWN", "UP"] * (event_count // 2):
            first_up_age = int(sequence[1][1])
            second_down_age = int(sequence[2][1])
            interval = first_up_age - second_down_age
            return interval if interval >= 0 else None

        miui = re.search(
            r"MIUIRecentQueue:.*?(?=\nKnock Service State:|\Z)",
            output or "",
            flags=re.DOTALL,
        )
        if miui is None:
            return None
        down_times = re.findall(
            r"MotionEvent\(action=0\)\s+eventTime:(\d+)[^\n]*\bInjected\b",
            miui.group(0),
        )
        latest = down_times[-max(2, int(tap_count)):]
        if len(latest) != max(2, int(tap_count)):
            return None
        interval = int(latest[1]) - int(latest[0])
        return interval if interval >= 0 else None

    @staticmethod
    def _validated_plan_pixels(
        plan: Mapping[str, object],
        width: int,
        height: int,
    ) -> tuple[int, int, int, int, int]:
        if plan.get("validation_status") != "valid":
            raise ValueError("swipe plan was not validated")
        if plan.get("source") != "dynamic":
            raise ValueError("swipe plan source is not allowed")
        try:
            plan_width = int(plan["screen_width"])
            plan_height = int(plan["screen_height"])
            start_x = int(plan["start_x"])
            start_y = int(plan["start_y"])
            end_x = int(plan["end_x"])
            end_y = int(plan["end_y"])
            duration_ms = int(plan["duration_ms"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError("swipe plan fields are invalid") from exc
        if (plan_width, plan_height) != (width, height):
            raise ValueError("swipe plan screen size changed")
        if not (
            0 <= start_x < width
            and 0 <= end_x < width
            and 0 <= start_y < height
            and 0 <= end_y < height
            and end_y < start_y
            and 50 <= duration_ms <= 2000
        ):
            raise ValueError("swipe plan coordinates or duration are invalid")
        return start_x, start_y, end_x, end_y, duration_ms

    def _screen_size(
        self,
        serial: str,
        adb: str,
        *,
        fallback_size: tuple[int, int] | None = None,
        trust_fallback: bool = False,
    ) -> tuple[int, int]:
        dynamic_size = (
            (int(fallback_size[0]), int(fallback_size[1]))
            if fallback_size and fallback_size[0] > 0 and fallback_size[1] > 0
            else None
        )
        cached = self._size_cache.get(serial)
        if cached is not None and (dynamic_size is None or cached == dynamic_size):
            return cached
        if trust_fallback and dynamic_size is not None:
            self._size_cache[serial] = dynamic_size
            return dynamic_size

        probed: tuple[int, int] | None = None
        try:
            completed = subprocess.run(
                [adb, "-s", serial, "shell", "wm", "size"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=min(3.0, self.config.scroll_command_timeout_seconds),
                check=False,
            )
            if completed.returncode == 0:
                probed = _parse_wm_size(completed.stdout or "")
        except Exception:
            pass

        if probed is not None and dynamic_size is not None and probed != dynamic_size:
            raise ValueError("screen size conflicts with swipe plan")
        size = probed or dynamic_size
        if size is None:
            raise ValueError("screen size unavailable")
        self._size_cache[serial] = size
        return size

    def _ratios_for_size(self, width: int, height: int) -> tuple[tuple[float, float], tuple[float, float]]:
        _, profile, exists = load_profile_for_resolution(width, height)
        ratios = dict(profile.get("ratios") or {}) if exists else {}
        start = self.start_ratio or tuple(ratios.get("swipe_up_start") or (0.5, 0.78))
        end = self.end_ratio or tuple(ratios.get("swipe_up_end") or (0.5, 0.22))
        if len(start) != 2 or len(end) != 2:
            raise ValueError("swipe profile ratios must contain two values")
        return (float(start[0]), float(start[1])), (float(end[0]), float(end[1]))

    @staticmethod
    def _ratio_to_pixel(ratio: tuple[float, float], width: int, height: int) -> tuple[int, int]:
        x_ratio = max(0.0, min(1.0, float(ratio[0])))
        y_ratio = max(0.0, min(1.0, float(ratio[1])))
        return round((width - 1) * x_ratio), round((height - 1) * y_ratio)

    @staticmethod
    def _safe_command(command: list[str | Path]) -> str:
        return " ".join(str(part) for part in command)
