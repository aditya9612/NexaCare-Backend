import pytest
from datetime import date, datetime, time, timezone
from unittest.mock import AsyncMock, MagicMock, patch

from app.core.exceptions import NotFoundException
from app.models.appointment_model import Appointment
from app.models.bed_allocation_model import Bed, Room
from app.models.clinical_record_model import ClinicalRecord
from app.models.department_model import Department
from app.models.discharge_model import Discharge
from app.models.doctor_model import Doctor
from app.models.hospital_model import Hospital
from app.models.lab_model import LabReport, LabTest, TestOrder, TestResult
from app.models.nurse_model import PatientVital
from app.models.patient_model import Patient
from app.services.branding_resolver_service import HospitalBrandingContext
from app.services.discharge_service import DischargeService


def make_mock_discharge(
    discharge_id: int = 1,
    hospital_id: int = 6,
    patient_id: int = 597,
    appointment_id: int = 606,
    doctor_id: int = 1,
    bed_id: int = 12,
    admission_date: datetime = datetime(2026, 11, 20, 10, 30),
    discharge_date: datetime = datetime(2026, 11, 25, 14, 0),
    post_medications: str | None = "Tab Augmentin 625mg 1-0-1 5 days after meal (जेवणानंतर)\nTab Pantocid 40mg 1-0-0 5 days before food (जेवणाआधी)",
    condition_on_discharge: str = "Stable and Afebrile",
    diagnosis_at_discharge: str = "Community Acquired Pneumonia",
    treatment_summary: str = "Treated with IV antibiotics, bronchodilators, and supportive oxygen.",
    home_care_instructions: str = "Adequate rest, steam inhalation, and oral hydration.",
    follow_up_date: date | None = date(2026, 12, 2),
    allergies: str | None = "Sulfa drugs",
) -> Discharge:
    dept = Department(department_id=1, name="Pulmonology")
    doctor = Doctor(
        id=doctor_id,
        first_name="Sujai",
        last_name="Hegde",
        qualification="MD, DNB (Pulmonary Medicine)",
        specialization="Pulmonology",
        license_number="MCI-48201",
        department=dept,
    )
    patient = Patient(
        id=patient_id,
        patient_code="P00000610252",
        first_name="Rahul",
        last_name="Patil",
        gender="Male",
        dob=date(1958, 2, 1),
        phone="9876543210",
        address="102, Shanti Nagar, Pune",
        city="Pune",
        state="Maharashtra",
        allergies=allergies,
        medical_history="Hypertension x 10 years",
        chronic_disease="Type 2 Diabetes Mellitus",
        insurance_provider="Star Health Mediclaim",
    )
    appointment = Appointment(
        id=appointment_id,
        appointment_number="APT-202611266D9DD7",
        admission_number="ADM-2026-606",
        admission_reason="Severe breathlessness, fever and persistent cough",
        symptoms="Productive cough with yellowish sputum",
    )
    room = Room(id=10, number=206, name="Deluxe Ward 206")
    bed = Bed(id=bed_id, name="K206B", room=room)

    return Discharge(
        id=discharge_id,
        discharge_number="DIS-2026-0001",
        hospital_id=hospital_id,
        appointment_id=appointment_id,
        patient_id=patient_id,
        doctor_id=doctor_id,
        bed_id=bed_id,
        admission_date=admission_date,
        discharge_date=discharge_date,
        diagnosis_at_admission="Acute Respiratory Distress",
        diagnosis_at_discharge=diagnosis_at_discharge,
        treatment_summary=treatment_summary,
        condition_on_discharge=condition_on_discharge,
        post_medications=post_medications,
        home_care_instructions=home_care_instructions,
        follow_up_date=follow_up_date,
        patient=patient,
        appointment=appointment,
        doctor=doctor,
        bed=bed,
    )


@pytest.fixture
def mock_branding():
    return HospitalBrandingContext(
        hospital_name="NexaCare City Hospital",
        hospital_address="120, MG Road, Pune, Maharashtra 411001",
        hospital_phone="+91-20-12345678",
        hospital_email="care@nexacarecity.com",
        hospital_website="www.nexacarecity.com",
        logo_data_uri="data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII=",
        contact_line="120, MG Road, Pune • Phone: +91-20-12345678 • care@nexacarecity.com",
    )


# ==============================================================================
# 1. ALLERGY HANDLING TESTS
# ==============================================================================

def test_allergy_handling_actual_allergy():
    res = DischargeService._resolve_allergy_display("Sulfa drugs, Penicillin")
    assert res["status"] == "actual"
    assert res["text"] == "Sulfa drugs, Penicillin"
    assert res["color"] == "#b91c1c"
    assert res["is_alert"] is True


@pytest.mark.parametrize("input_val", [
    "NKDA",
    "nkda",
    "No known allergies",
    "NO KNOWN DRUG ALLERGIES",
    "None",
    "NIL",
])
def test_allergy_handling_explicit_no_known(input_val):
    res = DischargeService._resolve_allergy_display(input_val)
    assert res["status"] == "no_known"
    assert res["text"] == "NO KNOWN DRUG ALLERGIES"
    assert res["color"] == "#15803d"
    assert res["is_alert"] is False


@pytest.mark.parametrize("empty_val", [
    None,
    "",
    "   ",
    "\t\n",
    "N/A",
    "n/a",
    "NA",
    "na",
    "-",
    "--",
    "UNKNOWN",
    "Not Applicable",
    "NOT RECORDED",
])
def test_allergy_handling_unrecorded_never_assumes_no_allergy(empty_val):
    res = DischargeService._resolve_allergy_display(empty_val)
    assert res["status"] == "not_recorded"
    assert res["text"] == "ALLERGY INFORMATION NOT RECORDED"
    assert res["color"] == "#64748b"
    assert res["is_alert"] is False


# ==============================================================================
# 2. MEDICATION PARSING SAFETY TESTS
# ==============================================================================

def test_parse_maen_frequencies():
    # 1. 4-position explicit schedules: M - A - E - N
    assert DischargeService._parse_maen("1-1-1-1") == (1, 1, 1, 1)
    assert DischargeService._parse_maen("1-0-0-1") == (1, 0, 0, 1)
    assert DischargeService._parse_maen("1-0-1-0") == (1, 0, 1, 0)

    # 2. 3-position schedules do NOT infer M/A/E/N column positions (render as 0,0,0,0 -> '-')
    assert DischargeService._parse_maen("1-0-1") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("1-0-0") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("0-0-1") == (0, 0, 0, 0)

    # 3. Explicit administration slot words (English & Marathi)
    assert DischargeService._parse_maen("morning and night") == (1, 0, 0, 1)
    assert DischargeService._parse_maen("सकाळी आणि रात्री") == (1, 0, 0, 1)
    assert DischargeService._parse_maen("afternoon and bedtime") == (0, 1, 0, 1)
    assert DischargeService._parse_maen("दुपारी आणि रात्री") == (0, 1, 0, 1)

    # 4. Standard acronyms alone do NOT infer M/A/E/N slots (render as 0,0,0,0 -> '-')
    assert DischargeService._parse_maen("OD") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("ONCE DAILY") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("BD") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("TWICE DAILY") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("TDS") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("THRICE DAILY") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("QID") == (0, 0, 0, 0)

    # 5. Missing / empty
    assert DischargeService._parse_maen("") == (0, 0, 0, 0)
    assert DischargeService._parse_maen(None) == (0, 0, 0, 0)

    # 6. Ambiguous text
    assert DischargeService._parse_maen("AS ADVISED") == (0, 0, 0, 0)
    assert DischargeService._parse_maen("SOS") == (0, 0, 0, 0)


def test_parse_medications_preserves_unparseable_lines_and_marathi():
    raw_text = """Tab Augmentin 625mg 1-0-1 5 days with water after food (जेवणानंतर)
Tab Pantocid 40mg 1-0-0 10 days before breakfast (जेवणाआधी)
Tab Doxycycline 100mg 1-0-0-1 7 days after meals
Continue previous eye drops twice daily as advised by Dr. Joshi
Apply Betadine ointment over surgical wound twice daily
Salt-restricted diet with adequate fluid intake"""

    parsed = DischargeService._parse_discharge_medications(raw_text)
    assert len(parsed) == 6

    # Item 1: 3-part schedule -> M/A/E/N are '-', schedule preserved in instructions
    assert "Augmentin" in parsed[0]["medicine"]
    assert parsed[0]["dose"] == "625mg"
    assert parsed[0]["route"] == "-"  # Never inferred!
    assert parsed[0]["m"] == "-"
    assert parsed[0]["a"] == "-"
    assert parsed[0]["e"] == "-"
    assert parsed[0]["n"] == "-"
    assert parsed[0]["days"] == "5 days"
    assert "1-0-1" in parsed[0]["instructions"]
    assert "जेवणानंतर" in parsed[0]["instructions"]
    assert "with water after food" in parsed[0]["instructions"]

    # Item 2: 3-part schedule with Marathi -> M/A/E/N are '-', schedule preserved in instructions
    assert "Pantocid" in parsed[1]["medicine"]
    assert parsed[1]["dose"] == "40mg"
    assert parsed[1]["m"] == "-"
    assert parsed[1]["a"] == "-"
    assert parsed[1]["e"] == "-"
    assert parsed[1]["n"] == "-"
    assert parsed[1]["days"] == "10 days"
    assert "1-0-0" in parsed[1]["instructions"]
    assert "जेवणाआधी" in parsed[1]["instructions"]

    # Item 3: 4-part schedule -> M/A/E/N slots mapped (1-0-0-1)
    assert "Doxycycline" in parsed[2]["medicine"]
    assert parsed[2]["dose"] == "100mg"
    assert parsed[2]["route"] == "-"
    assert parsed[2]["m"] == "1"
    assert parsed[2]["a"] == "-"
    assert parsed[2]["e"] == "-"
    assert parsed[2]["n"] == "1"
    assert parsed[2]["days"] == "7 days"
    assert "after meals" in parsed[2]["instructions"]

    # Item 4: free text with 'twice daily' frequency preserved in instructions, slots '-'
    assert "Continue previous eye drops" in parsed[3]["medicine"]
    assert parsed[3]["m"] == "-"
    assert parsed[3]["n"] == "-"
    assert "twice daily" in parsed[3]["instructions"]
    assert "as advised by Dr. Joshi" in parsed[3]["instructions"]

    # Item 5: clinical instruction line with 'twice daily' preserved in instructions, slots '-'
    assert "Apply Betadine ointment" in parsed[4]["medicine"]
    assert parsed[4]["route"] == "-"
    assert parsed[4]["m"] == "-"
    assert parsed[4]["n"] == "-"
    assert "twice daily" in parsed[4]["instructions"]

    # Item 6: completely unstructured line with zero dosage or frequency (do NOT duplicate into instructions)
    assert parsed[5]["medicine"] == "Salt-restricted diet with adequate fluid intake"
    assert parsed[5]["dose"] == "-"
    assert parsed[5]["route"] == "-"
    assert parsed[5]["m"] == "-"
    assert parsed[5]["a"] == "-"
    assert parsed[5]["e"] == "-"
    assert parsed[5]["n"] == "-"
    assert parsed[5]["days"] == "-"
    assert parsed[5]["instructions"] == "-"


