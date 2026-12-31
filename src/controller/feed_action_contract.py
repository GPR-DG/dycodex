from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping


RAW_PAGE_CATEGORIES: Mapping[str, str] = MappingProxyType({
    "home_feed": "ordinary_feed",
    "home_feed_video": "ordinary_feed",
    "home_feed_video_degraded": "degraded_feed",
    "home_feed_degraded": "degraded_feed",
    "live_preview_in_feed": "live_preview",
    "home_feed_live_preview_card": "live_preview",
    "home_feed_ad_overlay": "commercial_feed",
    "home_feed_commercial_card": "commercial_feed",
    "ad_page": "commercial_feed",
    "wallet_page": "known_non_feed",
    "settings_page": "known_non_feed",
    "publish_page": "known_non_feed",
    "unknown": "safe_unknown",
    "unknown_page": "safe_unknown",
})
IDENTITY_CATEGORIES = frozenset({
    "ordinary_feed", "degraded_feed", "live_preview",
})
FINGERPRINT_CATEGORIES = frozenset({
    "ordinary_feed", "degraded_feed", "live_preview", "commercial_feed", "safe_unknown",
})
ACTION_PAGE_FAMILIES = frozenset({"feed_video", "feed_interstitial"})
INTERACTION_SCOPES = frozenset({"full", "scroll_only", "none"})
FULL_CLASSIFICATION_CONFIDENCE_THRESHOLD = .80
COMMON_SAFETY_EVIDENCE = (
    "foreground_reliable",
    "vertical_feed_container_present",
    "bottom_feed_navigation_present",
    "not_recoverable",
    "blocking_overlay_absent",
    "editable_field_absent",
    "risk_control_absent",
    "gesture_channel_supported",
)


@dataclass(frozen=True)
class FeedActionContract:
    raw_page_category: str
    page_family: str
    interaction_scope: str
    allow_dwell: bool
    allow_scroll: bool
    action_binding_method: str
    action_binding_value: str
    dwell_source: str
    safe_swipe_supported: bool
    cacheable_for_action: bool
    confirmation_method: str
    reason: str
    block_reason: str
    interaction_block_reason: str
    required_safety_evidence: tuple[str, ...]


def feed_action_allowed(interaction_scope: str, action: str) -> bool:
    scope = str(interaction_scope or "none")
    action_name = str(action or "").strip().lower()
    if scope not in INTERACTION_SCOPES or not action_name or scope == "none":
        return False
    if action_name in {
        "dwell", "watch", "watch_video", "scroll", "safe_swipe",
        "scroll_next", "scroll_feed",
    }:
        return scope in {"full", "scroll_only"}
    return scope == "full"


def raw_page_category(raw_page_type: str) -> str:
    return RAW_PAGE_CATEGORIES.get(str(raw_page_type or ""), "unsupported")


def effective_page_family(raw_page_type: str, page_family: str) -> str:
    family = str(page_family or "")
    if family:
        return family
    return (
        "feed_video"
        if raw_page_category(raw_page_type) in IDENTITY_CATEGORIES
        else "unknown_blocked"
    )


def action_binding(
    *,
    page_family: str,
    video_identity: str = "",
    content_structure_fingerprint: str = "",
    action_binding_method: str = "",
    action_binding_value: str = "",
) -> tuple[str, str]:
    if page_family not in ACTION_PAGE_FAMILIES:
        return "", ""
    method = str(action_binding_method or "")
    value = str(action_binding_value or "")
    if method and value:
        return method, value
    if page_family == "feed_interstitial":
        return "content_structure_fingerprint", str(content_structure_fingerprint or "")
    return "video_identity", str(video_identity or "")


def dwell_source_for(page_family: str) -> str:
    if page_family == "feed_video":
        return "feed_video"
    return "feed_interstitial_ms" if page_family == "feed_interstitial" else ""


def confirmation_method_for(page_family: str, action_binding_method: str) -> str:
    if (
        page_family not in ACTION_PAGE_FAMILIES
        or action_binding_method not in {"video_identity", "content_structure_fingerprint"}
    ):
        return ""
    if page_family == "feed_interstitial":
        return "interstitial_transition" if action_binding_method == "content_structure_fingerprint" else ""
    if action_binding_method == "content_structure_fingerprint":
        return "content_structure_transition"
    return "video_identity"


def page_structure_safety_supported(
    *,
    vertical_feed_container_present: bool,
    bottom_feed_navigation_present: bool,
    blocking_overlay_present: bool,
    editable_field_present: bool,
    risk_control_present: bool,
) -> bool:
    return bool(
        vertical_feed_container_present
        and bottom_feed_navigation_present
        and not blocking_overlay_present
        and not editable_field_present
        and not risk_control_present
    )


