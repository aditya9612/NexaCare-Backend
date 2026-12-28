from datetime import date, datetime, time
import math
from typing import Any, Generic, Sequence, TypeVar
from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator

from app.core.constants import (
    EmailCampaignStatus,
    EmailDeliveryStatus,
    EmailMessageType,
    EmailSourceType,
)
from app.schemas.common_schema import BaseSchema
from app.utils.email_language import normalize_email_language, validate_supported_email_language
from app.utils.pagination import PaginatedResult

T = TypeVar("T")
S = TypeVar("S")


# --- Request Schemas ---

class CreateEmailTemplateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=100, description="Template name/code (e.g. welcome)")
    subject: str = Field(..., min_length=1, max_length=255, description="Email subject (supports {variable} placeholders)")
    body_html: str = Field(..., min_length=1, description="HTML body (supports {variable} placeholders)")
    body_text: str | None = Field(default=None, description="Optional plain text body")
    language: str = Field(
        default="en",
        min_length=2,
        max_length=20,
        description="Language: English ('en'), Hindi ('hi'), or Marathi ('mr')",
    )
    variables: list[str] | None = Field(default=None, description="Optional list of custom placeholder names")
    category: str | None = Field(default=None, max_length=50, description="Optional template category")
    is_active: bool = Field(default=True, description="Whether template is active")

    @field_validator("name", "subject", "body_html", "language")
    @classmethod
    def validate_required_non_blank(cls, v: str, info) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError(f"{info.field_name} cannot be blank")
        if info.field_name == "language":
            return validate_supported_email_language(cleaned) or "en"
        return cleaned

    @field_validator("body_text", "category")
    @classmethod
    def clean_optional_text(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None

    @field_validator("variables")
    @classmethod
    def clean_variables(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        seen: set[str] = set()
        cleaned_vars: list[str] = []
        for item in v:
            key = str(item).strip()
            if key and key not in seen:
                seen.add(key)
                cleaned_vars.append(key)
        return cleaned_vars


class SendTemplateEmailRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_length=1, description="List of patient IDs")
    template_id: int | None = Field(
        default=None,
        gt=0,
        description="Template ID returned by POST /api/v1/email/templates",
    )
    template_name: str | None = Field(
        default=None,
        description="Name or code of template (optional if template_id is provided)",
    )
    language: str | None = Field(
        default=None,
        description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr'). Email is translated dynamically at send time into the selected language.",
    )
    variables: dict[str, Any] = Field(default_factory=dict, description="Custom template variables")

    @field_validator("language")
    @classmethod
    def clean_template_send_language(cls, v: str | None) -> str | None:
        return validate_supported_email_language(v)

    @model_validator(mode="after")
    def validate_template_selector(self) -> "SendTemplateEmailRequest":
        if self.template_name is not None:
            cleaned_name = self.template_name.strip()
            self.template_name = cleaned_name or None
        if self.template_id is None and self.template_name is None:
            raise ValueError("Either template_id or template_name is required")
        return self


class SendMediaEmailRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_items=1, description="List of patient IDs")
    message_type: EmailMessageType = Field(default=EmailMessageType.PDF, description="PDF, IMAGE, ATTACHMENT")
    file_path: str = Field(..., min_length=1, description="Saved path of the uploaded media file")
    caption: str | None = Field(None, description="Optional caption / message text")
    language: str | None = Field(
        default="en",
        description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr')",
    )

    @field_validator("language")
    @classmethod
    def clean_media_language(cls, v: str | None) -> str | None:
        return validate_supported_email_language(v) or "en"


class SendEmailReminderRequest(BaseModel):
    patient_ids: list[int] = Field(..., min_items=1, description="List of patient IDs")
    custom_notes: str | None = Field(None, description="Optional notes to include in reminder")
    force_async: bool = Field(default=False, description="Force background processing via Celery")
    language: str | None = Field(
        default="en",
        description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr')",
    )

    @field_validator("language")
    @classmethod
    def clean_reminder_language(cls, v: str | None) -> str | None:
        return validate_supported_email_language(v) or "en"


class SendDirectEmailRequest(BaseModel):
    to_email: EmailStr = Field(..., description="Recipient email address")
    subject: str = Field(..., min_length=1, description="Email subject")
    body_html: str = Field(..., min_length=1, description="HTML email body")
    body_text: str | None = Field(None, description="Plain text fallback")
    language: str | None = Field(
        default="en",
        description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr')",
    )

    @field_validator("language")
    @classmethod
    def clean_direct_language(cls, v: str | None) -> str | None:
        return validate_supported_email_language(v) or "en"


class BroadcastEmailRequest(BaseModel):
    campaign_name: str = Field(..., min_length=1, description="Name of the broadcast campaign")
    message_content: str | None = Field(None, description="Direct broadcast HTML/text content")
    template_name: str | None = Field(None, description="Optional template name to use")
    language: str | None = Field(
        default=None,
        description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr')",
    )
    emails: list[EmailStr] = Field(..., min_items=1, description="List of recipient email addresses")
    scheduled_at: datetime | None = Field(
        None,
        description="Optional scheduled datetime (ISO 8601; naive datetimes are interpreted in Asia/Kolkata IST)",
    )

    @field_validator("language")
    @classmethod
    def clean_broadcast_language(cls, v: str | None) -> str | None:
        return validate_supported_email_language(v)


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


class BroadcastResponse(BaseSchema):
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


class EmailCampaignResponse(BaseSchema):
    id: int
    hospital_id: int | None = None
    campaign_name: str
    template_id: int | None = None
    message_content: str | None = None
    recipient_emails: list[str] | None = None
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

