from __future__ import annotations

import asyncio
import os
from dataclasses import asdict, dataclass
from datetime import date
from enum import Enum
from urllib.parse import urlsplit
from uuid import uuid4

from config_model import CourseConfig
from cps_scraper import (
    _get_authenticated_context,
    _get_browser,
    _login,
    _reset_browser,
)

SAFE_RESPONSE_KEYS = {
    "success",
    "isSuccess",
    "isRegistered",
    "isFoundUser",
    "isPasswordRequired",
    "requiresPassword",
    "status",
    "statusCode",
    "message",
    "error",
    "errorMessage",
}


class AuthState(str, Enum):
    AUTHENTICATED = "authenticated"
    INVALID_CREDENTIALS = "invalid_credentials"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class AuthDiagnostic:
    state: AuthState
    token_status: int | None = None
    access_token_present: bool = False
    refresh_token_present: bool = False
    expires_in: int | None = None
    oauth_error: str | None = None
    oauth_error_description: str | None = None


def _safe_url(url: str) -> str:
    parsed = urlsplit(url)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"


def _sanitize_text(text: str) -> str:
    sanitized = text
    for value in (os.getenv("CPS_EMAIL", ""), os.getenv("CPS_PASSWORD", "")):
        if value:
            sanitized = sanitized.replace(value, "[REDACTED]")
    return sanitized[:500]


