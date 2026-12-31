from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from device_context import DeviceConfig


PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "configs" / "default.json"
PROFILES_DIR = PROJECT_ROOT / "configs" / "profiles"
DOUYIN_PACKAGE_REGISTRY = {
    "com.ss.android.ugc.aweme": frozenset({"feed_page_automation"}),
    "com.ss.android.ugc.aweme.mobile": frozenset({"feed_page_automation"}),
    "com.ss.android.ugc.aweme.lite": frozenset({"feed_page_automation"}),
    "com.ss.android.ugc.aweme.hubble": frozenset(),
    "com.ss.android.yumme.video": frozenset(),
    "com.ss.android.ugc.live": frozenset(),
    "com.ss.android.ugc.livelite": frozenset(),
}
DEFAULT_DOUYIN_PACKAGE_ALLOWLIST = list(DOUYIN_PACKAGE_REGISTRY)
DOUYIN_PAGE_AUTOMATION_PACKAGES = frozenset(
    package for package, capabilities in DOUYIN_PACKAGE_REGISTRY.items()
    if "feed_page_automation" in capabilities
)
DEFAULT_OVERLAY_PACKAGE_ALLOWLIST = [
    "com.google.android.accessibility.switchaccess",
    "com.android.systemui",
    "com.google.android.inputmethod.latin",
    "com.sohu.inputmethod.sogou",
    "com.baidu.input",
    "com.iflytek.inputmethod",
    "android",
    "com.miui.securitycenter",
    "com.miui.home",
]
DEFAULT_PAGE_SCORING = {
    "global_defaults": {
        "home_feed_threshold": 0.78,
        "home_feed_degraded_threshold": 0.62,
        "live_room_threshold": 0.72,
        "right_action_rail_weight": 0.40,
        "top_nav_weight": 0.20,
        "content_area_weight": 0.20,
        "bottom_tab_weight": 0.05,
        "video_signature_weight": 0.05,
        "foreground_weight": 0.10,
        "feed_skeleton_weight": 0.20,
        "live_preview_threshold": 0.55,
        "true_live_room_threshold": 0.72,
        "secondary_page_confirmed_threshold": 0.75,
        "secondary_page_degraded_threshold": 0.60,
        "secondary_page_ambiguous_threshold": 0.45,
        "resource_id_bonus_max": 0.15,
    },
    "per_device_overrides": {},
}


