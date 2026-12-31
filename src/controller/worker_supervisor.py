from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import multiprocessing as mp
import os
import queue
import time
from typing import Any, Mapping
from uuid import uuid4

from controller.device_worker import DeviceWorkerConfig
from controller.heartbeat import WorkerHeartbeat
from controller.ipc_messages import IPCMessage, MessageType
from controller.worker_process import run_device_worker_process


@dataclass(frozen=True)
class WorkerSupervisorConfig:
    session_seed: str
    heartbeat_interval_sec: float = 1.0
    heartbeat_timeout_sec: float = 5.0
    join_timeout_sec: float = 3.0
    parameter_profile: Mapping[str, Any] = field(default_factory=dict)
    current_task_intent: str = "feed_scroll"
    start_method: str = "spawn"
    restart_on_worker_exit: bool = False
    restart_on_heartbeat_timeout: bool = False
    max_restart_attempts_per_worker: int = 0
    restart_backoff_initial_sec: float = 0.5
    restart_backoff_max_sec: float = 10.0
    restart_backoff_multiplier: float = 2.0
    restart_failure_window_sec: float = 300.0
    quarantine_after_consecutive_failures: int = 0
    quarantine_duration_sec: float = 600.0
    isolate_sustained_failure: bool = True
    restart_jitter_enabled: bool = False
    restart_jitter_ratio_min: float = 0.8
    restart_jitter_ratio_max: float = 1.2
    restart_jitter_seed: str | None = None
    max_worker_processes: int | None = None
    worker_start_batch_size: int = 0
    worker_start_batch_interval_sec: float = 0.5
    worker_start_max_concurrent: int | None = None


@dataclass
class WorkerRestartState:
    serial: str
    restart_attempt_count: int = 0
    consecutive_failures: int = 0
    last_failure_monotonic: float | None = None
    next_restart_monotonic: float | None = None
    quarantine_until: float | None = None
    quarantine_reason: str | None = None
    isolated: bool = False
    sustained_failure: bool = False
    last_restart_reason: str | None = None
    restart_jitter_applied: bool = False

    def to_dict(self) -> dict[str, object]:
        return {
            "serial": self.serial,
            "restart_attempt_count": self.restart_attempt_count,
            "consecutive_failures": self.consecutive_failures,
            "last_failure_monotonic": self.last_failure_monotonic,
            "next_restart_monotonic": self.next_restart_monotonic,
            "quarantine_until": self.quarantine_until,
            "quarantine_reason": self.quarantine_reason,
            "isolated": self.isolated,
            "sustained_failure": self.sustained_failure,
            "last_restart_reason": self.last_restart_reason,
            "restart_jitter_applied": self.restart_jitter_applied,
        }


@dataclass
class WorkerProcessHandle:
    serial: str
    process: Any
    stop_event: Any
    command_queue: Any
    worker_instance_id: str
    expected_stop: bool = False
    unexpected_exit: bool = False
    dead_reported: bool = False
    last_heartbeat_monotonic: float = 0.0
    heartbeat_timeout: bool = False
    suspected_dead: bool = False


