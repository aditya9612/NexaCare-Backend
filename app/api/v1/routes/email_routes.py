from datetime import date
import json
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status

from app.utils.file_upload import EMAIL_MEDIA_ALLOWED_EXTENSIONS, save_upload

from app.core.constants import (
    EmailCampaignStatus,
    EmailDeliveryStatus,
    EmailMessageType,
    EmailSourceType,
)
from app.core.dependencies import CurrentUser, DbSession, TenantHospitalId, require_permission
from app.models.user_model import User
from app.schemas.common_schema import APIResponse
from app.schemas.email_schema import (
    BroadcastEmailRequest,
    BroadcastResponse,
    CreateEmailTemplateRequest,
    EmailBatchResponse,
    EmailBroadcastCounts,
    EmailCampaignResponse,
    EmailMessageCounts,
    EmailMessageResponse,
    EmailPaginatedResult,
    EmailTemplateCounts,
    EmailTemplateResponse,
    SendDirectEmailRequest,
    SendEmailReminderRequest,
    SendMediaEmailRequest,
    SendTemplateEmailRequest,
    build_email_paginated_result,
)
from app.services.email_service import EmailService
from app.utils.pagination import PaginationParams

router = APIRouter()


@router.post("/send-reminder", response_model=APIResponse[EmailBatchResponse], status_code=status.HTTP_200_OK)
async def send_email_reminders(
    data: SendEmailReminderRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Send appointment / follow-up reminders to multiple patients.
    Validates upcoming follow-up dates (Appointments prioritized, Discharge fallback).
    Skips missing, past, or duplicate follow-up records.
    Processes <= 5 patients synchronously, > 5 asynchronously via Celery.
    """
    hospital_id = current_user.hospital_id
    service = EmailService(db)
    batch_response = await service.send_reminders(hospital_id=hospital_id, request=data)
    return APIResponse(message=batch_response.message, data=batch_response)


@router.post("/send-template", response_model=APIResponse[EmailBatchResponse], status_code=status.HTTP_200_OK)
async def send_template_email(
    data: SendTemplateEmailRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Send templated emails to multiple patients with patient-specific variable rendering.
    Supports lookup by `template_id` (from POST /api/v1/email/templates) or `template_name`.
    Enforces tenant isolation and independent delivery tracking.
    """
    service = EmailService(db)
    batch_response = await service.send_template(hospital_id=hospital_id, request=data)
    return APIResponse(message=batch_response.message, data=batch_response)


def _parse_patient_ids_form(raw_values: list[str]) -> list[int]:
    """Parse patient_ids sent via multipart form (repeated fields, comma-separated, or JSON list)."""
    parsed_ids: list[int] = []
    for raw in raw_values:
        text = str(raw).strip()
        if not text:
            continue
        if text.startswith("[") and text.endswith("]"):
            try:
                decoded = json.loads(text)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Invalid patient_ids format",
                ) from exc
            if not isinstance(decoded, list):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="patient_ids must be a list of positive integers",
                )
            items = [str(item).strip() for item in decoded]
        else:
            items = [part.strip() for part in text.split(",") if part.strip()]

        for item in items:
            try:
                pid = int(item)
            except ValueError as exc:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Invalid patient_id '{item}'; must be a positive integer",
                ) from exc
            if pid <= 0:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Invalid patient_id '{pid}'; must be greater than 0",
                )
            parsed_ids.append(pid)

    if not parsed_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="At least one valid patient_id is required",
        )
    return parsed_ids


@router.post("/send-media", response_model=APIResponse[EmailBatchResponse], status_code=status.HTTP_200_OK)
async def send_media_email(
    db: DbSession,
    current_user: CurrentUser,
    file: UploadFile = File(..., description="Media file to upload directly (PDF, Image, DOC, etc.)"),
    patient_ids: list[str] = Form(..., description="List of patient IDs (repeat field or comma-separated e.g. 1,2)"),
    message_type: EmailMessageType = Form(default=EmailMessageType.PDF, description="PDF, IMAGE, ATTACHMENT"),
    caption: str | None = Form(None, description="Optional caption / message text"),
    language: str = Form(default="en", description="Target language: English ('en'), Hindi ('hi'), or Marathi ('mr')"),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Upload a media/document file directly and send it as an email attachment to multiple patients.
    """
    from pydantic import ValidationError as PydanticValidationError

    parsed_patient_ids = _parse_patient_ids_form(patient_ids)
    saved_file_path = await save_upload(
        file,
        subfolder="email_media",
        allowed_extensions=EMAIL_MEDIA_ALLOWED_EXTENSIONS,
        preserve_filename=True,
        reject_empty=True,
    )
    try:
        request_data = SendMediaEmailRequest(
            patient_ids=parsed_patient_ids,
            message_type=message_type,
            file_path=saved_file_path,
            caption=caption,
            language=language,
        )
    except PydanticValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=exc.errors(),
        ) from exc
    service = EmailService(db)
    batch_response = await service.send_media(hospital_id=hospital_id, request=request_data)
    return APIResponse(message=batch_response.message, data=batch_response)


@router.post("/send-message", response_model=APIResponse[EmailMessageResponse], status_code=status.HTTP_201_CREATED)
async def send_direct_message(
    data: SendDirectEmailRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Send a direct single transactional email message.
    """
    hospital_id = current_user.hospital_id
    service = EmailService(db)
    message = await service.send_direct_message(hospital_id=hospital_id, request=data)
    return APIResponse(message="Email dispatched successfully", data=EmailMessageResponse.model_validate(message))


@router.post("/broadcast", response_model=APIResponse[BroadcastResponse], status_code=status.HTTP_200_OK)
async def broadcast_email(
    data: BroadcastEmailRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Create a broadcast campaign for multiple email addresses, with optional scheduling.
    """
    hospital_id = current_user.hospital_id
    service = EmailService(db)
    response = await service.create_broadcast_campaign(
        hospital_id=hospital_id,
        request=data,
        created_by=current_user.id,
    )
    return APIResponse(message=response.message, data=response)


@router.get("/batch/{batch_id}", response_model=APIResponse[EmailBatchResponse], status_code=status.HTTP_200_OK)
async def get_batch_status(
    batch_id: str,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Retrieve real-time processing status and per-patient results for a batch.
    """
    hospital_id = current_user.hospital_id
    service = EmailService(db)
    batch_res = await service.get_batch_status(batch_id=batch_id, hospital_id=hospital_id)
    if not batch_res:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Email batch '{batch_id}' not found",
        )
    return APIResponse(message="Batch details retrieved", data=batch_res)


@router.get(
    "/messages",
    response_model=APIResponse[EmailPaginatedResult[EmailMessageResponse, EmailMessageCounts]],
    status_code=status.HTTP_200_OK,
)
async def list_email_messages(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    email_status: EmailDeliveryStatus | None = Query(None, alias="status"),
    patient_id: int | None = Query(None),
    source_type: EmailSourceType | None = Query(None),
    message_type: EmailMessageType | None = Query(None),
    batch_id: str | None = Query(None),
    campaign_id: int | None = Query(None),
    recipient_email: str | None = Query(None),
    search: str | None = Query(None),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Paginated list of email message logs with filtering and summary counts.
    """
    service = EmailService(db)
    pagination = PaginationParams(page=page, size=size)
    filter_kwargs = dict(
        hospital_id=hospital_id,
        status=email_status.value if email_status else None,
        patient_id=patient_id,
        source_type=source_type.value if source_type else None,
        message_type=message_type.value if message_type else None,
        batch_id=batch_id,
        campaign_id=campaign_id,
        recipient_email=recipient_email,
        search=search,
        start_date=start_date,
        end_date=end_date,
    )
    items, total = await service.repo.list_messages(pagination=pagination, **filter_kwargs)
    counts = await service.repo.get_message_counts(**filter_kwargs)
    pydantic_items = [EmailMessageResponse.model_validate(item) for item in items]
    result = build_email_paginated_result(pydantic_items, total, pagination.page, pagination.size, counts)
    return APIResponse(message="Email messages retrieved", data=result)


@router.get(
    "/reminders",
    response_model=APIResponse[EmailPaginatedResult[EmailMessageResponse, EmailMessageCounts]],
    status_code=status.HTTP_200_OK,
)
async def list_email_reminders(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    email_status: EmailDeliveryStatus | None = Query(None, alias="status"),
    patient_id: int | None = Query(None),
    source_type: EmailSourceType | None = Query(None),
    message_type: EmailMessageType | None = Query(None),
    batch_id: str | None = Query(None),
    appointment_id: int | None = Query(None),
    discharge_id: int | None = Query(None),
    follow_up_date: date | None = Query(None),
    recipient_email: str | None = Query(None),
    search: str | None = Query(None),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Paginated list of sent email reminders (Appointment & Discharge follow-ups) with filters and counts.
    """
    service = EmailService(db)
    pagination = PaginationParams(page=page, size=size)
    filter_kwargs = dict(
        hospital_id=hospital_id,
        status=email_status.value if email_status else None,
        patient_id=patient_id,
        source_type=source_type.value if source_type else None,
        message_type=message_type.value if message_type else None,
        batch_id=batch_id,
        appointment_id=appointment_id,
        discharge_id=discharge_id,
        follow_up_date=follow_up_date,
        recipient_email=recipient_email,
        search=search,
        start_date=start_date,
        end_date=end_date,
    )
    items, total = await service.repo.list_reminders(pagination=pagination, **filter_kwargs)
    counts = await service.repo.get_reminder_counts(**filter_kwargs)
    pydantic_items = [EmailMessageResponse.model_validate(item) for item in items]
    result = build_email_paginated_result(pydantic_items, total, pagination.page, pagination.size, counts)
    return APIResponse(message="Sent email reminders retrieved", data=result)


@router.post(
    "/templates",
    response_model=APIResponse[EmailTemplateResponse],
    status_code=status.HTTP_201_CREATED,
)
async def create_email_template(
    data: CreateEmailTemplateRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "create")),
):
    """
    Create a hospital-scoped or system-wide email template and return its `id` (`template_id`)
    for use in POST /api/v1/email/send-template.
    """
    service = EmailService(db)
    template = await service.create_template(hospital_id=hospital_id, request=data)
    return APIResponse(
        message="Email template created successfully",
        data=EmailTemplateResponse.model_validate(template),
    )


