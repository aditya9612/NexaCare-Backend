from typing import List, Optional
from datetime import date

from fastapi import APIRouter, BackgroundTasks, Depends, File, Header, Path, UploadFile, Query, Form, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from app.core.constants import UserRole
from app.core.dependencies import (
    CurrentUser,
    DbSession,
    TenantWriteHospitalId,
    require_permission,
    resolve_tenant_id,
    validate_tenant_body_match,
)
from app.models.user_model import User
from app.schemas.common_schema import APIResponse, MessageResponse
from app.schemas.patient_schema import (
    FamilyMemberCreate,
    FamilyMemberResponse,
    PatientCreate,
    PatientDocumentResponse,
    PatientResponse,
    PatientCreateResponse,
    PatientUpdate,
    PatientFilterQuery,
    PatientDocumentCreate,
    PatientListResponse,
    PatientBarcodeScanResponse,
    PatientBulkUploadJobResponse,
    PatientBulkUploadJobSummaryResponse,
    PatientBulkUploadQueuedResponse,
    PatientScanBarcodeRequest,
    PatientScanBarcodeResponse,
)
from app.schemas.referrer_schema import ReferrerInlineCreate
from app.schemas.clinical_record_schema import ClinicalRecordResponse
from app.services.patient_service import PatientService
from app.utils.pagination import PaginatedResult

router = APIRouter()


@router.post(
    "",
    response_model=APIResponse[PatientCreateResponse],
    status_code=201,
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "first_name": {"type": "string"},
                            "last_name": {"type": "string"},
                            "gender": {"type": "string"},
                            "dob": {"type": "string", "format": "date"},
                            "blood_group": {"type": "string"},
                            "marital_status": {"type": "string"},
                            "phone": {"type": "string"},
                            "email": {"type": "string", "format": "email"},
                            "address": {"type": "string"},
                            "city": {"type": "string"},
                            "state": {"type": "string"},
                            "pincode": {"type": "string"},
                            "emergency_contact_name": {"type": "string"},
                            "emergency_contact_number": {"type": "string"},
                            "allergies": {"type": "string"},
                            "medical_history": {"type": "string"},
                            "chronic_disease": {"type": "string"},
                            "personal_history": {"type": "string"},
                            "family_history": {"type": "string"},
                            "diagnosis": {"type": "string"},
                            "weight": {"type": "number"},
                            "blood_pressure": {"type": "string"},
                            "insurance_provider": {"type": "string"},
                            "insurance_number": {"type": "string"},
                            "status": {"type": "string"},
                            "preferred_language": {"type": "string"},
                            "referred_by_id": {"type": "integer"},
                            "assigned_doctor_id": {"type": "integer"},
                            "referrer_name": {"type": "string"},
                            "referrer_phone": {"type": "string"},
                            "referrer_type": {"type": "string"},
                            "referral_notes": {"type": "string"},
                            "consent_form": {"type": "string", "format": "binary"},
                        },
                        "required": ["first_name", "last_name", "diagnosis"],
                    }
                }
            }
        }
    }
)
async def create_patient(
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
    first_name: Optional[str] = Form(None),
    last_name: Optional[str] = Form(None),
    gender: Optional[str] = Form(None),
    dob: Optional[date] = Form(None),
    blood_group: Optional[str] = Form(None),
    marital_status: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
    address: Optional[str] = Form(None),
    city: Optional[str] = Form(None),
    state: Optional[str] = Form(None),
    pincode: Optional[str] = Form(None),
    emergency_contact_name: Optional[str] = Form(None),
    emergency_contact_number: Optional[str] = Form(None),
    allergies: Optional[str] = Form(None),
    medical_history: Optional[str] = Form(None),
    chronic_disease: Optional[str] = Form(None),
    personal_history: Optional[str] = Form(None),
    family_history: Optional[str] = Form(None),
    diagnosis: Optional[str] = Form(None),
    weight: Optional[float] = Form(None),
    blood_pressure: Optional[str] = Form(None),
    insurance_provider: Optional[str] = Form(None),
    insurance_number: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    preferred_language: Optional[str] = Form(None),
    referred_by_id: Optional[int] = Form(None),
    assigned_doctor_id: Optional[int] = Form(None),
    referrer_name: Optional[str] = Form(None),
    referrer_phone: Optional[str] = Form(None),
    referrer_type: Optional[str] = Form(None),
    referral_notes: Optional[str] = Form(None),
    consent_form: Optional[UploadFile] = File(None),
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "create")),
):
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            patient_data = PatientCreate(**body)
        except ValidationError as e:
            raise RequestValidationError(e.errors())
        except Exception as e:
            raise HTTPException(
                status_code=422,
                detail=[{"loc": ["body"], "msg": f"Invalid JSON payload: {str(e)}", "type": "json_invalid"}]
            )
        consent_file = None
    else:
        # Check required fields manually for Form/Multipart request
        missing_fields = []
        if not first_name:
            missing_fields.append({"type": "missing", "loc": ["body", "first_name"], "msg": "Field required", "input": None})
        if not last_name:
            missing_fields.append({"type": "missing", "loc": ["body", "last_name"], "msg": "Field required", "input": None})
        if not diagnosis:
            missing_fields.append({"type": "missing", "loc": ["body", "diagnosis"], "msg": "Field required", "input": None})
            
        if missing_fields:
            raise HTTPException(status_code=422, detail=missing_fields)

        try:
            patient_data = PatientCreate(
                first_name=first_name,
                last_name=last_name,
                gender=gender,
                dob=dob,
                blood_group=blood_group,
                marital_status=marital_status,
                phone=phone,
                email=email,
                address=address,
                city=city,
                state=state,
                pincode=pincode,
                emergency_contact_name=emergency_contact_name,
                emergency_contact_number=emergency_contact_number,
                allergies=allergies,
                medical_history=medical_history,
                chronic_disease=chronic_disease,
                personal_history=personal_history,
                family_history=family_history,
                diagnosis=diagnosis,
                weight=weight,
                blood_pressure=blood_pressure,
                insurance_provider=insurance_provider,
                insurance_number=insurance_number,
                status=status or "active",
                preferred_language=preferred_language,
                referred_by_id=referred_by_id,
                assigned_doctor_id=assigned_doctor_id,
                referred_by=(
                    ReferrerInlineCreate(
                        name=referrer_name,
                        phone=referrer_phone,
                        type=referrer_type,
                    )
                    if referrer_name
                    else None
                ),
                referral_notes=referral_notes,
            )
        except ValidationError as e:
            raise RequestValidationError(e.errors())
        consent_file = consent_form

    validate_tenant_body_match(getattr(patient_data, "hospital_id", None), hospital_id)
    patient = await PatientService(db).create(
        patient_data,
        current_user.id,
        consent_file=consent_file,
        current_user=current_user,
        hospital_id=hospital_id,
        notify_admins=True,
    )
    return APIResponse(message="Patient created", data=patient)


