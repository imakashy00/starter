from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import httpx
from fastapi import HTTPException
from fastapi import status as FastApiStatus
from loguru import logger as log
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.settings import settings
from app.models.user import Subscription, User
from app.schemas.user import SubscriptionStatus


def secret_value(value: str | SecretStr) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else value


def plan_price_ids() -> dict[str, str]:
    """Billing cycles of the single paid plan, keyed by cycle."""
    return {
        "monthly": settings.PADDLE_PRICE_ID_MONTHLY,
        "yearly": settings.PADDLE_PRICE_ID_YEARLY,
    }


def plan_from_price_id(price_id: str | None) -> str:
    return next(
        (
            plan
            for plan, configured in plan_price_ids().items()
            if price_id and configured == price_id
        ),
        "unknown",
    )


async def paddle_request(method: str, path: str, payload: dict | None = None) -> dict:
    """Bounded provider requests; never expose credentials or provider bodies to clients."""
    key = secret_value(settings.PADDLE_API_KEY)
    if not key or key.endswith("_default"):
        raise HTTPException(503, "Billing is not configured. Please contact support.")
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            response = await client.request(
                method,
                f"{settings.PADDLE_BASE_URL.rstrip('/')}{path}",
                headers={
                    "Authorization": f"Bearer {key}",
                    "Accept": "application/json",
                },
                json=payload,
            )
            response.raise_for_status()
            data = response.json()["data"]
            if not isinstance(data, dict):
                raise ValueError("Invalid provider data")
            return data
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        log.warning("Paddle request failed ({})", type(exc).__name__)
        raise HTTPException(
            502,
            "Billing provider unavailable or request declined. Refresh your account before retrying.",
        ) from exc


class SubscriptionNotFoundError(Exception):
    """Raised when a subscription does not exist."""


class InvalidWebhookPayloadError(Exception):
    """Raised when InvalidWebhookPayloadError occurs."""


SYNC_EVENTS = {
    "subscription.created",
    "subscription.activated",
    "subscription.trialing",
    "subscription.updated",
    "subscription.past_due",
    "subscription.paused",
    "subscription.resumed",
}

STATUS_MAP = {
    "trialing": SubscriptionStatus.TRIAL,
    "active": SubscriptionStatus.ACTIVE,
    "paused": SubscriptionStatus.PAUSED,
    "canceled": SubscriptionStatus.CANCELED,
    "past_due": SubscriptionStatus.PAST_DUE,
}


@dataclass(slots=True)
class SubscriptionContext:
    user: User
    subscription: Subscription | None
    status: SubscriptionStatus
    now: datetime


@dataclass(slots=True)
class PaymentFailedWebhook:
    # None when the very first (checkout) payment is declined: no subscription
    # exists yet, so there is nothing to mark past due.
    subscription_id: str | None

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "PaymentFailedWebhook":
        subscription_id = payload.get("id")

        if str(subscription_id).startswith("txn"):
            subscription_id = payload.get("subscription_id")

        return cls(subscription_id=subscription_id or None)


