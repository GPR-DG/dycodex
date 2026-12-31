from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import time
from typing import Any


@dataclass(frozen=True)
class ObservationRateConfig:
    fast_interval: float = .8
    full_verify_interval: float = 10.0
    bootstrap_interval: float = .6
    burst_interval: float = .6
    stable_interval: float = 2.5
    max_burst: int = 3
    stable_confirmation_count: int = 2
    degraded_stable_confirmation_count: int = 3
    stable_confidence_threshold: float = .8
    max_result_staleness: float = 3.0
    error_backoff_initial: float = 1.0
    error_backoff_max: float = 6.0
    max_full_per_minute: int = 30


class ObservationRateController:
    def __init__(self, config: ObservationRateConfig) -> None:
        self.config, self.mode = config, "BOOTSTRAP"
        self.last_page = ""; self.stable_count = self.burst_count = self.error_count = 0
        self.next_full_at = 0.0; self.last_full_at = 0.0; self.last_full_verify_at = 0.0
        self._full_times: deque[float] = deque()

    def should_full_observe(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        while self._full_times and current - self._full_times[0] >= 60: self._full_times.popleft()
        due = current >= self.next_full_at or (self.last_full_at and current - self.last_full_at >= self.config.max_result_staleness)
        return due and len(self._full_times) < self.config.max_full_per_minute

    def should_full_verify(self, now: float | None = None) -> bool:
        current = time.monotonic() if now is None else now
        return not self.last_full_verify_at or current - self.last_full_verify_at >= self.config.full_verify_interval

    def record(self, result: Any, *, full_observe: bool, full_verify: bool, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        if full_verify: self.last_full_verify_at = current
        if not full_observe: return
        if result.transient or result.cancelled: return
        self._full_times.append(current); self.last_full_at = current
        if result.timed_out or (result.error_code and not result.transient):
            self.mode = "ERROR_BACKOFF"; self.error_count += 1
            delay = min(self.config.error_backoff_max, self.config.error_backoff_initial * (2 ** max(0, self.error_count - 1)))
        else:
            self.error_count = 0
            identity = str(getattr(result, "stable_identity", "") or result.raw_page_type or result.page_type)
            numeric = getattr(result, "classification_confidence", None)
            if numeric is None and result.page_type in {"feed", "live", "live_preview_in_feed"}: numeric = result.confidence
            blocked = result.page_type in {"unknown", "ambiguous", "loading", "risk_page"} or str(result.raw_page_type).startswith("ambiguous_")
            unstable = blocked or not bool(getattr(result, "stability_eligible", True)) or (numeric is not None and numeric < self.config.stable_confidence_threshold)
            changed = bool(self.last_page and identity != self.last_page)
            if unstable or changed:
                self.mode = "BURST"; self.burst_count = min(self.config.max_burst, self.burst_count + 1); self.stable_count = 0
                self.last_full_verify_at = 0.0
                delay = self.config.burst_interval if self.burst_count < self.config.max_burst else self.config.stable_interval
            else:
                self.stable_count += 1; self.burst_count = 0
                confirmations = self.config.degraded_stable_confirmation_count if "degraded" in identity else self.config.stable_confirmation_count
                if self.stable_count >= confirmations: self.mode = "STABLE"; delay = self.config.stable_interval
                else: self.mode = "BOOTSTRAP"; delay = self.config.bootstrap_interval
            self.last_page = identity
        self.next_full_at = current + delay

    def reset(self) -> None:
        self.mode = "BOOTSTRAP"; self.stable_count = self.burst_count = self.error_count = 0; self.next_full_at = self.last_full_at = self.last_full_verify_at = 0.0

    def apply_stable_interval(self, interval: float, now: float | None = None) -> None:
        if self.mode == "STABLE": self.next_full_at = (time.monotonic() if now is None else now) + max(self.config.stable_interval, float(interval))

    def force_full(self, mode: str = "BURST") -> None:
        self.mode = mode; self.next_full_at = 0.0; self.stable_count = 0