@router.get(
    "/templates",
    response_model=APIResponse[EmailPaginatedResult[EmailTemplateResponse, EmailTemplateCounts]],
    status_code=status.HTTP_200_OK,
)
async def list_email_templates(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    language: str | None = Query(None),
    category: str | None = Query(None),
    is_active: bool | None = Query(None),
    scope: str | None = Query(None, pattern="^(hospital|system)$"),
    search: str | None = Query(None),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Paginated list of hospital-scoped and system-wide email templates with filters and counts.
    """
    service = EmailService(db)
    pagination = PaginationParams(page=page, size=size)
    filter_kwargs = dict(
        hospital_id=hospital_id,
        language=language,
        category=category,
        is_active=is_active,
        scope=scope,
        search=search,
        start_date=start_date,
        end_date=end_date,
    )
    items, total = await service.repo.list_templates(pagination=pagination, **filter_kwargs)
    counts = await service.repo.get_template_counts(**filter_kwargs)
    pydantic_items = [EmailTemplateResponse.model_validate(item) for item in items]
    result = build_email_paginated_result(pydantic_items, total, pagination.page, pagination.size, counts)
    return APIResponse(message="Email templates retrieved", data=result)


@router.get(
    "/broadcasts",
    response_model=APIResponse[EmailPaginatedResult[EmailCampaignResponse, EmailBroadcastCounts]],
    status_code=status.HTTP_200_OK,
)
async def list_email_broadcasts(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    campaign_status: EmailCampaignStatus | None = Query(None, alias="status"),
    template_id: int | None = Query(None),
    created_by: int | None = Query(None),
    search: str | None = Query(None),
    start_date: date | None = Query(None),
    end_date: date | None = Query(None),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Paginated list of broadcast email campaigns with filters and counts.
    """
    service = EmailService(db)
    pagination = PaginationParams(page=page, size=size)
    filter_kwargs = dict(
        hospital_id=hospital_id,
        status=campaign_status.value if campaign_status else None,
        template_id=template_id,
        created_by=created_by,
        search=search,
        start_date=start_date,
        end_date=end_date,
    )
    items, total = await service.repo.list_broadcasts(pagination=pagination, **filter_kwargs)
    counts = await service.repo.get_broadcast_counts(**filter_kwargs)
    pydantic_items = [EmailCampaignResponse.model_validate(item) for item in items]
    result = build_email_paginated_result(pydantic_items, total, pagination.page, pagination.size, counts)
    return APIResponse(message="Broadcast emails retrieved", data=result)


@router.get("/messages/{message_id}", response_model=APIResponse[EmailMessageResponse], status_code=status.HTTP_200_OK)
async def get_email_message(
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("email", "read")),
):
    """
    Get detailed email message audit trail and delivery events.
    """
    hospital_id = current_user.hospital_id
    service = EmailService(db)
    msg = await service.repo.get_message_details(message_id=message_id, hospital_id=hospital_id)
    if not msg:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Email message {message_id} not found",
        )
    return APIResponse(message="Email message details retrieved", data=EmailMessageResponse.model_validate(msg))
