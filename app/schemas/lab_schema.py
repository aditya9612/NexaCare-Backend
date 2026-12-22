from datetime import datetime
from typing import Any, List, Literal, Optional

from pydantic import ConfigDict, EmailStr, Field, field_validator, model_validator

from app.core.constants import LabReportStatus, SampleStatus
from app.schemas.common_schema import BaseSchema
from app.utils.pagination import PaginatedResult


class LabTestCreate(BaseSchema):
    test_name: str
    category: str
    description: str | None = None
    price: float = Field(0.0, ge=0)
    sample_type: str = "blood"
    turnaround_hours: int = Field(24, ge=1)
    normal_range: str | None = None
    catalog_status: Optional[str] = Field("Active", description="Catalog status of the lab test ('Active' or 'Inactive')")
    department_id: int | None = None
    doctor_id: int | None = None

    @field_validator("catalog_status", mode="before")
    @classmethod
    def validate_catalog_status(cls, v: Any) -> Optional[str]:
        if v is None:
            return "Active"
        s = str(v).strip().lower()
        if s in ("active", "true", "1"):
            return "Active"
        elif s in ("inactive", "false", "0"):
            return "Inactive"
        return str(v).strip().capitalize()


class LabTestUpdate(BaseSchema):
    test_name: str | None = None
    category: str | None = None
    description: str | None = None
    price: float | None = Field(None, ge=0)
    sample_type: str | None = None
    turnaround_hours: int | None = Field(None, ge=1)
    normal_range: str | None = None
    is_active: bool | None = None
    catalog_status: Optional[str] = Field(None, description="Catalog status of the lab test ('Active' or 'Inactive')")
    department_id: int | None = None
    doctor_id: int | None = None

    @field_validator("catalog_status", mode="before")
    @classmethod
    def validate_catalog_status(cls, v: Any) -> Optional[str]:
        if v is None:
            return None
        s = str(v).strip().lower()
        if s in ("active", "true", "1"):
            return "Active"
        elif s in ("inactive", "false", "0"):
            return "Inactive"
        return str(v).strip().capitalize()


class LabTestResponse(BaseSchema):
    id: int
    test_code: str
    test_name: str
    category: str
    description: str | None
    price: float
    sample_type: str
    turnaround_hours: int
    normal_range: str | None
    is_active: bool
    catalog_status: str = "Active"
    department_id: int | None
    doctor_id: int | None = None
    created_at: datetime
    updated_at: datetime


class TestOrderCreate(BaseSchema):
    model_config = ConfigDict(from_attributes=True, extra="forbid")

    patient_id: int
    doctor_id: int | None = None
    lab_test_ids: list[int] = Field(
        ...,
        min_length=1,
        max_length=50,
        description="List of LabTest IDs (use a 1-element list like [1] for a single test)",
    )
    appointment_id: int | None = None
    priority: Literal["low", "normal", "high", "urgent"]
    notes: str | None = None
    hospital_id: int | None = None

    @field_validator("priority", mode="before")
    @classmethod
    def validate_priority(cls, v: Any) -> str:
        if not isinstance(v, str):
            raise ValueError("Priority must be one of: low, normal, high, urgent")
        cleaned = v.strip().lower()
        if cleaned not in {"low", "normal", "high", "urgent"}:
            raise ValueError("Priority must be one of: low, normal, high, urgent")
        return cleaned

    @model_validator(mode="after")
    def validate_test_selection(self) -> "TestOrderCreate":
        if not self.lab_test_ids:
            raise ValueError("lab_test_ids must contain at least one test ID")
        if any(tid <= 0 for tid in self.lab_test_ids):
            raise ValueError("All lab_test_ids must be positive integers")
        if len(set(self.lab_test_ids)) != len(self.lab_test_ids):
            raise ValueError("Duplicate test IDs are not allowed in lab_test_ids")
        return self

class TestOrderUpdate(BaseSchema):
    lab_test_id: int | None = None
    priority: str | None = None
    notes: str | None = None


