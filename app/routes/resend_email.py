"""Inbound support mail (Resend Inbound).

Flow: someone emails SUPPORT_EMAIL -> Resend calls POST /webhook/resend with a
signed `email.received` event -> we verify the signature, record the event once
(ProcessedWebhook), then in the background:
  1. fetch the full message from Resend,
  2. forward it to SUPPORT_FORWARD_TO with Reply-To set to the sender,
  3. send the sender a short auto-reply (loop-safe).
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import re
import time
from email.utils import parseaddr
from typing import Annotated, Any

import resend
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from loguru import logger as log
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.settings import settings
from app.models.user import ProcessedWebhook
from app.services.email_service import (
    email_configured,
    send_email,
    send_support_autoreply,
)

email_router = APIRouter()

# Resend signs webhooks with Svix: HMAC-SHA256 over "{id}.{timestamp}.{body}"
# using the base64 secret after the "whsec_" prefix.
WEBHOOK_TOLERANCE_SECONDS = 300


def verify_resend_signature(
    secret: str, msg_id: str, timestamp: str, signatures: str, body: bytes
) -> bool:
    if not (secret and msg_id and timestamp and signatures):
        return False
    try:
        if abs(time.time() - int(timestamp)) > WEBHOOK_TOLERANCE_SECONDS:
            return False  # stale or replayed
        key = base64.b64decode(secret.removeprefix("whsec_"))
    except (ValueError, TypeError):
        return False
    signed = f"{msg_id}.{timestamp}.".encode() + body
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    # The header may carry several space-separated "v1,<sig>" values (key rotation).
    for candidate in signatures.split():
        version, _, value = candidate.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True
    return False


def _addresses(values: Any) -> list[str]:
    if not values:
        return []
    if isinstance(values, str):
        values = [values]
    return [parseaddr(v)[1].lower() for v in values if isinstance(v, str)]


@email_router.post("/webhook/resend")
async def handle_receive_support_mail(
    request: Request,
    background_tasks: BackgroundTasks,
    db: Annotated[AsyncSession, Depends(get_db)],
):
    secret = settings.RESEND_WEBHOOK_SECRET.get_secret_value()
    if not secret:
        raise HTTPException(status_code=503, detail="Webhook not configured")
    raw = await request.body()
    msg_id = request.headers.get("svix-id", "")
    if not verify_resend_signature(
        secret,
        msg_id,
        request.headers.get("svix-timestamp", ""),
        request.headers.get("svix-signature", ""),
        raw,
    ):
        raise HTTPException(status_code=401, detail="Invalid signature")
    try:
        body = json.loads(raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid webhook payload") from exc

    if body.get("type") != "email.received":
        return {"status": "ignored"}

    data = body.get("data") or {}
    email_id = data.get("email_id")
    if not isinstance(email_id, str) or not email_id:
        raise HTTPException(status_code=400, detail="Invalid webhook payload")
    if settings.SUPPORT_EMAIL.lower() not in _addresses(data.get("to")):
        return {"status": "ignored"}

    # Svix retries until it gets a 2xx; handle each message once.
    event_id = f"resend:{msg_id}"
    if await db.scalar(
        select(ProcessedWebhook).where(ProcessedWebhook.event_id == event_id)
    ):
        return {"status": "skipped"}
    db.add(ProcessedWebhook(event_id=event_id, event_type="email.received"))
    await db.commit()

    background_tasks.add_task(process_support_email, email_id)
    return {"status": "accepted"}


def _is_automated(message: dict, sender: str) -> bool:
    """Never auto-reply to robots, lists or ourselves (prevents mail loops)."""
    headers = {k.lower(): str(v).lower() for k, v in (message.get("headers") or {}).items()}
    own = {settings.FROM_EMAIL.lower(), settings.SUPPORT_EMAIL.lower()}
    return (
        not sender
        or sender in own
        or re.match(r"^(no-?reply|mailer-daemon|postmaster|bounce)", sender) is not None
        or headers.get("auto-submitted", "no") != "no"
        or headers.get("precedence") in {"bulk", "junk", "list"}
        or "list-id" in headers
        or "list-unsubscribe" in headers
    )


async def process_support_email(email_id: str) -> None:
    if not email_configured():
        log.info("Support email {} received (email not configured, not forwarded)", email_id)
        return
    try:
        resend.api_key = settings.RESEND_API_KEY.get_secret_value()
        message: dict = await asyncio.to_thread(resend.Emails.Receiving.get, email_id)  # type: ignore[assignment]
    except Exception as exc:
        log.error("Could not fetch inbound email {}: {}", email_id, type(exc).__name__)
        return

    raw_from = message.get("from") or (message.get("headers") or {}).get("from", "")
    sender_name, sender = parseaddr(str(raw_from))
    sender = sender.lower()
    subject = str(message.get("subject") or "(no subject)")[:200]
    text_body = message.get("text") or ""

    if settings.SUPPORT_FORWARD_TO:
        forwarded = (
            f"<p><strong>From:</strong> {html.escape(sender_name)} &lt;{html.escape(sender)}&gt;<br>"
            f"<strong>Subject:</strong> {html.escape(subject)}</p><hr>"
            f"<pre style=\"white-space:pre-wrap;font-family:inherit\">{html.escape(text_body)}</pre>"
        )
        await send_email(
            settings.SUPPORT_FORWARD_TO,
            f"[Support] {subject}",
            forwarded,
            text=f"From: {sender_name} <{sender}>\nSubject: {subject}\n\n{text_body}",
            reply_to=sender or None,
            idempotency_key=f"support-forward/{email_id}",
        )
    else:
        log.info("Support email from {} ({!r}); SUPPORT_FORWARD_TO not set", sender, subject)

    if not _is_automated(message, sender):
        await send_support_autoreply(sender, subject)
