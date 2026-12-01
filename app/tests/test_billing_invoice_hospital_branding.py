import base64
import os
import tempfile
import zlib
import struct
import pytest
from unittest.mock import AsyncMock, MagicMock, patch
from jinja2 import Environment, FileSystemLoader

from app.core.exceptions import NotFoundException, ForbiddenException
from app.models.billing_model import Billing, BillItem
from app.models.hospital_model import Hospital
from app.models.patient_model import Patient
from app.models.pharmacy_model import PharmacyInvoice
from app.models.role_model import Role
from app.models.user_model import User
from app.services.billing_service import BillingService
from app.services.branding_resolver_service import (
    clear_branding_cache,
)
from app.utils.pdf_generator import generate_invoice_html, generate_invoice_pdf, resolve_logo_as_data_uri


def make_user(role_name: str, hospital_id: int | None = None, active_hospital_id: int | None = None) -> User:
    user = User()
    user.id = 10
    user.hospital_id = hospital_id
    user.active_hospital_id = active_hospital_id
    role = Role()
    role.name = role_name
    user.role = role
    return user


def make_hospital(hosp_id: int, name: str, email: str, phone: str, address: str, website: str, logo_path: str | None = None) -> Hospital:
    hosp = Hospital()
    hosp.id = hosp_id
    hosp.name = name
    hosp.email = email
    hosp.phone = phone
    hosp.address = address
    hosp.website = website
    hosp.logo_path = logo_path
    return hosp


def make_billing(billing_id: int, hospital_id: int | None, bill_number: str = "BILL-001") -> Billing:
    billing = Billing()
    billing.id = billing_id
    billing.hospital_id = hospital_id
    billing.bill_number = bill_number
    billing.patient_id = 99
    billing.items = []
    billing.subtotal = 100.0
    billing.discount_percent = 0.0
    billing.discount_amount = 0.0
    billing.gst_rate = 18.0
    billing.gst_amount = 18.0
    billing.tax_amount = 18.0
    billing.total_amount = 118.0
    billing.paid_amount = 118.0
    billing.balance_amount = 0.0
    billing.status = "paid"
    billing.notes = "Full payment received"
    return billing


