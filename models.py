from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Optional


@dataclass
class Rate:
    id: int
    name: str
    holes: int
    allowed_players: list[int]
    green_fee_cents: int
    due_online_cents: int
    tags: list[str] = field(default_factory=list)
    accept_credit_card: bool = False
    is_hot_deal: bool = False

    @property
    def green_fee(self) -> float:
        return self.green_fee_cents / 100.0

    @property
    def due_online(self) -> float:
        return self.due_online_cents / 100.0

    @classmethod
    def from_api(cls, data: dict) -> Rate:
        return cls(
            id=data["_id"],
            name=data.get("name", ""),
            holes=data.get("holes", 18),
            allowed_players=data.get("allowedPlayers", []),
            green_fee_cents=data.get("greenFeeWalking", 0),
            due_online_cents=data.get("dueOnlineWalking", 0),
            tags=data.get("tags", []),
            accept_credit_card=data.get("acceptCreditCard", False),
            is_hot_deal=data.get("showAsHotDeal", False),
        )


@dataclass
class TeeTime:
    course_id: str
    teetime_utc: datetime
    back_nine: bool
    rates: list[Rate]
    course_name: str = ""
    timezone: str = "America/Denver"

    @property
    def teetime_local(self) -> datetime:
        from zoneinfo import ZoneInfo
        value = self.teetime_utc
        if value.tzinfo is None:
            value = value.replace(tzinfo=ZoneInfo("UTC"))
        else:
            value = value.astimezone(ZoneInfo("UTC"))
        return value.astimezone(ZoneInfo(self.timezone))

    @property
    def local_time(self) -> time:
        return self.teetime_local.time()

    @property
    def local_time_str(self) -> str:
        return self.teetime_local.strftime("%-I:%M %p")

    @property
    def min_price(self) -> float:
        if not self.rates:
            return 0.0
        return min(r.green_fee for r in self.rates)

    @property
    def max_players(self) -> int:
        if not self.rates:
            return 0
        return max(max(r.allowed_players) for r in self.rates if r.allowed_players)

    @property
    def available_holes(self) -> set[int]:
        return {r.holes for r in self.rates}

    @property
    def available_player_counts(self) -> set[int]:
        result: set[int] = set()
        for r in self.rates:
            result.update(r.allowed_players)
        return result

    def rate_for(self, holes: int = 18) -> Optional[Rate]:
        for r in self.rates:
            if r.holes == holes:
                return r
        return None

    def compatible_rate(self, holes: int, players: int) -> Optional[Rate]:
        compatible = [
            rate for rate in self.rates
            if rate.holes == holes and players in rate.allowed_players
        ]
        return min(compatible, key=lambda rate: rate.green_fee_cents, default=None)

    def compatible_rate_for_preferences(self, preferences: Preferences) -> Optional[Rate]:
        compatible = [
            rate
            for rate in self.rates
            if rate.holes == preferences.holes
            and any(players in rate.allowed_players for players in preferences.player_counts)
        ]
        return min(compatible, key=lambda rate: rate.green_fee_cents, default=None)

    @classmethod
    def from_api(
        cls,
        data: dict,
        course_name: str = "",
        timezone: str = "America/Denver",
    ) -> TeeTime:
        return cls(
            course_id=data["courseId"],
            teetime_utc=datetime.fromisoformat(data["teetime"].replace("Z", "+00:00")),
            back_nine=data.get("backNine", False),
            rates=[Rate.from_api(r) for r in data.get("rates", [])],
            course_name=course_name,
            timezone=timezone,
        )

    def __str__(self) -> str:
        holes_str = "/".join(str(h) for h in sorted(self.available_holes))
        players_str = ",".join(str(p) for p in sorted(self.available_player_counts))
        return (
            f"{self.local_time_str:>8s} | "
            f"{holes_str:>5s} holes | "
            f"players: {players_str:<10s} | "
            f"${self.min_price:.2f}"
        )


@dataclass
class Preferences:
    earliest: time
    latest: time
    preferred_time: time
    players: int = 4
    acceptable_player_counts: tuple[int, ...] = ()
    holes: int = 18
    max_price: float = 100.0
    min_score: float = 80.0
    days: list[str] = field(default_factory=lambda: ["saturday", "sunday"])
    include_today: bool = True

    @property
    def player_counts(self) -> tuple[int, ...]:
        return self.acceptable_player_counts or (self.players,)

    @property
    def players_label(self) -> str:
        counts = self.player_counts
        if counts == tuple(range(counts[0], counts[-1] + 1)) and len(counts) > 1:
            return f"{counts[0]}-{counts[-1]}"
        return ",".join(map(str, counts))


@dataclass(frozen=True)
class ScoreBreakdown:
    eligible: bool
    score: float
    reason: str | None
    time_score: float = 0.0
    compatibility_score: float = 0.0
    price_score: float = 0.0