@dataclass(slots=True, kw_only=True)
class SubscriptionWebhook:
    subscription_id: str | None
    customer_id: str | None
    user_id: str | None

    status: str | None
    price_id: str | None
    plan_interval: str | None

    current_period_start: datetime | None
    current_period_end: datetime | None
    cancel_at: datetime | None
    canceled_at: datetime | None
    scheduled_change_present: bool = False
    # Paddle's last-modified time for the subscription; orders events.
    updated_at: datetime | None = None

    @staticmethod
    def _parse_datetime(value: str | None) -> datetime | None:
        """Convert Paddle ISO8601 timestamps into datetime objects."""
        if not value:
            return None
        try:
            return datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None

    @classmethod
    def from_payload(
        cls,
        payload: dict[str, Any],
    ) -> "SubscriptionWebhook":

        items = payload.get("items") or []
        first_item = next(iter(items), {})

        custom_data = payload.get("custom_data") or {}
        billing_cycle = payload.get("billing_cycle") or {}
        billing_period = payload.get("current_billing_period") or {}
        scheduled_change_present = "scheduled_change" in payload
        scheduled_change = payload.get("scheduled_change") or {}

        return cls(
            subscription_id=payload.get("id"),
            customer_id=payload.get("customer_id"),
            user_id=custom_data.get("user_id"),
            status=payload.get("status"),
            price_id=first_item.get("price", {}).get("id"),
            plan_interval=billing_cycle.get("interval"),
            current_period_start=cls._parse_datetime(billing_period.get("starts_at")),
            current_period_end=cls._parse_datetime(billing_period.get("ends_at")),
            cancel_at=(
                cls._parse_datetime(scheduled_change.get("effective_at"))
                if scheduled_change.get("action") == "cancel"
                else None
            ),
            canceled_at=cls._parse_datetime(payload.get("canceled_at")),
            scheduled_change_present=scheduled_change_present,
            updated_at=cls._parse_datetime(payload.get("updated_at")),
        )


# =========================================================
# HELPERS
# =========================================================


def map_status(status: str | None) -> SubscriptionStatus:
    if not status:
        return SubscriptionStatus.TRIAL
    return STATUS_MAP.get(status.lower(), SubscriptionStatus.TRIAL)


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def is_stale(subscription: Subscription, version: datetime | None) -> bool:
    """True when Paddle already gave us newer state than `version`."""
    return bool(
        version
        and subscription.provider_updated_at
        and _utc(version) < _utc(subscription.provider_updated_at)
    )


def mark_applied(subscription: Subscription, version: datetime | None) -> None:
    if version and not is_stale(subscription, version):
        subscription.provider_updated_at = version


def set_status(subscription: Subscription, status: str, now: datetime) -> None:
    """Change status, starting/clearing the payment grace clock as needed."""
    if status == SubscriptionStatus.PAST_DUE.value:
        if subscription.status != status or subscription.past_due_at is None:
            subscription.past_due_at = now
    else:
        subscription.past_due_at = None
    subscription.status = status


async def get_user_by_id(user_id: str, db: AsyncSession):
    try:
        query_result = await db.execute(select(User).where(User.id == UUID(user_id)))
        return query_result.scalar_one_or_none()
    except Exception as e:
        log.error(f"Error finding user by user_id {user_id}: {e} ")
        return None


async def get_subscription_by_user_id(
    user_id: UUID, db: AsyncSession
) -> Subscription | None:

    try:
        query_result = await db.execute(
            select(Subscription).where(Subscription.user_id == user_id)
        )
        return query_result.scalar_one_or_none()
    except Exception as e:
        log.error(f"Error finding Subscription by user id {user_id}: {e} ")
        return None


async def resolve_subscription_context(
    data: SubscriptionWebhook,
    db: AsyncSession,
) -> SubscriptionContext:
    if not data.customer_id:
        raise ValueError("Missing customer_id")

    if not data.user_id:
        raise ValueError("Missing user_id")

    user = await get_user_by_id(data.user_id, db)
    if not user:
        raise HTTPException(
            status_code=FastApiStatus.HTTP_400_BAD_REQUEST,
            detail=f"No user found for Paddle customer {data.customer_id}",
        )

    subscription = None

    if data.subscription_id:
        result = await db.execute(
            select(Subscription)
            .where(Subscription.subscription_id == data.subscription_id)
            .with_for_update()
        )
        subscription = result.scalar_one_or_none()

    if subscription is None:
        subscription = await get_subscription_by_user_id(user.id, db)

    if subscription is not None:
        if subscription.user_id != user.id:
            raise InvalidWebhookPayloadError("Subscription ownership mismatch")
        if (
            subscription.subscription_id
            and subscription.subscription_id != data.subscription_id
            and subscription.status != SubscriptionStatus.CANCELED.value
        ):
            raise InvalidWebhookPayloadError(
                "A different subscription is already linked"
            )

    return SubscriptionContext(
        user=user,
        subscription=subscription,
        status=map_status(data.status),
        now=datetime.now(UTC),
    )


