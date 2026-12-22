from datetime import date, datetime
import re
from typing import List, Optional

from pydantic import EmailStr, Field, field_validator

from app.core.constants import PharmacyPaymentStatus
from app.schemas.common_schema import APIResponse, BaseSchema
from app.utils.validators import validate_gst_number


def validate_supplier_name(v: str | None) -> str | None:
    if v is None:
        return v
    if not v or not v.strip() or v.lower() == "null" or v.lower() == "string":
        raise ValueError("Supplier name cannot be blank, 'null', or 'string'")
    if v.startswith(" ") or v.endswith(" "):
        raise ValueError("Supplier name must not contain leading or trailing spaces")
    if "  " in v:
        raise ValueError("Supplier name must not contain multiple consecutive spaces")
    if not v.isascii():
        raise ValueError("Supplier name must contain only standard ASCII characters")
    if not re.match(r"^[a-zA-Z\s\-\'\.\&\,\(\)]+$", v):
        raise ValueError("Supplier name must contain only alphabetic characters, spaces, hyphens, dots, ampersands, or parentheses")
    return v


def validate_contact_person(v: str | None) -> str | None:
    if v is None:
        return v
    if not v.strip() or v.lower() == "null" or v.lower() == "string":
        raise ValueError("Contact person cannot be blank, 'null', or 'string'")
    if v.startswith(" ") or v.endswith(" "):
        raise ValueError("Contact person must not contain leading or trailing spaces")
    if "  " in v:
        raise ValueError("Contact person must not contain multiple consecutive spaces")
    if not v.isascii():
        raise ValueError("Contact person must contain only standard ASCII characters")
    if not re.match(r"^[a-zA-Z\s\-\'\.]+$", v):
        raise ValueError("Contact person must contain only alphabetic characters, spaces, hyphens, dots, or apostrophes")
    return v


def validate_supplier_phone(v: str | None) -> str | None:
    if v is None:
        return v
    if not v.strip() or v.lower() == "null" or v.lower() == "string":
        raise ValueError("Phone number cannot be blank, 'null', or 'string'")
    if v.startswith(" ") or v.endswith(" "):
        raise ValueError("Phone number should not contain leading or trailing spaces")
    if " " in v:
        raise ValueError("Phone number should not contain spaces")
        
    raw_num = v
    if v.startswith("+91"):
        raw_num = v[3:]
    elif v.startswith("91") and len(v) == 12:
        raw_num = v[2:]
        
    if len(raw_num) != 10:
        raise ValueError("Phone number must contain exactly 10 digits")
        
    if not raw_num.isdigit():
        raise ValueError("Phone number must contain only numeric digits")
        
    if raw_num[0] not in {"6", "7", "8", "9"}:
        raise ValueError("Phone number must start with 6, 7, 8, or 9")
        
    if len(set(raw_num)) == 1:
        raise ValueError("Phone number cannot consist of repeated identical digits")
        
    return "+91" + raw_num


def validate_supplier_address(v: str | None) -> str | None:
    if v is None:
        return v
    if not v.strip() or v.lower() == "null" or v.lower() == "string":
        raise ValueError("Address cannot be blank, 'null', or 'string'")
    if v.startswith(" ") or v.endswith(" "):
        raise ValueError("Address must not contain leading or trailing spaces")
    return v.strip()


class MedicineCreate(BaseSchema):
    name: str
    generic_name: str
    barcode: str
    batch_number: str = Field(..., min_length=3, max_length=30, pattern=r"^[A-Za-z0-9\-_]+$")
    category: str
    unit: str
    unit_price: float = Field(..., ge=0)
    purchase_cost: float | None = Field(None, ge=0)
    stock_quantity: int = Field(..., ge=0)
    reorder_level: int = Field(..., ge=0)
    expiry_date: date
    manufacturer: str | None = None
    description: str | None = None
    hospital_id: Optional[int] = None

    @field_validator("barcode")
    @classmethod
    def validate_barcode(cls, v: str) -> str:
        if v is not None:
            v_str = str(v).strip()
            if not v_str:
                raise ValueError("Barcode cannot be empty")
            if " " in v_str:
                raise ValueError("Barcode cannot contain spaces")
            if not v_str.isdigit():
                raise ValueError("Barcode must contain only numeric characters")
            if len(v_str) != 13:
                raise ValueError("Barcode must be exactly 13 digits")
            if all(c == "0" for c in v_str):
                raise ValueError("Barcode cannot be all zeros")
            return v_str
        return v

    @field_validator("expiry_date")
    @classmethod
    def validate_expiry_date(cls, v: date) -> date:
        if v is not None and v < date.today():
            raise ValueError("Expiry date cannot be in the past")
        return v

    @field_validator("name", "generic_name", "category", "unit")
    @classmethod
    def validate_non_blank_strings(cls, v: str) -> str:
        if v is not None:
            if v.strip() == "":
                raise ValueError("cannot be empty or only spaces")
            return v.strip()
        return v


