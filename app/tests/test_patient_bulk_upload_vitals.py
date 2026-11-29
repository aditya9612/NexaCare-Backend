import pytest
import openpyxl
from io import BytesIO
from unittest.mock import AsyncMock, MagicMock
from datetime import date
from pydantic import ValidationError

from app.schemas.patient_schema import PatientCreate, PatientUpdate, PatientResponse
from app.services.patient_service import PatientService
from app.models.patient_model import Patient


def test_patient_create_schema_valid_weight_and_bp():
    data = {
        "first_name": "Rohan",
        "last_name": "Sharma",
        "gender": "Male",
        "dob": date(1990, 1, 1),
        "blood_group": "B+",
        "diagnosis": "Healthy checkup",
        "weight": 72.5,
        "blood_pressure": "120/80",
    }
    patient_create = PatientCreate(**data)
    assert patient_create.weight == 72.5
    assert patient_create.blood_pressure == "120/80"


def test_patient_create_schema_optional_weight_and_bp():
    data = {
        "first_name": "Priya",
        "last_name": "Patil",
        "gender": "Female",
        "diagnosis": "Consultation",
    }
    patient_create = PatientCreate(**data)
    assert patient_create.weight is None
    assert patient_create.blood_pressure is None


def test_patient_create_schema_invalid_weight():
    with pytest.raises(ValidationError) as exc:
        PatientCreate(
            first_name="Rohan",
            last_name="Sharma",
            diagnosis="Routine",
            weight=-5.0,
        )
    assert "Weight must be greater than 0" in str(exc.value)

    with pytest.raises(ValidationError) as exc2:
        PatientCreate(
            first_name="Rohan",
            last_name="Sharma",
            diagnosis="Routine",
            weight=600.0,
        )
    assert "Weight cannot exceed 500 kg" in str(exc2.value)


def test_patient_create_schema_invalid_bp():
    with pytest.raises(ValidationError) as exc:
        PatientCreate(
            first_name="Rohan",
            last_name="Sharma",
            diagnosis="Routine",
            blood_pressure="A" * 25,
        )
    assert "Blood pressure cannot exceed 20 characters" in str(exc.value)


@pytest.mark.asyncio
async def test_generate_patient_bulk_template_contains_weight_and_bp():
    mock_db = AsyncMock()
    service = PatientService(mock_db)

    stream = await service.generate_patient_bulk_template()
    wb = openpyxl.load_workbook(stream)
    ws = wb.active

    headers = [cell.value for cell in ws[1]]
    assert "Weight (kg)" in headers
    assert "Blood Pressure" in headers

    # Verify sample data row
    sample_row = [cell.value for cell in ws[2]]
    weight_idx = headers.index("Weight (kg)")
    bp_idx = headers.index("Blood Pressure")

    assert sample_row[weight_idx] == 70.5
    assert sample_row[bp_idx] == "120/80"


@pytest.mark.asyncio
async def test_import_patients_from_excel_with_vitals():
    mock_db = AsyncMock()
    service = PatientService(mock_db)
    service.create = AsyncMock()

    # Create in-memory workbook
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([
        "First Name *", "Last Name *", "Gender", "Diagnosis *",
        "Weight (kg)", "Blood Pressure", "Phone", "Email"
    ])
    ws.append([
        "Amit", "Kumar", "Male", "Checkup",
        75.5, "130/85", "9876543210", "amit@example.com"
    ])
    ws.append([
        "Sunita", "Verma", "Female", "General",
        None, None, "9876543211", "sunita@example.com"
    ])

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)

    mock_file = AsyncMock()
    mock_file.read.return_value = stream.getvalue()

    result = await service.import_patients_from_excel(
        file=mock_file,
        user_id=1,
    )

    assert result["total_rows"] == 2
    assert result["created"] == 2
    assert result["failed"] == 0
    assert result["errors"] == []

    assert service.create.call_count == 2
    # Verify first patient created with weight and blood_pressure
    first_call_arg = service.create.call_args_list[0][0][0]
    assert isinstance(first_call_arg, PatientCreate)
    assert first_call_arg.first_name == "Amit"
    assert first_call_arg.weight == 75.5
    assert first_call_arg.blood_pressure == "130/85"

    # Verify second patient created with None for weight and blood_pressure
    second_call_arg = service.create.call_args_list[1][0][0]
    assert isinstance(second_call_arg, PatientCreate)
    assert second_call_arg.first_name == "Sunita"
    assert second_call_arg.weight is None
    assert second_call_arg.blood_pressure is None


@pytest.mark.asyncio
async def test_import_patients_from_excel_invalid_weight():
    mock_db = AsyncMock()
    service = PatientService(mock_db)
    service.create = AsyncMock()

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([
        "First Name *", "Last Name *", "Gender", "Diagnosis *",
        "Weight (kg)", "Blood Pressure"
    ])
    ws.append([
        "Invalid", "Patient", "Male", "Checkup",
        "not_a_number", "120/80"
    ])

    stream = BytesIO()
    wb.save(stream)
    stream.seek(0)

    mock_file = AsyncMock()
    mock_file.read.return_value = stream.getvalue()

    result = await service.import_patients_from_excel(
        file=mock_file,
        user_id=1,
    )

    assert result["total_rows"] == 1
    assert result["created"] == 0
    assert result["failed"] == 1
    assert len(result["errors"]) == 1
    assert "weight" in result["errors"][0]["error"].lower()


