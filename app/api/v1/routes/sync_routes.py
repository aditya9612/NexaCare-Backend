"""FastAPI Router for Offline-First Synchronization Engine.
Strictly healthcare domain. Mounts under /sync.
Enforces multi-tenant isolation, RBAC, device authorization, and secure file handling.
"""
from datetime import datetime, timezone
import hashlib
import os
from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import select

from app.core.constants import UserRole
from app.core.dependencies import CurrentUser, DbSession, require_roles, resolve_tenant_id
from app.models.appointment_model import Appointment
from app.models.clinical_record_model import ClinicalRecord
from app.models.patient_model import Patient
from app.models.sync_model import SyncAttachment
from app.models.user_model import User
from app.repositories.audit_repository import AuditRepository
from app.schemas.common_schema import APIResponse
from app.schemas.sync_schema import (
    AttachmentResponse,
    ConflictItemResponse,
    ConflictResolveRequest,
    DeviceRegisterRequest,
    DeviceRegisterResponse,
    DeviceRevokeRequest,
    DeviceStatusResponse,
    NurseAttendancePunchResponse,
    NursePunchRegularizeRequest,
    SyncPullRequest,
    SyncPullResponse,
    SyncPushRequest,
    SyncPushResponse,
    SyncSnapshotResponse,
)
from app.services.sync.attachment_security import (
    generate_server_storage_path,
    resolve_and_verify_attachment_path,
    validate_attachment_magic_bytes,
    validate_attachment_mime_and_ext,
    validate_attachment_uuid,
)
from app.services.sync.change_capture import SyncChangeCaptureService
from app.services.sync.sync_engine import PATIENT_SCOPED_ENTITIES, SyncEngine

router = APIRouter()


def _extract_role_name(user: User) -> str:
    return user.role.name if getattr(user, "role", None) and getattr(user.role, "name", None) else ""


# ---------------------------------------------------------------------------
# Device Registration & Status
# ---------------------------------------------------------------------------
@router.post("/devices/register", response_model=APIResponse[DeviceRegisterResponse])
async def register_sync_device(
    data: DeviceRegisterRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, *UserRole.CLINICAL_ROLES)),
):
    """Registers or re-activates an offline device bound to the current tenant."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Hospital tenant context is required for device registration.",
        )
    engine = SyncEngine(db)
    try:
        device = await engine.register_device(
            hospital_id=hospital_id,
            user_id=current_user.id,
            req=data,
            user_role=_extract_role_name(current_user),
        )
        return APIResponse(message="Device registered successfully", data=device)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.post("/devices/revoke", response_model=APIResponse[DeviceStatusResponse])
async def revoke_sync_device(
    data: DeviceRevokeRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR)),
):
    """Revokes device sync capability."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    try:
        device = await engine.revoke_device(
            hospital_id=hospital_id,
            user_id=current_user.id,
            req=data,
            user_role=_extract_role_name(current_user),
        )
        return APIResponse(message="Device revoked successfully", data=device)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/devices/{device_id}/status", response_model=APIResponse[DeviceStatusResponse])
async def get_sync_device_status(
    device_id: str,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, *UserRole.CLINICAL_ROLES)),
):
    """Retrieves device status and last sync time."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    device = await engine.get_device_status(hospital_id=hospital_id, device_id=device_id)
    if not device:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Device not found")
    return APIResponse(message="Device status retrieved", data=device)


# ---------------------------------------------------------------------------
# Push, Pull & Bootstrap Snapshot
# ---------------------------------------------------------------------------
@router.post("/push", response_model=APIResponse[SyncPushResponse])
async def push_sync_batch(
    data: SyncPushRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, *UserRole.CLINICAL_ROLES)),
):
    """Processes a batch of offline sync operations within an isolated transaction.
    Guarantees savepoint isolation, idempotency verification, and monotonic change logging.
    """
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    try:
        response = await engine.process_push_batch(
            hospital_id=hospital_id,
            user_id=current_user.id,
            req=data,
            user_role=_extract_role_name(current_user),
        )
        return APIResponse(message="Sync batch processed", data=response)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except Exception as exc:
        from app.core.logger import logger
        logger.exception("Sync push batch failed for hospital=%s device=%s: %s", hospital_id, data.device_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to process synchronization batch.",
        )


@router.post("/pull", response_model=APIResponse[SyncPullResponse])
async def pull_sync_changes(
    data: SyncPullRequest,
    db: DbSession,
    current_user: CurrentUser,
    x_device_id: Optional[str] = Header(None, alias="X-Device-Id"),
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, *UserRole.CLINICAL_ROLES)),
):
    """Pulls incremental change logs strictly scoped to the tenant, device, and RBAC policy."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    effective_device_id = data.device_id or x_device_id
    if not effective_device_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Active device_id (in body or X-Device-Id header) is required for sync pull.",
        )

    engine = SyncEngine(db)
    try:
        response = await engine.pull_changes(
            hospital_id=hospital_id,
            req=data,
            user_id=current_user.id,
            user_role=_extract_role_name(current_user),
            device_id=effective_device_id,
        )
        return APIResponse(message="Changes retrieved", data=response)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


