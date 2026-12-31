from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class WorkerHeartbeat:
    sequence: int
    timestamp: str
    monotonic_time: float
    serial: str
    worker_pid: int
    device_status: str
    worker_phase: str
    current_page_type: str
    current_task_intent: str
    page_guard_action: str
    round_index: int
    schema_version: int = 1
    worker_instance_id: str | None = None
    last_success_time: str | None = None
    last_error: str | None = None
    last_historical_error: str | None = None
    cooldown_until: float | None = None
    quarantine_reason: str | None = None
    stopped: bool = False
    stop_reason: str | None = None
    stop_stage: str | None = None
    trigger_source: str | None = None
    lifecycle_state: str = ""
    desired_state: str = ""
    current_task: str = "feed-only"
    current_page: str = "not_checked"
    current_action: str = "worker_created"
    waiting_manual: bool = False
    updated_at: str | None = None
    sampled_parameter_summary: dict[str, object] | None = None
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
    classification_confidence: float | None = None
    confidence_source: str = "none"
    stable_confirmation_count: int = 0
    page_ready: bool = False
    last_policy_decision: str = ""
    last_policy_reason: str = ""
    foreground_ok: bool = False
    current_observation_mode: str = "BOOTSTRAP"
    last_observe_elapsed_ms: int = 0
    observation_diagnostics: dict[str, object] | None = None
    feed_business_summary: dict[str, object] | None = None
    safe_gesture_diagnostics: dict[str, object] | None = None
    feed_anomaly_incident: dict[str, object] | None = None
    recoverable_task_context: dict[str, object] | None = None
    recovery_event_sequence: int = 0
    recovery_event_stage: str = ""
    recovery_event_message: str = ""
    app_recovery_attempt_count: int = 0
    app_recovery_budget_remaining: int = 3
    app_recovery_cooldown_until: float = 0.0
    app_recovery_isolated: bool = False
    last_confirmed_page: str = "not_checked"
    page_fresh: bool = False
    page_change_confirmation_pending: bool = False
    page_change_detected_at: str | None = None
    page_change_confirmation_deadline_at: str | None = None
    page_change_confirmation_latency_ms: int = 0
    page_change_confirmation_completed_at: str | None = None
    page_change_confirmation_deadline_missed: bool = False
    page_change_capacity_insufficient: bool = False
    last_full_trigger_reason: str = "bootstrap"
    task_generation: int = 0
    action_enabled: bool = False
    action_phase: str = "observation"
    action_operation_id: str = ""
    startup_delay_planned_seconds: float = 0.0
    startup_delay_elapsed_seconds: float = 0.0
    startup_delay_remaining_seconds: float = 0.0
    dwell_planned_seconds: float = 0.0
    dwell_elapsed_seconds: float = 0.0
    dwell_remaining_seconds: float = 0.0
    dwell_planned_ms: int = 0
    dwell_elapsed_ms: int = 0
    dwell_remaining_ms: int = 0
    dwell_source: str = ""
    comment_browse_active: bool = False
    comment_total_count: int | None = None
    comment_dwell_planned_seconds: float = 0.0
    comment_dwell_elapsed_seconds: float = 0.0
    comment_dwell_remaining_seconds: float = 0.0
    comment_scroll_target: int = 0
    comment_scroll_executed: int = 0
    comment_next_scroll_due_seconds: float | None = None
    comment_parent_binding_method: str = ""
    comment_parent_binding_value: str = ""
    current_video_signature: str = ""
    current_video_identity_signature: str = ""
    current_video_signature_confidence: float = 0.0
    signature_before: str = ""
    signature_after: str = ""
    identity_before: str = ""
    identity_after: str = ""
    post_swipe_confirmation_latency_ms: int = 0
    post_swipe_confirmation_latency_stats: dict[str, object] | None = None
    post_swipe_terminal_latency_ms: int = 0
    post_swipe_all_terminal_latency_stats: dict[str, object] | None = None
    post_swipe_success_latency_stats: dict[str, object] | None = None
    post_swipe_failure_latency_stats: dict[str, object] | None = None
    swipe_attempt_count: int = 0
    successful_swipe_count: int = 0
    command_success_count: int = 0
    command_completion_dispatch_latency_stats: dict[str, object] | None = None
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
    action_resource_diagnostics: dict[str, object] | None = None
    session_remaining_seconds: float = 0.0
    suspended_future_settle_elapsed_ms: int = 0
    suspended_future_settle_timeout: bool = False
    suspended_future_settle_timeout_seconds: float = 0.0
    action_completed_reason: str = ""
    confirmation_method: str = ""
    recovery_attempt_count: int = 0
    recovery_budget_remaining: int = 2
    same_page_streak: int = 0
    last_recovery_signature: str = ""
    recovery_stop_reason: str = ""
    last_action_result: dict[str, object] | None = None
    action_result_history: list[dict[str, object]] | None = None
    observation_request_id: str = ""
    observation_generation: int = 0
    action_binding_method: str = ""
    diagnostic_raw_xml: str = ""
    diagnostic_raw_xml_observation_request_id: str = ""
    diagnostic_raw_xml_generation: int = 0
    diagnostic_raw_xml_observed_at: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
