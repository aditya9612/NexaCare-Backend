from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import AppointmentStatus, BookingSource
from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException, NotFoundException
from app.models.appointment_model import Appointment
from app.repositories.appointment_repository import AppointmentRepository
from app.repositories.audit_repository import AuditRepository
from app.repositories.discharge_repository import DischargeRepository
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.patient_repository import PatientRepository
from app.schemas.appointment_schema import (
    AppointmentCreate,
    AppointmentResponse,
    AppointmentUpdate,
    CancelRequest,
    ConfirmRequest,
    RescheduleRequest,
    TokenResponse,
    ConfirmedVisitResponse,
    ScheduledDoctorResponse,
    AdmitRecommendationRequest,
    AdmitRecommendationResponse,
    PendingAdmissionItem,
    PendingAdmissionPatientInfo,
    PendingAdmissionDoctorInfo,
    EmergencyTriageRequest,
    EmergencyDispositionRequest,
)
from app.utils.helpers import generate_appointment_number
from app.utils.pagination import build_paginated_result

_EXCEL_CONTROL_AND_WS = "".join(chr(c) for c in range(33)) + "\x7f"


def sanitize_excel_cell(val: Any) -> Any:
    """
    Sanitize values written to Excel cells to prevent Formula Injection (CWE-1236).
    If a string value (after stripping leading whitespace and ASCII control characters)
    starts with a formula trigger character ('=', '+', '-', '@'), prepend a single quote (')
    so that spreadsheet applications treat it strictly as literal text.
    Numeric values (int, float, Decimal), booleans, dates, and None are preserved.
    """
    if val is None:
        return val
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float, Decimal)):
        return val
    if isinstance(val, (date, datetime, time)):
        return val

    s = str(val)
    stripped = s.lstrip(_EXCEL_CONTROL_AND_WS)
    if stripped and stripped[0] in ("=", "+", "-", "@"):
        return f"'{s}"
    return s


