from __future__ import annotations

from copy import deepcopy
from typing import Any

from controller.status_store import StatusStore


class RunStateStore:
    """Read-only UI-facing facade over the single Worker StatusStore."""

    def __init__(self, status_store: StatusStore) -> None:
        self._status_store = status_store

    def get_device(self, serial: str) -> dict[str, Any] | None:
        value = self._status_store.get_device(serial)
        return deepcopy(value) if value is not None else None

    def get_snapshot(self) -> dict[str, dict[str, Any]]:
        return deepcopy(self._status_store.get_snapshot())