@router.get("", response_model=APIResponse[PatientListResponse])
async def list_patients(
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    start_date: date | None = Query(None, description="Start date (YYYY-MM-DD)"),
    end_date: date | None = Query(None, description="End date (YYYY-MM-DD)"),
    doctor_id: int | None = Query(None, description="Filter patients by doctor ID", ge=1),
    status: str | None = Query(None, description="Filter patients by status (e.g. active, inactive)"),
    blood_group: str | None = Query(None, description="Filter patients by blood group (e.g. A+, B+, O+, AB+, etc.)"),
    gender: str | None = Query(None, description="Filter patients by gender (e.g. Male, Female, Other)"),
    search: str | None = Query(None, description="Search patients by name, code, phone, or email"),
    q: str | None = Query(None, description="Search query alias (same as search)"),
    referred_by_id: int | None = Query(None, description="Filter patients by referrer ID", ge=1),
    _: User = Depends(require_permission("patients", "read")),
):
    search_query = search if search is not None else q
    result = await PatientService(db).list_patients(
        page=page,
        size=size,
        sort_by=sort_by,
        sort_order=sort_order,
        start_date=start_date,
        end_date=end_date,
        doctor_id=doctor_id,
        status=status,
        blood_group=blood_group,
        gender=gender,
        search=search_query,
        referred_by_id=referred_by_id,
        current_user=current_user,
    )
    return APIResponse(message="Patients retrieved", data=result)


