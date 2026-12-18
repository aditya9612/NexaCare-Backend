import calendar
from datetime import date, timedelta
from sqlalchemy import func, select, and_, or_
from app.core.exceptions import BadRequestException
from app.utils.helpers import get_today_ist, utc_now
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import AppointmentStatus
from app.models.appointment_model import Appointment
from app.models.billing_model import Billing
from app.models.doctor_model import Doctor
from app.models.patient_model import Patient
from app.models.user_model import User
from app.models.department_model import Department
from app.repositories.appointment_repository import AppointmentRepository
from app.schemas.appointment_schema import AppointmentResponse
from app.schemas.dashboard_schema import (
    AdminDashboardResponse,
    DepartmentStat,
    DoctorDashboardResponse,
    PatientDashboardResponse,
    ReceptionDashboardResponse,
)


def resolve_reception_date_filter(
    date_filter: str | None,
    start_date: date | None,
    end_date: date | None,
    target_date: date | None = None,
) -> tuple[date, date]:
    today = get_today_ist()

    if not date_filter:
        if start_date and end_date:
            if start_date > end_date:
                raise BadRequestException("start_date cannot be greater than end_date")
            return start_date, end_date
        t_date = target_date or today
        return t_date, t_date

    clean = str(date_filter).strip().lower().replace(" ", "_").replace("-", "_")

    if clean == "today":
        return today, today
    elif clean == "yesterday":
        y = today - timedelta(days=1)
        return y, y
    elif clean in ("last_one_month", "last_1_month", "last_month", "1_month"):
        month = today.month - 1
        year = today.year
        if month <= 0:
            year -= 1
            month += 12
        day = min(today.day, calendar.monthrange(year, month)[1])
        return date(year, month, day), today
    elif clean in ("last_3_months", "last_three_months", "3_months"):
        month = today.month - 3
        year = today.year
        if month <= 0:
            year -= 1
            month += 12
        day = min(today.day, calendar.monthrange(year, month)[1])
        return date(year, month, day), today
    elif clean in ("custom", "custom_range"):
        if not start_date or not end_date:
            raise BadRequestException("Both start_date and end_date are required when date_filter is 'custom'")
        if start_date > end_date:
            raise BadRequestException("start_date cannot be greater than end_date")
        return start_date, end_date
    else:
        valid = ["today", "yesterday", "last_one_month", "last_3_months", "custom"]
        raise BadRequestException(f"Invalid date_filter. Allowed values: {', '.join(valid)}")


