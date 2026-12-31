from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import random
from types import MappingProxyType
from typing import Any, Mapping, Sequence


ACTION_RANGE_FIELDS = {
    "like_video": "like_probability_percent_range",
    "favorite_video": "favorite_probability_percent_range",
    "open_comment_panel": "comment_panel_probability_percent_range",
    "post_random_comment": "comment_probability_percent_range",
    "enter_profile": "profile_enter_probability_percent_range",
    "open_search_page": "search_probability_percent_range",
    "enter_live_room": "live_enter_probability_percent_range",
}
COOLDOWN_RANGE_FIELDS = {
    "like_video": "like_cooldown_seconds_range",
    "favorite_video": "favorite_cooldown_seconds_range",
    "open_comment_panel": "comment_panel_cooldown_seconds_range",
    "enter_profile": "profile_enter_cooldown_seconds_range",
    "open_search_page": "search_cooldown_seconds_range",
    "enter_live_room": "live_enter_cooldown_seconds_range",
}
FAILURE_RESULTS = {
    "simulated_timeout",
    "simulated_page_unknown",
    "simulated_adapter_error",
}


def _boolean(value: Any, field_name: str, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"true", "1"}:
            return True
        if normalized in {"false", "0"}:
            return False
    elif isinstance(value, (int, float, Decimal)) and value in {0, 1}:
        return bool(value)
    raise ValueError(f"{field_name} must be true, false, 1, or 0")


def _number(value: Any, field_name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{field_name} must contain numbers")
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise ValueError(f"{field_name} must contain numbers") from None
    if not number.is_finite():
        raise ValueError(f"{field_name} must contain finite numbers")
    return number


def _range(value: Any, field_name: str) -> tuple[Decimal, Decimal]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)) or len(value) != 2:
        raise ValueError(f"{field_name} must be [min, max]")
    low, high = (_number(item, field_name) for item in value)
    if low > high:
        raise ValueError(f"{field_name} min must be <= max")
    return low, high


def percent_to_basis_points(value: Any, field_name: str = "percentage") -> int:
    number = _number(value, field_name)
    if number < 0 or number > 100:
        raise ValueError(f"{field_name} must stay inside [0, 100]")
    if number.as_tuple().exponent < -2:
        raise ValueError(f"{field_name} supports at most two decimal places")
    return int(number * 100)


def _probability_range(value: Any, field_name: str) -> tuple[int, int]:
    low, high = _range(value, field_name)
    return (
        percent_to_basis_points(low, field_name),
        percent_to_basis_points(high, field_name),
    )


def _non_negative_range(value: Any, field_name: str) -> tuple[Decimal, Decimal]:
    low, high = _range(value, field_name)
    if low < 0:
        raise ValueError(f"{field_name} must be non-negative")
    return low, high


