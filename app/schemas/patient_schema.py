from datetime import date, datetime
import re

from pydantic import EmailStr, Field, ValidationInfo, field_validator, model_validator

from app.schemas.common_schema import BaseSchema, PaginatedResponse
from app.schemas.referrer_schema import ReferrerInlineCreate, ReferrerSummary
from app.utils.common_validators import (
    validate_full_name as common_validate_full_name,
    validate_mobile as common_validate_mobile,
    validate_not_future_date as common_validate_not_future_date,
)


VALID_BLOOD_GROUPS = {"A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"}
VALID_MARITAL_STATUSES = {"Single", "Married", "Divorced", "Widowed", "Separated"}
VALID_PATIENT_STATUSES = {"active", "inactive", "deceased"}


def validate_name_field(v: str | None, field_name: str) -> str | None:
    return common_validate_full_name(v, field_name)


def validate_phone_number_field(v: str | None, field_name: str) -> str | None:
    if v is not None:
        return common_validate_mobile(v, field_name)
    return v


def validate_phone_for_context(v: str | None, field_name: str, info: ValidationInfo) -> str | None:
    if (info.context or {}).get("bulk_import"):
        if v is None:
            return None
        cleaned = str(v).strip()
        if not cleaned or cleaned.lower() in ("null", "none", "nan"):
            return None
        try:
            return validate_phone_number_field(cleaned, field_name)
        except ValueError:
            return cleaned[:20]
    return validate_phone_number_field(v, field_name)


def validate_dob_field(v: date | None) -> date | None:
    return common_validate_not_future_date(v, "Date of birth")


def validate_blood_group_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip().upper()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("Blood group cannot be blank or 'null'")
    if cleaned not in VALID_BLOOD_GROUPS:
        raise ValueError(f"Invalid blood group. Allowed values: {', '.join(sorted(VALID_BLOOD_GROUPS))}")
    return cleaned


def validate_marital_status_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip().capitalize()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("Marital status cannot be blank or 'null'")
    if cleaned not in VALID_MARITAL_STATUSES:
        raise ValueError(f"Invalid marital status. Allowed values: {', '.join(sorted(VALID_MARITAL_STATUSES))}")
    return cleaned


def validate_pincode_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("Pincode cannot be blank or 'null'")
    if not cleaned.isdigit() or len(cleaned) not in {5, 6}:
        raise ValueError("Pincode must contain only numeric digits and be either 5 or 6 digits long")
    return cleaned


def validate_status_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip().lower()
    if not cleaned or cleaned == "null":
        raise ValueError("Status cannot be blank or 'null'")
    if cleaned not in VALID_PATIENT_STATUSES:
        raise ValueError(f"Invalid status. Allowed values: {', '.join(sorted(VALID_PATIENT_STATUSES))}")
    return cleaned


VALID_GENDERS = {"Male", "Female", "Other"}


def validate_gender_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip().capitalize()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("Gender cannot be blank or 'null'")
    if cleaned not in VALID_GENDERS:
        raise ValueError(f"Invalid gender. Allowed values: {', '.join(sorted(VALID_GENDERS))}")
    return cleaned


def validate_city_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("City cannot be blank or 'null'")
    if not re.match(r"^[a-zA-Z\s\-\'\.]+$", cleaned):
        raise ValueError("City must contain only alphabetic characters, spaces, hyphens, dots, or apostrophes")
    return cleaned


def validate_state_field(v: str | None) -> str | None:
    if v is None:
        return v
    cleaned = v.strip()
    if not cleaned or cleaned.lower() == "null":
        raise ValueError("State cannot be blank or 'null'")
    if not re.match(r"^[a-zA-Z\s\-\'\.]+$", cleaned):
        raise ValueError("State must contain only alphabetic characters, spaces, hyphens, dots, or apostrophes")
    return cleaned


def validate_weight_field(v: float | None) -> float | None:
    if v is None:
        return None
    try:
        val = float(v)
    except (ValueError, TypeError):
        raise ValueError("Weight must be a valid positive number")
    if val <= 0:
        raise ValueError("Weight must be greater than 0")
    if val > 500:
        raise ValueError("Weight cannot exceed 500 kg")
    return round(val, 2)


def validate_blood_pressure_field(v: str | None) -> str | None:
    if v is None:
        return None
    cleaned = str(v).strip()
    if not cleaned or cleaned.lower() in ("null", "none"):
        return None
    if len(cleaned) > 20:
        raise ValueError("Blood pressure cannot exceed 20 characters")
    return cleaned