@router.get("/search", response_model=APIResponse[PaginatedResult[PatientResponse]])
async def search_patients(
    q: str,
    db: DbSession,
    current_user: CurrentUser,
    page: int = 1,
    size: int = 20,
    _: User = Depends(require_permission("patients", "read")),
):
    result = await PatientService(db).search(q, page=page, size=size, current_user=current_user)
    return APIResponse(message="Search results", data=result)


def get_patient_filter_query(
    gender: str | None = None,
    blood_group: str | None = None,
    status: str | None = None,
    page: int = 1,
    size: int = 20,
) -> PatientFilterQuery:
    try:
        return PatientFilterQuery(
            gender=gender,
            blood_group=blood_group,
            status=status,
            page=page,
            size=size,
        )
    except ValidationError as e:
        raise RequestValidationError(e.errors())


@router.get("/filter", response_model=APIResponse[PaginatedResult[PatientResponse]])
async def filter_patients(
    db: DbSession,
    current_user: CurrentUser,
    params: PatientFilterQuery = Depends(get_patient_filter_query),
    _: User = Depends(require_permission("patients", "read")),
):
    result = await PatientService(db).filter_patients(
        gender=params.gender,
        blood_group=params.blood_group,
        status=params.status,
        page=params.page,
        size=params.size,
        current_user=current_user,
    )
    return APIResponse(message="Filtered patients", data=result)


from enum import Enum

class PatientExportFormat(str, Enum):
    EXCEL = "excel"
    PDF = "pdf"


@router.get("/bulk-template")
async def download_bulk_template(
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: Optional[int] = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("patients", "read")),
):
    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if (current_user and current_user.role and hasattr(current_user.role, "name")) else ""
    role_norm = str(role_name or "").strip().lower().replace("_", " ")
    if role_norm != UserRole.SUPER_ADMIN.lower():
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    stream = await PatientService(db).generate_patient_bulk_template(hospital_id=target_hospital_id)
    from fastapi.responses import Response
    return Response(
        content=stream.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": "attachment; filename=patients_bulk_template.xlsx"}
    )


@router.post("/bulk-upload", response_model=APIResponse[PatientBulkUploadQueuedResponse], status_code=202)
async def upload_patients_bulk(
    background_tasks: BackgroundTasks,
    db: DbSession,
    current_user: CurrentUser,
    file: UploadFile = File(...),
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "create")),
):
    if not (file.filename or "").lower().endswith(".xlsx"):
        raise HTTPException(
            status_code=400,
            detail="Unsupported file format. Only .xlsx files are supported."
        )

    result = await PatientService(db).enqueue_bulk_upload(
        file,
        current_user.id,
        current_user=current_user,
        hospital_id=hospital_id,
        background_tasks=background_tasks,
    )
    return APIResponse(message="Patients bulk upload queued for background processing", data=result)


