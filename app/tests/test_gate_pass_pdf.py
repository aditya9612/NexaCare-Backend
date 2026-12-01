import base64
import struct
import zlib
from datetime import date, datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pymupdf
import pytest

from app.core.exceptions import BadRequestException, ForbiddenException
from app.services.discharge_service import DischargeService


def _make_gate_pass_discharge(
    *,
    discharge_status: str = "DISCHARGED",
    pharmacy_cleared: bool = True,
    billing_cleared: bool = True,
    payment_cleared: bool = True,
    doctor_approved: bool = True,
    with_optional_fields: bool = True,
):
    patient = SimpleNamespace(
        id=55,
        first_name="Amol",
        last_name="Mahajan",
        patient_code="PAT-202611295A5B8B",
        phone="+917859657856" if with_optional_fields else None,
        gender="Male" if with_optional_fields else None,
        dob=date(1999, 5, 10) if with_optional_fields else None,
    )
    dept = SimpleNamespace(department_name="Cardiology") if with_optional_fields else None
    doctor = SimpleNamespace(
        id=12,
        first_name="Chetan",
        last_name="Patil",
        department=dept,
        specialization="Cardiologist" if with_optional_fields else None,
        qualification="MBBS, MD Cardiology" if with_optional_fields else None,
        license_number="MHMC123456" if with_optional_fields else None,
    )
    bed = (
        SimpleNamespace(
            name="Bed-1D68",
            room=SimpleNamespace(name="Room 9007"),
        )
        if with_optional_fields
        else None
    )
    ts = datetime(2026, 12, 1, 10, 30, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=7,
        hospital_id=6,
        patient_id=55,
        gate_pass_number="GP-20261201-0007" if with_optional_fields else None,
        discharge_number="DIS-202611293C176C",
        discharge_status=discharge_status,
        patient=patient,
        doctor=doctor,
        bed=bed,
        admission_date=ts if with_optional_fields else None,
        discharge_date=ts if with_optional_fields else None,
        diagnosis_at_discharge="Viral Fever" if with_optional_fields else None,
        condition_on_discharge="Stable" if with_optional_fields else None,
        pharmacy_cleared=pharmacy_cleared,
        pharmacy_cleared_at=ts if (pharmacy_cleared and with_optional_fields) else None,
        pharmacy_notes="All ward medications reconciled" if with_optional_fields else None,
        billing_cleared=billing_cleared,
        billing_cleared_at=ts if (billing_cleared and with_optional_fields) else None,
        billing_notes="Final IPD bill #126 verified" if with_optional_fields else None,
        payment_cleared=payment_cleared,
        payment_cleared_at=ts if (payment_cleared and with_optional_fields) else None,
        payment_notes="Settled via UPI" if with_optional_fields else None,
        doctor_approved=doctor_approved,
        doctor_approved_by=101 if with_optional_fields else None,
        doctor_approved_at=ts if (doctor_approved and with_optional_fields) else None,
        discharge_notes="Cleared for home care" if with_optional_fields else None,
    )


def _make_png_uri(rgba: tuple[int, int, int, int]) -> str:
    def _chunk(tag: bytes, payload: bytes) -> bytes:
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)

    ihdr = struct.pack(">IIBBBBB", 4, 4, 8, 6, 0, 0, 0)
    idat = zlib.compress((b"\x00" + bytes(rgba) * 4) * 4)
    png_bytes = b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")
    return "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")


def _make_branding(is_nabh: bool = True):
    return SimpleNamespace(
        hospital_id=6,
        hospital_name="NexaCare Default Hospital",
        hospital_address="Wing B, Floor 1, Pune, Maharashtra",
        hospital_phone="+919890114346",
        hospital_email="superadmin@nexacare.com",
        hospital_website="https://nexacare.com",
        logo_data_uri=_make_png_uri((37, 99, 235, 255)),
        is_nabh_accredited=is_nabh,
        accreditation_logo_data_uri=_make_png_uri((220, 38, 38, 255)) if is_nabh else None,
        is_platform_branding=False,
    )


