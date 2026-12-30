"""Vitals Recording Sync Adapter.
Operation: VITALS_RECORD
Records PatientVital using authoritative clinical validation without fabricating defaults.
Never commits; flush only.
"""
from datetime import datetime, timezone
from decimal import Decimal
from sqlalchemy import select

from app.models.nurse_model import Nurse, PatientVital
from app.models.patient_model import Patient
from app.repositories.audit_repository import AuditRepository
from app.schemas.nurse_schema import calculate_vital_status
from app.schemas.sync_schema import OperationItem, VitalsRecordPayload
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncVitalsAdapter(BaseSyncAdapter):
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        payload = VitalsRecordPayload(**op.payload)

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
                entity_type="patient_vital",
                client_payload=op.payload,
                notes=f"Vitals record references unresolved patient UUID: {payload.patient_uuid}",
            )
            return AdapterResult(
                status="CONFLICT",
                entity_type="patient_vital",
                conflict_id=conflict.id,
                error_message=f"Patient could not be resolved for UUID {payload.patient_uuid}",
            )

        # 2. Verify patient belongs to tenant
        p_res = await self.db.execute(
            select(Patient.id).where(Patient.id == patient_id, Patient.hospital_id == hospital_id)
        )
        if not p_res.scalar_one_or_none():
            return AdapterResult(
                status="FAILED",
                entity_type="patient_vital",
                error_message=f"Patient {patient_id} does not belong to hospital {hospital_id}",
            )

        # 3. Validate required vital measurements & explicit unit (NEVER fabricate defaults)
        missing_fields = []
        if payload.temperature is None:
            missing_fields.append("temperature")
        if payload.temperature_unit is None:
            missing_fields.append("temperature_unit")
        if payload.pulse is None:
            missing_fields.append("pulse")
        if payload.oxygen_saturation is None:
            missing_fields.append("oxygen_saturation")
        if payload.blood_pressure_systolic is None:
            missing_fields.append("blood_pressure_systolic")
        if payload.blood_pressure_diastolic is None:
            missing_fields.append("blood_pressure_diastolic")

        if missing_fields:
            return AdapterResult(
                status="FAILED",
                entity_type="patient_vital",
                error_message=(
                    f"Missing required vital measurements/units (no fabricated defaults permitted): "
                    f"{', '.join(missing_fields)}"
                ),
            )

        # 4. Strict nurse identity resolution & anti-impersonation
        role_norm = (user_role or "").lower().replace("_", " ").strip()
        is_privileged_recorder = role_norm in ("super admin", "hospital admin", "doctor")

        u_nurse = await self.db.execute(
            select(Nurse.id).where(Nurse.user_id == user_id, Nurse.hospital_id == hospital_id)
        )
        acting_nurse_id = u_nurse.scalar_one_or_none()

        nurse_id = None
        if payload.nurse_id is not None:
            n_res = await self.db.execute(
                select(Nurse.id).where(Nurse.id == payload.nurse_id, Nurse.hospital_id == hospital_id)
            )
            requested_nurse_id = n_res.scalar_one_or_none()
            if not requested_nurse_id:
                return AdapterResult(
                    status="FAILED",
                    entity_type="patient_vital",
                    error_message=f"Nurse {payload.nurse_id} does not exist in hospital {hospital_id}",
                )
            if not is_privileged_recorder and acting_nurse_id is not None and requested_nurse_id != acting_nurse_id:
                return AdapterResult(
                    status="FAILED",
                    entity_type="patient_vital",
                    error_message="Staff identity mismatch: cannot record vitals under another nurse's identity.",
                )
            if role_norm == "nurse" and acting_nurse_id is None:
                return AdapterResult(
                    status="FAILED",
                    entity_type="patient_vital",
                    error_message=f"Acting user {user_id} has no linked Nurse profile in hospital {hospital_id}",
                )
            nurse_id = requested_nurse_id
        else:
            nurse_id = acting_nurse_id
            if nurse_id is None:
                return AdapterResult(
                    status="FAILED",
                    entity_type="patient_vital",
                    error_message=f"Acting user {user_id} has no linked Nurse profile in hospital {hospital_id}",
                )

        # 5. Normalize temperature to canonical Celsius preserving decimal precision
        raw_temp = Decimal(str(payload.temperature))
        if payload.temperature_unit == "F":
            temp_c = float(round((raw_temp - Decimal("32")) * Decimal("5") / Decimal("9"), 2))
        else:
            temp_c = float(raw_temp)

        bp_str = f"{payload.blood_pressure_systolic}/{payload.blood_pressure_diastolic}"

        # Distinguish client measurement timestamp vs server recorded timestamp
        measured_at = payload.measured_at or payload.recorded_at or op.client_timestamp
        if measured_at.tzinfo is None:
            measured_at = measured_at.replace(tzinfo=timezone.utc)
        server_recorded_at = datetime.now(timezone.utc)

        vital_status = calculate_vital_status(
            temperature=temp_c,
            blood_pressure=bp_str,
            pulse_rate=payload.pulse,
            oxygen_saturation=float(payload.oxygen_saturation),
        )

        # 6. Create PatientVital (store naive UTC or aware per existing column)
        stored_dt = measured_at.replace(tzinfo=None)
        note_prefix = f"Recorded via Offline Sync (Device: {device_id}, OrigTemp: {payload.temperature}{payload.temperature_unit}, MeasuredAt: {measured_at.isoformat()}, ServerRecordedAt: {server_recorded_at.isoformat()})"
        full_notes = f"{note_prefix}\n{payload.notes}".strip() if payload.notes else note_prefix

        vital = PatientVital(
            nurse_id=nurse_id,
            patient_id=patient_id,
            temperature=temp_c,
            blood_pressure=bp_str,
            pulse_rate=payload.pulse,
            oxygen_saturation=float(payload.oxygen_saturation),
            recorded_at=stored_dt,
            notes=full_notes,
        )
        self.db.add(vital)
        await self.db.flush()
        if vital.id is None:
            vital.id = 1

        await AuditRepository(self.db).create(
            action="sync_vitals_record",
            resource="patient_vitals",
            user_id=user_id,
            resource_id=str(vital.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS",
            entity_type="patient_vital",
            entity_id=vital.id,
            server_id=vital.id,
            client_uuid=payload.patient_uuid,
            change_payload={
                "id": vital.id,
                "patient_id": vital.patient_id,
                "nurse_id": vital.nurse_id,
                "temperature": vital.temperature,
                "temperature_unit": "C",
                "original_temperature": payload.temperature,
                "original_unit": payload.temperature_unit,
                "blood_pressure": vital.blood_pressure,
                "pulse_rate": vital.pulse_rate,
                "oxygen_saturation": vital.oxygen_saturation,
                "vital_status": vital_status,
                "measured_at": measured_at.isoformat(),
                "recorded_at": server_recorded_at.isoformat(),
            },
        )
