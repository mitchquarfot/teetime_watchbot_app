import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from booker import generate_booking_link
from models import TeeTime


class AlertOnlySafetyTests(unittest.IsolatedAsyncioTestCase):
    async def test_membersports_link_preserves_configured_sheet(self):
        course = {
            "type": "membersports",
            "url": "https://app.membersports.com/tee-times/3629/20573/1",
        }
        tt = TeeTime("20573", datetime(2026, 8, 15, 14, tzinfo=ZoneInfo("UTC")), False, [])

        link = await generate_booking_link(tt, date(2026, 8, 15), course)

        self.assertEqual(
            link,
            "https://app.membersports.com/tee-times/3629/20573/1?date=2026-08-15",
        )

    async def test_teeitup_link_uses_local_time(self):
        course = {
            "type": "teeitup",
            "url": "https://example.book.teeitup.com/",
            "facility_id": 123,
        }
        tt = TeeTime("course", datetime(2026, 8, 15, 13, 30, tzinfo=ZoneInfo("UTC")), False, [])

        link = await generate_booking_link(tt, date(2026, 8, 15), course)

        self.assertTrue(link.endswith("#time=07:30"))


class CliSafetyTests(unittest.TestCase):
    def test_production_cli_has_no_booking_mode(self):
        source = Path("main.py").read_text()
        self.assertNotIn('add_parser("book"', source)
        self.assertNotIn("auto-book", source)


if __name__ == "__main__":
    unittest.main()