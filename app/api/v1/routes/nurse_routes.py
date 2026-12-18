from datetime import date
from typing import List, Optional, Union

from fastapi import APIRouter, Depends, Query, Header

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
from app.schemas.patient_schema import PatientResponse
from app.schemas.nurse_schema import (
    NurseAssignedPatientProfileResponse,
    NurseAssignedPatientStatusResponse,
    NurseAttendanceCreate,
    NurseAttendanceResponse,
    NurseCreate,
    NurseHandoverActionRequest,
    NurseHandoverHistoryResponse,
    NurseHandoverNoteCreate,
    NurseHandoverNoteResponse,
    NurseHandoverNoteUpdate,
    NurseNotificationResponse,
    NurseResponse,
    NurseDetailResponse,
    NurseShiftCreate,
    NurseShiftDetailsResponse,
    NurseShiftResponse,
    NurseShiftUpdate,
    NurseUpdate,
    PatientVitalCreate,
    PatientVitalResponse,
    PatientVitalUpdate,
    NurseTaskResponse,
    NurseTaskCreateResponse,
    NurseTaskStatusUpdate,
    NursePatientLabTestResponse,
    NursePrescriptionCreate,
    NursePrescriptionResponse,
    NurseMedicationLogCreate,
    NurseMedicationLogUpdate,
    NurseMedicationLogResponse,
    NurseMedicationLogDetailResponse,
    NurseMedicationLogsWithSummaryResponse,
    NurseMedicationLogCancelRequest,
    NurseDashboardResponse,
    NurseTaskCreate,
    NursePatientAssignmentCreate,
    NursePatientAssignmentResponse,
    NurseTaskListWithCountsResponse,
)
from app.services.nurse_service import NurseService
from app.services.nurse_communication_service import NurseCommunicationService
from app.schemas.nurse_communication_schema import (
    PatientUpdateCreate,
    PatientUpdateUpdate,
    PatientUpdateResponse,
    EmergencyAlertCreate,
    EmergencyAlertUpdate,
    EmergencyAlertResponse,
    EmergencyAlertListResponse,
)
from typing import List, Optional
from app.utils.pagination import PaginatedResult

router = APIRouter()
singular_router = APIRouter()


