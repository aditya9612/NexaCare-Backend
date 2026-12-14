from datetime import datetime

from pydantic import Field, field_validator

from app.core.constants import ReferrerType
from app.schemas.common_schema import BaseSchema
from app.utils.common_validators import validate_full_name, validate_mobile


def _normalize_referrer_type(v: str | None) -> str:
    if v is None or not str(v).strip():
        return ReferrerType.OTHER
    cleaned = str(v).strip().upper().replace(" ", "_")
    if cleaned not in ReferrerType.ALL:
        raise ValueError(f"Invalid referrer type. Allowed: {', '.join(sorted(ReferrerType.ALL))}")
    return cleaned


class ReferrerInlineCreate(BaseSchema):
    name: str
    phone: str | None = None
    type: str | None = ReferrerType.OTHER
    internal_doctor_id: int | None = Field(None, gt=0)
    notes: str | None = None

    @field_validator("name")
    @classmethod
    def val_name(cls, v: str) -> str:
        res = validate_full_name(v, "Referrer name")
        if res is None:
            raise ValueError("Referrer name cannot be blank")
        return res

    @field_validator("phone")
    @classmethod
    def val_phone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_mobile(v, "Referrer phone")

    @field_validator("type")
    @classmethod
    def val_type(cls, v: str | None) -> str:
        return _normalize_referrer_type(v)


class ReferrerCreate(ReferrerInlineCreate):
    hospital_id: int | None = None


class ReferrerUpdate(BaseSchema):
    name: str | None = None
    phone: str | None = None
    type: str | None = None
    internal_doctor_id: int | None = Field(None, gt=0)
    notes: str | None = None

    @field_validator("name")
    @classmethod
    def val_name(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_full_name(v, "Referrer name")

    @field_validator("phone")
    @classmethod
    def val_phone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_mobile(v, "Referrer phone")

    @field_validator("type")
    @classmethod
    def val_type(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return _normalize_referrer_type(v)


class ReferrerSummary(BaseSchema):
    id: int
    name: str
    phone: str | None = None
    type: str
    internal_doctor_id: int | None = None


class ReferrerResponse(ReferrerSummary):
    hospital_id: int
    notes: str | None = None
    patient_count: int = 0
    created_at: datetime
    updated_at: datetime
