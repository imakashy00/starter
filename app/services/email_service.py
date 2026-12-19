"""Transactional email through Resend.

`send_email()` is the single transport. The helpers below render the HTML
templates in `app/templates/emails/` and are safe to call from
`BackgroundTasks`: they never raise, they log instead.

Without a real RESEND_API_KEY (local dev, tests) emails are logged, not sent.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import resend
from jinja2 import Environment, FileSystemLoader, select_autoescape
from loguru import logger as log

from app.core.settings import settings

_env = Environment(
    loader=FileSystemLoader("app/templates/emails"),
    autoescape=select_autoescape(["html"]),
)


def _api_key() -> str:
    return settings.RESEND_API_KEY.get_secret_value()


def email_configured() -> bool:
    key = _api_key()
    return bool(key) and not key.endswith("_default")


def _from_address() -> str:
    return f"{settings.FROM_NAME} <{settings.FROM_EMAIL}>"


def render(template: str, **context: Any) -> str:
    return _env.get_template(template).render(
        app_name=settings.APP_NAME,
        base_url=settings.BASE_URL.rstrip("/"),
        support_email=settings.SUPPORT_EMAIL,
        **context,
    )


def _fmt(value: datetime | None) -> str | None:
    return value.strftime("%B %-d, %Y") if value else None


async def send_email(
    to: str | list[str],
    subject: str,
    html: str,
    *,
    text: str | None = None,
    reply_to: str | list[str] | None = None,
    headers: dict[str, str] | None = None,
    idempotency_key: str | None = None,
) -> str | None:
    """Send one email. Returns the Resend email id, or None if not sent."""
    recipients = [to] if isinstance(to, str) else list(to)
    if not email_configured():
        log.info("Email not configured; would send {!r} to {}", subject, recipients)
        return None

    params: dict[str, Any] = {
        "from": _from_address(),
        "to": recipients,
        "subject": subject,
        "html": html,
    }
    if text:
        params["text"] = text
    if reply_to:
        params["reply_to"] = reply_to
    if headers:
        params["headers"] = headers
    options: dict[str, Any] = {}
    if idempotency_key:
        options["idempotency_key"] = idempotency_key

    def _send() -> dict:
        resend.api_key = _api_key()
        if options:
            return resend.Emails.send(params, options)  # type: ignore[arg-type]
        return resend.Emails.send(params)  # type: ignore[arg-type]

    try:
        response = await asyncio.to_thread(_send)
        email_id = response.get("id") if isinstance(response, dict) else None
        log.info("Email {!r} sent (id={})", subject, email_id)
        return email_id
    except Exception as exc:
        log.error("Resend failed to send {!r}: {}", subject, type(exc).__name__)
        return None


# ---------------------------------------------------------------------------
# Transactional emails
# ---------------------------------------------------------------------------


async def send_welcome_email(email: str, name: str) -> None:
    await send_email(
        email,
        f"Welcome to {settings.APP_NAME}",
        render("welcome.html", name=name, trial_days=_trial_days()),
        idempotency_key=f"welcome/{email}",
    )


async def send_payment_failed_email(
    email: str, name: str, grace_end: datetime | None
) -> None:
    await send_email(
        email,
        f"Action needed: your {settings.APP_NAME} payment failed",
        render("payment_failed.html", name=name, grace_end=_fmt(grace_end)),
    )


async def send_subscription_canceled_email(
    email: str, name: str, access_until: datetime | None, ended: bool
) -> None:
    subject = (
        f"Your {settings.APP_NAME} subscription has ended"
        if ended
        else f"Your {settings.APP_NAME} subscription has been canceled"
    )
    await send_email(
        email,
        subject,
        render(
            "subscription_canceled.html",
            name=name,
            ended=ended,
            access_until=_fmt(access_until),
        ),
    )


async def send_support_autoreply(email: str, subject: str) -> None:
    await send_email(
        email,
        f"Re: {subject}" if subject else f"We got your message - {settings.APP_NAME}",
        render("support_autoreply.html", subject=subject),
        headers={"Auto-Submitted": "auto-replied"},
    )


def _trial_days() -> int:
    from app.models.user import TRIAL_DAYS

    return TRIAL_DAYS
