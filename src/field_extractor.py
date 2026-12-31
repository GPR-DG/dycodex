from __future__ import annotations

from dataclasses import asdict, dataclass, field
from copy import deepcopy
import math
import re
from typing import Any, Callable

from page_snapshot import DOUYIN_PACKAGES, PageNodeSnapshot, PageSnapshot
from ui_fingerprint import parse_bounds


MAX_ROLE_CANDIDATES = 3
COUNT_PATTERN = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([万wW]?)\s*(\+?)\s*$")
HASHTAG_PATTERN = re.compile(r"#([^#\s，,。！？!?:：]+)")
CONTROL_TERMS = ("喜欢", "点赞", "评论", "收藏", "分享", "关注", "搜索", "按钮")
CAPTION_RESOURCE_NAMES = frozenset({"desc", "caption", "description", "video_desc"})
CAPTION_CONTROL_PATTERN = re.compile(r"\s*(?:展开|收起|查看更多)\s*[>＞]?\s*$")
CAPTION_MEDIA_CONTROL_PATTERN = re.compile(
    r"^(?:暂停视频|播放视频|发弹幕|发送弹幕|弹幕按钮|视频播放区域|全屏媒体容器)(?:[，,]\s*按钮)?$"
    r"|^图片\s*\d+\s*[，,]\s*按钮$"
    r"|^按钮$"
)
COMMERCE_TERMS = (
    "购物", "商品", "小黄车", "去购买", "立即购买", "购买同款", "查看商品",
    "商品卡片", "店铺", "团购", "优惠券", "讲解中", "消费券可用",
)
AD_TERMS = (
    "广告", "广告标识", "赞助", "推广", "了解详情", "查看详情", "立即查看",
    "下载", "打开", "应用", "去看看",
)
LIVE_ENTRY_TERMS = ("进入直播间", "直播预览", "直播中", "正在直播")
COMMERCE_RESOURCE_TERMS = ("product", "commerce", "shop", "mall", "goods", "coupon")
AD_RESOURCE_TERMS = ("advert", "ad_", "ad-", "sponsor", "download", "detail", "landing")
LIVE_RESOURCE_TERMS = ("live", "room_entry")


@dataclass(frozen=True)
class ExtractedVideoFields:
    # Compatibility fields used by the existing Matrix/status output.
    author_name: str | None = None
    author_id: str | None = None
    caption: str | None = None
    music_title: str | None = None
    like_count: str | None = None
    comment_count: str | None = None
    favorite_count: str | None = None
    share_count: str | None = None
    avatar_candidate: str | None = None
    product_hint: str | None = None
    category_hint: str | None = None
    is_live_preview_candidate: bool = False
    live_badge_text: str | None = None
    live_entry_text: str | None = None
    live_shop_text: str | None = None
    live_author_candidate: str | None = None
    live_caption_candidate: str | None = None
    confidence: float = 0.0
    field_sources: dict[str, str] = field(default_factory=dict)

    # Stage 4A compact business and geometry contract.
    video_identity_signature: str | None = None
    video_signature: str | None = None
    video_identity_confidence: float = 0.0
    author_display_name: str | None = None
    author_name_bounds: dict[str, Any] | None = None
    author_avatar_bounds: dict[str, Any] | None = None
    follow_button_bounds: dict[str, Any] | None = None
    author_confidence: float = 0.0
    author_source: str = ""
    caption_raw: str | None = None
    caption_normalized: str | None = None
    caption_bounds: dict[str, Any] | None = None
    caption_truncated: bool = False
    hashtag_list: list[str] = field(default_factory=list)
    caption_confidence: float = 0.0
    caption_source: str = ""
    caption_evidence: dict[str, Any] = field(default_factory=dict)
    music_bounds: dict[str, Any] | None = None
    music_confidence: float = 0.0
    like_count_raw: str | None = None
    like_count_normalized: int | None = None
    like_button_bounds: dict[str, Any] | None = None
    comment_count_raw: str | None = None
    comment_count_normalized: int | None = None
    comment_button_bounds: dict[str, Any] | None = None
    favorite_count_raw: str | None = None
    favorite_count_normalized: int | None = None
    favorite_button_bounds: dict[str, Any] | None = None
    share_count_raw: str | None = None
    share_count_normalized: int | None = None
    share_button_bounds: dict[str, Any] | None = None
    count_details: dict[str, dict[str, Any]] = field(default_factory=dict)
    live_entry_bounds: dict[str, Any] | None = None
    product_entry_bounds: dict[str, Any] | None = None
    ad_action_bounds: dict[str, Any] | None = None
    search_entry_bounds: dict[str, Any] | None = None
    screen_bounds: list[int] = field(default_factory=list)
    screen_width: int = 0
    screen_height: int = 0
    field_bounds: dict[str, dict[str, Any]] = field(default_factory=dict)
    extraction_confidence: float = 0.0
    missing_fields: list[str] = field(default_factory=list)
    ambiguous_fields: list[str] = field(default_factory=list)
    field_states: dict[str, str] = field(default_factory=dict)
    out_of_screen_bounds_count: int = 0
    gesture_safety: dict[str, Any] = field(default_factory=dict)
    safe_double_tap_regions: list[dict[str, Any]] = field(default_factory=list)
    preferred_double_tap_region: dict[str, Any] | None = None
    double_tap_region_confidence: float = 0.0
    minimum_distance_to_controls: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _label(node: PageNodeSnapshot) -> str:
    return " ".join(value for value in (node.text, node.content_desc, node.resource_id) if value).strip()


def _resource_basename(node: PageNodeSnapshot) -> str:
    return (node.resource_id or "").rsplit("/", 1)[-1].lower()


def _screen_size(nodes: list[PageNodeSnapshot]) -> tuple[int, int]:
    top_level = [
        rect
        for node in nodes
        for rect in [parse_bounds(node.bounds)]
        if node.parent_index is None
        and rect
        and rect[0] == 0
        and rect[1] == 0
        and rect[2] > 0
        and rect[3] > 0
    ]
    if top_level:
        screen = max(top_level, key=lambda rect: (rect[2] - rect[0]) * (rect[3] - rect[1]))
        return screen[2], screen[3]

    return 0, 0