def test_parse_medications_removes_rx_reference_and_duplicates():
    raw = (
        "Paracetamol 500 mg - As per prescription RX-202611268ED639\n"
        "Tab. Pantoprazole 40mg OD before breakfast x 5 days\n"
        "Tab. Paracetamol 650mg TDS SOS (fever/pain)\n"
        "Take medications as prescribed by doctor."
    )
    parsed = DischargeService._parse_discharge_medications(raw)
    assert len(parsed) == 4

    assert parsed[0]["medicine"] == "Paracetamol"
    assert parsed[0]["dose"] == "500 mg"
    assert parsed[0]["instructions"] == "-"
    assert "RX-" not in parsed[0]["instructions"]

    assert parsed[1]["medicine"] == "Tab. Pantoprazole"
    assert parsed[1]["dose"] == "40mg"
    assert parsed[1]["days"] == "5 days"
    assert parsed[1]["m"] == "-"
    assert parsed[1]["instructions"] == "OD before breakfast"

    assert parsed[2]["medicine"] == "Tab. Paracetamol"
    assert parsed[2]["dose"] == "650mg"
    assert parsed[2]["instructions"] == "TDS SOS (fever/pain)"

    assert parsed[3]["medicine"] == "Take medications as prescribed by doctor."
    assert parsed[3]["instructions"] == "-"


def test_parse_medications_pipe_delimited():
    pipe_text = "Metformin | 500mg | 1-0-1 | 30 days | Take with meals\nThyronorm | 50mcg | 1-0-0-1 | 60 days | Empty stomach in morning (सकाळी)"
    parsed = DischargeService._parse_discharge_medications(pipe_text)
    assert len(parsed) == 2
    assert parsed[0]["medicine"] == "Metformin"
    assert parsed[0]["dose"] == "500mg"
    assert parsed[0]["route"] == "-"
    assert parsed[0]["m"] == "-"
    assert parsed[0]["a"] == "-"
    assert parsed[0]["e"] == "-"
    assert parsed[0]["n"] == "-"
    assert parsed[0]["days"] == "30 days"
    assert "1-0-1" in parsed[0]["instructions"]
    assert "Take with meals" in parsed[0]["instructions"]

    assert parsed[1]["medicine"] == "Thyronorm"
    assert parsed[1]["dose"] == "50mcg"
    assert parsed[1]["route"] == "-"
    assert parsed[1]["m"] == "1"
    assert parsed[1]["a"] == "-"
    assert parsed[1]["e"] == "-"
    assert parsed[1]["n"] == "1"
    assert "सकाळी" in parsed[1]["instructions"]


# ==============================================================================
# 3. COMPLETE DATA RETRIEVAL & INTEGRATION TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_get_discharge_summary_data_success(mock_branding):
    mock_db = AsyncMock()
    discharge = make_mock_discharge()

    vital_admission = PatientVital(
        id=1,
        nurse_id=1,
        patient_id=597,
        temperature=37.0,
        blood_pressure="120/80",
        pulse_rate=78,
        oxygen_saturation=97.0,
        recorded_at=datetime(2026, 11, 20, 11, 0),
    )
    clinical_record = ClinicalRecord(
        id=1,
        patient_id=597,
        doctor_id=1,
        appointment_id=606,
        symptoms="Fever and breathlessness",
        notes="Bilateral coarse crepitations heard in lower lung fields.",
    )

    test_cbc = LabTest(id=1, test_code="CBC", test_name="Complete Blood Count", category="Hematology")
    order_cbc = TestOrder(id=1, lab_test=test_cbc, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    res_hb = TestResult(id=1, test_order_id=1, parameter_name="Hemoglobin", result_value="13.5", unit="g/dL", normal_range="13.0 - 17.0", is_critical=False, remark="")
    res_wbc = TestResult(id=2, test_order_id=1, parameter_name="Total WBC Count", result_value="14500", unit="/cumm", normal_range="4000 - 11000", is_critical=True, remark="")
    order_cbc.results = [res_hb, res_wbc]
    order_cbc.reports = []

    test_xray = LabTest(id=2, test_code="CXR", test_name="Chest X-Ray PA View", category="Radiology")
    order_xray = TestOrder(id=2, lab_test=test_xray, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 10, 0))
    report_xray = LabReport(id=1, test_order_id=2, summary="Infiltration noted in right lower lobe, suggestive of consolidation.")
    order_xray.results = []
    order_xray.reports = [report_xray]

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        elif "FROM patient_vitals" in q_str:
            mock_result.scalars.return_value.first.return_value = vital_admission
        elif "FROM clinical_records" in q_str:
            mock_result.scalars.return_value.first.return_value = clinical_record
        elif "FROM test_orders" in q_str:
            mock_result.scalars.return_value.all.return_value = [order_cbc, order_xray]
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        service = DischargeService(mock_db)
        data = await service.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)

    # Verify patient & discharge fields
    assert data["patient"]["name"] == "Rahul Patil"
    assert data["patient"]["code"] == "P00000610252"
    assert data["patient"]["allergies"]["status"] == "actual"
    assert data["patient"]["allergies"]["text"] == "Sulfa drugs"
    assert data["discharge"]["diagnosis_at_discharge"] == "Community Acquired Pneumonia"
    assert data["doctor"]["name"] == "Dr. Sujai Hegde"
    assert data["bed"]["name"] == "K206B"
    assert data["hospital"]["name"] == "NexaCare City Hospital"

    # Verify admission vitals
    assert data["vitals"]["blood_pressure"] == "120/80"
    assert data["vitals"]["pulse_rate"] == "78"
    assert data["vitals"]["temperature_unit"] == "°C"

    # Verify investigations mapping & dates
    assert len(data["investigations"]["haemogram"]) == 2
    assert data["investigations"]["haemogram"][0]["parameter"] == "Hemoglobin"
    assert data["investigations"]["haemogram"][0]["date"] == "21/11/2026"
    assert data["investigations"]["haemogram"][1]["is_critical"] is True
    assert len(data["investigations"]["chest_xray"]) == 1
    assert "Infiltration noted" in data["investigations"]["chest_xray"][0]["findings"]

    # Verify medications parsing
    assert len(data["medications"]) == 2
    assert "Augmentin" in data["medications"][0]["medicine"]
    assert data["medications"][0]["m"] == "-"
    assert data["medications"][0]["a"] == "-"
    assert data["medications"][0]["e"] == "-"
    assert data["medications"][0]["n"] == "-"
    assert data["medications"][0]["route"] == "-"  # Never guessed!
    assert "1-0-1" in data["medications"][0]["instructions"]
    assert "जेवणानंतर" in data["medications"][0]["instructions"]
    assert data["medications"][1]["m"] == "-"
    assert data["medications"][1]["a"] == "-"
    assert data["medications"][1]["e"] == "-"
    assert data["medications"][1]["n"] == "-"
    assert "1-0-0" in data["medications"][1]["instructions"]
    assert "जेवणाआधी" in data["medications"][1]["instructions"]


@pytest.mark.asyncio
async def test_multi_tenant_isolation_fails_for_wrong_hospital(mock_branding):
    mock_db = AsyncMock()
    mock_result = MagicMock()
    mock_result.scalars.return_value.first.return_value = None
    mock_db.execute = AsyncMock(return_value=mock_result)

    service = DischargeService(mock_db)
    with pytest.raises(NotFoundException):
        await service.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=999)


@pytest.mark.asyncio
async def test_empty_medications_and_investigations(mock_branding):
    mock_db = AsyncMock()
    discharge = make_mock_discharge(post_medications=None, allergies=None)

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        service = DischargeService(mock_db)
        data = await service.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)

    assert data["medications"] == []
    assert data["investigations"]["haemogram"] == []
    assert data["investigations"]["biochemistry"] == []
    assert data["investigations"]["chest_xray"] == []
    assert data["patient"]["allergies"]["status"] == "not_recorded"
    assert data["patient"]["allergies"]["text"] == "ALLERGY INFORMATION NOT RECORDED"


@pytest.mark.asyncio
async def test_generate_ruby_hall_pdf_success(mock_branding):
    mock_db = AsyncMock()
    discharge = make_mock_discharge()

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        service = DischargeService(mock_db)
        pdf_bytes = await service.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 1000
    assert pdf_bytes.startswith(b"%PDF")


# ==============================================================================
# 4. ROUTE DOWNLOAD ENDPOINT TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_download_discharge_summary_route_response_headers():
    from app.api.v1.routes.discharge_routes import download_discharge_summary
    from app.models.user_model import User

    mock_db = AsyncMock()
    mock_user = MagicMock(spec=User)
    mock_user.id = 1
    mock_user.hospital_id = 6
    mock_user.is_superuser = False

    fake_pdf_bytes = b"%PDF-1.4\n%fake pdf content for testing attachment header\n%%EOF"

    with patch.object(DischargeService, "generate_ruby_hall_discharge_summary_pdf", AsyncMock(return_value=fake_pdf_bytes)):
        response = await download_discharge_summary(
            discharge_id=6,
            db=mock_db,
            current_user=mock_user,
            x_hospital_id=6,
            _=mock_user,
        )

    assert response.status_code == 200
    assert response.media_type == "application/pdf"
    assert response.headers["Content-Disposition"] == "attachment; filename=discharge_summary_6.pdf"
    assert response.body.startswith(b"%PDF")


