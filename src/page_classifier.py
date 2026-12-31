from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import time
from xml.etree import ElementTree

from app_state import AppForegroundState
from config import DEFAULT_DOUYIN_PACKAGE_ALLOWLIST
from foreground_verifier import ForegroundEvidence, verify_foreground
from page_anchor_classifier import AnchorScores, score_page_snapshot
from page_snapshot import PageSnapshot, SYSTEM_OVERLAY_PREFIXES, build_page_snapshot
from shop_page_detector import detect_shop_page
from ui_fingerprint import TargetMatch, parse_ui_xml


class PageKind(str, Enum):
    HOME_FEED_VIDEO = "home_feed_video"
    HOME_FEED_VIDEO_DEGRADED = "home_feed_video_degraded"
    HOME_FEED_AD_OVERLAY = "home_feed_ad_overlay"
    HOME_FEED_COMMERCIAL_CARD = "home_feed_commercial_card"
    HOME_FEED_LIVE_PREVIEW_CARD = "home_feed_live_preview_card"
    AMBIGUOUS_HOME_FEED = "ambiguous_home_feed"
    LIVE_PREVIEW_IN_FEED = "live_preview_in_feed"
    LIVE_ROOM = "live_room"
    AD_PAGE = "ad_page"
    AD_ACTION_SHEET = "ad_action_sheet"
    FEED_MORE_ACTION_SHEET = "feed_more_action_sheet"
    COMMENT_PANEL = "comment_panel"
    COMMENT_PANEL_DEGRADED = "comment_panel_degraded"
    AMBIGUOUS_COMMENT_PANEL = "ambiguous_comment_panel"
    PROFILE_PAGE = "profile_page"
    PROFILE_PAGE_DEGRADED = "profile_page_degraded"
    AMBIGUOUS_PROFILE_PAGE = "ambiguous_profile_page"
    SEARCH_PAGE = "search_page"
    SEARCH_PAGE_DEGRADED = "search_page_degraded"
    AMBIGUOUS_SEARCH_PAGE = "ambiguous_search_page"
    SHOP_PAGE = "shop_page"
    SETTINGS_PAGE = "settings_page"
    PUBLISH_PAGE = "publish_page"
    WALLET_PAGE = "wallet_page"
    SYSTEM_POPUP = "system_popup"
    LOADING_OR_BLANK = "loading_or_blank"
    NOT_DOUYIN_FOREGROUND = "not_douyin_foreground"
    UNKNOWN_HIGH_RISK = "unknown_high_risk"
    UNKNOWN = "unknown"


ACTION_SHEET_TERMS = {
    "不喜欢", "喜欢该广告", "举报", "服务反馈与投诉", "我要投广告",
    "为什么看到此广告", "私信给朋友", "缓存视频", "建群分享", "合拍",
}
AD_ACTION_SHEET_TERMS = {"喜欢该广告", "服务反馈与投诉", "我要投广告", "为什么看到此广告"}


def editable_field_state(
    raw_xml: str | None,
    snapshot: PageSnapshot | None = None,
) -> tuple[bool, bool, bool]:
    """Return editable-present, active/input-capable, and password state.

    Missing focus metadata stays fail-closed.  A field is considered passive only
    when focusable, focused, and password are all explicitly false.
    """
    snapshot_editable = bool(
        snapshot
        and any("edittext" in (node.class_name or "").lower() for node in snapshot.nodes)
    )
    if not raw_xml:
        return snapshot_editable, snapshot_editable, False
    try:
        root = ElementTree.fromstring(raw_xml)
    except ElementTree.ParseError:
        return snapshot_editable, snapshot_editable, False

    editable_present = False
    active_editable_present = False
    password_present = False
    for node in root.iter():
        attributes = node.attrib
        password = str(attributes.get("password") or "").lower()
        if password == "true":
            password_present = True
        if "edittext" not in str(attributes.get("class") or "").lower():
            continue
        editable_present = True
        explicitly_passive = (
            str(attributes.get("focusable") or "").lower() == "false"
            and str(attributes.get("focused") or "").lower() == "false"
            and password == "false"
        )
        if not explicitly_passive:
            active_editable_present = True
    return editable_present, active_editable_present, password_present


@dataclass(frozen=True)
class PageClassification:
    page_type: str = PageKind.UNKNOWN.value
    page_type_reason: str = "unknown"
    is_supported_video_page: bool = False
    is_transient_page: bool = False
    parse_elapsed_seconds: float = 0.0
    classify_elapsed_seconds: float = 0.0
    matched_keywords: list[str] | None = None
    key_text_samples: list[str] | None = None
    home_feed_video_confidence: float = 0.0
    live_room_confidence: float = 0.0
    ad_page_confidence: float = 0.0
    classification_source: str = "rules"
    confidence: float = 0.0
    strong_live_keywords: list[str] | None = None
    weak_live_keywords: list[str] | None = None
    home_feed_degraded: bool = False
    ambiguous_home_feed: bool = False
    live_preview_in_feed: bool = False
    classification_suspect: bool = False
    suspect_reason: str | None = None
    page_evidence: dict[str, dict] | None = None


