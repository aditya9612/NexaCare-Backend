from datetime import date, time
from typing import List

from fastapi import APIRouter, Depends, File, Form, Header, Query, Response, UploadFile

from app.core.dependencies import (
    AppointmentTenantWriteHospitalId,
    CurrentUser,
    DbSession,
    TenantWriteHospitalId,
    get_tenant_hospital_id,
    require_permission,
    require_roles,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.core.constants import BookingSource, UserRole
from app.schemas.appointment_schema import (
    AppointmentCreate,
    AppointmentResponse,
    AppointmentUpdate,
    CancelRequest,
    ConfirmRequest,
    RescheduleRequest,
    TokenResponse,
    AppointmentCheckInResponse,
    AppointmentCheckOutResponse,
    QueueTokenResponse,
    QueueStatusResponse,
    ConfirmedVisitListResponse,
    AppointmentListWithCountsResponse,
    TodayAppointmentsResponse,
    ScheduledDoctorResponse,
    AdmitRecommendationRequest,
    AdmitRecommendationResponse,
    PendingAdmissionItem,
    EmergencyTriageRequest,
    EmergencyDispositionRequest,
    AppointmentExportFormat,
)
from app.schemas.common_schema import APIResponse, MessageResponse
from app.schemas.appointment_ocr_schema import (
    AppointmentOcrExtractResponse,
    AppointmentOcrReviewRequest,
    PatientPrescriptionListResponse,
)
from app.services.appointment_ocr_service import AppointmentOcrService
from app.services.appointment_service import AppointmentService
from app.utils.pagination import PaginatedResult

router = APIRouter()


@router.post("", response_model=APIResponse[AppointmentResponse], status_code=201)
async def create_appointment(
    data: AppointmentCreate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: AppointmentTenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "create")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    appointment = await AppointmentService(db).create(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment booked", data=appointment)


@router.get(
    "/ocr/patients/{patient_id}/prescriptions",
    response_model=APIResponse[PatientPrescriptionListResponse],
)
async def list_patient_prescriptions_for_ocr(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: int | None = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    result = await AppointmentOcrService(db).list_patient_prescriptions(
        patient_id=patient_id,
        hospital_id=hospital_id,
        page=page,
        size=size,
    )
    return APIResponse(message="Patient prescriptions retrieved", data=result)


@router.post("/ocr/extract", response_model=APIResponse[AppointmentOcrExtractResponse])
async def extract_appointment_ocr(
    db: DbSession,
    current_user: CurrentUser,
    prescription_id: int | None = Form(None, gt=0),
    patient_id: int | None = Form(None, gt=0),
    document_file: UploadFile | None = File(
        None,
        description="Medical document to extract (PDF, JPG, JPEG, PNG, WEBP, TIFF, BMP, DOCX, XLSX, or TXT)",
    ),
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "create")),
):
    from app.repositories.doctor_repository import DoctorRepository

    doctor = await DoctorRepository(db).get_by_user_id(current_user.id)
    result = await AppointmentOcrService(db).extract_and_store(
        prescription_id=prescription_id,
        patient_id=patient_id,
        document_file=document_file,
        user_id=current_user.id,
        hospital_id=hospital_id,
        doctor_id=doctor.id if doctor else None,
        current_user=current_user,
    )
    return APIResponse(message="Appointment OCR extracted for review", data=result)


@router.get("/ocr/{extraction_id}", response_model=APIResponse[AppointmentOcrExtractResponse])
async def get_appointment_ocr_extraction(
    extraction_id: int,
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    hospital_id_param: int | None = Query(None, alias="hospital_id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    target_hospital_id = x_hospital_id if x_hospital_id is not None else hospital_id_param
    hospital_id = await get_tenant_hospital_id(current_user, target_hospital_id)
    result = await AppointmentOcrService(db).get_extraction(extraction_id, hospital_id=hospital_id)
    return APIResponse(message="Appointment OCR extraction retrieved", data=result)


@router.put("/ocr/{extraction_id}/review", response_model=APIResponse[AppointmentOcrExtractResponse])
async def review_appointment_ocr_extraction(
    extraction_id: int,
    data: AppointmentOcrReviewRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "create")),
):
    result = await AppointmentOcrService(db).review_extraction(
        extraction_id=extraction_id,
        data=data,
        user_id=current_user.id,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Appointment OCR extraction reviewed", data=result)


@router.get("/search-scheduled-doctor", response_model=APIResponse[List[ScheduledDoctorResponse]])
async def search_scheduled_doctor(
    appointment_date: date,
    db: DbSession,
    current_user: CurrentUser,
    appointment_time: time | None = None,
    department_id: int | None = None,
    specialization: str | None = None,
    _: User = Depends(require_permission("appointments", "read")),
):
    results = await AppointmentService(db).search_scheduled_doctors(
        appointment_date=appointment_date,
        appointment_time=appointment_time,
        department_id=department_id,
        specialization=specialization,
        current_user=current_user,
    )
    return APIResponse(message="Scheduled doctors retrieved successfully", data=results)


@router.get("", response_model=APIResponse[AppointmentListWithCountsResponse])
async def list_appointments(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    patient_id: int | None = None,
    doctor_id: int | None = None,
    department_id: int | None = None,
    status: str | None = None,
    admission_status: str | None = None,
    appointment_date: date | None = None,
    date_filter: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    appointment_type: str | None = None,
    booking_source: BookingSource | None = None,
    triage_level: int | None = None,
    disposition: str | None = None,
    search: str | None = None,
    exclude_active_discharges: bool = Query(False, description="Exclude appointments with active discharge in progress"),
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    if appointment_type:
        from app.schemas.appointment_schema import normalize_and_validate_appointment_type
        appointment_type = normalize_and_validate_appointment_type(appointment_type)

    result = await AppointmentService(db).list_appointments(
        page=page, size=size, patient_id=patient_id, doctor_id=doctor_id,
        department_id=department_id, status=status, appointment_date=appointment_date,
        date_filter=date_filter, start_date=start_date, end_date=end_date,
        appointment_type=appointment_type, booking_source=booking_source,
        admission_status=admission_status, triage_level=triage_level, disposition=disposition,
        search=search,
        exclude_active_discharges=exclude_active_discharges,
        current_user=current_user,
        x_hospital_id=x_hospital_id,
    )
    return APIResponse(message="Appointments retrieved", data=result)




@router.get("/export")
async def export_appointments(
    db: DbSession,
    current_user: CurrentUser,
    format: AppointmentExportFormat = Query(AppointmentExportFormat.EXCEL, description="Export format: excel or pdf"),
    patient_id: int | None = None,
    doctor_id: int | None = None,
    department_id: int | None = None,
    status: str | None = None,
    admission_status: str | None = None,
    appointment_date: date | None = None,
    date_filter: str | None = None,
    start_date: date | None = None,
    end_date: date | None = None,
    appointment_type: str | None = None,
    booking_source: BookingSource | None = None,
    triage_level: int | None = None,
    disposition: str | None = None,
    search: str | None = None,
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    """
    Export appointment records to Excel (.xlsx) or PDF (.pdf).
    Enforces tenant isolation, RBAC permissions, and a 10,000-record safety cap.
    """
    if appointment_type:
        from app.schemas.appointment_schema import normalize_and_validate_appointment_type
        appointment_type = normalize_and_validate_appointment_type(appointment_type)

    data, media_type = await AppointmentService(db).export_appointments(
        format_type=format.value if hasattr(format, "value") else str(format),
        doctor_id=doctor_id,
        department_id=department_id,
        patient_id=patient_id,
        status=status,
        admission_status=admission_status,
        appointment_date=appointment_date,
        date_filter=date_filter,
        start_date=start_date,
        end_date=end_date,
        appointment_type=appointment_type,
        booking_source=booking_source,
        triage_level=triage_level,
        disposition=disposition,
        search=search,
        current_user=current_user,
        x_hospital_id=x_hospital_id,
    )

    from app.utils.helpers import utc_now
    timestamp_str = utc_now().strftime("%Y%m%d_%H%M%S")
    ext = "xlsx" if (format == AppointmentExportFormat.EXCEL or str(format).lower() == "excel") else "pdf"
    filename = f"appointments_export_{timestamp_str}.{ext}"

    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )

@router.get("/calendar", response_model=APIResponse[List[AppointmentResponse]])
async def calendar_view(
    start_date: date,
    end_date: date,
    db: DbSession,
    current_user: CurrentUser,
    doctor_id: int | None = None,
    _: User = Depends(require_permission("appointments", "read")),
):
    appointments = await AppointmentService(db).get_calendar(
        start_date=start_date,
        end_date=end_date,
        doctor_id=doctor_id,
        current_user=current_user,
    )
    return APIResponse(message="Calendar data", data=appointments)


@router.get("/today", response_model=APIResponse[TodayAppointmentsResponse])
async def today_appointments(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: int | None = None,
    doctor_id: int | None = None,
    department_id: int | None = None,
    status: str | None = None,
    admission_status: str | None = None,
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    appointments = await AppointmentService(db).get_today(
        current_user=current_user,
        patient_id=patient_id,
        doctor_id=doctor_id,
        department_id=department_id,
        status=status,
        admission_status=admission_status,
        x_hospital_id=x_hospital_id,
    )
    return APIResponse(message="Today's appointments", data=appointments)


@router.get(
    "/today/download",
    summary="Download Today's Appointments List",
    description="Download today's appointments in Excel (.xlsx) or PDF (.pdf) format with hospital branding.",
)
@router.get(
    "/today/export",
    summary="Export Today's Appointments List",
    include_in_schema=False,
)
async def download_today_appointments(
    db: DbSession,
    current_user: CurrentUser,
    format: AppointmentExportFormat = Query(AppointmentExportFormat.EXCEL, description="Export format: excel or pdf"),
    doctor_id: int | None = None,
    department_id: int | None = None,
    patient_id: int | None = None,
    status: str | None = None,
    admission_status: str | None = None,
    appointment_type: str | None = None,
    booking_source: BookingSource | None = None,
    triage_level: int | None = None,
    disposition: str | None = None,
    search: str | None = None,
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("appointments", "read")),
):
    """
    Download today's appointments list as Excel (.xlsx) or PDF (.pdf).
    Scoped to the current IST date and tenant isolation.
    """
    from app.utils.helpers import get_today_ist, utc_now

    today = get_today_ist()

    if appointment_type:
        from app.schemas.appointment_schema import normalize_and_validate_appointment_type
        appointment_type = normalize_and_validate_appointment_type(appointment_type)

    data, media_type = await AppointmentService(db).export_appointments(
        format_type=format.value if hasattr(format, "value") else str(format),
        doctor_id=doctor_id,
        department_id=department_id,
        patient_id=patient_id,
        status=status,
        admission_status=admission_status,
        appointment_date=today,
        appointment_type=appointment_type,
        booking_source=booking_source,
        triage_level=triage_level,
        disposition=disposition,
        search=search,
        current_user=current_user,
        x_hospital_id=x_hospital_id,
    )

    timestamp_str = utc_now().strftime("%Y%m%d_%H%M%S")
    ext = "xlsx" if (format == AppointmentExportFormat.EXCEL or str(format).lower() == "excel") else "pdf"
    filename = f"today_appointments_{today.strftime('%Y%m%d')}_{timestamp_str}.{ext}"

    return Response(
        content=data,
        media_type=media_type,
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


@router.get("/upcoming", response_model=APIResponse[List[AppointmentResponse]])
async def upcoming_appointments(
    db: DbSession,
    current_user: CurrentUser,
    limit: int = 20,
    _: User = Depends(require_permission("appointments", "read")),
):
    appointments = await AppointmentService(db).get_upcoming(limit, current_user=current_user)
    return APIResponse(message="Upcoming appointments", data=appointments)


@router.get("/confirmed-visits", response_model=APIResponse[ConfirmedVisitListResponse])
async def confirmed_visits(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    limit: int = 20,
    search: str | None = None,
    doctor_id: int | None = None,
    department_id: int | None = None,
    appointment_date: date | None = None,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.SUPER_ADMIN, UserRole.HOSPITAL_ADMIN, UserRole.DOCTOR)),
    __: User = Depends(require_permission("appointments", "read")),
):
    if page < 1:
        page = 1
    if limit < 1:
        limit = 20
    elif limit > 100:
        limit = 100
        
    if current_user.role and current_user.role.name == UserRole.DOCTOR:
        from app.repositories.doctor_repository import DoctorRepository
        from app.core.exceptions import ForbiddenException
        
        doctor = await DoctorRepository(db).get_by_user_id(current_user.id)
        if not doctor:
            raise ForbiddenException("Doctor record not found")
        doctor_id = doctor.id
        
    result = await AppointmentService(db).get_confirmed_visit_list(
        page=page,
        limit=limit,
        search=search,
        doctor_id=doctor_id,
        department_id=department_id,
        appointment_date=appointment_date,
        current_user=current_user,
    )
    return APIResponse(message="Confirmed visits retrieved", data=result)


@router.post("/reschedule", response_model=APIResponse[AppointmentResponse])
async def reschedule_appointment(
    data: RescheduleRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: AppointmentTenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).reschedule(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment rescheduled", data=appointment)


@router.post("/cancel", response_model=APIResponse[AppointmentResponse])
async def cancel_appointment(
    data: CancelRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: AppointmentTenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).cancel(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment cancelled", data=appointment)


@router.post("/confirm", response_model=APIResponse[AppointmentResponse])
async def confirm_appointment(
    data: ConfirmRequest,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "approve")),
):
    appointment = await AppointmentService(db).confirm(data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment confirmed", data=appointment)

@router.patch("/{appointment_id}/check-in", response_model=APIResponse[AppointmentCheckInResponse])
async def check_in_appointment(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).check_in(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Patient checked in successfully",
        data=AppointmentCheckInResponse(
            id=appointment.id,
            appointment_number=appointment.appointment_number,
            check_in_time=appointment.check_in_time,
            appointment_status=appointment.appointment_status
        )
    )


@router.patch("/{appointment_id}/check-out", response_model=APIResponse[AppointmentCheckOutResponse])
async def check_out_appointment(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).check_out(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Patient checked out successfully",
        data=AppointmentCheckOutResponse(
            id=appointment.id,
            appointment_number=appointment.appointment_number,
            check_out_time=appointment.check_out_time,
            appointment_status=appointment.appointment_status
        )
    )


@router.post("/{appointment_id}/generate-token", response_model=APIResponse[QueueTokenResponse])
async def generate_queue_token(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).generate_queue_token(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Queue token generated successfully",
        data=QueueTokenResponse(
            appointment_id=appointment.id,
            queue_token=appointment.queue_token,
            queue_status=appointment.queue_status
        )
    )


@router.get("/queue", response_model=APIResponse[List[AppointmentResponse]])
async def get_today_queue(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "read")),
):
    appointments = await AppointmentService(db).get_today_queue(current_user=current_user)
    return APIResponse(
        message="Today's queue retrieved successfully",
        data=[AppointmentResponse.model_validate(a) for a in appointments]
    )


@router.get("/queue/current", response_model=APIResponse[AppointmentResponse | None])
async def get_current_queue(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "read")),
):
    appointment = await AppointmentService(db).get_current_queue(current_user=current_user)
    return APIResponse(
        message="Current queue item retrieved successfully",
        data=AppointmentResponse.model_validate(appointment) if appointment else None
    )


