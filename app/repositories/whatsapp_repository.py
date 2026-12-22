from datetime import datetime

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.whatsapp_model import (
    HospitalWhatsAppConfig,
    MessageDelivery,
    WhatsAppAnalytics,
    WhatsAppCampaign,
    WhatsAppMessage,
    WhatsAppTemplate,
)


class WhatsAppRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_hospital_config(self, hospital_id: int | None) -> HospitalWhatsAppConfig | None:
        if hospital_id is None:
            return None
        result = await self.db.execute(
            select(HospitalWhatsAppConfig).where(
                HospitalWhatsAppConfig.hospital_id == hospital_id,
                HospitalWhatsAppConfig.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    async def get_hospital_config_by_phone_number_id(
        self, phone_number_id: str | None
    ) -> HospitalWhatsAppConfig | None:
        if not phone_number_id:
            return None
        result = await self.db.execute(
            select(HospitalWhatsAppConfig).where(
                HospitalWhatsAppConfig.meta_phone_number_id == str(phone_number_id).strip(),
                HospitalWhatsAppConfig.is_active.is_(True),
            )
        )
        return result.scalar_one_or_none()

    async def create_message(self, message: WhatsAppMessage) -> WhatsAppMessage:
        self.db.add(message)
        await self.db.flush()
        await self.db.refresh(message)
        return message

    async def get_message(
        self, message_id: int, hospital_id: int | None = None
    ) -> WhatsAppMessage | None:
        stmt = (
            select(WhatsAppMessage)
            .options(selectinload(WhatsAppMessage.delivery_records))
            .where(WhatsAppMessage.id == message_id)
        )
        if hospital_id is not None:
            stmt = stmt.where(WhatsAppMessage.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_provider_id(
        self, provider_message_id: str, hospital_id: int | None = None
    ) -> WhatsAppMessage | None:
        stmt = select(WhatsAppMessage).where(
            WhatsAppMessage.provider_message_id == provider_message_id
        )
        if hospital_id is not None:
            stmt = stmt.where(WhatsAppMessage.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_by_idempotency_key(
        self, idempotency_key: str, hospital_id: int | None = None
    ) -> WhatsAppMessage | None:
        if not idempotency_key:
            return None
        stmt = select(WhatsAppMessage).where(WhatsAppMessage.idempotency_key == idempotency_key)
        if hospital_id is not None:
            stmt = stmt.where(WhatsAppMessage.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def update_message(self, message: WhatsAppMessage) -> WhatsAppMessage:
        await self.db.flush()
        await self.db.refresh(message)
        return message

    async def add_delivery(self, delivery: MessageDelivery) -> MessageDelivery:
        self.db.add(delivery)
        await self.db.flush()
        await self.db.refresh(delivery)
        return delivery

    async def get_delivery_by_webhook_key(self, webhook_event_key: str) -> MessageDelivery | None:
        if not webhook_event_key:
            return None
        result = await self.db.execute(
            select(MessageDelivery).where(MessageDelivery.webhook_event_key == webhook_event_key)
        )
        return result.scalar_one_or_none()

    async def get_template(
        self,
        template_name: str,
        hospital_id: int | None = None,
        *,
        include_inactive: bool = False,
    ) -> WhatsAppTemplate | None:
        stmt = select(WhatsAppTemplate).where(WhatsAppTemplate.template_name == template_name)
        if not include_inactive:
            stmt = stmt.where(WhatsAppTemplate.is_active.is_(True))
        if hospital_id is not None:
            stmt = stmt.where(
                or_(
                    WhatsAppTemplate.hospital_id == hospital_id,
                    WhatsAppTemplate.hospital_id.is_(None),
                )
            ).order_by(WhatsAppTemplate.hospital_id.is_(None).asc())
        result = await self.db.execute(stmt.limit(1))
        return result.scalars().first()

    async def create_campaign(self, campaign: WhatsAppCampaign) -> WhatsAppCampaign:
        self.db.add(campaign)
        await self.db.flush()
        await self.db.refresh(campaign)
        return campaign

    async def get_campaign(
        self, campaign_id: int, hospital_id: int | None = None
    ) -> WhatsAppCampaign | None:
        stmt = select(WhatsAppCampaign).where(WhatsAppCampaign.id == campaign_id)
        if hospital_id is not None:
            stmt = stmt.where(WhatsAppCampaign.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def update_campaign(self, campaign: WhatsAppCampaign) -> WhatsAppCampaign:
        await self.db.flush()
        await self.db.refresh(campaign)
        return campaign

    async def list_messages(
        self,
        skip: int = 0,
        limit: int = 20,
        patient_id: int | None = None,
        delivery_status: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        hospital_id: int | None = None,
    ) -> list[WhatsAppMessage]:
        query = select(WhatsAppMessage)
        if hospital_id is not None:
            query = query.where(WhatsAppMessage.hospital_id == hospital_id)
        if patient_id:
            query = query.where(WhatsAppMessage.patient_id == patient_id)
        if delivery_status:
            query = query.where(WhatsAppMessage.delivery_status == delivery_status)
        if start:
            query = query.where(WhatsAppMessage.created_at >= start)
        if end:
            query = query.where(WhatsAppMessage.created_at <= end)
        result = await self.db.execute(query.order_by(WhatsAppMessage.created_at.desc()).offset(skip).limit(limit))
        return list(result.scalars().all())

    async def count_messages(
        self,
        patient_id: int | None = None,
        delivery_status: str | None = None,
        start: datetime | None = None,
        end: datetime | None = None,
        hospital_id: int | None = None,
    ) -> int:
        query = select(func.count()).select_from(WhatsAppMessage)
        if hospital_id is not None:
            query = query.where(WhatsAppMessage.hospital_id == hospital_id)
        if patient_id:
            query = query.where(WhatsAppMessage.patient_id == patient_id)
        if delivery_status:
            query = query.where(WhatsAppMessage.delivery_status == delivery_status)
        if start:
            query = query.where(WhatsAppMessage.created_at >= start)
        if end:
            query = query.where(WhatsAppMessage.created_at <= end)
        return await self.db.scalar(query) or 0

    async def message_type_breakdown(self, hospital_id: int | None = None) -> list[tuple[str, int]]:
        stmt = select(WhatsAppMessage.message_type, func.count(WhatsAppMessage.id))
        if hospital_id is not None:
            stmt = stmt.where(WhatsAppMessage.hospital_id == hospital_id)
        result = await self.db.execute(stmt.group_by(WhatsAppMessage.message_type))
        return list(result.all())

    async def delivery_counts(self, hospital_id: int | None = None) -> dict[str, int]:
        statuses = ["Sent", "Delivered", "Read", "Failed", "Pending"]
        counts = {}
        for status in statuses:
            stmt = select(func.count()).select_from(WhatsAppMessage).where(
                WhatsAppMessage.delivery_status == status
            )
            if hospital_id is not None:
                stmt = stmt.where(WhatsAppMessage.hospital_id == hospital_id)
            counts[status] = await self.db.scalar(stmt) or 0
        return counts

    async def find_patient_by_phone(
        self, phone: str, hospital_id: int | None = None
    ) -> int | None:
        from app.models.patient_model import Patient
        import re

        digits = re.sub(r"\D", "", str(phone or ""))
        if not digits:
            return None
        tail = digits[-10:] if len(digits) >= 10 else digits
        stmt = select(Patient.id).where(
            Patient.is_deleted.is_(False),
            Patient.phone.like(f"%{tail}"),
        )
        if hospital_id is not None:
            stmt = stmt.where(Patient.hospital_id == hospital_id)
        res = await self.db.execute(stmt.limit(1))
        return res.scalar_one_or_none()

    async def save_analytics(self, analytics: WhatsAppAnalytics) -> WhatsAppAnalytics:
        self.db.add(analytics)
        await self.db.flush()
        await self.db.refresh(analytics)
        return analytics
