from __future__ import annotations

import multiprocessing
from collections import OrderedDict, deque
from datetime import datetime, timedelta, timezone
import os
import threading
import time
from typing import Any, Callable

from config import DEFAULT_DOUYIN_PACKAGE_ALLOWLIST
from controller.page_observation_result import nearest_rank_value


class SessionLRU:
    def __init__(self, limit: int = 32, ttl: float = 300.0) -> None:
        self.limit, self.ttl = max(1, int(limit)), max(1.0, float(ttl)); self.items: OrderedDict[str, dict[str, object]] = OrderedDict(); self.generations: dict[str, int] = {}

    def configure(self, limit: int, ttl: float) -> None:
        self.limit, self.ttl = max(1, int(limit)), max(1.0, float(ttl)); self.prune()

    def prune(self, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        for key in [key for key, value in self.items.items() if current - float(value["last_used_at"]) >= self.ttl]: self.items.pop(key, None)
        while len(self.items) > self.limit: self.items.popitem(last=False)

    def get(self, serial: str, instance_id: str, now: float | None = None) -> dict[str, object] | None:
        current = time.monotonic() if now is None else now; self.prune(current); value = self.items.get(serial)
        if value is None or value["worker_instance_id"] != instance_id: self.items.pop(serial, None); return None
        value["last_used_at"] = current; self.items.move_to_end(serial); return value

    def put(self, serial: str, instance_id: str, device: object, now: float | None = None) -> None:
        current = time.monotonic() if now is None else now
        previous = self.items.get(serial)
        if previous is not None and previous.get("worker_instance_id") == instance_id and previous.get("device") is device:
            previous["last_used_at"] = current; self.items.move_to_end(serial); self.prune(current); return
        generation = self.generations.get(serial, 0) + 1; self.generations[serial] = generation
        self.items[serial] = {"worker_instance_id": instance_id, "device": device, "created_at": current, "last_used_at": current, "failure_count": 0, "session_generation": generation}
        self.items.move_to_end(serial); self.prune(current)

    def forget(self, serial: str, instance_id: str | None = None) -> None:
        value = self.items.get(serial)
        if value is not None and (instance_id is None or value.get("worker_instance_id") == instance_id):
            self.items.pop(serial, None)
    def __len__(self) -> int: return len(self.items)


def foreground_probe_once(serial: str, config: Any, device: object | None, full_verify: bool, getter: Callable[..., Any], *, fatal_u2_timeout: bool = False) -> tuple[Any, dict[str, int]]:
    """Choose one ADB path, or cached-u2 fast path followed by one ADB verify."""
    u2_fast = adb_full = duplicate_prevented = u2_failure = 0
    if device is not None and not full_verify and bool(getattr(config, "app_current_probe_enabled", False)):
        u2_fast = 1; state = getter(serial, config, device, fallback_to_adb=False, fatal_app_current_timeout=fatal_u2_timeout)
        u2_failure = int(str(getattr(state, "command_status", "")) == "u2_app_current_failed")
        if not state.is_foreground_known:
            adb_full = 1; state = getter(serial, config, None)
    else:
        adb_full = 1; state = getter(serial, config, None)
        duplicate_prevented = int(device is None and not state.is_foreground_known)
    return state, {"foreground_u2_fast_count": u2_fast, "foreground_adb_full_count": adb_full, "foreground_duplicate_prevented_count": duplicate_prevented, "u2_app_current_failure_count": u2_failure}


def observation_agent_main(connection: Any) -> None:
    """Persistent spawn target; sessions live only inside this read-only process."""
    startup_started = time.monotonic(); import_started = time.monotonic()
    try:
        from app_state import AppCurrentProbeTimeout, AppForegroundState, get_foreground_app_state
        from feed_observer import _connect_device, action_fast_observation_safety, evaluate_action_hierarchy_candidate, observe_home_feed_once
        from controller.page_observation_adapter import _compact_result
    except BaseException as exc:
        try:
            connection.send({"type": "agent_error", "failure_stage": "agent_import", "error_type": type(exc).__name__, "error_message": str(exc)[:400], "serial": "", "request_id": ""})
        except (EOFError, BrokenPipeError, OSError):
            pass
        connection.close()
        return

    import_elapsed_ms = int((time.monotonic() - import_started) * 1000)
    sessions = SessionLRU(); serial = request_id = ""; stage = "request_wait"
    try:
        connection.send({"type": "agent_ready", "process_pid": os.getpid(), "startup_elapsed_ms": int((time.monotonic() - startup_started) * 1000), "import_elapsed_ms": import_elapsed_ms, "protocol_version": 4})
        while True:
            request = connection.recv()
            if not isinstance(request, dict):
                continue
            if request.get("type") == "shutdown":
                return
            if request.get("type") == "forget":
                sessions.forget(str(request.get("serial") or ""), str(request.get("worker_instance_id") or "") or None)
                continue
            if request.get("type") != "observe":
                continue
            serial, instance_id, config = str(request["serial"]), str(request["worker_instance_id"]), request["config"]
            request_id = str(request.get("request_id") or ""); started = time.monotonic(); connected = 0
            cached = device = None; session_cached = session_cache_hit = session_invalidated = reconnect_after_invalidation = False
            try:
                now = time.monotonic(); sessions.configure(int(request.get("max_sessions_per_agent") or 32), float(request.get("session_idle_ttl_seconds") or 300))
                cached = sessions.get(serial, instance_id, now); device = cached["device"] if cached is not None else None; session_cached = session_cache_hit = cached is not None
                full_verify = bool(request.get("full_verify")); stage = "foreground"
                foreground_started = time.monotonic()
                identity = {"serial": serial, "request_id": request_id, "observation_request_id": request_id, "worker_instance_id": instance_id, "generation": int(request.get("generation") or 0)}
                connection.send({"type": "foreground_started", **identity, "process_pid": os.getpid(), "started_monotonic": foreground_started})
                evidence = request.get("foreground_evidence") or {}
                evidence_age = float(evidence.get("age_seconds") or 999.0) if isinstance(evidence, dict) else 999.0
                strategy = dict((cached or {}).get("hierarchy_strategy") or {})
                strategy_current = bool(cached and strategy and int(strategy.get("session_generation") or 0) == int(cached.get("session_generation") or 0))
                fast_dump_verified = bool(strategy_current and strategy.get("parity_verified") and not strategy.get("degraded"))
                reuse_foreground = bool(
                    request.get("action_post_swipe") and request.get("action_operation_id")
                    and request.get("reuse_foreground_evidence") and session_cached and device is not None
                    and fast_dump_verified and isinstance(evidence, dict)
                    and evidence.get("known") and evidence.get("ok")
                    and str(evidence.get("package") or "") in DEFAULT_DOUYIN_PACKAGE_ALLOWLIST
                    and evidence_age <= 2.0
                )
                if reuse_foreground:
                    state = AppForegroundState(serial, str(evidence.get("package") or "") or None, str(evidence.get("activity") or "") or None, True, True, str(evidence.get("package") or "") or None, "action_pre_swipe_full", "", None, "douyin", "ok")
                    foreground_counts = {"foreground_u2_fast_count": 0, "foreground_adb_full_count": 0, "foreground_duplicate_prevented_count": 1, "u2_app_current_failure_count": 0}
                else:
                    state, foreground_counts = foreground_probe_once(serial, config, device, full_verify, get_foreground_app_state, fatal_u2_timeout=True)
                u2_fast = foreground_counts["foreground_u2_fast_count"]; adb_full = foreground_counts["foreground_adb_full_count"]; duplicate_prevented = foreground_counts["foreground_duplicate_prevented_count"]
                if foreground_counts["u2_app_current_failure_count"]:
                    sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = reconnect_after_invalidation = True
                foreground_elapsed = int((time.monotonic() - foreground_started) * 1000)
                command_status = str(getattr(state, "command_status", "") or "")
                connection.send({"type": "foreground_complete", **identity, "foreground_known": bool(state.is_foreground_known), "foreground_ok": bool(state.is_douyin_foreground), "package": state.package_name, "activity": state.activity_name, "foreground_kind": str(getattr(state, "foreground_kind", "unknown") or "unknown"), "command_status": command_status, "foreground_evidence_reused": reuse_foreground, "session_cached": session_cached, "session_cache_hit": session_cache_hit, "session_invalidated": session_invalidated, "session_connect_required": not session_cached, "session_failure_stage": "foreground" if session_invalidated else "", "session_error_type": "U2AppCurrentFailure" if session_invalidated else "", "session_error_message": str(state.error or "")[:400] if session_invalidated else "", "evidence": str(state.error or "")[:400], "metrics": {"u2_connect_count": 0, "u2_app_current_failure_count": int(session_invalidated), "foreground_fast_probe_count": u2_fast, "foreground_full_verify_count": adb_full, "foreground_u2_fast_count": u2_fast, "foreground_adb_full_count": adb_full, "foreground_duplicate_prevented_count": duplicate_prevented, "foreground_evidence_reuse_count": int(reuse_foreground), "foreground_unknown_count": int(not state.is_foreground_known), "foreground_known_count": int(state.is_foreground_known), "foreground_douyin_count": int(state.is_douyin_foreground), "foreground_not_douyin_count": int(state.is_foreground_known and not state.is_douyin_foreground), "foreground_execution_ms": foreground_elapsed, "session_cache_hit_count": int(session_cache_hit), "session_cache_miss_count": int(not session_cache_hit), "u2_session_invalidated_count": int(session_invalidated), "stale_session_prevented_count": int(session_invalidated), "session_count": len(sessions)}})
                command = connection.recv()
                if not isinstance(command, dict) or command.get("type") not in {"run_quick_probe", "continue_observation"}:
                    continue
                if command.get("type") == "run_quick_probe":
                    if not session_cached or device is None:
                        connection.send({"type": "quick_probe_unavailable", **identity, "reason": "session_missing", "metrics": {"quick_probe_unavailable_no_session_count": 1, "session_count": len(sessions)}})
                        command = connection.recv()
                    else:
                        from controller.quick_page_probe import quick_page_probe
                        stage = "quick_probe"; quick_started = time.monotonic()
                        quick_budget_ms = max(1, int(command.get("quick_probe_budget_ms") or 800))
                        requested_deadline = float(command.get("quick_probe_deadline_monotonic") or 0.0)
                        quick_deadline = requested_deadline if requested_deadline > quick_started else quick_started + quick_budget_ms / 1000.0
                        connection.send({
                            "type": "quick_probe_started", **identity,
                            "process_pid": os.getpid(),
                            "started_monotonic": quick_started,
                            "deadline_monotonic": quick_deadline,
                            "quick_probe_budget_ms": quick_budget_ms,
                        })

                        def report_quick_stage(event: str, details: dict[str, object]) -> None:
                            connection.send({
                                "type": "quick_probe_stage",
                                **identity,
                                "process_pid": os.getpid(),
                                "stage": event,
                                **details,
                            })

                        selector_roles = command.get("selector_roles")
                        valid_selector_plan = (
                            isinstance(selector_roles, (list, tuple))
                            and len(selector_roles) == 1
                            and selector_roles[0] in {"page", "risk"}
                        )
                        quick = quick_page_probe(
                            device,
                            str(command.get("previous_quick_signature") or ""),
                            str(command.get("last_page_family") or ""),
                            str(command.get("stable_identity") or ""),
                            str(command.get("risk_sentinel") or "captcha"),
                            stage_callback=report_quick_stage,
                            selector_roles=tuple(selector_roles),
                            deadline_monotonic=quick_deadline,
                            minimum_selector_budget_ms=max(0, int(command.get("minimum_selector_budget_ms") or 0)),
                        ) if valid_selector_plan else None
                        if getattr(quick, "session_invalidated", False):
                            sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = reconnect_after_invalidation = True
                            connection.send({"type": "quick_probe_unavailable", **identity, "reason": "selector_exception", "session_cached": False, "session_invalidated": True, "session_failure_stage": "quick_probe", "session_error_type": str(getattr(quick, "error_type", "SelectorError")), "session_error_message": str(getattr(quick, "error_message", ""))[:400], "metrics": {"u2_connect_count": 0, "quick_probe_count": 1, "quick_probe_execution_ms": int(getattr(quick, "elapsed_ms", 0)), "quick_selector_calls": int(getattr(quick, "selector_calls", 0)), "u2_session_invalidated_count": 1, "stale_session_prevented_count": 1, "session_count": len(sessions)}})
                        else:
                            quick_partial = not valid_selector_plan or bool(getattr(quick, "partial", False))
                            quick_budget_exhausted = bool(getattr(quick, "budget_exhausted", False))
                            connection.send({
                                "type": "quick_probe_complete", **identity,
                                "completed_monotonic": time.monotonic(),
                                "quick_signature": getattr(quick, "signature", ""),
                                "quick_signature_changed": bool(getattr(quick, "changed", False)),
                                "quick_probe_uncertain": bool(getattr(quick, "uncertain", True)),
                                "quick_risk_hint": bool(getattr(quick, "risk_hint", False)),
                                "risk_sentinel": getattr(quick, "risk_sentinel", str(command.get("risk_sentinel") or "captcha")),
                                "quick_probe_status": "invalid_selector_plan" if not valid_selector_plan else str(getattr(quick, "status", "complete")),
                                "quick_probe_budget_ms": int(getattr(quick, "budget_ms", quick_budget_ms)),
                                "quick_probe_total_elapsed_ms": int(getattr(quick, "elapsed_ms", 0)),
                                "quick_probe_partial": quick_partial,
                                "quick_probe_budget_exhausted": quick_budget_exhausted,
                                "quick_probe_coverage_complete": bool(getattr(quick, "coverage_complete", False)),
                                "quick_probe_page_attempted": bool(getattr(quick, "page_attempted", False)),
                                "quick_probe_page_completed": bool(getattr(quick, "page_completed", False)),
                                "quick_probe_page_result": getattr(quick, "page_result", None),
                                "quick_probe_page_duration_ms": int(getattr(quick, "page_duration_ms", 0)),
                                "quick_probe_remaining_before_page_ms": int(getattr(quick, "remaining_before_page_ms", 0)),
                                "quick_probe_risk_attempted": bool(getattr(quick, "risk_attempted", False)),
                                "quick_probe_risk_completed": bool(getattr(quick, "risk_completed", False)),
                                "quick_probe_risk_result": getattr(quick, "risk_result", None),
                                "quick_probe_risk_duration_ms": int(getattr(quick, "risk_duration_ms", 0)),
                                "quick_probe_remaining_before_risk_ms": int(getattr(quick, "remaining_before_risk_ms", 0)),
                                "quick_probe_skipped_selector_role": str(getattr(quick, "skipped_selector_role", "")),
                                "quick_probe_skipped_selector_name": str(getattr(quick, "skipped_selector_name", "")),
                                "quick_probe_skip_reason": "invalid_selector_roles" if not valid_selector_plan else str(getattr(quick, "skip_reason", "")),
                                "metrics": {
                                    "u2_connect_count": 0,
                                    "quick_probe_attempt_count": 1,
                                    "quick_probe_count": int(not quick_partial and not quick_budget_exhausted),
                                    "quick_probe_partial_count": int(quick_partial),
                                    "quick_probe_budget_exhausted_count": int(quick_budget_exhausted),
                                    "quick_probe_execution_ms": int(getattr(quick, "elapsed_ms", 0)),
                                    "quick_selector_calls": int(getattr(quick, "selector_calls", 0)),
                                    "session_count": len(sessions),
                                },
                            })
                        command = connection.recv()
                if not isinstance(command, dict) or command.get("type") != "continue_observation":
                    continue
                if not session_cached or device is None:
                    stage = "session_connect"; connect_started = time.monotonic()
                    connection.send({"type": "session_connect_started", **identity, "process_pid": os.getpid(), "started_monotonic": connect_started})
                    try:
                        device = _connect_device(serial, config); connected = 1
                    except BaseException as exc:
                        cached = device = None; session_cached = session_cache_hit = False
                        connection.send({"type": "session_connect_complete", **identity, "success": False, "elapsed_ms": int((time.monotonic() - connect_started) * 1000), "session_cached": False, "session_invalidated": session_invalidated, "reconnect_after_invalidation": reconnect_after_invalidation, "session_failure_stage": "session_connect", "session_error_type": type(exc).__name__, "session_error_message": str(exc)[:400], "metrics": {"session_reconnect_after_invalidation_count": int(reconnect_after_invalidation), "session_reconnect_failure_count": int(reconnect_after_invalidation), "session_count": len(sessions)}})
                        raise
                    connect_elapsed = int((time.monotonic() - connect_started) * 1000)
                    session_cached = device is not None
                    connection.send({"type": "session_connect_complete", **identity, "success": session_cached, "elapsed_ms": connect_elapsed, "session_cached": session_cached, "session_invalidated": not session_cached, "reconnect_after_invalidation": reconnect_after_invalidation, "metrics": {"session_reconnect_after_invalidation_count": int(reconnect_after_invalidation), "session_reconnect_success_count": int(reconnect_after_invalidation and session_cached), "session_reconnect_failure_count": int(reconnect_after_invalidation and not session_cached), "session_count": len(sessions)}})
                    if device is None:
                        connection.send({"type": "agent_error", **identity, "failure_scope": "serial", "failure_stage": "session_connect", "error_type": "ConnectionError", "error_message": "uiautomator2 connect returned no session"})
                        continue
                    sessions.put(serial, instance_id, device, time.monotonic()); cached = sessions.get(serial, instance_id); session_invalidated = False
                    command = connection.recv()
                    if not isinstance(command, dict) or command.get("type") != "continue_observation":
                        continue
                stage = "full_observe"; full_started = time.monotonic()
                connection.send({"type": "full_observe_started", **identity, "process_pid": os.getpid(), "stage": "full_observe", "started_monotonic": full_started})

                def report_stage(event: str, details: dict[str, object]) -> None:
                    nonlocal stage
                    stage = event.removesuffix("_started").removesuffix("_complete")
                    connection.send({"type": event, **identity, "process_pid": os.getpid(), "stage": stage, **details})

                selected_strategy = dict(strategy) if reuse_foreground and fast_dump_verified else {}
                use_compressed = bool(selected_strategy.get("compressed"))
                use_max_depth = selected_strategy.get("max_depth") if selected_strategy else None
                strategy_name = str(selected_strategy.get("strategy_name") or ("compressed" if use_compressed else "uncompressed"))
                fallback_reason = ""
                fallback_session_invalidated = False
                result = observe_home_feed_once(serial, config, device=device, check_online=False, app_state_hint=state, stage_callback=report_stage, reuse_fresh_app_state_hint=True, hierarchy_compressed=use_compressed, hierarchy_max_depth=use_max_depth, hierarchy_strategy=strategy_name)
                if (
                    reuse_foreground
                    and selected_strategy
                    and selected_strategy.get("strategy_name") != "uncompressed"
                ):
                    safe, fallback_reason = action_fast_observation_safety(result)
                    post_dump_ms = int(round(float(getattr(result, "dump_elapsed_seconds", 0) or 0) * 1000))
                    baseline_ms = int(selected_strategy.get("baseline_dump_ms") or 0)
                    candidate_ms = int(selected_strategy.get("candidate_dump_ms") or 0)
                    runtime_regressed = bool(
                        selected_strategy.get("strategy_name") != "uncompressed"
                        and post_dump_ms > max(int(baseline_ms * 1.25), candidate_ms * 2)
                    )
                    if runtime_regressed:
                        safe = False; fallback_reason = "strategy_runtime_regression"
                    if not safe:
                        session_entry = sessions.get(serial, instance_id)
                        if session_entry is not None:
                            degraded = dict(selected_strategy); degraded.update(degraded=True, degraded_strategy=selected_strategy.get("strategy_name"), degraded_reason=fallback_reason, strategy_name="uncompressed", compressed=False, max_depth=None, speed_verified=False, selected_reason="runtime_fallback", rejected_reason=fallback_reason)
                            session_entry["hierarchy_strategy"] = degraded
                        fallback_started = time.monotonic()
                        state, fallback_counts = foreground_probe_once(serial, config, device, False, get_foreground_app_state, fatal_u2_timeout=True)
                        foreground_elapsed += int((time.monotonic() - fallback_started) * 1000)
                        for key, value in fallback_counts.items(): foreground_counts[key] = foreground_counts.get(key, 0) + value
                        fallback_session_invalidated = bool(fallback_counts.get("u2_app_current_failure_count"))
                        if state.is_foreground_known and state.is_douyin_foreground:
                            result = observe_home_feed_once(serial, config, device=device, check_online=False, app_state_hint=state, stage_callback=report_stage, reuse_fresh_app_state_hint=True, hierarchy_compressed=False, hierarchy_strategy="uncompressed_fallback")
                        use_compressed = False
                if str(getattr(result, "timeout_stage", "") or "") == "hierarchy_dump":
                    sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = True
                    connection.send({"type": "agent_error", **identity, "failure_scope": "agent", "failure_stage": "hierarchy_dump", "error_type": "TimeoutError", "error_message": str(getattr(result, "message", "hierarchy dump timeout"))[:400], "timeout_seconds": float(getattr(config, "per_device_timeout_seconds", 0) or 0), "process_pid": os.getpid(), "session_cached": False, "session_invalidated": True, "metrics": {"u2_session_invalidated_count": 1, "stale_session_prevented_count": 1, "hierarchy_dump_timeout_count": 1, "session_count": len(sessions)}})
                    return
                full_session_invalidated = fallback_session_invalidated or (getattr(result, "stop_reason", "") == "dump_failed" and any(marker in str(getattr(result, "message", "")).lower() for marker in ("dump_hierarchy", "uiautomator2", "rpc")))
                if full_session_invalidated:
                    sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = True
                else:
                    sessions.put(serial, instance_id, device, time.monotonic()); session_cached = True; session_invalidated = False
                session_entry = sessions.get(serial, instance_id)
                strategy = dict((session_entry or {}).get("hierarchy_strategy") or {})
                strategy_calibration_ms = 0
                if not full_session_invalidated and not strategy:
                    baseline_ms = int(round(float(getattr(result, "dump_elapsed_seconds", 0) or 0) * 1000))
                    try:
                        reference_safe, reference_reason = action_fast_observation_safety(result)
                    except Exception as exc:
                        reference_safe, reference_reason = False, f"baseline_safety_error:{type(exc).__name__}"
                    strategy = {
                        "session_generation": int((session_entry or {}).get("session_generation") or 0),
                        "strategy_name": "uncompressed", "compressed": False, "max_depth": None,
                        "idle_timeout_config": None, "parity_verified": bool(reference_safe),
                        "speed_verified": True, "baseline_dump_ms": baseline_ms,
                        "candidate_dump_ms": 0, "improvement_ms": 0, "improvement_ratio": 0.0,
                        "sample_count": 1, "selected_reason": "safe_production_baseline",
                        "rejected_reason": reference_reason, "candidates": [], "degraded": False,
                        "degraded_reason": "", "degraded_strategy": "",
                    }
                    if request.get("action_verify_fast_dump"):
                        calibration_started = time.monotonic(); candidate_rows = []
                        best_name, best_compressed, best_max_depth, best_ms = "uncompressed", False, None, baseline_ms
                        for candidate_name, candidate_compressed, candidate_max_depth in (
                            ("compressed", True, None), ("uncompressed_depth_40", False, 40),
                        ):
                            try:
                                candidate = observe_home_feed_once(
                                    serial, config, device=device, check_online=False, app_state_hint=state,
                                    reuse_fresh_app_state_hint=True, hierarchy_compressed=candidate_compressed,
                                    hierarchy_max_depth=candidate_max_depth, hierarchy_strategy=candidate_name,
                                )
                            except Exception as exc:
                                candidate_rows.append({"strategy_name": candidate_name, "compressed": candidate_compressed, "max_depth": candidate_max_depth, "parity_verified": False, "speed_verified": False, "parity_and_speed_passed": False, "degraded": True, "rejected_reason": f"candidate_error:{type(exc).__name__}", "error_message": str(exc)[:400], "baseline_dump_ms": baseline_ms, "candidate_dump_ms": 0, "improvement_ms": 0, "improvement_ratio": 0.0})
                                continue
                            candidate_timeout = str(getattr(candidate, "timeout_stage", "") or "") == "hierarchy_dump"
                            candidate_session_failure = getattr(candidate, "stop_reason", "") == "dump_failed" and any(marker in str(getattr(candidate, "message", "")).lower() for marker in ("dump_hierarchy", "uiautomator2", "rpc"))
                            if candidate_timeout or candidate_session_failure:
                                candidate_rows.append({"strategy_name": candidate_name, "compressed": candidate_compressed, "max_depth": candidate_max_depth, "parity_verified": False, "speed_verified": False, "parity_and_speed_passed": False, "degraded": True, "rejected_reason": "candidate_timeout" if candidate_timeout else "candidate_session_failure", "error_message": str(getattr(candidate, "message", "hierarchy calibration failed"))[:400], "baseline_dump_ms": baseline_ms, "candidate_dump_ms": int(round(float(getattr(candidate, "dump_elapsed_seconds", 0) or 0) * 1000)), "improvement_ms": 0, "improvement_ratio": 0.0})
                                continue
                            selected, candidate_reason, timing = evaluate_action_hierarchy_candidate(result, candidate)
                            row = {"strategy_name": candidate_name, "compressed": candidate_compressed, "max_depth": candidate_max_depth, "parity_verified": candidate_reason in {"", "candidate_not_faster"}, "speed_verified": bool(selected), "parity_and_speed_passed": bool(selected), "degraded": not selected, "rejected_reason": candidate_reason, **timing}
                            candidate_rows.append(row)
                            candidate_ms = int(timing["candidate_dump_ms"])
                            if selected and (best_ms <= 0 or candidate_ms < best_ms):
                                best_name, best_compressed, best_max_depth, best_ms = candidate_name, candidate_compressed, candidate_max_depth, candidate_ms
                        selected_row = next((row for row in candidate_rows if row["strategy_name"] == best_name and row["parity_and_speed_passed"]), None)
                        strategy.update(
                            strategy_name=best_name, compressed=best_compressed, max_depth=best_max_depth,
                            candidate_dump_ms=int((selected_row or {}).get("candidate_dump_ms") or 0),
                            improvement_ms=int((selected_row or {}).get("improvement_ms") or 0),
                            improvement_ratio=float((selected_row or {}).get("improvement_ratio") or 0.0),
                            sample_count=1 + len(candidate_rows), selected_reason="safe_and_faster" if selected_row else "safe_baseline",
                            rejected_reason="" if selected_row else (reference_reason or ";".join(f"{row['strategy_name']}:{row['rejected_reason']}" for row in candidate_rows)),
                            candidates=candidate_rows,
                        )
                        strategy_calibration_ms = int((time.monotonic() - calibration_started) * 1000)
                    if session_entry is not None:
                        session_entry["hierarchy_strategy"] = strategy
                parity_verified = bool(strategy.get("parity_verified") and not strategy.get("degraded"))
                parity_reason = str(strategy.get("rejected_reason") or "")
                payload = _compact_result(serial, instance_id, started, state, result, request_id=request_id, generation=int(request.get("generation") or 0), observation_mode=str(request.get("observation_mode") or "BOOTSTRAP"))
                fast_path_used = bool(request.get("action_post_swipe") and reuse_foreground and selected_strategy and not fallback_reason)
                connection.send({"type": "observation_complete", **payload, **identity, "process_pid": os.getpid(), "stage": "observation_complete", "observation_total_elapsed_ms": int((time.monotonic() - full_started) * 1000), "hierarchy_dump_elapsed_ms": int(float(getattr(result, "dump_elapsed_seconds", 0))*1000), "page_parse_elapsed_ms": int(float(getattr(result, "parse_elapsed_seconds", 0))*1000), "page_classify_elapsed_ms": int(float(getattr(result, "classify_elapsed_seconds", 0))*1000), "foreground_fallback_execution_ms": foreground_elapsed if fallback_reason else 0, "xml_character_count": len(getattr(result, "raw_xml", "") or ""), "xml_node_count": int((getattr(result, "page_snapshot_summary", {}) or {}).get("node_count") or 0), "classification_result": str(getattr(result, "page_type", "unknown") or "unknown"), "classification_confidence": float(getattr(result, "home_feed_video_confidence", 0) or getattr(result, "live_room_confidence", 0) or getattr(result, "ad_page_confidence", 0) or 0), "timeout_stage": str(getattr(result, "timeout_stage", "") or ""), "session_cached": session_cached, "session_invalidated": full_session_invalidated, "session_failure_stage": "full_observe" if full_session_invalidated else "", "session_error_type": "U2HierarchyFailure" if full_session_invalidated else "", "session_error_message": str(getattr(result, "message", ""))[:400] if full_session_invalidated else "", "post_swipe_fast_path_used": fast_path_used, "post_swipe_fast_path_fallback_reason": fallback_reason or ("" if not request.get("action_post_swipe") or reuse_foreground else "foreground_or_fast_dump_precondition_failed"), "hierarchy_compressed": bool(getattr(result, "hierarchy_compressed", use_compressed)), "hierarchy_max_depth": getattr(result, "hierarchy_max_depth", None), "hierarchy_strategy": str(getattr(result, "hierarchy_strategy", "uncompressed")), "hierarchy_rpc_ms": int(getattr(result, "hierarchy_rpc_ms", 0)), "hierarchy_xml_receive_ms": int(getattr(result, "hierarchy_xml_receive_ms", 0)), "hierarchy_local_parse_ms": int(getattr(result, "hierarchy_local_parse_ms", 0)), "hierarchy_summary_ms": int(getattr(result, "hierarchy_summary_ms", 0)), "hierarchy_total_ms": int(getattr(result, "hierarchy_total_ms", 0)), "idle_timeout_applied_ms": int(getattr(result, "idle_timeout_applied_ms", 0)), "strategy_calibration_ms": strategy_calibration_ms, "strategy_baseline_ms": int(strategy.get("baseline_dump_ms") or 0), "strategy_candidate_ms": int(strategy.get("candidate_dump_ms") or 0), "strategy_selected": str(strategy.get("strategy_name") or "uncompressed"), "strategy_fallback_reason": fallback_reason, "hierarchy_strategy_diagnostics": strategy, "hierarchy_fast_dump_verified": parity_verified, "hierarchy_fast_dump_parity_reason": parity_reason, "metrics": {"u2_connect_count": connected, "hierarchy_dump_count": 1, "classify_count": 1, "full_observe_count": 1, "dump_execution_ms": int(float(getattr(result, "dump_elapsed_seconds", 0))*1000), "classify_execution_ms": int(float(getattr(result, "classify_elapsed_seconds", 0))*1000), "post_swipe_fast_path_count": int(fast_path_used), "post_swipe_fast_path_fallback_count": int(bool(request.get("action_post_swipe") and not fast_path_used)), "hierarchy_fast_dump_verified_count": int(parity_verified), "u2_session_invalidated_count": int(full_session_invalidated), "stale_session_prevented_count": int(full_session_invalidated), "session_count": len(sessions)}})
            except AppCurrentProbeTimeout as exc:
                sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = True
                try:
                    connection.send({"type": "agent_error", **identity, "failure_scope": "agent", "failure_stage": "u2_app_current", "error_type": type(exc).__name__, "error_message": str(exc)[:400], "timeout_seconds": exc.timeout_seconds, "process_pid": os.getpid(), "session_cached": False, "session_invalidated": True, "metrics": {"u2_app_current_timeout_count": 1, "u2_session_invalidated_count": 1, "stale_session_prevented_count": 1, "session_count": len(sessions)}})
                except (EOFError, BrokenPipeError, OSError):
                    pass
                return
            except (EOFError, BrokenPipeError, OSError):
                raise
            except BaseException as exc:
                invalidated_by_error = stage in {"quick_probe", "full_observe", "hierarchy_dump", "page_parse", "page_classify"} and (session_cached or device is not None)
                if invalidated_by_error:
                    sessions.forget(serial, instance_id); cached = device = None; session_cached = session_cache_hit = False; session_invalidated = True
                try:
                    connection.send({"type": "agent_error", **identity, "failure_scope": "serial" if stage in {"session_connect", "quick_probe", "full_observe", "page_parse", "page_classify"} else "agent", "failure_stage": stage, "error_type": type(exc).__name__, "error_message": str(exc)[:400], "session_cached": session_cached, "session_invalidated": invalidated_by_error, "metrics": {"u2_session_invalidated_count": int(invalidated_by_error), "stale_session_prevented_count": int(invalidated_by_error), "session_count": len(sessions)}})
                except (EOFError, BrokenPipeError, OSError):
                    return
    except (EOFError, BrokenPipeError, OSError):
        return
    finally:
        connection.close()


class ObservationAgent:
    def __init__(self, process: Any, connection: Any) -> None:
        self.process, self.connection, self.busy = process, connection, False
        self.state = "starting"; self.startup_elapsed_ms = self.import_elapsed_ms = self.protocol_version = 0
        self.served_requests = self.migrations = self.failures = self.session_count = 0
        self.last_service_elapsed_ms = 0; self.last_served_at = 0.0; self.pending_forget: set[tuple[str, str | None]] = set()
        self.send_lock = threading.Lock()

    def send(self, payload: dict[str, object]) -> None:
        with self.send_lock: self.connection.send(payload)


class ObservationAgentPool:
    @staticmethod
    def bounded_target_size(configured: int, *, online_devices: int, concurrent_requests: int) -> int:
        return max(1, min(16, int(configured), max(1, int(online_devices)), max(1, int(concurrent_requests))))

    def __init__(self, size: int, *, worker_target: Callable[[Any], None] = observation_agent_main, affinity_grace_seconds: float = .05, migration_cooldown_seconds: float = 2.0, failure_cooldown_seconds: float = 1.0, agent_startup_timeout_seconds: float = 10.0, startup_backoff_seconds: float = .25, startup_circuit_threshold: int = 3) -> None:
        self.size = max(1, min(16, int(size)))
        self._target = worker_target
        self._context = multiprocessing.get_context("spawn")
        self._condition = threading.Condition()
        self._agents: list[ObservationAgent] = []
        self._affinity: dict[str, ObservationAgent] = {}
        self._affinity_instance: dict[str, str] = {}
        self._affinity_changed: dict[str, float] = {}
        self.affinity_grace_seconds = max(0.0, float(affinity_grace_seconds)); self.migration_cooldown_seconds = max(0.0, float(migration_cooldown_seconds))
        self.failure_cooldown_seconds = max(.01, float(failure_cooldown_seconds))
        self.agent_startup_timeout_seconds = max(.1, float(agent_startup_timeout_seconds))
        self.startup_backoff_seconds = max(.01, float(startup_backoff_seconds)); self.startup_circuit_threshold = max(1, int(startup_circuit_threshold))
        self._closed = False
        self.process_starts = self.replacements = self.failures = self.waiting = self.peak_busy = 0
        self.agent_startup_count = self.agent_ready_count = self.agent_startup_failures = self.agent_startup_timeout_count = 0
        self._agent_starting = 0; self._startup_consecutive_failures = 0; self._startup_backoff_until = 0.0
        self._startup_elapsed: deque[int] = deque(maxlen=256); self._import_elapsed: deque[int] = deque(maxlen=256); self._startup_lock = threading.Lock(); self._replenish_lock = threading.Lock()
        self.forget_sent = self.forget_completed = 0
        self._recent_errors: deque[dict[str, object]] = deque(maxlen=50)
        self._consecutive_failures: dict[str, int] = {}
        self._failure_cooldown_until: dict[str, float] = {}
        agent = self._start()
        if agent is not None:
            self._agents.append(agent)

    def _record_startup_failure(self, agent: ObservationAgent, stage: str, error_type: str, message: str, timed_out: bool = False) -> None:
        agent.state = "failed"
        if agent.process.is_alive(): self._terminate(agent)
        self.agent_startup_failures += 1; self.agent_startup_timeout_count += int(timed_out)
        self._startup_consecutive_failures += 1
        delay = min(5.0, self.startup_backoff_seconds * 2 ** min(6, self._startup_consecutive_failures - 1)); self._startup_backoff_until = time.monotonic() + delay
        self._recent_errors.append({"serial": "", "request_id": "", "failure_stage": stage, "error_type": error_type, "error_message": str(message)[:400], "process_pid": agent.process.pid, "process_exitcode": agent.process.exitcode, "exitcode": agent.process.exitcode, "replacement_reason": stage, "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds")})

    def _start(self) -> ObservationAgent | None:
        with self._startup_lock:
            if self._closed or time.monotonic() < self._startup_backoff_until: return None
            parent, child = self._context.Pipe(duplex=True); process = self._context.Process(target=self._target, args=(child,)); agent = ObservationAgent(process, parent)
            started = time.monotonic(); self._agent_starting += 1; self.agent_startup_count += 1; self.process_starts += 1
            try:
                process.start(); child.close(); deadline = started + self.agent_startup_timeout_seconds
                while not self._closed and time.monotonic() < deadline:
                    if parent.poll(min(.05, max(0.0, deadline - time.monotonic()))):
                        message = parent.recv()
                        if isinstance(message, dict) and message.get("type") == "agent_ready":
                            agent.state = "ready"; agent.startup_elapsed_ms = int((time.monotonic() - started) * 1000); agent.import_elapsed_ms = int(message.get("import_elapsed_ms") or 0); agent.protocol_version = int(message.get("protocol_version") or 0)
                            self.agent_ready_count += 1; self._startup_elapsed.append(agent.startup_elapsed_ms); self._import_elapsed.append(agent.import_elapsed_ms); self._startup_consecutive_failures = 0; self._startup_backoff_until = 0.0
                            return agent
                        if isinstance(message, dict) and message.get("type") == "agent_error":
                            self._record_startup_failure(agent, str(message.get("failure_stage") or "agent_startup"), str(message.get("error_type") or "AgentStartupError"), str(message.get("error_message") or "Agent startup failed"))
                            self._terminate(agent); return None
                        self._record_startup_failure(agent, "agent_protocol_ready", "ProtocolError", f"Unexpected startup message: {message!r}"); self._terminate(agent); return None
                    if not process.is_alive():
                        self._record_startup_failure(agent, "agent_startup", "ProcessExit", f"Agent exited with code {process.exitcode}"); self._terminate(agent); return None
                self._record_startup_failure(agent, "agent_startup_timeout", "TimeoutError", "Agent did not send agent_ready before startup timeout", True); self._terminate(agent); return None
            except (EOFError, OSError, BaseException) as exc:
                self._record_startup_failure(agent, "agent_startup", type(exc).__name__, str(exc)); self._terminate(agent); return None
            finally:
                self._agent_starting = max(0, self._agent_starting - 1)

    def _replenish(self, target_size: int | None = None) -> None:
        with self._replenish_lock:
            with self._condition:
                demand = target_size if target_size is not None else sum(item.busy for item in self._agents) + self.waiting + 1
                target = max(1, min(self.size, int(demand)))
                needed = not self._closed and len(self._agents) < target and time.monotonic() >= self._startup_backoff_until
            if not needed: return
            agent = self._start()
            if agent is not None:
                with self._condition:
                    if self._closed: self._terminate(agent)
                    elif len(self._agents) < target: self._agents.append(agent); self._condition.notify_all()
                    else: self._terminate(agent)

    def acquire(self, timeout: float, serial: str = "", instance_id: str = "") -> ObservationAgent | None:
        started = time.monotonic(); deadline = started + max(0.0, timeout)
        with self._condition:
            self.waiting += 1
            target = sum(item.busy for item in self._agents) + self.waiting
        try:
            self._replenish(target)
            with self._condition:
                while not self._closed:
                    if serial and self._cooldown_active_locked(serial):
                        return None
                    preferred = self._affinity.get(serial) if serial else None
                    if preferred is not None and (preferred not in self._agents or not preferred.process.is_alive()):
                        self._affinity.pop(serial, None); self._affinity_instance.pop(serial, None); preferred = None
                    grace = preferred is not None and preferred.busy and time.monotonic() - started < self.affinity_grace_seconds
                    candidates = [preferred] if preferred is not None and (not preferred.busy or grace) else sorted(self._agents, key=lambda item: (item.busy, sum(owner is item for owner in self._affinity.values()), item.served_requests, item.last_served_at))
                    for agent in candidates:
                        pending_message = False
                        if agent is not None and not agent.busy and not agent.process.is_alive():
                            try: pending_message = bool(agent.connection.poll())
                            except (EOFError, OSError): pass
                        if agent is not None and agent.state == "ready" and not agent.busy and (agent.process.is_alive() or pending_message):
                            agent.busy = True; agent.state = "busy"
                            if serial and preferred is not agent:
                                old = preferred; old_instance = self._affinity_instance.get(serial); now = time.monotonic()
                                if old is not None and now - self._affinity_changed.get(serial, 0.0) < self.migration_cooldown_seconds:
                                    agent.pending_forget.add((serial, instance_id or None))
                                else:
                                    self._affinity[serial] = agent; self._affinity_instance[serial] = instance_id; self._affinity_changed[serial] = now; agent.migrations += int(old is not None)
                                    if old is not None: old.pending_forget.add((serial, old_instance or None))
                            elif serial and instance_id:
                                self._affinity_instance[serial] = instance_id
                            self.peak_busy = max(self.peak_busy, sum(item.busy for item in self._agents))
                            return agent
                    remaining = deadline - time.monotonic()
                    if remaining <= 0: return None
                    self._condition.wait(min(.05, remaining))
                return None
        finally:
            with self._condition:
                self.waiting -= 1

    def _cooldown_active_locked(self, serial: str) -> bool:
        until = float(self._failure_cooldown_until.get(serial, 0.0))
        if until <= time.monotonic():
            self._failure_cooldown_until.pop(serial, None)
            return False
        return True

    def cooldown_active(self, serial: str) -> bool:
        with self._condition:
            return self._cooldown_active_locked(serial)

    def release(self, agent: ObservationAgent) -> None:
        with self._condition:
            pending = list(agent.pending_forget) if agent in self._agents else []
        completed = 0; failed: list[ObservationAgent] = []
        for serial, instance_id in pending:
            try:
                agent.send({"type": "forget", "serial": serial, "worker_instance_id": instance_id or ""})
                completed += 1
            except (BrokenPipeError, OSError):
                failed.append(agent)
        with self._condition:
            if agent in self._agents:
                for item in pending: agent.pending_forget.discard(item)
                self.forget_sent += completed; self.forget_completed += completed
                agent.busy = False; agent.state = "ready"
            self._condition.notify_all()
        if failed:
            self.cancel(agent)

    def cancel(self, agent: ObservationAgent, *, serial: str = "", request_id: str = "", worker_instance_id: str = "", generation: int = 0, failure_stage: str = "unknown", error_type: str = "AgentCancelled", error_message: str = "", replacement_reason: str = "agent_cancelled", timeout_seconds: float | None = None, protocol_identity_mismatch_field: str = "", protocol_identity_expected: object = None, protocol_identity_actual: object = None, quick_probe_last_stage: str = "", quick_probe_selector_role: str = "", quick_probe_selector_index: int = -1, quick_probe_selector_name: str = "", quick_probe_stage_elapsed_ms: int = 0, quick_probe_timeout_total_elapsed_ms: int = 0, quick_probe_timeout_stage_started_elapsed_ms: int = 0, quick_probe_timeout_stuck_stage_duration_ms: int = 0, quick_circuit_state: str = "", quick_cooldown_remaining_ms: int = 0, quick_risk_last_attempted: str = "", quick_risk_attempted_mask: int = 0, quick_risk_completed_mask: int = 0, quick_risk_timeout_counts: dict[str, int] | None = None) -> None:
        with self._condition:
            if agent not in self._agents: return
            self._agents.remove(agent)
            self._affinity = {serial: owner for serial, owner in self._affinity.items() if owner is not agent}
            self._affinity_instance = {serial: instance for serial, instance in self._affinity_instance.items() if serial in self._affinity}
            agent.failures += 1; agent.state = "failed"
            process_pid = agent.process.pid
            exitcode_before_terminate = agent.process.exitcode
        self._terminate(agent)
        with self._condition:
            process_exitcode = exitcode_before_terminate if exitcode_before_terminate is not None else agent.process.exitcode
            timestamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            self._recent_errors.append({"serial": serial, "request_id": request_id, "worker_instance_id": worker_instance_id, "generation": generation, "failure_stage": failure_stage, "error_type": error_type, "error_message": str(error_message)[:400], "process_pid": process_pid, "process_exitcode": process_exitcode, "exitcode": process_exitcode, "exitcode_before_terminate": exitcode_before_terminate, "replacement_reason": replacement_reason, "timeout_seconds": timeout_seconds, "protocol_identity_mismatch_field": protocol_identity_mismatch_field, "protocol_identity_expected": protocol_identity_expected, "protocol_identity_actual": protocol_identity_actual, "quick_probe_last_stage": quick_probe_last_stage, "quick_probe_selector_role": quick_probe_selector_role, "quick_probe_selector_index": quick_probe_selector_index, "quick_probe_selector_name": quick_probe_selector_name, "quick_probe_stage_elapsed_ms": quick_probe_stage_elapsed_ms, "quick_probe_timeout_total_elapsed_ms": quick_probe_timeout_total_elapsed_ms, "quick_probe_timeout_stage_started_elapsed_ms": quick_probe_timeout_stage_started_elapsed_ms, "quick_probe_timeout_stuck_stage_duration_ms": quick_probe_timeout_stuck_stage_duration_ms, "quick_circuit_state": quick_circuit_state, "quick_cooldown_remaining_ms": quick_cooldown_remaining_ms, "quick_risk_last_attempted": quick_risk_last_attempted, "quick_risk_attempted_mask": quick_risk_attempted_mask, "quick_risk_completed_mask": quick_risk_completed_mask, "quick_risk_timeout_counts": dict(quick_risk_timeout_counts or {}), "timestamp": timestamp})
            should_replace = not self._closed; self.replacements += int(should_replace)
            self._condition.notify_all()
        if should_replace:
            self._replenish()

    def record_serial_failure(self, serial: str) -> None:
        with self._condition:
            self.failures += 1; self._consecutive_failures[serial] = self._consecutive_failures.get(serial, 0) + 1
            cooldown = min(5.0, self.failure_cooldown_seconds * 2 ** (self._consecutive_failures[serial] - 1)); self._failure_cooldown_until[serial] = time.monotonic() + cooldown

    def clear_serial_failure(self, serial: str) -> None:
        with self._condition: self._consecutive_failures.pop(serial, None); self._failure_cooldown_until.pop(serial, None)

    @staticmethod
    def _terminate(agent: ObservationAgent) -> None:
        try: agent.connection.close()
        except OSError: pass
        if agent.process.is_alive(): agent.process.terminate(); agent.process.join(.5)
        if agent.process.is_alive() and hasattr(agent.process, "kill"): agent.process.kill(); agent.process.join(.5)

    def forget(self, serial: str, instance_id: str | None = None) -> None:
        request = (serial, instance_id)
        with self._condition:
            if instance_id is None or self._affinity_instance.get(serial) in {None, "", instance_id}:
                self._affinity.pop(serial, None)
                self._affinity_instance.pop(serial, None)
                self._affinity_changed.pop(serial, None)
            idle = []
            for agent in self._agents:
                if not agent.process.is_alive():
                    continue
                if agent.busy:
                    agent.pending_forget.add(request)
                else:
                    agent.busy = True
                    idle.append(agent)
        completed = 0; failed: list[ObservationAgent] = []
        for agent in idle:
            try:
                agent.send({"type": "forget", "serial": serial, "worker_instance_id": instance_id or ""})
                completed += 1
            except (BrokenPipeError, OSError):
                failed.append(agent)
        with self._condition:
            self.forget_sent += completed; self.forget_completed += completed
            for agent in idle:
                if agent in self._agents: agent.busy = False
            self._condition.notify_all()
        for agent in failed:
            self.cancel(agent)

    def shutdown(self) -> None:
        with self._condition:
            if self._closed: return
            self._closed = True; agents = list(self._agents); self._agents.clear(); self._affinity.clear(); self._affinity_instance.clear(); self._condition.notify_all()
        for agent in agents:
            if agent.process.is_alive():
                try: agent.state = "stopping"; agent.send({"type": "shutdown"})
                except (BrokenPipeError, OSError): pass
                agent.process.join(.5)
            self._terminate(agent)

    def record_service(self, agent: ObservationAgent, elapsed_ms: int, session_count: int = 0, *, serial: str = "") -> None:
        with self._condition:
            agent.served_requests += 1; agent.last_service_elapsed_ms = max(0, int(elapsed_ms)); agent.last_served_at = time.monotonic(); agent.session_count = max(0, int(session_count))
            if serial:
                self._consecutive_failures.pop(serial, None); self._failure_cooldown_until.pop(serial, None)

    def diagnostics(self) -> dict[str, object]:
        with self._condition:
            rows = [{"index": index, "process_pid": item.process.pid, "protocol_version": item.protocol_version, "state": item.state, "busy": item.busy, "assigned_serial_count": sum(owner is item for owner in self._affinity.values()), "session_count": item.session_count, "served_requests": item.served_requests, "migrations": item.migrations, "failures": item.failures, "pending_forget_count": len(item.pending_forget), "last_service_elapsed_ms": item.last_service_elapsed_ms, "startup_elapsed_ms": item.startup_elapsed_ms, "import_elapsed_ms": item.import_elapsed_ms} for index, item in enumerate(self._agents)]
            session_rows: dict[str, int] = {}
            for serial in self._affinity: session_rows[serial] = session_rows.get(serial, 0) + 1
            for agent in self._agents:
                for serial, _instance_id in agent.pending_forget:
                    if self._affinity.get(serial) is not agent: session_rows[serial] = session_rows.get(serial, 0) + 1
            recent = list(self._recent_errors); last = recent[-1] if recent else {}
            now = time.monotonic()
            cooldowns = {serial: (datetime.now(timezone.utc) + timedelta(seconds=until-now)).isoformat(timespec="milliseconds") for serial, until in self._failure_cooldown_until.items() if until > now}
            def stats(values: deque[int]) -> tuple[float, int, int]:
                ordered = sorted(values); count = len(ordered)
                return (round(sum(ordered)/count, 2) if count else 0.0, nearest_rank_value(ordered, .95), ordered[-1] if count else 0)
            startup_avg, startup_p95, startup_max = stats(self._startup_elapsed); import_avg, import_p95, import_max = stats(self._import_elapsed)
            return {"size": self.size, "process_starts": self.process_starts, "replacements": self.replacements, "failures": self.failures, "active": sum(item.busy for item in self._agents), "waiting": self.waiting, "alive": sum(item.process.is_alive() for item in self._agents), "agent_starting": self._agent_starting, "agent_ready": sum(item.state == "ready" for item in self._agents), "agent_startup_count": self.agent_startup_count, "agent_ready_count": self.agent_ready_count, "agent_startup_failures": self.agent_startup_failures, "agent_startup_timeout_count": self.agent_startup_timeout_count, "startup_elapsed_avg": startup_avg, "startup_elapsed_p95": startup_p95, "startup_elapsed_max": startup_max, "import_elapsed_avg": import_avg, "import_elapsed_p95": import_p95, "import_elapsed_max": import_max, "pool_startup_backoff_until": self._startup_backoff_until, "pool_startup_circuit_open": self._startup_consecutive_failures >= self.startup_circuit_threshold and self._startup_backoff_until > now, "peak_busy": self.peak_busy, "sessions": sum(item.session_count for item in self._agents), "pending_forget_count": sum(len(item.pending_forget) for item in self._agents), "forget_sent": self.forget_sent, "forget_sent_count": self.forget_sent, "forget_completed": self.forget_completed, "forget_completed_count": self.forget_completed, "duplicate_session_count": sum(max(0, count - 1) for count in session_rows.values()), "sessions_by_serial": session_rows, "sessions_by_serial_count": session_rows, "recent_errors": recent, "last_failure_stage": last.get("failure_stage", ""), "last_error_type": last.get("error_type", ""), "last_error_message": last.get("error_message", ""), "last_serial": last.get("serial", ""), "last_request_id": last.get("request_id", ""), "last_process_exitcode": last.get("process_exitcode"), "last_replacement_reason": last.get("replacement_reason", ""), "consecutive_agent_failures": dict(self._consecutive_failures), "agent_failure_cooldown_until": cooldowns, "agents": rows}