def validate_patient_no_field(v: object) -> str | None:
    if v is None:
        return None
    if isinstance(v, float) and v.is_integer():
        cleaned = str(int(v))
    else:
        cleaned = str(v).strip()
    if not cleaned or cleaned.lower() in ("null", "none"):
        return None
    if len(cleaned) > 50:
        raise ValueError("Patient no cannot exceed 50 characters")
    return cleaned




class PatientCreate(BaseSchema):
    first_name: str
    last_name: str
    gender: str | None = None
    dob: date | None = None
    blood_group: str | None = None
    marital_status: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_number: str | None = None
    allergies: str | None = None
    medical_history: str | None = None
    chronic_disease: str | None = None
    personal_history: str | None = None
    family_history: str | None = None
    diagnosis: str
    weight: float | None = None
    blood_pressure: str | None = None
    insurance_provider: str | None = None
    insurance_number: str | None = None
    status: str | None = "active"
    patient_no: str | None = Field(None, max_length=50)
    preferred_language: str | None = None
    hospital_id: int | None = None
    referred_by_id: int | None = Field(None, gt=0)
    referred_by: ReferrerInlineCreate | None = None
    referral_notes: str | None = None
    assigned_doctor_id: int | None = Field(None, gt=0)

    @field_validator("patient_no", mode="before")
    @classmethod
    def check_patient_no(cls, v):
        return validate_patient_no_field(v)

    @field_validator("assigned_doctor_id", mode="before")
    @classmethod
    def val_assigned_doctor_id(cls, v):
        if isinstance(v, bool):
            raise ValueError("assigned_doctor_id must be a positive integer")
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @field_validator("first_name")
    @classmethod
    def val_first_name(cls, v: str, info: ValidationInfo) -> str:
        if (info.context or {}).get("bulk_import"):
            cleaned = " ".join(str(v).split()).strip() if v is not None else ""
            return (cleaned or "Unknown")[:100]
        res = validate_name_field(v, "First name")
        if res is None:
            raise ValueError("First name cannot be blank")
        return res

    @field_validator("last_name")
    @classmethod
    def val_last_name(cls, v: str, info: ValidationInfo) -> str:
        if (info.context or {}).get("bulk_import"):
            cleaned = " ".join(str(v).split()).strip() if v is not None else ""
            return cleaned[:100]
        res = validate_name_field(v, "Last name")
        if res is None:
            raise ValueError("Last name cannot be blank")
        return res

    @field_validator("dob")
    @classmethod
    def val_dob(cls, v: date | None) -> date | None:
        return validate_dob_field(v)

    @field_validator("blood_group")
    @classmethod
    def val_blood_group(cls, v: str | None) -> str | None:
        return validate_blood_group_field(v)

    @field_validator("marital_status")
    @classmethod
    def val_marital_status(cls, v: str | None) -> str | None:
        return validate_marital_status_field(v)

    @field_validator("phone")
    @classmethod
    def val_phone(cls, v: str | None, info: ValidationInfo) -> str | None:
        return validate_phone_for_context(v, "Phone number", info)

    @field_validator("pincode")
    @classmethod
    def val_pincode(cls, v: str | None) -> str | None:
        return validate_pincode_field(v)

    @field_validator("emergency_contact_name")
    @classmethod
    def val_emergency_contact_name(cls, v: str | None) -> str | None:
        return validate_name_field(v, "Emergency contact name")

    @field_validator("emergency_contact_number")
    @classmethod
    def val_emergency_contact_number(cls, v: str | None, info: ValidationInfo) -> str | None:
        return validate_phone_for_context(v, "Emergency contact number", info)

    @field_validator("status")
    @classmethod
    def val_status(cls, v: str | None) -> str:
        if v is None:
            return "active"
        res = validate_status_field(v)
        if res is None:
            return "active"
        return res

    @field_validator("gender")
    @classmethod
    def val_gender(cls, v: str | None) -> str | None:
        return validate_gender_field(v)

    @field_validator("city")
    @classmethod
    def val_city(cls, v: str | None) -> str | None:
        return validate_city_field(v)

    @field_validator("state")
    @classmethod
    def val_state(cls, v: str | None) -> str | None:
        return validate_state_field(v)

    @field_validator("weight")
    @classmethod
    def val_weight(cls, v: float | None) -> float | None:
        return validate_weight_field(v)

    @field_validator("blood_pressure")
    @classmethod
    def val_blood_pressure(cls, v: str | None) -> str | None:
        return validate_blood_pressure_field(v)




