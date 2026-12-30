from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import NotFoundException, BadRequestException, ConflictException, ForbiddenException
from app.core.constants import AppointmentStatus
from app.models.clinical_record_model import ClinicalRecord
from app.repositories.clinical_record_repository import ClinicalRecordRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.appointment_repository import AppointmentRepository
from app.repositories.audit_repository import AuditRepository
from app.schemas.clinical_record_schema import (
    ClinicalRecordCreate,
    ClinicalRecordUpdate,
    ClinicalRecordResponse,
)
from app.utils.pagination import build_paginated_result


class ClinicalRecordService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.record_repo = ClinicalRecordRepository(db)
        self.patient_repo = PatientRepository(db)
        self.doctor_repo = DoctorRepository(db)
        self.appointment_repo = AppointmentRepository(db)
        self.audit_repo = AuditRepository(db)

    async def _validate_related_entities(
        self, patient_id: int, doctor_id: int, appointment_id: int | None = None,
        exclude_record_id: int | None = None, hospital_id: int | None = None
    ):
        patient = await self.patient_repo.get_by_id(patient_id, hospital_id=hospital_id)
        if not patient:
            raise NotFoundException(f"Patient with ID {patient_id} not found")
        
        doctor = await self.doctor_repo.get_by_id(doctor_id, hospital_id=hospital_id)
        if not doctor:
            raise NotFoundException(f"Doctor with ID {doctor_id} not found")

        # Reject cross-hospital patient-doctor reference
        if patient.hospital_id is not None and doctor.hospital_id is not None and patient.hospital_id != doctor.hospital_id:
            raise BadRequestException("Cross-hospital reference: Patient and Doctor belong to different hospitals")

        if appointment_id is not None:
            appointment = await self.appointment_repo.get_by_id(appointment_id)
            if not appointment:
                raise NotFoundException(f"Appointment with ID {appointment_id} not found")
            if appointment.patient_id != patient_id or appointment.doctor_id != doctor_id:
                raise BadRequestException(
                    f"Appointment ID {appointment_id} does not match patient ID {patient_id} and doctor ID {doctor_id}"
                )
            
            # Prevent duplicate records with the same appointment_id
            existing_records = await self.record_repo.list_all(appointment_id=appointment_id)
            if exclude_record_id is not None:
                existing_records = [r for r in existing_records if r.id != exclude_record_id]
            if len(existing_records) > 0:
                raise ConflictException(f"Clinical record already exists for appointment ID {appointment_id}")
        else:
            has_appointment = await self.appointment_repo.count_all(patient_id=patient_id, doctor_id=doctor_id) > 0
            if not has_appointment:
                raise BadRequestException(
                    f"No appointment exists for patient ID {patient_id} and doctor ID {doctor_id}. A clinical record can only be created if an appointment exists."
                )
        return patient, doctor

    def _to_response_schema(self, record: ClinicalRecord) -> ClinicalRecordResponse:
        resp = ClinicalRecordResponse.model_validate(record)
        if record.patient:
            resp.patient_name = f"{record.patient.first_name} {record.patient.last_name}"
        if record.doctor:
            resp.doctor_name = f"{record.doctor.first_name} {record.doctor.last_name}"
        return resp

    async def create_record(self, data: ClinicalRecordCreate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None, **kwargs: Any) -> ClinicalRecordResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user is not None else None)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for clinical record creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        patient, doctor = await self._validate_related_entities(
            data.patient_id, data.doctor_id, data.appointment_id, hospital_id=target_hospital_id
        )
        record_dict = data.model_dump()
        record_dict["hospital_id"] = target_hospital_id
        record = ClinicalRecord(**record_dict)
        record = await self.record_repo.create(record)

        await self.audit_repo.create("create", "clinical_records", user_id=user_id, resource_id=str(record.id))
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=record.hospital_id or target_hospital_id,
            entity_type="clinical_record",
            entity_id=record.id,
            operation_type="ONLINE_CREATE",
            payload={
                "id": record.id,
                "patient_id": record.patient_id,
                "doctor_id": record.doctor_id,
                "is_draft": bool(getattr(record, "is_draft", False)),
                "is_finalized": bool(getattr(record, "is_finalized", True)),
            },
        )
        resp = self._to_response_schema(record)

        # Trigger doctor instruction notification
        try:
            patient_name = "Patient"
            if record.patient:
                patient_name = f"{record.patient.first_name} {record.patient.last_name}".strip()
            else:
                patient = await self.patient_repo.get_by_id(data.patient_id)
                if patient:
                    patient_name = f"{patient.first_name} {patient.last_name}".strip()

            doctor_name = "Doctor"
            if record.doctor:
                doctor_name = f"{record.doctor.first_name} {record.doctor.last_name}".strip()
            else:
                doctor = await self.doctor_repo.get_by_id(data.doctor_id)
                if doctor:
                    doctor_name = f"{doctor.first_name} {doctor.last_name}".strip()

            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_doctor_instruction(
                patient_id=data.patient_id,
                message=f"New clinical record added by Dr. {doctor_name} for Patient {patient_name}."
            )
        except Exception:
            pass

        return resp

    async def get_record(self, record_id: int, hospital_id: int | None = None, current_user: Any | None = None, **kwargs: Any) -> ClinicalRecordResponse:
        if hospital_id is None and current_user is not None:
            from app.core.dependencies import resolve_tenant_id
            hospital_id = resolve_tenant_id(current_user)
        record = await self.record_repo.get_by_id(record_id, hospital_id=hospital_id)
        if not record:
            raise NotFoundException(f"Clinical record with ID {record_id} not found")

        if current_user and getattr(current_user, "role", None) and getattr(current_user.role, "name", "").lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids or record.patient_id not in allowed_ids:
                raise ForbiddenException("You can only access your own clinical records")

        return self._to_response_schema(record)

    async def list_records(
        self,
        page: int = 1,
        size: int = 20,
        patient_id: int | None = None,
        doctor_id: int | None = None,
        appointment_id: int | None = None,
        hospital_id: int | None = None,
        current_user: Any | None = None,
        **kwargs: Any,
    ):
        if hospital_id is None and current_user is not None:
            from app.core.dependencies import resolve_tenant_id
            hospital_id = resolve_tenant_id(current_user)

        effective_patient_id = patient_id
        if current_user and getattr(current_user, "role", None) and getattr(current_user.role, "name", "").lower() == "patient":
            from app.services.patient_service import PatientService
            allowed_ids = await PatientService(self.db)._resolve_allowed_patient_ids(current_user)
            if not allowed_ids:
                return build_paginated_result([], 0, page, size)
            if patient_id is not None:
                if patient_id not in allowed_ids:
                    return build_paginated_result([], 0, page, size)
                effective_patient_id = patient_id
            else:
                effective_patient_id = allowed_ids

        skip = (page - 1) * size
        items = await self.record_repo.list_all(
            skip=skip, limit=size, patient_id=effective_patient_id, doctor_id=doctor_id, appointment_id=appointment_id,
            hospital_id=hospital_id,
        )
        total = await self.record_repo.count_all(
            patient_id=effective_patient_id, doctor_id=doctor_id, appointment_id=appointment_id,
            hospital_id=hospital_id,
        )
        return build_paginated_result(
            [self._to_response_schema(r) for r in items], total, page, size
        )


    async def update_record(self, record_id: int, data: ClinicalRecordUpdate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None, **kwargs: Any) -> ClinicalRecordResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user is not None else None)
        record = await self.record_repo.get_by_id(record_id, hospital_id=target_hospital_id)
        if not record:
            raise NotFoundException(f"Clinical record with ID {record_id} not found")

        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id or record.hospital_id)

        # Legal Attestation Guard: Finalized records cannot be modified in-place
        if getattr(record, "is_finalized", False) and not getattr(record, "is_draft", False):
            raise BadRequestException("Finalized clinical records cannot be modified in-place. Create an addendum or new clinical record instead.")

        patient_id = data.patient_id if data.patient_id is not None else record.patient_id
        doctor_id = data.doctor_id if data.doctor_id is not None else record.doctor_id
        appointment_id = data.appointment_id if data.appointment_id is not None else record.appointment_id
        await self._validate_related_entities(patient_id, doctor_id, appointment_id, exclude_record_id=record_id, hospital_id=target_hospital_id)

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(record, key, value)

        record = await self.record_repo.update(record)
        await self.audit_repo.create("update", "clinical_records", user_id=user_id, resource_id=str(record.id))
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=record.hospital_id or target_hospital_id,
            entity_type="clinical_record",
            entity_id=record.id,
            operation_type="ONLINE_UPDATE",
            payload={
                "id": record.id,
                "patient_id": record.patient_id,
                "doctor_id": record.doctor_id,
                "is_draft": bool(getattr(record, "is_draft", False)),
                "is_finalized": bool(getattr(record, "is_finalized", True)),
            },
        )
        resp = self._to_response_schema(record)

        # Trigger doctor instruction notification
        try:
            patient_name = "Patient"
            if record.patient:
                patient_name = f"{record.patient.first_name} {record.patient.last_name}".strip()
            else:
                patient = await self.patient_repo.get_by_id(record.patient_id)
                if patient:
                    patient_name = f"{patient.first_name} {patient.last_name}".strip()

            doctor_name = "Doctor"
            if record.doctor:
                doctor_name = f"{record.doctor.first_name} {record.doctor.last_name}".strip()
            else:
                doctor = await self.doctor_repo.get_by_id(record.doctor_id)
                if doctor:
                    doctor_name = f"{doctor.first_name} {doctor.last_name}".strip()

            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_doctor_instruction(
                patient_id=record.patient_id,
                message=f"Clinical record updated by Dr. {doctor_name} for Patient {patient_name}."
            )
        except Exception:
            pass

        return resp

    async def delete_record(self, record_id: int, user_id: int, current_user: Any | None = None, hospital_id: int | None = None, **kwargs: Any) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else (resolve_tenant_id(current_user) if current_user is not None else None)
        record = await self.record_repo.get_by_id(record_id, hospital_id=target_hospital_id)
        if not record:
            raise NotFoundException(f"Clinical record with ID {record_id} not found")

        await self.record_repo.soft_delete(record)
        await self.audit_repo.create("delete", "clinical_records", user_id=user_id, resource_id=str(record.id))
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_tombstone(
            self.db,
            hospital_id=record.hospital_id or target_hospital_id,
            entity_type="clinical_record",
            entity_id=record.id,
            reason="Clinical record soft-deleted",
        )

    async def sign_off_record(
        self, record_id: int, user_id: int, current_user: Any | None = None, hospital_id: int | None = None, **kwargs: Any
    ) -> ClinicalRecordResponse:
        target_hospital_id = hospital_id
        if target_hospital_id is None and current_user is not None:
            from app.core.dependencies import resolve_tenant_id
            target_hospital_id = resolve_tenant_id(current_user)

        record = await self.record_repo.get_by_id(record_id, hospital_id=target_hospital_id)
        if not record:
            raise NotFoundException(f"Clinical record with ID {record_id} not found")

        if getattr(record, "is_finalized", False) and not getattr(record, "is_draft", False):
            raise BadRequestException("Clinical record is already finalized and legally signed.")

        # Find doctor strictly corresponding to the authenticated acting user (never fall back to record.doctor_id)
        from datetime import datetime, timezone
        from sqlalchemy import select
        from app.core.exceptions import ForbiddenException
        from app.models.doctor_model import Doctor

        effective_hospital_id = target_hospital_id or record.hospital_id
        doc_stmt = select(Doctor).where(Doctor.user_id == user_id)
        if effective_hospital_id is not None:
            doc_stmt = doc_stmt.where(Doctor.hospital_id == effective_hospital_id)
        doc_res = await self.db.execute(doc_stmt)
        doctor = doc_res.scalars().first()
        if not doctor:
            raise ForbiddenException(
                "Only an authenticated, verified physician in this hospital can legally sign off a clinical record."
            )
        doctor_id = doctor.id

        record.is_draft = False
        record.is_finalized = True
        record.signed_by_doctor_id = doctor_id
        record.signed_at = datetime.now(timezone.utc)

        record = await self.record_repo.update(record)
        await self.audit_repo.create("sign_off", "clinical_records", user_id=user_id, resource_id=str(record.id))
        from app.services.sync.change_capture import SyncChangeCaptureService
        await SyncChangeCaptureService.emit_change(
            self.db,
            hospital_id=record.hospital_id or target_hospital_id,
            entity_type="clinical_record",
            entity_id=record.id,
            operation_type="ONLINE_SIGN_OFF",
            payload={
                "id": record.id,
                "patient_id": record.patient_id,
                "doctor_id": record.doctor_id,
                "is_draft": False,
                "is_finalized": True,
                "signed_by_doctor_id": record.signed_by_doctor_id,
                "signed_at": record.signed_at.isoformat() if record.signed_at else None,
            },
        )
        return self._to_response_schema(record)
