"""Usage-based limits: a credits/quota ledger (OPTIONAL, off by default).

Use this when a product meters something: API calls, AI generations, exports,
seats-minutes... Each plan gets a quota per metric per *usage period*; every
use is recorded as a row; a request is refused once the quota is spent.

Everything lives in this one file: the table, the quota config, and the service.

---------------------------------------------------------------------------
Enable it (3 steps)
---------------------------------------------------------------------------
1. Set your metrics and quotas in `PLAN_QUOTAS` below.
2. In `alembic/env.py` uncomment `import app.services.usage`, then:
       make revision m="add usage records"   # autogenerates the table
       make migrate
3. Use it in a route:

       from app.services.usage import require_quota, consume, QuotaExceededError

       # a) As a dependency: checks AND records 1 unit before the route runs.
       @router.post("/generate", dependencies=[Depends(require_quota("ai_generations"))])
       async def generate(...): ...

       # b) Manually, e.g. when the cost is only known after the work:
       try:
           await consume(db, user, "ai_tokens", quantity=tokens_used,
                         idempotency_key=f"job:{job.id}")
       except QuotaExceededError as exc:
           ...  # exc.status has used / limit / resets_at

       # Refund units if the work failed after charging:
       await refund(db, user, "ai_generations", 1, idempotency_key=f"refund:{job.id}")

   Show remaining usage anywhere with `await get_usage_status(db, user)`.

---------------------------------------------------------------------------
How periods work
---------------------------------------------------------------------------
Quotas reset every month, anchored to the user's billing date (yearly plans
also reset monthly). Trials use the trial start date as the anchor.
Users without access (trial ended, canceled, unpaid) get a quota of 0.

Concurrency: `consume()` locks the user's subscription row, so two parallel
requests can never both spend the last unit. `idempotency_key` makes retries
safe (the same key is only ever recorded once).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import Depends, HTTPException
from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, func, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base, get_db
from app.models.user import UUID_PRIMARY_KEY, Subscription, User
from app.services.dependencies import current_user

# ---------------------------------------------------------------------------
# 1. Configure quotas here: {plan_key: {metric: units per month}}
#    plan_key is "trial" or "paid" (the monthly and yearly plan share one quota).
#    None = unlimited. A metric missing from a plan = 0 (not allowed).
# ---------------------------------------------------------------------------
PLAN_QUOTAS: dict[str, dict[str, int | None]] = {
    "trial": {"api_calls": 100},
    "paid": {"api_calls": 10_000},
}


# ---------------------------------------------------------------------------
# Table
# ---------------------------------------------------------------------------
class UsageRecord(Base):
    """One row per use (positive quantity) or refund/credit (negative)."""

    __tablename__ = "usage_records"
    __table_args__ = (
        Index("ix_usage_user_metric_period", "user_id", "metric", "period_start"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    metric: Mapped[str] = mapped_column(String(64), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    period_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # Unique: the same operation is never counted twice (safe retries).
    idempotency_key: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    meta: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC), nullable=False
    )


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class UsageStatus:
    metric: str
    used: int
    limit: int | None  # None = unlimited
    period_start: datetime
    resets_at: datetime

    @property
    def remaining(self) -> int | None:
        return None if self.limit is None else max(0, self.limit - self.used)


class QuotaExceededError(HTTPException):
    def __init__(self, status: UsageStatus):
        self.status = status
        super().__init__(
            status_code=402,
            detail=(
                f"You've used all {status.limit} {status.metric.replace('_', ' ')} "
                f"for this period. It resets on {status.resets_at:%b %d, %Y}."
            ),
        )


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _add_months(value: datetime, months: int) -> datetime:
    month_index = value.month - 1 + months
    year, month = value.year + month_index // 12, month_index % 12 + 1
    # Clamp the day (e.g. Jan 31 + 1 month -> Feb 28/29).
    for day in (value.day, 30, 29, 28):
        try:
            return value.replace(year=year, month=month, day=day)
        except ValueError:
            continue
    raise ValueError("unreachable")


def usage_period(subscription: Subscription | None, now: datetime) -> tuple[datetime, datetime]:
    """Monthly window [start, end) containing `now`, anchored on the billing date."""
    now = _utc(now)
    if subscription is None:
        anchor = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    elif subscription.current_period_start:
        anchor = _utc(subscription.current_period_start)
    else:
        anchor = _utc(subscription.created_at or now)
    if anchor > now:
        anchor = now
    months = (now.year - anchor.year) * 12 + (now.month - anchor.month)
    start = _add_months(anchor, months)
    if start > now:
        start = _add_months(anchor, months - 1)
    return start, _add_months(start, 1)


def plan_key(subscription: Subscription | None) -> str | None:
    """Which quota applies, or None when the user has no access right now."""
    if subscription is None or not subscription.has_access:
        return None
    if subscription.status == "trial" and not subscription.subscription_id:
        return "trial"
    return "paid"


def quota_for(subscription: Subscription | None, metric: str) -> int | None:
    key = plan_key(subscription)
    if key is None:
        return 0
    return PLAN_QUOTAS.get(key, {}).get(metric, 0)


async def _used(db: AsyncSession, user_id: uuid.UUID, metric: str, start: datetime) -> int:
    total = await db.scalar(
        select(func.coalesce(func.sum(UsageRecord.quantity), 0)).where(
            UsageRecord.user_id == user_id,
            UsageRecord.metric == metric,
            UsageRecord.period_start == start,
        )
    )
    return max(0, int(total or 0))


async def _status(
    db: AsyncSession, user_id: uuid.UUID, subscription: Subscription | None, metric: str
) -> UsageStatus:
    start, end = usage_period(subscription, datetime.now(UTC))
    return UsageStatus(
        metric=metric,
        used=await _used(db, user_id, metric, start),
        limit=quota_for(subscription, metric),
        period_start=start,
        resets_at=end,
    )


async def get_usage_status(
    db: AsyncSession, user: User, metrics: list[str] | None = None
) -> dict[str, UsageStatus]:
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user.id))
    names = metrics or sorted({m for quotas in PLAN_QUOTAS.values() for m in quotas})
    return {m: await _status(db, user.id, subscription, m) for m in names}


async def consume(
    db: AsyncSession,
    user: User,
    metric: str,
    quantity: int = 1,
    *,
    idempotency_key: str | None = None,
    meta: dict[str, Any] | None = None,
) -> UsageStatus:
    """Atomically check the quota and record usage. Commits. Raises QuotaExceededError."""
    if quantity <= 0:
        raise ValueError("quantity must be positive; use refund() to give units back")
    user_id = user.id  # read before any rollback expires the instance
    try:
        # Row lock serialises concurrent consumers of the same user.
        subscription = await db.scalar(
            select(Subscription).where(Subscription.user_id == user_id).with_for_update()
        )
        status = await _status(db, user_id, subscription, metric)
        if idempotency_key and await db.scalar(
            select(UsageRecord.id).where(UsageRecord.idempotency_key == idempotency_key)
        ):
            await db.commit()  # releases the lock; nothing was written
            return status  # already recorded earlier
        if status.limit is not None and status.used + quantity > status.limit:
            await db.commit()  # releases the lock; nothing was written
            raise QuotaExceededError(status)
        db.add(
            UsageRecord(
                user_id=user_id,
                metric=metric,
                quantity=quantity,
                period_start=status.period_start,
                idempotency_key=idempotency_key,
                meta=meta or {},
            )
        )
        await db.commit()
    except IntegrityError:
        # Lost a race on the same idempotency key: already recorded.
        await db.rollback()
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user_id))
    return await _status(db, user_id, subscription, metric)


async def refund(
    db: AsyncSession,
    user: User,
    metric: str,
    quantity: int = 1,
    *,
    idempotency_key: str | None = None,
) -> None:
    """Give units back in the current period (e.g. the work failed). Commits."""
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    user_id = user.id
    subscription = await db.scalar(select(Subscription).where(Subscription.user_id == user_id))
    start, _ = usage_period(subscription, datetime.now(UTC))
    db.add(
        UsageRecord(
            user_id=user_id,
            metric=metric,
            quantity=-quantity,
            period_start=start,
            idempotency_key=idempotency_key,
            meta={"refund": True},
        )
    )
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()


def require_quota(metric: str, quantity: int = 1):
    """FastAPI dependency: refuse with 402 when over quota, otherwise record usage."""

    async def dependency(
        db: Annotated[AsyncSession, Depends(get_db)],
        user: Annotated[User | None, Depends(current_user)],
    ) -> UsageStatus:
        if user is None:
            raise HTTPException(401, "Authentication required")
        return await consume(db, user, metric, quantity)

    return dependency
