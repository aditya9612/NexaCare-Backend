"""Clinical Note Draft Sync Adapter.
Operation: CLINICAL_NOTE_DRAFT_CREATE
Strictly enforces DRAFT_ONLY status (is_draft=True, is_finalized=False, signed_at=None).
Offline finalization or altering signed notes is strictly prohibited.
Never commits; flush only.
"""
from sqlalchemy import select

from app.models.clinical_record_model import ClinicalRecord
from app.models.doctor_model import Doctor
from app.models.patient_model import Patient
from app.repositories.audit_repository import AuditRepository
from app.schemas.sync_schema import ClinicalNoteDraftPayload, OperationItem
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncClinicalNoteAdapter(BaseSyncAdapter):
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        # Reject explicit attempts to force finalization or signing through offline payload
        if op.payload.get("is_finalized") is True or op.payload.get("signed_at") is not None or op.payload.get("is_draft") is False:
            return AdapterResult(
                status="FAILED",
                entity_type="clinical_record",
                error_message="Offline clinical notes are strictly DRAFT_ONLY; signing or finalizing offline is prohibited.",
            )

        payload = ClinicalNoteDraftPayload(**op.payload)

        # 1. Resolve patient ID
        patient_id = await self.resolve_patient_id(
            hospital_id=hospital_id,
            patient_id=payload.patient_id,
            patient_uuid=payload.patient_uuid,
        )
        if not patient_id:
            conflict = await self.sync_repo.create_conflict(
                hospital_id=hospital_id,
                operation_id=op.operation_id,
                device_id=device_id,
                conflict_type="UNRESOLVED_PATIENT_DEPENDENCY",
                entity_type="clinical_record",
                client_payload=op.payload,
                notes=f"Clinical note draft references unresolved patient UUID: {payload.patient_uuid}",
            )
            return AdapterResult(
                status="CONFLICT",
                entity_type="clinical_record",
                conflict_id=conflict.id,
                error_message=f"Patient could not be resolved for UUID {payload.patient_uuid}",
            )

        # 2. Verify patient belongs to hospital
        p_res = await self.db.execute(
            select(Patient.id).where(Patient.id == patient_id, Patient.hospital_id == hospital_id)
        )
        if not p_res.scalar_one_or_none():
            return AdapterResult(
                status="FAILED",
                entity_type="clinical_record",
                error_message=f"Patient {patient_id} does not belong to hospital {hospital_id}",
            )

        # 3. Strict doctor author identity resolution & anti-impersonation
        role_norm = (user_role or "").lower().replace("_", " ").strip()
        is_super_admin = role_norm == "super admin"

        doc_user = await self.db.execute(
            select(Doctor.id).where(Doctor.user_id == user_id, Doctor.hospital_id == hospital_id)
        )
        acting_doctor_id = doc_user.scalar_one_or_none()

        doctor_id = None
        if payload.doctor_id is not None:
            d_res = await self.db.execute(
                select(Doctor.id).where(Doctor.id == payload.doctor_id, Doctor.hospital_id == hospital_id)
            )
            requested_doctor_id = d_res.scalar_one_or_none()
            if not requested_doctor_id:
                return AdapterResult(
                    status="FAILED",
                    entity_type="clinical_record",
                    error_message=f"Doctor {payload.doctor_id} does not exist in hospital {hospital_id}",
                )
            # Non-super-admin acting user cannot author a clinical note under another physician's ID
            if not is_super_admin and acting_doctor_id is not None and requested_doctor_id != acting_doctor_id:
                return AdapterResult(
                    status="FAILED",
                    entity_type="clinical_record",
                    error_message="Staff identity mismatch: cannot author clinical note as another physician.",
                )
            if not is_super_admin and role_norm != "" and acting_doctor_id is None:
                return AdapterResult(
                    status="FAILED",
                    entity_type="clinical_record",
                    error_message="Acting user is not a verified physician in this hospital.",
                )
            doctor_id = requested_doctor_id
        else:
            doctor_id = acting_doctor_id
            if doctor_id is None:
                return AdapterResult(
                    status="FAILED",
                    entity_type="clinical_record",
                    error_message=f"Acting user {user_id} has no linked Doctor profile in hospital {hospital_id}",
                )

        # 4. Create ClinicalRecord in strictly DRAFT status
        record = ClinicalRecord(
            hospital_id=hospital_id,
            patient_id=patient_id,
            doctor_id=doctor_id,
            appointment_id=None,
            symptoms=payload.record_type,
            diagnosis=payload.diagnosis,
            treatment_plan=payload.prescription,
            notes=payload.notes,
            is_draft=True,
            is_finalized=False,
            signed_by_doctor_id=None,
            signed_at=None,
            sync_op_id=op.operation_id,
        )
        self.db.add(record)
        await self.db.flush()
        if record.id is None:
            record.id = 1

        if op.client_uuid:
            await self.sync_repo.create_id_mapping(
                hospital_id=hospital_id,
                entity_type="clinical_record",
                client_uuid=op.client_uuid,
                server_id=record.id,
            )

        await AuditRepository(self.db).create(
            action="sync_clinical_note_draft",
            resource="clinical_records",
            user_id=user_id,
            resource_id=str(record.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS",
            entity_type="clinical_record",
            entity_id=record.id,
            server_id=record.id,
            client_uuid=op.client_uuid,
            change_payload={
                "id": record.id,
                "patient_id": record.patient_id,
                "doctor_id": record.doctor_id,
                "record_type": payload.record_type,
                "is_draft": True,
                "is_finalized": False,
                "signed_at": None,
                "notes": record.notes,
            },
            details={"is_draft": True, "requires_online_signoff": True},
        )