@dataclass(frozen=True)
class BusinessProfile:
    profile_id: str
    config_version: str
    created_at: str
    business_actions_enabled: bool
    session_duration_minutes_range: tuple[Decimal, Decimal]
    probability_basis_points_ranges: Mapping[str, tuple[int, int]]
    safe_scroll_enabled: bool
    safe_scroll_area_policy: str
    per_device_jitter_enabled: bool
    per_device_probability_jitter_ratio: tuple[Decimal, Decimal]
    per_device_duration_jitter_ratio: tuple[Decimal, Decimal]
    cooldown_seconds_ranges: Mapping[str, tuple[float, float]]

    @property
    def like_probability_basis_points_range(self) -> tuple[int, int]:
        return self.probability_basis_points_ranges["like_video"]

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "BusinessProfile":
        profile_id = str(value.get("profile_id") or "").strip()
        config_version = str(value.get("config_version") or "").strip()
        if not profile_id:
            raise ValueError("profile_id is required")
        if not config_version:
            raise ValueError("config_version is required")
        minutes = _non_negative_range(
            value.get("session_duration_minutes_range"),
            "session_duration_minutes_range",
        )
        probabilities = MappingProxyType({
            action: _probability_range(value.get(field_name), field_name)
            for action, field_name in ACTION_RANGE_FIELDS.items()
        })
        cooldowns = MappingProxyType({
            action: tuple(
                float(item)
                for item in _non_negative_range(
                    value.get(field_name, [0, 0]),
                    field_name,
                )
            )
            for action, field_name in COOLDOWN_RANGE_FIELDS.items()
        })
        probability_jitter = _non_negative_range(
            value.get("per_device_probability_jitter_ratio", [1, 1]),
            "per_device_probability_jitter_ratio",
        )
        duration_jitter = _non_negative_range(
            value.get("per_device_duration_jitter_ratio", [1, 1]),
            "per_device_duration_jitter_ratio",
        )
        return cls(
            profile_id=profile_id,
            config_version=config_version,
            created_at=str(
                value.get("created_at")
                or datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            ),
            business_actions_enabled=_boolean(
                value.get("business_actions_enabled"),
                "business_actions_enabled",
            ),
            session_duration_minutes_range=minutes,
            probability_basis_points_ranges=probabilities,
            safe_scroll_enabled=_boolean(
                value.get("safe_scroll_enabled"),
                "safe_scroll_enabled",
            ),
            safe_scroll_area_policy=str(
                value.get("safe_scroll_area_policy") or "fake_only"
            ),
            per_device_jitter_enabled=_boolean(
                value.get("per_device_jitter_enabled"),
                "per_device_jitter_enabled",
            ),
            per_device_probability_jitter_ratio=probability_jitter,
            per_device_duration_jitter_ratio=duration_jitter,
            cooldown_seconds_ranges=cooldowns,
        )


@dataclass(frozen=True)
class DeviceBusinessPlan:
    serial: str
    profile_id: str
    config_version: str
    session_duration_ms: int
    like_probability_basis_points: int
    favorite_probability_basis_points: int
    comment_panel_probability_basis_points: int
    comment_probability_basis_points: int
    profile_enter_probability_basis_points: int
    search_probability_basis_points: int
    live_enter_probability_basis_points: int
    safe_scroll_enabled: bool
    safe_scroll_area_policy: str
    business_actions_enabled: bool
    sample_seed_material: str
    cooldown_seconds: Mapping[str, float]

    def probability_for(self, action: str) -> int:
        field_name = {
            "like_video": "like_probability_basis_points",
            "favorite_video": "favorite_probability_basis_points",
            "open_comment_panel": "comment_panel_probability_basis_points",
            "post_random_comment": "comment_probability_basis_points",
            "enter_profile": "profile_enter_probability_basis_points",
            "open_search_page": "search_probability_basis_points",
            "enter_live_room": "live_enter_probability_basis_points",
        }[action]
        return int(getattr(self, field_name))


