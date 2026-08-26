#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import signal
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

from alert_state import AlertState
from config_model import AppConfig, ConfigError
from cps_diagnostic import diagnose_authenticated_cps, diagnose_cps
from models import Preferences
from notifier import notify, validate_notification_readiness
from observability import configure_logging
from providers import ProviderStatus, fetch_course
from scorer import explain_tee_time, rank_tee_times, score_tee_time

configure_logging()
logger = logging.getLogger(__name__)


def load_config(path: str) -> AppConfig:
    return AppConfig.load(path)


def build_preferences(config: AppConfig) -> Preferences:
    return config.preferences


async def cmd_check(config: AppConfig, prefs: Preferences, args: argparse.Namespace) -> None:
    for course in config.courses:
        course_name = course.get("name", "Unknown Course")
        course_type = course.get("type", "teeitup")

        if course_type == "cps":
            email = course.get("cps_email") or os.getenv("CPS_EMAIL", "")
            password = course.get("cps_password") or os.getenv("CPS_PASSWORD", "")
            if not email or not password:
                print(f"\n  Skipping {course_name}: CPS credentials not configured")
                continue

        if args.date:
            target_dates = [date.fromisoformat(args.date)]
        else:
            today = datetime.now(ZoneInfo(course.timezone)).date()
            advance = course.advance_booking_days
            target_dates = []
            for delta in range(0, advance + 1):
                d = today + timedelta(days=delta)
                day_name = d.strftime("%A").lower()
                if day_name in prefs.days:
                    target_dates.append(d)

        if not target_dates:
            continue

        for target_date in target_dates:
            print(f"\n{'='*60}")
            print(f"  {course_name} - {target_date.strftime('%A, %B %d, %Y')}")
            print(f"{'='*60}")

            try:
                result = await fetch_course(target_date, course)
                if result.status in {ProviderStatus.ERROR, ProviderStatus.INVALID_RESPONSE}:
                    logger.error(
                        f"Failed to fetch tee times for {course_name}: {result.error}"
                    )
                    continue
                teetimes = list(result.offers)
            except Exception as e:
                logger.error(f"Failed to fetch tee times for {course_name}: {e}")
                continue

            if not teetimes:
                print("  No tee times available.")
                continue

            print(f"\n  All available tee times ({len(teetimes)}):\n")
            for tt in teetimes:
                s = score_tee_time(tt, prefs)
                marker = " ***" if s >= prefs.min_score else ""
                print(f"    {tt}  | score: {s:5.1f}{marker}")

            ranked = rank_tee_times(teetimes, prefs)
            if ranked:
                print("\n  Top matches for your preferences:\n")
                for i, (tt, score) in enumerate(ranked[:5], 1):
                    rate = tt.compatible_rate_for_preferences(prefs)
                    price = f"${rate.green_fee:.2f}" if rate else "N/A"
                    print(f"    {i}. {tt.local_time_str:>8s}  |  {price}  |  score: {score}")
            else:
                print("\n  No tee times match your preferences.")


async def cmd_monitor(config: AppConfig, prefs: Preferences, args: argparse.Namespace) -> None:
    from scheduler import start_scheduler

    readiness = validate_notification_readiness(config)
    for warning in readiness.warnings:
        logger.warning(warning)
    if not readiness.ready:
        raise ConfigError("; ".join(readiness.errors))

    course_names = [c.get("name", "?") for c in config.get("courses", [])]
    logger.info("Starting in alert-only monitor mode...")
    logger.info(f"Courses: {', '.join(course_names)}")
    logger.info(
        f"Watching for: {prefs.days}, {prefs.earliest}-{prefs.latest}, "
        f"{prefs.players_label}p, {prefs.holes}h"
    )

    scheduler = start_scheduler(prefs, config)
    scheduler.start()

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(signum, stop_event.set)
        except NotImplementedError:
            pass
    try:
        await stop_event.wait()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        logger.info("Shutting down scheduler...")
        scheduler.shutdown(wait=True)


def _state(config: AppConfig) -> AlertState:
    return AlertState(
        config.state_path,
        cooldown=timedelta(minutes=config.alert_cooldown_minutes),
        retry_delay=timedelta(minutes=config.alert_retry_minutes),
    )


async def cmd_test_notification(config: AppConfig) -> None:
    result = await notify(
        "CommonGround Bot test notification",
        config,
        course_name="CommonGround Bot",
    )
    print(json.dumps({
        "success": result.any_success,
        "channels": [outcome.__dict__ for outcome in result.outcomes],
    }, indent=2))
    if not result.any_success:
        raise SystemExit(1)


def cmd_status(config: AppConfig) -> None:
    heartbeat = Path("/tmp/commonground-bot.heartbeat")
    freshness = Path("/tmp/commonground-bot.freshness")
    now = datetime.now().timestamp()
    state = _state(config)
    print(json.dumps({
        "config_valid": True,
        "courses": len(config.courses),
        "liveness": {
            "timestamp": (
                datetime.fromtimestamp(heartbeat.stat().st_mtime).astimezone().isoformat()
                if heartbeat.exists() else None
            ),
            "age_seconds": (
                round(now - heartbeat.stat().st_mtime, 1)
                if heartbeat.exists() else None
            ),
        },
        "freshness": {
            "timestamp": (
                datetime.fromtimestamp(freshness.stat().st_mtime).astimezone().isoformat()
                if freshness.exists() else None
            ),
            "age_seconds": (
                round(now - freshness.stat().st_mtime, 1)
                if freshness.exists() else None
            ),
        },
        "state": state.summary(),
        "health": state.health_summary(),
    }, indent=2, default=str))