def _apply_paddle_trial(subscription: Subscription, data: "SubscriptionWebhook"):
    # During a Paddle trial the current billing period *is* the trial.
    if data.status == "trialing" and data.current_period_end:
        subscription.trial_end = data.current_period_end


def create_subscription(
    ctx: SubscriptionContext,
    data: SubscriptionWebhook,
    db: AsyncSession,
) -> Subscription:
    subscription = Subscription(
        user_id=ctx.user.id,
        subscription_id=data.subscription_id,
        paddle_customer_id=data.customer_id,
        price_id=data.price_id,
        plan_interval=data.plan_interval,
        current_period_start=data.current_period_start,
        current_period_end=data.current_period_end,
        cancel_at=data.cancel_at,
        canceled_at=data.canceled_at,
        created_at=ctx.now,
        updated_at=ctx.now,
    )

    set_status(subscription, ctx.status.value, ctx.now)
    _apply_paddle_trial(subscription, data)
    db.add(subscription)

    return subscription


def update_subscription(
    subscription: Subscription,
    ctx: SubscriptionContext,
    data: SubscriptionWebhook,
) -> Subscription:
    if data.subscription_id and data.subscription_id != subscription.subscription_id:
        # A repurchase replaces a canceled subscription, not its old billing dates.
        subscription.current_period_start = None
        subscription.current_period_end = None
        subscription.cancel_at = None
        subscription.canceled_at = None
    subscription.subscription_id = data.subscription_id or subscription.subscription_id
    subscription.paddle_customer_id = (
        data.customer_id or subscription.paddle_customer_id
    )

    set_status(subscription, ctx.status.value, ctx.now)

    subscription.price_id = data.price_id or subscription.price_id
    subscription.plan_interval = data.plan_interval or subscription.plan_interval

    subscription.current_period_start = (
        data.current_period_start or subscription.current_period_start
    )

    subscription.current_period_end = (
        data.current_period_end or subscription.current_period_end
    )
    if data.scheduled_change_present:
        subscription.cancel_at = data.cancel_at
    subscription.canceled_at = data.canceled_at or subscription.canceled_at
    subscription.updated_at = ctx.now
    _apply_paddle_trial(subscription, data)

    return subscription


def cancel_subscription(
    subscription: Subscription,
    ctx: SubscriptionContext,
    data: SubscriptionWebhook,
) -> Subscription:
    set_status(subscription, SubscriptionStatus.CANCELED.value, ctx.now)
    subscription.cancel_at = None  # ✅ no longer pending, clear it
    subscription.canceled_at = (
        data.canceled_at
    )  # ✅ actual cancellation datetime from payload
    subscription.updated_at = ctx.now

    return subscription


async def save(
    db: AsyncSession,
    obj,
):
    try:
        # The webhook route commits the update and deduplication guard together.
        await db.flush()
        await db.refresh(obj)
    except Exception as e:
        await db.rollback()
        log.exception(f"Failed to commit the transaction error:{e}")
        raise


# =========================================================
# EVENT HANDLERS
# =========================================================


# =========================== Subscription Created or Activated ============================== #
def _same_subscription(ctx: SubscriptionContext, data: SubscriptionWebhook) -> bool:
    return bool(
        ctx.subscription is not None
        and data.subscription_id
        and ctx.subscription.subscription_id == data.subscription_id
    )