@router.get("/bulk-upload/jobs", response_model=APIResponse[PaginatedResult[PatientBulkUploadJobSummaryResponse]])
async def list_bulk_upload_jobs(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    hospital_id: Optional[int] = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("patients", "read")),
):
    result = await PatientService(db).list_bulk_upload_jobs(
        page=page,
        size=size,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Bulk upload jobs retrieved", data=result)


@router.get("/bulk-upload/{job_id}", response_model=APIResponse[PatientBulkUploadJobResponse])
async def get_bulk_upload_job_status(
    job_id: str,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: Optional[int] = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("patients", "read")),
):
    result = await PatientService(db).get_bulk_upload_job(
        job_id,
        current_user=current_user,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Bulk upload job status retrieved", data=result)


@router.get("/export")
async def export_patients(
    db: DbSession,
    current_user: CurrentUser,
    format: PatientExportFormat = Query(PatientExportFormat.EXCEL),
    status: Optional[str] = Query(None),
    hospital_id: Optional[int] = Query(None, description="Hospital ID (for Super Admin override)"),
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import StreamingResponse, Response
    if status is not None:
        try:
            from app.schemas.patient_schema import validate_status_field
            status = validate_status_field(status)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    tenant_hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if (current_user and current_user.role and hasattr(current_user.role, "name")) else ""
    role_norm = str(role_name or "").strip().lower().replace("_", " ")
    if role_norm != UserRole.SUPER_ADMIN.lower():
        target_hospital_id = tenant_hospital_id
    else:
        target_hospital_id = hospital_id if hospital_id is not None else tenant_hospital_id

    data, media_type = await PatientService(db).export_patients(
        format.value,
        status,
        current_user=current_user,
        hospital_id=target_hospital_id,
    )

    if format == PatientExportFormat.EXCEL:
        return StreamingResponse(
            data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment; filename=patients_export.xlsx"}
        )
    else:
        return Response(
            content=data,
            media_type=media_type,
            headers={"Content-Disposition": "attachment; filename=patients_export.pdf"}
        )


@router.post("/scan-barcode", response_model=APIResponse[PatientScanBarcodeResponse])
async def scan_patient_barcode(
    payload: PatientScanBarcodeRequest,
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("patients", "read")),
):
    data = await PatientService(db).scan_barcode(
        payload.barcode,
        current_user=current_user,
        hospital_id=x_hospital_id,
    )
    return APIResponse(message="Patient found successfully", data=data)


@router.get("/barcode/{barcode_number}", response_model=APIResponse[PatientBarcodeScanResponse])
async def get_patient_by_barcode(
    barcode_number: str,
    db: DbSession,
    current_user: CurrentUser,
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("patients", "read")),
):
    data = await PatientService(db).get_by_barcode(
        barcode_number,
        current_user=current_user,
        hospital_id=x_hospital_id,
    )
    return APIResponse(message="Patient barcode scanned successfully", data=data)


@router.get("/{patient_id}", response_model=APIResponse[PatientResponse])
async def get_patient(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    patient = await PatientService(db).get_by_id(patient_id, current_user=current_user)
    return APIResponse(message="Patient retrieved", data=patient)


@router.get("/{patient_id}/barcode/image")
async def get_patient_barcode_image(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    download: bool = Query(False, description="Set true to download as attachment"),
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import Response

    png_bytes, barcode_val = await PatientService(db).get_barcode_png(
        patient_id,
        current_user=current_user,
        hospital_id=x_hospital_id,
    )
    disposition = "attachment" if download else "inline"
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={"Content-Disposition": f'{disposition}; filename="{barcode_val}.png"'},
    )


@router.get("/{patient_id}/id-card")
async def get_patient_id_card(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    download: bool = Query(False, description="Set true to download as attachment"),
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import Response

    pdf_bytes, barcode_val = await PatientService(db).generate_patient_id_card_pdf(
        patient_id,
        current_user=current_user,
        hospital_id=x_hospital_id,
    )
    disposition = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="patient_id_card_{barcode_val}.pdf"'},
    )


@router.get("/{patient_id}/pdf")
async def download_patient_registration_pdf(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: int = Path(..., gt=0, description="Saved patient ID"),
    download: bool = Query(True, description="Set true to download as attachment"),
    x_hospital_id: Optional[int] = Header(None, alias="X-Hospital-Id"),
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import Response

    pdf_bytes, filename = await PatientService(db).generate_patient_registration_pdf(
        patient_id,
        current_user=current_user,
        hospital_id=x_hospital_id,
    )
    disposition = "attachment" if download else "inline"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'{disposition}; filename="{filename}"'},
    )


