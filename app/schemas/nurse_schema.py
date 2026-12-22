from datetime import date, datetime, time
from typing import Any, Literal

from pydantic import ConfigDict, Field, field_validator, model_validator

from app.schemas.common_schema import BaseSchema, PaginatedResponse
from app.schemas.department_schema import DepartmentResponse
from app.schemas.rbac_schema import RoleResponse
from app.schemas.staff_schema import StaffScheduleResponse


class NurseCreate(BaseSchema):
    user_id: int = Field(..., gt=0)
    license_number: str = Field(..., min_length=1, max_length=100)
    department_id: int | None = Field(None, gt=0)
    shift: str | None = Field(None, min_length=1, max_length=50)

    @field_validator("license_number")
    @classmethod
    def validate_license(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("license_number cannot be empty or only spaces")
        return stripped

    @field_validator("shift")
    @classmethod
    def validate_shift(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("shift cannot be empty or only spaces")
            return stripped
        return v


class NurseUpdate(BaseSchema):
    license_number: str | None = Field(None, min_length=1, max_length=100)
    department_id: int | None = Field(None, gt=0)
    shift: str | None = Field(None, min_length=1, max_length=50)

    @field_validator("license_number")
    @classmethod
    def validate_license(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("license_number cannot be empty or only spaces")
            return stripped
        return v

    @field_validator("shift")
    @classmethod
    def validate_shift(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("shift cannot be empty or only spaces")
            return stripped
        return v


class NurseResponse(BaseSchema):
    id: int
    nurse_code: str
    user_id: int
    license_number: str
    department_id: int | None
    shift: str | None
    created_at: datetime
    updated_at: datetime


class NurseDetailResponse(NurseResponse):
    nurse_id: int | None = None
    hospital_id: int | None = None
    staff_id: int | None = None
    staff_code: str | None = None
    full_name: str
    email: str
    phone: str | None = None
    role_name: str | None = None
    status: int
    is_active: bool
    gender: str | None = None
    date_of_birth: date | None = None
    address: str | None = None
    profile_image: str | None = None
    deleted_at: datetime | None = None

    department: DepartmentResponse | None = None
    role: RoleResponse | None = None


NurseListResponse = PaginatedResponse[NurseDetailResponse]


class NurseShiftCreate(BaseSchema):
    shift_name: str = Field(..., description="Name of the shift (e.g. Morning, Afternoon, Night)", min_length=1, max_length=50)
    shift_date: date | None = Field(None, description="Date of the shift (for single day)")
    start_date: date | None = Field(None, description="Start date of the shift range")
    end_date: date | None = Field(None, description="End date of the shift range")
    start_time: time = Field(..., description="Start time of the shift")
    end_time: time = Field(..., description="End time of the shift")
    notes: str | None = Field(None, description="Optional notes for the shift")

    @field_validator("shift_name")
    @classmethod
    def validate_required_strings(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("cannot be empty or only spaces")
        return stripped

    @field_validator("notes")
    @classmethod
    def validate_optional_strings(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v


class NurseShiftUpdate(BaseSchema):
    shift_name: str | None = Field(None, min_length=1, max_length=50)
    shift_date: date | None = None
    start_time: time | None = None
    end_time: time | None = None
    notes: str | None = None

    @field_validator("shift_name")
    @classmethod
    def validate_required_strings(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("cannot be empty or only spaces")
            return stripped
        return v


    @field_validator("notes")
    @classmethod
    def validate_optional_strings(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v


class NurseShiftResponse(BaseSchema):
    id: int
    nurse_id: int
    shift_name: str
    shift_date: date
    start_time: time
    end_time: time
    status: str
    notes: str | None
    staff_id: int | None = None
    staff_schedule_id: int | None = None
    day_of_week: int | None = None
    source: str = "nurse_shift"
    created_at: datetime
    updated_at: datetime


NurseShiftListResponse = PaginatedResponse[NurseShiftResponse]


class NurseShiftDetailsResponse(BaseSchema):
    shift_name: str
    shift_date: date
    start_time: time
    end_time: time
    status: str
    notes: str | None
    staff_id: int | None = None
    staff_schedule_id: int | None = None
    day_of_week: int | None = None
    source: str = "nurse_shift"
    staff_schedules: list[StaffScheduleResponse] = Field(default_factory=list)


class NurseAttendanceCreate(BaseSchema):
    action: Literal["check_in", "check_out"] = Field(..., description="Action to perform: check_in or check_out")
    notes: str | None = Field(None, description="Optional notes")

    @field_validator("notes")
    @classmethod
    def validate_notes(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v



class NurseAttendanceResponse(BaseSchema):
    id: int
    nurse_id: int
    attendance_date: date
    check_in_time: time | None
    check_out_time: time | None
    total_work_hours: str | None = None
    status: str
    notes: str | None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def compute_total_work_hours(self) -> "NurseAttendanceResponse":
        if self.total_work_hours is not None:
            return self
        if self.check_in_time is not None and self.check_out_time is not None:
            start_dt = datetime.combine(self.attendance_date, self.check_in_time)
            end_dt = datetime.combine(self.attendance_date, self.check_out_time)
            total_seconds = max(0, int((end_dt - start_dt).total_seconds()))
            hours, remainder = divmod(total_seconds, 3600)
            minutes = remainder // 60
            self.total_work_hours = f"{hours:02d}:{minutes:02d}"
        elif self.check_in_time is not None:
            self.total_work_hours = "00:00"
        return self


NurseAttendanceListResponse = PaginatedResponse[NurseAttendanceResponse]


class PatientHandoverItemCreate(BaseSchema):
    patient_id: int = Field(..., description="Patient ID", gt=0)
    incoming_nurse_id: int = Field(..., description="Incoming Nurse ID to assign the patient to", gt=0)
    patient_update: str = Field(..., description="Clinical update for the patient", min_length=1)
    pending_tasks: list[str] = Field(default_factory=list, description="Pending tasks for incoming nurse")

    @field_validator("patient_update")
    @classmethod
    def validate_patient_update(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("cannot be empty or only spaces")
        return stripped


class PatientHandoverItemResponse(BaseSchema):
    patient_id: int = Field(..., description="Patient ID")
    incoming_nurse_id: int = Field(..., description="Incoming Nurse ID")
    patient_update: str = Field(..., description="Clinical update for the patient")
    pending_tasks: list[str] = Field(default_factory=list, description="Pending tasks for incoming nurse")


class NurseHandoverNoteCreate(BaseSchema):
    model_config = ConfigDict(
        from_attributes=True,
        json_schema_extra={
            "example": {
                "staff_schedule_id": 1,
                "shift_id": None,
                "handover_date": "2026-12-18",
                "summary": "Shift completed, vitals stable for assigned patients.",
                "notes": None,
                "patient_handovers": [],
            }
        },
    )

    staff_schedule_id: int | None = Field(
        None,
        description="Created Staff Duty Schedule ID from Staff Module (staff_schedules.id)",
        gt=0,
    )
    shift_id: int | None = Field(
        None,
        description="Optional legacy NurseShift ID (deprecated; defaults to null)",
        gt=0,
        examples=[None],
    )
    handover_date: date = Field(..., description="Date of the handover")
    summary: str = Field(..., description="Summary of the shift handover", min_length=1)
    notes: str | None = Field(None, description="Additional notes")
    patient_handovers: list[PatientHandoverItemCreate] = Field(
        default_factory=list, description="List of patient-specific handovers"
    )

    @model_validator(mode="after")
    def validate_schedule_reference(self) -> "NurseHandoverNoteCreate":
        if self.staff_schedule_id is None and self.shift_id is None:
            raise ValueError("staff_schedule_id is required")
        return self

    @field_validator("summary")
    @classmethod
    def validate_required_strings(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("cannot be empty or only spaces")
        return stripped

    @field_validator("notes")
    @classmethod
    def validate_optional_strings(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v


class NurseHandoverNoteUpdate(BaseSchema):
    staff_schedule_id: int | None = Field(None, gt=0)
    shift_id: int | None = Field(None, gt=0)
    handover_date: date | None = None
    summary: str | None = Field(None, min_length=1)
    status: str | None = Field(None, min_length=1, max_length=50)
    notes: str | None = None
    patient_handovers: list[PatientHandoverItemCreate] | None = None

    @field_validator("summary", "status")
    @classmethod
    def validate_required_strings(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("cannot be empty or only spaces")
            return stripped
        return v

    @field_validator("notes")
    @classmethod
    def validate_optional_strings(cls, v: str | None) -> str | None:
        if v is not None:
            return v.strip()
        return v


class NurseHandoverNoteResponse(BaseSchema):
    handover_id: int
    outgoing_nurse_id: int
    outgoing_nurse_name: str | None = None
    incoming_nurse_id: int | None = None
    incoming_nurse_name: str | None = None
    patient_id: int | None = None
    patient_name: str | None = None
    pending_tasks: str | None = None
    staff_id: int | None = None
    staff_schedule_id: int | None = None
    staff_schedule: StaffScheduleResponse | None = None
    shift_id: int | None = None
    handover_date: date
    summary: str
    notes: str | None = None
    acceptance_status: str = "Pending"
    patient_handovers: list[PatientHandoverItemResponse] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def populate_handover_fields(cls, data: Any) -> Any:
        import json

        if not isinstance(data, dict):
            inst_dict = getattr(data, "__dict__", None)
            if isinstance(inst_dict, dict) and "_sa_instance_state" in inst_dict:
                sched_obj = inst_dict.get("staff_schedule")
            else:
                sched_obj = getattr(data, "staff_schedule", None)
            d = {
                "handover_id": getattr(data, "handover_id", getattr(data, "id", None)),
                "outgoing_nurse_id": getattr(data, "outgoing_nurse_id", getattr(data, "nurse_id", None)),
                "staff_id": getattr(data, "staff_id", getattr(sched_obj, "staff_id", None) if sched_obj else None),
                "staff_schedule_id": getattr(data, "staff_schedule_id", None),
                "staff_schedule": sched_obj,
                "shift_id": getattr(data, "shift_id", None),
                "handover_date": getattr(data, "handover_date", None),
                "summary": getattr(data, "summary", None),
                "notes": getattr(data, "notes", None),
                "acceptance_status": getattr(data, "acceptance_status", getattr(data, "status", "Pending")),
                "pending_tasks": getattr(data, "pending_tasks", None),
                "patient_handovers": getattr(data, "patient_handovers", []),
                "created_at": getattr(data, "created_at", None),
                "updated_at": getattr(data, "updated_at", None),
                "outgoing_nurse_name": getattr(data, "outgoing_nurse_name", None),
                "incoming_nurse_id": getattr(data, "incoming_nurse_id", None),
                "incoming_nurse_name": getattr(data, "incoming_nurse_name", None),
                "patient_id": getattr(data, "patient_id", None),
                "patient_name": getattr(data, "patient_name", None),
            }
            data = d

        if "handover_id" not in data and "id" in data:
            data["handover_id"] = data["id"]
        if "outgoing_nurse_id" not in data and "nurse_id" in data:
            data["outgoing_nurse_id"] = data["nurse_id"]
        if "acceptance_status" not in data and "status" in data:
            data["acceptance_status"] = data["status"]

        handovers = data.get("patient_handovers") or []
        if not handovers and data.get("patient_updates"):
            try:
                parsed = json.loads(data["patient_updates"])
                if isinstance(parsed, list):
                    handovers = parsed
                    data["patient_handovers"] = handovers
            except Exception:
                pass

        if handovers and len(handovers) > 0:
            first_item = handovers[0]
            if not data.get("incoming_nurse_id"):
                data["incoming_nurse_id"] = first_item.get("incoming_nurse_id")
            if not data.get("patient_id"):
                data["patient_id"] = first_item.get("patient_id")
            if not data.get("pending_tasks"):
                pt = first_item.get("pending_tasks")
                if isinstance(pt, list):
                    data["pending_tasks"] = ", ".join(pt)
                elif isinstance(pt, str):
                    data["pending_tasks"] = pt

        return data


NurseHandoverNoteListResponse = PaginatedResponse[NurseHandoverNoteResponse]


class NurseMiniProfile(BaseSchema):
    id: int
    nurse_code: str | None = None
    full_name: str | None = None
    license_number: str | None = None
    shift: str | None = None


class NurseHandoverActionRequest(BaseSchema):
    action: str = Field(
        ..., description="Action to perform on the handover note: ACCEPT or REJECT"
    )
    remarks: str | None = Field(None, description="Optional remarks for the action")
    rejection_reason: str | None = Field(
        None, description="Mandatory reason if action is REJECT"
    )

    @field_validator("action")
    @classmethod
    def validate_action(cls, v: str) -> str:
        stripped = v.strip().upper() if isinstance(v, str) else ""
        if stripped not in ("ACCEPT", "REJECT"):
            raise ValueError("action must be either 'ACCEPT' or 'REJECT'")
        return stripped

    @field_validator("rejection_reason")
    @classmethod
    def validate_rejection(cls, v: str | None, info) -> str | None:
        action = info.data.get("action")
        if action == "REJECT" and (not v or not v.strip()):
            raise ValueError("rejection_reason is required when action is REJECT")
        return v.strip() if v else None

    @field_validator("remarks")
    @classmethod
    def validate_remarks(cls, v: str | None) -> str | None:
        return v.strip() if v else None


class HandoverPatientAssignmentItem(BaseSchema):
    patient_id: int
    incoming_nurse_id: int | None = None
    status: str = "Pending"


class HandoverHistoryActionItem(BaseSchema):
    action: str
    patient_id: int | None = None
    performed_by: int | None = None
    status: str = "In Progress"
    timestamp: datetime


class NurseHandoverHistoryResponse(BaseSchema):
    handover_id: int
    handover_date: date
    creator_nurse_id: int
    creator_name: str
    summary: str
    pending_tasks: str | None = None
    patient_updates: str | None = None
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    patient_assignments: list[HandoverPatientAssignmentItem] = []
    history: list[HandoverHistoryActionItem] = []


class NurseAssignedPatientStatusResponse(BaseSchema):
    patient_id: int
    patient_code: str
    first_name: str
    last_name: str
    status: str = Field(
        default="active",
        description="Effective patient status in nurse view ('active' or 'inactive')",
    )
    is_active: bool = Field(
        default=True,
        description="Whether the patient is active and not discharged",
    )
    patient_status: str = Field(
        ..., description="Clinical status of the assigned patient (Critical, Stable, Discharged)"
    )
    assignment_status: str = Field(..., description="Assignment status")
    notes: str | None
    updated_at: datetime


NurseAssignedPatientStatusListResponse = PaginatedResponse[NurseAssignedPatientStatusResponse]


class NurseAssignedPatientProfileResponse(BaseSchema):
    id: int
    patient_code: str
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
    medical_history: str | None
    allergies: str | None
    diagnosis: str | None = Field(None, description="Diagnosis from chronic disease record if available")
    patient_status: str = Field(..., description="Current clinical status from nurse assignment")
    assignment_status: str
    status: str = Field(..., description="General patient account status")
    assignment_notes: str | None
    insurance_provider: str | None
    insurance_number: str | None
    created_at: datetime
    updated_at: datetime


class NurseNotificationResponse(BaseSchema):
    id: int
    nurse_id: int
    title: str
    message: str
    notification_type: str = Field(
        ..., description="Type of item: Alert or Notification"
    )
    priority: str
    status: str
    patient_id: int | None
    shift_id: int | None
    created_at: datetime
    updated_at: datetime


NurseNotificationListResponse = PaginatedResponse[NurseNotificationResponse]


class PatientVitalCreate(BaseSchema):
    temperature: float = Field(..., ge=0.0, description="Body temperature")
    temperature_unit: str = Field(
        default="C",
        description="Temperature unit: Celsius ('C', '°C', 'Celsius') or Fahrenheit ('F', '°F', 'Fahrenheit'). Defaults to 'C'."
    )
    blood_pressure: str = Field(..., min_length=1, max_length=20, description="Blood pressure reading (e.g. 120/80)")
    pulse_rate: int = Field(..., ge=1, description="Pulse rate in beats per minute")
    oxygen_saturation: float = Field(..., ge=0.0, le=100.0, description="Oxygen saturation percentage")
    recorded_at: datetime = Field(..., description="When the vitals were recorded (must be current time and current date onwards)")
    notes: str | None = Field(None, description="Optional supplementary instructions or clinical notes")

    @field_validator("temperature_unit")
    @classmethod
    def validate_temperature_unit(cls, v: str | None) -> str:
        if not v:
            return "C"
        cleaned = v.strip().lower()
        if cleaned in ("c", "°c", "celsius"):
            return "C"
        if cleaned in ("f", "°f", "fahrenheit"):
            return "F"
        raise ValueError("temperature_unit must be Celsius ('C', '°C', 'Celsius') or Fahrenheit ('F', '°F', 'Fahrenheit')")

    @field_validator("blood_pressure")
    @classmethod
    def validate_bp(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("blood_pressure cannot be empty or only spaces")
        return stripped


class PatientVitalResponse(BaseSchema):
    id: int
    nurse_id: int
    patient_id: int
    temperature: float
    temperature_unit: str = "°C"
    blood_pressure: str
    pulse_rate: int
    oxygen_saturation: float
    recorded_at: datetime
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    gender: str | None = None
    blood_group: str | None = None
    status: str = Field(
        default="Normal",
        description="Vital status: 'Normal' or 'Abnormal' automatically calculated from hospital reference ranges",
    )

    @model_validator(mode="after")
    def set_status(self) -> "PatientVitalResponse":
        self.status = calculate_vital_status(
            temperature=self.temperature,
            blood_pressure=self.blood_pressure,
            pulse_rate=self.pulse_rate,
            oxygen_saturation=self.oxygen_saturation,
        )
        return self


def calculate_vital_status(
    temperature: float | None = None,
    blood_pressure: str | None = None,
    pulse_rate: int | None = None,
    oxygen_saturation: float | None = None,
) -> str:
    """Calculate whether vitals are 'Normal' or 'Abnormal' based on hospital reference ranges.

    Reference Ranges (boundaries inclusive):
    - Temperature: 36.5–37.5°C
    - Blood Pressure: 120/80 mmHg (Systolic 90–120 mmHg, Diastolic 60–80 mmHg)
    - Heart Rate / Pulse: 60–100 bpm
    - Oxygen Saturation (SpO2): >= 95% (95–100%)

    Returns:
    - 'Normal': if all recorded vitals are within the defined reference ranges.
    - 'Abnormal': if any vital reading is outside the defined reference ranges, missing, or malformed.
    """
    if temperature is not None:
        if temperature < 36.5 or temperature > 37.5:
            return "Abnormal"

    if pulse_rate is not None:
        if pulse_rate < 60 or pulse_rate > 100:
            return "Abnormal"

    if oxygen_saturation is not None:
        if oxygen_saturation < 95.0 or oxygen_saturation > 100.0:
            return "Abnormal"

    if blood_pressure is not None:
        bp_clean = str(blood_pressure).strip()
        if not bp_clean:
            return "Abnormal"
        try:
            parts = bp_clean.split("/")
            if len(parts) == 2:
                systolic = float(parts[0].strip())
                diastolic = float(parts[1].strip())
                if systolic < 90 or systolic > 120 or diastolic < 60 or diastolic > 80:
                    return "Abnormal"
            else:
                return "Abnormal"
        except (ValueError, TypeError):
            return "Abnormal"

    return "Normal"


class PatientVitalUpdate(BaseSchema):
    temperature: float | None = Field(None, ge=0.0, description="Body temperature in Celsius")
    systolic_bp: int | None = Field(None, ge=1, description="Systolic blood pressure")
    diastolic_bp: int | None = Field(None, ge=1, description="Diastolic blood pressure")
    pulse_rate: int | None = Field(None, ge=1, description="Pulse rate in beats per minute")
    oxygen_level: float | None = Field(None, ge=0.0, le=100.0, description="Oxygen saturation level (SPO2)")
    notes: str | None = Field(None, description="Optional notes")


class NurseTaskCreateResponse(BaseSchema):
    id: int
    nurse_id: int | None = None
    title: str
    description: str | None = Field(None, json_schema_extra={"example": None})
    patient_id: int
    due_date: date
    priority: str
    status: str
    completed_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class NurseTaskResponse(BaseSchema):
    id: int
    nurse_id: int | None = None
    staff_id: int | None = None
    staff_schedule_id: int | None = None
    staff_schedule: StaffScheduleResponse | None = None
    title: str
    description: str | None
    patient_id: int
    due_date: date
    priority: str
    status: str
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="before")
    @classmethod
    def populate_task_staff_fields(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            inst_dict = getattr(data, "__dict__", None)
            if isinstance(inst_dict, dict) and "_sa_instance_state" in inst_dict:
                sched_obj = inst_dict.get("staff_schedule")
            else:
                sched_obj = getattr(data, "staff_schedule", None)
            return {
                "id": getattr(data, "id", None),
                "nurse_id": getattr(data, "nurse_id", None),
                "staff_id": getattr(data, "staff_id", getattr(sched_obj, "staff_id", None) if sched_obj else None),
                "staff_schedule_id": getattr(data, "staff_schedule_id", None),
                "staff_schedule": sched_obj,
                "title": getattr(data, "title", None),
                "description": getattr(data, "description", None),
                "patient_id": getattr(data, "patient_id", None),
                "due_date": getattr(data, "due_date", None),
                "priority": getattr(data, "priority", None),
                "status": getattr(data, "status", None),
                "created_at": getattr(data, "created_at", None),
                "updated_at": getattr(data, "updated_at", None),
            }
        return data


class NurseTaskListWithCountsResponse(BaseSchema):
    items: list[NurseTaskResponse] = []
    total: int = 0
    page: int = 1
    size: int = 20
    pages: int = 1
    total_tasks: int = 0
    pending_tasks: int = 0
    completed_tasks: int = 0
    delayed_tasks: int = 0


NurseTaskListResponse = PaginatedResponse[NurseTaskResponse]


class NurseTaskListWithCountsResponse(PaginatedResponse[NurseTaskResponse]):
    total_tasks: int
    pending_tasks: int
    completed_tasks: int
    delayed_tasks: int



COMMONLY_USED_NURSE_TASKS = [
    "Check Patient Vitals",
    "Administer Medication",
    "Monitor Patient Condition",
    "Wound Dressing",
    "Monitor IV Fluid",
    "Other (Create Custom Task)",
    "Lab Sample Collection",
]


class NurseTaskStatusUpdate(BaseSchema):
    title: str | None = Field(
        None,
        min_length=1,
        max_length=255,
        description=(
            "Task title. Commonly used options: 'Check Patient Vitals', 'Administer Medication', "
            "'Monitor Patient Condition', 'Wound Dressing', 'Monitor IV Fluid', "
            "'Lab Sample Collection', or custom title when 'Other (Create Custom Task)' is selected."
        ),
        json_schema_extra={
            "example": "Check Patient Vitals",
            "options": COMMONLY_USED_NURSE_TASKS,
        },
    )
    description: str | None = Field(None, description="Detailed task description or special instructions")
    patient_id: int | None = Field(None, description="Patient ID (must be allocated to this nurse)")
    due_date: date | None = Field(None, description="Due date for completing the task")
    priority: Literal["Low", "Medium", "High"] | None = Field("Medium", description="Task priority")
    status: Literal["Pending", "Completed", "Delayed"] | None = Field(
        None, description="Task status (Pending, Completed, or Delayed)"
    )
    staff_schedule_id: int | None = Field(
        None, description="Optional Staff Duty Schedule ID from Staff Module (staff_schedules.id)", gt=0
    )


NurseTaskUpdate = NurseTaskStatusUpdate


class NursePatientLabTestResponse(BaseSchema):
    id: int
    order_number: str
    test_name: str
    test_code: str | None = None
    category: str | None = None
    sample_type: str | None = None
    doctor_id: int | None = None
    doctor_name: str | None = None
    department_id: int | None = None
    department_name: str | None = None
    request_date: datetime = Field(..., description="Date the lab test was requested")
    status: str = Field(..., description="Pending or Completed")
    priority: str
    notes: str | None = None
    completed_at: datetime | None = None
    result_summary: str | None = None
    created_at: datetime


class NursePatientLabTestListResponse(BaseSchema):
    pass


class NursePrescriptionCreate(BaseSchema):
    patient_id: int
    doctor_id: int | None = None
    doctor_name: str | None = None
    medicine_name: str
    dosage: str
    frequency: str
    start_date: date | None = None
    end_date: date | None = None
    meal_timing: str | None = "after meal"
    time_of_day: list[str] | None = None
    times: dict[str, str] | None = None
    duration_value: str | int | None = None
    duration_unit: str | None = "days"
    special_instructions: str | None = None


class NursePrescriptionResponse(BaseSchema):
    id: int
    patient_id: int
    patient_name: str
    doctor_id: int
    doctor_name: str
    medicine_name: str
    dosage: str
    frequency: str
    start_date: date
    end_date: date
    meal_timing: str
    time_of_day: list[str] | None = None
    times: dict[str, str] | None = None
    duration_value: str | None = None
    duration_unit: str | None = None
    special_instructions: str | None = None
    status: str
    created_at: datetime
    updated_at: datetime


class NurseMedicationLogCreate(BaseSchema):
    status: str
    time_of_day_slot: str | None = None
    notes: str | None = None
    timestamp: datetime | None = None


class NurseMedicationLogUpdate(BaseSchema):
    status: str | None = None
    time_of_day_slot: str | None = None
    notes: str | None = None
    timestamp: datetime | None = None


class NurseMedicationLogCancelRequest(BaseSchema):
    cancellation_reason: str = Field(..., min_length=1, description="Mandatory cancellation reason")

    @field_validator("cancellation_reason")
    @classmethod
    def validate_reason(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("cancellation_reason cannot be empty or only spaces")
        return stripped


class NurseMedicationLogResponse(BaseSchema):
    id: int
    prescription_id: int
    nurse_id: int | None = None
    nurse_name: str | None = None
    status: str
    time_of_day_slot: str | None = None
    notes: str | None = None
    timestamp: datetime
    created_at: datetime
    cancellation_reason: str | None = None
    cancelled_by: int | None = None
    cancelled_by_name: str | None = None
    cancelled_at: datetime | None = None


class NurseMedicationLogDetailResponse(NurseMedicationLogResponse):
    medicine_name: str | None = None
    dosage: str | None = None
    frequency: str | None = None
    patient_id: int | None = None
    patient_name: str | None = None
    doctor_id: int | None = None
    doctor_name: str | None = None
    meal_timing: str | None = None
    special_instructions: str | None = None


class NurseMedicationLogsWithSummaryResponse(BaseSchema):
    items: list[NurseMedicationLogDetailResponse] = []
    total: int = 0
    total_prescription: int = 0
    given_today: int = 0
    pending_due: int = 0
    missed_dose: int = 0

    @model_validator(mode="before")
    @classmethod
    def sync_aliases(cls, data: any) -> any:
        if isinstance(data, dict):
            tp = data.get("total_prescription", data.get("total_prescriptions", 0))
            data["total_prescription"] = tp
            md = data.get("missed_dose", data.get("misses_dose", 0))
            data["missed_dose"] = md
        return data


class UpcomingMedicationResponse(BaseSchema):
    patient_id: int
    patient_name: str
    medicine_name: str
    dosage: str | None = None
    scheduled_time: str
    time_of_day_slot: str | None = None
    status: str = "Due"


class CriticalAlertResponse(BaseSchema):
    patient_id: int
    patient_name: str
    alert_type: str
    priority: str
    created_at: datetime


class RecentActivityResponse(BaseSchema):
    id: int
    action: str
    resource: str
    details: str | None = None
    created_at: datetime


class NurseDashboardResponse(BaseSchema):
    nurse_id: int | None = None
    nurse_code: str | None = None
    nurse_name: str | None = None
    assigned_patients: int
    today_patients: int
    pending_medications: int
    critical_patients: int
    doctor_instructions: int
    total_beds: int = 0
    occupied_beds: int
    available_beds: int
    reserved_beds: int = 0
    cleaning_beds: int = 0
    maintenance_beds: int = 0
    upcoming_medications: list[UpcomingMedicationResponse] = []
    critical_alerts: list[CriticalAlertResponse] = []
    recent_activities: list[RecentActivityResponse] = []
    assigned_patients_list: list[NurseAssignedPatientStatusResponse] = []
    shift_details: list[NurseShiftResponse] = []
    staff_id: int | None = None
    staff_code: str | None = None
    staff_schedules: list[StaffScheduleResponse] = []
    alerts: list[CriticalAlertResponse] = []


class NurseTaskCreate(BaseSchema):
    title: str = Field(
        ...,
        min_length=1,
        max_length=255,
        description=(
            "Task title. Commonly used options: 'Check Patient Vitals', 'Administer Medication', "
            "'Monitor Patient Condition', 'Wound Dressing', 'Monitor IV Fluid', "
            "'Lab Sample Collection', or custom title when 'Other (Create Custom Task)' is selected."
        ),
        json_schema_extra={
            "example": "Check Patient Vitals",
            "options": COMMONLY_USED_NURSE_TASKS,
        },
    )
    description: str | None = Field(
        None,
        description="Detailed task description or special instructions",
        json_schema_extra={"example": None},
    )
    patient_id: int
    due_date: date = Field(..., description="Task due date (must be present or future date)")
    priority: Literal["Low", "Medium", "High"] = "Medium"
    staff_schedule_id: int | None = Field(
        None,
        description="Optional Staff Duty Schedule ID from Staff Module (staff_schedules.id)",
        gt=0,
    )

    @field_validator("description", mode="before")
    @classmethod
    def normalize_description(cls, v: Any) -> Any:
        if v is None:
            return None
        if isinstance(v, str):
            stripped = v.strip()
            if not stripped or stripped.lower() in ("string", "null"):
                return None
            return stripped
        return v


class NursePatientAssignmentCreate(BaseSchema):
    patient_id: int
    patient_status: str = "Stable"
    notes: str | None = None


class NursePatientAssignmentResponse(BaseSchema):
    id: int
    nurse_id: int
    patient_id: int
    status: str
    patient_status: str
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
