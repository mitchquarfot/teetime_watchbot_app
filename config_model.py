from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from models import Preferences


class ConfigError(ValueError):
    pass


def _parse_time(value: str | None, path: str) -> time:
    if value is None:
        raise ConfigError(f"{path} must be HH:MM, got None")
    try:
        hour, minute = map(int, value.split(":"))
        return time(hour, minute)
    except (AttributeError, TypeError, ValueError) as exc:
        raise ConfigError(f"{path} must be HH:MM, got {value!r}") from exc


@dataclass(frozen=True)
class CourseConfig:
    name: str
    type: str
    url: str
    timezone: str = "America/Denver"
    advance_booking_days: int = 7
    alias: str | None = None
    facility_id: int | None = None
    course_id: str | int | None = None
    club_id: int | None = None
    group_id: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any], index: int) -> CourseConfig:
        path = f"courses[{index}]"
        provider = data.get("type", "teeitup")
        if provider not in {"teeitup", "cps", "membersports"}:
            raise ConfigError(f"{path}.type has unsupported provider {provider!r}")
        for key in ("name", "url"):
            if not data.get(key):
                raise ConfigError(f"{path}.{key} is required")
        required = {
            "teeitup": ("alias", "facility_id", "course_id"),
            "cps": (),
            "membersports": ("club_id", "course_id"),
        }[provider]
        for key in required:
            if data.get(key) in (None, ""):
                raise ConfigError(f"{path}.{key} is required for {provider}")
        timezone = data.get("timezone", "America/Denver")
        try:
            ZoneInfo(timezone)
        except Exception as exc:
            raise ConfigError(f"{path}.timezone is invalid: {timezone!r}") from exc
        advance = int(data.get("advance_booking_days", 7))
        if advance < 1 or advance > 31:
            raise ConfigError(f"{path}.advance_booking_days must be 1..31")
        return cls(
            name=data["name"],
            type=provider,
            url=data["url"],
            timezone=timezone,
            advance_booking_days=advance,
            alias=data.get("alias"),
            facility_id=data.get("facility_id"),
            course_id=data.get("course_id"),
            club_id=data.get("club_id"),
            group_id=int(data.get("group_id", 0)),
        )

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    def __getitem__(self, key: str) -> Any:
        value = getattr(self, key)
        if value is None:
            raise KeyError(key)
        return value


@dataclass(frozen=True)
class SchedulerConfig:
    drop_time: str = "00:00"
    timezone: str = "America/Denver"
    aggressive_window_minutes: int = 20
    aggressive_interval_seconds: int = 15
    background_interval_minutes: int = 10
    course_timeout_seconds: float = 60
    full_check_timeout_seconds: float = 180
    max_concurrent_fetches: int = 4

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SchedulerConfig:
        _parse_time(data.get("drop_time", "00:00"), "scheduler.drop_time")
        timezone = data.get("timezone", "America/Denver")
        try:
            ZoneInfo(timezone)
        except Exception as exc:
            raise ConfigError(f"scheduler.timezone is invalid: {timezone!r}") from exc
        config = cls(
            drop_time=data.get("drop_time", "00:00"),
            timezone=timezone,
            aggressive_window_minutes=int(data.get("aggressive_window_minutes", 20)),
            aggressive_interval_seconds=int(data.get("aggressive_interval_seconds", 15)),
            background_interval_minutes=int(data.get("background_interval_minutes", 10)),
            course_timeout_seconds=float(data.get("course_timeout_seconds", 60)),
            full_check_timeout_seconds=float(data.get("full_check_timeout_seconds", 180)),
            max_concurrent_fetches=int(data.get("max_concurrent_fetches", 4)),
        )
        if min(
            config.aggressive_interval_seconds,
            config.background_interval_minutes,
            config.course_timeout_seconds,
            config.full_check_timeout_seconds,
            config.max_concurrent_fetches,
        ) <= 0:
            raise ConfigError("scheduler intervals and timeouts must be positive")
        return config

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)


@dataclass(frozen=True)
class NotificationConfig:
    enabled: bool = False
    required: bool = False
    destination: str | None = None
    priority: int = 0

    def get(self, key: str, default: Any = None) -> Any:
        aliases = {"to": "destination"}
        return getattr(self, aliases.get(key, key), default)


@dataclass(frozen=True)
class WatchConfig:
    name: str
    preferences: Preferences
    courses: tuple[str, ...] = ()
    enabled: bool = True


