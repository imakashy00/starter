import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.db import Base
from app.schemas.user import SubscriptionStatus

WHITELIST = "whitelist"
BLACKLIST = "blacklist"

UUID_PRIMARY_KEY: dict[str, Any] = {
    "primary_key": True,
    "default": uuid.uuid4,
    "server_default": text("gen_random_uuid()"),
}

# Free trial every new user gets on sign-up (no card needed).
TRIAL_DAYS = 15
# Days of continued access while Paddle retries a failed renewal payment.
BILLING_GRACE_DAYS = 7


def _utc(value: datetime) -> datetime:
    # Some drivers (e.g. SQLite in tests) return naive values; stored dates are UTC.
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


class User(Base):
    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    google_sub: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    picture: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    last_login: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    subscription: Mapped["Subscription"] = relationship(  # type: ignore
        "Subscription",
        back_populates="user",
        uselist=False,
        cascade="all, delete-orphan",
    )

    @property
    def has_access(self) -> bool:
        sub = self.subscription
        return sub.has_access if sub else False


class Subscription(Base):
    """One row per user (1:1). Created with status=trial at sign-up, then kept
    in sync with Paddle through signed webhooks."""

    __tablename__ = "subscriptions"
    __table_args__ = (
        UniqueConstraint("user_id", name="uq_subscriptions_user_id"),
        Index("ix_sub_subscription_id", "subscription_id"),
        Index("ix_sub_price_id", "price_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), **UUID_PRIMARY_KEY)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    user: Mapped["User"] = relationship(back_populates="subscription")  # type: ignore

    paddle_customer_id: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    subscription_id: Mapped[str | None] = mapped_column(
        String(255), unique=True, nullable=True
    )
    price_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # Paddle billing_cycle.interval: 'month' or 'year'.
    plan_interval: Mapped[str | None] = mapped_column(String(10), nullable=True)
    # trial | active | paused | past_due | canceled
    status: Mapped[str] = mapped_column(
        String(30), default=SubscriptionStatus.TRIAL.value, nullable=False
    )
    trial_end: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC) + timedelta(days=TRIAL_DAYS),
    )

    # Billing period window (from Paddle)
    current_period_start: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    current_period_end: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Cancellation
    cancel_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    canceled_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Paddle-side time of the newest state applied here. Paddle does not
    # guarantee webhook order, so anything older than this is ignored.
    provider_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    # When the subscription entered past_due; drives the payment grace period.
    past_due_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    @property
    def has_access(self) -> bool:
        """Whether the user may use paid features right now."""
        now = datetime.now(UTC)

        # Trial: valid until trial_end
        if self.status == SubscriptionStatus.TRIAL.value:
            return bool(self.trial_end and now < _utc(self.trial_end))

        # Active: valid until the end of the billing period (if known)
        if self.status == SubscriptionStatus.ACTIVE.value:
            if self.current_period_end:
                return now < _utc(self.current_period_end)
            return True

        # Canceled: access until cancel_at (end of the paid period)
        if self.status == SubscriptionStatus.CANCELED.value and self.cancel_at:
            return now < _utc(self.cancel_at)

        # Renewal payment failing: Paddle retries the card; keep access for a
        # short grace period so a temporary card problem doesn't lock users out.
        if self.status == SubscriptionStatus.PAST_DUE.value and self.past_due_at:
            return now < _utc(self.past_due_at) + timedelta(days=BILLING_GRACE_DAYS)

        return False


class ProcessedWebhook(Base):
    """Idempotency guard: every webhook event (Paddle, Resend) is applied once."""

    __tablename__ = "processed_webhooks"

    event_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    processed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )


class AuthToken(Base):
    """One row per refresh-token JTI. `token_type` says whether the row is an
    active refresh token (whitelist) or an explicitly revoked token (blacklist).
    A jti goes whitelist -> deleted on normal rotation, or whitelist ->
    blacklist on explicit revoke (logout)."""

    __tablename__ = "auth_tokens"
    __table_args__ = (
        CheckConstraint(
            "token_type IN ('whitelist', 'blacklist')", name="ck_auth_tokens_token_type"
        ),
        Index("ix_auth_tokens_expires_at", "expires_at"),
        Index("ix_auth_tokens_user_id", "user_id"),
        # UNLOGGED: faster writes, contents are disposable (lost on crash = sign in again).
        {"prefixes": ["UNLOGGED"]},
    )

    jti: Mapped[str] = mapped_column(String, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    token_type: Mapped[str] = mapped_column(String, nullable=False)
    email: Mapped[str | None] = mapped_column(String, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=text("now()"),
        default=lambda: datetime.now(UTC),
    )
    meta: Mapped[dict] = mapped_column(
        JSONB,
        nullable=False,
        server_default=text("'{}'::jsonb"),
        default=dict,
    )


class RateLimitBucket(Base):
    """Fixed-window rate-limit counter: one row per (bucket_key, window_start)."""

    __tablename__ = "rate_limit_buckets"
    __table_args__ = ({"prefixes": ["UNLOGGED"]},)

    bucket_key: Mapped[str] = mapped_column(String, primary_key=True)
    window_start: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), primary_key=True
    )
    request_count: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("1"), default=1
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(UTC)
    )
