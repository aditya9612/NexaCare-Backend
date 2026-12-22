class UserRole:
    SUPER_ADMIN = "Super Admin"
    HOSPITAL_ADMIN = "Hospital Admin"
    DOCTOR = "Doctor"
    NURSE = "Nurse"
    RECEPTIONIST = "Receptionist"
    ACCOUNTANT = "Accountant"
    PHARMACIST = "Pharmacist"
    LAB_TECHNICIAN = "Lab Technician"
    PATIENT = "Patient"

    ADMIN_ROLES = {SUPER_ADMIN, HOSPITAL_ADMIN}
    CLINICAL_ROLES = {DOCTOR, NURSE, RECEPTIONIST}
    ALL = {
        SUPER_ADMIN,
        HOSPITAL_ADMIN,
        DOCTOR,
        NURSE,
        RECEPTIONIST,
        ACCOUNTANT,
        PHARMACIST,
        LAB_TECHNICIAN,
        PATIENT,
    }


from enum import Enum

class OperationMode(str, Enum):
    FIXED_HOURS = "fixed_hours"
    TWENTY_FOUR_SEVEN = "twenty_four_seven"
    SHIFT_BASED = "shift_based"
    CUSTOM = "custom"

class PermissionAction:
    CREATE = "create"
    READ = "read"
    UPDATE = "update"
    DELETE = "delete"
    EXPORT = "export"
    APPROVE = "approve"
    ASSIGN = "assign"
    REMARK = "remark"
    SHARE = "share"

    REMARK = "remark"


class AppointmentStatus:
    PENDING = "Pending"
    CONFIRMED = "Confirmed"
    COMPLETED = "Completed"
    ADMIT_RECOMMENDED = "Admit Recommended"
    ADMITTED = "Admitted"
    CANCELLED = "Cancelled"
    NO_SHOW = "No Show"

    ACTIVE = {PENDING, CONFIRMED, ADMIT_RECOMMENDED}
    TERMINAL = {COMPLETED, ADMITTED, CANCELLED, NO_SHOW}


class AdmissionStatus:
    NOT_RECOMMENDED = "Not Recommended"
    ADMIT_RECOMMENDED = "Admit Recommended"
    ADMITTED = "Admitted"
    DISCHARGED = "Discharged"
    CANCELLED = "Cancelled"


class BedStatus(str, Enum):
    AVAILABLE = "Available"
    OCCUPIED = "Occupied"
    RESERVED = "Reserved"
    CLEANING = "Cleaning"
    MAINTENANCE = "Maintenance"


class AppointmentType(str, Enum):
    OPD = "OPD"
    IPD = "IPD"
    EMERGENCY = "Emergency"
    FOLLOW_UP = "Follow-up"
    WALK_IN = "walk-in"
    SCHEDULED = "scheduled"


class ConsultationType(str, Enum):
    IN_PERSON = "In-Person"
    VIDEO = "Video"
    PHONE = "Phone"


class EmergencyDisposition(str, Enum):
    ADMIT = "ADMIT"
    REFER = "REFER"
    DISCHARGE = "DISCHARGE"
    OBSERVED = "OBSERVED"


class ESITriageLevel:
    LEVEL_1 = 1  # Resuscitation / Immediate life-threat
    LEVEL_2 = 2  # Emergent / High risk
    LEVEL_3 = 3  # Urgent
    LEVEL_4 = 4  # Less Urgent
    LEVEL_5 = 5  # Non-Urgent
    ALLOWED_LEVELS = (1, 2, 3, 4, 5)


class BookingSource(str, Enum):
    """How the appointment was booked (channel), distinct from appointment_type."""
    ADMIN = "admin"
    STAFF = "staff"
    DOCTOR = "doctor"
    PATIENT_PORTAL = "patient_portal"
    AI_CHAT = "ai_chat"
    AI_VOICE = "ai_voice"


class PatientStatus:
    ACTIVE = "active"
    INACTIVE = "inactive"
    DECEASED = "deceased"


class ReferrerType:
    DOCTOR = "DOCTOR"
    HOSPITAL = "HOSPITAL"
    STAFF = "STAFF"
    PATIENT = "PATIENT"
    OTHER = "OTHER"
    ALL = {DOCTOR, HOSPITAL, STAFF, PATIENT, OTHER}


class DoctorAvailability:
    AVAILABLE = "available"
    BUSY = "busy"
    ON_LEAVE = "onleave"
    UNAVAILABLE = "unavailable"


