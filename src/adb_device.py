from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import shutil
import subprocess


@dataclass(frozen=True)
class AdbDevice:
    serial: str
    state: str


@dataclass(frozen=True)
class CommandResult:
    ok: bool
    message: str
    stdout: str = ""
    stderr: str = ""
    selected_serial: str | None = None
    executable: str | None = None
    returncode: int | None = None
    timed_out: bool = False
    timeout_seconds: float | None = None


def find_adb(adb_path: str | Path | None = None) -> str | None:
    if adb_path:
        path = Path(adb_path)
        if path.exists():
            return str(path)
        return None
    return shutil.which("adb")


def run_adb(args: list[str], timeout: int = 10, adb_path: str | Path | None = None) -> CommandResult:
    adb = find_adb(adb_path)
    if not adb:
        if adb_path:
            return CommandResult(False, f"未找到配置的 adb：{adb_path}")
        return CommandResult(False, "未找到 adb：请安装 Android Platform Tools，并把 adb 加入 PATH。")

    try:
        completed = subprocess.run(
            [adb, *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else str(exc.stdout or "")
        stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else str(exc.stderr or "")
        return CommandResult(False, f"adb 命令超时：{adb} {' '.join(args)}", stdout[-1000:], stderr[-1000:], executable=adb, timed_out=True, timeout_seconds=float(timeout))
    except OSError as exc:
        return CommandResult(False, f"adb 执行失败：{exc}", executable=adb, timeout_seconds=float(timeout))

    ok = completed.returncode == 0
    message = "adb 命令执行成功" if ok else "adb 命令执行失败"
    return CommandResult(ok, message, completed.stdout.strip(), completed.stderr.strip(), executable=adb, returncode=completed.returncode, timeout_seconds=float(timeout))


def run_device_adb(
    serial: str,
    args: list[str],
    timeout: int = 10,
    adb_path: str | Path | None = None,
) -> CommandResult:
    return run_adb(["-s", serial, *args], timeout=timeout, adb_path=adb_path)


def list_devices(timeout: int = 10, adb_path: str | Path | None = None, long: bool = False) -> tuple[list[AdbDevice], CommandResult]:
    result = run_adb(["devices", "-l"] if long else ["devices"], timeout=timeout, adb_path=adb_path)
    if not result.ok:
        return [], result

    devices: list[AdbDevice] = []
    for line in result.stdout.splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        if len(parts) >= 2:
            devices.append(AdbDevice(serial=parts[0], state=parts[1]))
    return devices, result


def _contains_any(text: str, markers: list[str]) -> bool:
    return any(marker in text for marker in markers)


def is_locked_or_screen_off(serial: str, timeout: int = 10, adb_path: str | Path | None = None) -> bool:
    try:
        power = run_device_adb(serial, ["shell", "dumpsys", "power"], timeout=timeout, adb_path=adb_path)
        power_text = power.stdout.lower()
        if power.ok and _contains_any(power_text, [
            "state=off",
            "display power: state=off",
            "mwakefulness=asleep",
            "wakefulness=asleep",
            "screenon=false",
            "mscreenon=false",
            "interactive=false",
        ]):
            return True

        window = run_device_adb(serial, ["shell", "dumpsys", "window"], timeout=timeout, adb_path=adb_path)
        window_text = window.stdout.lower()
        if window.ok and _contains_any(window_text, [
            "mshowinglockscreen=true",
            "mdreaminglockscreen=true",
            "showing=true",
            "isstatusbarkeyguard=true",
            "mkeyguardshowing=true",
        ]):
            return True

        trust = run_device_adb(serial, ["shell", "dumpsys", "trust"], timeout=timeout, adb_path=adb_path)
        trust_text = trust.stdout.lower()
        if trust.ok and _contains_any(trust_text, [
            "device locked: true",
            "isdeviceunlocking=false",
            "secure=true",
        ]):
            return True
    except Exception:
        return False
    return False


def check_adb_device(
    preferred_serial: str | None = None,
    timeout: int = 10,
    adb_path: str | Path | None = None,
) -> CommandResult:
    devices, result = list_devices(timeout=timeout, adb_path=adb_path)
    if not result.ok:
        return result

    online = [device for device in devices if device.state == "device"]
    if preferred_serial:
        matched = [device for device in online if device.serial == preferred_serial]
        if matched:
            return CommandResult(True, f"已识别指定手机：{preferred_serial}", result.stdout, selected_serial=preferred_serial)
        return CommandResult(False, f"未识别到指定手机：{preferred_serial}。请检查 USB 调试授权。", result.stdout)

    if online:
        selected = online[0].serial
        return CommandResult(True, f"已自动选择手机：{selected}", result.stdout, selected_serial=selected)
    if devices:
        states = ", ".join(f"{device.serial}:{device.state}" for device in devices)
        return CommandResult(False, f"adb 已运行，但手机未处于 device 状态：{states}", result.stdout)
    return CommandResult(False, "adb 未识别到手机。请连接手机、开启 USB 调试并授权。", result.stdout)
