from datetime import datetime, timezone
from typing import Literal
from pydantic import BaseModel, Field, field_validator

from app.schemas.common_schema import BaseSchema


class PatientUpdateCreate(BaseSchema):
    patient_id: int
    update_type: str
    message: str
    severity: Literal["NORMAL", "WARNING", "CRITICAL"]


class PatientUpdateUpdate(BaseModel):
    update_type: str | None = Field(None, max_length=100)
    message: str | None = None
    severity: Literal["NORMAL", "WARNING", "CRITICAL"] | None = None
    created_at: datetime | None = None

    @field_validator("update_type", "message")
    @classmethod
    def strip_text(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("cannot be empty or only spaces")
        return stripped

    @field_validator("created_at")
    @classmethod
    def normalize_created_at_utc_naive(cls, value: datetime | None) -> datetime | None:
        if value is not None and value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value


class PatientUpdateResponse(BaseSchema):
    update_id: int
    patient_id: int
    nurse_name: str
    update_type: str
    message: str
    severity: str
    created_at: datetime


class EmergencyAlertCreate(BaseSchema):
    patient_id: int
    appointment_id: int = Field(..., description="Appointment ID (Required, cannot be null)")
    emergency_type: str = Field(..., min_length=1, max_length=100)
    message: str = Field(..., min_length=1)


class EmergencyAlertUpdate(BaseSchema):
    appointment_id: int | None = None
    emergency_type: str | None = None
    message: str | None = None


class EmergencyAlertResponse(BaseSchema):
    id: int
    patient_id: int
    patient_name: str | None = None
    patient_code: str | None = None
    nurse_id: int
    nurse_name: str | None = None
    appointment_id: int | None = None
    appointment_number: str | None = None
    doctor_id: int | None = None
    doctor_name: str | None = None
    emergency_type: str
    message: str
    status: str = "pending"
    acknowledged_at: datetime | None = None
    acknowledged_by: int | None = None
    created_at: datetime


class EmergencyAlertListResponse(BaseSchema):
    items: list[EmergencyAlertResponse] = Field(default_factory=list)
    total_alerts: int = 0
    acknowledged_alerts: int = 0
    pending_alerts: int = 0
