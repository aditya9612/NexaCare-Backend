import asyncio
from datetime import datetime, timezone
from enum import Enum
from fastapi import APIRouter, Depends, File, Form, Header, UploadFile, Query, Response, HTTPException
from fastapi.responses import FileResponse, StreamingResponse

from app.core.dependencies import (
    CurrentUser,
    DbSession,
    TenantWriteHospitalId,
    get_tenant_hospital_id,
    require_permission,
    resolve_tenant_id,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.schemas.common_schema import APIResponse, MessageResponse
from app.schemas.lab_schema import (
    CriticalAlert,
    LabReportApprove,
    LabReportTechnicianVerifyRequest,
    LabReportDoctorVerifyRequest,
    RejectLabReportRequest,
    LabReportCreate,
    LabReportResponse,
    LabReportListWithCountsResponse,
    LabTestCreate,
    LabTestResponse,
    LabTestUpdate,
    SampleCreate,
    SampleUpdate,
    SampleResponse,
    TestOrderCreate,
    TestOrderResponse,
    TestOrderListResponse,
    TestOrderUpdate,
    TestResultCreate,
    TestResultUpdate,
    TestResultResponse,
    DoctorRemarkUpdate,
    LabOcrExtractionDetailResponse,
    LabOcrApproveRequest,
)

from app.services.lab_service import LabService
from app.utils.pagination import PaginatedResult

router = APIRouter()


# --- Lab Test Catalog ---
@router.post("/tests", response_model=APIResponse[LabTestResponse], status_code=201)
async def create_lab_test(
    data: LabTestCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    test = await LabService(db).create_test(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Lab test created", data=test)


@router.get("/tests", response_model=APIResponse[PaginatedResult[LabTestResponse]])
async def list_lab_tests(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    category: str | None = None,
    department_id: int | None = None,
    q: str | None = None,
    _: User = Depends(require_permission("lab", "read")),
):
    from app.repositories.doctor_repository import DoctorRepository

    service = LabService(db)
    is_admin = await service._is_admin_user(current_user)

    role_name = current_user.role.name.lower() if current_user and current_user.role else ""

    doctor_id = None
    if not is_admin and role_name in ["doctor"]:
        doctor = await DoctorRepository(db).get_by_user_id(current_user.id)
        doctor_id = doctor.id if doctor else None

    if q:
        result = await service.search_tests(
            q, page=page, size=size, doctor_id=doctor_id, department_id=department_id, current_user=current_user
        )
    else:
        result = await service.list_tests(
            page=page,
            size=size,
            sort_by=sort_by,
            sort_order=sort_order,
            category=category,
            doctor_id=doctor_id,
            department_id=department_id,
            current_user=current_user,
        )
    return APIResponse(message="Lab tests retrieved", data=result)


@router.get("/tests/{test_id}", response_model=APIResponse[LabTestResponse])
async def get_lab_test(
    test_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    test = await LabService(db).get_test(test_id, current_user=current_user)
    return APIResponse(message="Lab test retrieved", data=test)


@router.put("/tests/{test_id}", response_model=APIResponse[LabTestResponse])
async def update_lab_test(
    test_id: int,
    data: LabTestUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    test = await LabService(db).update_test(test_id, data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Lab test updated", data=test)


@router.delete("/tests/{test_id}", response_model=APIResponse[MessageResponse])
async def delete_lab_test(
    test_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "delete")),
):
    await LabService(db).delete_test(test_id, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Lab test deleted", data=MessageResponse(message="Soft deleted"))


# --- Test Orders ---
class LabOrderExportFormat(str, Enum):
    EXCEL = "excel"
    PDF = "pdf"


@router.get("/orders/bulk-template")
async def download_orders_bulk_template(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    stream = await LabService(db).generate_orders_bulk_template(current_user=current_user)
    return StreamingResponse(
        stream,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=lab_test_orders_bulk_template.xlsx"}
    )


@router.post("/orders/bulk-upload", status_code=201)
async def upload_orders_bulk(
    db: DbSession,
    current_user: CurrentUser,
    file: UploadFile = File(...),
    _: User = Depends(require_permission("lab", "create")),
):
    if not file.filename.endswith(".xlsx"):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file format. Only .xlsx files are supported."
        )
        
    result = await LabService(db).import_orders_from_excel(file, current_user.id, current_user=current_user)
    return APIResponse(message="Lab test orders bulk upload processed", data=result)


@router.get("/orders/export")
async def export_lab_orders(
    db: DbSession,
    current_user: CurrentUser,
    format: LabOrderExportFormat = Query(LabOrderExportFormat.EXCEL),
    status: str | None = None,
    patient_id: int | None = None,
    doctor_id: int | None = None,
    _: User = Depends(require_permission("lab", "read")),
):
    data, media_type = await LabService(db).export_orders(
        format_type=format.value,
        status=status,
        patient_id=patient_id,
        doctor_id=doctor_id,
        current_user=current_user
    )
    
    if format == LabOrderExportFormat.EXCEL:
        return StreamingResponse(
            data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment; filename=lab_test_orders_export.xlsx"}
        )
    else:
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment; filename=lab_test_orders_export.pdf"}
        )


@router.post("/orders", response_model=APIResponse[TestOrderResponse], status_code=201)
async def create_test_order(
    data: TestOrderCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    order = await LabService(db).create_order(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Test order created", data=order)


@router.get("/orders", response_model=APIResponse[TestOrderListResponse])
async def list_test_orders(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    patient_id: int | None = None,
    doctor_id: int | None = None,
    department_id: int | None = None,
    priority: str | None = None,
    search: str | None = None,
    q: str | None = None,
    _: User = Depends(require_permission("lab", "read")),
):
    search_term = search or q
    result = await LabService(db).list_orders(
        page=page,
        size=size,
        status=status,
        patient_id=patient_id,
        doctor_id=doctor_id,
        department_id=department_id,
        priority=priority,
        search=search_term,
        current_user=current_user,
    )
    return APIResponse(message="Test orders retrieved", data=result)

@router.get("/orders/{order_id}", response_model=APIResponse[TestOrderResponse])
async def get_test_order(
    order_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    order = await LabService(db).get_order(order_id, current_user=current_user)
    return APIResponse(message="Test order retrieved", data=order)


@router.put("/test-orders/{order_id}", response_model=APIResponse[TestOrderResponse])
async def update_test_order_legacy(
    order_id: int,
    data: TestOrderUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    order = await LabService(db).update_order(order_id, data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Test order updated", data=order)


@router.delete("/test-orders/{order_id}", response_model=APIResponse[MessageResponse])
async def delete_test_order_legacy(
    order_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
):
    await LabService(db).delete_order(order_id, current_user, hospital_id=hospital_id)
    return APIResponse(message="Test order deleted", data=MessageResponse(message="Soft deleted"))


@router.put("/orders/{order_id}", response_model=APIResponse[TestOrderResponse])
async def update_test_order(
    order_id: int,
    data: TestOrderUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("lab", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    order = await LabService(db).update_order(order_id, data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Test order updated", data=order)


@router.delete("/orders/{order_id}", response_model=APIResponse[MessageResponse])
async def delete_test_order(
    order_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
):
    await LabService(db).delete_order(order_id, current_user, hospital_id=hospital_id)
    return APIResponse(message="Test order deleted", data=MessageResponse(message="Soft deleted"))


# --- Samples ---
@router.post("/samples", response_model=APIResponse[SampleResponse], status_code=201)
async def collect_sample(
    data: SampleCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "create")),
):
    sample = await LabService(db).collect_sample(data, current_user)
    return APIResponse(message="Sample collected", data=sample)


@router.get("/samples", response_model=APIResponse[PaginatedResult[SampleResponse]])
async def list_samples(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1, description="Page number"),
    size: int = Query(20, ge=1, le=100, description="Page size"),
    status: str | None = Query(
        None,
        description="Filter by sample status: 'pending' (or 'collect' / 'pending_collection'), 'collected', or 'rejected'",
    ),
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).list_samples(page=page, size=size, status=status, current_user=current_user)
    return APIResponse(message="Samples retrieved", data=result)

@router.get("/samples/{sample_id}", response_model=APIResponse[SampleResponse])
async def get_sample(
    sample_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    sample = await LabService(db).get_sample(sample_id, current_user=current_user)
    return APIResponse(message="Sample retrieved", data=sample)

@router.put("/samples/{sample_id}", response_model=APIResponse[SampleResponse])
async def update_sample(
    sample_id: int,
    data: SampleUpdate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "update")),
):
    sample = await LabService(db).update_sample(sample_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Sample updated", data=sample)

@router.delete("/samples/{sample_id}", response_model=APIResponse[MessageResponse])
async def delete_sample(
    sample_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "delete")),
):
    await LabService(db).delete_sample(sample_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Sample deleted",
        data=MessageResponse(message="Deleted successfully"),
    )        


# --- Results ---
@router.post("/results", response_model=APIResponse[TestResultResponse], status_code=201)
async def enter_test_result(
    db: DbSession,
    current_user: CurrentUser,
    sample_id: int = Form(...),
    parameter_name: str = Form(...),
    result_value: str = Form(...),
    remark: str = Form(...),
    unit: str | None = Form(None),
    normal_range: str | None = Form(None),
    is_critical: bool = Form(False),
    document: UploadFile | None = File(None),
    _: User = Depends(require_permission("lab", "create")),
):
    data = TestResultCreate(
        sample_id=sample_id,
        parameter_name=parameter_name,
        result_value=result_value,
        remark=remark,
        unit=unit,
        normal_range=normal_range,
        is_critical=is_critical,
    )

    result = await LabService(db).enter_result(data, current_user, document)
    return APIResponse(message="Test result entered", data=result)


@router.get("/results", response_model=APIResponse[PaginatedResult[TestResultResponse]])
async def list_test_results(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    test_order_id: int | None = None,
    is_critical: bool | None = None,
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).list_results(
        page=page, size=size, test_order_id=test_order_id, is_critical=is_critical, current_user=current_user
    )
    return APIResponse(message="Test results retrieved", data=result)


@router.get("/results/{result_id}", response_model=APIResponse[TestResultResponse])
async def get_test_result(
    result_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).get_result(result_id, current_user=current_user)
    return APIResponse(message="Test result retrieved", data=result)


@router.put("/results/{result_id}", response_model=APIResponse[TestResultResponse])
async def update_test_result(
    result_id: int,
    db: DbSession,
    current_user: CurrentUser,
    remark: str = Form(...),
    parameter_name: str | None = Form(None),
    result_value: str | None = Form(None),
    unit: str | None = Form(None),
    normal_range: str | None = Form(None),
    is_critical: bool | None = Form(None),
    status: str | None = Form(None),
    document: UploadFile | None = File(None),
    _: User = Depends(require_permission("lab", "update")),
):
    data = TestResultUpdate(
        remark=remark,
        parameter_name=parameter_name,
        result_value=result_value,
        unit=unit,
        normal_range=normal_range,
        is_critical=is_critical,
        status=status,
    )
    result = await LabService(db).update_result(result_id, data, current_user.id, document, current_user=current_user)
    return APIResponse(message="Test result updated", data=result)


# --- Reports ---
@router.post("/reports", response_model=APIResponse[LabReportResponse], status_code=201)
async def create_lab_report(
    data: LabReportCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "create")),
):
    report = await LabService(db).create_report(data, current_user)
    return APIResponse(message="Lab report created", data=report)


@router.get("/reports", response_model=APIResponse[LabReportListWithCountsResponse])
async def list_lab_reports(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    status: str | None = None,
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).list_reports(page=page, size=size, status=status,  current_user=current_user)
    return APIResponse(message="Lab reports retrieved", data=result)


@router.get("/reports/{report_id}", response_model=APIResponse[LabReportResponse])
async def get_lab_report(
    report_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    report = await LabService(db).get_report(report_id, current_user)
    return APIResponse(message="Lab report retrieved", data=report)    


@router.patch("/reports/{report_id}/verify-technician", response_model=APIResponse[LabReportResponse])
async def verify_lab_report_technician(
    report_id: int,
    data: LabReportTechnicianVerifyRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "update")),
):
    report = await LabService(db).verify_by_technician(report_id, data, current_user)
    return APIResponse(message="Lab report verified by technician successfully", data=report)


@router.patch("/reports/{report_id}/verify-doctor", response_model=APIResponse[LabReportResponse])
async def verify_lab_report_doctor(
    report_id: int,
    data: LabReportDoctorVerifyRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "approve")),
):
    report = await LabService(db).verify_by_doctor(report_id, data, current_user)
    return APIResponse(message="Lab report verified by doctor successfully", data=report)


@router.put("/reports/{report_id}/approve", response_model=APIResponse[LabReportResponse])
async def approve_lab_report(
    report_id: int,
    data: LabReportApprove,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "approve")),
):
    report = await LabService(db).approve_report(report_id, data, current_user)
    return APIResponse(message="Lab report processed", data=report)