def _cacheable_binding(
    *,
    category: str,
    family: str,
    safe_swipe_supported: bool,
    action_binding_method: str,
    action_binding_value: str,
    video_identity: str,
    content_structure_fingerprint: str,
) -> bool:
    return bool(
        safe_swipe_supported
        and (
            family == "feed_video"
            and category in IDENTITY_CATEGORIES
            and action_binding_method == "video_identity"
            and action_binding_value
            and action_binding_value == video_identity
            or family == "feed_video"
            and category in FINGERPRINT_CATEGORIES
            and action_binding_method == "content_structure_fingerprint"
            and action_binding_value
            and action_binding_value == content_structure_fingerprint
            or family == "feed_interstitial"
            and action_binding_method == "content_structure_fingerprint"
            and action_binding_value
            and action_binding_value == content_structure_fingerprint
        )
    )


def resolve_feed_action_contract(
    *,
    raw_page_type: str,
    mapped_page_type: str,
    video_identity: str,
    content_structure_fingerprint: str,
    foreground_reliable: bool,
    vertical_feed_container_present: bool,
    bottom_feed_navigation_present: bool,
    recoverable: bool,
    risk_control_present: bool,
    blocking_overlay_present: bool,
    editable_field_present: bool,
    gesture_channel_supported: bool,
    normal_video_evidence_strong: bool = False,
    commercial_structure_conflict: bool = False,
    classification_confidence: float = 0.0,
) -> FeedActionContract:
    category = raw_page_category(raw_page_type)
    identity = str(video_identity or "")
    fingerprint = str(content_structure_fingerprint or "")
    common_safety = bool(
        foreground_reliable
        and not recoverable
        and gesture_channel_supported
        and page_structure_safety_supported(
            vertical_feed_container_present=vertical_feed_container_present,
            bottom_feed_navigation_present=bottom_feed_navigation_present,
            blocking_overlay_present=blocking_overlay_present,
            editable_field_present=editable_field_present,
            risk_control_present=risk_control_present,
        )
    )
    fingerprint_safety = bool(common_safety and fingerprint)

    if risk_control_present:
        family, reason = "risk_blocked", "risk_control_present"
    elif recoverable:
        family, reason = "recoverable_child", "recoverable_child_structure"
    elif category == "commercial_feed":
        if fingerprint_safety:
            family, reason = "feed_interstitial", "verified_commercial_feed_safe_channel"
        else:
            family, reason = "unknown_blocked", "commercial_feed_safe_channel_incomplete"
    elif category == "degraded_feed":
        if fingerprint_safety:
            family, reason = "feed_video", "verified_degraded_feed_safe_channel"
        else:
            family, reason = "unknown_blocked", "degraded_feed_safe_channel_incomplete"
    elif category == "live_preview" and identity:
        family, reason = "feed_video", "feed_video_identity_supported"
    elif category == "live_preview":
        if fingerprint_safety:
            family, reason = "feed_video", "verified_live_preview_feed_safe_channel"
        else:
            family, reason = "unknown_blocked", "live_preview_feed_safe_channel_incomplete"
    elif category == "ordinary_feed" and identity:
        family, reason = "feed_video", "feed_video_identity_supported"
    elif category == "ordinary_feed" and fingerprint_safety:
        family, reason = "feed_video", "verified_ordinary_feed_safe_channel"
    elif mapped_page_type == "feed" and identity:
        family, reason = "feed_video", "feed_video_identity_supported"
    elif category == "safe_unknown" and not identity and fingerprint_safety:
        family, reason = "feed_video", "verified_unknown_feed_safe_channel"
    else:
        family, reason = "unknown_blocked", "insufficient_page_capability_evidence"

    fingerprint_binding = bool(
        family == "feed_interstitial"
        or family == "feed_video"
        and category in FINGERPRINT_CATEGORIES
        and not identity
    )
    method = (
        "video_identity"
        if family == "feed_video" and identity
        else "content_structure_fingerprint"
        if fingerprint_binding and fingerprint
        else ""
    )
    value = (
        identity
        if method == "video_identity"
        else fingerprint
        if method == "content_structure_fingerprint"
        else ""
    )
    safe_swipe = bool(
        family == "feed_video"
        and identity
        and common_safety
        or family == "feed_video"
        and fingerprint_binding
        and fingerprint_safety
        or family == "feed_interstitial"
        and gesture_channel_supported
    )
    cacheable = _cacheable_binding(
        category=category,
        family=family,
        safe_swipe_supported=safe_swipe,
        action_binding_method=method,
        action_binding_value=value,
        video_identity=identity,
        content_structure_fingerprint=fingerprint,
    )
    confirmation = confirmation_method_for(family, method)
    interaction_scope = (
        "full"
        if safe_swipe
        and category == "ordinary_feed"
        and bool(normal_video_evidence_strong)
        and not bool(commercial_structure_conflict)
        and bool(identity)
        and float(classification_confidence or 0.0)
        >= FULL_CLASSIFICATION_CONFIDENCE_THRESHOLD
        else "scroll_only"
        if safe_swipe
        else "none"
    )
    allow_dwell = bool(dwell_source_for(family) and interaction_scope != "none")
    allow_scroll = feed_action_allowed(interaction_scope, "scroll")
    return FeedActionContract(
        raw_page_category=category,
        page_family=family,
        interaction_scope=interaction_scope,
        allow_dwell=allow_dwell,
        allow_scroll=allow_scroll,
        action_binding_method=method,
        action_binding_value=value,
        dwell_source=dwell_source_for(family),
        safe_swipe_supported=safe_swipe,
        cacheable_for_action=cacheable,
        confirmation_method=confirmation,
        reason=reason,
        block_reason="" if safe_swipe else reason,
        interaction_block_reason=(
            "" if interaction_scope == "full"
            else f"interaction_scope_{interaction_scope}"
        ),
        required_safety_evidence=COMMON_SAFETY_EVIDENCE,
    )


