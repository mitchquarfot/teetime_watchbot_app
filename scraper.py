from __future__ import annotations

from datetime import date

import httpx

from config_model import CourseConfig
from models import TeeTime
from provider_http import ProviderContractError, request_with_retry

API_BASE = "https://phx-api-be-east-1b.kenna.io"


def _headers_for(course: CourseConfig) -> dict:
    alias = course["alias"]
    return {
        "accept": "application/json, text/plain, */*",
        "x-be-alias": alias,
        "user-agent": (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/120.0.0.0 Safari/537.36"
        ),
        "referer": f"https://{alias}.book.teeitup.com/",
    }


async def fetch_tee_times(target_date: date, course: CourseConfig) -> list[TeeTime]:
    url = f"{API_BASE}/v2/tee-times"
    params = {
        "date": target_date.isoformat(),
        "facilityIds": str(course["facility_id"]),
        "returnPromotedRates": "true",
    }
    headers = _headers_for(course)
    course_name = course.get("name", "")
    timezone = course.get("timezone", "America/Denver")

    async with httpx.AsyncClient(headers=headers, timeout=15.0) as client:
        resp = await request_with_retry(client, "GET", url, params=params)
        data = resp.json()

    if not isinstance(data, list):
        raise ProviderContractError("TeeItUp response must be a list")

    teetimes: list[TeeTime] = []
    for facility_block in data:
        if not isinstance(facility_block, dict):
            raise ProviderContractError("TeeItUp facility block must be an object")
        raw_teetimes = facility_block.get("teetimes")
        if not isinstance(raw_teetimes, list):
            raise ProviderContractError("TeeItUp facility block is missing teetimes list")
        for tt_data in raw_teetimes:
            if not isinstance(tt_data, dict) or not all(
                key in tt_data for key in ("courseId", "teetime", "rates")
            ):
                raise ProviderContractError("TeeItUp tee time is missing required fields")
            teetimes.append(
                TeeTime.from_api(
                    tt_data,
                    course_name=course_name,
                    timezone=timezone,
                )
            )

    teetimes.sort(key=lambda t: t.teetime_utc)
    return teetimes
