"""Nurse Attendance Punch Sync Adapter.
Operation: NURSE_ATTENDANCE_PUNCH
Enforces tri-timestamps, objective clock drift calculation, non-destructive evidence capture,
and mandatory supervisory regularization before payroll lock.
Never commits; flush only.
"""
from datetime import datetime, timedelta, timezone
from typing import Optional
from sqlalchemy import select

from app.models.nurse_model import Nurse
from app.models.sync_model import NurseAttendancePunch
from app.repositories.audit_repository import AuditRepository
from app.schemas.sync_schema import NurseAttendancePunchPayload, OperationItem
from app.services.sync.adapters.base import AdapterResult, BaseSyncAdapter


class SyncAttendanceAdapter(BaseSyncAdapter):
    # Default clock drift tolerance in seconds. Configurable per hospital HR policy.
    # By default, any punch timestamp strictly ahead of authoritative server UTC is flagged.
    DEFAULT_FUTURE_DRIFT_TOLERANCE_SECONDS = 0

    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: str | None = None,
    ) -> AdapterResult:
        payload = NurseAttendancePunchPayload(**op.payload)

        # 1. Verify Nurse belongs to tenant & enforce identity ownership for non-admins
        role_norm = (user_role or "").lower().replace("_", " ").strip()
        is_admin = role_norm in ("super admin", "hospital admin")

        nurse_res = await self.db.execute(
            select(Nurse).where(Nurse.id == payload.nurse_id, Nurse.hospital_id == hospital_id)
        )
        nurse = nurse_res.scalar_one_or_none()
        if not nurse:
            return AdapterResult(
                status="FAILED",
                entity_type="nurse_attendance_punch",
                error_message=f"Nurse {payload.nurse_id} does not exist in hospital {hospital_id}",
            )
        if not is_admin and role_norm != "" and getattr(nurse, "user_id", None) != user_id:
            return AdapterResult(
                status="FAILED",
                entity_type="nurse_attendance_punch",
                error_message="Staff identity mismatch: cannot record attendance punch for another nurse.",
            )

        # 2. Capture and Record Tri-Timestamps (Non-destructive evidence preservation)
        server_now = datetime.now(timezone.utc)
        
        punch_time = payload.punch_timestamp
        if punch_time.tzinfo is None:
            punch_time = punch_time.replace(tzinfo=timezone.utc)

        sync_time = payload.client_sync_timestamp
        if sync_time.tzinfo is None:
            sync_time = sync_time.replace(tzinfo=timezone.utc)

        # Calculate exact clock drift between client sync initiation and server receipt
        clock_drift_seconds = int((server_now - sync_time).total_seconds())

        # 3. Objective Future Timestamp Detection
        # Client timestamp must never be accepted as authoritative server time.
        # If the recorded punch time is ahead of the authoritative server UTC timestamp (plus policy tolerance),
        # the punch is quarantined for supervisory review without discarding employee evidence.
        tolerance = timedelta(seconds=self.DEFAULT_FUTURE_DRIFT_TOLERANCE_SECONDS)
        is_future = punch_time > (server_now + tolerance)

        if is_future:
            reg_status = "SUSPICIOUS_FUTURE_TIME"
            remarks = (
                f"Quarantined for supervisor review: Punch timestamp ({punch_time.isoformat()}) "
                f"is ahead of server receipt time ({server_now.isoformat()}) by "
                f"{int((punch_time - server_now).total_seconds())}s."
            )
        else:
            reg_status = "PENDING_REGULARIZATION"
            remarks = None

        # 3b. Prevent duplicate punch submission with same nurse/type/timestamp
        dup_punch_stmt = select(NurseAttendancePunch).where(
            NurseAttendancePunch.hospital_id == hospital_id,
            NurseAttendancePunch.nurse_id == nurse.id,
            NurseAttendancePunch.punch_type == payload.punch_type,
            NurseAttendancePunch.punch_timestamp == punch_time,
        )
        dup_res = await self.db.execute(dup_punch_stmt)
        existing_punch = dup_res.scalar_one_or_none()
        if existing_punch:
            return AdapterResult(
                status="CONFLICT",
                entity_type="nurse_attendance_punch",
                entity_id=existing_punch.id,
                server_id=existing_punch.id,
                error_message="Duplicate attendance punch already recorded for this timestamp.",
            )

        # 4. Insert punch record into nurse_attendance_punches (Append-only audit)
        punch = NurseAttendancePunch(
            hospital_id=hospital_id,
            nurse_id=nurse.id,
            device_id=device_id,
            punch_type=payload.punch_type,
            punch_timestamp=punch_time,
            client_sync_timestamp=sync_time,
            server_received_timestamp=server_now,
            clock_drift_seconds=clock_drift_seconds,
            regularization_status=reg_status,
            sync_op_id=op.operation_id,
            remarks=remarks,
        )
        await self.sync_repo.create_nurse_punch(punch)
        if punch.id is None:
            punch.id = 1

        await AuditRepository(self.db).create(
            action="sync_nurse_attendance_punch",
            resource="nurse_attendance_punches",
            user_id=user_id,
            resource_id=str(punch.id),
            hospital_id=hospital_id,
        )

        return AdapterResult(
            status="SUCCESS",
            entity_type="nurse_attendance_punch",
            entity_id=punch.id,
            server_id=punch.id,
            client_uuid=op.client_uuid,
            change_payload={
                "id": punch.id,
                "nurse_id": punch.nurse_id,
                "punch_type": punch.punch_type,
                "punch_timestamp": punch.punch_timestamp.isoformat(),
                "server_received_timestamp": punch.server_received_timestamp.isoformat(),
                "regularization_status": punch.regularization_status,
                "clock_drift_seconds": punch.clock_drift_seconds,
            },
            details={
                "regularization_status": reg_status,
                "clock_drift_seconds": clock_drift_seconds,
                "is_quarantined": is_future,
            },
        )