async def handle_subscription_sync(
    payload: dict, db: AsyncSession, occurred_at: datetime | None = None
):

    try:
        # Extract values from the incoming Paddle payload
        data = SubscriptionWebhook.from_payload(payload)
        ctx = await resolve_subscription_context(data, db)
        version = data.updated_at or occurred_at

        if _same_subscription(ctx, data) and is_stale(ctx.subscription, version):
            log.info(
                f"Ignoring out-of-order Paddle event for {data.subscription_id}; newer state already applied"
            )
            return ctx.subscription

        if ctx.subscription is None:
            subscription = create_subscription(ctx, data, db)
        else:
            if not _same_subscription(ctx, data):
                # A different (repurchased) subscription starts a fresh history.
                ctx.subscription.provider_updated_at = None
            subscription = update_subscription(ctx.subscription, ctx, data)
        mark_applied(subscription, version)

        await save(db, subscription)
        log.info(
            f"Updated subscription for user={ctx.user.email} subscription_id={subscription.subscription_id}"
        )
        return subscription

    except Exception as e:
        log.exception(f"Unhandled error in handle_subscription_created: {e}")
        raise


# =========================== Subscription Cancelled ============================== #


async def handle_subscription_canceled(
    payload: dict,
    db: AsyncSession,
    occurred_at: datetime | None = None,
):

    try:
        data = SubscriptionWebhook.from_payload(payload)
        ctx = await resolve_subscription_context(
            data,
            db,
        )
        if ctx.subscription is None:
            log.warning(
                "Subscription not found for cancellation: %s",
                data.subscription_id,
            )
            raise SubscriptionNotFoundError("Subscription not found for cancellation")
        version = data.updated_at or occurred_at
        if _same_subscription(ctx, data) and is_stale(ctx.subscription, version):
            log.info(f"Ignoring out-of-order cancel for {data.subscription_id}")
            return ctx.subscription
        subscription = cancel_subscription(
            ctx.subscription,
            ctx,
            data,
        )
        mark_applied(subscription, version)
        await save(db, subscription)
        log.info(f"Subscription canceled {subscription.subscription_id}")

        return subscription

    except Exception as e:
        log.exception(f"Unhandled error in handle_subscription_canceled: {e}")
        raise


# =========================== Payment Failed ============================== #


async def handle_payment_failed(
    payload: dict,
    db: AsyncSession,
    occurred_at: datetime | None = None,
):
    try:
        data = PaymentFailedWebhook.from_payload(payload)
        if not data.subscription_id:
            log.info("Checkout payment declined before a subscription existed")
            return None

        result = await db.execute(
            select(Subscription).where(
                Subscription.subscription_id == data.subscription_id
            )
        )
        subscription = result.scalar_one_or_none()

        if not subscription:
            log.warning(
                f"No subscription found for payment failure {data.subscription_id}"
            )
            return None

        if is_stale(subscription, occurred_at):
            # e.g. the card was already updated and a newer event made it active.
            log.info(f"Ignoring out-of-order payment failure for {data.subscription_id}")
            return subscription
        now = datetime.now(UTC)
        set_status(subscription, SubscriptionStatus.PAST_DUE.value, now)
        mark_applied(subscription, occurred_at)
        subscription.updated_at = now

        await save(db, subscription)

        log.warning(
            f"Subscription {subscription.subscription_id} successfully marked PAST_DUE due to a bounced invoice payment."
        )

        return subscription

    except Exception as e:
        log.exception(f"Unhandled error in handle_payment_failed: {e}")
        raise


# =========================================================
# MAIN WEBHOOK ROUTER
# =========================================================


async def handle_paddle_webhook(
    event_type: str,
    payload: dict,
    db: AsyncSession,
    occurred_at: datetime | None = None,
):
    try:
        if event_type in SYNC_EVENTS:
            return await handle_subscription_sync(payload, db, occurred_at)

        if event_type == "subscription.canceled":
            return await handle_subscription_canceled(payload, db, occurred_at)

        if event_type == "transaction.payment_failed":
            return await handle_payment_failed(payload, db, occurred_at)

        log.warning(f"Unhandled Paddle webhook: {event_type}")

    except Exception as e:
        try:
            await db.rollback()
        except SQLAlchemyError:
            log.exception(f"Paddle webhook failed for event={event_type}: {e}")
        raise