@pytest.mark.asyncio
async def test_download_discharge_summary_route_e2e_valid_pdf(mock_branding):
    from app.api.v1.routes.discharge_routes import download_discharge_summary
    from app.models.user_model import User

    mock_db = AsyncMock()
    mock_user = MagicMock(spec=User)
    mock_user.id = 1
    mock_user.hospital_id = 6
    mock_user.is_superuser = False

    discharge = make_mock_discharge()

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        response = await download_discharge_summary(
            discharge_id=6,
            db=mock_db,
            current_user=mock_user,
            x_hospital_id=6,
            _=mock_user,
        )

    assert response.status_code == 200
    assert response.media_type == "application/pdf"
    assert response.headers["Content-Disposition"] == "attachment; filename=discharge_summary_6.pdf"
    assert len(response.body) > 1000
    assert response.body.startswith(b"%PDF")


# ==============================================================================
# 5. DATA SANITIZATION, NO-FABRICATION & MULTI-PAGE OVERFLOW TESTS
# ==============================================================================

@pytest.mark.asyncio
async def test_sanitizes_null_strings_and_bed_admission_logs(mock_branding):
    mock_db = AsyncMock()
    discharge = make_mock_discharge()
    discharge.patient.chronic_disease = "null"
    discharge.patient.medical_history = (
        "No significant medical history\n"
        "[Bed Admission]: Admitted to Bed K206B (Room: 206) on 2026-11-26. Notes: Automated log."
    )

    def execute_side_effect(query):
        mock_result = MagicMock()
        if "FROM discharges" in str(query):
            mock_result.scalars.return_value.first.return_value = discharge
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        data = await DischargeService(mock_db).get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)

    assert data["patient"]["chronic_disease"] == ""
    assert "null" not in data["patient"]["medical_history"].lower()
    assert "[bed admission]" not in data["patient"]["medical_history"].lower()
    assert data["patient"]["medical_history"] == "No significant medical history"


@pytest.mark.asyncio
async def test_imaging_reports_echo_and_cxr_results_fallback(mock_branding):
    mock_db = AsyncMock()
    discharge = make_mock_discharge()

    test_cxr = LabTest(id=3, test_code="CXR", test_name="Chest X-Ray PA View", category="Radiology")
    order_cxr = TestOrder(id=3, lab_test=test_cxr, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 11, 0))
    res_cxr = TestResult(
        id=3, test_order_id=3, parameter_name="Chest X-Ray PA View",
        result_value="No active lung infiltrates", unit="N/A",
        normal_range="No active lung infiltrates; heart size and lung fields appear within normal limits.",
        remark="No acute cardiopulmonary abnormality reported.",
    )
    order_cxr.results = [res_cxr]
    order_cxr.reports = []

    test_echo = LabTest(id=4, test_code="ECHO", test_name="Portable 2D Echocardiography", category="Cardiology")
    order_echo = TestOrder(id=4, lab_test=test_echo, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 22, 14, 0))
    e_param = TestResult(id=4, test_order_id=4, parameter_name="LVEF", result_value="60%", unit="%", normal_range="55-70%", remark="")
    rep_echo = LabReport(
        id=2, test_order_id=4,
        summary="Normal LV systolic function, LVEF 60%. No clot or effusion.",
        doctor_remarks="Dr. Gopal Agrawal, Cardiologist",
    )
    order_echo.results = [e_param]
    order_echo.reports = [rep_echo]

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        elif "FROM test_orders" in q_str:
            mock_result.scalars.return_value.all.return_value = [order_cxr, order_echo]
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        data = await DischargeService(mock_db).get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)

    assert len(data["investigations"]["chest_xray"]) == 1
    assert "No active lung infiltrates" in data["investigations"]["chest_xray"][0]["findings"]
    assert "cardiopulmonary abnormality" in data["investigations"]["chest_xray"][0]["findings"]

    assert len(data["investigations"]["echo"]) == 1
    assert data["investigations"]["echo"][0]["reporting_doctor"] == "Dr. Gopal Agrawal, Cardiologist"
    assert "LVEF 60%" in data["investigations"]["echo"][0]["findings"]
    assert len(data["investigations"]["echo"][0]["parameters"]) == 1


@pytest.mark.asyncio
async def test_no_fabricated_data_when_missing(mock_branding):
    import pymupdf
    mock_db = AsyncMock()
    discharge = make_mock_discharge(post_medications=None, allergies=None, follow_up_date=None)

    def execute_side_effect(query):
        mock_result = MagicMock()
        if "FROM discharges" in str(query):
            mock_result.scalars.return_value.first.return_value = discharge
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        svc = DischargeService(mock_db)
        data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
        pdf_bytes = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    # Confirm unconfigured fields remain None and are not invented
    assert data["discharge"]["icd_code"] is None
    assert data["clinical"]["personal_history"] is None
    assert data["clinical"]["family_history"] is None
    assert data["hospital"]["emergency_contact"] is None
    assert data["hospital"]["physiotherapist_contact"] is None
    assert data["discharge"]["urgent_warning_instructions"] is None

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_text = "\n".join(page.get_text() for page in doc)
    assert "NexaCare City Hospital" in full_text
    assert "Ruby Hall" not in full_text
    assert "Emergency Contact -" not in full_text
    assert "Contact Urgently If" not in full_text
    assert "Not Recorded" not in full_text
    assert "No Haemogram records" not in full_text
    assert "No Biochemistry records" not in full_text
    assert "No Serology records" not in full_text
    assert "No Other Lab Tests records" not in full_text
    assert "No Chest X-Ray records" not in full_text
    assert "No Echo/Cardiology" not in full_text
    assert "No Further Imaging" not in full_text
    assert "Summary of key investigations" not in full_text
    assert "Imaging" not in full_text
    assert "TREATMENT ON DISCHARGE" not in full_text
    assert "Personal History" not in full_text
    assert "Family History" not in full_text
    assert "Clinical Examination at the Time of Admission" not in full_text
    assert "PLEASE CARRY THIS CARD FOR EVERY HOSPITAL VISIT" in full_text


@pytest.mark.asyncio
async def test_multi_page_overflow_handling(mock_branding):
    import pymupdf
    mock_db = AsyncMock()

    # 60 medications + 50 lab parameters to force multi-page continuation across tables
    long_meds = "\n".join(
        f"Tab. OverflowMed-{i} 500mg 1-0-0-1 {i % 10 + 1} days after meals (जेवणानंतर)"
        for i in range(1, 61)
    )
    discharge = make_mock_discharge(post_medications=long_meds)

    test_cbc = LabTest(id=1, test_code="CBC", test_name="Extended Panel", category="Hematology")
    order_cbc = TestOrder(id=1, lab_test=test_cbc, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    order_cbc.results = [
        TestResult(id=i, test_order_id=1, parameter_name=f"HemeParam-{i}", result_value=f"{10 + i * 0.1:.1f}", unit="g/dL", normal_range="10-20", remark="")
        for i in range(1, 51)
    ]
    order_cbc.reports = []

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        elif "FROM test_orders" in q_str:
            mock_result.scalars.return_value.all.return_value = [order_cbc]
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    assert len(doc) >= 4  # Must expand across multiple continuation pages naturally without clipping
    page_texts = [page.get_text() for page in doc]
    full_text = "\n".join(page_texts)
    assert "OVERFLOWMED-1" in full_text
    assert "OVERFLOWMED-60" in full_text
    assert "HemeParam-1" in full_text
    assert "HemeParam-50" in full_text
    # Verify repeating table header across medication continuation pages
    med_pages = [txt for txt in page_texts if "OVERFLOWMED-" in txt]
    assert len(med_pages) >= 2
    for mp in med_pages:
        assert "NAME OF MEDICINE" in mp
    # Verify repeating table header across investigation continuation pages
    inv_pages = [txt for txt in page_texts if "HemeParam-" in txt]
    assert len(inv_pages) >= 2
    for ip in inv_pages:
        assert "Parameter / Test" in ip


@pytest.mark.asyncio
async def test_continuous_section_flow_natural_pagination(mock_branding):
    import pymupdf
    mock_db = AsyncMock()
    discharge = make_mock_discharge()

    test_cbc = LabTest(id=1, test_code="CBC", test_name="Complete Blood Count", category="Hematology")
    order_cbc = TestOrder(id=1, lab_test=test_cbc, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    order_cbc.results = [
        TestResult(id=1, test_order_id=1, parameter_name="Hemoglobin", result_value="13.5", unit="g/dL", normal_range="13.0 - 17.0", is_critical=False, remark=""),
    ]
    order_cbc.reports = []

    test_xray = LabTest(id=2, test_code="CXR", test_name="Chest X-Ray PA View", category="Radiology")
    order_xray = TestOrder(id=2, lab_test=test_xray, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 10, 0))
    order_xray.results = []
    order_xray.reports = [LabReport(id=1, test_order_id=2, summary="No acute cardiopulmonary abnormality.")]

    test_echo = LabTest(id=3, test_code="ECHO", test_name="2D Echo", category="Cardiology")
    order_echo = TestOrder(id=3, lab_test=test_echo, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 11, 0))
    order_echo.results = []
    order_echo.reports = [LabReport(id=2, test_order_id=3, summary="Normal LV systolic function (LVEF 60%).")]

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        elif "FROM test_orders" in q_str:
            mock_result.scalars.return_value.all.return_value = [order_cbc, order_xray, order_echo]
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    page_texts = [page.get_text() for page in doc]
    full_text = "\n".join(page_texts)

    # Compact discharge flows naturally without empty placeholder pages
    assert 1 <= len(doc) < 5
    # Hospital branding header must stay on page 1 only
    assert "NexaCare City Hospital" in page_texts[0]
    assert all("NexaCare City Hospital" not in txt for txt in page_texts[1:])
    # Sections must co-exist on pages without forced blank page breaks or mid-flow P.T.O.
    assert "P.T.O." not in full_text
    assert any(
        "Summary of key investigations during Hospitalization" in txt
        and "Final Diagnosis at the time of Discharge" in txt
        for txt in page_texts
    )
    assert "Imaging" in full_text and "TREATMENT ON DISCHARGE" in full_text
    assert full_text.index("Imaging") < full_text.index("TREATMENT ON DISCHARGE")
    assert all(txt.strip() for txt in page_texts)
    img_idx = next(i for i, txt in enumerate(page_texts) if "Imaging" in txt)
    rx_idx = next(i for i, txt in enumerate(page_texts) if "TREATMENT ON DISCHARGE" in txt)
    assert rx_idx in (img_idx, img_idx + 1)
    if rx_idx == img_idx + 1:
        img_blocks = [b for b in doc[img_idx].get_text("blocks") if "Imaging" in b[4]]
        assert img_blocks and img_blocks[-1][3] > doc[img_idx].rect.height * 0.55
    assert "PLEASE CARRY THIS CARD FOR EVERY HOSPITAL VISIT" in page_texts[-1]


