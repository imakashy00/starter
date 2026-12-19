"""Account presentation built from owned, persisted subscription data."""

from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select

from app.core.settings import settings
from app.models.user import BILLING_GRACE_DAYS, Subscription
from app.services.subscription import paddle_request, plan_from_price_id


def as_utc(value: datetime) -> datetime:
    # SQLite and older records may return naive values; database dates are UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _format_date(value: datetime | None) -> str | None:
    return as_utc(value).strftime("%b %d, %Y").replace(" 0", " ") if value else None


def get_subscription_state(subscription: Subscription | None, now: datetime) -> dict:
    status = subscription.status if subscription else "inactive"
    provider_id = subscription.subscription_id if subscription else None
    cancel_at = subscription.cancel_at if subscription else None
    trial_end = subscription.trial_end if subscription else None
    pending_cancel = bool(cancel_at and as_utc(cancel_at) > as_utc(now))
    past_due_at = subscription.past_due_at if subscription else None
    grace_end = (
        as_utc(past_due_at) + timedelta(days=BILLING_GRACE_DAYS)
        if status == "past_due" and past_due_at
        else None
    )
    billing_cycle = plan_from_price_id(subscription.price_id) if subscription else None
    plan = "none" if not subscription else billing_cycle
    if plan in {"monthly", "yearly"}:
        plan = settings.PLAN_NAME
    if subscription and status == "trial" and not provider_id:
        plan = "trial"
    return {
        "current_plan": plan,
        "billing_cycle": billing_cycle,
        "subscription_status": status,
        "sub_id": provider_id,
        "plan_interval": subscription.plan_interval if subscription else None,
        "period_start": _format_date(subscription.current_period_start)
        if subscription
        else None,
        "period_end": _format_date(subscription.current_period_end)
        if subscription
        else None,
        "trial_end": _format_date(trial_end) if status == "trial" else None,
        "trial_days_left": max(0, (as_utc(trial_end) - as_utc(now)).days)
        if status == "trial" and trial_end
        else None,
        "trial_active": bool(
            status == "trial" and trial_end and as_utc(trial_end) > as_utc(now)
        ),
        "cancel_at": _format_date(cancel_at),
        "grace_end": _format_date(grace_end),
        "in_grace": bool(grace_end and grace_end > as_utc(now)),
        "canceled_at": _format_date(subscription.canceled_at) if subscription else None,
        "can_pause": bool(provider_id and status == "active" and not cancel_at),
        "can_resume": bool(provider_id and status == "paused" and not cancel_at),
        "can_cancel": bool(
            provider_id
            and status in {"active", "paused", "past_due", "trial"}
            and not cancel_at
        ),
        "can_undo_cancel": bool(
            provider_id
            and status in {"active", "paused", "past_due", "trial"}
            and pending_cancel
        ),
        "can_buy": not subscription
        or status == "canceled"
        or (status == "trial" and not provider_id),
    }


async def get_customer_portal_links(customer_id: str, subscription_id: str) -> dict:
    data = await paddle_request(
        "POST",
        f"/customers/{customer_id}/portal-sessions",
        {"subscription_ids": [subscription_id]},
    )
    try:
        urls = data["urls"]
        return {"overview_url": urls["general"]["overview"]}
    except (KeyError, TypeError) as exc:
        raise HTTPException(
            502, "Billing portal unavailable. Please try again later."
        ) from exc


async def get_account_billing_data(db, user) -> dict:
    if user is None:
        raise HTTPException(401, "Authentication required")
    # Query explicitly rather than relying on a loaded relationship or caller-supplied IDs.
    subscription = await db.scalar(
        select(Subscription).where(Subscription.user_id == user.id)
    )
    data = get_subscription_state(subscription, datetime.now(UTC))
    data.update(portal_links={}, portal_unavailable=False)
    if (
        subscription
        and subscription.paddle_customer_id
        and subscription.subscription_id
    ):
        try:
            data["portal_links"] = await get_customer_portal_links(
                subscription.paddle_customer_id, subscription.subscription_id
            )
        except HTTPException:
            data["portal_unavailable"] = True
    return data


async def get_subscription_state_for_user(db, user) -> dict:
    """Subscription state without calling Paddle (cheap enough for every page)."""
    subscription = await db.scalar(
        select(Subscription).where(Subscription.user_id == user.id)
    )
    return get_subscription_state(subscription, datetime.now(UTC))
