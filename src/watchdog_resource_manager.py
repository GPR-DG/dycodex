from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, field, fields
import hashlib
import itertools
import json
import threading
import time
from typing import Any


PRIORITIES = ("P0", "P1", "P2", "P3")


@dataclass(frozen=True)
class WatchdogResourceConfig:
    foreground_check_max_concurrent: int = 30
    back_max_concurrent: int = 30
    quick_observe_max_concurrent: int = 20
    full_observe_io_max_concurrent: int = 6
    page_classify_cpu_max_concurrent: int = 4
    app_start_max_concurrent: int = 5
    resource_acquire_timeout_seconds_default: float = 0.8
    foreground_acquire_timeout_seconds: float = 0.8
    back_acquire_timeout_seconds: float = 0.5
    full_observe_io_acquire_timeout_seconds: float = 1.5
    page_classify_cpu_acquire_timeout_seconds: float = 1.5
    app_start_acquire_timeout_seconds: float = 2.0
    quick_observe_timeouts: dict[str, float] | None = None
    deferred_retry_delays: dict[str, tuple[float, float]] | None = None
    resource_pool_queue_warning_thresholds: dict[str, int] | None = None
    unknown_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.quick_observe_timeouts is None:
            object.__setattr__(self, "quick_observe_timeouts", {"P0": 0.3, "P1": 0.6, "P2": 1.0, "P3": 1.5})
        if self.deferred_retry_delays is None:
            object.__setattr__(
                self,
                "deferred_retry_delays",
                {"P0": (0.05, 0.15), "P1": (0.1, 0.25), "P2": (0.25, 0.5), "P3": (0.5, 1.0)},
            )
        if self.resource_pool_queue_warning_thresholds is None:
            object.__setattr__(
                self,
                "resource_pool_queue_warning_thresholds",
                {
                    "foreground_check_pool": 50,
                    "back_pool": 50,
                    "quick_observe_pool": 30,
                    "full_observe_io_pool": 15,
                    "page_classify_cpu_pool": 15,
                    "app_start_pool": 10,
                },
            )

    @classmethod
    def from_mapping(cls, mapping: dict[str, object]) -> "WatchdogResourceConfig":
        direct = {
            "foreground_check_max_concurrent",
            "back_max_concurrent",
            "quick_observe_max_concurrent",
            "full_observe_io_max_concurrent",
            "page_classify_cpu_max_concurrent",
            "app_start_max_concurrent",
            "resource_pool_queue_warning_thresholds",
        }
        milliseconds = {
            "resource_acquire_timeout_ms_default": "resource_acquire_timeout_seconds_default",
            "foreground_acquire_timeout_ms": "foreground_acquire_timeout_seconds",
            "back_acquire_timeout_ms": "back_acquire_timeout_seconds",
            "full_observe_io_acquire_timeout_ms": "full_observe_io_acquire_timeout_seconds",
            "page_classify_cpu_acquire_timeout_ms": "page_classify_cpu_acquire_timeout_seconds",
            "app_start_acquire_timeout_ms": "app_start_acquire_timeout_seconds",
        }
        quick_keys = {f"quick_observe_{priority.lower()}_acquire_timeout_ms": priority for priority in PRIORITIES}
        values = {key: mapping[key] for key in direct if key in mapping}
        recognized = set(values)
        for source, target in milliseconds.items():
            if source in mapping:
                values[target] = float(mapping[source]) / 1000.0
                recognized.add(source)
        quick = {
            priority: float(mapping[source]) / 1000.0
            for source, priority in quick_keys.items()
            if source in mapping
        }
        if quick:
            values["quick_observe_timeouts"] = quick
            recognized.update(source for source in quick_keys if source in mapping)
        accepted = {item.name for item in fields(cls)} - {"unknown_keys"}
        values = {key: value for key, value in values.items() if key in accepted}
        values["unknown_keys"] = tuple(sorted(set(mapping) - recognized))
        return cls(**values)


