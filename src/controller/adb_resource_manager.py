from __future__ import annotations

from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import IntEnum
from itertools import count
from queue import Empty, PriorityQueue
import threading
import time
from typing import Any, Callable


class AdbPriority(IntEnum):
    STOP = 0
    CLEANUP = 1
    START = 10
    REFRESH = 20
    DISCOVERY = 30
    WORKER = 40


class ResourceQueueFull(RuntimeError):
    pass


@dataclass
class _Task:
    serial: str
    priority: int
    callback: Callable[[], Any]
    cancel_event: threading.Event | None
    future: Future
    enqueued_monotonic: float


@dataclass
class _Lane:
    tasks: deque[_Task] = field(default_factory=deque)
    running: bool = False
    queued: bool = False


class AdbResourceManager:
    """One lifecycle-owned ADB quota with serial lanes and priority dispatch."""

    _SAFE_WORKER_COUNT = 15

    def __init__(self, max_concurrent: int = 10, queue_size: int = 1000) -> None:
        self.max_concurrent = max(1, min(self._SAFE_WORKER_COUNT, int(max_concurrent or 10)))
        self.queue_size = max(1, int(queue_size))
        self._queue: PriorityQueue[tuple[int, int, _Task]] = PriorityQueue(self.queue_size)
        self._seq = count()
        self._guard = threading.RLock()
        self._changed = threading.Condition(self._guard)
        self._state = "OPEN"
        self._limit = self.max_concurrent
        self._active = self._pending = 0
        self._active_by_priority: dict[int, int] = {}
        self._priority_limits: dict[int, int] = {}
        self._submitted = self._executed = self._completed = 0
        self._cancelled = self._failed = 0
        self._submitted_by_priority: dict[int, int] = {}
        self._lanes: dict[str, _Lane] = {}
        self._wait_samples_ms: deque[int] = deque(maxlen=128)
        self._execution_samples_ms: deque[int] = deque(maxlen=128)
        self._executor = ThreadPoolExecutor(max_workers=self._SAFE_WORKER_COUNT, thread_name_prefix="adb-resource")
        self.worker_count = self._SAFE_WORKER_COUNT
        self._dispatcher = threading.Thread(target=self._dispatch, name="adb-dispatcher", daemon=True)
        self._dispatcher.start()

    def set_limit(self, value: int) -> None:
        with self._changed:
            self._limit = max(1, min(self._SAFE_WORKER_COUNT, int(value or 1)))
            self._changed.notify_all()

    def set_priority_limit(self, priority: AdbPriority, value: int | None) -> None:
        with self._changed:
            key = int(priority)
            if value is None:
                self._priority_limits.pop(key, None)
            else:
                self._priority_limits[key] = max(1, min(self._SAFE_WORKER_COUNT, int(value)))
            self._changed.notify_all()

    def _head_dispatchable_locked(self) -> bool:
        if self._queue.empty() or self._active >= self._limit:
            return False
        task = self._queue.queue[0][2]
        limit = self._priority_limits.get(task.priority)
        return limit is None or self._active_by_priority.get(task.priority, 0) < limit

    def submit(self, serial: str, priority: AdbPriority, callback: Callable[[], Any], cancel_event: threading.Event | None = None) -> Future:
        if threading.current_thread().name.startswith("adb-resource"):
            raise RuntimeError("ADB resource worker cannot recursively submit work")
        future = Future()
        task = _Task(str(serial), int(priority), callback, cancel_event, future, time.monotonic())
        with self._changed:
            if self._state != "OPEN":
                future.set_exception(RuntimeError("ADB 资源管理器已关闭"))
                return future
            if self._pending - self._active >= self.queue_size:
                raise ResourceQueueFull("ADB 调度队列已满")
            lane = self._lanes.setdefault(task.serial, _Lane())
            lane.tasks.append(task)
            self._pending += 1
            self._submitted += 1
            self._submitted_by_priority[task.priority] = self._submitted_by_priority.get(task.priority, 0) + 1
            self._enqueue_locked(lane)
            self._changed.notify_all()
        return future

    def estimate_wait_ms(
        self,
        serial: str,
        priority: AdbPriority,
        *,
        fallback_service_ms: int = 300,
    ) -> int:
        """Return a conservative in-memory wait estimate without reserving a slot."""
        with self._guard:
            fallback = max(1, min(5000, int(fallback_service_ms or 300)))
            ordered = sorted(self._execution_samples_ms)
            execution_p95 = (
                int(ordered[max(0, min(len(ordered) - 1, ((len(ordered) * 95 + 99) // 100) - 1))])
                if ordered
                else 0
            )
            service_ms = max(fallback, execution_p95)
            priority_value = int(priority)
            lane = self._lanes.get(str(serial))
            lane_ahead = len(lane.tasks) if lane else 0
            eligible_queued = sum(
                1
                for existing_lane in self._lanes.values()
                for index, task in enumerate(existing_lane.tasks)
                if not (existing_lane.running and index == 0)
                and task.priority <= priority_value
            )
            priority_limit = self._priority_limits.get(priority_value, self._limit)
            available = min(
                max(0, self._limit - self._active),
                max(0, priority_limit - self._active_by_priority.get(priority_value, 0)),
            )
            global_ahead = max(0, eligible_queued - available + 1)
            capacity = max(1, min(self._limit, priority_limit))
            waves = (global_ahead + capacity - 1) // capacity
            return max(lane_ahead * service_ms, waves * service_ms)

    def _enqueue_locked(self, lane: _Lane) -> None:
        if not lane.running and not lane.queued and lane.tasks:
            task = lane.tasks[0]
            self._queue.put_nowait((task.priority, next(self._seq), task))
            lane.queued = True

    def _fail_lane_locked(self, lane: _Lane, error: Exception) -> None:
        while lane.tasks:
            task = lane.tasks.popleft()
            if not task.future.done():
                task.future.set_exception(error)
            self._pending = max(0, self._pending - 1)

    def _dispatch(self) -> None:
        while True:
            closing = False
            with self._changed:
                while self._state == "OPEN" and not self._head_dispatchable_locked():
                    self._changed.wait()
                if self._state != "OPEN":
                    closing = True
                if closing:
                    pass
                else:
                    try:
                        _, _, task = self._queue.get_nowait()
                    except Empty:
                        continue
                    lane = self._lanes.get(task.serial)
                    if not lane or not lane.tasks or lane.tasks[0] is not task:
                        self._queue.task_done()
                        continue
                    lane.queued = False
                    lane.running = True
                    self._active += 1
                    self._active_by_priority[task.priority] = self._active_by_priority.get(task.priority, 0) + 1
                    try:
                        self._executor.submit(self._run, task)
                    except RuntimeError as exc:
                        lane.running = False
                        self._fail_lane_locked(lane, exc)
                        self._lanes.pop(task.serial, None)
                        self._active = max(0, self._active - 1)
                        self._active_by_priority[task.priority] = max(0, self._active_by_priority.get(task.priority, 0) - 1)
                        self._changed.notify_all()
                    finally:
                        self._queue.task_done()
            if closing:
                self._executor.shutdown(wait=False, cancel_futures=False)
                with self._changed:
                    self._state = "CLOSED"
                    self._changed.notify_all()
                return

    def _run(self, task: _Task) -> None:
        callback_started = 0.0
        try:
            if task.cancel_event and task.cancel_event.is_set():
                task.future.cancel()
                with self._changed:
                    self._cancelled += 1
            elif task.future.set_running_or_notify_cancel():
                callback_started = time.monotonic()
                with self._changed:
                    self._executed += 1
                    self._wait_samples_ms.append(
                        max(0, int(round((callback_started - task.enqueued_monotonic) * 1000)))
                    )
                try:
                    task.future.set_result(task.callback())
                    with self._changed:
                        self._completed += 1
                except Exception as exc:
                    task.future.set_exception(exc)
                    with self._changed:
                        self._failed += 1
            else:
                with self._changed:
                    self._cancelled += 1
        finally:
            with self._changed:
                if callback_started:
                    self._execution_samples_ms.append(
                        max(0, int(round((time.monotonic() - callback_started) * 1000)))
                    )
                lane = self._lanes.get(task.serial)
                if lane and lane.tasks and lane.tasks[0] is task:
                    lane.tasks.popleft()
                    lane.running = False
                    self._pending = max(0, self._pending - 1)
                    if lane.tasks and self._state == "OPEN":
                        self._enqueue_locked(lane)
                    elif not lane.tasks:
                        self._lanes.pop(task.serial, None)
                self._active = max(0, self._active - 1)
                self._active_by_priority[task.priority] = max(0, self._active_by_priority.get(task.priority, 0) - 1)
                self._changed.notify_all()

    def wait_idle(self, timeout: float | None = None) -> bool:
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            while self._pending or self._active:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return False
                self._changed.wait(remaining)
            return True

    def shutdown(self, wait: bool = True, timeout: float | None = None) -> bool:
        with self._changed:
            if self._state == "OPEN":
                self._state = "CLOSING"
                for lane in self._lanes.values():
                    for task in lane.tasks:
                        if task.future.cancel():
                            self._cancelled += 1
                self._lanes.clear()
                self._pending = 0
                self._changed.notify_all()
        if not wait:
            return True
        deadline = time.monotonic() + (5 if timeout is None else max(0, timeout))
        self._dispatcher.join(max(0, deadline - time.monotonic()))
        while any(thread.is_alive() for thread in self._executor._threads):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            for thread in list(self._executor._threads):
                thread.join(min(.01, remaining))
        return not self._dispatcher.is_alive()

    def diagnostics(self) -> dict[str, int]:
        with self._guard:
            wait_samples = tuple(self._wait_samples_ms)
            execution_samples = tuple(self._execution_samples_ms)

            def sample_value(samples: tuple[int, ...], percentile: float) -> int:
                if not samples:
                    return 0
                ordered = sorted(samples)
                index = max(0, min(len(ordered) - 1, int((len(ordered) * percentile) + .999999) - 1))
                return int(ordered[index])

            return {
                "active": self._active,
                "claimed": 0,
                "limit": self._limit,
                "pending": self._pending,
                "lanes": len(self._lanes),
                "alive_workers": sum(thread.is_alive() for thread in self._executor._threads),
                "dispatcher_alive": int(self._dispatcher.is_alive()),
                "submitted": self._submitted,
                "executed": self._executed,
                "completed": self._completed,
                "cancelled": self._cancelled,
                "failed": self._failed,
                "released": self._completed + self._cancelled + self._failed,
                "submitted_worker": self._submitted_by_priority.get(int(AdbPriority.WORKER), 0),
                "submitted_stop": self._submitted_by_priority.get(int(AdbPriority.STOP), 0),
                "submitted_discovery": self._submitted_by_priority.get(int(AdbPriority.DISCOVERY), 0),
                "resource_wait_sample_count": len(wait_samples),
                "resource_wait_ms_avg": int(round(sum(wait_samples) / len(wait_samples))) if wait_samples else 0,
                "resource_wait_ms_p95": sample_value(wait_samples, .95),
                "resource_wait_ms_max": max(wait_samples, default=0),
                "resource_execution_sample_count": len(execution_samples),
                "resource_execution_ms_avg": int(round(sum(execution_samples) / len(execution_samples))) if execution_samples else 0,
                "resource_execution_ms_p95": sample_value(execution_samples, .95),
                "resource_execution_ms_max": max(execution_samples, default=0),
            }