@router.post("", response_model=APIResponse[NurseResponse], status_code=201)
async def create_nurse(
    data: NurseCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("nurses", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    nurse = await NurseService(db).create(data, current_user.id, hospital_id=hospital_id)
    return APIResponse(message="Nurse created", data=nurse)


@router.get("", response_model=APIResponse[PaginatedResult[NurseDetailResponse]])
async def list_nurses(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    department_id: int | None = None,
    shift: str | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).list_nurses(
        page=page,
        size=size,
        department_id=department_id,
        shift=shift,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Nurses retrieved", data=result)


@router.get("/search", response_model=APIResponse[PaginatedResult[NurseDetailResponse]])
async def search_nurses(
    db: DbSession,
    current_user: CurrentUser,
    search_query: str = Query(..., description="Search by nurse code, license, shift or department name"),
    page: int = 1,
    size: int = 20,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).search(search_query, page=page, size=size, hospital_id=hospital_id)
    return APIResponse(message="Search results", data=result)


@router.get("/dashboard", response_model=APIResponse[NurseDashboardResponse])
@singular_router.get("/dashboard", response_model=APIResponse[NurseDashboardResponse], include_in_schema=False)
async def get_nurse_dashboard(
    db: DbSession,
    current_user: CurrentUser,
    nurse_id: int | None = Query(None, description="Nurse ID to fetch dashboard for (required for non-nurse users, defaults to nurse associated with logged-in user)"),
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).get_dashboard_overview(
        current_user,
        nurse_id=nurse_id,
        hospital_id=target_hospital_id,
    )
    return APIResponse(message="Nurse dashboard summary retrieved", data=result)


@router.get("/{nurse_id}/dashboard", response_model=APIResponse[NurseDashboardResponse])
@singular_router.get("/{nurse_id}/dashboard", response_model=APIResponse[NurseDashboardResponse], include_in_schema=False)
async def get_nurse_dashboard_by_id(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).get_dashboard_overview(
        current_user,
        nurse_id=nurse_id,
        hospital_id=target_hospital_id,
    )
    return APIResponse(message="Nurse dashboard summary retrieved", data=result)


@router.get("/medication-schedules", response_model=APIResponse[list])
async def list_medication_schedules(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    schedules = await NurseService(db).list_medication_schedules(hospital_id=hospital_id)
    return APIResponse(message="Medication schedules retrieved successfully", data=schedules)


@router.get("/prescriptions", response_model=APIResponse[list])
async def list_prescriptions(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: int | None = None,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    prescriptions = await NurseService(db).list_prescriptions(patient_id=patient_id, hospital_id=hospital_id)
    return APIResponse(message="Prescriptions retrieved successfully", data=prescriptions)


@router.post("/prescriptions", response_model=APIResponse[list])
async def create_prescription(
    data: NursePrescriptionCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    prescriptions = await NurseService(db).create_prescription(data, current_user.id)
    return APIResponse(message="Prescription created successfully", data=prescriptions)


@router.delete("/prescriptions/{prescription_id}", response_model=APIResponse[MessageResponse])
async def delete_prescription(
    prescription_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "delete")),
):
    await NurseService(db).delete_prescription(prescription_id, current_user.id)
    return APIResponse(message="Prescription deleted successfully", data=MessageResponse(message="Deleted successfully"))


@router.post(
    "/prescriptions/{prescription_id}/logs",
    response_model=APIResponse[NurseMedicationLogResponse],
)
async def log_medication(
    prescription_id: int,
    data: NurseMedicationLogCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    log = await NurseService(db).log_medication(prescription_id, data, current_user.id)
    return APIResponse(message="Medication logged successfully", data=log)


@router.delete("/prescriptions/{prescription_id}/logs/{log_id}", response_model=APIResponse[MessageResponse])
@singular_router.delete("/prescriptions/{prescription_id}/logs/{log_id}", response_model=APIResponse[MessageResponse], include_in_schema=False)
async def delete_medication_log(
    prescription_id: int,
    log_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "delete")),
):
    await NurseService(db).delete_medication_log(prescription_id, log_id, current_user.id)
    return APIResponse(message="Medication log deleted successfully", data=MessageResponse(message="Deleted successfully"))


@router.put(
    "/prescriptions/{prescription_id}/logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    summary="Update Medication Log for Prescription",
)
@singular_router.put(
    "/prescriptions/{prescription_id}/logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    include_in_schema=False,
)
async def update_medication_log(
    prescription_id: int,
    log_id: int,
    data: NurseMedicationLogUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    log = await NurseService(db).update_medication_log(
        log_id=log_id,
        data=data,
        user_id=current_user.id,
        prescription_id=prescription_id,
    )
    return APIResponse(message="Medication log updated successfully", data=log)


@router.get(
    "/prescriptions/{prescription_id}/logs",
    response_model=APIResponse[Union[NurseMedicationLogsWithSummaryResponse, List[NurseMedicationLogDetailResponse]]],
    summary="List Medication Logs for Prescription",
)
@singular_router.get(
    "/prescriptions/{prescription_id}/logs",
    response_model=APIResponse[Union[NurseMedicationLogsWithSummaryResponse, List[NurseMedicationLogDetailResponse]]],
    include_in_schema=False,
)
async def list_medication_logs(
    prescription_id: int,
    db: DbSession,
    current_user: CurrentUser,
    status: Optional[str] = Query(None, description="Filter by status (e.g. Administered, Missed, Pending, Cancelled)"),
    search: Optional[str] = Query(None, description="Search logs by medicine name, slot, notes, or nurse name"),
    include_summary: bool = Query(False, description="Whether to include summary counts"),
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    data = await NurseService(db).list_medication_logs(
        prescription_id=prescription_id,
        status=status,
        search=search,
        hospital_id=hospital_id,
        include_summary=include_summary,
    )
    return APIResponse(message="Medication logs retrieved successfully", data=data)


@router.get(
    "/prescriptions/{prescription_id}/logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    summary="Get Medication Log Details",
)
@singular_router.get(
    "/prescriptions/{prescription_id}/logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    include_in_schema=False,
)
async def get_medication_log(
    prescription_id: int,
    log_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    log = await NurseService(db).get_medication_log(log_id=log_id, prescription_id=prescription_id)
    return APIResponse(message="Medication log retrieved successfully", data=log)


@router.get(
    "/medication-logs",
    response_model=APIResponse[NurseMedicationLogsWithSummaryResponse],
    summary="List All Medication Logs",
)
@singular_router.get(
    "/medication-logs",
    response_model=APIResponse[NurseMedicationLogsWithSummaryResponse],
    include_in_schema=False,
)
async def list_all_medication_logs(
    db: DbSession,
    current_user: CurrentUser,
    prescription_id: Optional[int] = Query(None, description="Filter by Prescription ID"),
    patient_id: Optional[int] = Query(None, description="Filter by Patient ID"),
    nurse_id: Optional[int] = Query(None, description="Filter by Nurse ID"),
    status: Optional[str] = Query(None, description="Filter by Status (e.g. Administered, Missed, Deleted)"),
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user, x_hospital_id)
    logs = await NurseService(db).list_medication_logs(
        prescription_id=prescription_id,
        patient_id=patient_id,
        nurse_id=nurse_id,
        status=status,
        hospital_id=hospital_id,
        include_summary=True,
    )
    return APIResponse(message="Medication logs retrieved successfully", data=logs)


@router.get(
    "/medication-logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    summary="Get Medication Log by ID",
)
@singular_router.get(
    "/medication-logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    include_in_schema=False,
)
async def get_medication_log_by_id(
    log_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    log = await NurseService(db).get_medication_log(log_id=log_id)
    return APIResponse(message="Medication log retrieved successfully", data=log)


@router.put(
    "/medication-logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    summary="Update Medication Log by ID",
)
@singular_router.put(
    "/medication-logs/{log_id}",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    include_in_schema=False,
)
async def update_medication_log_by_id(
    log_id: int,
    data: NurseMedicationLogUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    log = await NurseService(db).update_medication_log(
        log_id=log_id,
        data=data,
        user_id=current_user.id,
    )
    return APIResponse(message="Medication log updated successfully", data=log)


@router.post(
    "/prescriptions/{prescription_id}/logs/{log_id}/cancel",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    summary="Cancel Medication Log",
)
@singular_router.post(
    "/prescriptions/{prescription_id}/logs/{log_id}/cancel",
    response_model=APIResponse[NurseMedicationLogDetailResponse],
    include_in_schema=False,
)
async def cancel_medication_log(
    prescription_id: int,
    log_id: int,
    data: NurseMedicationLogCancelRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    log = await NurseService(db).cancel_medication_log(
        log_id=log_id,
        cancellation_reason=data.cancellation_reason,
        user_id=current_user.id,
        prescription_id=prescription_id,
    )
    return APIResponse(message="Medication log cancelled successfully", data=log)


@router.get(
    "/tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    summary="Get Nurse Daily Tasks",
)
@singular_router.get(
    "/tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    include_in_schema=False,
)
async def get_nurse_daily_tasks(
    db: DbSession,
    current_user: CurrentUser,
    nurse_id: int | None = Query(None, description="Nurse ID to fetch tasks for (required for non-nurse users, defaults to logged-in nurse)"),
    date: date | None = Query(None, description="Filter daily tasks by date (YYYY-MM-DD). Defaults to today (IST)."),
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    status: str | None = None,
    priority: str | None = None,
    sort_by: str = "priority",
    sort_order: str = "desc",
    search: str | None = Query(None, description="Search daily tasks by title, description or patient"),
    staff_schedule_id: int | None = Query(None, gt=0, description="Filter by Staff Duty Schedule ID"),
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).list_daily_tasks(
        current_user=current_user,
        nurse_id=nurse_id,
        task_date=date,
        page=page,
        size=size,
        patient_id=patient_id,
        status=status,
        priority=priority,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=target_hospital_id,
        search=search,
        staff_schedule_id=staff_schedule_id,
    )
    return APIResponse(message="Daily nursing tasks retrieved", data=result)


@router.get(
    "/all-tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    summary="List All Assigned Tasks",
)
@singular_router.get(
    "/all-tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    include_in_schema=False,
)
async def get_all_nurse_tasks(
    db: DbSession,
    current_user: CurrentUser,
    nurse_id: int | None = Query(
        None,
        description="Optional Nurse ID to filter tasks for (defaults to logged-in nurse, or all nurses in hospital for Doctor/Admin)",
    ),
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    status: str | None = Query(None, description="Filter by status (e.g. Pending, Completed, Delayed)"),
    priority: str | None = Query(None, description="Filter by priority (e.g. Low, Medium, High, Urgent)"),
    sort_by: str = "due_date",
    sort_order: str = "desc",
    search: str | None = Query(None, description="Search tasks by title, description or patient"),
    staff_schedule_id: int | None = Query(None, gt=0, description="Filter by Staff Duty Schedule ID"),
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_roles(UserRole.DOCTOR, UserRole.HOSPITAL_ADMIN, UserRole.NURSE, UserRole.SUPER_ADMIN)),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).list_all_tasks(
        current_user=current_user,
        nurse_id=nurse_id,
        page=page,
        size=size,
        patient_id=patient_id,
        status=status,
        priority=priority,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=target_hospital_id,
        search=search,
        staff_schedule_id=staff_schedule_id,
    )
    return APIResponse(message="All nursing tasks retrieved successfully", data=result)


@router.get("/{nurse_id}", response_model=APIResponse[NurseDetailResponse])
async def get_nurse(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    nurse = await NurseService(db).get_by_id(nurse_id, hospital_id=hospital_id)
    return APIResponse(message="Nurse retrieved", data=nurse)


@router.put("/{nurse_id}", response_model=APIResponse[NurseDetailResponse])
async def update_nurse(
    nurse_id: int,
    data: NurseUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("nurses", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    nurse = await NurseService(db).update(nurse_id, data, current_user.id, hospital_id=hospital_id)
    return APIResponse(message="Nurse updated", data=nurse)


@router.delete("/{nurse_id}", response_model=APIResponse[MessageResponse])
async def delete_nurse(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("nurses", "delete")),
):
    await NurseService(db).delete(nurse_id, current_user.id, hospital_id=hospital_id)
    return APIResponse(message="Nurse deleted", data=MessageResponse(message="Deleted successfully"))


@router.get(
    "/{nurse_id}/tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    summary="Get Nurse Daily Tasks by ID",
)
@singular_router.get(
    "/{nurse_id}/tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    include_in_schema=False,
)
async def list_nurse_daily_tasks(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    date: date | None = Query(None, description="Filter daily tasks by date (YYYY-MM-DD). Defaults to today (IST)."),
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    status: str | None = None,
    priority: str | None = None,
    sort_by: str = "priority",
    sort_order: str = "desc",
    search: str | None = Query(None, description="Search daily tasks by title, description or patient"),
    staff_schedule_id: int | None = Query(None, gt=0, description="Filter by Staff Duty Schedule ID"),
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).list_daily_tasks(
        current_user=current_user,
        nurse_id=nurse_id,
        task_date=date,
        page=page,
        size=size,
        patient_id=patient_id,
        status=status,
        priority=priority,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=target_hospital_id,
        search=search,
        staff_schedule_id=staff_schedule_id,
    )
    return APIResponse(message="Daily nursing tasks retrieved", data=result)


@router.get(
    "/{nurse_id}/all-tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    summary="List of All Assigned Tasks for Nurse",
)
@singular_router.get(
    "/{nurse_id}/all-tasks",
    response_model=APIResponse[NurseTaskListWithCountsResponse],
    include_in_schema=False,
)
async def list_nurse_all_tasks(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    status: str | None = Query(None, description="Filter by status (e.g. Pending, Completed, Delayed)"),
    priority: str | None = Query(None, description="Filter by priority (e.g. Low, Medium, High, Urgent)"),
    sort_by: str = "due_date",
    sort_order: str = "desc",
    search: str | None = Query(None, description="Search tasks by title, description or patient"),
    staff_schedule_id: int | None = Query(None, gt=0, description="Filter by Staff Duty Schedule ID"),
    hospital_id: int | None = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    if role_name != UserRole.SUPER_ADMIN:
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    result = await NurseService(db).list_all_tasks(
        current_user=current_user,
        nurse_id=nurse_id,
        page=page,
        size=size,
        patient_id=patient_id,
        status=status,
        priority=priority,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=target_hospital_id,
        search=search,
        staff_schedule_id=staff_schedule_id,
    )
    return APIResponse(message="All nursing tasks retrieved successfully", data=result)


@router.post(
    "/{nurse_id}/tasks",
    response_model=APIResponse[NurseTaskCreateResponse],
    status_code=201,
)
async def create_nurse_task(
    nurse_id: int,
    data: NurseTaskCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    hospital_id = resolve_tenant_id(current_user)
    task = await NurseService(db).create_task(
        nurse_id=nurse_id, data=data, user_id=current_user.id, hospital_id=hospital_id
    )
    return APIResponse(message="Nurse task created successfully", data=task)


@router.post(
    "/{nurse_id}/assignments",
    response_model=APIResponse[NursePatientAssignmentResponse],
    status_code=201,
)
async def assign_patient_to_nurse(
    nurse_id: int,
    data: NursePatientAssignmentCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    assignment = await NurseService(db).assign_patient(
        nurse_id=nurse_id, data=data, user_id=current_user.id
    )
    return APIResponse(message="Patient assigned to nurse successfully", data=assignment)


@router.get(
    "/{nurse_id}/tasks/{task_id}",
    response_model=APIResponse[NurseTaskResponse],
    summary="Get Nurse Task",
)
@singular_router.get(
    "/{nurse_id}/tasks/{task_id}",
    response_model=APIResponse[NurseTaskResponse],
    include_in_schema=False,
)
async def get_nurse_task(
    nurse_id: int,
    task_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    task = await NurseService(db).get_task(
        nurse_id=nurse_id, task_id=task_id, current_user=current_user, hospital_id=hospital_id
    )
    return APIResponse(message="Nurse task retrieved successfully", data=task)


@router.put(
    "/{nurse_id}/tasks/{task_id}/status",
    response_model=APIResponse[NurseTaskResponse],
)
async def update_nurse_task_status(
    nurse_id: int,
    task_id: int,
    data: NurseTaskStatusUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    hospital_id = resolve_tenant_id(current_user)
    task = await NurseService(db).update_task_status(
        nurse_id, task_id, data, current_user.id, hospital_id=hospital_id
    )
    return APIResponse(message="Task status updated", data=task)


@router.delete(
    "/{nurse_id}/tasks/{task_id}",
    response_model=APIResponse[MessageResponse],
)
async def delete_nurse_task(
    nurse_id: int,
    task_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "delete")),
):
    hospital_id = resolve_tenant_id(current_user)
    await NurseService(db).delete_task(
        nurse_id=nurse_id, task_id=task_id, user_id=current_user.id, hospital_id=hospital_id
    )
    return APIResponse(
        message="Nurse task deleted successfully",
        data=MessageResponse(message="Deleted successfully"),
    )



@router.get(
    "/{nurse_id}/patients/status",
    response_model=APIResponse[PaginatedResult[NurseAssignedPatientStatusResponse]],
)
async def list_nurse_patient_statuses(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    assignment_status: str | None = None,
    patient_status: str | None = None,
    sort_by: str = "updated_at",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    result = await NurseService(db).list_assigned_patient_statuses(
        nurse_id=nurse_id,
        page=page,
        size=size,
        assignment_status=assignment_status,
        patient_status=patient_status,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(message="Assigned patient statuses retrieved", data=result)


@router.get(
    "/{nurse_id}/patients",
    response_model=APIResponse[PaginatedResult[PatientResponse]],
)
async def list_nurse_patients(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    gender: str | None = Query(None, description="Filter by gender (e.g. Male, Female, Other)"),
    blood_group: str | None = Query(None, description="Filter by blood group (e.g. A+, O+, B-, etc.)"),
    sort_by: str = "created_at",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    result = await NurseService(db).list_assigned_patients(
        nurse_id=nurse_id,
        page=page,
        size=size,
        status=status,
        gender=gender,
        blood_group=blood_group,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(message="Assigned patients retrieved", data=result)


@router.get(
    "/{nurse_id}/patients/{patient_id}/profile",
    response_model=APIResponse[NurseAssignedPatientProfileResponse],
)
async def get_nurse_patient_profile(
    nurse_id: int,
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    profile = await NurseService(db).get_assigned_patient_profile(nurse_id, patient_id)
    return APIResponse(message="Patient profile retrieved", data=profile)


@router.post(
    "/{nurse_id}/patients/{patient_id}/vitals",
    response_model=APIResponse[PatientVitalResponse],
    status_code=201,
)
async def record_patient_vitals(
    nurse_id: int,
    patient_id: int,
    data: PatientVitalCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    hospital_id = resolve_tenant_id(current_user)
    vital = await NurseService(db).record_patient_vitals(
        nurse_id, patient_id, data, current_user.id, hospital_id=hospital_id, current_user=current_user
    )
    return APIResponse(message="Patient vitals recorded", data=vital)


@router.get(
    "/patients/{patient_id}/vitals",
    response_model=APIResponse[PaginatedResult[PatientVitalResponse]],
)
async def list_patient_vitals(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, description="Search vitals by notes, blood pressure, nurse, status, etc."),
    status: str | None = Query(None, description="Filter by vital status (Normal or Abnormal)"),
    gender: str | None = Query(None, description="Filter by gender (e.g. Male, Female, Other)"),
    blood_group: str | None = Query(None, description="Filter by blood group (e.g. A+, O+, B-, etc.)"),
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).list_patient_vitals(
        patient_id=patient_id,
        page=page,
        size=size,
        search=search,
        status=status,
        gender=gender,
        blood_group=blood_group,
        hospital_id=hospital_id,
        current_user=current_user,
    )
    return APIResponse(message="Patient vitals retrieved", data=result)


@router.get(
    "/patient-vitals/{vital_id}",
    response_model=APIResponse[PatientVitalResponse],
)
async def get_patient_vital(
    vital_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    vital = await NurseService(db).get_patient_vital(vital_id, hospital_id=hospital_id, current_user=current_user)
    return APIResponse(message="Patient vital record retrieved", data=vital)


@router.put(
    "/patient-vitals/{vital_id}",
    response_model=APIResponse[PatientVitalResponse],
)
async def update_patient_vital(
    vital_id: int,
    data: PatientVitalUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    hospital_id = resolve_tenant_id(current_user)
    vital = await NurseService(db).update_patient_vital(
        vital_id, data, current_user.id, hospital_id=hospital_id, current_user=current_user
    )
    return APIResponse(message="Patient vital record updated", data=vital)


@router.get(
    "/{nurse_id}/patients/{patient_id}/lab-tests",
    response_model=APIResponse[PaginatedResult[NursePatientLabTestResponse]],
)
async def list_nurse_patient_lab_tests(
    nurse_id: int,
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    sort_by: str = "ordered_at",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).list_patient_lab_tests(
        nurse_id=nurse_id,
        patient_id=patient_id,
        page=page,
        size=size,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=hospital_id,
        current_user=current_user,
    )
    return APIResponse(message="Patient lab test requests retrieved", data=result)


@router.get(
    "/{nurse_id}/shift-details",
    response_model=APIResponse[NurseShiftDetailsResponse],
)
async def get_nurse_shift_details(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    details = await NurseService(db).get_shift_details(nurse_id, hospital_id=hospital_id)
    return APIResponse(message="Nurse shift details retrieved", data=details)


@router.post(
    "/{nurse_id}/shifts",
    response_model=APIResponse[NurseShiftResponse | list[NurseShiftResponse]],
    status_code=201,
)
async def create_nurse_shift(
    nurse_id: int,
    data: NurseShiftCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    shift = await NurseService(db).create_shift(nurse_id, data, current_user.id)
    return APIResponse(message="Nurse shift created", data=shift)


@router.put(
    "/{nurse_id}/shifts/{shift_id}",
    response_model=APIResponse[NurseShiftResponse],
)
async def update_nurse_shift(
    nurse_id: int,
    shift_id: int,
    data: NurseShiftUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    shift = await NurseService(db).update_shift(
        nurse_id, shift_id, data, current_user.id
    )
    return APIResponse(message="Nurse shift updated", data=shift)


@router.get("/{nurse_id}/shifts", response_model=APIResponse[PaginatedResult[NurseShiftResponse]])
async def list_nurse_shifts(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    start_date: date | None = None,
    end_date: date | None = None,
    shift_name: str | None = None,
    sort_by: str = "shift_date",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).list_shifts(
        nurse_id=nurse_id,
        page=page,
        size=size,
        start_date=start_date,
        end_date=end_date,
        shift_name=shift_name,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Nurse shifts retrieved", data=result)


@router.post(
    "/{nurse_id}/attendance",
    response_model=APIResponse[NurseAttendanceResponse],
    status_code=201,
)
async def create_nurse_attendance(
    nurse_id: int,
    data: NurseAttendanceCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    attendance = await NurseService(db).create_attendance(nurse_id, data, current_user.id)
    return APIResponse(message="Nurse attendance created", data=attendance)


@router.get(
    "/{nurse_id}/attendance",
    response_model=APIResponse[PaginatedResult[NurseAttendanceResponse]],
)
async def list_nurse_attendance(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    start_date: date | None = None,
    end_date: date | None = None,
    status: str | None = None,
    sort_by: str = "attendance_date",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    result = await NurseService(db).list_attendance(
        nurse_id=nurse_id,
        page=page,
        size=size,
        start_date=start_date,
        end_date=end_date,
        status=status,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(message="Nurse attendance retrieved", data=result)


@router.post(
    "/{nurse_id}/handover-notes",
    response_model=APIResponse[NurseHandoverNoteResponse],
    status_code=201,
)
async def create_nurse_handover_note(
    nurse_id: int,
    data: NurseHandoverNoteCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "create")),
):
    hospital_id = resolve_tenant_id(current_user)
    note = await NurseService(db).create_handover_note(
        nurse_id, data, current_user.id, hospital_id=hospital_id
    )
    return APIResponse(message="Nurse handover note created", data=note)


@router.get(
    "/{nurse_id}/handover-notes",
    response_model=APIResponse[PaginatedResult[NurseHandoverNoteResponse]],
)
async def list_nurse_handover_notes(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    start_date: date | None = None,
    end_date: date | None = None,
    status: str | None = None,
    shift_id: int | None = None,
    staff_schedule_id: int | None = None,
    sort_by: str = "handover_date",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await NurseService(db).list_handover_notes(
        nurse_id=nurse_id,
        page=page,
        size=size,
        start_date=start_date,
        end_date=end_date,
        status=status,
        shift_id=shift_id,
        staff_schedule_id=staff_schedule_id,
        sort_by=sort_by,
        sort_order=sort_order,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Nurse handover notes retrieved", data=result)


@router.get(
    "/{nurse_id}/handover-notes/{note_id}",
    response_model=APIResponse[NurseHandoverNoteResponse],
    summary="Get Handover Details",
)
@singular_router.get(
    "/{nurse_id}/handover-notes/{note_id}",
    response_model=APIResponse[NurseHandoverNoteResponse],
    include_in_schema=False,
)
@router.get(
    "/handover-notes/{note_id}",
    response_model=APIResponse[NurseHandoverNoteResponse],
    include_in_schema=False,
)
@singular_router.get(
    "/handover-notes/{note_id}",
    response_model=APIResponse[NurseHandoverNoteResponse],
    include_in_schema=False,
)
async def get_nurse_handover_note(
    note_id: int,
    db: DbSession,
    current_user: CurrentUser,
    nurse_id: int | None = None,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    note = await NurseService(db).get_handover_note(
        nurse_id=nurse_id,
        note_id=note_id,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Nurse handover note retrieved", data=note)


@router.put(
    "/{nurse_id}/handover-notes/{note_id}",
    response_model=APIResponse[NurseHandoverNoteResponse],
)
async def update_nurse_handover_note(
    nurse_id: int,
    note_id: int,
    data: NurseHandoverNoteUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    hospital_id = resolve_tenant_id(current_user)
    note = await NurseService(db).update_handover_note(
        nurse_id, note_id, data, current_user.id, hospital_id=hospital_id
    )
    return APIResponse(message="Nurse handover note updated", data=note)


@router.post(
    "/{nurse_id}/handover-notes/{note_id}/action",
    response_model=APIResponse[NurseHandoverNoteResponse],
)
async def action_nurse_handover_note(
    nurse_id: int,
    note_id: int,
    data: NurseHandoverActionRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "update")),
):
    hospital_id = resolve_tenant_id(current_user)
    note = await NurseService(db).action_handover_note(
        nurse_id=nurse_id,
        note_id=note_id,
        data=data,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    action_verb = "accepted" if data.action == "ACCEPT" else "rejected"
    return APIResponse(message=f"Nurse handover note {action_verb} successfully", data=note)


@router.get(
    "/{nurse_id}/handover-notes/{note_id}/history",
    response_model=APIResponse[NurseHandoverHistoryResponse],
)
async def get_nurse_handover_history(
    nurse_id: int,
    note_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("nurses", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    history = await NurseService(db).get_handover_history(
        nurse_id=nurse_id,
        note_id=note_id,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Nurse handover history retrieved", data=history)


@router.get(
    "/{nurse_id}/notifications",
    response_model=APIResponse[PaginatedResult[NurseNotificationResponse]],
)
async def list_nurse_notifications(
    nurse_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    status: str = "Active",
    notification_type: str | None = None,
    priority: str | None = None,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    _: User = Depends(require_permission("nurses", "read")),
):
    result = await NurseService(db).list_notifications(
        nurse_id=nurse_id,
        page=page,
        size=size,
        status=status,
        notification_type=notification_type,
        priority=priority,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(message="Nurse notifications retrieved", data=result)


@singular_router.post("/patient-updates", response_model=APIResponse[PatientUpdateResponse], status_code=201)
async def create_patient_update(
    data: PatientUpdateCreate,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).create_patient_update(data, current_user.id)
    return APIResponse(message="Patient update recorded successfully", data=result)


@singular_router.get("/patient-updates", response_model=APIResponse[List[PatientUpdateResponse]])
@router.get("/patient-updates", response_model=APIResponse[List[PatientUpdateResponse]], include_in_schema=False)
async def list_patient_updates(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: int | None = Query(None, description="Filter by Patient ID"),
    severity: str | None = Query(None, description="Filter by severity (NORMAL, WARNING, CRITICAL)"),
):
    result = await NurseCommunicationService(db).list_patient_updates(
        user=current_user,
        patient_id=patient_id,
        severity=severity,
    )
    return APIResponse(message="Patient updates retrieved successfully", data=result)


@singular_router.get("/patient-updates/{patient_id}", response_model=APIResponse[List[PatientUpdateResponse]])
async def get_patient_updates(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).get_patient_updates(patient_id, current_user)
    return APIResponse(message="Patient updates retrieved successfully", data=result)


@singular_router.put("/patient-updates/{update_id}", response_model=APIResponse[PatientUpdateResponse])
@router.put("/patient-updates/{update_id}", response_model=APIResponse[PatientUpdateResponse], include_in_schema=False)
async def update_patient_update(
    update_id: int,
    data: PatientUpdateUpdate,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).update_patient_update(update_id, data, current_user)
    return APIResponse(message="Patient update modified successfully", data=result)


@singular_router.post("/emergency-alert", response_model=APIResponse[EmergencyAlertResponse], status_code=201)
async def create_emergency_alert(
    data: EmergencyAlertCreate,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).create_emergency_alert(data, current_user.id)
    return APIResponse(message="Emergency alert recorded successfully", data=result)


@singular_router.get("/emergency-alerts", response_model=APIResponse[EmergencyAlertListResponse])
async def list_nurse_emergency_alerts(
    db: DbSession,
    current_user: CurrentUser,
    search: str | None = Query(
        None,
        description="Search by patient name, patient ID, alert ID, or nurse name",
    ),
    date_filter: str | None = Query(
        None,
        description="Date filter preset: today, yesterday, last_7_days, custom",
    ),
    start_date: date | None = Query(None, description="Custom start date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="Custom end date (YYYY-MM-DD)"),
    nurse_id: int | None = Query(
        None, gt=0, description="Filter by Nurse ID (omit for all nurses)"
    ),
    sort_by: str = Query(
        "pending",
        description="Sort alerts: pending (default, pending first), pending_first, created_at, acknowledged_at, status",
    ),
    sort_order: str = Query("desc", description="Sort order: asc or desc"),
    x_hospital_id: Optional[int] = Header(
        None, alias="X-Hospital-Id", description="Tenant Hospital ID (Super Admin override)"
    ),
):
    result = await NurseCommunicationService(db).list_emergency_alerts(
        current_user=current_user,
        hospital_id=x_hospital_id,
        search=search,
        date_filter=date_filter,
        start_date=start_date,
        end_date=end_date,
        nurse_id=nurse_id,
        sort_by=sort_by,
        sort_order=sort_order,
    )
    return APIResponse(message="Emergency alerts retrieved successfully", data=result)


@singular_router.get("/emergency-alerts/{alert_id}", response_model=APIResponse[EmergencyAlertResponse])
async def get_nurse_emergency_alert(
    alert_id: int,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).get_nurse_emergency_alert_by_id(alert_id, current_user.id)
    return APIResponse(message="Emergency alert retrieved successfully", data=result)

@singular_router.put("/emergency-alerts/{alert_id}", response_model=APIResponse[EmergencyAlertResponse])
@singular_router.put("/emergency-alert/{alert_id}", response_model=APIResponse[EmergencyAlertResponse], include_in_schema=False)
@router.put("/emergency-alerts/{alert_id}", response_model=APIResponse[EmergencyAlertResponse], include_in_schema=False)
async def update_nurse_emergency_alert(
    alert_id: int,
    data: EmergencyAlertUpdate,
    db: DbSession,
    current_user: CurrentUser,
):
    result = await NurseCommunicationService(db).update_emergency_alert(alert_id, data, current_user.id)
    return APIResponse(message="Emergency alert updated successfully", data=result)


@singular_router.delete("/emergency-alerts/{alert_id}", response_model=APIResponse[MessageResponse])
@singular_router.delete("/emergency-alert/{alert_id}", response_model=APIResponse[MessageResponse], include_in_schema=False)
@router.delete("/emergency-alerts/{alert_id}", response_model=APIResponse[MessageResponse], include_in_schema=False)
async def delete_nurse_emergency_alert(
    alert_id: int,
    db: DbSession,
    current_user: CurrentUser,
):
    await NurseCommunicationService(db).delete_emergency_alert(alert_id, current_user.id)
    return APIResponse(message="Emergency alert deleted successfully", data=MessageResponse(message="Emergency alert deleted successfully"))