class BillingStatus:
    PENDING = "pending"
    PAID = "paid"
    PARTIAL = "partial"
    OVERDUE = "overdue"
    CANCELLED = "cancelled"
    REFUNDED = "refunded"


class PaymentMethod:
    CASH = "cash"
    CARD = "card"
    UPI = "upi"
    BANK_TRANSFER = "bank_transfer"
    INSURANCE = "insurance"
    CHEQUE = "cheque"


class PharmacyStatus:
    PENDING = "pending"
    DISPENSED = "dispensed"
    CANCELLED = "cancelled"


class PharmacyPaymentStatus(str, Enum):
    PAID = "paid"
    PENDING = "pending"
    CANCELLED = "cancelled"



class PurchaseStatus:
    ORDERED = "ordered"
    RECEIVED = "received"
    CANCELLED = "cancelled"


class LabOrderStatus:
    ORDERED = "ordered"
    SAMPLE_COLLECTED = "sample_collected"
    IN_PROGRESS = "in_progress"
    TECHNICIAN_VERIFIED = "technician_verified"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class LabReportStatus:
    DRAFT = "draft"
    PENDING_TECHNICIAN_VERIFICATION = "pending_technician_verification"
    PENDING_APPROVAL = "pending_approval"
    TECHNICIAN_VERIFIED = "technician_verified"
    APPROVED = "approved"
    REJECTED = "rejected"



class SampleStatus:
    PENDING = "pending"
    COLLECTED = "collected"
    REJECTED = "rejected"


class StockTransactionType:
    INWARD = "inward"
    OUTWARD = "outward"
    TRANSFER = "transfer"
    ADJUSTMENT = "adjustment"
    CONSUMPTION = "consumption"
    RETURN = "return"


class ReorderAlertStatus:
    ACTIVE = "active"
    RESOLVED = "resolved"


class TelemetryAlertStatus:
    ACTIVE = "active"
    ACKNOWLEDGED = "acknowledged"
    RESOLVED = "resolved"


class TelemetryAlertSeverity:
    WARNING = "warning"
    CRITICAL = "critical"


class VitalType:
    HEART_RATE = "heart_rate"
    SYSTOLIC_BP = "systolic_bp"
    DIASTOLIC_BP = "diastolic_bp"
    SPO2 = "spo2"
    RESPIRATORY_RATE = "respiratory_rate"
    TEMPERATURE = "temperature"


VITAL_THRESHOLDS: dict[str, dict[str, float]] = {
    VitalType.HEART_RATE: {
        "min": 60,
        "max": 100,
        "critical_min": 40,
        "critical_max": 130,
    },
    VitalType.SYSTOLIC_BP: {
        "min": 90,
        "max": 140,
        "critical_min": 70,
        "critical_max": 180,
    },
    VitalType.DIASTOLIC_BP: {
        "min": 60,
        "max": 90,
        "critical_min": 40,
        "critical_max": 120,
    },
    VitalType.SPO2: {
        "min": 94,
        "critical_min": 88,
    },
    VitalType.RESPIRATORY_RATE: {
        "min": 12,
        "max": 20,
        "critical_min": 8,
        "critical_max": 30,
    },
    VitalType.TEMPERATURE: {
        "min": 36.1,
        "max": 37.5,
        "critical_min": 35.0,
        "critical_max": 39.5,
    },
}


class ChatSessionStatus:
    ACTIVE = "Active"
    CLOSED = "Closed"
    ESCALATED = "Escalated"


class ChatSenderType:
    USER = "User"
    BOT = "Bot"
    AGENT = "Agent"


class ChatMessageType:
    TEXT = "Text"
    VOICE = "Voice"
    IMAGE = "Image"
    FILE = "File"


class VoiceCallStatus:
    PENDING = "Pending"
    CALLING = "Calling"
    COMPLETED = "Completed"
    FAILED = "Failed"
    BUSY = "Busy"
    CANCELLED = "Cancelled"


class VoiceCallType:
    REMINDER = "reminder"
    CONFIRMATION = "confirmation"
    FOLLOW_UP = "follow_up"
    APPOINTMENT_ASSISTANT = "appointment_assistant"


class VoiceResponseType:
    DTMF = "DTMF"
    VOICE = "Voice"


class TelephonyProviderType:
    TWILIO = "twilio"
    EXOTEL = "exotel"

    ALL = {TWILIO, EXOTEL}


