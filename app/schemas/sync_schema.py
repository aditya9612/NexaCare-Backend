"""Pydantic schemas for NexaCare Offline-First Synchronization Engine.
Strictly healthcare domain schemas supporting the Seven Approved Operations.
"""
import re
from datetime import date, datetime
from typing import Any, Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.common_schema import BaseSchema


# ---------------------------------------------------------------------------
# Approved Operation Types Constant & Aliases
# ---------------------------------------------------------------------------
APPROVED_OPERATION_TYPES = {
    "PATIENT_REGISTER",
    "TRIAGE_ASSESSMENT",
    "VITALS_RECORD",
    "CLINICAL_NOTE_DRAFT_CREATE",
    "CLINICAL_PHOTO_ATTACH",
    "NURSE_ATTENDANCE_PUNCH",
    "APPOINTMENT_WALKIN_REQUEST",
}

# Explicit backward-compatible alias normalization for semantically identical mobile client names
OPERATION_ALIAS_MAP = {
    "PATIENT_DEMOGRAPHIC_INTAKE": "PATIENT_REGISTER",
    "VITAL_SIGNS_LOG": "VITALS_RECORD",
    "CLINICAL_NOTE_DRAFT": "CLINICAL_NOTE_DRAFT_CREATE",
}

# Operations strictly excluded from offline sync (must use online authoritative workflows)
EXCLUDED_OPERATIONS = {
    "APPOINTMENT_SCHEDULE_INTAKE",
    "PRESCRIPTION_PRE_ORDER",
    "PRESCRIPTION_CREATE",
    "LAB_ORDER_CREATE",
    "BILLING_RECEIPT_STAMP",
    "BILL_GENERATE",
    "PAYMENT_COLLECT",
    "REFUND_PROCESS",
    "INSURANCE_CLAIM_SUBMIT",
    "MEDICATION_DISPENSE_RECORD",
    "PHARMACY_DISPENSE",
    "STAFF_ATTENDANCE_RECORD",
    "BLOOD_CROSSMATCH",
    "BLOOD_UNIT_CROSSMATCH",
    "BED_ALLOCATION_TRANSFER",
    "BED_ALLOCATION",
    "INPATIENT_TRANSFER",
    "DISCHARGE_FINALIZATION",
    "DISCHARGE_SUMMARY_FINALIZE",
    "CLINICAL_NOTE_SIGN",
    "NARCOTICS_ADMINISTER",
}


# ---------------------------------------------------------------------------
# Device Management Schemas
# ---------------------------------------------------------------------------
class DeviceRegisterRequest(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64, description="Unique device fingerprint / UUID")
    device_name: str = Field(..., min_length=2, max_length=128, description="Human readable device name")
    client_app_version: str = Field(..., min_length=1, max_length=32, description="Client build/app version")
    public_key_pem: Optional[str] = Field(None, description="Optional RSA/ECDSA public key PEM")


class DeviceRegisterResponse(BaseSchema):
    device_id: str
    device_name: str
    hospital_id: int
    status: str
    created_at: datetime


class DeviceRevokeRequest(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64)
    reason: Optional[str] = Field(None, max_length=255)


class DeviceStatusResponse(BaseSchema):
    device_id: str
    device_name: str
    hospital_id: int
    status: str
    client_app_version: str
    last_sync_at: Optional[datetime] = None


# ---------------------------------------------------------------------------
# Operation Payloads (7 Approved Operations)
# ---------------------------------------------------------------------------
class PatientRegisterPayload(BaseModel):
    first_name: str = Field(..., min_length=1, max_length=100)
    last_name: str = Field(..., min_length=1, max_length=100)
    date_of_birth: date
    gender: Literal["Male", "Female", "Other"]
    phone_number: Optional[str] = Field(None, max_length=20)
    email: Optional[str] = Field(None, max_length=100)
    address: Optional[str] = Field(None, max_length=500)
    blood_group: Optional[str] = Field(None, max_length=10)
    emergency_contact_name: Optional[str] = Field(None, max_length=100)
    emergency_contact_phone: Optional[str] = Field(None, max_length=20)
    provisional_uuid: str = Field(..., min_length=8, max_length=64)


class TriageAssessmentPayload(BaseModel):
    patient_id: Optional[int] = None
    patient_uuid: Optional[str] = None
    triage_tier: str = Field(..., description="e.g. LEVEL_1, LEVEL_2, LEVEL_3, LEVEL_4, LEVEL_5 or RED, YELLOW, GREEN")
    gcs_score: Optional[int] = Field(None, ge=3, le=15, description="Glasgow Coma Scale 3-15")
    pain_score: Optional[int] = Field(None, ge=0, le=10, description="Pain score 0-10")
    chief_complaint: str = Field(..., min_length=1, max_length=1000)
    assessment_notes: Optional[str] = None