@router.put(
    "/{patient_id}",
    response_model=APIResponse[PatientResponse],
    openapi_extra={
        "requestBody": {
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "first_name": {"type": "string"},
                            "last_name": {"type": "string"},
                            "gender": {"type": "string"},
                            "dob": {"type": "string", "format": "date"},
                            "blood_group": {"type": "string"},
                            "marital_status": {"type": "string"},
                            "phone": {"type": "string"},
                            "email": {"type": "string", "format": "email"},
                            "address": {"type": "string"},
                            "city": {"type": "string"},
                            "state": {"type": "string"},
                            "pincode": {"type": "string"},
                            "emergency_contact_name": {"type": "string"},
                            "emergency_contact_number": {"type": "string"},
                            "allergies": {"type": "string"},
                            "medical_history": {"type": "string"},
                            "chronic_disease": {"type": "string"},
                            "personal_history": {"type": "string"},
                            "family_history": {"type": "string"},
                            "diagnosis": {"type": "string"},
                            "weight": {"type": "number"},
                            "blood_pressure": {"type": "string"},
                            "insurance_provider": {"type": "string"},
                            "insurance_number": {"type": "string"},
                            "status": {"type": "string"},
                            "preferred_language": {"type": "string"},
                            "referred_by_id": {"type": "integer"},
                            "assigned_doctor_id": {"type": "integer"},
                            "referrer_name": {"type": "string"},
                            "referrer_phone": {"type": "string"},
                            "referrer_type": {"type": "string"},
                            "referral_notes": {"type": "string"},
                            "consent_form": {"type": "string", "format": "binary"}
                        }
                    }
                }
            }
        }
    }
)
async def update_patient(
    patient_id: int,
    request: Request,
    db: DbSession,
    current_user: CurrentUser,
    first_name: Optional[str] = Form(None),
    last_name: Optional[str] = Form(None),
    gender: Optional[str] = Form(None),
    dob: Optional[date] = Form(None),
    blood_group: Optional[str] = Form(None),
    marital_status: Optional[str] = Form(None),
    phone: Optional[str] = Form(None),
    email: Optional[str] = Form(None),
    address: Optional[str] = Form(None),
    city: Optional[str] = Form(None),
    state: Optional[str] = Form(None),
    pincode: Optional[str] = Form(None),
    emergency_contact_name: Optional[str] = Form(None),
    emergency_contact_number: Optional[str] = Form(None),
    allergies: Optional[str] = Form(None),
    medical_history: Optional[str] = Form(None),
    chronic_disease: Optional[str] = Form(None),
    personal_history: Optional[str] = Form(None),
    family_history: Optional[str] = Form(None),
    diagnosis: Optional[str] = Form(None),
    weight: Optional[float] = Form(None),
    blood_pressure: Optional[str] = Form(None),
    insurance_provider: Optional[str] = Form(None),
    insurance_number: Optional[str] = Form(None),
    status: Optional[str] = Form(None),
    preferred_language: Optional[str] = Form(None),
    referred_by_id: Optional[int] = Form(None),
    assigned_doctor_id: Optional[int] = Form(None),
    referrer_name: Optional[str] = Form(None),
    referrer_phone: Optional[str] = Form(None),
    referrer_type: Optional[str] = Form(None),
    referral_notes: Optional[str] = Form(None),
    consent_form: Optional[UploadFile] = File(None),
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "update")),
):
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
            patient_data = PatientUpdate(**body)
        except ValidationError as e:
            raise RequestValidationError(e.errors())
        except Exception as e:
            raise HTTPException(
                status_code=422,
                detail=[{"loc": ["body"], "msg": f"Invalid JSON payload: {str(e)}", "type": "json_invalid"}]
            )
    else:
        try:
            form_fields = {
                "first_name": first_name,
                "last_name": last_name,
                "gender": gender,
                "dob": dob,
                "blood_group": blood_group,
                "marital_status": marital_status,
                "phone": phone,
                "email": email,
                "address": address,
                "city": city,
                "state": state,
                "pincode": pincode,
                "emergency_contact_name": emergency_contact_name,
                "emergency_contact_number": emergency_contact_number,
                "allergies": allergies,
                "medical_history": medical_history,
                "chronic_disease": chronic_disease,
                "personal_history": personal_history,
                "family_history": family_history,
                "diagnosis": diagnosis,
                "weight": weight,
                "blood_pressure": blood_pressure,
                "insurance_provider": insurance_provider,
                "insurance_number": insurance_number,
                "status": status,
                "preferred_language": preferred_language,
                "referred_by_id": referred_by_id,
                "referral_notes": referral_notes,
            }
            filtered_fields = {k: v for k, v in form_fields.items() if v is not None}
            if referrer_name:
                filtered_fields["referred_by"] = ReferrerInlineCreate(
                    name=referrer_name,
                    phone=referrer_phone,
                    type=referrer_type,
                )
            patient_data = PatientUpdate(**filtered_fields)
        except ValidationError as e:
            raise RequestValidationError(e.errors())

    validate_tenant_body_match(getattr(patient_data, "hospital_id", None), hospital_id)
    patient = await PatientService(db).update(patient_id, patient_data, current_user.id, current_user=current_user, hospital_id=hospital_id)

    if consent_form:
        from app.utils.file_upload import save_upload_file
        from app.core.config import settings
        from app.models.patient_model import PatientDocument
        from app.repositories.patient_repository import PatientRepository

        file_path = await save_upload_file(consent_form, settings.UPLOAD_DIR)
        doc = PatientDocument(
            patient_id=patient_id,
            hospital_id=hospital_id,
            document_name=consent_form.filename or "consent_form",
            document_type="Consent Form",
            file_path=file_path,
            uploaded_by=current_user.id,
        )
        await PatientRepository(db).add_document(doc)

    return APIResponse(message="Patient updated", data=patient)