@pytest.mark.asyncio
async def test_gate_pass_pdf_renders_hospital_branding_patient_clearances_and_signatures():
    discharge = _make_gate_pass_discharge()
    approver = SimpleNamespace(full_name="Dr. Chetan Patil")

    mock_db = AsyncMock()
    mock_db.get = AsyncMock(return_value=approver)
    svc = DischargeService(mock_db)
    svc.repo.get_by_id = AsyncMock(return_value=discharge)

    branding = _make_branding(is_nabh=True)
    with patch(
        "app.services.branding_resolver_service.BrandingResolverService.resolve_branding",
        AsyncMock(return_value=branding),
    ):
        pdf_bytes = await svc.download_gate_pass_pdf(discharge_id=7, hospital_id=6)

    assert pdf_bytes.startswith(b"%PDF")
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    assert doc.page_count >= 1
    assert len(doc[0].get_images()) == 2  # hospital logo + NABH logo

    full_text = " ".join(" ".join(p.get_text().replace("-\n", "-") for p in doc).split())
    for expected in [
        "NexaCare Default Hospital",
        "PATIENT DISCHARGE & SECURITY EXIT GATE PASS",
        "GP-20261201-0007",
        "DIS-202611293C176C",
        "CLEARED & DISCHARGED",
        "SETTLED (NIL DUES)",
        "Amol Mahajan",
        "PAT-202611295A5B8B",
        "Room 9007",
        "Bed-1D68",
        "Viral Fever",
        "Pharmacy Clearance",
        "Billing Clearance",
        "Payment Clearance (Cashier)",
        "Doctor Final Sign-off",
        "All ward medications reconciled",
        "Final IPD bill #126 verified",
        "Settled via UPI",
        "Prepared / Issued By",
        "Billing / Accounts Dept",
        "Approved By Doctor",
        "Security Checkpoint",
        "MHMC123456",
        "CONFIDENTIAL MEDICAL RECORD",
    ]:
        assert expected in full_text, f"Missing expected text: {expected}"

    # Hardcoded fallback amount from legacy ReportLab code must never appear
    assert "36,700" not in full_text


@pytest.mark.asyncio
async def test_gate_pass_pdf_handles_missing_optional_fields_and_non_nabh():
    discharge = _make_gate_pass_discharge(
        pharmacy_cleared=True,
        billing_cleared=False,
        payment_cleared=False,
        doctor_approved=True,
        with_optional_fields=False,
    )

    mock_db = AsyncMock()
    svc = DischargeService(mock_db)
    svc.repo.get_by_id = AsyncMock(return_value=discharge)

    branding = _make_branding(is_nabh=False)
    with patch(
        "app.services.branding_resolver_service.BrandingResolverService.resolve_branding",
        AsyncMock(return_value=branding),
    ):
        pdf_bytes = await svc.download_gate_pass_pdf(discharge_id=7, hospital_id=6)

    assert pdf_bytes.startswith(b"%PDF")
    doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    assert len(doc[0].get_images()) == 1  # only hospital logo, no NABH badge

    full_text = " ".join(" ".join(p.get_text().replace("-\n", "-") for p in doc).split())
    assert "Amol Mahajan" in full_text
    assert "PENDING" in full_text
    assert "36,700" not in full_text
    assert "None" not in full_text


@pytest.mark.asyncio
async def test_gate_pass_pdf_blocks_non_discharged_and_unauthorized_patient():
    discharge = _make_gate_pass_discharge(discharge_status="PENDING_CLEARANCES")
    svc = DischargeService(AsyncMock())
    svc.repo.get_by_id = AsyncMock(return_value=discharge)

    with pytest.raises(BadRequestException):
        await svc.download_gate_pass_pdf(discharge_id=7, hospital_id=6)

    patient_user = MagicMock()
    patient_user.role = MagicMock(name="patient")
    patient_user.role.name = "patient"
    discharge_ok = _make_gate_pass_discharge(discharge_status="DISCHARGED")
    svc.repo.get_by_id = AsyncMock(return_value=discharge_ok)
    with patch(
        "app.services.patient_service.PatientService._resolve_allowed_patient_ids",
        AsyncMock(return_value=[999]),
    ):
        with pytest.raises(ForbiddenException):
            await svc.download_gate_pass_pdf(discharge_id=7, hospital_id=6, current_user=patient_user)
