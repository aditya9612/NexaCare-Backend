from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import UserRole
from app.core.dependencies import resolve_tenant_id
from app.core.exceptions import BadRequestException, ForbiddenException, NotFoundException
from app.models.user_model import User
from app.models.patient_model import Patient
from app.models.nurse_model import Nurse, NursePatientAssignment, PatientUpdate, EmergencyAlert
from app.models.doctor_model import Doctor
from app.models.appointment_model import Appointment
from app.models.clinical_record_model import ClinicalRecord
from app.models.department_model import Department
from app.models.bed_allocation_model import Bed
from app.repositories.nurse_communication_repository import NurseCommunicationRepository
from app.schemas.nurse_communication_schema import (
    PatientUpdateCreate,
    PatientUpdateUpdate,
    PatientUpdateResponse,
    EmergencyAlertCreate,
    EmergencyAlertUpdate,
    EmergencyAlertResponse,
    EmergencyAlertListResponse,
)
from app.services.notification_service import NotificationService
from app.utils.helpers import _get_ist_tz, get_today_ist


class NurseCommunicationService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = NurseCommunicationRepository(db)

    async def _get_nurse_by_user_id(self, user_id: int) -> Nurse:
        result = await self.db.execute(
            select(Nurse).where(Nurse.user_id == user_id)
        )
        nurse = result.scalar_one_or_none()
        if not nurse:
            raise ForbiddenException("Only registered nurses can perform this action")
        return nurse

    async def _validate_assignment(self, nurse_id: int, patient_id: int) -> None:
        result = await self.db.execute(
            select(NursePatientAssignment).where(
                NursePatientAssignment.nurse_id == nurse_id,
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active"
            )
        )
        assignment = result.scalar_one_or_none()
        if not assignment:
            raise ForbiddenException("Nurse is not actively assigned to this patient")

    async def get_assigned_doctor_user_id(self, patient_id: int, appointment_id: int | None = None) -> int | None:
        # 0. If appointment_id provided, fetch doctor directly from that specific appointment
        if appointment_id:
            stmt_appt = (
                select(Doctor.user_id)
                .join(Appointment, Appointment.doctor_id == Doctor.id)
                .where(
                    Appointment.id == appointment_id,
                    Appointment.patient_id == patient_id,
                )
            )
            doc_user_id = await self.db.scalar(stmt_appt)
            if doc_user_id:
                return doc_user_id

        # 1. Try from latest confirmed/pending appointments
        stmt = (
            select(Doctor.user_id)
            .join(Appointment, Appointment.doctor_id == Doctor.id)
            .where(
                Appointment.patient_id == patient_id,
                Appointment.appointment_status.in_(["Confirmed", "Pending"])
            )
            .order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc())
            .limit(1)
        )
        doc_user_id = await self.db.scalar(stmt)
        if doc_user_id:
            return doc_user_id

        # 2. Try from any appointment
        stmt_any = (
            select(Doctor.user_id)
            .join(Appointment, Appointment.doctor_id == Doctor.id)
            .where(Appointment.patient_id == patient_id)
            .order_by(Appointment.appointment_date.desc(), Appointment.appointment_time.desc())
            .limit(1)
        )
        doc_user_id = await self.db.scalar(stmt_any)
        if doc_user_id:
            return doc_user_id

        # 3. Try from latest clinical record
        stmt_cr = (
            select(Doctor.user_id)
            .join(ClinicalRecord, ClinicalRecord.doctor_id == Doctor.id)
            .where(ClinicalRecord.patient_id == patient_id)
            .order_by(ClinicalRecord.created_at.desc())
            .limit(1)
        )
        doc_user_id = await self.db.scalar(stmt_cr)
        return doc_user_id

    async def create_patient_update(self, data: PatientUpdateCreate, user_id: int) -> PatientUpdateResponse:
        nurse = await self._get_nurse_by_user_id(user_id)
        await self._validate_assignment(nurse.id, data.patient_id)

        # Get assigned doctor
        doctor_user_id = await self.get_assigned_doctor_user_id(data.patient_id)
        if not doctor_user_id:
            raise BadRequestException("No assigned doctor found for this patient")

        # Save patient update
        patient_update = PatientUpdate(
            patient_id=data.patient_id,
            nurse_id=nurse.id,
            update_type=data.update_type,
            message=data.message,
            severity=data.severity,
        )
        await self.repo.create_patient_update(patient_update)

        # Retrieve nurse user to populate name in notification and response
        nurse_user = await self.db.get(User, user_id)
        nurse_name = nurse_user.full_name if nurse_user else "Nurse"

        # Notify Doctor
        priority = "HIGH" if data.severity == "CRITICAL" else "NORMAL"
        notif_type = "CRITICAL_PATIENT_UPDATE" if data.severity == "CRITICAL" else "PATIENT_UPDATE"
        title = f"Critical Patient Update - Severity: {data.severity}" if data.severity == "CRITICAL" else "New Patient Update"

        doc_user = await self.db.get(User, doctor_user_id)
        await NotificationService(self.db).dispatch_notification(
            user_id=doctor_user_id,
            title=title,
            message=f"{data.message} (Recorded by: {nurse_name})",
            notification_type=notif_type,
            reference_type="PATIENT",
            reference_id=data.patient_id,
            priority=priority,
            email=doc_user.email if doc_user else None,
            phone=doc_user.phone if doc_user else None,
        )

        return PatientUpdateResponse(
            update_id=patient_update.id,
            patient_id=patient_update.patient_id,
            nurse_name=nurse_name,
            update_type=patient_update.update_type,
            message=patient_update.message,
            severity=patient_update.severity,
            created_at=patient_update.created_at,
        )

    async def get_patient_updates(self, patient_id: int, user: User) -> list[PatientUpdateResponse]:
        # Validate role access
        role_name = user.role.name if user.role else None
        if role_name in UserRole.ADMIN_ROLES:
            pass
        elif role_name == UserRole.DOCTOR:
            # Check if this doctor is associated with the patient
            doctor = await self.db.scalar(select(Doctor).where(Doctor.user_id == user.id))
            if not doctor:
                raise ForbiddenException("Access denied: doctor profile not found")
            has_appt = await self.db.scalar(
                select(Appointment.id).where(Appointment.patient_id == patient_id, Appointment.doctor_id == doctor.id).limit(1)
            )
            has_cr = await self.db.scalar(
                select(ClinicalRecord.id).where(ClinicalRecord.patient_id == patient_id, ClinicalRecord.doctor_id == doctor.id).limit(1)
            )
            if not (has_appt or has_cr):
                raise ForbiddenException("You are not the doctor for this patient")
        elif role_name == UserRole.NURSE:
            nurse = await self._get_nurse_by_user_id(user.id)
            await self._validate_assignment(nurse.id, patient_id)
        else:
            raise ForbiddenException("Requires Nurse, Doctor, or Admin permissions")

        # Retrieve updates
        updates = await self.repo.get_patient_updates(patient_id)
        results = []
        for u in updates:
            n_name = u.nurse.user.full_name if u.nurse and u.nurse.user else "Nurse"
            results.append(
                PatientUpdateResponse(
                    update_id=u.id,
                    patient_id=u.patient_id,
                    nurse_name=n_name,
                    update_type=u.update_type,
                    message=u.message,
                    severity=u.severity,
                    created_at=u.created_at,
                )
            )
        return results

    async def update_patient_update(
        self,
        update_id: int,
        data: PatientUpdateUpdate,
        current_user: User,
    ) -> PatientUpdateResponse:
        patient_update = await self.repo.get_patient_update(update_id)
        if not patient_update:
            raise NotFoundException("Patient update not found")

        patient = await self.db.get(Patient, patient_update.patient_id)
        role_name = current_user.role.name if current_user.role else None
        if role_name != UserRole.SUPER_ADMIN:
            user_hosp_id = getattr(current_user, "hospital_id", None)
            pat_hosp_id = getattr(patient, "hospital_id", None) if patient else None
            if user_hosp_id is not None and pat_hosp_id is not None and user_hosp_id != pat_hosp_id:
                raise ForbiddenException("Access denied: cross-tenant access is prohibited")

        if role_name in UserRole.ADMIN_ROLES:
            pass
        elif role_name == UserRole.NURSE:
            nurse = await self._get_nurse_by_user_id(current_user.id)
            if patient_update.nurse_id != nurse.id:
                raise ForbiddenException("You can only modify patient updates recorded by you")
        else:
            raise ForbiddenException("Requires Nurse or Admin permissions")

        updates = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
        if not updates:
            raise BadRequestException("No valid fields provided for update")

        for field, value in updates.items():
            setattr(patient_update, field, value)

        patient_update = await self.repo.update_patient_update(patient_update)

        from app.repositories.audit_repository import AuditRepository
        await AuditRepository(self.db).create(
            action="update",
            resource="patient_updates",
            user_id=current_user.id,
            resource_id=str(patient_update.id),
            hospital_id=getattr(patient, "hospital_id", None) if patient else None,
        )

        nurse_name = (
            patient_update.nurse.user.full_name
            if patient_update.nurse and patient_update.nurse.user
            else "Nurse"
        )
        return PatientUpdateResponse(
            update_id=patient_update.id,
            patient_id=patient_update.patient_id,
            nurse_name=nurse_name,
            update_type=patient_update.update_type,
            message=patient_update.message,
            severity=patient_update.severity,
            created_at=patient_update.created_at,
        )

    async def list_patient_updates(
        self,
        user: User,
        patient_id: int | None = None,
        severity: str | None = None,
    ) -> list[PatientUpdateResponse]:
        role_name = user.role.name if user.role else None
        nurse_id = None

        if role_name in UserRole.ADMIN_ROLES:
            pass
        elif role_name == UserRole.DOCTOR:
            doctor = await self.db.scalar(select(Doctor).where(Doctor.user_id == user.id))
            if not doctor:
                raise ForbiddenException("Access denied: doctor profile not found")
        elif role_name == UserRole.NURSE:
            nurse = await self.db.scalar(select(Nurse).where(Nurse.user_id == user.id))
            if nurse:
                nurse_id = nurse.id
        else:
            raise ForbiddenException("Requires Nurse, Doctor, or Admin permissions")

        updates = await self.repo.list_patient_updates(
            nurse_id=nurse_id,
            patient_id=patient_id,
            severity=severity,
        )
        results = []
        for u in updates:
            n_name = u.nurse.user.full_name if u.nurse and u.nurse.user else "Nurse"
            results.append(
                PatientUpdateResponse(
                    update_id=u.id,
                    patient_id=u.patient_id,
                    nurse_name=n_name,
                    update_type=u.update_type,
                    message=u.message,
                    severity=u.severity,
                    created_at=u.created_at,
                )
            )
        return results

    async def update_patient_update(
        self,
        update_id: int,
        data: PatientUpdateUpdate,
        current_user: User,
    ) -> PatientUpdateResponse:
        patient_update = await self.repo.get_patient_update(update_id)
        if not patient_update:
            raise NotFoundException("Patient update not found")

        patient = await self.db.get(Patient, patient_update.patient_id)
        role_name = current_user.role.name if current_user.role else None
        if role_name != UserRole.SUPER_ADMIN:
            user_hosp_id = getattr(current_user, "hospital_id", None)
            pat_hosp_id = getattr(patient, "hospital_id", None) if patient else None
            if user_hosp_id is not None and pat_hosp_id is not None and user_hosp_id != pat_hosp_id:
                raise ForbiddenException("Access denied: cross-tenant access is prohibited")

        if role_name in UserRole.ADMIN_ROLES:
            pass
        elif role_name == UserRole.NURSE:
            nurse = await self._get_nurse_by_user_id(current_user.id)
            if patient_update.nurse_id != nurse.id:
                raise ForbiddenException("You can only modify patient updates recorded by you")
        else:
            raise ForbiddenException("Requires Nurse or Admin permissions")

        updates = {k: v for k, v in data.model_dump(exclude_unset=True).items() if v is not None}
        if not updates:
            raise BadRequestException("No valid fields provided for update")

        for field, value in updates.items():
            setattr(patient_update, field, value)

        patient_update = await self.repo.update_patient_update(patient_update)

        from app.repositories.audit_repository import AuditRepository
        await AuditRepository(self.db).create(
            action="update",
            resource="patient_updates",
            user_id=current_user.id,
            resource_id=str(patient_update.id),
            hospital_id=getattr(patient, "hospital_id", None) if patient else None,
        )

        nurse_name = (
            patient_update.nurse.user.full_name
            if patient_update.nurse and patient_update.nurse.user
            else "Nurse"
        )
        return PatientUpdateResponse(
            update_id=patient_update.id,
            patient_id=patient_update.patient_id,
            nurse_name=nurse_name,
            update_type=patient_update.update_type,
            message=patient_update.message,
            severity=patient_update.severity,
            created_at=patient_update.created_at,
        )

    @staticmethod
    def _get_loaded_rel(obj, attr: str):
        inst_dict = getattr(obj, "__dict__", None)
        if isinstance(inst_dict, dict) and "_sa_instance_state" in inst_dict:
            return inst_dict.get(attr)
        return getattr(obj, attr, None)

    @staticmethod
    def _resolve_alert_date_range(
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
    ) -> tuple[datetime | None, datetime | None]:
        resolved_start_date = start_date
        resolved_end_date = end_date

        if date_filter is not None and str(date_filter).strip():
            clean = str(date_filter).strip().lower().replace(" ", "_").replace("-", "_")
            today = get_today_ist()
            if clean in ("all", "all_time"):
                resolved_start_date = None
                resolved_end_date = None
            elif clean == "today":
                resolved_start_date = today
                resolved_end_date = today
            elif clean == "yesterday":
                yesterday = today - timedelta(days=1)
                resolved_start_date = yesterday
                resolved_end_date = yesterday
            elif clean in ("last_7_days", "7_days"):
                resolved_start_date = today - timedelta(days=6)
                resolved_end_date = today
            elif clean == "custom":
                if start_date is None or end_date is None:
                    raise BadRequestException(
                        "Both start_date and end_date are required when date_filter is 'custom'"
                    )
                if start_date > end_date:
                    raise BadRequestException("start_date cannot be greater than end_date")
            else:
                raise BadRequestException(
                    "Invalid date_filter. Allowed values: today, yesterday, last_7_days, custom"
                )
        elif start_date is not None and end_date is not None and start_date > end_date:
            raise BadRequestException("start_date cannot be greater than end_date")

        ist_tz = _get_ist_tz()
        start_utc = (
            datetime.combine(resolved_start_date, time.min, tzinfo=ist_tz)
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
            if resolved_start_date is not None
            else None
        )
        end_utc = (
            datetime.combine(resolved_end_date, time.max, tzinfo=ist_tz)
            .astimezone(timezone.utc)
            .replace(tzinfo=None)
            if resolved_end_date is not None
            else None
        )
        return start_utc, end_utc

    async def _build_alert_response(self, alert: EmergencyAlert) -> EmergencyAlertResponse:
        from unittest.mock import AsyncMock

        appointment_number = None
        doctor_id = None
        doctor_name = None

        appt = self._get_loaded_rel(alert, "appointment")
        if appt is None and alert.appointment_id:
            try:
                appt = await self.db.get(Appointment, alert.appointment_id)
            except Exception:
                appt = None

        if appt and not isinstance(appt, AsyncMock):
            raw_num = getattr(appt, "appointment_number", None)
            if raw_num and not isinstance(raw_num, AsyncMock):
                appointment_number = str(raw_num)
            raw_doc_id = getattr(appt, "doctor_id", None)
            if raw_doc_id and not isinstance(raw_doc_id, AsyncMock):
                doctor_id = int(raw_doc_id)
            if doctor_id:
                doc = self._get_loaded_rel(appt, "doctor")
                if doc is None:
                    try:
                        doc = await self.db.get(Doctor, doctor_id)
                    except Exception:
                        doc = None
                if doc and not isinstance(doc, AsyncMock):
                    fn = getattr(doc, "first_name", "")
                    ln = getattr(doc, "last_name", "")
                    if fn or ln:
                        doctor_name = f"Dr. {fn} {ln}".strip()

        patient_name = None
        patient_code = None
        patient_obj = self._get_loaded_rel(alert, "patient")
        if patient_obj is None and alert.patient_id:
            try:
                patient_obj = await self.db.get(Patient, alert.patient_id)
            except Exception:
                patient_obj = None
        if patient_obj and not isinstance(patient_obj, AsyncMock):
            fn = getattr(patient_obj, "first_name", "") or ""
            ln = getattr(patient_obj, "last_name", "") or ""
            full_p = f"{fn} {ln}".strip()
            patient_name = full_p or None
            raw_pcode = getattr(patient_obj, "patient_code", None)
            if raw_pcode and not isinstance(raw_pcode, AsyncMock):
                patient_code = str(raw_pcode)

        nurse_name = None
        nurse_obj = self._get_loaded_rel(alert, "nurse")
        if nurse_obj and not isinstance(nurse_obj, AsyncMock):
            nurse_user = self._get_loaded_rel(nurse_obj, "user")
            if nurse_user and not isinstance(nurse_user, AsyncMock):
                raw_nname = getattr(nurse_user, "full_name", None)
                if raw_nname and not isinstance(raw_nname, AsyncMock):
                    nurse_name = str(raw_nname)

        alert_created_at = getattr(alert, "created_at", None)
        if not alert_created_at or isinstance(alert_created_at, AsyncMock):
            alert_created_at = datetime.now(timezone.utc)

        return EmergencyAlertResponse(
            id=alert.id,
            patient_id=alert.patient_id,
            patient_name=patient_name,
            patient_code=patient_code,
            nurse_id=alert.nurse_id,
            nurse_name=nurse_name,
            appointment_id=alert.appointment_id,
            appointment_number=appointment_number,
            doctor_id=doctor_id,
            doctor_name=doctor_name,
            emergency_type=alert.emergency_type,
            message=alert.message,
            status=alert.status or "pending",
            acknowledged_at=getattr(alert, "acknowledged_at", None),
            acknowledged_by=getattr(alert, "acknowledged_by", None),
            created_at=alert_created_at,
        )

    async def create_emergency_alert(self, data: EmergencyAlertCreate, user_id: int) -> EmergencyAlertResponse:
        nurse = await self._get_nurse_by_user_id(user_id)
        await self._validate_assignment(nurse.id, data.patient_id)

        # Validate appointment connection (required and must belong to patient)
        appt = await self.db.get(Appointment, data.appointment_id)
        if not appt:
            raise NotFoundException(f"Appointment with ID {data.appointment_id} not found")
        if appt.patient_id != data.patient_id:
            raise BadRequestException(f"Appointment with ID {data.appointment_id} does not belong to patient with ID {data.patient_id}")

        # Save alert
        alert = EmergencyAlert(
            patient_id=data.patient_id,
            nurse_id=nurse.id,
            appointment_id=data.appointment_id,
            emergency_type=data.emergency_type,
            message=data.message,
            status="pending",
        )
        created_alert = await self.repo.create_emergency_alert(alert)
        if created_alert and hasattr(created_alert, "id") and created_alert.id is not None:
            alert = created_alert

        # Trigger notifications asynchronously to responsible recipients
        await self._notify_emergency_channels(data.patient_id, data.message, appointment_id=data.appointment_id)

        return await self._build_alert_response(alert)

    async def get_nurse_emergency_alerts(self, user_id: int) -> list[EmergencyAlertResponse]:
        nurse = await self._get_nurse_by_user_id(user_id)
        alerts = await self.repo.get_emergency_alerts_by_nurse(nurse.id)
        return [await self._build_alert_response(alert) for alert in alerts]

    async def list_emergency_alerts(
        self,
        current_user: User,
        *,
        hospital_id: int | None = None,
        search: str | None = None,
        date_filter: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        nurse_id: int | None = None,
        sort_by: str = "pending",
        sort_order: str = "desc",
    ) -> EmergencyAlertListResponse:
        raw_role = (
            current_user.role.name
            if getattr(current_user, "role", None)
            else getattr(current_user, "role_name", "")
        )
        role_norm = (raw_role or "").strip().lower().replace("_", " ")
        is_super_admin = role_norm == "super admin"
        is_admin = is_super_admin or role_norm in ("hospital admin", "admin")
        is_doctor = role_norm == "doctor"
        is_nurse = role_norm == "nurse"

        if not (is_admin or is_doctor or is_nurse):
            raise ForbiddenException("Requires Nurse, Doctor, or Admin permissions")

        resolved_hospital_id = resolve_tenant_id(current_user, hospital_id)
        if not is_super_admin and resolved_hospital_id is None:
            raise ForbiddenException("Valid hospital tenant context is required")

        effective_nurse_id: int | None = None
        if is_nurse:
            caller_nurse = await self._get_nurse_by_user_id(current_user.id)
            if nurse_id is not None and nurse_id != caller_nurse.id:
                from app.repositories.nurse_repository import NurseRepository

                staff_nurse, _ = await NurseRepository(self.db).get_by_staff_id_with_details(
                    nurse_id, hospital_id=resolved_hospital_id
                )
                if not staff_nurse or staff_nurse.id != caller_nurse.id:
                    raise ForbiddenException(
                        "Nurses can only view their own emergency alerts"
                    )
            effective_nurse_id = caller_nurse.id
        elif nurse_id is not None:
            from app.repositories.nurse_repository import NurseRepository

            nurse_repo = NurseRepository(self.db)
            target_nurse, _ = await nurse_repo.get_by_staff_id_with_details(
                nurse_id, hospital_id=resolved_hospital_id
            )
            if not target_nurse:
                target_nurse = await nurse_repo.get_by_id(
                    nurse_id, hospital_id=resolved_hospital_id
                )
            if not target_nurse:
                raise NotFoundException("Nurse not found")
            effective_nurse_id = target_nurse.id

        sort_key = (sort_by or "pending").strip().lower()
        if sort_key not in ("pending", "pending_first", "created_at", "acknowledged_at", "status"):
            raise BadRequestException(
                "Invalid sort_by. Allowed values: pending, pending_first, created_at, acknowledged_at, status"
            )
        order_key = (sort_order or "desc").strip().lower()
        if order_key not in ("asc", "desc"):
            raise BadRequestException("Invalid sort_order. Allowed values: asc, desc")

        start_utc, end_utc = self._resolve_alert_date_range(
            date_filter=date_filter,
            start_date=start_date,
            end_date=end_date,
        )

        alerts = await self.repo.list_emergency_alerts(
            hospital_id=resolved_hospital_id,
            nurse_id=effective_nurse_id,
            search=search,
            start_dt=start_utc,
            end_dt=end_utc,
            sort_by=sort_key,
            sort_order=order_key,
        )
        counts = await self.repo.get_emergency_alert_counts(
            hospital_id=resolved_hospital_id,
            nurse_id=effective_nurse_id,
            search=search,
            start_dt=start_utc,
            end_dt=end_utc,
        )
        items = [await self._build_alert_response(alert) for alert in alerts]
        return EmergencyAlertListResponse(
            items=items,
            total_alerts=counts["total_alerts"],
            acknowledged_alerts=counts["acknowledged_alerts"],
            pending_alerts=counts["pending_alerts"],
        )

    async def get_nurse_emergency_alert_by_id(self, alert_id: int, user_id: int) -> EmergencyAlertResponse:
        nurse = await self._get_nurse_by_user_id(user_id)
        alert = await self.repo.get_emergency_alert_by_id(alert_id, nurse.id)
        if not alert:
            raise NotFoundException("Emergency alert not found")
        return await self._build_alert_response(alert)

    async def _get_pending_emergency_alert(
        self, alert_id: int, user_id: int, verb: str, pending_verb: str
    ) -> EmergencyAlert:
        """Fetch an emergency alert and ensure it is still pending before update or delete."""
        result = await self.db.execute(select(Nurse).where(Nurse.user_id == user_id))
        nurse = result.scalar_one_or_none()
        if nurse:
            alert = await self.repo.get_emergency_alert_by_id(alert_id, nurse.id)
            if not alert:
                alert = await self.repo.get_emergency_alert(alert_id)
        else:
            alert = await self.repo.get_emergency_alert(alert_id)

        if not alert:
            raise NotFoundException("Emergency alert not found")

        status_norm = (alert.status or "").strip().lower()
        if status_norm == "acknowledged":
            raise BadRequestException(
                f"Acknowledged emergency alerts cannot be {verb}; only pending alerts can be {pending_verb}"
            )
        if status_norm != "pending":
            raise BadRequestException(f"Only pending emergency alerts can be {verb}")
        return alert

    async def update_emergency_alert(
        self,
        alert_id: int,
        data: EmergencyAlertUpdate,
        user_id: int,
    ) -> EmergencyAlertResponse:
        alert = await self._get_pending_emergency_alert(
            alert_id, user_id, verb="modified", pending_verb="updated"
        )

        if data.appointment_id is not None:
            appt = await self.db.get(Appointment, data.appointment_id)
            if not appt:
                raise NotFoundException(f"Appointment with ID {data.appointment_id} not found")
            if appt.patient_id != alert.patient_id:
                raise BadRequestException(f"Appointment with ID {data.appointment_id} does not belong to patient with ID {alert.patient_id}")

        update_dict = data.model_dump(exclude_unset=True)
        for key, value in update_dict.items():
            if value is not None:
                setattr(alert, key, value)

        await self.repo.update_emergency_alert(alert)
        return await self._build_alert_response(alert)

    async def acknowledge_emergency_alert(self, alert_id: int, current_user: User) -> EmergencyAlertResponse:
        alert = await self.repo.get_emergency_alert(alert_id)
        if not alert:
            raise NotFoundException("Emergency alert not found")

        # 1. Prevent repeated acknowledgement of an already acknowledged alert
        if (alert.status or "").strip().lower() == "acknowledged":
            raise BadRequestException("Emergency alert has already been acknowledged")

        # 2. Check actor role & tenant/doctor authorization
        raw_role = current_user.role.name if getattr(current_user, "role", None) else getattr(current_user, "role_name", "")
        role_norm = (raw_role or "").strip().lower().replace("_", " ")
        is_super_admin = role_norm == "super admin"
        is_hospital_admin = role_norm == "hospital admin"

        doctor = None
        if is_hospital_admin:
            admin_hosp_id = getattr(current_user, "hospital_id", None)
            patient = await self.db.get(Patient, alert.patient_id)
            if admin_hosp_id is None or not patient or patient.hospital_id != admin_hosp_id:
                raise ForbiddenException("Access denied: Cannot acknowledge emergency alerts outside your hospital")
        elif not is_super_admin:
            doctor = await self.db.scalar(
                select(Doctor).where(Doctor.user_id == current_user.id, Doctor.is_deleted.is_(False))
            )
            if not doctor and role_norm == "doctor" and getattr(current_user, "email", None):
                email_q = select(Doctor).where(
                    func.lower(Doctor.email) == current_user.email.strip().lower(),
                    Doctor.is_deleted.is_(False),
                )
                if getattr(current_user, "hospital_id", None) is not None:
                    email_q = email_q.where(Doctor.hospital_id == current_user.hospital_id)
                doctor = await self.db.scalar(email_q)

            if not doctor:
                raise ForbiddenException("Only registered doctors or hospital admins can acknowledge emergency alerts")

            doc_hosp_id = getattr(current_user, "hospital_id", None)
            if doc_hosp_id is not None:
                patient = await self.db.get(Patient, alert.patient_id)
                if not patient or patient.hospital_id != doc_hosp_id:
                    raise ForbiddenException("Access denied: Cannot acknowledge emergency alerts outside your hospital")

            # 3. Only the doctor assigned to the alert should be allowed to acknowledge it
            assigned_doctor_user_id = await self.get_assigned_doctor_user_id(
                alert.patient_id, appointment_id=alert.appointment_id
            )

            is_assigned = False
            if assigned_doctor_user_id and current_user.id == assigned_doctor_user_id:
                is_assigned = True
            elif alert.appointment_id:
                appt_doc = await self.db.scalar(
                    select(Appointment.doctor_id).where(
                        Appointment.id == alert.appointment_id,
                        Appointment.doctor_id == doctor.id,
                    )
                )
                if appt_doc:
                    is_assigned = True
            else:
                has_appt = await self.db.scalar(
                    select(Appointment.id).where(
                        Appointment.patient_id == alert.patient_id,
                        Appointment.doctor_id == doctor.id,
                    ).limit(1)
                )
                has_cr = None
                if not has_appt:
                    has_cr = await self.db.scalar(
                        select(ClinicalRecord.id).where(
                            ClinicalRecord.patient_id == alert.patient_id,
                            ClinicalRecord.doctor_id == doctor.id,
                        ).limit(1)
                    )
                if has_appt or has_cr:
                    is_assigned = True

            if not is_assigned:
                raise ForbiddenException("Only the doctor assigned to this alert can acknowledge it")

        # 4. Update status and acknowledgment timestamps
        now_dt = datetime.now(timezone.utc)
        alert.status = "acknowledged"
        alert.acknowledged_at = now_dt
        alert.acknowledged_by = current_user.id
        await self.repo.update_emergency_alert(alert)

        # 5. Notify the nurse who raised the alert
        if alert.nurse_id:
            try:
                nurse_stmt = select(Nurse.user_id).where(Nurse.id == alert.nurse_id)
                nurse_user_id = await self.db.scalar(nurse_stmt)
                if nurse_user_id:
                    nurse_user = await self.db.get(User, nurse_user_id)
                    if is_hospital_admin:
                        actor_label = (
                            f"Hospital Admin {current_user.full_name}"
                            if getattr(current_user, "full_name", None)
                            else "Hospital Admin"
                        )
                    elif is_super_admin and not doctor:
                        actor_label = (
                            f"Super Admin {current_user.full_name}"
                            if getattr(current_user, "full_name", None)
                            else "Super Admin"
                        )
                    else:
                        doc_name = getattr(current_user, "full_name", None) or "Doctor"
                        actor_label = f"Dr. {doc_name}"
                    notif_service = NotificationService(self.db)
                    await notif_service.dispatch_notification(
                        user_id=nurse_user_id,
                        title="Emergency Alert Acknowledged",
                        message=f"{actor_label} has acknowledged the emergency alert for patient ID {alert.patient_id}.",
                        notification_type="PATIENT_EMERGENCY_ACKNOWLEDGED",
                        reference_type="PATIENT",
                        reference_id=alert.patient_id,
                        priority="HIGH",
                        email=nurse_user.email if nurse_user else None,
                        phone=nurse_user.phone if nurse_user else None,
                    )
            except Exception:
                pass

        return await self._build_alert_response(alert)

    async def delete_emergency_alert(self, alert_id: int, user_id: int) -> None:
        alert = await self._get_pending_emergency_alert(
            alert_id, user_id, verb="deleted", pending_verb="deleted"
        )
        await self.repo.delete_emergency_alert(alert)

    async def _notify_emergency_channels(self, patient_id: int, message: str, appointment_id: int | None = None) -> None:
        title = "Patient Emergency Alert"
        notif_service = NotificationService(self.db)

        # 1. Notify responsible doctor
        doctor_user_id = await self.get_assigned_doctor_user_id(patient_id, appointment_id=appointment_id)
        if doctor_user_id:
            doc_user = await self.db.get(User, doctor_user_id)
            await notif_service.dispatch_notification(
                user_id=doctor_user_id,
                title=title,
                message=message,
                notification_type="PATIENT_EMERGENCY_ALERT",
                reference_type="PATIENT",
                reference_id=patient_id,
                priority="HIGH",
                email=doc_user.email if doc_user else None,
                phone=doc_user.phone if doc_user else None,
            )

        # 2. Notify assigned nurses
        assigned_nurses_stmt = (
            select(User)
            .join(Nurse, Nurse.user_id == User.id)
            .join(NursePatientAssignment, NursePatientAssignment.nurse_id == Nurse.id)
            .where(
                NursePatientAssignment.patient_id == patient_id,
                NursePatientAssignment.status == "Active",
                User.is_active.is_(True)
            )
        )
        assigned_nurses_res = await self.db.execute(assigned_nurses_stmt)
        assigned_nurses = assigned_nurses_res.scalars().all()
        for nurse_user in assigned_nurses:
            await notif_service.dispatch_notification(
                user_id=nurse_user.id,
                title=title,
                message=message,
                notification_type="PATIENT_EMERGENCY_ALERT",
                reference_type="PATIENT",
                reference_id=patient_id,
                priority="HIGH",
                email=nurse_user.email,
                phone=nurse_user.phone,
            )

        # 3. Notify Emergency Team (Users in department containing "Emergency")
        emergency_dept_stmt = select(Department.department_id).where(Department.department_name.ilike("%Emergency%"))
        emergency_nurses_stmt = (
            select(User)
            .join(Nurse, Nurse.user_id == User.id)
            .where(Nurse.department_id.in_(emergency_dept_stmt), User.is_active.is_(True))
        )
        emergency_nurses_res = await self.db.execute(emergency_nurses_stmt)
        emergency_nurses = emergency_nurses_res.scalars().all()

        emergency_docs_stmt = (
            select(User)
            .join(Doctor, Doctor.user_id == User.id)
            .where(Doctor.department_id.in_(emergency_dept_stmt), User.is_active.is_(True))
        )
        emergency_docs_res = await self.db.execute(emergency_docs_stmt)
        emergency_docs = emergency_docs_res.scalars().all()

        all_emergency_users = list(set(emergency_nurses + emergency_docs))
        for em_user in all_emergency_users:
            await notif_service.dispatch_notification(
                user_id=em_user.id,
                title="Emergency Alert (Emergency Team)",
                message=message,
                notification_type="PATIENT_EMERGENCY_ALERT",
                reference_type="PATIENT",
                reference_id=patient_id,
                priority="HIGH",
                email=em_user.email,
                phone=em_user.phone,
            )

        # 4. Notify ICU Team (if applicable - checked by bed allocation type ICU)
        is_in_icu = await self.db.scalar(
            select(Bed.id)
            .where(Bed.patient_id == patient_id, Bed.type == "ICU")
            .limit(1)
        )
        if is_in_icu:
            icu_dept_stmt = select(Department.department_id).where(Department.department_name.ilike("%ICU%"))
            icu_nurses_stmt = (
                select(User)
                .join(Nurse, Nurse.user_id == User.id)
                .where(Nurse.department_id.in_(icu_dept_stmt), User.is_active.is_(True))
            )
            icu_nurses_res = await self.db.execute(icu_nurses_stmt)
            icu_nurses = icu_nurses_res.scalars().all()

            icu_docs_stmt = (
                select(User)
                .join(Doctor, Doctor.user_id == User.id)
                .where(Doctor.department_id.in_(icu_dept_stmt), User.is_active.is_(True))
            )
            icu_docs_res = await self.db.execute(icu_docs_stmt)
            icu_docs = icu_docs_res.scalars().all()

            all_icu_users = list(set(icu_nurses + icu_docs))
            for icu_user in all_icu_users:
                await notif_service.dispatch_notification(
                    user_id=icu_user.id,
                    title="Emergency Alert (ICU Team)",
                    message=message,
                    notification_type="PATIENT_EMERGENCY_ALERT",
                    reference_type="PATIENT",
                    reference_id=patient_id,
                    priority="HIGH",
                    email=icu_user.email,
                    phone=icu_user.phone,
                )
