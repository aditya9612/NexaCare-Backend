"""Tenant-scoped repository for Offline Sync operations.
Strictly healthcare domain. All methods respect tenant boundaries (hospital_id).
All write operations flush to session without committing, preserving transaction isolation.
"""
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import desc, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jcs import jcs_sha256

from app.models.sync_model import (
    NurseAttendancePunch,
    SyncAttachment,
    SyncChangeLog,
    SyncConflict,
    SyncDevice,
    SyncIdMapping,
    SyncIdempotencyLog,
    SyncTenantSequence,
)


class SyncRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    # -----------------------------------------------------------------------
    # Device Management
    # -----------------------------------------------------------------------
    async def get_device_by_id(self, device_id: str, hospital_id: int) -> Optional[SyncDevice]:
        stmt = (
            select(SyncDevice)
            .where(
                SyncDevice.device_id == device_id,
                SyncDevice.hospital_id == hospital_id,
            )
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_device(self, device: SyncDevice) -> SyncDevice:
        self.db.add(device)
        await self.db.flush()
        return device

    async def update_device_status(
        self,
        device_id: str,
        hospital_id: int,
        status: str,
        revoked_by_user_id: Optional[int] = None,
        reason: Optional[str] = None,
    ) -> None:
        now_utc = datetime.now(timezone.utc)
        vals: Dict[str, Any] = {"status": status, "updated_at": now_utc}
        if status == "REVOKED":
            vals["revoked_by_user_id"] = revoked_by_user_id
            vals["revoked_at"] = now_utc
            vals["revocation_reason"] = reason
        elif status == "ACTIVE":
            vals["revoked_by_user_id"] = None
            vals["revoked_at"] = None
            vals["revocation_reason"] = None
        stmt = (
            update(SyncDevice)
            .where(
                SyncDevice.device_id == device_id,
                SyncDevice.hospital_id == hospital_id,
            )
            .values(**vals)
        )
        await self.db.execute(stmt)
        await self.db.flush()

    async def update_device_last_sync(
        self, device_id: str, hospital_id: int, sync_time: Optional[datetime] = None
    ) -> None:
        if sync_time is None:
            sync_time = datetime.now(timezone.utc)
        stmt = (
            update(SyncDevice)
            .where(
                SyncDevice.device_id == device_id,
                SyncDevice.hospital_id == hospital_id,
            )
            .values(last_sync_at=sync_time, updated_at=datetime.now(timezone.utc))
        )
        await self.db.execute(stmt)
        await self.db.flush()

    # -----------------------------------------------------------------------
    # Tenant Sequence (Row-Locked for Monotonicity)
    # -----------------------------------------------------------------------
    async def get_or_create_tenant_sequence_for_update(self, hospital_id: int) -> SyncTenantSequence:
        """Acquires a row-level lock on sync_tenant_sequences for the tenant."""
        stmt = (
            select(SyncTenantSequence)
            .where(SyncTenantSequence.hospital_id == hospital_id)
            .with_for_update()
        )
        result = await self.db.execute(stmt)
        seq = result.scalar_one_or_none()

        if seq is None:
            try:
                async with self.db.begin_nested():
                    seq = SyncTenantSequence(hospital_id=hospital_id, last_sequence_number=0)
                    self.db.add(seq)
                    await self.db.flush()
            except IntegrityError:
                # Concurrent transaction inserted the row simultaneously; re-query below
                pass

            # Lock the existing or newly inserted row
            stmt_lock = (
                select(SyncTenantSequence)
                .where(SyncTenantSequence.hospital_id == hospital_id)
                .with_for_update()
            )
            res_lock = await self.db.execute(stmt_lock)
            seq = res_lock.scalar_one()

        return seq

    async def allocate_sequence_block(self, hospital_id: int, count: int) -> int:
        """Allocates a contiguous block of `count` sequence numbers.
        Returns the starting sequence number of the block (inclusive).
        The highest allocated sequence will be starting + count - 1.
        """
        seq_record = await self.get_or_create_tenant_sequence_for_update(hospital_id)
        start_seq = seq_record.last_sequence_number + 1
        seq_record.last_sequence_number += count
        seq_record.updated_at = datetime.now(timezone.utc)
        await self.db.flush()
        return start_seq

    async def get_latest_sequence(self, hospital_id: int) -> int:
        stmt = select(SyncTenantSequence.last_sequence_number).where(
            SyncTenantSequence.hospital_id == hospital_id
        )
        result = await self.db.execute(stmt)
        val = result.scalar_one_or_none()
        return val if val is not None else 0

    # -----------------------------------------------------------------------
    # Change Log (Outbox Incremental Pull)
    # -----------------------------------------------------------------------
    async def append_change_log(
        self,
        hospital_id: int,
        sequence_number: int,
        entity_type: str,
        entity_id: int,
        operation_type: str,
        payload: Dict[str, Any],
        payload_hash: str,
        device_id: Optional[str] = None,
    ) -> SyncChangeLog:
        entry = SyncChangeLog(
            hospital_id=hospital_id,
            sequence_number=sequence_number,
            entity_type=entity_type,
            entity_id=entity_id,
            operation_type=operation_type,
            payload=payload,
            payload_hash=payload_hash,
            device_id=device_id,
        )
        self.db.add(entry)
        await self.db.flush()
        return entry

    async def append_tombstone(
        self,
        hospital_id: int,
        sequence_number: int,
        entity_type: str,
        entity_id: int,
        reason: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> SyncChangeLog:
        """Appends a soft-delete / tombstone record to the change log with canonical JCS hash."""
        payload = {
            "entity_type": entity_type,
            "entity_id": entity_id,
            "is_deleted": True,
            "reason": reason or "Entity deleted or deactivated",
            "tombstone_at": datetime.now(timezone.utc).isoformat(),
        }
        return await self.append_change_log(
            hospital_id=hospital_id,
            sequence_number=sequence_number,
            entity_type=entity_type,
            entity_id=entity_id,
            operation_type="TOMBSTONE",
            payload=payload,
            payload_hash=jcs_sha256(payload),
            device_id=device_id,
        )

    async def pull_changes(
        self,
        hospital_id: int,
        last_sequence: int = 0,
        limit: int = 100,
        entity_types: Optional[List[str]] = None,
    ) -> List[SyncChangeLog]:
        stmt = (
            select(SyncChangeLog)
            .where(
                SyncChangeLog.hospital_id == hospital_id,
                SyncChangeLog.sequence_number > last_sequence,
            )
        )
        if entity_types:
            stmt = stmt.where(SyncChangeLog.entity_type.in_(entity_types))

        stmt = stmt.order_by(SyncChangeLog.sequence_number.asc()).limit(limit)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    # -----------------------------------------------------------------------
    # Idempotency Log
    # -----------------------------------------------------------------------
    async def get_idempotency_record(
        self, hospital_id: int, operation_id: str
    ) -> Optional[SyncIdempotencyLog]:
        stmt = select(SyncIdempotencyLog).where(
            SyncIdempotencyLog.hospital_id == hospital_id,
            SyncIdempotencyLog.operation_id == operation_id,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_idempotency_record_for_update(
        self, hospital_id: int, operation_id: str
    ) -> Optional[SyncIdempotencyLog]:
        stmt = (
            select(SyncIdempotencyLog)
            .where(
                SyncIdempotencyLog.hospital_id == hospital_id,
                SyncIdempotencyLog.operation_id == operation_id,
            )
            .with_for_update()
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def record_idempotency(
        self,
        hospital_id: int,
        operation_id: str,
        device_id: str,
        operation_type: str,
        canonical_payload_hash: str,
        status: str,
        server_id: Optional[int] = None,
        response_payload: Optional[Dict[str, Any]] = None,
        claim_token: Optional[str] = None,
        lease_expires_at: Optional[datetime] = None,
        attempt_count: int = 1,
    ) -> SyncIdempotencyLog:
        record = SyncIdempotencyLog(
            hospital_id=hospital_id,
            operation_id=operation_id,
            device_id=device_id,
            operation_type=operation_type,
            canonical_payload_hash=canonical_payload_hash,
            status=status,
            server_id=server_id,
            response_payload=response_payload,
            claim_token=claim_token,
            lease_expires_at=lease_expires_at,
            attempt_count=attempt_count,
        )
        self.db.add(record)
        await self.db.flush()
        return record

    async def reclaim_idempotency_lease(
        self,
        hospital_id: int,
        operation_id: str,
        expected_attempt_count: int,
        new_claim_token: str,
        now_utc: datetime,
        lease_expires_at: datetime,
    ) -> bool:
        """Atomically reclaims a stale PROCESSING or FAILED record with version/attempt fencing."""
        stmt = (
            update(SyncIdempotencyLog)
            .where(
                SyncIdempotencyLog.hospital_id == hospital_id,
                SyncIdempotencyLog.operation_id == operation_id,
                SyncIdempotencyLog.attempt_count == expected_attempt_count,
                SyncIdempotencyLog.status.in_(["PROCESSING", "FAILED"]),
            )
            .values(
                status="PROCESSING",
                claim_token=new_claim_token,
                attempt_count=expected_attempt_count + 1,
                lease_expires_at=lease_expires_at,
                updated_at=now_utc,
            )
        )
        res = await self.db.execute(stmt)
        await self.db.flush()
        return (res.rowcount or 0) == 1

    async def fenced_complete_idempotency(
        self,
        hospital_id: int,
        operation_id: str,
        claim_token: str,
        status: str,
        server_id: Optional[int] = None,
        response_payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Fenced completion update: succeeds ONLY if this worker still owns claim_token."""
        stmt = (
            update(SyncIdempotencyLog)
            .where(
                SyncIdempotencyLog.hospital_id == hospital_id,
                SyncIdempotencyLog.operation_id == operation_id,
                SyncIdempotencyLog.claim_token == claim_token,
            )
            .values(
                status=status,
                server_id=server_id,
                response_payload=response_payload,
                updated_at=datetime.now(timezone.utc),
            )
        )
        res = await self.db.execute(stmt)
        await self.db.flush()
        return (res.rowcount or 0) == 1

    async def update_idempotency_record(
        self,
        record: SyncIdempotencyLog,
        status: str,
        server_id: Optional[int] = None,
        response_payload: Optional[Dict[str, Any]] = None,
    ) -> SyncIdempotencyLog:
        """Updates the state and outcome of an existing idempotency record."""
        record.status = status
        if server_id is not None:
            record.server_id = server_id
        if response_payload is not None:
            record.response_payload = response_payload
        await self.db.flush()
        return record

    # -----------------------------------------------------------------------
    # Client UUID <-> Server ID Mapping
    # -----------------------------------------------------------------------
    async def get_server_id(
        self, hospital_id: int, entity_type: str, client_uuid: str
    ) -> Optional[int]:
        stmt = select(SyncIdMapping.server_id).where(
            SyncIdMapping.hospital_id == hospital_id,
            SyncIdMapping.entity_type == entity_type,
            SyncIdMapping.client_uuid == client_uuid,
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_id_mapping(
        self, hospital_id: int, entity_type: str, client_uuid: str, server_id: int
    ) -> SyncIdMapping:
        mapping = SyncIdMapping(
            hospital_id=hospital_id,
            entity_type=entity_type,
            client_uuid=client_uuid,
            server_id=server_id,
        )
        self.db.add(mapping)
        await self.db.flush()
        return mapping

    # -----------------------------------------------------------------------
    # Conflict Quarantine & Resolution
    # -----------------------------------------------------------------------
    async def create_conflict(
        self,
        hospital_id: int,
        operation_id: str,
        device_id: str,
        conflict_type: str,
        client_payload: Dict[str, Any],
        server_state: Optional[Dict[str, Any]] = None,
        notes: Optional[str] = None,
        entity_type: Optional[str] = None,
        entity_id: Optional[int] = None,
        original_server_version: Optional[int] = None,
        incoming_client_version: Optional[int] = None,
        payload_hash: Optional[str] = None,
    ) -> SyncConflict:
        conflict = SyncConflict(
            hospital_id=hospital_id,
            operation_id=operation_id,
            device_id=device_id,
            conflict_type=conflict_type,
            entity_type=entity_type,
            entity_id=entity_id,
            original_server_version=original_server_version,
            incoming_client_version=incoming_client_version,
            payload_hash=payload_hash,
            client_payload=client_payload,
            server_state=server_state,
            resolution_status="DETECTED",
            notes=notes,
        )
        self.db.add(conflict)
        await self.db.flush()
        return conflict

    async def get_conflict(
        self, hospital_id: int, conflict_id: int, for_update: bool = False
    ) -> Optional[SyncConflict]:
        stmt = select(SyncConflict).where(
            SyncConflict.hospital_id == hospital_id,
            SyncConflict.id == conflict_id,
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_unresolved_conflicts(
        self, hospital_id: int, limit: int = 50
    ) -> List[SyncConflict]:
        stmt = (
            select(SyncConflict)
            .where(
                SyncConflict.hospital_id == hospital_id,
                SyncConflict.resolution_status.in_(["DETECTED", "PENDING_REVIEW", "UNRESOLVED"]),
            )
            .order_by(SyncConflict.created_at.asc())
            .limit(limit)
        )
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def resolve_conflict(
        self,
        hospital_id: int,
        conflict_id: int,
        resolved_by_user_id: int,
        resolution_status: str,
        resolution_strategy: Optional[str] = None,
        resolved_payload: Optional[Dict[str, Any]] = None,
        notes: Optional[str] = None,
    ) -> Optional[SyncConflict]:
        conflict = await self.get_conflict(hospital_id, conflict_id)
        if not conflict:
            return None
        conflict.resolution_status = resolution_status
        conflict.resolution_strategy = resolution_strategy or resolution_status
        conflict.resolved_payload = resolved_payload
        conflict.resolved_by_user_id = resolved_by_user_id
        conflict.resolved_at = datetime.now(timezone.utc)
        if notes:
            conflict.notes = notes
        await self.db.flush()
        return conflict

    # -----------------------------------------------------------------------
    # Attachments
    # -----------------------------------------------------------------------
    async def create_attachment(self, attachment: SyncAttachment) -> SyncAttachment:
        self.db.add(attachment)
        await self.db.flush()
        return attachment

    async def get_attachment_by_uuid(
        self, hospital_id: int, attachment_uuid: str, for_update: bool = False
    ) -> Optional[SyncAttachment]:
        stmt = select(SyncAttachment).where(
            SyncAttachment.hospital_id == hospital_id,
            SyncAttachment.attachment_uuid == attachment_uuid,
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def link_attachment(
        self, hospital_id: int, attachment_uuid: str, entity_type: str, entity_id: int
    ) -> bool:
        stmt = (
            update(SyncAttachment)
            .where(
                SyncAttachment.hospital_id == hospital_id,
                SyncAttachment.attachment_uuid == attachment_uuid,
            )
            .values(
                associated_entity_type=entity_type,
                associated_entity_id=entity_id,
            )
        )
        res = await self.db.execute(stmt)
        await self.db.flush()
        return res.rowcount > 0

    async def set_attachment_verification(
        self,
        hospital_id: int,
        attachment_uuid: str,
        is_verified: bool,
        verification_status: Optional[str] = None,
        verified_at: Optional[datetime] = None,
    ) -> Optional[SyncAttachment]:
        """Trusted server-side helper to update attachment quarantine/verification status."""
        attachment = await self.get_attachment_by_uuid(
            hospital_id, attachment_uuid, for_update=True
        )
        if not attachment:
            return None
        attachment.is_verified = bool(is_verified)
        if verification_status is not None:
            attachment.verification_status = verification_status
        if is_verified:
            attachment.verified_at = verified_at or attachment.verified_at or datetime.now(timezone.utc)
        else:
            attachment.verified_at = None
        await self.db.flush()
        return attachment

    # -----------------------------------------------------------------------
    # Nurse Attendance Punches
    # -----------------------------------------------------------------------
    async def create_nurse_punch(self, punch: NurseAttendancePunch) -> NurseAttendancePunch:
        self.db.add(punch)
        await self.db.flush()
        return punch

    async def list_pending_punches(
        self, hospital_id: int, nurse_id: Optional[int] = None
    ) -> List[NurseAttendancePunch]:
        stmt = select(NurseAttendancePunch).where(
            NurseAttendancePunch.hospital_id == hospital_id,
            NurseAttendancePunch.regularization_status.in_(
                ["PENDING_REGULARIZATION", "SUSPICIOUS_FUTURE_TIME"]
            ),
        )
        if nurse_id is not None:
            stmt = stmt.where(NurseAttendancePunch.nurse_id == nurse_id)
        stmt = stmt.order_by(NurseAttendancePunch.punch_timestamp.asc())
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def regularize_punch(
        self,
        hospital_id: int,
        punch_id: int,
        user_id: int,
        status: str,
        remarks: Optional[str] = None,
        adjusted_punch_timestamp: Optional[datetime] = None,
    ) -> Optional[NurseAttendancePunch]:
        stmt = select(NurseAttendancePunch).where(
            NurseAttendancePunch.hospital_id == hospital_id,
            NurseAttendancePunch.id == punch_id,
        )
        result = await self.db.execute(stmt)
        punch = result.scalar_one_or_none()
        if not punch:
            return None
        punch.regularization_status = status
        punch.regularized_by_user_id = user_id
        punch.regularized_at = datetime.now(timezone.utc)
        if adjusted_punch_timestamp is not None:
            adj = adjusted_punch_timestamp
            if adj.tzinfo is None:
                adj = adj.replace(tzinfo=timezone.utc)
            punch.adjusted_punch_timestamp = adj
        if remarks:
            punch.remarks = remarks
        await self.db.flush()
        return punch