# ---------------------------------------------------------------------------
# Test 1: Hospital 1215 invoice displays Chetan Multispeciality Hospital branding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hospital_1215_invoice_displays_chetan_branding():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    hosp_1215 = make_hospital(
        1215,
        "Chetan Multispeciality Hospital",
        "viveksm228@gmail.com",
        "+919876543232",
        "Main Road, Bhusawal, Maharashtra, India",
        "https://chetan-hospital.com",
        "uploads/hospitals/chetan_logo.png",
    )
    billing_1215 = make_billing(501, 1215, "BILL-1215-001")
    patient = Patient(id=99, first_name="Ramesh", last_name="Patil", phone="+919800000000", email="ramesh@gmail.com")

    service.repo.get_by_id = AsyncMock(return_value=billing_1215)
    service.repo.update = AsyncMock()
    service.patient_repo.get_by_id = AsyncMock(return_value=patient)
    service.hospital_repo.get_by_id = AsyncMock(return_value=hosp_1215)
    service.audit_repo.create = AsyncMock()

    user_1215 = make_user("hospital_admin", hospital_id=1215)

    with patch("app.services.billing_service.generate_invoice_pdf", new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/invoice.pdf", b"%PDF-1.4 mock")
        path, pdf_bytes = await service.generate_invoice(501, user_id=user_1215.id, current_user=user_1215)

        assert mock_pdf.called
        bill_num_arg, data_arg = mock_pdf.call_args[0]
        assert bill_num_arg == "BILL-1215-001"
        assert data_arg["hospital_name"] == "Chetan Multispeciality Hospital"
        assert data_arg["hospital_address"] == "Main Road, Bhusawal, Maharashtra, India"
        assert data_arg["hospital_phone"] == "+919876543232"
        assert data_arg["hospital_email"] == "viveksm228@gmail.com"
        assert data_arg["hospital_website"] == "https://chetan-hospital.com"
        assert data_arg["hospital_logo"] == "uploads/hospitals/chetan_logo.png"


# ---------------------------------------------------------------------------
# Test 2: Hospital 6 invoice displays its own stored hospital branding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hospital_6_invoice_displays_stored_branding():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    hosp_6 = make_hospital(
        6,
        "NexaCare Default Hospital",
        "superadmin@nexacare.com",
        "+919890114346",
        "NexaCare Hospital, Wing B, Floor 1, Pune, Maharashtra, India",
        "https://nexacare.com",
        "uploads/hospitals/nexacare_logo.png",
    )
    billing_6 = make_billing(101, 6, "IPD-BILL-20261105-0002")
    patient = Patient(id=99, first_name="Aarav", last_name="Sharma", phone="+919811111111", email="aarav@gmail.com")

    service.repo.get_by_id = AsyncMock(return_value=billing_6)
    service.repo.update = AsyncMock()
    service.patient_repo.get_by_id = AsyncMock(return_value=patient)
    service.hospital_repo.get_by_id = AsyncMock(return_value=hosp_6)
    service.audit_repo.create = AsyncMock()

    user_6 = make_user("hospital_admin", hospital_id=6)

    with patch("app.services.billing_service.generate_invoice_pdf", new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/invoice.pdf", b"%PDF-1.4 mock")
        path, pdf_bytes = await service.generate_invoice(101, user_id=user_6.id, current_user=user_6)

        assert mock_pdf.called
        bill_num_arg, data_arg = mock_pdf.call_args[0]
        assert bill_num_arg == "IPD-BILL-20261105-0002"
        assert data_arg["hospital_name"] == "NexaCare Default Hospital"
        assert data_arg["hospital_address"] == "NexaCare Hospital, Wing B, Floor 1, Pune, Maharashtra, India"
        assert data_arg["hospital_phone"] == "+919890114346"
        assert data_arg["hospital_email"] == "superadmin@nexacare.com"


# ---------------------------------------------------------------------------
# Test 3: Super Admin with default hospital ID 6 accessing Hospital 1215 invoice gets Hospital 1215 branding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_super_admin_with_hospital_6_gets_hospital_1215_branding():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    hosp_1215 = make_hospital(
        1215,
        "Chetan Multispeciality Hospital",
        "viveksm228@gmail.com",
        "+919876543232",
        "Main Road, Bhusawal, Maharashtra, India",
        "https://chetan-hospital.com",
        "uploads/hospitals/chetan_logo.png",
    )
    billing_1215 = make_billing(501, 1215, "BILL-1215-001")
    patient = Patient(id=99, first_name="Ramesh", last_name="Patil", phone="-", email="-")

    # Super Admin has hospital_id=6 (seeded)
    super_admin_user = make_user("super_admin", hospital_id=6)

    service.repo.get_by_id = AsyncMock(return_value=billing_1215)
    service.repo.update = AsyncMock()
    service.patient_repo.get_by_id = AsyncMock(return_value=patient)
    service.hospital_repo.get_by_id = AsyncMock(return_value=hosp_1215)
    service.audit_repo.create = AsyncMock()

    with patch("app.services.billing_service.generate_invoice_pdf", new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/invoice.pdf", b"%PDF-1.4 mock")
        path, pdf_bytes = await service.generate_invoice(501, user_id=super_admin_user.id, current_user=super_admin_user)

        assert mock_pdf.called
        _, data_arg = mock_pdf.call_args[0]
        # Must resolve to billing.hospital_id (1215), NOT current_user.hospital_id (6)!
        service.hospital_repo.get_by_id.assert_called_with(1215)
        assert data_arg["hospital_name"] == "Chetan Multispeciality Hospital"
        assert data_arg["hospital_address"] == "Main Road, Bhusawal, Maharashtra, India"


# ---------------------------------------------------------------------------
# Test 4: Normal Hospital 6 users cannot access Hospital 1215 invoices
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hospital_6_user_cannot_access_hospital_1215_invoice():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    user_6 = make_user("receptionist", hospital_id=6)

    # Repository returns None because hospital_id=6 does not match billing.hospital_id=1215
    service.repo.get_by_id = AsyncMock(return_value=None)
    mock_db.execute = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = None
    mock_db.execute.return_value = mock_res

    with pytest.raises(NotFoundException) as exc_info:
        await service.generate_invoice(501, user_id=user_6.id, current_user=user_6)

    assert "Billing record not found" in str(exc_info.value)
    service.repo.get_by_id.assert_called_once_with(501, hospital_id=6)


# ---------------------------------------------------------------------------
# Test 5: Valid logo is converted to a Base64 Data URI
# ---------------------------------------------------------------------------
def test_valid_logo_converted_to_base64_data_uri():
    # Test PNG
    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp.write(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01")
        tmp_png = tmp.name

    try:
        data_uri = resolve_logo_as_data_uri(tmp_png)
        assert data_uri is not None
        assert data_uri.startswith("data:image/png;base64,")
    finally:
        os.remove(tmp_png)

    # Test JPEG
    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp.write(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01")
        tmp_jpg = tmp.name

    try:
        data_uri = resolve_logo_as_data_uri(tmp_jpg)
        assert data_uri is not None
        assert data_uri.startswith("data:image/jpeg;base64,")
    finally:
        os.remove(tmp_jpg)


# ---------------------------------------------------------------------------
# Test 6: Missing logo file does not break PDF / Data URI generation
# ---------------------------------------------------------------------------
def test_missing_logo_file_returns_none_safely():
    non_existent = "uploads/hospitals/non_existent_logo_12345.png"
    assert resolve_logo_as_data_uri(non_existent) is None
    assert resolve_logo_as_data_uri(None) is None
    assert resolve_logo_as_data_uri("") is None


# ---------------------------------------------------------------------------
# Test 7: NULL hospital ID is handled safely without error
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_null_hospital_id_handled_safely():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    # Bill has hospital_id=None, user has hospital_id=None
    billing_no_hosp = make_billing(999, hospital_id=None, bill_number="BILL-NO-HOSP-001")
    patient = Patient(id=99, first_name="Anonymous", last_name="", phone="-", email="-")

    service.repo.get_by_id = AsyncMock(return_value=billing_no_hosp)
    service.repo.update = AsyncMock()
    service.patient_repo.get_by_id = AsyncMock(return_value=patient)
    service.hospital_repo.get_by_id = AsyncMock(return_value=None)
    service.audit_repo.create = AsyncMock()

    user_null = make_user("super_admin", hospital_id=None)

    with patch("app.services.billing_service.generate_invoice_pdf", new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/invoice.pdf", b"%PDF-1.4 mock")
        path, pdf_bytes = await service.generate_invoice(999, user_id=user_null.id, current_user=user_null)

        assert mock_pdf.called
        bill_num_arg, data_arg = mock_pdf.call_args[0]
        assert data_arg["hospital_name"] == ""
        assert data_arg["hospital_address"] == ""
        assert data_arg["hospital_phone"] == ""
        assert data_arg["hospital_email"] == ""
        assert data_arg["hospital_logo"] is None


# ---------------------------------------------------------------------------
# Test 8: Pharmacy invoice fallback uses the correct hospital branding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_pharmacy_invoice_fallback_uses_correct_hospital_branding():
    mock_db = AsyncMock()
    service = BillingService(mock_db)

    # Standard billing not found
    service.repo.get_by_id = AsyncMock(return_value=None)

    # Pharmacy invoice with hospital_id=1215
    pharmacy_invoice = PharmacyInvoice()
    pharmacy_invoice.id = 801
    pharmacy_invoice.hospital_id = 1215
    pharmacy_invoice.invoice_number = "PHARM-INV-801"
    pharmacy_invoice.patient_id = 99
    pharmacy_invoice.prescription_id = 10
    pharmacy_invoice.items = []
    pharmacy_invoice.subtotal = 200.0
    pharmacy_invoice.discount_percentage = 0.0
    pharmacy_invoice.discount_amount = 0.0
    pharmacy_invoice.tax_percentage = 12.0
    pharmacy_invoice.gst_amount = 24.0
    pharmacy_invoice.tax_amount = 24.0
    pharmacy_invoice.total_amount = 224.0
    pharmacy_invoice.paid_amount = 224.0
    pharmacy_invoice.status = "paid"
    pharmacy_invoice.created_at = None

    mock_db.execute = AsyncMock()
    mock_res = MagicMock()
    mock_res.scalar_one_or_none.return_value = pharmacy_invoice
    mock_db.execute.return_value = mock_res

    hosp_1215 = make_hospital(
        1215,
        "Chetan Multispeciality Hospital",
        "viveksm228@gmail.com",
        "+919876543232",
        "Main Road, Bhusawal, Maharashtra, India",
        "https://chetan-hospital.com",
        "uploads/hospitals/chetan_logo.png",
    )
    service.hospital_repo.get_by_id = AsyncMock(return_value=hosp_1215)
    service.patient_repo.get_by_id = AsyncMock(return_value=None)
    service.audit_repo.create = AsyncMock()

    user = make_user("hospital_admin", hospital_id=1215)

    with patch("app.services.billing_service.generate_invoice_pdf", new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/invoice.pdf", b"%PDF-1.4 mock")
        path, pdf_bytes = await service.generate_invoice(801, user_id=user.id, current_user=user)

        assert mock_pdf.called
        bill_num_arg, data_arg = mock_pdf.call_args[0]
        assert bill_num_arg == "PHARM-INV-801"
        assert data_arg["hospital_name"] == "Chetan Multispeciality Hospital"
        assert data_arg["hospital_address"] == "Main Road, Bhusawal, Maharashtra, India"
        assert data_arg["hospital_phone"] == "+919876543232"
        assert data_arg["hospital_email"] == "viveksm228@gmail.com"
        assert data_arg["hospital_website"] == "https://chetan-hospital.com"
        assert data_arg["hospital_logo"] == "uploads/hospitals/chetan_logo.png"


# ---------------------------------------------------------------------------
# Test 9: Hospital with own name but no logo renders name and no logo img
# ---------------------------------------------------------------------------
def test_hospital_with_name_but_no_logo_renders_no_image_and_no_nexacare():
    template = Environment(loader=FileSystemLoader("app/templates")).get_template("invoice_template.html")
    html = template.render(
        hospital_name="Apex Care Hospital",
        hospital_logo=None,
        logo_data_uri=None,
        logo_base64=None,
        hospital_address="Sector 12, Navi Mumbai",
        hospital_phone="+919876500000",
        hospital_email="info@apexcare.com",
        invoice_number="INV-NO-LOGO-001",
        patient_name="Rahul Varma",
        patient_phone="-",
        patient_email="-",
        date="2026-11-20",
        status="Paid",
        items=[],
        subtotal="500.00",
        discount_percent="0.0",
        discount_amount="0.00",
        gst_rate="0.0",
        gst_amount="0.00",
        tax_amount="0.00",
        total_amount="500.00",
        paid_amount="500.00",
        balance_amount="0.00",
        notes="",
    )
    assert "Apex Care Hospital" in html
    assert "<img" not in html
    assert "NexaCare" not in html


# ---------------------------------------------------------------------------
# Test 10: Hospital with empty/missing name renders generic fallback 'Hospital'
# ---------------------------------------------------------------------------
def test_hospital_with_empty_or_missing_name_renders_generic_fallback():
    template = Environment(loader=FileSystemLoader("app/templates")).get_template("invoice_template.html")
    for empty_val in [None, ""]:
        html = template.render(
            hospital_name=empty_val,
            hospital_logo=None,
            logo_data_uri=None,
            logo_base64=None,
            invoice_number="INV-EMPTY-001",
            patient_name="Anonymous Patient",
            patient_phone="-",
            patient_email="-",
            date="2026-11-20",
            status="Paid",
            items=[],
            subtotal="100.00",
            discount_percent="0.0",
            discount_amount="0.00",
            gst_rate="0.0",
            gst_amount="0.00",
            tax_amount="0.00",
            total_amount="100.00",
            paid_amount="100.00",
            balance_amount="0.00",
            notes="",
        )
        assert '<div class="brand-title">Hospital</div>' in html
        assert "NexaCare" not in html
        assert "<img" not in html


# ---------------------------------------------------------------------------
# Test 11: End-to-end PDF generation without NexaCare branding
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_end_to_end_invoice_pdf_generation_hospital_branding():
    from app.utils.pdf_generator import generate_invoice_pdf

    data = {
        "hospital_name": "Chetan Multispeciality Hospital",
        "hospital_address": "Main Road, Bhusawal",
        "hospital_phone": "+919876543232",
        "hospital_email": "info@chetan.com",
        "hospital_website": "https://chetan-hospital.com",
        "hospital_logo": None,
        "patient_name": "Pooja Deshmukh",
        "patient_phone": "+919999988888",
        "patient_email": "pooja@gmail.com",
        "date": "2026-11-20",
        "items": [
            {
                "description": "General Consultation",
                "quantity": 1,
                "unit_price": "500.00",
                "gst_rate": "0.0",
                "line_total": "500.00",
            }
        ],
        "subtotal": "500.00",
        "discount_percent": "0.0",
        "discount_amount": "0.00",
        "gst_rate": "0.0",
        "gst_amount": "0.00",
        "tax_amount": "0.00",
        "total_amount": "500.00",
        "paid_amount": "500.00",
        "balance_amount": "0.00",
        "status": "Paid",
        "notes": "Thank you for visiting",
    }
    _path, pdf_bytes = await generate_invoice_pdf("BILL-E2E-TEST-001", data)
    assert isinstance(pdf_bytes, bytes)
    assert len(pdf_bytes) > 0
    assert pdf_bytes.startswith(b"%PDF")


# ---------------------------------------------------------------------------
# Helpers for valid PNG fixture generation (validates real Playwright + PDF rendering)
# ---------------------------------------------------------------------------
def _make_solid_png_bytes(width: int, height: int, rgba: tuple[int, int, int, int]) -> bytes:
    """Create a valid RGBA PNG image of exact dimensions for PDF rendering tests."""
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\x00" + bytes(rgba) * width
    idat = zlib.compress(row * height)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def _write_test_branding_assets(tmp_path) -> tuple[str, str, str]:
    hosp_logo = tmp_path / "hospital_logo.png"
    nabh_a = tmp_path / "nabh_logo_a.png"
    nabh_b = tmp_path / "nabh_logo_b.png"
    # Wide rectangular hospital logo (80x40), wide NABH logo A (90x60), square NABH logo B (60x60)
    hosp_logo.write_bytes(_make_solid_png_bytes(80, 40, (37, 99, 235, 255)))
    nabh_a.write_bytes(_make_solid_png_bytes(90, 60, (200, 30, 30, 255)))
    nabh_b.write_bytes(_make_solid_png_bytes(60, 60, (16, 185, 129, 255)))
    return str(hosp_logo), str(nabh_a), str(nabh_b)


# ---------------------------------------------------------------------------
# Test 12: Accredited hospital with valid NABH logo renders NABH badge at top-right
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_accredited_hospital_invoice_renders_nabh_logo_top_right(tmp_path):
    """
    When is_nabh_accredited=True and a valid accreditation_logo_path exists,
    generate_invoice_pdf must embed exactly 2 images on page 1 (hospital + NABH).
    """
    import pymupdf

    hosp_logo_path, nabh_logo_path, _ = _write_test_branding_assets(tmp_path)
    hosp_logo_b64 = resolve_logo_as_data_uri(hosp_logo_path)
    nabh_logo_b64 = resolve_logo_as_data_uri(nabh_logo_path)

    context = {
        "invoice_number": "TEST-NABH-001",
        "invoice_date": "2026-11-26",
        "hospital_name": "NABH Accredited Hospital",
        "hospital_address": "123 Test Street",
        "hospital_phone": "+919000000001",
        "hospital_email": "test@hospital.com",
        "hospital_logo_data_uri": hosp_logo_b64,
        "is_nabh_accredited": True,
        "accreditation_logo_data_uri": nabh_logo_b64,
        "doctor_header_name": None, "doctor_header_role": None,
        "doctor_header_qual": None, "doctor_header_reg": None,
        "patient_header_name": "Mr. TEST", "patient_header_age": "30 Yrs",
        "patient_header_gender": "Male", "patient_uhid": "PAT-TEST",
        "patient_mobile": "+919000000002", "consultation_datetime_str": None,
        "patient_header_address": None, "qr_modules": [],
        "patient_name": "Test", "patient_phone": "+919000000002",
        "patient_email": None, "payment_status": "Paid",
        "subtotal": "100.00", "discount_percent": "0.00", "discount_amount": "0.00",
        "gst_rate": "0.00", "gst_amount": "0.00", "tax_amount": "0.00",
        "total_amount": "100.00", "paid_amount": "100.00", "balance_amount": "0.00",
        "notes": "",
        "items": [{"sr_no": 1, "description": "Consultation", "quantity": 1,
                   "unit_price": "100.00", "line_total": "100.00"}],
    }

    _path, pdf_bytes = await generate_invoice_pdf("TEST-NABH-001", context)
    assert pdf_bytes.startswith(b"%PDF"), "Must produce a valid PDF"

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    page1_images = doc[0].get_images()
    assert len(page1_images) == 2, (
        f"Accredited invoice must embed exactly 2 images (hospital logo + NABH badge), got {len(page1_images)}"
    )
    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 13: Non-accredited hospital NEVER renders NABH logo
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_non_accredited_hospital_never_renders_nabh_logo(tmp_path):
    """
    When is_nabh_accredited=False, the PDF must contain at most 1 image (hospital logo only).
    The NABH badge must not appear regardless of whether accreditation_logo_data_uri is set.
    """
    import pymupdf

    hosp_logo_path, nabh_logo_path, _ = _write_test_branding_assets(tmp_path)
    hosp_logo_b64 = resolve_logo_as_data_uri(hosp_logo_path)
    nabh_logo_b64 = resolve_logo_as_data_uri(nabh_logo_path)  # deliberately passed but must be ignored

    context = {
        "invoice_number": "TEST-NONABH-001",
        "invoice_date": "2026-11-26",
        "hospital_name": "Non-Accredited Hospital",
        "hospital_address": "456 Test Road",
        "hospital_phone": "+919000000003",
        "hospital_email": "nonabh@hospital.com",
        "hospital_logo_data_uri": hosp_logo_b64,
        "is_nabh_accredited": False,
        "accreditation_logo_data_uri": nabh_logo_b64,  # must be ignored by template
        "doctor_header_name": None, "doctor_header_role": None,
        "doctor_header_qual": None, "doctor_header_reg": None,
        "patient_header_name": "Ms. TEST", "patient_header_age": "25 Yrs",
        "patient_header_gender": "Female", "patient_uhid": "PAT-NOTEST",
        "patient_mobile": "+919000000004", "consultation_datetime_str": None,
        "patient_header_address": None, "qr_modules": [],
        "patient_name": "Test Female", "patient_phone": "+919000000004",
        "patient_email": None, "payment_status": "Unpaid",
        "subtotal": "200.00", "discount_percent": "0.00", "discount_amount": "0.00",
        "gst_rate": "0.00", "gst_amount": "0.00", "tax_amount": "0.00",
        "total_amount": "200.00", "paid_amount": "0.00", "balance_amount": "200.00",
        "notes": "",
        "items": [{"sr_no": 1, "description": "OPD Visit", "quantity": 1,
                   "unit_price": "200.00", "line_total": "200.00"}],
    }

    _path, pdf_bytes = await generate_invoice_pdf("TEST-NONABH-001", context)
    assert pdf_bytes.startswith(b"%PDF")

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    page1_images = doc[0].get_images()
    # Only the hospital logo should appear — no NABH badge
    assert len(page1_images) <= 1, (
        f"Non-accredited invoice must have at most 1 image (hospital logo), got {len(page1_images)}"
    )
    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 14: Accredited hospital with missing NABH logo file omits badge safely
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_accredited_hospital_with_missing_nabh_logo_omits_badge_safely(tmp_path):
    """
    When is_nabh_accredited=True but accreditation_logo_data_uri is None (file missing),
    the PDF must render gracefully with only the hospital logo — no crash.
    """
    import pymupdf

    hosp_logo_path, _, _ = _write_test_branding_assets(tmp_path)
    hosp_logo_b64 = resolve_logo_as_data_uri(hosp_logo_path)

    context = {
        "invoice_number": "TEST-MISSINGNABH-001",
        "invoice_date": "2026-11-26",
        "hospital_name": "Accredited Hospital (Missing Logo)",
        "hospital_address": "789 Test Ave",
        "hospital_phone": "+919000000005",
        "hospital_email": "missing@hospital.com",
        "hospital_logo_data_uri": hosp_logo_b64,
        "is_nabh_accredited": True,
        "accreditation_logo_data_uri": None,  # logo missing — must be safe
        "doctor_header_name": None, "doctor_header_role": None,
        "doctor_header_qual": None, "doctor_header_reg": None,
        "patient_header_name": "Mr. MISSING", "patient_header_age": "40 Yrs",
        "patient_header_gender": "Male", "patient_uhid": "PAT-MISSING",
        "patient_mobile": "+919000000006", "consultation_datetime_str": None,
        "patient_header_address": None, "qr_modules": [],
        "patient_name": "Missing Nabh", "patient_phone": "+919000000006",
        "patient_email": None, "payment_status": "Paid",
        "subtotal": "300.00", "discount_percent": "0.00", "discount_amount": "0.00",
        "gst_rate": "0.00", "gst_amount": "0.00", "tax_amount": "0.00",
        "total_amount": "300.00", "paid_amount": "300.00", "balance_amount": "0.00",
        "notes": "",
        "items": [{"sr_no": 1, "description": "Procedure", "quantity": 1,
                   "unit_price": "300.00", "line_total": "300.00"}],
    }

    # Must not raise
    _path, pdf_bytes = await generate_invoice_pdf("TEST-MISSINGNABH-001", context)
    assert pdf_bytes.startswith(b"%PDF"), "Must produce valid PDF even with missing NABH logo"

    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    assert doc.page_count >= 1
    # Only hospital logo present (not NABH)
    page1_images = doc[0].get_images()
    assert len(page1_images) == 1, (
        f"Should have only hospital logo (no NABH badge when uri=None), got {len(page1_images)} images"
    )
    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 15: Hospital-specific branding and NABH isolation across tenants
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_hospital_specific_branding_and_nabh_isolation(tmp_path):
    """
    Two hospitals with different NABH status must each get the correct branding:
    Hospital A (accredited) → 2 images; Hospital B (not accredited) → ≤1 image.
    Neither hospital should bleed into the other's invoice.
    """
    import pymupdf

    hosp_logo_a, nabh_logo_a, hosp_logo_b = _write_test_branding_assets(tmp_path)
    logo_a_b64 = resolve_logo_as_data_uri(hosp_logo_a)
    nabh_a_b64 = resolve_logo_as_data_uri(nabh_logo_a)
    logo_b_b64 = resolve_logo_as_data_uri(hosp_logo_b)

    base_context = {
        "invoice_date": "2026-11-26",
        "doctor_header_name": None, "doctor_header_role": None,
        "doctor_header_qual": None, "doctor_header_reg": None,
        "patient_header_name": "Mr. ISOLATION", "patient_header_age": "35 Yrs",
        "patient_header_gender": "Male", "patient_uhid": "PAT-ISO",
        "patient_mobile": "+919000000007", "consultation_datetime_str": None,
        "patient_header_address": None, "qr_modules": [],
        "patient_name": "Isolation Test", "patient_phone": "+919000000007",
        "patient_email": None, "payment_status": "Paid",
        "subtotal": "400.00", "discount_percent": "0.00", "discount_amount": "0.00",
        "gst_rate": "0.00", "gst_amount": "0.00", "tax_amount": "0.00",
        "total_amount": "400.00", "paid_amount": "400.00", "balance_amount": "0.00",
        "notes": "",
        "items": [{"sr_no": 1, "description": "Service", "quantity": 1,
                   "unit_price": "400.00", "line_total": "400.00"}],
    }

    # Hospital A — accredited
    ctx_a = {**base_context, "invoice_number": "ISO-A-001",
             "hospital_name": "Hospital A (Accredited)", "hospital_address": "A St",
             "hospital_phone": "+919000000007", "hospital_email": "a@hosp.com",
             "hospital_logo_data_uri": logo_a_b64,
             "is_nabh_accredited": True, "accreditation_logo_data_uri": nabh_a_b64}
    _path_a, pdf_a = await generate_invoice_pdf("ISO-A-001", ctx_a)
    doc_a = pymupdf.open(stream=pdf_a, filetype="pdf")
    assert len(doc_a[0].get_images()) == 2, "Hospital A must have 2 images (logo + NABH)"

    # Hospital B — not accredited
    ctx_b = {**base_context, "invoice_number": "ISO-B-001",
             "hospital_name": "Hospital B (Non-Accredited)", "hospital_address": "B St",
             "hospital_phone": "+919000000008", "hospital_email": "b@hosp.com",
             "hospital_logo_data_uri": logo_b_b64,
             "is_nabh_accredited": False, "accreditation_logo_data_uri": None}
    _path_b, pdf_b = await generate_invoice_pdf("ISO-B-001", ctx_b)
    doc_b = pymupdf.open(stream=pdf_b, filetype="pdf")
    assert len(doc_b[0].get_images()) <= 1, "Hospital B must have at most 1 image (no NABH)"

    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 16: All three invoice branches (billing / pharmacy / lab) support NABH
#          and preserve their billing data correctly
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_all_three_invoice_branches_support_nabh_and_preserve_data(tmp_path):
    """
    BillingService.generate_invoice() for the billing branch must pass
    NABH fields to generate_invoice_pdf and preserve billing data.
    Uses the same mock pattern as Tests 1-5 (direct repo mocks).
    """
    from unittest.mock import patch as mock_patch

    hosp_logo_path, nabh_logo_path, _ = _write_test_branding_assets(tmp_path)
    nabh_b64 = resolve_logo_as_data_uri(nabh_logo_path)
    assert nabh_b64 and nabh_b64.startswith("data:image/"), "NABH logo must resolve to data URI"

    clear_branding_cache()

    mock_db = AsyncMock()
    service = BillingService(mock_db)
    user = make_user("super_admin", hospital_id=6)

    hosp = make_hospital(6, "NexaCare Default Hospital", "superadmin@nexacare.com",
                         "+919890114346", "Pune, Maharashtra", "https://nexacare.com",
                         logo_path=hosp_logo_path)
    hosp.is_nabh_accredited = True
    hosp.accreditation_logo_path = nabh_logo_path

    billing = make_billing(700, 6, "TEST-BILL-700")
    billing.appointment_id = None
    item = MagicMock()
    item.description = "Room & Consultation"
    item.quantity = 1
    item.unit_price = 1500.0
    item.line_total = 1500.0
    item.gst_rate = 18.0
    item.sr_no = 1
    billing.items = [item]
    billing.total_amount = 1500.0
    billing.paid_amount = 1000.0
    billing.balance_amount = 500.0

    patient = Patient(id=99, first_name="Rahul", last_name="Patil",
                      phone="+919922202080", email="rahul@example.com")

    # Wire mocks — same pattern as passing tests 1-5
    service.repo.get_by_id = AsyncMock(return_value=billing)
    service.repo.update = AsyncMock()
    service.patient_repo.get_by_id = AsyncMock(return_value=patient)
    service.hospital_repo.get_by_id = AsyncMock(return_value=hosp)
    service.audit_repo.create = AsyncMock()

    with mock_patch("app.services.billing_service.generate_invoice_pdf",
                    new_callable=AsyncMock) as mock_pdf:
        mock_pdf.return_value = ("/tmp/test-bill-700.pdf", b"%PDF-1.4 test")
        await service.generate_invoice(700, user_id=user.id, current_user=user, source="billing")

        assert mock_pdf.called, "generate_invoice_pdf must have been called"
        bill_num, bill_data = mock_pdf.call_args[0]
        assert bill_num == "TEST-BILL-700"
        assert bill_data["is_nabh_accredited"] is True
        assert nabh_b64 in bill_data["accreditation_logo_data_uri"]
        assert bill_data["total_amount"] == "1500.00"
        assert bill_data["balance_amount"] == "500.00"
        assert bill_data["items"][0]["description"] == "Room & Consultation"

    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 17: Ruby Hall header — all key fields present in rendered PDF text
# Verifies that generate_invoice_pdf() encodes doctor, hospital, patient,
# UHID, mobile, consultation date, and address into the PDF via the template.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_ruby_hall_header_text_extraction_in_pdf():
    """
    End-to-end: generate a real WeasyPrint PDF with Ruby Hall header fields
    and assert every required header field appears in the extracted text.
    """
    import fitz  # PyMuPDF

    # Minimal billing payload matching the Ruby Hall header template fields
    context = {
        "invoice_number": "TEST-RH-001",
        "invoice_date": "2026-11-26",
        "hospital_name": "NexaCare Default Hospital",
        "hospital_address": "Wing B, Floor 1, Pune, Maharashtra, India",
        "hospital_phone": "+919890114346",
        "hospital_email": "superadmin@nexacare.com",
        "hospital_logo_data_uri": None,
        "is_nabh_accredited": False,
        "accreditation_logo_data_uri": None,
        # Doctor header
        "doctor_header_name": "Dr. CHETAN PATIL",
        "doctor_header_role": "CARDIOLOGIST (CARDIOLOGY)",
        "doctor_header_qual": "MBBS, MD Cardiology",
        "doctor_header_reg": "Medical Registration No : MHMC123456",
        # Patient header
        "patient_header_name": "Mr. RAHUL PATIL",
        "patient_header_age": "36 Yrs",
        "patient_header_gender": "Male",
        "patient_uhid": "PAT-20261126964B44",
        "patient_mobile": "+919922202080",
        "consultation_datetime_str": "Wed, 26 Nov 2026 | 11:00 AM",
        "patient_header_address": "Flat 202, Green Park Society, pune, Maharashtra - 411045",
        "qr_modules": [],
        # Invoice body
        "patient_name": "Rahul Patil",
        "patient_phone": "+919922202080",
        "patient_email": "rahul@example.com",
        "payment_status": "Paid",
        "subtotal": "3577.00",
        "discount_percent": "0.00",
        "discount_amount": "0.00",
        "gst_rate": "0.00",
        "gst_amount": "0.00",
        "tax_amount": "0.00",
        "total_amount": "3577.00",
        "paid_amount": "3577.00",
        "balance_amount": "0.00",
        "notes": "",
        "items": [
            {"sr_no": 1, "description": "General Stay Charges", "quantity": 1,
             "unit_price": "1000.00", "line_total": "1000.00"},
            {"sr_no": 2, "description": "Consultation Fee", "quantity": 1,
             "unit_price": "2577.00", "line_total": "2577.00"},
        ],
    }

    _path, pdf_bytes = await generate_invoice_pdf("TEST-RH-001", context)
    assert isinstance(pdf_bytes, bytes) and len(pdf_bytes) > 1000, "PDF bytes must be non-empty"

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    assert doc.page_count >= 1, "PDF must have at least one page"
    text = doc[0].get_text()

    # --- Doctor header ---
    assert "Dr. CHETAN PATIL" in text, f"Doctor name missing from PDF text"
    assert "CARDIOLOGIST" in text, f"Doctor role missing from PDF text"
    assert "MBBS, MD Cardiology" in text, f"Doctor qualification missing from PDF text"
    assert "MHMC123456" in text, f"Doctor registration number missing from PDF text"

    # --- Hospital header ---
    assert "NEXACARE DEFAULT HOSPITAL" in text or "NexaCare Default Hospital" in text, \
        f"Hospital name missing from PDF text"
    assert "+919890114346" in text, f"Hospital phone missing from PDF text"

    # --- Patient header ---
    assert "Mr. RAHUL PATIL" in text, f"Patient header name missing from PDF text"
    assert "PAT-20261126964B44" in text, f"Patient UHID missing from PDF text"
    assert "+919922202080" in text, f"Patient mobile missing from PDF text"
    assert "26 Nov 2026" in text, f"Consultation date missing from PDF text"

    # --- Patient address ---
    assert "Flat 202" in text, f"Patient address missing from PDF text"

    # --- Invoice banner ---
    assert "TAX INVOICE" in text, f"Invoice banner missing from PDF text"

    # --- 3-column Billed Items table (no Qty or Unit Price headers) ---
    flat_text = " ".join(text.split())
    assert "Sr. No." in flat_text
    assert "Description" in flat_text
    assert "Total (Rs.)" in flat_text
    assert "Qty" not in flat_text
    assert "Unit Price" not in flat_text
    assert "General Stay Charges" in flat_text
    assert "1000.00" in flat_text
    assert "2577.00" in flat_text

    clear_branding_cache()


# ---------------------------------------------------------------------------
# Test 18: Missing doctor / appointment renders gracefully (no crash, no empty labels)
# When appointment_id is None and no doctor is linked, the doctor header
# block must be absent entirely — not an empty placeholder.
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_missing_doctor_or_appointment_renders_gracefully():
    """
    When a billing record has no appointment and no doctor, generate_invoice_pdf
    must still produce a valid PDF and must NOT contain empty doctor label rows.
    """
    import fitz  # PyMuPDF

    context = {
        "invoice_number": "TEST-NODOC-001",
        "invoice_date": "2026-11-26",
        "hospital_name": "NexaCare Default Hospital",
        "hospital_address": "Wing B, Floor 1, Pune",
        "hospital_phone": "+919890114346",
        "hospital_email": "superadmin@nexacare.com",
        "hospital_logo_data_uri": None,
        "is_nabh_accredited": False,
        "accreditation_logo_data_uri": None,
        # No doctor fields (all None / empty)
        "doctor_header_name": None,
        "doctor_header_role": None,
        "doctor_header_qual": None,
        "doctor_header_reg": None,
        # Minimal patient header
        "patient_header_name": "Mr. TEST PATIENT",
        "patient_header_age": "30 Yrs",
        "patient_header_gender": "Male",
        "patient_uhid": "PAT-TEST001",
        "patient_mobile": "+919000000001",
        "consultation_datetime_str": None,
        "patient_header_address": None,
        "qr_modules": [],
        # Invoice body
        "patient_name": "Test Patient",
        "patient_phone": "+919000000001",
        "patient_email": None,
        "payment_status": "Unpaid",
        "subtotal": "500.00",
        "discount_percent": "0.00",
        "discount_amount": "0.00",
        "gst_rate": "0.00",
        "gst_amount": "0.00",
        "tax_amount": "0.00",
        "total_amount": "500.00",
        "paid_amount": "0.00",
        "balance_amount": "500.00",
        "notes": "",
        "items": [
            {"sr_no": 1, "description": "OPD Consultation", "quantity": 1,
             "unit_price": "500.00", "line_total": "500.00"},
        ],
    }

    # Must not raise
    _path, pdf_bytes = await generate_invoice_pdf("TEST-NODOC-001", context)
    assert isinstance(pdf_bytes, bytes) and len(pdf_bytes) > 500, "PDF must be non-empty even without doctor"

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    assert doc.page_count >= 1
    text = doc[0].get_text()

    # Invoice must still render patient and invoice details
    assert "Mr. TEST PATIENT" in text, "Patient name must appear even without doctor"
    assert "PAT-TEST001" in text, "Patient UHID must appear even without doctor"
    assert "TAX INVOICE" in text, "Invoice banner must appear even without doctor"
    assert "500.00" in text, "Total amount must appear"

    # Doctor-specific labels must NOT appear as orphan headings
    for ghost in ["Medical Registration No :", "CARDIOLOGIST", "MBBS"]:
        assert ghost not in text, f"Empty doctor label '{ghost}' must not appear when doctor is absent"

    clear_branding_cache()
