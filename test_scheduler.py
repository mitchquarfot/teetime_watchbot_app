import asyncio
import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from alert_state import AlertState
from config_model import AppConfig, CourseConfig, SchedulerConfig
from models import Preferences
from scheduler import SweepResult, _in_aggressive_window, check_and_notify


class AggressiveWindowTests(unittest.TestCase):
    def setUp(self):
        self.config = {
            "drop_time": "00:00",
            "aggressive_window_minutes": 20,
        }
        self.timezone = ZoneInfo("America/Denver")

    def test_inside_window_before_midnight(self):
        now = datetime(2026, 8, 14, 23, 45, tzinfo=self.timezone)
        self.assertTrue(_in_aggressive_window(now, self.config))

    def test_inside_window_after_midnight(self):
        now = datetime(2026, 8, 15, 0, 15, tzinfo=self.timezone)
        self.assertTrue(_in_aggressive_window(now, self.config))

    def test_outside_window(self):
        now = datetime(2026, 8, 15, 12, 0, tzinfo=self.timezone)
        self.assertFalse(_in_aggressive_window(now, self.config))


class CourseTimeoutTests(unittest.IsolatedAsyncioTestCase):
    async def test_hung_course_fetch_times_out(self):
        prefs = Preferences(
            earliest=time(6, 30),
            latest=time(9, 30),
            preferred_time=time(7, 30),
            days=["saturday", "sunday"],
        )
        config = AppConfig(
            courses=(CourseConfig(
                name="Hung Course",
                type="teeitup",
                url="https://test",
                alias="test",
                facility_id=1,
                course_id="course",
            ),),
            preferences=prefs,
            scheduler=SchedulerConfig(course_timeout_seconds=0.01),
            state_path=":memory:",
        )

        async def hang(*args, **kwargs):
            await asyncio.Event().wait()

        with tempfile.TemporaryDirectory() as tmp:
            state = AlertState(
                str(Path(tmp) / "state.sqlite3"),
                cooldown=datetime.max - datetime.now(),
                retry_delay=datetime.max - datetime.now(),
            )
            with (
                patch("scheduler.fetch_course", AsyncMock(side_effect=hang)),
                patch("scheduler._get_target_dates", return_value=[datetime(2026, 8, 15).date()]),
            ):
                result = await asyncio.wait_for(
                    check_and_notify(prefs, config, state),
                    timeout=0.2,
                )
                self.assertEqual(result, SweepResult(0, 1, 0))

    async def test_hung_provider_does_not_block_healthy_provider(self):
        prefs = Preferences(
            earliest=time(6, 30),
            latest=time(9, 30),
            preferred_time=time(7, 30),
            days=["saturday"],
        )
        courses = tuple(
            CourseConfig(
                name=name,
                type="teeitup",
                url=f"https://{name}",
                alias=name,
                facility_id=index,
                course_id=name,
            )
            for index, name in enumerate(("hung", "healthy"), start=1)
        )
        config = AppConfig(
            courses=courses,
            preferences=prefs,
            scheduler=SchedulerConfig(
                course_timeout_seconds=0.02,
                max_concurrent_fetches=2,
            ),
        )

        async def fetch(target_date, course):
            from providers import ProviderResult, ProviderStatus
            if course.name == "hung":
                await asyncio.Event().wait()
            return ProviderResult(course, target_date, ProviderStatus.EMPTY)

        with tempfile.TemporaryDirectory() as tmp:
            state = AlertState(
                str(Path(tmp) / "state.sqlite3"),
                cooldown=datetime.max - datetime.now(),
                retry_delay=datetime.max - datetime.now(),
            )
            with (
                patch("scheduler.fetch_course", side_effect=fetch),
                patch("scheduler._get_target_dates", return_value=[datetime(2026, 8, 15).date()]),
            ):
                result = await asyncio.wait_for(
                    check_and_notify(prefs, config, state),
                    timeout=0.2,
                )
                self.assertEqual(result, SweepResult(1, 1, 0))

    async def test_all_provider_failures_are_not_fresh(self):
        prefs = Preferences(
            earliest=time(6, 30),
            latest=time(9, 30),
            preferred_time=time(7, 30),
            days=["saturday"],
        )
        course = CourseConfig(
            name="Broken",
            type="teeitup",
            url="https://broken",
            alias="broken",
            facility_id=1,
            course_id="broken",
        )
        config = AppConfig(
            courses=(course,),
            preferences=prefs,
            scheduler=SchedulerConfig(course_timeout_seconds=0.02),
        )
        from providers import ProviderResult, ProviderStatus

        with tempfile.TemporaryDirectory() as tmp:
            state = AlertState(
                str(Path(tmp) / "state.sqlite3"),
                cooldown=datetime.max - datetime.now(),
                retry_delay=datetime.max - datetime.now(),
            )
            with (
                patch(
                    "scheduler.fetch_course",
                    AsyncMock(return_value=ProviderResult(
                        course,
                        datetime(2026, 8, 15).date(),
                        ProviderStatus.ERROR,
                        error="contract drift",
                    )),
                ),
                patch("scheduler._get_target_dates", return_value=[datetime(2026, 8, 15).date()]),
            ):
                result = await check_and_notify(prefs, config, state)
            self.assertFalse(result.has_fresh_data)
            health = state.health_summary()
            self.assertEqual(health["providers"][0]["last_status"], "error")

    async def test_cps_wait_does_not_consume_api_capacity(self):
        prefs = Preferences(
            earliest=time(6, 30),
            latest=time(9, 30),
            preferred_time=time(7, 30),
            days=["saturday"],
        )
        cps_courses = tuple(
            CourseConfig(name=f"CPS {index}", type="cps", url="https://cps")
            for index in range(2)
        )
        api_course = CourseConfig(
            name="API",
            type="teeitup",
            url="https://api",
            alias="api",
            facility_id=1,
            course_id="api",
        )
        config = AppConfig(
            courses=(*cps_courses, api_course),
            preferences=prefs,
            scheduler=SchedulerConfig(
                # Timeout must be generously above the 0.04s CPS sleep below.
                # This test asserts concurrency accounting (the API course is
                # not starved behind CPS waits), not timeout precision, so the
                # margin is deliberately wide: a tight margin makes this test
                # flaky on shared CI runners, where event-loop jitter can push
                # a 0.04s sleep past a 0.05s deadline.
                course_timeout_seconds=1.0,
                max_concurrent_fetches=1,
            ),
        )
        order = []

        async def fetch(target_date, course):
            from providers import ProviderResult, ProviderStatus
            if course.type == "cps":
                await asyncio.sleep(0.04)
            order.append(course.name)
            return ProviderResult(course, target_date, ProviderStatus.EMPTY)

        with tempfile.TemporaryDirectory() as tmp:
            state = AlertState(
                str(Path(tmp) / "state.sqlite3"),
                cooldown=datetime.max - datetime.now(),
                retry_delay=datetime.max - datetime.now(),
            )
            with (
                patch("scheduler.fetch_course", side_effect=fetch),
                patch("scheduler._get_target_dates", return_value=[datetime(2026, 8, 15).date()]),
            ):
                result = await check_and_notify(prefs, config, state)
        self.assertEqual(order[0], "API")
        self.assertEqual(result.valid_results, 3)


if __name__ == "__main__":
    unittest.main()