@dataclass(frozen=True)
class AppConfig:
    adb_path: Path | None
    device_serial: str | None
    devices: list[DeviceConfig]
    run_all_devices: bool
    profile: str | None
    profile_data: dict[str, Any]
    screenshot_dir: Path
    log_dir: Path
    default_timeout_seconds: int
    connect_retry_count: int
    connect_retry_interval_seconds: float
    connect_timeout_seconds: int
    demo_actions_enabled: bool
    demo_click_ratio: tuple[float, float]
    demo_swipe_start_ratio: tuple[float, float]
    demo_swipe_end_ratio: tuple[float, float]
    demo_swipe_duration_seconds: float
    default_system_insets: dict[str, Any]
    douyin_package_allowlist: list[str]
    overlay_package_allowlist: list[str]
    page_scoring: dict[str, Any]
    watcher_mode: str
    max_workers: int
    poll_interval_seconds: float
    non_home_confirm_count: int
    not_douyin_confirm_count: int
    dump_failed_confirm_count: int
    app_state_failed_confirm_count: int
    device_offline_confirm_count: int
    per_device_timeout_seconds: float
    save_xml_mode: str
    app_state_check_interval_seconds: float
    after_new_video_cooldown_seconds: float
    verbose_each_poll: bool
    observation_strategy: str
    manual_step: bool
    debounce_quiet_seconds: float
    max_pending_full_dump_per_device: int
    base_settle_seconds: float
    max_settle_seconds: float
    burst_probe_threshold: int
    max_full_dump_interval_seconds: float
    online_check_interval_seconds: float
    scroll_observe_mode: str
    settle_seconds_after_scroll: float
    per_device_cooldown_seconds: float
    matrix_stagger_seconds: float
    max_concurrent_full_dump: int
    disable_observe_during_scroll: bool
    disable_fast_probe_during_scroll: bool
    full_dump_only_after_scroll: bool
    min_dwell_seconds_for_full_observe: float
    force_observe_every_n_videos: int
    observe_timeout_budget_seconds: float
    skip_observe_when_dwell_too_short: bool
    hard_disconnect_during_scroll: bool
    u2_reconnect_failed_confirm_count: int
    strict_dwell_deadline: bool
    ignore_stale_observe_result: bool
    no_retry_observe_within_dwell: bool
    quiet_logs_during_scroll: bool
    observe_execution_mode: str
    kill_observe_process_on_timeout: bool
    observe_process_join_timeout_seconds: float
    block_scroll_when_observe_process_alive: bool
    observe_start_safety_margin_seconds: float
    allow_legacy_watcher: bool
    scroll_failed_confirm_count: int
    scroll_no_change_confirm_count: int
    scroll_command_timeout_seconds: float
    stop_device_on_scroll_fail: bool
    verify_scroll_by_signature_change: bool
    unsupported_page_confirm_count: int
    transient_page_confirm_count: int
    rolling_timeout_window_size: int
    observe_timeout_rate_high_threshold: float
    auto_parallel_enabled: bool
    max_parallel_devices: int
    app_current_probe_enabled: bool
    feed_scroll_ready_page_types: list[str]
    app_state_fast_path_enabled: bool
    app_state_full_check_every_n_videos: int
    app_state_cache_ttl_seconds: float
    app_state_timeout_seconds: float
    app_state_skip_on_home_feed_all_found: bool
    app_state_force_check_on_abnormal_page: bool
    app_state_unknown_allows_xml_result: bool
    home_feed_preflight_max_attempts: int
    recoverable_verify_count: int
    recoverable_degraded_count: int
    recoverable_attention_count: int
    max_back_attempts_per_recovery: int
    back_delay_min_seconds: float
    back_delay_max_seconds: float
    recovery_verify_delay_min_seconds: float
    recovery_verify_delay_max_seconds: float
    max_recovery_attempts_per_50_rounds: int
    max_recovery_attempts_per_device_session: int
    app_recovery_start_wait_min_seconds: float
    app_recovery_start_wait_max_seconds: float
    app_recovery_max_attempts_per_device_session: int
    loading_or_blank_confirm_count: int
    recovery_action_timeout_seconds: float
    quick_guard_delay_min_seconds: float
    quick_guard_delay_max_seconds: float
    after_scroll_quick_guard_enabled: bool
    after_scroll_quick_guard_delay_min_seconds: float
    after_scroll_quick_guard_delay_max_seconds: float
    after_scroll_quick_guard_timeout_seconds: float
    after_scroll_quick_guard_fail_open: bool
    after_scroll_quick_guard_does_not_consume_full_observe: bool
    force_full_dwell_observe_after_quick_guard_timeout: bool
    force_full_dwell_observe_after_quick_guard_uncertain: bool
    quick_guard_timeout_disable_threshold: int
    quick_guard_disable_rounds_after_timeout: int
    quick_guard_reenable_after_full_observe_success_count: int
    quick_guard_lightweight_mode: bool
    page_judgement_soft_fail_threshold: int
    page_judgement_temporary_quarantine_threshold: int
    page_judgement_soft_cooldown_seconds: float
    temporary_quarantine_auto_release_seconds: float
    temporary_quarantine_auto_release_enabled: bool
    bulk_quarantine_circuit_breaker_enabled: bool
    bulk_quarantine_ratio_threshold: float
    bulk_quarantine_min_total_devices: int
    bulk_quarantine_min_count: int
    page_judgement_retry_count_per_round: int
    page_judgement_retry_delay_seconds: float
    recovery_back_post_delay_min_seconds: float
    recovery_back_post_delay_max_seconds: float
    recovery_resume_cooldown_min_seconds: float
    recovery_resume_cooldown_max_seconds: float
    final_safe_exit_back_post_delay_min_seconds: float
    final_safe_exit_back_post_delay_max_seconds: float
    quick_guard_uncertain_tolerance_enabled: bool
    quick_guard_uncertain_max_continue_count: int
    per_device_jitter_enabled: bool
    per_device_jitter_ratio_min: float
    per_device_jitter_ratio_max: float
    app_start_timeout_seconds: float
    current_task_intent: str
    page_guard_soft_check_enabled: bool
    page_guard_recovery_confirm_count: int
    page_guard_unknown_recovery_enabled: bool
    page_guard_ambiguous_recovery_enabled: bool
    page_guard_degraded_recovery_enabled: bool
    page_guard_log_enabled: bool
    page_guard_live_room_recovery_confirm_count: int
    safe_scroll_enabled: bool
    safe_scroll_x_min_ratio: float
    safe_scroll_x_max_ratio: float
    safe_scroll_start_y_min_ratio: float
    safe_scroll_start_y_max_ratio: float
    safe_scroll_end_y_min_ratio: float
    safe_scroll_end_y_max_ratio: float
    safe_scroll_duration_min_seconds: float
    safe_scroll_duration_max_seconds: float
    feed_task_guard: dict[str, Any]