def _texts_from_xml(raw_xml: str | None) -> tuple[str, int, float, list[str]]:
    start = time.monotonic()
    if not raw_xml:
        return "", 0, time.monotonic() - start, []
    nodes = parse_ui_xml(raw_xml)
    parts: list[str] = []
    samples: list[str] = []
    for node in nodes:
        node_parts = [value for value in (node.text, node.content_desc, node.resource_id, node.class_name) if value]
        parts.extend(node_parts)
        sample = " ".join(value for value in (node.text, node.content_desc, node.resource_id) if value).strip()
        if sample and len(samples) < 20:
            samples.append(sample[:120])
    return " ".join(parts).lower(), len(nodes), time.monotonic() - start, samples


def _all_home_targets_found(matches: dict[str, TargetMatch]) -> bool:
    targets = ["sidebar_menu", "search_button", "like_button", "comment_button", "favorite_button", "share_button"]
    return all(matches.get(target) and matches[target].status == "FOUND" for target in targets)


def _classify(
    kind: PageKind,
    reason: str,
    transient: bool = False,
    parse_elapsed_seconds: float = 0.0,
    classify_started_at: float | None = None,
    matched_keywords: list[str] | None = None,
    key_text_samples: list[str] | None = None,
    home_feed_video_confidence: float = 0.0,
    live_room_confidence: float = 0.0,
    ad_page_confidence: float = 0.0,
    classification_source: str = "rules",
    confidence: float = 0.0,
    strong_live_keywords: list[str] | None = None,
    weak_live_keywords: list[str] | None = None,
    home_feed_degraded: bool = False,
    ambiguous_home_feed: bool = False,
    live_preview_in_feed: bool = False,
    classification_suspect: bool = False,
    suspect_reason: str | None = None,
    page_evidence: dict[str, dict] | None = None,
) -> PageClassification:
    classify_elapsed = time.monotonic() - classify_started_at if classify_started_at else 0.0
    return PageClassification(
        page_type=kind.value,
        page_type_reason=reason,
        is_supported_video_page=kind in {
            PageKind.HOME_FEED_VIDEO,
            PageKind.HOME_FEED_VIDEO_DEGRADED,
            PageKind.HOME_FEED_AD_OVERLAY,
            PageKind.HOME_FEED_COMMERCIAL_CARD,
            PageKind.HOME_FEED_LIVE_PREVIEW_CARD,
            PageKind.AMBIGUOUS_HOME_FEED,
            PageKind.LIVE_PREVIEW_IN_FEED,
            PageKind.AMBIGUOUS_SEARCH_PAGE,
        },
        is_transient_page=transient,
        parse_elapsed_seconds=parse_elapsed_seconds,
        classify_elapsed_seconds=classify_elapsed,
        matched_keywords=matched_keywords or [],
        key_text_samples=key_text_samples or [],
        home_feed_video_confidence=max(0.0, min(1.0, home_feed_video_confidence)),
        live_room_confidence=max(0.0, min(1.0, live_room_confidence)),
        ad_page_confidence=max(0.0, min(1.0, ad_page_confidence)),
        classification_source=classification_source,
        confidence=max(0.0, min(1.0, confidence)),
        strong_live_keywords=strong_live_keywords or [],
        weak_live_keywords=weak_live_keywords or [],
        home_feed_degraded=home_feed_degraded,
        ambiguous_home_feed=ambiguous_home_feed,
        live_preview_in_feed=live_preview_in_feed,
        classification_suspect=classification_suspect,
        suspect_reason=suspect_reason,
        page_evidence=page_evidence or {},
    )


def _secondary_page_kind(
    evidence_name: str,
    evidence: dict,
    confirmed: PageKind,
    degraded: PageKind,
    ambiguous: PageKind,
    scoring_config: dict | None,
) -> PageKind | None:
    defaults = (scoring_config or {}).get("global_defaults", {}) if isinstance(scoring_config, dict) else {}
    confirmed_threshold = float(defaults.get("secondary_page_confirmed_threshold", 0.75))
    degraded_threshold = float(defaults.get("secondary_page_degraded_threshold", 0.60))
    ambiguous_threshold = float(defaults.get("secondary_page_ambiguous_threshold", 0.45))
    score = float(evidence.get("total_score", 0.0))
    strong_count = int(evidence.get("strong_evidence_count", 0))
    matched = set(evidence.get("matched_features", []))
    if score >= confirmed_threshold and strong_count >= 3:
        return confirmed
    if evidence_name == "search_page" and "top_edittext" not in matched:
        return ambiguous if score >= ambiguous_threshold or strong_count >= 1 else None
    if evidence_name == "comment_panel" and "bottom_edittext" not in matched:
        return ambiguous if score >= ambiguous_threshold or strong_count >= 1 else None
    if score >= degraded_threshold and strong_count >= 2:
        return degraded
    if score >= ambiguous_threshold or strong_count >= 1:
        return ambiguous
    return None