class MedicineUpdate(BaseSchema):
    name: str | None = None
    generic_name: str | None = None
    barcode: str | None = None
    batch_number: str | None = None
    category: str | None = None
    unit: str | None = None
    unit_price: float | None = Field(None, ge=0)
    stock_quantity: int | None = Field(None, ge=0)
    reorder_level: int | None = Field(None, ge=0)
    expiry_date: date | None = None
    manufacturer: str | None = None
    description: str | None = None
    hospital_id: Optional[int] = None
    is_active: bool | None = None

    @field_validator("barcode")
    @classmethod
    def validate_barcode(cls, v: str | None) -> str | None:
        if v is not None:
            if " " in v:
                raise ValueError("Barcode cannot contain spaces")
            if not v.isdigit():
                raise ValueError("Barcode must contain only numeric characters")
            if len(v) != 13:
                raise ValueError("Barcode must be exactly 13 digits")
            if all(c == "0" for c in v):
                raise ValueError("Barcode cannot be all zeros")
        return v

    @field_validator("expiry_date")
    @classmethod
    def validate_expiry_date(cls, v: date | None) -> date | None:
        if v is not None and v < date.today():
            raise ValueError("Expiry date cannot be in the past")
        return v

    @field_validator("name", "generic_name", "category")
    @classmethod
    def validate_non_blank_strings(cls, v: str | None) -> str | None:
        if v is not None:
            if v.strip() == "":
                raise ValueError("cannot be empty or only spaces")
            return v.strip()
        return v


class MedicineResponse(BaseSchema):
    id: int
    name: str
    generic_name: str | None
    barcode: str | None
    batch_number: str | None
    sku: str
    category: str
    unit: str
    unit_price: float
    average_unit_cost: float | None = None
    stock_quantity: int
    reserved_quantity: int = 0
    available_quantity: int = 0
    reorder_level: int
    expiry_date: date | None
    manufacturer: str | None
    description: str | None = None
    is_active: bool
    created_at: datetime
    updated_at: datetime


VALID_MEAL_TIMINGS: dict[str, str] = {
    "before meal": "Before Meal",
    "after meal": "After Meal",
    "with meal": "With Meal",
    "empty stomach": "Empty Stomach",
    "anytime": "Anytime",
}

VALID_TIME_OF_DAY: dict[str, str] = {
    "morning": "Morning",
    "afternoon": "Afternoon",
    "evening": "Evening",
    "night": "Night",
    "bedtime": "Bedtime",
}


def validate_meal_timing_value(v: Optional[str]) -> Optional[str]:
    if v is None:
        return None
    v_clean = str(v).strip().lower()
    if not v_clean:
        return None
    if v_clean not in VALID_MEAL_TIMINGS:
        allowed = ", ".join(VALID_MEAL_TIMINGS.values())
        raise ValueError(f"Invalid meal_timing. Allowed values are: {allowed}")
    return VALID_MEAL_TIMINGS[v_clean]


def validate_time_of_day_value(v: Optional[str | list[str]]) -> Optional[str]:
    if v is None:
        return None
    if isinstance(v, (list, tuple)):
        raw_parts = [str(item).strip().lower() for item in v if str(item).strip()]
    else:
        raw_parts = [part.strip().lower() for part in str(v).split(",") if part.strip()]
    if not raw_parts:
        return None
    canonical: list[str] = []
    seen: set[str] = set()
    for part in raw_parts:
        if part not in VALID_TIME_OF_DAY:
            allowed = ", ".join(VALID_TIME_OF_DAY.values())
            raise ValueError(f"Invalid time_of_day. Allowed values are: {allowed}")
        normalized = VALID_TIME_OF_DAY[part]
        if normalized not in seen:
            seen.add(normalized)
            canonical.append(normalized)
    return ", ".join(canonical)


