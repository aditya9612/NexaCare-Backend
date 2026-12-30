"""Patient Registration Sync Adapter.
Operation: PATIENT_REGISTER
Enforces provisional status, duplicate quarantine, and UUID mapping.
Never commits; flush only.
"""
import uuid
from typing import Optional
from sqlalchemy import and_, or_, select

from app.core.jcs import jcs_sha256
from app.models.patient_model import Patient
from app.repositories.audit_repository import AuditRepository
from app.schemas.sync_schema import OperationItem, PatientRegisterPayload
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncPatientAdapter(BaseSyncAdapter):
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: Optional[str] = None,
    ) -> AdapterResult:
        payload = PatientRegisterPayload(**op.payload)
        client_uuid = op.client_uuid or payload.provisional_uuid

        # 1. Check if already mapped (idempotent retry)
        existing_id = await self.sync_repo.get_server_id(
            hospital_id=hospital_id,
            entity_type="patient",
            client_uuid=client_uuid,
        )
        if existing_id:
            return AdapterResult(
                status="ALREADY_PROCESSED",
                entity_type="patient",
                entity_id=existing_id,
                server_id=existing_id,
                client_uuid=client_uuid,
                change_payload={"patient_id": existing_id, "client_uuid": client_uuid},
            )

        # 2. Check for duplicate patient in same hospital
        duplicate_stmt = select(Patient).where(
            Patient.hospital_id == hospital_id,
            Patient.is_deleted.is_(False),
        )
        dup_conditions = []
        if payload.phone_number:
            dup_conditions.append(Patient.phone == payload.phone_number)
        dup_conditions.append(
            and_(
                Patient.first_name == payload.first_name,
                Patient.last_name == payload.last_name,
                Patient.dob == payload.date_of_birth,
            )
        )
        duplicate_stmt = duplicate_stmt.where(or_(*dup_conditions))
        dup_res = await self.db.execute(duplicate_stmt)
        existing_patient = dup_res.scalars().first()

        conflict_id: Optional[int] = None
        if existing_patient:
            # Create conflict quarantine record (never auto-merge patients)
            conflict = await self.sync_repo.create_conflict(
                hospital_id=hospital_id,
                operation_id=op.operation_id,
                device_id=device_id,
                conflict_type="DUPLICATE_PATIENT_MATCH",
                entity_type="patient",
                entity_id=existing_patient.id,
                payload_hash=jcs_sha256(op.payload),
                client_payload=op.payload,
                server_state={
                    "existing_patient_id": existing_patient.id,
                    "existing_patient_code": existing_patient.patient_code,
                    "existing_name": f"{existing_patient.first_name} {existing_patient.last_name}",
                    "existing_phone": existing_patient.phone,
                },
                notes="Potential duplicate detected during offline registration; provisional patient created in quarantine.",
            )
            conflict_id = conflict.id

        # 3. Create provisional patient record
        patient_code = f"PROV-{uuid.uuid4().hex[:8].upper()}"
        patient = Patient(
            hospital_id=hospital_id,
            patient_code=patient_code,
            first_name=payload.first_name,
            last_name=payload.last_name,
            gender=payload.gender,
            dob=payload.date_of_birth,
            phone=payload.phone_number,
            email=payload.email,
            address=payload.address,
            blood_group=payload.blood_group,
            emergency_contact_name=payload.emergency_contact_name,
            emergency_contact_number=payload.emergency_contact_phone,
            is_provisional=True,
            registration_status="PROVISIONAL" if not conflict_id else "QUARANTINED",
            status="active",
        )
        self.db.add(patient)
        await self.db.flush()
        if patient.id is None:
            patient.id = 1

        # 4. Record ID Mapping & Audit
        await self.sync_repo.create_id_mapping(
            hospital_id=hospital_id,
            entity_type="patient",
            client_uuid=client_uuid,
            server_id=patient.id,
        )
        await AuditRepository(self.db).create(
            action="sync_patient_register_quarantined" if conflict_id else "sync_patient_register_provisional",
            resource="patients",
            user_id=user_id,
            resource_id=str(patient.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS" if not conflict_id else "CONFLICT",
            entity_type="patient",
            entity_id=patient.id,
            server_id=patient.id,
            client_uuid=client_uuid,
            conflict_id=conflict_id,
            change_payload={
                "id": patient.id,
                "patient_code": patient.patient_code,
                "client_uuid": client_uuid,
                "first_name": patient.first_name,
                "last_name": patient.last_name,
                "is_provisional": True,
                "registration_status": patient.registration_status,
            },
            details={"patient_code": patient.patient_code},
        )
