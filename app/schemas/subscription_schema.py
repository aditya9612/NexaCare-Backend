from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import Field, field_validator

from app.core.constants import (
    BillingCycle,
    SubscriptionPaymentGateway,
    SubscriptionPaymentStatus,
    SubscriptionStatus,
)
from app.schemas.common_schema import BaseSchema


def _quantize_money(v: Decimal | int | float | str | None) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, float):
        v = str(v)
    dec = Decimal(v).quantize(Decimal("0.01"))
    if dec < Decimal("0.00"):
        raise ValueError("Amount cannot be negative")
    return dec


class PlanBase(BaseSchema):
    name: str = Field(..., min_length=2, max_length=100)
    price: Decimal = Field(..., ge=Decimal("0.00"))
    billing_cycle: BillingCycle = BillingCycle.MONTHLY
    duration_days: int = Field(30, ge=1)
    description: str | None = Field(None, max_length=255)
    max_doctors: int | None = Field(
        0,
        ge=0,
        description="Maximum active doctors allowed (0 or null = unlimited)",
    )
    max_patients: int | None = Field(
        0,
        ge=0,
        description="Maximum active patients allowed (0 or null = unlimited)",
    )
    features: str | None = Field(None, max_length=1000)

    @field_validator("max_doctors", "max_patients", mode="before")
    @classmethod
    def normalize_unlimited_limits(cls, v: Any) -> int:
        if v is None:
            return 0
        return int(v)

    @field_validator("price", mode="before")
    @classmethod
    def validate_price(cls, v: Any) -> Decimal:
        res = _quantize_money(v)
        if res is None:
            raise ValueError("Price is required")
        return res


class PlanCreate(PlanBase):
    pass


class PlanUpdate(BaseSchema):
    name: str | None = Field(None, min_length=2, max_length=100)
    price: Decimal | None = Field(None, ge=Decimal("0.00"))
    billing_cycle: BillingCycle | None = None
    duration_days: int | None = Field(None, ge=1)
    description: str | None = Field(None, max_length=255)
    max_doctors: int | None = Field(
        None,
        ge=0,
        description="Maximum active doctors allowed (0 = unlimited)",
    )
    max_patients: int | None = Field(
        None,
        ge=0,
        description="Maximum active patients allowed (0 = unlimited)",
    )
    features: str | None = Field(None, max_length=1000)
    is_active: bool | None = None

    @field_validator("price", mode="before")
    @classmethod
    def validate_price(cls, v: Any) -> Decimal | None:
        return _quantize_money(v)


class PlanStatusUpdateRequest(BaseSchema):
    is_active: bool


class PlanResponse(PlanBase):
    id: int
    is_active: bool
    created_at: datetime
    updated_at: datetime


class SubscriptionAssignRequest(BaseSchema):
    hospital_id: int = Field(..., gt=0)
    plan_id: int = Field(..., gt=0)
    price_paid: Decimal | None = Field(None, ge=Decimal("0.00"))
    billing_cycle: BillingCycle | None = None
    is_trial: bool = False
    trial_days: int | None = Field(default=None, ge=1, le=90)
    auto_renew: bool = False
    transaction_id: str | None = Field(None, max_length=100)

    @field_validator("price_paid", mode="before")
    @classmethod
    def validate_price_paid(cls, v: Any) -> Decimal | None:
        return _quantize_money(v)


class SubscriptionStatusUpdateRequest(BaseSchema):
    status: SubscriptionStatus


class SubscriptionRenewRequest(BaseSchema):
    plan_id: int | None = Field(default=None, gt=0)
    billing_cycle: BillingCycle | None = None
    auto_renew: bool | None = None
    payment_gateway: SubscriptionPaymentGateway = SubscriptionPaymentGateway.MANUAL
    idempotency_key: str | None = Field(default=None, max_length=120)


class SubscriptionCancelRequest(BaseSchema):
    cancel_immediately: bool = False


class RazorpayOrderCreateRequest(BaseSchema):
    amount: Decimal | None = Field(default=None, gt=Decimal("0.00"))
    idempotency_key: str | None = Field(default=None, max_length=120)

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v: Any) -> Decimal | None:
        return _quantize_money(v)


class RazorpayOrderResponse(BaseSchema):
    payment_id: int
    subscription_id: int
    hospital_id: int
    gateway_order_id: str
    amount: Decimal
    currency: str = "INR"
    key_id: str
    payment_status: SubscriptionPaymentStatus
    invoice_number: str


class RazorpayPaymentVerifyRequest(BaseSchema):
    razorpay_order_id: str = Field(..., min_length=1, max_length=100)
    razorpay_payment_id: str = Field(..., min_length=1, max_length=100)
    razorpay_signature: str = Field(..., min_length=1, max_length=255)


class ManualPaymentRecordRequest(BaseSchema):
    amount: Decimal | None = Field(default=None, ge=Decimal("0.00"))
    payment_gateway: SubscriptionPaymentGateway = SubscriptionPaymentGateway.MANUAL
    transaction_id: str = Field(..., min_length=1, max_length=100)
    idempotency_key: str = Field(..., min_length=1, max_length=120)
    notes: str | None = Field(default=None, max_length=255)

    @field_validator("amount", mode="before")
    @classmethod
    def validate_amount(cls, v: Any) -> Decimal | None:
        return _quantize_money(v)


class SubscriptionPaymentResponse(BaseSchema):
    id: int
    subscription_id: int
    hospital_id: int
    amount: Decimal
    payment_gateway: str
    gateway_order_id: str | None = None
    transaction_id: str | None = None
    payment_status: str
    paid_at: datetime | None = None
    invoice_number: str
    failure_reason: str | None = None
    created_at: datetime
    updated_at: datetime


class SubscriptionResponse(BaseSchema):
    id: int
    hospital_id: int
    plan_id: int
    status: str
    start_date: datetime
    end_date: datetime
    trial_end_date: datetime | None = None
    price_paid: Decimal
    billing_cycle: str
    auto_renew: bool = False
    cancelled_at: datetime | None = None
    cancel_at_period_end: bool = False
    transaction_id: str | None = None
    created_at: datetime
    updated_at: datetime

    plan_name: str | None = None
    hospital_name: str | None = None
    max_doctors: int | None = None
    max_patients: int | None = None
    features: str | None = None
    is_currently_valid: bool = False


class SubscriptionExpiryReminderDispatchRequest(BaseSchema):
    hospital_id: int | None = Field(default=None, gt=0)
    dry_run: bool = False


class SubscriptionExpiryReminderDeliveryResponse(BaseSchema):
    id: int
    reminder_id: int
    hospital_id: int
    channel: str
    recipient_user_id: int | None = None
    recipient_address: str
    status: str
    provider_message_id: str | None = None
    error_message: str | None = None
    attempt_count: int
    last_attempt_at: datetime | None = None
    sent_at: datetime | None = None


class SubscriptionExpiryReminderResponse(BaseSchema):
    id: int
    subscription_id: int
    hospital_id: int
    days_before: int
    target_expiry_at: datetime
    status: str
    in_app_status: str
    email_status: str
    whatsapp_status: str
    attempt_count: int
    last_error: str | None = None
    last_attempt_at: datetime
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    deliveries: list[SubscriptionExpiryReminderDeliveryResponse] = []


class SubscriptionExpiryReminderDispatchSummaryResponse(BaseSchema):
    dry_run: bool
    scanned: int
    matched: int
    retried: int
    reminders_sent: int
    reminders_partial: int
    reminders_failed: int
    skipped_already_sent: int
    details: list[dict[str, Any]] = []