def validate_frequency_value(v: str) -> str:
    """Validate prescription dose frequency in X-X-X or X-X-X-X digit-dash format."""
    import re
    v_clean = str(v or "").strip()
    if not re.fullmatch(r"\d+-\d+-\d+(?:-\d+)?", v_clean):
        raise ValueError(
            "Invalid frequency format. Allowed format is X-X-X or X-X-X-X (e.g., '1-1-0', '1-0-1', '1-1-1-1')."
        )
    parts = [int(p) for p in v_clean.split("-")]
    if sum(parts) <= 0:
        raise ValueError("Invalid frequency. At least one dose slot must be greater than 0 (e.g., '1-1-0' or '1-1-1-1').")
    return v_clean


class PrescriptionItemCreate(BaseSchema):
    medicine_id: int
    dosage: str
    frequency: str = Field(
        ...,
        description="Medicine dose timing schedule in X-X-X (Morning-Afternoon-Night) or X-X-X-X (Morning-Afternoon-Evening-Night) format. Examples: '1-1-0', '1-0-1', '1-1-1-1'.",
        json_schema_extra={"example": "1-1-0"},
    )
    duration_days: int = Field(1, ge=1)
    quantity: int = Field(1, ge=1)
    batch_number: str | None = None
    instructions: str | None = None
    meal_timing: Optional[str] = Field(None, description="Allowed: Before Meal, After Meal, With Meal, Empty Stomach, Anytime")
    time_of_day: Optional[str] = Field(
        None,
        description="Allowed single or comma-separated values: Morning, Afternoon, Evening, Night, Bedtime",
    )

    @field_validator("frequency")
    @classmethod
    def validate_frequency(cls, v: str) -> str:
        return validate_frequency_value(v)

    @field_validator("meal_timing")
    @classmethod
    def validate_meal_timing(cls, v: Optional[str]) -> Optional[str]:
        return validate_meal_timing_value(v)

    @field_validator("time_of_day", mode="before")
    @classmethod
    def validate_time_of_day(cls, v: Optional[str | list[str]]) -> Optional[str]:
        return validate_time_of_day_value(v)


class PrescriptionCreate(BaseSchema):
    patient_id: int
    doctor_id: int
    appointment_id: int
    start_date: Optional[date] = Field(None, description="Date when medication starts")
    instructions: str | None = None
    hospital_id: Optional[int] = None
    items: List[PrescriptionItemCreate] = Field(..., min_length=1)


class PrescriptionItemUpdate(PrescriptionItemCreate):
    pass


class PrescriptionItemResponse(BaseSchema):
    id: int
    prescription_id: int
    medicine_id: int
    batch_number: str | None = None
    dosage: str
    frequency: str
    duration_days: int
    quantity: int
    dispensed_quantity: int = 0
    instructions: str | None
    meal_timing: str | None = None
    time_of_day: str | None = None


class PrescriptionResponse(BaseSchema):
    id: int
    patient_id: int
    doctor_id: int
    appointment_id: int | None
    prescription_number: str
    status: str
    prescription_status: str = "active"
    start_date: Optional[date] = None
    instructions: str | None
    items: List[PrescriptionItemResponse] = []
    dispensed_at: datetime | None
    created_at: datetime


class PrescriptionListResponse(BaseSchema):
    items: List[PrescriptionResponse] = []
    total: int
    page: int
    size: int
    pages: int
    total_prescriptions: int = 0
    approved: int = 0
    pending: int = 0
    completed: int = 0


PrescriptionListWithCountsResponse = PrescriptionListResponse


