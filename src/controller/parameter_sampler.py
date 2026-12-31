from __future__ import annotations

from dataclasses import asdict, dataclass
import hashlib
import random
from typing import Any, Mapping, Sequence


PROBABILITY_RANGE_FIELDS = {
    "like_probability": "like_probability_range",
    "favorite_probability": "favorite_probability_range",
    "comment_panel_probability": "comment_panel_probability_range",
    "profile_enter_probability": "profile_enter_probability_range",
    "live_enter_probability": "live_enter_probability_range",
    "search_probability": "search_probability_range",
}
SESSION_DURATION_RANGE_FIELD = "session_duration_ms_range"


@dataclass(frozen=True)
class DeviceParameterProfile:
    serial: str
    seed: int
    session_seed: str
    like_probability: float | None = None
    favorite_probability: float | None = None
    comment_panel_probability: float | None = None
    profile_enter_probability: float | None = None
    live_enter_probability: float | None = None
    search_probability: float | None = None
    session_duration_ms: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ParameterSampler:
    """Create deterministic, per-device parameters for one named session."""

    def __init__(self, parameter_profile: Mapping[str, Any] | None = None) -> None:
        self.parameter_profile = dict(parameter_profile or {})

    @staticmethod
    def derive_seed(serial: str, session_seed: str | int) -> int:
        serial_text = str(serial).strip()
        session_text = str(session_seed).strip()
        if not serial_text:
            raise ValueError("serial is required")
        if not session_text:
            raise ValueError("session_seed is required")
        digest = hashlib.sha256(f"{serial_text}\0{session_text}".encode("utf-8")).digest()
        return int.from_bytes(digest[:8], byteorder="big", signed=False)

    @staticmethod
    def sample_integer_milliseconds(
        random_source: random.Random,
        bounds: tuple[int, int],
        field_name: str = "feed.interstitial_stay_ms",
    ) -> int:
        low, high = bounds
        if (
            isinstance(low, bool)
            or isinstance(high, bool)
            or not isinstance(low, int)
            or not isinstance(high, int)
            or low <= 0
            or low > high
            or high > 60_000
        ):
            raise ValueError(f"{field_name} must be integer milliseconds inside [1, 60000]")
        return random_source.randint(low, high)

    @staticmethod
    def _range(value: Any, field_name: str) -> tuple[float, float] | None:
        if value is None:
            return None
        if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 2:
            raise ValueError(f"{field_name} must be null or [min, max]")
        low, high = float(value[0]), float(value[1])
        if low > high:
            raise ValueError(f"{field_name} min must be <= max")
        return low, high

    def _probability(self, random_source: random.Random, field_name: str) -> float | None:
        bounds = self._range(self.parameter_profile.get(field_name), field_name)
        if bounds is None:
            return None
        low, high = bounds
        if low < 0.0 or high > 1.0:
            raise ValueError(f"{field_name} must stay inside [0, 1]")
        return random_source.uniform(low, high)

    def _session_duration(self, random_source: random.Random) -> int | None:
        bounds = self._range(
            self.parameter_profile.get(SESSION_DURATION_RANGE_FIELD),
            SESSION_DURATION_RANGE_FIELD,
        )
        if bounds is None:
            return None
        low, high = int(bounds[0]), int(bounds[1])
        if low < 0:
            raise ValueError("session_duration_ms_range must be non-negative")
        return random_source.randint(low, high)

    def sample(self, serial: str, session_seed: str | int | None) -> DeviceParameterProfile:
        if session_seed is None or not str(session_seed).strip():
            raise ValueError("session_seed is required for reproducible sampling")
        normalized_session_seed = str(session_seed).strip()
        seed = self.derive_seed(serial, normalized_session_seed)
        random_source = random.Random(seed)
        probabilities = {
            output_field: self._probability(random_source, range_field)
            for output_field, range_field in PROBABILITY_RANGE_FIELDS.items()
        }
        return DeviceParameterProfile(
            serial=str(serial).strip(),
            seed=seed,
            session_seed=normalized_session_seed,
            session_duration_ms=self._session_duration(random_source),
            **probabilities,
        )


