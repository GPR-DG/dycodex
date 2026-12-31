from __future__ import annotations

from dataclasses import asdict, dataclass, field
import re
from typing import Any

from foreground_verifier import ForegroundEvidence
from page_snapshot import DOUYIN_PACKAGES, PageSnapshot
from ui_fingerprint import bounds_area, bounds_overlap_ratio

RIGHT_TARGETS = ["like_button", "comment_button", "favorite_button", "share_button"]
TOP_TARGETS = ["sidebar_menu", "search_button"]
STRONG_LIVE_KEYWORDS = ["直播间", "正在直播", "关注主播", "粉丝团", "加入粉丝团", "送礼物", "直播互动", "礼物面板", "直播间购物车"]
WEAK_LIVE_KEYWORDS = ["直播", "主播", "礼物", "粉丝", "连线"]
AD_KEYWORDS = ["广告", "了解详情", "立即下载", "打开看看", "品牌广告"]
LIVE_ENTRY_LABELS = {"点击进入直播间", "进入直播间"}
LIVE_ENTRY_RESOURCE_MARKERS = ("live_entry", "enter_live", "live_preview")
LIVE_ROOM_BOTTOM_INPUT_KEYWORDS = ["说点什么", "聊点什么", "跟主播聊点什么", "发送消息"]
LIVE_ROOM_BOTTOM_TOOL_KEYWORDS = ["表情", "礼物", "购物车", "商品列表", "分享", "更多", "连线", "小黄车"]
LIVE_ROOM_TOP_ANCHOR_KEYWORDS = ["主播", "直播间", "关注", "粉丝", "在线", "观众"]
LIVE_ROOM_CLOSE_KEYWORDS = ["关闭", "close", "叉号"]
COMMERCE_STRONG_KEYWORDS = ["商品列表", "小黄车", "购物车", "商品入口", "商品袋", "橱窗"]
ENTERTAINMENT_STRONG_KEYWORDS = ["礼物", "送礼", "连线", "加入连线", "pk", "连麦"]
COMMERCE_KEYWORDS = [
    "商品",
    "去购买",
    "购买",
    "领券",
    "券",
    "优惠",
    "价格",
    "元",
    "¥",
    "讲解中",
    "正在讲解",
    "商品卡",
    "服务保障",
    "运费险",
    "极速退款",
    "带货榜",
    "热卖",
    "爆款",
]
ENTERTAINMENT_KEYWORDS = [
    "粉丝团",
    "加入粉丝团",
    "聊天室榜",
    "小时榜",
    "嘉宾榜",
    "热气球",
    "主播",
    "关注主播",
]
NORMAL_VIDEO_SPINE_WEIGHTS = {
    "social_action_rail": 0.45,
    "native_video_controls": 0.20,
    "vertical_feed_container": 0.15,
    "bottom_feed_navigation": 0.15,
    "feed_shell": 0.05,
}
NORMAL_VIDEO_SPINE_SCORE_THRESHOLD = 0.65


@dataclass(frozen=True)
class AnchorScores:
    home_feed_score: float = 0.0
    right_action_rail_score: float = 0.0
    top_nav_score: float = 0.0
    content_area_score: float = 0.0
    bottom_tab_score: float = 0.0
    feed_top_nav_score: float = 0.0
    feed_bottom_tab_score: float = 0.0
    feed_skeleton_score: float = 0.0
    live_preview_score: float = 0.0
    true_live_room_score: float = 0.0
    video_signature_score: float = 0.0
    app_foreground_score: float = 0.0
    live_room_score: float = 0.0
    ad_page_score: float = 0.0
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)
    strong_live_keywords: list[str] = field(default_factory=list)
    weak_live_keywords: list[str] = field(default_factory=list)
    ad_keywords: list[str] = field(default_factory=list)
    live_preview_in_feed: bool = False
    home_feed_degraded: bool = False
    ambiguous_home_feed: bool = False
    page_evidence: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _texts(snapshot: PageSnapshot) -> str:
    return " ".join(" ".join(value for value in [node.text, node.content_desc, node.resource_id] if value) for node in snapshot.nodes)


def _node_text(node: Any) -> str:
    return " ".join(
        value.lower()
        for value in [node.text, node.content_desc, node.resource_id, node.class_name]
        if value
    )


def _normalized_live_entry_label(
    value: str,
    *,
    allow_status_suffix: bool = False,
) -> str:
    label = re.sub(r"[\s,，。:：;；|·\-]+", "", str(value or "").lower())
    if label.endswith("按钮"):
        label = label[:-2]
    label = label.strip(".")
    if label in LIVE_ENTRY_LABELS or not allow_status_suffix:
        return label
    for entry_label in LIVE_ENTRY_LABELS:
        suffix = label[len(entry_label):].lstrip(".") if label.startswith(entry_label) else ""
        if suffix and re.fullmatch(
            r"(?:直播中|(?:当前)?\d+(?:\.\d+)?(?:万|w)?\+?人?(?:在线|观看)?)",
            suffix,
        ):
            return entry_label
    return label


def resource_has_semantic_marker(resource_id: str, marker: str) -> bool:
    return bool(re.search(
        rf"(?<![a-z0-9]){re.escape(marker)}(?![a-z0-9])",
        str(resource_id or "").lower(),
    ))


def _is_trusted_live_entry_node(node: Any) -> bool:
    resource_trusted = any(
        resource_has_semantic_marker(node.resource_id, marker)
        for marker in LIVE_ENTRY_RESOURCE_MARKERS
    )
    allow_status_suffix = bool(node.clickable or resource_trusted)
    return bool(
        _normalized_live_entry_label(
            node.content_desc,
            allow_status_suffix=allow_status_suffix,
        ) in LIVE_ENTRY_LABELS
        or node.clickable
        and (
            _normalized_live_entry_label(
                node.text,
                allow_status_suffix=True,
            ) in LIVE_ENTRY_LABELS
            or resource_trusted
        )
    )


def _in_region(node: Any, *, top: float = 0.0, bottom: float = 1.0) -> bool:
    return bool(node.center_ratio and top <= node.center_ratio[1] <= bottom)