class VitalsRecordPayload(BaseModel):
    patient_id: Optional[int] = None
    patient_uuid: Optional[str] = None
    nurse_id: Optional[int] = None
    temperature: Optional[float] = Field(None, ge=25.0, le=115.0, description="Body temperature (C or F per temperature_unit)")
    temperature_unit: Optional[str] = Field(None, description="Explicit temperature unit: C or F")
    pulse: Optional[int] = Field(None, ge=20, le=300, description="bpm")
    respiratory_rate: Optional[int] = Field(None, ge=4, le=100, description="breaths/min")
    blood_pressure_systolic: Optional[int] = Field(None, ge=40, le=300)
    blood_pressure_diastolic: Optional[int] = Field(None, ge=20, le=200)
    oxygen_saturation: Optional[float] = Field(None, ge=0.0, le=100.0, description="% SpO2")
    measured_at: Optional[datetime] = Field(None, description="Client measurement timestamp")
    recorded_at: Optional[datetime] = Field(None, description="Legacy measurement timestamp alias")
    notes: Optional[str] = Field(None, max_length=1000)

    @field_validator("temperature_unit")
    @classmethod
    def validate_temp_unit(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        from app.schemas.nurse_schema import PatientVitalCreate
        return PatientVitalCreate.validate_temperature_unit(v)

    @model_validator(mode="after")
    def validate_temperature_range_by_unit(self) -> "VitalsRecordPayload":
        if self.temperature is not None and self.temperature_unit is not None:
            if self.temperature_unit == "C" and (self.temperature < 25.0 or self.temperature > 45.0):
                raise ValueError("Celsius temperature out of plausible clinical bounds (25.0-45.0 °C)")
            if self.temperature_unit == "F" and (self.temperature < 77.0 or self.temperature > 115.0):
                raise ValueError("Fahrenheit temperature out of plausible clinical bounds (77.0-115.0 °F)")
        return self


class ClinicalNoteDraftPayload(BaseModel):
    patient_id: Optional[int] = None
    patient_uuid: Optional[str] = None
    doctor_id: Optional[int] = None
    record_type: str = Field(..., min_length=1, max_length=100)
    notes: str = Field(..., min_length=1)
    diagnosis: Optional[str] = None
    prescription: Optional[str] = None


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{7,63}$")


class ClinicalPhotoAttachPayload(BaseModel):
    attachment_uuid: str = Field(..., min_length=8, max_length=64)
    associated_entity_type: str = Field(..., max_length=64)
    associated_entity_uuid: Optional[str] = Field(None, max_length=64)
    associated_entity_id: Optional[int] = None
    file_name: str = Field(..., max_length=255)
    mime_type: str = Field(..., max_length=128)
    sha256_hash: str = Field(..., min_length=64, max_length=64)
    file_size_bytes: int = Field(..., gt=0, le=20 * 1024 * 1024, description="Max 20MB")

    @field_validator("attachment_uuid")
    @classmethod
    def validate_safe_attachment_uuid(cls, v: str) -> str:
        if not _SAFE_ID_RE.match(v or ""):
            raise ValueError("Invalid attachment_uuid format; must be 8-64 alphanumeric/hyphen/underscore chars")
        return v

    @model_validator(mode="before")
    @classmethod
    def reject_client_verification_fields(cls, data: Any) -> Any:
        if isinstance(data, dict) and ("is_verified" in data or "verified" in data or "quarantine_status" in data):
            raise ValueError("Client payloads cannot supply attachment verification or quarantine status flags")
        return data


class NurseAttendancePunchPayload(BaseModel):
    nurse_id: int
    punch_type: Literal["IN", "OUT"]
    punch_timestamp: datetime
    client_sync_timestamp: datetime


class AppointmentWalkinPayload(BaseModel):
    patient_id: Optional[int] = None
    patient_uuid: Optional[str] = None
    doctor_id: int
    department_id: Optional[int] = None
    appointment_date: date
    appointment_time: str = Field(..., pattern=r"^\d{2}:\d{2}(:\d{2})?$")
    reason: Optional[str] = Field(None, max_length=500)


# ---------------------------------------------------------------------------
# Push Request & Response Schemas
# ---------------------------------------------------------------------------
class OperationItem(BaseModel):
    operation_id: str = Field(..., min_length=8, max_length=64, description="Client idempotency UUID")
    operation_type: str = Field(..., description="One of the 7 approved operations")
    client_uuid: Optional[str] = Field(None, max_length=64, description="Provisional client UUID if creating entity")
    client_timestamp: datetime = Field(..., description="Timestamp of client-side record creation")
    payload: Dict[str, Any] = Field(..., description="Operation specific data")

    @field_validator("operation_type")
    @classmethod
    def validate_op_type(cls, v: str) -> str:
        if v in EXCLUDED_OPERATIONS:
            raise ValueError(
                f"Operation '{v}' is strictly prohibited from offline synchronization. "
                "High-risk clinical, medication dispensing, and financial operations require "
                "real-time authoritative online processing."
            )
        # Normalize legacy aliases to canonical approved operations
        canonical = OPERATION_ALIAS_MAP.get(v, v)
        if canonical not in APPROVED_OPERATION_TYPES:
            raise ValueError(
                f"Unsupported operation_type '{v}'. Approved operations: {sorted(APPROVED_OPERATION_TYPES)}"
            )
        return canonical


class SyncPushRequest(BaseModel):
    device_id: str = Field(..., min_length=8, max_length=64)
    batch_id: str = Field(..., min_length=8, max_length=64)
    operations: List[OperationItem] = Field(..., min_items=1, max_items=50, description="Max 50 ops per batch")


class OperationResult(BaseModel):
    operation_id: str
    operation_type: str
    status: Literal["SUCCESS", "CONFLICT", "FAILED", "ALREADY_PROCESSED"]
    server_id: Optional[int] = None
    client_uuid: Optional[str] = None
    error_message: Optional[str] = None
    conflict_id: Optional[int] = None
    details: Optional[Dict[str, Any]] = None


class SyncPushResponse(BaseModel):
    batch_id: str
    processed_count: int
    success_count: int
    conflict_count: int
    failure_count: int
    results: List[OperationResult]


# ---------------------------------------------------------------------------
# Pull Request & Response Schemas
# ---------------------------------------------------------------------------
class SyncPullRequest(BaseModel):
    device_id: Optional[str] = Field(None, min_length=8, max_length=64)
    last_sequence: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=500)
    entity_types: Optional[List[str]] = None


