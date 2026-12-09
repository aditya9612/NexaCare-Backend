from datetime import date, datetime, timezone, timedelta
from typing import Any, List, Optional

from pydantic import Field, field_validator, model_validator

from app.schemas.common_schema import BaseSchema
from app.schemas.vendor_schema import VendorCreate, VendorUpdate, VendorResponse


class InventoryItemCreate(BaseSchema):
    name: str = Field(..., min_length=1, max_length=255)
    sku: str = Field(..., min_length=1, max_length=100)
    barcode: Optional[str] = Field(None, min_length=1, max_length=100)
    category: str = Field(..., min_length=1, max_length=100)
    quantity: int = Field(0, ge=0)
    unit: str = Field(..., min_length=1, max_length=50)
    unit_cost: float = Field(0.0, ge=0)
    reorder_level: int = Field(10, ge=0)
    expiry_date: Optional[date] = None
    warehouse_id: Optional[int] = Field(None, gt=0)
    vendor_id: Optional[int] = Field(None, gt=0)
    department_id: Optional[int] = Field(None, gt=0)
    description: Optional[str] = None
    status: Optional[str] = Field("Active", description="Status (Active or Inactive)")

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        import re
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("Item name cannot be empty or only spaces")
        if stripped.isdigit():
            raise ValueError("Item name must not be numeric-only")
        if not re.match(r"^[a-zA-Z0-9\s\-\(\)]+$", stripped):
            raise ValueError("Item name contains invalid characters")
        return stripped

    @field_validator("category", "unit")
    @classmethod
    def validate_required_strings(cls, v: str) -> str:
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("cannot be empty or only spaces")
        return stripped

    @field_validator("sku")
    @classmethod
    def validate_sku(cls, v: str) -> str:
        import re
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("SKU cannot be empty or only spaces")
        if len(v) != len(stripped):
            raise ValueError("SKU cannot contain leading or trailing spaces")
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9]*-[a-zA-Z0-9]*[0-9][a-zA-Z0-9]*$", stripped):
            raise ValueError("SKU must start with a letter and contain a hyphen separating alphanumeric prefix and numeric suffix")
        if len(stripped) > 100:
            raise ValueError("SKU length cannot exceed 100 characters")
        return stripped

    @field_validator("description")
    @classmethod
    def validate_optional_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return v.strip()
        return v

    @field_validator("barcode")
    @classmethod
    def validate_barcode(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            stripped = v.strip()
            if stripped != "":
                if not stripped.isdigit():
                    raise ValueError("Barcode must contain only numeric characters")
                if len(stripped) != 13:
                    raise ValueError("Barcode must be exactly 13 digits")
                return stripped
        return v


class InventoryItemUpdate(BaseSchema):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    barcode: Optional[str] = Field(None, min_length=1, max_length=100)
    category: Optional[str] = Field(None, min_length=1, max_length=100)
    quantity: Optional[int] = Field(None, ge=0)
    unit: Optional[str] = Field(None, min_length=1, max_length=50)
    unit_cost: Optional[float] = Field(None, ge=0)
    reorder_level: Optional[int] = Field(None, ge=0)
    expiry_date: Optional[date] = None
    warehouse_id: Optional[int] = Field(None, gt=0)
    vendor_id: Optional[int] = Field(None, gt=0)
    department_id: Optional[int] = Field(None, gt=0)
    description: Optional[str] = None
    status: Optional[str] = Field(None, description="Status (Active or Inactive)")
    is_active: Optional[bool] = None

    @field_validator("name", "category", "unit")
    @classmethod
    def validate_required_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("cannot be empty or only spaces")
            return stripped
        return v

    @field_validator("barcode")
    @classmethod
    def validate_barcode(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            stripped = v.strip()
            if stripped != "":
                if not stripped.isdigit():
                    raise ValueError("Barcode must contain only numeric characters")
                if len(stripped) != 13:
                    raise ValueError("Barcode must be exactly 13 digits")
                return stripped
        return v

    @field_validator("description")
    @classmethod
    def validate_optional_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return v.strip()
        return v


class InventoryItemResponse(BaseSchema):
    id: int
    name: str
    sku: str
    barcode: Optional[str]
    category: str
    quantity: int
    unit: str
    unit_cost: float
    reorder_level: int
    expiry_date: Optional[date]
    warehouse_id: Optional[int]
    vendor_id: Optional[int]
    department_id: Optional[int]
    description: Optional[str] = None
    is_active: bool
    status: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def populate_status(self) -> "InventoryItemResponse":
        if self.status is None:
            self.status = "Active" if self.is_active else "Inactive"
        return self


class StockTransactionCreate(BaseSchema):
    item_id: int = Field(..., gt=0)
    warehouse_id: Optional[int] = Field(None, gt=0)
    batch_id: Optional[int] = Field(None, gt=0)
    transaction_type: Optional[str] = None
    type: Optional[str] = None
    quantity: int = Field(..., ge=1)
    unit_cost: float = Field(0.0, ge=0)
    reference_type: Optional[str] = None
    reference_id: Optional[int] = Field(None, gt=0)
    notes: Optional[str] = None
    target_warehouse_id: Optional[int] = Field(None, gt=0)
    batch_id: Optional[int] = Field(None, gt=0)

    @model_validator(mode="before")
    @classmethod
    def handle_type_aliases(cls, values: Any) -> Any:
        if isinstance(values, dict):
            t_val = values.get("transaction_type") or values.get("type")
            if t_val is not None:
                values["transaction_type"] = t_val
                values["type"] = t_val
        return values

    @field_validator("transaction_type", "type")
    @classmethod
    def validate_transaction_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            v_lower = str(v).strip().lower()
            allowed = {"inward", "outward", "transfer", "adjustment", "return", "consumption"}
            if v_lower not in allowed:
                raise ValueError(f"transaction_type must be one of {allowed}")
            return v_lower
        return v

    @field_validator("reference_type")
    @classmethod
    def validate_reference_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            import re
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("Reference type cannot be empty or only spaces")
            if re.match(r"^[0-9\s]+$", stripped):
                raise ValueError("Reference type must not be numeric-only")
            if not re.match(r"^[a-zA-Z0-9\s\-\_]+$", stripped):
                raise ValueError("Reference type contains invalid characters")
            return stripped
        return v

    @field_validator("notes")
    @classmethod
    def strip_optional_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return v.strip()
        return v


class StockTransactionResponse(BaseSchema):
    id: int
    transaction_number: str
    item_id: int
    warehouse_id: Optional[int] = None
    transaction_type: str
    type: Optional[str] = None
    quantity: int
    unit_cost: float
    total_value: Optional[float] = None
    reference_type: Optional[str] = None
    reference_id: Optional[int] = None
    notes: Optional[str] = None
    transaction_date: datetime
    created_at: datetime
    item_name: Optional[str] = None
    warehouse_name: Optional[str] = None

    @model_validator(mode="after")
    def populate_extra_fields(self) -> "StockTransactionResponse":
        if not self.type and self.transaction_type:
            self.type = self.transaction_type
        if self.total_value is None and self.quantity is not None and self.unit_cost is not None:
            self.total_value = round(abs(self.quantity) * self.unit_cost, 2)
        return self


class StockTransactionUpdate(BaseSchema):
    item_id: Optional[int] = Field(None, gt=0)
    warehouse_id: Optional[int] = Field(None, gt=0)
    transaction_type: Optional[str] = None
    type: Optional[str] = None
    quantity: Optional[int] = Field(None, ge=1)
    unit_cost: Optional[float] = Field(None, ge=0)
    reference_type: Optional[str] = None
    reference_id: Optional[int] = Field(None, gt=0)
    notes: Optional[str] = None

    @model_validator(mode="before")
    @classmethod
    def handle_type_aliases(cls, values: Any) -> Any:
        if isinstance(values, dict):
            t_val = values.get("transaction_type") or values.get("type")
            if t_val is not None:
                values["transaction_type"] = t_val
                values["type"] = t_val
        return values

    @field_validator("transaction_type", "type")
    @classmethod
    def validate_transaction_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            v_lower = str(v).strip().lower()
            allowed = {"inward", "outward", "transfer", "adjustment", "return", "consumption"}
            if v_lower not in allowed:
                raise ValueError(f"transaction_type must be one of {allowed}")
            return v_lower
        return v

    @field_validator("reference_type")
    @classmethod
    def validate_reference_type(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            import re
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("Reference type cannot be empty or only spaces")
            if re.match(r"^[0-9\s]+$", stripped):
                raise ValueError("Reference type must not be numeric-only")
            if not re.match(r"^[a-zA-Z0-9\s\-\_]+$", stripped):
                raise ValueError("Reference type contains invalid characters")
            return stripped
        return v

    @field_validator("notes")
    @classmethod
    def strip_optional_strings(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            return v.strip()
        return v


# --- Vendor Schemas (Moved to central vendor_schema) ---


class WarehouseCreate(BaseSchema):
    name: str = Field(..., min_length=1, max_length=255)
    code: str = Field(..., min_length=1, max_length=50)
    location: Optional[str] = Field(None, min_length=1, max_length=255)
    capacity: Optional[int] = Field(None, ge=0)

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: str) -> str:
        import re
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("Warehouse name cannot be empty or only spaces")
        if re.match(r"^[0-9\s]+$", stripped):
            raise ValueError("Warehouse name must not be numeric-only")
        if not re.match(r"^[a-zA-Z0-9\s\-\&\(\)]+$", stripped):
            raise ValueError("Warehouse name contains invalid characters")
        return stripped

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped or stripped.lower() == "null" or stripped.lower() == "string":
            raise ValueError("Warehouse code cannot be blank, 'null', or 'string'")
        import re
        if not re.match(r"^[a-zA-Z0-9\-_]+$", stripped):
            raise ValueError("Warehouse code must contain only letters, numbers, hyphens, and underscores")
        return stripped

    @field_validator("location")
    @classmethod
    def validate_location(cls, v: Optional[str]) -> str:
        import re
        if v is None:
            raise ValueError("Location cannot be empty")
        stripped = v.strip()
        if len(stripped) < 1:
            raise ValueError("Location cannot be empty or only spaces")
        if re.match(r"^[0-9\s]+$", stripped):
            raise ValueError("Location must not be numeric-only")
        if not re.match(r"^[a-zA-Z0-9\s\,\-\/\(\)]+$", stripped):
            raise ValueError("Location contains invalid characters")
        return stripped


class WarehouseUpdate(BaseSchema):
    name: Optional[str] = Field(None, min_length=1, max_length=255)
    code: Optional[str] = Field(None, min_length=1, max_length=50)
    location: Optional[str] = Field(None, min_length=1, max_length=255)
    capacity: Optional[int] = Field(None, ge=0)
    is_active: Optional[bool] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            import re
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("Warehouse name cannot be empty or only spaces")
            if re.match(r"^[0-9\s]+$", stripped):
                raise ValueError("Warehouse name must not be numeric-only")
            if not re.match(r"^[a-zA-Z0-9\s\-\&\(\)]+$", stripped):
                raise ValueError("Warehouse name contains invalid characters")
            return stripped
        return v

    @field_validator("location")
    @classmethod
    def validate_location(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            import re
            stripped = v.strip()
            if len(stripped) < 1:
                raise ValueError("Location cannot be empty or only spaces")
            if re.match(r"^[0-9\s]+$", stripped):
                raise ValueError("Location must not be numeric-only")
            if not re.match(r"^[a-zA-Z0-9\s\,\-\/\(\)]+$", stripped):
                raise ValueError("Location contains invalid characters")
            return stripped
        return v

    @field_validator("code")
    @classmethod
    def validate_code(cls, v: Optional[str]) -> Optional[str]:
        if v is not None:
            stripped = v.strip()
            if not stripped or stripped.lower() == "null" or stripped.lower() == "string":
                raise ValueError("Warehouse code cannot be blank, 'null', or 'string'")
            import re
            if not re.match(r"^[a-zA-Z0-9\-_]+$", stripped):
                raise ValueError("Warehouse code must contain only letters, numbers, hyphens, and underscores")
            return stripped
        return v


class WarehouseResponse(BaseSchema):
    id: int
    name: str
    code: str
    location: Optional[str]
    capacity: Optional[int]
    is_active: bool
    created_at: datetime

    @field_validator("created_at", mode="after")
    @classmethod
    def convert_created_at_to_ist(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            v = v.replace(tzinfo=timezone.utc)
        ist_tz = timezone(timedelta(hours=5, minutes=30))
        return v.astimezone(ist_tz)


class ReorderAlertResponse(BaseSchema):
    id: int
    item_id: int
    item_name: str
    sku: str
    current_quantity: int
    reorder_level: int
    status: str
    created_at: datetime


class ConsumptionReport(BaseSchema):
    period: str
    item_id: int
    item_name: str
    sku: str
    total_consumed: int
    total_value: float


class InventoryDashboardResponse(BaseSchema):
    stock_alerts: int
    active_warehouse_units: int
    inactive_warehouse_units: int
    total_warehouses: int = 0
    total_vendors: int
    total_items: int
    registered_items: int = 0
    total_quantity: int
    low_stock_count: int
    expired_count: int
    total_value: float


class StockSummary(BaseSchema):
    total_items: int = 0
    total_quantity: int = 0
    low_stock_count: int = 0
    expired_count: int = 0
    total_value: float = 0.0
    stock_alerts: int = 0
    active_warehouse_units: int = 0
    inactive_warehouse_units: int = 0
    total_warehouses: int = 0
    total_vendors: int = 0


class InventorySummaryResponse(BaseSchema):
    stock_on_hand: int = 0
    inward_restocks: int = 0
    outward_issued: int = 0
    reorder_alerts: int = 0
    expired_items: int = 0


class InventoryPaginatedWithSummaryResponse(BaseSchema):
    items: List[InventoryItemResponse] = []
    total: int
    page: int
    size: int
    pages: int
    summary: InventorySummaryResponse




