from datetime import date, datetime, time
from enum import Enum
from typing import Any

from pydantic import Field, field_validator, model_validator

from app.core.constants import BookingSource, AppointmentType, ConsultationType
from app.schemas.common_schema import BaseSchema, PaginatedResponse


def normalize_and_validate_appointment_type(v: str | None) -> str | None:
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, str):
        clean = v.strip()
        lower = clean.lower().replace("_", "-")
        if lower == "opd":
            return AppointmentType.OPD.value
        elif lower == "ipd":
            return AppointmentType.IPD.value
        elif lower == "emergency":
            return AppointmentType.EMERGENCY.value
        elif lower in ("follow-up", "followup", "follow up"):
            return AppointmentType.FOLLOW_UP.value
        elif lower in ("walk-in", "walkin", "walk in"):
            return AppointmentType.WALK_IN.value
        elif lower in ("scheduled", "routine", "consultation"):
            return AppointmentType.SCHEDULED.value
        else:
            allowed = ["OPD", "IPD", "Emergency", "Follow-up"]
            raise ValueError(f"Invalid appointment_type: '{clean}'. Allowed types are: {', '.join(allowed)}")
    return v


def normalize_booking_source_value(v):
    if v is None or (isinstance(v, str) and not v.strip()):
        return None
    if isinstance(v, str):
        return v.strip().lower()
    return v


def normalize_and_validate_consultation_type(v: Any) -> ConsultationType | None:
    if v is None:
        return None
    if isinstance(v, ConsultationType):
        return v
    if isinstance(v, str):
        clean = v.strip()
        if not clean:
            return None
        for option in ConsultationType:
            if clean == option.value:
                return option
        allowed = ", ".join(opt.value for opt in ConsultationType)
        raise ValueError(
            f"Invalid consultation_type: '{clean}'. Allowed options are: {allowed}"
        )
    allowed = ", ".join(opt.value for opt in ConsultationType)
    raise ValueError(f"Invalid consultation_type. Allowed options are: {allowed}")


class AppointmentCreate(BaseSchema):
    patient_id: int
    doctor_id: int
    department_id: int | None = None
    appointment_date: date
    appointment_time: time
    appointment_type: str | None = None
    booking_source: BookingSource | None = Field(
        default=None,
        description="Booking channel: admin, staff, doctor, patient_portal, ai_chat, or ai_voice",
    )
    symptoms: str | None = None
    notes: str | None = None
    consultation_type: ConsultationType | None = Field(
        default=None,
        description=(
            "Predefined consultation type: New Consultation, Follow-up Consultation, "
            "Emergency Consultation, Teleconsultation, or Second Opinion"
        ),
    )
    patient_name: str | None = None
    age: int | None = None
    patient_mobile_number: str | None = None
    admission_status: str | None = None
    admission_recommended: bool | None = False
    admission_reason: str | None = None
    expected_los: int | None = None
    recommended_ward: str | None = None
    hospital_id: int | None = None
    bed_id: int | None = Field(None, gt=0, description="Optional Bed ID for immediate bed allocation upon IPD booking")
    ocr_extraction_id: int | None = Field(
        None,
        gt=0,
        description="Optional reviewed Appointment OCR extraction ID to mark CONFIRMED after booking succeeds",
    )

    # Emergency Triage (ESI 1-5) & Disposition
    triage_level: int | None = Field(None, ge=1, le=5, description="ESI 1 (Resuscitation) to 5 (Non-Urgent)")
    triage_notes: str | None = None
    disposition: str | None = None
    referred_to: str | None = None
    referral_reason: str | None = None

    @field_validator("appointment_type", mode="before")
    @classmethod
    def validate_type(cls, v):
        return normalize_and_validate_appointment_type(v)

    @field_validator("booking_source", mode="before")
    @classmethod
    def normalize_booking_source(cls, v):
        return normalize_booking_source_value(v)

    @field_validator("consultation_type", mode="before")
    @classmethod
    def validate_consultation_type(cls, v):
        return normalize_and_validate_consultation_type(v)

    @field_validator("appointment_time", mode="before")
    @classmethod
    def parse_appointment_time(cls, v: any) -> any:
        if isinstance(v, str):
            v = v.strip()
            # Explicitly parse Z/z suffix to UTC timezone for compatibility across Python versions
            if v.endswith('Z') or v.endswith('z'):
                time_part = v[:-1]
                try:
                    parsed_time = time.fromisoformat(time_part)
                    from datetime import timezone
                    return parsed_time.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
        return v