class PrescriptionDispenseRequest(BaseSchema):
    payment_mode: Optional[str] = Field("Cash", description="Optional payment mode if auto-generating invoice")
    payment_status: PharmacyPaymentStatus = Field(PharmacyPaymentStatus.PAID, description="Payment status of generated invoice")
    discount_amount: float = Field(0.0, ge=0)
    discount_percentage: float = Field(0.0, ge=0, le=100)
    tax_percentage: float = Field(0.0, ge=0, le=100)
    notes: Optional[str] = None
    generate_invoice: bool = Field(False, description="Whether to automatically generate invoice on dispense (default: False)")

    @field_validator("payment_mode")
    @classmethod
    def validate_payment_mode(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not str(v).strip():
            return "Cash"
        return str(v).strip() if v else "Cash"


class PrescriptionUpdate(BaseSchema):
    patient_id: Optional[int] = None
    start_date: Optional[date] = None
    instructions: Optional[str] = None
    status: Optional[str] = None
    items: Optional[List[PrescriptionItemCreate]] = None


class PrescriptionStatusUpdate(BaseSchema):
    status: str = Field(..., min_length=1, description="New status of the prescription")


class PharmacyInvoiceItemCreate(BaseSchema):
    medicine_id: int = Field(..., gt=0)
    quantity: int = Field(1, ge=1)
    unit_price: float | None = Field(None, gt=0, description="Optional override selling price, must be greater than zero if provided")
    batch_number: str | None = None


class PharmacyInvoiceCreate(BaseSchema):
    patient_id: int | None = Field(None, gt=0)
    prescription_id: int | None = Field(None, gt=0)
    payment_mode: str | None = Field("Cash", description="Payment mode (Cash, Card, UPI, Net Banking, Online, etc.)")
    payment_status: PharmacyPaymentStatus = Field(PharmacyPaymentStatus.PAID, description="Payment status of the invoice (paid, pending, cancelled)")
    discount_amount: float = Field(0.0, ge=0)
    discount_percentage: float = Field(0.0, ge=0, le=100)
    tax_percentage: float = Field(0.0, ge=0, le=100)
    tax_amount: float = Field(0.0, ge=0)
    items: List[PharmacyInvoiceItemCreate] = Field(default_factory=list, description="Items to invoice. If omitted when prescription_id is provided, prescription items are auto-invoiced.")


class PharmacyInvoiceUpdate(BaseSchema):
    patient_id: Optional[int] = Field(None, gt=0)
    prescription_id: Optional[int] = Field(None, gt=0)
    payment_mode: Optional[str] = Field(None, description="Payment mode (Cash, Card, UPI, Net Banking, Online, etc.)")
    payment_status: Optional[PharmacyPaymentStatus] = Field(None, description="Payment status of the invoice (paid, pending, cancelled)")
    discount_amount: Optional[float] = Field(None, ge=0)
    discount_percentage: Optional[float] = Field(None, ge=0, le=100)
    tax_percentage: Optional[float] = Field(None, ge=0, le=100)
    tax_amount: Optional[float] = Field(None, ge=0)
    status: Optional[str] = None
    items: Optional[List[PharmacyInvoiceItemCreate]] = None


class PharmacyInvoiceItemResponse(BaseSchema):
    id: int
    invoice_id: int
    medicine_id: int
    batch_number: str | None = None
    quantity: int
    returned_quantity: int = 0
    unit_price: float
    unit_cost: float | None = None
    line_total: float
    line_cost: float | None = None


class PharmacyReturnItemRequest(BaseSchema):
    invoice_item_id: Optional[int] = None
    medicine_id: int = Field(..., gt=0)
    quantity: int = Field(1, ge=1)
    reason: Optional[str] = None


class PharmacyReturnCreate(BaseSchema):
    items: List[PharmacyReturnItemRequest] = Field(..., min_length=1)
    reason: Optional[str] = None
    payment_mode: Optional[str] = "Cash"


class PharmacyReturnItemResponse(BaseSchema):
    id: int
    return_id: int
    invoice_item_id: int
    medicine_id: int
    batch_number: str | None = None
    quantity: int
    unit_price: float
    unit_cost: float | None = None
    refund_amount: float


class PharmacyReturnResponse(BaseSchema):
    id: int
    return_number: str
    invoice_id: int
    patient_id: int | None
    total_refund_amount: float
    reason: str | None
    status: str
    items: List[PharmacyReturnItemResponse] = []
    created_at: datetime


class PharmacyInvoiceResponse(BaseSchema):
    id: int
    invoice_number: str
    patient_id: int | None
    prescription_id: int | None
    payment_mode: str | None = "Cash"
    subtotal: float
    discount_percentage: float | None = 0.0
    discount_amount: float
    tax_percentage: float | None = 0.0
    tax_amount: float | None = 0.0
    gst_amount: float
    total_amount: float
    paid_amount: float
    status: str
    items: List[PharmacyInvoiceItemResponse] = []
    created_at: datetime



class SupplierCreate(BaseSchema):
    name: str
    contact_person: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    gst_number: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        res = validate_supplier_name(v)
        if res is None:
            raise ValueError("Supplier name cannot be blank")
        return res

    @field_validator("contact_person")
    @classmethod
    def validate_contact(cls, v: str | None) -> str | None:
        return validate_contact_person(v)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        return validate_supplier_phone(v)

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: str | None) -> str | None:
        return validate_supplier_address(v)

    @field_validator("gst_number")
    @classmethod
    def validate_supplier_gst(cls, v: str | None) -> str | None:
        return validate_gst_number(v)


