import unittest
from datetime import date
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

import cps_scraper
from config_model import CourseConfig
from provider_http import ProviderContractError


class FakeLocator:
    def __init__(self, remaining):
        self.remaining = remaining
        self.first = self
        self.click = AsyncMock(side_effect=self._click)

    async def count(self):
        return 1 if self.remaining > 0 else 0

    async def _click(self, **kwargs):
        self.remaining -= 1


class FakePage:
    def __init__(self, remaining):
        self.locator = FakeLocator(remaining)
        self.wait_for_timeout = AsyncMock()

    def get_by_role(self, *args, **kwargs):
        return self.locator


class PlaywrightLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        cps_scraper._browser = None
        cps_scraper._playwright = None
        cps_scraper._authenticated_context = None
        cps_scraper._authentication_expires_at = 0.0
        cps_scraper._api_session = None

    async def test_reset_browser_closes_browser_and_playwright(self):
        browser = type("Browser", (), {"close": AsyncMock()})()
        playwright = type("Playwright", (), {"stop": AsyncMock()})()
        cps_scraper._browser = browser
        cps_scraper._playwright = playwright

        await cps_scraper._reset_browser()

        browser.close.assert_awaited_once()
        playwright.stop.assert_awaited_once()
        self.assertIsNone(cps_scraper._browser)
        self.assertIsNone(cps_scraper._playwright)
        self.assertIsNone(cps_scraper._api_session)

    async def test_expand_all_stops_when_button_disappears(self):
        page = FakePage(remaining=2)

        await cps_scraper._expand_all(page, max_clicks=5)

        self.assertEqual(page.locator.click.await_count, 2)

    async def test_expand_all_honors_click_limit(self):
        page = FakePage(remaining=10)

        await cps_scraper._expand_all(page, max_clicks=3)

        self.assertEqual(page.locator.click.await_count, 3)


class CpsApiContractTests(unittest.TestCase):
    def setUp(self):
        self.course = CourseConfig(
            name="Red Hawk Ridge",
            type="cps",
            url="https://redhawkridge.cps.golf/onlineresweb/search-teetime",
        )

    def test_parses_valid_tee_time_contract(self):
        payload = {
            "content": [{
                "teeSheetId": 119127,
                "startTime": "2026-08-16T17:50:00",
                "startingTee": 1,
                "courseId": 1,
                "courseName": "Red Hawk Ridge",
                "holes": 18,
                "minPlayer": 1,
                "maxPlayer": 4,
                "shItemPrices": [{
                    "shItemCode": "GreenFee18",
                    "itemDesc": "Non Res Peak WE Twilight",
                    "displayPrice": 68.0,
                }],
            }],
        }

        tee_times = cps_scraper._parse_api_tee_times(
            payload,
            self.course,
            date(2026, 8, 16),
        )

        self.assertEqual(len(tee_times), 1)
        tee_time = tee_times[0]
        self.assertEqual(tee_time.course_id, "1")
        self.assertEqual(tee_time.teetime_local.hour, 17)
        self.assertEqual(tee_time.teetime_local.tzinfo, ZoneInfo("America/Denver"))
        self.assertEqual(tee_time.rates[0].green_fee_cents, 6800)
        self.assertEqual(tee_time.rates[0].allowed_players, [1, 2, 3, 4])

    def test_rejects_malformed_contract(self):
        with self.assertRaises(ProviderContractError):
            cps_scraper._parse_api_tee_times(
                {"content": [{"courseId": 1}]},
                self.course,
                date(2026, 8, 16),
            )

    def test_message_contract_is_empty_availability(self):
        payload = {
            "content": {
                "messageKey": "noTeetimesAvailable",
                "messageDetail": "No tee times available",
                "messageType": "info",
            },
        }

        tee_times = cps_scraper._parse_api_tee_times(
            payload,
            self.course,
            date(2026, 8, 16),
        )

        self.assertEqual(tee_times, [])

    def test_auth_result_repr_does_not_include_token(self):
        result = cps_scraper.CpsAuthResult(
            cps_scraper.CpsAuthState.AUTHENTICATED,
            expires_in=3600,
            access_token="secret-token",
        )

        self.assertNotIn("secret-token", repr(result))


class CpsAuthenticationTests(unittest.IsolatedAsyncioTestCase):
    async def test_classifies_successful_token_response(self):
        response = MagicMock(status=200, ok=True)
        response.json = AsyncMock(return_value={
            "access_token": "secret-token",
            "expires_in": 3600,
        })
        context = MagicMock()
        context.request.post = AsyncMock(return_value=response)

        result = await cps_scraper._request_password_token(context)

        self.assertEqual(result.state, cps_scraper.CpsAuthState.AUTHENTICATED)
        self.assertEqual(result.expires_in, 3600)
        self.assertEqual(result.access_token, "secret-token")

    async def test_classifies_invalid_credentials(self):
        response = MagicMock(status=400, ok=False)
        response.json = AsyncMock(return_value={
            "error": "invalid_grant",
            "error_description": "invalid_username_or_password",
        })
        context = MagicMock()
        context.request.post = AsyncMock(return_value=response)

        result = await cps_scraper._request_password_token(context)

        self.assertEqual(result.state, cps_scraper.CpsAuthState.INVALID_CREDENTIALS)
        self.assertIsNone(result.access_token)
        self.assertEqual(result.error, "invalid_username_or_password")


class CpsSessionReuseTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        cps_scraper._api_session = None

    async def test_reuses_cached_api_session(self):
        session = MagicMock(expires_at=9999999999)
        cps_scraper._api_session = session

        with patch.object(cps_scraper, "_get_authenticated_context", AsyncMock()) as get:
            result = await cps_scraper._get_api_session(AsyncMock())

        self.assertIs(result, session)
        get.assert_not_awaited()

    async def test_expired_api_session_is_reset(self):
        cps_scraper._api_session = MagicMock(expires_at=0)

        with (
            patch.object(cps_scraper, "_reset_browser", AsyncMock()) as reset,
            patch.object(
                cps_scraper,
                "_get_authenticated_context",
                AsyncMock(side_effect=RuntimeError("stop after reset")),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "stop after reset"):
                await cps_scraper._get_api_session(AsyncMock())

        reset.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()