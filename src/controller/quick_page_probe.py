from __future__ import annotations

from dataclasses import dataclass
import hashlib
import time
from typing import Any, Callable


# One known-page sentinel plus one risk sentinel. These are existing classifier terms.
_PAGE_SENTINELS = {
    "feed": ("resourceId", "com.ss.android.ugc.aweme:id/comment_layout"),
    "comment": ("text", "说点什么"),
    "profile": ("textContains", "抖音号"),
    "search": ("text", "猜你想看"),
    "live": ("text", "跟主播聊点什么"),
    "live_preview_in_feed": ("resourceId", "com.ss.android.ugc.aweme:id/comment_layout"),
}
_RISK_SENTINELS = {
    "captcha": ("textContains", "验证码"),
    "login": ("textContains", "手机号登录"),
    "permission": ("text", "允许"),
}


@dataclass(frozen=True)
class QuickPageProbeResult:
    signature: str = ""
    changed: bool = False
    uncertain: bool = False
    risk_hint: bool = False
    elapsed_ms: int = 0
    anchor_count: int = 0
    selector_calls: int = 0
    risk_sentinel: str = "captcha"
    session_invalidated: bool = False
    error_type: str = ""
    error_message: str = ""
    status: str = "complete"
    budget_ms: int = 0
    partial: bool = False
    budget_exhausted: bool = False
    coverage_complete: bool = False
    page_attempted: bool = False
    page_completed: bool = False
    page_result: bool | None = None
    page_duration_ms: int = 0
    remaining_before_page_ms: int = 0
    risk_attempted: bool = False
    risk_completed: bool = False
    risk_result: bool | None = None
    risk_duration_ms: int = 0
    remaining_before_risk_ms: int = 0
    skipped_selector_role: str = ""
    skipped_selector_name: str = ""
    skip_reason: str = ""


def quick_page_probe(
    device: object,
    previous_signature: str = "",
    last_page_family: str = "",
    stable_identity: str = "",
    risk_sentinel: str = "captcha",
    *,
    stage_callback: Callable[[str, dict[str, object]], None] | None = None,
    selector_roles: tuple[str, ...] = ("page", "risk"),
    deadline_monotonic: float = 0.0,
    minimum_selector_budget_ms: int = 0,
    monotonic_clock: Callable[[], float] | None = None,
) -> QuickPageProbeResult:
    """Check at most two sentinels; never returns a final page classification."""
    clock = monotonic_clock or time.monotonic
    started = clock(); hits: list[str] = []; calls = 0
    family = str(last_page_family or "").strip()
    sentinel = _PAGE_SENTINELS.get(family)
    stage_reporting = stage_callback is not None
    roles = tuple(role for role in selector_roles if role in {"page", "risk"})
    if not roles:
        roles = ("page", "risk")
    deadline = max(0.0, float(deadline_monotonic or 0.0))
    budget_ms = max(0, int(round((deadline - started) * 1000))) if deadline else 0
    minimum_budget_ms = max(0, int(minimum_selector_budget_ms))
    page_attempted = page_completed = risk_attempted = risk_completed = False
    page_result = risk_result = None
    page_duration_ms = risk_duration_ms = 0
    remaining_before_page_ms = remaining_before_risk_ms = 0
    skipped_role = skipped_name = skip_reason = ""

    def report(stage: str, **details: object) -> None:
        nonlocal stage_reporting
        if not stage_reporting or stage_callback is None:
            return
        try:
            stage_started = clock()
            stage_callback(stage, {
                "elapsed_ms": int((stage_started - started) * 1000),
                "stage_started_monotonic": stage_started,
                **details,
            })
        except (EOFError, BrokenPipeError, OSError):
            raise
        except Exception:
            stage_reporting = False

    try:
        risk_name = risk_sentinel if risk_sentinel in _RISK_SENTINELS else "captcha"
        candidates = {
            "page": (family, sentinel),
            "risk": (risk_name, _RISK_SENTINELS[risk_name]),
        }
        for index, role in enumerate(roles):
            name, pair = candidates[role]
            if pair is None:
                continue
            remaining_ms = max(0, int(round((deadline - clock()) * 1000))) if deadline else 0
            if role == "page":
                remaining_before_page_ms = remaining_ms
            else:
                remaining_before_risk_ms = remaining_ms
            if deadline and remaining_ms < minimum_budget_ms:
                skipped_role = role
                skipped_name = name
                skip_reason = "insufficient_remaining_budget"
                report(
                    "quick_selector_budget_exhausted",
                    selector_role=role,
                    selector_index=index,
                    selector_name=name,
                    remaining_budget_ms=remaining_ms,
                    minimum_selector_budget_ms=minimum_budget_ms,
                )
                break
            selector, value = pair; calls += 1
            details = {
                "selector_role": role,
                "selector_index": index,
                "selector_name": name,
                "selector_kind": selector,
                "remaining_budget_ms": remaining_ms,
            }
            report("quick_selector_construct_started", **details)
            query = device(**{selector: value})  # type: ignore[operator]
            report("quick_selector_construct_completed", **details)
            report("quick_selector_exists_started", **details)
            selector_started = clock()
            if role == "page":
                page_attempted = True
            else:
                risk_attempted = True
            exists = getattr(query, "exists", False)
            if callable(exists): exists = exists(timeout=0)
            selector_duration_ms = max(0, int(round((clock() - selector_started) * 1000)))
            if role == "page":
                page_completed = True
                page_result = bool(exists)
                page_duration_ms = selector_duration_ms
            else:
                risk_completed = True
                risk_result = bool(exists)
                risk_duration_ms = selector_duration_ms
            report("quick_selector_exists_completed", **details)
            if bool(exists): hits.append(("risk" if role == "risk" else family) + ":" + value)
    except Exception as exc:
        return QuickPageProbeResult(
            previous_signature, False, True, False, int((clock()-started)*1000),
            len(hits), calls, risk_name, True, type(exc).__name__, str(exc)[:400],
            status="selector_error", budget_ms=budget_ms,
            page_attempted=page_attempted, page_completed=page_completed,
            page_result=page_result, page_duration_ms=page_duration_ms,
            remaining_before_page_ms=remaining_before_page_ms,
            risk_attempted=risk_attempted, risk_completed=risk_completed,
            risk_result=risk_result, risk_duration_ms=risk_duration_ms,
            remaining_before_risk_ms=remaining_before_risk_ms,
        )
    identity = stable_identity or family
    signature = (
        hashlib.sha1((identity + "|" + "|".join(sorted(hits))).encode()).hexdigest()[:12]
        if page_completed else previous_signature
    )
    risk = any(item.startswith("risk:") for item in hits)
    page_present = bool(page_result) if page_completed else True
    partial = bool(skipped_role)
    uncertain = partial or ("page" in roles and sentinel is None)
    changed = bool(previous_signature and ((page_completed and (signature != previous_signature or not page_present)) or risk))
    return QuickPageProbeResult(
        signature, changed, uncertain, risk, int((clock()-started)*1000),
        len(hits), calls, risk_name,
        status="budget_exhausted" if partial else "complete",
        budget_ms=budget_ms, partial=partial, budget_exhausted=partial,
        coverage_complete=page_completed and risk_completed,
        page_attempted=page_attempted, page_completed=page_completed,
        page_result=page_result, page_duration_ms=page_duration_ms,
        remaining_before_page_ms=remaining_before_page_ms,
        risk_attempted=risk_attempted, risk_completed=risk_completed,
        risk_result=risk_result, risk_duration_ms=risk_duration_ms,
        remaining_before_risk_ms=remaining_before_risk_ms,
        skipped_selector_role=skipped_role, skipped_selector_name=skipped_name,
        skip_reason=skip_reason,
    )
