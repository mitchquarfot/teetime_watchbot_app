from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Optional
from uuid import uuid4
from zoneinfo import ZoneInfo

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from config_model import CourseConfig
from models import Rate, TeeTime
from provider_http import ProviderContractError

logger = logging.getLogger(__name__)

_browser: Optional[Browser] = None
_playwright: Optional[Playwright] = None
_authenticated_context: Optional[BrowserContext] = None
_authentication_expires_at: float = 0.0
_api_session: Optional[CpsApiSession] = None
_browser_lock = asyncio.Lock()


class CpsAuthState(str, Enum):
    AUTHENTICATED = "authenticated"
    INVALID_CREDENTIALS = "invalid_credentials"
    ERROR = "error"


@dataclass(frozen=True)
class CpsAuthResult:
    state: CpsAuthState
    expires_in: int = 0
    access_token: str | None = field(default=None, repr=False)
    error: str | None = None


@dataclass(frozen=True)
class CpsApiSession:
    context: BrowserContext
    headers: dict[str, str] = field(repr=False)
    transaction_id: str = field(repr=False)
    course_ids: tuple[int, ...]
    holes: int
    players: int
    expires_at: float


async def _request_password_token(context: BrowserContext) -> CpsAuthResult:
    response = await context.request.post(
        "https://redhawkridge.cps.golf/identityapi/connect/token",
        form={
            "grant_type": "password",
            "client_id": "js1",
            "client_secret": "v4secret",
            "username": os.getenv("CPS_EMAIL", ""),
            "password": os.getenv("CPS_PASSWORD", ""),
            "scope": (
                "openid profile onlinereservation sale inventory sh customer "
                "email recommend references"
            ),
        },
    )
    try:
        payload = await response.json()
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    token = payload.get("access_token")
    if response.ok and isinstance(token, str):
        expires_in = payload.get("expires_in", 3600)
        return CpsAuthResult(
            CpsAuthState.AUTHENTICATED,
            int(expires_in) if isinstance(expires_in, int) else 3600,
            token,
        )
    error = payload.get("error_description") or payload.get("error") or "authentication failed"
    state = (
        CpsAuthState.INVALID_CREDENTIALS
        if response.status in {400, 401}
        else CpsAuthState.ERROR
    )
    return CpsAuthResult(state, error=str(error))


async def _install_auth_storage(
    context: BrowserContext,
    auth: CpsAuthResult,
) -> None:
    assert auth.access_token
    expires_at = int((datetime.now().timestamp() + auth.expires_in) * 1000)
    values = {
        "token": auth.access_token,
        "expiresAt": expires_at,
        "scope": (
            "openid profile onlinereservation sale inventory sh customer "
            "email recommend references"
        ),
    }
    script = """
    (() => {
      const { token, expiresAt, scope } = VALUES;
      for (const storage of [window.localStorage, window.sessionStorage]) {
        storage.setItem('access_token', token);
        storage.setItem('expires_at', String(expiresAt));
        storage.setItem('granted_scopes', scope);
      }
    })()
    """.replace("VALUES", json.dumps(values))
    await context.add_init_script(script=script)


async def _get_authenticated_context() -> BrowserContext:
    global _authenticated_context, _authentication_expires_at
    now = datetime.now().timestamp()
    if (
        _authenticated_context is not None
        and now < _authentication_expires_at - 60
    ):
        return _authenticated_context
    if _authenticated_context is not None:
        await _authenticated_context.close()
    browser = await _get_browser()
    context = await browser.new_context(viewport={"width": 1280, "height": 720})
    auth = await _request_password_token(context)
    if auth.state != CpsAuthState.AUTHENTICATED:
        await context.close()
        raise RuntimeError(f"CPS authentication failed: {auth.error or auth.state.value}")
    await context.set_extra_http_headers({
        "Authorization": f"Bearer {auth.access_token}",
    })
    await _install_auth_storage(context, auth)
    _authenticated_context = context
    _authentication_expires_at = now + auth.expires_in
    return context