@pytest.mark.asyncio
async def test_investigations_and_imaging_flow_continuously(mock_branding):
    import pymupdf
    mock_db = AsyncMock()
    # Longer clinical history pushes Investigations onto page 2 cleanly, then Imaging follows right beneath it
    long_history = "\n".join(f"Past clinical note line {i}: Managed on regular medication." for i in range(1, 22))
    discharge = make_mock_discharge()
    discharge.patient.medical_history = long_history

    test_cbc = LabTest(id=1, test_code="CBC", test_name="Complete Blood Count", category="Hematology")
    order_cbc = TestOrder(id=1, lab_test=test_cbc, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    order_cbc.results = [
        TestResult(id=1, test_order_id=1, parameter_name="Hemoglobin", result_value="13.1", unit="g/dL", normal_range="13.0-17.0", is_critical=False, remark=""),
        TestResult(id=2, test_order_id=1, parameter_name="Platelet Count", result_value="2.8", unit="lakhs/cumm", normal_range="1.5-4.5", is_critical=False, remark=""),
    ]
    order_cbc.reports = []

    test_xray = LabTest(id=2, test_code="CXR", test_name="Chest X-Ray PA View", category="Radiology")
    order_xray = TestOrder(id=2, lab_test=test_xray, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 10, 0))
    order_xray.results = []
    order_xray.reports = [LabReport(id=1, test_order_id=2, summary="Cardiac shadow normal.")]

    test_echo = LabTest(id=3, test_code="ECHO", test_name="Portable 2D Echocardiography", category="Cardiology")
    order_echo = TestOrder(id=3, lab_test=test_echo, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 22, 14, 0))
    order_echo.results = [TestResult(id=3, test_order_id=3, parameter_name="LVEF", result_value="60%", unit="%", normal_range="55-70%", remark="")]
    order_echo.reports = [LabReport(id=2, test_order_id=3, summary="Normal systolic LV function.", doctor_remarks="Dr. Gopal Agrawal")]

    def execute_side_effect(query):
        mock_result = MagicMock()
        q_str = str(query)
        if "FROM discharges" in q_str:
            mock_result.scalars.return_value.first.return_value = discharge
        elif "FROM test_orders" in q_str:
            mock_result.scalars.return_value.all.return_value = [order_cbc, order_xray, order_echo]
        else:
            mock_result.scalars.return_value.first.return_value = None
            mock_result.scalars.return_value.all.return_value = []
        return mock_result

    mock_db.execute = AsyncMock(side_effect=execute_side_effect)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    page_texts = [page.get_text() for page in doc]
    # Imaging must immediately follow Investigations/Special Investigation on the same page when space permits
    assert any(
        "CHEST X-RAY PA VIEW" in txt and "PORTABLE ECHO" in txt and "DR. GOPAL AGRAWAL" in txt.upper()
        for txt in page_texts
    )


# ==============================================================================
# 6. REDESIGNED PAGE 1 HEADER, NABH ACCREDITATION & TIMEZONE TESTS
# ==============================================================================

def test_consultation_datetime_timezone_normalization():
    from app.models.appointment_model import Appointment

    # 1. Naive appointment date & time (already stored in local IST)
    appt_naive = Appointment(
        id=1, appointment_number="A1",
        appointment_date=date(2026, 11, 26),
        appointment_time=time(11, 0),
    )
    d_str, t_str, dt_str = DischargeService._resolve_consultation_datetime(appt_naive)
    assert d_str == "26/11/2026"
    assert t_str == "11:00 AM"
    assert dt_str == "26/11/2026 11:00 AM"

    # 2. UTC tz-aware time converts accurately to IST (05:30 UTC -> 11:00 AM IST)
    appt_utc = Appointment(
        id=2, appointment_number="A2",
        appointment_date=date(2026, 11, 26),
        appointment_time=time(5, 30, tzinfo=timezone.utc),
    )
    d2, t2, _ = DischargeService._resolve_consultation_datetime(appt_utc, tz_name="Asia/Kolkata")
    assert d2 == "26/11/2026"
    assert t2 == "11:00 AM"

    # 3. UTC tz-aware check_in_time fallback when appointment_date is missing
    appt_ci = Appointment(
        id=3, appointment_number="A3",
        check_in_time=datetime(2026, 11, 26, 13, 45, tzinfo=timezone.utc),
    )
    d3, t3, _ = DischargeService._resolve_consultation_datetime(appt_ci)
    assert d3 == "26/11/2026"
    assert t3 == "07:15 PM"


def _write_test_branding_pngs(tmp_path, logo_name="hosp_logo.png", nabh_name="nabh_badge.png"):
    png_1x1 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00"
        b"\x00\x1f\x15c4\x00\x00\x00\rIDATx\x9cc`\x00\x00\x00\x02\x00\x01H\xaf\xa4q\x00\x00\x00"
        b"\x00IEND\xaeB`\x82"
    )
    png_2x2 = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x02\x08\x06\x00\x00"
        b"\x00\x72\xb6\x0d\x24\x00\x00\x00\x0eIDATx\x9cc\x62\x60\x60\x60\xf8\x0f\x00\x02\x02\x01\x00\x9f\x77\xf4\x4b\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    logo_img = tmp_path / logo_name
    nabh_img = tmp_path / nabh_name
    logo_img.write_bytes(png_1x1)
    nabh_img.write_bytes(png_2x2)
    return logo_img, nabh_img


def _make_discharge_mock_db(discharge_obj):
    db = AsyncMock()

    def side_effect(query):
        res = MagicMock()
        if "FROM discharges" in str(query):
            res.scalars.return_value.first.return_value = discharge_obj
        else:
            res.scalars.return_value.first.return_value = None
            res.scalars.return_value.all.return_value = []
        return res

    db.execute = AsyncMock(side_effect=side_effect)
    return db


@pytest.mark.asyncio
async def test_nabh_accreditation_logo_rendered_only_when_enabled_and_configured(tmp_path):
    from jinja2 import Environment, FileSystemLoader
    from app.services.branding_resolver_service import BrandingResolverService, clear_branding_cache

    logo_img, nabh_img = _write_test_branding_pngs(tmp_path)

    hosp_enabled = Hospital(
        id=101, name="Alpha Accredited Hospital", email="alpha@hosp.com",
        phone="+91-20-11111111", address="10 Alpha Rd, Pune",
        logo_path=str(logo_img), is_nabh_accredited=True, accreditation_logo_path=str(nabh_img),
    )
    hosp_disabled_with_stale_path = Hospital(
        id=102, name="Beta Non-Accredited Clinic", email="beta@hosp.com",
        phone="+91-20-22222222", address="20 Beta Rd, Pune",
        logo_path=str(logo_img), is_nabh_accredited=False, accreditation_logo_path=str(nabh_img),
    )
    hosp_missing_file = Hospital(
        id=103, name="Gamma Hospital", email="gamma@hosp.com",
        logo_path=str(logo_img), is_nabh_accredited=True, accreditation_logo_path=str(tmp_path / "missing_nabh.png"),
    )

    clear_branding_cache()
    tmpl = Environment(loader=FileSystemLoader("app/templates"), autoescape=True).get_template("discharge_summary_template.html")

    with patch("app.services.branding_resolver_service.HospitalRepository") as mock_repo_cls:
        repo_inst = mock_repo_cls.return_value

        # 1. Enabled & configured -> resolves and renders accreditation img
        repo_inst.get_by_id = AsyncMock(return_value=hosp_enabled)
        db_a = _make_discharge_mock_db(make_mock_discharge(discharge_id=101, hospital_id=101))
        ctx_a = await BrandingResolverService.resolve_branding(db_a, hospital_id=101)
        assert ctx_a.is_nabh_accredited is True
        assert ctx_a.accreditation_logo_data_uri and ctx_a.accreditation_logo_data_uri.startswith("data:image/png;base64,")
        data_a = await DischargeService(db_a).get_ruby_hall_discharge_summary_data(discharge_id=101, hospital_id=101)
        html_a = tmpl.render(data=data_a)
        assert 'class="accreditation-logo"' in html_a

        # 2. Disabled even with leftover path -> NEVER resolves or renders NABH badge
        repo_inst.get_by_id = AsyncMock(return_value=hosp_disabled_with_stale_path)
        db_b = _make_discharge_mock_db(make_mock_discharge(discharge_id=102, hospital_id=102))
        ctx_b = await BrandingResolverService.resolve_branding(db_b, hospital_id=102)
        assert ctx_b.is_nabh_accredited is False
        assert ctx_b.accreditation_logo_data_uri is None
        data_b = await DischargeService(db_b).get_ruby_hall_discharge_summary_data(discharge_id=102, hospital_id=102)
        html_b = tmpl.render(data=data_b)
        assert 'class="accreditation-logo"' not in html_b

        # 3. Enabled but missing image on disk -> None, zero broken <img> tag
        repo_inst.get_by_id = AsyncMock(return_value=hosp_missing_file)
        db_c = _make_discharge_mock_db(make_mock_discharge(discharge_id=103, hospital_id=103))
        ctx_c = await BrandingResolverService.resolve_branding(db_c, hospital_id=103)
        assert ctx_c.is_nabh_accredited is True
        assert ctx_c.accreditation_logo_data_uri is None
        data_c = await DischargeService(db_c).get_ruby_hall_discharge_summary_data(discharge_id=103, hospital_id=103)
        html_c = tmpl.render(data=data_c)
        assert 'class="accreditation-logo"' not in html_c

    clear_branding_cache()