class PatientUpdate(BaseSchema):
    first_name: str | None = None
    last_name: str | None = None
    gender: str | None = None
    dob: date | None = None
    blood_group: str | None = None
    marital_status: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    pincode: str | None = None
    emergency_contact_name: str | None = None
    emergency_contact_number: str | None = None
    allergies: str | None = None
    medical_history: str | None = None
    chronic_disease: str | None = None
    personal_history: str | None = None
    family_history: str | None = None
    diagnosis: str | None = None
    weight: float | None = None
    blood_pressure: str | None = None
    insurance_provider: str | None = None
    insurance_number: str | None = None
    status: str | None = None
    patient_no: str | None = Field(None, max_length=50)
    preferred_language: str | None = None
    referred_by_id: int | None = Field(None, gt=0)
    referred_by: ReferrerInlineCreate | None = None
    referral_notes: str | None = None
    assigned_doctor_id: int | None = Field(None, gt=0)

    @field_validator("patient_no", mode="before")
    @classmethod
    def check_patient_no_update(cls, v):
        return validate_patient_no_field(v)

    @field_validator("assigned_doctor_id", mode="before")
    @classmethod
    def val_assigned_doctor_id(cls, v):
        if isinstance(v, bool):
            raise ValueError("assigned_doctor_id must be a positive integer")
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return v

    @field_validator("first_name")
    @classmethod
    def val_first_name(cls, v: str | None) -> str | None:
        return validate_name_field(v, "First name")

    @field_validator("last_name")
    @classmethod
    def val_last_name(cls, v: str | None) -> str | None:
        return validate_name_field(v, "Last name")

    @field_validator("dob")
    @classmethod
    def val_dob(cls, v: date | None) -> date | None:
        return validate_dob_field(v)

    @field_validator("blood_group")
    @classmethod
    def val_blood_group(cls, v: str | None) -> str | None:
        return validate_blood_group_field(v)

    @field_validator("marital_status")
    @classmethod
    def val_marital_status(cls, v: str | None) -> str | None:
        return validate_marital_status_field(v)

    @field_validator("phone")
    @classmethod
    def val_phone(cls, v: str | None, info: ValidationInfo) -> str | None:
        return validate_phone_for_context(v, "Phone number", info)

    @field_validator("pincode")
    @classmethod
    def val_pincode(cls, v: str | None) -> str | None:
        return validate_pincode_field(v)

    @field_validator("emergency_contact_name")
    @classmethod
    def val_emergency_contact_name(cls, v: str | None) -> str | None:
        return validate_name_field(v, "Emergency contact name")

    @field_validator("emergency_contact_number")
    @classmethod
    def val_emergency_contact_number(cls, v: str | None, info: ValidationInfo) -> str | None:
        return validate_phone_for_context(v, "Emergency contact number", info)

    @field_validator("status")
    @classmethod
    def val_status(cls, v: str | None) -> str | None:
        return validate_status_field(v)

    @field_validator("gender")
    @classmethod
    def val_gender(cls, v: str | None) -> str | None:
        return validate_gender_field(v)

    @field_validator("city")
    @classmethod
    def val_city(cls, v: str | None) -> str | None:
        return validate_city_field(v)

    @field_validator("state")
    @classmethod
    def val_state(cls, v: str | None) -> str | None:
        return validate_state_field(v)

    @field_validator("weight")
    @classmethod
    def val_weight(cls, v: float | None) -> float | None:
        return validate_weight_field(v)

    @field_validator("blood_pressure")
    @classmethod
    def val_blood_pressure(cls, v: str | None) -> str | None:
        return validate_blood_pressure_field(v)



class PatientBedAllocationResponse(BaseSchema):
    bed_id: int
    bed_name: str
    bed_type: str
    room_id: int
    room_number: int
    room_name: str
    floor_id: int
    floor_number: int
    floor_name: str
    allocation_time: datetime | None = None
    admission_date: datetime | None = None


class BedHistoryResponse(BaseSchema):
    floor_name: str | None = None
    room_name: str | None = None
    bed_name: str | None = None
    admitted_date: str | None = None
    discharged_date: str | None = None


class LabHistoryResponse(BaseSchema):
    test_order_id: int
    test_name: str
    category: str | None = None
    status: str
    ordered_date: str | date | None = None
    sample_collected_date: str | date | None = None
    completed_date: str | date | None = None
    report_available: bool = False