def _project_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    return path


def _optional_path(value: str | Path | None) -> Path | None:
    if value in (None, ""):
        return None
    return Path(value)


def _value_or_fallback(data: dict[str, Any], key: str, fallback: Any) -> Any:
    value = data.get(key, fallback)
    return fallback if value is None else value


def _ratio_pair(value: Any, fallback: tuple[float, float]) -> tuple[float, float]:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return fallback
    return float(value[0]), float(value[1])


def _device_configs(value: Any) -> list[DeviceConfig]:
    if not isinstance(value, list):
        return []
    configs: list[DeviceConfig] = []
    for item in value:
        if isinstance(item, str) and item.strip():
            configs.append(DeviceConfig(serial=item.strip()))
        elif isinstance(item, dict):
            serial = str(item.get("serial", "")).strip()
            if not serial:
                continue
            enabled = bool(item.get("enabled", True))
            profile = item.get("profile")
            configs.append(DeviceConfig(serial=serial, profile=str(profile) if profile else None, enabled=enabled))
    return configs


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return json.loads(path.read_text(encoding="utf-8-sig"))


def _string_list(value: Any, fallback: list[str]) -> list[str]:
    if not isinstance(value, list):
        return list(fallback)
    items = [str(item).strip() for item in value if str(item).strip()]
    return items or list(fallback)


def _deep_merge_dict(base: dict[str, Any], override: Any) -> dict[str, Any]:
    result = json.loads(json.dumps(base))
    if not isinstance(override, dict):
        return result
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = _deep_merge_dict(result[key], value)
        else:
            result[key] = value
    return result


def _watcher_value(data: dict[str, Any], key: str, fallback: Any) -> Any:
    watcher = data.get("watcher")
    if isinstance(watcher, dict) and key in watcher:
        value = watcher.get(key)
        return fallback if value is None else value
    value = _value_or_fallback(data, key, fallback)
    return fallback if value is None else value


def load_profile_by_name(profile: str | None) -> tuple[str | None, dict[str, Any], bool]:
    if not profile:
        return None, {}, False
    data = _load_json(PROFILES_DIR / f"{profile}.json")
    if data:
        data = dict(data)
        data.setdefault("matched_by", "configured")
    return profile, data, bool(data)


def load_profile_for_resolution(width: int, height: int) -> tuple[str, dict[str, Any], bool]:
    exact_name = f"{int(width)}x{int(height)}"
    exact_data = _load_json(PROFILES_DIR / f"{exact_name}.json")
    if exact_data:
        exact_data = dict(exact_data)
        exact_data["matched_by"] = "exact"
        exact_data["matched_profile"] = exact_name
        return exact_name, exact_data, True

    swapped_name = f"{int(height)}x{int(width)}"
    if swapped_name != exact_name:
        swapped_data = _load_json(PROFILES_DIR / f"{swapped_name}.json")
        if swapped_data:
            swapped_data = dict(swapped_data)
            swapped_data["matched_by"] = "swapped"
            swapped_data["matched_profile"] = swapped_name
            return exact_name, swapped_data, True

    return exact_name, {}, False