@pytest.mark.asyncio
async def test_header_doctor_credentials_patient_address_pincode_and_consultation_datetime(tmp_path):
    import pymupdf

    logo_img, nabh_img = _write_test_branding_pngs(tmp_path, logo_name="hosp_logo.png", nabh_name="nabh_seal.png")

    discharge = make_mock_discharge()
    discharge.patient.pincode = "411045"
    discharge.appointment.appointment_date = date(2026, 11, 20)
    discharge.appointment.appointment_time = time(14, 15)

    from app.services.branding_resolver_service import BrandingResolverService
    _, _, logo_uri = BrandingResolverService._resolve_image_base64_and_path(str(logo_img))
    _, _, nabh_uri = BrandingResolverService._resolve_image_base64_and_path(str(nabh_img))

    accredited_branding = HospitalBrandingContext(
        hospital_name="Apex Accredited Hospital",
        hospital_address="45 FC Road, Shivajinagar, Pune, Maharashtra",
        hospital_phone="+91-20-98765432",
        hospital_email="info@apexhospital.com",
        hospital_website="https://apexhospital.com",
        logo_data_uri=logo_uri,
        is_nabh_accredited=True,
        accreditation_logo_data_uri=nabh_uri,
    )

    mock_db = _make_discharge_mock_db(discharge)

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=accredited_branding)):
        svc = DischargeService(mock_db)
        data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
        pdf_bytes = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    assert data["patient"]["address"] == "102, Shanti Nagar, Pune, Maharashtra - 411045"
    assert data["doctor"]["qualification"] == "MD, DNB (Pulmonary Medicine)"
    assert data["doctor"]["license_number"] == "MCI-48201"
    assert data["appointment"]["consultation_date"] == "20/11/2026"
    assert data["appointment"]["consultation_time"] == "02:15 PM"
    assert data["hospital"]["is_nabh_accredited"] is True
    # Ruby Hall reference Years.Months.Days age formatting
    assert len(data["patient"]["age_str"].split(".")) == 3
    assert all(part.isdigit() for part in data["patient"]["age_str"].split("."))

    from jinja2 import Environment, FileSystemLoader
    rendered_html = (
        Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        .get_template("discharge_summary_template.html")
        .render(data=data)
    )
    assert 'class="rh-brand-table"' in rendered_html
    assert 'class="rh-doc-hosp-table"' in rendered_html
    assert 'class="rh-patient-box"' in rendered_html
    assert 'class="rh-patient-grid"' in rendered_html
    assert 'class="rh-qr-svg"' not in rendered_html
    assert 'class="rh-qr-cell"' not in rendered_html
    assert "font-size: 10pt;" in rendered_html
    assert 'class="rh-header-block"' not in rendered_html
    assert 'class="rh-row-1"' not in rendered_html
    assert 'class="rh-row-23"' not in rendered_html
    assert 'class="patient-name-box"' not in rendered_html
    assert 'class="header-info-grid"' not in rendered_html

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    page1_text = doc[0].get_text()
    page1_flat = " ".join(page1_text.replace(" -\n", " - ").replace("-\n", "-").split())
    # Page 1 Ruby Hall Clinic reference layout: top branding + NABH, 2-col Doctor/Hospital, bordered Patient box with QR & Consult Date/Time
    for expected in (
        "Apex Accredited Hospital",
        "Hospital :",
        "APEX ACCREDITED HOSPITAL",
        "Address :",
        "45 FC Road, Shivajinagar, Pune, Maharashtra",
        "Phone :",
        "+91-20-98765432",
        "Email :",
        "info@apexhospital.com",
        "https://apexhospital.com",
        "Print Date :",
        "Dis. No. :",
        "DIS-2026-0001",
        "DISCHARGE SUMMARY",
        "Reg.No. :",
        "ADM-2026-606",
        "Patient :",
        "RAHUL PATIL",
        data["patient"]["age_str"],
        "Adm. Date :",
        "Dis. Date :",
        "Bed No. :",
        "Deluxe Ward 206",
        "Dr. Sujai Hegde",
        "Pulmonology",
        "Category :",
        "UHID :",
        "P00000610252",
        "Contact :",
        "Discharge Category :",
        "102, Shanti Nagar, Pune, Maharashtra - 411045",
        "Consult Date / Time :",
        "20/11/2026 | 02:15 PM",
        "MD, DNB (Pulmonary Medicine)",
        "Medical Registration No :",
        "MCI-48201",
    ):
        assert expected in page1_flat

    # Page 1 contains both Hospital Logo and NABH Accreditation Logo images; without fake placeholders it fits compactly
    assert len(doc[0].get_images()) == 2
    assert len(doc) >= 1
    for cont_page in doc[1:]:
        assert "Apex Accredited Hospital" not in cont_page.get_text()


@pytest.mark.asyncio
async def test_multi_tenant_hospitals_display_independent_branding_and_accreditation(tmp_path):
    import pymupdf
    from app.services.branding_resolver_service import clear_branding_cache

    png_a, png_b = _write_test_branding_pngs(tmp_path, logo_name="a.png", nabh_name="b.png")

    hosp_a = Hospital(
        id=201, name="Sunrise Accredited Heart Care", email="care@sunrise.example",
        phone="+91-20-70000001", address="1 Sunrise Plaza, Pune",
        logo_path=str(png_a), is_nabh_accredited=True, accreditation_logo_path=str(png_b),
    )
    hosp_b = Hospital(
        id=202, name="Lotus General Clinic", email="desk@lotus.example",
        phone="+91-20-70000002", address="2 Lotus Colony, Nashik",
        logo_path=str(png_a), is_nabh_accredited=False, accreditation_logo_path=None,
    )

    dis_a = make_mock_discharge(discharge_id=101, hospital_id=201)
    dis_b = make_mock_discharge(discharge_id=102, hospital_id=202)
    dis_b.patient.first_name = "Meera"
    dis_b.patient.last_name = "Joshi"

    clear_branding_cache()
    with patch("app.services.branding_resolver_service.HospitalRepository") as mock_repo_cls:
        mock_repo_cls.return_value.get_by_id = AsyncMock(side_effect=lambda hid: hosp_a if hid == 201 else hosp_b)
        pdf_a = await DischargeService(_make_discharge_mock_db(dis_a)).generate_ruby_hall_discharge_summary_pdf(discharge_id=101, hospital_id=201)
        pdf_b = await DischargeService(_make_discharge_mock_db(dis_b)).generate_ruby_hall_discharge_summary_pdf(discharge_id=102, hospital_id=202)
    clear_branding_cache()

    doc_a = pymupdf.open(stream=pdf_a, filetype="pdf")
    doc_b = pymupdf.open(stream=pdf_b, filetype="pdf")
    txt_a = doc_a[0].get_text()
    txt_b = doc_b[0].get_text()

    assert "Sunrise Accredited Heart Care" in txt_a
    assert "Lotus General Clinic" not in txt_a
    assert len(doc_a[0].get_images()) == 2  # Hospital Logo + NABH Logo

    assert "Lotus General Clinic" in txt_b
    assert "Sunrise Accredited Heart Care" not in txt_b
    assert len(doc_b[0].get_images()) == 1  # Hospital Logo only (no NABH Logo)


@pytest.mark.asyncio
async def test_long_patient_name_and_address_wrap_without_overlap(mock_branding):
    import pymupdf

    discharge = make_mock_discharge()
    discharge.patient.first_name = "Shrimati Venkatalakshmi Narayanaswamy"
    discharge.patient.last_name = "Chidambaram Pillai-Deshmukh"
    discharge.patient.address = (
        "Penthouse 1204, Wing C, Royal Palm Cooperative Housing Society Limited, "
        "Near Wakad Flyover Bridge, Hinjewadi Phase 2 Road"
    )
    discharge.patient.city = "Pimpri-Chinchwad"
    discharge.patient.state = "Maharashtra"
    discharge.patient.pincode = "411057"

    mock_db = _make_discharge_mock_db(discharge)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    p1 = doc[0].get_text()
    p1_flat = " ".join(p1.replace("-\n", "-").split())
    assert "SHRIMATI VENKATALAKSHMI" in p1_flat
    assert "CHIDAMBARAM PILLAI-DESHMUKH" in p1_flat
    assert "Penthouse 1204" in p1_flat
    assert "Pimpri-Chinchwad, Maharashtra - 411057" in p1_flat
    assert "Final Diagnosis at the time of Discharge" in p1_flat
    assert len(doc) >= 1
    for cont_page in doc[1:]:
        assert "NexaCare City Hospital" not in cont_page.get_text()


@pytest.mark.asyncio
async def test_long_hospital_and_doctor_names_wrap_cleanly_without_overlap(tmp_path):
    import pymupdf
    from app.services.branding_resolver_service import clear_branding_cache

    logo_img, nabh_img = _write_test_branding_pngs(tmp_path, logo_name="long_logo.png", nabh_name="long_nabh.png")
    long_hosp = Hospital(
        id=401,
        name="Shri Chhatrapati Shivaji Maharaj Memorial Multi-Super-Speciality Tertiary Care Hospital & Postgraduate Research Institute",
        email="records@csmmh-tertiary.example",
        phone="+91-20-66998877",
        address="Survey 142/B, Pune-Bengaluru Highway, Near Balewadi Sports Complex, Baner, Pune, Maharashtra 411045",
        website="https://csmmh-tertiary.example",
        logo_path=str(logo_img),
        is_nabh_accredited=True,
        accreditation_logo_path=str(nabh_img),
    )

    discharge = make_mock_discharge(hospital_id=401)
    discharge.doctor.first_name = "Subramanian"
    discharge.doctor.last_name = "Krishnamurthy"
    discharge.doctor.specialization = "Senior Consultant Interventional Cardiologist"
    discharge.doctor.qualification = "MBBS, MD (Internal Medicine), DM (Cardiology), FACC"
    discharge.doctor.department = Department(department_id=10, name="Interventional Cardiology & Critical Care")

    mock_db = _make_discharge_mock_db(discharge)
    clear_branding_cache()
    with patch("app.services.branding_resolver_service.HospitalRepository") as mock_repo_cls:
        mock_repo_cls.return_value.get_by_id = AsyncMock(return_value=long_hosp)
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=401)
    clear_branding_cache()

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    p1_flat = " ".join(doc[0].get_text().replace("-\n", "-").split())
    last_flat = " ".join(doc[-1].get_text().replace("-\n", "-").split())
    assert "Shri Chhatrapati Shivaji Maharaj Memorial" in p1_flat
    assert "Postgraduate Research Institute" in p1_flat
    assert "DR. SUBRAMANIAN KRISHNAMURTHY" in p1_flat
    assert "SENIOR CONSULTANT INTERVENTIONAL CARDIOLOGIST" in p1_flat
    assert "INTERVENTIONAL CARDIOLOGY & CRITICAL CARE" in p1_flat
    assert "Dr. Subramanian Krishnamurthy" in last_flat
    assert "Senior Consultant Interventional Cardiologist" in last_flat
    assert "Interventional Cardiology & Critical Care" in last_flat
    sig_blocks = [b for b in doc[-1].get_text("blocks") if "Dr. Subramanian Krishnamurthy" in b[4]]
    pat_sig_blocks = [b for b in doc[-1].get_text("blocks") if "Patient / Attendant" in b[4]]
    assert sig_blocks and pat_sig_blocks
    for b in sig_blocks:
        assert 0 <= b[0] and b[2] <= doc[-1].rect.width
        assert 0 <= b[1] and b[3] <= doc[-1].rect.height
    assert max(b[2] for b in pat_sig_blocks) < min(b[0] for b in sig_blocks)
    assert len(doc[0].get_images()) == 2

    # Verify left branding text stays clear of top-right NABH seal and Doctor left col stays clear of Hospital right col
    blocks = doc[0].get_text("blocks")
    hosp_blocks = [b for b in blocks if "Shri Chhatrapati" in b[4] or "Postgraduate" in b[4]]
    doc_col_blocks = [b for b in blocks if "Medical Registration No" in b[4]]
    hosp_col_blocks = [b for b in blocks if "Hospital : SHRI" in b[4]]
    nabh_rects = doc[0].get_image_rects(doc[0].get_images()[1][0])
    assert hosp_blocks and doc_col_blocks and hosp_col_blocks and nabh_rects
    assert max(b[2] for b in hosp_blocks) < nabh_rects[0].x0
    assert max(b[3] for b in hosp_blocks) < min(b[1] for b in doc_col_blocks)
    assert max(b[2] for b in doc_col_blocks) < min(b[0] for b in hosp_col_blocks)
    assert len(doc) >= 1
    for cont_page in doc[1:]:
        assert "Research Institute" not in cont_page.get_text()


