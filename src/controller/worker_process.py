from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import os
import queue
import time
from typing import Any

from controller.device_worker import DeviceWorker, DeviceWorkerConfig
from controller.ipc_messages import IPCMessage, MessageType


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def _message(
    message_type: MessageType,
    serial: str,
    worker_instance_id: str,
    payload: dict[str, Any] | None = None,
    error: str | None = None,
) -> IPCMessage:
    return IPCMessage(
        message_type=message_type.value,
        serial=serial,
        worker_pid=os.getpid(),
        worker_instance_id=worker_instance_id,
        timestamp=_timestamp(),
        monotonic_time=time.monotonic(),
        payload=dict(payload or {}),
        error=error,
    )


def run_device_worker_process(
    serial: str,
    worker_config: DeviceWorkerConfig,
    heartbeat_interval_sec: float,
    message_queue: Any,
    stop_event: Any,
    worker_instance_id: str,
    command_queue: Any,
    fault_after_heartbeats: int | None = None,
) -> None:
    """Top-level Windows-safe process entry for offline process_mock workers."""

    worker: DeviceWorker | None = None
    expected_stop = False
    error_text: str | None = None
    heartbeat_count = 0
    try:
        if worker_config.process_mode != "mock":
            raise ValueError("worker process only supports an internal mock DeviceWorker")
        worker = DeviceWorker(serial=serial, config=worker_config)
        message_queue.put(
            _message(MessageType.WORKER_STARTED, serial, worker_instance_id)
        )
        interval = max(0.01, float(heartbeat_interval_sec))
        while not stop_event.is_set():
            try:
                command = command_queue.get_nowait()
            except queue.Empty:
                command = None
            if command is not None:
                command_type = str(
                    command.message_type
                    if isinstance(command, IPCMessage)
                    else command
                )
                if command_type == MessageType.STOP_COMMAND.value:
                    expected_stop = True
                    worker.update_heartbeat_state(
                        device_status="stopping",
                        worker_phase="stopping",
                    )
                elif command_type == MessageType.PAUSE_COMMAND.value:
                    worker.update_heartbeat_state(
                        device_status="paused",
                        worker_phase="paused",
                    )
                elif command_type == MessageType.RESUME_COMMAND.value:
                    worker.update_heartbeat_state(
                        device_status="idle",
                        worker_phase="idle",
                    )
                else:
                    continue
                message_queue.put(
                    _message(
                        MessageType.COMMAND_ACK,
                        serial,
                        worker_instance_id,
                        payload={
                            "command": command_type,
                            "accepted": True,
                            "worker_phase": worker.state.worker_phase,
                        },
                    )
                )
                if expected_stop:
                    break
            current_heartbeat = replace(
                worker.build_heartbeat(),
                worker_instance_id=worker_instance_id,
            )
            message_queue.put(
                _message(
                    MessageType.HEARTBEAT,
                    serial,
                    worker_instance_id,
                    current_heartbeat.to_dict(),
                )
            )
            heartbeat_count += 1
            if (
                fault_after_heartbeats is not None
                and heartbeat_count >= int(fault_after_heartbeats)
            ):
                raise RuntimeError("injected worker fault")
            stop_event.wait(interval)
        if stop_event.is_set():
            expected_stop = True
    except BaseException as exc:
        error_text = f"{type(exc).__name__}: {exc}"
        message_queue.put(
            _message(
                MessageType.WORKER_ERROR,
                serial,
                worker_instance_id,
                error=error_text,
            )
        )
    finally:
        if worker is not None:
            worker.update_heartbeat_state(
                stopped=True,
                device_status="stopped",
                worker_phase="stopped",
                last_error=error_text,
                stop_reason="stop_command" if expected_stop else "worker_exit",
                stop_stage="worker_process",
                trigger_source="master" if expected_stop else "worker",
            )
            stopped_heartbeat = replace(
                worker.build_heartbeat(),
                worker_instance_id=worker_instance_id,
            ).to_dict()
        else:
            stopped_heartbeat = {}
        stopped_heartbeat.update(
            {
                "expected_stop": expected_stop,
                "unexpected_exit": not expected_stop,
                "error": error_text,
            }
        )
        message_queue.put(
            _message(
                MessageType.WORKER_STOPPED,
                serial,
                worker_instance_id,
                stopped_heartbeat,
                error=error_text,
            )
        )