class SupplierUpdate(BaseSchema):
    name: str | None = None
    contact_person: str | None = None
    phone: str | None = None
    email: EmailStr | None = None
    address: str | None = None
    gst_number: str | None = None
    is_active: bool | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str | None) -> str | None:
        return validate_supplier_name(v)

    @field_validator("contact_person")
    @classmethod
    def validate_contact(cls, v: str | None) -> str | None:
        return validate_contact_person(v)

    @field_validator("phone")
    @classmethod
    def validate_phone(cls, v: str | None) -> str | None:
        return validate_supplier_phone(v)

    @field_validator("address")
    @classmethod
    def validate_address(cls, v: str | None) -> str | None:
        return validate_supplier_address(v)

    @field_validator("gst_number")
    @classmethod
    def validate_supplier_gst(cls, v: str | None) -> str | None:
        return validate_gst_number(v)


class SupplierResponse(BaseSchema):
    id: int
    name: str
    contact_person: str | None
    phone: str | None
    email: str | None
    address: str | None
    gst_number: str | None
    is_active: bool
    created_at: datetime


class PurchaseItemCreate(BaseSchema):
    medicine_id: int
    quantity: int = Field(..., ge=1)
    unit_price: float = Field(..., ge=0)
    expiry_date: date | None = None


class PurchaseCreate(BaseSchema):
    supplier_id: int
    notes: str | None = None
    items: List[PurchaseItemCreate] = Field(..., min_length=1)
    status: str | None = None


class PurchaseItemResponse(BaseSchema):
    id: int
    purchase_id: int
    medicine_id: int
    quantity: int
    unit_price: float
    expiry_date: date | None
    line_total: float


class PurchaseResponse(BaseSchema):
    id: int
    purchase_number: str
    supplier_id: int
    total_amount: float
    status: str
    ordered_at: datetime
    received_at: datetime | None
    notes: str | None
    created_by: int | None = None
    received_by: int | None = None
    items: List[PurchaseItemResponse] = []
    created_at: datetime


class PurchaseSummary(BaseSchema):
    total_orders: int = 0
    pending_orders: int = 0
    completed_orders: int = 0
    total_spent: float = 0.0


class PurchaseListResponse(BaseSchema):
    items: List[PurchaseResponse] = []
    total: int
    page: int
    size: int
    pages: int
    summary: PurchaseSummary


class LowStockAlert(BaseSchema):
    medicine_id: int
    name: str
    sku: str
    stock_quantity: int
    reorder_level: int


class LowStockAlertsResponse(APIResponse[list[LowStockAlert]]):
    total_count: int = 0


class ExpiryAlert(BaseSchema):
    medicine_id: int
    name: str
    sku: str
    expiry_date: date
    stock_quantity: int
    days_until_expiry: int


class ExpiryAlertsResponse(APIResponse[list[ExpiryAlert]]):
    total_count: int = 0


class SalesReport(BaseSchema):
    period: str
    total_sales: float
    invoice_count: int
    top_medicines: List[dict]





class DailyStockDeduction(BaseSchema):
    date: date
    deduction_quantity: int


