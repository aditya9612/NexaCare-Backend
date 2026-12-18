from datetime import date, datetime, time
from typing import Any

from pydantic import BaseModel, Field

from app.schemas.common_schema import BaseSchema


class ExtractedPrescriptionFields(BaseModel):
    """Structured schema for Gemini extraction of a Doctor Prescription."""

    patient_name: str | None = Field(default=None, description="Patient full name if explicitly stated")
    patient_code: str | None = Field(default=None, description="Patient ID / UHID / Patient Code / MRN if present")
    patient_mobile_number: str | None = Field(default=None, description="Patient mobile/phone number if present")
    doctor_name: str | None = Field(default=None, description="Prescribing doctor name if present")
    department_name: str | None = Field(default=None, description="Department or specialty if present")
    prescription_date: str | None = Field(default=None, description="Date the prescription was written (YYYY-MM-DD if clear)")
    recommended_date: str | None = Field(
        default=None,
        description="Explicitly recommended follow-up/appointment date (YYYY-MM-DD). Do NOT copy prescription_date unless explicitly stated as an appointment date.",
    )
    recommended_time: str | None = Field(
        default=None,
        description="Explicitly recommended appointment time (HH:MM or HH:MM:SS) if stated.",
    )
    appointment_type: str | None = Field(default=None, description="OPD, IPD, or Emergency if stated")
    consultation_type: str | None = Field(default=None, description="Consultation type if stated")
    symptoms: str | None = Field(default=None, description="Chief complaints or symptoms")
    diagnosis: str | None = Field(default=None, description="Diagnosis if stated")
    medicines: list[str] = Field(default_factory=list, description="List of prescribed medicines if present")
    notes: str | None = Field(default=None, description="Additional clinical notes or instructions")


class ExtractedReferralFields(BaseModel):
    """Structured schema for Gemini extraction of a Doctor Referral Letter."""

    patient_name: str | None = Field(default=None, description="Patient full name if explicitly stated")
    patient_code: str | None = Field(default=None, description="Patient ID / UHID / Patient Code / MRN if present")
    patient_mobile_number: str | None = Field(default=None, description="Patient mobile/phone number if present")
    referring_doctor_name: str | None = Field(default=None, description="Doctor writing the referral letter")
    referred_doctor_name: str | None = Field(
        default=None,
        description="Target doctor to whom the patient is referred, if explicitly named. Keep distinct from referring_doctor_name.",
    )
    referred_department_name: str | None = Field(default=None, description="Target department/specialty referred to")
    referral_date: str | None = Field(default=None, description="Date of referral letter (YYYY-MM-DD if clear)")
    recommended_date: str | None = Field(
        default=None,
        description="Explicitly recommended appointment date (YYYY-MM-DD). Do NOT copy referral_date unless explicitly stated.",
    )
    recommended_time: str | None = Field(default=None, description="Explicitly recommended appointment time if stated")
    appointment_type: str | None = Field(default=None, description="OPD, IPD, or Emergency if stated")
    consultation_type: str | None = Field(default=None, description="Consultation type if stated")
    referral_reason: str | None = Field(default=None, description="Reason for referral")
    referred_to: str | None = Field(default=None, description="Referred specialist, unit, or facility name")
    symptoms: str | None = Field(default=None, description="Symptoms mentioned in referral")
    notes: str | None = Field(default=None, description="Additional referral notes")


class AppointmentOcrConflict(BaseSchema):
    field: str
    prescription_value: Any = None
    referral_value: Any = None
    reason: str


class AppointmentOcrCandidate(BaseSchema):
    id: int
    name: str
    secondary: str | None = None


class AppointmentOcrMatchedEntities(BaseSchema):
    patient_id: int | None = None
    patient_candidates: list[AppointmentOcrCandidate] = Field(default_factory=list)
    doctor_id: int | None = None
    doctor_candidates: list[AppointmentOcrCandidate] = Field(default_factory=list)
    department_id: int | None = None
    department_candidates: list[AppointmentOcrCandidate] = Field(default_factory=list)


class AppointmentOcrDocumentSummary(BaseSchema):
    id: int
    document_type: str
    original_filename: str
    mime_type: str
    file_size: int
    extraction_status: str
    created_at: datetime | None = None


class AppointmentOcrExtractResponse(BaseSchema):
    extraction_id: int
    hospital_id: int
    appointment_id: int | None = None
    status: str
    prescription_extracted: dict[str, Any] = Field(default_factory=dict)
    referral_extracted: dict[str, Any] = Field(default_factory=dict)
    combined_draft: dict[str, Any] = Field(default_factory=dict)
    matched_entities: AppointmentOcrMatchedEntities
    conflicts: list[AppointmentOcrConflict] = Field(default_factory=list)
    missing_required_fields: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    documents: list[AppointmentOcrDocumentSummary] = Field(default_factory=list)
    created_at: datetime | None = None
    updated_at: datetime | None = None


class AppointmentOcrReviewRequest(BaseSchema):
    patient_id: int | None = None
    doctor_id: int | None = None
    department_id: int | None = None
    appointment_date: date | None = None
    appointment_time: time | None = None
    appointment_type: str | None = None
    consultation_type: str | None = None
    symptoms: str | None = None
    notes: str | None = None
    referral_reason: str | None = None
    referred_to: str | None = None
