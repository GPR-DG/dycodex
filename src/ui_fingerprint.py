from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
import re
import xml.etree.ElementTree as ET


class MatchStatus(str, Enum):
    FOUND = "FOUND"
    NOT_FOUND = "NOT_FOUND"
    LOW_CONFIDENCE = "LOW_CONFIDENCE"
    AMBIGUOUS = "AMBIGUOUS"


@dataclass(frozen=True)
class FingerprintNode:
    index: int
    depth: int
    parent_index: int | None
    text: str | None
    content_desc: str | None
    class_name: str | None
    resource_id: str | None
    bounds: str | None
    clickable: bool
    enabled: bool
    selected: bool
    center: tuple[float, float] | None
    center_ratio: tuple[float, float] | None
    parent_resource_id: str | None = None
    parent_class: str | None = None

    @property
    def label(self) -> str:
        return self.content_desc or self.text or self.resource_id or self.class_name or "node"


@dataclass(frozen=True)
class TargetMatch:
    target_name: str
    status: str
    found: bool
    ambiguous: bool
    confidence: float
    reason: str
    label: str = ""
    text: str = ""
    content_desc: str = ""
    class_name: str = ""
    resource_id: str = ""
    bounds: str = ""
    center: tuple[float, float] | None = None
    center_ratio: tuple[float, float] | None = None
    clickable: bool = False
    enabled: bool = False
    selected: bool = False
    parent_resource_id: str = ""
    parent_class: str = ""
    matched_rules: list[str] = field(default_factory=list)
    candidates_count: int = 0
    raw_candidates_count: int | None = None
    deduped_candidates_count: int | None = None
    selected_priority_reason: str | None = None
    top2_gap: float | None = None
    favorite_state: str | None = None
    like_state: str | None = None
    top1_label: str | None = None
    top2_label: str | None = None
    top1_summary: str | None = None
    top2_summary: str | None = None


@dataclass(frozen=True)
class TargetRule:
    target_name: str
    keywords: tuple[str, ...]
    weak_keywords: tuple[str, ...]
    exact_resource_ids: tuple[str, ...]
    related_id_keywords: tuple[str, ...]
    valid_classes: tuple[str, ...]
    region_name: str
    parent_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class CandidateScore:
    node: FingerprintNode
    confidence: float
    matched_rules: list[str]


TOP_NAV_RESOURCE_ID = "com.ss.android.ugc.aweme:id/t6-"

VALID_TOP_CLASSES = (
    "android.widget.Button",
    "android.view.View",
    "android.widget.ImageView",
    "android.widget.FrameLayout",
)
VALID_RIGHT_CLASSES = (
    "android.widget.LinearLayout",
    "android.widget.FrameLayout",
    "android.view.View",
)

TARGET_RULES: dict[str, TargetRule] = {
    "sidebar_menu": TargetRule(
        target_name="sidebar_menu",
        keywords=("\u4fa7\u8fb9\u680f", "\u83dc\u5355", "menu", "more"),
        weak_keywords=("drawer", "sidebar"),
        exact_resource_ids=(),
        related_id_keywords=("2fp",),
        valid_classes=VALID_TOP_CLASSES,
        region_name="left_top",
        parent_keywords=("FrameLayout", TOP_NAV_RESOURCE_ID, "2fp"),
    ),
    "search_button": TargetRule(
        target_name="search_button",
        keywords=("\u641c\u7d22", "search"),
        weak_keywords=("discover",),
        exact_resource_ids=(),
        related_id_keywords=("2g0",),
        valid_classes=VALID_TOP_CLASSES,
        region_name="right_top",
        parent_keywords=("FrameLayout", TOP_NAV_RESOURCE_ID, "2g0"),
    ),
    "comment_button": TargetRule(
        target_name="comment_button",
        keywords=("\u8bc4\u8bba",),
        weak_keywords=("comment",),
        exact_resource_ids=("com.ss.android.ugc.aweme:id/comment_layout", "com.ss.android.ugc.aweme:id/comment_container"),
        related_id_keywords=("comment",),
        valid_classes=("android.widget.FrameLayout", "android.widget.LinearLayout", "android.view.View"),
        region_name="comment",
        parent_keywords=("LinearLayout", "FrameLayout"),
    ),
    "favorite_button": TargetRule(
        target_name="favorite_button",
        keywords=("\u6536\u85cf", "\u672a\u9009\u4e2d", "\u5df2\u9009\u4e2d"),
        weak_keywords=(),
        exact_resource_ids=("com.ss.android.ugc.aweme:id/d_1",),
        related_id_keywords=(),
        valid_classes=VALID_RIGHT_CLASSES,
        region_name="favorite",
        parent_keywords=("FrameLayout", "LinearLayout"),
    ),
    "share_button": TargetRule(
        target_name="share_button",
        keywords=("\u5206\u4eab", "\u8f6c\u53d1"),
        weak_keywords=("share",),
        exact_resource_ids=("com.ss.android.ugc.aweme:id/zk=",),
        related_id_keywords=("share",),
        valid_classes=VALID_RIGHT_CLASSES,
        region_name="share",
        parent_keywords=("FrameLayout", "LinearLayout"),
    ),
    "like_button": TargetRule(
        target_name="like_button",
        keywords=("\u559c\u6b22", "\u70b9\u8d5e", "\u672a\u70b9\u8d5e", "\u5df2\u70b9\u8d5e"),
        weak_keywords=("like",),
        exact_resource_ids=("com.ss.android.ugc.aweme:id/gnx",),
        related_id_keywords=("like", "gnx"),
        valid_classes=VALID_RIGHT_CLASSES,
        region_name="like",
        parent_keywords=("FrameLayout", "LinearLayout"),
    ),
}


def clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def clean(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    return value or None


def bool_attr(value: str | None) -> bool:
    return str(value).strip().lower() == "true"


def parse_bounds(bounds: str | None) -> tuple[int, int, int, int] | None:
    if not bounds:
        return None
    numbers = re.findall(r"-?\d+", bounds)
    if len(numbers) != 4:
        return None
    return tuple(int(item) for item in numbers)  # type: ignore[return-value]


def bounds_area(bounds: str | None) -> int:
    parsed = parse_bounds(bounds)
    if not parsed:
        return 0
    left, top, right, bottom = parsed
    return max(0, right - left) * max(0, bottom - top)


def bounds_overlap_ratio(first: str | None, second: str | None) -> float:
    first_bounds = parse_bounds(first)
    second_bounds = parse_bounds(second)
    if not first_bounds or not second_bounds:
        return 0.0
    left1, top1, right1, bottom1 = first_bounds
    left2, top2, right2, bottom2 = second_bounds
    overlap_width = max(0, min(right1, right2) - max(left1, left2))
    overlap_height = max(0, min(bottom1, bottom2) - max(top1, top2))
    overlap_area = overlap_width * overlap_height
    min_area = min(bounds_area(first), bounds_area(second))
    if min_area <= 0:
        return 0.0
    return overlap_area / float(min_area)


def calc_center(bounds: str | None) -> tuple[float, float] | None:
    parsed = parse_bounds(bounds)
    if not parsed:
        return None
    left, top, right, bottom = parsed
    return ((left + right) / 2.0, (top + bottom) / 2.0)


def calc_center_ratio(center: tuple[float, float] | None, screen_width: int, screen_height: int) -> tuple[float, float] | None:
    if center is None or screen_width <= 0 or screen_height <= 0:
        return None
    return (center[0] / float(screen_width), center[1] / float(screen_height))


def infer_screen_size_from_nodes(nodes: list[dict[str, str]]) -> tuple[int, int]:
    max_right = 0
    max_bottom = 0
    for attrs in nodes:
        parsed = parse_bounds(attrs.get("bounds"))
        if not parsed:
            continue
        _, _, right, bottom = parsed
        max_right = max(max_right, right)
        max_bottom = max(max_bottom, bottom)
    return max(max_right, 1), max(max_bottom, 1)


def parse_ui_xml(xml_text: str | None, screen_width: int | None = None, screen_height: int | None = None) -> list[FingerprintNode]:
    if not xml_text:
        return []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    raw_nodes: list[tuple[int, int | None, dict[str, str]]] = []

    def visit(element: ET.Element, depth: int, parent_index: int | None) -> None:
        current_parent = parent_index
        if element.tag == "node":
            current_parent = len(raw_nodes)
            raw_nodes.append((depth, parent_index, dict(element.attrib)))
        for child in list(element):
            visit(child, depth + 1, current_parent)

    visit(root, 0, None)
    raw_attrs = [attrs for _, _, attrs in raw_nodes]
    inferred_width, inferred_height = infer_screen_size_from_nodes(raw_attrs)
    width = int(screen_width or inferred_width)
    height = int(screen_height or inferred_height)

    nodes: list[FingerprintNode] = []
    for index, (depth, parent_index, attrs) in enumerate(raw_nodes):
        bounds = clean(attrs.get("bounds"))
        center = calc_center(bounds)
        center_ratio = calc_center_ratio(center, width, height)
        nodes.append(
            FingerprintNode(
                index=index,
                depth=depth,
                parent_index=parent_index,
                text=clean(attrs.get("text")),
                content_desc=clean(attrs.get("content-desc")),
                class_name=clean(attrs.get("class") or attrs.get("className")),
                resource_id=clean(attrs.get("resource-id")),
                bounds=bounds,
                clickable=bool_attr(attrs.get("clickable")),
                enabled=bool_attr(attrs.get("enabled")),
                selected=bool_attr(attrs.get("selected")),
                center=center,
                center_ratio=center_ratio,
            )
        )

    with_parent: list[FingerprintNode] = []
    for node in nodes:
        parent = nodes[node.parent_index] if node.parent_index is not None and node.parent_index < len(nodes) else None
        with_parent.append(
            FingerprintNode(
                index=node.index,
                depth=node.depth,
                parent_index=node.parent_index,
                text=node.text,
                content_desc=node.content_desc,
                class_name=node.class_name,
                resource_id=node.resource_id,
                bounds=node.bounds,
                clickable=node.clickable,
                enabled=node.enabled,
                selected=node.selected,
                center=node.center,
                center_ratio=node.center_ratio,
                parent_resource_id=parent.resource_id if parent else None,
                parent_class=parent.class_name if parent else None,
            )
        )
    return with_parent


def node_text(node: FingerprintNode, include_id: bool = True) -> str:
    values = [node.content_desc, node.text, node.class_name]
    if include_id:
        values.append(node.resource_id)
    return " ".join(value or "" for value in values).lower()


def has_any(text: str, words: tuple[str, ...] | list[str]) -> bool:
    return any(word.lower() in text for word in words)


def in_region(node: FingerprintNode, region_name: str) -> bool:
    ratio = node.center_ratio
    if ratio is None:
        return False
    x, y = ratio
    if region_name == "top":
        return y <= 0.12
    if region_name == "left_top":
        return x <= 0.18 and y <= 0.12
    if region_name == "right_top":
        return x >= 0.82 and y <= 0.12
    if region_name == "right_side":
        return x >= 0.70
    if region_name == "like":
        return x >= 0.70 and 0.35 <= y <= 0.65
    if region_name == "comment":
        return x >= 0.70 and 0.45 <= y <= 0.75
    if region_name == "favorite":
        return x >= 0.70 and 0.60 <= y <= 0.85
    if region_name == "share":
        return x >= 0.70 and 0.70 <= y <= 0.95
    return False


def big_region_for(region_name: str) -> str:
    if region_name in ("left_top", "right_top"):
        return "top"
    if region_name in ("like", "comment", "favorite", "share"):
        return "right_side"
    return region_name


def score_node(node: FingerprintNode, rule: TargetRule) -> CandidateScore:
    matched: list[str] = []
    confidence = 0.0

    strong_text = " ".join(value or "" for value in [node.content_desc, node.text]).lower()
    full_text = node_text(node, include_id=True)

    if has_any(strong_text, rule.keywords):
        confidence += 0.30
        matched.append("semantic_strong=0.30")
    elif has_any(full_text, rule.keywords) or has_any(full_text, rule.weak_keywords):
        confidence += 0.15
        matched.append("semantic_weak=0.15")

    if node.resource_id and node.resource_id in rule.exact_resource_ids:
        confidence += 0.20
        matched.append("resource_id_exact=0.20")
    elif node.resource_id and has_any(node.resource_id.lower(), rule.related_id_keywords):
        confidence += 0.10
        matched.append("resource_id_related=0.10")

    if node.class_name in rule.valid_classes:
        confidence += 0.05
        matched.append("class_valid=0.05")
    if node.clickable:
        confidence += 0.05
        matched.append("clickable=0.05")
    if node.enabled:
        confidence += 0.05
        matched.append("enabled=0.05")

    if in_region(node, rule.region_name):
        confidence += 0.25
        matched.append(f"region_{rule.region_name}=0.25")
    elif in_region(node, big_region_for(rule.region_name)):
        confidence += 0.10
        matched.append(f"region_{big_region_for(rule.region_name)}=0.10")

    parent_text = " ".join(value or "" for value in [node.parent_resource_id, node.parent_class])
    if node.clickable and has_any(parent_text.lower(), rule.parent_keywords):
        confidence += 0.10
        matched.append("parent_hint=0.10")

    return CandidateScore(node=node, confidence=clamp(confidence), matched_rules=matched)


def has_comment_anchor(node: FingerprintNode) -> bool:
    resource_id = node.resource_id or ""
    if resource_id in TARGET_RULES["comment_button"].exact_resource_ids:
        return True
    if "comment" in resource_id.lower():
        return True
    label_text = " ".join(value or "" for value in [node.content_desc, node.text, node.label])
    return re.search(r"\u8bc4\u8bba.*\u6309\u94ae", label_text) is not None


def filter_candidates_for_target(target_name: str, scores: list[CandidateScore]) -> list[CandidateScore]:
    candidates = [score for score in scores if score.confidence > 0.0]
    if target_name != "comment_button":
        return candidates
    return [score for score in candidates if has_comment_anchor(score.node)]


def status_for(top1: CandidateScore | None, top2: CandidateScore | None) -> tuple[str, bool, bool, str, float | None]:
    if top1 is None:
        return MatchStatus.NOT_FOUND.value, False, False, "no candidates", None
    top2_gap = None if top2 is None else clamp(top1.confidence - top2.confidence)
    if top1.confidence < 0.50:
        return MatchStatus.NOT_FOUND.value, False, False, "top confidence below 0.50", top2_gap
    if top1.confidence < 0.75:
        return MatchStatus.LOW_CONFIDENCE.value, False, False, "top confidence between 0.50 and 0.75", top2_gap
    if top2 is not None and top2_gap is not None and top2_gap <= 0.10:
        return MatchStatus.AMBIGUOUS.value, False, True, "top2 gap <= 0.10", top2_gap
    return MatchStatus.FOUND.value, True, False, "matched with confidence >= 0.75", top2_gap


def has_parent_child_relation(first: FingerprintNode, second: FingerprintNode, nodes: list[FingerprintNode]) -> bool:
    def is_ancestor(ancestor_index: int, child: FingerprintNode) -> bool:
        parent_index = child.parent_index
        while parent_index is not None and 0 <= parent_index < len(nodes):
            if parent_index == ancestor_index:
                return True
            parent_index = nodes[parent_index].parent_index
        return False

    return is_ancestor(first.index, second) or is_ancestor(second.index, first)


def is_same_comment_group(first: CandidateScore, second: CandidateScore, nodes: list[FingerprintNode]) -> bool:
    first_node = first.node
    second_node = second.node
    if not in_region(first_node, "comment") or not in_region(second_node, "comment"):
        return False
    parent_child = has_parent_child_relation(first_node, second_node, nodes)
    if parent_child and bounds_overlap_ratio(first_node.bounds, second_node.bounds) >= 0.60:
        return True
    if first_node.center_ratio is None or second_node.center_ratio is None:
        return False
    x_gap = abs(first_node.center_ratio[0] - second_node.center_ratio[0])
    y_gap = abs(first_node.center_ratio[1] - second_node.center_ratio[1])
    if x_gap > 0.03 or y_gap > 0.03:
        return False
    return bounds_overlap_ratio(first_node.bounds, second_node.bounds) >= 0.60 or parent_child


def comment_candidate_priority(candidate: CandidateScore) -> tuple[int, int, int]:
    node = candidate.node
    if node.resource_id == "com.ss.android.ugc.aweme:id/comment_layout":
        return (4, int(node.clickable), bounds_area(node.bounds))
    if node.resource_id == "com.ss.android.ugc.aweme:id/comment_container":
        return (3, int(node.clickable), bounds_area(node.bounds))
    if node.clickable:
        return (2, int(node.clickable), bounds_area(node.bounds))
    return (1, int(node.clickable), bounds_area(node.bounds))


def comment_priority_reason(candidate: CandidateScore) -> str:
    node = candidate.node
    if node.resource_id == "com.ss.android.ugc.aweme:id/comment_layout":
        return "resource_id_exact:comment_layout"
    if node.resource_id == "com.ss.android.ugc.aweme:id/comment_container":
        return "resource_id_exact:comment_container"
    if node.clickable:
        return "clickable_outer_container"
    return "larger_area"


def dedupe_comment_candidates(candidates: list[CandidateScore], nodes: list[FingerprintNode]) -> tuple[list[CandidateScore], dict[int, str]]:
    groups: list[list[CandidateScore]] = []
    for candidate in candidates:
        for group in groups:
            if any(is_same_comment_group(candidate, existing, nodes) for existing in group):
                group.append(candidate)
                break
        else:
            groups.append([candidate])

    selected: list[CandidateScore] = []
    reasons: dict[int, str] = {}
    for group in groups:
        best = max(group, key=comment_candidate_priority)
        selected.append(best)
        reason = comment_priority_reason(best)
        if len(group) > 1:
            reason = f"{reason}; deduped_same_group={len(group)}"
        reasons[best.node.index] = reason

    selected.sort(key=lambda item: item.confidence, reverse=True)
    return selected, reasons


def is_comment_strong_anchor(candidate: CandidateScore | None, deduped_count: int, selected_priority_reason: str | None) -> bool:
    if candidate is None:
        return False
    node = candidate.node
    if node.resource_id != "com.ss.android.ugc.aweme:id/comment_layout":
        return False
    if not in_region(node, "comment"):
        return False
    if not node.enabled:
        return False
    if deduped_count != 1:
        return False
    return node.clickable or "deduped_same_group=" in (selected_priority_reason or "")


def apply_comment_strong_anchor_floor(
    candidate: CandidateScore | None,
    deduped_count: int,
    selected_priority_reason: str | None,
) -> CandidateScore | None:
    if candidate is None or not is_comment_strong_anchor(candidate, deduped_count, selected_priority_reason):
        return candidate
    confidence = clamp(max(candidate.confidence, 0.80))
    matched_rules = list(candidate.matched_rules)
    if "comment_strong_anchor" not in matched_rules:
        matched_rules.append("comment_strong_anchor")
    if "confidence_floor:0.80" not in matched_rules:
        matched_rules.append("confidence_floor:0.80")
    return CandidateScore(node=candidate.node, confidence=confidence, matched_rules=matched_rules)


def state_for_target(target_name: str, node: FingerprintNode | None) -> tuple[str | None, str | None]:
    text = " ".join(value or "" for value in [node.content_desc if node else None, node.text if node else None])
    favorite_state = None
    like_state = None
    if target_name == "favorite_button":
        if "\u672a\u9009\u4e2d" in text:
            favorite_state = "unselected"
        elif "\u5df2\u9009\u4e2d" in text:
            favorite_state = "selected"
        else:
            favorite_state = "unknown"
    if target_name == "like_button":
        if "\u672a\u70b9\u8d5e" in text:
            like_state = "unliked"
        elif "\u5df2\u70b9\u8d5e" in text:
            like_state = "liked"
        else:
            like_state = "unknown"
    return favorite_state, like_state


def node_summary(node: FingerprintNode | None) -> str | None:
    if node is None:
        return None
    return (
        f"label={node.label!r}; class={node.class_name or ''!r}; resource_id={node.resource_id or ''!r}; "
        f"bounds={node.bounds or ''!r}; center={node.center}; center_ratio={node.center_ratio}; "
        f"clickable={node.clickable}; parent_resource_id={node.parent_resource_id or ''!r}; parent_class={node.parent_class or ''!r}"
    )


def match_target(target_name: str, nodes: list[FingerprintNode]) -> TargetMatch:
    rule = TARGET_RULES[target_name]
    scores = [score_node(node, rule) for node in nodes]
    candidates = filter_candidates_for_target(target_name, scores)
    candidates.sort(key=lambda item: item.confidence, reverse=True)
    raw_candidates_count = len(candidates)
    selected_priority_reason = None
    scored_candidates = candidates
    if target_name == "comment_button":
        scored_candidates, priority_reasons = dedupe_comment_candidates(candidates, nodes)
    else:
        priority_reasons = {}
    top1 = scored_candidates[0] if scored_candidates else None
    top2 = scored_candidates[1] if len(scored_candidates) > 1 else None
    if top1:
        selected_priority_reason = priority_reasons.get(top1.node.index)
    if target_name == "comment_button":
        top1 = apply_comment_strong_anchor_floor(top1, len(scored_candidates), selected_priority_reason)
    status, found, ambiguous, reason, top2_gap = status_for(top1, top2)
    if target_name == "comment_button" and top1 is not None and "comment_strong_anchor" in top1.matched_rules:
        reason = f"{reason}; comment_strong_anchor"
    node = top1.node if top1 else None
    favorite_state, like_state = state_for_target(target_name, node)
    confidence = clamp(top1.confidence if top1 else 0.0)
    return TargetMatch(
        target_name=target_name,
        status=status,
        found=found,
        ambiguous=ambiguous,
        confidence=confidence,
        reason=reason,
        label=node.label if node else "",
        text=node.text or "" if node else "",
        content_desc=node.content_desc or "" if node else "",
        class_name=node.class_name or "" if node else "",
        resource_id=node.resource_id or "" if node else "",
        bounds=node.bounds or "" if node else "",
        center=node.center if node else None,
        center_ratio=node.center_ratio if node else None,
        clickable=node.clickable if node else False,
        enabled=node.enabled if node else False,
        selected=node.selected if node else False,
        parent_resource_id=node.parent_resource_id or "" if node else "",
        parent_class=node.parent_class or "" if node else "",
        matched_rules=top1.matched_rules if top1 else [],
        candidates_count=raw_candidates_count,
        raw_candidates_count=raw_candidates_count,
        deduped_candidates_count=len(scored_candidates) if target_name == "comment_button" else None,
        selected_priority_reason=selected_priority_reason,
        top2_gap=top2_gap,
        favorite_state=favorite_state,
        like_state=like_state,
        top1_label=top1.node.label if top1 else None,
        top2_label=top2.node.label if top2 else None,
        top1_summary=node_summary(top1.node if top1 else None),
        top2_summary=node_summary(top2.node if top2 else None),
    )


def match_home_feed_controls(xml_text: str | None, screen_width: int | None = None, screen_height: int | None = None) -> dict[str, TargetMatch]:
    nodes = parse_ui_xml(xml_text, screen_width=screen_width, screen_height=screen_height)
    return {target_name: match_target(target_name, nodes) for target_name in TARGET_RULES}


def rank_target_candidates(target_name: str, nodes: list[FingerprintNode]) -> list[CandidateScore]:
    rule = TARGET_RULES[target_name]
    candidates = [score_node(node, rule) for node in nodes]
    candidates = [candidate for candidate in candidates if candidate.confidence > 0.0]
    return sorted(candidates, key=lambda item: item.confidence, reverse=True)


def format_match(match: TargetMatch) -> list[str]:
    lines = [
        f"target_name={match.target_name}",
        f"status={match.status}",
        f"found={match.found}",
        f"ambiguous={match.ambiguous}",
        f"confidence={match.confidence:.2f}",
        f"reason={match.reason}",
        f"label={match.label!r}",
        f"text={match.text!r}",
        f"content_desc={match.content_desc!r}",
        f"class_name={match.class_name!r}",
        f"resource_id={match.resource_id!r}",
        f"bounds={match.bounds!r}",
        f"center={match.center}",
        f"center_ratio={match.center_ratio}",
        f"clickable={match.clickable}",
        f"enabled={match.enabled}",
        f"selected={match.selected}",
        f"parent_resource_id={match.parent_resource_id!r}",
        f"parent_class={match.parent_class!r}",
        f"matched_rules={match.matched_rules}",
        f"candidates_count={match.candidates_count}",
        f"raw_candidates_count={match.raw_candidates_count}",
        f"deduped_candidates_count={match.deduped_candidates_count}",
        f"selected_priority_reason={match.selected_priority_reason}",
        f"top2_gap={match.top2_gap}",
    ]
    if match.favorite_state is not None:
        lines.append(f"favorite_state={match.favorite_state}")
    if match.like_state is not None:
        lines.append(f"like_state={match.like_state}")
    if match.ambiguous:
        lines.append(f"top1={match.top1_summary}")
        lines.append(f"top2={match.top2_summary}")
    return lines