class TestOrderResponse(BaseSchema):
    id: int
    order_number: str
    patient_id: int
    doctor_id: int | None = None
    lab_test_id: int
    department_id: int | None = None
    appointment_id: int | None = None
    status: str
    priority: str
    notes: str | None = None
    ordered_at: datetime
    completed_at: datetime | None = None
    lab_test: LabTestResponse | None = None
    billing_id: int | None = None
    created_by: int | None = None
    created_at: datetime

    # Display fields for UI list/table representation
    patient_name: str | None = None
    patient_code: str | None = None
    doctor_name: str | None = None
    doctor_code: str | None = None
    test_name: str | None = None
    test_code: str | None = None
    department_name: str | None = None
    created_by_name: str | None = None

    # Sample collection details (populated from latest collected sample when available)
    collected_at: datetime | None = None
    volume: str | None = None
    collected_by: int | None = None
    collected_by_name: str | None = None


class TestOrderStatusCounts(BaseSchema):
    pending: int = 0
    in_progress: int = 0
    completed: int = 0
    approved: int = 0


class TestOrderListResponse(PaginatedResult[TestOrderResponse]):
    status_counts: TestOrderStatusCounts = Field(default_factory=TestOrderStatusCounts)


class PatientGroupedTestOrderItem(BaseSchema):
    test_order_id: int
    id: int
    order_number: str
    lab_test_id: int
    test_name: str | None = None
    test_code: str | None = None
    category: str | None = None
    sample_type: str | None = None
    department_id: int | None = None
    department_name: str | None = None
    doctor_id: int | None = None
    doctor_name: str | None = None
    doctor_code: str | None = None
    appointment_id: int | None = None
    status: str
    priority: str
    notes: str | None = None
    ordered_at: datetime
    completed_at: datetime | None = None
    created_by: int | None = None
    created_by_name: str | None = None
    created_at: datetime
    lab_test: LabTestResponse | None = None


class PatientLabOrderGroup(BaseSchema):
    patient_id: int
    patient_name: str | None = None
    patient_code: str | None = None
    total_tests: int = 0
    pending_tests: int = 0
    in_progress_tests: int = 0
    completed_tests: int = 0
    approved_tests: int = 0
    latest_ordered_at: datetime | None = None
    tests: list[PatientGroupedTestOrderItem] = Field(default_factory=list)


class GroupedTestOrderListResponse(PaginatedResult[PatientLabOrderGroup]):
    status_counts: TestOrderStatusCounts = Field(default_factory=TestOrderStatusCounts)


class SampleCreate(BaseSchema):
    test_order_id: int
    sample_type: str
    collection_date: datetime | None = None
    status: str = "collected"
    volume: str | None = None
    vial_condition: str | None = None
    notes: str | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str:
        if v is not None:
            clean = v.strip().lower()
            allowed = {
                SampleStatus.PENDING,
                SampleStatus.COLLECTED,
                SampleStatus.REJECTED,
            }
            if clean not in allowed:
                raise ValueError(
                    f"Invalid status: {v}. Must be one of: {', '.join(sorted(allowed))}"
                )
            return clean
        return SampleStatus.COLLECTED


class SampleUpdate(BaseSchema):
    sample_type: str | None = None
    collection_date: datetime | None = None
    status: str | None = None
    volume: str | None = None
    vial_condition: str | None = None
    notes: str | None = None

    @field_validator("status")
    @classmethod
    def validate_status(cls, v: str | None) -> str | None:
        if v is not None:
            clean = v.strip().lower()
            allowed = {
                SampleStatus.PENDING,
                SampleStatus.COLLECTED,
                SampleStatus.REJECTED,
            }
            if clean not in allowed:
                raise ValueError(
                    f"Invalid status: {v}. Must be one of: {', '.join(sorted(allowed))}"
                )
            return clean
        return v

class SampleResponse(BaseSchema):
    id: int
    test_order_id: int
    sample_code: str
    sample_type: str
    collected_at: datetime | None
    collection_date: datetime | None
    collected_by: int | None
    status: str
    volume: str | None
    vial_condition: str | None = None
    notes: str | None
    created_at: datetime


