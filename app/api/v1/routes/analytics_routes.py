from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, Header, Query
from fastapi.responses import FileResponse

from app.core.dependencies import CurrentUser, DbSession, get_tenant_hospital_id, require_permission
from app.models.user_model import User
from app.schemas.analytics_schema import (
    AppointmentAnalyticsResponse,
    DashboardSummaryResponse,
    DoctorAnalyticsResponse,
    ExportListItem,
    ExportReportRequest,
    ExportReportResponse,
    KPIResponse,
    ModuleAnalyticsResponse,
    PatientAnalyticsResponse,
    ReportListItem,
    RevenueAnalyticsResponse,
)
from app.schemas.common_schema import APIResponse
from app.services.analytics_service import AnalyticsService
from app.utils.pagination import PaginatedResult

router = APIRouter()


@router.get("/dashboard", response_model=APIResponse[DashboardSummaryResponse])
async def dashboard(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_dashboard(hospital_id=hospital_id)
    return APIResponse(message="Dashboard summary retrieved", data=data)


@router.get("/revenue", response_model=APIResponse[RevenueAnalyticsResponse])
async def revenue(
    db: DbSession,
    current_user: CurrentUser,
    start_date: date | None = None,
    end_date: date | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_revenue_analytics(start_date, end_date, hospital_id=hospital_id)
    return APIResponse(message="Revenue analytics retrieved", data=data)


@router.get("/appointments", response_model=APIResponse[AppointmentAnalyticsResponse])
async def appointments(
    db: DbSession,
    current_user: CurrentUser,
    start_date: date | None = None,
    end_date: date | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_appointment_analytics(start_date, end_date, hospital_id=hospital_id)
    return APIResponse(message="Appointment analytics retrieved", data=data)


@router.get("/doctors", response_model=APIResponse[DoctorAnalyticsResponse])
async def doctors(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_doctor_analytics(hospital_id=hospital_id)
    return APIResponse(message="Doctor analytics retrieved", data=data)


@router.get("/patients", response_model=APIResponse[PatientAnalyticsResponse])
async def patients(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_patient_analytics(hospital_id=hospital_id)
    return APIResponse(message="Patient analytics retrieved", data=data)


@router.get("/ai-chatbot", response_model=APIResponse[ModuleAnalyticsResponse])
async def ai_chatbot(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_ai_chatbot_analytics(hospital_id=hospital_id)
    return APIResponse(message="AI chatbot analytics retrieved", data=data)


@router.get("/voice-reminder", response_model=APIResponse[ModuleAnalyticsResponse])
async def voice_reminder(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_voice_analytics(hospital_id=hospital_id)
    return APIResponse(message="Voice reminder analytics retrieved", data=data)


@router.get("/whatsapp", response_model=APIResponse[ModuleAnalyticsResponse])
async def whatsapp(
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    data = await AnalyticsService(db).get_whatsapp_analytics(hospital_id=hospital_id)
    return APIResponse(message="WhatsApp analytics retrieved", data=data)


@router.get("/kpi", response_model=APIResponse[list[KPIResponse]])
async def kpi_list(
    db: DbSession,
    current_user: CurrentUser,
    category: str | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    kpis = await AnalyticsService(db).list_kpis(category, hospital_id=hospital_id)
    return APIResponse(message="KPIs retrieved", data=kpis)


@router.get("/reports", response_model=APIResponse[PaginatedResult[ReportListItem]])
async def reports(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    report_type: str | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    result = await AnalyticsService(db).list_reports(page, size, report_type, hospital_id=hospital_id)
    return APIResponse(message="Reports retrieved", data=result)


@router.get("/export/pdf")
async def export_pdf(
    report_type: str,
    db: DbSession,
    current_user: CurrentUser,
    start_date: date | None = None,
    end_date: date | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "export")),
):
    from app.services.analytics_service import AnalyticsService
    from app.schemas.analytics_schema import ExportReportRequest
    from app.models.analytics_model import ReportExport, ReportExportFormat, ReportExportStatus
    from app.core.exceptions import NotFoundException
    import json
    import os

    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)

    filters = {}
    if start_date:
        filters["start_date"] = start_date.isoformat()
    if end_date:
        filters["end_date"] = end_date.isoformat()
    if hospital_id:
        filters["hospital_id"] = hospital_id

    data = ExportReportRequest(
        report_type=report_type,
        start_date=start_date,
        end_date=end_date,
        filters=filters
    )

    service = AnalyticsService(db)
    export = ReportExport(
        report_type=data.report_type,
        export_format=ReportExportFormat.PDF,
        status=ReportExportStatus.PENDING,
        filters=json.dumps(data.filters or {}),
        requested_by=current_user.id,
    )
    export = await service.repo.create_export(export)
    await service.process_export(export.id, hospital_id=hospital_id)
    await db.refresh(export)

    def resolve_disk_path(path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = path_str.replace("\\", "/")
        if p.startswith("/"):
            p = p.lstrip("/")
        if p.startswith("uploads/"):
            return os.path.join("app", p)
        return p

    disk_path = resolve_disk_path(export.file_path)
    if not disk_path or not os.path.exists(disk_path):
        raise NotFoundException("Exported PDF file not found or generation failed")

    return FileResponse(
        disk_path,
        media_type="application/pdf",
        filename=f"{report_type}_report_{export.id}.pdf",
    )


@router.get("/export/excel")
async def export_excel(
    report_type: str,
    db: DbSession,
    current_user: CurrentUser,
    start_date: date | None = None,
    end_date: date | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "export")),
):
    from app.services.analytics_service import AnalyticsService
    from app.schemas.analytics_schema import ExportReportRequest
    from app.models.analytics_model import ReportExport, ReportExportFormat, ReportExportStatus
    from app.core.exceptions import NotFoundException
    import json
    import os

    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)

    filters = {}
    if start_date:
        filters["start_date"] = start_date.isoformat()
    if end_date:
        filters["end_date"] = end_date.isoformat()
    if hospital_id:
        filters["hospital_id"] = hospital_id

    data = ExportReportRequest(
        report_type=report_type,
        start_date=start_date,
        end_date=end_date,
        filters=filters
    )

    service = AnalyticsService(db)
    export = ReportExport(
        report_type=data.report_type,
        export_format=ReportExportFormat.EXCEL,
        status=ReportExportStatus.PENDING,
        filters=json.dumps(data.filters or {}),
        requested_by=current_user.id,
    )
    export = await service.repo.create_export(export)
    await service.process_export(export.id, hospital_id=hospital_id)
    await db.refresh(export)

    def resolve_disk_path(path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = path_str.replace("\\", "/")
        if p.startswith("/"):
            p = p.lstrip("/")
        if p.startswith("uploads/"):
            return os.path.join("app", p)
        return p

    disk_path = resolve_disk_path(export.file_path)
    if not disk_path or not os.path.exists(disk_path):
        raise NotFoundException("Exported Excel file not found or generation failed")

    # Dynamically select media_type and filename based on file extension
    ext = os.path.splitext(disk_path)[1].lower()
    if ext == ".xlsx":
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{report_type}_report_{export.id}.xlsx"
    elif ext == ".csv":
        media_type = "text/csv"
        filename = f"{report_type}_report_{export.id}.csv"
    else:
        media_type = "application/octet-stream"
        filename = f"{report_type}_report_{export.id}{ext}"

    if ext not in (".pdf", ".xlsx"):
        return FileResponse(
            disk_path,
            media_type=media_type,
            filename=filename,
        )

    from fastapi.responses import Response
    from io import BytesIO
    from app.utils.helpers import format_datetime_ist_12h, utc_now

    downloaded_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
    with open(disk_path, "rb") as stored_file:
        raw_bytes = stored_file.read()

    if ext == ".pdf":
        import pypdf
        from reportlab.pdfgen import canvas

        reader = pypdf.PdfReader(BytesIO(raw_bytes))
        writer = pypdf.PdfWriter()
        for idx, page in enumerate(reader.pages):
            if idx == len(reader.pages) - 1:
                w = float(page.mediabox.width)
                overlay_buf = BytesIO()
                c = canvas.Canvas(overlay_buf, pagesize=(w, float(page.mediabox.height)))
                c.setFont("Helvetica", 8)
                c.drawRightString(w - 24, 14, f"Downloaded At: {downloaded_at}")
                c.save()
                overlay_buf.seek(0)
                overlay_page = pypdf.PdfReader(overlay_buf).pages[0]
                page.merge_page(overlay_page)
            writer.add_page(page)
        out_buf = BytesIO()
        writer.write(out_buf)
        content = out_buf.getvalue()
    else:
        import openpyxl

        wb = openpyxl.load_workbook(BytesIO(raw_bytes))
        ws = wb.active
        ws.append([])
        ws.append(["Downloaded At", downloaded_at])
        out_buf = BytesIO()
        wb.save(out_buf)
        content = out_buf.getvalue()

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


@router.get("/exports", response_model=None)
async def list_exports(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    report_type: str | None = None,
    export_id: int | None = None,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    from app.services.analytics_service import AnalyticsService
    from app.core.exceptions import NotFoundException
    from app.schemas.common_schema import APIResponse
    import os

    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)

    # If export_id is provided, download that file
    if export_id is not None:
        service = AnalyticsService(db)
        export = await service.repo.get_export(export_id, hospital_id=hospital_id)
        if not export:
            raise NotFoundException("Export not found")
            
        def resolve_disk_path(path_str: str | None) -> str | None:
            if not path_str:
                return None
            p = path_str.replace("\\", "/")
            if p.startswith("/"):
                p = p.lstrip("/")
            if p.startswith("uploads/"):
                return os.path.join("app", p)
            return p

        disk_path = resolve_disk_path(export.file_path)
        if not disk_path or not os.path.exists(disk_path):
            raise NotFoundException("Export file not found or generation not completed")

        # Dynamically select media_type and filename based on file extension
        ext = os.path.splitext(disk_path)[1].lower()
        if ext == ".pdf":
            media_type = "application/pdf"
            filename = f"{export.report_type}_report_{export.id}.pdf"
        elif ext == ".xlsx":
            media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            filename = f"{export.report_type}_report_{export.id}.xlsx"
        elif ext == ".csv":
            media_type = "text/csv"
            filename = f"{export.report_type}_report_{export.id}.csv"
        else:
            media_type = "application/octet-stream"
            filename = f"{export.report_type}_report_{export.id}{ext}"

        return FileResponse(
            disk_path,
            media_type=media_type,
            filename=filename,
        )

    result = await AnalyticsService(db).list_exports(page, size, report_type, hospital_id=hospital_id)
    return APIResponse(message="Exports retrieved", data=result)


@router.get("/exports/{export_id}/download")
async def download_export(
    export_id: int,
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: Optional[int] = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("analytics", "read")),
):
    from app.services.analytics_service import AnalyticsService
    from app.core.exceptions import NotFoundException
    import os

    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)

    service = AnalyticsService(db)
    export = await service.repo.get_export(export_id, hospital_id=hospital_id)
    if not export:
        raise NotFoundException("Export not found")
        
    def resolve_disk_path(path_str: str | None) -> str | None:
        if not path_str:
            return None
        p = path_str.replace("\\", "/")
        if p.startswith("/"):
            p = p.lstrip("/")
        if p.startswith("uploads/"):
            return os.path.join("app", p)
        return p

    disk_path = resolve_disk_path(export.file_path)
    if not disk_path or not os.path.exists(disk_path):
        raise NotFoundException("Export file not found or generation not completed")

    # Dynamically select media_type and filename based on file extension
    ext = os.path.splitext(disk_path)[1].lower()
    if ext == ".pdf":
        media_type = "application/pdf"
        filename = f"{export.report_type}_report_{export.id}.pdf"
    elif ext == ".xlsx":
        media_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        filename = f"{export.report_type}_report_{export.id}.xlsx"
    elif ext == ".csv":
        media_type = "text/csv"
        filename = f"{export.report_type}_report_{export.id}.csv"
    else:
        media_type = "application/octet-stream"
        filename = f"{export.report_type}_report_{export.id}{ext}"

    if ext not in (".pdf", ".xlsx"):
        return FileResponse(
            disk_path,
            media_type=media_type,
            filename=filename,
        )

    from fastapi.responses import Response
    from io import BytesIO
    from app.utils.helpers import format_datetime_ist_12h, utc_now

    downloaded_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
    with open(disk_path, "rb") as stored_file:
        raw_bytes = stored_file.read()

    if ext == ".pdf":
        import pypdf
        from reportlab.pdfgen import canvas

        reader = pypdf.PdfReader(BytesIO(raw_bytes))
        writer = pypdf.PdfWriter()
        for idx, page in enumerate(reader.pages):
            if idx == len(reader.pages) - 1:
                w = float(page.mediabox.width)
                overlay_buf = BytesIO()
                c = canvas.Canvas(overlay_buf, pagesize=(w, float(page.mediabox.height)))
                c.setFont("Helvetica", 8)
                c.drawRightString(w - 24, 14, f"Downloaded At: {downloaded_at}")
                c.save()
                overlay_buf.seek(0)
                overlay_page = pypdf.PdfReader(overlay_buf).pages[0]
                page.merge_page(overlay_page)
            writer.add_page(page)
        out_buf = BytesIO()
        writer.write(out_buf)
        content = out_buf.getvalue()
    else:
        import openpyxl

        wb = openpyxl.load_workbook(BytesIO(raw_bytes))
        ws = wb.active
        ws.append([])
        ws.append(["Downloaded At", downloaded_at])
        out_buf = BytesIO()
        wb.save(out_buf)
        content = out_buf.getvalue()

    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store, no-cache, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )
