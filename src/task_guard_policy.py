from __future__ import annotations

from dataclasses import dataclass
from page_policy import HIGH_RISK_UNKNOWN_PAGE_TYPES


@dataclass(frozen=True)
class TaskContext:
    task_type: str = "feed_scroll"
    task_id: str = ""
    allowed_pages: frozenset[str] | None = None
    recoverable_pages: frozenset[str] | None = None
    stop_pages: frozenset[str] | None = None
    recovery_policy: str | None = None


@dataclass(frozen=True)
class TaskGuardPolicy:
    task_type: str
    allowed_page_types: frozenset[str]
    recoverable_page_types: frozenset[str]
    stop_page_types: frozenset[str]
    resume_strategy: str
    max_back_attempts: int = 3
    max_resume_attempts: int = 3
    fallback_strategy: str = "stop_current_task"
    transient_back_page_types: frozenset[str] = frozenset()
    task_resume_page_types: frozenset[str] = frozenset()
    app_start_page_types: frozenset[str] = frozenset()
    manual_stop_page_types: frozenset[str] = frozenset()
    feed_only_no_live_enter: bool = False
    live_preview_page_types: frozenset[str] = frozenset()
    skip_live_preview_action: str = "skip_live_preview_swipe"


@dataclass(frozen=True)
class TaskGuardDecision:
    task_type: str
    page_type: str
    allowed: bool
    recoverable: bool
    stop: bool
    action: str
    reason: str


_STOP_PAGES = frozenset({"login_page", "captcha", "captcha_page", "permission_popup"}) | HIGH_RISK_UNKNOWN_PAGE_TYPES
_APP_START_PAGES = frozenset({"not_douyin_foreground", "desktop", "other_app"})

_FEED_ALLOWED = frozenset({
    "home_feed", "home_feed_degraded", "home_feed_video", "home_feed_video_degraded",
    "home_feed_ad_overlay", "home_feed_commercial_card", "home_feed_live_preview_card",
    "live_preview_in_feed", "ambiguous_home_feed",
})
_LIVE_PREVIEW_PAGES = frozenset({"home_feed_live_preview_card", "live_preview_in_feed"})
_FEED_TRANSIENT = frozenset({
    "profile_page", "profile_page_degraded", "ambiguous_profile_page",
    "search_page", "search_page_degraded", "ambiguous_search_page",
    "comment_panel", "comment_panel_degraded", "ambiguous_comment_panel",
    "live_room", "true_live_room", "live_room_internal", "shop_page", "settings_page",
    "publish_page", "wallet_page", "system_popup", "loading_or_blank",
    "blank_or_loading_page", "unknown", "unknown_page",
    "ad_action_sheet", "feed_more_action_sheet",
})
_LIVE_ALLOWED = frozenset({"live_room", "true_live_room", "live_room_internal"})
_LIVE_TRANSIENT = frozenset({
    "comment_panel", "comment_panel_degraded", "ambiguous_comment_panel",
    "search_page", "search_page_degraded", "ambiguous_search_page",
    "profile_page", "profile_page_degraded", "ambiguous_profile_page",
    "shop_page", "settings_page", "publish_page", "wallet_page", "system_popup",
    "loading_or_blank", "blank_or_loading_page", "unknown", "unknown_page",
    "ad_action_sheet", "feed_more_action_sheet",
})
_LIVE_RESUME = frozenset({
    "home_feed", "home_feed_degraded", "home_feed_video", "home_feed_video_degraded",
    "home_feed_live_preview_card", "live_preview_in_feed", "ambiguous_home_feed",
})
_SEARCH_PROFILE_ALLOWED = frozenset({
    "search_page", "search_page_degraded", "profile_page", "profile_page_degraded",
    "target_profile_page", "ambiguous_search_page", "ambiguous_profile_page",
})
_SEARCH_PROFILE_TRANSIENT = frozenset({
    "comment_panel", "comment_panel_degraded", "ambiguous_comment_panel",
    "live_room", "true_live_room", "live_room_internal", "shop_page", "settings_page",
    "publish_page", "wallet_page", "system_popup", "loading_or_blank",
    "blank_or_loading_page", "unknown", "unknown_page",
    "ad_action_sheet", "feed_more_action_sheet",
})
_SEARCH_PROFILE_RESUME = frozenset({
    "home_feed", "home_feed_degraded", "home_feed_video", "home_feed_video_degraded",
    "home_feed_ad_overlay", "home_feed_commercial_card", "home_feed_live_preview_card",
    "live_preview_in_feed", "ambiguous_home_feed",
})
_SEARCH_ALLOWED = frozenset({"search_page", "search_page_degraded", "ambiguous_search_page", "search_result_page"})
_PROFILE_ALLOWED = frozenset({"profile_page", "profile_page_degraded", "ambiguous_profile_page", "target_profile_page"})
_COMMENT_ALLOWED = frozenset({"comment_panel", "comment_panel_degraded", "ambiguous_comment_panel"})

