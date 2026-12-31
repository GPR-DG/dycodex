from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
from collections import Counter
from typing import Any

from app_state import AppForegroundState
from ui_fingerprint import (
    FingerprintNode,
    TargetMatch,
    bounds_area,
    bounds_overlap_ratio,
    parse_ui_xml,
    rank_target_candidates,
)
from config import DOUYIN_PAGE_AUTOMATION_PACKAGES

# Preserve the existing feed/page-recognition scope. Package launch support is broader.
DOUYIN_PACKAGES = DOUYIN_PAGE_AUTOMATION_PACKAGES
SYSTEM_OVERLAY_PREFIXES = (
    "android",
    "com.android.",
    "com.google.android.accessibility",
    "com.google.android.inputmethod",
    "com.miui.",
)


@dataclass(frozen=True)
class PageNodeSnapshot:
    text: str | None = None
    content_desc: str | None = None
    resource_id: str | None = None
    class_name: str | None = None
    package_name: str | None = None
    bounds: str | None = None
    center: tuple[float, float] | None = None
    center_ratio: tuple[float, float] | None = None
    clickable: bool = False
    enabled: bool = False
    selected: bool = False
    depth: int = 0
    parent_resource_id: str | None = None
    parent_class: str | None = None
    parent_index: int | None = None
    raw_index: int = 0

    @property
    def label(self) -> str:
        return self.content_desc or self.text or self.resource_id or self.class_name or "node"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SnapshotFeatureSummary:
    right_action_rail_score_inputs: dict[str, Any] = field(default_factory=dict)
    top_nav_score_inputs: dict[str, Any] = field(default_factory=dict)
    bottom_tab_score_inputs: dict[str, Any] = field(default_factory=dict)
    content_area_score_inputs: dict[str, Any] = field(default_factory=dict)
    feed_skeleton_score_inputs: dict[str, Any] = field(default_factory=dict)
    live_preview_score_inputs: dict[str, Any] = field(default_factory=dict)
    live_room_score_inputs: dict[str, Any] = field(default_factory=dict)
    ad_page_score_inputs: dict[str, Any] = field(default_factory=dict)
    extraction_candidates: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PageSnapshot:
    serial: str
    timestamp: str
    source: str = "uiautomator2.dump_hierarchy"
    raw_xml_hash: str | None = None
    node_count: int = 0
    clickable_count: int = 0
    text_count: int = 0
    content_desc_count: int = 0
    package_distribution: dict[str, int] = field(default_factory=dict)
    feed_top_nav_present: bool = False
    feed_bottom_tab_present: bool = False
    feed_skeleton_present: bool = False
    live_preview_markers: list[str] = field(default_factory=list)
    live_room_strong_markers: list[str] = field(default_factory=list)
    live_preview_in_feed_evidence: dict[str, Any] = field(default_factory=dict)
    true_live_room_evidence: dict[str, Any] = field(default_factory=dict)
    douyin_node_ratio: float = 0.0
    system_overlay_node_ratio: float = 0.0
    nodes: list[PageNodeSnapshot] = field(default_factory=list)
    key_text_samples: list[str] = field(default_factory=list)
    controls_status: dict[str, str] = field(default_factory=dict)
    controls_found_count: int = 0
    controls_ambiguous_count: int = 0
    controls_low_confidence_count: int = 0
    right_action_rail_features: dict[str, Any] = field(default_factory=dict)
    top_nav_features: dict[str, Any] = field(default_factory=dict)
    bottom_tab_features: dict[str, Any] = field(default_factory=dict)
    content_area_features: dict[str, Any] = field(default_factory=dict)
    right_rail_disambiguation: dict[str, Any] = field(default_factory=dict)
    author_area_features: dict[str, Any] = field(default_factory=dict)
    stats_area_features: dict[str, Any] = field(default_factory=dict)
    video_signature: str | None = None
    video_signature_changed: bool | None = None
    app_state_package_name: str | None = None
    app_state_activity_name: str | None = None
    app_state_source: str = "not_checked"
    foreground_known: bool = False
    is_douyin_foreground: bool = False
    feature_summary: SnapshotFeatureSummary = field(default_factory=SnapshotFeatureSummary)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["nodes"] = [node.to_dict() for node in self.nodes]
        data["feature_summary"] = self.feature_summary.to_dict()
        return data


