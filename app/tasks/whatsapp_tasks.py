from app.celery_app import celery_app
from app.core.celery_async import run_celery_async
from app.core.database import AsyncSessionLocal
from app.core.logger import logger
from app.utils.meta_whatsapp_client import WhatsAppTransientError


@celery_app.task(name="app.tasks.whatsapp_tasks.send_message_async", bind=True, max_retries=3)
def send_message_async(self, message_id: int):
    try:
        run_celery_async(_send_message(message_id))
    except WhatsAppTransientError as exc:
        countdown = exc.retry_after_seconds or min(60, 2 ** self.request.retries)
        logger.warning(
            "Transient WhatsApp error for message_id=%s (attempt %s/%s); retrying in %ss: %s",
            message_id,
            self.request.retries + 1,
            self.max_retries,
            countdown,
            exc.message,
        )
        raise self.retry(exc=exc, countdown=countdown)


@celery_app.task(name="app.tasks.whatsapp_tasks.broadcast_campaign", bind=True, max_retries=2)
def broadcast_campaign(
    self,
    campaign_id: int,
    phone_numbers: list[str],
    template_name: str | None = None,
    template_params: list[str] | None = None,
):
    try:
        run_celery_async(
            _broadcast(
                campaign_id,
                phone_numbers,
                template_name=template_name,
                template_params=template_params,
            )
        )
    except WhatsAppTransientError as exc:
        countdown = exc.retry_after_seconds or min(60, 2 ** self.request.retries)
        logger.warning("Transient WhatsApp error on campaign_id=%s; retrying in %ss", campaign_id, countdown)
        raise self.retry(exc=exc, countdown=countdown)


async def _send_message(message_id: int) -> None:
    from app.models.patient_model import Patient
    from app.models.whatsapp_model import WhatsAppMessage
    from app.services.module_service import ModuleService
    from app.services.whatsapp_service import WhatsAppService

    async with AsyncSessionLocal() as db:
        try:
            msg = await db.get(WhatsAppMessage, message_id)
            target_hospital_id = getattr(msg, "hospital_id", None) if msg else None
            if msg and target_hospital_id is None and msg.patient_id:
                patient = await db.get(Patient, msg.patient_id)
                if patient and patient.hospital_id:
                    target_hospital_id = patient.hospital_id

            if msg and target_hospital_id:
                module_service = ModuleService(db)
                if not await module_service.is_module_active(target_hospital_id, "WHATSAPP"):
                    logger.warning(
                        "WhatsApp send aborted: Hospital %s does not have active WHATSAPP module.",
                        target_hospital_id,
                    )
                    msg.delivery_status = "CANCELLED_NOT_ENTITLED"
                    await db.commit()
                    return

            await WhatsAppService(db).dispatch_message(message_id, from_celery=True)
            await db.commit()
        except WhatsAppTransientError:
            await db.commit()
            raise
        except Exception as exc:
            await db.rollback()
            logger.error("WhatsApp send task failed for %s: %s", message_id, exc)
            raise


async def _broadcast(
    campaign_id: int,
    phone_numbers: list[str],
    *,
    template_name: str | None = None,
    template_params: list[str] | None = None,
) -> None:
    from app.models.user_model import User
    from app.models.whatsapp_model import WhatsAppCampaign
    from app.services.module_service import ModuleService
    from app.services.whatsapp_service import WhatsAppService

    async with AsyncSessionLocal() as db:
        try:
            campaign = await db.get(WhatsAppCampaign, campaign_id)
            target_hospital_id = getattr(campaign, "hospital_id", None) if campaign else None
            if campaign and target_hospital_id is None and campaign.created_by:
                creator = await db.get(User, campaign.created_by)
                if creator and creator.hospital_id:
                    target_hospital_id = creator.hospital_id

            if campaign and target_hospital_id:
                if not await ModuleService(db).is_module_active(target_hospital_id, "WHATSAPP"):
                    logger.warning(
                        "WhatsApp broadcast %s aborted: Hospital %s does not have active WHATSAPP module.",
                        campaign_id,
                        target_hospital_id,
                    )
                    return

            await WhatsAppService(db).process_broadcast(
                campaign_id,
                phone_numbers,
                template_name=template_name,
                template_params=template_params,
            )
            await db.commit()
        except Exception as exc:
            await db.rollback()
            logger.error("WhatsApp broadcast failed for campaign %s: %s", campaign_id, exc)
            raise