async def _get_api_session(course: CourseConfig) -> CpsApiSession:
    global _api_session
    now = datetime.now().timestamp()
    if _api_session is not None and now < _api_session.expires_at - 60:
        return _api_session
    if _api_session is not None:
        await _reset_browser()

    context = await _get_authenticated_context()
    page = await context.new_page()
    try:
        async with (
            page.expect_response(
                lambda response: "/GetAllOptions/" in response.url,
                timeout=30000,
            ) as options_response_info,
            page.expect_response(
                lambda response: "/myconnect/token/short" in response.url,
                timeout=30000,
            ) as short_token_response_info,
        ):
            await page.goto(course.url, wait_until="domcontentloaded", timeout=30000)
        options_response = await options_response_info.value
        short_token_response = await short_token_response_info.value
        short_token_payload = await short_token_response.json()
        if not isinstance(short_token_payload, dict):
            raise ProviderContractError("CPS short-token response must be an object")
        short_token_lifetime = short_token_payload.get("expires_in")
        if not isinstance(short_token_lifetime, int) or short_token_lifetime <= 60:
            raise ProviderContractError("CPS short-token response has invalid expiry")
        options_payload = await options_response.json()
        if not isinstance(options_payload, dict):
            raise ProviderContractError("CPS options response must be an object")
        course_options = options_payload.get("courseOptions")
        if not isinstance(course_options, list) or not course_options:
            raise ProviderContractError("CPS options response has no course options")
        course_ids = tuple(
            int(item["courseId"])
            for item in course_options
            if isinstance(item, dict) and isinstance(item.get("courseId"), int)
        )
        if not course_ids:
            raise ProviderContractError("CPS options response has no valid course IDs")
        reservation_options = options_payload.get("reservationOptions")
        if not isinstance(reservation_options, dict):
            raise ProviderContractError("CPS options response has no reservation defaults")
        holes = reservation_options.get("defaultHoleSelection", 18)
        players = reservation_options.get("defaultSelectedPlayers", 4)
        if not isinstance(holes, int) or holes not in {9, 18}:
            holes = 18
        if not isinstance(players, int) or players < 1:
            players = 4

        headers = {
            key: value
            for key, value in options_response.request.headers.items()
            if key == "authorization" or key == "client-id" or key.startswith("x-")
        }
        if "authorization" not in headers:
            raise ProviderContractError("CPS options request has no authorization header")
        transaction_id = str(uuid4())
        registration = await context.request.post(
            _cps_api_url("RegisterTransactionId"),
            headers=headers,
            data={"transactionId": transaction_id},
        )
        if not registration.ok:
            raise RuntimeError(
                f"CPS transaction registration failed with HTTP {registration.status}"
            )
        _api_session = CpsApiSession(
            context=context,
            headers=headers,
            transaction_id=transaction_id,
            course_ids=course_ids,
            holes=holes,
            players=players,
            expires_at=min(
                _authentication_expires_at,
                now + short_token_lifetime,
            ),
        )
        return _api_session
    finally:
        await page.close()


def _cps_api_url(path: str) -> str:
    return (
        "https://redhawkridge.cps.golf/onlineres/onlineapi/api/v1/"
        f"onlinereservation/{path}"
    )


async def _get_browser() -> Browser:
    global _browser, _playwright
    if _browser is None or not _browser.is_connected():
        await _reset_browser()
        _playwright = await async_playwright().start()
        _browser = await _playwright.chromium.launch(
            headless=True,
            args=["--no-sandbox"],
        )
    return _browser


async def _reset_browser() -> None:
    global _api_session, _authenticated_context, _authentication_expires_at
    global _browser, _playwright
    context = _authenticated_context
    browser, playwright = _browser, _playwright
    _authenticated_context = None
    _authentication_expires_at = 0.0
    _api_session = None
    _browser = None
    _playwright = None
    if context is not None:
        try:
            await asyncio.wait_for(context.close(), timeout=5)
        except Exception as exc:
            logger.warning(f"CPS: authenticated context close failed: {exc}")
    if browser is not None:
        try:
            await asyncio.wait_for(browser.close(), timeout=5)
        except Exception as exc:
            logger.warning(f"CPS: browser close failed: {exc}")
    if playwright is not None:
        try:
            await asyncio.wait_for(playwright.stop(), timeout=5)
        except Exception as exc:
            logger.warning(f"CPS: Playwright stop failed: {exc}")