@router.get("/snapshot", response_model=APIResponse[SyncSnapshotResponse])
async def get_sync_bootstrap_snapshot(
    db: DbSession,
    current_user: CurrentUser,
    device_id: Optional[str] = Query(None, min_length=8, max_length=64),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    x_device_id: Optional[str] = Header(None, alias="X-Device-Id"),
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, *UserRole.CLINICAL_ROLES)),
):
    """Consistent, role-scoped, PHI-minimized initial bootstrap snapshot with baseline cursor."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    effective_device_id = device_id or x_device_id
    if not effective_device_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Active device_id (query parameter or X-Device-Id header) is required for bootstrap snapshot.",
        )

    engine = SyncEngine(db)
    try:
        snapshot = await engine.get_bootstrap_snapshot(
            hospital_id=hospital_id,
            device_id=effective_device_id,
            user_id=current_user.id,
            user_role=_extract_role_name(current_user),
            offset=offset,
            limit=limit,
        )
        return APIResponse(message="Bootstrap snapshot retrieved", data=snapshot)
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))


# ---------------------------------------------------------------------------
# Conflict Quarantine & Resolution
# ---------------------------------------------------------------------------
@router.get("/conflicts", response_model=APIResponse[List[ConflictItemResponse]])
async def list_sync_conflicts(
    db: DbSession,
    current_user: CurrentUser,
    limit: int = Query(50, ge=1, le=200),
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR)),
):
    """Lists unresolved sync conflicts for clinical or administrative review."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    conflicts = await engine.list_conflicts(hospital_id=hospital_id, limit=limit)
    return APIResponse(message="Conflicts retrieved", data=conflicts)