def _layered_live_preview_template_evidence(nodes: list[Any]) -> dict[str, Any]:
    screen_area = max((bounds_area(node.bounds) for node in nodes), default=0)
    if screen_area <= 0:
        return {"present": False, "candidate_count": 0, "max_layer_count": 0}

    by_index = {node.raw_index: node for node in nodes}
    children_by_parent: dict[int, list[Any]] = {}
    for node in nodes:
        if node.parent_index is not None:
            children_by_parent.setdefault(node.parent_index, []).append(node)

    candidate_count = 0
    max_layer_count = 0
    for node in nodes:
        if (
            not node.clickable
            or children_by_parent.get(node.raw_index)
            or bounds_area(node.bounds) < screen_area * 0.70
            or node.parent_index is None
        ):
            continue
        parent = by_index.get(node.parent_index)
        siblings = children_by_parent.get(node.parent_index, [])
        if (
            parent is None
            or bounds_area(parent.bounds) < screen_area * 0.70
            or len(siblings) < 4
        ):
            continue
        covering_siblings = [
            sibling
            for sibling in siblings
            if sibling.raw_index != node.raw_index
            and bounds_area(sibling.bounds) >= screen_area * 0.70
            and bounds_overlap_ratio(node.bounds, sibling.bounds) >= 0.70
        ]
        if not covering_siblings:
            continue

        ancestor = parent
        inside_feed_pager = False
        while ancestor is not None:
            if "viewpager" in (ancestor.class_name or "").lower():
                inside_feed_pager = True
                break
            ancestor = by_index.get(ancestor.parent_index)
        if not inside_feed_pager:
            continue

        candidate_count += 1
        max_layer_count = max(max_layer_count, len(siblings))

    return {
        "present": candidate_count > 0,
        "candidate_count": candidate_count,
        "max_layer_count": max_layer_count,
    }


def _commercial_content_structure(
    nodes: list[Any],
    commercial_cta_node_indexes: set[int] | None = None,
) -> dict[str, Any]:
    screen_area = max((bounds_area(node.bounds) for node in nodes), default=0)
    by_index = {node.raw_index: node for node in nodes}
    roles_by_index: dict[int, set[str]] = {}
    for node in nodes:
        blob = _node_text(node)
        resource_id = (node.resource_id or "").lower()
        roles: set[str] = set()
        if (
            re.search(r"[¥￥]\s*\d", blob)
            or re.search(r"(?:^|\D)\d+(?:\.\d{1,2})?\s*元(?:\D|$)", blob)
            or any(marker in resource_id for marker in ("price", "payment", "amount"))
        ):
            roles.add("price")
        if any(
            marker in blob
            for marker in (
                "优惠", "补贴", "折扣", "促销", "领券", "满减", "立减", "限时",
                "promotion", "promo", "discount", "coupon", "offer", "subsidy",
            )
        ):
            roles.add("promotion")
        if any(
            marker in blob
            for marker in (
                "商品", "商家", "门店", "店铺", "服务", "套餐", "merchant", "product",
                "goods", "shop", "store", "service", "commercial", "commerce",
            )
        ):
            roles.add("commercial_subject")
        if any(
            marker in blob
            for marker in (
                "销量", "评分", "距离", "推荐人数", "已售", "sales", "rating",
                "distance", "recommend_count",
            )
        ):
            roles.add("commercial_detail")
        if roles:
            roles_by_index[node.raw_index] = roles
    for index in commercial_cta_node_indexes or set():
        if index in by_index:
            roles_by_index.setdefault(index, set()).add("cta")

    region_roles: dict[int, dict[str, set[int]]] = {}
    for source_index, roles in roles_by_index.items():
        current_index: int | None = source_index
        while current_index is not None and current_index in by_index:
            role_nodes = region_roles.setdefault(current_index, {})
            for role in roles:
                role_nodes.setdefault(role, set()).add(source_index)
            current_index = by_index[current_index].parent_index

    region_indexes: list[int] = []
    content_regions: list[dict[str, Any]] = []
    for index, role_nodes in region_roles.items():
        node = by_index[index]
        area_ratio = bounds_area(node.bounds) / screen_area if screen_area else 0.0
        semantic_node_indexes = set().union(*role_nodes.values()) if role_nodes else set()
        has_transaction_detail_pair = bool(
            role_nodes.get("price")
            and (
                role_nodes.get("promotion")
                or role_nodes.get("commercial_subject")
                or role_nodes.get("commercial_detail")
            )
            and len(semantic_node_indexes) >= 2
        )
        if 0.055 <= area_ratio <= 0.50 and has_transaction_detail_pair:
            region_indexes.append(index)
            semantic_roles = sorted(role_nodes)
            content_regions.append({
                "index": index,
                "bounds": node.bounds,
                "area_ratio": round(area_ratio, 4),
                "semantic_roles": semantic_roles,
                "semantic_node_count": len(semantic_node_indexes),
            })

    return {
        "price_node_indexes": sorted(
            index for index, roles in roles_by_index.items() if "price" in roles
        ),
        "promotion_node_indexes": sorted(
            index for index, roles in roles_by_index.items() if "promotion" in roles
        ),
        "commercial_subject_node_indexes": sorted(
            index for index, roles in roles_by_index.items() if "commercial_subject" in roles
        ),
        "commercial_detail_node_indexes": sorted(
            index for index, roles in roles_by_index.items() if "commercial_detail" in roles
        ),
        "commercial_content_region_indexes": sorted(region_indexes),
        "commercial_content_regions": sorted(
            content_regions,
            key=lambda item: int(item["index"]),
        ),
    }


def _feature_debug(
    total_score: float,
    matched_features: list[str],
    missing_features: list[str],
    strong_evidence_count: int,
    resource_id_bonus: float,
    negative_evidence: list[str],
    final_page_kind: str,
) -> dict[str, Any]:
    return {
        "total_score": _clamp(total_score),
        "matched_features": matched_features,
        "missing_features": missing_features,
        "strong_evidence_count": strong_evidence_count,
        "resource_id_bonus": _clamp(resource_id_bonus),
        "negative_evidence": negative_evidence,
        "final_page_kind": final_page_kind,
        "same_scale_as_home_feed": False,
        "scoring_scale": "page_specific_normalized_0_to_1",
    }


def _is_douyin_node(node: Any) -> bool:
    package_name = (node.package_name or "").lower()
    return not package_name or package_name in DOUYIN_PACKAGES


def _keyword_hits(nodes: list[Any], keywords: list[str]) -> tuple[list[str], list[Any]]:
    hits: list[str] = []
    matched_nodes: list[Any] = []
    for node in nodes:
        text = _node_text(node)
        node_hit = False
        for keyword in keywords:
            if keyword.lower() in text:
                hits.append(keyword)
                node_hit = True
        if node_hit:
            matched_nodes.append(node)
    return list(dict.fromkeys(hits)), matched_nodes


def _is_bottom_clickable_tool_node(node: Any) -> bool:
    return bool(
        node.center_ratio
        and 0.75 <= node.center_ratio[1] <= 0.96
        and node.clickable
        and any(
            (node.class_name or "").endswith(class_name)
            for class_name in ("Button", "ImageView", "ImageButton")
        )
    )