@dataclass(frozen=True)
class ResourcePoolStats:
    pool_name: str
    max_concurrent: int
    current_in_use: int
    peak_in_use: int
    waiting_queue_length: int
    acquire_timeout_count: int
    token_release_count: int
    timeout_release_count: int
    warning_triggered: bool

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ResourceAcquireResult:
    serial: str
    pool_name: str
    acquired: bool
    timed_out: bool = False
    deferred_retry: bool = False
    waited_seconds: float = 0.0
    busy_wait: bool = False
    rejected_reason: str = ""

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


class ResourceToken:
    def __init__(self, pool: "WatchdogResourcePool | None", result: ResourceAcquireResult) -> None:
        self._pool = pool
        self._released = False
        self._operation_timed_out = False
        self.result = result

    @property
    def acquired(self) -> bool:
        return self.result.acquired

    @property
    def timed_out(self) -> bool:
        return self.result.timed_out

    @property
    def deferred_retry(self) -> bool:
        return self.result.deferred_retry

    @property
    def waited_seconds(self) -> float:
        return self.result.waited_seconds

    @property
    def busy_wait(self) -> bool:
        return self.result.busy_wait

    @property
    def serial(self) -> str:
        return self.result.serial

    def mark_operation_timed_out(self) -> None:
        self._operation_timed_out = True

    def release(self) -> None:
        if self.acquired and not self._released and self._pool is not None:
            self._pool.release(operation_timed_out=self._operation_timed_out)
            self._released = True

    def __enter__(self) -> "ResourceToken":
        return self

    def __exit__(self, *_: Any) -> None:
        self.release()


class WatchdogResourcePool:
    def __init__(self, name: str, max_concurrent: int, acquire_timeout_seconds: float, queue_warning_threshold: int) -> None:
        self.name = name
        self.max_concurrent = max(1, int(max_concurrent))
        self.acquire_timeout_seconds = max(0.0, float(acquire_timeout_seconds))
        self.queue_warning_threshold = max(1, int(queue_warning_threshold))
        self._semaphore = threading.BoundedSemaphore(self.max_concurrent)
        self._stats_lock = threading.Lock()
        self.current_in_use = 0
        self.peak_in_use = 0
        self.waiting_queue_length = 0
        self.acquire_timeout_count = 0
        self.token_release_count = 0
        self.timeout_release_count = 0
        self.warning_triggered = False
        self.logs: list[dict[str, object]] = []

    def _snapshot_unlocked(self) -> dict[str, object]:
        return ResourcePoolStats(
            pool_name=self.name,
            max_concurrent=self.max_concurrent,
            current_in_use=self.current_in_use,
            peak_in_use=self.peak_in_use,
            waiting_queue_length=self.waiting_queue_length,
            acquire_timeout_count=self.acquire_timeout_count,
            token_release_count=self.token_release_count,
            timeout_release_count=self.timeout_release_count,
            warning_triggered=self.warning_triggered,
        ).to_dict()

    def _update_warning_unlocked(self) -> None:
        self.warning_triggered = self.waiting_queue_length >= self.queue_warning_threshold

    def acquire(self, serial: str, *, timeout_seconds: float | None = None) -> ResourceToken:
        timeout = self.acquire_timeout_seconds if timeout_seconds is None else max(0.0, float(timeout_seconds))
        with self._stats_lock:
            self.waiting_queue_length += 1
            was_warning = self.warning_triggered
            self._update_warning_unlocked()
            if self.warning_triggered and not was_warning:
                self.logs.append({**self._snapshot_unlocked(), "event": "resource_pool_warning"})
        started = time.monotonic()
        acquired = self._semaphore.acquire(timeout=timeout)
        waited = min(time.monotonic() - started, timeout)
        with self._stats_lock:
            self.waiting_queue_length = max(0, self.waiting_queue_length - 1)
            self._update_warning_unlocked()
            if acquired:
                self.current_in_use += 1
                self.peak_in_use = max(self.peak_in_use, self.current_in_use)
            else:
                self.acquire_timeout_count += 1
            self.logs.append(self._snapshot_unlocked())
        result = ResourceAcquireResult(
            serial=serial,
            pool_name=self.name,
            acquired=acquired,
            timed_out=not acquired,
            deferred_retry=not acquired,
            waited_seconds=waited,
            busy_wait=False,
        )
        return ResourceToken(self, result)

    def release(self, *, operation_timed_out: bool = False) -> None:
        with self._stats_lock:
            self.current_in_use = max(0, self.current_in_use - 1)
            self.token_release_count += 1
            if operation_timed_out:
                self.timeout_release_count += 1
            self._update_warning_unlocked()
            self.logs.append(self._snapshot_unlocked())
        self._semaphore.release()

    def stats(self) -> dict[str, object]:
        with self._stats_lock:
            return self._snapshot_unlocked()