@pytest.mark.asyncio
async def test_personal_and_family_history_in_pdf_and_patient_schemas(mock_branding):
    import pymupdf
    from app.schemas.patient_schema import PatientCreate, PatientUpdate, PatientResponse

    # 1. Verify PatientCreate, PatientUpdate, PatientResponse accept and preserve both fields
    create_payload = PatientCreate(
        first_name="Asha",
        last_name="Kulkarni",
        phone="9876543210",
        diagnosis="Fever",
        personal_history="Occasional alcohol; non-smoker",
        family_history="Father: Type 2 Diabetes Mellitus",
    )
    assert create_payload.personal_history == "Occasional alcohol; non-smoker"
    assert create_payload.family_history == "Father: Type 2 Diabetes Mellitus"

    update_payload = PatientUpdate(personal_history="Non-smoker, no alcohol")
    dumped = update_payload.model_dump(exclude_unset=True)
    assert dumped == {"personal_history": "Non-smoker, no alcohol"}
    assert "family_history" not in dumped

    # 2. Verify PDF displays actual Personal History and Family History when present
    discharge = make_mock_discharge()
    discharge.patient.personal_history = "History of tobacco chewing x 5 years"
    discharge.patient.family_history = "Mother: Hypertension; Father: CAD"

    mock_db = _make_discharge_mock_db(discharge)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(mock_db).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    p1_flat = " ".join(doc[0].get_text().split())
    assert "History of tobacco chewing x 5 years" in p1_flat
    assert "Mother: Hypertension; Father: CAD" in p1_flat

    # 3. Verify NULL, empty, and whitespace values display 'Not Recorded'
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        for empty_val in (None, "", "   \t\n "):
            discharge_empty = make_mock_discharge()
            discharge_empty.patient.personal_history = empty_val
            discharge_empty.patient.family_history = empty_val
            data = await DischargeService(_make_discharge_mock_db(discharge_empty)).get_ruby_hall_discharge_summary_data(
                discharge_id=1, hospital_id=6
            )
            assert data["clinical"]["personal_history"] is None
            assert data["clinical"]["family_history"] is None


@pytest.mark.asyncio
async def test_conditional_visibility_drug_allergy_and_past_history(mock_branding):
    import pymupdf

    # 1. Hidden when NULL, empty, whitespace, or default placeholder values
    for allergy_val, hist_val in [
        (None, None),
        ("", ""),
        ("   \t\n ", "   \t\n "),
        ("No known allergies", "No significant medical history"),
        ("NO KNOWN DRUG ALLERGIES", "no significant medical history\n[Bed Admission]: Admitted to Bed 1"),
    ]:
        dis = make_mock_discharge()
        dis.patient.allergies = allergy_val
        dis.patient.medical_history = hist_val
        dis.patient.chronic_disease = None
        with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
            pdf_bytes = await DischargeService(_make_discharge_mock_db(dis)).generate_ruby_hall_discharge_summary_pdf(
                discharge_id=1, hospital_id=6
            )
        p1_text = pymupdf.open(stream=pdf_bytes, filetype="pdf")[0].get_text()
        assert "Drug Allergy :" not in p1_text
        assert "NO KNOWN DRUG ALLERGIES" not in p1_text
        assert "Significant Past Medical and Surgical History, if any" not in p1_text
        assert "No significant medical history" not in p1_text
        assert "History of alcoholism, tobacco or substance abuse, if any (Personal History)" not in p1_text
        assert "Family History if significant/ relevant to diagnosis or treatment" not in p1_text

    # 2. Visible when actual allergy and actual past medical/surgical history exist
    dis_actual = make_mock_discharge()
    dis_actual.patient.allergies = "Penicillin"
    dis_actual.patient.medical_history = "Appendectomy 2018\n[Bed Admission]: Admitted to Bed 1"
    dis_actual.patient.chronic_disease = "Hypertension"
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_actual = await DischargeService(_make_discharge_mock_db(dis_actual)).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )
    p1_actual = pymupdf.open(stream=pdf_actual, filetype="pdf")[0].get_text()
    assert "Drug Allergy :" in p1_actual
    assert "Penicillin" in p1_actual
    assert "Significant Past Medical and Surgical History, if any" in p1_actual
    assert "Appendectomy 2018; Hypertension" in p1_actual
    assert "[Bed Admission]" not in p1_actual


@pytest.mark.asyncio
async def test_single_consultant_doctor_signature_section(mock_branding):
    import pymupdf

    dis = make_mock_discharge()
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_bytes = await DischargeService(_make_discharge_mock_db(dis)).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    full_text = " ".join(" ".join(page.get_text() for page in doc).split())
    assert "Prepared By Doctor, Name & Signature" not in full_text
    assert "Checked By Doctor, Name & Signature" not in full_text
    assert "( Consultant Doctor, Name & Signature )" in full_text
    assert "Dr. Sujai Hegde" in full_text
    assert "MD, DNB (Pulmonary Medicine)" in full_text
    assert "Reg. No: MCI-48201" in full_text
    assert "PLEASE CARRY THIS CARD FOR EVERY HOSPITAL VISIT" in full_text


@pytest.mark.asyncio
async def test_conditional_visibility_vitals_partial_patient_710_and_zero_values(mock_branding):
    import pymupdf

    # 1. Patient 710 exact pattern: empty patient_vitals, patient BP + Weight only, no clinical_record
    dis_710 = make_mock_discharge(allergies=None, follow_up_date=None)
    dis_710.patient.blood_pressure = "120/80"
    dis_710.patient.weight = 68.5
    dis_710.patient.medical_history = None
    dis_710.patient.chronic_disease = None
    dis_710.patient.personal_history = None
    dis_710.patient.family_history = None

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        svc = DischargeService(_make_discharge_mock_db(dis_710))
        data_710 = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
        pdf_710 = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    assert data_710["vitals"]["blood_pressure"] == "120/80"
    assert data_710["vitals"]["weight"] == "68.5"
    txt_710 = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_710, filetype="pdf"))
    assert "Key findings, on physical examination at the time of admission" in txt_710
    assert "General Examination :" in txt_710
    assert "Vitals :" in txt_710
    assert "BP : 120/80 mmHg" in txt_710
    assert "Weight : 68.5 kg" in txt_710
    assert "Pulse :" not in txt_710
    assert "Temp :" not in txt_710
    assert "SpO2 :" not in txt_710
    assert "Clinical Examination at the Time of Admission" not in txt_710
    assert "Not Recorded" not in txt_710

    # 2. All vitals missing or placeholder -> hide Vitals, General Exam, Clinical Exam, and Key findings parent
    dis_empty = make_mock_discharge(allergies="UNKNOWN", follow_up_date=None)
    dis_empty.patient.blood_pressure = "-"
    dis_empty.patient.weight = None
    dis_empty.patient.medical_history = None
    dis_empty.patient.chronic_disease = None

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_empty = await DischargeService(_make_discharge_mock_db(dis_empty)).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )
    txt_empty = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_empty, filetype="pdf"))
    assert "Vitals :" not in txt_empty
    assert "General Examination :" not in txt_empty
    assert "Clinical Examination at the Time of Admission" not in txt_empty
    assert "Key findings, on physical examination at the time of admission" not in txt_empty
    assert "Systemic Examination" not in txt_empty

    # 3. Falsy valid numeric values (0, 0.0) must NEVER be suppressed as missing
    dis_zero = make_mock_discharge(allergies=None)
    dis_zero.patient.weight = 0.0
    vital_zero = PatientVital(
        id=99,
        nurse_id=1,
        patient_id=597,
        temperature=0.0,
        blood_pressure="0",
        pulse_rate=0,
        oxygen_saturation=0.0,
        recorded_at=datetime(2026, 11, 20, 11, 0),
    )
    mock_db_zero = AsyncMock()

    def exec_zero(query):
        res = MagicMock()
        q = str(query)
        if "FROM discharges" in q:
            res.scalars.return_value.first.return_value = dis_zero
        elif "FROM patient_vitals" in q:
            res.scalars.return_value.first.return_value = vital_zero
            res.scalars.return_value.all.return_value = [vital_zero]
        else:
            res.scalars.return_value.first.return_value = None
            res.scalars.return_value.all.return_value = []
        return res

    mock_db_zero.execute = AsyncMock(side_effect=exec_zero)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_zero = await DischargeService(mock_db_zero).generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)
    txt_zero = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_zero, filetype="pdf"))
    assert "BP : 0 mmHg" in txt_zero
    assert "Pulse : 0 /min" in txt_zero
    assert "Temp : 0.0" in txt_zero
    assert "SpO2 : 0.0 %" in txt_zero
    assert "Weight : 0.0 kg" in txt_zero


