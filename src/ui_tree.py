from __future__ import annotations

from dataclasses import dataclass, field
import time
import xml.etree.ElementTree as ET


@dataclass(frozen=True)
class UITreeNode:
    text: str | None = None
    content_desc: str | None = None
    class_name: str | None = None
    bounds: str | None = None
    clickable: bool = False
    enabled: bool = False
    selected: bool = False
    resource_id: str | None = None

    def summary(self) -> str:
        label = self.text or self.content_desc or self.resource_id or self.class_name or "node"
        return (
            f"label={label!r} class={self.class_name or ''} "
            f"resource_id={self.resource_id or ''} bounds={self.bounds or ''} "
            f"enabled={self.enabled} selected={self.selected}"
        )


@dataclass(frozen=True)
class UITreeSummary:
    total_nodes: int = 0
    clickable_count: int = 0
    text_count: int = 0
    content_desc_count: int = 0
    clickable_nodes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class UITreeResult:
    state: str = "UNKNOWN"
    reason: str = "ui tree has no trusted page rule"
    source: str = "ui_tree"
    confidence: float = 0.0
    target_name: str | None = None
    bbox: tuple[int, int, int, int] | None = None
    center_point: tuple[int, int] | None = None
    available: bool = False
    nodes: list[UITreeNode] = field(default_factory=list)
    summary: UITreeSummary = field(default_factory=UITreeSummary)
    raw_xml: str | None = None
    hierarchy_rpc_ms: int = 0
    hierarchy_xml_receive_ms: int = 0
    hierarchy_local_parse_ms: int = 0
    hierarchy_summary_ms: int = 0
    hierarchy_total_ms: int = 0
    hierarchy_strategy: str = "uncompressed"
    hierarchy_compressed: bool = False
    hierarchy_max_depth: int | None = None


class UITreeRecognizer:
    def __init__(self, device: object | None = None, clickable_limit: int = 30, *, compressed: bool = False, max_depth: int | None = None, strategy_name: str | None = None) -> None:
        self.device = device
        self.clickable_limit = clickable_limit
        self.compressed = bool(compressed)
        self.max_depth = int(max_depth) if max_depth is not None else None
        self.strategy_name = strategy_name or ("compressed" if self.compressed else "uncompressed")
        self._last_rpc_ms = 0

    def detect(self) -> UITreeResult:
        total_started = time.monotonic()
        snapshot = self.dump_hierarchy()
        if not snapshot:
            return UITreeResult(
                reason="ui tree unavailable or dump failed", available=False,
                hierarchy_rpc_ms=self._last_rpc_ms,
                hierarchy_total_ms=int((time.monotonic() - total_started) * 1000),
                hierarchy_strategy=self.strategy_name,
                hierarchy_compressed=self.compressed,
                hierarchy_max_depth=self.max_depth,
            )
        parse_started = time.monotonic()
        nodes = self.extract_nodes(snapshot)
        parse_ms = int((time.monotonic() - parse_started) * 1000)
        summary_started = time.monotonic()
        summary = self.summarize_nodes(nodes, self.clickable_limit)
        summary_ms = int((time.monotonic() - summary_started) * 1000)
        return UITreeResult(
            reason="ui tree loaded; no page state rule is enabled",
            available=True,
            nodes=nodes,
            summary=summary,
            raw_xml=snapshot,
            hierarchy_rpc_ms=self._last_rpc_ms,
            # uiautomator2 3.6.0 returns XML inside the same synchronous JSON-RPC;
            # transport receive time is therefore included in hierarchy_rpc_ms.
            hierarchy_xml_receive_ms=0,
            hierarchy_local_parse_ms=parse_ms,
            hierarchy_summary_ms=summary_ms,
            hierarchy_total_ms=int((time.monotonic() - total_started) * 1000),
            hierarchy_strategy=self.strategy_name,
            hierarchy_compressed=self.compressed,
            hierarchy_max_depth=self.max_depth,
        )

    def dump_hierarchy(self) -> str | None:
        if self.device is None or not hasattr(self.device, "dump_hierarchy"):
            return None
        started = time.monotonic()
        try:
            snapshot = self.device.dump_hierarchy(
                compressed=self.compressed,
                pretty=False,
                max_depth=self.max_depth,
            )
        except TypeError:
            if self.compressed:
                return None
            try:
                snapshot = self.device.dump_hierarchy()
            except Exception:
                return None
        except Exception:
            return None
        finally:
            self._last_rpc_ms = int((time.monotonic() - started) * 1000)
        return snapshot if isinstance(snapshot, str) and snapshot.strip() else None

    def extract_nodes(self, xml_text: str) -> list[UITreeNode]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []
        nodes: list[UITreeNode] = []
        for element in root.iter():
            if element.tag != "node":
                continue
            nodes.append(
                UITreeNode(
                    text=self._clean(element.attrib.get("text")),
                    content_desc=self._clean(element.attrib.get("content-desc")),
                    class_name=self._clean(element.attrib.get("class") or element.attrib.get("className")),
                    bounds=self._clean(element.attrib.get("bounds")),
                    clickable=self._bool_attr(element.attrib.get("clickable")),
                    enabled=self._bool_attr(element.attrib.get("enabled")),
                    selected=self._bool_attr(element.attrib.get("selected")),
                    resource_id=self._clean(element.attrib.get("resource-id")),
                )
            )
        return nodes

    def summarize_nodes(self, nodes: list[UITreeNode], clickable_limit: int | None = None) -> UITreeSummary:
        limit = self.clickable_limit if clickable_limit is None else max(0, clickable_limit)
        clickable_nodes = [node for node in nodes if node.clickable]
        return UITreeSummary(
            total_nodes=len(nodes),
            clickable_count=len(clickable_nodes),
            text_count=sum(1 for node in nodes if node.text),
            content_desc_count=sum(1 for node in nodes if node.content_desc),
            clickable_nodes=[node.summary() for node in clickable_nodes[:limit]],
        )

    def format_summary(self, result: UITreeResult, clickable_limit: int | None = None) -> str:
        limit = self.clickable_limit if clickable_limit is None else max(0, clickable_limit)
        summary = result.summary
        lines = [
            f"available={result.available}",
            f"state={result.state}",
            f"reason={result.reason}",
            f"total_nodes={summary.total_nodes}",
            f"clickable_count={summary.clickable_count}",
            f"text_count={summary.text_count}",
            f"content_desc_count={summary.content_desc_count}",
            f"clickable_nodes_top_{limit}:",
        ]
        if not summary.clickable_nodes:
            lines.append("- none")
        else:
            lines.extend(f"- {item}" for item in summary.clickable_nodes[:limit])
        return "\n".join(lines)

    def _clean(self, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    def _bool_attr(self, value: str | None) -> bool:
        return str(value).strip().lower() == "true"
