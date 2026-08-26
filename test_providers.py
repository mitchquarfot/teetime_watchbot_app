import unittest
from datetime import date
from unittest.mock import AsyncMock, patch

import httpx

from config_model import CourseConfig
from membersports_scraper import fetch_membersports_tee_times
from provider_http import ProviderContractError, request_with_retry
from providers import ProviderStatus, fetch_course
from scraper import fetch_tee_times


class ProviderHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_retry_after_429_then_success(self):
        request = httpx.Request("GET", "https://provider")
        responses = [
            httpx.Response(429, request=request, headers={"Retry-After": "0"}),
            httpx.Response(200, request=request, json=[]),
        ]
        client = AsyncMock()
        client.request = AsyncMock(side_effect=responses)
        response = await request_with_retry(client, "GET", "https://provider")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(client.request.await_count, 2)


class TeeItUpContractTests(unittest.IsolatedAsyncioTestCase):
    def course(self):
        return CourseConfig(
            name="Test",
            type="teeitup",
            url="https://test",
            alias="test",
            facility_id=1,
            course_id="course",
        )

    async def test_valid_fixture_parses(self):
        fixture = [{"teetimes": [{
            "courseId": "course",
            "teetime": "2026-08-15T13:30:00Z",
            "rates": [{
                "_id": 10,
                "name": "Walking",
                "holes": 18,
                "allowedPlayers": [1, 2],
                "greenFeeWalking": 5000,
                "dueOnlineWalking": 0,
            }],
        }]}]
        response = httpx.Response(200, request=httpx.Request("GET", "https://test"), json=fixture)
        with patch("scraper.request_with_retry", AsyncMock(return_value=response)):
            offers = await fetch_tee_times(date(2026, 8, 15), self.course())
        self.assertEqual(len(offers), 1)
        self.assertEqual(offers[0].rates[0].green_fee_cents, 5000)

    async def test_malformed_fixture_is_invalid_response(self):
        response = httpx.Response(
            200,
            request=httpx.Request("GET", "https://test"),
            json=[{"unexpected": []}],
        )
        with patch("scraper.request_with_retry", AsyncMock(return_value=response)):
            result = await fetch_course(date(2026, 8, 15), self.course())
        self.assertEqual(result.status, ProviderStatus.INVALID_RESPONSE)


class MemberSportsContractTests(unittest.IsolatedAsyncioTestCase):
    def course(self):
        return CourseConfig(
            name="Test",
            type="membersports",
            url="https://test",
            club_id=1,
            course_id=2,
        )

    async def test_valid_fixture_parses_capacity(self):
        fixture = [{
            "teeTime": 450,
            "items": [{
                "golfCourseId": 2,
                "playerCount": 1,
                "maximumNumberOfPlayers": 4,
                "minimumNumberOfPlayers": 1,
                "price": 55.0,
                "holesRequirementTypeId": 2,
                "teeTimeId": 9,
            }],
        }]
        response = httpx.Response(200, request=httpx.Request("POST", "https://test"), json=fixture)
        with patch(
            "membersports_scraper.request_with_retry",
            AsyncMock(return_value=response),
        ):
            offers = await fetch_membersports_tee_times(
                date(2026, 8, 15), self.course()
            )
        self.assertEqual(offers[0].rates[0].allowed_players, [1, 2, 3])

    async def test_missing_price_fails_contract(self):
        fixture = [{"teeTime": 450, "items": [{
            "golfCourseId": 2,
            "playerCount": 1,
        }]}]
        response = httpx.Response(200, request=httpx.Request("POST", "https://test"), json=fixture)
        with patch(
            "membersports_scraper.request_with_retry",
            AsyncMock(return_value=response),
        ):
            with self.assertRaises(ProviderContractError):
                await fetch_membersports_tee_times(
                    date(2026, 8, 15), self.course()
                )


if __name__ == "__main__":
    unittest.main()