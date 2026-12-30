from fastapi import APIRouter, Depends, Query

from app.core.constants import UserRole
from app.core.dependencies import (
    CurrentUser,
    DbSession,
    TenantWriteHospitalId,
    require_permission,
    require_roles,
    resolve_tenant_id,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.schemas.common_schema import APIResponse, MessageResponse
from app.schemas.clinical_record_schema import (
    ClinicalRecordCreate,
    ClinicalRecordUpdate,
    ClinicalRecordResponse,
)
from app.services.clinical_record_service import ClinicalRecordService
from app.utils.pagination import PaginatedResult

router = APIRouter()


@router.post("", response_model=APIResponse[ClinicalRecordResponse], status_code=201)
async def create_clinical_record(
    data: ClinicalRecordCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_roles(UserRole.DOCTOR, *UserRole.ADMIN_ROLES)),
    __: User = Depends(require_permission("clinical_records", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    record = await ClinicalRecordService(db).create_record(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Record created successfully", data=record)


@router.get("", response_model=APIResponse[PaginatedResult[ClinicalRecordResponse]])
async def list_clinical_records(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    patient_id: int | None = Query(None),
    doctor_id: int | None = Query(None),
    appointment_id: int | None = Query(None),
    _: User = Depends(require_permission("patients", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await ClinicalRecordService(db).list_records(
        page=page, size=size, patient_id=patient_id, doctor_id=doctor_id, appointment_id=appointment_id,
        hospital_id=hospital_id, current_user=current_user,
    )
    return APIResponse(message="Records fetched successfully", data=result)


@router.get("/{record_id}", response_model=APIResponse[ClinicalRecordResponse])
async def get_clinical_record(
    record_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    record = await ClinicalRecordService(db).get_record(record_id, hospital_id=hospital_id, current_user=current_user)
    return APIResponse(message="Record fetched successfully", data=record)


@router.put("/{record_id}", response_model=APIResponse[ClinicalRecordResponse])
async def update_clinical_record(
    record_id: int,
    data: ClinicalRecordUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_roles(UserRole.DOCTOR, *UserRole.ADMIN_ROLES)),
    __: User = Depends(require_permission("clinical_records", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    record = await ClinicalRecordService(db).update_record(record_id, data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Record updated successfully", data=record)


@router.delete("/{record_id}", response_model=APIResponse[MessageResponse])
async def delete_clinical_record(
    record_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_roles(UserRole.DOCTOR, *UserRole.ADMIN_ROLES)),
    __: User = Depends(require_permission("clinical_records", "delete")),
):
    await ClinicalRecordService(db).delete_record(record_id, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Record deleted successfully", data=MessageResponse(message="Soft deleted"))


@router.post("/{record_id}/sign-off", response_model=APIResponse[ClinicalRecordResponse])
async def sign_off_clinical_record(
    record_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.DOCTOR, allow_admin=False)),
):
    """Physician online legal sign-off for draft clinical records created offline.
    Strictly restricted to authenticated physicians (no administrator impersonation).
    """
    record = await ClinicalRecordService(db).sign_off_record(record_id, current_user.id, current_user=current_user)
    return APIResponse(message="Clinical record successfully signed off and finalized", data=record)