def parse_medical_history_to_bed_history(medical_history: str | None) -> list[dict]:
    if not medical_history:
        return []
        
    history_list = []
    lines = medical_history.split('\n')
    for line in lines:
        line = line.strip()
        if not line:
            continue
            
        # Parse Bed Admission:
        admission_match = re.search(
            r"\[Bed Admission\]:\s*Admitted to Bed\s+(.*?)\s+\(Room:\s*([^,)]*)(?:,\s*Floor:\s*([^)]*))?\)\s+on\s+(\d{4}-\d{2}-\d{2})",
            line
        )
        if admission_match:
            bed_name = admission_match.group(1).strip()
            room_name = admission_match.group(2).strip()
            floor_name = admission_match.group(3).strip() if admission_match.group(3) else None
            admitted_date = admission_match.group(4).strip()
            
            history_list.append({
                "floor_name": floor_name,
                "room_name": room_name,
                "bed_name": bed_name,
                "admitted_date": admitted_date,
                "discharged_date": None
            })
            continue

        # Parse Bed Discharge:
        discharge_match = re.search(
            r"\[Bed Discharge\]:\s*Discharged from Bed\s+([^(\n]+?)(?:\s+\(Room:\s*([^,)]*)(?:,\s*Floor:\s*([^)]*))?\))?\s+on\s+(\d{4}-\d{2}-\d{2})",
            line
        )
        if discharge_match:
            bed_name = discharge_match.group(1).strip()
            discharged_date = discharge_match.group(4).strip()
            
            for entry in reversed(history_list):
                if entry["bed_name"] == bed_name and entry["discharged_date"] is None:
                    entry["discharged_date"] = discharged_date
                    if discharge_match.group(2):
                        entry["room_name"] = discharge_match.group(2).strip()
                    if discharge_match.group(3):
                        entry["floor_name"] = discharge_match.group(3).strip()
                    break
            continue

        # Parse Bed Transfer:
        transfer_match = re.search(
            r"\[Bed Transfer\]:\s*Transferred from Bed\s+(.*?)\s+to Bed\s+(.*?)\s+on\s+(\d{4}-\d{2}-\d{2})\.\s*From Room\s+([^,]*),\s*Floor\s+(.*?)\s+to Room\s+([^,]*),\s*Floor\s+(.*)",
            line
        )
        if transfer_match:
            old_bed = transfer_match.group(1).strip()
            new_bed = transfer_match.group(2).strip()
            transfer_date = transfer_match.group(3).strip()
            old_room = transfer_match.group(4).strip()
            old_floor = transfer_match.group(5).strip()
            new_room = transfer_match.group(6).strip()
            new_floor = transfer_match.group(7).strip()
            
            # Close the old bed admission
            for entry in reversed(history_list):
                if entry["bed_name"] == old_bed and entry["discharged_date"] is None:
                    entry["discharged_date"] = transfer_date
                    break
            # Add the new bed admission
            history_list.append({
                "floor_name": new_floor,
                "room_name": new_room,
                "bed_name": new_bed,
                "admitted_date": transfer_date,
                "discharged_date": None
            })
            continue

    return history_list


class PatientBedAllocationResponse(BaseSchema):
    bed_id: int
    bed_name: str
    bed_type: str
    room_id: int
    room_number: int
    room_name: str
    floor_id: int
    floor_number: int
    floor_name: str
    allocation_time: datetime | None = None
    admission_date: datetime | None = None


class AssignedDoctorSummary(BaseSchema):
    id: int
    doctor_code: str | None = None
    first_name: str
    last_name: str
    full_name: str | None = None
    specialization: str | None = None
    department_id: int | None = None
    phone: str | None = None
    email: str | None = None
    availability_status: str | None = None

    @model_validator(mode="after")
    def populate_full_name(self) -> "AssignedDoctorSummary":
        if not self.full_name:
            name = f"{self.first_name} {self.last_name}".strip()
            self.full_name = f"Dr. {name}" if name else None
        return self