def _clip_to_screen(
    rect: tuple[int, int, int, int],
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    if width <= 0 or height <= 0:
        return None
    clipped = (
        max(0, min(width, rect[0])),
        max(0, min(height, rect[1])),
        max(0, min(width, rect[2])),
        max(0, min(height, rect[3])),
    )
    return clipped if clipped[0] < clipped[2] and clipped[1] < clipped[3] else None


def _node_in_screen(node: PageNodeSnapshot, width: int, height: int) -> bool:
    rect = parse_bounds(node.bounds)
    return bool(
        rect
        and width > 0
        and height > 0
        and 0 <= rect[0] < rect[2] <= width
        and 0 <= rect[1] < rect[3] <= height
    )


def _bounds_payload(
    node: PageNodeSnapshot,
    width: int,
    height: int,
    *,
    confidence: float,
    source: str,
) -> dict[str, Any] | None:
    rect = parse_bounds(node.bounds)
    if not rect or width <= 0 or height <= 0 or not _node_in_screen(node, width, height):
        return None
    return {
        "absolute": list(rect),
        "normalized": [
            round(rect[0] / width, 6),
            round(rect[1] / height, 6),
            round(rect[2] / width, 6),
            round(rect[3] / height, 6),
        ],
        "confidence": round(confidence, 3),
        "source": source,
        "resource_id": (node.resource_id or "")[:160],
        "text": (node.text or "")[:200],
        "content_desc": (node.content_desc or "")[:200],
    }


def _rank(
    nodes: list[PageNodeSnapshot],
    score: Callable[[PageNodeSnapshot], float],
) -> list[tuple[PageNodeSnapshot, float]]:
    ranked = [(node, float(score(node))) for node in nodes]
    return sorted((item for item in ranked if item[1] > 0), key=lambda item: (-item[1], item[0].raw_index))[:MAX_ROLE_CANDIDATES]


def _role_evidence(
    ranked: list[tuple[PageNodeSnapshot, float]],
    width: int,
    height: int,
    source: str,
) -> tuple[PageNodeSnapshot | None, dict[str, Any] | None, bool]:
    # XML commonly exposes one semantic control through both a container and
    # a child.  Keep the strongest representative rather than turning that
    # structural duplication into a false ambiguous target.
    raw_count = len(ranked)

    def same_semantic_control(first: tuple[PageNodeSnapshot, float], second: tuple[PageNodeSnapshot, float]) -> bool:
        left, left_score = first
        right, right_score = second
        left_rect, right_rect = parse_bounds(left.bounds), parse_bounds(right.bounds)
        if not left_rect or not right_rect or not _rects_touch(list(left_rect), list(right_rect)):
            return False
        same_parent = bool(left.parent_resource_id and left.parent_resource_id == right.parent_resource_id)
        parent_child = bool(left.parent_resource_id and left.parent_resource_id == right.resource_id) or bool(right.parent_resource_id and right.parent_resource_id == left.resource_id)
        if same_parent or parent_child:
            return True
        if min(left_score, right_score) < .30:
            return False
        left_area = max(1, (left_rect[2] - left_rect[0]) * (left_rect[3] - left_rect[1]))
        right_area = max(1, (right_rect[2] - right_rect[0]) * (right_rect[3] - right_rect[1]))
        intersection = max(0, min(left_rect[2], right_rect[2]) - max(left_rect[0], right_rect[0])) * max(0, min(left_rect[3], right_rect[3]) - max(left_rect[1], right_rect[1]))
        smaller_covered = intersection / min(left_area, right_area)
        left_center = ((left_rect[0] + left_rect[2]) / 2, (left_rect[1] + left_rect[3]) / 2)
        right_center = ((right_rect[0] + right_rect[2]) / 2, (right_rect[1] + right_rect[3]) / 2)
        center_distance = math.hypot(left_center[0] - right_center[0], left_center[1] - right_center[1])
        return smaller_covered >= .72 and center_distance <= max(24, min(width, height) * .16)

    groups: list[list[tuple[PageNodeSnapshot, float]]] = []
    for item in ranked:
        matched = [index for index, group in enumerate(groups) if any(same_semantic_control(item, member) for member in group)]
        if not matched:
            groups.append([item])
            continue
        first = matched[0]
        groups[first].append(item)
        for index in reversed(matched[1:]):
            groups[first].extend(groups.pop(index))
    if not groups:
        return None, None, False

    def representative(group: list[tuple[PageNodeSnapshot, float]]) -> tuple[PageNodeSnapshot, float]:
        return max(group, key=lambda item: (int(item[0].clickable), item[1], int(bool(item[0].content_desc or item[0].text)), -item[0].raw_index))

    grouped = sorted(
        ((((representative(group)[0], max(score for _node, score in group))), group) for group in groups),
        key=lambda item: (-item[0][1], item[0][0].raw_index),
    )
    (node, score), selected_group = grouped[0]
    ambiguous = bool(len(grouped) > 1 and grouped[1][0][1] >= score - 0.05)
    primary = _bounds_payload(node, width, height, confidence=min(1.0, score), source=source)
    if primary is None:
        return node, None, ambiguous
    candidates = []
    for (candidate, candidate_score), _group in grouped[1:MAX_ROLE_CANDIDATES]:
        payload = _bounds_payload(
            candidate,
            width,
            height,
            confidence=min(1.0, candidate_score),
            source=source,
        )
        if payload:
            candidates.append(payload)
    primary["candidates"] = candidates
    avoidance_bounds = []
    for member, _member_score in selected_group:
        rect = parse_bounds(member.bounds)
        if rect and list(rect) not in avoidance_bounds:
            avoidance_bounds.append(list(rect))
    primary.update({
        "raw_candidates_count": raw_count,
        "semantic_group_count": len(grouped),
        "deduped_candidates_count": len(grouped),
        "selected_priority_reason": "highest_score_clickable_semantic_representative",
        "interaction_target_reliable": bool(node.clickable and not ambiguous),
        "avoidance_bounds_supported": bool(avoidance_bounds),
        "avoidance_bounds": avoidance_bounds,
        "ambiguity_reason": "distinct_semantic_groups_close_score" if ambiguous else "",
    })
    return node, primary, ambiguous


def _safe_caption_ancestor(
    node: PageNodeSnapshot,
    nodes: list[PageNodeSnapshot],
    width: int,
    height: int,
) -> tuple[PageNodeSnapshot | None, int]:
    by_index = {item.raw_index: item for item in nodes}
    parent_index = node.parent_index
    depth = 1
    while parent_index is not None:
        parent = by_index.get(parent_index)
        if parent is None:
            break
        rect = parse_bounds(parent.bounds)
        if rect and _node_in_screen(parent, width, height):
            left, top, right, bottom = rect
            area_ratio = ((right - left) * (bottom - top)) / max(1, width * height)
            safe = (
                left < width * 0.82
                and right <= width * 0.88
                and top >= height * 0.35
                and bottom <= height * 0.90
                and right - left >= width * 0.08
                and bottom - top >= height * 0.02
                and 0.002 <= area_ratio <= 0.35
            )
            if safe:
                return parent, depth
        parent_index = parent.parent_index
        depth += 1
    return None, 0


def _localized_interaction_score(
    node: PageNodeSnapshot,
    width: int,
    height: int,
    *,
    terms: tuple[str, ...],
    resource_terms: tuple[str, ...],
) -> float:
    rect = parse_bounds(node.bounds)
    if not rect or not _node_in_screen(node, width, height):
        return 0.0
    if node.package_name and node.package_name not in DOUYIN_PACKAGES:
        return 0.0
    node_width = rect[2] - rect[0]
    node_height = rect[3] - rect[1]
    area_ratio = node_width * node_height / max(1, width * height)
    if (
        area_ratio > 0.25
        or node_width > width * 0.9
        or node_height > height * 0.45
        or rect[3] <= height * 0.12
        or rect[1] >= height * 0.925
    ):
        return 0.0

    text = (node.text or "").strip()
    desc = (node.content_desc or "").strip()
    resource = _resource_basename(node)
    if resource in CAPTION_RESOURCE_NAMES:
        return 0.0
    semantic_label = " ".join(value for value in (text, desc) if value).strip()
    term_match = any(term in semantic_label for term in terms)
    resource_match = any(term in resource for term in resource_terms)
    if not term_match and not resource_match:
        return 0.0

    concise_label = len(semantic_label) <= 32
    class_name = (node.class_name or "").lower()
    semantic_control = bool(
        node.clickable
        or "button" in class_name
        or (desc and ("按钮" in desc or concise_label))
        or (text and concise_label)
        or resource_match
    )
    if not semantic_control:
        return 0.0
    return min(
        1.0,
        0.55
        + (0.2 if term_match else 0.0)
        + (0.15 if node.clickable else 0.0)
        + (0.1 if resource_match or "button" in class_name else 0.0),
    )


def _localized_interaction_target(
    node: PageNodeSnapshot,
    nodes: list[PageNodeSnapshot],
    width: int,
    height: int,
) -> tuple[PageNodeSnapshot, int]:
    by_index = {item.raw_index: item for item in nodes}
    current: PageNodeSnapshot | None = node
    fallback = node
    depth = 0
    while current is not None and depth <= 5:
        rect = parse_bounds(current.bounds)
        if rect and _node_in_screen(current, width, height):
            node_width = rect[2] - rect[0]
            node_height = rect[3] - rect[1]
            area_ratio = node_width * node_height / max(1, width * height)
            localized = bool(
                area_ratio <= 0.25
                and node_width <= width * 0.9
                and node_height <= height * 0.45
            )
            if localized:
                fallback = current if depth == 0 else fallback
                if current.clickable:
                    return current, depth
        current = by_index.get(current.parent_index)
        depth += 1
    return fallback, 0


def _trusted_large_media_surface(
    candidate: PageNodeSnapshot,
    role_nodes: dict[str, PageNodeSnapshot],
    by_index: dict[int, PageNodeSnapshot],
    children: dict[int, list[int]],
    *,
    screen_width: int,
    screen_height: int,
    feed_skeleton_present: bool,
) -> bool:
    def descendants(index: int) -> set[int]:
        found: set[int] = set()
        pending = list(children.get(index, []))
        while pending:
            child = pending.pop()
            if child in found:
                continue
            found.add(child)
            pending.extend(children.get(child, []))
        return found

    def union_area(rects: list[tuple[int, int, int, int]]) -> int:
        x_edges = sorted({x for rect in rects for x in (rect[0], rect[2])})
        area = 0
        for left, right in zip(x_edges, x_edges[1:]):
            spans = sorted(
                (rect[1], rect[3])
                for rect in rects
                if rect[0] < right and rect[2] > left
            )
            if not spans:
                continue
            top, bottom = spans[0]
            for next_top, next_bottom in spans[1:]:
                if next_top > bottom:
                    area += (right - left) * (bottom - top)
                    top, bottom = next_top, next_bottom
                else:
                    bottom = max(bottom, next_bottom)
            area += (right - left) * (bottom - top)
        return area

    parsed_candidate = parse_bounds(candidate.bounds)
    candidate_rect = (
        _clip_to_screen(parsed_candidate, screen_width, screen_height)
        if parsed_candidate else None
    )
    if not candidate_rect:
        return False

    media_branch: PageNodeSnapshot | None = None
    parent_index = candidate.parent_index
    while parent_index is not None:
        parent = by_index.get(parent_index)
        if parent is None or parent.parent_index is None:
            break
        parsed_parent = parse_bounds(parent.bounds)
        parent_rect = (
            _clip_to_screen(parsed_parent, screen_width, screen_height)
            if parsed_parent else None
        )
        if (
            parent_rect
            and parent_rect[0] <= candidate_rect[0]
            and parent_rect[1] <= candidate_rect[1]
            and parent_rect[2] >= candidate_rect[2]
            and parent_rect[3] >= candidate_rect[3]
        ):
            large_clickables: list[tuple[int, tuple[int, int, int, int]]] = []
            for index in descendants(parent.raw_index):
                node = by_index[index]
                parsed = parse_bounds(node.bounds)
                screen_rect = (
                    _clip_to_screen(parsed, screen_width, screen_height)
                    if node.clickable and parsed else None
                )
                if not screen_rect:
                    continue
                rect = (
                    max(parent_rect[0], screen_rect[0]),
                    max(parent_rect[1], screen_rect[1]),
                    min(parent_rect[2], screen_rect[2]),
                    min(parent_rect[3], screen_rect[3]),
                )
                if rect[0] >= rect[2] or rect[1] >= rect[3]:
                    continue
                node_width = rect[2] - rect[0]
                node_height = rect[3] - rect[1]
                if (
                    node_width * node_height / max(1, screen_width * screen_height) > 0.25
                    or node_width > screen_width * 0.9
                    or node_height > screen_height * 0.45
                ):
                    large_clickables.append((index, rect))
            parent_area = max(
                1,
                (parent_rect[2] - parent_rect[0]) * (parent_rect[3] - parent_rect[1]),
            )
            if (
                any(index == candidate.raw_index for index, _rect in large_clickables)
                and union_area([rect for _index, rect in large_clickables]) / parent_area >= 0.85
            ):
                media_branch = media_branch or parent
        parent_index = parent.parent_index
    if media_branch is None:
        return False

    social_roles = {"like_button", "comment_button", "favorite_button", "share_button"}
    context_roles = {"author_name", "caption", "music", "author_avatar", "follow_button"}
    ancestor_index = media_branch.parent_index
    while ancestor_index is not None:
        ancestor = by_index.get(ancestor_index)
        if ancestor is None or ancestor.parent_index is None:
            break
        subtree = descendants(ancestor.raw_index) | {ancestor.raw_index}
        social_count = sum(
            role in social_roles and node.raw_index in subtree
            for role, node in role_nodes.items()
        )
        context_count = sum(
            role in context_roles and node.raw_index in subtree
            for role, node in role_nodes.items()
        )
        if context_count >= 1 and (
            social_count >= 3
            or (feed_skeleton_present and social_count >= 2)
        ):
            return True
        ancestor_index = ancestor.parent_index
    return False


def confirm_genuine_caption_absence(summary: dict[str, Any]) -> dict[str, Any]:
    """Resolve a second extraction miss without inventing structural absence."""
    confirmed = deepcopy(summary)
    evidence = dict(confirmed.get("caption_evidence") or {})
    states = dict(confirmed.get("field_states") or {})
    if (
        states.get("caption") != "temporarily_incomplete"
        or int(evidence.get("raw_candidate_count") or 0) != 0
    ):
        return confirmed

    states["caption"] = "unresolved_caption"
    confirmed["field_states"] = states
    evidence.update({
        "state": "unresolved_caption",
        "extraction_status": "extraction_not_found",
        "fresh_confirmation_count": 2,
        "fallback_reason": "second_fresh_extraction_miss_without_structural_absence_proof",
        "structurally_confirmed_absent": False,
        "absence_proof": "insufficient_structural_evidence",
        "action_authorized": False,
    })
    confirmed["caption_evidence"] = evidence
    safety = dict(confirmed.get("gesture_safety") or {})
    safety.update({
        "caption_absence_authorized": False,
        "caption_state": "unresolved_caption",
    })
    confirmed["gesture_safety"] = safety
    return confirmed


def normalize_count(raw: str | None) -> dict[str, Any]:
    original = "" if raw is None else str(raw).strip()
    if not original:
        return {"raw": original, "normalized": None, "confidence": 0.0, "reason": "empty"}
    match = COUNT_PATTERN.fullmatch(original)
    if not match:
        return {"raw": original, "normalized": None, "confidence": 0.0, "reason": "unrecognized"}
    value = float(match.group(1))
    unit = match.group(2).lower()
    multiplier = 10000 if unit in {"万", "w"} else 1
    normalized = int(round(value * multiplier))
    plus = bool(match.group(3))
    return {
        "raw": original,
        "normalized": normalized,
        "confidence": 0.85 if plus else 0.95,
        "reason": "lower_bound" if plus else ("scaled" if unit else "integer"),
    }


def _count_from_node(node: PageNodeSnapshot, terms: tuple[str, ...]) -> str | None:
    label = " ".join(value for value in (node.content_desc, node.text) if value).strip()
    for term in terms:
        if term not in label:
            continue
        tail = label.split(term, 1)[1]
        tail = tail.replace("，按钮", "").replace(",按钮", "").replace("按钮", "").strip(" ，,:：")
        return tail or None
    return None


def _count_from_group(
    node: PageNodeSnapshot | None,
    nodes: list[PageNodeSnapshot],
    terms: tuple[str, ...],
) -> str | None:
    """Read the count from the control or its immediate semantic group only."""
    if node is None:
        return None
    direct = _count_from_node(node, terms)
    if direct:
        return direct
    rect = parse_bounds(node.bounds)
    if not rect:
        return None
    for candidate in nodes:
        if candidate is node:
            continue
        candidate_rect = parse_bounds(candidate.bounds)
        if not candidate_rect:
            continue
        same_group = bool(
            candidate.parent_resource_id and candidate.parent_resource_id == node.resource_id
        ) or bool(
            node.parent_resource_id and node.parent_resource_id == candidate.resource_id
        ) or bool(
            node.parent_resource_id and node.parent_resource_id == candidate.parent_resource_id
        )
        if not same_group:
            continue
        overlap_or_adjacent = _rects_touch(list(rect), list(candidate_rect)) or (
            abs(((rect[0] + rect[2]) / 2) - ((candidate_rect[0] + candidate_rect[2]) / 2)) <= 180
            and abs(((rect[1] + rect[3]) / 2) - ((candidate_rect[1] + candidate_rect[3]) / 2)) <= 180
        )
        if not overlap_or_adjacent:
            continue
        for value in (candidate.text, candidate.content_desc):
            if value and normalize_count(value)["normalized"] is not None:
                return value.strip()
        nested = _count_from_node(candidate, terms)
        if nested:
            return nested
    return None


def _expand(rect: list[int], margin: int, width: int, height: int) -> list[int]:
    return [
        max(0, rect[0] - margin),
        max(0, rect[1] - margin),
        min(width, rect[2] + margin),
        min(height, rect[3] + margin),
    ]


def _rects_touch(first: list[int], second: list[int]) -> bool:
    return not (
        first[2] < second[0]
        or second[2] < first[0]
        or first[3] < second[1]
        or second[3] < first[1]
    )


def _merge_zones(zones: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deduplicate containment only; never enlarge an L-shaped safe area."""
    merged: list[dict[str, Any]] = []
    for zone in zones:
        current = {"absolute": list(zone["absolute"]), "roles": list(zone["roles"])}
        current_rect = current["absolute"]
        contained = False
        for existing in merged:
            rect = existing["absolute"]
            if current_rect == rect:
                existing["roles"] = sorted(set(existing["roles"]) | set(current["roles"]))
                contained = True
                break
            if rect[0] <= current_rect[0] and rect[1] <= current_rect[1] and rect[2] >= current_rect[2] and rect[3] >= current_rect[3]:
                existing["roles"] = sorted(set(existing["roles"]) | set(current["roles"]))
                contained = True
                break
        if not contained:
            # A larger rectangle may make earlier duplicate rectangles
            # redundant, but unrelated/touching rectangles remain separate.
            covered = [existing for existing in merged if (
                current_rect[0] <= existing["absolute"][0] and current_rect[1] <= existing["absolute"][1]
                and current_rect[2] >= existing["absolute"][2] and current_rect[3] >= existing["absolute"][3]
            )]
            current["roles"] = sorted({
                role
                for existing in covered + [current]
                for role in existing["roles"]
            })
            merged = [existing for existing in merged if existing not in covered]
            merged.append(current)
    return merged


def _add_normalized(zone: dict[str, Any], width: int, height: int) -> dict[str, Any]:
    rect = zone["absolute"]
    return {
        **zone,
        "normalized": [
            round(rect[0] / width, 6),
            round(rect[1] / height, 6),
            round(rect[2] / width, 6),
            round(rect[3] / height, 6),
        ],
    }


def _rect_distance(first: list[int], second: list[int]) -> float:
    dx = max(second[0] - first[2], first[0] - second[2], 0)
    dy = max(second[1] - first[3], first[1] - second[3], 0)
    return math.hypot(dx, dy)


def _build_gesture_safety(
    field_bounds: dict[str, dict[str, Any]],
    width: int,
    height: int,
    *,
    margin_ratio: float,
    missing_fields: list[str],
    caption_state: str = "",
    unbounded_interactive_count: int = 0,
    large_unknown_interactive_count: int = 0,
    double_tap_min_control_distance_px: int | None = None,
    double_tap_min_control_distance_ratio: float | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any] | None, float, int]:
    if width <= 0 or height <= 0:
        safety = {
            "supported": False,
            "source": "dynamic",
            "forbidden_zones": [],
            "forbidden_zone_count": 0,
            "forbidden_roles": [],
            "merged_zone_count": 0,
            "safe_area_ratio": 0.0,
            "unsupported_reason": "screen_bounds_unavailable",
            "lowest_confidence_role": "",
            "safety_margin_px": 0,
            "safety_margin_ratio": margin_ratio,
        }
        return safety, [], None, 0.0, 0

    margin = max(1, round(min(width, height) * margin_ratio))
    zones: list[dict[str, Any]] = []
    role_confidences: dict[str, float] = {}
    for role, evidence in field_bounds.items():
        role_bounds = evidence.get("avoidance_bounds") or [evidence.get("absolute")]
        for rect in role_bounds:
            if isinstance(rect, list) and len(rect) == 4:
                zones.append({"absolute": _expand(rect, margin, width, height), "roles": [role]})
        role_confidences[role] = float(evidence.get("confidence") or 0.0)

    edge_x = max(1, round(width * 0.045))
    top = max(1, round(height * 0.075))
    bottom = max(1, round(height * 0.075))
    zones.extend([
        {"absolute": [0, 0, width, top], "roles": ["system_top"]},
        {"absolute": [0, height - bottom, width, height], "roles": ["system_bottom"]},
        {"absolute": [0, 0, edge_x, height], "roles": ["system_left"]},
        {"absolute": [width - edge_x, 0, width, height], "roles": ["system_right"]},
    ])
    merged = [_add_normalized(zone, width, height) for zone in _merge_zones(zones)]
    blocked_area = sum(
        max(0, zone["absolute"][2] - zone["absolute"][0])
        * max(0, zone["absolute"][3] - zone["absolute"][1])
        for zone in merged
    )
    safe_ratio = round(max(0.0, 1.0 - blocked_area / (width * height)), 4)
    required = {
        "author_name": "author_name_bounds",
        "author_avatar": "author_avatar_bounds",
        "follow_button": "follow_button_bounds",
        "caption": "caption_bounds",
        "music": "music_bounds",
        "like_button": "like_button_bounds",
        "comment_button": "comment_button_bounds",
        "favorite_button": "favorite_button_bounds",
        "share_button": "share_button_bounds",
        "search_entry": "search_entry_bounds",
    }
    absent = [field_name for role, field_name in required.items() if role not in field_bounds]
    missing_fields.extend(field_name for field_name in absent if field_name not in missing_fields)
    right_rail_roles = {
        "like_button", "comment_button", "favorite_button", "share_button",
    }
    right_rail_evidence_count = len(right_rail_roles.intersection(field_bounds))
    unsupported_reason = (
        "interactive_control_bounds_unavailable"
        if unbounded_interactive_count > 0
        else "large_unknown_interactive_surface"
        if large_unknown_interactive_count > 0
        else "right_action_rail_bounds_insufficient"
        if right_rail_evidence_count < 3
        else ""
    )
    detected_commerce_roles = [
        role for role in ("product_entry",) if role in field_bounds
    ]
    detected_ad_roles = [
        role for role in ("ad_action",) if role in field_bounds
    ]
    localized_roles = detected_commerce_roles + detected_ad_roles + [
        role for role in ("live_entry",) if role in field_bounds
    ]
    localized_raw_zones = [
        {"roles": [role], "absolute": list(rect)}
        for role in localized_roles
        for rect in (
            field_bounds[role].get("avoidance_bounds")
            or [field_bounds[role].get("absolute")]
        )
        if isinstance(rect, list) and len(rect) == 4
    ]
    localized_forbidden_bounds = [
        {"role": role, "absolute": list(zone["absolute"])}
        for zone in _merge_zones(localized_raw_zones)
        for role in zone["roles"]
    ]
    deduped_semantic_group_count = sum(
        int(field_bounds[role].get("deduped_candidates_count") or 0)
        for role in localized_roles
    )
    lowest_role = min(role_confidences, key=role_confidences.get) if role_confidences else ""
    safety = {
        "supported": not unsupported_reason,
        "evidence_supported": not unsupported_reason,
        "avoidance_bounds_supported": not unsupported_reason,
        "swipe_plan_available": False,
        "double_tap_region_available": False,
        "interaction_target_reliable": False,
        "source": "dynamic",
        "forbidden_zones": merged,
        "forbidden_zone_count": len(zones),
        "forbidden_roles": sorted({role for zone in zones for role in zone["roles"]}),
        "merged_zone_count": len(merged),
        "safe_area_ratio": safe_ratio,
        "safe_area_ratio_diagnostic_only": True,
        "unsupported_reason": unsupported_reason,
        "lowest_confidence_role": lowest_role,
        "safety_margin_px": margin,
        "safety_margin_ratio": margin_ratio,
        "caption_state": caption_state,
        "caption_absence_authorized": False,
        "unbounded_interactive_count": unbounded_interactive_count,
        "large_unknown_interactive_count": large_unknown_interactive_count,
        "right_rail_evidence_count": right_rail_evidence_count,
        "detected_commerce_roles": detected_commerce_roles,
        "detected_ad_roles": detected_ad_roles,
        "localized_forbidden_bounds": localized_forbidden_bounds,
        "deduped_semantic_group_count": deduped_semantic_group_count,
    }
    if unsupported_reason:
        return safety, [], None, 0.0, 0

    minimum_control_distance = max(
        margin if double_tap_min_control_distance_px is None else max(1, int(double_tap_min_control_distance_px)),
        round(min(width, height) * (margin_ratio if double_tap_min_control_distance_ratio is None else max(0.0, float(double_tap_min_control_distance_ratio)))),
    )
    safety["double_tap_min_control_distance_px"] = minimum_control_distance
    candidates: list[dict[str, Any]] = []
    for ratios in (
        (0.12, 0.22, 0.37, 0.42),
        (0.40, 0.22, 0.68, 0.42),
        (0.15, 0.45, 0.42, 0.62),
        (0.46, 0.45, 0.73, 0.62),
    ):
        rect = [
            round(ratios[0] * width),
            round(ratios[1] * height),
            round(ratios[2] * width),
            round(ratios[3] * height),
        ]
        if any(_rects_touch(rect, zone["absolute"]) for zone in merged):
            continue
        minimum = min((_rect_distance(rect, zone["absolute"]) for zone in merged), default=0.0)
        if minimum < minimum_control_distance:
            continue
        candidates.append({
            "absolute": rect,
            "normalized": list(ratios),
            "minimum_distance_to_controls": round(minimum),
            "source": "dynamic",
        })
    candidates = candidates[:4]
    preferred = max(candidates, key=lambda item: item["minimum_distance_to_controls"], default=None)
    safety["double_tap_region_available"] = bool(preferred)
    confidence = 0.85 if preferred else 0.0
    minimum_distance = int(preferred["minimum_distance_to_controls"]) if preferred else 0
    return safety, candidates, preferred, confidence, minimum_distance


def extract_video_fields(
    snapshot: PageSnapshot,
    *,
    video_signature: str | None = None,
    video_identity_signature: str | None = None,
    video_identity_confidence: float = 0.0,
    safety_margin_ratio: float = 0.018,
    double_tap_min_control_distance_px: int | None = None,
    double_tap_min_control_distance_ratio: float | None = None,
) -> ExtractedVideoFields:
    nodes = snapshot.nodes
    width, height = _screen_size(nodes)
    sources: dict[str, str] = {}
    ambiguous_fields: list[str] = []
    missing_fields: list[str] = []
    out_of_screen = sum(1 for node in nodes if node.bounds and not _node_in_screen(node, width, height))

    def in_content(node: PageNodeSnapshot) -> bool:
        return bool(node.center_ratio and node.center_ratio[0] < 0.82 and 0.35 <= node.center_ratio[1] <= 0.9)

    def author_score(node: PageNodeSnapshot) -> float:
        text = (node.text or "").strip()
        resource = _resource_basename(node)
        if not text or not in_content(node) or any(term in text for term in CONTROL_TERMS):
            return 0.0
        if "subtitle" in resource or text in {"全屏观看", "点击进入直播间"} or normalize_count(text)["normalized"] is not None:
            return 0.0
        score = 0.0
        if resource in {"title", "author", "author_name", "nickname"}:
            score += 0.65
        if text.startswith("@"):
            score += 0.35
        return min(score, 1.0)

    def caption_score(node: PageNodeSnapshot) -> float:
        text = (node.text or "").strip()
        desc = (node.content_desc or "").strip()
        candidate_text = text or desc
        resource = _resource_basename(node)
        rect = parse_bounds(node.bounds)
        usable_bounds = bool(rect and rect[2] > rect[0] and rect[3] > rect[1])
        area_ratio = (
            ((rect[2] - rect[0]) * (rect[3] - rect[1])) / max(1, width * height)
            if usable_bounds
            else 0.0
        )
        strong_anchor = resource in CAPTION_RESOURCE_NAMES
        semantic_location = in_content(node) or (not usable_bounds and strong_anchor)
        normalized_control = re.sub(r"\s+", "", candidate_text)
        if (
            not candidate_text
            or "subtitle" in resource
            or "dynamic" in resource
            or area_ratio > 0.35
            or CAPTION_MEDIA_CONTROL_PATTERN.fullmatch(normalized_control)
        ):
            return 0.0
        if strong_anchor:
            return 0.95
        if (
            not semantic_location
            or not text
            or "textview" not in (node.class_name or "").lower()
            or (desc and "按钮" in desc)
            or any(
                term in candidate_text
                for term in CONTROL_TERMS + COMMERCE_TERMS + AD_TERMS + LIVE_ENTRY_TERMS
            )
        ):
            return 0.0
        return 0.2 if len(text) >= 4 and not text.startswith("@") else 0.0

    def music_score(node: PageNodeSnapshot) -> float:
        resource = _resource_basename(node)
        desc = (node.content_desc or "").strip()
        text = (node.text or "").strip()
        if "汽水音乐按钮" in desc:
            return 0.0
        score = 0.0
        if "music" in resource:
            score += 0.65
        if desc.startswith("音乐，") and desc.endswith("按钮"):
            score += 0.35
        elif "原声" in text:
            score += 0.25
        return min(score, 1.0)

    def role_score(node: PageNodeSnapshot, role: str, terms: tuple[str, ...]) -> float:
        resource = _resource_basename(node)
        label = _label(node)
        score = 0.0
        if role in resource or (role == "favorite" and "collect" in resource):
            score += 0.65
        if any(term in label for term in terms):
            score += 0.35
        if role in {"like", "comment", "favorite", "share"} and node.center_ratio and node.center_ratio[0] >= 0.75:
            score += 0.1
        return min(score, 1.0)

    role_specs: dict[str, tuple[Callable[[PageNodeSnapshot], float], str]] = {
        "author_name": (author_score, "author_semantic"),
        "caption": (caption_score, "caption_semantic"),
        "music": (music_score, "music_semantic"),
        "author_avatar": (
            lambda node: min(
                1.0,
                (0.65 if any(term in _resource_basename(node) for term in ("user_avatar", "avatar")) else 0.0)
                + (0.35 if "头像" in _label(node) else 0.0),
            ),
            "avatar_semantic",
        ),
        "follow_button": (
            lambda node: role_score(node, "follow", ("关注",))
            if node.center_ratio and node.center_ratio[0] >= .75 and node.center_ratio[1] >= .25
            else 0.0,
            "follow_semantic",
        ),
        "like_button": (lambda node: role_score(node, "like", ("喜欢", "点赞")), "control_semantic"),
        "comment_button": (lambda node: role_score(node, "comment", ("评论",)), "control_semantic"),
        "favorite_button": (lambda node: role_score(node, "favorite", ("收藏",)), "control_semantic"),
        "share_button": (lambda node: role_score(node, "share", ("分享",)), "control_semantic"),
        "search_entry": (lambda node: role_score(node, "search", ("搜索",)), "search_semantic"),
        "live_entry": (
            lambda node: _localized_interaction_score(
                node,
                width,
                height,
                terms=LIVE_ENTRY_TERMS,
                resource_terms=LIVE_RESOURCE_TERMS,
            ),
            "live_semantic",
        ),
        "product_entry": (
            lambda node: _localized_interaction_score(
                node,
                width,
                height,
                terms=COMMERCE_TERMS,
                resource_terms=COMMERCE_RESOURCE_TERMS,
            ),
            "product_semantic",
        ),
        "ad_action": (
            lambda node: _localized_interaction_score(
                node,
                width,
                height,
                terms=AD_TERMS,
                resource_terms=AD_RESOURCE_TERMS,
            ),
            "ad_semantic",
        ),
    }

    primary_nodes: dict[str, PageNodeSnapshot] = {}
    field_bounds: dict[str, dict[str, Any]] = {}
    caption_ranked: list[tuple[PageNodeSnapshot, float]] = []
    for role, (scorer, source) in role_specs.items():
        ranked = _rank(nodes, scorer)
        if role == "caption":
            caption_ranked = ranked
        node, evidence, ambiguous = _role_evidence(ranked, width, height, source)
        if role in {"product_entry", "ad_action", "live_entry"} and node and evidence:
            target, ancestor_depth = _localized_interaction_target(node, nodes, width, height)
            if target is not node:
                localized = _bounds_payload(
                    target,
                    width,
                    height,
                    confidence=float(evidence.get("confidence") or 0.0),
                    source=f"{source}_clickable_ancestor",
                )
                if localized:
                    localized.update({
                        "text": node.text or "",
                        "content_desc": node.content_desc or "",
                        "semantic_resource_id": node.resource_id or "",
                        "candidates": list(evidence.get("candidates") or []),
                        "raw_candidates_count": int(evidence.get("raw_candidates_count") or 0),
                        "semantic_group_count": int(evidence.get("semantic_group_count") or 0),
                        "deduped_candidates_count": int(evidence.get("deduped_candidates_count") or 0),
                        "selected_priority_reason": "nearest_localized_clickable_ancestor",
                        "interaction_target_reliable": True,
                        "avoidance_bounds_supported": True,
                        "avoidance_bounds": [list(localized["absolute"])],
                        "ambiguity_reason": str(evidence.get("ambiguity_reason") or ""),
                        "selected_ancestor_depth": ancestor_depth,
                    })
                    evidence = localized
        if node and (evidence or role == "caption"):
            primary_nodes[role] = node
        if node and evidence:
            field_bounds[role] = evidence
            sources[role] = source
        if ambiguous:
            ambiguous_fields.append(role)

    known_avoidance_bounds = [
        list(rect)
        for evidence in field_bounds.values()
        for rect in (evidence.get("avoidance_bounds") or [evidence.get("absolute")])
        if isinstance(rect, list) and len(rect) == 4
    ]
    unknown_interactive_zones: list[dict[str, Any]] = []
    unbounded_interactive_count = 0
    large_unknown_interactive_count = 0
    trusted_role_nodes = {
        role: node for role, node in primary_nodes.items()
        if role in field_bounds
    }
    nodes_by_index = {node.raw_index: node for node in nodes}
    children_by_index: dict[int, list[int]] = {node.raw_index: [] for node in nodes}
    for node in nodes:
        if node.parent_index in children_by_index:
            children_by_index[node.parent_index].append(node.raw_index)
    known_role_ancestor_indexes: set[int] = set()
    for role_node in trusted_role_nodes.values():
        parent_index = role_node.parent_index
        while parent_index is not None and parent_index not in known_role_ancestor_indexes:
            known_role_ancestor_indexes.add(parent_index)
            parent = nodes_by_index.get(parent_index)
            parent_index = parent.parent_index if parent else None

    def is_known_structural_shell(
        candidate: PageNodeSnapshot,
        local: list[int],
    ) -> bool:
        node_width = local[2] - local[0]
        top_shell = bool(
            snapshot.feed_top_nav_present
            and node_width > width * 0.9
            and local[1] <= height * 0.02
            and local[3] <= height * 0.2
        )
        bottom_shell = bool(
            snapshot.feed_bottom_tab_present
            and node_width > width * 0.9
            and local[1] >= height * 0.8
            and local[3] >= height * 0.98
        )
        if not (top_shell or bottom_shell):
            return False

        descendant_centers: list[float] = []
        pending = list(children_by_index.get(candidate.raw_index, []))
        while pending:
            child_index = pending.pop()
            child = nodes_by_index[child_index]
            pending.extend(children_by_index.get(child_index, []))
            child_rect = parse_bounds(child.bounds)
            child_local = (
                _clip_to_screen(child_rect, width, height)
                if child.clickable and child_rect else None
            )
            if not child_local:
                continue
            child_width = child_local[2] - child_local[0]
            child_height = child_local[3] - child_local[1]
            if child_width <= width * 0.35 and child_height <= height * 0.2:
                descendant_centers.append((child_local[0] + child_local[2]) / 2)
        return bool(
            len(descendant_centers) >= 3
            and max(descendant_centers) - min(descendant_centers) >= width * 0.4
        )

    for candidate in nodes:
        if not candidate.clickable or (
            candidate.package_name and candidate.package_name not in DOUYIN_PACKAGES
        ):
            continue
        rect = parse_bounds(candidate.bounds)
        if not rect:
            unbounded_interactive_count += 1
            continue
        clipped = _clip_to_screen(rect, width, height)
        if clipped is None:
            continue
        local = list(clipped)
        node_width = local[2] - local[0]
        node_height = local[3] - local[1]
        if (
            candidate.raw_index in known_role_ancestor_indexes
            or is_known_structural_shell(candidate, local)
        ):
            continue
        if any(
            known[0] <= local[0] and known[1] <= local[1]
            and known[2] >= local[2] and known[3] >= local[3]
            for known in known_avoidance_bounds
        ):
            continue
        area_ratio = node_width * node_height / max(1, width * height)
        large_surface = bool(
            area_ratio > 0.25
            or node_width > width * 0.9
            or node_height > height * 0.45
        )
        if large_surface:
            if _trusted_large_media_surface(
                candidate,
                trusted_role_nodes,
                nodes_by_index,
                children_by_index,
                screen_width=width,
                screen_height=height,
                feed_skeleton_present=bool(snapshot.feed_skeleton_present),
            ):
                continue
            large_unknown_interactive_count += 1
            continue
        zone = {
            "absolute": local,
            "roles": ["unknown_interactive_control"],
        }
        if "edittext" in (candidate.class_name or "").lower():
            unknown_interactive_zones.insert(0, zone)
        else:
            unknown_interactive_zones.append(zone)
    unknown_interactive_bounds = [
        list(zone["absolute"])
        for zone in _merge_zones(unknown_interactive_zones)
    ]
    if unknown_interactive_bounds:
        field_bounds["unknown_interactive_control"] = {
            "absolute": list(unknown_interactive_bounds[0]),
            "normalized": [
                round(unknown_interactive_bounds[0][0] / width, 6),
                round(unknown_interactive_bounds[0][1] / height, 6),
                round(unknown_interactive_bounds[0][2] / width, 6),
                round(unknown_interactive_bounds[0][3] / height, 6),
            ],
            "confidence": 0.7,
            "source": "localized_clickable_unknown",
            "candidates": [],
            "raw_candidates_count": len(unknown_interactive_bounds),
            "semantic_group_count": len(unknown_interactive_bounds),
            "deduped_candidates_count": len(unknown_interactive_bounds),
            "selected_priority_reason": "localized_clickable_not_assigned_to_known_role",
            "interaction_target_reliable": True,
            "avoidance_bounds_supported": True,
            "avoidance_bounds": unknown_interactive_bounds,
            "ambiguity_reason": "",
        }
        sources["unknown_interactive_control"] = "localized_clickable_unknown"

    author = primary_nodes.get("author_name")
    caption_node = primary_nodes.get("caption")
    caption_evidence: dict[str, Any] = {
        "state": "temporarily_incomplete",
        "extraction_status": "candidate_found" if caption_node else "extraction_not_found",
        "raw_candidate_count": len(caption_ranked),
        "selected_node": {
            "raw_index": caption_node.raw_index,
            "resource_id": caption_node.resource_id or "",
            "text": caption_node.text or "",
            "content_desc": caption_node.content_desc or "",
        } if caption_node else {},
        "selected_ancestor_depth": 0,
        "fallback_reason": "",
        "bounds": None,
        "confidence": round(caption_ranked[0][1], 3) if caption_ranked else 0.0,
        "ambiguity_reason": "",
        "fresh_confirmation_count": 1,
        "structurally_confirmed_absent": False,
        "absence_proof": "",
        "action_authorized": False,
    }
    if "caption" in ambiguous_fields:
        field_bounds.pop("caption", None)
        caption_evidence.update({
            "state": "unknown_or_ambiguous",
            "fallback_reason": "ambiguous_caption_candidates",
            "ambiguity_reason": "distinct_semantic_groups_close_score",
        })
    elif caption_node and "caption" in field_bounds:
        caption_evidence.update({
            "state": "present_with_bounds",
            "bounds": list(field_bounds["caption"]["absolute"]),
            "action_authorized": True,
        })
    elif caption_node:
        ancestor, ancestor_depth = _safe_caption_ancestor(caption_node, nodes, width, height)
        if ancestor:
            payload = _bounds_payload(
                ancestor,
                width,
                height,
                confidence=min(0.9, float(caption_ranked[0][1])),
                source="caption_parent_semantic",
            )
            if payload:
                payload.update({
                    "raw_candidates_count": len(caption_ranked),
                    "semantic_group_count": 1,
                    "deduped_candidates_count": 1,
                    "selected_priority_reason": "nearest_safe_caption_ancestor",
                    "interaction_target_reliable": True,
                    "avoidance_bounds_supported": True,
                    "avoidance_bounds": [list(payload["absolute"])],
                    "ambiguity_reason": "",
                })
                field_bounds["caption"] = payload
                sources["caption"] = "caption_parent_semantic"
                caption_evidence.update({
                    "state": "present_parent_bounds",
                    "selected_ancestor_depth": ancestor_depth,
                    "fallback_reason": "caption_text_bounds_unusable_using_nearest_safe_ancestor",
                    "bounds": list(payload["absolute"]),
                    "confidence": payload["confidence"],
                    "action_authorized": True,
                })
        if "caption" not in field_bounds:
            caption_evidence.update({
                "state": "unknown_or_ambiguous",
                "fallback_reason": "no_safe_caption_ancestor",
            })

    music_node = primary_nodes.get("music")
    author_text = (author.text or "").strip() if author else None
    caption_raw = (caption_node.text or caption_node.content_desc or "").strip() if caption_node else None
    caption_normalized = CAPTION_CONTROL_PATTERN.sub("", caption_raw).strip() if caption_raw else None
    caption_truncated = bool(caption_raw and caption_normalized != caption_raw)
    hashtags = HASHTAG_PATTERN.findall(caption_normalized or "")[:20]
    music_label = (music_node.content_desc or music_node.text or "").strip() if music_node else ""
    music_title = None
    if music_label.startswith("音乐，"):
        music_title = music_label[len("音乐，"):]
        music_title = re.sub(r"[，,]?\s*按钮\s*$", "", music_title).strip(" ，,") or None
    elif music_label:
        music_title = music_label

    count_specs = {
        "like": ("like_button", ("喜欢", "点赞")),
        "comment": ("comment_button", ("评论",)),
        "favorite": ("favorite_button", ("收藏",)),
        "share": ("share_button", ("分享",)),
    }
    count_details: dict[str, dict[str, Any]] = {}
    for name, (role, terms) in count_specs.items():
        node = primary_nodes.get(role)
        count_details[name] = normalize_count(_count_from_group(node, nodes, terms))

    live_badge_node = next(
        (node for node in nodes if any(term in _label(node) for term in ("直播中", "正在直播", "直播预览"))),
        None,
    )
    live_entry_node = primary_nodes.get("live_entry")
    live_shop_node = primary_nodes.get("product_entry")
    is_live_preview = bool(snapshot.feed_skeleton_present and (snapshot.live_preview_markers or live_badge_node or live_entry_node))
    labels = [_label(node) for node in nodes]

    for field_name, role in (
        ("author_name_bounds", "author_name"),
        ("author_avatar_bounds", "author_avatar"),
        ("follow_button_bounds", "follow_button"),
        ("caption_bounds", "caption"),
        ("music_bounds", "music"),
        ("like_button_bounds", "like_button"),
        ("comment_button_bounds", "comment_button"),
        ("favorite_button_bounds", "favorite_button"),
        ("share_button_bounds", "share_button"),
        ("search_entry_bounds", "search_entry"),
    ):
        if role not in field_bounds:
            missing_fields.append(field_name)
    if not author_text:
        missing_fields.append("author_display_name")
    if not caption_raw:
        missing_fields.append("caption_raw")
    if not music_title:
        missing_fields.append("music_title")

    safety, double_regions, preferred_double, double_confidence, minimum_distance = _build_gesture_safety(
        field_bounds,
        width,
        height,
        margin_ratio=max(0.005, min(float(safety_margin_ratio), 0.08)),
        missing_fields=missing_fields,
        caption_state=str(caption_evidence["state"]),
        unbounded_interactive_count=unbounded_interactive_count,
        large_unknown_interactive_count=large_unknown_interactive_count,
        double_tap_min_control_distance_px=double_tap_min_control_distance_px,
        double_tap_min_control_distance_ratio=double_tap_min_control_distance_ratio,
    )
    role_confidences = [float(value.get("confidence") or 0.0) for value in field_bounds.values()]
    extraction_confidence = round(sum(role_confidences) / len(role_confidences), 3) if role_confidences else 0.0
    safety["interaction_target_reliable"] = (
        not bool(ambiguous_fields)
        and caption_evidence["state"] in {"present_with_bounds", "present_parent_bounds"}
    )
    field_states: dict[str, str] = {}
    for role in role_specs:
        field_states[role] = "ambiguous" if role in ambiguous_fields else "present" if role in field_bounds else "extraction_missed"
    field_states["unknown_interactive_control"] = (
        "present" if "unknown_interactive_control" in field_bounds else "extraction_missed"
    )
    field_states["caption"] = str(caption_evidence["state"])
    for name, detail in count_details.items():
        field_states[f"{name}_count"] = "present" if detail["normalized"] is not None else "genuinely_absent"

    return ExtractedVideoFields(
        author_name=author_text,
        author_id=author_text[1:] if author_text and author_text.startswith("@") else None,
        caption=caption_raw,
        music_title=music_title,
        like_count=count_details["like"]["raw"] or None,
        comment_count=count_details["comment"]["raw"] or None,
        favorite_count=count_details["favorite"]["raw"] or None,
        share_count=count_details["share"]["raw"] or None,
        avatar_candidate=primary_nodes.get("author_avatar").bounds if primary_nodes.get("author_avatar") else None,
        product_hint="product" if primary_nodes.get("product_entry") else None,
        category_hint="ad" if primary_nodes.get("ad_action") else None,
        is_live_preview_candidate=is_live_preview,
        live_badge_text=_label(live_badge_node) if live_badge_node else None,
        live_entry_text=_label(live_entry_node) if live_entry_node else None,
        live_shop_text=_label(live_shop_node) if live_shop_node else None,
        live_author_candidate=author_text if is_live_preview else None,
        live_caption_candidate=caption_raw if is_live_preview else None,
        confidence=extraction_confidence,
        field_sources=sources,
        video_identity_signature=video_identity_signature,
        video_signature=video_signature,
        video_identity_confidence=max(0.0, min(float(video_identity_confidence), 1.0)),
        author_display_name=author_text,
        author_name_bounds=field_bounds.get("author_name"),
        author_avatar_bounds=field_bounds.get("author_avatar"),
        follow_button_bounds=field_bounds.get("follow_button"),
        author_confidence=float(field_bounds.get("author_name", {}).get("confidence") or 0.0),
        author_source=sources.get("author_name", ""),
        caption_raw=caption_raw,
        caption_normalized=caption_normalized,
        caption_bounds=field_bounds.get("caption"),
        caption_truncated=caption_truncated,
        hashtag_list=hashtags,
        caption_confidence=float(field_bounds.get("caption", {}).get("confidence") or 0.0),
        caption_source=sources.get("caption", ""),
        caption_evidence=caption_evidence,
        music_bounds=field_bounds.get("music"),
        music_confidence=float(field_bounds.get("music", {}).get("confidence") or 0.0),
        like_count_raw=count_details["like"]["raw"] or None,
        like_count_normalized=count_details["like"]["normalized"],
        like_button_bounds=field_bounds.get("like_button"),
        comment_count_raw=count_details["comment"]["raw"] or None,
        comment_count_normalized=count_details["comment"]["normalized"],
        comment_button_bounds=field_bounds.get("comment_button"),
        favorite_count_raw=count_details["favorite"]["raw"] or None,
        favorite_count_normalized=count_details["favorite"]["normalized"],
        favorite_button_bounds=field_bounds.get("favorite_button"),
        share_count_raw=count_details["share"]["raw"] or None,
        share_count_normalized=count_details["share"]["normalized"],
        share_button_bounds=field_bounds.get("share_button"),
        count_details=count_details,
        live_entry_bounds=field_bounds.get("live_entry"),
        product_entry_bounds=field_bounds.get("product_entry"),
        ad_action_bounds=field_bounds.get("ad_action"),
        search_entry_bounds=field_bounds.get("search_entry"),
        screen_bounds=[0, 0, width, height] if width and height else [],
        screen_width=width,
        screen_height=height,
        field_bounds=field_bounds,
        extraction_confidence=extraction_confidence,
        missing_fields=sorted(set(missing_fields)),
        ambiguous_fields=sorted(set(ambiguous_fields)),
        field_states=field_states,
        out_of_screen_bounds_count=out_of_screen,
        gesture_safety=safety,
        safe_double_tap_regions=double_regions,
        preferred_double_tap_region=preferred_double,
        double_tap_region_confidence=double_confidence,
        minimum_distance_to_controls=minimum_distance,
    )
