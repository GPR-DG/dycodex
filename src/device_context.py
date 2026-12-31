from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from device_status import DeviceStatus
from geometry import ScreenSize, SystemInsets


@dataclass(frozen=True)
class DeviceConfig:
    serial: str
    profile: str | None = None
    enabled: bool = True


@dataclass
class DeviceContext:
    serial: str
    adb_state: str = "unknown"
    status: DeviceStatus = DeviceStatus.UNKNOWN
    message: str = ""
    configured_profile: str | None = None
    screen_size: ScreenSize | None = None
    profile_name: str | None = None
    profile_data: dict[str, Any] = field(default_factory=dict)
    system_insets: SystemInsets = field(default_factory=SystemInsets)
    log_dir: Path | None = None
    screenshot_dir: Path | None = None

    @property
    def is_usable(self) -> bool:
        return self.status == DeviceStatus.ONLINE
