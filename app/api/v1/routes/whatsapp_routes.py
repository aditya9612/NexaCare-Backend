import json

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse

from app.core.config import settings
from app.core.dependencies import (
    CurrentUser,
    DbSession,
    TenantWriteHospitalId,
    get_tenant_hospital_id,
    require_permission,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.schemas.common_schema import APIResponse
from app.schemas.whatsapp_schema import (
    BroadcastRequest,
    DeliveryStatusResponse,
    SendMediaRequest,
    SendMessageRequest,
    SendReminderRequest,
    SendTemplateRequest,
    WebhookPayload,
    WhatsAppAnalyticsResponse,
    WhatsAppMessageResponse,
)
from app.services.whatsapp_service import WhatsAppService
from app.utils.meta_whatsapp_client import verify_webhook_challenge, verify_webhook_signature
from app.utils.pagination import PaginatedResult
from app.utils.whatsapp_sender import resolve_active_whatsapp_provider

router = APIRouter()


@router.post("/send-message", response_model=APIResponse[WhatsAppMessageResponse], status_code=201)
async def send_message(
    data: SendMessageRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("whatsapp", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    message = await WhatsAppService(db).send_message(data, hospital_id=hospital_id)
    return APIResponse(message="WhatsApp message queued", data=message)


@router.post("/send-template", response_model=APIResponse[WhatsAppMessageResponse], status_code=201)
async def send_template(
    data: SendTemplateRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("whatsapp", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    message = await WhatsAppService(db).send_template(data, hospital_id=hospital_id)
    return APIResponse(message="Template message queued", data=message)


@router.post("/send-media", response_model=APIResponse[WhatsAppMessageResponse], status_code=201)
async def send_media(
    data: SendMediaRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("whatsapp", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    message = await WhatsAppService(db).send_media(data, hospital_id=hospital_id)
    return APIResponse(message="Media message queued", data=message)


@router.post("/send-reminder", response_model=APIResponse[WhatsAppMessageResponse], status_code=201)
async def send_reminder(
    data: SendReminderRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("whatsapp", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    message = await WhatsAppService(db).send_reminder(data, hospital_id=hospital_id)
    return APIResponse(message="Appointment reminder sent", data=message)


@router.post("/broadcast", response_model=APIResponse)
async def broadcast(
    data: BroadcastRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("whatsapp", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    result = await WhatsAppService(db).broadcast(data, current_user.id, hospital_id=hospital_id)
    return APIResponse(message="Broadcast campaign started", data=result)


@router.get("/messages", response_model=APIResponse[PaginatedResult[WhatsAppMessageResponse]])
async def list_messages(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    delivery_status: str | None = None,
    hospital_id: int | None = Depends(get_tenant_hospital_id),
    _: User = Depends(require_permission("whatsapp", "read")),
):
    result = await WhatsAppService(db).list_messages(
        page, size, patient_id, delivery_status, hospital_id=hospital_id
    )
    return APIResponse(message="Messages retrieved", data=result)


@router.get("/delivery-status/{message_id}", response_model=APIResponse[DeliveryStatusResponse])
async def delivery_status(
    message_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: int | None = Depends(get_tenant_hospital_id),
    _: User = Depends(require_permission("whatsapp", "read")),
):
    status = await WhatsAppService(db).get_delivery_status(message_id, hospital_id=hospital_id)
    return APIResponse(message="Delivery status retrieved", data=status)


@router.get("/analytics", response_model=APIResponse[WhatsAppAnalyticsResponse])
async def whatsapp_analytics(
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: int | None = Depends(get_tenant_hospital_id),
    _: User = Depends(require_permission("whatsapp", "read")),
):
    analytics = await WhatsAppService(db).get_analytics(hospital_id=hospital_id)
    return APIResponse(message="WhatsApp analytics retrieved", data=analytics)


@router.get("/webhook")
async def verify_meta_webhook(
    hub_mode: str | None = Query(None, alias="hub.mode"),
    hub_verify_token: str | None = Query(None, alias="hub.verify_token"),
    hub_challenge: str | None = Query(None, alias="hub.challenge"),
):
    """Meta Cloud API callback URL verification handshake using app-level META_WHATSAPP_VERIFY_TOKEN."""
    ok, code, text = verify_webhook_challenge(
        mode=hub_mode,
        verify_token=hub_verify_token,
        challenge=hub_challenge,
        expected_verify_token=(settings.META_WHATSAPP_VERIFY_TOKEN or "").strip(),
    )
    if not ok:
        raise HTTPException(status_code=code, detail=text)
    return PlainTextResponse(content=text, status_code=200)


@router.post("/webhook")
async def webhook(request: Request, db: DbSession):
    """
    Receive Meta Cloud API webhook events (verified via X-Hub-Signature-256 & META_WHATSAPP_APP_SECRET)
    or legacy flat Exotel/Twilio webhook callbacks when non-Meta provider is active.
    """
    raw_body = await request.body()
    signature_header = request.headers.get("X-Hub-Signature-256")
    active_provider = resolve_active_whatsapp_provider()
    skip_sig = bool(
        getattr(settings, "META_WHATSAPP_SKIP_WEBHOOK_SIGNATURE", False) and not settings.is_production
    )

    def _assert_meta_signature() -> None:
        if skip_sig:
            return
        app_secret = (settings.META_WHATSAPP_APP_SECRET or "").strip()
        if not app_secret:
            raise HTTPException(status_code=403, detail="Meta webhook signature secret is not configured")
        if not verify_webhook_signature(raw_body, signature_header, app_secret):
            raise HTTPException(status_code=403, detail="Invalid X-Hub-Signature-256")

    # Validate raw request body BEFORE JSON parsing when Meta mode or signature header is active
    if active_provider == "meta" or bool(signature_header):
        _assert_meta_signature()

    try:
        body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload") from exc

    is_meta_payload = isinstance(body, dict) and (
        body.get("object") == "whatsapp_business_account" or "entry" in body
    )
    if is_meta_payload and active_provider != "meta" and not signature_header:
        _assert_meta_signature()

    if is_meta_payload:
        return await WhatsAppService(db).handle_meta_webhook(body)

    payload = WebhookPayload(
        provider_message_id=body.get("MessageSid") or body.get("provider_message_id"),
        phone_number=str(body.get("From", "")).replace("whatsapp:", "") or None,
        status=body.get("MessageStatus") or body.get("status"),
        raw=body,
    )
    return await WhatsAppService(db).handle_webhook(payload)