def load_config(config_path: str | Path | None = None) -> AppConfig:
    path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
    if not path.is_absolute():
        path = PROJECT_ROOT / path

    data = _load_json(path)
    profile = _value_or_fallback(data, "profile", None)
    _, profile_data, _ = load_profile_by_name(profile)

    return AppConfig(
        adb_path=_optional_path(_value_or_fallback(data, "adb_path", None)),
        device_serial=_value_or_fallback(data, "device_serial", None),
        devices=_device_configs(_value_or_fallback(data, "devices", [])),
        run_all_devices=bool(_value_or_fallback(data, "run_all_devices", False)),
        profile=profile,
        profile_data=profile_data,
        screenshot_dir=_project_path(_value_or_fallback(data, "screenshot_dir", "screenshots")),
        log_dir=_project_path(_value_or_fallback(data, "log_dir", "logs")),
        default_timeout_seconds=int(_value_or_fallback(data, "default_timeout_seconds", 10)),
        connect_retry_count=max(1, int(_value_or_fallback(data, "connect_retry_count", 3))),
        connect_retry_interval_seconds=max(0.0, float(_value_or_fallback(data, "connect_retry_interval_seconds", 2.0))),
        connect_timeout_seconds=max(1, int(_value_or_fallback(data, "connect_timeout_seconds", 20))),
        demo_actions_enabled=bool(_value_or_fallback(data, "demo_actions_enabled", False)),
        demo_click_ratio=_ratio_pair(_value_or_fallback(data, "demo_click_ratio", None), (0.5, 0.5)),
        demo_swipe_start_ratio=_ratio_pair(_value_or_fallback(data, "demo_swipe_start_ratio", None), (0.5, 0.8)),
        demo_swipe_end_ratio=_ratio_pair(_value_or_fallback(data, "demo_swipe_end_ratio", None), (0.5, 0.2)),
        demo_swipe_duration_seconds=float(_value_or_fallback(data, "demo_swipe_duration_seconds", 0.3)),
        default_system_insets=dict(_value_or_fallback(data, "default_system_insets", {})),
        douyin_package_allowlist=list(DEFAULT_DOUYIN_PACKAGE_ALLOWLIST),
        overlay_package_allowlist=_string_list(_value_or_fallback(data, "overlay_package_allowlist", None), DEFAULT_OVERLAY_PACKAGE_ALLOWLIST),
        page_scoring=_deep_merge_dict(DEFAULT_PAGE_SCORING, _value_or_fallback(data, "page_scoring", None)),
        watcher_mode=str(_watcher_value(data, "watcher_mode", "polling") or "polling"),
        max_workers=max(1, int(_watcher_value(data, "max_workers", 4))),
        poll_interval_seconds=max(0.1, float(_watcher_value(data, "poll_interval_seconds", 1.5))),
        non_home_confirm_count=max(1, int(_watcher_value(data, "non_home_confirm_count", 3))),
        not_douyin_confirm_count=max(1, int(_watcher_value(data, "not_douyin_confirm_count", 2))),
        dump_failed_confirm_count=max(1, int(_watcher_value(data, "dump_failed_confirm_count", 3))),
        app_state_failed_confirm_count=max(1, int(_watcher_value(data, "app_state_failed_confirm_count", 2))),
        device_offline_confirm_count=max(1, int(_watcher_value(data, "device_offline_confirm_count", 2))),
        per_device_timeout_seconds=max(1.0, float(_watcher_value(data, "per_device_timeout_seconds", 5))),
        save_xml_mode=str(_watcher_value(data, "save_xml_mode", "event") or "event"),
        app_state_check_interval_seconds=max(0.0, float(_watcher_value(data, "app_state_check_interval_seconds", 3.0))),
        after_new_video_cooldown_seconds=max(0.0, float(_watcher_value(data, "after_new_video_cooldown_seconds", 2.0))),
        verbose_each_poll=bool(_watcher_value(data, "verbose_each_poll", False)),
        observation_strategy=str(_watcher_value(data, "observation_strategy", "production_matrix_scheduler") or "production_matrix_scheduler"),
        manual_step=bool(_watcher_value(data, "manual_step", False)),
        debounce_quiet_seconds=max(0.1, float(_watcher_value(data, "debounce_quiet_seconds", 1.2))),
        max_pending_full_dump_per_device=max(1, int(_watcher_value(data, "max_pending_full_dump_per_device", 1))),
        base_settle_seconds=max(0.1, float(_watcher_value(data, "base_settle_seconds", 1.0))),
        max_settle_seconds=max(0.1, float(_watcher_value(data, "max_settle_seconds", 4.0))),
        burst_probe_threshold=max(1, int(_watcher_value(data, "burst_probe_threshold", 3))),
        max_full_dump_interval_seconds=max(1.0, float(_watcher_value(data, "max_full_dump_interval_seconds", 10.0))),
        online_check_interval_seconds=max(1.0, float(_watcher_value(data, "online_check_interval_seconds", 30.0))),
        scroll_observe_mode=str(_watcher_value(data, "scroll_observe_mode", "observe_after_scroll") or "observe_after_scroll"),
        settle_seconds_after_scroll=max(0.0, float(_watcher_value(data, "settle_seconds_after_scroll", 2.0))),
        per_device_cooldown_seconds=max(0.0, float(_watcher_value(data, "per_device_cooldown_seconds", 1.0))),
        matrix_stagger_seconds=max(0.0, float(_watcher_value(data, "matrix_stagger_seconds", 1.5))),
        max_concurrent_full_dump=max(1, int(_watcher_value(data, "max_concurrent_full_dump", 1))),
        disable_observe_during_scroll=bool(_watcher_value(data, "disable_observe_during_scroll", True)),
        disable_fast_probe_during_scroll=bool(_watcher_value(data, "disable_fast_probe_during_scroll", True)),
        full_dump_only_after_scroll=bool(_watcher_value(data, "full_dump_only_after_scroll", True)),
        min_dwell_seconds_for_full_observe=max(0.0, float(_watcher_value(data, "min_dwell_seconds_for_full_observe", 4.0))),
        force_observe_every_n_videos=max(1, int(_watcher_value(data, "force_observe_every_n_videos", 5))),
        observe_timeout_budget_seconds=max(0.1, float(_watcher_value(data, "observe_timeout_budget_seconds", 3.0))),
        skip_observe_when_dwell_too_short=bool(_watcher_value(data, "skip_observe_when_dwell_too_short", True)),
        hard_disconnect_during_scroll=bool(_watcher_value(data, "hard_disconnect_during_scroll", False)),
        u2_reconnect_failed_confirm_count=max(1, int(_watcher_value(data, "u2_reconnect_failed_confirm_count", 2))),
        strict_dwell_deadline=bool(_watcher_value(data, "strict_dwell_deadline", True)),
        ignore_stale_observe_result=bool(_watcher_value(data, "ignore_stale_observe_result", True)),
        no_retry_observe_within_dwell=bool(_watcher_value(data, "no_retry_observe_within_dwell", True)),
        quiet_logs_during_scroll=bool(_watcher_value(data, "quiet_logs_during_scroll", True)),
        observe_execution_mode=str(_watcher_value(data, "observe_execution_mode", "process_isolated") or "process_isolated"),
        kill_observe_process_on_timeout=bool(_watcher_value(data, "kill_observe_process_on_timeout", True)),
        observe_process_join_timeout_seconds=max(0.0, float(_watcher_value(data, "observe_process_join_timeout_seconds", 1.0))),
        block_scroll_when_observe_process_alive=bool(_watcher_value(data, "block_scroll_when_observe_process_alive", True)),
        observe_start_safety_margin_seconds=max(0.0, float(_watcher_value(data, "observe_start_safety_margin_seconds", 0.5))),
        allow_legacy_watcher=bool(_watcher_value(data, "allow_legacy_watcher", False)),
        scroll_failed_confirm_count=max(1, int(_watcher_value(data, "scroll_failed_confirm_count", 3))),
        scroll_no_change_confirm_count=max(1, int(_watcher_value(data, "scroll_no_change_confirm_count", 3))),
        scroll_command_timeout_seconds=max(0.1, float(_watcher_value(data, "scroll_command_timeout_seconds", 5.0))),
        stop_device_on_scroll_fail=bool(_watcher_value(data, "stop_device_on_scroll_fail", True)),
        verify_scroll_by_signature_change=bool(_watcher_value(data, "verify_scroll_by_signature_change", True)),
        unsupported_page_confirm_count=max(1, int(_watcher_value(data, "unsupported_page_confirm_count", 3))),
        transient_page_confirm_count=max(1, int(_watcher_value(data, "transient_page_confirm_count", 3))),
        rolling_timeout_window_size=max(1, int(_watcher_value(data, "rolling_timeout_window_size", 50))),
        observe_timeout_rate_high_threshold=max(0.0, float(_watcher_value(data, "observe_timeout_rate_high_threshold", 0.01))),
        auto_parallel_enabled=bool(_watcher_value(data, "auto_parallel_enabled", True)),
        max_parallel_devices=max(0, int(_watcher_value(data, "max_parallel_devices", 0))),
        app_current_probe_enabled=bool(_watcher_value(data, "app_current_probe_enabled", False)),
        feed_scroll_ready_page_types=_string_list(_watcher_value(data, "feed_scroll_ready_page_types", []), []),
        app_state_fast_path_enabled=bool(_watcher_value(data, "app_state_fast_path_enabled", True)),
        app_state_full_check_every_n_videos=max(1, int(_watcher_value(data, "app_state_full_check_every_n_videos", 10))),
        app_state_cache_ttl_seconds=max(0.0, float(_watcher_value(data, "app_state_cache_ttl_seconds", 30.0))),
        app_state_timeout_seconds=max(0.1, float(_watcher_value(data, "app_state_timeout_seconds", 1.2))),
        app_state_skip_on_home_feed_all_found=bool(_watcher_value(data, "app_state_skip_on_home_feed_all_found", True)),
        app_state_force_check_on_abnormal_page=bool(_watcher_value(data, "app_state_force_check_on_abnormal_page", True)),
        app_state_unknown_allows_xml_result=bool(_watcher_value(data, "app_state_unknown_allows_xml_result", True)),
        home_feed_preflight_max_attempts=max(0, int(_watcher_value(data, "home_feed_preflight_max_attempts", 10))),
        recoverable_verify_count=max(1, int(_watcher_value(data, "recoverable_verify_count", 3))),
        recoverable_degraded_count=max(1, int(_watcher_value(data, "recoverable_degraded_count", 5))),
        recoverable_attention_count=max(1, int(_watcher_value(data, "recoverable_attention_count", 10))),
        max_back_attempts_per_recovery=max(1, int(_watcher_value(data, "max_back_attempts_per_recovery", 3))),
        back_delay_min_seconds=max(0.0, float(_watcher_value(data, "back_delay_min_seconds", 0.4))),
        back_delay_max_seconds=max(0.0, float(_watcher_value(data, "back_delay_max_seconds", 0.9))),
        recovery_verify_delay_min_seconds=max(0.0, float(_watcher_value(data, "recovery_verify_delay_min_seconds", 0.8))),
        recovery_verify_delay_max_seconds=max(0.0, float(_watcher_value(data, "recovery_verify_delay_max_seconds", 1.5))),
        max_recovery_attempts_per_50_rounds=max(1, int(_watcher_value(data, "max_recovery_attempts_per_50_rounds", 5))),
        max_recovery_attempts_per_device_session=max(1, int(_watcher_value(data, "max_recovery_attempts_per_device_session", 20))),
        app_recovery_start_wait_min_seconds=max(0.0, float(_watcher_value(data, "app_recovery_start_wait_min_seconds", 4.0))),
        app_recovery_start_wait_max_seconds=max(0.0, float(_watcher_value(data, "app_recovery_start_wait_max_seconds", 8.0))),
        app_recovery_max_attempts_per_device_session=max(1, int(_watcher_value(data, "app_recovery_max_attempts_per_device_session", 3))),
        loading_or_blank_confirm_count=max(1, int(_watcher_value(data, "loading_or_blank_confirm_count", 3))),
        recovery_action_timeout_seconds=max(0.1, float(_watcher_value(data, "recovery_action_timeout_seconds", 3.0))),
        quick_guard_delay_min_seconds=max(0.0, float(_watcher_value(data, "quick_guard_delay_min_seconds", 0.5))),
        quick_guard_delay_max_seconds=max(0.0, float(_watcher_value(data, "quick_guard_delay_max_seconds", 1.0))),
        after_scroll_quick_guard_enabled=bool(_watcher_value(data, "after_scroll_quick_guard_enabled", False)),
        after_scroll_quick_guard_delay_min_seconds=max(0.0, float(_watcher_value(data, "after_scroll_quick_guard_delay_min_seconds", 0.5))),
        after_scroll_quick_guard_delay_max_seconds=max(0.0, float(_watcher_value(data, "after_scroll_quick_guard_delay_max_seconds", 1.0))),
        after_scroll_quick_guard_timeout_seconds=max(0.1, float(_watcher_value(data, "after_scroll_quick_guard_timeout_seconds", 1.5))),
        after_scroll_quick_guard_fail_open=bool(_watcher_value(data, "after_scroll_quick_guard_fail_open", True)),
        after_scroll_quick_guard_does_not_consume_full_observe=bool(_watcher_value(data, "after_scroll_quick_guard_does_not_consume_full_observe", True)),
        force_full_dwell_observe_after_quick_guard_timeout=bool(_watcher_value(data, "force_full_dwell_observe_after_quick_guard_timeout", True)),
        force_full_dwell_observe_after_quick_guard_uncertain=bool(_watcher_value(data, "force_full_dwell_observe_after_quick_guard_uncertain", True)),
        quick_guard_timeout_disable_threshold=max(1, int(_watcher_value(data, "quick_guard_timeout_disable_threshold", 2))),
        quick_guard_disable_rounds_after_timeout=max(0, int(_watcher_value(data, "quick_guard_disable_rounds_after_timeout", 5))),
        quick_guard_reenable_after_full_observe_success_count=max(1, int(_watcher_value(data, "quick_guard_reenable_after_full_observe_success_count", 2))),
        quick_guard_lightweight_mode=bool(_watcher_value(data, "quick_guard_lightweight_mode", True)),
        page_judgement_soft_fail_threshold=max(1, int(_watcher_value(data, "page_judgement_soft_fail_threshold", 3))),
        page_judgement_temporary_quarantine_threshold=max(1, int(_watcher_value(data, "page_judgement_temporary_quarantine_threshold", 8))),
        page_judgement_soft_cooldown_seconds=max(0.0, float(_watcher_value(data, "page_judgement_soft_cooldown_seconds", 60.0))),
        temporary_quarantine_auto_release_seconds=max(0.0, float(_watcher_value(data, "temporary_quarantine_auto_release_seconds", 600.0))),
        temporary_quarantine_auto_release_enabled=bool(_watcher_value(data, "temporary_quarantine_auto_release_enabled", True)),
        bulk_quarantine_circuit_breaker_enabled=bool(_watcher_value(data, "bulk_quarantine_circuit_breaker_enabled", True)),
        bulk_quarantine_ratio_threshold=max(0.0, min(1.0, float(_watcher_value(data, "bulk_quarantine_ratio_threshold", 0.20)))),
        bulk_quarantine_min_total_devices=max(1, int(_watcher_value(data, "bulk_quarantine_min_total_devices", 6))),
        bulk_quarantine_min_count=max(1, int(_watcher_value(data, "bulk_quarantine_min_count", 2))),
        page_judgement_retry_count_per_round=max(0, int(_watcher_value(data, "page_judgement_retry_count_per_round", 2))),
        page_judgement_retry_delay_seconds=max(0.0, float(_watcher_value(data, "page_judgement_retry_delay_seconds", 2.0))),
        recovery_back_post_delay_min_seconds=max(0.0, float(_watcher_value(data, "recovery_back_post_delay_min_seconds", 0.12))),
        recovery_back_post_delay_max_seconds=max(0.0, float(_watcher_value(data, "recovery_back_post_delay_max_seconds", 0.65))),
        recovery_resume_cooldown_min_seconds=max(0.0, float(_watcher_value(data, "recovery_resume_cooldown_min_seconds", 0.8))),
        recovery_resume_cooldown_max_seconds=max(0.0, float(_watcher_value(data, "recovery_resume_cooldown_max_seconds", 2.5))),
        final_safe_exit_back_post_delay_min_seconds=max(0.0, float(_watcher_value(data, "final_safe_exit_back_post_delay_min_seconds", 0.12))),
        final_safe_exit_back_post_delay_max_seconds=max(0.0, float(_watcher_value(data, "final_safe_exit_back_post_delay_max_seconds", 0.65))),
        quick_guard_uncertain_tolerance_enabled=bool(_watcher_value(data, "quick_guard_uncertain_tolerance_enabled", True)),
        quick_guard_uncertain_max_continue_count=max(0, int(_watcher_value(data, "quick_guard_uncertain_max_continue_count", 3))),
        per_device_jitter_enabled=bool(_watcher_value(data, "per_device_jitter_enabled", True)),
        per_device_jitter_ratio_min=max(0.0, float(_watcher_value(data, "per_device_jitter_ratio_min", 0.90))),
        per_device_jitter_ratio_max=max(0.0, float(_watcher_value(data, "per_device_jitter_ratio_max", 1.10))),
        app_start_timeout_seconds=max(0.1, float(_watcher_value(data, "app_start_timeout_seconds", 5.0))),
        current_task_intent=str(_watcher_value(data, "current_task_intent", "feed_scroll") or "feed_scroll"),
        page_guard_soft_check_enabled=bool(_watcher_value(data, "page_guard_soft_check_enabled", True)),
        page_guard_recovery_confirm_count=max(2, int(_watcher_value(data, "page_guard_recovery_confirm_count", 2))),
        page_guard_unknown_recovery_enabled=bool(_watcher_value(data, "page_guard_unknown_recovery_enabled", False)),
        page_guard_ambiguous_recovery_enabled=bool(_watcher_value(data, "page_guard_ambiguous_recovery_enabled", False)),
        page_guard_degraded_recovery_enabled=bool(_watcher_value(data, "page_guard_degraded_recovery_enabled", False)),
        page_guard_log_enabled=bool(_watcher_value(data, "page_guard_log_enabled", True)),
        page_guard_live_room_recovery_confirm_count=max(2, int(_watcher_value(data, "page_guard_live_room_recovery_confirm_count", 2))),
        safe_scroll_enabled=bool(_watcher_value(data, "safe_scroll_enabled", True)),
        safe_scroll_x_min_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_x_min_ratio", 0.45)))),
        safe_scroll_x_max_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_x_max_ratio", 0.55)))),
        safe_scroll_start_y_min_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_start_y_min_ratio", 0.75)))),
        safe_scroll_start_y_max_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_start_y_max_ratio", 0.82)))),
        safe_scroll_end_y_min_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_end_y_min_ratio", 0.22)))),
        safe_scroll_end_y_max_ratio=max(0.0, min(1.0, float(_watcher_value(data, "safe_scroll_end_y_max_ratio", 0.32)))),
        safe_scroll_duration_min_seconds=max(0.0, float(_watcher_value(data, "safe_scroll_duration_min_seconds", 0.45))),
        safe_scroll_duration_max_seconds=max(0.0, float(_watcher_value(data, "safe_scroll_duration_max_seconds", 0.65))),
        feed_task_guard=dict(_value_or_fallback(data, "feed_task_guard", {}) or {}),
    )


def ensure_runtime_dirs(config: AppConfig) -> None:
    config.log_dir.mkdir(parents=True, exist_ok=True)
    config.screenshot_dir.mkdir(parents=True, exist_ok=True)
