from __future__ import annotations

from enum import Enum


class DeviceStatus(str, Enum):
    ONLINE = "ONLINE"
    UNAUTHORIZED = "UNAUTHORIZED"
    OFFLINE = "OFFLINE"
    LOCKED_OR_SCREEN_OFF = "LOCKED_OR_SCREEN_OFF"
    CONNECT_FAILED = "CONNECT_FAILED"
    MISSING = "MISSING"
    UNKNOWN = "UNKNOWN"


def status_from_adb_state(state: str | None) -> DeviceStatus:
    if state == "device":
        return DeviceStatus.ONLINE
    if state == "unauthorized":
        return DeviceStatus.UNAUTHORIZED
    if state == "offline":
        return DeviceStatus.OFFLINE
    if state == "missing":
        return DeviceStatus.MISSING
    return DeviceStatus.UNKNOWN
