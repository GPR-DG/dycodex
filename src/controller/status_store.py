from __future__ import annotations

from dataclasses import dataclass
from copy import deepcopy
import threading

from controller.heartbeat import WorkerHeartbeat
from controller.ipc_messages import IPCMessage


@dataclass
class _StoredStatus:
    serial: str
    heartbeat: WorkerHeartbeat | None = None
    worker_instance_id: str | None = None
    latest_monotonic_time: float = 0.0
    lifecycle_state: str = "unknown"
    expected_stop: bool = False
    unexpected_exit: bool = False
    last_event_type: str | None = None
    last_error: str | None = None
    current_error: str | None = None
    last_command: str | None = None
    heartbeat_timeout: bool = False
    suspected_dead: bool = False
    restart_attempt_count: int = 0
    consecutive_failures: int = 0
    next_restart_monotonic: float | None = None
    quarantine_until: float | None = None
    quarantine_reason: str | None = None
    isolated: bool = False
    sustained_failure: bool = False
    last_restart_reason: str | None = None
    restart_jitter_applied: bool = False
    resilience_snapshot_version: int = 1
    snapshot_time_migrated: bool = False
    snapshot_time_trusted: bool = False
    snapshot_restore_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        payload = self.heartbeat.to_dict() if self.heartbeat is not None else {
            "serial": self.serial,
            "worker_instance_id": self.worker_instance_id,
            "monotonic_time": self.latest_monotonic_time,
        }
        payload["worker_instance_id"] = self.worker_instance_id
        payload["lifecycle_state"] = self.lifecycle_state
        payload["expected_stop"] = self.expected_stop
        payload["unexpected_exit"] = self.unexpected_exit
        payload["last_event_type"] = self.last_event_type
        payload["last_error"] = self.current_error
        payload["last_historical_worker_error"] = payload.get("last_historical_error") or self.last_error
        payload["last_command"] = self.last_command
        payload["heartbeat_timeout"] = self.heartbeat_timeout
        payload["suspected_dead"] = self.suspected_dead
        payload["restart_attempt_count"] = self.restart_attempt_count
        payload["consecutive_failures"] = self.consecutive_failures
        payload["next_restart_monotonic"] = self.next_restart_monotonic
        payload["quarantine_until"] = self.quarantine_until
        payload["quarantine_reason"] = self.quarantine_reason
        payload["isolated"] = self.isolated
        payload["sustained_failure"] = self.sustained_failure
        payload["last_restart_reason"] = self.last_restart_reason
        payload["restart_jitter_applied"] = self.restart_jitter_applied
        payload["resilience_snapshot_version"] = self.resilience_snapshot_version
        payload["snapshot_time_migrated"] = self.snapshot_time_migrated
        payload["snapshot_time_trusted"] = self.snapshot_time_trusted
        payload["snapshot_restore_reason"] = self.snapshot_restore_reason
        return payload