class TestResultCreate(BaseSchema):
    sample_id: int
    parameter_name: str
    result_value: str
    remark: str
    unit: str | None = None
    normal_range: str | None = None
    is_critical: bool = False


class TestResultUpdate(BaseSchema):
    remark: str
    parameter_name: str | None = None
    result_value: str | None = None
    unit: str | None = None
    normal_range: str | None = None
    is_critical: bool | None = None
    status: str | None = None    


class TestResultResponse(BaseSchema):
    id: int
    test_order_id: int
    parameter_name: str
    result_value: str
    unit: str | None
    normal_range: str | None
    is_critical: bool
    status: str
    entered_by: int | None
    entered_at: datetime | None
    document_url: str | None
    remark: str
    created_at: datetime
    


class LabReportCreate(BaseSchema):
    test_order_id: int | None = None
    test_result_id: int | None = None
    summary: str | None = None
    remarks: str | None = None

    @model_validator(mode="after")
    def validate_identifier_presence(self):
        if self.test_order_id is None and self.test_result_id is None:
            raise ValueError("Either test_order_id or test_result_id must be provided")
        return self


class LabReportTechnicianVerifyRequest(BaseSchema):
    technician_remarks: str | None = None


class LabReportDoctorVerifyRequest(BaseSchema):
    doctor_remarks: str | None = None
    approved: bool = True


