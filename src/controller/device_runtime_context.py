from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import threading
from typing import Any


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


@dataclass
class DeviceRuntimeContext:
    serial: str
    worker_instance_id: str
    lifecycle_state: str = "created"
    desired_state: str = "ready"
    config_version: str = ""
    config_fingerprint: str = ""
    config_snapshot: dict[str, Any] = field(default_factory=dict)
    sampled_parameters: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=utc_now)
    started_at: str | None = None
    updated_at: str = field(default_factory=utc_now)
    paused_at: str | None = None
    stopped_at: str | None = None
    last_heartbeat_at: str | None = None
    current_task: str = "feed-only"
    current_page: str = "not_checked"
    last_confirmed_page: str = "not_checked"
    page_fresh: bool = False
    page_change_confirmation_pending: bool = False
    page_change_detected_at: str | None = None
    page_change_detected_monotonic: float = 0.0
    page_change_confirmation_deadline_at: str | None = None
    page_change_confirmation_deadline_monotonic: float = 0.0
    page_change_confirmation_request_id: str = ""
    page_change_confirmation_latency_ms: int = 0
    page_change_confirmation_completed_at: str | None = None
    page_change_confirmation_deadline_missed: bool = False
    page_change_capacity_insufficient: bool = False
    last_full_trigger_reason: str = "bootstrap"
    raw_page_type: str = "not_checked"
    live_room_subtype: str = ""
    page_family: str = "unknown_blocked"
    page_confidence: float = 0.0
    vertical_feed_container_present: bool = False
    bottom_feed_navigation_present: bool = False
    blocking_overlay_present: bool = False
    editable_field_present: bool = False
    risk_control_present: bool = False
    safe_swipe_supported: bool = False
    interaction_scope: str = "none"
    interaction_block_reason: str = "interaction_scope_none"
    safe_back_supported: bool = False
    transition_identity_supported: bool = False
    transition_fingerprint_supported: bool = False
    recovery_action: str = "wait_manual"
    page_capability_reason: str = ""
    content_structure_fingerprint: str = ""
    content_structure_fingerprint_compute_ms: float = 0.0
    current_action_binding_method: str = ""
    current_action_binding_value: str = ""
    classification_confidence: float | None = None
    confidence_source: str = "none"
    stable_confirmation_count: int = 0
    page_ready: bool = False
    page_evidence_summary: str = ""
    foreground_known: bool = False
    foreground_ok: bool = False
    foreground_package: str | None = None
    foreground_activity: str | None = None
    last_observed_at: str | None = None
    last_observe_elapsed_ms: int = 0
    last_policy_decision: str = ""
    last_policy_reason: str = ""
    consecutive_observe_failures: int = 0
    consecutive_unknown_count: int = 0
    consecutive_ambiguous_count: int = 0
    consecutive_observe_error_count: int = 0
    next_observe_at: float = 0.0
    observation_generation: int = 0
    active_observation_request_id: str = ""
    last_applied_observation_request_id: str = ""
    last_full_raw_xml: str = ""
    last_full_raw_xml_observation_request_id: str = ""
    last_full_raw_xml_generation: int = 0
    last_full_raw_xml_observed_at: str | None = None
    current_observation_mode: str = "BOOTSTRAP"
    observation_diagnostics: dict[str, Any] = field(default_factory=dict)
    feed_business_summary: dict[str, Any] = field(default_factory=dict)
    safe_gesture_diagnostics: dict[str, Any] = field(default_factory=dict)
    feed_anomaly_incident: dict[str, Any] = field(default_factory=dict)
    recoverable_task_context: dict[str, Any] = field(default_factory=dict)
    recovery_event_sequence: int = 0
    recovery_event_stage: str = ""
    recovery_event_message: str = ""
    app_recovery_attempt_count: int = 0
    app_recovery_budget_remaining: int = 3
    app_recovery_cooldown_until: float = 0.0
    app_recovery_isolated: bool = False
    current_action: str = "worker_created"
    last_action_result: dict[str, Any] | None = None
    task_generation: int = 0
    action_enabled: bool = False
    action_phase: str = "observation"
    action_operation_id: str = ""
    action_generation: int = 0
    startup_delay_planned_seconds: float = 0.0
    startup_delay_elapsed_seconds: float = 0.0
    startup_delay_remaining_seconds: float = 0.0
    dwell_item_index: int = 0
    dwell_planned_seconds: float = 0.0
    dwell_elapsed_seconds: float = 0.0
    dwell_remaining_seconds: float = 0.0
    dwell_planned_ms: int = 0
    dwell_elapsed_ms: int = 0
    dwell_remaining_ms: int = 0
    dwell_deadline_monotonic: float = 0.0
    dwell_source: str = ""
    dwell_started_at: str | None = None
    current_video_signature: str = ""
    current_video_signature_full: str = ""
    current_video_identity_signature: str = ""
    current_video_signature_confidence: float = 0.0
    signature_before: str = ""
    signature_after: str = ""
    signature_before_full: str = ""
    signature_after_full: str = ""
    identity_before: str = ""
    identity_after: str = ""
    signature_before_confidence: float = 0.0
    signature_after_confidence: float = 0.0
    post_swipe_confirmation_latency_ms: int = 0
    post_swipe_confirmation_latency_stats: dict[str, Any] = field(default_factory=dict)
    post_swipe_terminal_latency_ms: int = 0
    post_swipe_all_terminal_latency_stats: dict[str, Any] = field(default_factory=dict)
    post_swipe_success_latency_stats: dict[str, Any] = field(default_factory=dict)
    post_swipe_failure_latency_stats: dict[str, Any] = field(default_factory=dict)
    action_result_history: list[dict[str, Any]] = field(default_factory=list)
    swipe_attempt_count: int = 0
    successful_swipe_count: int = 0
    command_success_count: int = 0
    command_completion_dispatch_latency_stats: dict[str, Any] = field(default_factory=dict)
    future_callback_to_worker_apply_ms: int = 0
    worker_apply_to_post_swipe_submit_ms: int = 0
    future_callback_to_post_swipe_submit_ms: int = 0
    pending_action_observation_suppressed_count: int = 0
    completion_notice_stale_count: int = 0
    completion_notice_duplicate_count: int = 0
    wakeup_sequence: int = 0
    wakeup_lost_count: int = 0
    confirmation_success_count: int = 0
    stale_action_result_count: int = 0
    action_on_unsafe_page_count: int = 0
    action_resource_diagnostics: dict[str, Any] = field(default_factory=dict)
    session_deadline_at: str | None = None
    session_remaining_seconds: float = 0.0
    suspended_action_phase: str = ""
    suspension_reason: str = ""
    suspension_started_monotonic: float = 0.0
    command_was_sent: bool = False
    suspended_command_was_sent: bool = False
    suspended_dwell_planned_seconds: float = 0.0
    suspended_dwell_elapsed_seconds: float = 0.0
    suspended_dwell_remaining_seconds: float = 0.0
    suspended_dwell_planned_ms: int = 0
    suspended_dwell_elapsed_ms: int = 0
    suspended_dwell_remaining_ms: int = 0
    suspended_dwell_source: str = ""
    suspended_page_family: str = ""
    suspended_action_binding_method: str = ""
    suspended_action_binding_value: str = ""
    suspended_action_operation_id: str = ""
    suspended_confirmation_method: str = ""
    suspended_future_settle_started_monotonic: float = 0.0
    suspended_future_settle_deadline_monotonic: float = 0.0
    suspended_future_settle_elapsed_ms: int = 0
    suspended_future_settle_timeout: bool = False
    suspended_future_settle_timeout_seconds: float = 0.0
    post_swipe_full_count: int = 0
    first_post_swipe_full_ms: int = 0
    stable_recheck_delay_ms: int = 0
    stable_recheck_full_ms: int = 0
    interstitial_confirmation_total_ms: int = 0
    hierarchy_rpc_ms_each: list[int] = field(default_factory=list)
    fingerprint_local_compute_ms_each: list[float] = field(default_factory=list)
    action_completed_reason: str = ""
    confirmation_method: str = ""
    last_error: str | None = None
    last_historical_error: str | None = None
    consecutive_failures: int = 0
    recovery_count: int = 0
    recovery_attempt_count: int = 0
    recovery_budget_remaining: int = 2
    same_page_streak: int = 0
    last_recovery_signature: str = ""
    recovery_stop_reason: str = ""
    waiting_manual: bool = False
    pause_event: threading.Event = field(default_factory=threading.Event, repr=False)
    stop_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def snapshot(self) -> dict[str, Any]:
        payload = {key: value for key, value in self.__dict__.items() if key not in {"pause_event", "stop_event"}}
        return deepcopy(payload)