class StatusStore:
    """Thread-safe in-memory latest-heartbeat table owned by the master."""

    def __init__(self) -> None:
        self._statuses: dict[str, _StoredStatus] = {}
        self._retired_instances: dict[str, set[str]] = {}
        self._lock = threading.Lock()

    def register_worker_instance(self, serial: str, worker_instance_id: str, monotonic_time: float) -> None:
        with self._lock:
            existing = self._statuses.get(serial)
            if existing and existing.worker_instance_id and existing.worker_instance_id != worker_instance_id:
                self._retired_instances.setdefault(serial, set()).add(existing.worker_instance_id)
            self._statuses[serial] = _StoredStatus(serial=serial, worker_instance_id=worker_instance_id, latest_monotonic_time=monotonic_time, lifecycle_state="created")

    def invalidate_worker(self, serial: str) -> None:
        with self._lock:
            existing = self._statuses.get(serial)
            if existing and existing.worker_instance_id:
                self._retired_instances.setdefault(serial, set()).add(existing.worker_instance_id)
            self._statuses[serial] = _StoredStatus(serial=serial, lifecycle_state="stopped")

    def is_current_instance(self, serial: str, worker_instance_id: str) -> bool:
        """Return whether an instance is still the active StatusStore owner."""
        with self._lock:
            status = self._statuses.get(serial)
            return bool(
                status
                and status.worker_instance_id == worker_instance_id
                and worker_instance_id not in self._retired_instances.get(serial, set())
            )

    def mark_worker_failed(self, serial: str, error: str) -> None:
        """Retire any instance and retain only a terminal startup failure."""
        with self._lock:
            existing = self._statuses.get(serial)
            if existing and existing.worker_instance_id:
                self._retired_instances.setdefault(serial, set()).add(existing.worker_instance_id)
            self._statuses[serial] = _StoredStatus(
                serial=serial,
                lifecycle_state="failed",
                last_error=error,
                current_error=error,
            )

    def update_heartbeat(self, heartbeat: WorkerHeartbeat) -> bool:
        with self._lock:
            existing = self._statuses.get(heartbeat.serial)
            if heartbeat.worker_instance_id in self._retired_instances.get(heartbeat.serial, set()):
                return False
            if existing:
                current = existing.heartbeat
                same_instance = (
                    heartbeat.worker_instance_id == existing.worker_instance_id
                )
                if not same_instance:
                    if heartbeat.monotonic_time <= existing.latest_monotonic_time:
                        return False
                    if existing.worker_instance_id:
                        self._retired_instances.setdefault(heartbeat.serial, set()).add(existing.worker_instance_id)
                elif current is not None:
                    if heartbeat.sequence < current.sequence:
                        return False
                    if (
                        heartbeat.sequence == current.sequence
                        and heartbeat.monotonic_time <= current.monotonic_time
                    ):
                        return False
                elif heartbeat.monotonic_time <= existing.latest_monotonic_time and existing.last_event_type not in {None, "worker_started"}:
                    return False
            preserve = (
                existing
                if existing is not None
                and heartbeat.worker_instance_id == existing.worker_instance_id
                else None
            )
            self._statuses[heartbeat.serial] = _StoredStatus(
                serial=heartbeat.serial,
                heartbeat=heartbeat,
                worker_instance_id=heartbeat.worker_instance_id,
                latest_monotonic_time=heartbeat.monotonic_time,
                lifecycle_state=heartbeat.lifecycle_state or (preserve.lifecycle_state if preserve else "ready"),
                expected_stop=preserve.expected_stop if preserve else False,
                unexpected_exit=preserve.unexpected_exit if preserve else False,
                last_event_type=preserve.last_event_type if preserve else None,
                last_error=heartbeat.last_historical_error or heartbeat.last_error or (preserve.last_error if preserve else None),
                current_error=heartbeat.last_error,
                last_command=preserve.last_command if preserve else None,
                restart_attempt_count=existing.restart_attempt_count if existing else 0,
                consecutive_failures=existing.consecutive_failures if existing else 0,
                next_restart_monotonic=existing.next_restart_monotonic if existing else None,
                quarantine_until=existing.quarantine_until if existing else None,
                quarantine_reason=existing.quarantine_reason if existing else None,
                isolated=existing.isolated if existing else False,
                sustained_failure=existing.sustained_failure if existing else False,
                last_restart_reason=existing.last_restart_reason if existing else None,
                restart_jitter_applied=existing.restart_jitter_applied if existing else False,
                resilience_snapshot_version=existing.resilience_snapshot_version if existing else 1,
                snapshot_time_migrated=existing.snapshot_time_migrated if existing else False,
                snapshot_time_trusted=existing.snapshot_time_trusted if existing else False,
                snapshot_restore_reason=existing.snapshot_restore_reason if existing else None,
            )
            return True

    def update_restart_policy(
        self,
        serial: str,
        policy: dict[str, object],
    ) -> None:
        with self._lock:
            status = self._statuses.get(serial)
            if status is None:
                status = _StoredStatus(serial=serial)
                self._statuses[serial] = status
            status.restart_attempt_count = int(
                policy.get("restart_attempt_count") or 0
            )
            status.consecutive_failures = int(
                policy.get("consecutive_failures") or 0
            )
            status.next_restart_monotonic = policy.get("next_restart_monotonic")
            status.quarantine_until = policy.get("quarantine_until")
            status.quarantine_reason = policy.get("quarantine_reason")
            status.isolated = bool(policy.get("isolated"))
            status.sustained_failure = bool(policy.get("sustained_failure"))
            status.last_restart_reason = policy.get("last_restart_reason")
            status.restart_jitter_applied = bool(
                policy.get("restart_jitter_applied")
            )
            status.resilience_snapshot_version = int(
                policy.get("resilience_snapshot_version") or 1
            )
            status.snapshot_time_migrated = bool(
                policy.get("snapshot_time_migrated")
            )
            status.snapshot_time_trusted = bool(
                policy.get("snapshot_time_trusted")
            )
            status.snapshot_restore_reason = policy.get(
                "snapshot_restore_reason"
            )

    def record_worker_event(
        self,
        *,
        serial: str,
        worker_instance_id: str | None,
        monotonic_time: float,
        event_type: str,
        expected_stop: bool = False,
        unexpected_exit: bool = False,
        error: str | None = None,
        command: str | None = None,
    ) -> bool:
        with self._lock:
            existing = self._statuses.get(serial)
            if existing is not None:
                same_instance = worker_instance_id == existing.worker_instance_id
                if not same_instance and monotonic_time <= existing.latest_monotonic_time:
                    return False
                if same_instance and monotonic_time < existing.latest_monotonic_time:
                    return False
            if existing is None or worker_instance_id != existing.worker_instance_id:
                existing = _StoredStatus(
                    serial=serial,
                    worker_instance_id=worker_instance_id,
                )
                self._statuses[serial] = existing
            existing.worker_instance_id = worker_instance_id
            existing.latest_monotonic_time = monotonic_time
            existing.last_event_type = event_type
            existing.expected_stop = expected_stop
            existing.unexpected_exit = unexpected_exit
            if error:
                existing.last_error = error
                existing.current_error = error
            if command:
                existing.last_command = command
            if event_type == "worker_started":
                existing.lifecycle_state = "running"
                existing.current_error = None
                existing.heartbeat_timeout = False
                existing.suspected_dead = False
            elif event_type == "worker_stopped":
                existing.lifecycle_state = "stopped"
                if expected_stop: existing.current_error = None
            elif event_type == "worker_error":
                existing.lifecycle_state = "error"
                existing.unexpected_exit = True
            elif event_type == "command_ack":
                existing.lifecycle_state = "paused" if command == "pause_command" else "running"
            return True

    def record_worker_started(self, message: IPCMessage) -> bool:
        self.register_worker_instance(message.serial, str(message.worker_instance_id or ""), message.monotonic_time)
        return self.record_worker_event(
            serial=message.serial,
            worker_instance_id=message.worker_instance_id,
            monotonic_time=message.monotonic_time,
            event_type=message.message_type,
        )

    def record_worker_stopped(
        self,
        *,
        serial: str,
        worker_instance_id: str | None,
        monotonic_time: float,
        expected_stop: bool,
        error: str | None = None,
    ) -> bool:
        return self.record_worker_event(
            serial=serial,
            worker_instance_id=worker_instance_id,
            monotonic_time=monotonic_time,
            event_type="worker_stopped",
            expected_stop=expected_stop,
            unexpected_exit=not expected_stop,
            error=error,
        )

    def record_worker_error(
        self,
        *,
        serial: str,
        worker_instance_id: str | None,
        monotonic_time: float,
        error: str | None,
    ) -> bool:
        return self.record_worker_event(
            serial=serial,
            worker_instance_id=worker_instance_id,
            monotonic_time=monotonic_time,
            event_type="worker_error",
            unexpected_exit=True,
            error=error,
        )

    def record_command_ack(self, message: IPCMessage) -> bool:
        return self.record_worker_event(
            serial=message.serial,
            worker_instance_id=message.worker_instance_id,
            monotonic_time=message.monotonic_time,
            event_type=message.message_type,
            command=str(message.payload.get("command") or ""),
        )

    def get_snapshot(self) -> dict[str, dict[str, object]]:
        with self._lock:
            return deepcopy({
                serial: status.to_dict()
                for serial, status in self._statuses.items()
            })

    def get_device(self, serial: str) -> dict[str, object] | None:
        with self._lock:
            status = self._statuses.get(serial)
            return deepcopy(status.to_dict()) if status else None

    def mark_missing_heartbeats(self, now: float, timeout_sec: float) -> list[str]:
        timeout = max(0.0, float(timeout_sec))
        timed_out: list[str] = []
        with self._lock:
            for serial, status in self._statuses.items():
                heartbeat_time = (
                    status.heartbeat.monotonic_time
                    if status.heartbeat is not None
                    else status.latest_monotonic_time
                )
                missing = float(now) - heartbeat_time > timeout
                status.heartbeat_timeout = missing
                status.suspected_dead = missing
                if missing:
                    timed_out.append(serial)
        return timed_out