@router.patch("/reports/{report_id}/reject", response_model=APIResponse[LabReportResponse])
async def reject_lab_report(
    report_id: int,
    data: RejectLabReportRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "update")),
):
    report = await LabService(db).reject_lab_report(report_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Lab report rejected successfully.", data=report)


@router.delete("/reports/{report_id}", response_model=APIResponse[MessageResponse])
async def delete_lab_report(
    report_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "delete")),
):
    await LabService(db).delete_report(report_id, current_user)
    return APIResponse(
        message="Lab report deleted successfully.",
        data=MessageResponse(message="Deleted successfully"),
    )


_LAB_REPORT_GEN_LOCKS: dict[int, asyncio.Lock] = {}


@router.get("/reports/{report_id}/download")
async def download_lab_report(
    report_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "export")),
):
    from fastapi import HTTPException
    from app.repositories.lab_repository import LabReportRepository
    from app.core.exceptions import NotFoundException
    from app.core.dependencies import resolve_tenant_id
    from app.core.logger import logger
    import os
    
    hospital_id = resolve_tenant_id(current_user)
    report = await LabReportRepository(db).get_by_id(report_id, hospital_id=hospital_id)
    if not report:
        raise NotFoundException("Report file not found")

    await LabService(db)._validate_lab_report_access(
        report,
        current_user,
        "download",
        hospital_id=hospital_id,
    )
        
    def resolve_disk_path(path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = path_str.replace("\\", "/")
        if p.startswith("/"):
            p = p.lstrip("/")
        if p.startswith("uploads/"):
            return os.path.join("app", p)
        return p

    def _is_valid_pdf_file(candidate_path: str | None) -> bool:
        if not candidate_path or not candidate_path.lower().endswith(".pdf"):
            return False
        if not os.path.isfile(candidate_path) or os.path.getsize(candidate_path) < 5:
            return False
        try:
            with open(candidate_path, "rb") as f:
                return f.read(5) == b"%PDF-"
        except OSError:
            return False

    def _needs_regeneration(candidate_path: str | None) -> bool:
        if not candidate_path or not (report.report_path or "").lower().endswith(".pdf"):
            return True
        if not _is_valid_pdf_file(candidate_path):
            return True
        pdf_mtime = os.path.getmtime(candidate_path)
        template_path = os.path.join("app", "templates", "report_template.html")
        if os.path.isfile(template_path) and os.path.getmtime(template_path) > pdf_mtime:
            return True
        updated_at = getattr(report, "updated_at", None)
        if isinstance(updated_at, datetime):
            if updated_at.tzinfo is None:
                updated_at = updated_at.replace(tzinfo=timezone.utc)
            if updated_at.timestamp() > pdf_mtime:
                return True
        return False

    disk_path = resolve_disk_path(report.report_path)
    if _needs_regeneration(disk_path):
        lock = _LAB_REPORT_GEN_LOCKS.setdefault(report_id, asyncio.Lock())
        async with lock:
            disk_path = resolve_disk_path(report.report_path)
            if _needs_regeneration(disk_path):
                from app.repositories.lab_repository import TestOrderRepository
                order = await TestOrderRepository(db).get_by_id(report.test_order_id, hospital_id=hospital_id)
                if not order:
                    raise NotFoundException("Associated test order not found")

                try:
                    path = await LabService(db)._generate_report_pdf(report, order)
                except Exception as exc:
                    logger.error("Failed to generate lab report PDF for report_id=%s: %s", report_id, exc)
                    raise HTTPException(
                        status_code=503,
                        detail="Unable to generate lab report PDF. Please try again later.",
                    ) from exc

                candidate_disk_path = resolve_disk_path(path)
                if not _is_valid_pdf_file(candidate_disk_path):
                    logger.error(
                        "Generated lab report file is not a valid PDF for report_id=%s (path=%s)",
                        report_id,
                        path,
                    )
                    raise HTTPException(
                        status_code=500,
                        detail="Generated lab report file is not a valid PDF.",
                    )

                report.report_path = path
                await LabReportRepository(db).update(report)
                disk_path = candidate_disk_path
    if not disk_path or not os.path.exists(disk_path):
        raise NotFoundException("Report PDF file not found")
    if not _is_valid_pdf_file(disk_path):
        logger.error("Refusing to serve invalid PDF file for report_id=%s (path=%s)", report_id, disk_path)
        raise HTTPException(
            status_code=500,
            detail="Lab report PDF file is invalid or corrupted.",
        )

    return FileResponse(
        disk_path,
        media_type="application/pdf",
        filename=f"lab_report_{report_id}.pdf",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )

# --- Analytics ---
@router.get("/pending-tests", response_model=APIResponse[PaginatedResult[TestOrderResponse]])
async def pending_tests(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).get_pending_tests(page=page, size=size, current_user=current_user)
    return APIResponse(message="Pending tests", data=result)


@router.get("/completed-tests", response_model=APIResponse[PaginatedResult[TestOrderResponse]])
async def completed_tests(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    _: User = Depends(require_permission("lab", "read")),
):
    result = await LabService(db).get_completed_tests(page=page, size=size, current_user=current_user)
    return APIResponse(message="Completed tests", data=result)


@router.get("/critical-alerts", response_model=APIResponse[list[CriticalAlert]])
async def critical_alerts(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    alerts = await LabService(db).get_critical_alerts(current_user=current_user)
    return APIResponse(message="Critical alerts", data=alerts)


@router.get("/analytics", response_model=APIResponse)
async def lab_analytics_alias(
    db: DbSession,
    current_user: CurrentUser,
    time_filter: str = "7_days",
    start_date: str | None = None,
    end_date: str | None = None,
    x_hospital_id: str | int | None = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("lab", "read")),
):
    from app.services.lab_dashboard_service import LabDashboardService
    from datetime import datetime
    s_date = datetime.strptime(start_date, "%Y-%m-%d").date() if start_date else None
    e_date = datetime.strptime(end_date, "%Y-%m-%d").date() if end_date else None
    parsed_x_hosp_id = int(x_hospital_id) if x_hospital_id and str(x_hospital_id).isdigit() else None
    hospital_id = await get_tenant_hospital_id(current_user, parsed_x_hosp_id)
    data = await LabDashboardService(db).get_analytics_data(
        time_filter=time_filter, start_date=s_date, end_date=e_date, hospital_id=hospital_id
    )
    return APIResponse(message="Lab analytics data retrieved", data=data)


@router.post("/reports/ocr", response_model=APIResponse[dict], status_code=201)
async def process_report_ocr(
    db: DbSession,
    current_user: CurrentUser,
    order_id: int = Form(...),
    file: UploadFile = File(...),
    _: User = Depends(require_permission("lab", "create")),
):
    result = await LabService(db).process_report_ocr(order_id, file, current_user)
    return APIResponse(message="Lab report OCR extraction successful", data=result)


@router.get("/ocr/{extraction_id}", response_model=APIResponse[LabOcrExtractionDetailResponse])
async def get_ocr_extraction(
    extraction_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "read")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await LabService(db).get_ocr_extraction(extraction_id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="OCR extraction details retrieved", data=result)


@router.post("/ocr/{extraction_id}/approve", response_model=APIResponse[dict])
async def approve_ocr_extraction(
    extraction_id: int,
    data: LabOcrApproveRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("lab", "create")),
):
    hospital_id = resolve_tenant_id(current_user)
    result = await LabService(db).approve_ocr_extraction(
        extraction_id, data, current_user, hospital_id=hospital_id
    )
    return APIResponse(message="OCR extraction approved and saved to test results", data=result)


