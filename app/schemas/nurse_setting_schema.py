from datetime import datetime
from typing import Any, Optional

from pydantic import ConfigDict, Field, StrictInt, model_validator

from app.schemas.common_schema import BaseSchema


def _reject_empty_or_null_fields(data: Any, label: str) -> Any:
    """Reject empty update objects or explicit null values before Pydantic assigns defaults."""
    if isinstance(data, dict):
        if not data:
            raise ValueError(f"{label} cannot be empty")
        for key, value in data.items():
            if value is None:
                raise ValueError(f"Field '{key}' cannot be null")
    return data


class EmergencyAlertSettingResponse(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    acknowledgement_timeout_minutes: int = Field(..., ge=0, le=1440, examples=[0])


class NurseTaskSettingResponse(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    completion_timeout_minutes: int = Field(..., ge=0, le=10080, examples=[0])


class AttendanceSettingResponse(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    check_in_grace_minutes: int = Field(..., ge=0, le=240, examples=[0])
    check_out_grace_minutes: int = Field(..., ge=0, le=240, examples=[0])


class NurseSettingsResponse(BaseSchema):
    model_config = ConfigDict(
        from_attributes=True,
        extra="forbid",
        json_schema_extra={
            "example": {
                "id": 1,
                "hospital_id": 1,
                "emergency_alert": {"acknowledgement_timeout_minutes": 0},
                "nurse_task": {"completion_timeout_minutes": 0},
                "attendance": {
                    "check_in_grace_minutes": 0,
                    "check_out_grace_minutes": 0,
                },
                "created_at": "2026-12-18T00:00:00Z",
                "updated_at": "2026-12-18T00:00:00Z",
            }
        },
    )

    id: int
    hospital_id: int
    emergency_alert: EmergencyAlertSettingResponse
    nurse_task: NurseTaskSettingResponse
    attendance: AttendanceSettingResponse
    created_at: datetime
    updated_at: datetime


class EmergencyAlertSettingUpdate(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    acknowledgement_timeout_minutes: Optional[StrictInt] = Field(
        None,
        ge=0,
        le=1440,
        examples=[0],
        description="Emergency alert acknowledgement timeout in minutes (0-1440)",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_empty_or_null(cls, data: Any) -> Any:
        return _reject_empty_or_null_fields(data, "emergency_alert")

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> "EmergencyAlertSettingUpdate":
        if not self.model_fields_set:
            raise ValueError("emergency_alert cannot be empty")
        return self


class NurseTaskSettingUpdate(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    completion_timeout_minutes: Optional[StrictInt] = Field(
        None,
        ge=0,
        le=10080,
        examples=[0],
        description="Nurse task completion timeout in minutes (0-10080)",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_empty_or_null(cls, data: Any) -> Any:
        return _reject_empty_or_null_fields(data, "nurse_task")

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> "NurseTaskSettingUpdate":
        if not self.model_fields_set:
            raise ValueError("nurse_task cannot be empty")
        return self


class AttendanceSettingUpdate(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    check_in_grace_minutes: Optional[StrictInt] = Field(
        None,
        ge=0,
        le=240,
        examples=[0],
        description="Attendance check-in grace time in minutes (0-240)",
    )
    check_out_grace_minutes: Optional[StrictInt] = Field(
        None,
        ge=0,
        le=240,
        examples=[0],
        description="Attendance check-out grace time in minutes (0-240)",
    )

    @model_validator(mode="before")
    @classmethod
    def reject_empty_or_null(cls, data: Any) -> Any:
        return _reject_empty_or_null_fields(data, "attendance")

    @model_validator(mode="after")
    def require_at_least_one_field(self) -> "AttendanceSettingUpdate":
        if not self.model_fields_set:
            raise ValueError("attendance cannot be empty")
        return self


class NurseSettingsUpdate(BaseSchema):
    model_config = ConfigDict(
        from_attributes=True,
        extra="forbid",
        json_schema_extra={
            "example": {
                "emergency_alert": {"acknowledgement_timeout_minutes": 0},
                "nurse_task": {"completion_timeout_minutes": 0},
                "attendance": {
                    "check_in_grace_minutes": 0,
                    "check_out_grace_minutes": 0,
                },
            }
        },
    )

    emergency_alert: Optional[EmergencyAlertSettingUpdate] = None
    nurse_task: Optional[NurseTaskSettingUpdate] = None
    attendance: Optional[AttendanceSettingUpdate] = None

    @model_validator(mode="before")
    @classmethod
    def reject_empty_or_null(cls, data: Any) -> Any:
        return _reject_empty_or_null_fields(data, "Request body")

    @model_validator(mode="after")
    def require_at_least_one_section(self) -> "NurseSettingsUpdate":
        if not self.model_fields_set:
            raise ValueError("At least one setting category must be provided")
        return self
