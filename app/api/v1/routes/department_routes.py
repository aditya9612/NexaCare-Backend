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
from app.schemas.department_schema import DepartmentCreate, DepartmentUpdate, DepartmentResponse
from app.schemas.common_schema import APIResponse, MessageResponse
from app.services.department_service import DepartmentService
from app.utils.pagination import PaginatedResult

router = APIRouter()

@router.post("", response_model=APIResponse[DepartmentResponse], status_code=status.HTTP_201_CREATED)
async def create_department(
    data: DepartmentCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("departments", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    department = await DepartmentService(db).create(data, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Department created successfully", data=department)

@router.get("", response_model=APIResponse[PaginatedResult[DepartmentResponse]])
async def list_departments(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1, description="Page number"),
    size: int = Query(20, ge=1, le=100, description="Page size"),
    search: str | None = Query(None, description="Search term for department name or code"),
    all_records: bool = Query(False, alias="all", description="Retrieve all department records without pagination"),
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("departments", "read")),
):
    result = await DepartmentService(db).list_departments(
        page=page,
        size=size,
        search=search,
        all_records=all_records,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Departments retrieved", data=result)

@router.get("/{department_id}", response_model=APIResponse[DepartmentResponse])
async def get_department(
    department_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantHospitalId = None,
    _: User = Depends(require_permission("departments", "read")),
):
    department = await DepartmentService(db).get_by_id(
        department_id, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Department retrieved", data=department)

@router.put("/{department_id}", response_model=APIResponse[DepartmentResponse])
async def update_department(
    department_id: int,
    data: DepartmentUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("departments", "update")),
):
    department = await DepartmentService(db).update(
        department_id, data, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Department updated successfully", data=department)

@router.delete("/{department_id}", response_model=APIResponse[MessageResponse])
async def delete_department(
    department_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("departments", "delete")),
):
    await DepartmentService(db).delete(
        department_id, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Department deleted successfully", data=MessageResponse(message="Department deleted"))

