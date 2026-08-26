from __future__ import annotations

import logging
import os
from datetime import date, datetime
from zoneinfo import ZoneInfo

import httpx

from config_model import CourseConfig
from models import Rate, TeeTime
from provider_http import ProviderContractError, request_with_retry

logger = logging.getLogger(__name__)

API_BASE = "https://api.membersports.com/api/v1"
UTC = ZoneInfo("UTC")


def _api_key() -> str:
    return os.getenv("MEMBERSPORTS_API_KEY", "")


def _headers() -> dict:
    return {
        "Content-Type": "application/json; charset=utf-8",
        "Accept": "application/json",
        "Authorization": "Bearer null",
        "x-api-key": _api_key(),
    }


def _minutes_to_utc(minutes: int, target_date: date, timezone: str) -> datetime:
    h, m = divmod(minutes, 60)
    local_dt = datetime(
        target_date.year,
        target_date.month,
        target_date.day,
        h,
        m,
        tzinfo=ZoneInfo(timezone),
    )
    return local_dt.astimezone(UTC)


def _parse_player_range(min_players: int, available: int) -> list[int]:
    if available <= 0:
        return []
    return list(range(min_players, available + 1))


async def fetch_membersports_tee_times(
    target_date: date,
    course: CourseConfig,
) -> list[TeeTime]:
    club_id = course["club_id"]
    course_id = course["course_id"]
    group_id = course.get("group_id", 0)
    course_name = course.get("name", "")
    timezone = course.get("timezone", "America/Denver")

    body = {
        "configurationTypeId": 0,
        "date": target_date.isoformat(),
        "golfClubGroupId": group_id,
        "golfClubId": club_id,
        "golfCourseId": course_id,
        "groupSheetTypeId": 0,
    }

    async with httpx.AsyncClient(headers=_headers(), timeout=15.0) as client:
        resp = await request_with_retry(
            client,
            "POST",
            f"{API_BASE}/golfclubs/onlineBookingTeeTimes",
            json=body,
        )
        data = resp.json()

    if not isinstance(data, list):
        raise ProviderContractError("MemberSports response must be a list")

    teetimes: list[TeeTime] = []

    for slot in data:
        if not isinstance(slot, dict) or not isinstance(slot.get("teeTime"), int):
            raise ProviderContractError("MemberSports slot requires integer teeTime")
        if not isinstance(slot.get("items"), list):
            raise ProviderContractError("MemberSports slot requires items list")
        slot_minutes = slot["teeTime"]

        for item in slot["items"]:
            if not isinstance(item, dict):
                raise ProviderContractError("MemberSports item must be an object")
            if item.get("golfCourseId") != course_id:
                continue

            if item.get("bookingNotAllowed", False):
                continue

            if item.get("hide", False):
                continue

            player_count = item.get("playerCount")
            if not isinstance(player_count, int):
                raise ProviderContractError("MemberSports item requires integer playerCount")
            max_players = item.get("maximumNumberOfPlayers", 4)
            if not isinstance(max_players, int) or max_players < 1:
                raise ProviderContractError("MemberSports maximum players is invalid")
            available = max_players - player_count
            if available <= 0:
                continue

            holes_req = item.get("holesRequirementTypeId", 0)
            if holes_req == 2:
                holes = 18
            elif holes_req == 1:
                holes = 9
            else:
                holes = item.get("golfCourseNumberOfHoles", 18)
            if not isinstance(item.get("price"), (int, float)):
                raise ProviderContractError("MemberSports item requires numeric price")
            price_cents = int(float(item["price"]) * 100)
            min_players = item.get("minimumNumberOfPlayers", 1)
            if not isinstance(min_players, int) or min_players < 1:
                raise ProviderContractError("MemberSports minimum players is invalid")
            player_range = _parse_player_range(min_players, available)
            is_back_nine = item.get("isBackNine", False)
            item_name = item.get("name", course_name)

            rate = Rate(
                id=item.get("teeTimeId", 0),
                name=item_name,
                holes=holes,
                allowed_players=player_range,
                green_fee_cents=price_cents,
                due_online_cents=0,
            )

            teetimes.append(TeeTime(
                course_id=str(course_id),
                teetime_utc=_minutes_to_utc(slot_minutes, target_date, timezone),
                back_nine=is_back_nine,
                rates=[rate],
                course_name=course_name,
                timezone=timezone,
            ))

    teetimes.sort(key=lambda t: t.teetime_utc)
    return teetimes