@router.post("/conflicts/{conflict_id}/resolve", response_model=APIResponse[ConflictItemResponse])
async def resolve_sync_conflict(
    conflict_id: int,
    data: ConflictResolveRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR)),
):
    """Resolves a quarantined sync conflict with policy & audit enforcement."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    try:
        resolved = await engine.resolve_conflict(
            hospital_id=hospital_id,
            conflict_id=conflict_id,
            user_id=current_user.id,
            req=data,
            user_role=_extract_role_name(current_user),
        )
        return APIResponse(message="Conflict resolved successfully", data=resolved)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


# ---------------------------------------------------------------------------
# Secure Attachment Upload & Download (Clinical Staff + Admin Only)
# ---------------------------------------------------------------------------
@router.post("/attachments/upload", response_model=APIResponse[AttachmentResponse])
async def upload_sync_attachment(
    db: DbSession,
    current_user: CurrentUser,
    file: UploadFile = File(...),
    attachment_uuid: str = Form(...),
    associated_entity_type: str = Form(...),
    associated_entity_uuid: Optional[str] = Form(None),
    associated_entity_id: Optional[int] = Form(None),
    device_id: str = Form(...),
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR, UserRole.NURSE)),
):
    """Uploads a clinical photo or document attachment to isolated server-generated storage."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    try:
        safe_uuid = validate_attachment_uuid(attachment_uuid)
        norm_mime, safe_filename = validate_attachment_mime_and_ext(
            file.content_type or "", file.filename or ""
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    engine = SyncEngine(db)
    role_name = _extract_role_name(current_user)
    try:
        await engine._verify_active_device_access(
            device_id=device_id,
            hospital_id=hospital_id,
            user_id=current_user.id,
            user_role=role_name,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    # Reject duplicate upload of existing UUID
    existing_att = await engine.sync_repo.get_attachment_by_uuid(hospital_id, safe_uuid)
    if existing_att:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Attachment UUID '{safe_uuid}' already exists",
        )

    # Verify associated entity belongs to this hospital before accepting attachment bytes
    assoc_type_norm = (associated_entity_type or "").strip().lower()
    if associated_entity_id is not None:
        if assoc_type_norm == "patient":
            ent_res = await db.execute(
                select(Patient.id).where(Patient.id == associated_entity_id, Patient.hospital_id == hospital_id)
            )
            if not ent_res.scalar_one_or_none():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated patient not found in tenant")
        elif assoc_type_norm == "clinical_record":
            ent_res = await db.execute(
                select(ClinicalRecord.id).where(ClinicalRecord.id == associated_entity_id, ClinicalRecord.hospital_id == hospital_id)
            )
            if not ent_res.scalar_one_or_none():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated clinical record not found in tenant")
        elif assoc_type_norm == "appointment":
            ent_res = await db.execute(
                select(Appointment.id).where(Appointment.id == associated_entity_id, Appointment.hospital_id == hospital_id)
            )
            if not ent_res.scalar_one_or_none():
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Associated appointment not found in tenant")

    # Server-generated storage path (never derived from client UUID or raw filename)
    _, ext = os.path.splitext(safe_filename.lower())
    try:
        stored_rel_path, full_path = generate_server_storage_path(hospital_id=hospital_id, ext=ext)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    # Stream in bounded 1 MiB chunks up to 20 MB, validating magic bytes & SHA-256 incrementally
    max_bytes = 20 * 1024 * 1024
    chunk_size = 1024 * 1024
    hasher = hashlib.sha256()
    file_size = 0
    header_checked = False
    full_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(full_path, "wb") as f:
            while True:
                chunk = await file.read(chunk_size)
                if not chunk:
                    break
                if not header_checked:
                    validate_attachment_magic_bytes(norm_mime, chunk[:16])
                    header_checked = True
                file_size += len(chunk)
                if file_size > max_bytes:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="File exceeds 20MB limit",
                    )
                hasher.update(chunk)
                f.write(chunk)
        if file_size == 0:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Empty attachment file")
    except HTTPException:
        if full_path.exists():
            full_path.unlink(missing_ok=True)
        raise
    except ValueError as exc:
        if full_path.exists():
            full_path.unlink(missing_ok=True)
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    sha256_hash = hasher.hexdigest()

    now_utc = datetime.now(timezone.utc)
    attachment = SyncAttachment(
        hospital_id=hospital_id,
        attachment_uuid=safe_uuid,
        file_name=safe_filename,
        file_path=stored_rel_path,
        file_size_bytes=file_size,
        mime_type=norm_mime,
        sha256_hash=sha256_hash,
        uploaded_by_user_id=current_user.id,
        device_id=device_id,
        associated_entity_type=associated_entity_type,
        associated_entity_id=associated_entity_id,
        is_verified=False,
        verification_status="PENDING_SCAN",
        verified_at=None,
        created_at=now_utc,
    )
    try:
        await engine.sync_repo.create_attachment(attachment)
        await AuditRepository(db).create(
            action="sync_attachment_upload_quarantined",
            resource="sync_attachments",
            user_id=current_user.id,
            resource_id=safe_uuid,
            hospital_id=hospital_id,
        )
        await db.commit()
    except Exception:
        if full_path.exists():
            full_path.unlink(missing_ok=True)
        raise

    # Best-effort non-blocking enqueue for background malware scan only when clamd is configured
    # (remains strictly quarantined until verified clean regardless).
    if (os.getenv("CLAMD_HOST") or "").strip():
        try:
            from app.tasks.sync_attachment_tasks import scan_quarantined_sync_attachment
            scan_quarantined_sync_attachment.delay(
                hospital_id=hospital_id,
                attachment_uuid=safe_uuid,
                actor_user_id=current_user.id,
            )
        except Exception:
            pass

    return APIResponse(
        message="Attachment uploaded and quarantined pending server verification",
        data=AttachmentResponse(
            attachment_uuid=attachment.attachment_uuid,
            file_name=attachment.file_name,
            file_size_bytes=attachment.file_size_bytes,
            mime_type=attachment.mime_type,
            sha256_hash=attachment.sha256_hash,
            is_verified=False,
            verification_status="PENDING_SCAN",
            created_at=attachment.created_at or now_utc,
        ),
    )