def _package_distribution(nodes: list[PageNodeSnapshot]) -> dict[str, int]:
    return dict(Counter(node.package_name or "" for node in nodes if node.package_name))


def _node_ratios(distribution: dict[str, int], node_count: int) -> tuple[float, float]:
    if node_count <= 0:
        return 0.0, 0.0
    douyin = sum(count for package, count in distribution.items() if package in DOUYIN_PACKAGES)
    overlay = sum(count for package, count in distribution.items() if package == "android" or package.startswith(SYSTEM_OVERLAY_PREFIXES))
    return douyin / node_count, overlay / node_count


def _node_text(node: PageNodeSnapshot) -> str:
    return " ".join(value for value in [node.text, node.content_desc, node.resource_id, node.class_name] if value)


LIVE_PREVIEW_TERMS = ["\u76f4\u64ad\u4e2d", "\u70b9\u51fb\u8fdb\u5165\u76f4\u64ad\u95f4", "\u8fdb\u5165\u76f4\u64ad\u95f4", "\u76f4\u64ad\u9884\u89c8", "\u8bb2\u89e3\u4e2d", "\u6d88\u8d39\u5238\u53ef\u7528", "\u6b63\u5728\u8bb2\u89e3"]
TRUE_LIVE_ROOM_TERMS = ["\u793c\u7269\u9762\u677f", "\u8bf4\u70b9\u4ec0\u4e48", "\u76f4\u64ad\u95f4\u8bc4\u8bba", "\u5728\u7ebf\u4eba\u6570", "\u89c2\u4f17", "\u7c89\u4e1d\u56e2", "\u52a0\u5165\u7c89\u4e1d\u56e2", "\u9001\u793c\u7269", "\u76f4\u64ad\u95f4\u8d2d\u7269\u8f66", "\u4e3b\u64ad\u9762\u677f", "\u8fde\u9ea6"]
WEAK_LIVE_TERMS = ["\u76f4\u64ad", "\u4e3b\u64ad", "\u793c\u7269", "\u7c89\u4e1d", "\u8fde\u7ebf"]
TOP_NAV_TERMS = ["\u63a8\u8350", "\u5173\u6ce8", "\u641c\u7d22", "\u4fa7\u8fb9\u680f", "\u540c\u57ce", "\u7ecf\u9a8c", "\u5546\u57ce", "t6-", "2fp", "2g0"]
BOTTOM_TAB_TERMS = ["\u9996\u9875", "\u670b\u53cb", "\u52a0\u53f7", "\u6d88\u606f", "\u6211"]

def _marker_hits(nodes: list[PageNodeSnapshot], terms: list[str]) -> list[str]:
    hits: list[str] = []
    for term in terms:
        if any(term in _node_text(node) for node in nodes):
            hits.append(term)
    return hits


