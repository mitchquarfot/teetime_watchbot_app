import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from alert_state import AlertState
from notifier import DeliveryOutcome


class AlertStateTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.store = AlertState(
            str(Path(self.tempdir.name) / "state.sqlite3"),
            cooldown=timedelta(hours=24),
            retry_delay=timedelta(minutes=5),
            claim_ttl=timedelta(minutes=1),
        )
        self.now = datetime(2026, 8, 15, 12, tzinfo=timezone.utc)

    def tearDown(self):
        self.tempdir.cleanup()

    def test_claim_is_atomic_until_released(self):
        first = self.store.claim("offer", {"price": 50}, self.now)
        second = self.store.claim("offer", {"price": 50}, self.now)
        self.assertTrue(first.claimed)
        self.assertEqual(second.reason, "already-claimed")

    def test_failed_delivery_retries_after_delay(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery("offer", False, self.now)
        early = self.store.claim("offer", {}, self.now + timedelta(minutes=1))
        retry = self.store.claim("offer", {}, self.now + timedelta(minutes=6))
        self.assertEqual(early.reason, "retry-delay")
        self.assertTrue(retry.claimed)

    def test_success_suppresses_until_cooldown_expires(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery("offer", True, self.now)
        early = self.store.claim("offer", {}, self.now + timedelta(hours=1))
        next_day = self.store.claim("offer", {}, self.now + timedelta(days=1, seconds=1))
        self.assertEqual(early.reason, "cooldown")
        self.assertTrue(next_day.claimed)

    def test_state_survives_store_recreation(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery("offer", True, self.now)
        reopened = AlertState(
            self.store.path,
            cooldown=timedelta(hours=24),
            retry_delay=timedelta(minutes=5),
        )
        self.assertEqual(
            reopened.claim("offer", {}, self.now + timedelta(hours=1)).reason,
            "cooldown",
        )

    def test_summary_reports_delivery_totals(self):
        self.store.claim("offer", {"course": "Test"}, self.now)
        self.store.record_delivery("offer", True, self.now)
        summary = self.store.summary()
        self.assertEqual(summary["offers"], 1)
        self.assertEqual(summary["attempts"], 1)
        self.assertEqual(summary["successes"], 1)

    def test_required_channel_failure_is_not_satisfied_by_optional_success(self):
        self.store.claim("offer", {}, self.now)
        satisfied = self.store.record_delivery_outcomes(
            "offer",
            (
                DeliveryOutcome("pushover", True, False, True, error="timeout"),
                DeliveryOutcome("sms", True, True),
            ),
            frozenset({"pushover"}),
            self.now,
        )
        self.assertFalse(satisfied)
        pending = self.store.pending_channels(
            "offer",
            frozenset({"pushover", "sms"}),
            self.now + timedelta(minutes=6),
        )
        self.assertEqual(pending, frozenset({"pushover"}))

    def test_successful_channels_are_not_retried_during_cooldown(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery_outcomes(
            "offer",
            (DeliveryOutcome("pushover", True, True),),
            frozenset({"pushover"}),
            self.now,
        )
        self.assertEqual(
            self.store.pending_channels(
                "offer",
                frozenset({"pushover"}),
                self.now + timedelta(hours=1),
            ),
            frozenset(),
        )

    def test_successful_channels_are_pending_after_cooldown(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery_outcomes(
            "offer",
            (DeliveryOutcome("pushover", True, True),),
            frozenset({"pushover"}),
            self.now,
        )

        pending = self.store.pending_channels(
            "offer",
            frozenset({"pushover"}),
            self.now + timedelta(days=1, seconds=1),
        )

        self.assertEqual(pending, frozenset({"pushover"}))

    def test_retryable_optional_channel_can_retry_during_success_cooldown(self):
        self.store.claim("offer", {}, self.now)
        self.store.record_delivery_outcomes(
            "offer",
            (
                DeliveryOutcome("pushover", True, True),
                DeliveryOutcome("sms", True, False, True, error="timeout"),
            ),
            frozenset({"pushover"}),
            self.now,
        )
        retry_at = self.now + timedelta(minutes=6)
        pending = self.store.pending_channels(
            "offer",
            frozenset({"pushover", "sms"}),
            retry_at,
        )
        claim = self.store.claim(
            "offer",
            {},
            retry_at,
            allow_during_cooldown=bool(pending),
        )
        self.assertEqual(pending, frozenset({"sms"}))
        self.assertTrue(claim.claimed)

    def test_legacy_success_does_not_resend_after_channel_schema_migration(self):
        self.store.claim("legacy", {}, self.now)
        self.store.record_delivery("legacy", True, self.now)
        pending = self.store.pending_channels(
            "legacy",
            frozenset({"pushover"}),
            self.now + timedelta(days=2),
        )
        self.assertEqual(pending, frozenset())
        self.assertTrue(
            self.store.channels_succeeded("legacy", frozenset({"pushover"}))
        )

    def test_schema_migration_is_idempotent(self):
        reopened = AlertState(
            self.store.path,
            cooldown=timedelta(hours=24),
            retry_delay=timedelta(minutes=5),
        )
        with reopened._connect() as connection:
            version = connection.execute("SELECT version FROM schema_version").fetchone()[0]
        self.assertEqual(version, 3)

    def test_provider_and_sweep_health_are_persisted(self):
        self.store.record_provider_result(
            "Test Course",
            "teeitup",
            "success",
            now=self.now,
        )
        self.store.record_sweep(
            "background",
            self.now,
            self.now + timedelta(seconds=2),
            "success",
            1,
            0,
            3,
            2.0,
        )
        health = self.store.health_summary()
        self.assertEqual(health["providers"][0]["last_status"], "success")
        self.assertEqual(health["last_sweep"]["status"], "success")

    def test_online_backup_and_restore_preserve_state(self):
        self.store.claim("offer", {"course": "Test"}, self.now)
        self.store.record_delivery_outcomes(
            "offer",
            (DeliveryOutcome("pushover", True, True, provider_id="request"),),
            frozenset({"pushover"}),
            self.now,
        )
        backup_path = str(Path(self.tempdir.name) / "backup.sqlite3")
        self.store.backup(backup_path)
        self.assertEqual(Path(backup_path).stat().st_mode & 0o777, 0o600)

        restored_path = str(Path(self.tempdir.name) / "restored.sqlite3")
        restored = AlertState(
            restored_path,
            cooldown=timedelta(hours=24),
            retry_delay=timedelta(minutes=5),
        )
        restored.restore(backup_path)
        self.assertEqual(restored.integrity_check(), "ok")
        self.assertEqual(restored.summary()["successes"], 1)
        self.assertEqual(restored.delivery_history()[0]["provider_id"], "request")

    def test_corrupt_restore_is_rejected(self):
        corrupt = Path(self.tempdir.name) / "corrupt.sqlite3"
        corrupt.write_text("not sqlite")
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.restore(str(corrupt))


if __name__ == "__main__":
    unittest.main()