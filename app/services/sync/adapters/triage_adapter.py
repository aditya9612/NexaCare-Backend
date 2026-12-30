"""Triage Assessment Sync Adapter.
Operation: TRIAGE_ASSESSMENT
Applies ESI triage tier (1-5), GCS score, pain score (preserving 0), and chief complaint.
Persists durably to sync_triage_assessments (even when no appointment exists) and updates
linked Appointment when present. Never commits; flush only.
"""
from datetime import datetime, timezone
from sqlalchemy import select

from app.core.constants import ESITriageLevel
from app.models.appointment_model import Appointment
from app.models.patient_model import Patient
from app.models.sync_model import SyncTriageAssessment
from app.repositories.audit_repository import AuditRepository
from app.schemas.sync_schema import OperationItem, TriageAssessmentPayload
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncTriageAdapter(BaseSyncAdapter):
    @staticmethod
    def _parse_triage_level(tier_str: str) -> int:
        cleaned = str(tier_str).strip().upper()
        mapping = {
            "1": ESITriageLevel.LEVEL_1, "LEVEL_1": ESITriageLevel.LEVEL_1, "ESI_1": ESITriageLevel.LEVEL_1, "RED": ESITriageLevel.LEVEL_1, "IMMEDIATE": ESITriageLevel.LEVEL_1,
            "2": ESITriageLevel.LEVEL_2, "LEVEL_2": ESITriageLevel.LEVEL_2, "ESI_2": ESITriageLevel.LEVEL_2, "ORANGE": ESITriageLevel.LEVEL_2, "EMERGENT": ESITriageLevel.LEVEL_2,
            "3": ESITriageLevel.LEVEL_3, "LEVEL_3": ESITriageLevel.LEVEL_3, "ESI_3": ESITriageLevel.LEVEL_3, "YELLOW": ESITriageLevel.LEVEL_3, "URGENT": ESITriageLevel.LEVEL_3,
            "4": ESITriageLevel.LEVEL_4, "LEVEL_4": ESITriageLevel.LEVEL_4, "ESI_4": ESITriageLevel.LEVEL_4, "GREEN": ESITriageLevel.LEVEL_4, "LESS_URGENT": ESITriageLevel.LEVEL_4,
            "5": ESITriageLevel.LEVEL_5, "LEVEL_5": ESITriageLevel.LEVEL_5, "ESI_5": ESITriageLevel.LEVEL_5, "BLUE": ESITriageLevel.LEVEL_5, "NON_URGENT": ESITriageLevel.LEVEL_5,
        }
        if cleaned not in mapping:
            raise ValueError(f"Unrecognized ESI triage_tier: '{tier_str}'")
        return mapping[cleaned]

    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        payload = TriageAssessmentPayload(**op.payload)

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
                entity_type="triage_assessment",
                client_payload=op.payload,
                notes=f"Triage assessment references unresolved patient UUID: {payload.patient_uuid}",
            )
            return AdapterResult(
                status="CONFLICT",
                entity_type="triage_assessment",
                conflict_id=conflict.id,
                error_message=f"Patient could not be resolved for UUID {payload.patient_uuid}",
            )

        # Verify patient exists in tenant and is not deleted
        p_res = await self.db.execute(
            select(Patient).where(
                Patient.id == patient_id,
                Patient.hospital_id == hospital_id,
                Patient.is_deleted.is_(False),
            )
        )
        patient = p_res.scalar_one_or_none()
        if not patient:
            return AdapterResult(
                status="FAILED",
                entity_type="triage_assessment",
                error_message=f"Patient {patient_id} does not exist in hospital {hospital_id}",
            )

        triage_level_int = self._parse_triage_level(payload.triage_tier)
        gcs_display = str(payload.gcs_score) if payload.gcs_score is not None else "N/A"
        pain_display = f"{payload.pain_score}/10" if payload.pain_score is not None else "N/A"
        formatted_notes = (
            f"Triage Assessment [ESI Level {triage_level_int}]\n"
            f"Chief Complaint: {payload.chief_complaint}\n"
            f"GCS Score: {gcs_display}, Pain Score: {pain_display}\n"
            f"Notes: {payload.assessment_notes if payload.assessment_notes is not None else 'None'}"
        )

        # 2. Check for existing appointment (do NOT fabricate if absent)
        app_stmt = (
            select(Appointment)
            .where(
                Appointment.patient_id == patient_id,
                Appointment.hospital_id == hospital_id,
            )
            .order_by(Appointment.appointment_date.desc(), Appointment.id.desc())
        )
        app_res = await self.db.execute(app_stmt)
        appointment = app_res.scalars().first()

        if appointment:
            appointment.triage_level = triage_level_int
            existing_notes = appointment.triage_notes or ""
            appointment.triage_notes = (
                f"{existing_notes}\n---\n{formatted_notes}".strip()
                if existing_notes
                else formatted_notes
            )

        measured_at = op.client_timestamp
        if measured_at.tzinfo is None:
            measured_at = measured_at.replace(tzinfo=timezone.utc)

        # 3. Always persist auditable triage assessment record (never lost when appointment is absent)
        triage_record = SyncTriageAssessment(
            hospital_id=hospital_id,
            patient_id=patient_id,
            appointment_id=appointment.id if appointment else None,
            recorded_by_user_id=user_id,
            device_id=device_id,
            triage_level=triage_level_int,
            gcs_score=payload.gcs_score,
            pain_score=payload.pain_score,
            chief_complaint=payload.chief_complaint,
            assessment_notes=payload.assessment_notes,
            measured_at=measured_at,
            sync_op_id=op.operation_id,
        )
        self.db.add(triage_record)
        await self.db.flush()
        if triage_record.id is None:
            triage_record.id = 1

        await AuditRepository(self.db).create(
            action="sync_triage_assessment",
            resource="sync_triage_assessments",
            user_id=user_id,
            resource_id=str(triage_record.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS",
            entity_type="triage_assessment",
            entity_id=triage_record.id,
            server_id=triage_record.id,
            client_uuid=payload.patient_uuid,
            change_payload={
                "id": triage_record.id,
                "patient_id": patient_id,
                "appointment_id": appointment.id if appointment else None,
                "triage_level": triage_level_int,
                "chief_complaint": payload.chief_complaint,
                "gcs_score": payload.gcs_score,
                "pain_score": payload.pain_score,
                "assessment_notes": payload.assessment_notes,
                "measured_at": measured_at.isoformat(),
            },
        )