class AppointmentUpdate(BaseSchema):
    department_id: int | None = None
    appointment_date: date | None = None
    appointment_time: time | None = None
    appointment_type: str | None = None
    booking_source: BookingSource | None = Field(
        default=None,
        description="Booking channel: admin, staff, doctor, patient_portal, ai_chat, or ai_voice",
    )
    appointment_status: str | None = None
    symptoms: str | None = None
    notes: str | None = None
    consultation_type: ConsultationType | None = Field(
        default=None,
        description=(
            "Predefined consultation type: New Consultation, Follow-up Consultation, "
            "Emergency Consultation, Teleconsultation, or Second Opinion"
        ),
    )
    admission_status: str | None = None
    admission_recommended: bool | None = None
    admission_reason: str | None = None
    expected_los: int | None = None
    recommended_ward: str | None = None
    hospital_id: int | None = None
    bed_id: int | None = Field(None, gt=0, description="Optional Bed ID for immediate bed allocation upon IPD booking")

    # Emergency Triage (ESI 1-5) & Disposition
    triage_level: int | None = Field(None, ge=1, le=5)
    triage_notes: str | None = None
    disposition: str | None = None
    referred_to: str | None = None
    referral_reason: str | None = None

    @field_validator("appointment_type", mode="before")
    @classmethod
    def validate_type(cls, v):
        return normalize_and_validate_appointment_type(v)

    @field_validator("booking_source", mode="before")
    @classmethod
    def normalize_booking_source(cls, v):
        return normalize_booking_source_value(v)

    @field_validator("consultation_type", mode="before")
    @classmethod
    def validate_consultation_type(cls, v):
        return normalize_and_validate_consultation_type(v)

    @field_validator("appointment_time", mode="before")
    @classmethod
    def parse_appointment_time(cls, v: any) -> any:
        if isinstance(v, str):
            v = v.strip()
            # Explicitly parse Z/z suffix to UTC timezone for compatibility across Python versions
            if v.endswith('Z') or v.endswith('z'):
                time_part = v[:-1]
                try:
                    parsed_time = time.fromisoformat(time_part)
                    from datetime import timezone
                    return parsed_time.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
        return v

    @field_validator("appointment_time")
    @classmethod
    def validate_time_not_null(cls, v):
        if v is None:
            raise ValueError("appointment_time cannot be null. Omit the field if you do not want to update the appointment time.")
        return v


class AppointmentResponse(BaseSchema):
    id: int
    hospital_id: int | None = None
    hospital_name: str | None = None
    appointment_number: str
    patient_id: int
    doctor_id: int
    department_id: int | None
    appointment_date: date
    appointment_time: time
    appointment_type: str | None
    booking_source: str | None = None
    appointment_status: str
    symptoms: str | None
    notes: str | None
    token_number: int | None
    consultation_type: str | None
    reminder_sent: bool
    created_at: datetime
    updated_at: datetime | None = None
    patient_name: str | None = None
    age: int | None = None
    patient_mobile_number: str | None = None
    
    # Receptionist Queue fields
    check_in_time: datetime | None = None
    check_out_time: datetime | None = None
    queue_token: str | None = None
    queue_status: str | None = None

    # Admission Recommendation fields
    admission_status: str | None = None
    admission_number: str | None = None
    admission_recommended: bool = False
    admission_reason: str | None = None
    expected_los: int | None = None
    recommended_ward: str | None = None
    hospital_id: int | None = None
    allocated_bed_id: int | None = None
    allocated_bed_name: str | None = None

    # Emergency Triage & Disposition fields
    triage_level: int | None = None
    triage_notes: str | None = None
    disposition: str | None = None
    referred_to: str | None = None
    referral_reason: str | None = None

    cancellation_reason: str | None = None

    @field_validator("admission_recommended", mode="before")
    @classmethod
    def coerce_admission_recommended(cls, v):
        return bool(v) if v is not None else False

    @model_validator(mode="after")
    def populate_cancellation_reason(self) -> "AppointmentResponse":
        from app.core.constants import AppointmentStatus
        if self.appointment_status in ("cancelled", AppointmentStatus.CANCELLED):
            self.cancellation_reason = self.notes
        return self


class EmergencyTriageRequest(BaseSchema):
    triage_level: int = Field(..., ge=1, le=5, description="ESI 1 (Resuscitation) to 5 (Non-Urgent)")
    triage_notes: str | None = None


class EmergencyDispositionRequest(BaseSchema):
    disposition: str = Field(..., description="ADMIT, REFER, DISCHARGE, OBSERVED")
    referred_to: str | None = None
    referral_reason: str | None = None
    notes: str | None = None


class AdmitRecommendationRequest(BaseSchema):
    diagnosis: str | None = None
    admission_reason: str = Field(..., min_length=1)
    expected_los: int | None = Field(None, ge=1)
    recommended_ward: str | None = None
    bed_id: int | None = Field(None, gt=0, description="Optional Bed ID for immediate bed allocation upon admission recommendation")
    notes: str | None = None


class AdmitRecommendationResponse(BaseSchema):
    appointment_id: int
    admission_number: str
    patient_id: int
    doctor_id: int
    appointment_status: str
    admission_status: str | None = None
    admission_recommended: bool
    admission_reason: str | None = None
    expected_los: int | None = None
    recommended_ward: str | None = None
    hospital_id: int | None = None
    diagnosis: str | None = None
    notes: str | None = None
    disposition: str | None = None
    allocated_bed_id: int | None = None
    allocated_bed_name: str | None = None


