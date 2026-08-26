import unittest
from datetime import time
from unittest.mock import AsyncMock, patch

from config_model import AppConfig, NotificationConfig, SchedulerConfig
from models import Preferences
from notifier import (
    DeliveryOutcome,
    notify,
    validate_notification_readiness,
)


class NotificationTests(unittest.IsolatedAsyncioTestCase):
    def config(self):
        return AppConfig(
            courses=(),
            preferences=Preferences(
                earliest=time(6, 30),
                latest=time(9, 30),
                preferred_time=time(7, 30),
                players=1,
                holes=18,
                max_price=100,
            ),
            scheduler=SchedulerConfig(),
            notifications={
                "pushover": NotificationConfig(enabled=True, required=True, priority=1),
                "sms": NotificationConfig(enabled=True, destination="+15555555555"),
            },
        )

    async def test_partial_success_counts_as_delivery(self):
        with (
            patch(
                "notifier.send_pushover",
                AsyncMock(return_value=DeliveryOutcome("pushover", True, True)),
            ),
            patch(
                "notifier.send_sms_twilio",
                AsyncMock(return_value=DeliveryOutcome("sms", True, False, True)),
            ),
        ):
            result = await notify("message", self.config())
        self.assertTrue(result.any_success)
        self.assertTrue(result.required_satisfied)
        self.assertEqual(len(result.outcomes), 2)

    async def test_optional_success_does_not_satisfy_required_failure(self):
        with (
            patch(
                "notifier.send_pushover",
                AsyncMock(return_value=DeliveryOutcome("pushover", True, False, True)),
            ),
            patch(
                "notifier.send_sms_twilio",
                AsyncMock(return_value=DeliveryOutcome("sms", True, True)),
            ),
        ):
            result = await notify("message", self.config())
        self.assertTrue(result.any_success)
        self.assertFalse(result.required_satisfied)

    async def test_no_enabled_channels_is_not_success(self):
        config = self.config()
        object.__setattr__(config, "notifications", {})
        result = await notify("message", config)
        self.assertFalse(result.any_success)

    def test_missing_required_credentials_fails_readiness(self):
        with patch.dict("os.environ", {}, clear=True):
            readiness = validate_notification_readiness(self.config())
        self.assertFalse(readiness.ready)
        self.assertIn("pushover credentials are not configured", readiness.errors)
        self.assertIn("sms credentials are not configured", readiness.warnings)


if __name__ == "__main__":
    unittest.main()