class BusinessPlanSampler:
    def __init__(
        self,
        profile: BusinessProfile,
        session_seed: str,
        batch_id: str,
    ) -> None:
        self.profile = profile
        self.session_seed = str(session_seed).strip()
        self.batch_id = str(batch_id).strip()
        if not self.session_seed:
            raise ValueError("session_seed is required")
        if not self.batch_id:
            raise ValueError("batch_id is required")

    def _material(self, serial: str, attempt: int = 0) -> str:
        return "|".join(
            (
                self.session_seed,
                str(serial).strip(),
                self.profile.profile_id,
                self.profile.config_version,
                self.batch_id,
                str(attempt),
            )
        )

    def _random(self, serial: str, attempt: int = 0) -> random.Random:
        digest = hashlib.sha256(self._material(serial, attempt).encode("utf-8")).digest()
        return random.Random(int.from_bytes(digest[:8], "big"))

    def sample(self, serial: str, *, duration_attempt: int = 0) -> DeviceBusinessPlan:
        normalized = str(serial).strip()
        if not normalized:
            raise ValueError("serial is required")
        random_source = self._random(normalized, duration_attempt)
        minute_low, minute_high = self.profile.session_duration_minutes_range
        duration_low = int(minute_low * 60_000)
        duration_high = int(minute_high * 60_000)
        probabilities = {
            action: random_source.randint(low, high)
            for action, (low, high) in self.profile.probability_basis_points_ranges.items()
        }
        cooldowns = MappingProxyType({
            action: random_source.uniform(low, high)
            for action, (low, high) in self.profile.cooldown_seconds_ranges.items()
        })
        return DeviceBusinessPlan(
            serial=normalized,
            profile_id=self.profile.profile_id,
            config_version=self.profile.config_version,
            session_duration_ms=random_source.randint(duration_low, duration_high),
            like_probability_basis_points=probabilities["like_video"],
            favorite_probability_basis_points=probabilities["favorite_video"],
            comment_panel_probability_basis_points=probabilities["open_comment_panel"],
            comment_probability_basis_points=probabilities["post_random_comment"],
            profile_enter_probability_basis_points=probabilities["enter_profile"],
            search_probability_basis_points=probabilities["open_search_page"],
            live_enter_probability_basis_points=probabilities["enter_live_room"],
            safe_scroll_enabled=self.profile.safe_scroll_enabled,
            safe_scroll_area_policy=self.profile.safe_scroll_area_policy,
            business_actions_enabled=self.profile.business_actions_enabled,
            sample_seed_material=self._material(normalized, duration_attempt),
            cooldown_seconds=cooldowns,
        )

    def sample_many(self, serials: Sequence[str]) -> list[DeviceBusinessPlan]:
        plans: list[DeviceBusinessPlan] = []
        used_durations: set[int] = set()
        for serial in serials:
            plan = self.sample(serial)
            for attempt in range(1, 11):
                if plan.session_duration_ms not in used_durations:
                    break
                plan = self.sample(serial, duration_attempt=attempt)
            used_durations.add(plan.session_duration_ms)
            plans.append(plan)
        return plans


