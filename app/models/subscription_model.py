from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.models.mixins import TimestampMixin
from app.utils.helpers import utc_now


class SubscriptionPlan(Base, TimestampMixin):
    __tablename__ = "subscription_plans"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    price: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))
    billing_cycle: Mapped[str] = mapped_column(String(20), default="MONTHLY", nullable=False)
    duration_days: Mapped[int] = mapped_column(Integer, default=30)
    description: Mapped[str | None] = mapped_column(String(255), nullable=True)
    max_doctors: Mapped[int] = mapped_column(Integer, default=0)
    max_patients: Mapped[int] = mapped_column(Integer, default=0)
    features: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)

    subscriptions = relationship("Subscription", back_populates="plan", cascade="save-update, merge")


class Subscription(Base, TimestampMixin):
    __tablename__ = "subscriptions"
    __table_args__ = (
        Index("ix_subscriptions_hospital_status", "hospital_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="RESTRICT"),
        index=True,
    )
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("subscription_plans.id", ondelete="RESTRICT"),
        index=True,
    )
    status: Mapped[str] = mapped_column(String(50), default="ACTIVE", index=True)
    start_date: Mapped[datetime] = mapped_column(DateTime, default=utc_now)
    end_date: Mapped[datetime] = mapped_column(DateTime)
    trial_end_date: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    price_paid: Mapped[Decimal] = mapped_column(Numeric(12, 2), default=Decimal("0.00"))
    billing_cycle: Mapped[str] = mapped_column(String(20), default="MONTHLY", nullable=False)
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancel_at_period_end: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    transaction_id: Mapped[str | None] = mapped_column(String(100), nullable=True)

    plan = relationship("SubscriptionPlan", back_populates="subscriptions")
    hospital = relationship("Hospital", back_populates="subscriptions")
    payments = relationship("SubscriptionPayment", back_populates="subscription", cascade="save-update, merge")
    expiry_reminders = relationship("SubscriptionExpiryReminder", back_populates="subscription", cascade="save-update, merge")


class SubscriptionPayment(Base, TimestampMixin):
    __tablename__ = "subscription_payments"

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    subscription_id: Mapped[int] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="RESTRICT"),
        index=True,
    )
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="RESTRICT"),
        index=True,
    )
    amount: Mapped[Decimal] = mapped_column(Numeric(12, 2), nullable=False)
    payment_gateway: Mapped[str] = mapped_column(String(50), nullable=False)
    gateway_order_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    transaction_id: Mapped[str | None] = mapped_column(String(100), nullable=True, index=True)
    gateway_event_id: Mapped[str | None] = mapped_column(String(100), nullable=True)
    idempotency_key: Mapped[str | None] = mapped_column(String(120), unique=True, nullable=True)
    payment_status: Mapped[str] = mapped_column(String(30), default="PENDING", index=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    invoice_number: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    failure_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    gateway_payload: Mapped[dict[str, Any] | None] = mapped_column(JSON, nullable=True)

    subscription = relationship("Subscription", back_populates="payments")
    hospital = relationship("Hospital", back_populates="subscription_payments")


class SubscriptionExpiryReminder(Base, TimestampMixin):
    __tablename__ = "subscription_expiry_reminders"
    __table_args__ = (
        UniqueConstraint(
            "subscription_id",
            "days_before",
            "target_expiry_at",
            name="uq_sub_expiry_reminder_milestone",
        ),
        Index("ix_sub_expiry_reminders_hospital_status", "hospital_id", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    subscription_id: Mapped[int] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="RESTRICT"),
        index=True,
    )
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="RESTRICT"),
        index=True,
    )
    days_before: Mapped[int] = mapped_column(Integer, nullable=False)
    target_expiry_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="PROCESSING", nullable=False, index=True)
    in_app_status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    email_status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    whatsapp_status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    last_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utc_now, nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    subscription = relationship("Subscription", back_populates="expiry_reminders")
    hospital = relationship("Hospital")
    deliveries: Mapped[list["SubscriptionExpiryReminderDelivery"]] = relationship(
        "SubscriptionExpiryReminderDelivery",
        back_populates="reminder",
        cascade="save-update, merge",
    )


class SubscriptionExpiryReminderDelivery(Base, TimestampMixin):
    __tablename__ = "subscription_expiry_reminder_deliveries"
    __table_args__ = (
        UniqueConstraint(
            "reminder_id",
            "channel",
            "recipient_address",
            name="uq_sub_reminder_delivery_target",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, index=True)
    reminder_id: Mapped[int] = mapped_column(
        ForeignKey("subscription_expiry_reminders.id", ondelete="RESTRICT"),
        index=True,
    )
    hospital_id: Mapped[int] = mapped_column(
        ForeignKey("hospitals.id", ondelete="RESTRICT"),
        index=True,
    )
    channel: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    recipient_user_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    recipient_address: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), default="PENDING", nullable=False, index=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    reminder = relationship("SubscriptionExpiryReminder", back_populates="deliveries")
