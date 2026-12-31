from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import threading
import time


@dataclass(frozen=True)
class ObservationCapacityConfig:
    auto_tune_enabled: bool = True
    agent_count: int = 4
    full_observe_concurrency: int = 6
    classify_concurrency: int = 4
    configured_global_rate: float = 6.0
    safety_factor: float = .75
    recalculate_interval: float = 5.0
    min_rate: float = .2
    max_rate: float = 20.0
    stable_min_interval: float = 2.5
    stable_max_interval: float = 60.0
    queue_size: int = 256
    queue_wait_timeout: float = 1.0
    burst: float = 6.0
    sample_window: int = 256
    quick_probe_rate: float = 30.0
    quick_queue_size: int = 256


@dataclass
class _Pending:
    serial: str
    instance_id: str
    priority: str
    enqueued: float
    sequence: int


@dataclass
class _FairState:
    instance_id: str
    first_wait_at: float
    last_served_at: float = 0.0
    served: int = 0
    timeouts: int = 0
    starvation_count: int = 0


class CapacityReservation:
    """A token held for a request, but not consumed until execution starts."""

    def __init__(self, planner: "ObservationCapacityPlanner", serial: str, instance_id: str, priority: str, quick: bool) -> None:
        self._planner = planner
        self.serial = serial
        self.instance_id = instance_id
        self.priority = priority
        self.quick = quick
        self.committed = False
        self.finished = False

    def commit(self) -> bool:
        return self._planner._finish_reservation(self, commit=True)

    def refund(self, *, abandoned: bool = False) -> bool:
        return self._planner._finish_reservation(self, commit=False, abandoned=abandoned)


