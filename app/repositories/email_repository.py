from datetime import date, datetime
from typing import Any
from sqlalchemy import func, select, and_, or_, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.constants import (
    AppointmentStatus,
    EmailCampaignStatus,
    EmailDeliveryStatus,
    EmailSourceType,
)
from app.models.appointment_model import Appointment
from app.models.discharge_model import Discharge
from app.models.doctor_model import Doctor
from app.models.email_model import (
    EmailBatch,
    EmailCampaign,
    EmailDelivery,
    EmailMessage,
    EmailTemplate,
)
from app.models.hospital_model import Hospital
from app.models.patient_model import Patient
from app.schemas.email_schema import (
    EmailBroadcastCounts,
    EmailMessageCounts,
    EmailTemplateCounts,
)
from app.utils.email_language import email_language_aliases, normalize_email_language
from app.utils.pagination import PaginationParams


class EmailRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_patient(self, patient_id: int, hospital_id: int | None = None) -> Patient | None:
        """Fetch patient with optional hospital/tenant isolation."""
        stmt = select(Patient).where(Patient.id == patient_id, Patient.is_deleted.is_(False))
        if hospital_id is not None:
            stmt = stmt.where(Patient.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_doctor(self, doctor_id: int) -> Doctor | None:
        stmt = select(Doctor).where(Doctor.id == doctor_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_hospital(self, hospital_id: int) -> Hospital | None:
        stmt = select(Hospital).where(Hospital.id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_eligible_follow_up(
        self, patient_id: int, hospital_id: int | None = None, today: date | None = None
    ) -> tuple[Appointment | Discharge | None, str, str | None]:
        """
        Check patient follow-up eligibility:
        1. Prioritize upcoming Follow-up appointments (appointment_type in follow_up, follow-up, followup).
        2. Fallback to Discharge follow_up_date.
        3. Check past follow-ups to provide accurate 'Follow-up date has already passed' reason.
        4. Distinguish normal OPD appointments from follow-ups.
        Returns: (record, status_code, reason)
        """
        if today is None:
            today = date.today()

        excluded_statuses = [
            AppointmentStatus.CANCELLED,
            AppointmentStatus.NO_SHOW,
            AppointmentStatus.COMPLETED,
            "Cancelled",
            "cancelled",
            "No Show",
            "no-show",
            "no_show",
            "Completed",
            "completed",
        ]

        # Step 1: Query upcoming follow-up appointments first
        apt_conditions = [
            Appointment.patient_id == patient_id,
            Appointment.appointment_date >= today,
            func.lower(Appointment.appointment_type).in_(["follow_up", "follow-up", "followup"]),
            Appointment.appointment_status.notin_(excluded_statuses),
        ]
        if hospital_id is not None:
            apt_conditions.append(Appointment.hospital_id == hospital_id)

        upcoming_apt_stmt = (
            select(Appointment)
            .options(selectinload(Appointment.doctor), selectinload(Appointment.patient))
            .where(*apt_conditions)
            .order_by(Appointment.appointment_date.asc(), Appointment.appointment_time.asc())
            .limit(1)
        )
        upcoming_apt_res = await self.db.execute(upcoming_apt_stmt)
        upcoming_apt = upcoming_apt_res.scalar_one_or_none()
        if upcoming_apt:
            return (upcoming_apt, "ELIGIBLE_APPOINTMENT", None)

        # Step 1b: Query ANY upcoming active appointment (scheduled, consultation, walk-in, etc.)
        any_apt_conditions = [
            Appointment.patient_id == patient_id,
            Appointment.appointment_date >= today,
            Appointment.appointment_status.notin_(excluded_statuses),
        ]
        if hospital_id is not None:
            any_apt_conditions.append(Appointment.hospital_id == hospital_id)

        any_apt_stmt = (
            select(Appointment)
            .options(selectinload(Appointment.doctor), selectinload(Appointment.patient))
            .where(*any_apt_conditions)
            .order_by(Appointment.appointment_date.asc(), Appointment.appointment_time.asc())
            .limit(1)
        )
        any_apt_res = await self.db.execute(any_apt_stmt)
        any_apt = any_apt_res.scalar_one_or_none()
        if any_apt:
            return (any_apt, "ELIGIBLE_APPOINTMENT", None)

        # Step 2: Query fallback Discharge record
        dc_conditions = [
            Discharge.patient_id == patient_id,
            Discharge.follow_up_date.isnot(None),
            Discharge.discharge_status.notin_(["CANCELLED", "cancelled"]),
        ]
        if hospital_id is not None:
            dc_conditions.append(Discharge.hospital_id == hospital_id)

        upcoming_dc_stmt = (
            select(Discharge)
            .where(and_(*dc_conditions, Discharge.follow_up_date >= today))
            .order_by(Discharge.follow_up_date.asc(), Discharge.id.desc())
            .limit(1)
        )
        upcoming_dc_res = await self.db.execute(upcoming_dc_stmt)
        upcoming_dc = upcoming_dc_res.scalar_one_or_none()
        if upcoming_dc:
            return (upcoming_dc, "ELIGIBLE_DISCHARGE", None)

        # Step 3: Check if there was any past appointment or discharge date
        past_apt_conditions = [
            Appointment.patient_id == patient_id,
            Appointment.appointment_date < today,
            Appointment.appointment_status.notin_([AppointmentStatus.CANCELLED, "Cancelled", "cancelled"]),
        ]
        if hospital_id is not None:
            past_apt_conditions.append(Appointment.hospital_id == hospital_id)

        past_apt_stmt = (
            select(Appointment)
            .where(*past_apt_conditions)
            .order_by(Appointment.appointment_date.desc())
            .limit(1)
        )
        past_apt_res = await self.db.execute(past_apt_stmt)
        past_apt = past_apt_res.scalar_one_or_none()

        past_dc_stmt = (
            select(Discharge)
            .where(
                Discharge.patient_id == patient_id,
                Discharge.follow_up_date < today,
                Discharge.discharge_status.notin_(["CANCELLED", "cancelled"]),
            )
            .order_by(Discharge.follow_up_date.desc())
            .limit(1)
        )
        if hospital_id is not None:
            past_dc_stmt = past_dc_stmt.where(Discharge.hospital_id == hospital_id)
        past_dc_res = await self.db.execute(past_dc_stmt)
        past_dc = past_dc_res.scalar_one_or_none()

        if past_apt or past_dc:
            return (past_apt or past_dc, "PAST_FOLLOW_UP", "Appointment / Follow-up date has already passed")

        return (None, "NO_RECORD", "No valid upcoming appointment or follow-up record found")

    async def get_message_by_idempotency_key(self, idempotency_key: str) -> EmailMessage | None:
        stmt = (
            select(EmailMessage)
            .options(selectinload(EmailMessage.deliveries))
            .where(EmailMessage.idempotency_key == idempotency_key)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_message(self, message: EmailMessage) -> EmailMessage:
        self.db.add(message)
        await self.db.flush()
        await self.db.refresh(message)
        return message

    async def create_delivery(self, message_id: int, status: str, details: str | None = None) -> EmailDelivery:
        delivery = EmailDelivery(message_id=message_id, status=status, details=details)
        self.db.add(delivery)
        await self.db.flush()
        return delivery

    async def create_batch(self, batch: EmailBatch) -> EmailBatch:
        self.db.add(batch)
        await self.db.flush()
        await self.db.refresh(batch)
        return batch

    async def get_batch(self, batch_id: str, hospital_id: int | None = None) -> EmailBatch | None:
        stmt = (
            select(EmailBatch)
            .options(selectinload(EmailBatch.messages))
            .where(EmailBatch.batch_id == batch_id)
        )
        if hospital_id is not None:
            stmt = stmt.where(EmailBatch.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def update_batch_summary(
        self,
        batch_id: str,
        sent_count: int,
        failed_count: int,
        skipped_count: int,
        results_summary: dict[str, Any] | None,
        status: str = "COMPLETED",
    ) -> None:
        stmt = select(EmailBatch).where(EmailBatch.batch_id == batch_id)
        res = await self.db.execute(stmt)
        batch = res.scalar_one_or_none()
        if batch:
            batch.sent_count = sent_count
            batch.failed_count = failed_count
            batch.skipped_count = skipped_count
            batch.results_summary = results_summary
            batch.status = status
            await self.db.flush()

    async def get_template_by_name(
        self, name: str, hospital_id: int | None = None, language: str = "en"
    ) -> EmailTemplate | None:
        # Check hospital-specific template first, fallback to system-wide (hospital_id is null)
        normalized_name = name.strip().lower()
        aliases = email_language_aliases(language) or ((normalize_email_language(language) or "en"),)
        lang_cond = (
            func.lower(EmailTemplate.language).in_(aliases)
            if len(aliases) > 1
            else func.lower(EmailTemplate.language) == aliases[0]
        )
        stmt = select(EmailTemplate).where(
            func.lower(EmailTemplate.name) == normalized_name,
            lang_cond,
            EmailTemplate.is_active.is_(True),
        )
        if hospital_id is not None:
            stmt = stmt.where(or_(EmailTemplate.hospital_id == hospital_id, EmailTemplate.hospital_id.is_(None)))
            stmt = stmt.order_by(EmailTemplate.hospital_id.is_(None), EmailTemplate.hospital_id.desc())
        else:
            stmt = stmt.where(EmailTemplate.hospital_id.is_(None))
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_template_by_name_any_language(
        self, name: str, hospital_id: int | None = None
    ) -> EmailTemplate | None:
        """Fetch an active template by name regardless of language (for dynamic send-time translation)."""
        normalized_name = name.strip().lower()
        stmt = select(EmailTemplate).where(
            func.lower(EmailTemplate.name) == normalized_name,
            EmailTemplate.is_active.is_(True),
        )
        if hospital_id is not None:
            stmt = stmt.where(or_(EmailTemplate.hospital_id == hospital_id, EmailTemplate.hospital_id.is_(None)))
            stmt = stmt.order_by(EmailTemplate.hospital_id.is_(None), EmailTemplate.hospital_id.desc())
        else:
            stmt = stmt.where(EmailTemplate.hospital_id.is_(None))
        result = await self.db.execute(stmt.limit(1))
        return result.scalar_one_or_none()

    async def get_template_by_id(
        self, template_id: int, hospital_id: int | None = None
    ) -> EmailTemplate | None:
        """Fetch an active template by ID within the caller's hospital or system-wide scope."""
        stmt = select(EmailTemplate).where(
            EmailTemplate.id == template_id,
            EmailTemplate.is_active.is_(True),
        )
        if hospital_id is not None:
            stmt = stmt.where(or_(EmailTemplate.hospital_id == hospital_id, EmailTemplate.hospital_id.is_(None)))
        else:
            stmt = stmt.where(EmailTemplate.hospital_id.is_(None))
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_template_for_scope(
        self, name: str, hospital_id: int | None, language: str
    ) -> EmailTemplate | None:
        """Check whether a template with the same name and language exists in this exact hospital/system scope."""
        normalized_name = name.strip().lower()
        aliases = email_language_aliases(language) or ((normalize_email_language(language) or "en"),)
        lang_cond = (
            func.lower(EmailTemplate.language).in_(aliases)
            if len(aliases) > 1
            else func.lower(EmailTemplate.language) == aliases[0]
        )
        stmt = select(EmailTemplate).where(
            func.lower(EmailTemplate.name) == normalized_name,
            lang_cond,
        )
        if hospital_id is not None:
            stmt = stmt.where(EmailTemplate.hospital_id == hospital_id)
        else:
            stmt = stmt.where(EmailTemplate.hospital_id.is_(None))
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_template(self, template: EmailTemplate) -> EmailTemplate:
        self.db.add(template)
        await self.db.flush()
        await self.db.refresh(template)
        return template

    async def create_campaign(self, campaign: EmailCampaign) -> EmailCampaign:
        self.db.add(campaign)
        await self.db.flush()
        await self.db.refresh(campaign)
        return campaign

    async def get_campaign(self, campaign_id: int, hospital_id: int | None = None) -> EmailCampaign | None:
        stmt = select(EmailCampaign).where(EmailCampaign.id == campaign_id)
        if hospital_id is not None:
            stmt = stmt.where(EmailCampaign.hospital_id == hospital_id)
        res = await self.db.execute(stmt)
        return res.scalar_one_or_none()

    async def get_due_scheduled_campaigns(self, now_utc: datetime) -> list[EmailCampaign]:
        stmt = (
            select(EmailCampaign)
            .where(
                EmailCampaign.status == EmailCampaignStatus.SCHEDULED,
                EmailCampaign.scheduled_at <= now_utc,
            )
            .order_by(EmailCampaign.scheduled_at.asc())
        )
        res = await self.db.execute(stmt)
        return list(res.scalars().all())

    async def claim_campaign_for_execution(self, campaign_id: int, now_utc: datetime) -> bool:
        stmt = (
            update(EmailCampaign)
            .where(
                EmailCampaign.id == campaign_id,
                EmailCampaign.status.in_(
                    [EmailCampaignStatus.SCHEDULED, EmailCampaignStatus.QUEUED]
                ),
            )
            .values(status=EmailCampaignStatus.RUNNING, started_at=now_utc)
        )
        res = await self.db.execute(stmt)
        return int(res.rowcount or 0) == 1

    def _build_message_conditions(
        self,
        hospital_id: int | None,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        allowed_source_types: list[str] | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        campaign_id: int | None = None,
        appointment_id: int | None = None,
        discharge_id: int | None = None,
        follow_up_date: date | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Any]:
        conditions: list[Any] = []
        if allowed_source_types:
            conditions.append(EmailMessage.source_type.in_(allowed_source_types))
        if hospital_id is not None:
            conditions.append(EmailMessage.hospital_id == hospital_id)
        if status:
            conditions.append(EmailMessage.status == status)
        if patient_id is not None:
            conditions.append(EmailMessage.patient_id == patient_id)
        if source_type:
            conditions.append(EmailMessage.source_type == source_type)
        if message_type:
            conditions.append(EmailMessage.message_type == message_type)
        if batch_id:
            conditions.append(EmailMessage.batch_id == batch_id.strip())
        if campaign_id is not None:
            conditions.append(EmailMessage.campaign_id == campaign_id)
        if appointment_id is not None:
            conditions.append(EmailMessage.appointment_id == appointment_id)
        if discharge_id is not None:
            conditions.append(EmailMessage.discharge_id == discharge_id)
        if follow_up_date is not None:
            conditions.append(EmailMessage.target_follow_up_date == follow_up_date)
        if recipient_email and recipient_email.strip():
            conditions.append(EmailMessage.recipient_email.ilike(f"%{recipient_email.strip()}%"))
        if search and search.strip():
            term = search.strip()
            conditions.append(
                or_(
                    EmailMessage.recipient_email.ilike(f"%{term}%"),
                    EmailMessage.subject.ilike(f"%{term}%"),
                )
            )
        if start_date:
            conditions.append(EmailMessage.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            conditions.append(EmailMessage.created_at <= datetime.combine(end_date, datetime.max.time()))
        return conditions

    async def _compute_message_counts(self, conditions: list[Any]) -> EmailMessageCounts:
        status_rows = (
            await self.db.execute(
                select(EmailMessage.status, func.count(EmailMessage.id))
                .where(*conditions)
                .group_by(EmailMessage.status)
            )
        ).all()
        source_rows = (
            await self.db.execute(
                select(EmailMessage.source_type, func.count(EmailMessage.id))
                .where(*conditions)
                .group_by(EmailMessage.source_type)
            )
        ).all()
        type_rows = (
            await self.db.execute(
                select(EmailMessage.message_type, func.count(EmailMessage.id))
                .where(*conditions)
                .group_by(EmailMessage.message_type)
            )
        ).all()
        patients_engaged = (
            await self.db.scalar(
                select(func.count(func.distinct(EmailMessage.patient_id))).where(
                    *conditions,
                    EmailMessage.patient_id.isnot(None),
                )
            )
        ) or 0
        opened = (
            await self.db.scalar(
                select(func.count(func.distinct(EmailDelivery.message_id)))
                .join(EmailMessage, EmailDelivery.message_id == EmailMessage.id)
                .where(*conditions, EmailDelivery.status == "OPENED")
            )
        ) or 0

        by_status = {str(k): int(v) for k, v in status_rows if k}
        by_source_type = {str(k): int(v) for k, v in source_rows if k}
        by_message_type = {str(k): int(v) for k, v in type_rows if k}

        sent = by_status.get(EmailDeliveryStatus.SENT.value, 0)
        explicit_delivered = by_status.get(EmailDeliveryStatus.DELIVERED.value, 0)
        pending = by_status.get(EmailDeliveryStatus.PENDING.value, 0)
        queued = by_status.get(EmailDeliveryStatus.QUEUED.value, 0)
        failed = by_status.get(EmailDeliveryStatus.FAILED.value, 0)
        skipped = by_status.get(EmailDeliveryStatus.SKIPPED.value, 0)

        # Direct SMTP sends record EmailDeliveryStatus.SENT upon mail-server acceptance
        # ("SMTP 250 OK - Accepted for delivery") with no separate webhook promotion.
        emails_sent = sent + explicit_delivered
        delivered = emails_sent
        in_queue = pending + queued
        total_tracked = sum(by_status.values())
        delivery_attempts = emails_sent + failed
        delivery_rate = round((delivered / delivery_attempts) * 100, 2) if delivery_attempts else 0.0
        read_rate = round((opened / delivered) * 100, 2) if delivered else 0.0

        return EmailMessageCounts(
            total_tracked=total_tracked,
            emails_sent=emails_sent,
            sent=sent,
            delivered=delivered,
            delivery_rate=delivery_rate,
            read_rate=read_rate,
            opened=int(opened),
            in_queue=in_queue,
            pending=pending,
            queued=queued,
            failed=failed,
            skipped=skipped,
            patients_engaged=int(patients_engaged),
            by_status=by_status,
            by_source_type=by_source_type,
            by_message_type=by_message_type,
        )

    async def _list_filtered_messages(
        self,
        hospital_id: int | None,
        pagination: PaginationParams,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        allowed_source_types: list[str] | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        campaign_id: int | None = None,
        appointment_id: int | None = None,
        discharge_id: int | None = None,
        follow_up_date: date | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[list[EmailMessage], int]:
        conditions = self._build_message_conditions(
            hospital_id=hospital_id,
            status=status,
            patient_id=patient_id,
            source_type=source_type,
            allowed_source_types=allowed_source_types,
            message_type=message_type,
            batch_id=batch_id,
            campaign_id=campaign_id,
            appointment_id=appointment_id,
            discharge_id=discharge_id,
            follow_up_date=follow_up_date,
            recipient_email=recipient_email,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )

        count_stmt = select(func.count(EmailMessage.id)).where(*conditions)
        total_res = await self.db.execute(count_stmt)
        total = total_res.scalar_one()

        stmt = (
            select(EmailMessage)
            .options(selectinload(EmailMessage.deliveries))
            .where(*conditions)
            .order_by(EmailMessage.created_at.desc(), EmailMessage.id.desc())
            .offset(pagination.skip)
            .limit(pagination.size)
        )
        items_res = await self.db.execute(stmt)
        return list(items_res.scalars().all()), total

    async def list_messages(
        self,
        hospital_id: int | None,
        pagination: PaginationParams,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        campaign_id: int | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[list[EmailMessage], int]:
        return await self._list_filtered_messages(
            hospital_id=hospital_id,
            pagination=pagination,
            status=status,
            patient_id=patient_id,
            source_type=source_type,
            message_type=message_type,
            batch_id=batch_id,
            campaign_id=campaign_id,
            recipient_email=recipient_email,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )

    async def get_message_counts(
        self,
        hospital_id: int | None,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        campaign_id: int | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> EmailMessageCounts:
        conditions = self._build_message_conditions(
            hospital_id=hospital_id,
            status=status,
            patient_id=patient_id,
            source_type=source_type,
            message_type=message_type,
            batch_id=batch_id,
            campaign_id=campaign_id,
            recipient_email=recipient_email,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )
        return await self._compute_message_counts(conditions)

    async def get_message_details(self, message_id: int, hospital_id: int | None = None) -> EmailMessage | None:
        stmt = (
            select(EmailMessage)
            .options(selectinload(EmailMessage.deliveries))
            .where(EmailMessage.id == message_id)
        )
        if hospital_id is not None:
            stmt = stmt.where(EmailMessage.hospital_id == hospital_id)
        res = await self.db.execute(stmt)
        return res.scalar_one_or_none()

    async def list_reminders(
        self,
        hospital_id: int | None,
        pagination: PaginationParams,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        appointment_id: int | None = None,
        discharge_id: int | None = None,
        follow_up_date: date | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[list[EmailMessage], int]:
        """List dispatched email reminders (Appointment & Discharge follow-ups) with tenant isolation."""
        reminder_sources = [EmailSourceType.APPOINTMENT.value, EmailSourceType.DISCHARGE.value]
        return await self._list_filtered_messages(
            hospital_id=hospital_id,
            pagination=pagination,
            status=status,
            patient_id=patient_id,
            source_type=source_type,
            allowed_source_types=reminder_sources,
            message_type=message_type,
            batch_id=batch_id,
            appointment_id=appointment_id,
            discharge_id=discharge_id,
            follow_up_date=follow_up_date,
            recipient_email=recipient_email,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )

    async def get_reminder_counts(
        self,
        hospital_id: int | None,
        status: str | None = None,
        patient_id: int | None = None,
        source_type: str | None = None,
        message_type: str | None = None,
        batch_id: str | None = None,
        appointment_id: int | None = None,
        discharge_id: int | None = None,
        follow_up_date: date | None = None,
        recipient_email: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> EmailMessageCounts:
        reminder_sources = [EmailSourceType.APPOINTMENT.value, EmailSourceType.DISCHARGE.value]
        conditions = self._build_message_conditions(
            hospital_id=hospital_id,
            status=status,
            patient_id=patient_id,
            source_type=source_type,
            allowed_source_types=reminder_sources,
            message_type=message_type,
            batch_id=batch_id,
            appointment_id=appointment_id,
            discharge_id=discharge_id,
            follow_up_date=follow_up_date,
            recipient_email=recipient_email,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )
        return await self._compute_message_counts(conditions)

    def _build_template_conditions(
        self,
        hospital_id: int | None,
        language: str | None = None,
        category: str | None = None,
        is_active: bool | None = None,
        scope: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Any]:
        conditions: list[Any] = []
        if scope == "system":
            conditions.append(EmailTemplate.hospital_id.is_(None))
        elif scope == "hospital":
            if hospital_id is not None:
                conditions.append(EmailTemplate.hospital_id == hospital_id)
            else:
                conditions.append(EmailTemplate.hospital_id.isnot(None))
        elif hospital_id is not None:
            conditions.append(or_(EmailTemplate.hospital_id == hospital_id, EmailTemplate.hospital_id.is_(None)))

        if language:
            aliases = email_language_aliases(language)
            if len(aliases) > 1:
                conditions.append(func.lower(EmailTemplate.language).in_(aliases))
            elif aliases:
                conditions.append(func.lower(EmailTemplate.language) == aliases[0])
        if category:
            conditions.append(EmailTemplate.category == category.strip())
        if is_active is not None:
            conditions.append(EmailTemplate.is_active.is_(is_active))
        if search and search.strip():
            term = search.strip()
            conditions.append(
                or_(
                    EmailTemplate.name.ilike(f"%{term}%"),
                    EmailTemplate.subject.ilike(f"%{term}%"),
                )
            )
        if start_date:
            conditions.append(EmailTemplate.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            conditions.append(EmailTemplate.created_at <= datetime.combine(end_date, datetime.max.time()))
        return conditions

    async def list_templates(
        self,
        hospital_id: int | None,
        pagination: PaginationParams,
        language: str | None = None,
        category: str | None = None,
        is_active: bool | None = None,
        scope: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[list[EmailTemplate], int]:
        """List hospital-scoped and system-wide email templates."""
        conditions = self._build_template_conditions(
            hospital_id=hospital_id,
            language=language,
            category=category,
            is_active=is_active,
            scope=scope,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )

        total_res = await self.db.execute(select(func.count(EmailTemplate.id)).where(*conditions))
        total = total_res.scalar_one()

        stmt = (
            select(EmailTemplate)
            .where(*conditions)
            .order_by(EmailTemplate.created_at.desc(), EmailTemplate.id.desc())
            .offset(pagination.skip)
            .limit(pagination.size)
        )
        items_res = await self.db.execute(stmt)
        return list(items_res.scalars().all()), total

    async def get_template_counts(
        self,
        hospital_id: int | None,
        language: str | None = None,
        category: str | None = None,
        is_active: bool | None = None,
        scope: str | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> EmailTemplateCounts:
        conditions = self._build_template_conditions(
            hospital_id=hospital_id,
            language=language,
            category=category,
            is_active=is_active,
            scope=scope,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )
        active_rows = (
            await self.db.execute(
                select(EmailTemplate.is_active, func.count(EmailTemplate.id))
                .where(*conditions)
                .group_by(EmailTemplate.is_active)
            )
        ).all()
        lang_rows = (
            await self.db.execute(
                select(EmailTemplate.language, func.count(EmailTemplate.id))
                .where(*conditions)
                .group_by(EmailTemplate.language)
            )
        ).all()
        cat_rows = (
            await self.db.execute(
                select(EmailTemplate.category, func.count(EmailTemplate.id))
                .where(*conditions, EmailTemplate.category.isnot(None))
                .group_by(EmailTemplate.category)
            )
        ).all()
        system_wide = (
            await self.db.scalar(
                select(func.count(EmailTemplate.id)).where(*conditions, EmailTemplate.hospital_id.is_(None))
            )
        ) or 0
        hospital_custom = (
            await self.db.scalar(
                select(func.count(EmailTemplate.id)).where(*conditions, EmailTemplate.hospital_id.isnot(None))
            )
        ) or 0

        active_map = {bool(k): int(v) for k, v in active_rows}
        active = active_map.get(True, 0)
        inactive = active_map.get(False, 0)

        return EmailTemplateCounts(
            total=active + inactive,
            active=active,
            inactive=inactive,
            system_wide=int(system_wide),
            hospital_custom=int(hospital_custom),
            by_language={str(k): int(v) for k, v in lang_rows if k},
            by_category={str(k): int(v) for k, v in cat_rows if k},
        )

    def _build_broadcast_conditions(
        self,
        hospital_id: int | None,
        status: str | None = None,
        template_id: int | None = None,
        created_by: int | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> list[Any]:
        conditions: list[Any] = []
        if hospital_id is not None:
            conditions.append(EmailCampaign.hospital_id == hospital_id)
        if status:
            conditions.append(EmailCampaign.status == status)
        if template_id is not None:
            conditions.append(EmailCampaign.template_id == template_id)
        if created_by is not None:
            conditions.append(EmailCampaign.created_by == created_by)
        if search and search.strip():
            conditions.append(EmailCampaign.campaign_name.ilike(f"%{search.strip()}%"))
        if start_date:
            conditions.append(EmailCampaign.created_at >= datetime.combine(start_date, datetime.min.time()))
        if end_date:
            conditions.append(EmailCampaign.created_at <= datetime.combine(end_date, datetime.max.time()))
        return conditions

    async def list_broadcasts(
        self,
        hospital_id: int | None,
        pagination: PaginationParams,
        status: str | None = None,
        template_id: int | None = None,
        created_by: int | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[list[EmailCampaign], int]:
        """List broadcast email campaigns with tenant isolation."""
        conditions = self._build_broadcast_conditions(
            hospital_id=hospital_id,
            status=status,
            template_id=template_id,
            created_by=created_by,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )

        total_res = await self.db.execute(select(func.count(EmailCampaign.id)).where(*conditions))
        total = total_res.scalar_one()

        stmt = (
            select(EmailCampaign)
            .where(*conditions)
            .order_by(EmailCampaign.created_at.desc(), EmailCampaign.id.desc())
            .offset(pagination.skip)
            .limit(pagination.size)
        )
        items_res = await self.db.execute(stmt)
        return list(items_res.scalars().all()), total

    async def get_broadcast_counts(
        self,
        hospital_id: int | None,
        status: str | None = None,
        template_id: int | None = None,
        created_by: int | None = None,
        search: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> EmailBroadcastCounts:
        conditions = self._build_broadcast_conditions(
            hospital_id=hospital_id,
            status=status,
            template_id=template_id,
            created_by=created_by,
            search=search,
            start_date=start_date,
            end_date=end_date,
        )
        status_rows = (
            await self.db.execute(
                select(EmailCampaign.status, func.count(EmailCampaign.id))
                .where(*conditions)
                .group_by(EmailCampaign.status)
            )
        ).all()
        sums_row = (
            await self.db.execute(
                select(
                    func.coalesce(func.sum(EmailCampaign.total_recipients), 0),
                    func.coalesce(func.sum(EmailCampaign.sent_count), 0),
                    func.coalesce(func.sum(EmailCampaign.failed_count), 0),
                    func.coalesce(func.sum(EmailCampaign.skipped_count), 0),
                ).where(*conditions)
            )
        ).one()

        by_status = {str(k): int(v) for k, v in status_rows if k}
        return EmailBroadcastCounts(
            total=sum(by_status.values()),
            draft=by_status.get(EmailCampaignStatus.DRAFT.value, 0),
            scheduled=by_status.get(EmailCampaignStatus.SCHEDULED.value, 0),
            queued=by_status.get(EmailCampaignStatus.QUEUED.value, 0),
            running=by_status.get(EmailCampaignStatus.RUNNING.value, 0),
            completed=by_status.get(EmailCampaignStatus.COMPLETED.value, 0),
            failed=by_status.get(EmailCampaignStatus.FAILED.value, 0),
            cancelled=by_status.get(EmailCampaignStatus.CANCELLED.value, 0),
            total_recipients=int(sums_row[0] or 0),
            sent_count=int(sums_row[1] or 0),
            failed_count=int(sums_row[2] or 0),
            skipped_count=int(sums_row[3] or 0),
            by_status=by_status,
        )
