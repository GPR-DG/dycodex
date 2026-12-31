from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import tempfile
from typing import Any


CONFIG_PATH = Path(__file__).resolve().parent / "configs" / "feed_only_v1.json"


def _number(value: Any, field: str) -> float:
    if isinstance(value, bool) or value in (None, ""):
        raise ValueError(f"{field} 不能为空")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} 必须是数字") from exc
    if not math.isfinite(result):
        raise ValueError(f"{field} 不能是 NaN 或 Infinity")
    return result


def validate_ui_config(payload: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("配置载荷必须是对象")
    fields = payload.get("fields")
    ranges = payload.get("ranges")
    text_sources = payload.get("text_sources")
    if not isinstance(fields, dict) or not isinstance(ranges, dict) or not isinstance(text_sources, dict):
        raise ValueError("配置字段结构无效")
    clean_ranges: dict[str, dict[str, float]] = {}
    for key, value in ranges.items():
        if not isinstance(value, dict):
            raise ValueError(f"{key} 范围结构无效")
        low, high = _number(value.get("min"), key), _number(value.get("max"), key)
        if low < 0 or high < 0:
            raise ValueError(f"{key} 不能为负数")
        if low > high:
            raise ValueError(f"{key} 最小值不能大于最大值")
        if any(word in key for word in ("probability", "rate", "misclick")) and high > 100:
            raise ValueError(f"{key} 概率必须在 0 到 100 之间")
        if key == "feed.interstitial_stay_ms" and (
            not low.is_integer()
            or not high.is_integer()
            or low <= 0
            or high > 60_000
        ):
            raise ValueError(f"{key} 必须是 1 到 60000 的整数毫秒")
        if any(word in key for word in ("count", "times", "duration_minutes")) and (not low.is_integer() or not high.is_integer()):
            raise ValueError(f"{key} 必须是整数")
        clean_ranges[key] = {"min": int(low) if low.is_integer() else round(low, 4), "max": int(high) if high.is_integer() else round(high, 4)}
    clean_fields: dict[str, Any] = {}
    for key, value in fields.items():
        if key == "system.max_concurrent_adb":
            number = _number(value, key)
            if not number.is_integer() or not 1 <= number <= 15:
                raise ValueError(f"{key} 必须是 1 到 15 的整数")
            clean_fields[key] = int(number)
        elif key == "system.max_concurrent_devices":
            number = _number(value, key)
            if not number.is_integer() or not 1 <= number <= 1000:
                raise ValueError(f"{key} 必须是 1 到 1000 的整数")
            clean_fields[key] = int(number)
        elif key in {"system.max_concurrent_tasks", "system.min_cold_start_apps"}:
            number = _number(value, key)
            if not number.is_integer() or number < 1:
                raise ValueError(f"{key} 必须是正整数")
            clean_fields[key] = int(number)
        elif isinstance(value, str):
            clean_fields[key] = value
        elif isinstance(value, bool):
            clean_fields[key] = value
        else:
            clean_fields[key] = value
    clean_sources: dict[str, dict[str, str]] = {}
    for key, value in text_sources.items():
        if not isinstance(value, dict):
            raise ValueError(f"{key} 文本来源无效")
        mode = value.get("mode", "empty")
        content = value.get("content", "")
        if mode not in {"empty", "manual", "txt"} or not isinstance(content, str):
            raise ValueError(f"{key} 文本来源无效")
        clean_sources[key] = {"mode": mode, "filename": str(value.get("filename", "")), "content": content}
    return {"fields": clean_fields, "ranges": clean_ranges, "text_sources": clean_sources}


def load_ui_config(path: Path = CONFIG_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"配置文件读取失败：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError("配置文件根结构无效")
    return data


def save_ui_config(payload: dict[str, Any], path: Path = CONFIG_PATH) -> dict[str, Any]:
    parameters = validate_ui_config(payload)
    existing = load_ui_config(path) if path.exists() else {}
    existing.update({"schema_version": 1, "task_type": "feed-only", "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "ui_parameters": parameters})
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(existing, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except Exception:
        Path(temp_name).unlink(missing_ok=True)
        raise
    return existing
