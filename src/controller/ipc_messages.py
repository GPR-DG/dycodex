from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class MessageType(str, Enum):
    WORKER_STARTED = "worker_started"
    HEARTBEAT = "heartbeat"
    WORKER_STOPPED = "worker_stopped"
    WORKER_ERROR = "worker_error"
    STOP_COMMAND = "stop_command"
    PAUSE_COMMAND = "pause_command"
    RESUME_COMMAND = "resume_command"
    COMMAND_ACK = "command_ack"


@dataclass(frozen=True)
class IPCMessage:
    message_type: str
    serial: str
    worker_pid: int
    timestamp: str
    monotonic_time: float
    schema_version: int = 1
    worker_instance_id: str | None = None
    payload: dict[str, Any] = field(default_factory=dict)
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
