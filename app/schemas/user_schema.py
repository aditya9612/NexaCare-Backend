from datetime import date, datetime
from pydantic import EmailStr, Field, field_validator, model_validator
from app.schemas.common_schema import BaseSchema, PaginatedResponse
from app.schemas.auth_schema import GenderOption
from app.utils.common_validators import validate_full_name as common_validate_full_name
from app.utils.phone_utils import validate_phone_field

class UserCreate(BaseSchema):
    email: EmailStr
    password: str = Field(..., min_length=8, max_length=100)
    full_name: str = Field(..., min_length=2, max_length=255)
    phone: str | None = Field(None, max_length=20)
    role_id: int = Field(..., gt=0)
    hospital_id: int | None = Field(None, gt=0)
    gender: GenderOption | None = None
    date_of_birth: date | None = None

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, value: str) -> str:
        res = common_validate_full_name(value)
        if res is None:
            raise ValueError("Full name cannot be null")
        return res

    @field_validator("password")
    @classmethod
    def validate_password_complexity(cls, value: str) -> str:
        stripped = value.strip()
        if len(stripped) < 8:
            raise ValueError("Password must be at least 8 characters long")
        if not any(char.isalpha() for char in stripped):
            raise ValueError("Password must contain at least one letter")
        if not any(char.isdigit() for char in stripped):
            raise ValueError("Password must contain at least one number")
        return stripped

    @model_validator(mode="after")
    def validate_phone(self):
        if self.phone:
            self.phone = validate_phone_field(self.phone)
        return self


class UserUpdate(BaseSchema):
    email: EmailStr | None = None
    full_name: str | None = Field(None, min_length=2, max_length=255)
    phone: str | None = Field(None, max_length=20)
    gender: GenderOption | None = None
    date_of_birth: date | None = None
    profile_image: str | None = None
    is_active: bool | None = None
    hospital_id: int | None = Field(None, gt=0)

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, value: str | None) -> str | None:
        if value is not None:
            return common_validate_full_name(value)
        return value


    @model_validator(mode="after")
    def validate_phone(self):
        if self.phone:
            self.phone = validate_phone_field(self.phone)
        return self



class UserResponse(BaseSchema):
    id: int
    user_code: str
    email: EmailStr
    full_name: str
    phone: str | None
    role_id: int
    role_name: str | None = None
    hospital_id: int | None = None
    hospital_name: str | None = None
    profile_image: str | None
    gender: str | None
    date_of_birth: date | None
    is_active: bool
    status: str | None = None
    is_verified: bool
    last_login: datetime | None
    created_at: datetime
    updated_at: datetime


class HospitalAdminListWithCountsResponse(PaginatedResponse[UserResponse]):
    total_admins: int
    active_admins: int
    inactive_admins: int