def _build_feature_summary(nodes: list[PageNodeSnapshot], matches: dict[str, TargetMatch]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], dict[str, Any], SnapshotFeatureSummary]:
    right_targets = ["like_button", "comment_button", "favorite_button", "share_button"]
    right_found = [name for name in right_targets if matches.get(name) and matches[name].status == "FOUND"]
    right_structural = [name for name in right_targets if matches.get(name) and matches[name].status in {"FOUND", "AMBIGUOUS", "LOW_CONFIDENCE"}]
    right_ratios = [matches[name].center_ratio for name in right_structural if matches[name].center_ratio]
    right_in_rail = sum(1 for ratio in right_ratios if ratio and ratio[0] >= 0.70)
    top_targets = ["sidebar_menu", "search_button"]
    top_found = [name for name in top_targets if matches.get(name) and matches[name].status == "FOUND"]
    top_ratios = [matches[name].center_ratio for name in top_found if matches[name].center_ratio]
    top_region_nodes = [node for node in nodes if node.center_ratio and node.center_ratio[1] <= 0.16 and any(term in _node_text(node) for term in TOP_NAV_TERMS)]
    top_in_nav = sum(1 for ratio in top_ratios if ratio and ratio[1] <= 0.16)
    content_candidates = [node for node in nodes if node.center_ratio and node.center_ratio[0] < 0.78 and 0.25 <= node.center_ratio[1] <= 0.86 and (node.text or node.content_desc)]
    author_candidates = [node for node in content_candidates if (node.text or "").startswith("@") or "author" in (node.resource_id or "").lower()]
    stats_candidates = [
        node for node in nodes
        if any(word in _node_text(node) for word in ("喜欢", "点赞", "评论", "收藏", "分享"))
    ]
    bottom_candidates = [node for node in nodes if node.center_ratio and node.center_ratio[1] >= 0.86 and any(word in _node_text(node) for word in BOTTOM_TAB_TERMS)]
    preview_hits = _marker_hits(nodes, LIVE_PREVIEW_TERMS)
    strong_live_hits = _marker_hits(nodes, TRUE_LIVE_ROOM_TERMS)
    weak_live_hits = _marker_hits(nodes, WEAK_LIVE_TERMS)
    ad_terms = ["\u5e7f\u544a", "\u4e86\u89e3\u8be6\u60c5", "\u7acb\u5373\u4e0b\u8f7d", "\u54c1\u724c\u5e7f\u544a"]
    ad_hits = _marker_hits(nodes, ad_terms)
    feed_top_nav_present = bool(top_found or top_in_nav or top_region_nodes)
    feed_bottom_tab_present = bool(bottom_candidates)
    right_features = {"found_targets": right_found, "structural_targets": right_structural, "right_in_rail": right_in_rail, "target_count": len(right_targets)}
    top_features = {"found_targets": top_found, "top_in_nav": top_in_nav, "top_region_candidates": len(top_region_nodes), "target_count": len(top_targets), "present": feed_top_nav_present}
    bottom_features = {"bottom_tab_candidates": len(bottom_candidates), "present": feed_bottom_tab_present}
    content_features = {"content_candidates": len(content_candidates), "sample_labels": [_node_text(node)[:80] for node in content_candidates[:8]]}
    author_features = {"author_candidates": len(author_candidates)}
    stats_features = {"stats_candidates": len(stats_candidates)}
    skeleton_inputs = {
        "feed_top_nav_present": feed_top_nav_present,
        "feed_bottom_tab_present": feed_bottom_tab_present,
        "content_candidates": len(content_candidates),
        "right_in_rail": right_in_rail,
        "douyin_structural_nodes": len([node for node in nodes if node.package_name in DOUYIN_PACKAGES]),
    }
    live_preview_inputs = {"matched_terms": preview_hits, "weak_live_terms": weak_live_hits, "feed_top_nav_present": feed_top_nav_present, "feed_bottom_tab_present": feed_bottom_tab_present}
    true_live_inputs = {"matched_terms": strong_live_hits, "weak_live_terms": weak_live_hits, "feed_top_nav_present": feed_top_nav_present, "feed_bottom_tab_present": feed_bottom_tab_present}
    summary = SnapshotFeatureSummary(
        right_action_rail_score_inputs=right_features,
        top_nav_score_inputs=top_features,
        bottom_tab_score_inputs=bottom_features,
        content_area_score_inputs=content_features,
        feed_skeleton_score_inputs=skeleton_inputs,
        live_preview_score_inputs=live_preview_inputs,
        live_room_score_inputs=true_live_inputs,
        ad_page_score_inputs={"matched_terms": ad_hits},
        extraction_candidates={"content": len(content_candidates), "author": len(author_candidates), "stats": len(stats_candidates)},
    )
    return right_features, top_features, bottom_features, content_features, author_features, stats_features, {
        "feed_top_nav_present": feed_top_nav_present,
        "feed_bottom_tab_present": feed_bottom_tab_present,
        "feed_skeleton_present": bool((feed_top_nav_present or feed_bottom_tab_present) and (right_in_rail >= 2 or content_candidates)),
        "live_preview_markers": preview_hits,
        "live_room_strong_markers": strong_live_hits,
        "live_preview_in_feed_evidence": live_preview_inputs,
        "true_live_room_evidence": true_live_inputs,
    }, summary


def _snapshot_nodes(raw_xml: str | None) -> list[PageNodeSnapshot]:
    nodes = parse_ui_xml(raw_xml)
    return [
        PageNodeSnapshot(
            text=node.text,
            content_desc=node.content_desc,
            resource_id=node.resource_id,
            class_name=node.class_name,
            package_name=None,  # XML package distribution is filled below from raw XML traversal when present.
            bounds=node.bounds,
            center=node.center,
            center_ratio=node.center_ratio,
            clickable=node.clickable,
            enabled=node.enabled,
            selected=node.selected,
            depth=node.depth,
            parent_resource_id=node.parent_resource_id,
            parent_class=node.parent_class,
            parent_index=node.parent_index,
            raw_index=node.index,
        )
        for node in nodes
    ]