@dataclass(frozen=True)
class PriorityTask:
    payload: object
    priority: str
    serial: str = ""
    ready_at: float = 0.0
    sequence: int = field(default=0, compare=False)


QueuedTask = PriorityTask


class WatchdogPriorityQueue:
    """Strict P0-P3 priority with per-priority serial round-robin and delayed readiness."""

    def __init__(self) -> None:
        self._seq = itertools.count()
        self._queues = {priority: deque() for priority in PRIORITIES}
        self._last_serial = {priority: "" for priority in PRIORITIES}
        self._lock = threading.Lock()

    def __len__(self) -> int:
        with self._lock:
            return sum(len(queue) for queue in self._queues.values())

    def submit(
        self,
        payload: object,
        priority: str = "P1",
        serial: str = "",
        *,
        ready_at: float = 0.0,
    ) -> PriorityTask:
        if priority not in self._queues:
            raise ValueError(f"invalid priority: {priority}")
        task = PriorityTask(payload, priority, serial, ready_at, next(self._seq))
        with self._lock:
            self._queues[priority].append(task)
        return task

    def defer(self, payload: object, priority: str, serial: str, delay_seconds: float) -> PriorityTask:
        return self.submit(payload, priority, serial, ready_at=time.monotonic() + max(0.0, delay_seconds))

    def pop_next(self, *, now: float | None = None) -> PriorityTask:
        current = time.monotonic() if now is None else now
        with self._lock:
            for priority in PRIORITIES:
                queue = self._queues[priority]
                ready = [task for task in queue if task.ready_at <= current]
                if not ready:
                    continue
                last_serial = self._last_serial[priority]
                selected = next((task for task in ready if task.serial and task.serial != last_serial), ready[0])
                queue.remove(selected)
                self._last_serial[priority] = selected.serial
                return selected
        raise IndexError("no ready task")

    def remove_serial(self, serial: str) -> int:
        with self._lock:
            removed = 0
            for priority, queue in list(self._queues.items()):
                kept = deque(task for task in queue if task.serial != serial)
                removed += len(queue) - len(kept)
                self._queues[priority] = kept
            return removed

    def clear(self) -> None:
        with self._lock:
            for queue in self._queues.values():
                queue.clear()


PrioritySerialQueue = WatchdogPriorityQueue