@pytest.mark.asyncio
async def test_bulk_template_and_import_support_history_with_legacy_compatibility():
    mock_db = AsyncMock()
    service = PatientService(mock_db)
    service.create = AsyncMock()

    # 1. Generated template includes Personal History & Family History while keeping Weight/BP
    stream = await service.generate_patient_bulk_template()
    wb = openpyxl.load_workbook(stream)
    ws = wb.active
    headers = [cell.value for cell in ws[1]]
    assert "Personal History" in headers
    assert "Family History" in headers
    assert "Weight (kg)" in headers
    assert "Blood Pressure" in headers

    # 2. Import Excel with new history columns
    wb_new = openpyxl.Workbook()
    ws_new = wb_new.active
    ws_new.append(["First Name *", "Last Name *", "Diagnosis *", "Personal History", "Family History", "Phone"])
    ws_new.append(["Meera", "Joshi", "Fever", "Non-smoker", "Mother: Asthma", "9876500001"])
    buf_new = BytesIO()
    wb_new.save(buf_new)
    buf_new.seek(0)
    mock_file_new = AsyncMock()
    mock_file_new.read.return_value = buf_new.getvalue()

    res_new = await service.import_patients_from_excel(file=mock_file_new, user_id=1)
    assert res_new["created"] == 1
    assert res_new["failed"] == 0
    created_new = service.create.call_args_list[-1][0][0]
    assert created_new.personal_history == "Non-smoker"
    assert created_new.family_history == "Mother: Asthma"

    # 3. Older Excel template without history columns remains 100% compatible
    wb_old = openpyxl.Workbook()
    ws_old = wb_old.active
    ws_old.append(["First Name *", "Last Name *", "Diagnosis *", "Phone"])
    ws_old.append(["Kiran", "Desai", "Cough", "9876500002"])
    buf_old = BytesIO()
    wb_old.save(buf_old)
    buf_old.seek(0)
    mock_file_old = AsyncMock()
    mock_file_old.read.return_value = buf_old.getvalue()

    res_old = await service.import_patients_from_excel(file=mock_file_old, user_id=1)
    assert res_old["created"] == 1
    assert res_old["failed"] == 0
    created_old = service.create.call_args_list[-1][0][0]
    assert created_old.personal_history is None
    assert created_old.family_history is None


@pytest.mark.asyncio
async def test_export_patients_excel_and_pdf_in_memory_preserves_columns_and_adds_history():
    from datetime import datetime
    from unittest.mock import patch
    from app.services.branding_resolver_service import HospitalBrandingContext

    mock_db = AsyncMock()
    service = PatientService(mock_db)
    p = Patient(
        id=901,
        patient_code="PAT-901",
        first_name="Asha",
        last_name=" Kulkarni",
        gender="Female",
        dob=date(1992, 3, 14),
        blood_group="O+",
        weight=62.0,
        blood_pressure="118/76",
        phone="9876543210",
        email="asha@example.com",
        address="10 MG Road",
        city="Pune",
        state="Maharashtra",
        pincode="411001",
        diagnosis="Migraine",
        personal_history="=cmd_non_smoker",
        family_history="Mother: Migraine",
        status="active",
        created_at=datetime(2026, 11, 20, 10, 0),
    )
    service.repo.list_all = AsyncMock(return_value=[p])
    branding = HospitalBrandingContext(
        hospital_id=1,
        hospital_name="Mock Export Hospital",
        hospital_address="Pune",
        hospital_phone="+91-20-11112222",
        hospital_email="care@mock.example",
    )

    class _AdminRole:
        name = "hospital_admin"

    class _Admin:
        id = 1
        hospital_id = 1
        role = _AdminRole()

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=branding)):
        excel_stream, excel_mime = await service.export_patients("excel", current_user=_Admin(), hospital_id=1)
        pdf_bytes, pdf_mime = await service.export_patients("pdf", current_user=_Admin(), hospital_id=1)

    assert excel_mime == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    wb = openpyxl.load_workbook(excel_stream)
    ws = wb.active
    assert ws.cell(row=5, column=1).value == "Sr. No."
    assert ws.cell(row=5, column=7).value == "Weight (kg)"
    assert ws.cell(row=5, column=8).value == "Blood Pressure"
    assert ws.cell(row=5, column=15).value == "Personal History"
    assert ws.cell(row=5, column=16).value == "Family History"
    assert ws.cell(row=6, column=7).value == 62.0
    assert ws.cell(row=6, column=8).value == "118/76"
    assert ws.cell(row=6, column=15).value == "'=cmd_non_smoker"
    assert ws.cell(row=6, column=16).value == "Mother: Migraine"

    assert pdf_mime == "application/pdf"
    assert isinstance(pdf_bytes, bytes) and pdf_bytes.startswith(b"%PDF")