def _parse_time_24(text: str) -> Optional[str]:
    m = re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)", text, re.IGNORECASE)
    if not m:
        return None
    h, mi, period = int(m.group(1)), int(m.group(2)), m.group(3).upper()
    if period == "PM" and h != 12:
        h += 12
    if period == "AM" and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}"


def _parse_player_range(text: str) -> list[int]:
    text = text.strip()
    m = re.search(r"(\d+)\s*-\s*(\d+)", text)
    if m:
        return list(range(int(m.group(1)), int(m.group(2)) + 1))
    m = re.match(r"(\d+)\s+or\s+(\d+)", text, re.IGNORECASE)
    if m:
        return [int(m.group(1)), int(m.group(2))]
    m = re.match(r"(\d+)", text)
    if m:
        return [int(m.group(1))]
    return []


async def _login(page: Page, course: CourseConfig) -> None:
    email = course.get("cps_email") or os.getenv("CPS_EMAIL", "")
    password = course.get("cps_password") or os.getenv("CPS_PASSWORD", "")

    if not email or not password:
        raise ValueError(
            "CPS credentials required. Set cps_email/cps_password in config "
            "or CPS_EMAIL/CPS_PASSWORD env vars."
        )

    base_url = course["url"].replace("/search-teetime", "").rstrip("/")
    logger.info(f"CPS: navigating to {base_url}...")
    await page.goto(base_url, wait_until="networkidle", timeout=30000)

    sign_in_btn = page.get_by_role("button", name="Sign In", exact=True)
    if await sign_in_btn.count() > 0:
        await sign_in_btn.click()
        await page.wait_for_timeout(1000)

    email_field = page.get_by_placeholder(re.compile("email", re.IGNORECASE))
    await email_field.wait_for(state="visible", timeout=10000)
    await email_field.fill(email)
    await page.wait_for_timeout(500)

    try:
        async with page.expect_response(
            lambda response: "VerifyUser" in response.url,
            timeout=10000,
        ):
            await page.get_by_role(
                "button",
                name=re.compile("next", re.IGNORECASE),
            ).click()
    except PlaywrightTimeoutError:
        logger.warning("CPS: VerifyUser response was not observed; inspecting login state")
    await page.wait_for_timeout(2000)

    password_field = page.get_by_placeholder(re.compile("password", re.IGNORECASE))
    await password_field.wait_for(state="visible", timeout=15000)
    await password_field.fill(password)

    await page.get_by_role("button", name="SIGN IN", exact=True).click()

    await page.wait_for_load_state("networkidle", timeout=15000)
    await page.wait_for_timeout(3000)

    authenticated = page.get_by_role(
        "button",
        name=re.compile("sign out|log out", re.IGNORECASE),
    )
    if await authenticated.count() == 0 and "login" in page.url.lower():
        raise RuntimeError("CPS authentication did not reach an authenticated page")

    logger.info("CPS: logged in successfully")


async def _navigate_to_date(page: Page, target_date: date) -> None:
    target_label = target_date.strftime("%B %-d, %Y")
    target_month = target_date.strftime("%B")

    header = page.locator("text=/[A-Z][a-z]+ \\d{4}/").first
    header_text = await header.text_content() if await header.count() > 0 else ""
    for _ in range(12):
        if not header_text or target_month in header_text:
            break
        next_btn = page.locator(
            "button[aria-label='Next month'], .mat-calendar-next-button"
        )
        if await next_btn.count() > 0:
            await next_btn.click()
            await page.wait_for_timeout(1000)
            header_text = await header.text_content() if await header.count() > 0 else ""
        else:
            break

    day_cell = page.locator(
        f'[aria-label="{target_label}"], [data-date="{target_date.isoformat()}"]'
    ).first
    if await day_cell.count() == 0:
        raise RuntimeError(f"CPS calendar does not expose requested date {target_date}")
    await day_cell.click()

    await page.wait_for_load_state("networkidle", timeout=15000)
    await page.wait_for_timeout(3000)