class WatchdogResourceManager:
    """Offline resource pools; all waits time out and enqueue deferred retry without device I/O."""

    def __init__(self, config: WatchdogResourceConfig | None = None) -> None:
        self.config = config or WatchdogResourceConfig()
        limits = {
            "foreground_check_pool": self.config.foreground_check_max_concurrent,
            "back_pool": self.config.back_max_concurrent,
            "quick_observe_pool": self.config.quick_observe_max_concurrent,
            "full_observe_io_pool": self.config.full_observe_io_max_concurrent,
            "page_classify_cpu_pool": self.config.page_classify_cpu_max_concurrent,
            "app_start_pool": self.config.app_start_max_concurrent,
        }
        self.pools = {
            name: WatchdogResourcePool(
                name,
                limit,
                self._timeout_for(name, "P1"),
                self.config.resource_pool_queue_warning_thresholds.get(name, 1),
            )
            for name, limit in limits.items()
        }
        self.quick_observe_queue = WatchdogPriorityQueue()
        self.deferred_retry_queue = WatchdogPriorityQueue()
        self._excluded_serials: set[str] = set()
        self._excluded_lock = threading.Lock()
        self.global_stop_all_triggered = False
        self.shutdown_called = False

    def _timeout_for(self, pool_name: str, priority: str) -> float:
        return {
            "foreground_check_pool": self.config.foreground_acquire_timeout_seconds,
            "back_pool": self.config.back_acquire_timeout_seconds,
            "quick_observe_pool": self.config.quick_observe_timeouts.get(
                priority, self.config.resource_acquire_timeout_seconds_default
            ),
            "full_observe_io_pool": self.config.full_observe_io_acquire_timeout_seconds,
            "page_classify_cpu_pool": self.config.page_classify_cpu_acquire_timeout_seconds,
            "app_start_pool": self.config.app_start_acquire_timeout_seconds,
        }.get(pool_name, self.config.resource_acquire_timeout_seconds_default)

    @property
    def resource_logs(self) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        for pool in self.pools.values():
            rows.extend(pool.logs)
        return rows

    def exclude_serial(self, serial: str) -> None:
        with self._excluded_lock:
            self._excluded_serials.add(serial)

    def is_serial_eligible(self, serial: str) -> bool:
        with self._excluded_lock:
            return serial not in self._excluded_serials

    def acquire(self, serial: str, pool_name: str, *, priority: str = "P1", hold: bool = False, defer_on_timeout: bool = True) -> ResourceToken:
        if not self.is_serial_eligible(serial):
            return ResourceToken(
                None,
                ResourceAcquireResult(serial, pool_name, False, rejected_reason="serial_excluded"),
            )
        token = self.pools[pool_name].acquire(serial, timeout_seconds=self._timeout_for(pool_name, priority))
        if token.timed_out and defer_on_timeout:
            low, high = self.config.deferred_retry_delays.get(priority, (0.1, 0.2))
            delay = (low + high) / 2.0
            self.deferred_retry_queue.defer(
                {"pool_name": pool_name, "serial": serial}, priority, serial, delay
            )
        elif not hold:
            token.release()
        return token

    def cancel_deferred(self, serial: str) -> int:
        # Remove deferred work that has no consumer in the UI observation path.
        with self.deferred_retry_queue._lock:
            removed = 0
            for priority, queue in self.deferred_retry_queue._queues.items():
                kept = deque(task for task in queue if task.serial != serial)
                removed += len(queue) - len(kept)
                self.deferred_retry_queue._queues[priority] = kept
            return removed

    def clear_deferred(self) -> None:
        self.deferred_retry_queue.clear()

    def deferred_count(self) -> int:
        return len(self.deferred_retry_queue)

    def shutdown(self) -> None:
        self.clear_deferred()
        self.shutdown_called = True

    def diagnostics(self) -> dict[str, object]:
        pools = {name: pool.stats() for name, pool in self.pools.items()}
        return {
            "config": asdict(self.config),
            "config_fingerprint": hashlib.sha256(json.dumps(asdict(self.config), sort_keys=True, default=str).encode()).hexdigest(),
            "current_in_use": sum(int(item["current_in_use"]) for item in pools.values()),
            "waiting": sum(int(item["waiting_queue_length"]) for item in pools.values()),
            "deferred": self.deferred_count(),
            "timeout_count": sum(int(item["acquire_timeout_count"]) for item in pools.values()),
            "pools": pools,
            "shutdown": self.shutdown_called,
        }

    def stats(self, pool_name: str) -> dict[str, object]:
        return self.pools[pool_name].stats()

    def drain_ready_deferred_retries(
        self,
        now: float | None = None,
        max_items: int | None = None,
    ) -> list[PriorityTask]:
        if max_items is not None and max_items <= 0:
            return []
        ready: list[PriorityTask] = []
        limit = max_items if max_items is not None else len(self.deferred_retry_queue)
        for _ in range(limit):
            try:
                ready.append(self.deferred_retry_queue.pop_next(now=now))
            except IndexError:
                break
        return ready