def _has_parent_child(first: FingerprintNode, second: FingerprintNode, nodes: list[FingerprintNode]) -> bool:
    def is_ancestor(ancestor_index: int, child: FingerprintNode) -> bool:
        parent_index = child.parent_index
        while parent_index is not None and 0 <= parent_index < len(nodes):
            if parent_index == ancestor_index:
                return True
            parent_index = nodes[parent_index].parent_index
        return False

    return is_ancestor(first.index, second) or is_ancestor(second.index, first)


def _same_share_group(first: FingerprintNode, second: FingerprintNode, nodes: list[FingerprintNode]) -> bool:
    parent_child = _has_parent_child(first, second, nodes)
    overlap = bounds_overlap_ratio(first.bounds, second.bounds)
    if parent_child and overlap >= 0.30:
        return True
    if overlap >= 0.60:
        return True
    if first.center_ratio is None or second.center_ratio is None:
        return False
    x_gap = abs(first.center_ratio[0] - second.center_ratio[0])
    y_gap = abs(first.center_ratio[1] - second.center_ratio[1])
    return x_gap <= 0.035 and y_gap <= 0.035 and (overlap >= 0.30 or parent_child)


def _node_summary(node: FingerprintNode | None) -> dict[str, Any]:
    if not node:
        return {}
    return {
        "label": node.label,
        "text": node.text or "",
        "content_desc": node.content_desc or "",
        "class_name": node.class_name or "",
        "resource_id": node.resource_id or "",
        "bounds": node.bounds or "",
        "center": node.center,
        "center_ratio": node.center_ratio,
        "clickable": node.clickable,
        "enabled": node.enabled,
        "selected": node.selected,
        "parent_resource_id": node.parent_resource_id or "",
        "parent_class": node.parent_class or "",
    }


def _retry_offsets_within_bounds(node: FingerprintNode | None) -> list[tuple[float, float]]:
    if not node or not node.center:
        return []
    if not node.bounds:
        return [(node.center[0], node.center[1])]
    import re

    numbers = [int(value) for value in re.findall(r"-?\d+", node.bounds)]
    if len(numbers) != 4:
        return [(node.center[0], node.center[1])]
    left, top, right, bottom = numbers
    cx, cy = node.center
    delta = max(1.0, min(8.0, (bottom - top) * 0.10))
    candidates = [(cx, cy), (cx, max(top + 1, cy - delta)), (cx, min(bottom - 1, cy + delta))]
    return [(float(x), float(y)) for x, y in candidates if left <= x <= right and top <= y <= bottom]