class PatientResponseBase(BaseSchema):
    id: int
    hospital_id: int | None = None
    hospital_name: str | None = None
    patient_code: str
    patient_no: str | None = None
    barcode_number: str | None = None
    first_name: str
    last_name: str
    gender: str | None
    dob: date | None
    blood_group: str | None
    marital_status: str | None
    phone: str | None
    email: str | None
    address: str | None
    city: str | None
    state: str | None
    pincode: str | None
    emergency_contact_name: str | None
    emergency_contact_number: str | None
    allergies: str | None
    medical_history: str | None
    chronic_disease: str | None
    personal_history: str | None = None
    family_history: str | None = None
    diagnosis: str | None = ""
    weight: float | None = None
    blood_pressure: str | None = None
    insurance_provider: str | None
    insurance_number: str | None
    status: str
    preferred_language: str | None = None
    referred_by_id: int | None = None
    referral_notes: str | None = None
    referrer: ReferrerSummary | None = None
    assigned_doctor_id: int | None = None
    assigned_doctor_name: str | None = None
    assigned_doctor: AssignedDoctorSummary | None = None
    bed_allocation: PatientBedAllocationResponse | None = None
    condition_status: str | None = None
    created_at: datetime
    updated_at: datetime
    bed_history: list[BedHistoryResponse] | None = None
    lab_history: list[LabHistoryResponse] = []

    @model_validator(mode="after")
    def populate_bed_history(self) -> "PatientResponse":
        raw_history = parse_medical_history_to_bed_history(self.medical_history)
        self.bed_history = [BedHistoryResponse.model_validate(item) for item in raw_history]
        return self


class PatientCreateResponse(PatientResponseBase):
    pass


class PatientResponse(PatientResponseBase):
    guardian_patient_id: int | None = None
    relationship_to_guardian: str | None = None


class PatientSearchQuery(BaseSchema):
    q: str = Field(..., min_length=1)
    page: int = 1
    size: int = 20


class PatientFilterQuery(BaseSchema):
    gender: str | None = None
    blood_group: str | None = None
    status: str | None = None
    page: int = 1
    size: int = 20

    @field_validator("gender")
    @classmethod
    def val_gender(cls, v: str | None) -> str | None:
        return validate_gender_field(v)

    @field_validator("blood_group")
    @classmethod
    def val_blood_group(cls, v: str | None) -> str | None:
        return validate_blood_group_field(v)

    @field_validator("status")
    @classmethod
    def val_status(cls, v: str | None) -> str | None:
        return validate_status_field(v)


class FamilyMemberCreate(BaseSchema):
    full_name: str
    relationship_type: str
    phone: str | None = None
    email: EmailStr | None = None

    @field_validator("full_name")
    @classmethod
    def validate_full_name(cls, v: str) -> str:
        if v is None:
            raise ValueError("Full name is required")
        res = validate_name_field(v, "Full name")
        if res is None:
            raise ValueError("Full name cannot be blank")
        return res

    @field_validator("relationship_type")
    @classmethod
    def validate_relationship(cls, v: str) -> str:
        if v is None:
            raise ValueError("Relationship type is required")
        cleaned = v.strip()
        if not cleaned or cleaned.lower() == "null":
            raise ValueError("Relationship type cannot be blank or 'null'")
            
        if not re.match(r"^[a-zA-Z\s]+$", cleaned):
            raise ValueError("Relationship type must contain only alphabetic characters and spaces")
            
        valid_relationships = {"Spouse", "Child", "Parent", "Sibling", "Grandparent", "Grandchild", "Guardian", "Other"}
        
        norm_map = {r.lower(): r for r in valid_relationships}
        lower_cleaned = cleaned.lower()
        if lower_cleaned not in norm_map:
            raise ValueError(f"Invalid relationship type. Allowed values: {', '.join(sorted(valid_relationships))}")
            
        return norm_map[lower_cleaned]

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        if v is None:
            return v
        return validate_phone_number_field(v, "Phone number")


class FamilyMemberResponse(BaseSchema):
    id: int
    patient_id: int
    full_name: str
    relationship_type: str
    phone: str | None
    email: str | None