async def _probe_password_grant(context, username: str | None = None) -> AuthDiagnostic:
    response = await context.request.post(
        "https://redhawkridge.cps.golf/identityapi/connect/token",
        form={
            "grant_type": "password",
            "client_id": "js1",
            "client_secret": "v4secret",
            "username": username or os.getenv("CPS_EMAIL", ""),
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
    access_token_present = isinstance(payload.get("access_token"), str)
    error = payload.get("error") if isinstance(payload.get("error"), str) else None
    description = (
        _sanitize_text(payload["error_description"])
        if isinstance(payload.get("error_description"), str)
        else None
    )
    if access_token_present:
        state = AuthState.AUTHENTICATED
    elif response.status in {400, 401} and error in {"invalid_grant", "invalid_client"}:
        state = AuthState.INVALID_CREDENTIALS
    else:
        state = AuthState.UNKNOWN
    return AuthDiagnostic(
        state=state,
        token_status=response.status,
        access_token_present=access_token_present,
        refresh_token_present=isinstance(payload.get("refresh_token"), str),
        expires_in=(
            payload.get("expires_in")
            if isinstance(payload.get("expires_in"), int)
            else None
        ),
        oauth_error=error,
        oauth_error_description=description,
    )


async def _page_summary(page) -> dict:
    controls = await page.locator(
        "button, input, [role=alert], [aria-label]"
    ).evaluate_all(
        "els => els.slice(0, 80).map(e => ({"
        "tag:e.tagName.toLowerCase(),"
        "type:e.getAttribute('type') || '',"
        "label:e.getAttribute('aria-label') || e.getAttribute('placeholder') || '',"
        "text:(e.innerText || '').trim().slice(0,120)"
        "}))"
    )
    return {
        "url": _safe_url(page.url),
        "title": await page.title(),
        "controls": [
            {key: _sanitize_text(str(value)) for key, value in item.items()}
            for item in controls
        ],
    }


async def diagnose_cps(target_date: date, course: CourseConfig) -> dict:
    browser = await _get_browser()
    context = await browser.new_context(viewport={"width": 1280, "height": 720})
    page = await context.new_page()
    responses: list[dict] = []
    capture_tasks: list[asyncio.Task] = []
    browser_errors: list[str] = []

    verify_responses: list[dict] = []
    verify_schemas: list[dict] = []
    verified_identity: str | None = None

    async def capture_verify_response(response) -> None:
        nonlocal verified_identity
        try:
            payload = await response.json()
        except Exception:
            return
        if not isinstance(payload, dict):
            return
        if isinstance(payload.get("email"), str):
            verified_identity = payload["email"]
        verify_schemas.append({
            key: (
                {nested: type(nested_value).__name__ for nested, nested_value in value.items()}
                if isinstance(value, dict)
                else type(value).__name__
            )
            for key, value in payload.items()
        })
        safe = {}
        for key, value in payload.items():
            if key not in SAFE_RESPONSE_KEYS:
                continue
            if isinstance(value, bool) or isinstance(value, (int, float)):
                safe[key] = value
            elif isinstance(value, str):
                safe[key] = _sanitize_text(value)
        verify_responses.append(safe)

    def record_response(response) -> None:
        if "redhawkridge.cps.golf" not in response.url:
            return
        responses.append({
            "url": _safe_url(response.url),
            "status": response.status,
            "content_type": response.headers.get("content-type", "").split(";", 1)[0],
            "location": (
                _safe_url(response.headers["location"])
                if response.headers.get("location", "").startswith(("http://", "https://"))
                else response.headers.get("location", "").split("?", 1)[0]
            ),
        })
        if response.url.rstrip("/").endswith("/VerifyUser"):
            capture_tasks.append(asyncio.create_task(capture_verify_response(response)))

    page.on("response", record_response)
    page.on(
        "pageerror",
        lambda error: browser_errors.append(_sanitize_text(str(error))),
    )
    page.on(
        "console",
        lambda message: (
            browser_errors.append(_sanitize_text(message.text))
            if message.type == "error" else None
        ),
    )
    report = {
        "course": course.name,
        "target_date": target_date.isoformat(),
        "responses": responses,
        "verify_user": verify_responses,
        "verify_schema": verify_schemas,
        "browser_errors": browser_errors,
    }
    try:
        await _login(page, course)
        report["login"] = "authenticated"
        await page.goto(course.url, wait_until="domcontentloaded", timeout=30000)
    except Exception as exc:
        report["login"] = "failed"
        report["error"] = {
            "type": type(exc).__name__,
            "message": _sanitize_text(str(exc)),
        }
        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
        report["verify_identity_differs"] = bool(
            verified_identity
            and verified_identity != os.getenv("CPS_EMAIL", "")
        )
        report["auth_diagnostic"] = asdict(
            await _probe_password_grant(context, verified_identity)
        )
    finally:
        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
        report["page"] = await _page_summary(page)
        await context.close()
        await _reset_browser()
    return report


async def diagnose_authenticated_cps(
    target_date: date,
    course: CourseConfig,
) -> dict:
    context = await _get_authenticated_context()
    page = await context.new_page()
    responses: list[dict] = []
    capture_tasks: list[asyncio.Task] = []
    response_schemas: list[dict] = []
    direct_probes: list[dict] = []
    request_contracts: list[dict] = []
    startup_options: list[dict] = []
    api_headers: dict[str, str] = {}

    async def capture_schema(response) -> None:
        if "application/json" not in response.headers.get("content-type", ""):
            return
        try:
            payload = await response.json()
        except Exception:
            return
        if isinstance(payload, dict):
            response_schemas.append({
                "url": _safe_url(response.url),
                "keys": sorted(payload.keys())[:80],
            })
            if "/GetAllOptions/" in response.url:
                courses = payload.get("courseOptions")
                reservation_options = payload.get("reservationOptions")
                startup_options.append({
                    "course_option_item_keys": (
                        sorted(courses[0].keys())[:80]
                        if isinstance(courses, list)
                        and courses
                        and isinstance(courses[0], dict)
                        else []
                    ),
                    "course_options": [
                        {
                            key: value
                            for key, value in item.items()
                            if key in {
                                "courseId",
                                "courseName",
                                "isDefaultSelected",
                            }
                            and isinstance(value, (str, int, bool))
                        }
                        for item in courses
                        if isinstance(item, dict)
                    ] if isinstance(courses, list) else [],
                    "reservation_defaults": {
                        key: value
                        for key, value in reservation_options.items()
                        if key in {
                            "defaultHoleSelection",
                            "defaultSearchTime",
                            "defaultSelectedPlayers",
                            "enableAnyHoleSelection",
                            "isUseCapacityPricing",
                        }
                        and isinstance(value, (str, int, bool))
                    } if isinstance(reservation_options, dict) else {},
                })
        elif isinstance(payload, list):
            first = payload[0] if payload else None
            response_schemas.append({
                "url": _safe_url(response.url),
                "type": "list",
                "length": len(payload),
                "item_keys": sorted(first.keys())[:80] if isinstance(first, dict) else [],
            })

    def record_response(response) -> None:
        if "redhawkridge.cps.golf" not in response.url:
            return
        responses.append({
            "url": _safe_url(response.url),
            "status": response.status,
            "content_type": response.headers.get("content-type", "").split(";", 1)[0],
        })
        request_headers = response.request.headers
        if "/GetAllOptions/" in response.url:
            api_headers.update(request_headers)
        authorization = request_headers.get("authorization", "")
        request_contracts.append({
            "url": _safe_url(response.url),
            "method": response.request.method,
            "header_names": sorted(request_headers.keys()),
            "authorization_scheme": (
                authorization.split(" ", 1)[0] if authorization else None
            ),
        })
        if "application/json" in response.headers.get("content-type", ""):
            capture_tasks.append(asyncio.create_task(capture_schema(response)))

    page.on("response", record_response)
    try:
        await page.goto(course.url, wait_until="networkidle", timeout=30000)
        await page.wait_for_timeout(3000)
        transaction_id = str(uuid4())
        registration_response = await context.request.post(
            "https://redhawkridge.cps.golf/onlineres/onlineapi/api/v1/"
            "onlinereservation/RegisterTransactionId",
            headers=api_headers,
            data={"transactionId": transaction_id},
        )
        direct_probes.append({
            "url": _safe_url(registration_response.url),
            "status": registration_response.status,
            "content_type": registration_response.headers.get(
                "content-type", ""
            ).split(";", 1)[0],
        })
        tee_times_response = await context.request.get(
            "https://redhawkridge.cps.golf/onlineres/onlineapi/api/v1/"
            "onlinereservation/TeeTimes",
            headers=api_headers,
            params={
                "searchDate": target_date.strftime("%a %b %d %Y"),
                "holes": "18",
                "numberOfPlayer": "4",
                "courseIds": "1",
                "searchTimeType": "0",
                "classCode": "R",
                "defaultOnlineRate": "N",
                "isUseCapacityPricing": "false",
                "memberStoreId": "1",
                "searchType": "1",
                "transactionId": transaction_id,
            },
        )
        tee_times_probe = {
            "url": _safe_url(tee_times_response.url),
            "status": tee_times_response.status,
            "content_type": tee_times_response.headers.get("content-type", "").split(
                ";", 1
            )[0],
        }
        try:
            tee_times_payload = await tee_times_response.json()
        except Exception:
            tee_times_payload = None
        if isinstance(tee_times_payload, dict):
            tee_times_probe["keys"] = sorted(tee_times_payload.keys())[:80]
            if isinstance(tee_times_payload.get("error"), str):
                tee_times_probe["error"] = _sanitize_text(tee_times_payload["error"])
            content = tee_times_payload.get("content")
            if isinstance(content, list):
                tee_times_probe["content_length"] = len(content)
                if content and isinstance(content[0], dict):
                    tee_times_probe["item_keys"] = sorted(content[0].keys())[:120]
                    first_item = content[0]
                    tee_times_probe["item_summary"] = {
                        key: value
                        for key, value in first_item.items()
                        if key in {
                            "availableParticipantNo",
                            "courseId",
                            "courseName",
                            "defaultHoles",
                            "holes",
                            "maxPlayer",
                            "minPlayer",
                            "playersDisplay",
                            "startTime",
                            "startingTee",
                            "teeSheetId",
                        }
                        and isinstance(value, (str, int, float, bool))
                    }
                    prices = first_item.get("shItemPrices")
                    if isinstance(prices, list):
                        tee_times_probe["price_item_keys"] = (
                            sorted(prices[0].keys())[:120]
                            if prices and isinstance(prices[0], dict)
                            else []
                        )
                        tee_times_probe["price_summaries"] = [
                            {
                                key: value
                                for key, value in price.items()
                                if isinstance(value, (str, int, float, bool))
                            }
                            for price in prices[:5]
                            if isinstance(price, dict)
                        ]
        direct_probes.append(tee_times_probe)
        storage_keys = await page.evaluate(
            """() => ({
              local: Object.keys(window.localStorage).sort(),
              session: Object.keys(window.sessionStorage).sort(),
            })"""
        )
        if capture_tasks:
            await asyncio.gather(*capture_tasks, return_exceptions=True)
        return {
            "course": course.name,
            "target_date": target_date.isoformat(),
            "page": await _page_summary(page),
            "responses": responses,
            "response_schemas": response_schemas,
            "direct_probes": direct_probes,
            "request_contracts": request_contracts,
            "storage_keys": storage_keys,
            "startup_options": startup_options,
        }
    finally:
        await page.close()