def _build_right_rail_disambiguation(
    raw_xml: str | None,
    matches: dict[str, TargetMatch],
    feed_flags: dict[str, Any],
    right_features: dict[str, Any],
    content_features: dict[str, Any],
) -> dict[str, Any]:
    share_match = matches.get("share_button")
    original_status = share_match.status if share_match else "NOT_FOUND"
    scene_boundary_ok = bool(
        feed_flags.get("feed_skeleton_present")
        and (feed_flags.get("feed_top_nav_present") or feed_flags.get("feed_bottom_tab_present"))
        and int(right_features.get("right_in_rail", 0)) >= 2
        and int(content_features.get("content_candidates", 0)) > 0
        and not feed_flags.get("live_preview_markers")
        and not feed_flags.get("live_room_strong_markers")
    )
    blocked_reason = "" if scene_boundary_ok else "scene_boundary_not_home_feed"
    result: dict[str, Any] = {
        "right_rail_scene_boundary_ok": scene_boundary_ok,
        "right_rail_disambiguation_enabled": scene_boundary_ok,
        "right_rail_disambiguation_blocked_reason": blocked_reason,
        "share_button_original_status": original_status,
        "share_button_final_status": original_status,
        "original_status": original_status,
        "final_status": original_status,
        "structural_found": False,
        "share_button_disambiguated": False,
        "share_button_slot_locked": False,
        "share_button_selected_by": "",
        "share_button_ambiguity_type": "none" if original_status != "AMBIGUOUS" else "scene_blocked",
        "ambiguity_type": "none" if original_status != "AMBIGUOUS" else "scene_blocked",
        "share_button_raw_candidates_count": share_match.raw_candidates_count if share_match else 0,
        "share_button_merged_candidates_count": 0,
        "share_button_pseudo_ambiguity_count": 0,
        "share_button_true_ambiguity_count": 0,
        "share_button_selected_candidate_reason": "",
        "right_rail_slot_order_valid": False,
        "slot_locked_center": None,
        "slot_locked_bounds": "",
        "click_candidate_center": None,
        "click_retry_offsets": [],
        "click_fallback_enabled": False,
        "click_fallback_dry_run_only": True,
        "selected_candidate": {},
    }
    if not scene_boundary_ok or not raw_xml:
        return result

    fp_nodes = parse_ui_xml(raw_xml)
    def has_share_anchor(node: FingerprintNode) -> bool:
        label = " ".join(value or "" for value in [node.text, node.content_desc, node.resource_id]).lower()
        return (
            "\u5206\u4eab" in label
            or "\u8f6c\u53d1" in label
            or "share" in label
            or node.resource_id == "com.ss.android.ugc.aweme:id/zk="
        )

    candidates = [
        candidate for candidate in rank_target_candidates("share_button", fp_nodes)
        if candidate.node.center_ratio and candidate.node.center_ratio[0] >= 0.68 and has_share_anchor(candidate.node)
    ]
    result["share_button_raw_candidates_count"] = len(candidates)
    groups: list[list[Any]] = []
    for candidate in candidates:
        for group in groups:
            if any(_same_share_group(candidate.node, existing.node, fp_nodes) for existing in group):
                group.append(candidate)
                break
        else:
            groups.append([candidate])
    merged = [max(group, key=lambda item: (item.confidence, bounds_area(item.node.bounds), int(item.node.clickable))) for group in groups]
    result["share_button_merged_candidates_count"] = len(merged)
    result["share_button_pseudo_ambiguity_count"] = max(0, len(candidates) - len(merged))

    favorite_y = matches.get("favorite_button").center_ratio[1] if matches.get("favorite_button") and matches["favorite_button"].center_ratio else None
    favorite_x = matches.get("favorite_button").center_ratio[0] if matches.get("favorite_button") and matches["favorite_button"].center_ratio else None
    plausible = []
    for candidate in merged:
        ratio = candidate.node.center_ratio
        if ratio is None:
            continue
        x_ok = ratio[0] >= 0.68 if favorite_x is None else abs(ratio[0] - favorite_x) <= 0.16
        y_ok = ratio[1] >= 0.62 if favorite_y is None else ratio[1] > favorite_y + 0.025
        if x_ok and y_ok:
            plausible.append(candidate)
    plausible.sort(key=lambda item: ((item.node.center_ratio[1] - favorite_y) if favorite_y is not None and item.node.center_ratio else 1.0, -item.confidence))
    slot_order_valid = bool(plausible and favorite_y is not None and plausible[0].node.center_ratio and plausible[0].node.center_ratio[1] > favorite_y)
    result["right_rail_slot_order_valid"] = slot_order_valid

    if plausible and slot_order_valid and original_status == "AMBIGUOUS":
        selected = plausible[0]
        ambiguity_type = "pseudo_split" if result["share_button_pseudo_ambiguity_count"] else "slot_order_inferred"
        if len(plausible) > 1:
            result["share_button_true_ambiguity_count"] = max(0, len(plausible) - 1)
            ambiguity_type = "slot_order_inferred_from_nearest_below_favorite"
        result.update({
            "share_button_final_status": "STRUCTURAL_FOUND",
            "final_status": "STRUCTURAL_FOUND",
            "structural_found": True,
            "share_button_disambiguated": True,
            "share_button_slot_locked": True,
            "share_button_selected_by": "right_rail_slot_order",
            "share_button_ambiguity_type": ambiguity_type,
            "ambiguity_type": ambiguity_type,
            "share_button_selected_candidate_reason": "right_rail_slot_order; favorite_below_share; merged_same_slot",
            "slot_locked_center": selected.node.center,
            "slot_locked_bounds": selected.node.bounds or "",
            "click_candidate_center": selected.node.center,
            "click_retry_offsets": _retry_offsets_within_bounds(selected.node),
            "selected_candidate": _node_summary(selected.node),
        })
    elif len(plausible) > 1 and original_status == "AMBIGUOUS":
        result["share_button_ambiguity_type"] = "true_multiple_candidates"
        result["ambiguity_type"] = "true_multiple_candidates"
        result["share_button_true_ambiguity_count"] = len(plausible)
    elif original_status == "AMBIGUOUS":
        result["share_button_ambiguity_type"] = "low_signal"
        result["ambiguity_type"] = "low_signal"
    return result