@dataclass(frozen=True)
class AppConfig:
    courses: tuple[CourseConfig, ...]
    preferences: Preferences
    scheduler: SchedulerConfig
    notifications: dict[str, NotificationConfig] = field(default_factory=dict)
    state_path: str = "/data/commonground-bot.sqlite3"
    alert_cooldown_minutes: int = 1440
    alert_retry_minutes: int = 5
    state_ttl_days: int = 30
    watches: tuple[WatchConfig, ...] = ()

    def __post_init__(self) -> None:
        if not self.watches:
            object.__setattr__(
                self,
                "watches",
                (WatchConfig("default", self.preferences),),
            )

    def get(self, key: str, default: Any = None) -> Any:
        return getattr(self, key, default)

    @classmethod
    def load(cls, path: str | Path) -> AppConfig:
        source = Path(path)
        try:
            raw = yaml.safe_load(source.read_text()) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise ConfigError(f"Unable to load {source}: {exc}") from exc
        courses_raw = raw.get("courses")
        if not isinstance(courses_raw, list) or not courses_raw:
            raise ConfigError("courses must be a non-empty list")
        courses = tuple(CourseConfig.from_dict(item, i) for i, item in enumerate(courses_raw))

        prefs = raw.get("preferences", {})
        preferences = cls._parse_preferences(prefs, "preferences")

        watches_raw = raw.get("watches", [])
        if watches_raw and not isinstance(watches_raw, list):
            raise ConfigError("watches must be a list")
        watches = []
        for index, watch in enumerate(watches_raw):
            if not isinstance(watch, dict) or not watch.get("name"):
                raise ConfigError(f"watches[{index}].name is required")
            watch_preferences = cls._parse_preferences(
                {**prefs, **watch.get("preferences", {})},
                f"watches[{index}].preferences",
            )
            course_names = tuple(watch.get("courses", ()))
            unknown = set(course_names) - {course.name for course in courses}
            if unknown:
                raise ConfigError(
                    f"watches[{index}].courses contains unknown courses: {sorted(unknown)}"
                )
            watches.append(WatchConfig(
                name=watch["name"],
                preferences=watch_preferences,
                courses=course_names,
                enabled=bool(watch.get("enabled", True)),
            ))
        if not watches:
            watches.append(WatchConfig("default", preferences))

        notifications = {}
        for name, item in raw.get("notifications", {}).items():
            if name not in {"pushover", "sms", "email"}:
                raise ConfigError(f"notifications has unsupported channel {name!r}")
            enabled = bool(item.get("enabled", False))
            destination = item.get("to")
            if enabled and name in {"sms", "email"} and not destination:
                raise ConfigError(f"notifications.{name}.to is required when enabled")
            priority = int(item.get("priority", 0))
            if name == "pushover" and priority not in {-2, -1, 0, 1, 2}:
                raise ConfigError("notifications.pushover.priority must be -2..2")
            notifications[name] = NotificationConfig(
                enabled=enabled,
                required=bool(item.get("required", name == "pushover")),
                destination=destination,
                priority=priority,
            )
        cooldown = int(raw.get("alert_cooldown_minutes", 1440))
        retry = int(raw.get("alert_retry_minutes", 5))
        ttl = int(raw.get("state_ttl_days", 30))
        if min(cooldown, retry, ttl) <= 0:
            raise ConfigError("alert cooldown, retry, and state TTL must be positive")
        return cls(
            courses=courses,
            preferences=preferences,
            scheduler=SchedulerConfig.from_dict(raw.get("scheduler", {})),
            notifications=notifications,
            state_path=raw.get("state_path", "/data/commonground-bot.sqlite3"),
            alert_cooldown_minutes=cooldown,
            alert_retry_minutes=retry,
            state_ttl_days=ttl,
            watches=tuple(watches),
        )

    @staticmethod
    def _parse_preferences(prefs: dict[str, Any], path: str) -> Preferences:
        days = tuple(str(day).lower() for day in prefs.get("days", ("saturday", "sunday")))
        valid_days = {"monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"}
        if not days or any(day not in valid_days for day in days):
            raise ConfigError(f"{path}.days contains an invalid weekday")
        earliest = _parse_time(prefs.get("earliest_time"), f"{path}.earliest_time")
        latest = _parse_time(prefs.get("latest_time"), f"{path}.latest_time")
        preferred = _parse_time(prefs.get("preferred_time"), f"{path}.preferred_time")
        if earliest > latest or not earliest <= preferred <= latest:
            raise ConfigError(f"{path} time range must contain preferred_time")
        raw_players = prefs.get("players", 1)
        if isinstance(raw_players, list):
            try:
                player_counts = tuple(sorted({int(value) for value in raw_players}))
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"{path}.players must contain integers from 1 to 4") from exc
        else:
            try:
                player_counts = (int(raw_players),)
            except (TypeError, ValueError) as exc:
                raise ConfigError(f"{path}.players must be an integer or list") from exc
        if not player_counts or player_counts[0] < 1 or player_counts[-1] > 4:
            raise ConfigError(f"{path}.players must contain values from 1 to 4")
        players = player_counts[0]
        holes = int(prefs.get("holes", 18))
        max_price = float(prefs.get("max_price", 100))
        if holes not in {9, 18} or max_price <= 0:
            raise ConfigError(f"{path} players, holes, or max_price is invalid")
        min_score = float(prefs.get("min_score", 70))
        if not 0 <= min_score <= 100:
            raise ConfigError(f"{path}.min_score must be 0..100")
        return Preferences(
            earliest=earliest,
            latest=latest,
            preferred_time=preferred,
            players=players,
            acceptable_player_counts=player_counts if len(player_counts) > 1 else (),
            holes=holes,
            max_price=max_price,
            min_score=min_score,
            days=list(days),
            include_today=bool(prefs.get("include_today", True)),
        )