def _live_room_internal_evidence(
    snapshot: PageSnapshot,
    params: dict[str, Any],
    true_live_room_score: float,
) -> dict[str, Any]:
    nodes = [node for node in snapshot.nodes if _is_douyin_node(node)]
    matched: list[str] = []
    missing: list[str] = []
    negative: list[str] = []
    strong_count = 0

    bottom_inputs = [
        node
        for node in nodes
        if _in_region(node, top=0.75, bottom=1.0)
        and (
            (node.class_name or "").endswith("EditText")
            or any(keyword in _node_text(node) for keyword in LIVE_ROOM_BOTTOM_INPUT_KEYWORDS)
        )
    ]
    bottom_input_score = 0.20 if bottom_inputs else 0.0
    if bottom_inputs:
        matched.append("live_bottom_input")
        strong_count += 1
    else:
        missing.append("live_bottom_input")

    bottom_tools = [
        node
        for node in nodes
        if _in_region(node, top=0.75, bottom=0.96)
        and node.clickable
        and not (node.class_name or "").endswith("EditText")
        and (
            any(
                (node.class_name or "").endswith(class_name)
                for class_name in ("ImageView", "ImageButton", "Button")
            )
            or any(keyword in _node_text(node) for keyword in LIVE_ROOM_BOTTOM_TOOL_KEYWORDS)
        )
    ]
    if len(bottom_tools) >= 3:
        bottom_tool_cluster_score = 0.18
        matched.append("live_bottom_tool_cluster")
        strong_count += 1
    elif len(bottom_tools) >= 2:
        bottom_tool_cluster_score = 0.10
        matched.append("partial_live_bottom_tool_cluster")
    else:
        bottom_tool_cluster_score = 0.0
        missing.append("live_bottom_tool_cluster")

    comment_stream = [
        node
        for node in nodes
        if _in_region(node, top=0.45, bottom=0.85)
        and (node.class_name or "").endswith("TextView")
        and bool((node.text or "").strip())
        and len((node.text or "").strip()) <= 120
    ]
    comment_rows = {
        round(node.center_ratio[1], 2)
        for node in comment_stream
        if node.center_ratio
    }
    if len(comment_rows) >= 3:
        comment_stream_score = 0.10
        matched.append("live_comment_stream")
        strong_count += 1
    elif len(comment_rows) >= 2:
        comment_stream_score = 0.04
        matched.append("partial_live_comment_stream")
    else:
        comment_stream_score = 0.0
        missing.append("live_comment_stream")

    top_nodes = [node for node in nodes if _in_region(node, top=0.0, bottom=0.22)]
    top_hits, _ = _keyword_hits(top_nodes, LIVE_ROOM_TOP_ANCHOR_KEYWORDS)
    top_semantic_groups = {
        "identity"
        if keyword in {"主播", "直播间"}
        else "social"
        if keyword in {"关注", "粉丝"}
        else "audience"
        for keyword in top_hits
    }
    if len(top_semantic_groups) >= 2:
        top_anchor_score = 0.18
        matched.append("live_top_anchor")
        strong_count += 1
    elif top_hits:
        top_anchor_score = 0.08
        matched.append("partial_live_top_anchor")
    else:
        top_anchor_score = 0.0
        missing.append("live_top_anchor")

    close_buttons = [
        node
        for node in top_nodes
        if node.center_ratio
        and node.center_ratio[0] >= 0.75
        and node.center_ratio[1] <= 0.18
        and any(keyword in _node_text(node) for keyword in LIVE_ROOM_CLOSE_KEYWORDS)
    ]
    close_button_score = 0.10 if close_buttons else 0.0
    if close_buttons:
        matched.append("live_close_button")
        strong_count += 1
    else:
        missing.append("live_close_button")

    subtype_tool_nodes = [node for node in nodes if _is_bottom_clickable_tool_node(node)]
    commerce_strong_hits, commerce_strong_nodes = _keyword_hits(
        subtype_tool_nodes,
        COMMERCE_STRONG_KEYWORDS,
    )
    entertainment_strong_hits, entertainment_strong_nodes = _keyword_hits(
        subtype_tool_nodes,
        ENTERTAINMENT_STRONG_KEYWORDS,
    )
    commerce_control_score = (
        _clamp(0.65 + max(0, len(commerce_strong_hits) - 1) * 0.15)
        if commerce_strong_hits
        else 0.0
    )
    entertainment_control_score = (
        _clamp(0.65 + max(0, len(entertainment_strong_hits) - 1) * 0.15)
        if entertainment_strong_hits
        else 0.0
    )

    subtype_tool_node_ids = {id(node) for node in subtype_tool_nodes}
    text_hint_nodes = [node for node in nodes if id(node) not in subtype_tool_node_ids]
    weak_commerce_text_hits, _ = _keyword_hits(
        text_hint_nodes,
        COMMERCE_STRONG_KEYWORDS + COMMERCE_KEYWORDS,
    )
    weak_entertainment_text_hits, _ = _keyword_hits(
        text_hint_nodes,
        ENTERTAINMENT_STRONG_KEYWORDS + ENTERTAINMENT_KEYWORDS,
    )
    commerce_text_hint_score = min(0.025, len(weak_commerce_text_hits) * 0.005)
    entertainment_text_hint_score = min(0.025, len(weak_entertainment_text_hits) * 0.005)
    weak_semantic_bonus = min(
        0.05,
        commerce_text_hint_score + entertainment_text_hint_score,
    )

    subtype_threshold = float(params.get("live_room_internal_subtype_threshold", 0.60))
    if commerce_control_score >= subtype_threshold:
        subtype = "commerce"
    elif entertainment_control_score >= subtype_threshold:
        subtype = "entertainment"
    else:
        subtype = "unknown"
    subtype_component = 0.16 if subtype != "unknown" else 0.0
    if subtype != "unknown":
        matched.append(f"live_subtype_{subtype}")
        strong_count += 1
    else:
        missing.append("live_subtype")

    feed_negative_score = 0.0
    explicit_preview_nodes = [
        node
        for node in nodes
        if _is_trusted_live_entry_node(node)
    ]
    if explicit_preview_nodes:
        feed_negative_score += 0.45
        negative.append("live_preview_semantic")
    if snapshot.controls_found_count >= 5 and snapshot.right_action_rail_features.get("right_in_rail", 0) >= 3:
        feed_negative_score += 0.35
        negative.append("complete_feed_right_action_rail")
    if snapshot.feed_bottom_tab_present:
        feed_negative_score += 0.20
        negative.append("feed_bottom_tabs")
    feed_negative_score = _clamp(feed_negative_score)

    legacy_live_bonus = 0.06 if true_live_room_score >= float(params.get("live_room_threshold", 0.72)) else 0.0
    total_score = _clamp(
        bottom_input_score
        + bottom_tool_cluster_score
        + comment_stream_score
        + top_anchor_score
        + close_button_score
        + subtype_component
        + weak_semantic_bonus
        + legacy_live_bonus
        - feed_negative_score
    )
    confirmed_threshold = float(params.get("live_room_internal_confirmed_threshold", 0.76))
    degraded_threshold = float(params.get("live_room_internal_degraded_threshold", 0.62))
    ambiguous_threshold = float(params.get("live_room_internal_ambiguous_threshold", 0.48))
    confidence_band = (
        "confirmed"
        if total_score >= confirmed_threshold and strong_count >= 4
        else "degraded"
        if total_score >= degraded_threshold
        else "ambiguous"
        if total_score >= ambiguous_threshold
        else "insufficient"
    )

    result = _feature_debug(
        total_score,
        matched,
        missing,
        strong_count,
        min(
            0.08,
            0.01
            * sum(
                1
                for node in bottom_inputs + bottom_tools + close_buttons
                if node.resource_id
            ),
        ),
        negative,
        "pending_classifier",
    )
    result.update(
        {
            "subtype": subtype,
            "subtype_threshold": subtype_threshold,
            "commerce_score": commerce_control_score,
            "entertainment_score": entertainment_control_score,
            "commerce_control_score": commerce_control_score,
            "entertainment_control_score": entertainment_control_score,
            "commerce_strong_tool_hits": commerce_strong_hits,
            "entertainment_strong_tool_hits": entertainment_strong_hits,
            "commerce_strong_tool_node_count": len({id(node) for node in commerce_strong_nodes}),
            "entertainment_strong_tool_node_count": len({id(node) for node in entertainment_strong_nodes}),
            "weak_commerce_text_hits": weak_commerce_text_hits,
            "weak_entertainment_text_hits": weak_entertainment_text_hits,
            "commerce_text_hint_score": commerce_text_hint_score,
            "entertainment_text_hint_score": entertainment_text_hint_score,
            "weak_semantic_bonus": weak_semantic_bonus,
            "text_only_keyword_hits": list(
                dict.fromkeys(weak_commerce_text_hits + weak_entertainment_text_hits)
            ),
            "bottom_input_score": bottom_input_score,
            "bottom_tool_cluster_score": bottom_tool_cluster_score,
            "comment_stream_score": comment_stream_score,
            "top_anchor_score": top_anchor_score,
            "close_button_score": close_button_score,
            "feed_negative_score": feed_negative_score,
            "confirmed_threshold": confirmed_threshold,
            "degraded_threshold": degraded_threshold,
            "ambiguous_threshold": ambiguous_threshold,
            "confidence_band": confidence_band,
            "commerce_keywords": commerce_strong_hits + weak_commerce_text_hits,
            "entertainment_keywords": entertainment_strong_hits + weak_entertainment_text_hits,
        }
    )
    return result