class PatientDocumentCreate(BaseSchema):
    document_type: str

    @field_validator("document_type")
    @classmethod
    def check_document_type(cls, v: str) -> str:
        if v is None:
            raise ValueError("Document type is required")
            
        # Check for empty / whitespace / null string
        if not v or not v.strip() or v.lower() == "null":
            raise ValueError("Document type cannot be blank or 'null'")
            
        # Check for leading/trailing spaces
        if v.startswith(" ") or v.endswith(" "):
            raise ValueError("Document type should not contain leading or trailing spaces")
            
        val = v.strip()
        
        # Check if contains only digits or special characters
        if val.isdigit():
            raise ValueError("Document type cannot be a numeric value")
            
        if not re.match(r"^[a-zA-Z\s\-_/]+$", val):
            raise ValueError("Document type cannot contain special characters")
            
        valid_types = {
            "general",
            "report",
            "lab report",
            "prescription",
            "id proof",
            "insurance",
            "medical history",
            "consent form",
            "other",
        }
        
        # Standard normalization map
        norm_map = {
            "general": "General",
            "report": "Report",
            "lab report": "Lab Report",
            "prescription": "Prescription",
            "id proof": "ID Proof",
            "insurance": "Insurance",
            "medical history": "Medical History",
            "consent_form": "Consent Form",
            "consent": "Consent Form",
            "consent form": "Consent Form",
            "other": "Other",
            "lab_report": "Lab Report",
            "id_proof": "ID Proof",
            "medical_history": "Medical History",
        }
        
        lower_val = val.lower()
        if lower_val not in norm_map:
            raise ValueError(f"Invalid document type. Allowed types are: {', '.join(sorted(valid_types))}")
            
        return norm_map[lower_val]


class PatientDocumentResponse(BaseSchema):
    id: int
    hospital_id: int | None = None
    patient_id: int
    document_name: str
    document_type: str
    file_path: str
    created_at: datetime


class PatientListResponse(BaseSchema):
    items: list[PatientResponse]
    total: int
    page: int
    size: int
    pages: int
    active_count: int
    inactive_count: int
    new_today: int = 0
    this_month: int = 0
    ipd: int = 0
    opd: int = 0
    today_discharge: int = 0


class PatientBarcodeAdmissionResponse(BaseSchema):
    admission_id: int | None = None
    admission_number: str | None = None
    admission_date: datetime | date | None = None
    department: str | None = None
    floor_name: str | None = None
    ward_name: str | None = None
    bed_number: str | None = None
    assigned_doctor: str | None = None
    admission_status: str | None = None


class PatientBarcodeScanResponse(BaseSchema):
    patient_id: int
    patient_code: str
    barcode_number: str
    patient_name: str
    age: int | None = None
    gender: str | None = None
    mobile_number: str | None = None
    blood_group: str | None = None
    hospital_id: int | None = None
    hospital_name: str | None = None
    registration_date: datetime | None = None
    patient_status: str
    current_admission_status: str  # ADMITTED | NOT_ADMITTED | DISCHARGED
    admission_id: int | None = None
    admission_number: str | None = None
    admission_date: datetime | date | None = None
    department: str | None = None
    floor_name: str | None = None
    ward_name: str | None = None
    bed_number: str | None = None
    assigned_doctor: str | None = None
    admission_status: str | None = None
    admission: PatientBarcodeAdmissionResponse | None = None


class PatientScanBarcodeRequest(BaseSchema):
    barcode: str | None = Field(
        default=None,
        description="Scanned patient barcode in NXH + 7-digit format (e.g. NXH0000125)",
        examples=["NXH0000125"],
    )


class PatientScanBarcodeResponse(BaseSchema):
    patient_id: int
    patient_code: str
    uhid: str
    barcode_number: str
    full_name: str
    mobile: str | None = None
    hospital_id: int | None = None
    status: str
    admission_status: str  # admitted | discharged | not_admitted
    department: str | None = None
    ward: str | None = None
    floor: str | None = None
    bed_number: str | None = None


class PatientBulkUploadQueuedResponse(BaseSchema):
    job_id: str
    status: str
    filename: str
    hospital_id: int | None = None
    total_rows: int = 0
    created_at: datetime | None = None


class PatientBulkUploadErrorItem(BaseSchema):
    row: int
    error: str


class PatientBulkUploadJobResponse(BaseSchema):
    job_id: str
    status: str
    filename: str
    hospital_id: int | None = None
    uploaded_by: int | None = None
    total_rows: int = 0
    processed_rows: int = 0
    created: int = 0
    failed: int = 0
    errors: list[PatientBulkUploadErrorItem] = Field(default_factory=list)
    error_message: str | None = None
    progress_percent: float = 0.0
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class PatientBulkUploadJobSummaryResponse(BaseSchema):
    job_id: str
    status: str
    filename: str
    hospital_id: int | None = None
    uploaded_by: int | None = None
    total_rows: int = 0
    processed_rows: int = 0
    created: int = 0
    failed: int = 0
    error_message: str | None = None
    progress_percent: float = 0.0
    started_at: datetime | None = None
    completed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


