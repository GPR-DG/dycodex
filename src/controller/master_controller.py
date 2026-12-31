from __future__ import annotations

from collections import deque
from copy import deepcopy
from dataclasses import dataclass, field
import time
import threading
from typing import Any, Callable, Mapping, Sequence

from controller.device_worker import DeviceWorker, DeviceWorkerConfig
from controller.heartbeat import WorkerHeartbeat
from controller.parameter_sampler import sample_ui_parameters
from controller.business_adapter import BusinessPlanSampler, BusinessProfile
from controller.status_store import StatusStore
from controller.worker_supervisor import WorkerSupervisor, WorkerSupervisorConfig
from controller.page_observation_adapter import PageObservationAdapter
from controller.observation_capacity_planner import ObservationCapacityConfig, ObservationCapacityPlanner
from controller.observation_agent_pool import ObservationAgentPool
from watchdog_resource_manager import WatchdogResourceConfig, WatchdogResourceManager


@dataclass(frozen=True)
class MasterControllerConfig:
    session_seed: str
    process_mode: str = "mock"
    heartbeat_interval_sec: float = 1.0
    worker_heartbeat_timeout_sec: float = 5.0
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
    snapshot_restore_max_age_sec: float = 300.0
    snapshot_restore_allow_time_migration: bool = True
    snapshot_restore_clear_expired_deadlines: bool = True
    worker_start_batch_size: int = 0
    worker_start_batch_interval_sec: float = 0.5
    worker_start_max_concurrent: int | None = None
    max_worker_processes: int | None = None
    ipc_poll_max_messages_per_round: int = 200
    ipc_poll_max_duration_sec: float = 0.2
    heartbeat_aggregation_enabled: bool = True
    heartbeat_keep_latest_per_worker: bool = True
    heartbeat_backlog_warning_threshold: int = 500
    heartbeat_noisy_worker_warning_threshold: int = 100
    ipc_poll_fairness_window_size: int = 10
    ipc_poll_limit_hit_warning_count: int = 3
    ipc_poll_backlog_estimate_enabled: bool = True
    ipc_poll_backlog_warning_threshold: int = 500
    ipc_poll_fairness_min_seen_ratio: float = 0.8
    parameter_profile: Mapping[str, Any] = field(default_factory=dict)
    current_task_intent: str = "feed_scroll"