class LabReportApprove(BaseSchema):
    approved: bool = True
    remarks: str | None = None

    @model_validator(mode="before")
    @classmethod
    def populate_remarks(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "remarks" not in data and "remark" in data:
                data["remarks"] = data.get("remark")
        return data


class RejectLabReportRequest(BaseSchema):
    remarks: str = Field(..., min_length=1, description="Remarks explaining why the lab report was rejected")

    @field_validator("remarks")
    @classmethod
    def validate_remarks(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("Remarks cannot be empty")
        return v.strip()


class LabReportResponse(BaseSchema):
    id: int
    test_order_id: int
    report_number: str
    status: str
    summary: str | None = None
    remarks: str | None = None
    report_path: str | None = None
    technician_verified: bool = False
    technician_verified_by: int | None = None
    technician_verified_at: datetime | None = None
    technician_remarks: str | None = None
    doctor_verified_by: int | None = None
    doctor_verified_at: datetime | None = None
    doctor_remarks: str | None = None
    approved_by: int | None = None
    approved_at: datetime | None = None
    generated_at: datetime | None = None
    created_at: datetime

    @model_validator(mode="after")
    def populate_technician_verified(self) -> "LabReportResponse":
        status_norm = (self.status or "").strip().lower()
        self.technician_verified = bool(
            self.technician_verified
            or self.technician_verified_by is not None
            or self.technician_verified_at is not None
            or status_norm == LabReportStatus.TECHNICIAN_VERIFIED
        )
        return self


class LabReportListWithCountsResponse(PaginatedResult[LabReportResponse]):
    pending_review_count: int = 0
    approved_count: int = 0
    critical_rejected_count: int = 0
    total_reports_count: int = 0
    pending_review: int = 0
    approved: int = 0
    critical_rejected: int = 0
    total_reports: int = 0



class CriticalAlert(BaseSchema):
    result_id: int
    test_order_id: int
    order_number: str
    patient_id: int
    parameter_name: str
    result_value: str
    entered_at: datetime | None


class DoctorRemarkUpdate(BaseSchema):
    remarks: str | None = None


# --- AI OCR Schemas ---
from pydantic import BaseModel

class ExtractedTestResult(BaseModel):
    test_name: str = Field(..., description="The name of the test parameter/analyte (e.g. Hemoglobin, WBC)")
    result_value: str | None = Field(default=None, description="The extracted numeric or text value of the result")
    normal_range: str | None = Field(default=None, description="The normal reference range if listed")
    unit: str | None = Field(default=None, description="Unit of measurement if listed (e.g. g/dL, mg/dL)")
    remarks: str | None = Field(default="", description="Any flags or remarks (e.g. High, Low, Critical)")

class ExtractedLabReport(BaseModel):
    patient_code: str | None = Field(default=None, description="Patient ID / Patient Code / UHID / Reg No if present in report")
    first_name: str | None = Field(default=None, description="Patient first name if present in report")
    last_name: str | None = Field(default=None, description="Patient last name if present in report")
    test_results: list[ExtractedTestResult] = Field(default_factory=list, description="List of extracted test parameters and results")


class LabOcrExtractionItemResponse(BaseSchema):
    id: int
    ocr_extraction_id: int
    parameter_name: str
    result_value: str | None = None
    normal_range: str | None = None
    unit: str | None = None
    remarks: str | None = None
    is_matched_catalog: bool = False
    status: str
    created_at: datetime


class LabOcrExtractionResponse(BaseSchema):
    id: int
    test_order_id: int
    patient_id: int | None = None
    report_id: int | None = None
    extracted_patient_code: str | None = None
    extracted_first_name: str | None = None
    extracted_last_name: str | None = None
    file_path: str
    status: str
    model_used: str | None = None
    extracted_by: int | None = None
    created_at: datetime


class LabOcrExtractionDetailResponse(BaseSchema):
    id: int
    test_order_id: int
    patient_id: int | None = None
    report_id: int | None = None
    extracted_patient_code: str | None = None
    extracted_first_name: str | None = None
    extracted_last_name: str | None = None
    file_path: str
    status: str
    model_used: str | None = None
    extracted_by: int | None = None
    items: list[LabOcrExtractionItemResponse] = []
    created_at: datetime


class LabOcrApproveItemRequest(BaseSchema):
    id: int | None = None  # Existing item ID or None for newly added parameter
    parameter_name: str
    result_value: str
    unit: str | None = None
    normal_range: str | None = None
    remarks: str | None = None
    is_critical: bool = False


class LabOcrApproveRequest(BaseSchema):
    report_remarks: str | None = None
    items: list[LabOcrApproveItemRequest] = Field(..., min_length=1, description="List of approved test items to insert into test_results")


class LabReportSendEmailRequest(BaseSchema):
    email: EmailStr | None = Field(
        None,
        description="Optional recipient email address. Defaults to the patient's registered email.",
    )
    subject: str | None = Field(
        None,
        max_length=255,
        description="Optional custom email subject.",
    )
    message: str | None = Field(
        None,
        max_length=2000,
        description="Optional custom message note included in the email body.",
    )

    @model_validator(mode="before")
    @classmethod
    def map_legacy_email_alias(cls, data: Any) -> Any:
        if isinstance(data, dict):
            payload = dict(data)
            if payload.get("email") is None and payload.get("custom_email") is not None:
                payload["email"] = payload["custom_email"]
            for text_key in ("subject", "message"):
                if isinstance(payload.get(text_key), str):
                    cleaned = payload[text_key].strip()
                    payload[text_key] = cleaned or None
            return payload
        return data


class LabReportSendEmailResponse(BaseSchema):
    report_id: int
    report_number: str
    recipient_email: str
    attachment_filename: str
    report_path: str
    sent: bool = True


class LabReportShareHistoryItem(BaseSchema):
    id: int
    report_id: int
    report_number: str | None = None
    patient_id: int
    patient_code: str | None = None
    patient_name: str | None = None
    sharing_method: str = Field(..., description="Sharing channel: Email or SMS")
    recipient_details: str
    shared_by: int | None = None
    shared_by_name: str | None = None
    shared_by_email: str | None = None
    shared_at: datetime
    delivery_status: str = Field(..., description="Delivery status: Sent, Delivered, or Failed")
    failure_reason: str | None = None


class LabReportShareHistoryResponse(BaseSchema):
    report_id: int
    report_number: str | None = None
    patient_id: int
    items: list[LabReportShareHistoryItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    size: int = 50
    pages: int = 1