class MostSellingMedicine(BaseSchema):
    medicine_id: int
    name: str
    generic_name: str | None = None
    sku: str
    total_sold_quantity: int


class DateWiseMedicineItem(BaseSchema):
    name: str
    quantity: int


class DateWiseMedicine(BaseSchema):
    date: date
    medicines: List[DateWiseMedicineItem]


class PharmacyInventoryOverviewResponse(BaseSchema):
    in_stock_medicines: int
    low_stock_medicines: int
    out_of_stock_medicines: int
    expiring_medicines: int
    daily_stock_deductions: List[DailyStockDeduction]
    most_selling_medicines: List[MostSellingMedicine]
    date_wise_medicines: List[DateWiseMedicine]


class LowStockItemAlert(BaseSchema):
    medicine_id: int | None = None
    medicine_name: str | None = None
    current_stock: int | None = None
    minimum_stock: int | None = None
    
    # Backward compatibility fields
    id: int | None = None
    name: str | None = None
    stock_quantity: int | None = None
    reorder_level: int | None = None
    unit: str = "Unit"
    status_label: str = "Low Stock"


class PharmacySalesTrendPoint(BaseSchema):
    amount: float
    
    # Support both label and specific trend keys
    label: str | None = None
    hour: str | None = None
    date: str | None = None


class InventoryStatusMix(BaseSchema):
    expiring_soon: int = 0
    in_stock: int = 0
    low_stock: int = 0
    out_of_stock: int = 0


class InventoryHealthProgress(BaseSchema):
    in_stock: float = 0.0
    low_stock: float = 0.0
    out_of_stock: float = 0.0
    expiring_soon: float = 0.0


class PharmacyDashboardResponse(BaseSchema):
    total_medicines: int
    total_medicines_subtext: str = "Current catalog count"
    low_stock_alerts: int
    low_stock_subtext: str = "Needs reorder attention"
    expired_alerts: int
    expired_subtext: str = "Near expiry and expired"
    today_sales: float
    today_sales_subtext: str = "Paid invoices only"
    monthly_sales: float
    monthly_sales_subtext: str = "Current month revenue"
    pending_purchases: int
    pending_purchases_subtext: str = "Awaiting completion"
    total_suppliers: int
    total_suppliers_subtext: str = "Active + inactive partners"
    expired_medicines_alerts: int | None = None
    prescriptions_count: int | None = None
    prescriptions_subtext: str = "Today and backlog queue"

    low_stock_items: List[LowStockItemAlert] = []
    today_sales_trend: List[PharmacySalesTrendPoint] = []
    monthly_sales_trend: List[PharmacySalesTrendPoint] = []
    inventory_status_mix: InventoryStatusMix = Field(default_factory=InventoryStatusMix)
    inventory_health_progress: InventoryHealthProgress = Field(default_factory=InventoryHealthProgress)


class DailySalesTrendItem(BaseSchema):
    date: str
    day: str
    total_sales: float
    invoice_count: int


class MonthlySalesTrendItem(BaseSchema):
    month: str
    month_number: int
    total_sales: float
    invoice_count: int


class MedicineCategoryAnalysisItem(BaseSchema):
    category: str
    total_medicines: int
    total_stock: int
    sold_quantity: int
    total_revenue: float
    percentage: float


class InventoryStatusDistribution(BaseSchema):
    in_stock: int
    low_stock: int
    out_of_stock: int
    expiring_soon: int
    total_medicines: int
    in_stock_percentage: float
    low_stock_percentage: float
    out_of_stock_percentage: float
    expiring_soon_percentage: float


class YearlyRevenueTrendItem(BaseSchema):
    year: int
    total_revenue: float
    invoice_count: int
    growth_rate_percentage: float | None = None


class PharmacyAnalyticsTrendsResponse(BaseSchema):
    year: int
    daily_sales_trend: List[DailySalesTrendItem] = []
    monthly_sales_trend: List[MonthlySalesTrendItem] = []
    medicine_category_analysis: List[MedicineCategoryAnalysisItem] = []
    inventory_status_distribution: InventoryStatusDistribution
    yearly_revenue_trend: List[YearlyRevenueTrendItem] = []