@pytest.mark.asyncio
async def test_conditional_visibility_investigations_imaging_and_medications_matrix(mock_branding):
    import pymupdf
    from jinja2 import Environment, FileSystemLoader

    async def _render(orders, meds_val):
        dis = make_mock_discharge(post_medications=meds_val, allergies=None, follow_up_date=None)
        mock_db = AsyncMock()

        def exec_side(query):
            res = MagicMock()
            q = str(query)
            if "FROM discharges" in q:
                res.scalars.return_value.first.return_value = dis
            elif "FROM test_orders" in q:
                res.scalars.return_value.all.return_value = orders
            else:
                res.scalars.return_value.first.return_value = None
                res.scalars.return_value.all.return_value = []
            return res

        mock_db.execute = AsyncMock(side_effect=exec_side)
        with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
            svc = DischargeService(mock_db)
            data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
            pdf = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)
        html = Environment(loader=FileSystemLoader("app/templates"), autoescape=True).get_template(
            "discharge_summary_template.html"
        ).render(data=data)
        text = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
        return text, html

    # Case 1: Only Biochemistry populated + single medication without route/MAEN -> no blank filler rows or '-' cells
    t_bio = LabTest(id=10, test_code="LFT", test_name="Serum Bilirubin", category="Biochemistry")
    o_bio = TestOrder(id=10, lab_test=t_bio, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_bio.results = [TestResult(id=10, test_order_id=10, parameter_name="Total Bilirubin", result_value="0.8", unit="mg/dL", normal_range="0.2 - 1.2", is_critical=False, remark="")]
    o_bio.reports = []
    txt_bio, html_bio = await _render([o_bio], "Tab. Paracetamol | 500mg | 5 days | SOS")
    assert "Summary of key investigations during Hospitalization" in txt_bio
    assert "Laboratory" in txt_bio
    assert "Biochemistry :" in txt_bio
    assert "Haemogram :" not in txt_bio
    assert "Serology :" not in txt_bio
    assert "Other Lab Tests :" not in txt_bio
    assert "Special Investigation: Chest X-Ray" not in txt_bio
    assert "Imaging" not in txt_bio
    assert "TREATMENT ON DISCHARGE" in txt_bio
    assert 'class="blank-med-row"' not in html_bio
    assert "<td>-</td>" not in html_bio

    # Case 2: Only Chest X-Ray populated -> Special Investigation shown, Laboratory & Imaging hidden
    t_cxr = LabTest(id=11, test_code="CXR", test_name="Chest X-Ray", category="Radiology")
    o_cxr = TestOrder(id=11, lab_test=t_cxr, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_cxr.results = []
    o_cxr.reports = [LabReport(id=11, test_order_id=11, summary="Clear lung fields.")]
    txt_cxr, _ = await _render([o_cxr], None)
    assert "Summary of key investigations during Hospitalization" in txt_cxr
    assert "Special Investigation" in txt_cxr
    assert "CHEST X-RAY" in txt_cxr
    assert "Laboratory" not in txt_cxr
    assert "Imaging" not in txt_cxr
    assert "ADVICE ON DISCHARGE" not in txt_cxr

    # Case 3: Only Echo populated -> Imaging + Echo shown, Further Imaging & Investigations hidden
    t_echo = LabTest(id=12, test_code="ECHO", test_name="2D Echo", category="Cardiology")
    o_echo = TestOrder(id=12, lab_test=t_echo, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_echo.results = []
    o_echo.reports = [LabReport(id=12, test_order_id=12, summary="Normal LV function.")]
    txt_echo, _ = await _render([o_echo], None)
    assert "Imaging" in txt_echo
    assert "PORTABLE ECHO" in txt_echo
    assert "2D ECHO" in txt_echo
    assert "Normal LV function." in txt_echo
    assert "Summary of key investigations during Hospitalization" not in txt_echo

    # Case 4: Only Further Imaging (USG) populated -> Imaging + USG shown, Echo & Investigations hidden
    t_usg = LabTest(id=13, test_code="USG", test_name="USG Abdomen", category="Radiology")
    o_usg = TestOrder(id=13, lab_test=t_usg, appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_usg.results = []
    o_usg.reports = [LabReport(id=13, test_order_id=13, summary="Normal study.")]
    txt_usg, _ = await _render([o_usg], None)
    assert "Imaging" in txt_usg
    assert "USG ABDOMEN" in txt_usg
    assert "Normal study." in txt_usg
    assert "PORTABLE ECHO" not in txt_usg
    assert "Summary of key investigations during Hospitalization" not in txt_usg


@pytest.mark.asyncio
async def test_conditional_visibility_optional_header_patient_clinical_and_followup_fields(mock_branding):
    import pymupdf
    from jinja2 import Environment, FileSystemLoader

    sparse_branding = HospitalBrandingContext(
        hospital_name="Minimal Clinic",
        hospital_address=None,
        hospital_phone=None,
        hospital_email=None,
        hospital_website=None,
        logo_data_uri=mock_branding.logo_data_uri,
        is_nabh_accredited=False,
        accreditation_logo_data_uri=None,
    )

    dis = make_mock_discharge(
        diagnosis_at_discharge="N/A",
        treatment_summary="Not Recorded",
        condition_on_discharge=None,
        post_medications=None,
        home_care_instructions="--",
        follow_up_date=None,
        allergies="null",
    )
    dis.discharge_number = None
    dis.admission_date = None
    dis.discharge_date = None
    dis.diagnosis_at_admission = "-"
    dis.icd_code = "unknown"
    dis.admission_reason = "N/A"
    dis.bed = None
    dis.patient.address = None
    dis.patient.city = None
    dis.patient.state = None
    dis.patient.pincode = None
    dis.patient.phone = "-"
    dis.patient.blood_pressure = None
    dis.patient.weight = None
    dis.patient.medical_history = "Not Recorded"
    dis.patient.chronic_disease = None
    dis.patient.personal_history = "null"
    dis.patient.family_history = "-"
    dis.patient.patient_code = None
    dis.patient.insurance_provider = None
    dis.doctor.qualification = None
    dis.doctor.license_number = None
    dis.appointment.appointment_number = None
    dis.appointment.admission_number = None
    dis.appointment.admission_reason = "-"
    dis.appointment.symptoms = "Not Recorded"
    dis.appointment.appointment_date = None
    dis.appointment.appointment_time = None
    dis.appointment.insurance_provider = None
    dis.appointment.disposition = None

    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=sparse_branding)):
        svc = DischargeService(_make_discharge_mock_db(dis))
        data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
        pdf = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    html = Environment(loader=FileSystemLoader("app/templates"), autoescape=True).get_template(
        "discharge_summary_template.html"
    ).render(data=data)
    assert 'class="rh-qr-svg"' not in html
    assert 'class="rh-qr-cell"' not in html

    txt = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
    for forbidden_label_or_placeholder in (
        "Medical Registration No :",
        "Address :",
        "Phone :",
        "Email :",
        "Web :",
        "Reg.No. :",
        "Adm. Date :",
        "Dis. Date :",
        "Bed No. :",
        "Category :",
        "Contact :",
        "Discharge Category :",
        "Consult Date / Time :",
        "Final Diagnosis at the time of Discharge",
        "Diagnosis at Admission :",
        "ICD-10",
        "Present Complaints with Duration and Reason for Admission",
        "Key findings, on physical examination at the time of admission",
        "Personal History",
        "Family History",
        "Significant Past Medical and Surgical History",
        "Summary of key investigations",
        "Imaging",
        "TREATMENT ON DISCHARGE",
        "Special Instruction",
        "Hospital Course / Treatment Summary :",
        "Hospital Contact :",
        "Not Recorded",
    ):
        assert forbidden_label_or_placeholder not in txt

    # Required identity, QR structure, consultant signature, and footer instruction remain intact
    assert "Minimal Clinic" in txt
    assert "RAHUL PATIL" in txt
    assert "( Consultant Doctor, Name & Signature )" in txt
    assert "PLEASE CARRY THIS CARD FOR EVERY HOSPITAL VISIT" in txt


@pytest.mark.asyncio
async def test_m1_medication_placeholders_and_json_missing_medicine_filtered(mock_branding):
    import pymupdf

    # 1. Placeholder strings & JSON without medicine names must yield empty list
    for raw in (
        None,
        "",
        "   \t\n ",
        "-",
        "--",
        "N/A",
        "NA",
        "Not Recorded",
        "Not Applicable",
        "Unknown",
        "null",
        "undefined",
        '[{"dose": "500mg", "frequency": "1-0-1"}]',
        "N/A | 500mg | 1-0-1 | 5 days | SOS",
    ):
        assert DischargeService._parse_discharge_medications(raw) == []

        dis = make_mock_discharge(post_medications=raw, allergies=None, follow_up_date=None, home_care_instructions=None, treatment_summary=None)
        with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
            pdf_bytes = await DischargeService(_make_discharge_mock_db(dis)).generate_ruby_hall_discharge_summary_pdf(
                discharge_id=1, hospital_id=6
            )
        txt = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_bytes, filetype="pdf"))
        assert "ADVICE ON DISCHARGE" not in txt
        assert "TREATMENT ON DISCHARGE" not in txt
        assert "NAME OF MEDICINE" not in txt

    # 2. Mixed JSON (one invalid without medicine + one valid with 0 dose) keeps only valid row
    mixed_json = '[{"dose": "500mg"}, {"medicine": "Tab. Metformin", "dose": "0", "frequency": "1-0-0-0", "days": "0", "instructions": "After breakfast"}]'
    parsed = DischargeService._parse_discharge_medications(mixed_json)
    assert len(parsed) == 1
    assert parsed[0]["medicine"] == "Tab. Metformin"
    assert parsed[0]["dose"] == "0"
    assert parsed[0]["days"] == "0"
    assert parsed[0]["m"] == "1"

    dis_valid = make_mock_discharge(post_medications=mixed_json, allergies=None)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_valid = await DischargeService(_make_discharge_mock_db(dis_valid)).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )
    txt_valid = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_valid, filetype="pdf"))
    assert "TREATMENT ON DISCHARGE" in txt_valid
    assert "TAB. METFORMIN" in txt_valid