def _secondary_page_evidence(
    snapshot: PageSnapshot,
    params: dict[str, Any],
    true_live_room_score: float,
) -> dict[str, dict[str, Any]]:
    nodes = snapshot.nodes
    resource_bonus_max = min(0.20, float(params.get("resource_id_bonus_max", 0.15)))

    top_inputs = [
        node for node in nodes
        if _in_region(node, top=0.0, bottom=0.22)
        and (node.class_name or "").endswith("EditText")
    ]
    search_semantic = [node for node in nodes if "搜索" in _node_text(node) or "search" in _node_text(node)]
    search_aux = [
        node for node in nodes
        if any(word in _node_text(node) for word in ("猜你想搜", "猜你想看", "历史记录", "换一换", "语音搜索"))
    ]
    search_result_tab_words = {"综合", "视频", "用户", "商品", "直播", "地点", "话题", "音乐"}
    search_result_tabs = [
        node for node in nodes
        if _in_region(node, top=0.05, bottom=0.40)
        and (node.text or "").strip() in search_result_tab_words
    ]
    search_result_tab_labels = {(node.text or "").strip() for node in search_result_tabs}
    search_matched: list[str] = []
    search_missing: list[str] = []
    search_strong = 0
    search_score = 0.0
    if top_inputs:
        search_score += 0.35
        search_strong += 1
        search_matched.append("top_edittext")
    else:
        search_missing.append("top_edittext")
    if search_semantic:
        search_score += 0.25
        search_strong += 1
        search_matched.append("search_semantic")
    else:
        search_missing.append("search_semantic")
    if search_aux:
        search_score += 0.25
        search_strong += 1
        search_matched.append("search_auxiliary_section")
    elif len(search_result_tab_labels) >= 2:
        search_score += 0.25
        search_strong += 1
        search_matched.append("search_result_tabs")
    else:
        search_missing.extend(["search_auxiliary_section", "search_result_tabs"])
    if any(_in_region(node, top=0.0, bottom=0.22) for node in search_semantic):
        search_score += 0.10
        search_matched.append("search_top_structure")
    search_resource_bonus = min(
        resource_bonus_max,
        0.05 * sum(1 for node in top_inputs + search_semantic if node.resource_id),
    )
    search_score += search_resource_bonus
    search_negative: list[str] = []
    if snapshot.feed_skeleton_present and not top_inputs:
        search_score -= 0.20
        search_negative.append("feed_skeleton_without_search_input")

    bottom_inputs = [
        node for node in nodes
        if _in_region(node, top=0.78, bottom=1.0)
        and (node.class_name or "").endswith("EditText")
    ]
    comment_semantic = [
        node for node in nodes
        if any(word in _node_text(node) for word in ("全部评论", "评论 ", "写评论", "回复", "展开回复", "发送"))
    ]
    comment_tools = [
        node for node in nodes
        if _in_region(node, top=0.75, bottom=1.0)
        and any(word in _node_text(node) for word in ("插入图片", "表情", "content_desc at", "mention", "发送", ":id/bgl"))
    ]
    parent_ids = {node.parent_resource_id for node in bottom_inputs + comment_tools if node.parent_resource_id}
    same_parent = bool(bottom_inputs and len(comment_tools) >= 1 and len(parent_ids) == 1)
    comment_matched: list[str] = []
    comment_missing: list[str] = []
    comment_strong = 0
    comment_score = 0.0
    if bottom_inputs:
        comment_score += 0.30
        comment_strong += 1
        comment_matched.append("bottom_edittext")
    else:
        comment_missing.append("bottom_edittext")
    if len(comment_tools) >= 2:
        comment_score += 0.25
        comment_strong += 1
        comment_matched.append("comment_tool_group")
    elif comment_tools:
        comment_score += 0.12
        comment_matched.append("partial_comment_tool_group")
    else:
        comment_missing.append("comment_tool_group")
    if comment_semantic:
        comment_score += 0.25
        comment_strong += 1
        comment_matched.append("comment_semantic")
        if any("回复" in _node_text(node) or "展开" in _node_text(node) for node in comment_semantic):
            comment_score += 0.20
            comment_matched.append("reply_list_structure")
    else:
        comment_missing.append("comment_semantic")
    if same_parent:
        comment_score += 0.15
        comment_strong += 1
        comment_matched.append("input_tools_same_parent")
    comment_resource_bonus = min(
        resource_bonus_max,
        0.025 * sum(1 for node in bottom_inputs + comment_tools if node.resource_id),
    )
    comment_score += comment_resource_bonus
    comment_negative: list[str] = []
    if snapshot.feed_skeleton_present and not bottom_inputs:
        comment_score -= 0.20
        comment_negative.append("feed_skeleton_without_bottom_input")

    douyin_id = [
        node for node in nodes
        if "抖音号" in " ".join(value for value in (node.text, node.content_desc) if value)
    ]
    stat_label_words = {"获赞", "关注", "粉丝"}
    stat_labels = [
        node for node in nodes
        if _in_region(node, top=0.12, bottom=0.55)
        and (node.text or "").strip() in stat_label_words
        and not node.clickable
    ]
    stat_labels_by_name = {
        (node.text or "").strip(): node
        for node in stat_labels
    }
    followers = [stat_labels_by_name["粉丝"]] if "粉丝" in stat_labels_by_name else []
    stats_row_labels: set[str] = set()
    for node in stat_labels:
        if not node.center_ratio:
            continue
        nearby = [
            other
            for other in stat_labels
            if other.center_ratio
            and abs(other.center_ratio[1] - node.center_ratio[1]) <= 0.04
            and abs(other.center_ratio[0] - node.center_ratio[0]) >= 0.12
        ]
        if nearby:
            stats_row_labels.add((node.text or "").strip())
            stats_row_labels.update((other.text or "").strip() for other in nearby)
    stats_row_strength = len(stats_row_labels)

    work_labels = [
        node for node in nodes
        if _in_region(node, top=0.35, bottom=0.92)
        and (
            (node.text or "").strip().startswith("作品")
            or "作品区" in _node_text(node)
        )
    ]
    work_lists = [
        node for node in nodes
        if _in_region(node, top=0.40, bottom=1.0)
        and (
            (node.class_name or "").endswith("RecyclerView")
            or "grid" in (node.class_name or "").lower()
            or "grid" in (node.resource_id or "").lower()
        )
    ]
    work_cards = [
        node for node in nodes
        if _in_region(node, top=0.45, bottom=1.0)
        and node.clickable
        and any((node.class_name or "").endswith(name) for name in ("ImageView", "FrameLayout", "View"))
    ]
    works_structure = bool(work_labels and (work_lists or len(work_cards) >= 3))
    works_section_present = bool(work_labels)

    header_images = [
        node for node in nodes
        if _in_region(node, top=0.05, bottom=0.42)
        and (
            (node.class_name or "").endswith("ImageView")
            or any(word in _node_text(node) for word in ("头像", "avatar"))
        )
    ]
    header_texts = [
        node for node in nodes
        if _in_region(node, top=0.05, bottom=0.42)
        and bool((node.text or "").strip())
        and not any(word in _node_text(node) for word in ("搜索", "全部评论", "直播间"))
    ]
    header_structure = bool(header_images and header_texts)

    follow_state_aux = [
        node for node in nodes
        if any(
            word in _node_text(node)
            for word in ("+关注", "已关注", "相互关注", "发消息", "私信")
        )
    ]
    profile_aux = [
        node for node in nodes
        if any(word in _node_text(node) for word in ("ip：", "ip属地", "求更新", "获赞", "关注", "作品", "简介"))
    ]
    profile_matched: list[str] = []
    profile_missing: list[str] = []
    profile_strong = 0
    profile_score = 0.0
    if douyin_id:
        profile_score += 0.30
        profile_strong += 1
        profile_matched.append("douyin_id_label")
    else:
        profile_missing.append("douyin_id_label")
    if followers:
        profile_score += 0.25
        profile_strong += 1
        profile_matched.append("followers_stat")
    else:
        profile_missing.append("followers_stat")
    if stats_row_strength >= 3:
        profile_score += 0.25
        profile_strong += 1
        profile_matched.append("profile_stats_row")
    elif stats_row_strength >= 2:
        profile_score += 0.20
        profile_strong += 1
        profile_matched.append("profile_stats_row_partial")
    else:
        profile_missing.append("profile_stats_row")
    if works_structure:
        profile_score += 0.25
        profile_strong += 1
        profile_matched.append("profile_works_grid")
    elif works_section_present:
        profile_score += 0.20
        profile_strong += 1
        profile_matched.append("profile_works_section")
    else:
        profile_missing.append("profile_works_section")
    if header_structure:
        profile_score += 0.15
        profile_strong += 1
        profile_matched.append("profile_header_structure")
    else:
        profile_missing.append("profile_header_structure")
    if profile_aux:
        profile_score += min(0.10, len({(node.text or node.content_desc or "").strip() for node in profile_aux}) * 0.025)
        profile_matched.append("profile_auxiliary_semantics")
    if follow_state_aux:
        profile_score += 0.05
        profile_matched.append("profile_follow_state_aux")
    profile_resource_bonus = min(
        resource_bonus_max,
        0.025 * sum(
            1
            for node in douyin_id + followers + stat_labels + work_labels + work_lists
            if node.resource_id
        ),
    )
    profile_score += profile_resource_bonus
    profile_negative: list[str] = []
    if snapshot.controls_found_count >= 5 and snapshot.right_action_rail_features.get("right_in_rail", 0) >= 3:
        profile_score -= 0.35
        profile_negative.append("complete_feed_right_action_rail")
    if bottom_inputs and len(comment_tools) >= 2:
        profile_score -= 0.35
        profile_negative.append("comment_panel_bottom_input_tools")
    if top_inputs and (search_aux or len(search_result_tab_labels) >= 2):
        profile_score -= 0.35
        profile_negative.append("search_page_structure")
    if snapshot.feed_skeleton_present and profile_strong < 2:
        profile_score -= 0.20
        profile_negative.append("feed_skeleton_with_weak_profile_evidence")

    bottom_nav_terms = {"首页", "朋友", "+", "加号", "消息", "我"}
    bottom_nav_items = sorted({
        (node.text or node.content_desc or "").strip()
        for node in nodes
        if _in_region(node, top=0.82, bottom=1.0)
        and (node.text or node.content_desc or "").strip() in bottom_nav_terms
    })
    bottom_nav_home_present = "首页" in bottom_nav_items
    feed_shell_present = bool(
        bottom_nav_home_present
        and len(bottom_nav_items) >= 3
        and (
            snapshot.feed_skeleton_present
            or snapshot.feed_bottom_tab_present
            or snapshot.right_action_rail_features.get("right_in_rail", 0)
            or snapshot.content_area_features.get("content_candidates", 0)
        )
    )
    text_blob = " ".join(_node_text(node) for node in nodes)
    live_entry_nodes = [
        node
        for node in nodes
        if _in_region(node, top=0.08, bottom=0.92)
        and _is_trusted_live_entry_node(node)
    ]
    semantic_live_entry_present = bool(feed_shell_present and live_entry_nodes)
    layered_live_preview_template = _layered_live_preview_template_evidence(nodes)
    structural_live_entry_candidate = bool(
        feed_shell_present and layered_live_preview_template["present"]
    )
    strong_live_entry_present = semantic_live_entry_present
    weak_live_text_present = bool(
        feed_shell_present
        and any(term in text_blob for term in ("直播中", "正在直播", "直播预告"))
    )
    ad_label_present = bool(
        feed_shell_present
        and any(
            term in text_blob
            for term in (
                "广告", "赞助", "推广", "sponsored", "sponsor_badge",
                "ad_label", "brand_promotion",
            )
        )
    )
    commercial_cta_nodes = [
        node
        for node in nodes
        if node.clickable
        and any(
            term in _node_text(node)
            for term in (
                "查看详情", "查看商品详情", "了解详情", "立即购买", "去购买",
                "立即领取", "领取优惠", "去看看", "进店", "打开应用",
                "立即下载", "view_details", "learn_more", "buy", "purchase",
                "claim", "install", "download", "open_app", "shop_now",
            )
        )
    ]
    commercial_cta_present = bool(feed_shell_present and commercial_cta_nodes)
    secondary_exit_present = bool(
        feed_shell_present
        and any(
            node.clickable
            and any(
                term in _node_text(node)
                for term in (
                    "不感兴趣", "跳过", "关闭广告", "not interested",
                    "secondary_exit", "skip", "dismiss",
                )
            )
            for node in nodes
        )
    )
    continue_feed_present = bool(
        feed_shell_present
        and any(
            term in text_blob.lower()
            for term in (
                "上滑继续", "继续看视频", "swipe to continue", "swipe up",
                "swipe_continue", "continue_feed",
            )
        )
    )
    social_action_count = max(
        sum(
            snapshot.controls_status.get(role) == "FOUND"
            for role in ("like_button", "comment_button", "favorite_button", "share_button")
        ),
        int(snapshot.right_action_rail_features.get("right_in_rail", 0) or 0),
    )
    vertical_feed_container_present = any(
        "viewpager" in f"{node.class_name or ''} {node.resource_id or ''}".lower()
        for node in nodes
    )
    stable_feed_content_present = bool(
        feed_shell_present
        and vertical_feed_container_present
        and snapshot.feed_top_nav_present
        and snapshot.feed_bottom_tab_present
        and snapshot.feed_skeleton_present
    )
    avatar_structure_present = any(
        bool(node.center_ratio and node.center_ratio[0] >= 0.65)
        and (
            "avatar" in (node.resource_id or "").lower()
            or "头像" in _node_text(node)
        )
        for node in nodes
    )
    follow_structure_present = any(
        bool(node.center_ratio and node.center_ratio[0] >= 0.65)
        and (
            "follow" in (node.resource_id or "").lower()
            or (node.text or node.content_desc or "").strip().startswith("关注")
        )
        for node in nodes
    )
    music_structure_present = any(
        (node.resource_id or "").lower().rsplit("/", 1)[-1]
        in {"music", "music_name", "sound", "sound_name", "music_disc", "music_disk"}
        or (node.text or node.content_desc or "").strip().startswith(("音乐", "原声"))
        for node in nodes
    )
    normal_video_native_structure_count = sum(
        (avatar_structure_present, follow_structure_present, music_structure_present)
    )
    normal_video_spine_score = sum((
        NORMAL_VIDEO_SPINE_WEIGHTS["social_action_rail"]
        * min(1.0, social_action_count / 3),
        NORMAL_VIDEO_SPINE_WEIGHTS["native_video_controls"]
        * min(1.0, normal_video_native_structure_count / 2),
        NORMAL_VIDEO_SPINE_WEIGHTS["vertical_feed_container"]
        * vertical_feed_container_present,
        NORMAL_VIDEO_SPINE_WEIGHTS["bottom_feed_navigation"]
        * snapshot.feed_bottom_tab_present,
        NORMAL_VIDEO_SPINE_WEIGHTS["feed_shell"] * feed_shell_present,
    ))
    normal_video_spine_evidence_diverse = bool(
        social_action_count >= 3
        or (
            social_action_count >= 2
            and normal_video_native_structure_count >= 1
        )
    )
    normal_video_spine_strong = bool(
        normal_video_spine_score >= NORMAL_VIDEO_SPINE_SCORE_THRESHOLD
        and normal_video_spine_evidence_diverse
    )
    author_structure_present = any(
        (
            (node.text or "").strip().startswith("@")
            or any(
                marker in (node.resource_id or "").lower()
                for marker in ("author_name", "user_name", "nickname")
            )
        )
        and _in_region(node, top=0.45, bottom=0.90)
        and bool(node.center_ratio and node.center_ratio[0] <= 0.82)
        for node in nodes
    )
    caption_structure_present = any(
        (node.resource_id or "").lower().rsplit("/", 1)[-1]
        in {"desc", "caption", "description", "video_desc", "item_desc"}
        and _in_region(node, top=0.45, bottom=0.92)
        and bool(node.center_ratio and node.center_ratio[0] <= 0.86)
        for node in nodes
    )
    commercial_cta_node_indexes = {node.raw_index for node in commercial_cta_nodes}
    commercial_structure = _commercial_content_structure(
        nodes,
        commercial_cta_node_indexes,
    )
    price_node_indexes = set(commercial_structure["price_node_indexes"])
    promotion_node_indexes = set(commercial_structure["promotion_node_indexes"])
    commercial_subject_node_indexes = set(
        commercial_structure["commercial_subject_node_indexes"]
    )
    commercial_detail_node_indexes = set(
        commercial_structure["commercial_detail_node_indexes"]
    )
    def has_independent_nodes(first: set[int], second: set[int]) -> bool:
        return any(left != right for left in first for right in second)

    transaction_evidence_present = bool(
        feed_shell_present
        and (
            has_independent_nodes(
                price_node_indexes,
                promotion_node_indexes
                | commercial_subject_node_indexes
                | commercial_detail_node_indexes
                | commercial_cta_node_indexes,
            )
            or has_independent_nodes(
                commercial_cta_node_indexes,
                commercial_subject_node_indexes,
            )
        )
    )
    commercial_content_region_indexes = commercial_structure[
        "commercial_content_region_indexes"
    ]
    commercial_content_structure_present = bool(
        feed_shell_present and commercial_content_region_indexes
    )
    commercial_content_regions = commercial_structure["commercial_content_regions"]
    normal_structure_missing = not normal_video_spine_strong
    normal_video_evidence_strong = bool(
        feed_shell_present
        and social_action_count >= 3
        and author_structure_present
        and caption_structure_present
    )
    commercial_interstitial_evidence_present = bool(
        ad_label_present or secondary_exit_present or continue_feed_present
    )
    structured_commercial_evidence_present = bool(
        transaction_evidence_present
        or (
            commercial_interstitial_evidence_present
            and commercial_cta_present
        )
    )
    commercial_evidence_strong = bool(
        feed_shell_present
        and structured_commercial_evidence_present
        and (
            not normal_video_spine_strong
            or commercial_interstitial_evidence_present
        )
    )
    commercial_structure_conflict = bool(
        feed_shell_present
        and normal_video_spine_strong
        and structured_commercial_evidence_present
        and not commercial_interstitial_evidence_present
    )
    ad_overlay_present = bool(commercial_evidence_strong and ad_label_present)
    commercial_card_present = bool(commercial_evidence_strong and not ad_overlay_present)
    structural_live_entry_present = bool(
        structural_live_entry_candidate
        and not normal_video_spine_strong
        and not commercial_evidence_strong
        and not commercial_structure_conflict
    )
    strong_live_entry_present = bool(
        semantic_live_entry_present or structural_live_entry_present
    )
    live_preview_card_present = strong_live_entry_present
    profile_layout_evidence = bool(
        header_structure
        and works_section_present
        and (stats_row_strength >= 2 or (bool(douyin_id) and bool(followers)))
    )
    if feed_shell_present and not profile_layout_evidence:
        profile_score -= 0.55
        profile_negative.append("feed_shell_without_real_profile_layout")

    preview_semantic = live_entry_nodes
    preview_nav = snapshot.feed_top_nav_present or snapshot.feed_bottom_tab_present
    preview_matched: list[str] = []
    preview_missing: list[str] = []
    preview_strong = 0
    preview_score = 0.0
    if snapshot.feed_skeleton_present:
        preview_score += 0.35
        preview_strong += 1
        preview_matched.append("feed_skeleton")
    else:
        preview_missing.append("feed_skeleton")
    if preview_semantic:
        preview_score += 0.35
        preview_strong += 1
        preview_matched.append("enter_live_room_semantic")
    elif structural_live_entry_present:
        preview_score += 0.35
        preview_strong += 1
        preview_matched.append("layered_live_preview_template")
    else:
        preview_missing.extend([
            "enter_live_room_semantic",
            "layered_live_preview_template",
        ])
    if preview_nav:
        preview_score += 0.20
        preview_strong += 1
        preview_matched.append("feed_navigation_present")
    else:
        preview_missing.append("feed_navigation_present")
    if snapshot.right_action_rail_features.get("right_in_rail", 0) or snapshot.content_area_features.get("content_candidates", 0):
        preview_score += 0.10
        preview_matched.append("feed_content_structure")
    preview_resource_bonus = min(
        resource_bonus_max,
        0.05 * sum(1 for node in preview_semantic if node.resource_id),
    )
    preview_score += preview_resource_bonus
    preview_negative: list[str] = []
    if true_live_room_score >= float(params.get("live_room_threshold", 0.72)):
        preview_score -= 0.40
        preview_negative.append("true_live_room_threshold_reached")

    live_internal_evidence = _live_room_internal_evidence(snapshot, params, true_live_room_score)
    live_room_layout_evidence = bool(
        not snapshot.feed_bottom_tab_present
        and float(live_internal_evidence.get("total_score", 0.0))
        >= float(live_internal_evidence.get("confirmed_threshold", 0.76))
        and int(live_internal_evidence.get("strong_evidence_count", 0)) >= 4
    )
    risks: list[str] = []
    if feed_shell_present and profile_score >= 0.55 and not profile_layout_evidence:
        risks.append("feed_card_profile_keyword_collision")
    if feed_shell_present and (true_live_room_score >= 0.48 or live_preview_card_present) and not live_room_layout_evidence:
        risks.append("feed_card_live_keyword_collision")
    classifier_reason = (
        "feed_shell_live_preview_card"
        if live_preview_card_present
        else "feed_shell_ad_overlay"
        if ad_overlay_present
        else "feed_shell_commercial_card"
        if commercial_card_present
        else "feed_shell_structural_fallback"
        if feed_shell_present
        else "no_feed_shell_override"
    )

    return {
        "search_page": _feature_debug(search_score, search_matched, search_missing, search_strong, search_resource_bonus, search_negative, "pending_classifier"),
        "comment_panel": _feature_debug(comment_score, comment_matched, comment_missing, comment_strong, comment_resource_bonus, comment_negative, "pending_classifier"),
        "profile_page": _feature_debug(profile_score, profile_matched, profile_missing, profile_strong, profile_resource_bonus, profile_negative, "pending_classifier"),
        "live_preview_in_feed": _feature_debug(preview_score, preview_matched, preview_missing, preview_strong, preview_resource_bonus, preview_negative, "pending_classifier"),
        "live_room_internal_v0": live_internal_evidence,
        "feed_shell_v2": {
            "bottom_nav_home_present": bottom_nav_home_present,
            "bottom_nav_items_detected": bottom_nav_items,
            "feed_shell_present": feed_shell_present,
            "ad_overlay_present": ad_overlay_present,
            "commercial_card_present": commercial_card_present,
            "live_preview_card_present": live_preview_card_present,
            "strong_live_entry_present": strong_live_entry_present,
            "semantic_live_entry_present": semantic_live_entry_present,
            "structural_live_entry_candidate": structural_live_entry_candidate,
            "structural_live_entry_present": structural_live_entry_present,
            "layered_live_preview_template": layered_live_preview_template,
            "weak_live_text_present": weak_live_text_present,
            "ad_label_present": ad_label_present,
            "commercial_cta_present": commercial_cta_present,
            "secondary_exit_present": secondary_exit_present,
            "continue_feed_present": continue_feed_present,
            "transaction_evidence_present": transaction_evidence_present,
            "commercial_content_structure_present": commercial_content_structure_present,
            "commercial_content_region_count": len(commercial_content_region_indexes),
            "commercial_content_region_indexes": commercial_content_region_indexes,
            "commercial_content_regions": commercial_content_regions,
            "commercial_interstitial_evidence_present": commercial_interstitial_evidence_present,
            "structured_commercial_evidence_present": structured_commercial_evidence_present,
            "commercial_evidence_strong": commercial_evidence_strong,
            "commercial_structure_conflict": commercial_structure_conflict,
            "social_action_count": social_action_count,
            "vertical_feed_container_present": vertical_feed_container_present,
            "stable_feed_content_present": stable_feed_content_present,
            "avatar_structure_present": avatar_structure_present,
            "follow_structure_present": follow_structure_present,
            "music_structure_present": music_structure_present,
            "normal_video_native_structure_count": normal_video_native_structure_count,
            "normal_video_spine_score": round(normal_video_spine_score, 4),
            "normal_video_spine_score_threshold": NORMAL_VIDEO_SPINE_SCORE_THRESHOLD,
            "normal_video_spine_evidence_diverse": normal_video_spine_evidence_diverse,
            "normal_video_spine_strong": normal_video_spine_strong,
            "author_structure_present": author_structure_present,
            "caption_structure_present": caption_structure_present,
            "normal_video_evidence_strong": normal_video_evidence_strong,
            "normal_structure_missing": normal_structure_missing,
            "profile_layout_evidence": profile_layout_evidence,
            "live_room_layout_evidence": live_room_layout_evidence,
            "classifier_reason": classifier_reason,
            "misclassification_risk": risks,
            "misclassification_risk_count": len(risks),
        },
    }


