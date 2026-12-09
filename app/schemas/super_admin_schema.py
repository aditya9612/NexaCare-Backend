from datetime import datetime
from pydantic import BaseModel, Field, field_validator
from app.schemas.common_schema import BaseSchema

ALLOWED_HOSPITAL_MODULE_STATUSES = frozenset({
    "TRIAL",
    "ACTIVE",
    "INACTIVE",
    "SUSPENDED",
    "EXPIRED",
    "CANCELLED",
})

class SuperAdminDashboardResponse(BaseSchema):
    total_hospitals: int
    total_admins: int
    active_admins: int
    inactive_admins: int
    online_admins: int
    total_doctors: int
    total_staff: int
    total_patients: int
    total_appointments: int
    active_sessions: int
    system_health: str

class HospitalGrowthItem(BaseSchema):
    month: str
    count: int

class RevenueTrendItem(BaseSchema):
    month: str
    amount: float

class SuperAdminAnalyticsResponse(BaseSchema):
    hospital_growth: list[HospitalGrowthItem]
    revenue_trends: list[RevenueTrendItem]

# New response models for Overview, Patients, and Users dashboards

class DashboardOverviewResponse(BaseSchema):
    total_patients: int
    patient_growth_percentage: float
    total_appointments: int
    appointment_growth_percentage: float
    active_sessions: int
    session_growth_percentage: float
    system_health: str
    uptime_percentage: float

class PatientRegistrationItem(BaseSchema):
    month: str
    count: int

class PatientAnalyticsResponse(BaseSchema):
    total_patients: int
    patient_growth_percentage: float
    monthly_registrations: list[PatientRegistrationItem]

class UserDistribution(BaseSchema):
    admins: int
    doctors: int
    nurses: int
    staff: int

class RecentAdminItem(BaseSchema):
    id: int
    full_name: str
    email: str
    role: str
    status: str
    hospital_name: str | None = None

class UsersDashboardResponse(BaseSchema):
    user_distribution: UserDistribution
    recent_admins: list[RecentAdminItem]


class ModuleCatalogItem(BaseSchema):
    code: str
    name: str
    tier: str
    description: str | None = None
    is_active: bool = True


class HospitalModuleItem(BaseSchema):
    module_code: str
    module_name: str
    tier: str
    is_active: bool
    status: str
    activated_at: datetime | None = None
    expires_at: datetime | None = None


class HospitalModulesResponse(BaseSchema):
    hospital_id: int
    modules: list[HospitalModuleItem]


class HospitalModuleToggleRequest(BaseSchema):
    module_code: str = Field(..., min_length=1)
    is_active: bool
    status: str = "ACTIVE"

    @field_validator("module_code")
    @classmethod
    def validate_module_code_nonempty(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("module_code cannot be empty")
        return cleaned

    @field_validator("status")
    @classmethod
    def validate_module_status(cls, value: str) -> str:
        cleaned = value.strip().upper()
        if cleaned not in ALLOWED_HOSPITAL_MODULE_STATUSES:
            allowed = ", ".join(sorted(ALLOWED_HOSPITAL_MODULE_STATUSES))
            raise ValueError(f"Invalid module status '{value}'. Allowed: {allowed}")
        return cleaned


class HospitalModulesBulkUpdateRequest(BaseSchema):
    modules: list[HospitalModuleToggleRequest] = Field(..., min_length=1)

    @field_validator("modules")
    @classmethod
    def validate_unique_modules(cls, value: list[HospitalModuleToggleRequest]) -> list[HospitalModuleToggleRequest]:
        seen: set[str] = set()
        for item in value:
            if item.module_code in seen:
                raise ValueError(f"Duplicate module_code '{item.module_code}' in bulk update payload")
            seen.add(item.module_code)
        return value
