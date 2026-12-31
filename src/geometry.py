from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ScreenSize:
    width: int
    height: int

    def validate(self) -> None:
        if self.width <= 0 or self.height <= 0:
            raise ValueError(f"Invalid screen size: {self.width}x{self.height}")


@dataclass(frozen=True)
class SystemInsets:
    status_bar: int = 0
    nav_bar: int = 0
    left: int = 0
    right: int = 0
    orientation: str = "portrait"

    @classmethod
    def from_profile(cls, profile_data: dict[str, Any] | None, fallback: dict[str, Any] | None = None) -> SystemInsets:
        data = dict(fallback or {})
        if profile_data:
            data.update(profile_data.get("system_insets", {}) or {})
        return cls(
            status_bar=max(0, int(data.get("status_bar", 0))),
            nav_bar=max(0, int(data.get("nav_bar", 0))),
            left=max(0, int(data.get("left", 0))),
            right=max(0, int(data.get("right", 0))),
            orientation=str(data.get("orientation", "portrait")),
        )


def clamp_ratio(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def ratio_to_pixel(
    x_ratio: float,
    y_ratio: float,
    size: ScreenSize,
    insets: SystemInsets | None = None,
) -> tuple[int, int]:
    size.validate()
    insets = insets or SystemInsets()
    usable_left = min(insets.left, size.width - 1)
    usable_right = max(usable_left, size.width - 1 - insets.right)
    usable_top = min(insets.status_bar, size.height - 1)
    usable_bottom = max(usable_top, size.height - 1 - insets.nav_bar)
    x = round(usable_left + clamp_ratio(x_ratio) * (usable_right - usable_left))
    y = round(usable_top + clamp_ratio(y_ratio) * (usable_bottom - usable_top))
    return int(x), int(y)


def ratio_swipe_to_pixels(
    start_ratio: tuple[float, float],
    end_ratio: tuple[float, float],
    size: ScreenSize,
    insets: SystemInsets | None = None,
) -> tuple[int, int, int, int]:
    start_x, start_y = ratio_to_pixel(start_ratio[0], start_ratio[1], size, insets)
    end_x, end_y = ratio_to_pixel(end_ratio[0], end_ratio[1], size, insets)
    return start_x, start_y, end_x, end_y