def score_page_snapshot(
    snapshot: PageSnapshot,
    foreground: ForegroundEvidence | None = None,
    scoring_config: dict[str, Any] | None = None,
    serial: str | None = None,
    active_clicked_live_room: bool = False,
) -> AnchorScores:
    config = scoring_config or {}
    global_defaults = dict(config.get("global_defaults") or {}) if isinstance(config, dict) else {}
    overrides = dict((config.get("per_device_overrides") or {}).get(serial or snapshot.serial, {})) if isinstance(config, dict) else {}
    params = {**global_defaults, **overrides}
    right_weight = float(params.get("right_action_rail_weight", 0.40))
    top_weight = float(params.get("top_nav_weight", 0.20))
    content_weight = float(params.get("content_area_weight", 0.20))
    bottom_weight = float(params.get("bottom_tab_weight", 0.05))
    signature_weight = float(params.get("video_signature_weight", 0.05))
    foreground_weight = float(params.get("foreground_weight", 0.10))

    statuses = snapshot.controls_status
    found = {name for name, status in statuses.items() if status == "FOUND"}
    ambiguous = {name for name, status in statuses.items() if status == "AMBIGUOUS"}
    structural = {name for name, status in statuses.items() if status in {"FOUND", "AMBIGUOUS", "LOW_CONFIDENCE"}}
    right_found = len([name for name in RIGHT_TARGETS if name in found])
    right_structural = len([name for name in RIGHT_TARGETS if name in structural])
    top_found = len([name for name in TOP_TARGETS if name in found])

    right_score = _clamp((right_structural / len(RIGHT_TARGETS)) * 0.70 + min(1.0, snapshot.right_action_rail_features.get("right_in_rail", 0) / 3) * 0.30)
    top_score = _clamp((top_found / len(TOP_TARGETS)) * 0.70 + (0.30 if snapshot.feed_top_nav_present else 0.0))
    content_score = _clamp(min(1.0, snapshot.content_area_features.get("content_candidates", 0) / 3))
    bottom_score = _clamp(1.0 if snapshot.feed_bottom_tab_present else min(1.0, snapshot.bottom_tab_features.get("bottom_tab_candidates", 0) / 2))
    signature_score = 1.0 if snapshot.video_signature_changed is True else (0.5 if snapshot.video_signature else 0.0)

    foreground_score = 0.0
    if foreground:
        if foreground.final_foreground_status in {"douyin_foreground", "overlay_on_douyin"}:
            foreground_score = foreground.confidence
        elif foreground.final_foreground_status in {"foreground_uncertain", "unknown"} and snapshot.douyin_node_ratio >= 0.25:
            foreground_score = 0.55
    elif snapshot.is_douyin_foreground or snapshot.douyin_node_ratio >= 0.25:
        foreground_score = 0.7

    feed_top_nav_score = top_score
    feed_bottom_tab_score = bottom_score
    feed_skeleton_score = _clamp(
        (1.0 if snapshot.feed_top_nav_present else 0.0) * 0.22
        + (1.0 if snapshot.feed_bottom_tab_present else 0.0) * 0.18
        + right_score * 0.28
        + content_score * 0.20
        + min(1.0, snapshot.douyin_node_ratio * 2.0) * 0.12
    )
    home_score = _clamp(
        right_score * right_weight
        + top_score * top_weight
        + content_score * content_weight
        + bottom_score * bottom_weight
        + signature_score * signature_weight
        + foreground_score * foreground_weight
    )

    text = _texts(snapshot)
    strong_live = list(dict.fromkeys(list(snapshot.live_room_strong_markers) + [word for word in STRONG_LIVE_KEYWORDS if word in text]))
    weak_live = list(dict.fromkeys([word for word in WEAK_LIVE_KEYWORDS if word in text and word not in strong_live]))
    preview_markers = list(dict.fromkeys(list(snapshot.live_preview_markers)))
    ad_hits = [word for word in AD_KEYWORDS if word in text]

    live_preview_score = 0.0
    if preview_markers:
        live_preview_score = 0.55 + min(0.25, len(preview_markers) * 0.08)
    elif weak_live and feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62)):
        live_preview_score = 0.25 + min(0.20, len(weak_live) * 0.05)
    if feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62)):
        live_preview_score += 0.15
    live_preview_score = _clamp(live_preview_score)

    true_live_room_score = 0.0
    if strong_live:
        true_live_room_score = 0.62 + min(0.28, len(strong_live) * 0.08)
    elif len(set(weak_live)) >= 3:
        true_live_room_score = 0.38
    elif weak_live:
        true_live_room_score = 0.16
    if feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62)) and not active_clicked_live_room:
        true_live_room_score *= 0.45
    elif active_clicked_live_room:
        true_live_room_score += 0.12
    true_live_room_score = _clamp(true_live_room_score)
    live_score = true_live_room_score
    page_evidence = _secondary_page_evidence(snapshot, params, true_live_room_score)

    ad_score = min(1.0, 0.35 + 0.15 * len(ad_hits)) if ad_hits else 0.0
    live_preview = bool(live_preview_score >= 0.55 and feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62)) and true_live_room_score < float(params.get("live_room_threshold", 0.72)))
    degraded = snapshot.controls_found_count >= 4 and feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62)) and snapshot.controls_found_count < 6
    ambiguous_home = bool(ambiguous) and feed_skeleton_score >= float(params.get("home_feed_degraded_threshold", 0.62))

    reasons = [
        f"controls_found={snapshot.controls_found_count}",
        f"right_action_rail={right_score:.2f}",
        f"feed_skeleton={feed_skeleton_score:.2f}",
        f"live_preview={live_preview_score:.2f}",
        f"true_live_room={true_live_room_score:.2f}",
    ]
    if "share_button" in ambiguous:
        reasons.append("share_button_ambiguous_ignored_for_live")
    if live_preview:
        reasons.append("live_preview_in_feed")
    if degraded:
        reasons.append("home_feed_degraded")
    return AnchorScores(
        home_feed_score=home_score,
        right_action_rail_score=right_score,
        top_nav_score=top_score,
        content_area_score=content_score,
        bottom_tab_score=bottom_score,
        feed_top_nav_score=feed_top_nav_score,
        feed_bottom_tab_score=feed_bottom_tab_score,
        feed_skeleton_score=feed_skeleton_score,
        live_preview_score=live_preview_score,
        true_live_room_score=true_live_room_score,
        video_signature_score=signature_score,
        app_foreground_score=foreground_score,
        live_room_score=live_score,
        ad_page_score=_clamp(ad_score),
        confidence=max(home_score, live_preview_score, live_score, ad_score),
        reasons=reasons,
        strong_live_keywords=strong_live,
        weak_live_keywords=weak_live,
        ad_keywords=ad_hits,
        live_preview_in_feed=live_preview,
        home_feed_degraded=degraded,
        ambiguous_home_feed=ambiguous_home,
        page_evidence=page_evidence,
    )