@router.patch("/queue/{appointment_id}/call", response_model=APIResponse[QueueStatusResponse])
async def call_next_token(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).call_next_token(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Next token called successfully",
        data=QueueStatusResponse(
            appointment_id=appointment.id,
            queue_token=appointment.queue_token,
            queue_status=appointment.queue_status
        )
    )


@router.patch("/queue/{appointment_id}/complete", response_model=APIResponse[QueueStatusResponse])
async def complete_token(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).complete_token(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Token completed successfully",
        data=QueueStatusResponse(
            appointment_id=appointment.id,
            queue_token=appointment.queue_token,
            queue_status=appointment.queue_status
        )
    )


@router.patch("/queue/{appointment_id}/skip", response_model=APIResponse[QueueStatusResponse])
async def skip_token(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.DOCTOR, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    appointment = await AppointmentService(db).skip_token(appointment_id, current_user.id, current_user=current_user)
    return APIResponse(
        message="Token skipped successfully",
        data=QueueStatusResponse(
            appointment_id=appointment.id,
            queue_token=appointment.queue_token,
            queue_status=appointment.queue_status
        )
    )


@router.get("/pending-admissions", response_model=APIResponse[List[PendingAdmissionItem]])
async def get_pending_admissions(
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.RECEPTIONIST, UserRole.NURSE, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN, UserRole.DOCTOR)),
    __: User = Depends(require_permission("appointments", "read")),
):
    result = await AppointmentService(db).get_pending_admissions(current_user=current_user)
    return APIResponse(message="Pending admissions retrieved successfully", data=result)


