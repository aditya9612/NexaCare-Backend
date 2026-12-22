import hashlib
import json
from datetime import datetime, timezone
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import CampaignStatus, WhatsAppDeliveryStatus, WhatsAppMessageType
from app.core.exceptions import BadRequestException, NotFoundException
from app.core.logger import logger
from app.models.whatsapp_model import MessageDelivery, WhatsAppCampaign, WhatsAppMessage, WhatsAppTemplate
from app.repositories.appointment_repository import AppointmentRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.whatsapp_repository import WhatsAppRepository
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
from app.utils.helpers import utc_now
from app.utils.meta_whatsapp_client import (
    WhatsAppPermanentError,
    WhatsAppTransientError,
    normalize_meta_phone,
    validate_public_https_media_url,
)
from app.utils.pagination import build_paginated_result
from app.utils.redis_service import cache_get, cache_set
from app.utils.whatsapp_sender import (
    resolve_active_whatsapp_provider,
    send_whatsapp_with_metadata,
)

# Monotonic progression order so out-of-order webhooks never downgrade status
_STATUS_RANK = {
    WhatsAppDeliveryStatus.PENDING: 0,
    WhatsAppDeliveryStatus.SENT: 1,
    WhatsAppDeliveryStatus.DELIVERED: 2,
    WhatsAppDeliveryStatus.READ: 3,
}


def _safe_epoch_to_utc_naive(ts_val: Any) -> datetime:
    if ts_val is None:
        return utc_now()
    if isinstance(ts_val, datetime):
        if ts_val.tzinfo is not None:
            return ts_val.astimezone(timezone.utc).replace(tzinfo=None)
        return ts_val
    try:
        return datetime.fromtimestamp(float(str(ts_val)), tz=timezone.utc).replace(tzinfo=None)
    except Exception:
        return utc_now()