async def _expand_all(page: Page, max_clicks: int = 20) -> None:
    for _ in range(max_clicks):
        show_more = page.get_by_role("button", name=re.compile("show more", re.IGNORECASE))
        if await show_more.count() == 0:
            return
        await show_more.first.click(timeout=5000)
        await page.wait_for_timeout(1000)
    logger.warning(f"CPS: stopped expanding results after {max_clicks} clicks")


async def _parse_tee_times(
    page: Page,
    course: CourseConfig,
    target_date: date,
) -> list[TeeTime]:
    teetimes: list[TeeTime] = []
    course_name = course.get("name", "")
    local_timezone = ZoneInfo(course.get("timezone", "America/Denver"))
    utc = ZoneInfo("UTC")

    buttons = await page.get_by_role("button").all()
    candidate_buttons = 0
    for button in buttons:
        text = await button.text_content()
        if not text:
            continue
        text = re.sub(r"\s+", " ", text).strip()
        if re.search(r"\d{1,2}:\d{2}\s*[AP]M", text, re.IGNORECASE):
            candidate_buttons += 1

        m = re.match(
            r"^(\d{1,2}:\d{2}\s*[AP]M)(.+?)\s+(9 or 18|9|18)\s+HOLES?"
            r"\s*\|\s*(.+?GOLFERS?)\s+\$(\d+\.\d{2})",
            text,
            re.IGNORECASE,
        )
        if not m:
            continue

        time_str = m.group(1)
        holes_str = m.group(3)
        players_str = m.group(4)
        price_str = m.group(5)

        time24 = _parse_time_24(time_str)
        if not time24:
            continue

        h, mi = map(int, time24.split(":"))
        local_dt = datetime(
            target_date.year, target_date.month, target_date.day, h, mi,
            tzinfo=local_timezone,
        )
        utc_dt = local_dt.astimezone(utc)

        if "9 or 18" in holes_str:
            hole_values = [9, 18]
        else:
            hole_values = [int(holes_str)]

        player_text = players_str.replace("GOLFERS", "").replace("GOLFER", "")
        player_counts = _parse_player_range(player_text)
        price_cents = int(float(price_str) * 100)

        rates = []
        for hv in hole_values:
            rates.append(Rate(
                id=0,
                name=f"{hv} Holes",
                holes=hv,
                allowed_players=player_counts,
                green_fee_cents=price_cents,
                due_online_cents=0,
            ))

        teetimes.append(TeeTime(
            course_id="cps",
            teetime_utc=utc_dt,
            back_nine=False,
            rates=rates,
            course_name=course_name,
            timezone=course.get("timezone", "America/Denver"),
        ))

    if candidate_buttons and not teetimes:
        raise RuntimeError(
            f"CPS contract drift: {candidate_buttons} time-like buttons matched no offers"
        )
    return teetimes


def _price_cents(value: Any) -> int:
    try:
        return int(Decimal(str(value)) * 100)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ProviderContractError(f"CPS price is invalid: {value!r}") from exc