TASK_GUARD_POLICIES = {
    "feed_scroll": TaskGuardPolicy(
        task_type="feed_scroll",
        allowed_page_types=_FEED_ALLOWED,
        recoverable_page_types=_FEED_TRANSIENT,
        stop_page_types=_STOP_PAGES,
        resume_strategy="back_until_allowed_or_stop",
        max_back_attempts=4,
        transient_back_page_types=_FEED_TRANSIENT,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
        feed_only_no_live_enter=True,
        live_preview_page_types=_LIVE_PREVIEW_PAGES,
    ),
    "live_room_task": TaskGuardPolicy(
        task_type="live_room_task",
        allowed_page_types=_LIVE_ALLOWED,
        recoverable_page_types=_LIVE_TRANSIENT | _LIVE_RESUME,
        stop_page_types=_STOP_PAGES,
        resume_strategy="task_resume_required",
        max_back_attempts=4,
        transient_back_page_types=_LIVE_TRANSIENT,
        task_resume_page_types=_LIVE_RESUME,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
        live_preview_page_types=_LIVE_PREVIEW_PAGES,
    ),
    "search_profile_task": TaskGuardPolicy(
        task_type="search_profile_task",
        allowed_page_types=_SEARCH_PROFILE_ALLOWED,
        recoverable_page_types=_SEARCH_PROFILE_TRANSIENT | _SEARCH_PROFILE_RESUME,
        stop_page_types=_STOP_PAGES,
        resume_strategy="task_resume_required",
        max_back_attempts=4,
        transient_back_page_types=_SEARCH_PROFILE_TRANSIENT,
        task_resume_page_types=_SEARCH_PROFILE_RESUME,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
    ),
    "search_task": TaskGuardPolicy(
        task_type="search_task",
        allowed_page_types=_SEARCH_ALLOWED,
        recoverable_page_types=_SEARCH_PROFILE_TRANSIENT | _SEARCH_PROFILE_RESUME,
        stop_page_types=_STOP_PAGES,
        resume_strategy="task_resume_required",
        max_back_attempts=4,
        transient_back_page_types=_SEARCH_PROFILE_TRANSIENT,
        task_resume_page_types=_SEARCH_PROFILE_RESUME,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
    ),
    "profile_task": TaskGuardPolicy(
        task_type="profile_task",
        allowed_page_types=_PROFILE_ALLOWED,
        recoverable_page_types=_SEARCH_PROFILE_TRANSIENT | _SEARCH_PROFILE_RESUME,
        stop_page_types=_STOP_PAGES,
        resume_strategy="task_resume_required",
        max_back_attempts=4,
        transient_back_page_types=_SEARCH_PROFILE_TRANSIENT,
        task_resume_page_types=_SEARCH_PROFILE_RESUME,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
    ),
    "comment_task": TaskGuardPolicy(
        task_type="comment_task",
        allowed_page_types=_COMMENT_ALLOWED,
        recoverable_page_types=_SEARCH_PROFILE_TRANSIENT | _SEARCH_PROFILE_RESUME,
        stop_page_types=_STOP_PAGES,
        resume_strategy="back_until_allowed_or_stop",
        max_back_attempts=4,
        transient_back_page_types=_SEARCH_PROFILE_TRANSIENT,
        task_resume_page_types=_SEARCH_PROFILE_RESUME,
        app_start_page_types=_APP_START_PAGES,
        manual_stop_page_types=_STOP_PAGES,
    ),
}