class WhatsAppService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = WhatsAppRepository(db)
        self.patient_repo = PatientRepository(db)
        self.appointment_repo = AppointmentRepository(db)

    def _begin_savepoint(self):
        """Return an async savepoint context manager when backed by a real AsyncSession."""
        fn = getattr(self.db, "begin_nested", None)
        if callable(fn):
            ctx = fn()
            if hasattr(ctx, "__aenter__"):
                return ctx
            if hasattr(ctx, "close"):
                ctx.close()
        return None

    async def _commit_before_queue(self) -> None:
        """Persist PENDING rows before publishing Celery task IDs so workers never miss uncommitted rows."""
        commit_fn = getattr(self.db, "commit", None)
        if callable(commit_fn):
            res = commit_fn()
            if hasattr(res, "__await__"):
                await res

    @staticmethod
    def _validate_template_usable(template: WhatsAppTemplate | None, template_name: str) -> None:
        if not template:
            raise NotFoundException(f"Template '{template_name}' not found")
        if not template.is_active:
            raise BadRequestException(f"Template '{template_name}' is inactive")
        status = (getattr(template, "approval_status", None) or "").strip().upper()
        if status and status != "APPROVED":
            raise BadRequestException(
                f"Template '{template_name}' is not approved for Meta delivery (status: {status})"
            )

    @staticmethod
    def _serialize_template_payload(
        template: WhatsAppTemplate,
        variables: dict[str, str] | None = None,
        template_params: list[str] | None = None,
        components: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str | None]:
        rendered_body = template.template_body or ""
        if variables:
            for key, value in variables.items():
                rendered_body = rendered_body.replace(f"{{{{{key}}}}}", str(value))

        if components:
            return rendered_body, json.dumps({"components": components})

        if template_params is not None:
            params = [str(p) for p in template_params]
            return rendered_body, json.dumps({"params": params})

        if variables:
            ordered_params: list[str] = []
            var_keys: list[str] | None = None
            if getattr(template, "variables", None):
                try:
                    parsed_vars = json.loads(template.variables)
                    if isinstance(parsed_vars, list):
                        var_keys = [str(v) for v in parsed_vars]
                except Exception:
                    var_keys = None
            if var_keys:
                for k in var_keys:
                    if k in variables:
                        ordered_params.append(str(variables[k]))
            else:
                ordered_params = [str(v) for v in variables.values()]
            if ordered_params:
                return rendered_body, json.dumps({"params": ordered_params})

        return rendered_body, None

    async def send_message(
        self, data: SendMessageRequest, hospital_id: int | None = None
    ) -> WhatsAppMessageResponse:
        effective_hospital_id = hospital_id if hospital_id is not None else getattr(data, "hospital_id", None)

        if getattr(data, "idempotency_key", None):
            existing = await self.repo.get_by_idempotency_key(
                data.idempotency_key, hospital_id=effective_hospital_id
            )
            if existing:
                return WhatsAppMessageResponse.model_validate(existing)

        if data.patient_id:
            patient = await self.patient_repo.get_by_id(data.patient_id, hospital_id=effective_hospital_id)
            if not patient:
                raise NotFoundException("Patient not found")
            if effective_hospital_id is None:
                effective_hospital_id = patient.hospital_id

        hosp_cfg = await self.repo.get_hospital_config(effective_hospital_id)
        active_provider = resolve_active_whatsapp_provider(hosp_cfg)

        if active_provider == "meta":
            try:
                normalize_meta_phone(data.phone_number)
                if data.media_url:
                    validate_public_https_media_url(data.media_url)
            except WhatsAppPermanentError as val_err:
                raise BadRequestException(val_err.message) from val_err

        idem_key = getattr(data, "idempotency_key", None)
        message = WhatsAppMessage(
            hospital_id=effective_hospital_id,
            patient_id=data.patient_id,
            phone_number=data.phone_number,
            message_type=data.message_type,
            message_content=data.message_content,
            media_url=data.media_url,
            provider=active_provider,
            delivery_status=WhatsAppDeliveryStatus.PENDING,
            idempotency_key=idem_key,
        )
        sp = self._begin_savepoint() if idem_key else None
        try:
            if sp is not None:
                async with sp:
                    message = await self.repo.create_message(message)
            else:
                message = await self.repo.create_message(message)
        except IntegrityError:
            if sp is None and callable(getattr(self.db, "rollback", None)):
                await self.db.rollback()
            if idem_key:
                existing = await self.repo.get_by_idempotency_key(
                    idem_key, hospital_id=effective_hospital_id
                )
                if existing:
                    return WhatsAppMessageResponse.model_validate(existing)
            raise

        await self._commit_before_queue()
        await self._queue_send(message.id)
        return WhatsAppMessageResponse.model_validate(message)

    async def send_template(
        self, data: SendTemplateRequest, hospital_id: int | None = None
    ) -> WhatsAppMessageResponse:
        effective_hospital_id = hospital_id if hospital_id is not None else getattr(data, "hospital_id", None)

        if getattr(data, "idempotency_key", None):
            existing = await self.repo.get_by_idempotency_key(
                data.idempotency_key, hospital_id=effective_hospital_id
            )
            if existing:
                return WhatsAppMessageResponse.model_validate(existing)

        if data.patient_id:
            patient = await self.patient_repo.get_by_id(data.patient_id, hospital_id=effective_hospital_id)
            if not patient:
                raise NotFoundException("Patient not found")
            if effective_hospital_id is None:
                effective_hospital_id = patient.hospital_id

        template = await self.repo.get_template(
            data.template_name,
            hospital_id=effective_hospital_id,
            include_inactive=True,
        )
        self._validate_template_usable(template, data.template_name)

        hosp_cfg = await self.repo.get_hospital_config(effective_hospital_id)
        active_provider = resolve_active_whatsapp_provider(hosp_cfg)
        if active_provider == "meta":
            try:
                normalize_meta_phone(data.phone_number)
            except WhatsAppPermanentError as val_err:
                raise BadRequestException(val_err.message) from val_err

        rendered_body, serialized_params = self._serialize_template_payload(
            template,
            variables=data.variables,
            template_params=getattr(data, "template_params", None),
            components=getattr(data, "components", None),
        )
        lang_code = (getattr(data, "language", None) or template.language or "en").strip()

        idem_key = getattr(data, "idempotency_key", None)
        message = WhatsAppMessage(
            hospital_id=effective_hospital_id,
            patient_id=data.patient_id,
            phone_number=data.phone_number,
            message_type="Template",
            message_content=rendered_body,
            template_name=template.template_name,
            template_language=lang_code,
            template_params=serialized_params,
            provider=active_provider,
            delivery_status=WhatsAppDeliveryStatus.PENDING,
            idempotency_key=idem_key,
        )
        sp = self._begin_savepoint() if idem_key else None
        try:
            if sp is not None:
                async with sp:
                    message = await self.repo.create_message(message)
            else:
                message = await self.repo.create_message(message)
        except IntegrityError:
            if sp is None and callable(getattr(self.db, "rollback", None)):
                await self.db.rollback()
            if idem_key:
                existing = await self.repo.get_by_idempotency_key(
                    idem_key, hospital_id=effective_hospital_id
                )
                if existing:
                    return WhatsAppMessageResponse.model_validate(existing)
            raise

        await self._commit_before_queue()
        await self._queue_send(message.id)
        return WhatsAppMessageResponse.model_validate(message)

    async def send_media(
        self, data: SendMediaRequest, hospital_id: int | None = None
    ) -> WhatsAppMessageResponse:
        effective_hospital_id = hospital_id if hospital_id is not None else getattr(data, "hospital_id", None)
        content = data.caption or f"Media: {data.message_type}"
        return await self.send_message(
            SendMessageRequest(
                patient_id=data.patient_id,
                phone_number=data.phone_number,
                message_content=content,
                message_type=data.message_type,
                media_url=data.media_url,
                hospital_id=effective_hospital_id,
                idempotency_key=getattr(data, "idempotency_key", None),
            ),
            hospital_id=effective_hospital_id,
        )

    async def send_reminder(
        self, data: SendReminderRequest, hospital_id: int | None = None
    ) -> WhatsAppMessageResponse:
        effective_hospital_id = hospital_id if hospital_id is not None else getattr(data, "hospital_id", None)
        patient = await self.patient_repo.get_by_id(data.patient_id, hospital_id=effective_hospital_id)
        if not patient:
            raise NotFoundException("Patient not found")
        if effective_hospital_id is None:
            effective_hospital_id = patient.hospital_id

        appointment = await self.appointment_repo.get_by_id(
            data.appointment_id, hospital_id=effective_hospital_id
        )
        if not appointment:
            raise NotFoundException("Appointment not found")

        phone = data.phone_number or patient.phone
        if not phone:
            raise BadRequestException("Patient phone number not available")

        patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or "Patient"
        text = (
            f"Reminder: Your appointment {appointment.appointment_number} is on "
            f"{appointment.appointment_date} at {appointment.appointment_time}. "
            "Reply CONFIRM to confirm."
        )

        # Prefer explicit or configured approved template (required outside 24h window)
        requested_tpl = getattr(data, "template_name", None)
        if requested_tpl:
            return await self.send_template(
                SendTemplateRequest(
                    patient_id=data.patient_id,
                    phone_number=phone,
                    template_name=requested_tpl,
                    template_params=[
                        patient_name,
                        str(appointment.appointment_number),
                        str(appointment.appointment_date),
                        str(appointment.appointment_time),
                    ],
                    hospital_id=effective_hospital_id,
                ),
                hospital_id=effective_hospital_id,
            )

        return await self.send_message(
            SendMessageRequest(
                patient_id=data.patient_id,
                phone_number=phone,
                message_content=text,
                message_type=WhatsAppMessageType.TEXT,
                hospital_id=effective_hospital_id,
            ),
            hospital_id=effective_hospital_id,
        )

    async def broadcast(
        self, data: BroadcastRequest, user_id: int, hospital_id: int | None = None
    ) -> dict:
        effective_hospital_id = hospital_id if hospital_id is not None else getattr(data, "hospital_id", None)
        scheduled_at = data.scheduled_at
        if scheduled_at is not None and scheduled_at.tzinfo is not None:
            scheduled_at = scheduled_at.astimezone(timezone.utc).replace(tzinfo=None)

        template_id = None
        if getattr(data, "template_name", None):
            tpl = await self.repo.get_template(
                data.template_name, hospital_id=effective_hospital_id, include_inactive=True
            )
            self._validate_template_usable(tpl, data.template_name)
            template_id = tpl.id

        campaign = WhatsAppCampaign(
            hospital_id=effective_hospital_id,
            campaign_name=data.campaign_name,
            template_id=template_id,
            message_content=data.message_content,
            status=CampaignStatus.SCHEDULED if scheduled_at else CampaignStatus.RUNNING,
            scheduled_at=scheduled_at,
            total_recipients=len(data.phone_numbers),
            created_by=user_id,
        )
        campaign = await self.repo.create_campaign(campaign)
        await self._commit_before_queue()

        try:
            from app.tasks.whatsapp_tasks import broadcast_campaign

            broadcast_campaign.delay(
                campaign.id,
                data.phone_numbers,
                template_name=getattr(data, "template_name", None),
                template_params=getattr(data, "template_params", None),
            )
        except Exception:
            await self.process_broadcast(
                campaign.id,
                data.phone_numbers,
                template_name=getattr(data, "template_name", None),
                template_params=getattr(data, "template_params", None),
            )

        return {
            "campaign_id": campaign.id,
            "status": campaign.status,
            "total_recipients": campaign.total_recipients,
        }

    async def process_broadcast(
        self,
        campaign_id: int,
        phone_numbers: list[str],
        *,
        template_name: str | None = None,
        template_params: list[str] | None = None,
    ) -> None:
        from sqlalchemy import select

        result = await self.db.execute(select(WhatsAppCampaign).where(WhatsAppCampaign.id == campaign_id))
        campaign = result.scalar_one_or_none()
        if not campaign:
            return

        hosp_cfg = await self.repo.get_hospital_config(campaign.hospital_id)
        active_provider = resolve_active_whatsapp_provider(hosp_cfg)
        serialized_params = json.dumps({"params": template_params}) if template_params else None

        for phone in phone_numbers:
            msg = WhatsAppMessage(
                hospital_id=campaign.hospital_id,
                phone_number=phone,
                message_type="Template" if template_name else WhatsAppMessageType.TEXT,
                message_content=campaign.message_content,
                template_name=template_name,
                template_language="en" if template_name else None,
                template_params=serialized_params,
                provider=active_provider,
                delivery_status=WhatsAppDeliveryStatus.PENDING,
                campaign_id=campaign_id,
            )
            msg = await self.repo.create_message(msg)
            await self.dispatch_message(msg.id, from_celery=False)
            if msg.delivery_status == WhatsAppDeliveryStatus.SENT:
                campaign.sent_count += 1
        campaign.status = CampaignStatus.COMPLETED
        await self.repo.update_campaign(campaign)

    async def dispatch_message(self, message_id: int, *, from_celery: bool = False) -> None:
        message = await self.repo.get_message(message_id)
        if not message:
            return

        # Outgoing Idempotency: prevent duplicate dispatch during Celery retries
        if message.provider_message_id or message.delivery_status in (
            WhatsAppDeliveryStatus.SENT,
            WhatsAppDeliveryStatus.DELIVERED,
            WhatsAppDeliveryStatus.READ,
        ):
            logger.info(
                "Skipping duplicate WhatsApp dispatch for message_id=%s (status=%s, provider_id=%s)",
                message.id,
                message.delivery_status,
                message.provider_message_id,
            )
            return

        hospital_id = getattr(message, "hospital_id", None)
        if hospital_id is None and message.patient_id:
            patient = await self.patient_repo.get_by_id(message.patient_id)
            if patient:
                hospital_id = patient.hospital_id
                message.hospital_id = hospital_id

        hosp_cfg = await self.repo.get_hospital_config(hospital_id)

        # Strictly enforce template policy if template_name is recorded
        tpl_params: list[str] | None = None
        tpl_components: list[dict[str, Any]] | None = None
        if getattr(message, "template_params", None):
            try:
                parsed = json.loads(message.template_params)
                if isinstance(parsed, dict):
                    if isinstance(parsed.get("components"), list):
                        tpl_components = parsed["components"]
                    elif isinstance(parsed.get("params"), list):
                        tpl_params = [str(p) for p in parsed["params"]]
            except Exception:
                tpl_params = None

        if message.template_name:
            tpl_record = await self.repo.get_template(
                message.template_name, hospital_id=hospital_id, include_inactive=True
            )
            if tpl_record is not None:
                try:
                    self._validate_template_usable(tpl_record, message.template_name)
                except Exception as tpl_err:
                    message.delivery_status = WhatsAppDeliveryStatus.FAILED
                    message.error_code = "TEMPLATE_UNAPPROVED"
                    message.failure_reason = str(tpl_err)[:250]
                    await self.repo.update_message(message)
                    await self.repo.add_delivery(
                        MessageDelivery(
                            message_id=message.id,
                            provider=resolve_active_whatsapp_provider(hosp_cfg),
                            status=WhatsAppDeliveryStatus.FAILED,
                            provider_status="TEMPLATE_UNAPPROVED",
                            status_timestamp=utc_now(),
                        )
                    )
                    return

        try:
            outcome = await send_whatsapp_with_metadata(
                phone=message.phone_number,
                message=message.message_content,
                media_url=message.media_url,
                message_type=message.message_type,
                template_name=message.template_name,
                template_params=tpl_params,
                template_language=getattr(message, "template_language", None) or "en",
                template_components=tpl_components,
                allow_sms_fallback=False,
                hospital_config=hosp_cfg,
                raise_on_transient=from_celery,
            )
        except WhatsAppTransientError as trans_err:
            message.provider = resolve_active_whatsapp_provider(hosp_cfg)
            message.error_code = trans_err.error_code
            message.failure_reason = str(trans_err)[:250]
            await self.repo.update_message(message)
            raise

        now = utc_now()
        message.provider = outcome["provider"]
        if outcome["success"]:
            message.sent_at = now
            message.provider_message_id = outcome["message_id"]
            message.delivery_status = WhatsAppDeliveryStatus.SENT
            message.error_code = None
            message.failure_reason = None
        else:
            message.delivery_status = WhatsAppDeliveryStatus.FAILED
            message.error_code = outcome["error_code"]
            message.failure_reason = str(outcome["error"] or "Delivery failed")[:250]

        await self.repo.update_message(message)
        await self.repo.add_delivery(
            MessageDelivery(
                message_id=message.id,
                provider=message.provider,
                status=message.delivery_status,
                provider_status=message.error_code or outcome["provider"],
                status_timestamp=now,
            )
        )

    async def list_messages(
        self,
        page: int = 1,
        size: int = 20,
        patient_id: int | None = None,
        delivery_status: str | None = None,
        hospital_id: int | None = None,
    ):
        skip = (page - 1) * size
        items = await self.repo.list_messages(
            skip=skip,
            limit=size,
            patient_id=patient_id,
            delivery_status=delivery_status,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_messages(
            patient_id=patient_id,
            delivery_status=delivery_status,
            hospital_id=hospital_id,
        )
        return build_paginated_result(
            [WhatsAppMessageResponse.model_validate(m) for m in items], total, page, size
        )

    async def get_delivery_status(
        self, message_id: int, hospital_id: int | None = None
    ) -> DeliveryStatusResponse:
        message = await self.repo.get_message(message_id, hospital_id=hospital_id)
        if not message:
            raise NotFoundException("Message not found")
        events = [
            {
                "status": d.status,
                "provider_status": d.provider_status,
                "provider": getattr(d, "provider", None),
                "timestamp": d.status_timestamp.isoformat(),
            }
            for d in message.delivery_records
        ]
        return DeliveryStatusResponse(
            message_id=message.id,
            delivery_status=message.delivery_status,
            provider=getattr(message, "provider", None),
            provider_message_id=message.provider_message_id,
            error_code=getattr(message, "error_code", None),
            sent_at=message.sent_at,
            delivered_at=message.delivered_at,
            read_at=message.read_at,
            events=events,
        )

    async def get_analytics(self, hospital_id: int | None = None) -> WhatsAppAnalyticsResponse:
        cache_key = f"analytics:whatsapp:{hospital_id if hospital_id is not None else 'global'}"
        cached = await cache_get(cache_key)
        if cached:
            return WhatsAppAnalyticsResponse(**cached)

        counts = await self.repo.delivery_counts(hospital_id=hospital_id)
        total_sent = counts.get("Sent", 0) + counts.get("Delivered", 0) + counts.get("Read", 0)
        total_delivered = counts.get("Delivered", 0) + counts.get("Read", 0)
        total_read = counts.get("Read", 0)
        total_failed = counts.get("Failed", 0)
        total = total_sent or 1

        result = WhatsAppAnalyticsResponse(
            total_sent=total_sent,
            total_delivered=total_delivered,
            total_read=total_read,
            total_failed=total_failed,
            delivery_rate=round(total_delivered / total * 100, 2),
            read_rate=round(total_read / total * 100, 2),
            message_type_breakdown=[
                {"type": t, "count": c} for t, c in await self.repo.message_type_breakdown(hospital_id=hospital_id)
            ],
        )
        await cache_set(cache_key, result.model_dump(), ttl=300)
        return result

    async def _apply_status_transition(
        self,
        message: WhatsAppMessage,
        *,
        provider: str,
        raw_status: str,
        event_ts: datetime,
        raw_payload: dict[str, Any],
        webhook_event_key: str,
        error_code: str | None = None,
        error_detail: str | None = None,
    ) -> dict[str, Any]:
        # Duplicate webhook event check
        if await self.repo.get_delivery_by_webhook_key(webhook_event_key):
            return {"status": "duplicate_ignored", "message_id": message.id}

        st_norm = (raw_status or "").strip().lower()
        target_status: str | None = None
        if st_norm == "sent":
            target_status = WhatsAppDeliveryStatus.SENT
        elif st_norm in ("delivered", "delivery"):
            target_status = WhatsAppDeliveryStatus.DELIVERED
        elif st_norm == "read":
            target_status = WhatsAppDeliveryStatus.READ
        elif st_norm in ("failed", "undelivered"):
            target_status = WhatsAppDeliveryStatus.FAILED

        if target_status is None:
            return {"status": "ignored", "reason": f"unsupported status '{raw_status}'"}

        prev_status = message.delivery_status
        prev_rank = _STATUS_RANK.get(prev_status, -1)

        if target_status == WhatsAppDeliveryStatus.FAILED:
            if prev_rank < _STATUS_RANK[WhatsAppDeliveryStatus.DELIVERED]:
                message.delivery_status = WhatsAppDeliveryStatus.FAILED
                message.error_code = error_code or message.error_code
                msg_fail = error_detail or json.dumps(raw_payload)
                message.failure_reason = msg_fail[:250]
        else:
            new_rank = _STATUS_RANK[target_status]
            if new_rank >= prev_rank:
                message.delivery_status = target_status
            if target_status == WhatsAppDeliveryStatus.SENT and message.sent_at is None:
                message.sent_at = event_ts
            elif target_status == WhatsAppDeliveryStatus.DELIVERED:
                if message.delivered_at is None:
                    message.delivered_at = event_ts
                if message.campaign_id and prev_status not in (
                    WhatsAppDeliveryStatus.DELIVERED,
                    WhatsAppDeliveryStatus.READ,
                ):
                    camp = await self.repo.get_campaign(message.campaign_id)
                    if camp:
                        camp.delivered_count += 1
                        await self.repo.update_campaign(camp)
            elif target_status == WhatsAppDeliveryStatus.READ:
                if message.delivered_at is None:
                    message.delivered_at = event_ts
                if message.read_at is None:
                    message.read_at = event_ts
                if message.campaign_id and prev_status != WhatsAppDeliveryStatus.READ:
                    camp = await self.repo.get_campaign(message.campaign_id)
                    if camp:
                        if prev_status != WhatsAppDeliveryStatus.DELIVERED:
                            camp.delivered_count += 1
                        camp.read_count += 1
                        await self.repo.update_campaign(camp)

        delivery = MessageDelivery(
            message_id=message.id,
            provider=provider,
            status=target_status,
            provider_status=raw_status,
            status_timestamp=event_ts,
            webhook_event_key=webhook_event_key,
            raw_payload=json.dumps(raw_payload),
        )
        sp = self._begin_savepoint()
        try:
            if sp is not None:
                async with sp:
                    await self.repo.add_delivery(delivery)
                    await self.repo.update_message(message)
            else:
                await self.repo.add_delivery(delivery)
                await self.repo.update_message(message)
        except IntegrityError:
            if sp is None:
                await self.db.rollback()
            return {"status": "duplicate_ignored", "message_id": message.id}

        return {"status": "processed", "message_id": message.id, "delivery_status": message.delivery_status}

    async def handle_meta_webhook(self, body: dict[str, Any]) -> dict[str, Any]:
        """
        Process verified Meta Cloud API webhook payload (`statuses` & incoming `messages`).
        Resolves hospital strictly from `metadata.phone_number_id` (never from unverified fields).
        """
        processed = 0
        duplicates = 0
        ignored = 0
        inbound_logged = 0

        entries = body.get("entry") if isinstance(body, dict) else None
        if not isinstance(entries, list):
            return {"status": "ignored", "reason": "no entries"}

        for entry in entries:
            if not isinstance(entry, dict):
                continue
            for change in entry.get("changes", []) or []:
                if not isinstance(change, dict):
                    continue
                value = change.get("value") or {}
                if not isinstance(value, dict):
                    continue

                metadata = value.get("metadata") or {}
                phone_number_id = metadata.get("phone_number_id")
                hosp_cfg = (
                    await self.repo.get_hospital_config_by_phone_number_id(phone_number_id)
                    if phone_number_id
                    else None
                )
                resolved_hospital_id = hosp_cfg.hospital_id if hosp_cfg else None

                # 1. Status Updates (sent / delivered / read / failed)
                for st in value.get("statuses", []) or []:
                    if not isinstance(st, dict):
                        continue
                    wamid = str(st.get("id") or "").strip()
                    status_raw = str(st.get("status") or "").strip()
                    ts_raw = st.get("timestamp")
                    event_ts = _safe_epoch_to_utc_naive(ts_raw)
                    errors = st.get("errors") or []
                    err_code = None
                    err_detail = None
                    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
                        err_code = str(errors[0].get("code")) if errors[0].get("code") is not None else None
                        err_detail = errors[0].get("message") or errors[0].get("title")
                        if not err_detail and isinstance(errors[0].get("error_data"), dict):
                            err_detail = errors[0]["error_data"].get("details")

                    message = (
                        await self.repo.get_by_provider_id(wamid, hospital_id=resolved_hospital_id)
                        if wamid
                        else None
                    )
                    if not message:
                        ignored += 1
                        continue

                    event_key = hashlib.sha256(
                        f"meta:{wamid}:{status_raw.lower()}:{ts_raw}:{err_code or ''}".encode("utf-8")
                    ).hexdigest()

                    outcome = await self._apply_status_transition(
                        message,
                        provider="meta",
                        raw_status=status_raw,
                        event_ts=event_ts,
                        raw_payload=st,
                        webhook_event_key=event_key,
                        error_code=err_code,
                        error_detail=err_detail,
                    )
                    if outcome["status"] == "processed":
                        processed += 1
                    elif outcome["status"] == "duplicate_ignored":
                        duplicates += 1
                    else:
                        ignored += 1

                # 2. Incoming Patient / User Messages
                for inc in value.get("messages", []) or []:
                    if not isinstance(inc, dict):
                        continue
                    inbound_id = str(inc.get("id") or "").strip()
                    from_phone = str(inc.get("from") or "").strip()
                    if not inbound_id or not from_phone:
                        ignored += 1
                        continue

                    inb_key = hashlib.sha256(f"meta:inbound:{inbound_id}".encode("utf-8")).hexdigest()
                    if await self.repo.get_delivery_by_webhook_key(inb_key) or await self.repo.get_by_provider_id(
                        inbound_id, hospital_id=resolved_hospital_id
                    ):
                        duplicates += 1
                        continue

                    inc_ts = _safe_epoch_to_utc_naive(inc.get("timestamp"))
                    inc_type = str(inc.get("type") or "text").lower()
                    inc_body = ""
                    if inc_type == "text" and isinstance(inc.get("text"), dict):
                        inc_body = str(inc["text"].get("body") or "")
                    elif inc_type == "button" and isinstance(inc.get("button"), dict):
                        inc_body = str(inc["button"].get("text") or inc["button"].get("payload") or "")
                    else:
                        inc_body = f"[{inc_type} message]"

                    matched_patient_id = await self.repo.find_patient_by_phone(
                        from_phone, hospital_id=resolved_hospital_id
                    )

                    inbound_msg = WhatsAppMessage(
                        hospital_id=resolved_hospital_id,
                        patient_id=matched_patient_id,
                        phone_number=from_phone[:20],
                        message_type="Inbound",
                        message_content=inc_body or "[empty]",
                        provider="meta",
                        provider_message_id=inbound_id,
                        delivery_status=WhatsAppDeliveryStatus.DELIVERED,
                        delivered_at=inc_ts,
                    )
                    sp_inb = self._begin_savepoint()
                    try:
                        if sp_inb is not None:
                            async with sp_inb:
                                inbound_msg = await self.repo.create_message(inbound_msg)
                                await self.repo.add_delivery(
                                    MessageDelivery(
                                        message_id=inbound_msg.id,
                                        provider="meta",
                                        status=WhatsAppDeliveryStatus.DELIVERED,
                                        provider_status="inbound",
                                        status_timestamp=inc_ts,
                                        webhook_event_key=inb_key,
                                        raw_payload=json.dumps(inc),
                                    )
                                )
                        else:
                            inbound_msg = await self.repo.create_message(inbound_msg)
                            await self.repo.add_delivery(
                                MessageDelivery(
                                    message_id=inbound_msg.id,
                                    provider="meta",
                                    status=WhatsAppDeliveryStatus.DELIVERED,
                                    provider_status="inbound",
                                    status_timestamp=inc_ts,
                                    webhook_event_key=inb_key,
                                    raw_payload=json.dumps(inc),
                                )
                            )
                        inbound_logged += 1
                    except IntegrityError:
                        if sp_inb is None:
                            await self.db.rollback()
                        duplicates += 1

        return {
            "status": "processed",
            "processed": processed,
            "inbound_logged": inbound_logged,
            "duplicates": duplicates,
            "ignored": ignored,
        }

    async def handle_webhook(self, payload: WebhookPayload) -> dict:
        """Backward-compatible webhook handler for legacy Exotel / Twilio flat status callbacks."""
        message = None
        if payload.provider_message_id:
            message = await self.repo.get_by_provider_id(payload.provider_message_id)
        if not message and payload.phone_number:
            messages = await self.repo.list_messages(limit=50)
            message = next((m for m in messages if m.phone_number == payload.phone_number), None)

        if not message:
            return {"status": "ignored", "reason": "message not found"}

        status = payload.status or payload.raw.get("MessageStatus", "")
        now = payload.timestamp or utc_now()
        event_key = hashlib.sha256(
            f"legacy:{message.id}:{payload.provider_message_id or ''}:{status.lower()}:{now.isoformat()}".encode("utf-8")
        ).hexdigest()

        return await self._apply_status_transition(
            message,
            provider=getattr(message, "provider", None) or resolve_active_whatsapp_provider(),
            raw_status=status,
            event_ts=now,
            raw_payload=payload.raw,
            webhook_event_key=event_key,
        )

    async def _queue_send(self, message_id: int) -> None:
        try:
            from app.tasks.whatsapp_tasks import send_message_async

            send_message_async.delay(message_id)
        except Exception:
            await self.dispatch_message(message_id, from_celery=False)