class ObservationCapacityPlanner:
    """Bounded full/quick token budgets with serial fairness that survives retries."""

    def __init__(self, config: ObservationCapacityConfig) -> None:
        self.config = config
        size = max(32, min(1024, int(config.sample_window)))
        self._samples = {name: deque(maxlen=size) for name in ("agent", "dump", "classify", "queue", "quick_queue")}
        self._condition = threading.Condition()
        self._pending: dict[str, _Pending] = {}
        self._quick_pending: dict[str, _Pending] = {}
        self._fair: dict[str, _FairState] = {}
        self._quick_fair: dict[str, _FairState] = {}
        self._merged: dict[str, int] = {}
        self._quick_merged: dict[str, int] = {}
        self._priority_served = {name: 0 for name in ("P0", "P1", "P2", "P3")}
        self._sequence = 0
        self._tokens = max(1.0, config.burst)
        self._quick_tokens = max(1.0, config.quick_probe_rate)
        self._last_refill = time.monotonic()
        self._last_recalculate = 0.0
        self._rate = max(config.min_rate, min(config.max_rate, config.configured_global_rate * config.safety_factor))
        self._registered: set[str] = set()
        self._peak_queue = self._quick_peak_queue = 0
        self._capacity_limited = self._quick_capacity_limited = 0
        self._reservations: dict[tuple[bool, str], CapacityReservation] = {}
        self._reservation_counts = {
            "full_reserved": 0, "full_committed": 0, "full_refunded": 0, "full_abandoned": 0,
            "full_token_waste_prevented": 0, "quick_reserved": 0, "quick_committed": 0,
            "quick_refunded": 0, "quick_abandoned": 0, "quick_token_waste_prevented": 0,
        }
        self._closed = False

    @staticmethod
    def _p95(values: deque[float], fallback: float) -> float:
        if not values:
            return fallback
        ordered = sorted(values)
        return max(.001, ordered[min(len(ordered) - 1, math.ceil(len(ordered) * .95) - 1)])

    def register(self, serial: str) -> None:
        with self._condition:
            self._registered.add(serial)

    def forget(self, serial: str, instance_id: str | None = None) -> None:
        with self._condition:
            for key, reservation in list(self._reservations.items()):
                if key[1] == serial and (instance_id is None or reservation.instance_id == instance_id):
                    self._finish_reservation_locked(reservation, commit=False, abandoned=True)
            for queue in (self._pending, self._quick_pending):
                pending = queue.get(serial)
                if pending is not None and (instance_id is None or pending.instance_id == instance_id): queue.pop(serial, None)
            for table in (self._fair, self._quick_fair):
                state = table.get(serial)
                if state is not None and (instance_id is None or state.instance_id == instance_id): table.pop(serial, None)
            if instance_id is None:
                self._registered.discard(serial); self._merged.pop(serial, None); self._quick_merged.pop(serial, None)
            self._condition.notify_all()

    def cancel(self, serial: str, instance_id: str | None = None) -> bool:
        with self._condition:
            removed = False
            for queue in (self._pending, self._quick_pending):
                pending = queue.get(serial)
                if pending is not None and (instance_id is None or pending.instance_id == instance_id):
                    queue.pop(serial, None); removed = True
            for key, reservation in list(self._reservations.items()):
                if key[1] == serial and (instance_id is None or reservation.instance_id == instance_id):
                    removed = self._finish_reservation_locked(reservation, commit=False, abandoned=True) or removed
            if removed: self._condition.notify_all()
            return removed

    def record_service(self, *, agent: float, dump: float, classify: float) -> None:
        with self._condition:
            for name, value in (("agent", agent), ("dump", dump), ("classify", classify)):
                if value > 0: self._samples[name].append(min(120.0, float(value)))

    def _recalculate(self, now: float) -> None:
        if now - self._last_recalculate < self.config.recalculate_interval: return
        if not self.config.auto_tune_enabled:
            self._rate = max(self.config.min_rate, min(self.config.max_rate, self.config.configured_global_rate)); self._last_recalculate = now; return
        agent = self.config.agent_count / self._p95(self._samples["agent"], 1.0)
        dump = self.config.full_observe_concurrency / self._p95(self._samples["dump"], 1.0)
        classify = self.config.classify_concurrency / self._p95(self._samples["classify"], .25)
        self._rate = max(self.config.min_rate, min(self.config.max_rate, min(agent, dump, classify, self.config.configured_global_rate) * self.config.safety_factor))
        self._last_recalculate = now

    def _refill(self, now: float) -> None:
        self._recalculate(now)
        elapsed = max(0.0, now - self._last_refill)
        self._tokens = min(max(1.0, self.config.burst), self._tokens + elapsed * self._rate)
        self._quick_tokens = min(max(1.0, self.config.quick_probe_rate), self._quick_tokens + elapsed * self.config.quick_probe_rate)
        self._last_refill = now

    @staticmethod
    def _priority_value(priority: str) -> int:
        return {"P0": 0, "P1": 1, "P2": 2, "P3": 3}.get(priority, 3)

    @staticmethod
    def _priority_weight(priority: str) -> int:
        return {"P0": 8, "P1": 4, "P2": 2, "P3": 1}.get(priority, 1)

    def _state(self, table: dict[str, _FairState], serial: str, instance_id: str, now: float) -> _FairState:
        state = table.get(serial)
        if state is None or state.instance_id != instance_id:
            state = table[serial] = _FairState(instance_id, now)
        return state

    def _selected(self, pending: dict[str, _Pending], fair: dict[str, _FairState], now: float, *, weighted: bool) -> _Pending | None:
        if not pending:
            return None
        def key(item: _Pending) -> tuple[float, float, float, int]:
            state = fair[item.serial]
            age = max(0.0, now - state.first_wait_at)
            effective = max(0, self._priority_value(item.priority) - int(age / 1.0)) if weighted else 0
            share = state.served / self._priority_weight(item.priority) if weighted else state.served
            return effective, share, state.last_served_at, item.sequence
        return min(pending.values(), key=key)

    def _reserve(self, serial: str, instance_id: str, priority: str, timeout: float, *, quick: bool) -> tuple[CapacityReservation | None, float, str]:
        started = time.monotonic(); deadline = started + max(0.0, timeout)
        pending = self._quick_pending if quick else self._pending
        fair = self._quick_fair if quick else self._fair
        merged = self._quick_merged if quick else self._merged
        queue_limit = self.config.quick_queue_size if quick else self.config.queue_size
        with self._condition:
            if self._closed:
                return None, 0.0, "scheduler_shutdown"
            self._registered.add(serial)
            state = self._state(fair, serial, instance_id, started)
            active = self._reservations.get((quick, serial))
            if active is not None:
                if active.instance_id == instance_id:
                    merged[serial] = merged.get(serial, 0) + 1
                    return None, 0.0, "scheduler_merged"
                self._finish_reservation_locked(active, commit=False, abandoned=True)
            existing = pending.get(serial)
            if existing:
                if existing.instance_id == instance_id:
                    merged[serial] = merged.get(serial, 0) + 1
                    if self._priority_value(priority) < self._priority_value(existing.priority):
                        existing.priority = priority
                    return None, 0.0, "scheduler_merged"
                pending.pop(serial, None)
            if len(pending) >= max(1, queue_limit):
                if quick: self._quick_capacity_limited += 1
                else: self._capacity_limited += 1
                state.timeouts += 1
                return None, 0.0, "capacity_limited"
            self._sequence += 1
            request = _Pending(serial, instance_id, priority, started, self._sequence)
            pending[serial] = request
            if quick: self._quick_peak_queue = max(self._quick_peak_queue, len(pending))
            else: self._peak_queue = max(self._peak_queue, len(pending))
            while not self._closed:
                now = time.monotonic(); self._refill(now)
                if pending.get(serial) is not request:
                    return None, (now-started)*1000, "scheduler_cancelled"
                tokens = self._quick_tokens if quick else self._tokens
                reserved = sum(1 for item in self._reservations.values() if item.quick == quick)
                available = tokens - reserved
                if self._selected(pending, fair, now, weighted=not quick) is request and available >= 1.0:
                    pending.pop(serial, None)
                    reservation = CapacityReservation(self, serial, instance_id, priority, quick)
                    self._reservations[(quick, serial)] = reservation
                    self._reservation_counts[("quick" if quick else "full") + "_reserved"] += 1
                    waited = now - started; self._samples["quick_queue" if quick else "queue"].append(waited)
                    self._condition.notify_all()
                    return reservation, waited * 1000, ""
                remaining = deadline - now
                if remaining <= 0:
                    pending.pop(serial, None); state.timeouts += 1
                    if now - state.first_wait_at >= max(1.0, timeout * 2): state.starvation_count += 1
                    if quick: self._quick_capacity_limited += 1
                    else: self._capacity_limited += 1
                    self._samples["quick_queue" if quick else "queue"].append(now-started); self._condition.notify_all()
                    return None, (now-started)*1000, "capacity_limited"
                rate = self.config.quick_probe_rate if quick else self._rate
                token_wait = max(.005, (1.0 - available) / max(rate, .001))
                self._condition.wait(min(.05, remaining, token_wait))
            return None, (time.monotonic()-started)*1000, "scheduler_shutdown"

    def _finish_reservation_locked(self, reservation: CapacityReservation, *, commit: bool, abandoned: bool = False) -> bool:
        key = (reservation.quick, reservation.serial)
        if reservation.finished or self._reservations.get(key) is not reservation:
            return False
        self._reservations.pop(key, None)
        prefix = "quick" if reservation.quick else "full"
        if commit:
            reservation.committed = True
            if reservation.quick: self._quick_tokens = max(0.0, self._quick_tokens - 1.0)
            else: self._tokens = max(0.0, self._tokens - 1.0)
            self._reservation_counts[prefix + "_committed"] += 1
            fair = self._quick_fair if reservation.quick else self._fair
            state = fair.get(reservation.serial)
            if state is not None and state.instance_id == reservation.instance_id:
                now = time.monotonic()
                state.served += 1; state.last_served_at = now; state.first_wait_at = now; state.timeouts = 0
            if not reservation.quick:
                priority = reservation.priority if reservation.priority in self._priority_served else "P3"
                self._priority_served[priority] += 1
        else:
            self._reservation_counts[prefix + "_refunded"] += 1
            self._reservation_counts[prefix + "_token_waste_prevented"] += 1
            if abandoned: self._reservation_counts[prefix + "_abandoned"] += 1
        reservation.finished = True
        self._condition.notify_all()
        return True

    def _finish_reservation(self, reservation: CapacityReservation, *, commit: bool, abandoned: bool = False) -> bool:
        with self._condition:
            return self._finish_reservation_locked(reservation, commit=commit, abandoned=abandoned)

    def reserve(self, serial: str, instance_id: str, priority: str, timeout: float | None = None) -> tuple[CapacityReservation | None, float, str]:
        return self._reserve(serial, instance_id, priority, self.config.queue_wait_timeout if timeout is None else timeout, quick=False)

    def reserve_quick_probe(self, serial: str, instance_id: str, timeout: float | None = None) -> tuple[CapacityReservation | None, float, str]:
        return self._reserve(serial, instance_id, "P1", self.config.queue_wait_timeout if timeout is None else timeout, quick=True)

    def acquire(self, serial: str, instance_id: str, priority: str, timeout: float | None = None) -> tuple[bool, float, str]:
        reservation, waited, code = self.reserve(serial, instance_id, priority, timeout)
        return bool(reservation and reservation.commit()), waited, code

    def acquire_quick_probe(self, serial: str, instance_id: str, timeout: float | None = None) -> tuple[bool, float, str]:
        reservation, waited, code = self.reserve_quick_probe(serial, instance_id, timeout)
        return bool(reservation and reservation.commit()), waited, code

    def stable_interval(self) -> float:
        with self._condition:
            self._recalculate(time.monotonic())
            return max(self.config.stable_min_interval, min(self.config.stable_max_interval, max(1, len(self._registered)) / max(self._rate, .001)))

    @staticmethod
    def _waits(values: deque[float]) -> tuple[float, float, float]:
        if not values: return 0.0, 0.0, 0.0
        ordered = sorted(values); index = min(len(ordered)-1, math.ceil(len(ordered)*.95)-1)
        return sum(values)*1000/len(values), ordered[index]*1000, max(values)*1000

    def diagnostics(self) -> dict[str, object]:
        with self._condition:
            now = time.monotonic(); self._recalculate(now)
            demand = len(self._registered) / max(self.config.stable_min_interval, .001); rate = self._rate
            avg, p95, maximum = self._waits(self._samples["queue"]); qavg, qp95, qmax = self._waits(self._samples["quick_queue"])
            fair = {serial: {"served": state.served, "timeouts": state.timeouts, "starvation_count": state.starvation_count, "fairness_age_ms": int(max(0, now-state.first_wait_at)*1000)} for serial, state in self._fair.items()}
            quick_fair = {serial: {"served": state.served, "timeouts": state.timeouts, "starvation_count": state.starvation_count, "fairness_age_ms": int(max(0, now-state.first_wait_at)*1000)} for serial, state in self._quick_fair.items()}
            return {"estimated_capacity_per_second": round(rate, 3), "current_demand_per_second": round(demand, 3), "allowed_rate_per_second": round(rate, 3), "utilization": round(demand/max(rate, .001), 3), "overloaded": demand > rate, "capacity_insufficient": demand > rate, "auto_tune_enabled": self.config.auto_tune_enabled, "agent_count": self.config.agent_count, "full_observe_concurrency": self.config.full_observe_concurrency, "classify_concurrency": self.config.classify_concurrency, "configured_global_rate": self.config.configured_global_rate, "safety_factor": self.config.safety_factor, "recalculate_interval": self.config.recalculate_interval, "max_rate": self.config.max_rate, "burst": self.config.burst, "stable_interval_seconds": round(max(self.config.stable_min_interval, min(self.config.stable_max_interval, max(1, len(self._registered))/max(rate, .001))), 3), "queue_current": len(self._pending), "queue_peak": self._peak_queue, "queue_limit": self.config.queue_size, "capacity_limited_count": self._capacity_limited, "queue_wait_average_ms": round(avg, 2), "queue_wait_p95_ms": round(p95, 2), "queue_wait_max_ms": round(maximum, 2), "served": {serial: row["served"] for serial, row in fair.items()}, "fairness": fair, "priority_served": dict(self._priority_served), "merged": dict(self._merged), "quick_queue_current": len(self._quick_pending), "quick_queue_peak": self._quick_peak_queue, "quick_queue_limit": self.config.quick_queue_size, "quick_capacity_limited_count": self._quick_capacity_limited, "quick_queue_wait_average_ms": round(qavg, 2), "quick_queue_wait_p95_ms": round(qp95, 2), "quick_queue_wait_max_ms": round(qmax, 2), "quick_served": {serial: row["served"] for serial, row in quick_fair.items()}, "quick_fairness": quick_fair, "quick_merged": dict(self._quick_merged), "active_reservations": len(self._reservations), **self._reservation_counts}

    def shutdown(self) -> None:
        with self._condition:
            for reservation in list(self._reservations.values()):
                self._finish_reservation_locked(reservation, commit=False, abandoned=True)
            self._closed = True; self._pending.clear(); self._quick_pending.clear(); self._registered.clear(); self._condition.notify_all()
