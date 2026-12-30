"""Sync Engine & Batch Outbox Processor for NexaCare Offline Synchronization.
Owns transaction boundary, per-operation savepoints, atomic worker claiming with
fencing tokens, monotonic sequence locking, JCS canonical hashing, conflict lifecycle,
RBAC/record-scoped pull & snapshot bootstrap, and attendance regularization.
Strictly healthcare domain. Never leaks cross-tenant or unauthorized PHI data.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import inspect
from typing import Any, Callable, Dict, List, Optional, Set
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import UserRole
from app.core.jcs import jcs_sha256
from app.models.appointment_model import Appointment
from app.models.clinical_record_model import ClinicalRecord
from app.models.doctor_model import Doctor
from app.models.nurse_model import Nurse, NurseAttendance, NursePatientAssignment, PatientVital
from app.models.patient_model import Patient
from app.models.sync_model import (
    NurseAttendancePunch,
    SyncAttachment,
    SyncConflict,
    SyncDevice,
    SyncTriageAssessment,
)
from app.repositories.audit_repository import AuditRepository
from app.repositories.sync_repository import SyncRepository
from app.schemas.sync_schema import (
    ChangeLogItem,
    ConflictItemResponse,
    ConflictResolveRequest,
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    DeviceRevokeRequest,
    DeviceStatusResponse,
    NurseAttendancePunchResponse,
    NursePunchRegularizeRequest,
    OperationItem,
    OperationResult,
    SnapshotRecordItem,
    SyncPullRequest,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    SyncSnapshotResponse,
)
from app.services.sync.adapters import (
    AdapterResult,
    BaseSyncAdapter,
    SyncAppointmentAdapter,
    SyncAttachmentAdapter,
    SyncAttendanceAdapter,
    SyncClinicalNoteAdapter,
    SyncPatientAdapter,
    SyncTriageAdapter,
    SyncVitalsAdapter,
)
from app.services.sync.attachment_security import (
    ensure_scanner_allowed_for_environment,
    resolve_and_verify_attachment_path,
    unavailable_malware_scanner,
    validate_attachment_magic_bytes,
)
from app.services.sync.change_capture import SyncChangeCaptureService


ROLE_ALLOWED_PULL_ENTITIES: Dict[str, Set[str]] = {
    "super admin": {
        "patient", "triage_assessment", "patient_vital", "clinical_record",
        "attachment", "nurse_attendance_punch", "nurse_attendance", "appointment",
    },
    "hospital admin": {
        "patient", "triage_assessment", "patient_vital", "clinical_record",
        "attachment", "nurse_attendance_punch", "nurse_attendance", "appointment",
    },
    "doctor": {
        "patient", "triage_assessment", "patient_vital", "clinical_record",
        "attachment", "appointment",
    },
    "nurse": {
        "patient", "triage_assessment", "patient_vital", "attachment",
        "nurse_attendance_punch", "nurse_attendance", "appointment",
    },
    "receptionist": {
        "patient", "appointment",
    },
}

PATIENT_SCOPED_ENTITIES = {
    "patient",
    "triage_assessment",
    "patient_vital",
    "clinical_record",
    "attachment",
    "appointment",
}

# Explicit per-operation RBAC authorization matrix for the 7 approved offline operations.
# Matches NexaCare clinical/administrative boundaries (Hospital Admin cannot write clinical notes;
# Receptionist cannot record triage, vitals, clinical photos, clinical notes, or nurse attendance).
OPERATION_ALLOWED_ROLES: Dict[str, Set[str]] = {
    "PATIENT_REGISTER": {"super admin", "hospital admin", "doctor", "nurse", "receptionist"},
    "APPOINTMENT_WALKIN_REQUEST": {"super admin", "hospital admin", "doctor", "nurse", "receptionist"},
    "TRIAGE_ASSESSMENT": {"super admin", "hospital admin", "doctor", "nurse"},
    "VITALS_RECORD": {"super admin", "hospital admin", "doctor", "nurse"},
    "CLINICAL_PHOTO_ATTACH": {"super admin", "hospital admin", "doctor", "nurse"},
    "CLINICAL_NOTE_DRAFT_CREATE": {"super admin", "doctor"},
    "NURSE_ATTENDANCE_PUNCH": {"super admin", "hospital admin", "nurse"},
}


class SyncEngine:
    PROCESSING_LEASE_SECONDS = 300

    def __init__(self, db: AsyncSession):
        self.db = db
        self.sync_repo = SyncRepository(db)

    def _get_adapter(self, operation_type: str) -> BaseSyncAdapter:
        adapters = {
            "PATIENT_REGISTER": SyncPatientAdapter,
            "TRIAGE_ASSESSMENT": SyncTriageAdapter,
            "VITALS_RECORD": SyncVitalsAdapter,
            "CLINICAL_NOTE_DRAFT_CREATE": SyncClinicalNoteAdapter,
            "CLINICAL_PHOTO_ATTACH": SyncAttachmentAdapter,
            "NURSE_ATTENDANCE_PUNCH": SyncAttendanceAdapter,
            "APPOINTMENT_WALKIN_REQUEST": SyncAppointmentAdapter,
        }
        adapter_cls = adapters.get(operation_type)
        if not adapter_cls:
            raise ValueError(f"Unknown or unapproved operation type: {operation_type}")
        return adapter_cls(self.db, self.sync_repo)

    # -----------------------------------------------------------------------
    # Device Authorization Helpers
    # -----------------------------------------------------------------------
    async def _verify_active_device_access(
        self,
        device_id: str,
        hospital_id: int,
        user_id: Optional[int] = None,
        user_role: Optional[str] = None,
    ) -> SyncDevice:
        device = await self.sync_repo.get_device_by_id(device_id, hospital_id)
        if not device or device.status != "ACTIVE":
            raise PermissionError(f"Device {device_id} is not registered or not ACTIVE")

        role_norm = (user_role or "").lower().replace("_", " ").strip()
        is_admin = role_norm in ("super admin", "hospital admin")
        assigned_uid = getattr(device, "assigned_user_id", None) or getattr(device, "registered_by_user_id", None)
        if user_id is not None and not is_admin and assigned_uid is not None and assigned_uid != user_id:
            raise PermissionError(
                f"Device {device_id} is bound to another staff member and cannot be impersonated."
            )
        return device

    @staticmethod
    def _normalize_role(role_name: Optional[str]) -> str:
        return (role_name or "").lower().replace("_", " ").strip()

    async def _resolve_user_authorized_patient_ids(
        self, hospital_id: int, user_id: Optional[int], role_norm: str
    ) -> Optional[Set[int]]:
        """Returns None for admin/receptionist (tenant-wide patient directory) or a set of authorized patient_ids.

        Fails closed (returns empty set) for unknown or empty roles.
        """
        if role_norm in ("super admin", "hospital admin", "receptionist"):
            return None

        if role_norm == "nurse" and user_id is not None:
            nurse_res = await self.db.execute(
                select(Nurse.id).where(Nurse.user_id == user_id, Nurse.hospital_id == hospital_id)
            )
            nurse_id = nurse_res.scalar_one_or_none()
            if not nurse_id:
                return set()
            assign_res = await self.db.execute(
                select(NursePatientAssignment.patient_id).where(
                    NursePatientAssignment.nurse_id == nurse_id,
                    NursePatientAssignment.status == "Active",
                )
            )
            return set(assign_res.scalars().all())

        if role_norm == "doctor" and user_id is not None:
            doc_res = await self.db.execute(
                select(Doctor.id).where(Doctor.user_id == user_id, Doctor.hospital_id == hospital_id)
            )
            doctor_id = doc_res.scalar_one_or_none()
            if not doctor_id:
                return set()
            appt_res = await self.db.execute(
                select(Appointment.patient_id).where(
                    Appointment.hospital_id == hospital_id,
                    Appointment.doctor_id == doctor_id,
                )
            )
            cr_res = await self.db.execute(
                select(ClinicalRecord.patient_id).where(
                    ClinicalRecord.hospital_id == hospital_id,
                    ClinicalRecord.doctor_id == doctor_id,
                )
            )
            return set(appt_res.scalars().all()) | set(cr_res.scalars().all())

        return set()

    # -----------------------------------------------------------------------
    # Device Registration & Lifecycle
    # -----------------------------------------------------------------------
    async def register_device(
        self,
        hospital_id: int,
        user_id: int,
        req: DeviceRegisterRequest,
        user_role: Optional[str] = None,
    ) -> DeviceRegisterResponse:
        now_utc = datetime.now(timezone.utc)
        role_norm = self._normalize_role(user_role)
        is_admin = role_norm in ("super admin", "hospital admin")
        # Global device_id uniqueness check to block cross-tenant hijacking
        global_res = await self.db.execute(
            select(SyncDevice).where(SyncDevice.device_id == req.device_id)
        )
        global_existing = global_res.scalar_one_or_none()
        if global_existing and global_existing.hospital_id != hospital_id:
            raise PermissionError(
                f"Device {req.device_id} belongs to another hospital tenant and cannot change tenant ownership."
            )

        existing = global_existing or await self.sync_repo.get_device_by_id(req.device_id, hospital_id)
        if existing:
            if existing.assigned_user_id and existing.assigned_user_id != user_id and not is_admin:
                raise PermissionError(
                    f"Device {req.device_id} is bound to another staff member and cannot be reassigned without administrator approval."
                )
            if existing.status == "REVOKED":
                if not is_admin:
                    raise PermissionError(
                        f"Device {req.device_id} is REVOKED and cannot be re-activated without administrator authorization."
                    )
                existing.status = "ACTIVE"
                existing.revoked_at = None
                existing.revoked_by_user_id = None
                existing.revocation_reason = None
            existing.device_name = req.device_name
            existing.client_app_version = req.client_app_version
            existing.assigned_user_id = existing.assigned_user_id or user_id
            if req.public_key_pem:
                existing.public_key_pem = req.public_key_pem
            existing.updated_at = now_utc
            created_at_val = existing.created_at or now_utc
            await self.db.flush()
            await AuditRepository(self.db).create(
                action="sync_device_register_update",
                resource="sync_devices",
                user_id=user_id,
                resource_id=existing.device_id,
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return DeviceRegisterResponse(
                device_id=existing.device_id,
                device_name=existing.device_name,
                hospital_id=existing.hospital_id,
                status=existing.status,
                created_at=created_at_val,
            )

        device = SyncDevice(
            device_id=req.device_id,
            hospital_id=hospital_id,
            registered_by_user_id=user_id,
            assigned_user_id=user_id,
            device_name=req.device_name,
            client_app_version=req.client_app_version,
            public_key_pem=req.public_key_pem,
            status="ACTIVE",
            created_at=now_utc,
            updated_at=now_utc,
        )
        await self.sync_repo.create_device(device)
        await AuditRepository(self.db).create(
            action="sync_device_register",
            resource="sync_devices",
            user_id=user_id,
            resource_id=device.device_id,
            hospital_id=hospital_id,
        )
        await self.db.commit()

        return DeviceRegisterResponse(
            device_id=device.device_id,
            device_name=device.device_name,
            hospital_id=device.hospital_id,
            status=device.status,
            created_at=device.created_at or now_utc,
        )

    async def revoke_device(
        self,
        hospital_id: int,
        user_id: int,
        req: DeviceRevokeRequest,
        user_role: Optional[str] = None,
    ) -> DeviceStatusResponse:
        device = await self.sync_repo.get_device_by_id(req.device_id, hospital_id)
        if not device:
            raise ValueError(f"Device {req.device_id} not found in hospital {hospital_id}")

        if user_role is not None:
            role_norm = self._normalize_role(user_role)
            is_admin = role_norm in ("super admin", "hospital admin")
            owner_id = getattr(device, "assigned_user_id", None) or getattr(device, "registered_by_user_id", None)
            if not is_admin and owner_id is not None and owner_id != user_id:
                await AuditRepository(self.db).create(
                    action="sync_device_revoke_forbidden",
                    resource="sync_devices",
                    user_id=user_id,
                    resource_id=device.device_id,
                    hospital_id=hospital_id,
                )
                raise PermissionError(
                    f"Device {req.device_id} belongs to another staff member and can only be revoked by its owner or an administrator."
                )

        await self.sync_repo.update_device_status(
            req.device_id,
            hospital_id,
            "REVOKED",
            revoked_by_user_id=user_id,
            reason=req.reason,
        )
        await AuditRepository(self.db).create(
            action="sync_device_revoke",
            resource="sync_devices",
            user_id=user_id,
            resource_id=device.device_id,
            details=req.reason,
            hospital_id=hospital_id,
        )
        await self.db.commit()

        return DeviceStatusResponse(
            device_id=device.device_id,
            device_name=device.device_name,
            hospital_id=device.hospital_id,
            status="REVOKED",
            client_app_version=device.client_app_version,
            last_sync_at=device.last_sync_at,
        )

    async def get_device_status(
        self, hospital_id: int, device_id: str
    ) -> Optional[DeviceStatusResponse]:
        device = await self.sync_repo.get_device_by_id(device_id, hospital_id)
        if not device:
            return None
        return DeviceStatusResponse(
            device_id=device.device_id,
            device_name=device.device_name,
            hospital_id=device.hospital_id,
            status=device.status,
            client_app_version=device.client_app_version,
            last_sync_at=device.last_sync_at,
        )

    # -----------------------------------------------------------------------
    # Push Batch Processing (Atomic Claiming, Fencing & Savepoint Isolation)
    # -----------------------------------------------------------------------
    async def process_push_batch(
        self,
        hospital_id: int,
        user_id: int,
        req: SyncPushRequest,
        user_role: Optional[str] = None,
    ) -> SyncPushResponse:
        """Processes a batch of offline sync operations with strict savepoint isolation:
        1. Verifies active device & user ownership in tenant.
        2. Atomically claims each operation with a unique worker claim_token & lease.
        3. Executes adapter inside a SAVEPOINT (`try` OUTSIDE `begin_nested()` so exceptions rollback!).
        4. Verifies worker fencing token before finalizing idempotency & queueing outbox changes.
        5. Late-acquisition monotonic sequence lock & change log insertion.
        6. Commits batch atomically.
        """
        await self._verify_active_device_access(
            device_id=req.device_id,
            hospital_id=hospital_id,
            user_id=user_id if user_role is not None else None,
            user_role=user_role,
        )

        results: List[OperationResult] = []
        change_entries_to_append: List[Dict[str, Any]] = []

        for op in req.operations:
            # 0. Per-operation RBAC check when user_role context is supplied
            if user_role is not None:
                role_norm = self._normalize_role(user_role)
                allowed_roles = OPERATION_ALLOWED_ROLES.get(op.operation_type, set())
                if role_norm not in allowed_roles:
                    await AuditRepository(self.db).create(
                        action="sync_operation_forbidden",
                        resource="sync_push",
                        user_id=user_id,
                        resource_id=op.operation_id,
                        details=f"role={role_norm};op={op.operation_type}",
                        hospital_id=hospital_id,
                    )
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="FAILED",
                            client_uuid=op.client_uuid,
                            error_message=(
                                f"Role '{user_role}' is not authorized to perform operation '{op.operation_type}'."
                            ),
                        )
                    )
                    continue

            canonical_hash = jcs_sha256(op.payload)
            now_utc = datetime.now(timezone.utc)
            lease_expires = now_utc + timedelta(seconds=self.PROCESSING_LEASE_SECONDS)
            my_claim_token = uuid.uuid4().hex

            # Load existing idempotency record under row lock (FOR UPDATE on InnoDB)
            existing_idem = await self.sync_repo.get_idempotency_record_for_update(
                hospital_id=hospital_id, operation_id=op.operation_id
            )

            idem_record = None

            if existing_idem:
                # 1. Verify device-scoped ownership
                if existing_idem.device_id and existing_idem.device_id != req.device_id:
                    conflict = await self.sync_repo.create_conflict(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        device_id=req.device_id,
                        conflict_type="DEVICE_OWNERSHIP_MISMATCH",
                        payload_hash=canonical_hash,
                        client_payload=op.payload,
                        server_state={
                            "owner_device_id": existing_idem.device_id,
                            "requesting_device_id": req.device_id,
                        },
                        notes="Operation ID originally owned by a different device.",
                    )
                    await AuditRepository(self.db).create(
                        action="sync_device_ownership_mismatch",
                        resource="sync_idempotency_log",
                        user_id=user_id,
                        resource_id=op.operation_id,
                        details=f"owner={existing_idem.device_id};requester={req.device_id}",
                        hospital_id=hospital_id,
                    )
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="CONFLICT",
                            conflict_id=conflict.id if conflict else None,
                            error_message="Operation ID is bound to a different device.",
                        )
                    )
                    continue

                # 2. Verify operation_type consistency on idempotent key reuse
                if (
                    getattr(existing_idem, "operation_type", None)
                    and existing_idem.operation_type != op.operation_type
                ):
                    conflict = await self.sync_repo.create_conflict(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        device_id=req.device_id,
                        conflict_type="IDEMPOTENCY_PAYLOAD_MISMATCH",
                        payload_hash=canonical_hash,
                        client_payload=op.payload,
                        server_state={
                            "recorded_operation_type": existing_idem.operation_type,
                            "attempted_operation_type": op.operation_type,
                        },
                        notes="Operation ID reused with a different operation_type.",
                    )
                    await AuditRepository(self.db).create(
                        action="sync_idempotency_payload_mismatch",
                        resource="sync_idempotency_log",
                        user_id=user_id,
                        resource_id=op.operation_id,
                        details="operation_type_mismatch",
                        hospital_id=hospital_id,
                    )
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="CONFLICT",
                            conflict_id=conflict.id if conflict else None,
                            error_message="Operation ID reused with conflicting operation type.",
                        )
                    )
                    continue

                # 3. Verify canonical payload hash match
                if existing_idem.canonical_payload_hash != canonical_hash:
                    conflict = await self.sync_repo.create_conflict(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        device_id=req.device_id,
                        conflict_type="IDEMPOTENCY_PAYLOAD_MISMATCH",
                        payload_hash=canonical_hash,
                        client_payload=op.payload,
                        server_state={
                            "recorded_hash": existing_idem.canonical_payload_hash,
                            "attempted_hash": canonical_hash,
                        },
                        notes="Idempotency operation_id reused with conflicting payload content.",
                    )
                    await AuditRepository(self.db).create(
                        action="sync_idempotency_payload_mismatch",
                        resource="sync_idempotency_log",
                        user_id=user_id,
                        resource_id=op.operation_id,
                        details="payload_hash_mismatch",
                        hospital_id=hospital_id,
                    )
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="CONFLICT",
                            conflict_id=conflict.id if conflict else None,
                            error_message="Operation ID reused with conflicting payload hash",
                        )
                    )
                    continue

                # 4. Completed/Succeeded idempotent replay
                if existing_idem.status in ("SUCCESS", "COMPLETED", "SUCCEEDED", "ALREADY_PROCESSED"):
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="ALREADY_PROCESSED",
                            server_id=existing_idem.server_id,
                            client_uuid=op.client_uuid,
                            details=existing_idem.response_payload,
                        )
                    )
                    continue

                # 5. In-flight or Stale Lease Handling (strict fencing check)
                if existing_idem.status == "PROCESSING":
                    expires_at = getattr(existing_idem, "lease_expires_at", None)
                    ref_time = expires_at
                    if ref_time is not None:
                        if ref_time.tzinfo is None:
                            ref_time = ref_time.replace(tzinfo=timezone.utc)
                        is_expired = now_utc >= ref_time
                    else:
                        created_time = existing_idem.created_at
                        if created_time and created_time.tzinfo is None:
                            created_time = created_time.replace(tzinfo=timezone.utc)
                        age_seconds = (now_utc - created_time).total_seconds() if created_time else 0
                        is_expired = age_seconds >= self.PROCESSING_LEASE_SECONDS

                    if not is_expired:
                        results.append(
                            OperationResult(
                                operation_id=op.operation_id,
                                operation_type=op.operation_type,
                                status="FAILED",
                                client_uuid=op.client_uuid,
                                error_message="Operation is currently being processed by concurrent worker. Please retry shortly.",
                            )
                        )
                        continue

                    # Reclaim stale lease atomically with attempt_count fencing
                    expected_attempt = getattr(existing_idem, "attempt_count", 1) or 1
                    reclaimed = await self.sync_repo.reclaim_idempotency_lease(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        expected_attempt_count=expected_attempt,
                        new_claim_token=my_claim_token,
                        now_utc=now_utc,
                        lease_expires_at=lease_expires,
                    )
                    if not reclaimed:
                        results.append(
                            OperationResult(
                                operation_id=op.operation_id,
                                operation_type=op.operation_type,
                                status="FAILED",
                                client_uuid=op.client_uuid,
                                error_message="Failed to acquire fenced processing ownership; concurrent worker claimed operation.",
                            )
                        )
                        continue

                    idem_record = existing_idem
                    idem_record.status = "PROCESSING"
                    idem_record.claim_token = my_claim_token
                    idem_record.attempt_count = expected_attempt + 1
                    idem_record.lease_expires_at = lease_expires
                    idem_record.created_at = now_utc
                    await self.db.flush()

                elif existing_idem.status == "FAILED":
                    expected_attempt = getattr(existing_idem, "attempt_count", 1) or 1
                    reclaimed = await self.sync_repo.reclaim_idempotency_lease(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        expected_attempt_count=expected_attempt,
                        new_claim_token=my_claim_token,
                        now_utc=now_utc,
                        lease_expires_at=lease_expires,
                    )
                    if not reclaimed:
                        results.append(
                            OperationResult(
                                operation_id=op.operation_id,
                                operation_type=op.operation_type,
                                status="FAILED",
                                client_uuid=op.client_uuid,
                                error_message="Concurrent worker reclaimed failed operation.",
                            )
                        )
                        continue

                    idem_record = existing_idem
                    idem_record.status = "PROCESSING"
                    idem_record.claim_token = my_claim_token
                    idem_record.attempt_count = expected_attempt + 1
                    idem_record.lease_expires_at = lease_expires
                    await self.db.flush()
                else:
                    idem_record = existing_idem

            if idem_record is None:
                # Claim new operation atomically inside its own savepoint so IntegrityError never poisons outer session
                try:
                    async with self.db.begin_nested():
                        idem_record = await self.sync_repo.record_idempotency(
                            hospital_id=hospital_id,
                            operation_id=op.operation_id,
                            device_id=req.device_id,
                            operation_type=op.operation_type,
                            canonical_payload_hash=canonical_hash,
                            status="PROCESSING",
                            claim_token=my_claim_token,
                            lease_expires_at=lease_expires,
                            attempt_count=1,
                        )
                except Exception:
                    existing_idem = await self.sync_repo.get_idempotency_record(hospital_id, op.operation_id)
                    if existing_idem and existing_idem.canonical_payload_hash == canonical_hash:
                        if existing_idem.status in ("SUCCESS", "COMPLETED", "SUCCEEDED", "ALREADY_PROCESSED"):
                            results.append(
                                OperationResult(
                                    operation_id=op.operation_id,
                                    operation_type=op.operation_type,
                                    status="ALREADY_PROCESSED",
                                    server_id=existing_idem.server_id,
                                    client_uuid=op.client_uuid,
                                    details=existing_idem.response_payload,
                                )
                            )
                            continue
                        results.append(
                            OperationResult(
                                operation_id=op.operation_id,
                                operation_type=op.operation_type,
                                status="FAILED",
                                client_uuid=op.client_uuid,
                                error_message="Operation is currently being processed by concurrent worker.",
                            )
                        )
                        continue
                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status="CONFLICT",
                            error_message="Concurrent conflict claiming operation.",
                        )
                    )
                    continue

            # CRITICAL: `try` wraps `async with self.db.begin_nested():` OUTSIDE the block
            # so any exception triggers savepoint rollback cleanly before being handled!
            try:
                async with self.db.begin_nested():
                    adapter = self._get_adapter(op.operation_type)
                    res: AdapterResult = await adapter.process(
                        op=op,
                        hospital_id=hospital_id,
                        user_id=user_id,
                        device_id=req.device_id,
                        user_role=user_role,
                    )

                    # Fencing verification: ALWAYS verify this worker STILL owns my_claim_token
                    # before persisting outcome (prevents split-brain overwrite even on initial claim!).
                    still_owner = await self.sync_repo.fenced_complete_idempotency(
                        hospital_id=hospital_id,
                        operation_id=op.operation_id,
                        claim_token=my_claim_token,
                        status=res.status,
                        server_id=res.server_id,
                        response_payload=res.change_payload,
                    )
                    if not still_owner:
                        raise RuntimeError(
                            f"Worker lost fencing ownership of operation {op.operation_id}; rolling back savepoint."
                        )
                    if idem_record is not None:
                        idem_record.status = res.status
                        idem_record.server_id = res.server_id
                        idem_record.response_payload = res.change_payload

                    results.append(
                        OperationResult(
                            operation_id=op.operation_id,
                            operation_type=op.operation_type,
                            status=res.status,
                            server_id=res.server_id,
                            client_uuid=res.client_uuid or op.client_uuid,
                            error_message=res.error_message,
                            conflict_id=res.conflict_id,
                            details=res.details,
                        )
                    )

                    should_emit_change = (
                        res.status == "SUCCESS"
                        or (res.status == "CONFLICT" and res.entity_type == "patient" and bool(res.server_id))
                    )
                    if should_emit_change and res.change_payload and res.server_id:
                        change_entries_to_append.append(
                            {
                                "entity_type": res.entity_type,
                                "entity_id": res.server_id,
                                "operation_type": op.operation_type,
                                "payload": res.change_payload,
                                "payload_hash": jcs_sha256(res.change_payload),
                            }
                        )

            except Exception as exc:
                # Savepoint ALREADY rolled back all partial domain mutations flushed by the adapter.
                # Record FAILED status cleanly using claim_token fencing so stale workers cannot overwrite winners.
                from app.core.logger import logger
                is_validation_err = isinstance(exc, ValueError)
                if not is_validation_err:
                    logger.exception(
                        "Sync adapter failed for hospital=%s op=%s type=%s: %s",
                        hospital_id, op.operation_id, op.operation_type, exc,
                    )
                safe_error = (
                    str(exc)
                    if is_validation_err
                    else "Operation processing failed due to an internal error."
                )
                try:
                    async with self.db.begin_nested():
                        still_owner = await self.sync_repo.fenced_complete_idempotency(
                            hospital_id=hospital_id,
                            operation_id=op.operation_id,
                            claim_token=my_claim_token,
                            status="FAILED",
                            response_payload={"error": safe_error},
                        )
                        if still_owner and idem_record is not None:
                            idem_record.status = "FAILED"
                            idem_record.response_payload = {"error": safe_error}
                except Exception:
                    pass
                results.append(
                    OperationResult(
                        operation_id=op.operation_id,
                        operation_type=op.operation_type,
                        status="FAILED",
                        client_uuid=op.client_uuid,
                        error_message=safe_error,
                    )
                )

        # Step 3: Late-Acquisition Sequence Lock & Monotonic Change Log Insertion
        num_changes = len(change_entries_to_append)
        if num_changes > 0:
            start_seq = await self.sync_repo.allocate_sequence_block(hospital_id, num_changes)
            for idx, entry in enumerate(change_entries_to_append):
                current_seq = start_seq + idx
                await self.sync_repo.append_change_log(
                    hospital_id=hospital_id,
                    sequence_number=current_seq,
                    entity_type=entry["entity_type"],
                    entity_id=entry["entity_id"],
                    operation_type=entry["operation_type"],
                    payload=entry["payload"],
                    payload_hash=entry["payload_hash"],
                    device_id=req.device_id,
                )

        # Step 4: Update device last sync timestamp & audit batch
        await self.sync_repo.update_device_last_sync(req.device_id, hospital_id)

        success_count = sum(1 for r in results if r.status in ("SUCCESS", "ALREADY_PROCESSED"))
        conflict_count = sum(1 for r in results if r.status == "CONFLICT")
        failure_count = sum(1 for r in results if r.status == "FAILED")

        await AuditRepository(self.db).create(
            action="sync_push_batch_completed",
            resource="sync_push",
            user_id=user_id,
            resource_id=req.batch_id,
            details=f"device={req.device_id};total={len(results)};ok={success_count};conflict={conflict_count};fail={failure_count}",
            hospital_id=hospital_id,
        )

        # Step 5: Commit the entire batch atomically
        await self.db.commit()

        return SyncPushResponse(
            batch_id=req.batch_id,
            processed_count=len(results),
            success_count=success_count,
            conflict_count=conflict_count,
            failure_count=failure_count,
            results=results,
        )

    # -----------------------------------------------------------------------
    # Incremental Pull (RBAC + Device + Record-Level Authorization)
    # -----------------------------------------------------------------------
    async def pull_changes(
        self,
        hospital_id: int,
        req: SyncPullRequest,
        user_id: Optional[int] = None,
        user_role: Optional[str] = None,
        device_id: Optional[str] = None,
    ) -> SyncPullResponse:
        effective_device_id = device_id or req.device_id
        role_norm = self._normalize_role(user_role)

        if effective_device_id:
            await self._verify_active_device_access(
                device_id=effective_device_id,
                hospital_id=hospital_id,
                user_id=user_id,
                user_role=user_role,
            )

        # Role-based entity whitelist check
        allowed_entities = ROLE_ALLOWED_PULL_ENTITIES.get(role_norm) if role_norm else None
        effective_entity_types = req.entity_types
        if allowed_entities is not None:
            if req.entity_types:
                disallowed = set(req.entity_types) - allowed_entities
                if disallowed:
                    raise PermissionError(
                        f"Role '{user_role}' is not authorized to pull entity types: {sorted(disallowed)}"
                    )
                effective_entity_types = [e for e in req.entity_types if e in allowed_entities]
            else:
                effective_entity_types = sorted(allowed_entities)

        current_seq = await self.sync_repo.get_latest_sequence(hospital_id)
        if req.last_sequence > current_seq:
            return SyncPullResponse(
                current_sequence=current_seq,
                has_more=False,
                changes=[],
            )

        changes = await self.sync_repo.pull_changes(
            hospital_id=hospital_id,
            last_sequence=req.last_sequence,
            limit=req.limit,
            entity_types=effective_entity_types,
        )
        has_more = len(changes) == req.limit

        # Record-level authorization filtering when role/user context is supplied
        authorized_patient_ids: Optional[Set[int]] = None
        nurse_id_self: Optional[int] = None
        if role_norm in ("doctor", "nurse"):
            authorized_patient_ids = await self._resolve_user_authorized_patient_ids(
                hospital_id=hospital_id, user_id=user_id, role_norm=role_norm
            )
            if role_norm == "nurse" and user_id is not None:
                n_res = await self.db.execute(
                    select(Nurse.id).where(Nurse.user_id == user_id, Nurse.hospital_id == hospital_id)
                )
                nurse_id_self = n_res.scalar_one_or_none()

        change_items: List[ChangeLogItem] = []
        for c in changes:
            # Always emit tombstones only if authorized or non-restricted
            if role_norm in ("doctor", "nurse") and authorized_patient_ids is not None:
                if c.entity_type in ("nurse_attendance_punch", "nurse_attendance"):
                    payload_nurse_id = (c.payload or {}).get("nurse_id")
                    if nurse_id_self is None or payload_nurse_id != nurse_id_self:
                        continue
                elif c.entity_type in PATIENT_SCOPED_ENTITIES:
                    pid = c.entity_id if c.entity_type == "patient" else (c.payload or {}).get("patient_id")
                    # Allow own device's newly pushed records or assigned patients
                    if pid is not None and pid not in authorized_patient_ids:
                        if not (effective_device_id and c.device_id == effective_device_id):
                            continue
            change_items.append(
                ChangeLogItem(
                    sequence_number=c.sequence_number,
                    entity_type=c.entity_type,
                    entity_id=c.entity_id,
                    operation_type=c.operation_type,
                    payload=c.payload,
                    created_at=c.created_at,
                )
            )

        next_seq = changes[-1].sequence_number if (has_more and changes) else current_seq
        return SyncPullResponse(
            current_sequence=current_seq,
            has_more=has_more,
            changes=change_items,
            next_sequence=next_seq,
        )

    # -----------------------------------------------------------------------
    # Initial Bootstrap / Snapshot (Consistent Baseline & RBAC Scoped)
    # -----------------------------------------------------------------------
    async def get_bootstrap_snapshot(
        self,
        hospital_id: int,
        device_id: str,
        user_id: int,
        user_role: str,
        offset: int = 0,
        limit: int = 100,
    ) -> SyncSnapshotResponse:
        await self._verify_active_device_access(
            device_id=device_id,
            hospital_id=hospital_id,
            user_id=user_id,
            user_role=user_role,
        )
        role_norm = self._normalize_role(user_role)
        allowed_entities = ROLE_ALLOWED_PULL_ENTITIES.get(role_norm, set())
        if not allowed_entities:
            raise PermissionError(f"Role '{user_role}' is not permitted to bootstrap offline sync data.")

        # Read sequence and snapshot entities consistently within the same transaction
        baseline_seq = await self.sync_repo.get_latest_sequence(hospital_id)
        authorized_pids = await self._resolve_user_authorized_patient_ids(
            hospital_id=hospital_id, user_id=user_id, role_norm=role_norm
        )

        records: List[SnapshotRecordItem] = []
        skip_remaining = offset
        fetch_budget = limit + 1  # fetch 1 extra to compute accurate has_more

        async def _collect_stream(stmt_factory, count_stmt, mapper):
            nonlocal skip_remaining, fetch_budget
            if fetch_budget <= 0:
                return
            from sqlalchemy import func as sa_func
            total_in_stream = (await self.db.execute(count_stmt)).scalar() or 0
            if skip_remaining >= total_in_stream:
                skip_remaining -= total_in_stream
                return
            stream_stmt = stmt_factory().offset(skip_remaining).limit(fetch_budget)
            skip_remaining = 0
            rows = (await self.db.execute(stream_stmt)).scalars().all()
            for row in rows:
                records.append(mapper(row))
                fetch_budget -= 1

        from sqlalchemy import func as sa_func

        # 1. Patients (active, non-deleted, PHI-minimized)
        if "patient" in allowed_entities and fetch_budget > 0:
            p_base = select(Patient).where(
                Patient.hospital_id == hospital_id,
                Patient.is_deleted.is_(False),
            )
            p_cnt = select(sa_func.count(Patient.id)).where(
                Patient.hospital_id == hospital_id,
                Patient.is_deleted.is_(False),
            )
            if authorized_pids is not None:
                p_filter = (Patient.id == -1) if not authorized_pids else Patient.id.in_(authorized_pids)
                p_base = p_base.where(p_filter)
                p_cnt = p_cnt.where(p_filter)
            await _collect_stream(
                lambda: p_base.order_by(Patient.id.asc()),
                p_cnt,
                lambda p: SnapshotRecordItem(
                    entity_type="patient",
                    entity_id=p.id,
                    version=p.updated_at,
                    data={
                        "id": p.id,
                        "patient_code": p.patient_code,
                        "first_name": p.first_name,
                        "last_name": p.last_name,
                        "gender": p.gender,
                        "is_provisional": p.is_provisional,
                        "registration_status": p.registration_status,
                        "status": p.status,
                    },
                ),
            )

        # 2. Appointments
        if "appointment" in allowed_entities and fetch_budget > 0:
            a_base = select(Appointment).where(Appointment.hospital_id == hospital_id)
            a_cnt = select(sa_func.count(Appointment.id)).where(Appointment.hospital_id == hospital_id)
            if authorized_pids is not None:
                a_filter = (Appointment.id == -1) if not authorized_pids else Appointment.patient_id.in_(authorized_pids)
                a_base = a_base.where(a_filter)
                a_cnt = a_cnt.where(a_filter)
            await _collect_stream(
                lambda: a_base.order_by(Appointment.id.desc()),
                a_cnt,
                lambda a: SnapshotRecordItem(
                    entity_type="appointment",
                    entity_id=a.id,
                    version=a.updated_at,
                    data={
                        "id": a.id,
                        "appointment_number": a.appointment_number,
                        "patient_id": a.patient_id,
                        "doctor_id": a.doctor_id,
                        "appointment_date": a.appointment_date.isoformat() if a.appointment_date else None,
                        "appointment_time": a.appointment_time.isoformat() if a.appointment_time else None,
                        "appointment_status": a.appointment_status,
                        "queue_status": a.queue_status,
                        "triage_level": a.triage_level,
                    },
                ),
            )

        # 3. Clinical records (Doctor / Admin only)
        if "clinical_record" in allowed_entities and fetch_budget > 0:
            cr_base = select(ClinicalRecord).where(
                ClinicalRecord.hospital_id == hospital_id,
                ClinicalRecord.is_deleted.is_(False),
            )
            cr_cnt = select(sa_func.count(ClinicalRecord.id)).where(
                ClinicalRecord.hospital_id == hospital_id,
                ClinicalRecord.is_deleted.is_(False),
            )
            if authorized_pids is not None:
                cr_filter = (ClinicalRecord.id == -1) if not authorized_pids else ClinicalRecord.patient_id.in_(authorized_pids)
                cr_base = cr_base.where(cr_filter)
                cr_cnt = cr_cnt.where(cr_filter)
            await _collect_stream(
                lambda: cr_base.order_by(ClinicalRecord.id.desc()),
                cr_cnt,
                lambda cr: SnapshotRecordItem(
                    entity_type="clinical_record",
                    entity_id=cr.id,
                    version=cr.updated_at,
                    data={
                        "id": cr.id,
                        "patient_id": cr.patient_id,
                        "doctor_id": cr.doctor_id,
                        "is_draft": cr.is_draft,
                        "is_finalized": cr.is_finalized,
                        "signed_at": cr.signed_at.isoformat() if cr.signed_at else None,
                    },
                ),
            )

        # 4. Triage assessments
        if "triage_assessment" in allowed_entities and fetch_budget > 0:
            tr_base = select(SyncTriageAssessment).where(SyncTriageAssessment.hospital_id == hospital_id)
            tr_cnt = select(sa_func.count(SyncTriageAssessment.id)).where(SyncTriageAssessment.hospital_id == hospital_id)
            if authorized_pids is not None:
                tr_filter = (SyncTriageAssessment.id == -1) if not authorized_pids else SyncTriageAssessment.patient_id.in_(authorized_pids)
                tr_base = tr_base.where(tr_filter)
                tr_cnt = tr_cnt.where(tr_filter)
            await _collect_stream(
                lambda: tr_base.order_by(SyncTriageAssessment.id.desc()),
                tr_cnt,
                lambda tr: SnapshotRecordItem(
                    entity_type="triage_assessment",
                    entity_id=tr.id,
                    version=tr.measured_at,
                    data={
                        "id": tr.id,
                        "patient_id": tr.patient_id,
                        "appointment_id": tr.appointment_id,
                        "triage_level": tr.triage_level,
                        "gcs_score": tr.gcs_score,
                        "pain_score": tr.pain_score,
                        "chief_complaint": tr.chief_complaint,
                    },
                ),
            )

        # 5. Patient vitals (tenant-scoped via Patient join)
        if "patient_vital" in allowed_entities and fetch_budget > 0:
            pv_base = (
                select(PatientVital)
                .join(Patient, PatientVital.patient_id == Patient.id)
                .where(Patient.hospital_id == hospital_id, Patient.is_deleted.is_(False))
            )
            pv_cnt = (
                select(sa_func.count(PatientVital.id))
                .join(Patient, PatientVital.patient_id == Patient.id)
                .where(Patient.hospital_id == hospital_id, Patient.is_deleted.is_(False))
            )
            if authorized_pids is not None:
                pv_filter = (PatientVital.id == -1) if not authorized_pids else PatientVital.patient_id.in_(authorized_pids)
                pv_base = pv_base.where(pv_filter)
                pv_cnt = pv_cnt.where(pv_filter)
            await _collect_stream(
                lambda: pv_base.order_by(PatientVital.id.desc()),
                pv_cnt,
                lambda pv: SnapshotRecordItem(
                    entity_type="patient_vital",
                    entity_id=pv.id,
                    version=pv.recorded_at,
                    data={
                        "id": pv.id,
                        "patient_id": pv.patient_id,
                        "nurse_id": pv.nurse_id,
                        "temperature": pv.temperature,
                        "blood_pressure": pv.blood_pressure,
                        "pulse_rate": pv.pulse_rate,
                        "oxygen_saturation": pv.oxygen_saturation,
                    },
                ),
            )

        # 6. Nurse attendance punches (self for nurse, tenant-wide for admin)
        if "nurse_attendance_punch" in allowed_entities and fetch_budget > 0:
            na_base = select(NurseAttendancePunch).where(NurseAttendancePunch.hospital_id == hospital_id)
            na_cnt = select(sa_func.count(NurseAttendancePunch.id)).where(NurseAttendancePunch.hospital_id == hospital_id)
            if role_norm == "nurse":
                n_res = await self.db.execute(
                    select(Nurse.id).where(Nurse.user_id == user_id, Nurse.hospital_id == hospital_id)
                )
                self_nurse_id = n_res.scalar_one_or_none()
                na_filter = (NurseAttendancePunch.id == -1) if self_nurse_id is None else (NurseAttendancePunch.nurse_id == self_nurse_id)
                na_base = na_base.where(na_filter)
                na_cnt = na_cnt.where(na_filter)
            await _collect_stream(
                lambda: na_base.order_by(NurseAttendancePunch.id.desc()),
                na_cnt,
                lambda np: SnapshotRecordItem(
                    entity_type="nurse_attendance_punch",
                    entity_id=np.id,
                    version=np.server_received_timestamp,
                    data={
                        "id": np.id,
                        "nurse_id": np.nurse_id,
                        "punch_type": np.punch_type,
                        "punch_timestamp": np.punch_timestamp.isoformat() if np.punch_timestamp else None,
                        "adjusted_punch_timestamp": np.adjusted_punch_timestamp.isoformat() if getattr(np, "adjusted_punch_timestamp", None) else None,
                        "regularization_status": np.regularization_status,
                    },
                ),
            )

        has_more = len(records) > limit
        page_records = records[:limit]

        return SyncSnapshotResponse(
            baseline_sequence=baseline_seq,
            hospital_id=hospital_id,
            device_id=device_id,
            offset=offset,
            limit=limit,
            has_more=has_more,
            total_returned=len(page_records),
            records=page_records,
        )

    # -----------------------------------------------------------------------
    # Conflict Inspection & Lifecycle Resolution
    # -----------------------------------------------------------------------
    @staticmethod
    def _to_conflict_response(c: SyncConflict) -> ConflictItemResponse:
        return ConflictItemResponse(
            conflict_id=c.id,
            operation_id=c.operation_id,
            device_id=c.device_id,
            conflict_type=c.conflict_type,
            entity_type=getattr(c, "entity_type", None),
            entity_id=getattr(c, "entity_id", None),
            original_server_version=getattr(c, "original_server_version", None),
            incoming_client_version=getattr(c, "incoming_client_version", None),
            client_payload=c.client_payload,
            server_state=c.server_state,
            resolution_status=c.resolution_status,
            resolution_strategy=getattr(c, "resolution_strategy", None),
            resolved_by_user_id=getattr(c, "resolved_by_user_id", None),
            resolved_at=getattr(c, "resolved_at", None),
            notes=getattr(c, "notes", None),
            created_at=c.created_at,
        )

    async def list_conflicts(
        self, hospital_id: int, limit: int = 50
    ) -> List[ConflictItemResponse]:
        conflicts = await self.sync_repo.list_unresolved_conflicts(hospital_id, limit)
        return [self._to_conflict_response(c) for c in conflicts]

    async def resolve_conflict(
        self,
        hospital_id: int,
        conflict_id: int,
        user_id: int,
        req: ConflictResolveRequest,
        user_role: Optional[str] = None,
    ) -> ConflictItemResponse:
        conflict = await self.sync_repo.get_conflict(hospital_id, conflict_id, for_update=True)
        if not conflict:
            raise ValueError(f"Conflict {conflict_id} not found in hospital {hospital_id}")

        if conflict.resolution_status in ("RESOLVED", "REJECTED", "ACCEPT_CLIENT", "KEEP_SERVER", "MERGE"):
            raise RuntimeError(
                f"Conflict {conflict_id} is already finalized with status '{conflict.resolution_status}'"
            )

        action = req.resolution_action

        # Entity & Policy Safety Checks
        if conflict.conflict_type == "IDEMPOTENCY_PAYLOAD_MISMATCH" and action in ("ACCEPT_CLIENT", "MERGE"):
            raise PermissionError(
                "Tampered or mismatched idempotency payloads cannot be accepted or merged; use KEEP_SERVER or REJECTED."
            )

        if conflict.conflict_type == "DUPLICATE_PATIENT_MATCH" and action == "MERGE":
            raise PermissionError(
                "Automatic or blind patient MERGE is prohibited. Resolve provisional duplicate explicitly after identity verification."
            )

        outbox_payload: Optional[Dict[str, Any]] = None
        target_entity_type = getattr(conflict, "entity_type", None)
        target_entity_id = getattr(conflict, "entity_id", None)

        if action == "MERGE":
            if not req.resolved_payload:
                raise PermissionError("MERGE strategy requires an explicit field-level resolved_payload.")

        # Apply domain mutation for eligible mutable entities when ACCEPT_CLIENT or MERGE
        if action in ("ACCEPT_CLIENT", "MERGE") and target_entity_type == "clinical_record" and target_entity_id:
            if user_role is not None and self._normalize_role(user_role) == "hospital admin":
                await AuditRepository(self.db).create(
                    action="sync_conflict_clinical_write_forbidden",
                    resource="sync_conflicts",
                    user_id=user_id,
                    resource_id=str(conflict_id),
                    hospital_id=hospital_id,
                )
                raise PermissionError(
                    "Hospital Admin is not authorized to modify clinical record content via conflict resolution."
                )
            cr_res = await self.db.execute(
                select(ClinicalRecord).where(
                    ClinicalRecord.id == target_entity_id,
                    ClinicalRecord.hospital_id == hospital_id,
                )
            )
            record = cr_res.scalar_one_or_none()
            if record:
                if getattr(record, "is_finalized", False) and not getattr(record, "is_draft", False):
                    raise PermissionError("Finalized clinical notes are immutable and cannot be overwritten by conflict resolution.")
                patch_src = req.resolved_payload if (action == "MERGE" and req.resolved_payload) else conflict.client_payload
                if "notes" in patch_src:
                    record.notes = patch_src["notes"]
                if "diagnosis" in patch_src:
                    record.diagnosis = patch_src["diagnosis"]
                outbox_payload = {
                    "id": record.id,
                    "patient_id": record.patient_id,
                    "notes": record.notes,
                    "diagnosis": record.diagnosis,
                    "is_draft": True,
                }

        elif action in ("ACCEPT_CLIENT", "MERGE") and target_entity_type == "appointment" and target_entity_id:
            ap_res = await self.db.execute(
                select(Appointment).where(
                    Appointment.id == target_entity_id,
                    Appointment.hospital_id == hospital_id,
                )
            )
            appt = ap_res.scalar_one_or_none()
            if appt:
                patch_src = req.resolved_payload if (action == "MERGE" and req.resolved_payload) else conflict.client_payload
                if "reason" in patch_src:
                    appt.notes = patch_src["reason"]
                outbox_payload = {
                    "id": appt.id,
                    "patient_id": appt.patient_id,
                    "notes": appt.notes,
                    "appointment_status": appt.appointment_status,
                }

        new_status = "REJECTED" if action == "REJECTED" else "RESOLVED"
        updated = await self.sync_repo.resolve_conflict(
            hospital_id=hospital_id,
            conflict_id=conflict_id,
            resolved_by_user_id=user_id,
            resolution_status=new_status,
            resolution_strategy=action,
            resolved_payload=req.resolved_payload,
            notes=req.notes,
        )
        if not updated:
            raise ValueError(f"Conflict {conflict_id} not found in hospital {hospital_id}")

        if outbox_payload and target_entity_type and target_entity_id:
            await SyncChangeCaptureService.emit_change(
                self.db,
                hospital_id=hospital_id,
                entity_type=target_entity_type,
                entity_id=target_entity_id,
                operation_type=f"CONFLICT_{action}",
                payload=outbox_payload,
            )

        await AuditRepository(self.db).create(
            action=f"sync_conflict_{action.lower()}",
            resource="sync_conflicts",
            user_id=user_id,
            resource_id=str(updated.id),
            details=req.notes,
            hospital_id=hospital_id,
        )
        await self.db.commit()
        return self._to_conflict_response(updated)

    # -----------------------------------------------------------------------
    # Nurse Attendance Regularization (Supervisory Review & Authoritative Sync)
    # -----------------------------------------------------------------------
    @staticmethod
    def _to_punch_response(punch: Any) -> NurseAttendancePunchResponse:
        return NurseAttendancePunchResponse.model_validate(punch)

    async def list_pending_attendance_punches(
        self, hospital_id: int, nurse_id: Optional[int] = None
    ) -> List[NurseAttendancePunchResponse]:
        punches = await self.sync_repo.list_pending_punches(
            hospital_id=hospital_id, nurse_id=nurse_id
        )
        return [self._to_punch_response(p) for p in punches]

    async def regularize_attendance_punch(
        self,
        hospital_id: int,
        punch_id: int,
        user_id: int,
        req: NursePunchRegularizeRequest,
    ) -> NurseAttendancePunchResponse:
        updated = await self.sync_repo.regularize_punch(
            hospital_id=hospital_id,
            punch_id=punch_id,
            user_id=user_id,
            status=req.status,
            remarks=req.remarks,
            adjusted_punch_timestamp=req.adjusted_punch_timestamp,
        )
        if not updated:
            raise ValueError(
                f"Attendance punch {punch_id} not found in hospital {hospital_id}"
            )

        # Update authoritative NurseAttendance record when approved or adjusted
        # Preserves original punch_timestamp immutably; uses adjusted_punch_timestamp when status == ADJUSTED.
        if req.status in ("APPROVED", "ADJUSTED"):
            punch_dt = (
                (updated.adjusted_punch_timestamp or req.adjusted_punch_timestamp or updated.punch_timestamp)
                if req.status == "ADJUSTED"
                else updated.punch_timestamp
            )
            att_date = punch_dt.date()
            punch_time = punch_dt.time().replace(tzinfo=None)

            att_res = await self.db.execute(
                select(NurseAttendance).where(
                    NurseAttendance.nurse_id == updated.nurse_id,
                    NurseAttendance.attendance_date == att_date,
                )
            )
            att = att_res.scalar_one_or_none()
            if not att:
                att = NurseAttendance(
                    nurse_id=updated.nurse_id,
                    attendance_date=att_date,
                    check_in_time=punch_time if updated.punch_type == "IN" else None,
                    check_out_time=punch_time if updated.punch_type == "OUT" else None,
                    status="Regularized",
                    notes=f"Regularized from offline punch #{updated.id}: {req.remarks or req.status}",
                )
                self.db.add(att)
                await self.db.flush()
            else:
                if updated.punch_type == "IN" and att.check_in_time is None:
                    att.check_in_time = punch_time
                elif updated.punch_type == "OUT":
                    att.check_out_time = punch_time
                att.status = "Regularized"
                att.notes = f"{att.notes or ''}\nRegularized punch #{updated.id} ({req.status})".strip()
                await self.db.flush()

            if getattr(att, "id", None):
                await SyncChangeCaptureService.emit_change(
                    self.db,
                    hospital_id=hospital_id,
                    entity_type="nurse_attendance",
                    entity_id=att.id,
                    operation_type="ATTENDANCE_REGULARIZED",
                    payload={
                        "id": att.id,
                        "nurse_id": att.nurse_id,
                        "attendance_date": att_date.isoformat(),
                        "status": att.status,
                        "punch_id": updated.id,
                    },
                )

        await AuditRepository(self.db).create(
            action=f"sync_attendance_regularize_{req.status.lower()}",
            resource="nurse_attendance_punches",
            user_id=user_id,
            resource_id=str(updated.id),
            details=req.remarks,
            hospital_id=hospital_id,
        )
        await self.db.commit()
        return self._to_punch_response(updated)

    # -----------------------------------------------------------------------
    # Trusted Server-Side Attachment Quarantine Verification (Internal Only)
    # -----------------------------------------------------------------------
    async def verify_quarantined_attachment(
        self,
        *,
        hospital_id: int,
        attachment_uuid: str,
        actor_user_id: Optional[int] = None,
        scanner: Optional[Callable[[Any], Any]] = None,
    ) -> Dict[str, Any]:
        """Trusted server-side verification gate for quarantined clinical attachments.

        Not exposed to untrusted clients. Enforces production mock-scanner prohibition,
        row-level locking (FOR UPDATE), idempotent approval, and fail-closed quarantine retention.
        """
        ensure_scanner_allowed_for_environment(scanner)

        attachment = await self.sync_repo.get_attachment_by_uuid(
            hospital_id, attachment_uuid, for_update=True
        )
        if not attachment:
            raise ValueError(f"Attachment {attachment_uuid} not found in hospital {hospital_id}")

        # Idempotent replay if already cleanly verified with provenance timestamp
        if (
            attachment.is_verified is True
            and getattr(attachment, "verification_status", None) == "VERIFIED_CLEAN"
            and getattr(attachment, "verified_at", None) is not None
        ):
            return {
                "attachment_uuid": attachment_uuid,
                "is_verified": True,
                "status": "ALREADY_VERIFIED",
                "verified_at": attachment.verified_at,
            }

        # Never silently re-approve a file previously flagged INFECTED
        if getattr(attachment, "verification_status", None) == "INFECTED":
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "INFECTED"}

        try:
            safe_path = resolve_and_verify_attachment_path(attachment.file_path, hospital_id)
        except ValueError as exc:
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status="PATH_REJECTED"
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_failed",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details="path_containment_failed",
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "PATH_REJECTED", "detail": str(exc)}

        if not safe_path.is_file():
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status="FILE_MISSING"
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_failed",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details="file_missing",
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "FILE_MISSING"}

        # Re-verify magic bytes & SHA-256 integrity on stored file before scanning
        hasher = hashlib.sha256()
        first_chunk = b""
        with open(safe_path, "rb") as f:
            while True:
                chunk = f.read(1024 * 1024)
                if not chunk:
                    break
                if not first_chunk:
                    first_chunk = chunk[:16]
                hasher.update(chunk)

        try:
            validate_attachment_magic_bytes(attachment.mime_type, first_chunk)
        except ValueError:
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status="MAGIC_BYTES_MISMATCH"
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_failed",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details="magic_bytes_mismatch",
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "MAGIC_BYTES_MISMATCH"}

        if hasher.hexdigest() != attachment.sha256_hash:
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status="HASH_MISMATCH"
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_failed",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details="sha256_mismatch",
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "HASH_MISMATCH"}

        scanner_fn = scanner or unavailable_malware_scanner
        try:
            outcome = scanner_fn(safe_path)
            if inspect.isawaitable(outcome):
                outcome = await outcome
        except Exception:
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status="SCANNER_ERROR"
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_retained",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details="scanner_error",
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": "SCANNER_ERROR"}

        if not getattr(outcome, "scanner_available", False) or not getattr(outcome, "clean", False):
            status_label = getattr(outcome, "status", "REJECTED")
            await self.sync_repo.set_attachment_verification(
                hospital_id, attachment_uuid, False, verification_status=status_label
            )
            await AuditRepository(self.db).create(
                action="sync_attachment_quarantine_retained",
                resource="sync_attachments",
                user_id=actor_user_id,
                resource_id=attachment_uuid,
                details=status_label,
                hospital_id=hospital_id,
            )
            await self.db.commit()
            return {"attachment_uuid": attachment_uuid, "is_verified": False, "status": status_label}

        now_verified = datetime.now(timezone.utc)
        await self.sync_repo.set_attachment_verification(
            hospital_id,
            attachment_uuid,
            True,
            verification_status="VERIFIED_CLEAN",
            verified_at=now_verified,
        )
        await AuditRepository(self.db).create(
            action="sync_attachment_verified",
            resource="sync_attachments",
            user_id=actor_user_id,
            resource_id=attachment_uuid,
            details="CLEAN",
            hospital_id=hospital_id,
        )
        await self.db.commit()
        return {
            "attachment_uuid": attachment_uuid,
            "is_verified": True,
            "status": "CLEAN",
            "verified_at": now_verified,
        }
