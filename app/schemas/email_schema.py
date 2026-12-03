from datetime import date, datetime, time
import math
from typing import Any, Generic, Sequence, TypeVar
from pydantic import BaseModel, EmailStr, Field

from app.core.constants import (
    EmailCampaignStatus,
    EmailDeliveryStatus,
    EmailMessageType,
    EmailSourceType,
)
from app.utils.pagination import PaginatedResult

T = TypeVar("T")
S = TypeVar("S")


# --- Request Schemas ---

class SendTemplateEmailRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_items=1, description="List of patient IDs")
    template_name: str = Field(..., description="Name or code of template e.g. EMLT-2")
    language: str = Field(default="en", description="Language code")
    variables: dict[str, Any] = Field(default_factory=dict, description="Custom template variables")


class SendMediaEmailRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_items=1, description="List of patient IDs")
    message_type: EmailMessageType = Field(default=EmailMessageType.PDF, description="PDF, IMAGE, ATTACHMENT")
    media_url: str = Field(..., description="Public or accessible URL of the file/media")
    caption: str | None = Field(None, description="Optional caption / message text")


class SendEmailReminderRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_items=1, description="List of patient IDs")
    custom_notes: str | None = Field(None, description="Optional notes to include in reminder")
    force_async: bool = Field(default=False, description="Force background processing via Celery")


class SendDirectEmailRequest(BaseModel):
    to_email: EmailStr = Field(..., description="Recipient email address")
    subject: str = Field(..., min_length=1, description="Email subject")
    body_html: str = Field(..., min_length=1, description="HTML email body")
    body_text: str | None = Field(None, description="Plain text fallback")


class BroadcastEmailRequest(BaseModel):
    campaign_name: str = Field(..., min_length=1, description="Name of the broadcast campaign")
    message_content: str | None = Field(None, description="Direct broadcast HTML/text content")
    template_name: str | None = Field(None, description="Optional template name to use")
    emails: list[EmailStr] = Field(..., min_items=1, description="List of recipient email addresses")
    scheduled_at: datetime | None = Field(None, description="Optional UTC scheduled datetime")


# --- Result / Response Schemas ---

class PatientReminderResult(BaseModel):
    patient_id: int
    patient_name: str | None = None
    recipient_email: str | None = None
    status: EmailDeliveryStatus
    reason: str | None = None
    source_type: EmailSourceType | None = None
    event_id: int | None = None
    follow_up_date: date | None = None
    appointment_time: str | None = None
    message_id: int | None = None


class PatientEmailResult(BaseModel):
    patient_id: int
    patient_name: str | None = None
    recipient_email: str | None = None
    status: EmailDeliveryStatus
    reason: str | None = None
    message_id: int | None = None


class EmailBatchResponse(BaseModel):
    batch_id: str
    is_async: bool
    total_patients: int
    sent_count: int
    failed_count: int
    skipped_count: int
    results: list[PatientReminderResult | PatientEmailResult]
    message: str


class BroadcastResponse(BaseModel):
    campaign_id: int
    campaign_name: str
    status: EmailCampaignStatus
    scheduled_at: datetime | None = None
    total_recipients: int
    message: str


class EmailDeliveryLogResponse(BaseModel):
    id: int
    status: str
    details: str | None = None
    created_at: datetime

    class Config:
        from_attributes = True


class EmailMessageResponse(BaseModel):
    id: int
    hospital_id: int | None = None
    batch_id: str | None = None
    campaign_id: int | None = None
    patient_id: int | None = None
    appointment_id: int | None = None
    discharge_id: int | None = None
    recipient_email: str
    subject: str
    body_html: str
    body_text: str | None = None
    media_url: str | None = None
    message_type: str
    source_type: str
    target_follow_up_date: date | None = None
    status: str
    failure_reason: str | None = None
    sent_at: datetime | None = None
    created_at: datetime
    deliveries: list[EmailDeliveryLogResponse] = []

    class Config:
        from_attributes = True


class EmailTemplateResponse(BaseModel):
    id: int
    hospital_id: int | None = None
    name: str
    subject: str
    body_html: str
    body_text: str | None = None
    language: str
    variables: list[str] | None = None
    category: str | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class EmailCampaignResponse(BaseModel):
    id: int
    hospital_id: int | None = None
    campaign_name: str
    template_id: int | None = None
    message_content: str | None = None
    status: str
    scheduled_at: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    total_recipients: int
    sent_count: int
    failed_count: int
    skipped_count: int
    created_by: int | None = None
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class EmailMessageCounts(BaseModel):
    total_tracked: int = 0
    emails_sent: int = 0
    sent: int = 0
    delivered: int = 0
    delivery_rate: float = 0.0
    read_rate: float = 0.0
    opened: int = 0
    in_queue: int = 0
    pending: int = 0
    queued: int = 0
    failed: int = 0
    skipped: int = 0
    patients_engaged: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)
    by_source_type: dict[str, int] = Field(default_factory=dict)
    by_message_type: dict[str, int] = Field(default_factory=dict)


class EmailTemplateCounts(BaseModel):
    total: int = 0
    active: int = 0
    inactive: int = 0
    system_wide: int = 0
    hospital_custom: int = 0
    by_language: dict[str, int] = Field(default_factory=dict)
    by_category: dict[str, int] = Field(default_factory=dict)


class EmailBroadcastCounts(BaseModel):
    total: int = 0
    draft: int = 0
    scheduled: int = 0
    queued: int = 0
    running: int = 0
    completed: int = 0
    failed: int = 0
    cancelled: int = 0
    total_recipients: int = 0
    sent_count: int = 0
    failed_count: int = 0
    skipped_count: int = 0
    by_status: dict[str, int] = Field(default_factory=dict)


class EmailPaginatedResult(PaginatedResult[T], Generic[T, S]):
    counts: S


def build_email_paginated_result(
    items: Sequence[T],
    total: int,
    page: int,
    size: int,
    counts: S,
) -> EmailPaginatedResult[T, S]:
    pages = math.ceil(total / size) if size else 0
    return EmailPaginatedResult(
        items=list(items),
        total=total,
        page=page,
        size=size,
        pages=pages,
        counts=counts,
    )