class ChangeLogItem(BaseSchema):
    sequence_number: int
    entity_type: str
    entity_id: int
    operation_type: str
    payload: Dict[str, Any]
    created_at: datetime


class SyncPullResponse(BaseModel):
    current_sequence: int
    has_more: bool
    changes: List[ChangeLogItem]
    next_sequence: Optional[int] = None


class SnapshotRecordItem(BaseModel):
    entity_type: str
    entity_id: int
    version: Optional[datetime] = None
    data: Dict[str, Any]


class SyncSnapshotResponse(BaseModel):
    baseline_sequence: int
    hospital_id: int
    device_id: str
    offset: int
    limit: int
    has_more: bool
    total_returned: int
    records: List[SnapshotRecordItem]


# ---------------------------------------------------------------------------
# Conflict Resolution Schemas
# ---------------------------------------------------------------------------
class ConflictItemResponse(BaseSchema):
    conflict_id: int
    operation_id: str
    device_id: str
    conflict_type: str
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    original_server_version: Optional[int] = None
    incoming_client_version: Optional[int] = None
    client_payload: Dict[str, Any]
    server_state: Optional[Dict[str, Any]] = None
    resolution_status: str
    resolution_strategy: Optional[str] = None
    resolved_by_user_id: Optional[int] = None
    resolved_at: Optional[datetime] = None
    notes: Optional[str] = None
    created_at: datetime


class ConflictResolveRequest(BaseModel):
    resolution_action: Literal["ACCEPT_CLIENT", "KEEP_SERVER", "MERGE", "REJECTED"]
    resolved_payload: Optional[Dict[str, Any]] = None
    notes: Optional[str] = Field(None, max_length=1000)


# ---------------------------------------------------------------------------
# Attachment Metadata Response
# ---------------------------------------------------------------------------
class AttachmentResponse(BaseSchema):
    attachment_uuid: str
    file_name: str
    file_size_bytes: int
    mime_type: str
    sha256_hash: str
    is_verified: bool = False
    verification_status: str = "PENDING_SCAN"
    created_at: datetime


# ---------------------------------------------------------------------------
# Nurse Attendance Regularization Schemas
# ---------------------------------------------------------------------------
class NurseAttendancePunchResponse(BaseSchema):
    id: int
    hospital_id: int
    nurse_id: int
    device_id: str
    punch_type: str
    punch_timestamp: datetime
    adjusted_punch_timestamp: Optional[datetime] = None
    client_sync_timestamp: datetime
    server_received_timestamp: datetime
    clock_drift_seconds: int
    regularization_status: str
    regularized_by_user_id: Optional[int] = None
    regularized_at: Optional[datetime] = None
    remarks: Optional[str] = None
    sync_op_id: Optional[str] = None
    created_at: datetime


class NursePunchRegularizeRequest(BaseModel):
    status: Literal["APPROVED", "REJECTED", "ADJUSTED"]
    adjusted_punch_timestamp: Optional[datetime] = None
    remarks: Optional[str] = Field(None, max_length=1000)

    @model_validator(mode="after")
    def require_adjusted_timestamp_when_adjusted(self) -> "NursePunchRegularizeRequest":
        if self.status == "ADJUSTED" and self.adjusted_punch_timestamp is None:
            raise ValueError("adjusted_punch_timestamp is required when status is 'ADJUSTED'")
        return self