@router.get("/attachments/{attachment_uuid}")
async def download_sync_attachment(
    attachment_uuid: str,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR, UserRole.NURSE)),
):
    """Authenticated download of clinical attachment enforcing tenant, patient, and path containment."""
    try:
        safe_uuid = validate_attachment_uuid(attachment_uuid)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    engine = SyncEngine(db)
    attachment = await engine.sync_repo.get_attachment_by_uuid(hospital_id, safe_uuid)
    if not attachment:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment not found")

    if (
        attachment.is_verified is not True
        or getattr(attachment, "verification_status", None) != "VERIFIED_CLEAN"
        or getattr(attachment, "verified_at", None) is None
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Attachment is pending trusted malware/security verification or quarantined.",
        )

    # Record-level authorization check for clinical roles (Nurse/Doctor)
    role_norm = engine._normalize_role(_extract_role_name(current_user))
    if role_norm in ("doctor", "nurse"):
        authorized_pids = await engine._resolve_user_authorized_patient_ids(
            hospital_id=hospital_id, user_id=current_user.id, role_norm=role_norm
        )
        assoc_type = (attachment.associated_entity_type or "").lower()
        target_patient_id: Optional[int] = None
        if assoc_type == "patient" and attachment.associated_entity_id is not None:
            target_patient_id = attachment.associated_entity_id
        elif assoc_type == "clinical_record" and attachment.associated_entity_id is not None:
            cr_res = await db.execute(
                select(ClinicalRecord.patient_id).where(
                    ClinicalRecord.id == attachment.associated_entity_id,
                    ClinicalRecord.hospital_id == hospital_id,
                )
            )
            target_patient_id = cr_res.scalar_one_or_none()
        elif assoc_type == "appointment" and attachment.associated_entity_id is not None:
            ap_res = await db.execute(
                select(Appointment.patient_id).where(
                    Appointment.id == attachment.associated_entity_id,
                    Appointment.hospital_id == hospital_id,
                )
            )
            target_patient_id = ap_res.scalar_one_or_none()

        if target_patient_id is not None:
            if authorized_pids is not None and target_patient_id not in authorized_pids:
                if attachment.uploaded_by_user_id != current_user.id:
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Access denied: Patient is not assigned to you.",
                    )
        else:
            # Fail closed for unlinked attachments: only uploader (or admin, checked above) may download
            if attachment.uploaded_by_user_id != current_user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Access denied: Unlinked attachment may only be accessed by its uploader or administrator.",
                )

    try:
        safe_path = resolve_and_verify_attachment_path(attachment.file_path, hospital_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))

    if not safe_path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Attachment file missing")

    return FileResponse(
        path=str(safe_path),
        filename=attachment.file_name,
        media_type=attachment.mime_type,
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ---------------------------------------------------------------------------
# Provisional Patient Formal Verification
# ---------------------------------------------------------------------------
@router.post("/patients/{patient_id}/verify-provisional")
async def verify_provisional_patient(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES, UserRole.DOCTOR)),
):
    """Front desk / physician supervisory verification of provisional patient identity.
    Lifts provisional lockouts, enabling billing, lab, pharmacy, and discharge workflows.
    """
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")

    p_res = await db.execute(
        select(Patient).where(Patient.id == patient_id, Patient.hospital_id == hospital_id)
    )
    patient = p_res.scalar_one_or_none()
    if not patient:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Patient not found")

    patient.is_provisional = False
    patient.registration_status = "FINALIZED"
    await db.flush()

    await SyncChangeCaptureService.emit_change(
        db,
        hospital_id=hospital_id,
        entity_type="patient",
        entity_id=patient.id,
        operation_type="PROVISIONAL_VERIFIED",
        payload={
            "id": patient.id,
            "patient_code": patient.patient_code,
            "is_provisional": False,
            "registration_status": "FINALIZED",
        },
    )
    await AuditRepository(db).create(
        action="verify_provisional_patient",
        resource="patients",
        user_id=current_user.id,
        resource_id=str(patient.id),
        hospital_id=hospital_id,
    )
    await db.commit()

    return APIResponse(
        message="Patient identity formally verified. Downstream clinical and financial lockouts lifted.",
        data={
            "patient_id": patient.id,
            "patient_code": patient.patient_code,
            "is_provisional": False,
            "registration_status": "FINALIZED",
        },
    )


# ---------------------------------------------------------------------------
# Nurse Attendance Regularization (Supervisory Review)
# ---------------------------------------------------------------------------
@router.get("/attendance/pending", response_model=APIResponse[List[NurseAttendancePunchResponse]])
async def list_pending_attendance_punches(
    db: DbSession,
    current_user: CurrentUser,
    nurse_id: Optional[int] = Query(None, gt=0),
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES)),
):
    """Lists offline nurse attendance punches awaiting supervisory regularization."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    punches = await engine.list_pending_attendance_punches(
        hospital_id=hospital_id, nurse_id=nurse_id
    )
    return APIResponse(message="Pending attendance punches retrieved", data=punches)


@router.post(
    "/attendance/{punch_id}/regularize",
    response_model=APIResponse[NurseAttendancePunchResponse],
)
async def regularize_attendance_punch(
    punch_id: int,
    data: NursePunchRegularizeRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(*UserRole.ADMIN_ROLES)),
):
    """Approves, rejects, or adjusts an offline nurse attendance punch."""
    hospital_id = resolve_tenant_id(current_user)
    if not hospital_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Tenant context required")
    engine = SyncEngine(db)
    try:
        updated = await engine.regularize_attendance_punch(
            hospital_id=hospital_id,
            punch_id=punch_id,
            user_id=current_user.id,
            req=data,
        )
        return APIResponse(message="Attendance punch regularized successfully", data=updated)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
