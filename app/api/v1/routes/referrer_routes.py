from fastapi import APIRouter, Depends, Query, status

from app.core.dependencies import (
    CurrentUser,
    DbSession,
    TenantHospitalId,
    TenantWriteHospitalId,
    require_permission,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.schemas.common_schema import APIResponse
from app.schemas.referrer_schema import ReferrerCreate, ReferrerResponse, ReferrerUpdate
from app.services.patient_service import PatientService
from app.services.referrer_service import ReferrerService
from app.utils.pagination import PaginatedResult

router = APIRouter()


@router.post("", response_model=APIResponse[ReferrerResponse], status_code=status.HTTP_201_CREATED)
async def create_referrer(
    data: ReferrerCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    referrer = await ReferrerService(db).create(data, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Referrer created", data=referrer)


@router.get("", response_model=APIResponse[PaginatedResult[ReferrerResponse]])
async def list_referrers(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, description="Search by referrer name or phone"),
    referrer_type: str | None = Query(None, alias="type", description="DOCTOR, HOSPITAL, STAFF, PATIENT, OTHER"),
    all_records: bool = Query(False, alias="all"),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("patients", "read")),
):
    result = await ReferrerService(db).list_referrers(
        page=page,
        size=size,
        search=search,
        referrer_type=referrer_type,
        all_records=all_records,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Referrers retrieved", data=result)


@router.get("/{referrer_id}", response_model=APIResponse[ReferrerResponse])
async def get_referrer(
    referrer_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("patients", "read")),
):
    referrer = await ReferrerService(db).get_by_id(
        referrer_id, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Referrer retrieved", data=referrer)


@router.put("/{referrer_id}", response_model=APIResponse[ReferrerResponse])
async def update_referrer(
    referrer_id: int,
    data: ReferrerUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "update")),
):
    referrer = await ReferrerService(db).update(
        referrer_id, data, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Referrer updated", data=referrer)


@router.get("/{referrer_id}/patients", response_model=APIResponse)
async def list_referrer_patients(
    referrer_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("patients", "read")),
):
    await ReferrerService(db).get_by_id(referrer_id, current_user=current_user, hospital_id=hospital_id)
    result = await PatientService(db).list_patients(
        page=page,
        size=size,
        referred_by_id=referrer_id,
        current_user=current_user,
    )
    return APIResponse(message="Referred patients retrieved", data=result)
