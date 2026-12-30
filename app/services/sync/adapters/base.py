"""Base Sync Adapter for NexaCare Offline Synchronization.
All adapters must implement the `process` method and are strictly prohibited
from calling `session.commit()`. Adapters only `flush()` within the parent transaction.
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Dict, Optional

from sqlalchemy.ext.asyncio import AsyncSession

from app.repositories.sync_repository import SyncRepository
from app.schemas.sync_schema import OperationItem


@dataclass
class AdapterResult:
    status: str  # "SUCCESS", "CONFLICT", "FAILED", "ALREADY_PROCESSED"
    entity_type: str
    entity_id: Optional[int] = None
    server_id: Optional[int] = None
    client_uuid: Optional[str] = None
    change_payload: Optional[Dict[str, Any]] = None
    conflict_id: Optional[int] = None
    error_message: Optional[str] = None
    details: Optional[Dict[str, Any]] = None


class BaseSyncAdapter(ABC):
    def __init__(self, db: AsyncSession, sync_repo: SyncRepository):
        self.db = db
        self.sync_repo = sync_repo

    @abstractmethod
    async def process(
        self,
        op: OperationItem,
        hospital_id: int,
        user_id: int,
        device_id: str,
        user_role: Optional[str] = None,
    ) -> AdapterResult:
        """Process a single sync operation.
        Must NOT call db.commit().
        Must use db.flush() if IDs are required immediately.
        """
        raise NotImplementedError

    async def resolve_patient_id(
        self,
        hospital_id: int,
        patient_id: Optional[int],
        patient_uuid: Optional[str],
    ) -> Optional[int]:
        """Resolves patient_id directly or looks up provisional UUID mapping."""
        if patient_id is not None:
            return patient_id
        if patient_uuid:
            mapped_id = await self.sync_repo.get_server_id(
                hospital_id=hospital_id,
                entity_type="patient",
                client_uuid=patient_uuid,
            )
            return mapped_id
        return None

