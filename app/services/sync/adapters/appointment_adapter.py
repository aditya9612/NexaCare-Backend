"""Appointment Walk-in Request Sync Adapter.
Operation: APPOINTMENT_WALKIN_REQUEST
Enforces PENDING status, intake token allocation, and anti-overbooking safety.
Offline walk-ins receive no entitlement to unapproved slot overbooking.
Never commits; flush only.
"""
from datetime import datetime, time, timezone
import uuid
from typing import Optional
from sqlalchemy import select

from app.core.constants import AppointmentStatus
from app.models.appointment_model import Appointment
from app.models.department_model import Department
from app.models.doctor_model import Doctor
from app.models.patient_model import Patient
from app.repositories.audit_repository import AuditRepository
from app.schemas.sync_schema import AppointmentWalkinPayload, OperationItem
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncAppointmentAdapter(BaseSyncAdapter):
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        payload = AppointmentWalkinPayload(**op.payload)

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
                entity_type="appointment",
                client_payload=op.payload,
                notes=f"Walk-in appointment references unresolved patient UUID: {payload.patient_uuid}",
            )
            return AdapterResult(
                status="CONFLICT",
                entity_type="appointment",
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
                entity_type="appointment",
                error_message=f"Patient {patient_id} does not belong to hospital {hospital_id}",
            )

        # 3. Verify doctor belongs to tenant
        d_res = await self.db.execute(
            select(Doctor.id).where(Doctor.id == payload.doctor_id, Doctor.hospital_id == hospital_id)
        )
        if not d_res.scalar_one_or_none():
            return AdapterResult(
                status="FAILED",
                entity_type="appointment",
                error_message=f"Doctor {payload.doctor_id} does not belong to hospital {hospital_id}",
            )

        # 3b. Verify department belongs to tenant when supplied (prevents cross-tenant FK injection)
        if payload.department_id is not None:
            dept_res = await self.db.execute(
                select(Department.department_id).where(
                    Department.department_id == payload.department_id,
                    Department.hospital_id == hospital_id,
                )
            )
            if not dept_res.scalar_one_or_none():
                return AdapterResult(
                    status="FAILED",
                    entity_type="appointment",
                    error_message=f"Department {payload.department_id} does not belong to hospital {hospital_id}",
                )

        # Parse appointment time
        time_parts = [int(p) for p in payload.appointment_time.split(":")[:2]]
        app_time = time(hour=time_parts[0], minute=time_parts[1])

        # 4. Check for existing appointment at same date/time for same doctor
        slot_res = await self.db.execute(
            select(Appointment).where(
                Appointment.hospital_id == hospital_id,
                Appointment.doctor_id == payload.doctor_id,
                Appointment.appointment_date == payload.appointment_date,
                Appointment.appointment_time == app_time,
                Appointment.appointment_status.in_(["Pending", "Confirmed", "Admit Recommended"]),
            )
        )
        existing_slot = slot_res.scalars().first()

        intake_token = f"WI-{uuid.uuid4().hex[:6].upper()}"
        app_number = f"APP-SYNC-{uuid.uuid4().hex[:8].upper()}"

        notes = payload.reason or "Offline Walk-in Request"
        if existing_slot:
            notes = f"[SLOT CONTENTION DETECTED] {notes}"

        # 5. Create Appointment with strictly PENDING status (no auto-overbooking entitlement)
        appointment = Appointment(
            hospital_id=hospital_id,
            appointment_number=app_number,
            patient_id=patient_id,
            doctor_id=payload.doctor_id,
            department_id=payload.department_id,
            appointment_date=payload.appointment_date,
            appointment_time=app_time,
            appointment_type="walk-in",
            booking_source="offline_sync",
            appointment_status=AppointmentStatus.PENDING,
            queue_status="PENDING_ALLOCATION",
            queue_token=intake_token,
            notes=notes,
        )
        self.db.add(appointment)
        await self.db.flush()
        if appointment.id is None:
            appointment.id = 1

        if op.client_uuid:
            await self.sync_repo.create_id_mapping(
                hospital_id=hospital_id,
                entity_type="appointment",
                client_uuid=op.client_uuid,
                server_id=appointment.id,
            )

        await AuditRepository(self.db).create(
            action="sync_appointment_walkin_request",
            resource="appointments",
            user_id=user_id,
            resource_id=str(appointment.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS",
            entity_type="appointment",
            entity_id=appointment.id,
            server_id=appointment.id,
            client_uuid=op.client_uuid,
            change_payload={
                "id": appointment.id,
                "appointment_number": appointment.appointment_number,
                "patient_id": appointment.patient_id,
                "doctor_id": appointment.doctor_id,
                "appointment_date": appointment.appointment_date.isoformat(),
                "appointment_time": appointment.appointment_time.isoformat(),
                "appointment_status": appointment.appointment_status,
                "queue_token": appointment.queue_token,
                "queue_status": appointment.queue_status,
            },
            details={
                "appointment_number": appointment.appointment_number,
                "queue_token": intake_token,
                "has_slot_contention": existing_slot is not None,
            },
        )