class MasterController:
    """Offline master supporting in-memory mock and process_mock workers."""

    def __init__(
        self,
        serials: Sequence[str],
        config: MasterControllerConfig,
        *,
        status_store: StatusStore | None = None,
        on_worker_status_changed: Callable[[WorkerHeartbeat], None] | None = None,
        worker_config_overrides_factory: Callable[[str, Mapping[str, Any]], Mapping[str, Any]] | None = None,
        observation_agent_target: Callable[[Any], None] | None = None,
        action_resource_manager: Any | None = None,
        scroll_controller: Any | None = None,
        action_guard: Any | None = None,
    ) -> None:
        if config.process_mode not in {"mock", "process_mock"}:
            raise ValueError("process_mode must be 'mock' or 'process_mock'")
        self.config = config
        self.status_store = status_store or StatusStore()
        self._on_worker_status_changed = on_worker_status_changed
        self._worker_config_overrides_factory = worker_config_overrides_factory
        self._observation_agent_target = observation_agent_target
        self._action_resource_manager = action_resource_manager
        self._scroll_controller = scroll_controller
        self._action_guard = action_guard
        self._observation_lock = threading.RLock()
        self.observation_resource_manager: WatchdogResourceManager | None = None
        self._observation_adapter: PageObservationAdapter | None = None
        self.serials = list(
            dict.fromkeys(str(serial).strip() for serial in serials if str(serial).strip())
        )
        self.workers: dict[str, DeviceWorker] = {}
        self.supervisor: WorkerSupervisor | None = None
        self.last_process_messages = []
        self._poll_round_index = 0
        self._consecutive_limit_hit_count = 0
        window_size = max(1, int(config.ipc_poll_fairness_window_size))
        self._limit_hit_history: deque[bool] = deque(maxlen=window_size)
        self._seen_serial_history: deque[set[str]] = deque(maxlen=window_size)
        self._message_poll_stats = self._default_message_poll_stats()
        self._snapshot_restore_metadata: dict[str, object] = {
            "resilience_snapshot_version": 1,
            "snapshot_time_migrated": False,
            "snapshot_time_trusted": False,
            "snapshot_restore_reason": "not_restored",
        }
        if config.process_mode == "mock":
            self.workers = {
                serial: DeviceWorker(
                    serial,
                    DeviceWorkerConfig(
                        session_seed=config.session_seed,
                        parameter_profile=config.parameter_profile,
                        current_task_intent=config.current_task_intent,
                        process_mode="mock",
                    ),
                )
                for serial in self.serials
            }
        else:
            self.supervisor = WorkerSupervisor(
                WorkerSupervisorConfig(
                    session_seed=config.session_seed,
                    heartbeat_interval_sec=config.heartbeat_interval_sec,
                    heartbeat_timeout_sec=config.worker_heartbeat_timeout_sec,
                    restart_on_worker_exit=config.restart_on_worker_exit,
                    restart_on_heartbeat_timeout=config.restart_on_heartbeat_timeout,
                    max_restart_attempts_per_worker=config.max_restart_attempts_per_worker,
                    restart_backoff_initial_sec=config.restart_backoff_initial_sec,
                    restart_backoff_max_sec=config.restart_backoff_max_sec,
                    restart_backoff_multiplier=config.restart_backoff_multiplier,
                    restart_failure_window_sec=config.restart_failure_window_sec,
                    quarantine_after_consecutive_failures=config.quarantine_after_consecutive_failures,
                    quarantine_duration_sec=config.quarantine_duration_sec,
                    isolate_sustained_failure=config.isolate_sustained_failure,
                    restart_jitter_enabled=config.restart_jitter_enabled,
                    restart_jitter_ratio_min=config.restart_jitter_ratio_min,
                    restart_jitter_ratio_max=config.restart_jitter_ratio_max,
                    restart_jitter_seed=config.restart_jitter_seed,
                    max_worker_processes=config.max_worker_processes,
                    worker_start_batch_size=config.worker_start_batch_size,
                    worker_start_batch_interval_sec=config.worker_start_batch_interval_sec,
                    worker_start_max_concurrent=config.worker_start_max_concurrent,
                    parameter_profile=config.parameter_profile,
                    current_task_intent=config.current_task_intent,
                )
            )

    @staticmethod
    def _business_profile(config_snapshot: Mapping[str, Any], config_version: str) -> dict[str, Any]:
        ranges = ((config_snapshot.get("ui_parameters") or {}).get("ranges") or {})
        def values(key: str) -> list[float]:
            value = ranges.get(key) or {"min": 0, "max": 0}
            return [value.get("min", 0), value.get("max", 0)]
        return {
            "profile_id": "ui-feed-only", "config_version": config_version or "ui", "business_actions_enabled": False,
            "session_duration_minutes_range": values("runtime.duration_minutes"),
            "like_probability_percent_range": values("feed.like_probability"), "favorite_probability_percent_range": values("feed.favorite_probability"),
            "comment_panel_probability_percent_range": values("comment.open_probability"), "comment_probability_percent_range": values("comment.publish_probability"),
            "profile_enter_probability_percent_range": values("profile.enter_probability"), "search_probability_percent_range": values("search.probability"),
            "live_enter_probability_percent_range": values("live.enter_probability"), "safe_scroll_enabled": False,
            "safe_scroll_area_policy": "not_enabled", "per_device_jitter_enabled": True,
        }

    def _accept_worker_heartbeat(self, heartbeat: WorkerHeartbeat) -> bool:
        accepted = self.status_store.update_heartbeat(heartbeat)
        if accepted and self._on_worker_status_changed:
            try:
                self._on_worker_status_changed(heartbeat)
            except Exception:
                pass
        return accepted

    def start_worker(self, serial: str, *, config_snapshot: Mapping[str, Any], config_version: str, config_fingerprint: str, batch_id: str, session_seed: str, action_enabled: bool = False, action_max_swipes: int = 0, action_duration_seconds: float | None = None, action_start_delay_seconds: float | None = None, task_generation: int = 0, connection_generation: int = 0) -> DeviceWorker:
        if self.config.process_mode != "mock":
            raise RuntimeError("UI worker base requires mock mode")
        normalized = str(serial).strip()
        worker: DeviceWorker | None = None
        try:
            existing = self.workers.get(normalized)
            if existing and existing.snapshot()["lifecycle_state"] in {"ready", "paused", "running"}:
                return existing
            if existing:
                existing.stop(.5)
                self.workers.pop(normalized, None)
                self.status_store.invalidate_worker(normalized)
            sampled = sample_ui_parameters(config_snapshot, normalized, session_seed, batch_id)
            plan = BusinessPlanSampler(
                BusinessProfile.from_mapping(self._business_profile(config_snapshot, config_version)),
                session_seed,
                batch_id,
            ).sample(normalized)
            sampled["business_plan"] = {
                "session_duration_ms": plan.session_duration_ms,
                "like_probability_basis_points": plan.like_probability_basis_points,
                "favorite_probability_basis_points": plan.favorite_probability_basis_points,
                "comment_like_probability_basis_points": max(
                    0,
                    min(
                        10_000,
                        round(float(sampled.get("comment.like_probability", 0) or 0) * 100),
                    ),
                ),
                "profile_enter_probability_basis_points": plan.profile_enter_probability_basis_points,
                "search_probability_basis_points": plan.search_probability_basis_points,
                "comment_panel_probability_basis_points": plan.comment_panel_probability_basis_points,
                "comment_probability_basis_points": plan.comment_probability_basis_points,
                "live_enter_probability_basis_points": plan.live_enter_probability_basis_points,
            }
            observation = dict(config_snapshot.get("worker_page_observation") or {})
            action = dict(config_snapshot.get("worker_feed_action") or {})
            safe_gesture = dict(action.get("safe_gesture") or {})
            ranges = dict(((config_snapshot.get("ui_parameters") or {}).get("ranges") or {}))
            dwell_range = dict(ranges.get("feed.stay_seconds") or {"min": 3, "max": 65})
            interstitial_dwell_range = self._bounded_ms_range(
                ranges.get("feed.interstitial_stay_ms")
                or {"min": 1000, "max": 6000}
            )
            sampled_duration = float(sampled.get("runtime.duration_minutes", 0) or 0) * 60.0
            sampled_start_delay = float(sampled.get("runtime.start_delay_seconds", 0) or 0)
            overrides = dict(self._worker_config_overrides_factory(normalized, config_snapshot) or {}) if self._worker_config_overrides_factory else {}
            observation_enabled = bool(overrides.get("observation_enabled", observation.get("enabled", False)))
            if observation_enabled and overrides.get("page_observer") is None:
                self._ensure_observation_adapter(observation, overrides)
            worker = DeviceWorker(
                normalized,
                DeviceWorkerConfig(
                    session_seed=session_seed,
                    current_task_intent=self.config.current_task_intent,
                    process_mode="mock",
                    config_version=config_version,
                    config_fingerprint=config_fingerprint,
                    config_snapshot=deepcopy(dict(config_snapshot)),
                    sampled_parameters=sampled,
                    heartbeat_interval_sec=self.config.heartbeat_interval_sec,
                    observation_enabled=observation_enabled,
                    observation_interval_sec=float(overrides.get("observation_interval_sec", observation.get("interval_seconds", self.config.heartbeat_interval_sec))),
                    observation_timeout_sec=float(overrides.get("observation_timeout_sec", observation.get("timeout_seconds", 2.0))),
                    foreground_timeout_sec=self._bounded_float(observation.get("foreground_timeout_seconds", observation.get("timeout_seconds", 2.0)), "foreground_timeout_seconds"),
                    normal_retry_sec=self._bounded_float(observation.get("normal_retry_seconds", observation.get("interval_seconds", 1.0)), "normal_retry_seconds"),
                    error_retry_sec=self._bounded_float(observation.get("error_retry_seconds", observation.get("interval_seconds", 1.0)), "error_retry_seconds"),
                    unknown_debounce_count=self._bounded_int(observation.get("unknown_debounce_count", 3), "unknown_debounce_count"),
                    ambiguous_debounce_count=self._bounded_int(observation.get("ambiguous_debounce_count", 2), "ambiguous_debounce_count"),
                    error_debounce_count=self._bounded_int(observation.get("error_debounce_count", 3), "error_debounce_count"),
                    page_observer=overrides.get("page_observer") or (self._observation_adapter if observation_enabled else None),
                    policy_evaluator=overrides.get("policy_evaluator"),
                    instance_validator=self.status_store.is_current_instance,
                    foreground_fast_interval_sec=self._bounded_float(observation.get("quick_probe_interval_seconds", observation.get("foreground_fast_interval_seconds", observation.get("interval_seconds", .8))), "quick_probe_interval_seconds"),
                    foreground_full_verify_interval_sec=self._bounded_float(observation.get("foreground_full_verify_interval_seconds", 10), "foreground_full_verify_interval_seconds"),
                    bootstrap_full_observe_interval_sec=self._bounded_float(observation.get("bootstrap_full_observe_interval_seconds", .6), "bootstrap_full_observe_interval_seconds"),
                    burst_full_observe_interval_sec=self._bounded_float(observation.get("burst_full_observe_interval_seconds", .6), "burst_full_observe_interval_seconds"),
                    stable_full_observe_interval_sec=self._bounded_float(observation.get("stable_full_observe_interval_seconds", 2.5), "stable_full_observe_interval_seconds"),
                    max_burst_observations=self._bounded_int(observation.get("max_burst_observations", 3), "max_burst_observations"),
                    stable_confirmation_count=self._bounded_int(observation.get("stable_confirmation_count", 2), "stable_confirmation_count"),
                    degraded_stable_confirmation_count=self._bounded_int(observation.get("degraded_stable_confirmation_count", 3), "degraded_stable_confirmation_count"),
                    stable_confidence_threshold=self._bounded_float(observation.get("stable_confidence_threshold", .8), "stable_confidence_threshold"),
                    max_result_staleness_sec=self._bounded_float(observation.get("max_full_classification_age_seconds", observation.get("max_result_staleness_seconds", 60)), "max_full_classification_age_seconds"),
                    error_backoff_initial_sec=self._bounded_float(observation.get("error_backoff_initial_seconds", 1), "error_backoff_initial_seconds"),
                    error_backoff_max_sec=self._bounded_float(observation.get("error_backoff_max_seconds", 6), "error_backoff_max_seconds"),
                    max_full_observe_per_device_per_minute=self._bounded_int(observation.get("max_full_observe_per_device_per_minute", 30), "max_full_observe_per_device_per_minute"),
                    page_change_confirmation_deadline_sec=self._bounded_float(observation.get("page_change_confirmation_deadline_seconds", 5), "page_change_confirmation_deadline_seconds"),
                    action_enabled=bool(action_enabled),
                    action_resource_manager=self._action_resource_manager if action_enabled else None,
                    scroll_controller=self._scroll_controller if action_enabled else None,
                    action_guard=self._action_guard if action_enabled else None,
                    recovery_action_executor=overrides.get("recovery_action_executor") if action_enabled else None,
                    app_recovery_executor=overrides.get("app_recovery_executor") if action_enabled else None,
                    recoverable_stage_window_sec=self._bounded_float(action.get("recoverable_stage_window_seconds", 8), "worker_feed_action.recoverable_stage_window_seconds"),
                    feed_anomaly_max_completion_swipes=self._bounded_int(action.get("feed_anomaly_max_completion_swipes", 2), "worker_feed_action.feed_anomaly_max_completion_swipes"),
                    app_recovery_cooldown_sec=self._bounded_float(action.get("app_recovery_cooldown_seconds", 30), "worker_feed_action.app_recovery_cooldown_seconds"),
                    app_recovery_max_attempts_per_task=self._bounded_int(action.get("app_recovery_max_attempts_per_task", 3), "worker_feed_action.app_recovery_max_attempts_per_task"),
                    dwell_seconds_range=(float(dwell_range.get("min", 3)), float(dwell_range.get("max", 65))),
                    interstitial_dwell_ms_range=interstitial_dwell_range,
                    runtime_duration_seconds=max(0.0, float(action_duration_seconds if action_duration_seconds is not None else sampled_duration)),
                    action_start_delay_seconds=max(0.0, float(action_start_delay_seconds if action_start_delay_seconds is not None else sampled_start_delay)),
            action_poll_interval_sec=self._bounded_float(action.get("poll_interval_seconds", .2), "worker_feed_action.poll_interval_seconds"),
            post_swipe_confirmation_timeout_sec=self._bounded_float(action.get("post_swipe_confirmation_timeout_seconds", 5), "worker_feed_action.post_swipe_confirmation_timeout_seconds"),
            resume_pending_action_settle_timeout_sec=self._bounded_float(action.get("resume_pending_action_settle_timeout_seconds", action.get("post_swipe_confirmation_timeout_seconds", 5)), "worker_feed_action.resume_pending_action_settle_timeout_seconds"),
            post_swipe_foreground_evidence_max_age_sec=self._bounded_float(action.get("post_swipe_foreground_evidence_max_age_seconds", 2), "worker_feed_action.post_swipe_foreground_evidence_max_age_seconds"),
            action_signature_confidence_threshold=max(.70, min(1.0, float(action.get("signature_confidence_threshold", .70)))),
            dynamic_safe_gesture_enabled=bool(safe_gesture.get("enabled", False)),
            safe_gesture_config=safe_gesture,
            max_swipes=max(0, int(action_max_swipes)),
                    task_generation=int(task_generation),
                    connection_generation=int(connection_generation),
                ),
                heartbeat_sink=self._accept_worker_heartbeat,
            )
            self.status_store.register_worker_instance(normalized, worker.worker_instance_id, time.monotonic())
            result = worker.start()
            if not result.success:
                raise RuntimeError(result.message or result.error_code or "Worker.start() failed")
            if worker.snapshot().get("lifecycle_state") not in {"ready", "paused"}:
                raise RuntimeError("worker did not enter ready/paused")
            stored_status = self.status_store.get_device(normalized) or {}
            if (
                not self.status_store.is_current_instance(normalized, worker.worker_instance_id)
                or "sequence" not in stored_status
            ):
                raise RuntimeError("initial heartbeat was not accepted by current instance")
            self.workers[normalized] = worker
            if normalized not in self.serials:
                self.serials.append(normalized)
            return worker
        except Exception as exc:
            if worker:
                try:
                    worker.stop(.5)
                except Exception:
                    pass
            self.workers.pop(normalized, None)
            self.status_store.invalidate_worker(normalized)
            raise RuntimeError(f"worker_start_failed: {type(exc).__name__}: {exc}") from exc

    def _ensure_observation_adapter(self, observation: Mapping[str, Any], overrides: Mapping[str, Any]) -> None:
        with self._observation_lock:
            resources = self._observation_resources(observation)
            active = any(item.snapshot().get("lifecycle_state") not in {"stopped", "failed"} for item in self.workers.values())
            diagnostics = self.observation_resource_manager.diagnostics() if self.observation_resource_manager else {}
            idle = not active and (not self._observation_adapter or self._observation_adapter.active_process_count() == 0) and diagnostics.get("current_in_use", 0) == diagnostics.get("waiting", 0) == diagnostics.get("deferred", 0) == 0
            agent_count = self._bounded_int(observation.get("observation_agent_processes", observation.get("full_observe_io_max_concurrent", 6)), "observation_agent_processes")
            current_count = int(getattr(getattr(self._observation_adapter, "_agent_pool", None), "size", 0))
            expected_count = 0 if overrides.get("foreground_checker") is not None or overrides.get("observer") is not None else agent_count
            if self.observation_resource_manager is not None and not (idle and (self.observation_resource_manager.config != resources or current_count != expected_count)):
                return
            if self.observation_resource_manager:
                if self._observation_adapter: self._observation_adapter.shutdown()
                self.observation_resource_manager.shutdown()
            self.observation_resource_manager = WatchdogResourceManager(resources)
            capacity = ObservationCapacityPlanner(ObservationCapacityConfig(auto_tune_enabled=bool(observation.get("capacity_auto_tune_enabled", True)), agent_count=agent_count, full_observe_concurrency=resources.full_observe_io_max_concurrent, classify_concurrency=resources.page_classify_cpu_max_concurrent, configured_global_rate=self._bounded_float(observation.get("configured_global_full_observe_rate_per_second", 6), "configured_global_full_observe_rate_per_second"), safety_factor=max(.1, min(1.0, float(observation.get("capacity_safety_factor", .75)))), recalculate_interval=self._bounded_float(observation.get("capacity_recalculate_interval_seconds", 5), "capacity_recalculate_interval_seconds"), stable_min_interval=self._bounded_float(observation.get("stable_full_observe_min_interval_seconds", 2.5), "stable_full_observe_min_interval_seconds"), stable_max_interval=self._bounded_float(observation.get("stable_full_observe_max_interval_seconds", 60), "stable_full_observe_max_interval_seconds"), queue_size=self._bounded_large_int(observation.get("max_scheduler_queue_size", 256), "max_scheduler_queue_size"), queue_wait_timeout=self._bounded_float(observation.get("scheduler_queue_wait_timeout_seconds", 1), "scheduler_queue_wait_timeout_seconds"), burst=self._bounded_float(observation.get("global_full_observe_burst", 6), "global_full_observe_burst"), sample_window=self._bounded_large_int(observation.get("metrics_sample_window", 256), "metrics_sample_window"), quick_probe_rate=self._bounded_float(observation.get("quick_probe_global_rate_per_second", 30), "quick_probe_global_rate_per_second"), quick_queue_size=self._bounded_large_int(observation.get("max_quick_probe_queue_size", 256), "max_quick_probe_queue_size")))
            startup_timeout = self._bounded_float(observation.get("agent_startup_timeout_seconds", 10), "agent_startup_timeout_seconds")
            pool = ObservationAgentPool(agent_count, worker_target=self._observation_agent_target, affinity_grace_seconds=float(observation.get("affinity_grace_seconds", .05)), migration_cooldown_seconds=float(observation.get("agent_migration_cooldown_seconds", 2)), agent_startup_timeout_seconds=startup_timeout) if self._observation_agent_target else None
            self._observation_adapter = PageObservationAdapter(config=None, foreground_checker=overrides.get("foreground_checker"), observer=overrides.get("observer"), resource_manager=self.observation_resource_manager, foreground_timeout=self._bounded_float(observation.get("foreground_timeout_seconds", observation.get("timeout_seconds", 2.0)), "foreground_timeout_seconds"), observation_agent_processes=agent_count, agent_pool=pool, capacity_planner=capacity, metrics_sample_window=self._bounded_large_int(observation.get("metrics_sample_window", 256), "metrics_sample_window"), affinity_grace_seconds=float(observation.get("affinity_grace_seconds", .05)), agent_migration_cooldown_seconds=float(observation.get("agent_migration_cooldown_seconds", 2)), max_sessions_per_agent=self._bounded_int(observation.get("max_sessions_per_agent", 32), "max_sessions_per_agent"), session_idle_ttl_seconds=self._bounded_duration(observation.get("session_idle_ttl_seconds", 300), "session_idle_ttl_seconds"), agent_acquire_timeout_seconds=self._bounded_float(observation.get("agent_acquire_timeout_seconds", .8), "agent_acquire_timeout_seconds"), agent_startup_timeout_seconds=startup_timeout, request_start_timeout_seconds=self._bounded_float(observation.get("request_start_timeout_seconds", .5), "request_start_timeout_seconds"), app_current_probe_enabled=bool(observation.get("app_current_probe_enabled", False)), quick_probe_enabled=bool(observation.get("quick_probe_enabled", True)), quick_probe_timeout_seconds=self._bounded_float(observation.get("quick_probe_timeout_seconds", .8), "quick_probe_timeout_seconds"), quick_probe_start_timeout_seconds=self._bounded_float(observation.get("quick_probe_start_timeout_seconds", .5), "quick_probe_start_timeout_seconds"), session_connect_timeout_seconds=self._bounded_float(observation.get("session_connect_timeout_seconds", 5), "session_connect_timeout_seconds"), quick_probe_failure_cooldown_seconds=self._bounded_duration(observation.get("quick_probe_failure_cooldown_seconds", 5), "quick_probe_failure_cooldown_seconds"), quick_probe_max_consecutive_failures=self._bounded_int(observation.get("quick_probe_max_consecutive_failures", 1), "quick_probe_max_consecutive_failures"))

    @staticmethod
    def _bounded_int(value: Any, name: str) -> int:
        try: result = int(value)
        except (TypeError, ValueError) as exc: raise ValueError(f"worker_page_observation.{name} must be an integer") from exc
        if not 1 <= result <= 100: raise ValueError(f"worker_page_observation.{name} must be 1..100")
        return result

    @staticmethod
    def _bounded_float(value: Any, name: str) -> float:
        try: result = float(value)
        except (TypeError, ValueError) as exc: raise ValueError(f"worker_page_observation.{name} must be numeric") from exc
        if not 0.01 <= result <= 60: raise ValueError(f"worker_page_observation.{name} must be 0.01..60")
        return result

    @staticmethod
    def _bounded_large_int(value: Any, name: str) -> int:
        try: result = int(value)
        except (TypeError, ValueError) as exc: raise ValueError(f"worker_page_observation.{name} must be an integer") from exc
        if not 32 <= result <= 10000: raise ValueError(f"worker_page_observation.{name} must be 32..10000")
        return result

    @staticmethod
    def _bounded_duration(value: Any, name: str) -> float:
        try: result = float(value)
        except (TypeError, ValueError) as exc: raise ValueError(f"worker_page_observation.{name} must be numeric") from exc
        if not 1 <= result <= 86400: raise ValueError(f"worker_page_observation.{name} must be 1..86400")
        return result

    @staticmethod
    def _bounded_ms_range(value: Any) -> tuple[int, int]:
        if not isinstance(value, Mapping):
            raise ValueError("feed.interstitial_stay_ms must be a range object")
        low, high = value.get("min"), value.get("max")
        if (
            isinstance(low, bool)
            or isinstance(high, bool)
            or not isinstance(low, int)
            or not isinstance(high, int)
            or low <= 0
            or low > high
            or high > 60_000
        ):
            raise ValueError("feed.interstitial_stay_ms must be integer milliseconds inside [1, 60000]")
        return low, high

    def _observation_resources(self, observation: Mapping[str, Any]) -> WatchdogResourceConfig:
        return WatchdogResourceConfig(
            foreground_check_max_concurrent=self._bounded_int(observation.get("foreground_max_concurrent", 30), "foreground_max_concurrent"),
            quick_observe_max_concurrent=self._bounded_int(observation.get("quick_probe_max_concurrent", 20), "quick_probe_max_concurrent"),
            quick_observe_timeouts={priority: self._bounded_float(observation.get("quick_probe_timeout_seconds", .8), "quick_probe_timeout_seconds") for priority in ("P0", "P1", "P2", "P3")},
            full_observe_io_max_concurrent=self._bounded_int(observation.get("full_observe_io_max_concurrent", 6), "full_observe_io_max_concurrent"),
            page_classify_cpu_max_concurrent=self._bounded_int(observation.get("page_classify_cpu_max_concurrent", 4), "page_classify_cpu_max_concurrent"),
            resource_acquire_timeout_seconds_default=self._bounded_float(observation.get("resource_acquire_timeout_seconds", .8), "resource_acquire_timeout_seconds"),
            foreground_acquire_timeout_seconds=self._bounded_float(observation.get("resource_acquire_timeout_seconds", .8), "resource_acquire_timeout_seconds"),
            full_observe_io_acquire_timeout_seconds=self._bounded_float(observation.get("resource_acquire_timeout_seconds", .8), "resource_acquire_timeout_seconds"),
            page_classify_cpu_acquire_timeout_seconds=self._bounded_float(observation.get("resource_acquire_timeout_seconds", .8), "resource_acquire_timeout_seconds"),
        )

    def pause_worker(self, serial: str):
        worker = self.workers.get(serial); return worker.pause() if worker else None

    def resume_worker(self, serial: str):
        worker = self.workers.get(serial); return worker.resume() if worker else None

    def stop_worker(self, serial: str, timeout: float = 1.0):
        worker = self.workers.get(serial)
        if self._observation_adapter:
            self._observation_adapter.cancel(serial, worker.worker_instance_id if worker else None, "worker_stopped")
        return worker.stop(timeout) if worker else None

    def forget_worker(self, serial: str, worker_instance_id: str | None = None) -> None:
        worker = self.workers.get(serial)
        if worker_instance_id and (worker is None or worker.worker_instance_id != worker_instance_id):
            if self._observation_adapter:
                self._observation_adapter.cancel(serial, worker_instance_id, "device_disconnected")
                self._observation_adapter.forget(serial, worker_instance_id)
            return
        worker = self.workers.pop(serial, None)
        if self._observation_adapter:
            self._observation_adapter.cancel(serial, worker.worker_instance_id if worker else worker_instance_id, "device_disconnected")
        if worker:
            worker.stop(.5)
        if self._observation_adapter:
            self._observation_adapter.forget(serial)
        if self.observation_resource_manager:
            self.observation_resource_manager.cancel_deferred(serial)
        if not worker_instance_id or self.status_store.is_current_instance(serial, worker_instance_id):
            self.status_store.invalidate_worker(serial)

    def step_mock(self, serial: str | None = None, *, complete: bool = True) -> None:
        if self.config.process_mode != "mock":
            raise RuntimeError("step_mock is only available in mock mode")
        workers = [self.workers[serial]] if serial is not None else list(self.workers.values())
        for worker in workers:
            worker.step_mock(complete=complete)

    def collect_heartbeats(self) -> dict[str, dict[str, object]]:
        if self.config.process_mode == "mock":
            for worker in self.workers.values():
                self.status_store.update_heartbeat(worker.build_heartbeat())
        else:
            self.poll_process_messages(timeout=0.05)
        return {
            serial: status
            for serial, status in self.status_store.get_snapshot().items()
            if "sequence" in status
        }

    @staticmethod
    def _default_message_poll_stats() -> dict[str, object]:
        return {
            "last_poll_message_count": 0,
            "last_poll_heartbeat_count": 0,
            "last_poll_latest_heartbeat_count": 0,
            "last_poll_dropped_stale_heartbeat_count": 0,
            "last_poll_non_heartbeat_count": 0,
            "last_poll_limit_hit": False,
            "last_poll_duration_sec": 0.0,
            "last_poll_noisy_serials": [],
            "consecutive_limit_hit_count": 0,
            "recent_limit_hit_count": 0,
            "poll_trend_warning": False,
            "backlog_estimate_available": False,
            "last_poll_backlog_estimated_count": None,
            "last_poll_backlog_warning": False,
            "backlog_warning_reason": None,
            "poll_round_index": 0,
            "recent_poll_rounds": [],
            "recent_seen_serials": [],
            "recent_missing_serials": [],
            "recent_seen_serial_ratio": 0.0,
            "poll_fairness_warning": False,
            "poll_fairness_warning_reason": None,
        }

    def get_message_poll_stats(self) -> dict[str, object]:
        return dict(self._message_poll_stats)

    def reset_message_poll_stats(self) -> None:
        self._poll_round_index = 0
        self._consecutive_limit_hit_count = 0
        self._limit_hit_history.clear()
        self._seen_serial_history.clear()
        self._message_poll_stats = self._default_message_poll_stats()

    def _expected_fairness_serials(self) -> set[str]:
        if self.supervisor is None:
            return set()
        policy = self.supervisor.get_policy_snapshot()
        return {
            serial
            for serial, handle in self.supervisor.handles.items()
            if handle.process.is_alive()
            and not handle.expected_stop
            and not bool(policy.get(serial, {}).get("isolated"))
        }

    def poll_process_messages(
        self,
        timeout: float = 0.0,
        max_messages: int | None = None,
        max_duration_sec: float | None = None,
    ):
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return []
        message_limit = (
            self.config.ipc_poll_max_messages_per_round
            if max_messages is None
            else max_messages
        )
        duration_limit = (
            self.config.ipc_poll_max_duration_sec
            if max_duration_sec is None
            else max_duration_sec
        )
        messages = self.supervisor.poll_messages(
            timeout=timeout,
            max_messages=message_limit,
            max_duration_sec=duration_limit,
        )
        heartbeat_messages = [
            message
            for message in messages
            if message.message_type == "heartbeat"
        ]
        processed = messages
        if (
            self.config.heartbeat_aggregation_enabled
            and self.config.heartbeat_keep_latest_per_worker
        ):
            latest: dict[tuple[str, str | None], tuple[int, float, int]] = {}
            for index, message in enumerate(messages):
                if message.message_type != "heartbeat":
                    continue
                key = (message.serial, message.worker_instance_id)
                rank = (
                    int(message.payload.get("sequence") or 0),
                    float(
                        message.payload.get("monotonic_time")
                        or message.monotonic_time
                    ),
                    index,
                )
                if key not in latest or rank > latest[key]:
                    latest[key] = rank
            retained_indexes = {rank[2] for rank in latest.values()}
            processed = [
                message
                for index, message in enumerate(messages)
                if message.message_type != "heartbeat"
                or index in retained_indexes
            ]

        heartbeat_counts: dict[str, int] = {}
        for message in heartbeat_messages:
            heartbeat_counts[message.serial] = (
                heartbeat_counts.get(message.serial, 0) + 1
            )
        noisy_threshold = max(
            0,
            int(self.config.heartbeat_noisy_worker_warning_threshold),
        )
        latest_heartbeat_count = sum(
            message.message_type == "heartbeat"
            for message in processed
        )
        limit_hit = bool(self.supervisor.last_poll_limit_hit)
        self._poll_round_index += 1
        self._consecutive_limit_hit_count = (
            self._consecutive_limit_hit_count + 1 if limit_hit else 0
        )
        self._limit_hit_history.append(limit_hit)
        recent_limit_hit_count = sum(self._limit_hit_history)
        trend_threshold = max(1, int(self.config.ipc_poll_limit_hit_warning_count))
        poll_trend_warning = recent_limit_hit_count >= trend_threshold

        backlog = (
            self.supervisor.estimate_message_backlog()
            if self.config.ipc_poll_backlog_estimate_enabled
            else None
        )
        backlog_available = backlog is not None
        backlog_warning = (
            backlog_available
            and int(backlog) > max(0, int(self.config.ipc_poll_backlog_warning_threshold))
        )
        backlog_reason = (
            "estimated_backlog_exceeded"
            if backlog_warning
            else "estimate_unavailable"
            if not backlog_available
            else None
        )

        expected_serials = self._expected_fairness_serials()
        seen_this_round = {
            message.serial
            for message in processed
            if message.message_type == "heartbeat"
            and message.serial in expected_serials
            and (
                self.supervisor.handles.get(message.serial) is None
                or message.worker_instance_id
                == self.supervisor.handles[message.serial].worker_instance_id
            )
        }
        self._seen_serial_history.append(seen_this_round)
        recent_seen = set().union(*self._seen_serial_history) if self._seen_serial_history else set()
        recent_seen &= expected_serials
        recent_missing = expected_serials - recent_seen
        seen_ratio = (
            len(recent_seen) / len(expected_serials)
            if expected_serials
            else 1.0
        )
        fairness_warning = bool(
            expected_serials
            and seen_ratio < float(self.config.ipc_poll_fairness_min_seen_ratio)
        )
        self._message_poll_stats = {
            "last_poll_message_count": len(messages),
            "last_poll_heartbeat_count": len(heartbeat_messages),
            "last_poll_latest_heartbeat_count": latest_heartbeat_count,
            "last_poll_dropped_stale_heartbeat_count": (
                len(heartbeat_messages) - latest_heartbeat_count
            ),
            "last_poll_non_heartbeat_count": (
                len(messages) - len(heartbeat_messages)
            ),
            "last_poll_limit_hit": limit_hit,
            "last_poll_duration_sec": float(
                self.supervisor.last_poll_duration_sec
            ),
            "last_poll_noisy_serials": sorted(
                serial
                for serial, count in heartbeat_counts.items()
                if count > noisy_threshold
            ),
            "consecutive_limit_hit_count": self._consecutive_limit_hit_count,
            "recent_limit_hit_count": recent_limit_hit_count,
            "poll_trend_warning": poll_trend_warning,
            "backlog_estimate_available": backlog_available,
            "last_poll_backlog_estimated_count": backlog,
            "last_poll_backlog_warning": backlog_warning,
            "backlog_warning_reason": backlog_reason,
            "poll_round_index": self._poll_round_index,
            "recent_poll_rounds": [
                sorted(serials) for serials in self._seen_serial_history
            ],
            "recent_seen_serials": sorted(recent_seen),
            "recent_missing_serials": sorted(recent_missing),
            "recent_seen_serial_ratio": seen_ratio,
            "poll_fairness_warning": fairness_warning,
            "poll_fairness_warning_reason": (
                "seen_serial_ratio_below_threshold"
                if fairness_warning
                else None
            ),
        }
        self.last_process_messages = processed
        for message in processed:
            if message.message_type == "heartbeat":
                handle = self.supervisor.handles.get(message.serial)
                if (
                    handle is not None
                    and message.worker_instance_id != handle.worker_instance_id
                ):
                    continue
                self.status_store.update_heartbeat(
                    WorkerHeartbeat(**message.payload)
                )
            elif message.message_type == "worker_started":
                self.status_store.record_worker_started(message)
            elif message.message_type == "worker_error":
                self.status_store.record_worker_error(
                    serial=message.serial,
                    worker_instance_id=message.worker_instance_id,
                    monotonic_time=message.monotonic_time,
                    error=message.error,
                )
            elif message.message_type == "worker_stopped":
                expected_stop = bool(message.payload.get("expected_stop"))
                self.status_store.record_worker_stopped(
                    serial=message.serial,
                    worker_instance_id=message.worker_instance_id,
                    monotonic_time=message.monotonic_time,
                    expected_stop=expected_stop,
                    error=message.error or message.payload.get("error"),
                )
                if not expected_stop:
                    self.supervisor.mark_worker_failure(
                        message.serial,
                        "unexpected_exit",
                        now=message.monotonic_time,
                        failure_token=message.worker_instance_id,
                    )
            elif message.message_type == "command_ack":
                self.status_store.record_command_ack(message)
        self._sync_policy_status()
        return processed

    def start_all(self) -> None:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return
        batch_size = max(0, int(self.config.worker_start_batch_size))
        if batch_size > 0:
            self.schedule_worker_starts(self.serials)
            max_batches = (len(self.serials) + batch_size - 1) // batch_size
            interval = max(
                0.0,
                float(self.config.worker_start_batch_interval_sec),
            )
            for _ in range(max_batches):
                last_batch = self.get_start_schedule_snapshot()[
                    "last_start_batch_monotonic"
                ]
                now = None
                if last_batch is not None:
                    due = float(last_batch) + interval
                    time.sleep(
                        max(0.0, due - time.monotonic())
                    )
                    now = max(time.monotonic(), due)
                if not self.process_start_schedule(now=now):
                    break
            return
        for serial in self.serials:
            self.supervisor.start_worker(serial)

    def stop_all(self) -> None:
        if self.config.process_mode == "mock":
            if self._observation_adapter:
                self._observation_adapter.cancel_all("scheduler_shutdown")
            for worker in list(self.workers.values()): worker.stop(.5)
            if self.observation_resource_manager:
                self.observation_resource_manager.shutdown()
            if self._observation_adapter:
                self._observation_adapter.shutdown()
            return
        if self.supervisor is not None:
            self.supervisor.stop_all()

    def restart_worker(self, serial: str):
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            raise RuntimeError("restart_worker is only available in process_mock mode")
        return self.supervisor.restart_worker(serial)

    def send_command(self, serial: str, command: str) -> bool:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return False
        return self.supervisor.send_command(serial, command)

    def get_snapshot(self) -> dict[str, dict[str, object]]:
        return self.status_store.get_snapshot()

    def observation_diagnostics(self) -> dict[str, object]:
        adapter = self._observation_adapter.diagnostics() if self._observation_adapter else {"active_process_count": 0, "active": []}
        resources = self.observation_resource_manager.diagnostics() if self.observation_resource_manager else {}
        config = resources.get("config", {}) if isinstance(resources, dict) else {}
        return {"adapter": adapter, "resources": resources, "active_observations": adapter.get("active_process_count", 0), "agents": adapter.get("agents", {}), "capacity": adapter.get("capacity", {}), "devices": adapter.get("devices", {}), "config_fingerprint": resources.get("config_fingerprint", ""), "foreground_max": config.get("foreground_check_max_concurrent"), "full_observe_max": config.get("full_observe_io_max_concurrent"), "page_classify_max": config.get("page_classify_cpu_max_concurrent"), "current_in_use": resources.get("current_in_use", 0), "waiting": resources.get("waiting", 0), "deferred": resources.get("deferred", 0), "timeout_count": resources.get("timeout_count", 0)}

    def mark_missing_heartbeats(self, now: float) -> list[str]:
        return self.status_store.mark_missing_heartbeats(
            now,
            self.config.worker_heartbeat_timeout_sec,
        )

    def mark_worker_timeouts(self, now: float | None = None) -> list[str]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return []
        supervisor_timeouts = self.supervisor.mark_heartbeat_timeouts(
            now=now,
            timeout_sec=self.config.worker_heartbeat_timeout_sec,
        )
        current = time.monotonic() if now is None else float(now)
        store_timeouts = self.status_store.mark_missing_heartbeats(
            current,
            self.config.worker_heartbeat_timeout_sec,
        )
        timed_out = list(dict.fromkeys(supervisor_timeouts + store_timeouts))
        for serial in supervisor_timeouts:
            handle = self.supervisor.handles.get(serial)
            self.supervisor.mark_worker_failure(
                serial,
                "heartbeat_timeout",
                now=current,
                failure_token=handle.worker_instance_id if handle else None,
            )
        self._sync_policy_status()
        return timed_out

    def _sync_policy_status(self) -> None:
        if self.supervisor is None:
            return
        for serial, policy in self.supervisor.get_policy_snapshot().items():
            self.status_store.update_restart_policy(
                serial,
                {**policy, **self._snapshot_restore_metadata},
            )

    def process_restart_policy(
        self,
        now: float | None = None,
    ) -> dict[str, list[str]]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return {"restarted": [], "quarantined": []}
        self.mark_worker_timeouts(now=now)
        self.poll_process_messages(timeout=0.0)
        result = self.supervisor.process_restart_policy(now=now)
        self._sync_policy_status()
        return result

    def get_policy_snapshot(self) -> dict[str, dict[str, object]]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return {}
        return self.supervisor.get_policy_snapshot()

    def clear_worker_quarantine(self, serial: str) -> bool:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return False
        cleared = self.supervisor.clear_quarantine(serial)
        self._sync_policy_status()
        return cleared

    def export_resilience_snapshot(self) -> dict[str, object]:
        if self.config.process_mode != "process_mock":
            return {
                "resilience_snapshot_version": 1,
                "policy": {},
            }
        return {
            "resilience_snapshot_version": 1,
            "exported_monotonic_time": time.monotonic(),
            "exported_wall_time": time.time(),
            "snapshot_time_migrated": False,
            "snapshot_time_trusted": True,
            "snapshot_restore_reason": "exported",
            "policy": self.get_policy_snapshot(),
        }

    def restore_resilience_snapshot(
        self,
        snapshot: Mapping[str, object],
        now_monotonic: float | None = None,
        now_wall_time: float | None = None,
    ) -> bool:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return False
        policy = snapshot.get("policy", {})
        if not isinstance(policy, Mapping):
            raise ValueError("resilience snapshot policy must be a mapping")
        current_monotonic = (
            time.monotonic() if now_monotonic is None else float(now_monotonic)
        )
        current_wall_time = (
            time.time() if now_wall_time is None else float(now_wall_time)
        )
        old_monotonic = snapshot.get("exported_monotonic_time")
        old_wall_time = snapshot.get("exported_wall_time")
        trusted = True
        reason = "relative_time_migrated"
        if not self.config.snapshot_restore_allow_time_migration:
            trusted = False
            reason = "time_migration_disabled"
        elif not isinstance(old_monotonic, (int, float)):
            trusted = False
            reason = "missing_exported_monotonic_time"
        elif not isinstance(old_wall_time, (int, float)):
            trusted = False
            reason = "missing_exported_wall_time"
        else:
            wall_age = current_wall_time - float(old_wall_time)
            if wall_age < 0.0:
                trusted = False
                reason = "snapshot_wall_time_in_future"
            elif wall_age > max(0.0, float(self.config.snapshot_restore_max_age_sec)):
                trusted = False
                reason = "snapshot_wall_age_exceeded"

        restored_policy = {
            str(serial): dict(payload)
            for serial, payload in policy.items()
            if isinstance(payload, Mapping)
        }
        migrated = False
        if trusted:
            old_base = float(old_monotonic)
            same_clock_domain = (
                now_monotonic is None
                and now_wall_time is None
                and current_monotonic >= old_base
                and abs(
                    (current_monotonic - old_base)
                    - (current_wall_time - float(old_wall_time))
                )
                < 2.0
            )
            if same_clock_domain:
                reason = "same_monotonic_clock_domain"
            else:
                for payload in restored_policy.values():
                    for field_name in ("next_restart_monotonic", "quarantine_until"):
                        old_deadline = payload.get(field_name)
                        if isinstance(old_deadline, (int, float)):
                            remaining = float(old_deadline) - old_base
                            payload[field_name] = (
                                None
                                if (
                                    remaining <= 0.0
                                    and self.config.snapshot_restore_clear_expired_deadlines
                                )
                                else current_monotonic + max(0.0, remaining)
                            )
                    old_event = payload.get("last_failure_monotonic")
                    if isinstance(old_event, (int, float)):
                        payload["last_failure_monotonic"] = current_monotonic - max(
                            0.0,
                            old_base - float(old_event),
                        )
                migrated = True
        elif not trusted:
            for payload in restored_policy.values():
                payload["last_failure_monotonic"] = None
                payload["next_restart_monotonic"] = None
                payload["quarantine_until"] = None

        self._snapshot_restore_metadata = {
            "resilience_snapshot_version": int(
                snapshot.get("resilience_snapshot_version") or 1
            ),
            "snapshot_time_migrated": migrated,
            "snapshot_time_trusted": trusted,
            "snapshot_restore_reason": reason,
        }
        self.supervisor.restore_policy_snapshot(restored_policy)
        self._sync_policy_status()
        return True

    def schedule_worker_starts(self, serials: Sequence[str]) -> dict[str, object]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return self.get_start_schedule_snapshot()
        return self.supervisor.schedule_worker_starts(list(serials))

    def process_start_schedule(
        self,
        now: float | None = None,
        *,
        dry_run: bool = False,
    ) -> list[str]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return []
        return self.supervisor.process_start_schedule(now=now, dry_run=dry_run)

    def simulate_start_schedule(self, now: float | None = None) -> list[str]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return []
        return self.supervisor.simulate_start_schedule(now=now)

    def get_start_schedule_snapshot(self) -> dict[str, object]:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return {
                "pending_start_count": 0,
                "pending_serials": [],
                "running_worker_count": 0,
                "last_start_batch_monotonic": None,
            }
        return self.supervisor.get_start_schedule_snapshot()

    def clear_start_schedule(self) -> int:
        if self.config.process_mode != "process_mock" or self.supervisor is None:
            return 0
        return self.supervisor.clear_start_schedule()
