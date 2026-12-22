from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.common_schema import BaseSchema

DocumentCategory = Literal[
    "prescription",
    "referral_letter",
    "discharge_summary",
    "lab_report",
    "medical_record",
    "identity_document",
    "general_document",
    "other",
]


class ExtractedDocumentFields(BaseModel):
    """Structured schema for Gemini extraction of any clinical or general document."""

    document_category: DocumentCategory = Field(
        default="other",
        description="Classified document type: prescription, referral_letter, discharge_summary, lab_report, medical_record, identity_document, general_document, or other",
    )
    is_appointment_relevant: bool = Field(
        default=False,
        description="True if the document contains appointment, consultation, clinical visit, or referral details; False for unrelated documents like ID cards",
    )
    patient_name: str | None = Field(default=None, description="Patient full name if explicitly stated")
    patient_code: str | None = Field(default=None, description="Patient ID / UHID / Patient Code / MRN as text only")
    patient_mobile_number: str | None = Field(default=None, description="Patient mobile/phone number if present")
    doctor_name: str | None = Field(default=None, description="Doctor name (attending, prescribing, or referred-to doctor) if stated")
    department_name: str | None = Field(default=None, description="Department or specialty if stated")
    appointment_date: str | None = Field(
        default=None,
        description="Explicitly stated appointment/follow-up/consultation date (YYYY-MM-DD). Never copy document issue date, prescription date, or DOB.",
    )
    appointment_time: str | None = Field(
        default=None,
        description="Explicitly stated appointment time (HH:MM or HH:MM:SS) if stated.",
    )
    symptoms: str | None = Field(default=None, description="Chief complaints or symptoms if stated")
    diagnosis: str | None = Field(default=None, description="Diagnosis or clinical impression if stated")
    consultation_type: str | None = Field(default=None, description="Consultation type if stated")
    appointment_type: str | None = Field(default=None, description="OPD, IPD, or Emergency if stated")
    notes: str | None = Field(default=None, description="Relevant clinical or scheduling instructions")


ExtractedPrescriptionFields = ExtractedDocumentFields


class ExtractedReferralFields(BaseModel):
    """Structured schema kept for backward-compatible type exports."""

    patient_name: str | None = None
    patient_code: str | None = None
    patient_mobile_number: str | None = None
    referring_doctor_name: str | None = None
    referred_doctor_name: str | None = None
    referred_department_name: str | None = None
    referral_date: str | None = None
    recommended_date: str | None = None
    recommended_time: str | None = None
    appointment_type: str | None = None
    consultation_type: str | None = None
    referral_reason: str | None = None
    referred_to: str | None = None
    symptoms: str | None = None
    notes: str | None = None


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
    document_category: str | None = None
    is_appointment_relevant: bool = True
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


class PatientPrescriptionSummary(BaseSchema):
    prescription_id: int
    prescription_number: str | None = None
    prescription_date: datetime | None = None
    doctor_id: int | None = None
    doctor_name: str | None = None
    patient_id: int
    patient_name: str
    status: str | None = None


class PatientPrescriptionListResponse(BaseSchema):
    patient_id: int
    total: int
    page: int
    size: int
    items: list[PatientPrescriptionSummary] = Field(default_factory=list)
