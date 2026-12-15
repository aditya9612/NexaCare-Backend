from datetime import date, timedelta, timezone

from fastapi import HTTPException, Response
from fastapi.concurrency import run_in_threadpool
from jinja2 import Environment, FileSystemLoader
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.dependencies import resolve_tenant_id
from app.core.exceptions import ForbiddenException, NotFoundException
from app.core.logger import logger
from app.models.department_model import Department
from app.repositories.doctor_repository import DoctorRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.pharmacy_repository import PrescriptionRepository
from app.services.branding_resolver_service import BrandingResolverService
from app.utils.pdf_generator import html_to_pdf


class LetterheadService:
    """Service for generating prescription-context Hospital Letterhead PDFs."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.prescription_repo = PrescriptionRepository(db)
        self.patient_repo = PatientRepository(db)

    async def generate_letterhead_pdf(
        self,
        prescription_id: int,
        hospital_id: int | None = None,
        doctor_id: int | None = None,
        current_user=None,
    ) -> Response:
        tenant_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=tenant_hospital_id)
        if not prescription:
            raise NotFoundException("Prescription not found")
        if doctor_id is not None and prescription.doctor_id != doctor_id:
            raise ForbiddenException("You do not have permission to access this prescription")

        patient_name = "Walk-in Patient"
        patient_code = "-"
        patient_dob = "-"
        patient_gender_age = "-"
        patient_blood_group = "-"
        patient_phone = "-"
        patient_email = "-"
        patient_address = "-"
        patient_emergency_contact = "-"
        patient_status = "-"
        patient_allergies = "-"
        if prescription.patient_id:
            patient = await self.patient_repo.get_by_id(prescription.patient_id)
            if patient:
                patient_name = f"{patient.first_name} {patient.last_name}".strip() or "Walk-in Patient"
                patient_code = patient.patient_code or "-"
                if patient.dob:
                    patient_dob = patient.dob.strftime("%d-%m-%Y")
                gender = (patient.gender or "").strip().title()
                age_str = None
                if patient.dob:
                    today = date.today()
                    calc_age = today.year - patient.dob.year - (
                        (today.month, today.day) < (patient.dob.month, patient.dob.day)
                    )
                    age_str = f"{calc_age} Yrs"
                if gender and age_str:
                    patient_gender_age = f"{age_str} / {gender}"
                elif gender or age_str:
                    patient_gender_age = age_str or gender
                patient_blood_group = (getattr(patient, "blood_group", None) or "").strip() or "-"
                patient_phone = (patient.phone or "").strip() or "-"
                patient_email = (getattr(patient, "email", None) or "").strip() or "-"
                addr_parts = [
                    str(part).strip()
                    for part in (
                        getattr(patient, "address", None),
                        getattr(patient, "city", None),
                        getattr(patient, "state", None),
                        getattr(patient, "pincode", None),
                    )
                    if part and str(part).strip()
                ]
                patient_address = ", ".join(addr_parts) if addr_parts else "-"
                ec_name = (getattr(patient, "emergency_contact_name", None) or "").strip()
                ec_num = (getattr(patient, "emergency_contact_number", None) or "").strip()
                if ec_name and ec_num:
                    patient_emergency_contact = f"{ec_name} ({ec_num})"
                elif ec_name or ec_num:
                    patient_emergency_contact = ec_name or ec_num
                patient_status = (getattr(patient, "status", None) or "").strip().title() or "-"
                patient_allergies = (getattr(patient, "allergies", None) or "").strip() or "-"

        doctor_name = "Attending Doctor"
        doctor_specialization = "-"
        doctor_qualification = "-"
        doctor_license = "-"
        department_name = "-"
        if prescription.doctor_id:
            doctor = await DoctorRepository(self.db).get_by_id(prescription.doctor_id)
            if doctor:
                raw_name = f"{doctor.first_name} {doctor.last_name}".strip()
                doctor_name = raw_name if raw_name.lower().startswith("dr.") else f"Dr. {raw_name}"
                doctor_specialization = (doctor.specialization or "").strip() or "-"
                doctor_qualification = (doctor.qualification or "").strip() or "-"
                doctor_license = (getattr(doctor, "license_number", None) or "").strip() or "-"
                if getattr(doctor, "department_id", None):
                    dept = await self.db.get(Department, doctor.department_id)
                    if dept and dept.department_name:
                        department_name = dept.department_name.strip()

        if doctor_specialization != "-" and doctor_qualification != "-":
            doctor_spec_qual = f"{doctor_qualification} - {doctor_specialization}"
        elif doctor_qualification != "-" or doctor_specialization != "-":
            doctor_spec_qual = doctor_qualification if doctor_qualification != "-" else doctor_specialization
        else:
            doctor_spec_qual = "-"

        effective_hospital_id = prescription.hospital_id or tenant_hospital_id
        branding = await BrandingResolverService.resolve_branding(
            self.db,
            hospital_id=effective_hospital_id,
        )

        from app.utils.helpers import format_datetime_ist_12h, utc_now

        created_str = format_datetime_ist_12h(prescription.created_at, assume_utc_if_naive=True)
        downloaded_at = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = env.get_template("letterhead_template.html")
        html_content = template.render(
            hospital_name=branding.hospital_name,
            hospital_address=branding.hospital_address,
            hospital_phone=branding.hospital_phone,
            hospital_email=branding.hospital_email,
            hospital_website=branding.hospital_website,
            logo_data_uri=branding.logo_data_uri,
            is_nabh_accredited=branding.is_nabh_accredited,
            accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
            contact_line=branding.contact_line,
            prescription_number=prescription.prescription_number or "-",
            created_str=created_str,
            downloaded_at=downloaded_at,
            doctor_name=doctor_name,
            doctor_specialization=doctor_specialization,
            doctor_qualification=doctor_qualification,
            doctor_spec_qual=doctor_spec_qual,
            department_name=department_name,
            doctor_license=doctor_license,
            patient_name=patient_name,
            patient_code=patient_code,
            patient_dob=patient_dob,
            patient_gender_age=patient_gender_age,
            patient_blood_group=patient_blood_group,
            patient_phone=patient_phone,
            patient_email=patient_email,
            patient_address=patient_address,
            patient_emergency_contact=patient_emergency_contact,
            patient_status=patient_status,
            patient_allergies=patient_allergies,
        )

        try:
            pdf_bytes = await run_in_threadpool(html_to_pdf, html_content)
        except Exception as exc:
            logger.error(
                "Hospital letterhead PDF generation failed for prescription_id=%s: %s",
                prescription_id,
                exc,
            )
            raise HTTPException(status_code=500, detail="Hospital letterhead PDF generation failed")

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="hospital_letterhead_{prescription.prescription_number}.pdf"',
                "Access-Control-Expose-Headers": "Content-Disposition",
                "Cache-Control": "no-store, no-cache, must-revalidate",
                "Pragma": "no-cache",
                "Expires": "0",
            },
        )
