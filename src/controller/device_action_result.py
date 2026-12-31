from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass(frozen=True)
class DeviceActionResult:
    serial: str
    worker_instance_id: str
    action: str
    success: bool
    state: str
    message: str = ""
    started_at: str = ""
    completed_at: str = ""
    elapsed_ms: int = 0
    before_page: str = "not_checked"
    after_page: str = "not_checked"
    error_code: str = ""
    should_stop: bool = False
    requires_manual: bool = False
    operation_id: str = ""
    task_generation: int = 0
    command_success: bool = False
    confirmation_success: bool = False
    signature_before: str = ""
    signature_after: str = ""
    signature_before_full: str = ""
    signature_after_full: str = ""
    identity_before: str = ""
    identity_after: str = ""
    signature_before_confidence: float = 0.0
    signature_after_confidence: float = 0.0
    page_ready: bool = False
    page_fresh: bool = False
    observation_generation: int = 0
    post_swipe_confirmation_latency_ms: int = 0
    post_swipe_terminal_latency_ms: int = 0
    terminal_state: str = ""
    terminal_error_code: str = ""
    terminal_classification: str = ""
    latency_ms: int = 0
    scheduler_queue_wait_ms: int = 0
    agent_queue_wait_ms: int = 0
    full_observe_resource_wait_ms: int = 0
    classify_resource_wait_ms: int = 0
    foreground_execution_ms: int = 0
    hierarchy_dump_execution_ms: int = 0
    page_parse_execution_ms: int = 0
    page_classify_execution_ms: int = 0
    full_end_to_end_ms: int = 0
    stale: bool = False
    command_used: str = ""
    command_elapsed_ms: int = 0
    command_return_code: int | None = None
    raw_page_before: str = "not_checked"
    raw_page_after: str = "not_checked"
    cancelled: bool = False
    stale_result_rejected: bool = False
    error_message: str = ""
    retry_count: int = 0
    resource_wait_ms: int = 0
    resource_execution_ms: int = 0
    command_future_completed_monotonic: float = 0.0
    command_result_applied_monotonic: float = 0.0
    command_completion_dispatch_delay_ms: int = 0
    future_callback_to_worker_apply_ms: int = 0
    worker_apply_to_post_swipe_submit_ms: int = 0
    future_callback_to_post_swipe_submit_ms: int = 0
    pending_action_observation_suppressed_count: int = 0
    completion_notice_stale_count: int = 0
    completion_notice_duplicate_count: int = 0
    wakeup_sequence: int = 0
    wakeup_lost_count: int = 0
    post_swipe_request_submitted_monotonic: float = 0.0
    post_swipe_agent_acquired_monotonic: float = 0.0
    post_swipe_full_started_monotonic: float = 0.0
    observation_complete_to_worker_apply_ms: int = 0
    worker_apply_to_terminal_ms: int = 0
    agent_pid: int = 0
    session_generation_before: int = 0
    session_generation_after: int = 0
    agent_reused: bool = False
    session_reused: bool = False
    post_swipe_fast_path_used: bool = False
    post_swipe_fast_path_fallback_reason: str = ""
    hierarchy_rpc_ms: int = 0
    hierarchy_xml_receive_ms: int = 0
    hierarchy_local_parse_ms: int = 0
    hierarchy_summary_ms: int = 0
    hierarchy_total_ms: int = 0
    hierarchy_strategy: str = "uncompressed"
    hierarchy_compressed: bool = False
    hierarchy_max_depth: int | None = None
    idle_timeout_applied_ms: int = 0
    strategy_calibration_ms: int = 0
    strategy_baseline_ms: int = 0
    strategy_candidate_ms: int = 0
    strategy_selected: str = "uncompressed"
    strategy_fallback_reason: str = ""
    hierarchy_strategy_diagnostics: dict[str, object] | None = None
    xml_character_count: int = 0
    xml_node_count: int = 0
    full_trigger_reason: str = ""
    is_post_swipe_full: bool = False
    is_periodic_full: bool = False
    is_page_change_full: bool = False
    serial_inflight_count: int = 0
    agent_pool_active: int = 0
    agent_pool_waiting: int = 0
    observation_overlap: bool = False
    strategy_calibration_executed: bool = False
    milliseconds_since_swipe_command: int = 0
    page_transition_window: bool = False
    runtime_log_summary: dict[str, object] | None = None
    page_family: str = "unknown_blocked"
    safe_swipe_supported: bool = False
    confirmation_method: str = ""
    action_binding_method: str = ""
    action_binding_value: str = ""
    before_fingerprint: str = ""
    first_after_fingerprint: str = ""
    stable_after_fingerprint: str = ""
    page_revision_freshness_only: bool = False
    post_swipe_full_count: int = 0
    first_post_swipe_full_ms: int = 0
    stable_recheck_delay_ms: int = 0
    stable_recheck_full_ms: int = 0
    interstitial_confirmation_total_ms: int = 0
    hierarchy_rpc_ms_each: tuple[int, ...] = ()
    fingerprint_local_compute_ms_each: tuple[float, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return asdict(self)