@router.post("/{appointment_id}/admit", response_model=APIResponse[AdmitRecommendationResponse])
async def recommend_admission(
    appointment_id: int,
    data: AdmitRecommendationRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.DOCTOR, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN, UserRole.RECEPTIONIST)),
    __: User = Depends(require_permission("appointments", "update")),
):
    result = await AppointmentService(db).recommend_admission(appointment_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Admission recommended successfully", data=result)


@router.patch("/{appointment_id}/triage", response_model=APIResponse[AppointmentResponse])
async def update_appointment_triage(
    appointment_id: int,
    data: EmergencyTriageRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.NURSE, UserRole.DOCTOR, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN, UserRole.RECEPTIONIST)),
    __: User = Depends(require_permission("appointments", "update")),
):
    """
    Nurse or Doctor records/updates ESI Triage Level (1-5) and triage assessment notes.
    """
    result = await AppointmentService(db).update_triage(appointment_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Triage level updated successfully", data=result)


@router.patch("/{appointment_id}/disposition", response_model=APIResponse[AppointmentResponse])
async def update_appointment_disposition(
    appointment_id: int,
    data: EmergencyDispositionRequest,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_roles(UserRole.DOCTOR, UserRole.HOSPITAL_ADMIN, UserRole.SUPER_ADMIN)),
    __: User = Depends(require_permission("appointments", "update")),
):
    """
    Doctor sets final clinical disposition (ADMIT / REFER / DISCHARGE / OBSERVED) with referral details.
    """
    result = await AppointmentService(db).update_disposition(appointment_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Disposition updated successfully", data=result)


@router.get("/{appointment_id}/token", response_model=APIResponse[TokenResponse])
async def get_appointment_token(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("appointments", "read")),
):
    token = await AppointmentService(db).get_token(appointment_id, current_user=current_user)
    return APIResponse(message="Token retrieved", data=token)


@router.get("/{appointment_id}", response_model=APIResponse[AppointmentResponse])
async def get_appointment(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("appointments", "read")),
):
    appointment = await AppointmentService(db).get_by_id(appointment_id, current_user=current_user)
    return APIResponse(message="Appointment retrieved", data=appointment)


@router.get("/{appointment_id}/download")
async def download_appointment(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("appointments", "read")),
):
    from fastapi import Response
    pdf_bytes = await AppointmentService(db).download_appointment_pdf(appointment_id, current_user=current_user)
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f"attachment; filename=appointment_{appointment_id}.pdf"}
    )


@router.put("/{appointment_id}", response_model=APIResponse[AppointmentResponse])
async def update_appointment(
    appointment_id: int,
    data: AppointmentUpdate,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: AppointmentTenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "update")),
):
    validate_tenant_body_match(getattr(data, "hospital_id", None), hospital_id)
    appointment = await AppointmentService(db).update(appointment_id, data, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment updated", data=appointment)


@router.delete("/{appointment_id}", response_model=APIResponse[MessageResponse])
async def delete_appointment(
    appointment_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("appointments", "delete")),
):
    await AppointmentService(db).delete(appointment_id, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Appointment deleted", data=MessageResponse(message="Deleted"))