def get_task_guard_policy(task_context: TaskContext | str | None = None) -> TaskGuardPolicy:
    task_type = task_context.task_type if isinstance(task_context, TaskContext) else str(task_context or "feed_scroll")
    base = TASK_GUARD_POLICIES.get(task_type, TASK_GUARD_POLICIES["feed_scroll"])
    if not isinstance(task_context, TaskContext):
        return base
    if (
        task_context.allowed_pages is None
        and task_context.recoverable_pages is None
        and task_context.stop_pages is None
        and task_context.recovery_policy is None
    ):
        return base
    allowed = base.allowed_page_types if task_context.allowed_pages is None else frozenset(task_context.allowed_pages)
    recoverable = (
        base.recoverable_page_types
        if task_context.recoverable_pages is None
        else frozenset(task_context.recoverable_pages)
    )
    stop = base.stop_page_types if task_context.stop_pages is None else frozenset(task_context.stop_pages)
    return TaskGuardPolicy(
        task_type=base.task_type,
        allowed_page_types=allowed,
        recoverable_page_types=recoverable,
        stop_page_types=stop,
        resume_strategy=task_context.recovery_policy or base.resume_strategy,
        max_back_attempts=base.max_back_attempts,
        max_resume_attempts=base.max_resume_attempts,
        fallback_strategy=base.fallback_strategy,
        transient_back_page_types=base.transient_back_page_types,
        task_resume_page_types=base.task_resume_page_types,
        app_start_page_types=base.app_start_page_types,
        manual_stop_page_types=stop,
        feed_only_no_live_enter=base.feed_only_no_live_enter,
        live_preview_page_types=base.live_preview_page_types,
        skip_live_preview_action=base.skip_live_preview_action,
    )


def current_task_allowed_pages(task_context: TaskContext | str | None = None) -> frozenset[str]:
    return get_task_guard_policy(task_context).allowed_page_types


def current_task_recoverable_pages(task_context: TaskContext | str | None = None) -> frozenset[str]:
    return get_task_guard_policy(task_context).recoverable_page_types


def task_page_action(
    page_type: str,
    task_context: TaskContext | str | None = None,
    foreground_state: str | None = None,
) -> str:
    policy = get_task_guard_policy(task_context)
    if (
        policy.task_type == "feed_scroll"
        and policy.feed_only_no_live_enter
        and page_type in policy.live_preview_page_types
    ):
        return policy.skip_live_preview_action
    return evaluate_task_page(page_type, task_context, foreground_state).action


def evaluate_task_page(
    page_type: str,
    task_context: TaskContext | str | None = None,
    foreground_state: str | None = None,
) -> TaskGuardDecision:
    policy = get_task_guard_policy(task_context)
    if page_type in policy.stop_page_types or page_type in policy.manual_stop_page_types:
        return TaskGuardDecision(policy.task_type, page_type, False, False, True, "stop_current_device", "task_stop_page")
    if page_type in policy.app_start_page_types or foreground_state == "not_douyin_foreground":
        return TaskGuardDecision(policy.task_type, page_type, False, True, False, "app_start_current_serial", "not_douyin_foreground")
    if page_type in policy.allowed_page_types:
        return TaskGuardDecision(policy.task_type, page_type, True, False, False, "continue_task", "task_page_allowed")
    if page_type in policy.transient_back_page_types:
        return TaskGuardDecision(
            policy.task_type, page_type, False, True, False, "back_current_serial", "task_transient_back_page"
        )
    if page_type in policy.task_resume_page_types:
        return TaskGuardDecision(
            policy.task_type, page_type, False, True, False, "task_resume_required", "task_resume_required_page"
        )
    if page_type in policy.recoverable_page_types:
        action = "back_current_serial" if policy.resume_strategy == "back_until_allowed_or_stop" else "task_resume_required"
        return TaskGuardDecision(policy.task_type, page_type, False, True, False, action, "task_page_recoverable")
    return TaskGuardDecision(
        policy.task_type, page_type, False, False, False, "task_resume_required", "task_page_unclassified"
    )