@pytest.mark.asyncio
async def test_m2_empty_lab_results_and_pending_imaging_orders_hidden(mock_branding):
    import pymupdf

    async def _run(orders):
        dis = make_mock_discharge(post_medications=None, allergies=None, follow_up_date=None)
        mock_db = AsyncMock()

        def exec_side(query):
            res = MagicMock()
            q = str(query)
            if "FROM discharges" in q:
                res.scalars.return_value.first.return_value = dis
            elif "FROM test_orders" in q:
                res.scalars.return_value.all.return_value = orders
            else:
                res.scalars.return_value.first.return_value = None
                res.scalars.return_value.all.return_value = []
            return res

        mock_db.execute = AsyncMock(side_effect=exec_side)
        with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
            svc = DischargeService(mock_db)
            data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
            pdf = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)
        txt = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
        return data, txt

    # 1. TestResult rows with None / empty / N/A / Not Recorded + empty CXR, Echo, USG, CT, MRI orders
    o_cbc = TestOrder(id=20, lab_test=LabTest(id=20, test_code="CBC", test_name="CBC", category="Hematology"), appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_cbc.results = [
        TestResult(id=201, test_order_id=20, parameter_name="Hemoglobin", result_value=None, unit="g/dL", normal_range="13-17", is_critical=False, remark=""),
        TestResult(id=202, test_order_id=20, parameter_name="Platelets", result_value="", unit="", normal_range="", is_critical=False, remark=""),
        TestResult(id=203, test_order_id=20, parameter_name="ESR", result_value="N/A", unit="", normal_range="", is_critical=False, remark=""),
        TestResult(id=204, test_order_id=20, parameter_name="WBC", result_value="Not Recorded", unit="", normal_range="", is_critical=False, remark=""),
    ]
    o_cbc.reports = []

    pending_imaging = []
    for idx, (code, name, cat) in enumerate([
        ("CXR", "Chest X-Ray", "Radiology"),
        ("ECHO", "2D Echo", "Cardiology"),
        ("USG", "USG Abdomen", "Radiology"),
        ("CT", "CT Brain Plain", "Radiology"),
        ("MRI", "MRI Spine", "Radiology"),
    ], start=21):
        ord_img = TestOrder(id=idx, lab_test=LabTest(id=idx, test_code=code, test_name=name, category=cat), appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 10, 0))
        ord_img.results = []
        ord_img.reports = [LabReport(id=idx, test_order_id=idx, summary="Not Recorded", remarks="-")]
        pending_imaging.append(ord_img)

    data_empty, txt_empty = await _run([o_cbc, *pending_imaging])
    assert data_empty["investigations"]["haemogram"] == []
    assert data_empty["investigations"]["chest_xray"] == []
    assert data_empty["investigations"]["echo"] == []
    assert data_empty["investigations"]["followup_imaging"] == []
    for unexpected in (
        "Summary of key investigations during Hospitalization",
        "Laboratory",
        "Haemogram :",
        "Special Investigation",
        "CHEST X-RAY",
        "Imaging",
        "PORTABLE ECHO",
        "USG ABDOMEN",
        "CT BRAIN PLAIN",
        "MRI SPINE",
    ):
        assert unexpected not in txt_empty

    # 2. Mixed valid numeric "0" TestResult + valid Echo + valid CT while N/A rows stay filtered
    o_cbc_valid = TestOrder(id=30, lab_test=LabTest(id=30, test_code="CBC", test_name="CBC", category="Hematology"), appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 9, 0))
    o_cbc_valid.results = [
        TestResult(id=301, test_order_id=30, parameter_name="Reticulocyte Count", result_value="0", unit="%", normal_range="0.5 - 2.5", is_critical=False, remark=""),
        TestResult(id=302, test_order_id=30, parameter_name="Immature Granulocytes", result_value="N/A", unit="", normal_range="", is_critical=False, remark=""),
    ]
    o_cbc_valid.reports = []

    o_ct_valid = TestOrder(id=31, lab_test=LabTest(id=31, test_code="CT", test_name="CT Chest", category="Radiology"), appointment_id=606, patient_id=597, ordered_at=datetime(2026, 11, 21, 11, 0))
    o_ct_valid.results = []
    o_ct_valid.reports = [LabReport(id=31, test_order_id=31, summary="Mild basal atelectasis.")]

    data_mix, txt_mix = await _run([o_cbc_valid, o_ct_valid, pending_imaging[1]])
    assert len(data_mix["investigations"]["haemogram"]) == 1
    assert data_mix["investigations"]["haemogram"][0]["value"] == "0"
    assert "Haemogram :" in txt_mix
    assert "Reticulocyte Count" in txt_mix
    assert "Immature Granulocytes" not in txt_mix
    assert "CT CHEST" in txt_mix
    assert "Mild basal atelectasis." in txt_mix
    assert "PORTABLE ECHO" not in txt_mix


@pytest.mark.asyncio
async def test_m3_vitals_date_isolation_and_historical_profile_immutability(mock_branding):
    import pymupdf

    # 1. Missing admission_date (and missing both dates) NEVER runs unbounded PatientVital lookup
    dis_no_dates = make_mock_discharge(allergies=None, follow_up_date=None)
    dis_no_dates.admission_date = None
    dis_no_dates.discharge_date = None
    dis_no_dates.appointment.check_in_time = None
    dis_no_dates.patient.blood_pressure = None
    dis_no_dates.patient.weight = None

    unrelated_old_vital = PatientVital(
        id=555, nurse_id=1, patient_id=597,
        temperature=39.2, blood_pressure="170/110", pulse_rate=120, oxygen_saturation=88.0,
        recorded_at=datetime(2024, 1, 1, 9, 0),
    )
    executed_queries = []

    mock_db_nodates = AsyncMock()
    def exec_nodates(query):
        q = str(query)
        executed_queries.append(q)
        res = MagicMock()
        if "FROM discharges" in q:
            res.scalars.return_value.first.return_value = dis_no_dates
        elif "FROM patient_vitals" in q:
            res.scalars.return_value.first.return_value = unrelated_old_vital
        else:
            res.scalars.return_value.first.return_value = None
            res.scalars.return_value.all.return_value = []
        return res

    mock_db_nodates.execute = AsyncMock(side_effect=exec_nodates)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_nodates = await DischargeService(mock_db_nodates).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )
    assert not any("FROM patient_vitals" in q for q in executed_queries)
    txt_nodates = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_nodates, filetype="pdf"))
    assert "170/110" not in txt_nodates
    assert "Vitals :" not in txt_nodates

    # 2. Historical discharge summary must NOT change BP/weight when Patient profile is edited later
    dis_hist = make_mock_discharge(
        admission_date=datetime(2026, 11, 20, 10, 0),
        discharge_date=datetime(2026, 11, 25, 14, 0),
        allergies=None,
    )
    dis_hist.discharge_status = "DISCHARGED"
    dis_hist.doctor_approved_at = datetime(2026, 11, 25, 14, 30)
    # Patient edited 3 days AFTER discharge cutoff
    dis_hist.patient.blood_pressure = "165/105"
    dis_hist.patient.weight = 99.0
    dis_hist.patient.updated_at = datetime(2026, 11, 28, 9, 0)

    admission_vital_immutable = PatientVital(
        id=10, nurse_id=1, patient_id=597,
        temperature=37.1, blood_pressure="118/78", pulse_rate=74, oxygen_saturation=98.0,
        recorded_at=datetime(2026, 11, 20, 11, 0),
    )
    mock_db_hist = AsyncMock()
    def exec_hist(query):
        res = MagicMock()
        q = str(query)
        if "FROM discharges" in q:
            res.scalars.return_value.first.return_value = dis_hist
        elif "FROM patient_vitals" in q:
            res.scalars.return_value.first.return_value = admission_vital_immutable
        else:
            res.scalars.return_value.first.return_value = None
            res.scalars.return_value.all.return_value = []
        return res

    mock_db_hist.execute = AsyncMock(side_effect=exec_hist)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        pdf_hist = await DischargeService(mock_db_hist).generate_ruby_hall_discharge_summary_pdf(
            discharge_id=1, hospital_id=6
        )
    txt_hist = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf_hist, filetype="pdf"))
    assert "BP : 118/78 mmHg" in txt_hist
    assert "Pulse : 74 /min" in txt_hist
    assert "165/105" not in txt_hist
    assert "99.0 kg" not in txt_hist


@pytest.mark.asyncio
async def test_l2_corner_cases_punctuation_missing_doctor_and_nullable_appointment(mock_branding):
    import pymupdf

    # 1. 'No significant medical history.' with trailing punctuation is suppressed;
    #    condition_on_discharge=None is NOT fabricated as 'Stable';
    #    missing doctor.name does not leak '-' into Attending Consultant or signature
    dis = make_mock_discharge(condition_on_discharge=None, allergies=None, follow_up_date=None)
    dis.appointment_id = None
    dis.appointment = None
    dis.patient.medical_history = "  No significant medical history. ; "
    dis.patient.chronic_disease = None
    dis.doctor.first_name = "-"
    dis.doctor.last_name = ""
    dis.doctor.qualification = "MD Medicine"
    dis.doctor.license_number = "MCI-999"

    vital_with_notes = PatientVital(
        id=77, nurse_id=1, patient_id=597,
        temperature=37.0, blood_pressure="120/80", pulse_rate=76, oxygen_saturation=98.0,
        recorded_at=datetime(2026, 11, 20, 11, 0),
        notes="Conscious, oriented",
    )
    queries = []
    mock_db = AsyncMock()
    def exec_l2(query):
        q = str(query)
        queries.append(q)
        res = MagicMock()
        if "FROM discharges" in q:
            res.scalars.return_value.first.return_value = dis
        elif "FROM patient_vitals" in q:
            res.scalars.return_value.first.return_value = vital_with_notes
        else:
            res.scalars.return_value.first.return_value = None
            res.scalars.return_value.all.return_value = []
        return res

    mock_db.execute = AsyncMock(side_effect=exec_l2)
    with patch("app.services.branding_resolver_service.BrandingResolverService.resolve_branding", AsyncMock(return_value=mock_branding)):
        svc = DischargeService(mock_db)
        data = await svc.get_ruby_hall_discharge_summary_data(discharge_id=1, hospital_id=6)
        pdf = await svc.generate_ruby_hall_discharge_summary_pdf(discharge_id=1, hospital_id=6)

    assert data["discharge"]["condition_on_discharge"] is None
    assert not any("FROM clinical_records" in q or "FROM test_orders" in q for q in queries)
    txt = "\n".join(p.get_text() for p in pymupdf.open(stream=pdf, filetype="pdf"))
    assert "Significant Past Medical and Surgical History" not in txt
    assert "No significant medical history" not in txt
    assert "Attending Consultant : -" not in txt
    assert "Conscious, oriented" in txt
    assert "MD Medicine" in txt
    assert "Reg. No: MCI-999" in txt