class PendingAdmissionPatientInfo(BaseSchema):
    id: int
    patient_code: str
    first_name: str
    last_name: str
    gender: str | None = None
    age: int | None = None
    phone: str | None = None


class PendingAdmissionDoctorInfo(BaseSchema):
    id: int
    first_name: str
    last_name: str
    specialization: str | None = None
    department_name: str | None = None


class PendingAdmissionItem(BaseSchema):
    appointment_id: int
    admission_number: str | None = None
    patient_id: int
    appointment_number: str
    appointment_date: date
    appointment_status: str
    admission_status: str | None = None
    admission_recommended: bool
    admission_reason: str | None = None
    expected_los: int | None = None
    recommended_ward: str | None = None
    hospital_id: int | None = None
    diagnosis: str | None = None
    patient: PendingAdmissionPatientInfo
    doctor: PendingAdmissionDoctorInfo
    created_at: datetime



class AppointmentCheckInResponse(BaseSchema):
    id: int
    appointment_number: str
    check_in_time: datetime
    appointment_status: str


class AppointmentCheckOutResponse(BaseSchema):
    id: int
    appointment_number: str
    check_out_time: datetime
    appointment_status: str


class QueueTokenResponse(BaseSchema):
    appointment_id: int
    queue_token: str
    queue_status: str


class QueueStatusResponse(BaseSchema):
    appointment_id: int
    queue_token: str | None = None
    queue_status: str


class TokenResponse(BaseSchema):
    appointment_id: int
    token_number: int    


class RescheduleRequest(BaseSchema):
    appointment_id: int
    appointment_date: date
    appointment_time: time
    notes: str | None = None

    @field_validator("appointment_time", mode="before")
    @classmethod
    def parse_appointment_time(cls, v: any) -> any:
        if isinstance(v, str):
            v = v.strip()
            # Explicitly parse Z/z suffix to UTC timezone for compatibility across Python versions
            if v.endswith('Z') or v.endswith('z'):
                time_part = v[:-1]
                try:
                    parsed_time = time.fromisoformat(time_part)
                    from datetime import timezone
                    return parsed_time.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
        return v


class CancelRequest(BaseSchema):
    appointment_id: int
    reason: str | None = None


class ConfirmRequest(BaseSchema):
    appointment_id: int


class CalendarQuery(BaseSchema):
    doctor_id: int | None = None
    start_date: date
    end_date: date


class AppointmentFilterQuery(BaseSchema):
    patient_id: int | None = None
    doctor_id: int | None = None
    department_id: int | None = None
    status: str | None = None
    admission_status: str | None = None
    appointment_date: date | None = None
    appointment_type: str | None = None
    booking_source: BookingSource | None = None
    search: str | None = None
    page: int = 1
    size: int = 20

    @field_validator("appointment_type", mode="before")
    @classmethod
    def validate_type(cls, v):
        return normalize_and_validate_appointment_type(v)

    @field_validator("booking_source", mode="before")
    @classmethod
    def normalize_booking_source(cls, v):
        return normalize_booking_source_value(v)


AppointmentListResponse = PaginatedResponse[AppointmentResponse]


class DoctorAppointmentListResponse(BaseSchema):
    items: list[AppointmentResponse]
    total: int



class AppointmentListWithCountsResponse(PaginatedResponse[AppointmentResponse]):
    total_appointments: int
    today_appointments: int
    total_scheduled: int
    completed: int
    cancelled: int
    pending: int = 0
    confirmed: int = 0
    in_progress: int = 0
    checked_in: int = 0
    checked_out: int = 0
    admitted: int = 0
    waiting: int = 0
    total_today_tokens: int = 0
    total_today_discharged: int = 0
    ipd: int = 0
    opd: int = 0


class TodayAppointmentsResponse(BaseSchema):
    items: list[AppointmentResponse] = []
    total: int = 0
    total_appointments: int = 0
    total_today_tokens: int = 0
    today_appointments: int = 0
    cancelled: int = 0
    waiting: int = 0
    completed: int = 0
    checked_in: int = 0
    checked_out: int = 0
    pending: int = 0
    confirmed: int = 0
    in_progress: int = 0
    admitted: int = 0
    ipd: int = 0
    opd: int = 0

class ConfirmedVisitResponse(BaseSchema):
    appointment_id: int
    appointment_number: str
    patient_id: int
    patient_name: str
    doctor_id: int
    doctor_name: str
    department_name: str | None = None
    appointment_date: date
    appointment_time: time
    status: str
    check_in_time: datetime | None = None
    queue_token: str | None = None
    queue_status: str | None = None


ConfirmedVisitListResponse = PaginatedResponse[ConfirmedVisitResponse]


class ScheduledDoctorResponse(BaseSchema):
    doctor_id: int
    first_name: str
    last_name: str
    specialization: str | None = None
    department_id: int | None = None
    consultation_fee: float | None = None
    day_of_week: int
    start_time: time
    end_time: time
    slot_duration_minutes: int
    is_available: bool


class AppointmentExportFormat(str, Enum):
    EXCEL = "excel"
    PDF = "pdf"
