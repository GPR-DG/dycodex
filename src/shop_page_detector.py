from __future__ import annotations

from itertools import product
import re
from typing import Any
from xml.etree import ElementTree


PRICE_PATTERN = re.compile(r"(?:[¥￥]|\b\d+(?:\.\d+)?\s*元\b)")
SOCIAL_ACTIONS = ("喜欢", "点赞", "评论", "收藏", "分享")
BOTTOM_NAV = ("首页", "朋友", "消息", "我")
POSITIVE_GROUP_THRESHOLD = 3


def _tokens(value: str) -> list[str]:
    return [token for token in re.split(r"[,，\s]+", value) if token]


def _semantic(node: ElementTree.Element) -> str:
    return " ".join(
        value
        for value in (node.attrib.get("text"), node.attrib.get("content-desc"))
        if value
    )


def _tree(raw_xml: str) -> tuple[
    list[ElementTree.Element], list[int | None], list[int], list[list[int]]
]:
    root = ElementTree.fromstring(raw_xml)
    nodes: list[ElementTree.Element] = []
    parents: list[int | None] = []
    depths: list[int] = []
    children: list[list[int]] = []

    def visit(element: ElementTree.Element, parent: int | None, depth: int) -> None:
        if element.tag != "node":
            for child in element:
                visit(child, parent, depth)
            return
        index = len(nodes)
        nodes.append(element)
        parents.append(parent)
        depths.append(depth)
        children.append([])
        if parent is not None:
            children[parent].append(index)
        for child in element:
            visit(child, index, depth + 1)

    visit(root, None, 0)
    return nodes, parents, depths, children


def _ancestors(index: int, parents: list[int | None]) -> list[int]:
    result: list[int] = []
    current = parents[index]
    while current is not None:
        result.append(current)
        current = parents[current]
    return result


def _bottom_navigation_present(
    nodes: list[ElementTree.Element],
    parents: list[int | None],
    depths: list[int],
    children: list[list[int]],
) -> bool:
    matches: dict[str, list[int]] = {label: [] for label in BOTTOM_NAV}
    for index, node in enumerate(nodes):
        text = node.attrib.get("text", "").strip()
        desc_tokens = _tokens(node.attrib.get("content-desc", ""))
        for label in BOTTOM_NAV:
            if text == label or label in desc_tokens and "按钮" in desc_tokens:
                matches[label].append(index)
    if any(not matches[label] for label in BOTTOM_NAV):
        return False
    for choice in product(*(matches[label] for label in BOTTOM_NAV)):
        if len(set(choice)) != len(BOTTOM_NAV):
            continue
        chains = [[index, *_ancestors(index, parents)] for index in choice]
        common = set(chains[0]).intersection(*chains[1:])
        if not common:
            continue
        ancestor = max(common, key=lambda index: depths[index])
        container_class = nodes[ancestor].attrib.get("class", "").lower()
        if (
            max(chain.index(ancestor) for chain in chains) <= 6
            and any(name in container_class for name in ("layout", "viewgroup"))
            and 4 <= len(children[ancestor]) <= 12
        ):
            return True
    return False


def _evidence(raw_xml: str) -> dict[str, Any]:
    try:
        nodes, parents, depths, children = _tree(raw_xml)
    except ElementTree.ParseError as exc:
        return {"parse_error": f"ElementTree.ParseError:{exc}"}

    semantics = [_semantic(node) for node in nodes]
    classes = [node.attrib.get("class", "") for node in nodes]
    selected_navigation = {
        label
        for node in nodes
        for label in ("推荐", "商城")
        if (
            node.attrib.get("text", "").strip() == label
            and node.attrib.get("selected", "").lower() == "true"
        ) or (
            label in _tokens(node.attrib.get("content-desc", ""))
            and "已选中" in _tokens(node.attrib.get("content-desc", ""))
        )
    }
    shop_navigation = any("商城" in value for value in semantics)
    shop_search = any("搜索" in value for value in semantics)
    shop_cart = any("购物车" in value for value in semantics)
    catalog_present = any(
        any(name in class_name.lower() for name in ("recyclerview", "gridview", "listview"))
        for class_name in classes
    )
    price_repetition = sum(bool(PRICE_PATTERN.search(value)) for value in semantics) >= 2
    viewpager_present = any("viewpager" in value.lower() for value in classes)
    surfaceview_present = any("surfaceview" in value.lower() for value in classes)
    social_action_count = sum(
        any(action in value for value in semantics)
        for action in SOCIAL_ACTIONS
    )
    strong_feed_counter = bool(
        viewpager_present and surfaceview_present and social_action_count >= 3
        or viewpager_present and social_action_count >= 3
        or "推荐" in selected_navigation and viewpager_present and surfaceview_present
    )
    return {
        "parse_error": None,
        "shop_selected_navigation": "商城" in selected_navigation,
        "shop_navigation_semantic": shop_navigation,
        "shop_search_semantic": shop_search,
        "shop_cart_semantic": shop_cart,
        "catalog_present": catalog_present,
        "price_repetition": price_repetition,
        "douyin_bottom_nav_shell": _bottom_navigation_present(
            nodes, parents, depths, children
        ),
        "strong_feed_counter_evidence": strong_feed_counter,
    }


def detect_shop_page(raw_xml: str | None) -> dict[str, Any]:
    evidence = _evidence(raw_xml or "")
    if evidence.get("parse_error"):
        return {
            "is_shop": False,
            "score": 0,
            "threshold": POSITIVE_GROUP_THRESHOLD,
            "positive_group_count": 0,
            "positive_groups": {},
            "matched_groups": [],
            "missing_groups": [],
            "counter_evidence": ["parse_error"],
            "evidence": evidence,
        }

    positive_groups = {
        "selected_shop_navigation_identity": bool(
            evidence["shop_selected_navigation"]
        ),
        "search_cart_transaction_shell": bool(
            evidence["shop_search_semantic"] and evidence["shop_cart_semantic"]
        ),
        "catalog_price_repetition": bool(
            evidence["catalog_present"] and evidence["price_repetition"]
        ),
        "douyin_shop_search_shell": bool(
            evidence["douyin_bottom_nav_shell"]
            and evidence["shop_navigation_semantic"]
            and evidence["shop_search_semantic"]
        ),
    }
    positive_count = sum(positive_groups.values())
    return {
        "is_shop": positive_count >= POSITIVE_GROUP_THRESHOLD,
        "score": positive_count,
        "threshold": POSITIVE_GROUP_THRESHOLD,
        "positive_group_count": positive_count,
        "positive_groups": positive_groups,
        "matched_groups": [name for name, present in positive_groups.items() if present],
        "missing_groups": [name for name, present in positive_groups.items() if not present],
        "counter_evidence": (
            ["strong_feed_counter_evidence"]
            if evidence["strong_feed_counter_evidence"]
            else []
        ),
        "evidence": evidence,
    }
