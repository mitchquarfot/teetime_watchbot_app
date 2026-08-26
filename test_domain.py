import tempfile
import unittest
from datetime import datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from config_model import AppConfig, ConfigError, CourseConfig
from models import Preferences, Rate, TeeTime
from providers import ProviderStatus, fetch_course
from scorer import score_tee_time

VALID_CONFIG = """
courses:
  - name: Test Course
    type: teeitup
    url: https://test.book.teeitup.com/
    alias: test
    facility_id: 1
    course_id: course-1
    timezone: America/Denver
preferences:
  days: [saturday, sunday]
  earliest_time: "06:30"
  latest_time: "09:30"
  preferred_time: "07:30"
  players: 2
  holes: 18
  max_price: 75
scheduler:
  drop_time: "00:00"
"""


class ConfigTests(unittest.TestCase):
    def load(self, content):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.yaml"
            path.write_text(content)
            return AppConfig.load(path)

    def test_valid_config_is_typed(self):
        config = self.load(VALID_CONFIG)
        self.assertEqual(config.courses[0].type, "teeitup")
        self.assertEqual(config.preferences.players, 2)
        self.assertEqual(config.watches[0].name, "default")

    def test_missing_provider_identifier_fails_fast(self):
        with self.assertRaisesRegex(ConfigError, "facility_id"):
            self.load(VALID_CONFIG.replace("    facility_id: 1\n", ""))

    def test_invalid_time_range_fails_fast(self):
        with self.assertRaisesRegex(ConfigError, "time range"):
            self.load(VALID_CONFIG.replace('earliest_time: "06:30"', 'earliest_time: "10:00"'))

    def test_named_watch_inherits_global_preferences(self):
        config = self.load(VALID_CONFIG + """
watches:
  - name: early-solo
    courses: [Test Course]
    preferences:
      players: 1
      include_today: true
""")
        self.assertEqual(config.watches[0].name, "early-solo")
        self.assertEqual(config.watches[0].preferences.players, 1)
        self.assertTrue(config.watches[0].preferences.include_today)

    def test_player_range_is_parsed_explicitly(self):
        config = self.load(
            VALID_CONFIG.replace("players: 2", "players: [1, 2, 3, 4]")
        )

        self.assertEqual(config.preferences.player_counts, (1, 2, 3, 4))
        self.assertEqual(config.preferences.players_label, "1-4")

    def test_invalid_player_range_fails_fast(self):
        with self.assertRaisesRegex(ConfigError, "values from 1 to 4"):
            self.load(VALID_CONFIG.replace("players: 2", "players: [0, 5]"))

    def test_unknown_watch_course_fails_fast(self):
        with self.assertRaisesRegex(ConfigError, "unknown courses"):
            self.load(VALID_CONFIG + """
watches:
  - name: bad
    courses: [Missing Course]
""")


class DomainTests(unittest.TestCase):
    def setUp(self):
        self.prefs = Preferences(
            earliest=time(6, 30),
            latest=time(9, 30),
            preferred_time=time(7, 30),
            players=2,
            holes=18,
            max_price=75,
            min_score=70,
            days=["saturday"],
        )

    def tee_time(self, rates):
        return TeeTime(
            "course",
            datetime(2026, 8, 15, 13, 30, tzinfo=ZoneInfo("UTC")),
            False,
            rates,
            timezone="America/Denver",
        )

    def test_cheapest_compatible_rate_is_used(self):
        expensive = Rate(1, "Expensive", 18, [2], 7000, 0)
        cheap = Rate(2, "Cheap", 18, [2], 5000, 0)
        tt = self.tee_time([expensive, cheap])
        self.assertEqual(tt.compatible_rate(18, 2), cheap)
        self.assertGreater(score_tee_time(tt, self.prefs), 0)

    def test_larger_party_option_is_not_treated_as_compatible(self):
        tt = self.tee_time([Rate(1, "Foursome only", 18, [4], 5000, 0)])
        self.assertEqual(score_tee_time(tt, self.prefs), 0)

    def test_any_party_range_accepts_foursome_only_slot(self):
        preferences = Preferences(
            earliest=self.prefs.earliest,
            latest=self.prefs.latest,
            preferred_time=self.prefs.preferred_time,
            players=1,
            acceptable_player_counts=(1, 2, 3, 4),
            holes=18,
            max_price=75,
            min_score=70,
            days=["saturday"],
        )
        tee_time = self.tee_time([Rate(1, "Foursome only", 18, [4], 5000, 0)])

        self.assertGreater(score_tee_time(tee_time, preferences), 0)
        self.assertEqual(
            tee_time.compatible_rate_for_preferences(preferences).name,
            "Foursome only",
        )

    def test_price_ceiling_is_hard_constraint(self):
        tt = self.tee_time([Rate(1, "Over budget", 18, [2], 7600, 0)])
        self.assertEqual(score_tee_time(tt, self.prefs), 0)

    def test_score_breakdown_explains_hard_filter(self):
        from scorer import explain_tee_time
        tt = self.tee_time([Rate(1, "Over budget", 18, [2], 7600, 0)])
        breakdown = explain_tee_time(tt, self.prefs)
        self.assertFalse(breakdown.eligible)
        self.assertEqual(breakdown.reason, "over_budget")

    def test_aware_datetime_is_converted_not_relabelled(self):
        tt = self.tee_time([])
        self.assertEqual(tt.local_time.strftime("%H:%M"), "07:30")


class ProviderRegistryTests(unittest.IsolatedAsyncioTestCase):
    async def test_registry_dispatches_by_provider(self):
        course = CourseConfig(
            name="Test",
            type="teeitup",
            url="https://test",
            alias="test",
            facility_id=1,
            course_id="course",
        )
        fetch = AsyncMock(return_value=[])
        with patch("providers._provider_registry", return_value={"teeitup": fetch}):
            result = await fetch_course(datetime(2026, 8, 15).date(), course)
        self.assertEqual(result.status, ProviderStatus.EMPTY)
        self.assertEqual(result.offers, ())
        fetch.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()