class AppointmentService:
    sanitize_excel_cell = staticmethod(sanitize_excel_cell)
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = AppointmentRepository(db)
        self.patient_repo = PatientRepository(db)
        self.audit_repo = AuditRepository(db)
        from app.services.booking_validation_service import BookingValidationService
        self.validation_service = BookingValidationService(db)
        self.audit_repo = AuditRepository(db)
        self.doctor_repo = DoctorRepository(db)
        self.discharge_repo = DischargeRepository(db)

    def _validate_future_datetime(self, appointment_date: date, appointment_time: time) -> tuple[date, time]:
        from datetime import timezone, timedelta

        ist_tz = timezone(timedelta(hours=5, minutes=30))
        now_ist = datetime.now(ist_tz)
        today_ist = now_ist.date()

        if appointment_time is not None:
            if appointment_time.tzinfo is not None:
                import datetime as dt_module
                appt_dt = dt_module.datetime.combine(appointment_date, appointment_time)
                appt_dt_ist = appt_dt.astimezone(ist_tz)
                appointment_date = appt_dt_ist.date()
                appointment_time = appt_dt_ist.time().replace(tzinfo=None)

        if appointment_date < today_ist:
            raise BadRequestException("Cannot book or reschedule an appointment for a past date")

        if appointment_date == today_ist and appointment_time is not None:
            appointment_time_naive = appointment_time.replace(tzinfo=None)
            now_time_ist_naive = now_ist.time().replace(tzinfo=None)
            if appointment_time_naive < now_time_ist_naive:
                raise BadRequestException(
                    "Cannot book or reschedule an appointment for a past time slot today"
                )

        return appointment_date, appointment_time

    async def _validate_entities(
        self,
        patient_id: int,
        doctor_id: int,
        hospital_id: int | None = None,
        *,
        allow_unscoped_patient: bool = False,
    ) -> None:
        patient = await self.patient_repo.get_by_id(
            patient_id,
            hospital_id=None if allow_unscoped_patient else hospital_id,
        )
        if not patient:
            raise NotFoundException("Patient not found")
        if (
            allow_unscoped_patient
            and hospital_id is not None
            and patient.hospital_id is not None
            and patient.hospital_id != hospital_id
        ):
            raise BadRequestException("Doctor and Patient belong to different hospitals")

        from app.core.constants import PatientStatus
        if patient.status == PatientStatus.INACTIVE:
            raise BadRequestException(
                "Cannot create an appointment for an inactive patient. Please activate the patient before booking an appointment."
            )
        doctor = await self.doctor_repo.get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException("Doctor not found")
        if patient.hospital_id and doctor.hospital_id and patient.hospital_id != doctor.hospital_id:
            raise BadRequestException("Doctor and Patient belong to different hospitals")
        status = (doctor.availability_status or "available").lower().strip()
        if status not in ("available", "busy"):
            raise ConflictException("Doctor is not available for appointments")



    async def _resolve_and_validate_tenant_id(
        self,
        current_user,
        x_hospital_id: int | None = None,
    ) -> int | None:
        from app.core.dependencies import resolve_tenant_id
        from app.core.exceptions import BadRequestException, ForbiddenException
        from app.repositories.hospital_repository import HospitalRepository

        role = getattr(current_user, "role", None)
        role_name = ""
        if hasattr(role, "name"):
            role_name = str(role.name).lower().strip()
        elif isinstance(role, str):
            role_name = role.lower().strip()
        elif getattr(current_user, "is_superuser", False):
            role_name = "super admin"

        # Patient role does not use hospital-based tenant scoping for listing (scoped by patient_id)
        if role_name == "patient":
            return None

        # Check tenant resolution using existing resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user, x_hospital_id=x_hospital_id)

        # Super Admin MUST provide X-Hospital-Id (cannot be None) and target hospital must exist and be active
        if role_name in ("super admin", "super_admin"):
            if hospital_id is None:
                raise BadRequestException("X-Hospital-Id header is required for Super Admin to access appointment records")

            hospital = await HospitalRepository(self.db).get_by_id(hospital_id)
            if not hospital:
                raise BadRequestException(f"Hospital with ID {hospital_id} does not exist")
            if not hospital.is_active:
                raise BadRequestException(f"Hospital with ID {hospital_id} is inactive")

        return hospital_id

    async def list_appointments(
        self,
        page: int = 1,
        size: int = 20,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        status: str | None = None,
        appointment_date: date | None = None,
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        appointment_type: str | None = None,
        booking_source: BookingSource | str | None = None,
        admission_status: str | None = None,
        triage_level: int | None = None,
        disposition: str | None = None,
        search: str | None = None,
        exclude_active_discharges: bool = False,
        current_user = None,
        x_hospital_id: int | None = None,
    ):
        if date_filter is not None:
            valid_filters = {"today", "yesterday", "last_7_days", "last_30_days", "last_3_months", "overall", "custom"}
            if date_filter not in valid_filters:
                raise BadRequestException(f"Invalid date_filter. Must be one of: {', '.join(sorted(valid_filters))}")
            
            if date_filter == "custom":
                if not start_date or not end_date:
                    raise BadRequestException("Both start_date and end_date are required when date_filter is 'custom'")
                if start_date > end_date:
                    raise BadRequestException("start_date cannot be greater than end_date")

        filter_start = None
        filter_end = None

        if date_filter:
            from datetime import timezone, timedelta
            ist_tz = timezone(timedelta(hours=5, minutes=30))
            today = datetime.now(ist_tz).date()

            if date_filter == "today":
                filter_start = today
                filter_end = today
            elif date_filter == "yesterday":
                yesterday = today - timedelta(days=1)
                filter_start = yesterday
                filter_end = yesterday
            elif date_filter == "last_7_days":
                filter_start = today - timedelta(days=7)
                filter_end = today
            elif date_filter == "last_30_days":
                filter_start = today - timedelta(days=30)
                filter_end = today
            elif date_filter == "last_3_months":
                import calendar
                month = today.month - 3
                year = today.year
                if month <= 0:
                    year -= 1
                    month += 12
                day = min(today.day, calendar.monthrange(year, month)[1])
                filter_start = date(year, month, day)
                filter_end = today
            elif date_filter == "custom":
                filter_start = start_date
                filter_end = end_date
            # For "overall", filter_start and filter_end remain None

        skip = (page - 1) * size
        source = booking_source.value if isinstance(booking_source, BookingSource) else booking_source

        effective_patient_id = patient_id
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids:
                return {
                    "items": [], "total": 0, "page": page, "size": size, "pages": 0,
                    "total_count": 0, "today_count": 0, "confirmed_count": 0,
                    "cancelled_count": 0, "completed_count": 0, "pending_count": 0,
                    "checked_in_count": 0, "checked_out_count": 0, "in_progress_count": 0,
                    "vital_done_count": 0, "emergency_admit_count": 0, "emergency_refer_count": 0,
                    "emergency_discharge_count": 0,
                }
            if patient_id:
                if patient_id not in allowed_ids:
                    effective_patient_id = [-1]
                else:
                    effective_patient_id = patient_id
            else:
                effective_patient_id = allowed_ids

        hospital_id = await self._resolve_and_validate_tenant_id(current_user, x_hospital_id=x_hospital_id)

        items = await self.repo.list_all(
            skip=skip, limit=size, patient_id=effective_patient_id, doctor_id=doctor_id,
            department_id=department_id, status=status, appointment_date=appointment_date,
            start_date=filter_start, end_date=filter_end,
            appointment_type=appointment_type, booking_source=source,
            admission_status=admission_status, triage_level=triage_level, disposition=disposition,
            search=search, hospital_id=hospital_id,
            exclude_active_discharges=exclude_active_discharges,
        )
        total = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id,
            department_id=department_id, status=status, appointment_date=appointment_date,
            start_date=filter_start, end_date=filter_end,
            appointment_type=appointment_type, booking_source=source,
            admission_status=admission_status, triage_level=triage_level, disposition=disposition,
            search=search, hospital_id=hospital_id,
            exclude_active_discharges=exclude_active_discharges,
        )

        # Determine effective date boundaries for dashboard status counts:
        # If single appointment_date is passed, use it directly.
        # Else if filter_start or filter_end are resolved, scope to the date range.
        # Else, status counts are all-time within tenant scope.
        status_appt_date = appointment_date
        status_start = filter_start if not status_appt_date else None
        status_end = filter_end if not status_appt_date else None

        from app.utils.helpers import get_today_ist
        today = get_today_ist()

        # 1. Total appointments: all-time historical tenant total (unreduced by date)
        total_appointments = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            hospital_id=hospital_id,
        )

        # 2. Today appointments: strictly today's appointments in IST
        today_appointments = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            appointment_date=today, hospital_id=hospital_id,
        )

        total_today_discharged = await self.discharge_repo.count_today_discharged(
            on_date=today, hospital_id=hospital_id
        )

        # 3. Status metrics respecting the active date range & separate Cancelled / No Show:
        total_scheduled = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status=[AppointmentStatus.CONFIRMED, AppointmentStatus.PENDING],
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        completed = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status=AppointmentStatus.COMPLETED,
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        cancelled = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status=[AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW],
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        pending = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status=AppointmentStatus.PENDING,
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        confirmed = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status=AppointmentStatus.CONFIRMED,
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        in_progress = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="In-Progress",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        checked_in = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="Check-in",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        checked_out = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="Checked-Out",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        admit_recommended = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="admit-recommended",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        admitted = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="admitted",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        waiting = await self.repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            status="waiting",
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        ipd = await self.repo.count_ipd(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )
        opd = await self.repo.count_opd(
            patient_id=effective_patient_id, doctor_id=doctor_id, department_id=department_id,
            appointment_date=status_appt_date, start_date=status_start, end_date=status_end,
            hospital_id=hospital_id,
        )

        paginated = build_paginated_result(
            [AppointmentResponse.model_validate(a) for a in items], total, page, size
        )
        return {
            "items": paginated.items,
            "total": paginated.total,
            "page": paginated.page,
            "size": paginated.size,
            "pages": paginated.pages,
            "total_appointments": total_appointments,
            "today_appointments": today_appointments,
            "total_today_tokens": today_appointments,
            "total_today_discharged": total_today_discharged,
            "total_scheduled": total_scheduled,
            "completed": completed,
            "cancelled": cancelled,
            "pending": pending,
            "confirmed": confirmed,
            "in_progress": in_progress,
            "checked_in": checked_in,
            "checked_out": checked_out,
            "waiting": waiting,
            "admit_recommended": admit_recommended,
            "admitted": admitted,
            "ipd": ipd,
            "opd": opd,
        }

    async def get_by_id(self, appointment_id: int, current_user = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            hospital_id = None
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or appointment.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this appointment")
        resp = AppointmentResponse.model_validate(appointment)
        if appointment.patient_id and (appointment.appointment_type in ("IPD", "Emergency") or appointment.admission_recommended):
            from app.models.bed_allocation_model import Bed
            from sqlalchemy import select
            bed_res = await self.db.execute(
                select(Bed).where(Bed.patient_id == appointment.patient_id, Bed.status == "Occupied").limit(1)
            )
            bed_obj = bed_res.scalar_one_or_none()
            if bed_obj:
                resp.allocated_bed_id = bed_obj.id
                resp.allocated_bed_name = bed_obj.name
        return resp

    async def get_token(self, appointment_id: int, current_user = None) -> TokenResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)

        if not appointment:
            raise NotFoundException("Appointment not found")

        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or appointment.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to view this appointment token")

        if not appointment.token_number:
            raise BadRequestException("Token not generated for this appointment")

        return TokenResponse(
            appointment_id=appointment.id,
            token_number=appointment.token_number,
        )

    async def _notify_confirmation_safely(self, appointment: Appointment, target_user_id: int):
        try:
            patient = await self.patient_repo.get_by_id(appointment.patient_id)
            doctor = await self.doctor_repo.get_by_id(appointment.doctor_id)
            patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
            doctor_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Doctor"
            email = patient.email if patient else None
            phone = patient.phone if patient else None
            user_target = (patient.user_id if patient and patient.user_id else None) or target_user_id

            patient_code = patient.patient_code if patient else None

            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_appointment_confirmation(
                user_id=user_target,
                appointment_number=appointment.appointment_number,
                patient_name=patient_name,
                doctor_name=doctor_name,
                appointment_date=str(appointment.appointment_date),
                appointment_time=str(appointment.appointment_time),
                email=email,
                phone=phone,
                patient_code=patient_code,
                hospital_id=appointment.hospital_id,
                appointment_id=appointment.id,
            )

            try:
                await NotificationService(self.db).notify_receptionists(
                    hospital_id=appointment.hospital_id,
                    title="Appointment Confirmed",
                    message=f"Appointment #{appointment.appointment_number} for {patient_name} on {appointment.appointment_date} at {appointment.appointment_time} has been confirmed.",
                    notification_type="APPOINTMENT_CONFIRMED",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                )
            except Exception as recp_exc:
                import logging
                logging.getLogger(__name__).warning("Failed to dispatch receptionist confirmation notification: %s", recp_exc)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch appointment notification: %s", exc)

    async def _notify_no_show_safely(self, appointment: Appointment):
        try:
            # Strict fail-closed tenant validation
            if appointment.hospital_id is None:
                return

            patient = await self.patient_repo.get_by_id(appointment.patient_id)
            if not patient or not patient.user_id:
                # Walk-in patient without user portal account -> skip safely
                return

            if patient.hospital_id != appointment.hospital_id:
                # Cross-tenant mismatch -> fail closed
                return

            from app.models.user_model import User
            from sqlalchemy import select

            pat_user_active = await self.db.scalar(
                select(User.is_active).where(
                    User.id == patient.user_id,
                    User.hospital_id == appointment.hospital_id,
                )
            )
            if not pat_user_active:
                return

            doctor = await self.doctor_repo.get_by_id(appointment.doctor_id) if appointment.doctor_id else None
            patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
            doctor_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Doctor"
            email = patient.email if patient else None
            phone = patient.phone if patient else None
            patient_code = patient.patient_code if patient else None

            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_appointment_no_show(
                user_id=patient.user_id,
                appointment_number=appointment.appointment_number,
                patient_name=patient_name,
                doctor_name=doctor_name,
                appointment_date=str(appointment.appointment_date),
                appointment_time=str(appointment.appointment_time),
                email=email,
                phone=phone,
                patient_code=patient_code,
                hospital_id=appointment.hospital_id,
                appointment_id=appointment.id,
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch appointment no-show notification: %s", exc)

    @staticmethod
    def _resolve_role_booking_source(current_user) -> str:
        role_obj = getattr(current_user, "role", None) if current_user else None
        candidates: list[str] = []
        if isinstance(role_obj, str):
            candidates.append(role_obj.strip().lower().replace("_", " "))
        elif role_obj is not None:
            for attr in ("name", "base_role_type"):
                val = getattr(role_obj, attr, None)
                if val:
                    candidates.append(str(val).strip().lower().replace("_", " "))

        for role_norm in candidates:
            if role_norm in ("super admin", "hospital admin", "admin"):
                return BookingSource.ADMIN.value
            if role_norm == "doctor":
                return BookingSource.DOCTOR.value
            if role_norm == "patient":
                return BookingSource.PATIENT_PORTAL.value
            if role_norm in ("nurse", "receptionist", "accountant", "pharmacist", "lab technician", "staff"):
                return BookingSource.STAFF.value

        return BookingSource.STAFF.value

    def _resolve_booking_source(self, requested_source: BookingSource | str | None, current_user) -> str:
        raw = (
            requested_source.value
            if isinstance(requested_source, BookingSource)
            else (str(requested_source).strip().lower() if requested_source else None)
        )
        if current_user is None:
            return raw or BookingSource.STAFF.value

        role_source = self._resolve_role_booking_source(current_user)
        if raw in (BookingSource.AI_CHAT.value, BookingSource.AI_VOICE.value):
            return raw
        if raw == BookingSource.PATIENT_PORTAL.value:
            return raw
        return role_source

    @staticmethod
    def _is_patient_role(current_user) -> bool:
        if not current_user:
            return False
        role = getattr(current_user, "role", None)
        if isinstance(role, str):
            return role.strip().lower() == "patient"
        if role is not None:
            rname = (getattr(role, "name", None) or "").strip().lower()
            btype = (getattr(role, "base_role_type", None) or "").strip().lower()
            return rname == "patient" or btype == "patient"
        return False

    async def create(self, data: AppointmentCreate, user_id: int, current_user = None, hospital_id: int | None = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match

        is_patient = self._is_patient_role(current_user)
        if is_patient:
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or data.patient_id not in allowed_ids:
                raise ForbiddenException(
                    "You can only book appointments for your own patient profile or linked family members"
                )

        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None and is_patient:
            body_hospital_id = getattr(data, "hospital_id", None)
            if body_hospital_id is not None:
                if body_hospital_id <= 0:
                    raise BadRequestException("Invalid hospital_id provided")
                target_hospital_id = body_hospital_id
            else:
                doc = await self.doctor_repo.get_by_id(data.doctor_id)
                if doc and getattr(doc, "hospital_id", None):
                    target_hospital_id = doc.hospital_id

        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for appointment creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        if is_patient and getattr(current_user, "hospital_id", None) is None:
            from app.models.hospital_model import Hospital
            from app.services.module_service import ModuleService
            from app.services.subscription_service import SubscriptionService

            hospital = await self.db.get(Hospital, target_hospital_id)
            if not hospital or not getattr(hospital, "is_active", True) or getattr(hospital, "is_deleted", False):
                raise NotFoundException(f"Hospital with ID {target_hospital_id} does not exist or is inactive.")
            await SubscriptionService(self.db).validate_hospital_access(int(target_hospital_id))
            if not await SubscriptionService(self.db).is_module_entitled(int(target_hospital_id), "APPOINTMENTS"):
                raise ForbiddenException(
                    "Module 'APPOINTMENTS' is not included in your hospital's current subscription plan."
                )
            if not await ModuleService(self.db).is_module_active(int(target_hospital_id), "APPOINTMENTS"):
                raise ForbiddenException(
                    "Module 'APPOINTMENTS' is not activated for this hospital."
                )

        hospital_id = target_hospital_id

        data.appointment_date, data.appointment_time = self._validate_future_datetime(data.appointment_date, data.appointment_time)
        await self._validate_entities(
            data.patient_id,
            data.doctor_id,
            hospital_id=hospital_id,
            allow_unscoped_patient=is_patient,
        )
        rules = await self.validation_service.validate(data.doctor_id, data.appointment_date, data.appointment_time)

        token = await self.repo.get_next_token(data.doctor_id, data.appointment_date)
        queue_tok = await self.repo.get_next_queue_token(data.appointment_date)
        requested_bed_id = getattr(data, "bed_id", None)
        appointment_data = data.model_dump(exclude={"patient_name", "age", "patient_mobile_number", "bed_id"})
        if hasattr(appointment_data.get("consultation_type"), "value"):
            appointment_data["consultation_type"] = appointment_data["consultation_type"].value
        appointment_data["booking_source"] = self._resolve_booking_source(
            appointment_data.get("booking_source"),
            current_user,
        )
        appointment_data["hospital_id"] = hospital_id

        appt_type_str = (appointment_data.get("appointment_type") or "").strip().upper()
        if requested_bed_id and appt_type_str not in ("IPD", "EMERGENCY"):
            appt_type_str = "IPD"
            appointment_data["appointment_type"] = "IPD"

        if appt_type_str in ("IPD", "EMERGENCY"):
            from app.core.constants import AdmissionStatus, AppointmentType, AppointmentType
            from app.utils.helpers import generate_admission_number
            if appt_type_str == "IPD":
                appointment_data["appointment_type"] = AppointmentType.IPD.value
            else:
                appointment_data["appointment_type"] = AppointmentType.EMERGENCY.value
            appointment_data["admission_recommended"] = True
            if not appointment_data.get("admission_status"):
                appointment_data["admission_status"] = AdmissionStatus.ADMIT_RECOMMENDED
            if not appointment_data.get("admission_number"):
                appointment_data["admission_number"] = generate_admission_number()
            initial_status = AppointmentStatus.ADMIT_RECOMMENDED
        else:
            initial_status = AppointmentStatus.PENDING

        appointment = Appointment(
            appointment_number=generate_appointment_number(),
            token_number=token,
            queue_token=queue_tok,
            queue_status="WAITING",
            appointment_status=appointment_data.pop("appointment_status", None) or initial_status,
            **appointment_data,
        )
        appointment = await self.repo.create(appointment)
        await self.audit_repo.create("create", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)
        await self._notify_confirmation_safely(appointment, user_id)

        allocated_bed = None
        if requested_bed_id:
            from app.services.bed_allocation_service import BedAllocationService
            from app.schemas.bed_allocation_schema import BedAllocationRequest
            from datetime import timezone

            bed_alloc_service = BedAllocationService(self.db)
            admission_time = appointment.appointment_time if isinstance(appointment.appointment_time, time) else time(0, 0)
            admission_dt = datetime.combine(appointment.appointment_date, admission_time, tzinfo=timezone.utc)
            allocated_bed = await bed_alloc_service.allocate_bed(
                bed_id=requested_bed_id,
                data=BedAllocationRequest(
                    patientId=appointment.patient_id,
                    appointmentId=appointment.id,
                    admissionDate=admission_dt,
                    notes=f"Auto-allocated during IPD appointment creation #{appointment.appointment_number}",
                ),
                current_user=current_user,
            )

        try:
            doctor = await self.doctor_repo.get_by_id(appointment.doctor_id)
            if doctor and doctor.user_id:
                patient = await self.patient_repo.get_by_id(appointment.patient_id)
                patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
                from app.services.notification_service import NotificationService
                await NotificationService(self.db).dispatch_notification(
                    user_id=doctor.user_id,
                    title="New Appointment Scheduled",
                    message=f"New appointment #{appointment.appointment_number} scheduled with patient {patient_name} on {appointment.appointment_date} at {appointment.appointment_time}.",
                    notification_type="DOCTOR_NEW_APPOINTMENT",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch doctor new appointment notification: %s", notif_exc)

        resp = AppointmentResponse.model_validate(appointment)
        if allocated_bed:
            resp.allocated_bed_id = allocated_bed.id
            resp.allocated_bed_name = allocated_bed.name
        return resp


    async def update(self, appointment_id: int, data: AppointmentUpdate, user_id: int, current_user = None, hospital_id: int | None = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            target_hospital_id = None
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=target_hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id or appointment.hospital_id)

        # Patient access check
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or appointment.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to access or update this appointment")

        update_data = data.model_dump(exclude_unset=True)
        if hasattr(update_data.get("consultation_type"), "value"):
            update_data["consultation_type"] = update_data["consultation_type"].value

        old_status_norm = str(appointment.appointment_status or "").strip().lower()
        was_no_show = old_status_norm in ("no show", "no-show", "no_show")

        status_str = str(appointment.appointment_status).strip() if appointment.appointment_status else ""
        is_completed = (
            status_str.lower() in ("completed", "checked-out")
            or appointment.appointment_status == AppointmentStatus.COMPLETED
        )
        is_terminal = (
            is_completed
            or appointment.appointment_status in AppointmentStatus.TERMINAL
            or status_str.lower() in ("cancelled", "no show", "no-show", "no_show", "admitted")
        )

        # Block rescheduling on completed or terminal appointments
        if "appointment_date" in update_data or "appointment_time" in update_data:
            if is_completed:
                raise BadRequestException("Cannot reschedule a completed appointment")
            if is_terminal:
                raise BadRequestException("Cannot reschedule a terminal appointment")

        # Block patient from modifying completed appointments
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            if is_completed:
                raise BadRequestException("Cannot reschedule a completed appointment")
            if is_terminal:
                raise BadRequestException("Cannot update a terminal appointment")

        if "appointment_status" in update_data:
            new_status = update_data["appointment_status"]
            if new_status == AppointmentStatus.CONFIRMED:
                from app.models.user_model import User
                from sqlalchemy import select
                from sqlalchemy.orm import selectinload
                from app.core.constants import UserRole
                
                user_res = await self.db.execute(
                    select(User)
                    .where(User.id == user_id)
                    .options(selectinload(User.role))
                )
                user_obj = user_res.scalar_one_or_none()
                if not user_obj:
                    raise ForbiddenException("User not found")
                role_name = user_obj.role.name if user_obj.role else ""
                if role_name not in UserRole.ADMIN_ROLES:
                    from app.repositories.rbac_repository import RBACRepository
                    rbac_repo = RBACRepository(self.db)
                    permissions = await rbac_repo.get_user_permissions(user_obj.role_id)
                    if "appointments:approve" not in permissions:
                        raise ForbiddenException("Missing permission: appointments:approve")
                        
                if appointment.appointment_status == "Checked-In":
                    raise BadRequestException("Cannot confirm an appointment that is already checked in")
                elif appointment.appointment_status == AppointmentStatus.COMPLETED or is_completed:
                    raise BadRequestException("Cannot confirm a completed appointment")
                elif appointment.appointment_status == "Checked-Out":
                    raise BadRequestException("Cannot confirm a checked-out appointment")
                elif appointment.appointment_status == AppointmentStatus.CANCELLED:
                    raise BadRequestException("Cannot confirm a cancelled appointment")
                elif appointment.appointment_status == AppointmentStatus.NO_SHOW:
                    raise BadRequestException("Cannot confirm a no-show appointment")
            elif new_status in (AppointmentStatus.COMPLETED, "Checked-Out"):
                raise BadRequestException(f"Direct update to '{new_status}' status is not allowed. Please use the dedicated lifecycle endpoints.")

        if is_terminal:
            # allow purely notes update if status isn't changing to a non-terminal state
            if "appointment_status" in update_data and update_data["appointment_status"] != appointment.appointment_status:
                if is_completed:
                    raise BadRequestException("Cannot change status of a completed appointment")
                raise BadRequestException("Cannot change status of a terminal appointment")
        # Prevent updating status directly to Completed without Check-In and Check-Out
        if update_data.get("appointment_status") == AppointmentStatus.COMPLETED:
            if not appointment.check_in_time or not appointment.check_out_time:
                raise BadRequestException(
                    "Cannot set appointment status to Completed without both Check-In and Check-Out being marked."
                )

        new_date = update_data.get("appointment_date", appointment.appointment_date)
        new_time = update_data.get("appointment_time", appointment.appointment_time)

        if "appointment_date" in update_data or "appointment_time" in update_data:
            new_date, new_time = self._validate_future_datetime(new_date, new_time)
            if "appointment_date" in update_data:
                update_data["appointment_date"] = new_date
            if "appointment_time" in update_data:
                update_data["appointment_time"] = new_time

        if "appointment_date" in update_data or "appointment_time" in update_data:
            rules = await self.validation_service.validate(appointment.doctor_id, new_date, new_time, exclude_id=appointment_id)

        for key, value in update_data.items():
            setattr(appointment, key, value)
        if (appointment.appointment_type or "").strip().upper() in ("IPD", "EMERGENCY"):
            from app.core.constants import AdmissionStatus, AppointmentType, AppointmentType
            from app.utils.helpers import generate_admission_number
            if (appointment.appointment_type or "").strip().upper() == "IPD":
                appointment.appointment_type = AppointmentType.IPD.value
            else:
                appointment.appointment_type = AppointmentType.EMERGENCY.value
            appointment.admission_recommended = True
            if not appointment.admission_status:
                appointment.admission_status = AdmissionStatus.ADMIT_RECOMMENDED
            if not appointment.admission_number:
                appointment.admission_number = generate_admission_number()
            if appointment.appointment_status == AppointmentStatus.PENDING:
                appointment.appointment_status = AppointmentStatus.ADMIT_RECOMMENDED
        if appointment.appointment_status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            appointment.queue_status = "CANCELLED"
        elif appointment.appointment_status in (AppointmentStatus.COMPLETED, "Completed", "completed", "Checked-Out", "checked-out"):
            if not appointment.queue_status or appointment.queue_status in ("WAITING", "CALLED"):
                appointment.queue_status = "COMPLETED"
        elif appointment.appointment_status in (AppointmentStatus.NO_SHOW, "No Show", "no-show", "no_show"):
            appointment.queue_status = "SKIPPED"
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("update", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)

        new_status_norm = str(appointment.appointment_status or "").strip().lower()
        if new_status_norm in ("no show", "no-show", "no_show") and not was_no_show:
            await self._notify_no_show_safely(appointment)

        return AppointmentResponse.model_validate(appointment)

    async def delete(self, appointment_id: int, user_id: int, current_user = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=target_hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        await self.repo.delete(appointment)
        await self.audit_repo.create("delete", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)

    async def reschedule(self, data: RescheduleRequest, user_id: int, current_user = None, hospital_id: int | None = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            target_hospital_id = None
        appointment = await self.repo.get_by_id(data.appointment_id, hospital_id=target_hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        # Patient access check
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or appointment.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to reschedule this appointment")

        status_str = str(appointment.appointment_status).strip() if appointment.appointment_status else ""
        is_completed = (
            status_str.lower() in ("completed", "checked-out")
            or appointment.appointment_status == AppointmentStatus.COMPLETED
        )
        if is_completed:
            raise BadRequestException("Cannot reschedule a completed appointment")
        if appointment.appointment_status in AppointmentStatus.TERMINAL or status_str.lower() in ("cancelled", "no show", "no-show", "no_show", "admitted"):
            raise BadRequestException("Cannot reschedule a terminal appointment")
        new_date, new_time = self._validate_future_datetime(data.appointment_date, data.appointment_time)
        rules = await self.validation_service.validate(
            appointment.doctor_id, new_date, new_time, exclude_id=appointment.id
        )
        appointment.appointment_date = new_date
        appointment.appointment_time = new_time
        appointment.appointment_status = AppointmentStatus.PENDING
        if data.notes:
            appointment.notes = data.notes
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("reschedule", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)

        try:
            patient = await self.patient_repo.get_by_id(appointment.patient_id)
            doctor = await self.doctor_repo.get_by_id(appointment.doctor_id)
            doctor_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Doctor"
            user_target = patient.user_id if patient and patient.user_id else None

            if user_target:
                from app.services.notification_service import NotificationService
                await NotificationService(self.db).dispatch_notification(
                    user_id=user_target,
                    title="Appointment Rescheduled",
                    message=f"Your appointment {appointment.appointment_number} with Dr. {doctor_name} has been rescheduled to {new_date} at {new_time}.",
                    notification_type="APPOINTMENT_RESCHEDULE",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                    email=patient.email if patient else None,
                    phone=patient.phone if patient else None,
                )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch reschedule notification: %s", exc)

        return AppointmentResponse.model_validate(appointment)

    async def cancel(self, data: CancelRequest, user_id: int, current_user = None, hospital_id: int | None = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            target_hospital_id = None
        appointment = await self.repo.get_by_id(data.appointment_id, hospital_id=target_hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        # Patient access check
        if current_user and current_user.role and current_user.role.name.lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or appointment.patient_id not in allowed_ids:
                raise ForbiddenException("You do not have permission to cancel this appointment")

        status_str = str(appointment.appointment_status).strip() if appointment.appointment_status else ""
        is_completed = (
            status_str.lower() in ("completed", "checked-out")
            or appointment.appointment_status == AppointmentStatus.COMPLETED
        )
        if is_completed:
            raise BadRequestException("Cannot cancel a completed appointment")
        if appointment.appointment_status in AppointmentStatus.TERMINAL or status_str.lower() in ("cancelled", "no show", "no-show", "no_show", "admitted"):
            raise BadRequestException("Cannot cancel a terminal appointment")
        appointment.appointment_status = AppointmentStatus.CANCELLED
        appointment.queue_status = "CANCELLED"
        if data.reason:
            appointment.notes = data.reason
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("cancel", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)

        try:
            patient = await self.patient_repo.get_by_id(appointment.patient_id)
            doctor = await self.doctor_repo.get_by_id(appointment.doctor_id)
            doctor_name = f"{doctor.first_name} {doctor.last_name}".strip() if doctor else "Doctor"
            user_target = patient.user_id if patient and patient.user_id else None

            from app.services.notification_service import NotificationService
            if user_target:
                await NotificationService(self.db).dispatch_notification(
                    user_id=user_target,
                    title="Appointment Cancelled",
                    message=f"Your appointment {appointment.appointment_number} with Dr. {doctor_name} has been cancelled.",
                    notification_type="APPOINTMENT_CANCELLATION",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                    email=patient.email if patient else None,
                    phone=patient.phone if patient else None,
                )

            # Notify assigned doctor of cancellation
            if doctor and doctor.user_id:
                patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
                await NotificationService(self.db).dispatch_notification(
                    user_id=doctor.user_id,
                    title="Appointment Cancelled",
                    message=f"Appointment #{appointment.appointment_number} with patient {patient_name} scheduled for {appointment.appointment_date} has been cancelled.",
                    notification_type="DOCTOR_APPOINTMENT_CANCELLED",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch cancellation notification: %s", exc)

        return AppointmentResponse.model_validate(appointment)

    async def confirm(self, data: ConfirmRequest, user_id: int, current_user = None, hospital_id: int | None = None) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(data.appointment_id, hospital_id=target_hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
            
        if appointment.appointment_status == AppointmentStatus.COMPLETED:
            raise BadRequestException("Cannot confirm a completed appointment")
        elif appointment.appointment_status == "Checked-Out":
            raise BadRequestException("Cannot confirm a checked-out appointment")
        elif appointment.appointment_status == AppointmentStatus.CANCELLED:
            raise BadRequestException("Cannot confirm a cancelled appointment")
        elif appointment.appointment_status == AppointmentStatus.NO_SHOW:
            raise BadRequestException("Cannot confirm a no-show appointment")
            
        appointment.appointment_status = AppointmentStatus.CONFIRMED
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("confirm", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)
        await self._notify_confirmation_safely(appointment, user_id)
        return AppointmentResponse.model_validate(appointment)

    async def get_calendar(
        self,
        start_date: date,
        end_date: date,
        doctor_id: int | None = None,
        current_user = None,
    ):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        effective_doctor_id = doctor_id
        effective_patient_id = None

        if current_user:
            role_name = ""
            role_obj = getattr(current_user, "role", None)
            if role_obj:
                if isinstance(role_obj, str):
                    role_name = role_obj.strip().lower()
                elif hasattr(role_obj, "name"):
                    role_name = str(role_obj.name).strip().lower()

            if role_name == "doctor":
                doctor = await self.doctor_repo.get_by_user_id(current_user.id)
                if not doctor:
                    return []
                if doctor_id is not None and doctor_id != doctor.id:
                    return []
                effective_doctor_id = doctor.id
            elif role_name == "patient":
                from app.services.patient_service import PatientService
                allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
                if not allowed_ids:
                    return []
                effective_patient_id = allowed_ids

        repo_kwargs = {
            "start_date": start_date,
            "end_date": end_date,
            "doctor_id": effective_doctor_id,
            "patient_id": effective_patient_id,
        }
        if hospital_id is not None:
            repo_kwargs["hospital_id"] = hospital_id

        appointments = await self.repo.get_calendar(**repo_kwargs)
        return [AppointmentResponse.model_validate(a) for a in appointments]

    async def get_today(
        self,
        on_date: date | None = None,
        current_user = None,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        status: str | None = None,
        admission_status: str | None = None,
        x_hospital_id: int | None = None,
    ) -> dict:
        from app.core.dependencies import resolve_tenant_id
        from app.utils.helpers import get_today_ist
        hospital_id = resolve_tenant_id(current_user, x_hospital_id=x_hospital_id)
        if on_date is None:
            on_date = get_today_ist()

        effective_doctor_id = doctor_id
        effective_patient_id = patient_id

        if current_user:
            role_name = ""
            role_obj = getattr(current_user, "role", None)
            if role_obj:
                if isinstance(role_obj, str):
                    role_name = role_obj.strip().lower()
                elif hasattr(role_obj, "name"):
                    role_name = str(role_obj.name).strip().lower()

            if role_name == "doctor":
                doctor = await self.doctor_repo.get_by_user_id(current_user.id)
                if not doctor:
                    return {
                        "items": [], "total": 0, "total_appointments": 0,
                        "total_today_appointments": 0, "total_today_tokens": 0,
                        "today_appointments": 0, "cancelled": 0, "waiting": 0,
                        "completed": 0, "checked_in": 0, "checked_out": 0,
                        "pending": 0, "confirmed": 0, "in_progress": 0, "admitted": 0,
                    }
                if doctor_id is not None and doctor_id != doctor.id:
                    return {
                        "items": [], "total": 0, "total_appointments": 0,
                        "total_today_appointments": 0, "total_today_tokens": 0,
                        "today_appointments": 0, "cancelled": 0, "waiting": 0,
                        "completed": 0, "checked_in": 0, "checked_out": 0,
                        "pending": 0, "confirmed": 0, "in_progress": 0, "admitted": 0,
                    }
                effective_doctor_id = doctor.id
            elif role_name == "patient":
                from app.services.patient_service import PatientService
                allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
                if not allowed_ids:
                    return {
                        "items": [], "total": 0, "total_appointments": 0,
                        "total_today_appointments": 0, "total_today_tokens": 0,
                        "today_appointments": 0, "cancelled": 0, "waiting": 0,
                        "completed": 0, "checked_in": 0, "checked_out": 0,
                        "pending": 0, "confirmed": 0, "in_progress": 0, "admitted": 0,
                    }
                if patient_id is not None:
                    allowed_set = set(allowed_ids) if isinstance(allowed_ids, (list, tuple, set)) else {allowed_ids}
                    if patient_id not in allowed_set:
                        return {
                            "items": [], "total": 0, "total_appointments": 0,
                            "total_today_appointments": 0, "total_today_tokens": 0,
                            "today_appointments": 0, "cancelled": 0, "waiting": 0,
                            "completed": 0, "checked_in": 0, "checked_out": 0,
                            "pending": 0, "confirmed": 0, "in_progress": 0, "admitted": 0,
                        }
                    effective_patient_id = patient_id
                else:
                    effective_patient_id = allowed_ids

        appointments = await self.repo.get_today(
            on_date=on_date,
            hospital_id=hospital_id,
            patient_id=effective_patient_id,
            doctor_id=effective_doctor_id,
            department_id=department_id,
            status=status,
            admission_status=admission_status,
        )
        has_updated = False
        today = on_date
        next_num = None
        for a in appointments:
            if not a.queue_token:
                if next_num is None:
                    next_tok = await self.repo.get_next_queue_token(a.appointment_date or today, hospital_id=hospital_id)
                    try:
                        next_num = int(next_tok.replace("T-", ""))
                    except (ValueError, AttributeError):
                        next_num = 1
                a.queue_token = f"T-{next_num}"
                if not a.token_number:
                    a.token_number = next_num
                next_num += 1
                if not a.queue_status:
                    a.queue_status = "CANCELLED" if a.appointment_status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled") else "WAITING"
                has_updated = True
        if has_updated:
            await self.db.flush()

        items = [AppointmentResponse.model_validate(a) for a in appointments]
        total_today = len(items)
        cancelled_count = sum(1 for a in items if (a.appointment_status or "").lower() in ("cancelled", "canceled", "no show", "no-show") or (a.queue_status or "").upper() == "CANCELLED")
        waiting_count = sum(1 for a in items if (a.queue_status or "").upper() == "WAITING")
        completed_count = sum(1 for a in items if (a.appointment_status or "").lower() == "completed" or (a.queue_status or "").upper() == "COMPLETED")
        checked_in_count = sum(1 for a in items if a.check_in_time is not None or (a.appointment_status or "").lower() in ("checked-in", "checked_in", "check-in"))
        checked_out_count = sum(1 for a in items if a.check_out_time is not None or (a.appointment_status or "").lower() in ("checked-out", "checked_out", "check-out"))
        pending_count = sum(1 for a in items if (a.appointment_status or "").lower() == "pending")
        confirmed_count = sum(1 for a in items if (a.appointment_status or "").lower() == "confirmed")
        in_progress_count = sum(1 for a in items if (a.appointment_status or "").lower() in ("in-progress", "in_progress") or (a.queue_status or "").upper() in ("CALLED", "IN_PROGRESS", "IN_CONSULTATION"))
        admitted_count = sum(1 for a in items if (a.admission_status or "").strip().lower() in ("admitted", "admit recommended", "admit-recommended", "admit_recommended") or getattr(a, "admission_recommended", False) is True)
        is_ipd_item = lambda a: (
            (a.admission_status or "").strip().lower() in ("admitted", "admit recommended", "admit-recommended", "admit_recommended")
            or (a.appointment_type or "").strip().upper() in ("IPD", "EMERGENCY")
            or getattr(a, "admission_recommended", False) is True
        )
        ipd_count = sum(1 for a in items if is_ipd_item(a))
        opd_count = sum(1 for a in items if not is_ipd_item(a))

        return {
            "items": items,
            "total": total_today,
            "total_appointments": total_today,
            "total_today_tokens": total_today,
            "today_appointments": total_today,
            "cancelled": cancelled_count,
            "waiting": waiting_count,
            "completed": completed_count,
            "checked_in": checked_in_count,
            "checked_out": checked_out_count,
            "pending": pending_count,
            "confirmed": confirmed_count,
            "in_progress": in_progress_count,
            "admitted": admitted_count,
            "ipd": ipd_count,
            "opd": opd_count,
        }

    async def get_upcoming(self, limit: int = 20, current_user = None):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        effective_doctor_id = None
        effective_patient_id = None

        if current_user:
            role_name = ""
            role_obj = getattr(current_user, "role", None)
            if role_obj:
                if isinstance(role_obj, str):
                    role_name = role_obj.strip().lower()
                elif hasattr(role_obj, "name"):
                    role_name = str(role_obj.name).strip().lower()

            if role_name == "doctor":
                doctor = await self.doctor_repo.get_by_user_id(current_user.id)
                if not doctor:
                    return []
                effective_doctor_id = doctor.id
            elif role_name == "patient":
                from app.services.patient_service import PatientService
                allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
                if not allowed_ids:
                    return []
                effective_patient_id = allowed_ids

        appointments = await self.repo.get_upcoming(
            limit=limit,
            hospital_id=hospital_id,
            patient_id=effective_patient_id,
            doctor_id=effective_doctor_id,
        )
        return [AppointmentResponse.model_validate(a) for a in appointments]

    async def check_in(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        if appointment.appointment_status in ("Checked-In", "Checked_In", "checked_in"):
            raise BadRequestException("Appointment already checked in")
        if appointment.appointment_status not in (AppointmentStatus.CONFIRMED, "Confirmed", "confirmed"):
            raise BadRequestException("Appointment must be confirmed before check-in.")
        appointment.appointment_status = "Checked-In"
        appointment.check_in_time = datetime.now()
        if not appointment.queue_token:
            appointment.queue_token = await self.repo.get_next_queue_token(appointment.appointment_date, hospital_id=hospital_id)
            if not appointment.token_number:
                try:
                    appointment.token_number = int(appointment.queue_token.replace("T-", ""))
                except (ValueError, AttributeError):
                    pass
        if not appointment.queue_status or appointment.queue_status == "CANCELLED":
            appointment.queue_status = "WAITING"
        await self.db.flush()
        await self._create_queue_notification(
            appointment,
            f"Patient checked in for appointment {appointment.appointment_number}",
            title="Patient Checked In",
            notification_type="APPOINTMENT_CHECKED_IN",
        )
        return appointment

    async def check_out(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        
        status = str(appointment.appointment_status or "").strip()

        # 1. Reject if already checked out
        if appointment.check_out_time is not None or status in ("Checked-Out", "Checked_Out", "checked-out", "checked_out"):
            raise BadRequestException("Appointment already checked out")

        # 2. Reject if cancelled
        if status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            raise BadRequestException("Cannot check out a cancelled appointment")

        # 3. Reject if no-show
        if status in (AppointmentStatus.NO_SHOW, "No Show", "no-show", "no_show"):
            raise BadRequestException("Cannot check out a no-show appointment")

        # 4. Verify that appointment was checked in
        is_checked_in = (
            appointment.check_in_time is not None
            or status in ("Checked-In", "Checked_In", "checked_in", "checked-in", "In-Progress", "in-progress", "Completed", "completed", AppointmentStatus.COMPLETED)
        )
        if not is_checked_in:
            raise BadRequestException("Appointment must be checked in first")

        if appointment.appointment_status not in (AppointmentStatus.ADMITTED, "Admitted"):
            appointment.appointment_status = AppointmentStatus.COMPLETED
        appointment.check_out_time = datetime.now()
        if not appointment.queue_status or appointment.queue_status in ("WAITING", "CALLED", "IN_PROGRESS", "IN_CONSULTATION"):
            appointment.queue_status = "COMPLETED"

        await self.db.flush()
        await self._create_queue_notification(
            appointment,
            f"Patient checked out for appointment {appointment.appointment_number}",
            title="Patient Checked Out",
            notification_type="APPOINTMENT_CHECKED_OUT",
        )
        return appointment

    async def generate_queue_token(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        if appointment.appointment_status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            raise BadRequestException("Cannot generate queue token for a cancelled appointment")
        if appointment.queue_token:
            raise BadRequestException("Token already generated for this appointment")

        next_token = await self.repo.get_next_queue_token(appointment.appointment_date, hospital_id=hospital_id)

        appointment.queue_token = next_token
        if not appointment.token_number:
            try:
                appointment.token_number = int(next_token.replace("T-", ""))
            except (ValueError, AttributeError):
                pass
        appointment.queue_status = "WAITING"
        await self.db.flush()
        await self._create_queue_notification(appointment, f"Queue token {next_token} has been generated.")
        return appointment

    async def get_today_queue(self, current_user = None) -> list[Appointment]:
        from app.core.dependencies import resolve_tenant_id
        from app.utils.helpers import get_today_ist
        from sqlalchemy import select, case
        from sqlalchemy.orm import joinedload
        hospital_id = resolve_tenant_id(current_user)
        today = get_today_ist()
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.appointment_date == today)
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        query = query.order_by(
            case(
                (Appointment.triage_level.isnot(None), Appointment.triage_level),
                else_=999,
            ).asc(),
            Appointment.id.asc(),
        )
        result = await self.db.execute(query)
        appointments = list(result.scalars().unique().all())
        has_updated = False
        next_num = None
        for a in appointments:
            if not a.queue_token:
                if next_num is None:
                    next_tok = await self.repo.get_next_queue_token(a.appointment_date or today, hospital_id=hospital_id)
                    try:
                        next_num = int(next_tok.replace("T-", ""))
                    except (ValueError, AttributeError):
                        next_num = 1
                a.queue_token = f"T-{next_num}"
                if not a.token_number:
                    a.token_number = next_num
                next_num += 1
                if not a.queue_status:
                    a.queue_status = "CANCELLED" if a.appointment_status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled") else "WAITING"
                has_updated = True
        if has_updated:
            await self.db.flush()
        return appointments

    async def get_current_queue(self, current_user = None) -> Appointment | None:
        from app.core.dependencies import resolve_tenant_id
        from app.utils.helpers import get_today_ist
        from sqlalchemy import select
        from sqlalchemy.orm import joinedload
        hospital_id = resolve_tenant_id(current_user)
        today = get_today_ist()
        query = (
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(
                Appointment.appointment_date == today,
                Appointment.queue_status.in_(["CALLED", "IN_PROGRESS"])
            )
        )
        if hospital_id is not None:
            query = query.where(Appointment.hospital_id == hospital_id)
        query = query.order_by(Appointment.updated_at.desc(), Appointment.id.desc()).limit(1)
        result = await self.db.execute(query)
        return result.scalars().first()

    async def call_next_token(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        status = str(appointment.appointment_status or "").strip()
        if status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            raise BadRequestException("Cannot call token for a cancelled appointment.")

        if status in ("Checked-Out", "Checked_Out", "checked-out", "checked_out") or appointment.check_out_time is not None:
            raise BadRequestException("Cannot call token for an appointment that has already checked out.")

        if status in (AppointmentStatus.COMPLETED, "Completed", "completed") or appointment.queue_status == "COMPLETED":
            raise BadRequestException("Cannot call token for an appointment that is already completed.")

        # Require Confirmed & Checked-In
        if status in (AppointmentStatus.PENDING, "Pending", "pending"):
            raise BadRequestException("Appointment must be confirmed and checked in before calling token.")

        if not appointment.check_in_time or not appointment.queue_token:
            raise BadRequestException("Appointment must be checked in before calling token.")

        appointment.queue_status = "CALLED"
        await self.db.flush()
        await self._create_queue_notification(appointment, f"Doctor is calling patient (Token {appointment.queue_token})")
        return appointment

    async def complete_token(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
            
        status = str(appointment.appointment_status or "").strip()

        if status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            raise BadRequestException("Cannot complete token for a cancelled appointment")
        elif status in (AppointmentStatus.NO_SHOW, "No Show", "no-show", "no_show"):
            raise BadRequestException("Cannot complete token for a no-show appointment")
        elif status in (AppointmentStatus.PENDING, "Pending", "pending"):
            raise BadRequestException("Appointment visit must be confirmed before completing the token")

        if not appointment.check_in_time or not appointment.queue_token:
            raise BadRequestException("Appointment must be checked in before completing token.")

        if not appointment.check_out_time and status not in ("Checked-Out", "Checked_Out", "checked-out", "checked_out", AppointmentStatus.COMPLETED, "Completed", "completed"):
            raise BadRequestException("Please check out the appointment first before completing it.")

        appointment.queue_status = "COMPLETED"
        if appointment.appointment_status not in (AppointmentStatus.ADMITTED, "Admitted"):
            appointment.appointment_status = AppointmentStatus.COMPLETED
            
        await self.db.flush()
        try:
            await self._create_queue_notification(
                appointment,
                f"Appointment #{appointment.appointment_number} completed (Token {appointment.queue_token or 'N/A'})",
                title="Appointment Completed",
                notification_type="APPOINTMENT_COMPLETED",
            )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch completion notification: %s", notif_exc)

        try:
            from app.models.pharmacy_model import Prescription
            from sqlalchemy import select, func
            rx_count = await self.db.scalar(
                select(func.count(Prescription.id)).where(Prescription.appointment_id == appointment.id)
            ) or 0
            if rx_count > 0:
                from app.services.notification_service import NotificationService
                await NotificationService(self.db).notify_pharmacists(
                    hospital_id=appointment.hospital_id,
                    title="Appointment Completed - Prescription Ready",
                    message=f"Appointment #{appointment.appointment_number} completed. Prescription ready for dispensing.",
                    notification_type="APPOINTMENT_COMPLETED",
                    reference_type="APPOINTMENT",
                    reference_id=appointment.id,
                    priority="NORMAL",
                )
        except Exception as pharm_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch appointment completion alert to pharmacists: %s", pharm_exc)
        return appointment

    async def skip_token(self, appointment_id: int, user_id: int, current_user = None) -> Appointment:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        status = str(appointment.appointment_status or "").strip()
        if status in (AppointmentStatus.CANCELLED, "Cancelled", "cancelled"):
            raise BadRequestException("Cannot skip token for a cancelled appointment.")

        if not appointment.check_in_time or not appointment.queue_token:
            raise BadRequestException("Appointment must be checked in before skipping token.")

        appointment.queue_status = "SKIPPED"
        await self.db.flush()
        return appointment

    async def _create_queue_notification(
        self,
        appointment: Appointment,
        message: str,
        title: str = "Appointment Queue Alert",
        notification_type: str = "QUEUE_ALERT",
    ) -> None:
        from app.models.doctor_model import Doctor
        from app.models.patient_model import Patient
        from app.services.notification_service import NotificationService
        from sqlalchemy import select
        import logging

        logger = logging.getLogger(__name__)
        doc_user_id = await self.db.scalar(
            select(Doctor.user_id).where(Doctor.id == appointment.doctor_id)
        )
        pat_user_id = await self.db.scalar(
            select(Patient.user_id).where(Patient.id == appointment.patient_id)
        )

        notif_service = NotificationService(self.db)
        for target_user_id in (doc_user_id, pat_user_id):
            if target_user_id:
                try:
                    await notif_service.dispatch_notification(
                        user_id=target_user_id,
                        title=title,
                        message=message,
                        notification_type=notification_type,
                        reference_type="APPOINTMENT",
                        reference_id=appointment.id,
                        priority="NORMAL",
                    )
                except Exception as user_notif_err:
                    logger.warning(
                        "Failed to dispatch %s notification to user %s: %s",
                        notification_type,
                        target_user_id,
                        user_notif_err,
                    )

        try:
            await notif_service.notify_receptionists(
                hospital_id=appointment.hospital_id,
                title=title,
                message=message,
                notification_type=notification_type,
                reference_type="APPOINTMENT",
                reference_id=appointment.id,
                priority="NORMAL",
            )
        except Exception as recp_notif_err:
            logger.warning("Failed to dispatch receptionist queue alert: %s", recp_notif_err)

    async def get_confirmed_visit_list(
        self,
        page: int = 1,
        limit: int = 20,
        search: str | None = None,
        doctor_id: int | None = None,
        department_id: int | None = None,
        appointment_date: date | None = None,
        current_user = None,
    ):
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * limit
        items = await self.repo.get_confirmed_appointments(
            skip=skip, limit=limit, search=search, doctor_id=doctor_id,
            department_id=department_id, appointment_date=appointment_date,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_confirmed_appointments(
            search=search, doctor_id=doctor_id,
            department_id=department_id, appointment_date=appointment_date,
            hospital_id=hospital_id,
        )

        responses = []
        for appt in items:
            p_name = f"{appt.patient.first_name} {appt.patient.last_name}" if appt.patient else ""
            doc_name = f"Dr. {appt.doctor.first_name} {appt.doctor.last_name}" if appt.doctor else ""
            dept_name = appt.department.department_name if appt.department else None

            responses.append(
                ConfirmedVisitResponse(
                    appointment_id=appt.id,
                    appointment_number=appt.appointment_number,
                    patient_id=appt.patient_id,
                    patient_name=p_name,
                    doctor_id=appt.doctor_id,
                    doctor_name=doc_name,
                    department_name=dept_name,
                    appointment_date=appt.appointment_date,
                    appointment_time=appt.appointment_time,
                    status=appt.appointment_status,
                    check_in_time=appt.check_in_time,
                    queue_token=appt.queue_token,
                    queue_status=appt.queue_status
                )
            )

        return build_paginated_result(responses, total, page, limit)

    async def download_appointment_pdf(self, appointment_id: int, current_user = None) -> bytes:
        from datetime import date, timedelta, timezone
        from zoneinfo import ZoneInfo
        from fastapi.concurrency import run_in_threadpool
        from jinja2 import Environment, FileSystemLoader
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.clinical_record_model import ClinicalRecord
        from app.models.pharmacy_model import Prescription, PrescriptionItem
        from app.core.dependencies import resolve_tenant_id
        from app.repositories.billing_repository import BillingRepository
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.pdf_generator import html_to_pdf

        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        status_lower = appointment.appointment_status.lower().strip() if appointment.appointment_status else ""
        if status_lower not in ("completed", "checked-out"):
            raise BadRequestException("Only completed appointments can be downloaded")

        # Explicitly fetch related entities to avoid lazy-loading on async SQLAlchemy session
        from app.models.patient_model import Patient
        from app.models.doctor_model import Doctor
        from app.models.department_model import Department

        patient = None
        if appointment.patient_id:
            try:
                p_res = await self.db.execute(select(Patient).where(Patient.id == appointment.patient_id))
                patient = p_res.scalar_one_or_none()
            except Exception:
                pass
            if not patient:
                patient = getattr(appointment, "patient", None)

        doctor = None
        if appointment.doctor_id:
            try:
                d_res = await self.db.execute(select(Doctor).where(Doctor.id == appointment.doctor_id))
                doctor = d_res.scalar_one_or_none()
            except Exception:
                pass
            if not doctor:
                doctor = getattr(appointment, "doctor", None)

        department = None
        if appointment.department_id:
            try:
                dp_res = await self.db.execute(select(Department).where(Department.department_id == appointment.department_id))
                department = dp_res.scalar_one_or_none()
            except Exception:
                pass
            if not department:
                department = getattr(appointment, "department", None)

        # Fetch clinical record
        cr_stmt = select(ClinicalRecord).where(
            ClinicalRecord.appointment_id == appointment_id,
            ClinicalRecord.is_deleted == False
        )
        cr_res = await self.db.execute(cr_stmt)
        clinical_record = cr_res.scalar_one_or_none()

        # Fetch prescriptions with items and medicines
        pr_stmt = select(Prescription).where(
            Prescription.appointment_id == appointment_id,
            Prescription.is_deleted == False
        ).order_by(Prescription.id.asc()).options(
            selectinload(Prescription.items).selectinload(PrescriptionItem.medicine)
        )
        pr_res = await self.db.execute(pr_stmt)
        prescriptions = pr_res.scalars().all()

        # Header branding via centralized BrandingResolverService
        branding_ctx = await BrandingResolverService.resolve_branding(
            self.db, current_user, hospital_id=appointment.hospital_id or hospital_id
        )

        # Patient Details
        p_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "N/A"
        gender = (patient.gender or "N/A").title() if (patient and patient.gender) else "N/A"
        age_str = None
        if patient and patient.dob:
            today = date.today()
            dob = patient.dob
            calc_age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
            age_str = f"{calc_age} Yrs"
        if age_str and gender != "N/A":
            age_gender_str = f"{age_str}, {gender}"
        elif age_str:
            age_gender_str = age_str
        else:
            age_gender_str = gender

        patient_code = (patient.patient_code if patient and patient.patient_code else None) or "-"
        patient_phone = (patient.phone if patient and patient.phone else None) or "-"
        patient_email = (patient.email if patient and patient.email else None) or "-"
        patient_address = (
            ", ".join(
                str(part).strip()
                for part in (
                    getattr(patient, "address", None),
                    getattr(patient, "city", None),
                    getattr(patient, "state", None),
                    getattr(patient, "pincode", None),
                )
                if part and str(part).strip()
            )
            if patient
            else ""
        ) or "-"

        # Doctor Details
        doc_name = f"Dr. {doctor.first_name} {doctor.last_name}".strip() if doctor else "N/A"
        dept_name = department.department_name if department else ""
        doc_spec = (doctor.specialization or "").strip() if doctor else ""
        if doc_spec and dept_name and doc_spec.lower() != dept_name.lower():
            doc_role_line = f"{doc_spec.upper()} ({dept_name.upper()})"
        elif doc_spec:
            doc_role_line = doc_spec.upper()
        elif dept_name:
            doc_role_line = dept_name.upper()
        else:
            doc_role_line = ""
        doc_qual = (doctor.qualification or "").strip() if doctor else ""
        doc_license = (doctor.license_number or "").strip() if doctor else ""
        doctor_contact = ((doctor.phone or doctor.email) if doctor else None) or "-"

        # Appointment Details
        appt_date_str = (
            appointment.appointment_date.strftime("%a, %d %b %Y")
            if appointment.appointment_date
            else "-"
        )
        appt_time = appointment.appointment_time
        if isinstance(appt_time, timedelta):
            appt_time = (datetime.min + appt_time).time()
        appt_time_str = appt_time.strftime("%I:%M %p").lstrip("0") if appt_time else "-"
        appt_type = (appointment.appointment_type or "").strip()
        consult_type = (appointment.consultation_type or "").strip()
        if appt_type and consult_type and appt_type.lower() != consult_type.lower():
            appt_type_str = f"{appt_type} ({consult_type})"
        else:
            appt_type_str = appt_type or consult_type or "-"

        # Appointment Information & Additional Notes
        symptoms_text = (
            (clinical_record.symptoms if clinical_record else None)
            or appointment.symptoms
            or "No symptoms recorded"
        )
        reason_text = (
            (appointment.admission_reason or "").strip()
            or (appointment.symptoms or "").strip()
            or (clinical_record.symptoms if clinical_record and clinical_record.symptoms else "").strip()
            or "-"
        )
        notes_text = (
            (clinical_record.notes if clinical_record else None)
            or appointment.notes
            or "No additional notes"
        )

        # Billing & Payment Information (handles multiple payments and excludes refunds)
        billing = None
        if appointment.patient_id:
            billing = await BillingRepository(self.db).get_by_patient_and_appointment(
                appointment.patient_id, appointment.id
            )

        ist_tz = ZoneInfo("Asia/Kolkata")
        if billing is not None:
            subtotal_val = float(billing.subtotal or 0.0)
            discount_val = float(billing.discount_amount or 0.0)
            tax_val = float(billing.gst_amount or 0.0) + float(billing.tax_amount or 0.0)
            total_val = float(billing.total_amount or 0.0)
            gst_rate_val = float(billing.gst_rate or 0.0)
            if gst_rate_val > 0:
                rate_str = str(int(gst_rate_val)) if gst_rate_val.is_integer() else f"{gst_rate_val:.1f}"
                tax_label = f"GST @ {rate_str}%"
            else:
                tax_label = "GST"

            completed_payments = sorted(
                [
                    p
                    for p in (billing.payments or [])
                    if not getattr(p, "is_refund", False)
                    and (getattr(p, "status", "") or "").lower() == "completed"
                ],
                key=lambda p: (p.payment_date or datetime.min, p.id or 0),
            )
            methods: list[str] = []
            tx_refs: list[str] = []
            for pay in completed_payments:
                m = (pay.payment_method or "").strip()
                if m and m not in methods:
                    methods.append(m)
                ref = (pay.transaction_ref or "").strip()
                if ref and ref not in tx_refs:
                    tx_refs.append(ref)

            latest_pay_date_str = "-"
            if completed_payments and completed_payments[-1].payment_date:
                from app.utils.helpers import format_datetime_ist_12h
                latest_pay_date_str = format_datetime_ist_12h(
                    completed_payments[-1].payment_date,
                    assume_utc_if_naive=True,
                )

            payment_ctx = {
                "consultation_fee": f"{subtotal_val:.2f}",
                "discount": f"{discount_val:.2f}",
                "tax_label": tax_label,
                "tax_amount": f"{tax_val:.2f}",
                "total_amount": f"{total_val:.2f}",
                "method": ", ".join(methods) if methods else "-",
                "transaction_id": ", ".join(tx_refs) if tx_refs else "-",
                "date": latest_pay_date_str,
            }
        else:
            fee_val = float(doctor.consultation_fee) if (doctor and doctor.consultation_fee is not None) else 0.0
            payment_ctx = {
                "consultation_fee": f"{fee_val:.2f}",
                "discount": "0.00",
                "tax_label": "GST",
                "tax_amount": "0.00",
                "total_amount": f"{fee_val:.2f}",
                "method": "-",
                "transaction_id": "-",
                "date": "-",
            }

        from app.utils.helpers import format_datetime_ist_12h, utc_now
        jinja_env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = jinja_env.get_template("appointment_visit_summary_template.html")
        html_content = template.render(
            hospital_name=branding_ctx.hospital_name,
            hospital_address=branding_ctx.hospital_address,
            hospital_phone=branding_ctx.hospital_phone,
            hospital_email=branding_ctx.hospital_email,
            hospital_website=branding_ctx.hospital_website,
            logo_data_uri=branding_ctx.logo_data_uri,
            logo_base64=branding_ctx.logo_base64,
            is_nabh_accredited=branding_ctx.is_nabh_accredited,
            accreditation_logo_data_uri=branding_ctx.accreditation_logo_data_uri,
            doctor_name=doc_name,
            doctor_role_line=doc_role_line,
            doctor_qualification=doc_qual,
            doctor_license_number=doc_license,
            doctor_contact=doctor_contact,
            patient_name=p_name,
            age_gender_str=age_gender_str,
            patient_code=patient_code,
            patient_phone=patient_phone,
            patient_email=patient_email,
            patient_address=patient_address,
            appointment_number=appointment.appointment_number,
            appointment_date_str=appt_date_str,
            appointment_time_str=appt_time_str,
            appointment_type_str=appt_type_str,
            reason_for_visit=reason_text,
            symptoms=symptoms_text,
            doctor_notes=notes_text,
            payment=payment_ctx,
            downloaded_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
        )
        return await run_in_threadpool(html_to_pdf, html_content)

    async def search_scheduled_doctors(
        self,
        appointment_date: date,
        appointment_time: time | None = None,
        department_id: int | None = None,
        specialization: str | None = None,
        current_user = None,
    ) -> list[ScheduledDoctorResponse]:
        from app.models.doctor_model import Doctor, DoctorSchedule
        from sqlalchemy import select
        from datetime import time as dt_time
        from app.core.dependencies import resolve_tenant_id

        hospital_id = resolve_tenant_id(current_user)

        # 1. Convert appointment_date to weekday (0 = Monday, 6 = Sunday)
        day_of_week = appointment_date.weekday()

        # 2. Base query: Join DoctorSchedule with Doctor
        query = (
            select(Doctor, DoctorSchedule)
            .join(DoctorSchedule, DoctorSchedule.doctor_id == Doctor.id)
            .where(
                Doctor.is_deleted.is_(False),
                DoctorSchedule.day_of_week == day_of_week,
                DoctorSchedule.is_active.is_(True)
            )
        )
        if hospital_id is not None:
            query = query.where(Doctor.hospital_id == hospital_id)

        # Apply filters
        if department_id is not None:
            query = query.where(Doctor.department_id == department_id)
        if specialization is not None and specialization.strip() != "":
            query = query.where(Doctor.specialization.ilike(f"%{specialization.strip()}%"))

        result = await self.db.execute(query)
        rows = result.all()

        response_list = []
        for doctor, sched in rows:
            is_available = True

            # If appointment_time is provided, evaluate availability for the exact slot
            if appointment_time is not None:
                if doctor.availability_status in ("onleave", "on_leave"):
                    is_available = False
                else:
                    try:
                        from app.services.booking_validation_service import BookingValidationService
                        val_service = BookingValidationService(self.db)
                        await val_service.validate(
                            doctor_id=doctor.id,
                            appointment_date=appointment_date,
                            appointment_time=appointment_time
                        )
                        is_available = True
                    except Exception:
                        is_available = False

            response_list.append(
                ScheduledDoctorResponse(
                    doctor_id=doctor.id,
                    first_name=doctor.first_name,
                    last_name=doctor.last_name,
                    specialization=doctor.specialization,
                    department_id=doctor.department_id,
                    consultation_fee=doctor.consultation_fee,
                    day_of_week=sched.day_of_week,
                    start_time=sched.start_time,
                    end_time=sched.end_time,
                    slot_duration_minutes=sched.slot_duration_minutes,
                    is_available=is_available
                )
            )

        return response_list

    async def recommend_admission(
        self,
        appointment_id: int,
        data: AdmitRecommendationRequest,
        user_id: int,
        current_user = None,
    ) -> AdmitRecommendationResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")

        doctor = await self.doctor_repo.get_by_user_id(user_id)
        if doctor and appointment.doctor_id != doctor.id:
            from app.models.user_model import User
            from app.core.constants import UserRole
            from sqlalchemy import select
            user_res = await self.db.execute(select(User).where(User.id == user_id))
            user = user_res.scalar_one_or_none()
            if user and user.role and user.role.name not in UserRole.ADMIN_ROLES:
                raise BadRequestException("You can only recommend admission for your own appointments")

        if appointment.appointment_status in (AppointmentStatus.CANCELLED, AppointmentStatus.NO_SHOW, "Cancelled", "No Show"):
            raise BadRequestException(f"Cannot recommend admission for an appointment with status: {appointment.appointment_status}")

        if appointment.appointment_status in (AppointmentStatus.PENDING, "Pending"):
            raise BadRequestException("Cannot recommend admission for an appointment that is pending. Please confirm and check in the patient first.")

        if not appointment.check_in_time and appointment.appointment_status not in (AppointmentStatus.COMPLETED, "Checked-In", "In-Progress") and (appointment.queue_status or "").upper() not in ("CHECKED_IN", "IN_CONSULTATION", "COMPLETED"):
            raise BadRequestException("Cannot recommend admission for a patient who has not checked in. Please check in the patient first.")

        from app.core.constants import AdmissionStatus, AppointmentType, EmergencyDisposition
        from app.utils.helpers import generate_admission_number
        appointment.appointment_type = "IPD"
        appointment.appointment_status = AppointmentStatus.COMPLETED
        appointment.queue_status = "COMPLETED"
        appointment.admission_status = AdmissionStatus.ADMIT_RECOMMENDED
        appointment.admission_number = appointment.admission_number or generate_admission_number()
        appointment.admission_recommended = True
        appointment.admission_reason = data.admission_reason
        appointment.expected_los = data.expected_los
        appointment.recommended_ward = data.recommended_ward
        appointment.disposition = EmergencyDisposition.ADMIT.value
        if data.notes:
            appointment.notes = f"{appointment.notes or ''}\n[Admission Notes]: {data.notes}".strip()

        diagnosis_val = data.diagnosis
        if diagnosis_val:
            from app.models.clinical_record_model import ClinicalRecord
            from sqlalchemy import select
            cr_res = await self.db.execute(
                select(ClinicalRecord).where(ClinicalRecord.appointment_id == appointment.id)
            )
            clinical_record = cr_res.scalar_one_or_none()
            if isinstance(clinical_record, ClinicalRecord):
                clinical_record.diagnosis = diagnosis_val
                if data.notes:
                    clinical_record.notes = f"{clinical_record.notes or ''}\n[Admission Notes]: {data.notes}".strip()
            else:
                clinical_record = ClinicalRecord(
                    patient_id=appointment.patient_id,
                    doctor_id=appointment.doctor_id,
                    appointment_id=appointment.id,
                    diagnosis=diagnosis_val,
                    notes=data.notes,
                )
                self.db.add(clinical_record)

            if appointment.patient:
                appointment.patient.diagnosis = diagnosis_val

        await self.db.flush()

        allocated_bed = None
        if getattr(data, "bed_id", None):
            from app.services.bed_allocation_service import BedAllocationService
            from app.schemas.bed_allocation_schema import BedAllocationRequest
            from app.utils.helpers import utc_now

            bed_alloc_service = BedAllocationService(self.db)
            allocated_bed = await bed_alloc_service.allocate_bed(
                bed_id=data.bed_id,
                data=BedAllocationRequest(
                    patientId=appointment.patient_id,
                    appointmentId=appointment.id,
                    admissionDate=utc_now(),
                    notes=data.notes or f"Allocated upon admission recommendation for appointment #{appointment.appointment_number}",
                ),
                current_user=current_user,
            )

        patient_name = appointment.patient_name or f"Patient ID {appointment.patient_id}"
        await self._create_queue_notification(
            appointment,
            f"Admission recommended for {patient_name} (Admission No: {appointment.admission_number}). Please allocate a bed."
        )

        try:
            if appointment.hospital_id is not None:
                from sqlalchemy import select, func
                from app.models.user_model import User
                from app.models.role_model import Role
                from app.services.notification_service import NotificationService

                recp_stmt = (
                    select(User)
                    .join(Role, User.role_id == Role.id)
                    .where(
                        User.hospital_id == appointment.hospital_id,
                        User.is_active.is_(True),
                        func.lower(Role.name).in_(["receptionist", "reception"]),
                    )
                )
                recp_res = await self.db.execute(recp_stmt)
                receptionists = recp_res.scalars().all()
                unique_receptionists = {u.id: u for u in receptionists}.values()

                notif_service = NotificationService(self.db)
                for recp in unique_receptionists:
                    await notif_service.dispatch_notification(
                        user_id=recp.id,
                        title="Admission Recommended",
                        message=f"Admission recommended for {patient_name} (Admission No: {appointment.admission_number}). Please allocate a bed.",
                        notification_type="ADMISSION_RECOMMENDED",
                        reference_type="APPOINTMENT",
                        reference_id=appointment.id,
                        priority="HIGH",
                        hospital_id=appointment.hospital_id,
                    )
        except Exception as recp_err:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch admission recommendation notification to receptionists: %s", recp_err)

        return AdmitRecommendationResponse(
            appointment_id=appointment.id,
            admission_number=appointment.admission_number,
            patient_id=appointment.patient_id,
            doctor_id=appointment.doctor_id,
            appointment_status=appointment.appointment_status,
            admission_status=appointment.admission_status,
            admission_recommended=appointment.admission_recommended,
            admission_reason=appointment.admission_reason,
            expected_los=appointment.expected_los,
            recommended_ward=appointment.recommended_ward,
            diagnosis=diagnosis_val or (appointment.patient.diagnosis if appointment.patient else None),
            notes=data.notes,
            disposition=appointment.disposition,
            allocated_bed_id=allocated_bed.id if allocated_bed else None,
            allocated_bed_name=allocated_bed.name if allocated_bed else None,
        )

    async def update_triage(
        self,
        appointment_id: int,
        data: EmergencyTriageRequest,
        user_id: int,
        current_user = None,
    ) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        appointment.triage_level = data.triage_level
        if data.triage_notes is not None:
            appointment.triage_notes = data.triage_notes
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("update_triage", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)
        return AppointmentResponse.model_validate(appointment)

    async def update_disposition(
        self,
        appointment_id: int,
        data: EmergencyDispositionRequest,
        user_id: int,
        current_user = None,
    ) -> AppointmentResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)
        appointment = await self.repo.get_by_id(appointment_id, hospital_id=hospital_id)
        if not appointment:
            raise NotFoundException("Appointment not found")
        disp_clean = data.disposition.strip().upper()
        appointment.disposition = disp_clean
        if data.referred_to is not None:
            appointment.referred_to = data.referred_to
        if data.referral_reason is not None:
            appointment.referral_reason = data.referral_reason
        if data.notes:
            appointment.notes = f"{appointment.notes or ''}\n[Disposition Notes]: {data.notes}".strip()
        if (appointment.admission_status or "").strip().lower() == "discharged":
            from app.models.nurse_model import NursePatientAssignment
            from sqlalchemy import update
            await self.db.execute(
                update(NursePatientAssignment)
                .where(
                    NursePatientAssignment.patient_id == appointment.patient_id,
                    NursePatientAssignment.status == "Active",
                )
                .values(status="Inactive")
            )
        appointment = await self.repo.update(appointment)
        await self.audit_repo.create("update_disposition", "appointments", user_id=user_id, resource_id=str(appointment.id), hospital_id=appointment.hospital_id)
        return AppointmentResponse.model_validate(appointment)

    async def get_pending_admissions(self, current_user = None) -> list[PendingAdmissionItem]:
        from app.models.bed_allocation_model import Bed
        from app.models.doctor_model import Doctor
        from app.models.patient_model import Patient
        from app.core.constants import AdmissionStatus, AppointmentType
        from app.core.dependencies import resolve_tenant_id
        from sqlalchemy import select, and_, not_, exists, or_
        from sqlalchemy.orm import selectinload

        hospital_id = resolve_tenant_id(current_user)

        admit_rec_variants = [
            "Admit Recommended",
            "admit recommended",
            "Admit-Recommended",
            "admit-recommended",
            "admit_recommended",
            "ADMIT_RECOMMENDED",
        ]

        excluded_adm_variants = [
            "Admitted",
            "admitted",
            "ADMITTED",
            "Discharged",
            "discharged",
            "DISCHARGED",
            "Cancelled",
            "cancelled",
            "CANCELLED",
        ]

        excluded_appt_variants = [
            "Admitted",
            "admitted",
            "ADMITTED",
            "Cancelled",
            "cancelled",
            "CANCELLED",
        ]

        stmt = (
            select(Appointment)
            .options(
                selectinload(Appointment.patient),
                selectinload(Appointment.doctor).selectinload(Doctor.department),
                selectinload(Appointment.department),
                selectinload(Appointment.clinical_record),
            )
            .where(
                or_(
                    Appointment.admission_status.in_(admit_rec_variants),
                    and_(
                        Appointment.admission_recommended.is_(True),
                        or_(
                            Appointment.admission_status.is_(None),
                            Appointment.admission_status.in_(admit_rec_variants),
                        ),
                    ),
                    and_(
                        Appointment.appointment_type.in_(["IPD", "Emergency", "emergency", AppointmentType.IPD.value, AppointmentType.EMERGENCY.value]),
                        or_(
                            Appointment.admission_status.is_(None),
                            Appointment.admission_status.notin_(
                                [
                                    "Not Recommended",
                                    "not recommended",
                                    "Not-Recommended",
                                    "not-recommended",
                                    "not_recommended",
                                ]
                            ),
                        ),
                    ),
                ),
                or_(
                    Appointment.admission_status.is_(None),
                    Appointment.admission_status.notin_(excluded_adm_variants),
                ),
                or_(
                    Appointment.appointment_status.is_(None),
                    Appointment.appointment_status.notin_(excluded_appt_variants),
                ),
                not_(
                    exists().where(
                        and_(
                            Bed.patient_id == Appointment.patient_id,
                            Bed.status == "Occupied",
                        )
                    )
                ),
            )
        )
        if hospital_id is not None:
            stmt = stmt.where(Appointment.hospital_id == hospital_id)
        stmt = stmt.order_by(Appointment.updated_at.desc(), Appointment.id.desc())
        res = await self.db.execute(stmt)
        appointments = list(res.scalars().all())

        items: list[PendingAdmissionItem] = []
        for a in appointments:
            p = None
            if hasattr(a, "__dict__") and "patient" in a.__dict__:
                p = a.__dict__["patient"]
            elif hasattr(a, "patient") and not hasattr(a, "__table__"):
                p = a.patient
            if not p and a.patient_id:
                p = await self.db.get(Patient, a.patient_id)

            d = None
            if hasattr(a, "__dict__") and "doctor" in a.__dict__:
                d = a.__dict__["doctor"]
            elif hasattr(a, "doctor") and not hasattr(a, "__table__"):
                d = a.doctor
            if not d and a.doctor_id:
                d = await self.db.get(Doctor, a.doctor_id)

            dept_name = None
            if d:
                dept_obj = None
                if hasattr(d, "__dict__") and "department" in d.__dict__:
                    dept_obj = d.__dict__["department"]
                elif hasattr(d, "department") and not hasattr(d, "__table__"):
                    dept_obj = d.department
                if dept_obj and hasattr(dept_obj, "name") and isinstance(getattr(dept_obj, "name", None), str):
                    dept_name = dept_obj.name
                elif dept_obj and hasattr(dept_obj, "department_name") and isinstance(getattr(dept_obj, "department_name", None), str):
                    dept_name = dept_obj.department_name

            if not dept_name:
                appt_dept = None
                if hasattr(a, "__dict__") and "department" in a.__dict__:
                    appt_dept = a.__dict__["department"]
                elif hasattr(a, "department") and not hasattr(a, "__table__"):
                    appt_dept = a.department
                if appt_dept and hasattr(appt_dept, "name") and isinstance(getattr(appt_dept, "name", None), str):
                    dept_name = appt_dept.name
                elif appt_dept and hasattr(appt_dept, "department_name") and isinstance(getattr(appt_dept, "department_name", None), str):
                    dept_name = appt_dept.department_name

            cr_obj = None
            if hasattr(a, "__dict__") and "clinical_record" in a.__dict__:
                cr_obj = a.__dict__["clinical_record"]
            elif hasattr(a, "clinical_record") and not hasattr(a, "__table__"):
                cr_obj = a.clinical_record

            p_age = None
            if p and getattr(p, "dob", None) and hasattr(p.dob, "year"):
                today = date.today()
                dob = p.dob
                p_age = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

            p_info = PendingAdmissionPatientInfo(
                id=p.id if p else a.patient_id,
                patient_code=p.patient_code if p else "",
                first_name=p.first_name if p else "",
                last_name=p.last_name if p else "",
                gender=p.gender if p else None,
                age=p_age,
                phone=p.phone if p else None,
            )
            d_info = PendingAdmissionDoctorInfo(
                id=d.id if d else a.doctor_id,
                first_name=d.first_name if d else "",
                last_name=d.last_name if d else "",
                specialization=d.specialization if d else None,
                department_name=dept_name,
            )
            diagnosis_val = (p.diagnosis if p else None) or (cr_obj.diagnosis if cr_obj else None)
            items.append(
                PendingAdmissionItem(
                    appointment_id=a.id,
                    admission_number=a.admission_number,
                    patient_id=a.patient_id,
                    appointment_number=a.appointment_number,
                    appointment_date=a.appointment_date,
                    appointment_status=a.appointment_status,
                    admission_status=a.admission_status or (AdmissionStatus.ADMIT_RECOMMENDED if (a.admission_recommended or (a.appointment_type or "").upper() in ("IPD", "EMERGENCY")) else None),
                    admission_recommended=bool(a.admission_recommended or (a.appointment_type or "").upper() in ("IPD", "EMERGENCY")),
                    admission_reason=a.admission_reason,
                    expected_los=a.expected_los,
                    recommended_ward=a.recommended_ward,
                    diagnosis=diagnosis_val,
                    patient=p_info,
                    doctor=d_info,
                    created_at=a.created_at,
                )
            )

        return items

    def _resolve_date_filter(
        self,
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[date | None, date | None]:
        if date_filter is not None:
            valid_filters = {"today", "yesterday", "last_7_days", "last_30_days", "last_3_months", "overall", "custom"}
            if date_filter not in valid_filters:
                raise BadRequestException(f"Invalid date_filter. Must be one of: {', '.join(sorted(valid_filters))}")

            if date_filter == "custom":
                if not start_date or not end_date:
                    raise BadRequestException("Both start_date and end_date are required when date_filter is 'custom'")
                if start_date > end_date:
                    raise BadRequestException("start_date cannot be greater than end_date")

        filter_start = None
        filter_end = None

        if date_filter:
            from datetime import timedelta
            from app.utils.helpers import get_today_ist
            today = get_today_ist()

            if date_filter == "today":
                filter_start = today
                filter_end = today
            elif date_filter == "yesterday":
                yesterday = today - timedelta(days=1)
                filter_start = yesterday
                filter_end = yesterday
            elif date_filter == "last_7_days":
                filter_start = today - timedelta(days=7)
                filter_end = today
            elif date_filter == "last_30_days":
                filter_start = today - timedelta(days=30)
                filter_end = today
            elif date_filter == "last_3_months":
                import calendar
                month = today.month - 3
                year = today.year
                if month <= 0:
                    year -= 1
                    month += 12
                day = min(today.day, calendar.monthrange(year, month)[1])
                filter_start = date(year, month, day)
                filter_end = today
            elif date_filter == "custom":
                filter_start = start_date
                filter_end = end_date

        return filter_start, filter_end

    async def export_appointments(
        self,
        format_type: str,
        doctor_id: int | None = None,
        department_id: int | None = None,
        patient_id: int | None = None,
        status: str | None = None,
        admission_status: str | None = None,
        appointment_date: date | None = None,
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        appointment_type: str | None = None,
        booking_source: str | None = None,
        triage_level: int | None = None,
        disposition: str | None = None,
        search: str | None = None,
        current_user = None,
        x_hospital_id: int | None = None,
    ) -> tuple[bytes, str]:
        from io import BytesIO
        from datetime import datetime
        import os
        from app.core.exceptions import BadRequestException, ForbiddenException
        from app.core.dependencies import resolve_tenant_id
        from app.utils.helpers import format_datetime_ist_12h, utc_now

        # 1. Access Control
        role_name = ""
        if current_user:
            role = getattr(current_user, "role", None)
            if hasattr(role, "name"):
                role_name = str(role.name).lower()
            elif isinstance(role, str):
                role_name = role.lower()

        if role_name == "patient":
            raise ForbiddenException("Patients are not authorized to export appointment records")

        hospital_id = await self._resolve_and_validate_tenant_id(current_user, x_hospital_id=x_hospital_id)

        # Doctor auto-scoping
        if role_name == "doctor" and current_user:
            from app.repositories.doctor_repository import DoctorRepository
            doctor = await DoctorRepository(self.db).get_by_user_id(current_user.id)
            if doctor:
                doctor_id = doctor.id

        # 2. Date Filter Resolution
        filter_start, filter_end = self._resolve_date_filter(date_filter, start_date, end_date)
        if not filter_start and not filter_end and (start_date or end_date):
            filter_start = start_date
            filter_end = end_date

        # 3. Fetch Data (limit 10,000 safety guardrail)
        appointments = await self.repo.list_for_export(
            patient_id=patient_id,
            doctor_id=doctor_id,
            department_id=department_id,
            status=status,
            appointment_date=appointment_date,
            start_date=filter_start,
            end_date=filter_end,
            appointment_type=appointment_type,
            booking_source=booking_source,
            admission_status=admission_status,
            triage_level=triage_level,
            disposition=disposition,
            search=search,
            hospital_id=hospital_id,
            limit=10000,
        )

        # 4. Resolve Hospital Branding via centralized BrandingResolverService
        from app.services.branding_resolver_service import BrandingResolverService
        branding_ctx = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        hospital_name = branding_ctx.hospital_name
        hospital_address = branding_ctx.hospital_address
        hospital_phone = branding_ctx.hospital_phone
        hospital_email = branding_ctx.hospital_email
        hospital_website = branding_ctx.hospital_website
        hospital_logo = branding_ctx.logo_file_path

        # 5. Export Format Execution
        clean_format = str(format_type).strip().lower()
        if clean_format not in ("excel", "pdf"):
            raise BadRequestException("Invalid export format. Allowed formats are 'excel' and 'pdf'")

        if clean_format == "excel":
            import base64
            import openpyxl
            from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Appointments Export"

            # Row 5: Table Headers
            headers = [
                "Sr. No.", "Appointment Number", "Date", "Time", "Token",
                "Patient Code", "Patient Name", "Patient Phone", "Doctor",
                "Department", "Type", "Booking Source", "Status",
                "Queue Status", "Admission Status", "Check-In Time", "Check-Out Time", "Notes"
            ]
            last_col_letter = get_column_letter(len(headers))

            # Resolve hospital logo (50 mm width at 96 DPI ≈ 189 px, preserving aspect ratio)
            logo_img = None
            try:
                from openpyxl.drawing.image import Image as XLImage

                logo_source = None
                raw_logo_path = hospital_logo or getattr(branding_ctx, "logo_path", None)
                raw_data_uri = getattr(branding_ctx, "logo_data_uri", None)
                if raw_logo_path and os.path.exists(raw_logo_path):
                    logo_source = raw_logo_path
                elif raw_data_uri and "," in raw_data_uri:
                    b64_part = raw_data_uri.split(",", 1)[1].strip()
                    logo_source = BytesIO(base64.b64decode(b64_part))

                if logo_source is not None:
                    logo_img = XLImage(logo_source)
                    target_w_px = round(50 * 96 / 25.4)  # 50 mm -> ~189 px
                    orig_w = getattr(logo_img, "width", 0) or 0
                    orig_h = getattr(logo_img, "height", 0) or 0
                    if orig_w > 0 and orig_h > 0:
                        scale = target_w_px / orig_w
                        logo_img.width = target_w_px
                        logo_img.height = max(1, int(round(orig_h * scale)))
                    else:
                        logo_img.width = target_w_px
                        logo_img.height = 60
                    ws.add_image(logo_img, "A1")
            except Exception:
                logo_img = None

            # Set row dimensions for header area; expand if needed so logo never overlaps Row 5
            r1_h, r2_h, r3_h, r4_h = 26.0, 22.0, 20.0, 12.0
            if logo_img is not None:
                needed_pt = (logo_img.height * 72.0 / 96.0) + 6.0
                current_pt = r1_h + r2_h + r3_h
                if needed_pt > current_pt:
                    r4_h = max(r4_h, round(needed_pt - current_pt + 6.0, 1))
            ws.row_dimensions[1].height = r1_h
            ws.row_dimensions[2].height = r2_h
            ws.row_dimensions[3].height = r3_h
            ws.row_dimensions[4].height = r4_h
            ws.row_dimensions[5].height = 24

            text_start_col = 3 if logo_img is not None else 1
            text_start_letter = get_column_letter(text_start_col)

            # Row 1: Hospital Name
            c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(hospital_name or "NexaCare Hospital"))
            c1.font = Font(size=14, bold=True, color="2563EB")
            c1.alignment = Alignment(horizontal="left", vertical="center")

            # Row 2: Hospital Address + Phone + Email + Website
            sub_info = []
            if hospital_address:
                sub_info.append(hospital_address)
            if hospital_phone:
                sub_info.append(f"Phone: {hospital_phone}")
            if hospital_email:
                sub_info.append(f"Email: {hospital_email}")
            if hospital_website:
                sub_info.append(f"Web: {hospital_website}")
            c2 = ws.cell(row=2, column=text_start_col, value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Appointment Management System"))
            c2.font = Font(size=9, italic=True, color="475569")
            c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # Row 3: Report Title & Timestamp & Total Records
            gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            scope_desc = ""
            if appointment_date:
                scope_desc = f" | Date: {appointment_date}"
            elif filter_start and filter_end:
                scope_desc = f" | Filter: {filter_start} to {filter_end}"
            c3 = ws.cell(
                row=3,
                column=text_start_col,
                value=sanitize_excel_cell(f"APPOINTMENTS REPORT  |  Generated At: {gen_time}  |  Total Records: {len(appointments)}{scope_desc}"),
            )
            c3.font = Font(size=10, bold=True, color="1E293B")
            c3.alignment = Alignment(horizontal="left", vertical="center")

            # Merge header text across C-<last> (or A-<last> when no logo)
            ws.merge_cells(f"{text_start_letter}1:{last_col_letter}1")
            ws.merge_cells(f"{text_start_letter}2:{last_col_letter}2")
            ws.merge_cells(f"{text_start_letter}3:{last_col_letter}3")

            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=10)
            center_align = Alignment(horizontal="center", vertical="top")
            left_align = Alignment(horizontal="left", vertical="top", wrap_text=True)

            thin_border = Border(
                left=Side(style="thin", color="CBD5E1"),
                right=Side(style="thin", color="CBD5E1"),
                top=Side(style="thin", color="CBD5E1"),
                bottom=Side(style="thin", color="CBD5E1"),
            )

            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=5, column=col_idx, value=header)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center" if col_idx in (1, 3, 4, 5, 11, 12, 13, 14, 15) else "left", vertical="center", wrap_text=True)

            # Data rows start at row 6
            for sr_no, a in enumerate(appointments, start=1):
                row_idx = sr_no + 5
                p = a.patient
                d = a.doctor
                dept = a.department

                p_code = p.patient_code if p else ""
                p_name = f"{p.first_name or ''} {p.last_name or ''}".strip() if p else ""
                p_phone = p.phone if p else ""

                doc_name = f"Dr. {d.first_name} {d.last_name}" if d else ""
                dept_name = dept.department_name if dept else ""

                row_vals = [
                    sr_no,
                    a.appointment_number,
                    str(a.appointment_date) if a.appointment_date else "",
                    a.appointment_time.strftime("%H:%M") if a.appointment_time else "",
                    a.queue_token or (str(a.token_number) if a.token_number else ""),
                    p_code,
                    p_name,
                    p_phone,
                    doc_name,
                    dept_name,
                    a.appointment_type or "OPD",
                    a.booking_source or "staff",
                    a.appointment_status or "Pending",
                    a.queue_status or "",
                    a.admission_status or ("Admit Recommended" if a.admission_recommended else ""),
                    format_datetime_ist_12h(a.check_in_time, assume_utc_if_naive=True, empty=""),
                    format_datetime_ist_12h(a.check_out_time, assume_utc_if_naive=True, empty=""),
                    a.notes or "",
                ]

                for col_idx, val in enumerate(row_vals, start=1):
                    cell = ws.cell(row=row_idx, column=col_idx, value=sanitize_excel_cell(val))
                    cell.border = thin_border
                    if col_idx in (1, 3, 4, 5, 11, 12, 13, 14, 15):
                        cell.alignment = center_align
                    else:
                        cell.alignment = left_align

            ws.freeze_panes = "A6"
            ws.auto_filter.ref = f"A5:{last_col_letter}{ws.max_row}"

            # Auto-fit columns
            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    if cell.row < 5:
                        continue
                    val_str = str(cell.value or "")
                    if "\n" in val_str:
                        max_len = max(max_len, max(len(l) for l in val_str.split("\n")))
                    else:
                        max_len = max(max_len, len(val_str))
                ws.column_dimensions[col_letter].width = max(max_len + 3, 11)

            if logo_img is not None:
                ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 12, 12)
                ws.column_dimensions["B"].width = max(ws.column_dimensions["B"].width or 12, 18)

            h_name = hospital_name or "NexaCare Hospital"
            try:
                ws.print_title_rows = "5:5"
                ws.sheet_view.showGridLines = True
                ws.oddFooter.center.text = f"{h_name} - Appointments Report | Page &P of &N"
            except Exception:
                pass

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream.getvalue(), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        else:
            # PDF Generation
            import base64
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf

            env = Environment(loader=FileSystemLoader("app/templates"))
            template = env.get_template("appointments_export_template.html")

            pdf_logo_b64 = None
            if hospital_logo and os.path.exists(hospital_logo):
                try:
                    with open(hospital_logo, "rb") as f:
                        pdf_logo_b64 = base64.b64encode(f.read()).decode("utf-8")
                except Exception:
                    pass

            date_range_label = None
            if appointment_date:
                date_range_label = f"Date: {appointment_date}"
            elif filter_start and filter_end:
                date_range_label = f"{filter_start} to {filter_end}"
            elif date_filter:
                date_range_label = f"Filter: {date_filter}"

            formatted_appts = []
            for a in appointments:
                p = a.patient
                d = a.doctor
                dept = a.department
                formatted_appts.append({
                    "appointment_number": a.appointment_number,
                    "appointment_date": str(a.appointment_date) if a.appointment_date else "",
                    "appointment_time": a.appointment_time.strftime("%H:%M") if a.appointment_time else "",
                    "queue_token": a.queue_token or "",
                    "token_number": a.token_number or "",
                    "patient_name": f"{p.first_name or ''} {p.last_name or ''}".strip() if p else "",
                    "patient_code": p.patient_code if p else "",
                    "patient_phone": p.phone if p else "",
                    "doctor_name": f"{d.first_name} {d.last_name}".strip() if d else "",
                    "department_name": dept.department_name if dept else "",
                    "appointment_type": a.appointment_type or "OPD",
                    "booking_source": a.booking_source or "staff",
                    "appointment_status": a.appointment_status or "Pending",
                    "queue_status": a.queue_status or "",
                    "admission_status": a.admission_status or "",
                    "admission_recommended": bool(a.admission_recommended),
                    "check_in_time": format_datetime_ist_12h(a.check_in_time, assume_utc_if_naive=True, empty=""),
                    "check_out_time": format_datetime_ist_12h(a.check_out_time, assume_utc_if_naive=True, empty=""),
                })

            html_content = template.render(
                hospital_name=branding_ctx.hospital_name,
                hospital_address=branding_ctx.hospital_address,
                hospital_phone=branding_ctx.hospital_phone,
                hospital_email=branding_ctx.hospital_email,
                hospital_website=branding_ctx.hospital_website,
                logo_data_uri=branding_ctx.logo_data_uri,
                logo_base64=branding_ctx.logo_base64,
                appointments=formatted_appts,
                date_range_label=date_range_label,
                generated_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
            )

            pdf_bytes = html_to_pdf(html_content)
            return pdf_bytes, "application/pdf"