def action_cacheable_for_result(
    *,
    raw_page_type: str,
    page_family: str,
    safe_swipe_supported: bool,
    action_binding_method: str,
    action_binding_value: str,
    video_identity: str,
    content_structure_fingerprint: str,
) -> bool:
    category = raw_page_category(raw_page_type)
    family = effective_page_family(raw_page_type, page_family)
    method, value = action_binding(
        page_family=family,
        video_identity=video_identity,
        content_structure_fingerprint=content_structure_fingerprint,
        action_binding_method=action_binding_method,
        action_binding_value=action_binding_value,
    )
    return _cacheable_binding(
        category=category,
        family=family,
        safe_swipe_supported=safe_swipe_supported,
        action_binding_method=method,
        action_binding_value=value,
        video_identity=video_identity,
        content_structure_fingerprint=content_structure_fingerprint,
    )


def action_business_authorized(
    *,
    raw_page_type: str,
    page_family: str,
    action_binding_method: str,
    action_binding_value: str,
    video_signature: str,
    video_signature_full: str,
    video_identity_signature: str,
    video_signature_confidence: float,
    signature_confidence_threshold: float,
    content_structure_fingerprint: str,
    page_confidence: float,
    safe_swipe_supported: bool,
    transition_fingerprint_supported: bool,
    vertical_feed_container_present: bool,
    bottom_feed_navigation_present: bool,
    blocking_overlay_present: bool,
    editable_field_present: bool,
    risk_control_present: bool,
    interaction_scope: str = "scroll_only",
    action_type: str = "scroll",
) -> bool:
    if not feed_action_allowed(interaction_scope, action_type):
        return False
    category = raw_page_category(raw_page_type)
    family = effective_page_family(raw_page_type, page_family)
    method, value = action_binding(
        page_family=family,
        video_identity=video_identity_signature,
        content_structure_fingerprint=content_structure_fingerprint,
        action_binding_method=action_binding_method,
        action_binding_value=action_binding_value,
    )
    common_safety = bool(
        safe_swipe_supported
        and page_structure_safety_supported(
            vertical_feed_container_present=vertical_feed_container_present,
            bottom_feed_navigation_present=bottom_feed_navigation_present,
            blocking_overlay_present=blocking_overlay_present,
            editable_field_present=editable_field_present,
            risk_control_present=risk_control_present,
        )
    )
    if not common_safety:
        return False
    if method == "content_structure_fingerprint":
        return bool(
            (
                family == "feed_interstitial"
                or family == "feed_video"
                and category in FINGERPRINT_CATEGORIES
                and category != "commercial_feed"
            )
            and page_confidence >= .80
            and transition_fingerprint_supported
            and value
            and value == content_structure_fingerprint
        )
    return bool(
        family == "feed_video"
        and category in IDENTITY_CATEGORIES
        and method == "video_identity"
        and value
        and value == video_identity_signature
        and video_signature
        and video_signature_full
        and video_identity_signature
        and video_signature_confidence >= signature_confidence_threshold
    )