class WorkerSupervisor:
    """Master-side owner of dynamically created process_mock workers."""

    def __init__(self, config: WorkerSupervisorConfig) -> None:
        self.config = config
        self._context = mp.get_context(config.start_method)
        self._message_queue = self._context.Queue()
        self.handles: dict[str, WorkerProcessHandle] = {}
        self._restart_states: dict[str, WorkerRestartState] = {}
        self._failure_tokens: set[tuple[str, str, str]] = set()
        self._pending_start_serials: list[str] = []
        self._last_start_batch_monotonic: float | None = None
        self.last_poll_limit_hit = False
        self.last_poll_duration_sec = 0.0

    def start_worker(
        self,
        serial: str,
        *,
        fault_after_heartbeats: int | None = None,
    ) -> WorkerProcessHandle:
        normalized = str(serial).strip()
        if not normalized:
            raise ValueError("serial is required")
        existing = self.handles.get(normalized)
        if existing and existing.process.is_alive():
            return existing
        if existing is not None:
            existing.process.join(timeout=0)

        stop_event = self._context.Event()
        command_queue = self._context.Queue()
        worker_instance_id = uuid4().hex
        worker_config = DeviceWorkerConfig(
            session_seed=self.config.session_seed,
            parameter_profile=self.config.parameter_profile,
            current_task_intent=self.config.current_task_intent,
            process_mode="mock",
        )
        process = self._context.Process(
            target=run_device_worker_process,
            args=(
                normalized,
                worker_config,
                self.config.heartbeat_interval_sec,
                self._message_queue,
                stop_event,
                worker_instance_id,
                command_queue,
                fault_after_heartbeats,
            ),
            name=f"DeviceWorker-{normalized}",
            daemon=False,
        )
        handle = WorkerProcessHandle(
            serial=normalized,
            process=process,
            stop_event=stop_event,
            command_queue=command_queue,
            worker_instance_id=worker_instance_id,
        )
        self.handles[normalized] = handle
        process.start()
        return handle

    def stop_worker(self, serial: str) -> bool:
        handle = self.handles.get(serial)
        if handle is None:
            return False
        if not handle.process.is_alive():
            handle.process.join(timeout=0)
            return True
        handle.expected_stop = True
        self.send_command(serial, MessageType.STOP_COMMAND.value)
        handle.process.join(max(0.1, float(self.config.join_timeout_sec)))
        if handle.process.is_alive():
            handle.stop_event.set()
            handle.process.join(max(0.1, float(self.config.join_timeout_sec)))
        if handle.process.is_alive():
            handle.process.terminate()
            handle.process.join(max(0.1, float(self.config.join_timeout_sec)))
        if handle.process.is_alive():
            kill = getattr(handle.process, "kill", None)
            if callable(kill):
                kill()
                handle.process.join(max(0.1, float(self.config.join_timeout_sec)))
        return not handle.process.is_alive()

    def restart_worker(self, serial: str) -> WorkerProcessHandle:
        handle = self.handles.get(serial)
        if handle is not None and handle.process.is_alive():
            self.stop_worker(serial)
        return self.start_worker(serial)

    def send_command(self, serial: str, command: str | MessageType) -> bool:
        handle = self.handles.get(serial)
        if handle is None or not handle.process.is_alive():
            return False
        command_type = command.value if isinstance(command, MessageType) else str(command)
        allowed = {
            MessageType.STOP_COMMAND.value,
            MessageType.PAUSE_COMMAND.value,
            MessageType.RESUME_COMMAND.value,
        }
        if command_type not in allowed:
            raise ValueError(f"unsupported worker command: {command_type}")
        handle.command_queue.put(
            IPCMessage(
                message_type=command_type,
                serial=serial,
                worker_pid=os.getpid(),
                worker_instance_id=handle.worker_instance_id,
                timestamp=datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                monotonic_time=time.monotonic(),
                payload={"command": command_type},
            )
        )
        return True

    def stop_all(self) -> None:
        self.clear_start_schedule()
        handles = list(self.handles.values())
        for handle in handles:
            if handle.process.is_alive():
                handle.expected_stop = True
                handle.stop_event.set()
        deadline = time.monotonic() + max(0.1, float(self.config.join_timeout_sec))
        for handle in handles:
            if handle.process.is_alive():
                handle.process.join(max(0.0, deadline - time.monotonic()))
        for handle in handles:
            if handle.process.is_alive():
                handle.process.terminate()
                handle.process.join(max(0.1, float(self.config.join_timeout_sec)))
            if handle.process.is_alive():
                kill = getattr(handle.process, "kill", None)
                if callable(kill):
                    kill(); handle.process.join(max(0.1, float(self.config.join_timeout_sec)))

    def schedule_worker_starts(self, serials: list[str]) -> dict[str, object]:
        if int(self.config.worker_start_batch_size) <= 0:
            return self.get_start_schedule_snapshot()
        pending = set(self._pending_start_serials)
        for serial in serials:
            normalized = str(serial).strip()
            if (
                not normalized
                or normalized in pending
                or self.is_alive(normalized)
            ):
                continue
            self._pending_start_serials.append(normalized)
            pending.add(normalized)
        return self.get_start_schedule_snapshot()

    def process_start_schedule(
        self,
        now: float | None = None,
        *,
        dry_run: bool = False,
    ) -> list[str]:
        current, selected = self._preview_start_batch(now)
        if dry_run or not selected:
            return selected
        self._consume_start_batch(selected, current, spawn=True)
        return selected

    def simulate_start_schedule(self, now: float | None = None) -> list[str]:
        current, selected = self._preview_start_batch(now)
        if selected:
            self._consume_start_batch(selected, current, spawn=False)
        return selected

    def _preview_start_batch(
        self,
        now: float | None,
    ) -> tuple[float, list[str]]:
        batch_size = max(0, int(self.config.worker_start_batch_size))
        if batch_size == 0 or not self._pending_start_serials:
            return 0.0, []
        current = time.monotonic() if now is None else float(now)
        interval = max(0.0, float(self.config.worker_start_batch_interval_sec))
        if (
            self._last_start_batch_monotonic is not None
            and current < self._last_start_batch_monotonic + interval
        ):
            return current, []

        eligible = [
            serial
            for serial in self._pending_start_serials
            if not self.is_alive(serial)
        ]
        running = sum(self.is_alive(serial) for serial in self.handles)
        limits = [
            int(value)
            for value in (
                self.config.worker_start_max_concurrent,
                self.config.max_worker_processes,
            )
            if value is not None
        ]
        capacity = (
            max(0, min(limits) - running)
            if limits
            else len(eligible)
        )
        count = min(batch_size, capacity, len(eligible))
        if count <= 0:
            return current, []
        return current, eligible[:count]

    def _consume_start_batch(
        self,
        selected: list[str],
        current: float,
        *,
        spawn: bool,
    ) -> None:
        selected_set = set(selected)
        self._pending_start_serials = [
            serial
            for serial in self._pending_start_serials
            if serial not in selected_set and not self.is_alive(serial)
        ]
        if spawn:
            for serial in selected:
                self.start_worker(serial)
        self._last_start_batch_monotonic = current

    def get_start_schedule_snapshot(self) -> dict[str, object]:
        running = sum(self.is_alive(serial) for serial in self.handles)
        return {
            "pending_start_count": len(self._pending_start_serials),
            "pending_serials": list(self._pending_start_serials),
            "running_worker_count": running,
            "last_start_batch_monotonic": self._last_start_batch_monotonic,
            "worker_start_batch_size": max(
                0,
                int(self.config.worker_start_batch_size),
            ),
            "worker_start_batch_interval_sec": max(
                0.0,
                float(self.config.worker_start_batch_interval_sec),
            ),
            "worker_start_max_concurrent": self.config.worker_start_max_concurrent,
            "max_worker_processes": self.config.max_worker_processes,
        }

    def clear_start_schedule(self) -> int:
        pending_count = len(self._pending_start_serials)
        self._pending_start_serials.clear()
        self._last_start_batch_monotonic = None
        return pending_count

    def is_alive(self, serial: str) -> bool:
        handle = self.handles.get(serial)
        return bool(handle and handle.process.is_alive())

    def poll_messages(
        self,
        timeout: float = 0.0,
        max_messages: int | None = None,
        max_duration_sec: float | None = None,
    ) -> list[IPCMessage]:
        started = time.monotonic()
        self.last_poll_limit_hit = False
        self.last_poll_duration_sec = 0.0
        messages: list[IPCMessage] = []
        if max_messages is not None and int(max_messages) <= 0:
            return messages
        limit = None if max_messages is None else int(max_messages)
        duration = (
            None
            if max_duration_sec is None
            else max(0.0, float(max_duration_sec))
        )
        first_timeout = max(0.0, float(timeout))
        if duration is not None:
            first_timeout = min(first_timeout, duration)
        try:
            first = (
                self._message_queue.get_nowait()
                if first_timeout <= 0.0
                else self._message_queue.get(timeout=first_timeout)
            )
            messages.append(first)
        except queue.Empty:
            self.last_poll_duration_sec = time.monotonic() - started
            return messages
        while limit is None or len(messages) < limit:
            if duration is not None and time.monotonic() - started >= duration:
                self.last_poll_limit_hit = True
                break
            try:
                messages.append(self._message_queue.get_nowait())
            except queue.Empty:
                break
        if limit is not None and len(messages) >= limit:
            self.last_poll_limit_hit = True
        self.last_poll_duration_sec = time.monotonic() - started
        for message in messages:
            handle = self.handles.get(message.serial)
            if handle is None or message.worker_instance_id != handle.worker_instance_id:
                continue
            if message.message_type == MessageType.HEARTBEAT.value:
                handle.last_heartbeat_monotonic = message.monotonic_time
                handle.heartbeat_timeout = False
                handle.suspected_dead = False
            elif message.message_type == MessageType.WORKER_ERROR.value:
                handle.unexpected_exit = True
            elif message.message_type == MessageType.WORKER_STOPPED.value:
                handle.expected_stop = bool(message.payload.get("expected_stop"))
                handle.unexpected_exit = bool(message.payload.get("unexpected_exit"))
        return messages

    def estimate_message_backlog(self) -> int | None:
        try:
            return max(0, int(self._message_queue.qsize()))
        except (AttributeError, NotImplementedError, OSError):
            return None

    def collect_heartbeats(
        self,
        messages: list[IPCMessage] | None = None,
        timeout: float = 0.0,
    ) -> list[WorkerHeartbeat]:
        source = messages if messages is not None else self.poll_messages(timeout=timeout)
        return [
            WorkerHeartbeat(**message.payload)
            for message in source
            if message.message_type == MessageType.HEARTBEAT.value
        ]

    def mark_dead_workers(self) -> list[str]:
        dead: list[str] = []
        for serial, handle in self.handles.items():
            if not handle.process.is_alive() and not handle.dead_reported:
                handle.dead_reported = True
                handle.unexpected_exit = not handle.expected_stop
                dead.append(serial)
        return dead

    def mark_heartbeat_timeouts(
        self,
        *,
        now: float | None = None,
        timeout_sec: float | None = None,
    ) -> list[str]:
        current = time.monotonic() if now is None else float(now)
        timeout = max(
            0.0,
            float(
                self.config.heartbeat_timeout_sec
                if timeout_sec is None
                else timeout_sec
            ),
        )
        timed_out: list[str] = []
        for serial, handle in self.handles.items():
            stale = (
                handle.process.is_alive()
                and handle.last_heartbeat_monotonic > 0.0
                and current - handle.last_heartbeat_monotonic > timeout
            )
            handle.heartbeat_timeout = stale
            handle.suspected_dead = stale
            if stale:
                timed_out.append(serial)
        return timed_out

    def _restart_state(self, serial: str) -> WorkerRestartState:
        normalized = str(serial).strip()
        if not normalized:
            raise ValueError("serial is required")
        return self._restart_states.setdefault(
            normalized,
            WorkerRestartState(serial=normalized),
        )

    def _restart_enabled_for(self, reason: str) -> bool:
        if reason == "unexpected_exit":
            return bool(self.config.restart_on_worker_exit)
        if reason == "heartbeat_timeout":
            return bool(self.config.restart_on_heartbeat_timeout)
        return False

    def mark_worker_failure(
        self,
        serial: str,
        reason: str,
        now: float | None = None,
        failure_token: str | None = None,
    ) -> dict[str, object]:
        current = time.monotonic() if now is None else float(now)
        state = self._restart_state(serial)
        if reason in {"expected_stop", "pause_command"}:
            return state.to_dict()
        if failure_token:
            token = (serial, reason, failure_token)
            if token in self._failure_tokens:
                return state.to_dict()
            self._failure_tokens.add(token)
        if not self._restart_enabled_for(reason):
            state.last_restart_reason = reason
            return state.to_dict()
        window = max(0.0, float(self.config.restart_failure_window_sec))
        if (
            state.last_failure_monotonic is None
            or current - state.last_failure_monotonic > window
        ):
            state.consecutive_failures = 0
            state.restart_attempt_count = 0
        state.consecutive_failures += 1
        state.last_failure_monotonic = current
        state.last_restart_reason = reason

        quarantine_threshold = max(
            0,
            int(self.config.quarantine_after_consecutive_failures),
        )
        restart_limit = max(0, int(self.config.max_restart_attempts_per_worker))
        threshold_reached = (
            quarantine_threshold > 0
            and state.consecutive_failures >= quarantine_threshold
        )
        restart_limit_reached = (
            restart_limit > 0
            and state.restart_attempt_count >= restart_limit
        )
        if (
            self.config.isolate_sustained_failure
            and (threshold_reached or restart_limit_reached)
        ):
            state.isolated = True
            state.sustained_failure = True
            state.quarantine_reason = reason
            state.quarantine_until = (
                current + max(0.0, float(self.config.quarantine_duration_sec))
            )
            state.next_restart_monotonic = None
            return state.to_dict()

        exponent = max(0, state.consecutive_failures - 1)
        delay = float(self.config.restart_backoff_initial_sec) * (
            float(self.config.restart_backoff_multiplier) ** exponent
        )
        delay = min(
            max(0.0, delay),
            max(0.0, float(self.config.restart_backoff_max_sec)),
        )
        state.restart_jitter_applied = False
        if self.config.restart_jitter_enabled and delay > 0.0:
            ratio_min, ratio_max = self._normalized_jitter_ratios()
            material = (
                f"{self.config.restart_jitter_seed or self.config.session_seed}|"
                f"{serial}|{state.consecutive_failures}"
            ).encode("utf-8")
            fraction = int.from_bytes(
                hashlib.sha256(material).digest()[:8],
                "big",
            ) / float((1 << 64) - 1)
            delay *= ratio_min + (ratio_max - ratio_min) * fraction
            state.restart_jitter_applied = True
        state.next_restart_monotonic = current + delay
        return state.to_dict()

    def _normalized_jitter_ratios(self) -> tuple[float, float]:
        values = [
            float(self.config.restart_jitter_ratio_min),
            float(self.config.restart_jitter_ratio_max),
        ]
        safe = [value if value > 0.0 else 1.0 for value in values]
        return min(safe), max(safe)

    def is_quarantined(self, serial: str, now: float | None = None) -> bool:
        state = self._restart_states.get(serial)
        if state is None or not state.isolated:
            return False
        current = time.monotonic() if now is None else float(now)
        if (
            state.quarantine_until is not None
            and current >= state.quarantine_until
        ):
            self.clear_quarantine(serial)
            return False
        return True

    def clear_quarantine(self, serial: str) -> bool:
        state = self._restart_states.get(serial)
        if state is None:
            return False
        state.isolated = False
        state.sustained_failure = False
        state.quarantine_until = None
        state.quarantine_reason = None
        state.next_restart_monotonic = None
        state.consecutive_failures = 0
        state.restart_attempt_count = 0
        return True

    def should_restart_worker(
        self,
        serial: str,
        now: float | None = None,
    ) -> bool:
        state = self._restart_states.get(serial)
        if state is None or state.last_restart_reason is None:
            return False
        current = time.monotonic() if now is None else float(now)
        if self.is_quarantined(serial, current):
            return False
        if not self._restart_enabled_for(state.last_restart_reason):
            return False
        restart_limit = max(0, int(self.config.max_restart_attempts_per_worker))
        if restart_limit <= 0 or state.restart_attempt_count >= restart_limit:
            return False
        return (
            state.next_restart_monotonic is not None
            and current >= state.next_restart_monotonic
        )

    def restart_due_workers(self, now: float | None = None) -> list[str]:
        current = time.monotonic() if now is None else float(now)
        restarted: list[str] = []
        for serial in list(self._restart_states):
            if not self.should_restart_worker(serial, current):
                continue
            state = self._restart_states[serial]
            self.restart_worker(serial)
            state.restart_attempt_count += 1
            state.next_restart_monotonic = None
            restarted.append(serial)
        return restarted

    def process_restart_policy(
        self,
        now: float | None = None,
    ) -> dict[str, list[str]]:
        current = time.monotonic() if now is None else float(now)
        restarted = self.restart_due_workers(current)
        quarantined = [
            serial
            for serial in self._restart_states
            if self.is_quarantined(serial, current)
        ]
        return {"restarted": restarted, "quarantined": quarantined}

    def get_policy_snapshot(self) -> dict[str, dict[str, object]]:
        return {
            serial: state.to_dict()
            for serial, state in self._restart_states.items()
        }

    def restore_policy_snapshot(
        self,
        snapshot: Mapping[str, Mapping[str, object]],
    ) -> None:
        restored: dict[str, WorkerRestartState] = {}
        for serial, payload in snapshot.items():
            normalized = str(serial).strip()
            if not normalized or not isinstance(payload, Mapping):
                continue
            restored[normalized] = WorkerRestartState(
                serial=normalized,
                restart_attempt_count=int(
                    payload.get("restart_attempt_count") or 0
                ),
                consecutive_failures=int(
                    payload.get("consecutive_failures") or 0
                ),
                last_failure_monotonic=payload.get("last_failure_monotonic"),
                next_restart_monotonic=payload.get("next_restart_monotonic"),
                quarantine_until=payload.get("quarantine_until"),
                quarantine_reason=payload.get("quarantine_reason"),
                isolated=bool(payload.get("isolated")),
                sustained_failure=bool(payload.get("sustained_failure")),
                last_restart_reason=payload.get("last_restart_reason"),
                restart_jitter_applied=bool(
                    payload.get("restart_jitter_applied")
                ),
            )
        self._restart_states = restored