class DashboardService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.appointment_repo = AppointmentRepository(db)

    async def admin_dashboard(self, current_user: User | None = None) -> AdminDashboardResponse:
        from app.core.dependencies import resolve_tenant_id
        hospital_id = resolve_tenant_id(current_user)

        patients_q = select(func.count()).select_from(Patient).where(Patient.is_deleted.is_(False))
        doctors_q = select(func.count()).select_from(Doctor).where(Doctor.is_deleted.is_(False))
        appts_q = select(func.count()).select_from(Appointment)
        today = get_today_ist()
        today_appts_q = select(func.count()).select_from(Appointment).where(Appointment.appointment_date == today)
        revenue_q = select(func.coalesce(func.sum(Billing.paid_amount), 0.0)).where(Billing.is_deleted.is_(False))

        dept_query = (
            select(Department.department_name, func.count(Appointment.id))
            .select_from(Department)
            .join(Doctor, Doctor.department_id == Department.department_id)
            .join(Appointment, Appointment.doctor_id == Doctor.id)
        )

        if hospital_id is not None:
            patients_q = patients_q.where(Patient.hospital_id == hospital_id)
            doctors_q = doctors_q.where(Doctor.hospital_id == hospital_id)
            appts_q = appts_q.where(Appointment.hospital_id == hospital_id)
            today_appts_q = today_appts_q.where(Appointment.hospital_id == hospital_id)
            revenue_q = revenue_q.where(Billing.hospital_id == hospital_id)
            dept_query = dept_query.where(Department.hospital_id == hospital_id)

        dept_query = dept_query.group_by(Department.department_name)

        total_patients = await self.db.scalar(patients_q) or 0
        total_doctors = await self.db.scalar(doctors_q) or 0
        total_appointments = await self.db.scalar(appts_q) or 0
        today_appointments = await self.db.scalar(today_appts_q) or 0
        revenue = await self.db.scalar(revenue_q) or 0.0

        dept_result = await self.db.execute(dept_query)
        department_statistics = [
            DepartmentStat(department=row[0] or "Unknown", count=row[1])
            for row in dept_result.all()
        ]

        return AdminDashboardResponse(
            total_patients=total_patients,
            total_doctors=total_doctors,
            total_appointments=total_appointments,
            today_appointments=today_appointments,
            revenue_summary=float(revenue),
            department_statistics=department_statistics,
        )

    async def doctor_dashboard(self, user: User) -> DoctorDashboardResponse:
        from app.core.constants import LabOrderStatus, LabReportStatus, PharmacyStatus, UserRole
        from app.core.dependencies import resolve_tenant_id
        from app.core.exceptions import NotFoundException
        from app.models.lab_model import LabReport, TestOrder
        from app.models.pharmacy_model import Prescription
        from app.repositories.lab_repository import LabReportRepository
        from app.schemas.dashboard_schema import PendingLabReportItem, PendingLabReportsSummary, PrescriptionSummary
        from app.schemas.lab_schema import LabReportResponse
        from app.schemas.pharmacy_schema import PrescriptionItemResponse, PrescriptionResponse
        from sqlalchemy.orm import selectinload

        role_name = user.role.name if user.role and user.role.name else ""
        base_role = getattr(user.role, "base_role_type", None) or ""
        role_norm = role_name.strip().lower().replace("_", " ")
        base_norm = base_role.strip().upper()
        is_hospital_admin = role_norm == "hospital admin" or base_norm == "HOSPITAL_ADMIN"
        is_super_admin = role_norm == "super admin" or base_norm == "SUPER_ADMIN"

        if is_hospital_admin:
            hospital_id = getattr(user, "hospital_id", None)
        else:
            hospital_id = resolve_tenant_id(user)

        empty_response = DoctorDashboardResponse(
            today_patients=0,
            upcoming_appointments=[],
            completed_consultations=0,
            pending_lab_reports=PendingLabReportsSummary(
                count=0,
                recent=[]
            ),
            prescription_summary=PrescriptionSummary(),
            upcoming_lab_reports=[],
            pending_lab_reports_count=0
        )

        if is_hospital_admin or is_super_admin:
            if hospital_id is None:
                return empty_response

            active_doctors_q = (
                select(Doctor.id)
                .outerjoin(User, Doctor.user_id == User.id)
                .where(
                    Doctor.hospital_id == hospital_id,
                    Doctor.is_deleted.is_(False),
                    or_(Doctor.user_id.is_(None), User.is_active.is_(True)),
                )
            )
            active_doctors_res = await self.db.execute(active_doctors_q)
            doctor_ids = list({doc_id for doc_id in active_doctors_res.scalars().all() if doc_id is not None})
            if not doctor_ids:
                return empty_response

            doctor_filter_target: int | list[int] = doctor_ids
            appt_doctor_cond = Appointment.doctor_id.in_(doctor_ids)
            test_order_doctor_cond = TestOrder.doctor_id.in_(doctor_ids)
            prescription_doctor_cond = Prescription.doctor_id.in_(doctor_ids)
        else:
            doctor_query = select(Doctor).where(
                Doctor.user_id == user.id,
                Doctor.is_deleted.is_(False),
            )
            if hospital_id is not None:
                doctor_query = doctor_query.where(Doctor.hospital_id == hospital_id)

            doctor_result = await self.db.execute(doctor_query)
            doctor = doctor_result.scalar_one_or_none()
            if not doctor:
                is_doctor_user = (
                    role_name.strip().lower() == UserRole.DOCTOR.lower()
                    or base_norm == "DOCTOR"
                )
                if is_doctor_user:
                    raise NotFoundException(
                        "Doctor profile not found for this user. Please contact Hospital Admin to onboard or link your doctor profile."
                    )
                return empty_response

            doctor_filter_target = doctor.id
            appt_doctor_cond = Appointment.doctor_id == doctor.id
            test_order_doctor_cond = TestOrder.doctor_id == doctor.id
            prescription_doctor_cond = Prescription.doctor_id == doctor.id

        from app.utils.helpers import get_today_ist
        today = get_today_ist()

        excluded_today_statuses = ["cancelled", "canceled", "no show", "no-show"]
        today_patients_q = (
            select(func.count(func.distinct(Appointment.patient_id)))
            .select_from(Appointment)
            .join(Patient, Appointment.patient_id == Patient.id)
            .where(
                appt_doctor_cond,
                Appointment.appointment_date == today,
                Patient.is_deleted.is_(False),
                func.lower(func.coalesce(Appointment.appointment_status, "")).notin_(excluded_today_statuses),
            )
        )
        if hospital_id is not None:
            today_patients_q = today_patients_q.where(Appointment.hospital_id == hospital_id)
        today_patients_count = await self.db.scalar(today_patients_q) or 0

        upcoming = await self.appointment_repo.get_upcoming_appointments(
            doctor_id=doctor_filter_target, limit=10, hospital_id=hospital_id
        )

        completed = await self.appointment_repo.count_all(
            doctor_id=doctor_filter_target, status=AppointmentStatus.COMPLETED, hospital_id=hospital_id
        )

        pending_statuses = [LabOrderStatus.ORDERED, LabOrderStatus.SAMPLE_COLLECTED, LabOrderStatus.IN_PROGRESS]
        pending_lab_filters = [
            test_order_doctor_cond,
            TestOrder.is_deleted.is_(False),
            Patient.is_deleted.is_(False),
            TestOrder.status.in_(pending_statuses),
        ]
        if hospital_id is not None:
            pending_lab_filters.append(TestOrder.hospital_id == hospital_id)

        # Count total pending test orders (excluding soft-deleted patients)
        total_pending_labs = await self.db.scalar(
            select(func.count()).select_from(TestOrder)
            .join(Patient, TestOrder.patient_id == Patient.id)
            .where(*pending_lab_filters)
        ) or 0

        # Fetch pending test orders (excluding soft-deleted patients)
        recent_labs_result = await self.db.execute(
            select(TestOrder)
            .join(Patient, TestOrder.patient_id == Patient.id)
            .where(*pending_lab_filters)
            .order_by(TestOrder.created_at.desc())
        )
        recent_labs = list(recent_labs_result.scalars().all())

        recent_lab_items = [
            PendingLabReportItem(
                id=o.id,
                patient_id=o.patient_id,
                lab_test_id=o.lab_test_id,
                appointment_id=o.appointment_id,
                status=o.status,
                priority=o.priority,
                created_at=o.created_at
            )
            for o in recent_labs
        ]

        # Lifetime prescription summary for target doctor(s) (not limited to today)
        prescription_filters = [
            prescription_doctor_cond,
            Prescription.is_deleted.is_(False),
        ]
        if hospital_id is not None:
            prescription_filters.append(Prescription.hospital_id == hospital_id)

        total_prescriptions = await self.db.scalar(
            select(func.count(Prescription.id)).where(*prescription_filters)
        ) or 0

        pending_prescriptions = await self.db.scalar(
            select(func.count(Prescription.id)).where(
                *prescription_filters,
                func.lower(Prescription.status) == PharmacyStatus.PENDING.lower(),
            )
        ) or 0

        dispensed_prescriptions = await self.db.scalar(
            select(func.count(Prescription.id)).where(
                *prescription_filters,
                func.lower(Prescription.status) == PharmacyStatus.DISPENSED.lower(),
            )
        ) or 0

        recent_prescriptions_result = await self.db.execute(
            select(Prescription)
            .options(selectinload(Prescription.items))
            .where(*prescription_filters)
            .order_by(Prescription.created_at.desc())
            .limit(5)
        )
        recent_prescriptions_list = list(recent_prescriptions_result.scalars().all())

        recent_prescriptions = []
        for p in recent_prescriptions_list:
            resp = PrescriptionResponse.model_validate(p)
            resp.items = [PrescriptionItemResponse.model_validate(i) for i in p.items]
            recent_prescriptions.append(resp)

        upcoming_labs = await LabReportRepository(self.db).get_upcoming_lab_reports(
            doctor_id=doctor_filter_target, limit=10, hospital_id=hospital_id
        )
        lab_reports_list = [LabReportResponse.model_validate(r) for r in upcoming_labs]

        pending_report_filters = [
            test_order_doctor_cond,
            TestOrder.is_deleted.is_(False),
            Patient.is_deleted.is_(False),
            LabReport.status == LabReportStatus.PENDING_APPROVAL,
        ]
        if hospital_id is not None:
            pending_report_filters.append(TestOrder.hospital_id == hospital_id)

        pending_labs_count_val = await self.db.scalar(
            select(func.count(LabReport.id))
            .select_from(LabReport)
            .join(TestOrder, LabReport.test_order_id == TestOrder.id)
            .join(Patient, TestOrder.patient_id == Patient.id)
            .where(*pending_report_filters)
        ) or 0

        return DoctorDashboardResponse(
            today_patients=today_patients_count,
            upcoming_appointments=[AppointmentResponse.model_validate(a) for a in upcoming],
            completed_consultations=completed,
            pending_lab_reports=PendingLabReportsSummary(
                count=total_pending_labs,
                recent=recent_lab_items
            ),
            prescription_summary=PrescriptionSummary(
                total_prescriptions=total_prescriptions,
                pending_prescriptions=pending_prescriptions,
                dispensed_prescriptions=dispensed_prescriptions,
                recent_prescriptions=recent_prescriptions
            ),
            upcoming_lab_reports=lab_reports_list,
            pending_lab_reports_count=pending_labs_count_val,
        )


    async def patient_dashboard(self, user: User) -> PatientDashboardResponse:
        from sqlalchemy.orm import joinedload
        from app.services.patient_service import PatientService

        allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(user)
        if not allowed_ids:
            return PatientDashboardResponse(appointment_history=[], upcoming_appointments=[])

        result = await self.db.execute(
            select(Appointment)
            .options(joinedload(Appointment.patient))
            .where(Appointment.patient_id.in_(allowed_ids))
            .order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc())
            .limit(100)
        )
        all_appts = list(result.scalars().unique().all())
        history = [a for a in all_appts if a.appointment_status == AppointmentStatus.COMPLETED]
        upcoming = [
            a for a in all_appts
            if a.appointment_status in AppointmentStatus.ACTIVE and a.appointment_date >= date.today()
        ]

        return PatientDashboardResponse(
            appointment_history=[AppointmentResponse.model_validate(a) for a in history],
            upcoming_appointments=[AppointmentResponse.model_validate(a) for a in upcoming],
        )

    async def reception_dashboard(
        self,
        target_date: date | None = None,
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        current_user: User | None = None,
    ) -> ReceptionDashboardResponse:
        from datetime import datetime, time
        from app.models.audit_log_model import AuditLog
        from app.core.constants import DoctorAvailability
        from app.core.dependencies import resolve_tenant_id

        hospital_id = resolve_tenant_id(current_user)

        resolved_start, resolved_end = resolve_reception_date_filter(
            date_filter=date_filter,
            start_date=start_date,
            end_date=end_date,
            target_date=target_date,
        )
        start_of_day = datetime.combine(resolved_start, time.min)
        end_of_day = datetime.combine(resolved_end, time.max)

        # 1. total_registered_patients (overall active patients in system)
        try:
            q = select(func.count(Patient.id)).where(Patient.is_deleted.is_(False))
            if hospital_id is not None:
                q = q.where(Patient.hospital_id == hospital_id)
            total_registered_patients = await self.db.scalar(q) or 0
        except Exception:
            total_registered_patients = 0

        # 1b. total_appointments (overall appointments across all dates in hospital)
        try:
            q = select(func.count(Appointment.id))
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            total_appointments = await self.db.scalar(q) or 0
        except Exception:
            total_appointments = 0

        # 2. today_scheduled_appointments (scheduled appointments in date range)
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            today_scheduled_appointments = await self.db.scalar(q) or 0
        except Exception:
            today_scheduled_appointments = 0

        # 3. checked_in_patients
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.appointment_status.in_(["Checked In", "Checked-In", "checked_in", "checked-in"])
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            checked_in_patients = await self.db.scalar(q) or 0
        except Exception:
            checked_in_patients = 0

        # 4. waiting_patients
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.appointment_status.in_(["Waiting", "waiting", "Pending", "pending"])
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            waiting_patients = await self.db.scalar(q) or 0
        except Exception:
            waiting_patients = 0

        # 5. completed_visits
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.appointment_status.in_([AppointmentStatus.COMPLETED, "Checked-Out"])
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            completed_visits = await self.db.scalar(q) or 0
        except Exception:
            completed_visits = 0

        # 6. cancelled_appointments
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.appointment_status == AppointmentStatus.CANCELLED
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            cancelled_appointments = await self.db.scalar(q) or 0
        except Exception:
            cancelled_appointments = 0

        # 7. available_doctors (real-time availability on duty)
        try:
            q = select(func.count(Doctor.id)).where(
                Doctor.availability_status == DoctorAvailability.AVAILABLE,
                Doctor.is_deleted.is_(False)
            )
            if hospital_id is not None:
                q = q.where(Doctor.hospital_id == hospital_id)
            available_doctors = await self.db.scalar(q) or 0
        except Exception:
            available_doctors = 0

        # 8. walk_in_patients
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.appointment_type.in_(["walk-in", "walk_in", "walk in", "Walk-In", "Walk_In", "Walk In"])
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            walk_in_patients = await self.db.scalar(q) or 0
        except Exception:
            walk_in_patients = 0

        # 9. pending_billing
        try:
            q = select(func.count(Billing.id)).where(
                Billing.is_deleted.is_(False),
                Billing.status == "pending",
                Billing.created_at >= start_of_day,
                Billing.created_at <= end_of_day
            )
            if hospital_id is not None:
                q = q.where(Billing.hospital_id == hospital_id)
            pending_billing = await self.db.scalar(q) or 0
        except Exception:
            pending_billing = 0

        # 10. rescheduled_appointments
        try:
            q = select(func.count(func.distinct(AuditLog.resource_id))).where(
                AuditLog.action == "reschedule",
                AuditLog.resource == "appointments",
                AuditLog.created_at >= start_of_day,
                AuditLog.created_at <= end_of_day
            )
            if hospital_id is not None:
                q = q.where(AuditLog.hospital_id == hospital_id)
            rescheduled_appointments = await self.db.scalar(q) or 0
        except Exception:
            rescheduled_appointments = 0

        # Today's Queue stats
        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.queue_status == "WAITING"
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            queue_waiting = await self.db.scalar(q) or 0
        except Exception:
            queue_waiting = 0

        try:
            q = (
                select(Appointment.queue_token)
                .where(
                    Appointment.appointment_date >= resolved_start,
                    Appointment.appointment_date <= resolved_end,
                    Appointment.queue_status.in_(["CALLED", "IN_PROGRESS"])
                )
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            queue_current_apt = await self.db.scalar(
                q.order_by(Appointment.updated_at.desc(), Appointment.id.desc()).limit(1)
            )
            queue_current = queue_current_apt or "None"
        except Exception:
            queue_current = "None"

        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.queue_status == "COMPLETED"
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            queue_completed = await self.db.scalar(q) or 0
        except Exception:
            queue_completed = 0

        try:
            q = select(func.count(Appointment.id)).where(
                Appointment.appointment_date >= resolved_start,
                Appointment.appointment_date <= resolved_end,
                Appointment.queue_status == "SKIPPED"
            )
            if hospital_id is not None:
                q = q.where(Appointment.hospital_id == hospital_id)
            queue_skipped = await self.db.scalar(q) or 0
        except Exception:
            queue_skipped = 0

        return ReceptionDashboardResponse(
            total_appointments=total_appointments,
            total_registered_patients=total_registered_patients,
            today_scheduled_appointments=today_scheduled_appointments,
            checked_in_patients=checked_in_patients,
            waiting_patients=waiting_patients,
            completed_visits=completed_visits,
            cancelled_appointments=cancelled_appointments,
            available_doctors=available_doctors,
            walk_in_patients=walk_in_patients,
            pending_billing=pending_billing,
            rescheduled_appointments=rescheduled_appointments,
            total_patient_footfall=checked_in_patients,
            queue_waiting=queue_waiting,
            queue_current=queue_current,
            queue_completed=queue_completed,
            queue_skipped=queue_skipped,
        )