def cmd_history(config: AppConfig, limit: int) -> None:
    state = _state(config)
    print(json.dumps({
        "alerts": state.recent(limit),
        "deliveries": state.delivery_history(limit=limit),
    }, indent=2, default=str))


def cmd_backup(config: AppConfig, destination: str) -> None:
    state = _state(config)
    state.backup(destination)
    print(json.dumps({"backup": destination, "integrity": "ok"}))


def cmd_restore(config: AppConfig, source: str) -> None:
    state = _state(config)
    state.restore(source)
    print(json.dumps({"restored": source, "integrity": state.integrity_check()}))


def cmd_integrity(config: AppConfig) -> None:
    result = _state(config).integrity_check()
    print(json.dumps({"integrity": result}))
    if result != "ok":
        raise SystemExit(1)


async def cmd_explain_score(
    config: AppConfig,
    prefs: Preferences,
    course_name: str,
    target_date: date,
    watch_name: str,
) -> None:
    course = next(
        (item for item in config.courses if item.name.lower() == course_name.lower()),
        None,
    )
    if course is None:
        raise SystemExit(f"Unknown course: {course_name}")
    watch = next(
        (item for item in config.watches if item.name.lower() == watch_name.lower()),
        None,
    )
    if watch is None:
        raise SystemExit(f"Unknown watch: {watch_name}")
    result = await fetch_course(target_date, course)
    if result.status in {ProviderStatus.ERROR, ProviderStatus.INVALID_RESPONSE}:
        raise SystemExit(f"Provider failed: {result.error}")
    rows = []
    for tee_time in result.offers:
        breakdown = explain_tee_time(tee_time, watch.preferences)
        rate = tee_time.compatible_rate_for_preferences(watch.preferences)
        rows.append({
            "time": tee_time.local_time_str,
            "eligible": breakdown.eligible,
            "score": breakdown.score,
            "reason": breakdown.reason,
            "components": {
                "time": breakdown.time_score,
                "compatibility": breakdown.compatibility_score,
                "price": breakdown.price_score,
            },
            "compatible_rate": rate.name if rate else None,
            "price": rate.green_fee if rate else None,
        })
    print(json.dumps(rows, indent=2))


async def cmd_diagnose_cps(
    config: AppConfig,
    course_name: str,
    target_date: date,
    authenticated: bool,
) -> None:
    course = next(
        (item for item in config.courses if item.name.lower() == course_name.lower()),
        None,
    )
    if course is None or course.type != "cps":
        raise SystemExit(f"Unknown CPS course: {course_name}")
    diagnostic = diagnose_authenticated_cps if authenticated else diagnose_cps
    print(json.dumps(await diagnostic(target_date, course), indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Golf Tee Time Bot - Multi-Course Monitor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  python main.py check                       # Check all upcoming days matching your prefs
  python main.py check --date 2026-04-19     # Check a specific date
  python main.py monitor                     # Start alert-only monitoring
        """,
    )
    parser.add_argument(
        "--config", default="config.yaml",
        help="Path to config file (default: config.yaml)",
    )

    subparsers = parser.add_subparsers(dest="command", help="Command to run")

    check_parser = subparsers.add_parser("check", help="Check available tee times")
    check_parser.add_argument("--date", help="Specific date (YYYY-MM-DD)")

    subparsers.add_parser("monitor", help="Start continuous alert-only monitoring")
    subparsers.add_parser("status", help="Show heartbeat and alert-state status")
    history_parser = subparsers.add_parser("history", help="Show recent alert history")
    history_parser.add_argument("--limit", type=int, default=20)
    backup_parser = subparsers.add_parser("backup-state", help="Create an online state backup")
    backup_parser.add_argument("--output", required=True)
    restore_parser = subparsers.add_parser("restore-state", help="Restore state from a backup")
    restore_parser.add_argument("--input", required=True)
    subparsers.add_parser("check-state", help="Run SQLite integrity check")
    subparsers.add_parser("test-notification", help="Send a notification test")
    explain_parser = subparsers.add_parser("explain-score", help="Explain scores")
    explain_parser.add_argument("--course", required=True)
    explain_parser.add_argument("--date", required=True)
    explain_parser.add_argument("--watch", default="default")
    diagnose_parser = subparsers.add_parser(
        "diagnose-cps",
        help="Run a credential-safe CPS login diagnostic without alerts",
    )
    diagnose_parser.add_argument("--course", default="Red Hawk Ridge")
    diagnose_parser.add_argument("--date", required=True)
    diagnose_parser.add_argument("--authenticated", action="store_true")

    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        sys.exit(1)

    config_path = args.config
    if not os.path.isabs(config_path):
        config_path = os.path.join(os.path.dirname(__file__), config_path)

    try:
        config = load_config(config_path)
    except ConfigError as exc:
        parser.error(str(exc))
    prefs = build_preferences(config)

    if args.command == "check":
        asyncio.run(cmd_check(config, prefs, args))
    elif args.command == "monitor":
        asyncio.run(cmd_monitor(config, prefs, args))
    elif args.command == "status":
        cmd_status(config)
    elif args.command == "history":
        cmd_history(config, args.limit)
    elif args.command == "backup-state":
        cmd_backup(config, args.output)
    elif args.command == "restore-state":
        cmd_restore(config, args.input)
    elif args.command == "check-state":
        cmd_integrity(config)
    elif args.command == "test-notification":
        asyncio.run(cmd_test_notification(config))
    elif args.command == "explain-score":
        asyncio.run(cmd_explain_score(
            config,
            prefs,
            args.course,
            date.fromisoformat(args.date),
            args.watch,
        ))
    elif args.command == "diagnose-cps":
        asyncio.run(cmd_diagnose_cps(
            config,
            args.course,
            date.fromisoformat(args.date),
            args.authenticated,
        ))


if __name__ == "__main__":
    main()
