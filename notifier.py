from __future__ import annotations

import asyncio
import logging
import os
import smtplib
from dataclasses import dataclass
from email.mime.text import MIMEText
from typing import Optional

import httpx

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)


@dataclass(frozen=True)
class DeliveryOutcome:
    channel: str
    attempted: bool
    success: bool
    retryable: bool = False
    provider_id: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class DeliveryResult:
    outcomes: tuple[DeliveryOutcome, ...]
    required_channels: frozenset[str] = frozenset()

    @property
    def any_success(self) -> bool:
        return any(outcome.success for outcome in self.outcomes)

    @property
    def required_satisfied(self) -> bool:
        successful = {outcome.channel for outcome in self.outcomes if outcome.success}
        return bool(successful) and self.required_channels.issubset(successful)


@dataclass(frozen=True)
class NotificationReadiness:
    errors: tuple[str, ...]
    warnings: tuple[str, ...]

    @property
    def ready(self) -> bool:
        return not self.errors


def enabled_notification_channels(config) -> frozenset[str]:
    return frozenset(
        name
        for name, channel in config.notifications.items()
        if channel.enabled
    )


def required_notification_channels(config) -> frozenset[str]:
    return frozenset(
        name
        for name, channel in config.notifications.items()
        if channel.enabled and channel.required
    )


def validate_notification_readiness(config) -> NotificationReadiness:
    issues: list[tuple[bool, str]] = []
    credentials = {
        "pushover": bool(os.getenv("PUSHOVER_USER_KEY") and os.getenv("PUSHOVER_API_TOKEN")),
        "sms": bool(
            os.getenv("TWILIO_SID")
            and os.getenv("TWILIO_TOKEN")
            and os.getenv("TWILIO_FROM")
        ),
        "email": bool(
            os.getenv("SMTP_HOST")
            and os.getenv("SMTP_USER")
            and os.getenv("SMTP_PASS")
        ),
    }
    for name, channel in config.notifications.items():
        if not channel.enabled:
            continue
        if name in {"sms", "email"} and not channel.destination:
            issues.append((channel.required, f"{name} destination is not configured"))
        if not credentials.get(name, False):
            issues.append((channel.required, f"{name} credentials are not configured"))
    if not enabled_notification_channels(config):
        issues.append((True, "no notification channels are enabled"))
    return NotificationReadiness(
        errors=tuple(message for required, message in issues if required),
        warnings=tuple(message for required, message in issues if not required),
    )


async def send_sms_twilio(
    to: str,
    body: str,
    from_number: Optional[str] = None,
    account_sid: Optional[str] = None,
    auth_token: Optional[str] = None,
) -> DeliveryOutcome:
    sid = account_sid or os.getenv("TWILIO_SID", "")
    token = auth_token or os.getenv("TWILIO_TOKEN", "")
    from_num = from_number or os.getenv("TWILIO_FROM", "")
    if not all([sid, token, from_num, to]):
        return DeliveryOutcome("sms", False, False, error="credentials not configured")
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.post(
                f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json",
                auth=(sid, token),
                data={"To": to, "From": from_num, "Body": body},
            )
        response.raise_for_status()
        return DeliveryOutcome("sms", True, True, provider_id=response.json().get("sid"))
    except Exception as exc:
        logger.error(f"SMS delivery failed: {exc}")
        return DeliveryOutcome("sms", True, False, retryable=True, error=str(exc))


def _send_email_sync(
    to: str,
    subject: str,
    body: str,
    host: str,
    port: int,
    user: str,
    password: str,
) -> None:
    message = MIMEText(body)
    message["Subject"] = subject
    message["From"] = user
    message["To"] = to
    with smtplib.SMTP(host, port, timeout=15) as server:
        server.starttls()
        server.login(user, password)
        server.send_message(message)


async def send_email(
    to: str,
    subject: str,
    body: str,
    smtp_host: Optional[str] = None,
    smtp_port: int = 587,
    smtp_user: Optional[str] = None,
    smtp_pass: Optional[str] = None,
) -> DeliveryOutcome:
    host = smtp_host or os.getenv("SMTP_HOST", "")
    user = smtp_user or os.getenv("SMTP_USER", "")
    password = smtp_pass or os.getenv("SMTP_PASS", "")
    if not all([host, user, password, to]):
        return DeliveryOutcome("email", False, False, error="credentials not configured")
    try:
        await asyncio.wait_for(
            asyncio.to_thread(
                _send_email_sync,
                to,
                subject,
                body,
                host,
                smtp_port,
                user,
                password,
            ),
            timeout=20,
        )
        return DeliveryOutcome("email", True, True)
    except Exception as exc:
        logger.error(f"Email delivery failed: {exc}")
        return DeliveryOutcome("email", True, False, retryable=True, error=str(exc))


async def send_pushover(
    message: str,
    user_key: Optional[str] = None,
    api_token: Optional[str] = None,
    title: str = "Tee Time Alert",
    url: Optional[str] = None,
    priority: int = 1,
) -> DeliveryOutcome:
    user = user_key or os.getenv("PUSHOVER_USER_KEY", "")
    token = api_token or os.getenv("PUSHOVER_API_TOKEN", "")
    if not all([user, token]):
        return DeliveryOutcome("pushover", False, False, error="credentials not configured")
    payload = {
        "token": token,
        "user": user,
        "message": message,
        "title": title,
        "priority": priority,
        "sound": "cashregister",
    }
    if url:
        payload.update({"url": url, "url_title": "Book Now"})
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
            response = await client.post("https://api.pushover.net/1/messages.json", data=payload)
        response.raise_for_status()
        provider_id = response.json().get("request")
        logger.info("Pushover notification sent")
        return DeliveryOutcome("pushover", True, True, provider_id=provider_id)
    except Exception as exc:
        logger.error(f"Pushover delivery failed: {exc}")
        return DeliveryOutcome("pushover", True, False, retryable=True, error=str(exc))


async def notify(
    message: str,
    config,
    booking_url: Optional[str] = None,
    course_name: str = "",
    channels: frozenset[str] | None = None,
) -> DeliveryResult:
    notifications = config.get("notifications", {})
    selected_channels = channels or enabled_notification_channels(config)
    required_channels = required_notification_channels(config) & selected_channels
    title = f"{course_name} Tee Time" if course_name else "Tee Time Alert"
    tasks = []

    pushover = notifications.get("pushover")
    if pushover and pushover.get("enabled") and "pushover" in selected_channels:
        tasks.append(send_pushover(
            message=message,
            title=title,
            url=booking_url,
            priority=pushover.get("priority", 1),
        ))
    sms = notifications.get("sms")
    if sms and sms.get("enabled") and "sms" in selected_channels:
        tasks.append(send_sms_twilio(to=sms.get("to", ""), body=message))
    email = notifications.get("email")
    if email and email.get("enabled") and "email" in selected_channels:
        tasks.append(send_email(
            to=email.get("to", ""),
            subject=f"{title} Alert",
            body=message,
        ))

    if not tasks:
        return DeliveryResult((), required_channels)
    outcomes = tuple(await asyncio.gather(*tasks))
    logger.info(
        "Notification delivery: "
        + ", ".join(f"{item.channel}={'ok' if item.success else 'failed'}" for item in outcomes)
    )
    return DeliveryResult(outcomes, required_channels)