from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Iterable


def _nearest_rank_ordered(ordered: list[int], ratio: float) -> int:
    if not ordered:
        return 0
    index = math.ceil(len(ordered) * max(0.0, min(1.0, float(ratio)))) - 1
    return ordered[max(0, min(len(ordered) - 1, index))]


def nearest_rank_value(values: Iterable[int | float], ratio: float) -> int:
    return _nearest_rank_ordered(sorted(max(0, int(value)) for value in values), ratio)


def latency_stats(values: Iterable[int | float]) -> dict[str, object]:
    ordered = sorted(max(0, int(value)) for value in values)
    count = len(ordered)
    if not count:
        return {"count": 0, "average": 0, "p50": 0, "p95": 0, "p99": 0, "max": 0, "over_300ms_count": 0, "over_300ms_ratio": 0}
    over = sum(value > 300 for value in ordered)
    return {
        "count": count,
        "average": round(sum(ordered) / count, 2),
        "p50": _nearest_rank_ordered(ordered, .50),
        "p95": _nearest_rank_ordered(ordered, .95),
        "p99": _nearest_rank_ordered(ordered, .99),
        "max": ordered[-1],
        "over_300ms_count": over,
        "over_300ms_ratio": round(over / count, 4),
    }


@dataclass(frozen=True)
class PageObservationResult:
    serial: str
    worker_instance_id: str
    observed_at: str
    elapsed_ms: int
    foreground_known: bool
    foreground_ok: bool
    foreground_package: str | None
    foreground_activity: str | None
    raw_page_type: str
    page_type: str
    confidence: float = 0.0
    classification_confidence: float | None = None
    confidence_source: str = "none"
    stability_eligible: bool = True
    classification_decisive: bool = True
    stable_identity: str = ""
    evidence_summary: str = ""
    ready: bool = False
    timed_out: bool = False
    error_code: str = ""
    error_message: str = ""
    transient: bool = False
    cancelled: bool = False
    result_category: str = "success"
    observation_request_id: str = ""
    observation_generation: int = 0
    age_ms: int = 0
    source: str = "full_observe"
    fresh: bool = True
    observation_mode: str = "BOOTSTRAP"
    scheduler_queue_wait_ms: int = 0
    agent_queue_wait_ms: int = 0
    foreground_resource_wait_ms: int = 0
    quick_probe_resource_wait_ms: int = 0
    full_observe_resource_wait_ms: int = 0
    classify_resource_wait_ms: int = 0
    foreground_execution_ms: int = 0
    quick_probe_execution_ms: int = 0
    dump_execution_ms: int = 0
    classify_execution_ms: int = 0
    end_to_end_ms: int = 0
    hierarchy_dump_execution_ms: int = 0
    page_parse_execution_ms: int = 0
    page_classify_execution_ms: int = 0
    full_end_to_end_ms: int = 0
    quick_signature: str = ""
    quick_signature_changed: bool = False
    quick_timed_out: bool = False
    quick_selector_calls: int = 0
    quick_partial: bool = False
    quick_budget_exhausted: bool = False
    quick_coverage_complete: bool = False
    quick_signature_age_ms: int = 0
    full_classification_age_ms: int = 0
    capacity_limited: bool = False
    capacity_insufficient: bool = False
    video_signature: str = ""
    video_signature_full: str = ""
    video_identity_signature: str = ""
    video_signature_confidence: float = 0.0
    page_policy_allow_dwell: bool = False
    page_policy_allow_scroll: bool = False
    feed_business_summary: dict[str, object] | None = None
    request_submitted_monotonic: float = 0.0
    agent_acquired_monotonic: float = 0.0
    full_started_monotonic: float = 0.0
    observation_completed_monotonic: float = 0.0
    agent_pid: int = 0
    session_generation: int = 0
    agent_reused: bool = False
    session_reused: bool = False
    post_swipe_fast_path_used: bool = False
    post_swipe_fast_path_fallback_reason: str = ""
    hierarchy_compressed: bool = False
    hierarchy_fast_dump_verified: bool = False
    hierarchy_rpc_ms: int = 0
    hierarchy_xml_receive_ms: int = 0
    hierarchy_local_parse_ms: int = 0
    hierarchy_summary_ms: int = 0
    hierarchy_total_ms: int = 0
    hierarchy_strategy: str = "uncompressed"
    hierarchy_max_depth: int | None = None
    idle_timeout_applied_ms: int = 0
    strategy_calibration_ms: int = 0
    strategy_baseline_ms: int = 0
    strategy_candidate_ms: int = 0
    strategy_selected: str = "uncompressed"
    strategy_fallback_reason: str = ""
    hierarchy_strategy_diagnostics: dict[str, object] | None = None
    hierarchy_source: str = "fresh_rpc"
    shared_fresh_request_id: str = ""
    cache_lookup_ms: int = 0
    cache_age_ms: int = 0
    page_revision: int = 0
    action_operation_id: str = ""
    task_generation: int = 0
    connection_generation: int = 0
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
    page_family: str = ""
    page_confidence: float = 0.0
    vertical_feed_container_present: bool = False
    bottom_feed_navigation_present: bool = False
    blocking_overlay_present: bool = False
    editable_field_present: bool = False
    risk_control_present: bool = False
    safe_swipe_supported: bool = False
    allow_dwell: bool = False
    allow_scroll: bool = False
    interaction_scope: str = "none"
    interaction_block_reason: str = "interaction_scope_none"
    safe_back_supported: bool = False
    transition_identity_supported: bool = False
    transition_fingerprint_supported: bool = False
    recovery_action: str = "wait_manual"
    reason: str = ""
    content_structure_fingerprint: str = ""
    content_structure_fingerprint_compute_ms: float = 0.0
    action_binding_method: str = ""
    action_binding_value: str = ""
    live_room_subtype: str = ""
    diagnostic_raw_xml: str = ""