UI_RANGE_KEYS = (
    "runtime.duration_minutes", "runtime.start_delay_seconds", "runtime.cooldown_minutes",
    "feed.stay_seconds", "feed.interstitial_stay_ms", "feed.fast_skip_rate", "feed.like_probability",
    "feed.favorite_probability", "feed.follow_probability", "feed.share_probability",
    "profile.enter_probability", "search.probability", "comment.open_probability",
    "comment.like_probability", "comment.publish_probability",
    "live.enter_probability",
)

COMMENT_SESSION_RANGE_KEYS = {
    "comment.stay_seconds": "comment.stay_seconds_range",
    "comment.scroll_count": "comment.scroll_count_range",
    "comment.scroll_interval_seconds": "comment.scroll_interval_seconds_range",
}


def _normalized_lines(value: Any) -> list[str]:
    content = value.get("content", "") if isinstance(value, Mapping) else ""
    result: list[str] = []
    seen: set[str] = set()
    for raw_line in str(content).splitlines():
        line = raw_line.strip()
        key = line.casefold()
        if line and key not in seen:
            seen.add(key)
            result.append(line)
    return result


def sample_ui_parameters(config_snapshot: Mapping[str, Any], serial: str, session_seed: str, batch_id: str) -> dict[str, Any]:
    """Deterministically sample the UI's user-facing units for one Worker."""
    ui_parameters = config_snapshot.get("ui_parameters") or {}
    fields = dict(ui_parameters.get("fields") or {})
    ranges = dict(ui_parameters.get("ranges") or {})
    text_sources = dict(ui_parameters.get("text_sources") or {})
    seed = ParameterSampler.derive_seed(serial, f"{session_seed}|{batch_id}")
    random_source = random.Random(seed)
    sampled: dict[str, Any] = {"seed": seed}
    for key in UI_RANGE_KEYS:
        bounds = ranges.get(key)
        if not isinstance(bounds, Mapping):
            continue
        low, high = float(bounds.get("min", 0)), float(bounds.get("max", 0))
        if key == "feed.interstitial_stay_ms":
            if (
                not low.is_integer()
                or not high.is_integer()
                or low <= 0
                or low > high
                or high > 60_000
            ):
                raise ValueError(
                    "feed.interstitial_stay_ms must be integer milliseconds inside [1, 60000]"
                )
            sampled[key] = ParameterSampler.sample_integer_milliseconds(
                random_source,
                (int(low), int(high)),
                key,
            )
        else:
            value = random_source.uniform(low, high)
            sampled[key] = int(value) if low.is_integer() and high.is_integer() else round(value, 4)
    for key, output_key in COMMENT_SESSION_RANGE_KEYS.items():
        bounds = ranges.get(key)
        if not isinstance(bounds, Mapping):
            continue
        low, high = float(bounds.get("min", 0)), float(bounds.get("max", 0))
        if low < 0 or low > high:
            raise ValueError(f"{key} must be non-negative [min, max]")
        if key == "comment.scroll_count":
            if not low.is_integer() or not high.is_integer():
                raise ValueError("comment.scroll_count must use integer bounds")
            sampled[output_key] = [int(low), int(high)]
        else:
            sampled[output_key] = [low, high]
    keyword_enabled = fields.get("comment.keyword_like_enabled", False)
    sampled["comment.keyword_like_enabled"] = (
        keyword_enabled
        if isinstance(keyword_enabled, bool)
        else str(keyword_enabled).strip().casefold() in {"1", "true", "yes", "on"}
    )
    sampled["comment.like_keywords"] = _normalized_lines(text_sources.get("likeKeywords"))
    sampled["comment.exclude_words"] = _normalized_lines(text_sources.get("excludeWords"))
    sampled["comment.contents"] = _normalized_lines(text_sources.get("commentContent"))
    sampled["system.resolution"] = fields.get("system.resolution", "")
    return sampled