def _parse_api_tee_times(
    payload: Any,
    course: CourseConfig,
    target_date: date,
) -> list[TeeTime]:
    if not isinstance(payload, dict):
        raise ProviderContractError("CPS TeeTimes response must be an object")
    content = payload.get("content")
    if (
        isinstance(content, dict)
        and isinstance(content.get("messageKey"), str)
        and isinstance(content.get("messageDetail"), str)
    ):
        return []
    if not isinstance(content, list):
        raise ProviderContractError("CPS TeeTimes response content must be a list")

    local_timezone = ZoneInfo(course.timezone)
    utc = ZoneInfo("UTC")
    tee_times: list[TeeTime] = []
    for item in content:
        if not isinstance(item, dict):
            raise ProviderContractError("CPS TeeTimes item must be an object")
        start_time = item.get("startTime")
        course_id = item.get("courseId")
        holes = item.get("holes")
        minimum_player = item.get("minPlayer")
        maximum_player = item.get("maxPlayer")
        prices = item.get("shItemPrices")
        if not isinstance(start_time, str) or not isinstance(course_id, int):
            raise ProviderContractError("CPS TeeTimes item is missing time or course ID")
        if not isinstance(holes, int) or holes not in {9, 18}:
            raise ProviderContractError("CPS TeeTimes item has invalid holes")
        if not isinstance(minimum_player, int) or not isinstance(maximum_player, int):
            raise ProviderContractError("CPS TeeTimes item has invalid player bounds")
        if minimum_player < 1 or maximum_player < minimum_player:
            raise ProviderContractError("CPS TeeTimes item has inconsistent player bounds")
        if not isinstance(prices, list):
            raise ProviderContractError("CPS TeeTimes item has invalid prices")

        try:
            local_dt = datetime.fromisoformat(start_time)
        except ValueError as exc:
            raise ProviderContractError(
                f"CPS TeeTimes item has invalid startTime: {start_time!r}"
            ) from exc
        if local_dt.date() != target_date:
            raise ProviderContractError(
                f"CPS TeeTimes item date {local_dt.date()} does not match {target_date}"
            )
        if local_dt.tzinfo is None:
            local_dt = local_dt.replace(tzinfo=local_timezone)
        else:
            local_dt = local_dt.astimezone(local_timezone)

        rates = []
        for price in prices:
            if not isinstance(price, dict):
                continue
            item_code = price.get("shItemCode")
            if not isinstance(item_code, str) or "greenfee" not in item_code.lower():
                continue
            display_price = price.get("displayPrice", price.get("price"))
            rates.append(Rate(
                id=int(item.get("teeSheetId", 0)),
                name=str(price.get("itemDesc") or f"{holes} Holes"),
                holes=holes,
                allowed_players=list(range(minimum_player, maximum_player + 1)),
                green_fee_cents=_price_cents(display_price),
                due_online_cents=0,
            ))
        if not rates:
            continue
        tee_times.append(TeeTime(
            course_id=str(course_id),
            teetime_utc=local_dt.astimezone(utc),
            back_nine=int(item.get("startingTee", 1)) != 1,
            rates=rates,
            course_name=str(item.get("courseName") or course.name),
            timezone=course.timezone,
        ))
    tee_times.sort(key=lambda tee_time: tee_time.teetime_utc)
    return tee_times


async def _fetch_cps_api_tee_times(
    target_date: date,
    course: CourseConfig,
) -> list[TeeTime]:
    session = await _get_api_session(course)
    tee_times: list[TeeTime] = []
    for course_id in session.course_ids:
        response = await session.context.request.get(
            _cps_api_url("TeeTimes"),
            headers=session.headers,
            params={
                "searchDate": target_date.strftime("%a %b %d %Y"),
                "holes": str(session.holes),
                "numberOfPlayer": str(session.players),
                "courseIds": str(course_id),
                "searchTimeType": "0",
                "classCode": "R",
                "defaultOnlineRate": "N",
                "isUseCapacityPricing": "false",
                "memberStoreId": "1",
                "searchType": "1",
                "transactionId": session.transaction_id,
            },
        )
        if not response.ok:
            raise RuntimeError(f"CPS TeeTimes request failed with HTTP {response.status}")
        tee_times.extend(
            _parse_api_tee_times(await response.json(), course, target_date)
        )
    tee_times.sort(key=lambda tee_time: tee_time.teetime_utc)
    return tee_times


async def fetch_cps_tee_times(
    target_date: date,
    course: CourseConfig,
) -> list[TeeTime]:
    async with _browser_lock:
        try:
            return await _fetch_cps_api_tee_times(target_date, course)
        except asyncio.CancelledError:
            await _reset_browser()
            raise
        except Exception:
            await _reset_browser()
            raise
