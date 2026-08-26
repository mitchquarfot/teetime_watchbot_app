from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from time import monotonic
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from alert_state import AlertState
from booker import generate_booking_link
from config_model import AppConfig, CourseConfig
from models import Preferences
from notifier import (
    enabled_notification_channels,
    notify,
    required_notification_channels,
)
from observability import metric
from providers import ProviderResult, ProviderStatus, fetch_course
from scorer import rank_tee_times

logger = logging.getLogger(__name__)
HEARTBEAT_PATH = Path("/tmp/commonground-bot.heartbeat")
FRESHNESS_PATH = Path("/tmp/commonground-bot.freshness")


@dataclass(frozen=True)
class SweepResult:
    valid_results: int
    error_results: int
    offers: int

    @property
    def has_fresh_data(self) -> bool:
        return self.valid_results > 0


async def check_and_notify(
    prefs: Preferences,
    config: AppConfig,
    state: AlertState,
    watch_name: str = "default",
    selected_courses: frozenset[str] = frozenset(),
) -> SweepResult:
    course_timeout = config.scheduler.course_timeout_seconds
    api_semaphore = asyncio.Semaphore(config.scheduler.max_concurrent_fetches)
    cps_semaphore = asyncio.Semaphore(1)

    async def fetch_one(course: CourseConfig, target_date: date) -> ProviderResult:
        semaphore = cps_semaphore if course.type == "cps" else api_semaphore
        async with semaphore:
            try:
                return await asyncio.wait_for(
                    fetch_course(target_date, course),
                    timeout=course_timeout,
                )
            except asyncio.TimeoutError:
                return ProviderResult(
                    course,
                    target_date,
                    ProviderStatus.ERROR,
                    error=f"timeout after {course_timeout}s",
                )

    requests = []
    for course in config.courses:
        if selected_courses and course.name not in selected_courses:
            continue
        local_today = datetime.now(ZoneInfo(course.timezone)).date()
        for target_date in _get_target_dates(
            prefs,
            course.advance_booking_days,
            local_today,
        ):
            requests.append(fetch_one(course, target_date))

    valid_results = 0
    error_results = 0
    offer_count = 0
    for completed_request in asyncio.as_completed(requests):
        result = await completed_request
        course = result.course
        target_date = result.target_date
        if result.status in {ProviderStatus.ERROR, ProviderStatus.INVALID_RESPONSE}:
            error_results += 1
            state.record_provider_result(
                course.name,
                course.type,
                "error",
                result.error,
            )
            logger.error(
                f"Provider failure for {course.name} on {target_date}: {result.error}"
            )
            metric(
                logger,
                "provider_error",
                course=course.name,
                provider=course.type,
                status="error",
            )
            continue
        valid_results += 1
        offer_count += len(result.offers)
        state.record_provider_result(
            course.name,
            course.type,
            result.status.value,
        )
        teetimes = list(result.offers)
        logger.info(
            f"Fetched {len(teetimes)} tee times for {course.name} on "
            f"{target_date} ({target_date.strftime('%A')})"
        )
        metric(
            logger,
            "provider_result",
            course=course.name,
            provider=course.type,
            status=result.status.value,
            offers=len(teetimes),
        )
        try:
            ranked = rank_tee_times(teetimes, prefs)
        except Exception:
            error_results += 1
            logger.exception(f"Failed processing provider result for {course.name}")
            continue
        for tt, score in ranked:
            try:
                await _process_offer(
                    tt, score, prefs, config, state, course, target_date, watch_name
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception(
                    f"Failed processing offer for {course.name} at {tt.local_time_str}"
                )
    return SweepResult(valid_results, error_results, offer_count)


async def _process_offer(
    tt,
    score: float,
    prefs: Preferences,
    config: AppConfig,
    state: AlertState,
    course: CourseConfig,
    target_date: date,
    watch_name: str,
) -> None:
    if score < prefs.min_score:
        return
    rate = tt.compatible_rate_for_preferences(prefs)
    price_str = f"${rate.green_fee:.2f}" if rate else "N/A"
    offer_payload = {
        "watch": watch_name,
        "course": course.name,
        "provider": course.type,
        "course_id": str(course.course_id or course.facility_id or ""),
        "teetime_utc": tt.teetime_utc.astimezone(timezone.utc).isoformat(),
        "rate_id": str(rate.id) if rate else "",
        "price_cents": rate.green_fee_cents if rate else None,
        "holes": prefs.holes,
        "players": list(prefs.player_counts),
    }
    fingerprint = hashlib.sha256(
        json.dumps(offer_payload, sort_keys=True).encode()
    ).hexdigest()
    enabled_channels = enabled_notification_channels(config)
    pending_channels = state.pending_channels(fingerprint, enabled_channels)
    claim = state.claim(
        fingerprint,
        offer_payload,
        allow_during_cooldown=bool(pending_channels),
    )
    if not claim.claimed:
        logger.debug(f"Suppressed offer {fingerprint[:12]}: {claim.reason}")
        return
    pending_channels = state.pending_channels(fingerprint, enabled_channels)
    if not pending_channels:
        state.record_delivery(
            fingerprint,
            state.channels_succeeded(
                fingerprint, required_notification_channels(config)
            ),
        )
        return
    booking_link = await generate_booking_link(tt, target_date, course)
    message = (
        f"TEE TIME ALERT - {course.name}\n"
        f"Watch: {watch_name}\n"
        f"Date: {target_date.strftime('%A, %B %d')}\n"
        f"Time: {tt.local_time_str}\n"
        f"Holes: {prefs.holes}\n"
        f"Players: {prefs.players_label}\n"
        f"Price: {price_str}\n"
        f"Score: {score}\n"
        f"Book: {booking_link}"
    )
    delivery = await notify(
        message,
        config,
        booking_url=booking_link,
        course_name=course.name,
        channels=pending_channels,
    )
    delivery_satisfied = state.record_delivery_outcomes(
        fingerprint,
        delivery.outcomes,
        required_notification_channels(config),
    )
    metric(
        logger,
        "alert_delivery_success" if delivery_satisfied else "alert_delivery_error",
        course=course.name,
        success=delivery_satisfied,
    )


def _get_target_dates(
    prefs: Preferences,
    advance_days: int = 7,
    today: date | None = None,
) -> list[date]:
    today = today or date.today()
    dates: list[date] = []

    start_delta = 0 if prefs.include_today else 1
    for delta in range(start_delta, advance_days + 1):
        d = today + timedelta(days=delta)
        day_name = d.strftime("%A").lower()
        if day_name in prefs.days:
            dates.append(d)

    return dates


def _in_aggressive_window(now: datetime, sched_config: dict) -> bool:
    drop_hour, drop_minute = map(int, sched_config.get("drop_time", "00:00").split(":"))
    drop_minutes = drop_hour * 60 + drop_minute
    now_minutes = now.hour * 60 + now.minute
    distance = abs(now_minutes - drop_minutes)
    circular_distance = min(distance, 24 * 60 - distance)
    return circular_distance <= sched_config.get("aggressive_window_minutes", 20)


def start_scheduler(prefs: Preferences, config: AppConfig) -> AsyncIOScheduler:
    scheduler = AsyncIOScheduler()
    check_lock = asyncio.Lock()

    sched_config = config.get("scheduler", {})
    aggressive_interval = sched_config.get("aggressive_interval_seconds", 15)
    background_interval = sched_config.get("background_interval_minutes", 10)
    full_check_timeout = sched_config.get("full_check_timeout_seconds", 180)
    timezone = ZoneInfo(sched_config.get("timezone", "America/Denver"))
    state = AlertState(
        config.state_path,
        cooldown=timedelta(minutes=config.alert_cooldown_minutes),
        retry_delay=timedelta(minutes=config.alert_retry_minutes),
    )
    HEARTBEAT_PATH.touch()

    async def run_check(cadence: str) -> None:
        HEARTBEAT_PATH.touch()
        now = datetime.now(timezone)
        aggressive = _in_aggressive_window(now, sched_config)
        if (cadence == "aggressive") != aggressive:
            return
        if check_lock.locked():
            logger.warning(f"Skipping {cadence} check: another check is still running")
            return

        started = monotonic()
        started_at = datetime.now(ZoneInfo("UTC"))
        async with check_lock:
            logger.info(f"Starting {cadence} tee time check")
            completed = False
            sweep_result = SweepResult(0, 0, 0)
            try:
                watch_results = await asyncio.wait_for(
                    asyncio.gather(*(
                        check_and_notify(
                            watch.preferences,
                            config,
                            state,
                            watch.name,
                            frozenset(watch.courses),
                        )
                        for watch in config.watches
                        if watch.enabled
                    )),
                    timeout=full_check_timeout,
                )
                sweep_result = SweepResult(
                    sum(result.valid_results for result in watch_results),
                    sum(result.error_results for result in watch_results),
                    sum(result.offers for result in watch_results),
                )
                completed = True
            except asyncio.TimeoutError:
                logger.error(
                    f"{cadence.capitalize()} check exceeded {full_check_timeout}s; "
                    "cancelled so later checks can continue"
                )
            except Exception:
                logger.exception(f"Unhandled error during {cadence} tee time check")
            finally:
                duration = round(monotonic() - started, 1)
                if completed and sweep_result.has_fresh_data:
                    FRESHNESS_PATH.touch()
                    removed = state.cleanup(
                        datetime.now(ZoneInfo("UTC"))
                        - timedelta(days=config.state_ttl_days)
                    )
                    if removed:
                        logger.info(f"Removed {removed} expired alert-state records")
                sweep_status = (
                    "success"
                    if completed and sweep_result.has_fresh_data
                    else "degraded"
                    if completed
                    else "failed"
                )
                state.record_sweep(
                    cadence,
                    started_at,
                    datetime.now(ZoneInfo("UTC")),
                    sweep_status,
                    sweep_result.valid_results,
                    sweep_result.error_results,
                    sweep_result.offers,
                    duration,
                )
                logger.info(
                    f"Finished {cadence} tee time check in {duration:.1f}s"
                )
                metric(
                    logger,
                    f"sweep_{sweep_status}",
                    cadence=cadence,
                    completed=completed,
                    fresh=sweep_result.has_fresh_data,
                    valid_results=sweep_result.valid_results,
                    error_results=sweep_result.error_results,
                    duration_seconds=duration,
                )

    scheduler.add_job(
        run_check,
        IntervalTrigger(seconds=aggressive_interval),
        kwargs={"cadence": "aggressive"},
        id="aggressive_check",
        name="Aggressive tee time check (around drop time)",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=max(aggressive_interval, 15),
    )

    scheduler.add_job(
        run_check,
        IntervalTrigger(minutes=background_interval),
        kwargs={"cadence": "background"},
        id="background_check",
        name="Background tee time check",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=max(background_interval * 60, 60),
    )

    course_names = [c.get("name", "?") for c in config.get("courses", [])]
    logger.info(
        f"Scheduler started: aggressive every {aggressive_interval}s, "
        f"background every {background_interval}m. "
        f"Courses: {', '.join(course_names)}"
    )

    return scheduler
