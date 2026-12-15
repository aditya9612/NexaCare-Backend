from datetime import date, time
from typing import Any, List, Optional
from pydantic import Field, field_validator, model_validator

from app.core.constants import BookingSource, ConsultationType
from app.schemas.appointment_schema import (
    normalize_and_validate_appointment_type,
    normalize_and_validate_consultation_type,
    normalize_booking_source_value,
)
from app.schemas.common_schema import BaseSchema


class SuggestedSlotPublic(BaseSchema):
    appointment_date: date
    appointment_time: time


class PublicDoctorWorkingDay(BaseSchema):
    day_of_week: int = Field(..., ge=0, le=6, description="0=Monday … 6=Sunday")
    day_name: str = Field(..., description="MONDAY, TUESDAY, …")
    start_time: time
    end_time: time
    slot_duration_minutes: int = 30


class PublicDoctorResponse(BaseSchema):
    id: int
    hospital_id: Optional[int] = None
    hospital_name: Optional[str] = None
    name: str
    specialty: str
    department: Optional[str] = None
    department_id: Optional[int] = None
    rating: float = 4.8
    experience: Optional[int] = None
    working_days: List[str] = Field(
        default_factory=list,
        description="Active working days, e.g. MONDAY, TUESDAY",
    )
    weekly_schedule: List[PublicDoctorWorkingDay] = Field(
        default_factory=list,
        description="Per-day schedule with day_name for UI display",
    )
    availability_slots: List[str] = []
    is_available_on_date: bool = Field(
        default=False,
        description="True when the doctor has an active schedule on the queried date",
    )


class QuickBookingRequest(BaseSchema):
    patient_name: str
    patient_mobile_number: Optional[str] = None
    age: Optional[int] = Field(None, ge=0, le=150)
    doctor_id: int
    department_id: Optional[int] = None
    appointment_date: Optional[date] = None
    appointment_time: Optional[time] = None
    appointment_type: Optional[str] = None
    booking_source: Optional[BookingSource] = Field(
        default=None,
        description="Booking channel: admin, staff, doctor, patient_portal, ai_chat, or ai_voice",
    )
    symptoms: Optional[str] = None
    notes: Optional[str] = None
    consultation_type: Optional[ConsultationType] = Field(
        default=None,
        description=(
            "Predefined consultation type: New Consultation, Follow-up Consultation, "
            "Emergency Consultation, Teleconsultation, or Second Opinion"
        ),
    )
    admission_status: Optional[str] = None
    admission_recommended: Optional[bool] = False
    admission_reason: Optional[str] = None
    expected_los: Optional[int] = None
    recommended_ward: Optional[str] = None
    hospital_id: Optional[int] = None
    bed_id: Optional[int] = Field(None, ge=0, description="Accepted for payload compatibility; bed allocation requires staff authentication")
    triage_level: Optional[int] = Field(None, ge=1, le=5, description="ESI 1 (Resuscitation) to 5 (Non-Urgent)")
    triage_notes: Optional[str] = None
    disposition: Optional[str] = None
    referred_to: Optional[str] = None
    referral_reason: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def map_legacy_fields(cls, data: Any) -> Any:
        if isinstance(data, dict):
            payload = dict(data)
            if payload.get("appointment_date") is None and payload.get("date") is not None:
                payload["appointment_date"] = payload["date"]
            if payload.get("appointment_time") is None and payload.get("time_slot") is not None:
                payload["appointment_time"] = payload["time_slot"]
            if payload.get("patient_mobile_number") is None and payload.get("patient_phone") is not None:
                payload["patient_mobile_number"] = payload["patient_phone"]
            return payload
        return data

    @field_validator("appointment_type", mode="before")
    @classmethod
    def validate_type(cls, v: Any) -> Any:
        return normalize_and_validate_appointment_type(v)

    @field_validator("booking_source", mode="before")
    @classmethod
    def normalize_booking_source(cls, v: Any) -> Any:
        return normalize_booking_source_value(v)

    @field_validator("consultation_type", mode="before")
    @classmethod
    def validate_consultation_type(cls, v: Any) -> Any:
        return normalize_and_validate_consultation_type(v)

    @field_validator("appointment_time", mode="before")
    @classmethod
    def parse_appointment_time(cls, v: Any) -> Any:
        if isinstance(v, str):
            v = v.strip()
            if v.endswith("Z") or v.endswith("z"):
                time_part = v[:-1]
                try:
                    parsed_time = time.fromisoformat(time_part)
                    from datetime import timezone
                    return parsed_time.replace(tzinfo=timezone.utc)
                except ValueError:
                    pass
        return v

    @field_validator("patient_mobile_number")
    @classmethod
    def validate_patient_phone(cls, value: Optional[str]) -> Optional[str]:
        if value is not None and str(value).strip():
            from app.utils.phone_utils import validate_phone_field
            return validate_phone_field(value)
        return value

    @model_validator(mode="after")
    def validate_required_booking_inputs(self) -> "QuickBookingRequest":
        if not self.patient_name or not self.patient_name.strip():
            raise ValueError("patient_name is required")
        self.patient_name = self.patient_name.strip()
        if not self.patient_mobile_number or not str(self.patient_mobile_number).strip():
            raise ValueError("patient_mobile_number is required")
        if self.appointment_date is None:
            raise ValueError("appointment_date is required")
        if self.appointment_time is None:
            raise ValueError("appointment_time is required")
        if self.appointment_date < date.today():
            raise ValueError("Appointment date cannot be in the past")
        return self


class SymptomAnalysisRequest(BaseSchema):
    symptoms: str
    patient_name: Optional[str] = None
    patient_phone: Optional[str] = None
    gender: Optional[str] = None
    dob: Optional[date] = None

    @field_validator("dob")
    @classmethod
    def validate_dob_not_in_future(cls, value: Optional[date]) -> Optional[date]:
        if value and value > date.today():
            raise ValueError("Date of birth cannot be in the future")
        return value

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: Optional[str]) -> Optional[str]:
        if value:
            from app.utils.phone_utils import validate_phone_field
            return validate_phone_field(value)
        return value


class SymptomAnalysisResponse(BaseSchema):
    urgency_level: str
    confidence_score: float
    specialty: str
    department: Optional[str] = None
    department_id: Optional[int] = None
    suggested_doctor_id: Optional[int] = None
    suggested_doctor_name: Optional[str] = None
    available_slots: List[SuggestedSlotPublic] = []
    insights: str


class ReportUploadResponse(BaseSchema):
    document_id: int
    file_name: str
    file_url: str


class AdvancedBookingRequest(BaseSchema):
    patient_name: str
    patient_phone: str
    gender: Optional[str] = None
    dob: Optional[date] = None
    email: Optional[str] = None
    urgency_level: str
    specialty: str
    confidence_score: float
    insights: str
    doctor_id: int
    booking_date: date
    booking_time: time
    document_id: Optional[int] = None

    @field_validator("booking_date")
    @classmethod
    def validate_booking_date_not_in_past(cls, value: date) -> date:
        if value < date.today():
            raise ValueError("Appointment date cannot be in the past")
        return value

    @field_validator("patient_phone")
    @classmethod
    def validate_patient_phone(cls, value: str) -> str:
        from app.utils.phone_utils import validate_phone_field
        return validate_phone_field(value)