def _package_names_from_xml(raw_xml: str | None) -> list[str | None]:
    if not raw_xml:
        return []
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(raw_xml)
    except Exception:
        return []
    packages: list[str | None] = []
    for element in root.iter():
        if element.tag == "node":
            value = element.attrib.get("package") or element.attrib.get("packageName")
            packages.append(value.strip() if value and value.strip() else None)
    return packages


def build_page_snapshot(
    serial: str,
    raw_xml: str | None,
    matches: dict[str, TargetMatch] | None = None,
    app_state: AppForegroundState | None = None,
    video_signature: str | None = None,
    video_signature_changed: bool | None = None,
    source: str = "uiautomator2.dump_hierarchy",
    timestamp: str | None = None,
) -> PageSnapshot:
    matches = matches or {}
    nodes = _snapshot_nodes(raw_xml)
    packages = _package_names_from_xml(raw_xml)
    if packages:
        nodes = [
            PageNodeSnapshot(**{**node.to_dict(), "package_name": packages[index] if index < len(packages) else node.package_name})
            for index, node in enumerate(nodes)
        ]
    node_count = len(nodes)
    distribution = _package_distribution(nodes)
    douyin_ratio, overlay_ratio = _node_ratios(distribution, node_count)
    controls_status = {name: match.status for name, match in matches.items()}
    key_samples = []
    for node in nodes:
        sample = _node_text(node).strip()
        if sample and len(key_samples) < 20:
            key_samples.append(sample[:120])
    right, top, bottom, content, author, stats, feed_flags, summary = _build_feature_summary(nodes, matches)
    right_rail_disambiguation = _build_right_rail_disambiguation(raw_xml, matches, feed_flags, right, content)
    return PageSnapshot(
        serial=serial,
        timestamp=timestamp or datetime.now().isoformat(timespec="milliseconds"),
        source=source,
        raw_xml_hash=hashlib.sha256((raw_xml or "").encode("utf-8", errors="replace")).hexdigest() if raw_xml else None,
        node_count=node_count,
        clickable_count=sum(1 for node in nodes if node.clickable),
        text_count=sum(1 for node in nodes if node.text),
        content_desc_count=sum(1 for node in nodes if node.content_desc),
        package_distribution=distribution,
        feed_top_nav_present=bool(feed_flags["feed_top_nav_present"]),
        feed_bottom_tab_present=bool(feed_flags["feed_bottom_tab_present"]),
        feed_skeleton_present=bool(feed_flags["feed_skeleton_present"]),
        live_preview_markers=list(feed_flags["live_preview_markers"]),
        live_room_strong_markers=list(feed_flags["live_room_strong_markers"]),
        live_preview_in_feed_evidence=dict(feed_flags["live_preview_in_feed_evidence"]),
        true_live_room_evidence=dict(feed_flags["true_live_room_evidence"]),
        douyin_node_ratio=douyin_ratio,
        system_overlay_node_ratio=overlay_ratio,
        nodes=nodes,
        key_text_samples=key_samples,
        controls_status=controls_status,
        controls_found_count=sum(1 for status in controls_status.values() if status == "FOUND"),
        controls_ambiguous_count=sum(1 for status in controls_status.values() if status == "AMBIGUOUS"),
        controls_low_confidence_count=sum(1 for status in controls_status.values() if status == "LOW_CONFIDENCE"),
        right_action_rail_features=right,
        top_nav_features=top,
        bottom_tab_features=bottom,
        content_area_features=content,
        right_rail_disambiguation=right_rail_disambiguation,
        author_area_features=author,
        stats_area_features=stats,
        video_signature=video_signature,
        video_signature_changed=video_signature_changed,
        app_state_package_name=app_state.package_name if app_state else None,
        app_state_activity_name=app_state.activity_name if app_state else None,
        app_state_source=app_state.raw_source if app_state else "not_checked",
        foreground_known=app_state.is_foreground_known if app_state else False,
        is_douyin_foreground=app_state.is_douyin_foreground if app_state else False,
        feature_summary=summary,
    )