class VoiceLanguage:
    EN = "en"
    HI = "hi"
    MR = "mr"

    ALL = {EN, HI, MR}
    DTMF_MAP = {"1": EN, "2": HI, "3": MR}


class VoiceGender:
    FEMALE = "female"
    MALE = "male"


class TransferStatus:
    NONE = "none"
    INITIATED = "initiated"
    CONNECTED = "connected"
    BUSY = "busy"
    QUEUED = "queued"
    FAILED = "failed"


class CallbackTicketStatus:
    QUEUED = "queued"
    CALLED_BACK = "called_back"
    CLOSED = "closed"


class WhatsAppMessageType:
    TEXT = "Text"
    IMAGE = "Image"
    PDF = "PDF"
    VIDEO = "Video"
    AUDIO = "Audio"


class WhatsAppDeliveryStatus:
    PENDING = "Pending"
    SENT = "Sent"
    DELIVERED = "Delivered"
    READ = "Read"
    FAILED = "Failed"


class CampaignStatus:
    DRAFT = "draft"
    SCHEDULED = "scheduled"
    RUNNING = "running"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class KPIStatus:
    ON_TRACK = "on_track"
    AT_RISK = "at_risk"
    BEHIND = "behind"


class ReportExportStatus:
    PENDING = "pending"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class ReportExportFormat:
    PDF = "pdf"
    EXCEL = "excel"


class DayOfWeek:
    """Python weekday() convention: 0 = Monday, 6 = Sunday."""

    MONDAY = 0
    TUESDAY = 1
    WEDNESDAY = 2
    THURSDAY = 3
    FRIDAY = 4
    SATURDAY = 5
    SUNDAY = 6

    NAMES = (
        "MONDAY",
        "TUESDAY",
        "WEDNESDAY",
        "THURSDAY",
        "FRIDAY",
        "SATURDAY",
        "SUNDAY",
    )

    @classmethod
    def name_for(cls, day_of_week: int) -> str:
        if 0 <= day_of_week <= 6:
            return cls.NAMES[day_of_week]
        raise ValueError(f"day_of_week must be 0-6, got {day_of_week}")


class EmailDeliveryStatus(str, Enum):
    PENDING = "PENDING"
    QUEUED = "QUEUED"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"
    DELIVERED = "DELIVERED"


class EmailCampaignStatus(str, Enum):
    DRAFT = "DRAFT"
    SCHEDULED = "SCHEDULED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class EmailSourceType(str, Enum):
    APPOINTMENT = "APPOINTMENT"
    DISCHARGE = "DISCHARGE"
    GENERAL = "GENERAL"
    CAMPAIGN = "CAMPAIGN"
    AUTH = "AUTH"


class EmailMessageType(str, Enum):
    TEXT = "TEXT"
    HTML = "HTML"
    TEMPLATE = "TEMPLATE"
    PDF = "PDF"
    IMAGE = "IMAGE"
    ATTACHMENT = "ATTACHMENT"


class BillingCycle(str, Enum):
    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    YEARLY = "YEARLY"


class SubscriptionStatus(str, Enum):
    TRIALING = "TRIALING"
    ACTIVE = "ACTIVE"
    PAST_DUE = "PAST_DUE"
    EXPIRED = "EXPIRED"
    CANCELLED = "CANCELLED"
    SUSPENDED = "SUSPENDED"


class SubscriptionPaymentStatus(str, Enum):
    PENDING = "PENDING"
    SUCCESS = "SUCCESS"
    FAILED = "FAILED"
    REFUNDED = "REFUNDED"


class SubscriptionPaymentGateway(str, Enum):
    RAZORPAY = "RAZORPAY"
    MANUAL = "MANUAL"
    BANK_TRANSFER = "BANK_TRANSFER"
    CASH = "CASH"
    CHEQUE = "CHEQUE"


class AppointmentOcrStatus(str, Enum):
    PENDING = "PENDING"
    REVIEWED = "REVIEWED"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"


class AppointmentOcrDocumentType(str, Enum):
    PRESCRIPTION = "PRESCRIPTION"
    REFERRAL = "REFERRAL"


class SubscriptionReminderStatus(str, Enum):
    PROCESSING = "PROCESSING"
    SENT = "SENT"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"


class ReminderChannel(str, Enum):
    IN_APP = "IN_APP"
    EMAIL = "EMAIL"
    WHATSAPP = "WHATSAPP"


class ReminderDeliveryStatus(str, Enum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    SKIPPED = "SKIPPED"

