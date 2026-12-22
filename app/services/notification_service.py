import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.exceptions import ForbiddenException, NotFoundException
from app.models.doctor_model import Doctor
from app.models.lab_model import TestOrder, TestResult
from app.models.notification_model import Notification
from app.models.patient_model import Patient
from app.models.role_model import Role
from app.models.user_model import User
from app.repositories.notification_repository import NotificationRepository
from app.schemas.notification_schema import NotificationResponse, UnreadCountResponse
from app.utils.email_sender import send_email
from app.utils.helpers import utc_now
from app.utils.pagination import build_paginated_result
from app.utils.sms_sender import send_sms
from app.tasks.notification_tasks import send_email_async, send_sms_async
from app.utils.whatsapp_sender import send_whatsapp
from app.websocket.notification_socket import notification_manager

logger = logging.getLogger(__name__)


class NotificationService:
    def __init__(self, db: AsyncSession | None = None):
        self.db = db
        self.repo = NotificationRepository(db) if db else None

    @staticmethod
    def _resolve_mapped_whatsapp_template(notification_type: str | None) -> tuple[str | None, str]:
        import json

        raw_map = (getattr(settings, "WHATSAPP_TEMPLATE_MAP_JSON", "") or "").strip()
        if not raw_map or not notification_type:
            return None, "en"
        try:
            mapping = json.loads(raw_map)
        except Exception:
            return None, "en"
        if not isinstance(mapping, dict):
            return None, "en"
        entry = mapping.get(notification_type) or mapping.get(notification_type.upper())
        if isinstance(entry, str) and entry.strip():
            return entry.strip(), "en"
        if isinstance(entry, dict) and entry.get("name"):
            return str(entry["name"]).strip(), str(entry.get("lang") or "en").strip()
        return None, "en"

    @staticmethod
    async def notify_appointment_reminder(
        email: str,
        phone: str | None,
        message: str,
        *,
        hospital_config: Any | None = None,
        template_name: str | None = None,
        template_params: list[str] | None = None,
        template_language: str = "en",
    ):
        try:
            await send_email(email, "Appointment Reminder", message)
        except Exception as exc:
            logger.warning("Appointment reminder email failed: %s", exc)

        if phone:
            try:
                await send_sms(phone, message)
                mapped_tpl, mapped_lang = NotificationService._resolve_mapped_whatsapp_template("APPOINTMENT_REMINDER")
                tpl_name = template_name or mapped_tpl
                tpl_lang = template_language if template_name else mapped_lang
                await send_whatsapp(
                    phone,
                    message,
                    hospital_config=hospital_config,
                    template_name=tpl_name,
                    template_params=template_params,
                    template_language=tpl_lang,
                )
            except Exception as exc:
                logger.warning("Appointment reminder SMS/WhatsApp failed: %s", exc)

    # --- Notification Bell UI API Methods ---
    async def list_user_notifications(
        self,
        user_id: int,
        page: int = 1,
        limit: int = 20,
        is_read: bool | None = None,
        notification_type: str | None = None,
        category: str | None = None,
        hospital_id: int | None = None,
        is_super_admin: bool = False,
        is_hospital_admin: bool = False,
    ) -> dict[str, Any]:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")

        skip = (page - 1) * limit
        items = await self.repo.list_user_notifications(
            user_id=user_id,
            skip=skip,
            limit=limit,
            is_read=is_read,
            notification_type=notification_type,
            category=category,
            hospital_id=hospital_id,
            is_super_admin=is_super_admin,
            is_hospital_admin=is_hospital_admin,
        )
        total = await self.repo.count_user_notifications(
            user_id=user_id,
            is_read=is_read,
            notification_type=notification_type,
            category=category,
            hospital_id=hospital_id,
            is_super_admin=is_super_admin,
            is_hospital_admin=is_hospital_admin,
        )
        responses = [NotificationResponse.model_validate(item) for item in items]
        return build_paginated_result(responses, total, page, limit)

    async def get_unread_count(
        self,
        user_id: int,
        hospital_id: int | None = None,
        is_super_admin: bool = False,
        is_hospital_admin: bool = False,
    ) -> UnreadCountResponse:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")

        count = await self.repo.get_unread_count(
            user_id=user_id,
            hospital_id=hospital_id,
            is_super_admin=is_super_admin,
            is_hospital_admin=is_hospital_admin,
        )
        return UnreadCountResponse(unread_count=count)

    async def get_category_counts(
        self,
        user_id: int,
        hospital_id: int | None = None,
        is_super_admin: bool = False,
        is_hospital_admin: bool = False,
    ) -> dict[str, int]:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")
        return await self.repo.get_category_counts(
            user_id=user_id,
            hospital_id=hospital_id,
            is_super_admin=is_super_admin,
            is_hospital_admin=is_hospital_admin,
        )

    async def mark_as_read(
        self,
        notification_id: int,
        user_id: int,
        hospital_id: int | None = None,
    ) -> NotificationResponse:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")

        notification = await self.repo.get_by_id(notification_id)
        if not notification:
            raise NotFoundException(f"Notification with ID {notification_id} not found")

        if notification.user_id != user_id:
            raise ForbiddenException("You can only access and update your own notifications")

        if (
            hospital_id is not None
            and notification.hospital_id is not None
            and notification.hospital_id != hospital_id
        ):
            raise ForbiddenException("Access denied: Notification belongs to another hospital tenant")

        updated = await self.repo.mark_as_read(notification_id, user_id, hospital_id=hospital_id)
        return NotificationResponse.model_validate(updated)

    async def mark_all_as_read(
        self,
        user_id: int,
        hospital_id: int | None = None,
        is_super_admin: bool = False,
        is_hospital_admin: bool = False,
    ) -> dict[str, Any]:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")

        count = await self.repo.mark_all_as_read(
            user_id=user_id,
            hospital_id=hospital_id,
            is_super_admin=is_super_admin,
            is_hospital_admin=is_hospital_admin,
        )
        return {"message": "All notifications marked as read", "updated_count": count}

    async def _get_user_pref(self, user_id: int, key: str, default: Any = True) -> Any:
        """Read a user preference safely from Redis cache or database without auto-creating or committing."""
        try:
            from app.utils.redis_service import cache_get
            import json
            cached = await cache_get(f"settings:user:{user_id}")
            if cached:
                data = json.loads(cached)
                val = data.get(key)
                if val is not None:
                    return val
        except Exception:
            pass

        if self.db:
            try:
                from app.models.user_preference import UserPreference
                col = getattr(UserPreference, key, None)
                if col is not None:
                    res = await self.db.scalar(select(col).where(UserPreference.user_id == user_id))
                    if res is not None:
                        return res
            except Exception:
                pass

        return default

    # --- Centralized Multichannel Dispatch Engine ---
    async def dispatch_notification(
        self,
        user_id: int,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: int | None = None,
        priority: str = "NORMAL",
        email: str | None = None,
        email_subject: str | None = None,
        email_html: str | None = None,
        phone: str | None = None,
        hospital_id: int | None = None,
    ) -> Notification | None:
        if not self.repo:
            raise ValueError("Database session required for NotificationService DB methods")

        # Automatically resolve recipient's hospital_id if not explicitly provided
        if hospital_id is None and self.db:
            try:
                user_res = await self.db.execute(select(User.hospital_id).where(User.id == user_id))
                hospital_id = user_res.scalar_one_or_none()
            except Exception:
                pass

        # 1. Preference Check for Critical Emergency Alerts
        if notification_type == "PATIENT_EMERGENCY_ALERT":
            crit_pref = await self._get_user_pref(user_id, "critical_emergency_alerts", default=True)
            if not crit_pref:
                logger.info(
                    f"Skipping PATIENT_EMERGENCY_ALERT for user {user_id} "
                    f"due to critical_emergency_alerts preference."
                )
                return None

        # 2. DB Channel (with duplicate checking for same event)
        if await self.repo.exists_duplicate(
            user_id=user_id,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
        ):
            logger.info(
                f"Skipping duplicate notification: user={user_id}, type={notification_type}, "
                f"ref_type={reference_type}, ref_id={reference_id}"
            )
            return None

        notification = Notification(
            user_id=user_id,
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
            is_read=False,
        )

        created = None
        try:
            if self.db and hasattr(self.db, "begin_nested"):
                async with self.db.begin_nested():
                    created = await self.repo.create(notification)
            else:
                created = await self.repo.create(notification)
        except Exception as db_exc:
            logger.warning(f"Failed to persist notification in database for user {user_id}: {db_exc}")
            return None

        if not created:
            return None

        # 2. WebSocket Channel (Real-time Bell UI Push)
        try:
            payload = {
                "type": "notification",
                "data": NotificationResponse.model_validate(created).model_dump(mode="json"),
            }
            await notification_manager.send_to_user(user_id, payload)
        except Exception as e:
            logger.warning(f"Failed to push WebSocket notification to user {user_id}: {e}")

        # 3. Email Channel (Async & Fault-Tolerant)
        if email:
            try:
                subject = email_subject or title
                body = email_html or f"<p>{message}</p>"
                send_email_async.delay(email, subject, body)
            except Exception as e:
                logger.warning(f"Failed to dispatch email notification to {email}: {e}")

        # 4. SMS & WhatsApp Channel (Async & Fault-Tolerant)
        if phone:
            try:
                send_sms_async.delay(phone, message)
            except Exception as e:
                logger.warning(f"Failed to dispatch SMS notification to {phone}: {e}")
            try:
                hosp_cfg = None
                if hospital_id is not None and self.db is not None:
                    try:
                        from app.models.whatsapp_model import HospitalWhatsAppConfig

                        cfg_res = await self.db.execute(
                            select(HospitalWhatsAppConfig).where(
                                HospitalWhatsAppConfig.hospital_id == hospital_id,
                                HospitalWhatsAppConfig.is_active.is_(True),
                            )
                        )
                        candidate_cfg = cfg_res.scalar_one_or_none()
                        if isinstance(candidate_cfg, HospitalWhatsAppConfig):
                            hosp_cfg = candidate_cfg
                    except Exception:
                        hosp_cfg = None

                mapped_tpl, mapped_lang = self._resolve_mapped_whatsapp_template(notification_type)
                tpl_params = [title, message] if mapped_tpl else None
                asyncio.create_task(
                    send_whatsapp(
                        phone,
                        message,
                        hospital_config=hosp_cfg,
                        template_name=mapped_tpl,
                        template_params=tpl_params,
                        template_language=mapped_lang,
                    )
                )
            except Exception as e:
                logger.warning(f"Failed to dispatch WhatsApp notification to {phone}: {e}")

        # 5. Browser Push Channel (Async & Fault-Tolerant via Celery)
        try:
            should_push = await self._get_user_pref(user_id, "push_notifications", default=True)
            if should_push:
                from app.tasks.notification_tasks import send_browser_push_async
                send_browser_push_async.apply_async(args=(user_id, title, message), retry=False)
        except Exception as e:
            logger.warning(f"Failed to dispatch Browser Push for user {user_id}: {e}")

        return created

    # --- Backward-compatible internal helper ---
    async def create_notification_internal(
        self,
        user_id: int,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: int | None = None,
        priority: str = "NORMAL",
    ) -> Notification | None:
        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
        )

    # --- Appointment Notification Helper ---
    async def notify_appointment_confirmation(
        self,
        user_id: int,
        appointment_number: str,
        patient_name: str,
        doctor_name: str,
        appointment_date: str,
        appointment_time: str,
        email: str | None = None,
        phone: str | None = None,
        patient_code: str | None = None,
        hospital_id: int | None = None,
        appointment_id: int | None = None,
    ) -> Notification | None:
        title = "Appointment Confirmed"
        message = f"Your appointment {appointment_number} with Dr. {doctor_name} on {appointment_date} at {appointment_time} has been confirmed."

        patient_id_li = f"<li><strong>Patient ID:</strong> {patient_code}</li>\n            " if patient_code else ""
        if patient_code:
            message += f" Patient ID: {patient_code}"

        email_html = f"""
        <h3>Appointment Confirmation</h3>
        <p>Dear {patient_name},</p>
        <p>Your appointment <strong>#{appointment_number}</strong> has been confirmed.</p>
        <ul>
            {patient_id_li}<li><strong>Doctor:</strong> Dr. {doctor_name}</li>
            <li><strong>Date:</strong> {appointment_date}</li>
            <li><strong>Time:</strong> {appointment_time}</li>
        </ul>
        <p>Thank you for choosing NexaCare HMS.</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="APPOINTMENT_CONFIRMATION",
            reference_type="APPOINTMENT",
            reference_id=appointment_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Appointment Confirmation #{appointment_number}",
            email_html=email_html,
            phone=phone,
            hospital_id=hospital_id,
        )

    # --- Appointment No-Show Notification Helper ---
    async def notify_appointment_no_show(
        self,
        user_id: int,
        appointment_number: str,
        patient_name: str,
        doctor_name: str,
        appointment_date: str,
        appointment_time: str,
        email: str | None = None,
        phone: str | None = None,
        patient_code: str | None = None,
        hospital_id: int | None = None,
        appointment_id: int | None = None,
    ) -> Notification | None:
        title = "Appointment Missed"
        message = f"Your appointment {appointment_number} with Dr. {doctor_name} on {appointment_date} at {appointment_time} was marked as missed. Please contact the hospital if you wish to reschedule."

        patient_id_li = f"<li><strong>Patient ID:</strong> {patient_code}</li>\n            " if patient_code else ""
        if patient_code:
            message += f" Patient ID: {patient_code}"

        email_html = f"""
        <h3>Appointment Missed Notice</h3>
        <p>Dear {patient_name},</p>
        <p>Your appointment <strong>#{appointment_number}</strong> with Dr. {doctor_name} on {appointment_date} at {appointment_time} has been marked as missed (No-Show).</p>
        <ul>
            {patient_id_li}<li><strong>Doctor:</strong> Dr. {doctor_name}</li>
            <li><strong>Date:</strong> {appointment_date}</li>
            <li><strong>Time:</strong> {appointment_time}</li>
        </ul>
        <p>If you would like to reschedule your consultation, please visit the hospital portal or contact reception.</p>
        <p>Thank you for choosing NexaCare HMS.</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="APPOINTMENT_NO_SHOW",
            reference_type="APPOINTMENT",
            reference_id=appointment_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Appointment Missed Notice #{appointment_number}",
            email_html=email_html,
            phone=phone,
            hospital_id=hospital_id,
        )

    # --- Discharge Billing Cleared Notification Helper ---
    async def notify_discharge_billing_cleared(
        self,
        user_id: int,
        discharge_number: str,
        patient_name: str,
        doctor_name: str,
        hospital_id: int | None = None,
        discharge_id: int | None = None,
        email: str | None = None,
        phone: str | None = None,
    ) -> Notification | None:
        title = "Billing Clearance Completed"
        message = f"Billing clearance for patient {patient_name} (Discharge #{discharge_number}) has been completed by the accounts department."

        email_html = f"""
        <h3>Discharge Billing Clearance Completed</h3>
        <p>Dear Dr. {doctor_name},</p>
        <p>This is to notify you that billing clearance for patient <strong>{patient_name}</strong> (Discharge <strong>#{discharge_number}</strong>) has been completed by the accounts department.</p>
        <ul>
            <li><strong>Discharge #:</strong> {discharge_number}</li>
            <li><strong>Patient:</strong> {patient_name}</li>
            <li><strong>Attending Doctor:</strong> Dr. {doctor_name}</li>
            <li><strong>Billing Status:</strong> Cleared</li>
        </ul>
        <p>You may proceed with final medical discharge review when appropriate.</p>
        <p>Thank you for choosing NexaCare HMS.</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="DISCHARGE_BILLING_CLEARED",
            reference_type="DISCHARGE",
            reference_id=discharge_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Discharge Billing Clearance Completed #{discharge_number}",
            email_html=email_html,
            phone=phone,
            hospital_id=hospital_id,
        )

    # --- Lab Sample Rejection Notification Helper ---
    async def notify_lab_sample_rejected(
        self,
        user_id: int,
        sample_code: str,
        order_number: str,
        test_name: str,
        recipient_role: str = "PATIENT",
        patient_name: str | None = None,
        notes: str | None = None,
        hospital_id: int | None = None,
        sample_id: int | None = None,
        email: str | None = None,
        phone: str | None = None,
    ) -> Notification | None:
        title = "Lab Sample Rejected"
        if recipient_role.upper() == "DOCTOR":
            pat_str = f" (Patient: {patient_name})" if patient_name else ""
            message = f"Lab sample {sample_code} for order {order_number}{pat_str} was rejected. Please review or coordinate recollection."
        else:
            message = f"Your lab sample {sample_code} for order {order_number} was rejected by the laboratory. Please contact the hospital or lab reception for recollection."

        notes_li = f"<li><strong>Notes/Reason:</strong> {notes}</li>\n            " if notes else ""

        email_html = f"""
        <h3>Lab Sample Rejection Notice</h3>
        <p>Dear {"Doctor" if recipient_role.upper() == "DOCTOR" else (patient_name or "Patient")},</p>
        <p>The laboratory has marked a sample as rejected for order <strong>#{order_number}</strong> ({test_name}).</p>
        <ul>
            <li><strong>Order #:</strong> {order_number}</li>
            <li><strong>Test:</strong> {test_name}</li>
            <li><strong>Sample Code:</strong> {sample_code}</li>
            {notes_li}<li><strong>Status:</strong> Rejected</li>
        </ul>
        <p>{"Please coordinate recollection or review clinical requirements." if recipient_role.upper() == "DOCTOR" else "Please contact the hospital or laboratory reception to arrange sample recollection."}</p>
        <p>Thank you for choosing NexaCare HMS.</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="LAB_SAMPLE_REJECTED",
            reference_type="SAMPLE",
            reference_id=sample_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Lab Sample Rejected #{order_number} ({sample_code})",
            email_html=email_html,
            phone=phone,
            hospital_id=hospital_id,
        )

    # --- Staff Onboarding Welcome Notification Helper ---
    async def notify_staff_onboarding_welcome(
        self,
        user_id: int,
        full_name: str,
        staff_code: str,
        role_name: str,
        department_name: str | None = None,
        hospital_id: int | None = None,
        staff_id: int | None = None,
        email: str | None = None,
        phone: str | None = None,
    ) -> Notification | None:
        title = "Welcome to NexaCare"
        dept_str = f" in {department_name}" if department_name else ""
        message = f"Welcome {full_name}! Your staff profile has been created with role {role_name}{dept_str} and Staff Code {staff_code}."

        dept_li = f"<li><strong>Department:</strong> {department_name}</li>\n            " if department_name else ""

        email_html = f"""
        <h3>Welcome to NexaCare HMS</h3>
        <p>Dear {full_name},</p>
        <p>Welcome to the team! Your staff account has been successfully created in NexaCare HMS.</p>
        <ul>
            <li><strong>Full Name:</strong> {full_name}</li>
            <li><strong>Staff Code:</strong> {staff_code}</li>
            <li><strong>Role:</strong> {role_name}</li>
            {dept_li}<li><strong>Account Status:</strong> Active</li>
        </ul>
        <p>You may log in to the NexaCare portal using your registered email address.</p>
        <p>Welcome aboard!</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="STAFF_ONBOARDING_WELCOME",
            reference_type="STAFF",
            reference_id=staff_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Welcome to NexaCare — Profile Created ({staff_code})",
            email_html=email_html,
            phone=phone,
            hospital_id=hospital_id,
        )

    # --- Doctor Appointment Reminder Helper ---
    async def notify_doctor_appointment_reminder(
        self,
        user_id: int,
        appointment_id: int,
        appointment_number: str,
        patient_name: str,
        appointment_date: str,
        appointment_time: str,
        email: str | None = None,
        phone: str | None = None,
    ) -> Notification | None:
        title = "Upcoming Appointment Reminder"
        message = f"Reminder: You have an upcoming appointment #{appointment_number} with Patient {patient_name} scheduled on {appointment_date} at {appointment_time}."

        email_html = f"""
        <h3>Upcoming Appointment Reminder</h3>
        <p>Dear Doctor,</p>
        <p>You have an upcoming appointment scheduled:</p>
        <ul>
            <li><strong>Appointment #:</strong> {appointment_number}</li>
            <li><strong>Patient:</strong> {patient_name}</li>
            <li><strong>Date:</strong> {appointment_date}</li>
            <li><strong>Time:</strong> {appointment_time}</li>
        </ul>
        <p>Please be ready for consultation.</p>
        """

        return await self.dispatch_notification(
            user_id=user_id,
            title=title,
            message=message,
            notification_type="DOCTOR_APPOINTMENT_REMINDER",
            reference_type="APPOINTMENT",
            reference_id=appointment_id,
            priority="NORMAL",
            email=email,
            email_subject=f"Reminder: Upcoming Appointment #{appointment_number} with {patient_name}",
            email_html=email_html,
            phone=phone,
        )

    async def process_doctor_appointment_reminders(self) -> int:
        if not self.db or not self.repo:
            return 0

        from datetime import date, datetime
        from app.models.appointment_model import Appointment
        from app.core.constants import AppointmentStatus

        reminder_minutes = getattr(settings, "DOCTOR_APPOINTMENT_REMINDER_MINUTES", 30)
        today = date.today()

        excluded_statuses = [
            AppointmentStatus.CANCELLED,
            AppointmentStatus.COMPLETED,
            "cancelled",
            "completed",
            "no_show",
            "no-show",
        ]

        stmt = (
            select(Appointment)
            .options(
                selectinload(Appointment.doctor),
                selectinload(Appointment.patient),
            )
            .where(
                Appointment.appointment_status.notin_(excluded_statuses),
                Appointment.appointment_date >= today,
            )
        )
        res = await self.db.execute(stmt)
        appointments = res.scalars().all()

        if not appointments:
            return 0

        created_count = 0
        now = utc_now()

        for appt in appointments:
            if not appt.doctor or not appt.doctor.user_id:
                continue

            appt_datetime = datetime.combine(appt.appointment_date, appt.appointment_time)
            time_diff = (appt_datetime - now.replace(tzinfo=None)).total_seconds() / 60.0

            if -15 <= time_diff <= reminder_minutes:
                patient_name = f"{appt.patient.first_name} {appt.patient.last_name}".strip() if appt.patient else "Patient"
                doctor_user_id = appt.doctor.user_id
                doctor_email = appt.doctor.email
                doctor_phone = appt.doctor.phone

                notif = await self.notify_doctor_appointment_reminder(
                    user_id=doctor_user_id,
                    appointment_id=appt.id,
                    appointment_number=appt.appointment_number,
                    patient_name=patient_name,
                    appointment_date=str(appt.appointment_date),
                    appointment_time=str(appt.appointment_time),
                    email=doctor_email,
                    phone=doctor_phone,
                )
                if notif:
                    created_count += 1

        return created_count

    # --- Feature 1: Lab Critical Value Alert ---
    async def create_critical_value_alert(self, result: TestResult, order: TestOrder) -> Notification | None:
        if not self.db or not self.repo:
            return None

        if not result.is_critical:
            return None

        patient_name = "Unknown Patient"
        if order.patient_id:
            pat_res = await self.db.execute(
                select(Patient).where(Patient.id == order.patient_id, Patient.is_deleted.is_(False))
            )
            patient = pat_res.scalar_one_or_none()
            if patient:
                patient_name = f"{patient.first_name} {patient.last_name}".strip()

        test_name = "Lab Test"
        if hasattr(order, "lab_test") and order.lab_test:
            test_name = order.lab_test.test_name
        elif order.lab_test_id:
            from app.models.lab_model import LabTest
            lt_res = await self.db.execute(
                select(LabTest).where(LabTest.id == order.lab_test_id)
            )
            lt = lt_res.scalar_one_or_none()
            if lt:
                test_name = lt.test_name

        title = "Critical Lab Result"
        message = f"Critical value detected for {test_name} (Parameter: {result.parameter_name}, Value: {result.result_value}) of Patient {patient_name}."
        hospital_id = getattr(order, "hospital_id", None)

        doctor_notif = None
        if order.doctor_id:
            doc_res = await self.db.execute(
                select(Doctor).where(Doctor.id == order.doctor_id, Doctor.is_deleted.is_(False))
            )
            doctor = doc_res.scalar_one_or_none()
            if doctor and doctor.user_id:
                doctor_notif = await self.dispatch_notification(
                    user_id=doctor.user_id,
                    title=title,
                    message=message,
                    notification_type="CRITICAL_VALUE",
                    reference_type="TEST_RESULT",
                    reference_id=result.id,
                    priority="HIGH",
                    email=doctor.email,
                    email_subject=f"URGENT: Critical Lab Result - {patient_name}",
                    phone=doctor.phone,
                    hospital_id=hospital_id,
                )
            else:
                logger.warning(f"Doctor ID {order.doctor_id} has no valid user_id; skipping doctor critical alert.")
        else:
            logger.warning(f"TestOrder {order.id} has no assigned doctor; skipping doctor critical alert.")

        lab_notifs = await self.notify_lab_technicians(
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type="CRITICAL_VALUE",
            reference_type="TEST_RESULT",
            reference_id=result.id,
            priority="HIGH",
        )
        return doctor_notif or (lab_notifs[0] if lab_notifs else None)

    # --- Feature 2: Lab Pending Test Reminder ---
    async def process_pending_test_reminders(self) -> int:
        if not self.db or not self.repo:
            return 0

        threshold_hours = getattr(settings, "LAB_PENDING_TEST_THRESHOLD_HOURS", 24)
        threshold_dt = utc_now() - timedelta(hours=threshold_hours)
        excluded_statuses = ["completed", "approved", "cancelled"]

        stmt = (
            select(TestOrder)
            .options(selectinload(TestOrder.lab_test))
            .where(
                TestOrder.is_deleted.is_(False),
                func.lower(TestOrder.status).notin_(excluded_statuses),
                TestOrder.ordered_at <= threshold_dt,
            )
        )
        res = await self.db.execute(stmt)
        pending_orders = res.scalars().all()

        if not pending_orders:
            return 0

        tech_cache: dict[int | None, list[User]] = {}
        created_count = 0
        for order in pending_orders:
            order_hid = getattr(order, "hospital_id", None)
            if order_hid not in tech_cache:
                tech_cache[order_hid] = await self._get_active_users_by_role(
                    role_names=(
                        "lab technician",
                        "lab_technician",
                        "lab-technician",
                        "labtech",
                        "lab user",
                        "lab_user",
                    ),
                    base_role_type="LAB_TECHNICIAN",
                    hospital_id=order_hid,
                )

            lab_techs = tech_cache[order_hid]
            if not lab_techs:
                continue

            patient_name = "Unknown Patient"
            if order.patient_id:
                pat_res = await self.db.execute(
                    select(Patient).where(Patient.id == order.patient_id, Patient.is_deleted.is_(False))
                )
                patient = pat_res.scalar_one_or_none()
                if patient:
                    patient_name = f"{patient.first_name} {patient.last_name}".strip()

            test_name = order.lab_test.test_name if order.lab_test else "Lab Test"
            title = "Pending Test Reminder"
            message = f"{test_name} for Patient {patient_name} is still pending."

            for tech in lab_techs:
                notif = await self.dispatch_notification(
                    user_id=tech.id,
                    title=title,
                    message=message,
                    notification_type="PENDING_TEST",
                    reference_type="TEST_ORDER",
                    reference_id=order.id,
                    priority="NORMAL",
                    email=tech.email,
                    hospital_id=tech.hospital_id or order_hid,
                )
                if notif:
                    created_count += 1

        return created_count

    async def create_critical_patient_alert(
        self,
        patient_id: int,
        message: str,
        reference_type: str = "PATIENT",
        reference_id: int | None = None,
    ) -> list[Notification]:
        if not self.db:
            return []

        from app.models.nurse_model import NursePatientAssignment, Nurse
        from app.models.user_model import User
        from sqlalchemy import select

        query = (
            select(User)
            .join(Nurse, Nurse.user_id == User.id)
            .join(NursePatientAssignment, NursePatientAssignment.nurse_id == Nurse.id)
            .where(
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active",
                User.is_active.is_(True)
            )
        )
        result = await self.db.execute(query)
        nurses = result.scalars().all()

        notifications = []
        for nurse_user in nurses:
            notif = await self.dispatch_notification(
                user_id=nurse_user.id,
                title="Critical Patient Alert",
                message=message,
                notification_type="CRITICAL_PATIENT_ALERT",
                reference_type=reference_type,
                reference_id=reference_id or patient_id,
                priority="HIGH",
                email=nurse_user.email,
                phone=nurse_user.phone,
            )
            if notif:
                notifications.append(notif)
        return notifications

    async def process_medication_reminders(self) -> int:
        if not self.db:
            return 0

        reminder_minutes = getattr(settings, "MEDICATION_REMINDER_MINUTES", 15)

        from datetime import timezone, timedelta, time
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist_tz)
        today_ist = now_ist.date()
        now_naive = now_ist.replace(tzinfo=None)

        from app.models.nurse_model import NursePrescription, NurseMedicationLog, Nurse, NursePatientAssignment
        from app.models.patient_model import Patient
        from app.models.user_model import User
        import json

        stmt = (
            select(NursePrescription)
            .options(selectinload(NursePrescription.patient))
            .where(
                NursePrescription.status == "active",
                NursePrescription.start_date <= today_ist,
                NursePrescription.end_date >= today_ist,
            )
        )
        res = await self.db.execute(stmt)
        prescriptions = res.scalars().all()

        if not prescriptions:
            return 0

        created_count = 0
        for presc in prescriptions:
            patient_name = f"{presc.patient.first_name} {presc.patient.last_name}".strip() if presc.patient else "Patient"

            time_of_day = json.loads(presc.time_of_day) if presc.time_of_day else ["Morning"]
            times = json.loads(presc.times) if presc.times else {}

            for slot in time_of_day:
                slot_time_str = times.get(slot, "08:00 AM")
                try:
                    t = datetime.strptime(slot_time_str, "%I:%M %p").time()
                except ValueError:
                    try:
                        t = datetime.strptime(slot_time_str, "%H:%M").time()
                    except ValueError:
                        continue

                scheduled_dt = datetime.combine(today_ist, t)
                time_diff_minutes = (scheduled_dt - now_naive).total_seconds() / 60.0

                if -5 <= time_diff_minutes <= reminder_minutes:
                    today_start = datetime.combine(today_ist, time.min)
                    today_end = datetime.combine(today_ist, time.max)

                    log_stmt = select(NurseMedicationLog).where(
                        NurseMedicationLog.prescription_id == presc.id,
                        NurseMedicationLog.time_of_day_slot == slot,
                        NurseMedicationLog.timestamp.between(today_start, today_end),
                        NurseMedicationLog.status.in_(["Administered", "Missed"])
                    )
                    log_res = await self.db.execute(log_stmt)
                    if log_res.scalars().all():
                        continue

                    nurse_stmt = (
                        select(User)
                        .join(Nurse, Nurse.user_id == User.id)
                        .join(NursePatientAssignment, NursePatientAssignment.nurse_id == Nurse.id)
                        .where(
                            NursePatientAssignment.patient_id == presc.patient_id,
                            NursePatientAssignment.status == "Active",
                            User.is_active.is_(True)
                        )
                    )
                    nurse_res = await self.db.execute(nurse_stmt)
                    assigned_nurses = nurse_res.scalars().all()

                    for nurse_user in assigned_nurses:
                        title = "Medication Reminder"
                        message = f"Medication reminder: Please administer {presc.medicine_name} ({presc.dosage}) to patient {patient_name} scheduled for {slot} ({slot_time_str})."

                        dup_stmt = select(func.count(Notification.id)).where(
                            Notification.user_id == nurse_user.id,
                            Notification.notification_type == "MEDICATION_REMINDER",
                            Notification.reference_type == "MEDICATION",
                            Notification.reference_id == presc.id,
                            Notification.message == message,
                            Notification.created_at >= today_start
                        )
                        dup_res = await self.db.execute(dup_stmt)
                        if (dup_res.scalar() or 0) > 0:
                            continue

                        notif = await self.dispatch_notification(
                            user_id=nurse_user.id,
                            title=title,
                            message=message,
                            notification_type="MEDICATION_REMINDER",
                            reference_type="MEDICATION",
                            reference_id=presc.id,
                            priority="NORMAL",
                            email=nurse_user.email,
                            phone=nurse_user.phone
                        )
                        if notif:
                            created_count += 1

        return created_count

    async def notify_doctor_instruction(
        self,
        patient_id: int,
        message: str,
        reference_id: int | None = None,
    ) -> list[Notification]:
        if not self.db:
            return []

        from app.models.nurse_model import NursePatientAssignment, Nurse
        from app.models.user_model import User

        query = (
            select(User)
            .join(Nurse, Nurse.user_id == User.id)
            .join(NursePatientAssignment, NursePatientAssignment.nurse_id == Nurse.id)
            .where(
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active",
                User.is_active.is_(True)
            )
        )
        result = await self.db.execute(query)
        nurses = result.scalars().all()

        notifications = []
        for nurse_user in nurses:
            dup_stmt = select(func.count(Notification.id)).where(
                Notification.user_id == nurse_user.id,
                Notification.notification_type == "DOCTOR_INSTRUCTION",
                Notification.message == message,
                Notification.is_deleted.is_(False)
            )
            dup_res = await self.db.execute(dup_stmt)
            if (dup_res.scalar() or 0) > 0:
                continue

            notif = await self.dispatch_notification(
                user_id=nurse_user.id,
                title="Doctor's Instruction",
                message=message,
                notification_type="DOCTOR_INSTRUCTION",
                reference_type="PATIENT",
                reference_id=reference_id or patient_id,
                priority="NORMAL",
                email=nurse_user.email,
                phone=nurse_user.phone,
            )
            if notif:
                notifications.append(notif)
        return notifications

    async def _get_active_users_by_role(
        self,
        role_names: tuple[str, ...],
        base_role_type: str,
        hospital_id: int | None = None,
        strict_hospital: bool = False,
    ) -> list[User]:
        """Return deduplicated active users matching role names or base_role_type within the tenant."""
        if not self.db:
            return []
        if strict_hospital and hospital_id is None:
            return []
        from sqlalchemy import or_
        from app.models.user_model import User
        from app.models.role_model import Role

        query = (
            select(User)
            .join(Role, User.role_id == Role.id)
            .where(
                or_(
                    func.lower(Role.name).in_(role_names),
                    func.upper(Role.base_role_type) == base_role_type.upper(),
                ),
                User.is_active.is_(True),
            )
        )
        if hospital_id is not None:
            if strict_hospital:
                query = query.where(User.hospital_id == hospital_id)
            else:
                query = query.where(
                    or_(
                        User.hospital_id == hospital_id,
                        User.hospital_id.is_(None),
                    )
                )

        result = await self.db.execute(query)
        return list({u.id: u for u in result.scalars().all()}.values())

    async def _notify_role_users(
        self,
        role_names: tuple[str, ...],
        base_role_type: str,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: int | None = None,
        priority: str = "NORMAL",
        exclude_user_ids: set[int] | None = None,
        strict_hospital: bool = False,
    ) -> list[Notification]:
        """Dispatch a notification to all active tenant users belonging to a canonical role or archetype."""
        users = await self._get_active_users_by_role(
            role_names=role_names,
            base_role_type=base_role_type,
            hospital_id=hospital_id,
            strict_hospital=strict_hospital,
        )
        notifications = []
        skip_ids = exclude_user_ids or set()
        for recipient in users:
            if recipient.id in skip_ids:
                continue
            notif = await self.dispatch_notification(
                user_id=recipient.id,
                title=title,
                message=message,
                notification_type=notification_type,
                reference_type=reference_type,
                reference_id=reference_id,
                priority=priority,
                hospital_id=recipient.hospital_id or hospital_id,
            )
            if notif:
                notifications.append(notif)
        return notifications

    async def notify_accountants(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: int | None = None,
        priority: str = "NORMAL",
    ) -> list[Notification]:
        """Dispatch a notification to all active Accountants in the tenant hospital."""
        return await self._notify_role_users(
            role_names=("accountant",),
            base_role_type="ACCOUNTANT",
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
        )

    async def notify_receptionists(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str = "APPOINTMENT",
        reference_type: str = "APPOINTMENT",
        reference_id: int | None = None,
        priority: str = "NORMAL",
    ) -> list[Notification]:
        """Dispatch a notification to all active Receptionists in the tenant hospital."""
        return await self._notify_role_users(
            role_names=("receptionist",),
            base_role_type="RECEPTIONIST",
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
        )

    async def notify_pharmacists(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str = "PHARMACY",
        reference_type: str = "PHARMACY",
        reference_id: int | None = None,
        priority: str = "NORMAL",
    ) -> list[Notification]:
        """Dispatch a notification to all active Pharmacists in the tenant hospital."""
        return await self._notify_role_users(
            role_names=("pharmacist",),
            base_role_type="PHARMACIST",
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
        )

    async def notify_lab_technicians(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str = "LAB_REPORT",
        reference_type: str = "LAB_REPORT",
        reference_id: int | None = None,
        priority: str = "NORMAL",
        exclude_user_ids: set[int] | None = None,
    ) -> list[Notification]:
        """Dispatch a notification to all active Lab Technicians in the tenant hospital."""
        return await self._notify_role_users(
            role_names=(
                "lab technician",
                "lab_technician",
                "lab-technician",
                "labtech",
                "lab user",
                "lab_user",
            ),
            base_role_type="LAB_TECHNICIAN",
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
            exclude_user_ids=exclude_user_ids,
        )

    async def notify_hospital_admins(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str | None = None,
        reference_id: int | None = None,
        priority: str = "NORMAL",
        exclude_user_ids: set[int] | None = None,
    ) -> list[Notification]:
        """Dispatch a notification to all active Hospital Admins strictly within the tenant hospital."""
        return await self._notify_role_users(
            role_names=("hospital admin", "hospital_admin"),
            base_role_type="HOSPITAL_ADMIN",
            hospital_id=hospital_id,
            title=title,
            message=message,
            notification_type=notification_type,
            reference_type=reference_type,
            reference_id=reference_id,
            priority=priority,
            exclude_user_ids=exclude_user_ids,
            strict_hospital=True,
        )

    async def notify_patient_registered(
        self,
        hospital_id: int | None,
        patient_id: int,
        patient_name: str,
        patient_code: str,
    ) -> list[Notification]:
        """Notify all active Hospital Admins in the same hospital when a new patient registers."""
        display_name = (patient_name or "").strip() or patient_code
        return await self.notify_hospital_admins(
            hospital_id=hospital_id,
            title="New Patient Registered",
            message=f"New patient {display_name} ({patient_code}) has been registered.",
            notification_type="PATIENT_REGISTERED",
            reference_type="PATIENT",
            reference_id=patient_id,
            priority="NORMAL",
        )


