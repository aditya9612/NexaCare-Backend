from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, JSON, Numeric, String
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
