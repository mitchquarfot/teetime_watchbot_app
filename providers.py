from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date
from enum import Enum
from typing import Awaitable, Callable

from config_model import CourseConfig
from models import TeeTime
from provider_http import ProviderContractError

ProviderFetch = Callable[[date, CourseConfig], Awaitable[list[TeeTime]]]
logger = logging.getLogger(__name__)


class ProviderStatus(str, Enum):
    SUCCESS = "success"
    EMPTY = "empty"
    INVALID_RESPONSE = "invalid_response"
    ERROR = "error"


@dataclass(frozen=True)
class ProviderResult:
    course: CourseConfig
    target_date: date
    status: ProviderStatus
    offers: tuple[TeeTime, ...] = ()
    error: str | None = None


async def fetch_course(target_date: date, course: CourseConfig) -> ProviderResult:
    provider = _provider_registry().get(course.type)
    if provider is None:
        return ProviderResult(
            course,
            target_date,
            ProviderStatus.ERROR,
            error=f"Unsupported provider: {course.type}",
        )
    try:
        offers = tuple(await provider(target_date, course))
        status = ProviderStatus.SUCCESS if offers else ProviderStatus.EMPTY
        return ProviderResult(course, target_date, status, offers)
    except ProviderContractError as exc:
        logger.error(f"Provider contract invalid for {course.name}: {exc}")
        return ProviderResult(
            course,
            target_date,
            ProviderStatus.INVALID_RESPONSE,
            error=str(exc),
        )
    except Exception as exc:
        logger.exception(f"Provider {course.name} failed for {target_date}")
        return ProviderResult(course, target_date, ProviderStatus.ERROR, error=str(exc))


def _provider_registry() -> dict[str, ProviderFetch]:
    from cps_scraper import fetch_cps_tee_times
    from membersports_scraper import fetch_membersports_tee_times
    from scraper import fetch_tee_times

    return {
        "teeitup": fetch_tee_times,
        "cps": fetch_cps_tee_times,
        "membersports": fetch_membersports_tee_times,
    }