def _secondary_page_band(
    kind: PageKind,
    confirmed: PageKind,
    degraded: PageKind,
    ambiguous: PageKind,
) -> str:
    if kind == confirmed:
        return "confirmed"
    if kind == degraded:
        return "degraded"
    if kind == ambiguous:
        return "ambiguous"
    return "insufficient"


def _is_confirmed_comment_panel_overlay(
    evidence: dict,
    scoring_config: dict | None,
) -> bool:
    kind = _secondary_page_kind(
        "comment_panel",
        evidence,
        PageKind.COMMENT_PANEL,
        PageKind.COMMENT_PANEL_DEGRADED,
        PageKind.AMBIGUOUS_COMMENT_PANEL,
        scoring_config,
    )
    matched = set(evidence.get("matched_features", []))
    return bool(
        kind == PageKind.COMMENT_PANEL
        and "bottom_edittext" in matched
        and "comment_tool_group" in matched
        and matched
        & {
            "comment_semantic",
            "reply_list_structure",
            "input_tools_same_parent",
        }
    )


def classify_page(
    raw_xml: str | None = None,
    matches: dict[str, TargetMatch] | None = None,
    app_state: AppForegroundState | None = None,
    snapshot: PageSnapshot | None = None,
    anchor_scores: AnchorScores | None = None,
    foreground_evidence: ForegroundEvidence | None = None,
    scoring_config: dict | None = None,
) -> PageClassification:
    started = time.monotonic()
    matches = matches or {}
    if snapshot is None:
        snapshot = build_page_snapshot("unknown", raw_xml, matches, app_state)
    if foreground_evidence is None:
        if app_state and app_state.is_foreground_known and not app_state.is_douyin_foreground and snapshot.douyin_node_ratio < 0.25:
            return _classify(PageKind.NOT_DOUYIN_FOREGROUND, f"foreground_package:{app_state.package_name}", classify_started_at=started, classification_source="app_state")
        if app_state:
            class _Cfg:
                douyin_package_allowlist = list(DEFAULT_DOUYIN_PACKAGE_ALLOWLIST)
                overlay_package_allowlist = []
                adb_path = None
                app_state_timeout_seconds = 1.2
            foreground_evidence = verify_foreground(snapshot.serial, _Cfg(), app_state, snapshot, force_dumpsys=False)  # type: ignore[arg-type]
    if foreground_evidence and foreground_evidence.final_foreground_status == "not_douyin_foreground":
        return _classify(PageKind.NOT_DOUYIN_FOREGROUND, foreground_evidence.reason, classify_started_at=started, classification_source="foreground_evidence", confidence=foreground_evidence.confidence)

    text, node_count, parse_elapsed, key_text_samples = _texts_from_xml(raw_xml) if raw_xml is not None else (" ".join(snapshot.key_text_samples).lower(), snapshot.node_count, 0.0, snapshot.key_text_samples)
    if not raw_xml and snapshot.node_count == 0:
        return _classify(PageKind.LOADING_OR_BLANK, "low_node_count:0", transient=True, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, classification_source="xml_node_count")
    if snapshot.node_count == 0:
        return _classify(PageKind.LOADING_OR_BLANK, f"low_node_count:{node_count}", transient=True, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, classification_source="xml_node_count")
    # Permission ownership comes from system controls, not words in a video caption.
    # Generic Android/OEM AlertDialog IDs need not contain "permission".
    system_controls = {
        str(node.text or node.content_desc or "").strip()
        for node in snapshot.nodes
        if str(node.package_name or "").startswith(SYSTEM_OVERLAY_PREFIXES)
        and node.enabled
        and (node.clickable or "button" in str(node.class_name or "").lower())
    }
    if (
        system_controls & {"允许", "始终允许", "仅使用期间允许", "仅在使用该应用时允许", "仅此一次"}
        and system_controls & {"拒绝", "不允许"}
    ):
        return _classify(
            PageKind.UNKNOWN_HIGH_RISK, "system_permission_controls_before_feed",
            parse_elapsed_seconds=parse_elapsed, classify_started_at=started,
            matched_keywords=sorted(system_controls), key_text_samples=key_text_samples,
            classification_source="system_permission_controls", confidence=1.0,
        )
    action_sheet_hits = sorted(term for term in ACTION_SHEET_TERMS if term in text)
    if len(action_sheet_hits) >= 2:
        kind = PageKind.AD_ACTION_SHEET if AD_ACTION_SHEET_TERMS.intersection(action_sheet_hits) else PageKind.FEED_MORE_ACTION_SHEET
        return _classify(
            kind,
            f"action_sheet_multi_keyword:{len(action_sheet_hits)}",
            transient=True,
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=action_sheet_hits,
            key_text_samples=key_text_samples,
            classification_source="action_sheet_keywords",
            confidence=min(1.0, 0.55 + len(action_sheet_hits) * 0.1),
        )
    if anchor_scores is None:
        anchor_scores = score_page_snapshot(snapshot, foreground_evidence, scoring_config)

    all_found = _all_home_targets_found(matches) or snapshot.controls_found_count >= 6
    home_threshold = (scoring_config or {}).get("global_defaults", {}).get("home_feed_threshold", 0.78) if isinstance(scoring_config, dict) else 0.78
    degraded_threshold = (scoring_config or {}).get("global_defaults", {}).get("home_feed_degraded_threshold", 0.62) if isinstance(scoring_config, dict) else 0.62
    live_threshold = (scoring_config or {}).get("global_defaults", {}).get("live_room_threshold", 0.72) if isinstance(scoring_config, dict) else 0.72
    skeleton_high = anchor_scores.feed_skeleton_score >= degraded_threshold or snapshot.feed_skeleton_present
    share_structural_found = snapshot.right_rail_disambiguation.get("share_button_final_status") in {"FOUND", "STRUCTURAL_FOUND"}
    effective_controls_found = snapshot.controls_found_count + (1 if share_structural_found and snapshot.controls_status.get("share_button") != "FOUND" else 0)
    feed_shell = anchor_scores.page_evidence.get("feed_shell_v2", {})
    safe_feed_shell = bool(
        feed_shell.get("feed_shell_present")
        and not feed_shell.get("profile_layout_evidence")
        and not feed_shell.get("live_room_layout_evidence")
    )
    generic_feed_shell_present = bool(
        feed_shell.get("vertical_feed_container_present")
        and snapshot.feed_top_nav_present
        and snapshot.feed_bottom_tab_present
        and snapshot.feed_skeleton_present
        and int(feed_shell.get("social_action_count", 0) or 0) >= 2
        and not feed_shell.get("profile_layout_evidence")
        and not feed_shell.get("live_room_layout_evidence")
    )
    feed_shell["generic_feed_shell_present"] = generic_feed_shell_present
    generic_unknown_visual_skin = bool(
        generic_feed_shell_present and not safe_feed_shell
    )
    strong_normal_feed_evidence = bool(
        safe_feed_shell
        and (
            feed_shell.get("normal_video_spine_strong")
            or feed_shell.get("normal_video_evidence_strong")
        )
    )

    risk_semantics = " ".join(
        " ".join(
            value
            for value in (node.resource_id, node.class_name)
            if value
        )
        for node in snapshot.nodes
    ).lower()
    risk_markers = (
        "captcha", "verification", "verify_input", "sms_code", "login",
        "password", "pay_password", "payment_confirm", "confirm_payment",
        "order_submit", "submit_order", "checkout", "shipping_address_edit",
        "address_edit", "account_security", "permission",
        "publish_editor", "post_editor",
    )
    risk_hits = [marker for marker in risk_markers if marker in risk_semantics]
    editable_field_present, active_editable_present, password_field_present = editable_field_state(
        raw_xml,
        snapshot,
    )
    blocking_editable_present = bool(
        active_editable_present
        or password_field_present
        or (
            editable_field_present
            and not (strong_normal_feed_evidence or generic_feed_shell_present)
        )
    )
    if risk_hits:
        return _classify(
            PageKind.UNKNOWN_HIGH_RISK,
            "risk_structure_before_feed",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=risk_hits,
            key_text_samples=key_text_samples,
            classification_source="risk_structure",
            confidence=1.0,
            classification_suspect=True,
            suspect_reason="risk_structure",
            page_evidence=anchor_scores.page_evidence,
        )

    comment_overlay_evidence = anchor_scores.page_evidence.get("comment_panel", {})
    if _is_confirmed_comment_panel_overlay(comment_overlay_evidence, scoring_config):
        comment_overlay_evidence["confidence_band"] = "confirmed"
        comment_overlay_evidence["final_page_kind"] = PageKind.COMMENT_PANEL.value
        comment_score = float(comment_overlay_evidence.get("total_score", 0.0))
        return _classify(
            PageKind.COMMENT_PANEL,
            f"confirmed_comment_panel_overlay:{comment_score:.2f}",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(comment_overlay_evidence.get("matched_features", [])),
            key_text_samples=key_text_samples,
            classification_source="page_specific_anchor_scores",
            confidence=comment_score,
            page_evidence=anchor_scores.page_evidence,
        )

    live_internal_evidence = anchor_scores.page_evidence.get("live_room_internal_v0", {})
    live_internal_score = float(live_internal_evidence.get("total_score", 0.0))
    live_internal_threshold = float(live_internal_evidence.get("confirmed_threshold", 0.76))
    live_internal_strong_count = int(live_internal_evidence.get("strong_evidence_count", 0))
    live_internal_subtype = str(live_internal_evidence.get("subtype", "unknown"))
    if (
        live_internal_score >= live_internal_threshold
        and live_internal_strong_count >= 4
        and live_internal_subtype in {"commerce", "entertainment"}
    ):
        live_internal_evidence["final_page_kind"] = PageKind.LIVE_ROOM.value
        return _classify(
            PageKind.LIVE_ROOM,
            f"live_room_internal_v0:{live_internal_subtype}:{live_internal_score:.2f}",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(live_internal_evidence.get("matched_features", [])),
            key_text_samples=key_text_samples,
            live_room_confidence=live_internal_score,
            classification_source="page_specific_anchor_scores",
            confidence=live_internal_score,
            strong_live_keywords=anchor_scores.strong_live_keywords,
            weak_live_keywords=anchor_scores.weak_live_keywords,
            page_evidence=anchor_scores.page_evidence,
        )

    if anchor_scores.true_live_room_score >= live_threshold and anchor_scores.feed_skeleton_score < degraded_threshold and not snapshot.feed_skeleton_present:
        return _classify(PageKind.LIVE_ROOM, f"true_live_room_evidence:{','.join(anchor_scores.strong_live_keywords[:3])}", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=anchor_scores.strong_live_keywords + anchor_scores.weak_live_keywords, key_text_samples=key_text_samples, live_room_confidence=anchor_scores.true_live_room_score, classification_source="anchor_scores", confidence=anchor_scores.true_live_room_score, strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords)

    secondary_pages = (
        ("comment_panel", PageKind.COMMENT_PANEL, PageKind.COMMENT_PANEL_DEGRADED, PageKind.AMBIGUOUS_COMMENT_PANEL, 0),
        ("search_page", PageKind.SEARCH_PAGE, PageKind.SEARCH_PAGE_DEGRADED, PageKind.AMBIGUOUS_SEARCH_PAGE, 1),
        ("profile_page", PageKind.PROFILE_PAGE, PageKind.PROFILE_PAGE_DEGRADED, PageKind.AMBIGUOUS_PROFILE_PAGE, 2),
    )
    candidates: list[dict] = []
    for evidence_name, confirmed_kind, degraded_kind, ambiguous_kind, priority in secondary_pages:
        evidence = anchor_scores.page_evidence.get(evidence_name, {})
        kind = _secondary_page_kind(evidence_name, evidence, confirmed_kind, degraded_kind, ambiguous_kind, scoring_config)
        if kind is None:
            continue
        band = _secondary_page_band(kind, confirmed_kind, degraded_kind, ambiguous_kind)
        evidence["confidence_band"] = band
        candidates.append(
            {
                "evidence_name": evidence_name,
                "kind": kind,
                "ambiguous_kind": ambiguous_kind,
                "band": band,
                "priority": priority,
                "score": float(evidence.get("total_score", 0.0)),
                "evidence": evidence,
            }
        )
    deferred_secondary = None
    if candidates:
        band_rank = {"confirmed": 3, "degraded": 2, "ambiguous": 1, "insufficient": 0}
        selected = min(
            candidates,
            key=lambda item: (
                -band_rank[item["band"]],
                item["priority"],
                -item["score"],
            ),
        )
        if blocking_editable_present and selected["band"] != "confirmed":
            return _classify(
                PageKind.UNKNOWN_HIGH_RISK,
                "unconfirmed_editable_page_before_feed",
                parse_elapsed_seconds=parse_elapsed,
                classify_started_at=started,
                key_text_samples=key_text_samples,
                classification_source="risk_structure",
                confidence=1.0,
                classification_suspect=True,
                suspect_reason="editable_field",
                page_evidence=anchor_scores.page_evidence,
            )
        if selected["band"] != "confirmed":
            deferred_secondary = selected
        else:
            evidence = selected["evidence"]
            kind = selected["kind"]
            ambiguous_kind = selected["ambiguous_kind"]
            evidence_name = selected["evidence_name"]
            evidence["final_page_kind"] = kind.value
            matched = list(evidence.get("matched_features", []))
            return _classify(
                kind,
                f"{evidence_name}_multi_evidence:{selected['score']:.2f}",
                parse_elapsed_seconds=parse_elapsed,
                classify_started_at=started,
                matched_keywords=matched,
                key_text_samples=key_text_samples,
                classification_source="page_specific_anchor_scores",
                confidence=selected["score"],
                classification_suspect=kind in {ambiguous_kind},
                suspect_reason=kind.value if kind == ambiguous_kind else None,
                page_evidence=anchor_scores.page_evidence,
            )

    if blocking_editable_present:
        return _classify(
            PageKind.UNKNOWN_HIGH_RISK,
            "editable_field_before_feed",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            key_text_samples=key_text_samples,
            classification_source="risk_structure",
            confidence=1.0,
            classification_suspect=True,
            suspect_reason="editable_field",
            page_evidence=anchor_scores.page_evidence,
        )

    system_popup_keywords = ["允许", "拒绝", "权限", "始终允许", "仅使用期间允许", "系统界面", "无响应", "等待", "关闭应用"]
    system_popup_hits = [keyword for keyword in system_popup_keywords if keyword.lower() in text]
    if system_popup_hits and snapshot.system_overlay_node_ratio >= 0.20:
        return _classify(PageKind.SYSTEM_POPUP, "system_popup_keywords", transient=True, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=system_popup_hits, key_text_samples=key_text_samples, classification_suspect=True, suspect_reason="system_popup")

    shop_result = detect_shop_page(raw_xml)
    if shop_result["is_shop"]:
        shop_evidence = {
            field: shop_result[field]
            for field in (
                "score",
                "threshold",
                "positive_group_count",
                "positive_groups",
                "matched_groups",
                "missing_groups",
                "counter_evidence",
            )
        }
        anchor_scores.page_evidence["shop_universal"] = shop_evidence
        return _classify(
            PageKind.SHOP_PAGE,
            f"shop_page_universal:{shop_result['positive_group_count']}_of_4",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(shop_result["matched_groups"]),
            key_text_samples=key_text_samples,
            classification_source="shop_universal",
            confidence=float(shop_result["score"]) / 4.0,
            page_evidence=anchor_scores.page_evidence,
        )

    if safe_feed_shell and feed_shell.get("strong_live_entry_present"):
        feed_shell["final_page_kind"] = PageKind.LIVE_PREVIEW_IN_FEED.value
        return _classify(
            PageKind.LIVE_PREVIEW_IN_FEED,
            "feed_shell_strong_live_entry",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=snapshot.live_preview_markers,
            key_text_samples=key_text_samples,
            home_feed_video_confidence=anchor_scores.feed_skeleton_score,
            live_room_confidence=anchor_scores.true_live_room_score,
            classification_source="feed_shell_v2",
            confidence=max(anchor_scores.live_preview_score, anchor_scores.feed_skeleton_score, 0.80),
            strong_live_keywords=anchor_scores.strong_live_keywords,
            weak_live_keywords=anchor_scores.weak_live_keywords,
            live_preview_in_feed=True,
            home_feed_degraded=True,
            page_evidence=anchor_scores.page_evidence,
        )

    stable_feed_without_normal_spine = bool(
        safe_feed_shell
        and feed_shell.get("stable_feed_content_present")
        and not feed_shell.get("normal_video_spine_strong")
        and not feed_shell.get("normal_video_evidence_strong")
    )
    commercial_reason = (
        str(feed_shell.get("classifier_reason") or "feed_shell_structured_commercial")
        if safe_feed_shell and feed_shell.get("commercial_evidence_strong")
        else "feed_shell_stable_missing_normal_video_spine"
        if stable_feed_without_normal_spine
        else ""
    )
    if commercial_reason:
        feed_kind = (
            PageKind.HOME_FEED_AD_OVERLAY
            if feed_shell.get("ad_overlay_present")
            else PageKind.HOME_FEED_COMMERCIAL_CARD
        )
        feed_shell["final_page_kind"] = feed_kind.value
        return _classify(
            feed_kind,
            commercial_reason,
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(feed_shell.get("bottom_nav_items_detected", [])),
            key_text_samples=key_text_samples,
            home_feed_video_confidence=max(anchor_scores.home_feed_score, anchor_scores.feed_skeleton_score),
            ad_page_confidence=max(anchor_scores.ad_page_score, 0.80),
            classification_source="feed_shell_v2",
            confidence=max(anchor_scores.confidence, 0.80),
            home_feed_degraded=True,
            page_evidence=anchor_scores.page_evidence,
        )

    if (
        not generic_unknown_visual_skin
        and (
            feed_shell.get("normal_video_spine_strong")
            or feed_shell.get("normal_video_evidence_strong")
            or all_found
            or (effective_controls_found >= 6 and share_structural_found and skeleton_high)
        )
    ):
        if feed_shell.get("normal_video_evidence_strong"):
            reason, source, confidence = "feed_shell_normal_video_evidence", "feed_shell_v2", 1.0
        elif feed_shell.get("normal_video_spine_strong"):
            reason, source, confidence = (
                "feed_shell_normal_video_spine",
                "feed_shell_v2",
                float(feed_shell.get("normal_video_spine_score", 0.0) or 0.0),
            )
        else:
            reason = "home_targets_all_found" if all_found else "home_targets_structural_share_found"
            source, confidence = "controls_all_found", 1.0
        return _classify(PageKind.HOME_FEED_VIDEO, reason, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, home_feed_video_confidence=confidence, classification_source=source, confidence=confidence, strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords, page_evidence=anchor_scores.page_evidence)

    if (
        not generic_unknown_visual_skin
        and effective_controls_found >= 4
        and effective_controls_found < 6
        and skeleton_high
        and anchor_scores.right_action_rail_score >= 0.55
    ):
        return _classify(PageKind.HOME_FEED_VIDEO_DEGRADED, "home_feed_anchor_degraded", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, home_feed_video_confidence=max(anchor_scores.home_feed_score, anchor_scores.feed_skeleton_score), classification_source="anchor_scores", confidence=anchor_scores.confidence, strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords, home_feed_degraded=True, live_preview_in_feed=anchor_scores.live_preview_in_feed, page_evidence=anchor_scores.page_evidence)

    if not generic_unknown_visual_skin and (
        anchor_scores.home_feed_score >= home_threshold
        or (
            anchor_scores.feed_skeleton_score >= home_threshold
            and anchor_scores.right_action_rail_score >= 0.75
            and anchor_scores.content_area_score >= 0.50
        )
    ):
        return _classify(PageKind.HOME_FEED_VIDEO, "home_feed_anchors_strong", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, home_feed_video_confidence=anchor_scores.home_feed_score, classification_source="anchor_scores", confidence=anchor_scores.confidence, strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords, page_evidence=anchor_scores.page_evidence)

    if safe_feed_shell:
        feed_shell["final_page_kind"] = PageKind.HOME_FEED_VIDEO_DEGRADED.value
        return _classify(
            PageKind.HOME_FEED_VIDEO_DEGRADED,
            "feed_shell_safe_ambiguous_fallback",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(feed_shell.get("bottom_nav_items_detected", [])),
            key_text_samples=key_text_samples,
            home_feed_video_confidence=max(anchor_scores.home_feed_score, anchor_scores.feed_skeleton_score, 0.62),
            live_room_confidence=anchor_scores.true_live_room_score,
            classification_source="feed_shell_v2",
            confidence=max(anchor_scores.confidence, 0.62),
            home_feed_degraded=True,
            page_evidence=anchor_scores.page_evidence,
        )

    preview_evidence = anchor_scores.page_evidence.get("live_preview_in_feed", {})
    if (
        skeleton_high
        and (snapshot.feed_top_nav_present or snapshot.feed_bottom_tab_present)
        and anchor_scores.live_preview_score >= 0.55
        and anchor_scores.true_live_room_score < live_threshold
        and int(preview_evidence.get("strong_evidence_count", 0)) >= 3
    ):
        preview_evidence["final_page_kind"] = PageKind.LIVE_PREVIEW_IN_FEED.value
        return _classify(PageKind.LIVE_PREVIEW_IN_FEED, "live_preview_in_feed:skeleton_and_preview_markers", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=snapshot.live_preview_markers + anchor_scores.weak_live_keywords, key_text_samples=key_text_samples, home_feed_video_confidence=anchor_scores.feed_skeleton_score, live_room_confidence=anchor_scores.true_live_room_score, classification_source="anchor_scores", confidence=max(anchor_scores.live_preview_score, anchor_scores.feed_skeleton_score), strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords, live_preview_in_feed=True, home_feed_degraded=True, page_evidence=anchor_scores.page_evidence)

    if anchor_scores.ad_keywords and anchor_scores.home_feed_score < degraded_threshold:
        return _classify(PageKind.AD_PAGE, f"ad_keywords:{','.join(anchor_scores.ad_keywords[:3])}", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=anchor_scores.ad_keywords, key_text_samples=key_text_samples, ad_page_confidence=anchor_scores.ad_page_score, classification_source="anchor_scores", confidence=anchor_scores.ad_page_score)

    shop_keywords = ["商城", "购物车", "订单", "商品", "店铺", "去购买"]
    shop_hits = [keyword for keyword in shop_keywords if keyword.lower() in text]
    selected_navigation_labels: set[str] = set()
    for node in snapshot.nodes:
        node_semantics = " ".join(value for value in (node.text, node.content_desc) if value)
        if node.selected or "已选中" in node_semantics:
            selected_navigation_labels.update(
                label for label in ("推荐", "商城") if label in node_semantics
            )
    strong_shop_hits = [
        keyword for keyword in ("购物车", "确认订单", "提交订单", "收货地址", "我的订单")
        if keyword.lower() in text
    ]
    transaction_shop_hits = [keyword for keyword in strong_shop_hits if keyword != "购物车"]
    partial_feed_shell = bool(
        feed_shell.get("vertical_feed_container_present")
        and snapshot.feed_top_nav_present
        and "推荐" in selected_navigation_labels
        and not snapshot.feed_bottom_tab_present
        and int(snapshot.right_action_rail_features.get("right_in_rail", 0) or 0) < 2
        and int(feed_shell.get("social_action_count", 0) or 0) < 2
        and not feed_shell.get("profile_layout_evidence")
        and not feed_shell.get("live_room_layout_evidence")
        and "商城" not in selected_navigation_labels
        and not transaction_shop_hits
    )
    if partial_feed_shell:
        return _classify(
            PageKind.LOADING_OR_BLANK,
            "partial_feed_shell_transition",
            transient=True,
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=shop_hits,
            key_text_samples=key_text_samples,
            classification_source="feed_shell_v2",
            confidence=anchor_scores.confidence,
            classification_suspect=True,
            suspect_reason="partial_feed_shell",
            page_evidence=anchor_scores.page_evidence,
        )
    settings_keywords = ["设置", "账号与安全", "隐私设置", "通用设置", "通知设置"]
    settings_hits = [keyword for keyword in settings_keywords if keyword.lower() in text]
    if settings_hits and anchor_scores.home_feed_score < degraded_threshold:
        return _classify(PageKind.SETTINGS_PAGE, "settings_page_keywords", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=settings_hits, key_text_samples=key_text_samples)
    publish_keywords = ["发布", "拍摄", "下一步", "添加作品描述", "选择音乐"]
    publish_hits = [keyword for keyword in publish_keywords if keyword.lower() in text]
    if publish_hits and anchor_scores.home_feed_score < degraded_threshold:
        return _classify(PageKind.PUBLISH_PAGE, "publish_page_keywords", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=publish_hits, key_text_samples=key_text_samples)
    wallet_keywords = ["钱包", "抖音支付", "银行卡", "零钱", "账单"]
    wallet_hits = [keyword for keyword in wallet_keywords if keyword.lower() in text]
    if wallet_hits and anchor_scores.home_feed_score < degraded_threshold:
        return _classify(PageKind.WALLET_PAGE, "wallet_page_keywords", parse_elapsed_seconds=parse_elapsed, classify_started_at=started, matched_keywords=wallet_hits, key_text_samples=key_text_samples)
    if generic_unknown_visual_skin and (
        deferred_secondary is None or deferred_secondary["band"] == "ambiguous"
    ):
        feed_shell["final_page_kind"] = PageKind.HOME_FEED_VIDEO_DEGRADED.value
        return _classify(
            PageKind.HOME_FEED_VIDEO_DEGRADED,
            "generic_feed_shell_structural_fallback",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(feed_shell.get("bottom_nav_items_detected", [])),
            key_text_samples=key_text_samples,
            home_feed_video_confidence=max(
                anchor_scores.home_feed_score,
                anchor_scores.feed_skeleton_score,
                0.80,
            ),
            live_room_confidence=anchor_scores.true_live_room_score,
            classification_source="feed_shell_v2",
            confidence=max(anchor_scores.confidence, 0.80),
            home_feed_degraded=True,
            page_evidence=anchor_scores.page_evidence,
        )
    if deferred_secondary is not None:
        evidence = deferred_secondary["evidence"]
        kind = deferred_secondary["kind"]
        ambiguous_kind = deferred_secondary["ambiguous_kind"]
        evidence_name = deferred_secondary["evidence_name"]
        evidence["final_page_kind"] = kind.value
        return _classify(
            kind,
            f"{evidence_name}_multi_evidence:{deferred_secondary['score']:.2f}",
            parse_elapsed_seconds=parse_elapsed,
            classify_started_at=started,
            matched_keywords=list(evidence.get("matched_features", [])),
            key_text_samples=key_text_samples,
            classification_source="page_specific_anchor_scores",
            confidence=deferred_secondary["score"],
            classification_suspect=kind == ambiguous_kind,
            suspect_reason=kind.value if kind == ambiguous_kind else None,
            page_evidence=anchor_scores.page_evidence,
        )
    if node_count <= 12:
        reason = "low_node_count" if node_count <= 3 else "effective_node_count_low"
        return _classify(PageKind.LOADING_OR_BLANK, f"{reason}:{node_count}", transient=True, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, classification_source="xml_node_count")
    unknown_kind = PageKind.UNKNOWN_HIGH_RISK if anchor_scores.home_feed_score < degraded_threshold and snapshot.douyin_node_ratio < 0.80 else PageKind.UNKNOWN
    return _classify(unknown_kind, "no_page_rule_matched", transient=True, parse_elapsed_seconds=parse_elapsed, classify_started_at=started, key_text_samples=key_text_samples, classification_source="anchor_scores", confidence=anchor_scores.confidence, strong_live_keywords=anchor_scores.strong_live_keywords, weak_live_keywords=anchor_scores.weak_live_keywords, classification_suspect=True, suspect_reason="unknown_page")