class FakeBusinessAdapter:
    def __init__(
        self,
        plan: DeviceBusinessPlan | None,
        *,
        validation_error: str | None = None,
        serial: str | None = None,
    ) -> None:
        self.plan = plan
        self.validation_error = validation_error
        self.serial = plan.serial if plan is not None else str(serial or "").strip()

    @classmethod
    def from_config(
        cls,
        config: Mapping[str, Any],
        *,
        serial: str,
        session_seed: str,
        batch_id: str,
    ) -> "FakeBusinessAdapter":
        try:
            profile = BusinessProfile.from_mapping(config)
            plan = BusinessPlanSampler(profile, session_seed, batch_id).sample(serial)
            return cls(plan)
        except ValueError as exc:
            return cls(None, validation_error=str(exc), serial=serial)

    def _result(
        self,
        action: str,
        probability_basis_points: int,
        *,
        roll: int | None,
        simulated_failure: str | None,
    ) -> dict[str, Any]:
        actual_roll = self._roll(action) if roll is None else int(roll)
        if actual_roll < 1 or actual_roll > 10_000:
            raise ValueError("roll must stay inside [1, 10000]")
        if simulated_failure is not None:
            result = (
                simulated_failure
                if simulated_failure in FAILURE_RESULTS
                else "simulated_adapter_error"
            )
            return self._payload(
                action,
                False,
                result,
                simulated_failure or "simulated_adapter_error",
                actual_roll,
                probability_basis_points,
            )
        if not self.plan.business_actions_enabled:
            return self._payload(
                action,
                False,
                "simulated_skipped",
                "business_actions_disabled",
                actual_roll,
                probability_basis_points,
            )
        hit = actual_roll <= probability_basis_points
        return self._payload(
            action,
            hit,
            "simulated_success" if hit else "simulated_skipped",
            "probability_hit" if hit else "probability_miss",
            actual_roll,
            probability_basis_points,
        )

    def _roll(self, action: str) -> int:
        digest = hashlib.sha256(
            f"{self.plan.sample_seed_material}|{action}".encode("utf-8")
        ).digest()
        return int.from_bytes(digest[:4], "big") % 10_000 + 1

    def _payload(
        self,
        action: str,
        would_execute: bool,
        result: str,
        reason: str,
        roll: int | None = None,
        probability_basis_points: int | None = None,
    ) -> dict[str, Any]:
        if self.plan is None:
            return {
                "action": action,
                "serial": self.serial,
                "simulated": True,
                "would_execute": False,
                "result": "validation_error",
                "reason": self.validation_error or "invalid_business_profile",
                "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "profile_id": None,
                "config_version": None,
            }
        payload = {
            "action": action,
            "serial": self.plan.serial,
            "simulated": True,
            "would_execute": bool(would_execute),
            "result": result,
            "reason": reason,
            "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "profile_id": self.plan.profile_id,
            "config_version": self.plan.config_version,
            "cooldown_seconds": self.plan.cooldown_seconds.get(action, 0.0),
        }
        if roll is not None:
            payload["roll"] = roll
        if probability_basis_points is not None:
            payload["probability_basis_points"] = probability_basis_points
            payload["probability_percent"] = f"{probability_basis_points / 100:.2f}%"
        return payload

    def _action(
        self,
        action: str,
        *,
        roll: int | None = None,
        simulated_failure: str | None = None,
    ) -> dict[str, Any]:
        if self.validation_error is not None:
            return self._payload(action, False, "validation_error", self.validation_error)
        assert self.plan is not None
        return self._result(
            action,
            self.plan.probability_for(action),
            roll=roll,
            simulated_failure=simulated_failure,
        )

    def observe_page(self) -> dict[str, Any]:
        return self._payload("observe_page", True, "simulated_success", "fake_only")

    def watch_video(self) -> dict[str, Any]:
        return self._payload("watch_video", True, "simulated_success", "fake_only")

    def open_comment_panel(self, **kwargs) -> dict[str, Any]:
        return self._action("open_comment_panel", **kwargs)

    def post_random_comment(self, **kwargs) -> dict[str, Any]:
        return self._action("post_random_comment", **kwargs)

    def like_video(self, **kwargs) -> dict[str, Any]:
        return self._action("like_video", **kwargs)

    def favorite_video(self, **kwargs) -> dict[str, Any]:
        return self._action("favorite_video", **kwargs)

    def enter_profile(self, **kwargs) -> dict[str, Any]:
        return self._action("enter_profile", **kwargs)

    def open_search_page(self, **kwargs) -> dict[str, Any]:
        return self._action("open_search_page", **kwargs)

    def enter_live_room(self, **kwargs) -> dict[str, Any]:
        return self._action("enter_live_room", **kwargs)

    def scroll_feed(self) -> dict[str, Any]:
        if self.plan is None:
            return self._payload(
                "scroll_feed_fake",
                False,
                "validation_error",
                self.validation_error or "invalid_business_profile",
            )
        return self._payload(
            "scroll_feed_fake",
            self.plan.safe_scroll_enabled,
            "simulated_success" if self.plan.safe_scroll_enabled else "simulated_skipped",
            "safe_scroll_fake_only" if self.plan.safe_scroll_enabled else "safe_scroll_disabled",
        )

    def build_action_plan(
        self,
        *,
        rolls: Mapping[str, int] | None = None,
    ) -> list[dict[str, Any]]:
        supplied_rolls = dict(rolls or {})
        actions = [
            "open_comment_panel",
            "post_random_comment",
            "like_video",
            "favorite_video",
            "enter_profile",
            "open_search_page",
            "enter_live_room",
        ]
        return [
            self._action(action, roll=supplied_rolls.get(action))
            for action in actions
        ] + [self.scroll_feed()]
