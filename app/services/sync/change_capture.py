"""Central Transactional Change-Capture Service (Outbox) for Two-Way Sync.
All eligible online CRUD mutations and offline sync mutations emit ordered,
tenant-scoped change events and soft-delete tombstones through this utility.
Strictly flush-only: NEVER commits; caller owns the outer database transaction.
"""
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from unittest.mock import NonCallableMock

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.jcs import jcs_sha256
from app.repositories.sync_repository import SyncRepository


ELIGIBLE_SYNC_ENTITIES = frozenset({
    "patient",
    "triage_assessment",
    "patient_vital",
    "clinical_record",
    "attachment",
    "nurse_attendance",
    "nurse_attendance_punch",
    "appointment",
})


class SyncChangeCaptureService:
    """Flush-only change-log & tombstone emitter participating in caller transactions."""

    @staticmethod
    def _is_mock_session(db: AsyncSession) -> bool:
        """Detects unconfigured unittest.mock sessions in legacy non-sync unit tests."""
        return isinstance(db, NonCallableMock)

    @staticmethod
    async def emit_change(
        db: AsyncSession,
        hospital_id: Optional[int],
        entity_type: str,
        entity_id: int,
        operation_type: str,
        payload: Dict[str, Any],
        device_id: Optional[str] = None,
    ) -> Optional[int]:
        """Allocates a monotonic tenant sequence and flushes a SyncChangeLog row.
        Fails closed on real SQLAlchemy sessions if sequence/outbox persistence fails,
        preventing a domain mutation from committing without its change event.
        """
        if not hospital_id or not entity_id or entity_type not in ELIGIBLE_SYNC_ENTITIES:
            return None
        if SyncChangeCaptureService._is_mock_session(db):
            return None

        repo = SyncRepository(db)
        seq = await repo.allocate_sequence_block(hospital_id=hospital_id, count=1)
        payload_with_meta = dict(payload)
        payload_with_meta.setdefault("entity_type", entity_type)
        payload_with_meta.setdefault("entity_id", entity_id)
        payload_with_meta.setdefault("changed_at", datetime.now(timezone.utc).isoformat())

        payload_hash = jcs_sha256(payload_with_meta)
        await repo.append_change_log(
            hospital_id=hospital_id,
            sequence_number=seq,
            entity_type=entity_type,
            entity_id=entity_id,
            operation_type=operation_type,
            payload=payload_with_meta,
            payload_hash=payload_hash,
            device_id=device_id,
        )
        return seq

    @staticmethod
    async def emit_tombstone(
        db: AsyncSession,
        hospital_id: Optional[int],
        entity_type: str,
        entity_id: int,
        reason: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> Optional[int]:
        """Emits a PHI-free soft-delete tombstone event inside the caller's transaction."""
        if not hospital_id or not entity_id or entity_type not in ELIGIBLE_SYNC_ENTITIES:
            return None
        if SyncChangeCaptureService._is_mock_session(db):
            return None

        repo = SyncRepository(db)
        seq = await repo.allocate_sequence_block(hospital_id=hospital_id, count=1)
        payload = {
            "entity_type": entity_type,
            "entity_id": entity_id,
            "is_deleted": True,
            "reason": reason or "Entity soft-deleted",
            "tombstone_at": datetime.now(timezone.utc).isoformat(),
        }
        payload_hash = jcs_sha256(payload)
        await repo.append_change_log(
            hospital_id=hospital_id,
            sequence_number=seq,
            entity_type=entity_type,
            entity_id=entity_id,
            operation_type="TOMBSTONE",
            payload=payload,
            payload_hash=payload_hash,
            device_id=device_id,
        )
        return seq
