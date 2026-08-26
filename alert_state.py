from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path


@dataclass(frozen=True)
class ClaimResult:
    claimed: bool
    reason: str


class AlertState:
    def __init__(
        self,
        path: str,
        cooldown: timedelta,
        retry_delay: timedelta,
        claim_ttl: timedelta = timedelta(minutes=5),
    ) -> None:
        self.path = path
        self.cooldown = cooldown
        self.retry_delay = retry_delay
        self.claim_ttl = claim_ttl
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=10000")
        return connection

    def _initialize(self) -> None:
        with self._connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)"
            )
            if connection.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 0:
                connection.execute("INSERT INTO schema_version VALUES (1)")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS alert_state (
                    fingerprint TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    claimed_until TEXT,
                    last_attempt TEXT,
                    last_success TEXT,
                    last_failure TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    successes INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS delivery_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL,
                    channel TEXT NOT NULL,
                    attempted_at TEXT NOT NULL,
                    success INTEGER NOT NULL,
                    retryable INTEGER NOT NULL,
                    provider_id TEXT,
                    error TEXT,
                    FOREIGN KEY (fingerprint) REFERENCES alert_state(fingerprint)
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS delivery_attempts_fingerprint_channel
                ON delivery_attempts(fingerprint, channel, attempted_at DESC)
                """
            )
            connection.execute("UPDATE schema_version SET version = 2")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS provider_health (
                    provider_key TEXT PRIMARY KEY,
                    course TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    last_status TEXT NOT NULL,
                    last_checked TEXT NOT NULL,
                    last_valid_result TEXT,
                    last_error TEXT,
                    consecutive_errors INTEGER NOT NULL DEFAULT 0
                )
                """
            )
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sweep_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cadence TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL,
                    status TEXT NOT NULL,
                    valid_results INTEGER NOT NULL,
                    error_results INTEGER NOT NULL,
                    offers INTEGER NOT NULL,
                    duration_seconds REAL NOT NULL
                )
                """
            )
            connection.execute("UPDATE schema_version SET version = 3")

    @staticmethod
    def _iso(value: datetime) -> str:
        return value.astimezone(timezone.utc).isoformat()

    def claim(
        self,
        fingerprint: str,
        payload: dict,
        now: datetime | None = None,
        allow_during_cooldown: bool = False,
    ) -> ClaimResult:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        now_iso = self._iso(now)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM alert_state WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
            if row is not None:
                connection.execute(
                    "UPDATE alert_state SET last_seen = ?, payload_json = ? WHERE fingerprint = ?",
                    (now_iso, json.dumps(payload, sort_keys=True), fingerprint),
                )
                if row["claimed_until"] and datetime.fromisoformat(row["claimed_until"]) > now:
                    return ClaimResult(False, "already-claimed")
                if row["last_success"] and not allow_during_cooldown:
                    last_success = datetime.fromisoformat(row["last_success"])
                    if now - last_success < self.cooldown:
                        return ClaimResult(False, "cooldown")
                if row["last_failure"]:
                    last_failure = datetime.fromisoformat(row["last_failure"])
                    if now - last_failure < self.retry_delay:
                        return ClaimResult(False, "retry-delay")
            else:
                connection.execute(
                    """
                    INSERT INTO alert_state (
                        fingerprint, payload_json, first_seen, last_seen
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (fingerprint, json.dumps(payload, sort_keys=True), now_iso, now_iso),
                )
            connection.execute(
                """
                UPDATE alert_state
                SET claimed_until = ?, last_attempt = ?, attempts = attempts + 1
                WHERE fingerprint = ?
                """,
                (self._iso(now + self.claim_ttl), now_iso, fingerprint),
            )
            return ClaimResult(True, "claimed")

    def record_delivery(
        self,
        fingerprint: str,
        success: bool,
        now: datetime | None = None,
    ) -> None:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        field = "last_success" if success else "last_failure"
        success_increment = 1 if success else 0
        with self._connect() as connection:
            connection.execute(
                f"""
                UPDATE alert_state
                SET claimed_until = NULL,
                    {field} = ?,
                    successes = successes + ?
                WHERE fingerprint = ?
                """,
                (self._iso(now), success_increment, fingerprint),
            )

    def record_delivery_outcomes(
        self,
        fingerprint: str,
        outcomes,
        required_channels: frozenset[str],
        now: datetime | None = None,
    ) -> bool:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        with self._connect() as connection:
            for outcome in outcomes:
                connection.execute(
                    """
                    INSERT INTO delivery_attempts (
                        fingerprint, channel, attempted_at, success,
                        retryable, provider_id, error
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        fingerprint,
                        outcome.channel,
                        self._iso(now),
                        int(outcome.success),
                        int(outcome.retryable),
                        outcome.provider_id,
                        outcome.error,
                    ),
                )
        satisfied = self.channels_succeeded(fingerprint, required_channels)
        self.record_delivery(fingerprint, satisfied, now)
        return satisfied

    def channels_succeeded(
        self,
        fingerprint: str,
        channels: frozenset[str],
    ) -> bool:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT channel FROM delivery_attempts
                WHERE fingerprint = ? AND success = 1
                """,
                (fingerprint,),
            ).fetchall()
            legacy_success = connection.execute(
                "SELECT last_success FROM alert_state WHERE fingerprint = ?",
                (fingerprint,),
            ).fetchone()
        successful = {row["channel"] for row in rows}
        if not successful and legacy_success and legacy_success["last_success"]:
            return True
        return bool(successful) and channels.issubset(successful)

    def pending_channels(
        self,
        fingerprint: str,
        enabled_channels: frozenset[str],
        now: datetime | None = None,
    ) -> frozenset[str]:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        pending: set[str] = set()
        with self._connect() as connection:
            legacy = connection.execute(
                """
                SELECT last_success,
                       (SELECT COUNT(*) FROM delivery_attempts WHERE fingerprint = ?) AS attempts
                FROM alert_state WHERE fingerprint = ?
                """,
                (fingerprint, fingerprint),
            ).fetchone()
            if legacy and legacy["last_success"] and legacy["attempts"] == 0:
                return frozenset()
            for channel in enabled_channels:
                row = connection.execute(
                    """
                    SELECT success, retryable, attempted_at FROM delivery_attempts
                    WHERE fingerprint = ? AND channel = ?
                    ORDER BY attempted_at DESC LIMIT 1
                    """,
                    (fingerprint, channel),
                ).fetchone()
                if row is None:
                    pending.add(channel)
                elif row["success"]:
                    if now - datetime.fromisoformat(row["attempted_at"]) >= self.cooldown:
                        pending.add(channel)
                elif row["retryable"] and (
                    now - datetime.fromisoformat(row["attempted_at"]) >= self.retry_delay
                ):
                    pending.add(channel)
        return frozenset(pending)

    def cleanup(self, older_than: datetime) -> int:
        with self._connect() as connection:
            cursor = connection.execute(
                "DELETE FROM alert_state WHERE last_seen < ?",
                (self._iso(older_than),),
            )
            return cursor.rowcount

    def record_provider_result(
        self,
        course: str,
        provider: str,
        status: str,
        error: str | None = None,
        now: datetime | None = None,
    ) -> None:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        provider_key = f"{provider}:{course}"
        valid_result = self._iso(now) if status in {"success", "empty"} else None
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO provider_health (
                    provider_key, course, provider, last_status, last_checked,
                    last_valid_result, last_error, consecutive_errors
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(provider_key) DO UPDATE SET
                    last_status = excluded.last_status,
                    last_checked = excluded.last_checked,
                    last_valid_result = COALESCE(
                        excluded.last_valid_result,
                        provider_health.last_valid_result
                    ),
                    last_error = excluded.last_error,
                    consecutive_errors = CASE
                        WHEN excluded.last_status = 'error'
                        THEN provider_health.consecutive_errors + 1
                        ELSE 0
                    END
                """,
                (
                    provider_key,
                    course,
                    provider,
                    status,
                    self._iso(now),
                    valid_result,
                    error,
                    1 if status == "error" else 0,
                ),
            )

    def record_sweep(
        self,
        cadence: str,
        started_at: datetime,
        finished_at: datetime,
        status: str,
        valid_results: int,
        error_results: int,
        offers: int,
        duration_seconds: float,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO sweep_history (
                    cadence, started_at, finished_at, status, valid_results,
                    error_results, offers, duration_seconds
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cadence,
                    self._iso(started_at),
                    self._iso(finished_at),
                    status,
                    valid_results,
                    error_results,
                    offers,
                    duration_seconds,
                ),
            )

    def health_summary(self) -> dict:
        with self._connect() as connection:
            providers = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT course, provider, last_status, last_checked,
                           last_valid_result, last_error, consecutive_errors
                    FROM provider_health ORDER BY course
                    """
                ).fetchall()
            ]
            sweep = connection.execute(
                """
                SELECT cadence, started_at, finished_at, status, valid_results,
                       error_results, offers, duration_seconds
                FROM sweep_history ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        return {"last_sweep": dict(sweep) if sweep else None, "providers": providers}

    def integrity_check(self) -> str:
        with self._connect() as connection:
            return connection.execute("PRAGMA integrity_check").fetchone()[0]

    def backup(self, destination: str) -> None:
        destination_path = Path(destination)
        destination_path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = destination_path.with_suffix(destination_path.suffix + ".tmp")
        if temporary_path.exists():
            temporary_path.unlink()
        with self._connect() as source, sqlite3.connect(temporary_path) as target:
            source.backup(target)
        os.chmod(temporary_path, 0o600)
        with sqlite3.connect(temporary_path) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            temporary_path.unlink(missing_ok=True)
            raise sqlite3.DatabaseError(f"backup integrity check failed: {result}")
        temporary_path.replace(destination_path)
        for suffix in ("-wal", "-shm"):
            Path(f"{temporary_path}{suffix}").unlink(missing_ok=True)

    def restore(self, source: str) -> None:
        source_path = Path(source)
        if not source_path.is_file():
            raise FileNotFoundError(source)
        with sqlite3.connect(source_path) as connection:
            result = connection.execute("PRAGMA integrity_check").fetchone()[0]
        if result != "ok":
            raise sqlite3.DatabaseError(f"restore integrity check failed: {result}")
        temporary_path = Path(self.path).with_suffix(".restore.tmp")
        with sqlite3.connect(source_path) as source_connection, sqlite3.connect(
            temporary_path
        ) as destination_connection:
            source_connection.backup(destination_connection)
        os.chmod(temporary_path, 0o600)
        for suffix in ("-wal", "-shm"):
            Path(f"{self.path}{suffix}").unlink(missing_ok=True)
        temporary_path.replace(self.path)
        self._initialize()

    def delivery_history(self, fingerprint: str | None = None, limit: int = 100) -> list[dict]:
        query = """
            SELECT fingerprint, channel, attempted_at, success, retryable,
                   provider_id, error
            FROM delivery_attempts
        """
        parameters: list = []
        if fingerprint:
            query += " WHERE fingerprint = ?"
            parameters.append(fingerprint)
        query += " ORDER BY attempted_at DESC LIMIT ?"
        parameters.append(limit)
        with self._connect() as connection:
            return [dict(row) for row in connection.execute(query, parameters).fetchall()]

    def recent(self, limit: int = 20) -> list[dict]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT fingerprint, payload_json, last_seen, last_success,
                       last_failure, attempts, successes
                FROM alert_state
                ORDER BY last_seen DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [
            {
                **dict(row),
                "payload": json.loads(row["payload_json"]),
            }
            for row in rows
        ]

    def summary(self) -> dict[str, int | str | None]:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT COUNT(*) AS offers,
                       COALESCE(SUM(attempts), 0) AS attempts,
                       COALESCE(SUM(successes), 0) AS successes,
                       MAX(last_seen) AS last_seen,
                       MAX(last_success) AS last_success
                FROM alert_state
                """
            ).fetchone()
        return dict(row)