@router.delete("/{patient_id}", response_model=APIResponse[MessageResponse])
async def delete_patient(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "delete")),
):
    await PatientService(db).delete(patient_id, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Patient deleted", data=MessageResponse(message="Soft deleted"))


@router.get("/{patient_id}/appointments", response_model=APIResponse[List])
async def patient_appointments(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    from app.schemas.appointment_schema import AppointmentResponse

    appointments = await PatientService(db).get_appointments(patient_id, current_user=current_user)
    return APIResponse(message="Appointments retrieved", data=appointments)


@router.get("/{patient_id}/history", response_model=APIResponse[List])
async def patient_history(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    history = await PatientService(db).get_history(patient_id, current_user=current_user)
    return APIResponse(message="Visit history retrieved", data=history)


@router.post("/{patient_id}/documents", response_model=APIResponse[PatientDocumentResponse], status_code=201)
async def upload_document(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    request: Request,
    file: UploadFile = File(...),
    document_type: str = Form("general"),
    hospital_id: TenantWriteHospitalId = None,
    _: User = Depends(require_permission("patients", "update")),
):
    # Extract raw value from form to distinguish between omitted and explicitly empty/whitespace values
    form_data = await request.form()
    raw_document_type = form_data.get("document_type")
    
    val_to_check = raw_document_type if raw_document_type is not None else "General"
    
    try:
        validated = PatientDocumentCreate(document_type=val_to_check)
        document_type = validated.document_type
    except ValidationError as e:
        raise RequestValidationError(e.errors())

    doc = await PatientService(db).upload_document(patient_id, file, document_type, current_user.id, current_user=current_user, hospital_id=hospital_id)
    return APIResponse(message="Document uploaded", data=doc)


@router.get("/{patient_id}/documents", response_model=APIResponse[List[PatientDocumentResponse]])
async def list_documents(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    docs = await PatientService(db).list_documents(patient_id, current_user=current_user)
    return APIResponse(message="Documents retrieved", data=docs)


def _resolve_document_file_path(stored_path: str) -> str | None:
    import os
    from app.core.config import settings

    candidates = [
        stored_path,
        os.path.join(settings.UPLOAD_DIR, "secure", os.path.basename(stored_path)),
        os.path.join(settings.UPLOAD_DIR, "patients", os.path.basename(stored_path)),
        os.path.join(settings.UPLOAD_DIR, stored_path.lstrip("/\\")),
    ]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None


@router.get("/documents/download")
async def download_document(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: Optional[int] = None,
    document_id: Optional[int] = None,
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import FileResponse
    from app.core.exceptions import NotFoundException
    
    if patient_id is None or document_id is None:
        return APIResponse(
            success=True,
            message="No document identifiers provided",
            data=None
        )
        
    doc = await PatientService(db).get_document(patient_id, document_id, current_user=current_user)
    resolved_path = _resolve_document_file_path(doc.file_path)
    if not resolved_path:
        raise NotFoundException("Document file not found on disk")
        
    return FileResponse(
        path=resolved_path,
        filename=doc.document_name,
        media_type="application/octet-stream"
    )


@router.get("/{patient_id}/documents/{document_id}/download")
async def download_patient_document_by_path(
    patient_id: int,
    document_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    from fastapi.responses import FileResponse
    from app.core.exceptions import NotFoundException
    
    doc = await PatientService(db).get_document(patient_id, document_id, current_user=current_user)
    resolved_path = _resolve_document_file_path(doc.file_path)
    if not resolved_path:
        raise NotFoundException("Document file not found on disk")
        
    return FileResponse(
        path=resolved_path,
        filename=doc.document_name,
        media_type="application/octet-stream"
    )


@router.get("/documents/view")
async def view_document(
    db: DbSession,
    current_user: CurrentUser,
    patient_id: Optional[int] = None,
    document_id: Optional[int] = None,
    _: User = Depends(require_permission("patients", "read")),
):
    import mimetypes
    from fastapi.responses import FileResponse
    from app.core.exceptions import NotFoundException
    
    if patient_id is None or document_id is None:
        return APIResponse(
            success=True,
            message="No document identifiers provided",
            data=None
        )
        
    doc = await PatientService(db).get_document(patient_id, document_id, current_user=current_user)
    resolved_path = _resolve_document_file_path(doc.file_path)
    if not resolved_path:
        raise NotFoundException("Document file not found on disk")
        
    mime_type, _ = mimetypes.guess_type(resolved_path)
    if not mime_type:
        mime_type = "application/octet-stream"
        
    return FileResponse(
        path=resolved_path,
        media_type=mime_type,
        content_disposition_type="inline"
    )


@router.get("/{patient_id}/documents/{document_id}/view")
async def view_patient_document_by_path(
    patient_id: int,
    document_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    import mimetypes
    from fastapi.responses import FileResponse
    from app.core.exceptions import NotFoundException
    
    doc = await PatientService(db).get_document(patient_id, document_id, current_user=current_user)
    resolved_path = _resolve_document_file_path(doc.file_path)
    if not resolved_path:
        raise NotFoundException("Document file not found on disk")
        
    mime_type, _ = mimetypes.guess_type(resolved_path)
    if not mime_type:
        mime_type = "application/octet-stream"
        
    return FileResponse(
        path=doc.file_path,
        media_type=mime_type,
        content_disposition_type="inline"
    )



@router.delete("/{patient_id}/documents/{document_id}", response_model=APIResponse[MessageResponse])
async def delete_document(
    patient_id: int,
    document_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "update")),
):
    await PatientService(db).delete_document(patient_id, document_id, current_user.id, current_user=current_user)
    return APIResponse(message="Document deleted successfully", data=MessageResponse(message="Deleted"))


@router.post("/{patient_id}/family-members", response_model=APIResponse[FamilyMemberResponse], status_code=201)
async def add_family_member(
    patient_id: int,
    data: FamilyMemberCreate,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "update")),
):
    member = await PatientService(db).add_family_member(patient_id, data, current_user.id, current_user=current_user)
    return APIResponse(message="Family member added", data=member)


@router.get("/{patient_id}/family-members", response_model=APIResponse[List[FamilyMemberResponse]])
async def list_family_members(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "read")),
):
    members = await PatientService(db).list_family_members(patient_id, current_user=current_user)
    return APIResponse(message="Family members retrieved", data=members)


@router.delete("/{patient_id}/family-members/{member_id}", response_model=APIResponse[MessageResponse])
async def delete_family_member(
    patient_id: int,
    member_id: int,
    db: DbSession,
    current_user: CurrentUser,
    _: User = Depends(require_permission("patients", "update")),
):
    await PatientService(db).delete_family_member(patient_id, member_id, current_user.id, current_user=current_user)
    return APIResponse(message="Family member deleted successfully", data=MessageResponse(message="Deleted"))


@router.get("/{patient_id}/clinical-records", response_model=APIResponse[PaginatedResult[ClinicalRecordResponse]])
async def list_patient_clinical_records(
    patient_id: int,
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    _: User = Depends(require_permission("patients", "read")),
):
    if current_user and current_user.role and current_user.role.name.lower() == "patient":
        await PatientService(db).get_by_id(patient_id, current_user=current_user)
    hospital_id = resolve_tenant_id(current_user)
    from app.services.clinical_record_service import ClinicalRecordService
    result = await ClinicalRecordService(db).list_records(
        page=page, size=size, patient_id=patient_id, hospital_id=hospital_id, current_user=current_user
    )
    return APIResponse(message="Records fetched successfully", data=result)

