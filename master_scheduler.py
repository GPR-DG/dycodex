from __future__ import annotations

from copy import deepcopy
from datetime import datetime
import hashlib
import json
from itertools import count
from pathlib import Path
import sys
import threading
import time
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from adb_device import AdbDevice, CommandResult, list_devices, run_device_adb
from config import DEFAULT_CONFIG_PATH, load_config
from controller.adb_device_tracker import AdbDeviceTracker
from controller.adb_resource_manager import AdbPriority, AdbResourceManager, ResourceQueueFull
from controller.device_app_control import DeviceAppControl, DeviceTaskResult
from controller.master_controller import MasterController, MasterControllerConfig
from controller.status_store import StatusStore
from scroll_controller import AdbSwipeScrollController
from action_guard import ActionGuard
from recovery_controller import RecoveryController
from ui_config_schema import load_ui_config
from run_state_store import RunStateStore

EventSink = Callable[[dict[str, Any]], None]
ACTIVE_TASK_STATES = {"starting", "running", "paused", "waiting_manual", "failed_start", "failed_stop", "partial", "cancelled"}
_DIAGNOSTIC_FILE_LOCK = threading.Lock()


class MasterScheduler:
    """UI scheduler with one shared ADB quota and deterministic batch settlement."""

    def __init__(self, *, event_sink: EventSink | None = None, config_loader: Callable[[], Any] = load_config, raw_config_loader: Callable[[], dict[str, Any]] | None = None, task_config_loader: Callable[[], dict[str, Any]] = load_ui_config, device_lister: Callable[..., tuple[list[AdbDevice], CommandResult]] = list_devices, app_control_factory: Callable[..., DeviceAppControl] = DeviceAppControl, tracker_factory: Callable[..., AdbDeviceTracker] = AdbDeviceTracker, resource_manager: AdbResourceManager | None = None, worker_publish_interval_sec: float = 1.0, worker_config_overrides_factory: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None, observation_agent_target: Callable[[Any], None] | None = None) -> None:
        self._event_sink, self._config_loader = event_sink, config_loader
        self._raw_config_loader = raw_config_loader or self._load_raw_config
        self._task_config_loader = task_config_loader
        self._device_lister, self._app_control_factory, self._tracker_factory = device_lister, app_control_factory, tracker_factory
        self._lock = threading.RLock()
        self._state_condition = threading.Condition(self._lock)
        self._state = "idle"
        self._devices: dict[str, dict[str, Any]] = {}
        self._connection_generations: dict[str, int] = {}
        self._device_cancel: dict[str, threading.Event] = {}
        self._logs: list[str] = []
        self._snapshot_generation = 0
        self._next_operation_id, self._next_batch_id = count(1), count(1)
        self._batches: dict[str, dict[str, Any]] = {}
        self._batch_history: list[dict[str, Any]] = []
        self._closing = False
        self._worker_publish_interval_sec = max(0.1, float(worker_publish_interval_sec))
        self._last_worker_publish_monotonic = 0.0
        self._worker_status_signatures: dict[str, tuple[object, ...]] = {}
        self._comment_send_trace_keys: set[tuple[str, str, str, int | None]] = set()
        self._recovery_event_keys: set[tuple[str, str, int, int]] = set()
        self._tracker: AdbDeviceTracker | None = None
        self._discovery_started = False
        self._app_control: DeviceAppControl | None = None
        self._app_control_key: tuple[str, tuple[str, ...], str] | None = None
        initial_raw = self._raw_config_loader()
        initial_task = self._task_config_loader()
        self.resource_manager = resource_manager or AdbResourceManager(self._max_concurrent(initial_raw, initial_task))
        initial_start_limit = (initial_raw.get("watchdog_v1_1") or {}).get("app_start_max_concurrent")
        self.resource_manager.set_priority_limit(AdbPriority.START, int(initial_start_limit) if initial_start_limit else None)
        action_config = self._config_loader()
        self.scroll_controller = AdbSwipeScrollController(action_config)
        self.action_guard = ActionGuard(action_config)
        self.recovery_controller = RecoveryController(action_config)
        self.status_store = StatusStore()
        self.run_state_store = RunStateStore(self.status_store)
        def worker_overrides(serial: str, snapshot: dict[str, Any]) -> dict[str, Any]:
            overrides = dict(worker_config_overrides_factory(serial, snapshot) or {}) if worker_config_overrides_factory else {}
            overrides.setdefault("recovery_action_executor", self.recovery_controller)
            overrides.setdefault("app_recovery_executor", self)
            return overrides
        self.worker_controller = MasterController([], MasterControllerConfig(session_seed="ui-worker-base", process_mode="mock", heartbeat_interval_sec=1.0), status_store=self.status_store, on_worker_status_changed=self._on_worker_status_changed, worker_config_overrides_factory=worker_overrides, observation_agent_target=observation_agent_target, action_resource_manager=self.resource_manager, scroll_controller=self.scroll_controller, action_guard=self.action_guard)

    @staticmethod
    def _load_raw_config() -> dict[str, Any]:
        return json.loads(Path(DEFAULT_CONFIG_PATH).read_text(encoding="utf-8-sig"))

    @staticmethod
    def _now() -> str:
        return datetime.now().strftime("%H:%M:%S")

    @staticmethod
    def _dedupe(values: list[str] | None) -> list[str]:
        return list(dict.fromkeys(str(value) for value in (values or []) if str(value)))

    @staticmethod
    def _compact_business_summary(value: object) -> dict[str, Any]:
        source = value if isinstance(value, dict) else {}
        counts = {name: source.get(f"{name}_count_normalized") for name in ("like", "comment", "favorite", "share")}
        caption = source.get("caption_evidence") if isinstance(source.get("caption_evidence"), dict) else {}
        return {
            "author": str(source.get("author_display_name") or "")[:120],
            "caption": str(source.get("caption_normalized") or "")[:180],
            "captionTruncated": bool(source.get("caption_truncated")),
            "hashtags": [str(item)[:48] for item in (source.get("hashtag_list") or [])[:10]],
            "music": str(source.get("music_title") or "")[:120],
            "counts": counts,
            "identity": str(source.get("video_identity_signature") or "")[:24],
            "screen": [int(source.get("screen_width") or 0), int(source.get("screen_height") or 0)],
            "confidence": float(source.get("extraction_confidence") or 0),
            "missing": [str(item)[:80] for item in (source.get("missing_fields") or [])[:12]],
            "ambiguous": [str(item)[:80] for item in (source.get("ambiguous_fields") or [])[:12]],
            "outOfScreenBounds": int(source.get("out_of_screen_bounds_count") or 0),
            "fieldStates": {str(key)[:80]: str(item)[:40] for key, item in list((source.get("field_states") or {}).items())[:16]},
            "captionEvidence": {
                "state": str(caption.get("state") or "")[:40],
                "rawCandidateCount": int(caption.get("raw_candidate_count") or 0),
                "selectedAncestorDepth": int(caption.get("selected_ancestor_depth") or 0),
                "fallbackReason": str(caption.get("fallback_reason") or "")[:160],
                "bounds": list(caption.get("bounds") or [])[:4],
                "confidence": float(caption.get("confidence") or 0),
                "ambiguityReason": str(caption.get("ambiguity_reason") or "")[:160],
                "freshConfirmationCount": int(caption.get("fresh_confirmation_count") or 0),
            },
        }

    @staticmethod
    def _compact_safe_gesture(value: object, business: object) -> dict[str, Any]:
        source = value if isinstance(value, dict) else {}
        safety = (business or {}).get("gesture_safety") if isinstance(business, dict) else {}
        safety = safety if isinstance(safety, dict) else {}
        plan = source.get("last_plan") if isinstance(source.get("last_plan"), dict) else {}
        return {
            "evidenceSupported": bool(source.get("evidence_supported", safety.get("evidence_supported", safety.get("supported")))),
            "avoidanceBoundsSupported": bool(source.get("avoidance_bounds_supported", safety.get("avoidance_bounds_supported", safety.get("supported")))),
            "swipePlanAvailable": bool(source.get("swipe_plan_available", safety.get("swipe_plan_available", False))),
            "doubleTapRegionAvailable": bool(source.get("double_tap_region_available", safety.get("double_tap_region_available", False))),
            "interactionTargetReliable": bool(source.get("interaction_target_reliable", safety.get("interaction_target_reliable", False))),
            "safeAreaRatio": float(source.get("safe_area_ratio", safety.get("safe_area_ratio", 0)) or 0),
            "forbiddenZoneCount": int(source.get("merged_zone_count", safety.get("merged_zone_count", 0)) or 0),
            "style": str(plan.get("gesture_style") or "")[:24],
            "start": [plan.get("start_x"), plan.get("start_y")] if plan else [],
            "end": [plan.get("end_x"), plan.get("end_y")] if plan else [],
            "durationMs": int(plan.get("duration_ms") or 0) if plan else 0,
            "minimumForbiddenDistance": plan.get("minimum_forbidden_distance") if plan else None,
            "reason": str(source.get("plan_reason") or safety.get("plan_reason") or source.get("unsupported_reason") or safety.get("unsupported_reason") or "")[:200],
            "validationResult": bool(source.get("validation_result", safety.get("validation_result", False))),
            "currentPlanReusable": bool(source.get("current_plan_reusable", safety.get("current_plan_reusable", False))),
        }

    @staticmethod
    def _runtime_action_summaries(value: object) -> list[dict[str, Any]]:
        history = value if isinstance(value, list) else []
        summaries: list[dict[str, Any]] = []
        for item in history:
            if not isinstance(item, dict):
                continue
            runtime_summary = item.get("runtime_log_summary")
            if not isinstance(runtime_summary, dict) or not runtime_summary.get("operation_id"):
                continue
            if runtime_summary.get("event") == "COMMENT_SEND_DIAG":
                continue
            summary = dict(runtime_summary)
            for target, source in (
                ("raw_page_type", "raw_page_before"),
                ("page_type", "before_page"),
                ("started_at", "started_at"),
            ):
                value = item.get(source)
                if value not in (None, ""):
                    summary.setdefault(target, value)
            summaries.append(summary)
        return summaries[-50:]

    @staticmethod
    def _revision(value: object) -> str:
        return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def _display_status(item: dict[str, Any]) -> str:
        if item.get("waitingManual") or item.get("workerState") == "waiting_manual": return "等待人工"
        if item.get("connectionState") == "unauthorized": return "等待授权"
        if item.get("connectionState") in {"offline", "disconnected"}: return "离线"
        if item.get("taskState") == "starting" and item.get("desiredTaskState") == "paused": return "已暂停"
        return {"starting": "正在启动抖音", "running": "运行中", "paused": "已暂停", "stopping": "正在停止抖音", "stopped": "已停止", "partial": "部分停止", "failed_start": "启动失败", "failed_stop": "停止失败", "cancelled": "已取消"}.get(item.get("taskState"), "在线")

    def get_state(self) -> str:
        with self._lock: return self._state

    def _emit(self, kind: str, **payload: Any) -> None:
        if self._event_sink:
            self._event_sink({"type": kind, **payload})

    def _log(self, level: str, message: str) -> None:
        with self._lock:
            self._logs.append(f"[{level}] {message}")
            line = self._logs[-1]
        self._emit("log", line=line)

    def _emit_comment_send_trace(self, serial: str, rows: object) -> None:
        for row in (rows if isinstance(rows, list) else ()):
            if not isinstance(row, dict) or row.get("event") != "COMMENT_SEND_TRACE":
                continue
            stage = str(row.get("stage") or "")
            if stage != "terminal":
                continue
            key = (str(serial), str(row.get("comment_operation_id") or ""), stage, row.get("attempt"))
            with self._lock:
                if key in self._comment_send_trace_keys:
                    continue
                self._comment_send_trace_keys.add(key)
                if len(self._comment_send_trace_keys) > 2048:
                    self._comment_send_trace_keys.clear()
                    self._comment_send_trace_keys.add(key)
            content = str(row.get("content") or "").replace("\r", " ").replace("\n", " ")
            outcome = "发表评论成功 ✓" if row.get("result") == "success" else "发表评论失败 ✗"
            self._emit(
                "log",
                line=f"{self._now()} {str(serial)[:6]} · {outcome} · 内容：{content}",
            )

    def _emit_recovery_event(self, heartbeat: Any) -> bool:
        sequence = int(getattr(heartbeat, "recovery_event_sequence", 0) or 0)
        message = str(getattr(heartbeat, "recovery_event_message", "") or "")
        if sequence <= 0 or not message:
            return False
        key = (
            str(heartbeat.serial),
            str(heartbeat.worker_instance_id or ""),
            int(heartbeat.task_generation or 0),
            sequence,
        )
        with self._lock:
            row = self._devices.get(str(heartbeat.serial))
            if (
                not row
                or row.get("connectionState") != "device"
                or row.get("taskState") in {"stopping", "stopped", "cancelled"}
                or not self.status_store.is_current_instance(
                    heartbeat.serial, heartbeat.worker_instance_id
                )
            ):
                return False
            if key in self._recovery_event_keys:
                return False
            self._recovery_event_keys.add(key)
            if len(self._recovery_event_keys) > 2048:
                self._recovery_event_keys.clear()
                self._recovery_event_keys.add(key)
        self._log("INFO", f"{heartbeat.serial} · {message}")
        return True

    def _sync_state(self) -> None:
        with self._lock:
            rows = list(self._devices.values())
            state = "stopping" if any(row.get("taskState") == "stopping" for row in rows) else "starting" if any(row.get("taskState") == "starting" and row.get("desiredTaskState") == "running" for row in rows) else "paused" if any(row.get("taskState") == "paused" or (row.get("taskState") == "starting" and row.get("desiredTaskState") == "paused") for row in rows) else "running" if any(row.get("taskState") == "running" for row in rows) else "idle"
            changed, self._state = state != self._state, state
        if changed: self._emit("scheduler_state", state=state)

    def _snapshot(self) -> dict[str, Any]:
        with self._lock:
            devices, generation = [dict(row) for _, row in sorted(self._devices.items())], self._snapshot_generation
        worker_snapshot = self.run_state_store.get_snapshot()
        for row in devices:
            worker = worker_snapshot.get(row["serial"], {})
            row["commentTotalCount"] = worker.get("comment_total_count")
            if (
                row.get("taskState") == "stopped"
                and not row.get("workerInstanceId")
                and worker.get("lifecycle_state") == "stopped"
                and not worker.get("worker_instance_id")
            ):
                worker = {}
            row.update(workerState=worker.get("lifecycle_state", row.get("workerState", "not_created")), workerInstanceId=worker.get("worker_instance_id", row.get("workerInstanceId")), currentTask=worker.get("current_task", row.get("currentTask", "feed-only")), currentPage=worker.get("current_page", row.get("currentPage", "not_checked")), currentAction=worker.get("current_action", row.get("currentAction", "not_created")), workerUpdatedAt=worker.get("updated_at") or worker.get("timestamp") or row.get("workerUpdatedAt", ""), waitingManual=bool(worker.get("waiting_manual", False)), sampledParameterSummary=worker.get("sampled_parameter_summary") or row.get("sampledParameterSummary", {}), lastWorkerError=(worker.get("last_error") or "") if worker else row.get("lastWorkerError", ""), lastHistoricalWorkerError=worker.get("last_historical_worker_error") or row.get("lastHistoricalWorkerError", ""), rawPageType=worker.get("raw_page_type", row.get("rawPageType", "not_checked")), liveRoomSubtype=worker.get("live_room_subtype", row.get("liveRoomSubtype", "")), pageConfidence=float(worker.get("page_confidence", row.get("pageConfidence", 0.0)) or 0.0), classificationConfidence=worker.get("classification_confidence"), confidenceSource=worker.get("confidence_source", "none"), stableConfirmationCount=int(worker.get("stable_confirmation_count", 0) or 0), pageReady=bool(worker.get("page_ready", row.get("pageReady", False))), lastPolicyDecision=worker.get("last_policy_decision", row.get("lastPolicyDecision", "")), lastPolicyReason=worker.get("last_policy_reason", row.get("lastPolicyReason", "")), foregroundOk=bool(worker.get("foreground_ok", row.get("foregroundOk", False))), currentObservationMode=worker.get("current_observation_mode", row.get("currentObservationMode", "BOOTSTRAP")), lastObserveElapsedMs=int(worker.get("last_observe_elapsed_ms", row.get("lastObserveElapsedMs", 0)) or 0), observationDiagnostics=worker.get("observation_diagnostics") or row.get("observationDiagnostics", {}), lastConfirmedPage=worker.get("last_confirmed_page", row.get("lastConfirmedPage", "not_checked")), pageFresh=bool(worker.get("page_fresh", False)), pageChangeConfirmationPending=bool(worker.get("page_change_confirmation_pending", False)), pageChangeDetectedAt=worker.get("page_change_detected_at"), pageChangeConfirmationDeadlineAt=worker.get("page_change_confirmation_deadline_at"), pageChangeConfirmationLatencyMs=int(worker.get("page_change_confirmation_latency_ms", 0) or 0), pageChangeConfirmationCompletedAt=worker.get("page_change_confirmation_completed_at"), pageChangeConfirmationDeadlineMissed=bool(worker.get("page_change_confirmation_deadline_missed", False)), pageChangeCapacityInsufficient=bool(worker.get("page_change_capacity_insufficient", False)), lastFullTriggerReason=worker.get("last_full_trigger_reason", "bootstrap"))
            row.update(pageFamily=worker.get("page_family", row.get("pageFamily", "unknown_blocked")), verticalFeedContainerPresent=bool(worker.get("vertical_feed_container_present", False)), bottomFeedNavigationPresent=bool(worker.get("bottom_feed_navigation_present", False)), blockingOverlayPresent=bool(worker.get("blocking_overlay_present", False)), editableFieldPresent=bool(worker.get("editable_field_present", False)), riskControlPresent=bool(worker.get("risk_control_present", False)), safeSwipeSupported=bool(worker.get("safe_swipe_supported", False)), interactionScope=worker.get("interaction_scope", row.get("interactionScope", "none")), interactionBlockReason=worker.get("interaction_block_reason", row.get("interactionBlockReason", "interaction_scope_none")), safeBackSupported=bool(worker.get("safe_back_supported", False)), transitionIdentitySupported=bool(worker.get("transition_identity_supported", False)), transitionFingerprintSupported=bool(worker.get("transition_fingerprint_supported", False)), recoveryAction=worker.get("recovery_action", "wait_manual"), pageCapabilityReason=worker.get("page_capability_reason", ""), contentStructureFingerprint=worker.get("content_structure_fingerprint", ""), confirmationMethod=worker.get("confirmation_method", ""), recoveryAttemptCount=int(worker.get("recovery_attempt_count", 0) or 0), recoveryBudgetRemaining=int(worker.get("recovery_budget_remaining", 2) or 0), samePageStreak=int(worker.get("same_page_streak", 0) or 0), lastRecoverySignature=worker.get("last_recovery_signature", ""), recoveryStopReason=worker.get("recovery_stop_reason", ""), observationRequestId=worker.get("observation_request_id", ""), observationGeneration=int(worker.get("observation_generation", 0) or 0), actionBindingMethod=worker.get("action_binding_method", ""), diagnosticRawXml=worker.get("diagnostic_raw_xml", "") if row.get("waitingManual") else "", diagnosticRawXmlObservationRequestId=worker.get("diagnostic_raw_xml_observation_request_id", "") if row.get("waitingManual") else "", diagnosticRawXmlGeneration=int(worker.get("diagnostic_raw_xml_generation", 0) or 0) if row.get("waitingManual") else 0, diagnosticRawXmlObservedAt=worker.get("diagnostic_raw_xml_observed_at") if row.get("waitingManual") else None)
            row.update(actionEnabled=bool(worker.get("action_enabled", False)), actionPhase=worker.get("action_phase", row.get("actionPhase", "observation")), actionOperationId=worker.get("action_operation_id", ""), startupDelayPlannedSeconds=float(worker.get("startup_delay_planned_seconds", 0) or 0), startupDelayElapsedSeconds=float(worker.get("startup_delay_elapsed_seconds", 0) or 0), startupDelayRemainingSeconds=float(worker.get("startup_delay_remaining_seconds", 0) or 0), dwellPlannedSeconds=float(worker.get("dwell_planned_seconds", 0) or 0), dwellElapsedSeconds=float(worker.get("dwell_elapsed_seconds", 0) or 0), dwellRemainingSeconds=float(worker.get("dwell_remaining_seconds", 0) or 0), dwellPlannedMs=int(worker.get("dwell_planned_ms", 0) or 0), dwellElapsedMs=int(worker.get("dwell_elapsed_ms", 0) or 0), dwellRemainingMs=int(worker.get("dwell_remaining_ms", 0) or 0), dwellSource=str(worker.get("dwell_source", "") or ""), commentBrowseActive=bool(worker.get("comment_browse_active", False)), commentDwellPlannedSeconds=float(worker.get("comment_dwell_planned_seconds", 0) or 0), commentDwellElapsedSeconds=float(worker.get("comment_dwell_elapsed_seconds", 0) or 0), commentDwellRemainingSeconds=float(worker.get("comment_dwell_remaining_seconds", 0) or 0), commentScrollTarget=int(worker.get("comment_scroll_target", 0) or 0), commentScrollExecuted=int(worker.get("comment_scroll_executed", 0) or 0), commentNextScrollDueSeconds=worker.get("comment_next_scroll_due_seconds"), commentParentBindingMethod=str(worker.get("comment_parent_binding_method", "") or ""), commentParentBindingValue=str(worker.get("comment_parent_binding_value", "") or ""), currentVideoSignature=str(worker.get("current_video_signature", "") or "")[:24], currentVideoIdentitySignature=str(worker.get("current_video_identity_signature", "") or "")[:24], signatureBefore=str(worker.get("signature_before", "") or "")[:24], signatureAfter=str(worker.get("signature_after", "") or "")[:24], identityBefore=str(worker.get("identity_before", "") or "")[:24], identityAfter=str(worker.get("identity_after", "") or "")[:24], swipeAttemptCount=int(worker.get("swipe_attempt_count", 0) or 0), successfulSwipeCount=int(worker.get("successful_swipe_count", 0) or 0), commandSuccessCount=int(worker.get("command_success_count", 0) or 0), confirmationSuccessCount=int(worker.get("confirmation_success_count", 0) or 0), staleActionResultCount=int(worker.get("stale_action_result_count", 0) or 0), actionOnUnsafePageCount=int(worker.get("action_on_unsafe_page_count", 0) or 0), actionResourceDiagnostics=worker.get("action_resource_diagnostics") or {}, sessionRemainingSeconds=float(worker.get("session_remaining_seconds", 0) or 0), suspendedFutureSettleElapsedMs=int(worker.get("suspended_future_settle_elapsed_ms", 0) or 0), suspendedFutureSettleTimeout=bool(worker.get("suspended_future_settle_timeout", False)), suspendedFutureSettleTimeoutSeconds=float(worker.get("suspended_future_settle_timeout_seconds", 0) or 0), actionCompletedReason=worker.get("action_completed_reason", ""), lastActionResult=worker.get("last_action_result"), feedAnomalyIncident=deepcopy(worker.get("feed_anomaly_incident") or {}))
            row.update(currentVideoSignatureConfidence=float(worker.get("current_video_signature_confidence", 0) or 0), commandCompletionDispatchLatencyStats=worker.get("command_completion_dispatch_latency_stats") or {}, futureCallbackToWorkerApplyMs=int(worker.get("future_callback_to_worker_apply_ms", 0) or 0), workerApplyToPostSwipeSubmitMs=int(worker.get("worker_apply_to_post_swipe_submit_ms", 0) or 0), futureCallbackToPostSwipeSubmitMs=int(worker.get("future_callback_to_post_swipe_submit_ms", 0) or 0), pendingActionObservationSuppressedCount=int(worker.get("pending_action_observation_suppressed_count", 0) or 0), completionNoticeStaleCount=int(worker.get("completion_notice_stale_count", 0) or 0), completionNoticeDuplicateCount=int(worker.get("completion_notice_duplicate_count", 0) or 0), wakeupSequence=int(worker.get("wakeup_sequence", 0) or 0), wakeupLostCount=int(worker.get("wakeup_lost_count", 0) or 0), postSwipeConfirmationLatencyMs=int(worker.get("post_swipe_confirmation_latency_ms", 0) or 0), postSwipeConfirmationLatencyStats=worker.get("post_swipe_confirmation_latency_stats") or {}, postSwipeTerminalLatencyMs=int(worker.get("post_swipe_terminal_latency_ms", 0) or 0), postSwipeAllTerminalLatencyStats=worker.get("post_swipe_all_terminal_latency_stats") or {}, postSwipeSuccessLatencyStats=worker.get("post_swipe_success_latency_stats") or {}, postSwipeFailureLatencyStats=worker.get("post_swipe_failure_latency_stats") or {}, actionResultHistory=worker.get("action_result_history") or [])
            runtime_action_summaries = self._runtime_action_summaries(worker.get("action_result_history"))
            row.update(
                runtimeActionSummaries=runtime_action_summaries,
                runtimeLogRevision=self._revision(runtime_action_summaries),
            )
            business = self._compact_business_summary(worker.get("feed_business_summary"))
            safe = self._compact_safe_gesture(worker.get("safe_gesture_diagnostics"), worker.get("feed_business_summary"))
            action_summary = {key: row.get(key) for key in ("actionPhase", "dwellRemainingSeconds", "dwellRemainingMs", "dwellSource", "swipeAttemptCount", "confirmationSuccessCount", "postSwipeConfirmationLatencyMs", "postSwipeConfirmationLatencyStats", "postSwipeAllTerminalLatencyStats", "actionOnUnsafePageCount", "completionNoticeStaleCount", "completionNoticeDuplicateCount", "wakeupLostCount", "actionResourceDiagnostics")}
            observation_diagnostics = row.get("observationDiagnostics") if isinstance(row.get("observationDiagnostics"), dict) else {}
            action_summary.update(
                hierarchyRpcCount=int(observation_diagnostics.get("hierarchy_dump_count") or 0),
                hierarchyRpcMs=int(observation_diagnostics.get("hierarchy_rpc_ms") or 0),
                hierarchyRpcMaxMs=int(((observation_diagnostics.get("hierarchy_dump_execution_ms_stats") or {}).get("max")) or observation_diagnostics.get("hierarchy_rpc_ms") or 0),
                hierarchySource=str(observation_diagnostics.get("hierarchy_source") or ""),
                cacheAgeMs=int(observation_diagnostics.get("cache_age_ms") or 0),
                cacheHitCount=int(observation_diagnostics.get("cache_hit_count") or 0),
                cacheMissCount=int(observation_diagnostics.get("cache_miss_count") or 0),
                cacheInvalidationCount=int(observation_diagnostics.get("cache_invalidation_count") or 0),
                staleCacheRejectCount=int(observation_diagnostics.get("stale_cache_reject_count") or 0),
                singleflightJoinCount=int(observation_diagnostics.get("singleflight_join_count") or 0),
                lastCacheInvalidationReason=str(observation_diagnostics.get("last_invalidation_reason") or "")[:160],
            )
            row.update(compactFeedBusinessSummary=business, compactSafeGestureDiagnostics=safe, compactStage3PerformanceSummary=action_summary, businessRevision=self._revision(business), actionRevision=self._revision(action_summary))
            if row.get("actionEnabled"):
                if row.get("dwellSource") == "feed_interstitial_ms":
                    row["remain"] = f"{row['dwellRemainingMs']}ms" if row.get("actionPhase") in {"dwelling", "paused"} else "--"
                    row["duration"] = f"{row['dwellElapsedMs']}/{row['dwellPlannedMs']}ms" if row.get("dwellPlannedMs") else "--"
                else:
                    row["remain"] = f"{row['dwellRemainingSeconds']:.1f}s" if row.get("actionPhase") in {"dwelling", "paused"} else "--"
                    row["duration"] = f"{row['dwellElapsedSeconds']:.1f}/{row['dwellPlannedSeconds']:.1f}s" if row.get("dwellPlannedSeconds") else "--"
            if worker:
                row["task"] = "feed-only"
                action = row["currentAction"] or {"ready": "Worker 已就绪", "paused": "已暂停", "stopping": "正在停止", "stopped": "已停止", "failed": "Worker 错误"}.get(row["workerState"], "等待业务动作")
                row["action"] = f"{row['currentPage']} · {action}" if row.get("currentPage") not in {"", "not_checked"} else action
        waiting = {row["serial"] for row in devices if row.get("connectionState") == "unauthorized" or row.get("waitingManual") or row.get("workerState") == "waiting_manual"}
        return {"total": len(devices), "online": sum(row.get("connectionState") == "device" for row in devices), "running": sum(row.get("connectionState") == "device" and row.get("taskState") == "running" and not row.get("waitingManual") for row in devices), "abnormal": sum(row.get("taskState") in {"failed_start", "failed_stop"} or row.get("workerState") == "failed" for row in devices), "waitingManual": len(waiting), "offline": sum(row.get("connectionState") in {"offline", "disconnected"} for row in devices), "devices": devices, "generation": generation}

    def capture_waiting_manual_diagnostics(self, incident: dict[str, Any], directory: str) -> dict[str, Any]:
        snapshot = deepcopy(incident)
        serial = str(snapshot.get("serial") or "unknown")
        target_dir = Path(directory)
        result: dict[str, Any] = {"success": False, "serial": serial, "error_path": "", "controls_path": "", "screen_path": "", "error_write_error": "", "controls_error": "", "screen_error": ""}
        if not target_dir.is_dir():
            result["error_write_error"] = f"目录无效：{target_dir}"
            return result

        safe_serial = "".join(char if char.isalnum() or char in {"-", "_", "."} else "_" for char in serial) or "unknown"
        timestamp = str(snapshot.get("timestamp") or datetime.now().astimezone().isoformat(timespec="milliseconds"))
        safe_timestamp = "".join(char for char in timestamp if char.isdigit())[:17] or datetime.now().strftime("%Y%m%d%H%M%S%f")[:17]
        with _DIAGNOSTIC_FILE_LOCK:
            suffix = ""
            index = 0
            while True:
                base = f"{safe_serial}_{safe_timestamp}{suffix}"
                paths = {kind: target_dir / f"{base}_{kind}.{ext}" for kind, ext in (("controls", "txt"), ("screen", "png"), ("error", "txt"))}
                if any(path.exists() for path in paths.values()):
                    index += 1
                    suffix = f"_{index:02d}"
                    continue
                try:
                    paths["error"].touch(exist_ok=False)
                    break
                except FileExistsError:
                    index += 1
                    suffix = f"_{index:02d}"

        result.update(error_path=str(paths["error"]), controls_path=str(paths["controls"]), screen_path=str(paths["screen"]))
        remote_base = f"/sdcard/{base}"
        controls_tmp = paths["controls"].with_name(paths["controls"].name + ".tmp")
        screen_tmp = paths["screen"].with_name(paths["screen"].name + ".tmp")
        error_tmp = paths["error"].with_name(paths["error"].name + ".tmp")

        def command_error(command_result: CommandResult) -> str:
            return json.dumps({"message": command_result.message, "stdout": command_result.stdout, "stderr": command_result.stderr, "returncode": command_result.returncode, "timed_out": command_result.timed_out}, ensure_ascii=False)

        def write_text_atomic(path: Path, temp_path: Path, text: str) -> None:
            temp_path.write_text(text, encoding="utf-8")
            temp_path.replace(path)

        error_payload = dict(snapshot)
        error_payload.pop("diagnostic_raw_xml", None)
        error_payload = {key: "--" if value is None or value == "" else value for key, value in error_payload.items()}
        try:
            write_text_atomic(paths["error"], error_tmp, json.dumps(error_payload, ensure_ascii=False, indent=2, default=str))
        except Exception as exc:
            result["error_write_error"] = str(exc)

        try:
            config = self._config_loader()
            adb_path = config.adb_path
            timeout = config.default_timeout_seconds
        except Exception as exc:
            detail = f"配置读取失败：{exc}"
            result["controls_error"] = detail
            result["screen_error"] = detail
            return result

        def capture() -> dict[str, Any]:
            raw_xml = str(snapshot.get("diagnostic_raw_xml") or "")
            if raw_xml:
                try:
                    write_text_atomic(paths["controls"], controls_tmp, raw_xml)
                except Exception as exc:
                    result["controls_error"] = str(exc)
            else:
                remote_xml = f"{remote_base}_controls.xml"
                dump = run_device_adb(serial, ["shell", "uiautomator", "dump", remote_xml], timeout=timeout, adb_path=adb_path)
                if dump.ok:
                    pull = run_device_adb(serial, ["pull", remote_xml, str(controls_tmp)], timeout=timeout, adb_path=adb_path)
                    if pull.ok and controls_tmp.exists():
                        try:
                            controls_tmp.replace(paths["controls"])
                        except Exception as exc:
                            result["controls_error"] = str(exc)
                    else:
                        result["controls_error"] = command_error(pull) if not pull.ok else "控件树临时文件不存在"
                else:
                    result["controls_error"] = command_error(dump)
                run_device_adb(serial, ["shell", "rm", "-f", remote_xml], timeout=timeout, adb_path=adb_path)

            remote_png = f"{remote_base}_screen.png"
            screenshot = run_device_adb(serial, ["shell", "screencap", "-p", remote_png], timeout=timeout, adb_path=adb_path)
            if screenshot.ok:
                pull = run_device_adb(serial, ["pull", remote_png, str(screen_tmp)], timeout=timeout, adb_path=adb_path)
                if pull.ok and screen_tmp.exists():
                    try:
                        screen_tmp.replace(paths["screen"])
                    except Exception as exc:
                        result["screen_error"] = str(exc)
                else:
                    result["screen_error"] = command_error(pull) if not pull.ok else "截图临时文件不存在"
            else:
                result["screen_error"] = command_error(screenshot)
            run_device_adb(serial, ["shell", "rm", "-f", remote_png], timeout=timeout, adb_path=adb_path)
            for temp_path in (controls_tmp, screen_tmp, error_tmp):
                try:
                    if temp_path.exists():
                        temp_path.unlink()
                except OSError:
                    pass
            result["success"] = not any(result[key] for key in ("error_write_error", "controls_error", "screen_error")) and all(paths[key].exists() for key in ("error", "controls", "screen"))
            return result

        try:
            return self.resource_manager.submit(serial, AdbPriority.WORKER, capture).result()
        except Exception as exc:
            result["screen_error"] = str(exc)
            return result

    def feed_anomaly_diagnostic_snapshot(
        self,
        incident: dict[str, Any],
    ) -> dict[str, Any]:
        """Hydrate one UI-safe incident from the owning Worker's memory."""
        snapshot = deepcopy(incident)
        if snapshot.get("raw_xml"):
            return snapshot
        serial = str(snapshot.get("serial") or "unknown")
        episode_id = str(snapshot.get("episode_id") or "")
        controller = getattr(self, "worker_controller", None)
        workers = getattr(controller, "workers", {})
        worker = workers.get(serial) if isinstance(workers, dict) else None
        worker_snapshot = worker.snapshot() if worker is not None else {}
        source_incident = (
            worker_snapshot.get("feed_anomaly_incident")
            if isinstance(worker_snapshot, dict)
            else None
        )
        if (
            isinstance(source_incident, dict)
            and str(source_incident.get("episode_id") or "") == episode_id
        ):
            return deepcopy(source_incident)
        return snapshot

    def capture_feed_anomaly_diagnostics(
        self,
        incident: dict[str, Any],
        directory: str,
    ) -> dict[str, Any]:
        """Persist an existing in-memory anomaly snapshot without device I/O."""
        snapshot = self.feed_anomaly_diagnostic_snapshot(incident)
        serial = str(snapshot.get("serial") or "unknown")
        episode_id = str(snapshot.get("episode_id") or "")
        target_root = Path(directory)
        result: dict[str, Any] = {
            "success": False,
            "serial": serial,
            "episode_id": episode_id,
            "package_path": "",
            "summary_path": "",
            "controls_path": "",
            "existing": False,
            "device_io_count": 0,
            "error": "",
        }
        if not episode_id:
            result["error"] = "episode_id missing"
            return result
        if not target_root.is_dir():
            result["error"] = f"目录无效：{target_root}"
            return result
        raw_xml = str(snapshot.get("raw_xml", "") or "")
        raw_xml_expected = (
            bool(snapshot.get("raw_xml_available"))
            or int(snapshot.get("raw_xml_character_count") or 0) > 0
        )
        safe_serial = "".join(
            char if char.isalnum() or char in {"-", "_", "."} else "_"
            for char in serial
        ) or "unknown"
        episode_hash = hashlib.sha256(episode_id.encode("utf-8")).hexdigest()[:12]
        package = target_root / f"dycodex_feed_anomaly_{safe_serial}_{episode_hash}"
        summary_path = package / "summary.json"
        controls_path = package / "controls.xml"
        result.update(
            package_path=str(package),
            summary_path=str(summary_path),
            controls_path=str(controls_path),
        )
        snapshot.pop("raw_xml", None)
        snapshot["device_io_count"] = 0
        try:
            with _DIAGNOSTIC_FILE_LOCK:
                if summary_path.is_file() and (
                    not raw_xml_expected or controls_path.is_file()
                ):
                    result.update(success=True, existing=True)
                elif raw_xml_expected and not raw_xml:
                    result["error"] = "incident raw XML unavailable"
                else:
                    package.mkdir(exist_ok=True)
                    summary_tmp = package / "summary.json.tmp"
                    summary_tmp.write_text(
                        json.dumps(snapshot, ensure_ascii=False, indent=2, default=str),
                        encoding="utf-8",
                    )
                    summary_tmp.replace(summary_path)
                    if raw_xml:
                        controls_tmp = package / "controls.xml.tmp"
                        controls_tmp.write_text(raw_xml, encoding="utf-8")
                        controls_tmp.replace(controls_path)
                    result["success"] = summary_path.is_file() and (
                        not raw_xml_expected or controls_path.is_file()
                    )
        except Exception as exc:
            result["error"] = f"{type(exc).__name__}: {exc}"
        if result["success"]:
            controller = getattr(self, "worker_controller", None)
            workers = getattr(controller, "workers", {})
            worker = workers.get(serial) if isinstance(workers, dict) else None
            release = getattr(worker, "release_feed_anomaly_diagnostic_payload", None)
            if callable(release):
                release(episode_id)
        return result

    def get_snapshot(self) -> dict[str, Any]:
        """Return the stable read-only scheduler/UI snapshot contract."""
        return self._snapshot()

    def _publish(self) -> None:
        self._emit("snapshot", summary=self.get_snapshot(), operation=self.get_state())

    def _on_worker_status_changed(self, heartbeat: Any) -> None:
        if self._closing:
            return
        summary = heartbeat.feed_business_summary if isinstance(heartbeat.feed_business_summary, dict) else {}
        self._emit_comment_send_trace(heartbeat.serial, summary.get("comment_send_trace"))
        recovery_event_changed = self._emit_recovery_event(heartbeat)
        signature = (
            heartbeat.lifecycle_state,
            heartbeat.desired_state,
            heartbeat.current_page,
            heartbeat.raw_page_type,
            heartbeat.live_room_subtype,
            heartbeat.page_family,
            heartbeat.safe_swipe_supported,
            heartbeat.interaction_scope,
            heartbeat.interaction_block_reason,
            heartbeat.safe_back_supported,
            heartbeat.recovery_action,
            heartbeat.confirmation_method,
            heartbeat.recovery_attempt_count,
            heartbeat.recovery_budget_remaining,
            heartbeat.same_page_streak,
            heartbeat.recovery_stop_reason,
            heartbeat.last_confirmed_page,
            heartbeat.page_fresh,
            heartbeat.page_change_confirmation_pending,
            heartbeat.page_change_detected_at,
            heartbeat.page_change_confirmation_latency_ms,
            heartbeat.page_change_confirmation_completed_at,
            heartbeat.page_change_confirmation_deadline_missed,
            heartbeat.page_change_capacity_insufficient,
            heartbeat.current_action,
            heartbeat.waiting_manual,
            heartbeat.last_error,
            heartbeat.last_historical_error,
            heartbeat.last_policy_decision,
            heartbeat.last_policy_reason,
            heartbeat.current_observation_mode,
            heartbeat.page_confidence,
            heartbeat.classification_confidence,
            heartbeat.confidence_source,
            heartbeat.stable_confirmation_count,
            heartbeat.page_ready,
            heartbeat.foreground_ok,
            heartbeat.last_full_trigger_reason,
            heartbeat.action_phase,
            heartbeat.comment_browse_active,
            heartbeat.comment_total_count,
            heartbeat.comment_scroll_executed,
            round(heartbeat.dwell_remaining_seconds, 1),
            heartbeat.dwell_remaining_ms,
            heartbeat.dwell_source,
            heartbeat.suspended_future_settle_elapsed_ms,
            heartbeat.suspended_future_settle_timeout,
            heartbeat.suspended_future_settle_timeout_seconds,
            heartbeat.swipe_attempt_count,
            heartbeat.successful_swipe_count,
            heartbeat.action_completed_reason,
            self._revision(self._runtime_action_summaries(heartbeat.action_result_history)),
            self._revision(self._compact_business_summary(heartbeat.feed_business_summary)),
            self._revision(self._compact_safe_gesture(heartbeat.safe_gesture_diagnostics, heartbeat.feed_business_summary)),
            heartbeat.post_swipe_confirmation_latency_ms,
            heartbeat.action_on_unsafe_page_count,
            heartbeat.completion_notice_stale_count,
            heartbeat.completion_notice_duplicate_count,
            heartbeat.wakeup_lost_count,
            round(heartbeat.startup_delay_remaining_seconds, 1),
            self._revision(heartbeat.feed_anomaly_incident),
            heartbeat.recovery_event_sequence,
            heartbeat.app_recovery_attempt_count,
            heartbeat.app_recovery_budget_remaining,
            heartbeat.app_recovery_isolated,
        )
        now = time.monotonic()
        with self._lock:
            if self._closing:
                return
            row = self._devices.get(heartbeat.serial)
            if row and row.get("connectionState") == "device" and self.status_store.is_current_instance(heartbeat.serial, heartbeat.worker_instance_id) and row.get("taskState") not in {"stopping", "stopped", "cancelled"}:
                row["commentTotalCount"] = heartbeat.comment_total_count
                row.update(workerInstanceId=heartbeat.worker_instance_id, workerState=heartbeat.lifecycle_state or row.get("workerState"), workerUpdatedAt=heartbeat.updated_at or heartbeat.timestamp, currentObservationMode=heartbeat.current_observation_mode, lastObserveElapsedMs=heartbeat.last_observe_elapsed_ms, classificationConfidence=heartbeat.classification_confidence, confidenceSource=heartbeat.confidence_source, stableConfirmationCount=heartbeat.stable_confirmation_count, observationDiagnostics=heartbeat.observation_diagnostics or {}, currentPage=heartbeat.current_page, rawPageType=heartbeat.raw_page_type, liveRoomSubtype=heartbeat.live_room_subtype, pageConfidence=heartbeat.page_confidence, pageReady=heartbeat.page_ready, foregroundOk=heartbeat.foreground_ok, currentAction=heartbeat.current_action, lastWorkerError=heartbeat.last_error or "", lastHistoricalWorkerError=heartbeat.last_historical_error or row.get("lastHistoricalWorkerError", ""), lastPolicyDecision=heartbeat.last_policy_decision, lastPolicyReason=heartbeat.last_policy_reason, lastConfirmedPage=heartbeat.last_confirmed_page, pageFresh=heartbeat.page_fresh, pageChangeConfirmationPending=heartbeat.page_change_confirmation_pending, pageChangeDetectedAt=heartbeat.page_change_detected_at, pageChangeConfirmationDeadlineAt=heartbeat.page_change_confirmation_deadline_at, pageChangeConfirmationLatencyMs=heartbeat.page_change_confirmation_latency_ms, pageChangeConfirmationCompletedAt=heartbeat.page_change_confirmation_completed_at, pageChangeConfirmationDeadlineMissed=heartbeat.page_change_confirmation_deadline_missed, pageChangeCapacityInsufficient=heartbeat.page_change_capacity_insufficient, lastFullTriggerReason=heartbeat.last_full_trigger_reason)
                row.update(pageFamily=heartbeat.page_family, verticalFeedContainerPresent=heartbeat.vertical_feed_container_present, bottomFeedNavigationPresent=heartbeat.bottom_feed_navigation_present, blockingOverlayPresent=heartbeat.blocking_overlay_present, editableFieldPresent=heartbeat.editable_field_present, riskControlPresent=heartbeat.risk_control_present, safeSwipeSupported=heartbeat.safe_swipe_supported, interactionScope=heartbeat.interaction_scope, interactionBlockReason=heartbeat.interaction_block_reason, safeBackSupported=heartbeat.safe_back_supported, transitionIdentitySupported=heartbeat.transition_identity_supported, transitionFingerprintSupported=heartbeat.transition_fingerprint_supported, recoveryAction=heartbeat.recovery_action, pageCapabilityReason=heartbeat.page_capability_reason, contentStructureFingerprint=heartbeat.content_structure_fingerprint, confirmationMethod=heartbeat.confirmation_method, recoveryAttemptCount=heartbeat.recovery_attempt_count, recoveryBudgetRemaining=heartbeat.recovery_budget_remaining, samePageStreak=heartbeat.same_page_streak, lastRecoverySignature=heartbeat.last_recovery_signature, recoveryStopReason=heartbeat.recovery_stop_reason, observationRequestId=heartbeat.observation_request_id, observationGeneration=heartbeat.observation_generation, actionBindingMethod=heartbeat.action_binding_method, diagnosticRawXml=heartbeat.diagnostic_raw_xml if heartbeat.waiting_manual else "", diagnosticRawXmlObservationRequestId=heartbeat.diagnostic_raw_xml_observation_request_id if heartbeat.waiting_manual else "", diagnosticRawXmlGeneration=heartbeat.diagnostic_raw_xml_generation if heartbeat.waiting_manual else 0, diagnosticRawXmlObservedAt=heartbeat.diagnostic_raw_xml_observed_at if heartbeat.waiting_manual else None)
                row.update(actionEnabled=heartbeat.action_enabled, actionPhase=heartbeat.action_phase, actionOperationId=heartbeat.action_operation_id, startupDelayPlannedSeconds=heartbeat.startup_delay_planned_seconds, startupDelayElapsedSeconds=heartbeat.startup_delay_elapsed_seconds, startupDelayRemainingSeconds=heartbeat.startup_delay_remaining_seconds, dwellPlannedSeconds=heartbeat.dwell_planned_seconds, dwellElapsedSeconds=heartbeat.dwell_elapsed_seconds, dwellRemainingSeconds=heartbeat.dwell_remaining_seconds, dwellPlannedMs=heartbeat.dwell_planned_ms, dwellElapsedMs=heartbeat.dwell_elapsed_ms, dwellRemainingMs=heartbeat.dwell_remaining_ms, dwellSource=heartbeat.dwell_source, commentBrowseActive=heartbeat.comment_browse_active, commentDwellPlannedSeconds=heartbeat.comment_dwell_planned_seconds, commentDwellElapsedSeconds=heartbeat.comment_dwell_elapsed_seconds, commentDwellRemainingSeconds=heartbeat.comment_dwell_remaining_seconds, commentScrollTarget=heartbeat.comment_scroll_target, commentScrollExecuted=heartbeat.comment_scroll_executed, commentNextScrollDueSeconds=heartbeat.comment_next_scroll_due_seconds, commentParentBindingMethod=heartbeat.comment_parent_binding_method, commentParentBindingValue=heartbeat.comment_parent_binding_value, currentVideoSignature=heartbeat.current_video_signature, signatureBefore=heartbeat.signature_before, signatureAfter=heartbeat.signature_after, swipeAttemptCount=heartbeat.swipe_attempt_count, successfulSwipeCount=heartbeat.successful_swipe_count, commandSuccessCount=heartbeat.command_success_count, commandCompletionDispatchLatencyStats=heartbeat.command_completion_dispatch_latency_stats or {}, futureCallbackToWorkerApplyMs=heartbeat.future_callback_to_worker_apply_ms, workerApplyToPostSwipeSubmitMs=heartbeat.worker_apply_to_post_swipe_submit_ms, futureCallbackToPostSwipeSubmitMs=heartbeat.future_callback_to_post_swipe_submit_ms, pendingActionObservationSuppressedCount=heartbeat.pending_action_observation_suppressed_count, completionNoticeStaleCount=heartbeat.completion_notice_stale_count, completionNoticeDuplicateCount=heartbeat.completion_notice_duplicate_count, wakeupSequence=heartbeat.wakeup_sequence, wakeupLostCount=heartbeat.wakeup_lost_count, confirmationSuccessCount=heartbeat.confirmation_success_count, staleActionResultCount=heartbeat.stale_action_result_count, actionOnUnsafePageCount=heartbeat.action_on_unsafe_page_count, actionResourceDiagnostics=heartbeat.action_resource_diagnostics or {}, sessionRemainingSeconds=heartbeat.session_remaining_seconds, suspendedFutureSettleElapsedMs=heartbeat.suspended_future_settle_elapsed_ms, suspendedFutureSettleTimeout=heartbeat.suspended_future_settle_timeout, suspendedFutureSettleTimeoutSeconds=heartbeat.suspended_future_settle_timeout_seconds, actionCompletedReason=heartbeat.action_completed_reason, feedAnomalyIncident=deepcopy(heartbeat.feed_anomaly_incident or {}))
                row.update(
                    recoverableTaskContext=deepcopy(heartbeat.recoverable_task_context or {}),
                    recoveryEventSequence=heartbeat.recovery_event_sequence,
                    recoveryEventStage=heartbeat.recovery_event_stage,
                    recoveryEventMessage=heartbeat.recovery_event_message,
                    appRecoveryAttemptCount=heartbeat.app_recovery_attempt_count,
                    appRecoveryBudgetRemaining=heartbeat.app_recovery_budget_remaining,
                    appRecoveryCooldownUntil=heartbeat.app_recovery_cooldown_until,
                    appRecoveryIsolated=heartbeat.app_recovery_isolated,
                )
                if heartbeat.lifecycle_state == "waiting_manual":
                    current_action = (
                        heartbeat.current_action
                        if heartbeat.current_action == "resume_pending_action_timeout"
                        else "waiting_manual"
                    )
                    row.update(workerState="waiting_manual", waitingManual=True, taskState="waiting_manual", desiredTaskState="waiting_manual", currentAction=current_action, action="等待人工", updatedAt=self._now())
                elif heartbeat.lifecycle_state in {"ready", "running"} and not heartbeat.waiting_manual and row.get("desiredTaskState") != "paused":
                    row.update(workerState="ready", waitingManual=False, taskState="running", desiredTaskState="running", currentAction=heartbeat.current_action, updatedAt=self._now())
                elif heartbeat.lifecycle_state == "completed":
                    row.update(workerState="completed", waitingManual=False, taskState="stopped", desiredTaskState="stopped", currentAction="completed", action="completed", updatedAt=self._now())
                row["status"] = self._display_status(row)
            changed = self._worker_status_signatures.get(heartbeat.serial) != signature
            urgent = recovery_event_changed or heartbeat.lifecycle_state in {"paused", "waiting_manual", "stopped", "failed", "completed"} or bool(heartbeat.last_error) or heartbeat.page_change_confirmation_pending
            if not changed:
                return
            self._worker_status_signatures[heartbeat.serial] = signature
            if not urgent and now - self._last_worker_publish_monotonic < self._worker_publish_interval_sec:
                return
            self._last_worker_publish_monotonic = now
        self._publish()

    def _new_device(self, device: AdbDevice) -> dict[str, Any]:
        generation = self._connection_generations.get(device.serial, 0) or 1
        self._connection_generations[device.serial] = generation
        row = {"id": device.serial, "serial": device.serial, "resolution": "--", "connectionState": device.state, "taskState": "idle", "desiredTaskState": "idle", "launchVerified": False, "taskGeneration": 0, "connectionGeneration": generation, "operationId": next(self._next_operation_id), "activeBatchId": None, "workerState": "not_created", "workerInstanceId": None, "currentTask": "feed-only", "currentPage": "not_checked", "lastConfirmedPage": "not_checked", "pageFresh": False, "pageChangeConfirmationPending": False, "currentAction": "not_created", "rawPageType": "not_checked", "liveRoomSubtype": "", "pageConfidence": 0.0, "pageReady": False, "lastPolicyDecision": "", "lastPolicyReason": "", "foregroundOk": False, "workerUpdatedAt": "", "waitingManual": False, "sampledParameterSummary": {}, "lastWorkerError": "", "lastHistoricalWorkerError": "", "task": "--", "action": "等待任务", "remain": "--", "duration": "--", "errors": 0, "updatedAt": self._now()}
        row.update(pageFamily="unknown_blocked", safeSwipeSupported=False, safeBackSupported=False, recoveryAction="wait_manual", confirmationMethod="", recoveryAttemptCount=0, recoveryBudgetRemaining=2, samePageStreak=0, recoveryStopReason="")
        row["status"] = self._display_status(row)
        return row

    def _create_batch_locked(self, action: str, requested: list[str], accepted: list[str], skipped: list[dict[str, Any]], task_config: dict[str, Any]) -> str:
        snapshot = deepcopy(task_config)
        batch_id = f"{action}-{next(self._next_batch_id)}"
        result_order = requested or [
            *accepted,
            *(str(item.get("serial") or "") for item in skipped),
        ]
        skipped_by_serial = {
            str(item.get("serial") or ""): (
                deepcopy(item)
                if "skipped_reason" in item
                else self._skipped_target(
                    str(item.get("serial") or ""),
                    self._devices.get(str(item.get("serial") or "")),
                    action,
                )
            )
            for item in skipped
        }
        device_results = {
            serial: (
                {
                    "serial": serial,
                    "accepted": True,
                    "skipped": False,
                    "skipped_reason": "",
                    "current_state": self._current_device_state(self._devices.get(serial)),
                    "recommended_action": "none",
                    "reason": "",
                    "terminal_status": "pending",
                }
                if serial in accepted
                else skipped_by_serial[serial]
            )
            for serial in result_order
            if serial in accepted or serial in skipped_by_serial
        }
        self._batches[batch_id] = {
            "batchId": batch_id, "action": action, "requested": len(requested), "accepted": len(accepted), "queued": len(accepted),
            "pending": set(accepted), "settledSerials": set(), "success": 0, "partial": 0, "failed": 0, "cancelled": 0, "skipped": len(skipped),
            "acceptedEmitted": False, "completed": False, "resultStatus": "", "startedAt": self._now(), "completedAt": "",
            "configVersion": snapshot.get("updated_at", ""), "configFingerprint": hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest(), "configSnapshot": snapshot,
            "deviceResultOrder": list(result_order),
            "deviceResults": device_results,
        }
        return batch_id

    def _build_batch_result_locked(self, batch: dict[str, Any]) -> dict[str, Any]:
        pending = len(batch["pending"])
        success, partial, failed, cancelled, skipped = (batch[key] for key in ("success", "partial", "failed", "cancelled", "skipped"))
        if success > 0 and failed == partial == cancelled == pending == skipped == 0:
            status = "all_success"
        elif (success > 0 and (failed or partial or cancelled or skipped)) or (partial > 0 and failed == cancelled == 0):
            status = "partial_success"
        elif batch["accepted"] == 0 and success == failed == partial == cancelled == 0 and skipped > 0:
            status = "all_skipped"
        elif success == failed == partial == 0 and cancelled > 0:
            status = "cancelled"
        else:
            status = "failed"
        return {
            "success": status == "all_success",
            "resultStatus": status,
            "requestedCount": batch["requested"],
            "acceptedCount": batch["accepted"],
            "queuedCount": batch["queued"],
            "successCount": success,
            "partialCount": partial,
            "failedCount": failed,
            "cancelledCount": cancelled,
            "skippedCount": skipped,
            "pendingCount": pending,
            "reasons": deepcopy(batch.get("settlementReasons", {})),
            "deviceResults": [
                deepcopy(batch["deviceResults"][serial])
                for serial in batch.get("deviceResultOrder", [])
                if serial in batch.get("deviceResults", {})
            ],
        }

    def _try_finalize_batch_locked(self, batch_id: str) -> dict[str, Any] | None:
        batch = self._batches.get(batch_id)
        if not batch or batch["completed"] or not batch["acceptedEmitted"] or batch["pending"]:
            return None
        batch["completed"] = True
        batch["completedAt"] = self._now()
        result = self._build_batch_result_locked(batch)
        batch["resultStatus"] = result["resultStatus"]
        self._batch_history.append(deepcopy(batch))
        self._batch_history = self._batch_history[-100:]
        self._batches.pop(batch_id, None)
        return {"batchId": batch_id, "action": batch["action"], **result}

    def _settle_serial_locked(self, batch_id: str, serial: str, outcome: str, reason: str = "") -> dict[str, Any] | None:
        batch = self._batches.get(batch_id)
        if not batch:
            return None
        if serial not in batch["pending"]:
            return None
        if serial in batch["settledSerials"]:
            return None
        batch["settledSerials"].add(serial)
        batch["pending"].remove(serial)
        batch[outcome] += 1
        if reason:
            batch.setdefault("settlementReasons", {})[serial] = reason
        device_result = batch.get("deviceResults", {}).get(serial)
        if device_result is not None:
            row = self._devices.get(serial) or {}
            device_result.update(
                accepted=outcome != "skipped",
                skipped=outcome == "skipped",
                terminal_status=outcome,
                current_state=self._current_device_state(row),
            )
            if reason:
                device_result["reason"] = reason
        return self._try_finalize_batch_locked(batch_id)

    def _skip_serial_locked(self, batch_id: str, serial: str) -> dict[str, Any] | None:
        batch = self._batches.get(batch_id)
        if not batch or serial not in batch["pending"] or serial in batch["settledSerials"]:
            return None
        batch["accepted"] = max(0, batch["accepted"] - 1)
        batch["queued"] = max(0, batch["queued"] - 1)
        return self._settle_serial_locked(batch_id, serial, "skipped")

    def _emit_finalized_batch(self, final: dict[str, Any] | None) -> None:
        if final:
            self._emit("operation_complete", operation=final["action"], **final)

    def _invalidate_device_locked(self, serial: str) -> list[dict[str, Any]]:
        if cancel := self._device_cancel.pop(serial, None):
            cancel.set()
        row = self._devices.get(serial)
        if row:
            row["taskGeneration"] += 1
            row["connectionGeneration"] = row.get("connectionGeneration", 0) + 1
            row["operationId"] = next(self._next_operation_id)
            row["activeBatchId"] = None
            self._connection_generations[serial] = row["connectionGeneration"]
            self._state_condition.notify_all()
        finals = []
        for batch_id, batch in list(self._batches.items()):
            if serial in batch["pending"] and (final := self._settle_serial_locked(batch_id, serial, "cancelled")):
                finals.append(final)
        return finals

    def _apply_discovery(self, devices: list[AdbDevice], result: CommandResult, generation: int | None = None) -> list[AdbDevice]:
        if not result.ok:
            self._log("ERROR", result.stderr or result.message)
            return []
        ordered = sorted({device.serial: device for device in devices}.values(), key=lambda device: device.serial)
        finals: list[dict[str, Any]] = []
        workers_to_forget: list[str] = []
        app_states_to_reset: list[str] = []
        with self._lock:
            if generation is not None and generation < self._snapshot_generation:
                return [device for device in ordered if device.state == "device"]
            self._snapshot_generation = max(self._snapshot_generation + (generation is None), generation or 0)
            seen = {device.serial for device in ordered}
            for serial in set(self._devices) - seen:
                finals.extend(self._invalidate_device_locked(serial))
                workers_to_forget.append(serial)
                app_states_to_reset.append(serial)
                self._devices.pop(serial, None)
            for device in ordered:
                row = self._devices.get(device.serial)
                if row is None:
                    self._devices[device.serial] = self._new_device(device)
                    continue
                previous = row.get("connectionState")
                if row.get("taskState") == "idle":
                    legacy = {"运行中": "running", "已暂停": "paused", "正在启动抖音": "starting", "正在停止抖音": "stopping"}.get(row.get("status"))
                    if legacy: row["taskState"] = legacy
                if previous == "device" and device.state != "device":
                    finals.extend(self._invalidate_device_locked(device.serial))
                    workers_to_forget.append(device.serial)
                    app_states_to_reset.append(device.serial)
                    row.update(taskState="idle", desiredTaskState="idle", launchVerified=False, package="", task="--", action="等待授权" if device.state == "unauthorized" else "离线", errors=0)
                elif previous != "device" and device.state == "device":
                    app_states_to_reset.append(device.serial)
                    row.update(taskState="idle", desiredTaskState="idle", launchVerified=False, package="", task="--", action="等待任务", errors=0, operationId=next(self._next_operation_id))
                row.update(connectionState=device.state, updatedAt=self._now())
                row["status"] = self._display_status(row)
        for serial in self._dedupe(workers_to_forget):
            self.worker_controller.forget_worker(serial)
        reset_serial_state = getattr(self._app_control, "reset_serial_state", None)
        if callable(reset_serial_state):
            for serial in self._dedupe(app_states_to_reset):
                reset_serial_state(serial)
        for final in finals:
            self._emit_finalized_batch(final)
        return [device for device in ordered if device.state == "device"]

    def _controlled_scan(self, *, priority: AdbPriority = AdbPriority.DISCOVERY, **kwargs: Any) -> tuple[list[AdbDevice], CommandResult]:
        if threading.current_thread().name.startswith("adb-resource"):
            raise RuntimeError("ADB scanner cannot synchronously recurse into the resource manager")
        try:
            future = self.resource_manager.submit("__ADB_DISCOVERY__", priority, lambda: self._device_lister(**kwargs))
            return future.result()
        except Exception as exc:
            return [], CommandResult(False, str(exc))

    def _online_devices(self, config: Any) -> list[AdbDevice]:
        devices, result = self._controlled_scan(priority=AdbPriority.REFRESH, timeout=config.default_timeout_seconds, adb_path=config.adb_path, long=True)
        return self._apply_discovery(devices, result)

    def refresh_devices(self, force: bool = False) -> dict[str, Any]:
        online = self._online_devices(self._config_loader())
        self._log("INFO", f"发现 {len(online)} 台 ADB 已授权设备" if online else "当前未发现已授权设备")
        self._publish()
        return self.get_snapshot()

    def _tracker_log(self, level: str, message: str) -> None:
        self._log(level, message)

    def handle_tracked_devices(self, devices: list[AdbDevice], changed: bool, source: str, generation: int | None = None) -> None:
        self._apply_discovery(devices, CommandResult(True, "ok"), generation)
        self._sync_state()
        if changed: self._publish()

    def start_device_discovery(self) -> None:
        with self._lock:
            if self._discovery_started or self._closing: return
            config = self._config_loader()
            self._tracker = self._tracker_factory(config.adb_path, on_devices=self.handle_tracked_devices, on_log=self._tracker_log, scanner=self._controlled_scan)
            self._discovery_started = True
            tracker = self._tracker
        tracker.start()

    def stop_device_discovery(self) -> None:
        with self._lock:
            tracker, self._tracker, self._discovery_started = self._tracker, None, False
        if tracker: tracker.stop()

    def force_refresh_devices(self) -> dict[str, Any]:
        self.start_device_discovery()
        with self._lock: tracker = self._tracker
        if tracker:
            try: tracker.request_snapshot(force_emit=True, source="refresh")
            except TypeError: tracker.request_snapshot(force_emit=True)
        else:
            self.refresh_devices(force=True)
        return self.get_snapshot()

    def check_device_discovery(self) -> None:
        with self._lock: tracker = self._tracker
        if tracker: tracker.health_check()

    def _control(self, config: Any, raw: dict[str, Any]) -> DeviceAppControl:
        launcher = dict(raw.get("watchdog_app_start") or {})
        launcher["enabled"] = True
        key = (
            str(config.adb_path or ""),
            tuple(config.douyin_package_allowlist),
            json.dumps(launcher, ensure_ascii=False, sort_keys=True, default=str),
        )
        with self._lock:
            if self._app_control is None or self._app_control_key != key:
                self._app_control = self._app_control_factory(str(config.adb_path or ""), config.douyin_package_allowlist, launcher, config)
                self._app_control_key = key
            elif hasattr(self._app_control, "app_config"):
                self._app_control.app_config = config
            return self._app_control

    def recover_douyin(self, serial: str, cancel: threading.Event) -> DeviceTaskResult:
        """Recover one current Worker through the existing formal app-control chain."""
        with self._lock:
            row = self._devices.get(serial)
            if (
                self._closing
                or cancel.is_set()
                or not row
                or row.get("connectionState") != "device"
                or row.get("taskState") not in {"running", "paused"}
            ):
                return DeviceTaskResult(
                    serial, "recover", False, "cancelled",
                    message="应用恢复任务已过期或设备不在线",
                )
        config = self._config_loader()
        control = self._control(config, self._raw_config_loader())
        stopped = control.stop_douyin(serial)
        if cancel.is_set():
            return DeviceTaskResult(
                serial, "recover", False, "cancelled",
                package=stopped.package, message="应用恢复已取消",
            )
        if not stopped.success:
            return DeviceTaskResult(
                serial, "recover", False, stopped.state,
                package=stopped.package,
                message=stopped.message or "停止抖音失败",
                details=stopped.details,
            )
        started = control.start_douyin(serial, cancel)
        return DeviceTaskResult(
            serial,
            "recover",
            started.success,
            started.state,
            package=started.package,
            message=started.message,
            updated_at=started.updated_at,
            details=started.details,
        )

    @staticmethod
    def _max_concurrent(raw: dict[str, Any], task_config: dict[str, Any] | None = None) -> int:
        fields = ((task_config or {}).get("ui_parameters") or {}).get("fields") or ((raw.get("ui_parameters") or {}).get("fields") or {})
        return max(1, min(15, int(fields.get("system.max_concurrent_adb") or (raw.get("watchdog_v1_1") or {}).get("app_start_max_concurrent", 10) or 10)))

    @staticmethod
    def _max_devices(task_config: dict[str, Any]) -> int:
        fields = ((task_config.get("ui_parameters") or {}).get("fields") or {})
        return max(1, min(1000, int(fields.get("system.max_concurrent_devices") or 1000)))

    @staticmethod
    def _current_device_state(row: dict[str, Any] | None) -> str:
        item = row or {}
        connection = str(item.get("connectionState") or "")
        if connection and connection != "device":
            return connection
        if item.get("waitingManual") or item.get("workerState") == "waiting_manual":
            return "waiting_manual"
        return str(item.get("taskState") or "missing")

    @classmethod
    def _skipped_target(cls, serial: str, row: dict[str, Any] | None, action: str) -> dict[str, Any]:
        state = cls._current_device_state(row)
        if row is None:
            state = "missing"
        reason_text = {
            "missing": "设备不存在或已断开",
            "offline": "设备已离线",
            "disconnected": "设备已断开",
            "unauthorized": "设备未授权",
            "waiting_manual": "当前处于等待人工",
            "running": "任务已在运行",
            "starting": "任务正在启动",
            "paused": "任务已暂停",
            "stopping": "任务正在停止",
        }.get(state, f"当前状态为 {state}")
        recommended = {
            "missing": "refresh_devices",
            "offline": "reconnect_device",
            "disconnected": "reconnect_device",
            "unauthorized": "authorize_device",
            "waiting_manual": "resume_or_stop_then_start",
            "running": "pause_or_stop",
            "starting": "wait_for_start",
            "paused": "resume",
            "stopping": "wait_for_stop",
        }.get(state, "retry_after_state_change")
        if action == "stop" and state in {"stopped", "idle"}:
            recommended = "none"
        return {
            "serial": serial,
            "accepted": False,
            "skipped": True,
            "skipped_reason": state,
            "current_state": state,
            "recommended_action": recommended,
            "reason": reason_text,
        }

    def _targets(self, targets: list[str] | None, allowed: set[str], action: str = "") -> tuple[list[str], list[str], list[dict[str, Any]]]:
        requested = self._dedupe(targets)
        with self._lock:
            accepted, skipped = [], []
            candidates = requested
            if not candidates:
                candidates = sorted(
                    serial
                    for serial, row in self._devices.items()
                    if row.get("connectionState") == "device"
                )
            for serial in candidates:
                row = self._devices.get(serial)
                if not row or row.get("connectionState") != "device" or row.get("taskState") not in allowed:
                    skipped.append(self._skipped_target(serial, row, action))
                else: accepted.append(serial)
        return requested, accepted, skipped

    def _summary(self, batch_id: str, action: str, requested: list[str], accepted: list[str], skipped: list[dict[str, Any]]) -> dict[str, Any]:
        summary = self.get_snapshot()
        result_order = requested or [
            *accepted,
            *(str(item.get("serial") or "") for item in skipped),
        ]
        skipped_by_serial = {
            str(item.get("serial") or ""): (
                item
                if "skipped_reason" in item
                else self._skipped_target(str(item.get("serial") or ""), self._devices.get(str(item.get("serial") or "")), action)
            )
            for item in skipped
        }
        device_results = [
            {
                "serial": serial,
                "accepted": True,
                "skipped": False,
                "skipped_reason": "",
                "current_state": self._current_device_state(self._devices.get(serial)),
                "recommended_action": "none",
                "reason": "",
            }
            if serial in accepted else deepcopy(skipped_by_serial[serial])
            for serial in result_order
            if serial in accepted or serial in skipped_by_serial
        ]
        normalized_skipped = [deepcopy(skipped_by_serial[str(item.get("serial") or "")]) for item in skipped]
        summary.update(
            batchId=batch_id,
            action=action,
            requestedTargets=requested,
            acceptedTargets=accepted,
            skippedTargets=normalized_skipped,
            deviceResults=device_results,
            queuedCount=len(accepted),
        )
        return summary

    def _mark(self, serial: str, action: str, batch_id: str) -> tuple[tuple[int, int, int, threading.Event] | None, list[dict[str, Any]]]:
        with self._lock:
            row = self._devices.get(serial)
            if not row or row.get("connectionState") != "device": return None, []
            finals: list[dict[str, Any]] = []
            if action == "stop":
                if previous := self._device_cancel.get(serial): previous.set()
                for old_batch_id, batch in list(self._batches.items()):
                    if old_batch_id != batch_id and serial in batch["pending"]:
                        if final := self._settle_serial_locked(old_batch_id, serial, "cancelled", "superseded_by_stop"):
                            finals.append(final)
            cancel = threading.Event(); self._device_cancel[serial] = cancel
            row["taskGeneration"] += 1; row["operationId"] = next(self._next_operation_id)
            row.update(taskState="stopping" if action == "stop" else "starting", desiredTaskState="stopped" if action == "stop" else "running", launchVerified=False if action == "start" else row.get("launchVerified", False), package="" if action == "start" else row.get("package", ""), activeBatchId=batch_id, task="--" if action == "stop" else "启动任务", action="正在停止抖音" if action == "stop" else "正在启动抖音", updatedAt=self._now())
            row["status"] = self._display_status(row)
            self._state_condition.notify_all()
            return (row["operationId"], row["taskGeneration"], row["connectionGeneration"], cancel), finals

    def _run_start(self, control: DeviceAppControl, serial: str, cancel: threading.Event, operation_id: int, task_generation: int, connection_generation: int) -> DeviceTaskResult:
        with self._lock:
            while True:
                row = self._devices.get(serial)
                if cancel.is_set() or not row or (row.get("operationId"), row.get("taskGeneration"), row.get("connectionGeneration")) != (operation_id, task_generation, connection_generation):
                    return DeviceTaskResult(serial, "start", False, "cancelled", message="启动任务已过期")
                if row.get("desiredTaskState") != "paused": break
                self._state_condition.wait(.1)
        return control.start_douyin(serial, cancel)

    def _start_is_current_locked(self, serial: str, batch_id: str, operation_id: int, task_generation: int, connection_generation: int) -> bool:
        row, batch = self._devices.get(serial), self._batches.get(batch_id)
        return bool(
            not self._closing
            and row
            and batch
            and serial in batch["pending"]
            and row.get("connectionState") == "device"
            and row.get("activeBatchId") == batch_id
            and (row.get("operationId"), row.get("taskGeneration"), row.get("connectionGeneration")) == (operation_id, task_generation, connection_generation)
        )

    def _complete(self, serial: str, action: str, batch_id: str, operation_id: int, task_generation: int, connection_generation: int, future: Any) -> None:
        try:
            result = DeviceTaskResult(serial, action, False, "cancelled", message="操作已取消") if future.cancelled() else future.result()
        except Exception as exc:
            result = DeviceTaskResult(serial, action, False, "failed", message=str(exc))
        final = None
        worker_request = None
        worker_forget: tuple[str, str | None] | None = None
        with self._lock:
            row, batch = self._devices.get(serial), self._batches.get(batch_id)
            valid = bool(row and batch and serial in batch["pending"] and row.get("connectionState") == "device" and (row.get("operationId"), row.get("taskGeneration"), row.get("connectionGeneration")) == (operation_id, task_generation, connection_generation))
            if valid:
                if action == "start" and result.success:
                    row.update(
                        launchVerified=True,
                        taskState="starting",
                        workerState="creating",
                        currentAction="creating_worker",
                        task="启动任务",
                        action="正在创建 Worker",
                        updatedAt=self._now(),
                        package=result.package,
                    )
                    worker_request = (
                        deepcopy(batch["configSnapshot"]),
                        batch["configVersion"],
                        batch["configFingerprint"],
                        batch_id,
                    )
                elif action == "start":
                    row["launchVerified"] = False
                    row["taskState"] = "failed_start" if result.state != "cancelled" else "cancelled"
                else:
                    row["taskState"] = "stopped" if result.state == "stopped" else "partial" if result.state == "partial" else "failed_stop" if result.state != "cancelled" else "cancelled"
                    row["launchVerified"] = False
                    if result.state == "stopped":
                        worker_forget = (serial, row.get("workerInstanceId"))
                        row.update(
                            waitingManual=False,
                            workerState="not_created",
                            workerInstanceId=None,
                            workerUpdatedAt="",
                            currentPage="not_checked",
                            rawPageType="not_checked",
                            pageFamily="unknown_blocked",
                            lastConfirmedPage="not_checked",
                            pageFresh=False,
                            pageReady=False,
                            currentAction="stopped",
                            actionPhase="stopped",
                            actionOperationId="",
                            dwellPlannedSeconds=0.0,
                            dwellElapsedSeconds=0.0,
                            dwellRemainingSeconds=0.0,
                            dwellPlannedMs=0,
                            dwellElapsedMs=0,
                            dwellRemainingMs=0,
                            dwellSource="",
                            lastPolicyDecision="",
                            lastPolicyReason="",
                            safeSwipeSupported=False,
                            safeBackSupported=False,
                            recoveryAction="wait_manual",
                            confirmationMethod="",
                            recoveryAttemptCount=0,
                            recoveryBudgetRemaining=2,
                            samePageStreak=0,
                            recoveryStopReason="",
                        )
                if not worker_request:
                    if row.get("activeBatchId") == batch_id:
                        row["activeBatchId"] = None
                    updates = dict(task="--", action=result.message, errors=0 if result.success else row.get("errors", 0) + 1, updatedAt=self._now())
                    if action == "stop":
                        updates["package"] = result.package
                    row.update(**updates)
                    row["status"] = self._display_status(row)
                    outcome = "success" if result.success else "partial" if result.state == "partial" else "cancelled" if result.state == "cancelled" else "failed"
                    final = self._settle_serial_locked(batch_id, serial, outcome, result.message if outcome == "partial" else "")
        if worker_forget:
            self.worker_controller.forget_worker(*worker_forget)
        if worker_request:
            config_snapshot, config_version, config_fingerprint, worker_batch_id = worker_request
            worker = None
            worker_instance_id = None
            worker_error = ""
            worker_failure_log = ""
            try:
                worker = self.worker_controller.start_worker(serial, config_snapshot=config_snapshot, config_version=config_version, config_fingerprint=config_fingerprint, batch_id=worker_batch_id, session_seed=f"{config_fingerprint}:{worker_batch_id}", action_enabled=True, task_generation=task_generation, connection_generation=connection_generation)
                worker_instance_id = worker.worker_instance_id
                if worker.snapshot().get("lifecycle_state") not in {"ready", "paused"}:
                    raise RuntimeError("Worker did not enter ready/paused")
                if not self.status_store.is_current_instance(serial, worker_instance_id):
                    raise RuntimeError("initial Heartbeat was not accepted")
                with self._lock:
                    still_current = self._start_is_current_locked(serial, batch_id, operation_id, task_generation, connection_generation)
                    paused = still_current and (self._devices[serial].get("desiredTaskState") == "paused")
                if still_current and paused:
                    paused_result = worker.pause()
                    if not paused_result.success:
                        raise RuntimeError(paused_result.message or "Worker pause failed")
                worker_snapshot = worker.snapshot()
                with self._lock:
                    if self._start_is_current_locked(serial, batch_id, operation_id, task_generation, connection_generation):
                        row = self._devices[serial]
                        lifecycle = worker_snapshot.get("lifecycle_state")
                        row.update(
                            taskState="paused" if lifecycle == "paused" else "running",
                            workerState=lifecycle,
                            workerInstanceId=worker_instance_id,
                            workerUpdatedAt=worker_snapshot.get("updated_at", ""),
                            activeBatchId=None,
                            task="启动任务",
                            action="Worker 已就绪" if lifecycle == "ready" else "Worker 已暂停",
                            errors=0,
                            updatedAt=self._now(),
                        )
                        row["status"] = self._display_status(row)
                        final = self._settle_serial_locked(batch_id, serial, "success")
                    else:
                        still_current = False
                if not still_current:
                    self.worker_controller.forget_worker(serial, worker_instance_id)
            except Exception as exc:
                worker_error = f"{type(exc).__name__}: {exc}"[:240]
                if worker_instance_id:
                    self.worker_controller.forget_worker(serial, worker_instance_id)
                with self._lock:
                    if self._start_is_current_locked(serial, batch_id, operation_id, task_generation, connection_generation):
                        row = self._devices[serial]
                        row.update(
                            taskState="failed_start",
                            desiredTaskState="stopped",
                            workerState="failed",
                            currentAction="worker_start_failed",
                            lastWorkerError=worker_error,
                            activeBatchId=None,
                            task="--",
                            action="Worker 创建失败",
                            errors=row.get("errors", 0) + 1,
                            updatedAt=self._now(),
                        )
                        row["status"] = self._display_status(row)
                        self.status_store.mark_worker_failed(serial, worker_error)
                        final = self._settle_serial_locked(batch_id, serial, "failed", "worker_start_failed")
                        worker_failure_log = f"设备 {serial} Worker 创建失败：{worker_error}"
            if worker_failure_log:
                self._log("ERROR", worker_failure_log)
        self._sync_state(); self._publish(); self._emit_finalized_batch(final)

    def _submit_batch(self, action: str, targets: list[str] | None) -> dict[str, Any]:
        config, raw, task_config = self._config_loader(), self._raw_config_loader(), self._task_config_loader()
        observation_config = task_config.get("worker_page_observation") or {}
        self._worker_publish_interval_sec = max(.5, float(observation_config.get("ui_publish_interval_seconds", .5)))
        self._online_devices(config)
        allowed = ACTIVE_TASK_STATES if action == "stop" else {"idle", "stopped", "partial", "failed_start", "failed_stop", "cancelled"}
        requested, accepted, skipped = self._targets(targets, allowed, action)
        if action == "start" and len(accepted) > self._max_devices(task_config):
            skipped.extend({"serial": serial, "reason": "超过最大管理设备数"} for serial in accepted[self._max_devices(task_config):])
            accepted = accepted[:self._max_devices(task_config)]
        self.resource_manager.set_limit(self._max_concurrent(raw, task_config))
        start_limit = (raw.get("watchdog_v1_1") or {}).get("app_start_max_concurrent")
        self.resource_manager.set_priority_limit(AdbPriority.START, int(start_limit) if start_limit else None)
        with self._lock:
            batch_id = self._create_batch_locked(action, requested, accepted, skipped, task_config)
        control = self._control(config, raw)
        final: dict[str, Any] | None = None
        superseded_finals: list[dict[str, Any]] = []
        for serial in list(accepted):
            with self._lock:
                session_package = str((self._devices.get(serial) or {}).get("package") or "")
            token, settled = self._mark(serial, action, batch_id)
            superseded_finals.extend(settled)
            if not token:
                skipped.append({"serial": serial, "reason": "设备状态已变化"}); accepted.remove(serial)
                with self._lock: final = self._skip_serial_locked(batch_id, serial) or final
                continue
            operation_id, task_generation, connection_generation, cancel = token
            bind_session_package = getattr(control, "bind_session_package", None)
            if callable(bind_session_package):
                bind_session_package(serial, session_package)
            if action == "stop":
                worker_stop = self.worker_controller.stop_worker(serial, .5)
                if worker_stop is not None and not getattr(worker_stop, "success", False):
                    with self._lock:
                        row = self._devices.get(serial)
                        if row and (row.get("operationId"), row.get("taskGeneration"), row.get("connectionGeneration")) == (operation_id, task_generation, connection_generation):
                            row.update(taskState="failed_stop", desiredTaskState="stopped", workerState="failed", action=getattr(worker_stop, "message", "Worker 停止失败"), errors=row.get("errors", 0) + 1, updatedAt=self._now())
                            row["status"] = self._display_status(row)
                        final = self._settle_serial_locked(batch_id, serial, "failed", getattr(worker_stop, "error_code", "worker_stop_failed")) or final
                    accepted.remove(serial); skipped.append({"serial": serial, "reason": getattr(worker_stop, "message", "worker_stop_failed")})
                    continue
            try:
                future = self.resource_manager.submit(serial, AdbPriority.STOP if action == "stop" else AdbPriority.START, lambda serial=serial, cancel=cancel, operation_id=operation_id, task_generation=task_generation, connection_generation=connection_generation: control.stop_douyin(serial) if action == "stop" else self._run_start(control, serial, cancel, operation_id, task_generation, connection_generation), cancel)
            except (ResourceQueueFull, RuntimeError) as exc:
                with self._lock:
                    row = self._devices.get(serial)
                    if row and row.get("operationId") == operation_id:
                        row.update(taskState=f"failed_{action}", action=str(exc), updatedAt=self._now()); row["status"] = self._display_status(row)
                    final = self._skip_serial_locked(batch_id, serial) or final
                skipped.append({"serial": serial, "reason": str(exc)}); accepted.remove(serial)
                continue
            future.add_done_callback(lambda done, serial=serial, operation_id=operation_id, task_generation=task_generation, connection_generation=connection_generation: self._complete(serial, action, batch_id, operation_id, task_generation, connection_generation, done))
        self._sync_state(); self._publish()
        for superseded in superseded_finals:
            self._emit_finalized_batch(superseded)
        self._emit("operation_accepted", operation=action, batchId=batch_id, requestedCount=len(requested), queuedCount=len(accepted))
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch:
                batch["acceptedEmitted"] = True
                final = self._try_finalize_batch_locked(batch_id) or final
        self._emit_finalized_batch(final)
        return self._summary(batch_id, action, requested, accepted, skipped)

    def start_task(self, target_device_ids: list[str] | None = None) -> dict[str, Any]: return self._submit_batch("start", target_device_ids)
    def stop_task(self, target_device_ids: list[str] | None = None) -> dict[str, Any]: return self._submit_batch("stop", target_device_ids)

    def start_readonly_observation(self, target_device_ids: list[str] | None = None) -> dict[str, Any]:
        """Start existing Workers without invoking DeviceAppControl or any device action."""
        config, task_config = self._config_loader(), self._task_config_loader()
        self._online_devices(config)
        requested = list(dict.fromkeys(target_device_ids or [row["id"] for row in self.get_snapshot()["devices"] if row.get("connectionState") == "device"]))
        snapshot = deepcopy(task_config); version = str(snapshot.get("updated_at") or "")
        fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        started, skipped = [], []
        for serial in requested:
            with self._lock:
                row = self._devices.get(serial)
                if not row or row.get("connectionState") != "device":
                    skipped.append({"serial": serial, "reason": "设备未连接"}); continue
                if serial in self.worker_controller.workers:
                    skipped.append({"serial": serial, "reason": "Worker 已存在"}); continue
            try:
                worker = self.worker_controller.start_worker(serial, config_snapshot=snapshot, config_version=version, config_fingerprint=fingerprint, batch_id="readonly-observation", session_seed=f"{fingerprint}:readonly:{serial}", action_enabled=False, task_generation=int(row.get("taskGeneration", 0)), connection_generation=int(row.get("connectionGeneration", 0)))
                worker_state = worker.snapshot().get("lifecycle_state", "ready")
                with self._lock:
                    row = self._devices[serial]
                    row.update(taskState="running", desiredTaskState="running", workerState=worker_state, workerInstanceId=worker.worker_instance_id, launchVerified=False, task="只读观察", action="稳定观察", currentAction="稳定观察", updatedAt=self._now())
                    row["status"] = self._display_status(row)
                started.append(serial)
            except Exception as exc:
                skipped.append({"serial": serial, "reason": f"{type(exc).__name__}: {exc}"[:240]})
        self._sync_state(); self._publish()
        return {"operation": "start_readonly_observation", "requested": requested, "accepted": started, "skipped": skipped}

    def stop_readonly_observation(self, target_device_ids: list[str] | None = None) -> dict[str, Any]:
        requested = list(dict.fromkeys(target_device_ids or list(self.worker_controller.workers)))
        stopped, skipped = [], []
        for serial in requested:
            worker = self.worker_controller.workers.get(serial)
            result = self.worker_controller.stop_worker(serial, 2.0)
            if result is None:
                skipped.append({"serial": serial, "reason": "Worker 不存在"}); continue
            if not result.success:
                skipped.append({"serial": serial, "reason": result.message}); continue
            self.worker_controller.forget_worker(serial, worker.worker_instance_id if worker else None)
            with self._lock:
                row = self._devices.get(serial)
                if row:
                    row.update(taskState="stopped", desiredTaskState="stopped", workerState="stopped", launchVerified=False, task="--", action="只读观察已停止", updatedAt=self._now())
                    row["status"] = self._display_status(row)
            stopped.append(serial)
        self._sync_state(); self._publish()
        return {"operation": "stop_readonly_observation", "requested": requested, "accepted": stopped, "skipped": skipped}

    def start_feed_action_acceptance(self, serial: str, *, duration_seconds: float, max_swipes: int) -> dict[str, Any]:
        """Explicit single-device action acceptance entry; never starts or recovers the app."""
        normalized = str(serial).strip()
        if not normalized:
            raise ValueError("serial is required")
        if not 1 <= float(duration_seconds) <= 600:
            raise ValueError("duration_seconds must be between 1 and 600")
        if not 1 <= int(max_swipes) <= 20:
            raise ValueError("max_swipes must be between 1 and 20")
        config, snapshot = self._config_loader(), deepcopy(self._task_config_loader())
        self._online_devices(config)
        version = str(snapshot.get("updated_at") or "")
        fingerprint = hashlib.sha256(json.dumps(snapshot, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()
        with self._lock:
            row = self._devices.get(normalized)
            if not row or row.get("connectionState") != "device":
                return {"operation": "start_feed_action_acceptance", "requested": [normalized], "accepted": [], "skipped": [{"serial": normalized, "reason": "device_not_online"}]}
            if normalized in self.worker_controller.workers:
                return {"operation": "start_feed_action_acceptance", "requested": [normalized], "accepted": [], "skipped": [{"serial": normalized, "reason": "worker_already_exists"}]}
            row["taskGeneration"] = int(row.get("taskGeneration", 0)) + 1
            task_generation = int(row["taskGeneration"])
        try:
            worker = self.worker_controller.start_worker(
                normalized,
                config_snapshot=snapshot,
                config_version=version,
                config_fingerprint=fingerprint,
                batch_id=f"feed-action-acceptance-{task_generation}",
                session_seed=f"{fingerprint}:feed-action-acceptance:{normalized}:{task_generation}",
                action_enabled=True,
                action_max_swipes=int(max_swipes),
                action_duration_seconds=float(duration_seconds),
                action_start_delay_seconds=0.0,
                task_generation=task_generation,
                connection_generation=int(row.get("connectionGeneration", 0)),
            )
        except Exception as exc:
            return {"operation": "start_feed_action_acceptance", "requested": [normalized], "accepted": [], "skipped": [{"serial": normalized, "reason": f"{type(exc).__name__}: {exc}"[:240]}]}
        with self._lock:
            row = self._devices[normalized]
            row.update(taskState="running", desiredTaskState="running", workerState="ready", workerInstanceId=worker.worker_instance_id, launchVerified=False, task="feed-only action acceptance", action="observing", currentAction="observation", updatedAt=self._now())
            row["status"] = self._display_status(row)
        self._sync_state(); self._publish()
        return {"operation": "start_feed_action_acceptance", "requested": [normalized], "accepted": [normalized], "skipped": []}

    def stop_feed_action_acceptance(self, serial: str) -> dict[str, Any]:
        result = self.stop_readonly_observation([str(serial).strip()])
        result["operation"] = "stop_feed_action_acceptance"
        return result

    def _state_batch(self, action: str, targets: list[str] | None) -> dict[str, Any]:
        allowed = {"starting", "running"} if action == "pause" else {"starting", "paused", "waiting_manual"}
        requested, accepted, skipped = self._targets(targets, allowed, action)
        with self._lock:
            batch_id = self._create_batch_locked(action, requested, accepted, skipped, self._task_config_loader())
            tokens: dict[str, dict[str, Any]] = {}
            deferred_start: set[str] = set()
            for serial in accepted:
                row = self._devices[serial]
                is_deferred_start = row["taskState"] == "starting" and serial not in self.worker_controller.workers
                if not is_deferred_start:
                    row["operationId"] = next(self._next_operation_id)
                tokens[serial] = {
                    "operationId": row["operationId"], "taskGeneration": row["taskGeneration"],
                    "connectionGeneration": row["connectionGeneration"], "workerInstanceId": row.get("workerInstanceId"),
                    "taskState": row["taskState"], "desiredTaskState": row["desiredTaskState"],
                    "workerState": row.get("workerState"),
                }
                if is_deferred_start:
                    deferred_start.add(serial)
                    row.update(desiredTaskState="paused" if action == "pause" else "running", action="启动后暂停" if action == "pause" else "等待启动验证")
                else:
                    row["action"] = "正在暂停" if action == "pause" else "正在恢复"
                row["updatedAt"] = self._now(); row["status"] = self._display_status(row)
            self._state_condition.notify_all()
        results = {}
        for serial in accepted:
            if serial in deferred_start:
                continue
            try:
                results[serial] = self.worker_controller.pause_worker(serial) if action == "pause" else self.worker_controller.resume_worker(serial)
            except Exception as exc:
                results[serial] = exc
        with self._lock:
            for serial in accepted:
                batch = self._batches.get(batch_id)
                if not batch or serial not in batch["pending"]:
                    continue
                result = results.get(serial)
                state = getattr(result, "state", "")
                success = serial in deferred_start or (bool(getattr(result, "success", False)) and ((action == "pause" and state in {"paused", "waiting_manual"}) or (action == "resume" and state in {"rechecking", "ready", "running"})))
                row = self._devices.get(serial)
                token = tokens[serial]
                valid = bool(
                    row and not self._closing and row.get("connectionState") == "device"
                    and row.get("operationId") == token["operationId"]
                    and row.get("taskGeneration") == token["taskGeneration"]
                    and row.get("connectionGeneration") == token["connectionGeneration"]
                    and row.get("workerInstanceId") == token["workerInstanceId"]
                )
                if not valid:
                    self._settle_serial_locked(batch_id, serial, "cancelled", "state_change_superseded")
                    continue
                if row:
                    if success:
                        if serial in deferred_start:
                            row.update(desiredTaskState="paused" if action == "pause" else "running")
                        elif action == "pause" and state == "waiting_manual":
                            row.update(taskState="waiting_manual", desiredTaskState="waiting_manual", workerState=state, waitingManual=True, action="等待人工")
                        elif action == "resume" and state == "rechecking":
                            row.update(taskState="starting", desiredTaskState="running", workerState="starting", waitingManual=False, action="正在重新完整检查页面")
                        else:
                            row.update(taskState="paused" if action == "pause" else "running", desiredTaskState="paused" if action == "pause" else "running", workerState=state, waitingManual=False, action="已暂停" if action == "pause" else "任务已继续")
                    else:
                        row.update(taskState=token["taskState"], desiredTaskState=token["desiredTaskState"], workerState=token["workerState"], action="暂停失败" if action == "pause" else "恢复失败", errors=row.get("errors", 0) + 1)
                    row["updatedAt"] = self._now(); row["status"] = self._display_status(row)
                self._settle_serial_locked(batch_id, serial, "success" if success else "failed", "" if success else (str(result) if isinstance(result, Exception) else getattr(result, "message", "worker_state_change_failed")))
        self._sync_state(); self._publish()
        self._emit("operation_accepted", operation=action, batchId=batch_id, requestedCount=len(requested), queuedCount=len(accepted))
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch: batch["acceptedEmitted"] = True
            final = self._try_finalize_batch_locked(batch_id)
        self._emit_finalized_batch(final)
        return self._summary(batch_id, action, requested, accepted, skipped)

    def pause_task(self, target_device_ids: list[str] | None = None) -> dict[str, Any]: return self._state_batch("pause", target_device_ids)
    def resume_task(self, target_device_ids: list[str] | None = None) -> dict[str, Any]: return self._state_batch("resume", target_device_ids)

    def cancel(self) -> None:
        with self._lock:
            serials = list(self._device_cancel)
            finals = [final for serial in serials for final in self._invalidate_device_locked(serial)]
        for serial in serials:
            self.worker_controller.forget_worker(serial)
        for final in finals: self._emit_finalized_batch(final)
        self.worker_controller.stop_all()

    def wait_for_idle(self, timeout: float | None = 10) -> bool: return self.resource_manager.wait_idle(timeout)

    def shutdown(self) -> bool:
        self._closing = True
        self.cancel(); self.stop_device_discovery(); self.worker_controller.stop_all()
        return bool(self.resource_manager.shutdown())
