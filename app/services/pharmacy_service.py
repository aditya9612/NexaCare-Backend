from datetime import date, datetime, time, timedelta
from io import BytesIO
import math
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession


from app.core.constants import PharmacyPaymentStatus, PharmacyStatus, PurchaseStatus
from app.core.exceptions import BadRequestException, ConflictException, ForbiddenException, NotFoundException
from app.models.inventory_model import Warehouse, WarehouseStock
from app.models.pharmacy_model import (
    Medicine,
    MedicineBatch,
    PharmacyInvoice,
    PharmacyInvoiceItem,
    PharmacyReturn,
    PharmacyReturnItem,
    Prescription,
    PrescriptionItem,
    Purchase,
    PurchaseItem,
    Supplier,
)
from app.models.user_model import User
from app.services.stock_movement_service import StockMovementService
from app.utils.helpers import generate_code, get_today_ist, utc_now
from app.services.stock_movement_service import StockMovementService
from app.repositories.audit_repository import AuditRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.pharmacy_repository import (
    MedicineBatchRepository,
    MedicineRepository,
    PharmacyDashboardRepository,
    PharmacyInvoiceRepository,
    PharmacyReturnRepository,
    PrescriptionRepository,
    PurchaseRepository,
    SupplierRepository,
)
from app.schemas.pharmacy_schema import (
    ExpiryAlert,
    InventoryHealthProgress,
    InventoryStatusMix,
    LowStockAlert,
    LowStockItemAlert,
    MedicineCreate,
    MedicineResponse,
    MedicineUpdate,
    PharmacyDashboardResponse,
    PharmacyInventoryOverviewResponse,
    PharmacyInvoiceCreate,
    PharmacyInvoiceItemCreate,
    PharmacyInvoiceItemResponse,
    PharmacyInvoiceResponse,
    PharmacyInvoiceUpdate,
    PharmacyReturnCreate,
    PharmacyReturnItemResponse,
    PharmacyReturnResponse,
    PharmacySalesTrendPoint,
    PrescriptionCreate,
    PrescriptionDispenseRequest,
    PrescriptionItemResponse,
    PrescriptionListResponse,
    PrescriptionResponse,
    PrescriptionStatusUpdate,
    PrescriptionUpdate,
    PurchaseCreate,
    PurchaseItemResponse,
    PurchaseListResponse,
    PurchaseResponse,
    PurchaseSummary,
    SalesReport,
    SupplierCreate,
    SupplierResponse,
    SupplierUpdate,
    DailySalesTrendItem,
    MonthlySalesTrendItem,
    MedicineCategoryAnalysisItem,
    InventoryStatusDistribution,
    YearlyRevenueTrendItem,
    PharmacyAnalyticsTrendsResponse,
)
from app.utils.helpers import (
    calculate_gst_amount,
    generate_medicine_sku,
    generate_pharmacy_invoice_number,
    generate_prescription_number,
    generate_purchase_number,
    format_datetime_ist_12h,
    utc_now,
)
from app.core.dependencies import resolve_tenant_id
from app.utils.pagination import build_paginated_result


class PharmacyService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.medicine_repo = MedicineRepository(db)
        self.batch_repo = MedicineBatchRepository(db)
        self.prescription_repo = PrescriptionRepository(db)
        self.invoice_repo = PharmacyInvoiceRepository(db)
        self.return_repo = PharmacyReturnRepository(db)
        self.supplier_repo = SupplierRepository(db)
        self.purchase_repo = PurchaseRepository(db)
        self.dashboard_repo = PharmacyDashboardRepository(db)
        self.audit_repo = AuditRepository(db)
        self.patient_repo = PatientRepository(db)

    async def _resolve_hospital_id(self, current_user: Any | None = None, user_id: int | None = None, hospital_id: int | None = None) -> int | None:
        if hospital_id is not None:
            return hospital_id
        if current_user:
            hid = resolve_tenant_id(current_user)
            if hid is not None:
                return hid
        if user_id:
            user = await self.db.scalar(select(User).where(User.id == user_id))
            if user:
                return resolve_tenant_id(user)
        return None

    async def _notify_pharmacists_safe(
        self,
        hospital_id: int | None,
        title: str,
        message: str,
        notification_type: str,
        reference_type: str,
        reference_id: int | None = None,
        priority: str = "NORMAL",
    ) -> None:
        """Dispatch a pharmacist notification defensively without failing business operations."""
        try:
            from app.services.notification_service import NotificationService

            await NotificationService(self.db).notify_pharmacists(
                hospital_id=hospital_id,
                title=title,
                message=message,
                notification_type=notification_type,
                reference_type=reference_type,
                reference_id=reference_id,
                priority=priority,
            )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to dispatch pharmacist notification (%s): %s",
                notification_type,
                notif_exc,
            )

    async def _notify_medicine_stock_and_expiry_alerts(
        self,
        medicine: Medicine,
        hospital_id: int | None,
        check_stock: bool = True,
        check_expiry: bool = True,
    ) -> None:
        """Send immediate low-stock and expiry alerts for a medicine when thresholds are breached."""
        target_hid = hospital_id or getattr(medicine, "hospital_id", None)
        if check_stock:
            curr_stock = medicine.stock_quantity if medicine.stock_quantity is not None else 0
            reorder_lvl = medicine.reorder_level if medicine.reorder_level is not None else 10
            if curr_stock <= reorder_lvl:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Medicine Stock Alert: Low Stock",
                    message=(
                        f"Medicine '{medicine.name}' is running low on stock. "
                        f"Current stock: {curr_stock} (Reorder level: {reorder_lvl})."
                    ),
                    notification_type="MEDICINE_SHORTAGE",
                    reference_type="MEDICINE",
                    reference_id=medicine.id,
                    priority="HIGH",
                )

        if check_expiry and getattr(medicine, "expiry_date", None):
            exp_date = medicine.expiry_date
            if isinstance(exp_date, datetime):
                exp_date = exp_date.date()
            today = get_today_ist()
            days_left = (exp_date - today).days
            batch_label = medicine.batch_number or "N/A"
            if days_left < 0:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Medicine Expired Alert",
                    message=f"Medicine '{medicine.name}' (Batch: {batch_label}) expired on {exp_date}.",
                    notification_type="MEDICINE_EXPIRY_ALERT",
                    reference_type="MEDICINE",
                    reference_id=medicine.id,
                    priority="HIGH",
                )
            elif days_left <= 30:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Medicine Expiring Soon",
                    message=(
                        f"Medicine '{medicine.name}' (Batch: {batch_label}) "
                        f"expires in {days_left} day(s) on {exp_date}."
                    ),
                    notification_type="MEDICINE_EXPIRY_ALERT",
                    reference_type="MEDICINE",
                    reference_id=medicine.id,
                    priority="HIGH",
                )

    def get_date_range(
        self,
        time_filter: str,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> tuple[Optional[datetime], Optional[datetime]]:
        today_date = get_today_ist()

        if start_date or end_date or (time_filter or "").lower() == "custom":
            s_date = start_date or (end_date - timedelta(days=7) if end_date else today_date - timedelta(days=7))
            e_date = end_date or today_date
            if s_date > e_date:
                s_date, e_date = e_date, s_date
            start = datetime.combine(s_date, time.min)
            end = datetime.combine(e_date, time.max)
            return start, end

        tf = (time_filter or "").lower()
        if tf == "today":
            start = datetime.combine(today_date, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("7_days", "last_7_days", "week", "this_week"):
            start_date_val = today_date - timedelta(days=7)
            start = datetime.combine(start_date_val, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("30_days", "last_30_days"):
            start_date_val = today_date - timedelta(days=30)
            start = datetime.combine(start_date_val, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("month", "month_to_date", "this_month"):
            start = datetime.combine(today_date.replace(day=1), time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("3_month", "3_months", "90_days"):
            start_date_val = today_date - timedelta(days=90)
            start = datetime.combine(start_date_val, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("6_month", "6_months", "180_days"):
            start_date_val = today_date - timedelta(days=180)
            start = datetime.combine(start_date_val, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("1_year", "year", "12_months", "365_days"):
            start_date_val = today_date - timedelta(days=365)
            start = datetime.combine(start_date_val, time.min)
            end = datetime.combine(today_date, time.max)
            return start, end
        elif tf in ("overall", "all", "all_time"):
            return None, None
        else:
            return None, None

    # Duplicate get_dashboard_summary method removed to avoid method overriding



    # --- Medicines ---
    async def create_medicine(self, data: MedicineCreate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> MedicineResponse:
        from app.models.inventory_model import InventoryItem
        from app.core.dependencies import validate_tenant_body_match
        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for medicine creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id

        if data.barcode:
            existing = await self.medicine_repo.get_by_barcode(data.barcode, hospital_id=hospital_id)
            if existing:
                raise ConflictException("Medicine with this barcode already exists")

        from sqlalchemy import select, func

        target_name = data.name.lower()
        target_manufacturer = data.manufacturer.lower() if data.manufacturer else ""
        target_batch = data.batch_number.lower() if data.batch_number else ""

        dup_query = select(Medicine).where(
            func.lower(Medicine.name) == target_name,
            func.coalesce(func.lower(Medicine.manufacturer), "") == target_manufacturer,
            func.coalesce(func.lower(Medicine.batch_number), "") == target_batch,
            Medicine.is_deleted.is_(False)
        )
        if hospital_id is not None:
            dup_query = dup_query.where(Medicine.hospital_id == hospital_id)
        existing_dup = await self.db.scalar(dup_query)
        if existing_dup:
            raise ConflictException("Medicine with this name, manufacturer, and batch number already exists")

        sku = generate_medicine_sku()
        med_dict = data.model_dump()
        med_dict.pop("hospital_id", None)
        purchase_cost = med_dict.pop("purchase_cost", None)
        avg_cost = None
        if purchase_cost is not None and (data.stock_quantity or 0) > 0:
            avg_cost = float(purchase_cost)

        inv_item = InventoryItem(
            name=data.name,
            sku=sku,
            barcode=data.barcode,
            category=data.category,
            quantity=data.stock_quantity if data.stock_quantity is not None else 0,
            unit=data.unit,
            unit_cost=avg_cost if avg_cost is not None else data.unit_price,
            reorder_level=data.reorder_level if data.reorder_level is not None else 10,
            expiry_date=data.expiry_date,
            hospital_id=hospital_id,
        )
        self.db.add(inv_item)
        await self.db.flush()

        medicine = Medicine(
            sku=sku,
            inventory_item_id=inv_item.id,
            hospital_id=hospital_id,
            average_unit_cost=avg_cost,
            **med_dict
        )
        medicine = await self.medicine_repo.create(medicine)

        if hospital_id is not None and (medicine.stock_quantity or 0) > 0:
            wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
            warehouse_id = wh_res.scalar()
            if not warehouse_id:
                wh = Warehouse(
                    name="Pharmacy Warehouse",
                    code="PHARMACY",
                    hospital_id=hospital_id,
                    is_active=True,
                )
                self.db.add(wh)
                await self.db.flush()
                warehouse_id = wh.id
            ws = WarehouseStock(
                warehouse_id=warehouse_id,
                inventory_item_id=inv_item.id,
                quantity=medicine.stock_quantity,
            )
            self.db.add(ws)
            if inv_item.warehouse_id is None:
                inv_item.warehouse_id = warehouse_id
            await self.db.flush()

        await self.audit_repo.create("create", "pharmacy", user_id=user_id, resource_id=str(medicine.id))

        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_pharmacists(
                hospital_id=hospital_id or getattr(medicine, "hospital_id", None),
                title="New Inventory Item Added",
                message=f"New medicine '{medicine.name}' (Batch: {medicine.batch_number or 'N/A'}, Qty: {medicine.stock_quantity or 0}) added to inventory.",
                notification_type="INVENTORY_ITEM_ADDED",
                reference_type="MEDICINE",
                reference_id=medicine.id,
                priority="NORMAL",
            )
        except Exception as notif_err:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch new inventory notification to pharmacists: %s", notif_err)

        await self._notify_medicine_stock_and_expiry_alerts(
            medicine,
            hospital_id or getattr(medicine, "hospital_id", None),
            check_stock=True,
            check_expiry=True,
        )

        return MedicineResponse.model_validate(medicine)

    async def list_medicines(
        self, page: int = 1, size: int = 20, sort_by: str = "created_at",
        sort_order: str = "desc", category: str | None = None,
        current_user: Any | None = None,
    ):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.medicine_repo.list_all(
            skip=skip, limit=size, sort_by=sort_by,
            sort_order=sort_order, category=category, hospital_id=hospital_id
        )
        total = await self.medicine_repo.count_all(category=category, hospital_id=hospital_id)
        return build_paginated_result([MedicineResponse.model_validate(m) for m in items], total, page, size)

    async def search_medicines(self, q: str, page: int = 1, size: int = 20, current_user: Any | None = None):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.medicine_repo.search(q, skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.medicine_repo.count_search(q, hospital_id=hospital_id)
        return build_paginated_result([MedicineResponse.model_validate(m) for m in items], total, page, size)

    async def get_medicine(self, medicine_id: int, current_user: Any | None = None) -> MedicineResponse:
        hospital_id = resolve_tenant_id(current_user)
        medicine = await self.medicine_repo.get_by_id(medicine_id, hospital_id=hospital_id)
        if not medicine:
            raise NotFoundException("Medicine not found")
        return MedicineResponse.model_validate(medicine)

    async def update_medicine(self, medicine_id: int, data: MedicineUpdate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> MedicineResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for medicine update.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        medicine = await self.medicine_repo.get_by_id(medicine_id, hospital_id=target_hospital_id)
        if not medicine:
            raise NotFoundException("Medicine not found")

        update_data = data.model_dump(exclude_unset=True)
        for key, value in update_data.items():
            setattr(medicine, key, value)

        # Synchronize denormalized fields to InventoryItem if it exists
        if medicine.inventory_item_id:
            from app.repositories.inventory_repository import InventoryRepository
            inv_repo = InventoryRepository(self.db)
            inv_item = await inv_repo.get_by_id(medicine.inventory_item_id)
            if inv_item and (inv_item.hospital_id is None or inv_item.hospital_id == medicine.hospital_id):
                if inv_item.hospital_id is None and medicine.hospital_id is not None:
                    inv_item.hospital_id = medicine.hospital_id
                if "name" in update_data: inv_item.name = update_data["name"]
                if "category" in update_data: inv_item.category = update_data["category"]
                if "unit" in update_data: inv_item.unit = update_data["unit"]
                if "unit_price" in update_data: inv_item.unit_cost = update_data["unit_price"]
                if "reorder_level" in update_data: inv_item.reorder_level = update_data["reorder_level"]
                if "expiry_date" in update_data: inv_item.expiry_date = update_data["expiry_date"]
                if "barcode" in update_data: inv_item.barcode = update_data["barcode"]

        medicine = await self.medicine_repo.update(medicine)
        await self.audit_repo.create("update", "pharmacy", user_id=user_id, resource_id=str(medicine.id))

        check_stock = "stock_quantity" in update_data or "reorder_level" in update_data
        check_expiry = "expiry_date" in update_data
        if check_stock or check_expiry:
            await self._notify_medicine_stock_and_expiry_alerts(
                medicine,
                target_hospital_id or getattr(medicine, "hospital_id", None),
                check_stock=check_stock,
                check_expiry=check_expiry,
            )

        return MedicineResponse.model_validate(medicine)

    async def delete_medicine(self, medicine_id: int, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for medicine deletion.")
        medicine = await self.medicine_repo.get_by_id(medicine_id, hospital_id=target_hospital_id)
        if not medicine:
            raise NotFoundException("Medicine not found")
        await self.medicine_repo.soft_delete(medicine)
        if medicine.inventory_item_id:
            from app.models.inventory_model import InventoryItem
            inv_item = await self.db.scalar(select(InventoryItem).where(InventoryItem.id == medicine.inventory_item_id))
            if inv_item and (inv_item.hospital_id is None or inv_item.hospital_id == medicine.hospital_id):
                inv_item.is_deleted = True
                inv_item.deleted_at = utc_now()
        await self.audit_repo.create("delete", "pharmacy", user_id=user_id, resource_id=str(medicine.id))

        await self._notify_pharmacists_safe(
            hospital_id=target_hospital_id or getattr(medicine, "hospital_id", None),
            title="Medicine Removed",
            message=f"Medicine '{medicine.name}' (Batch: {medicine.batch_number or 'N/A'}) has been removed from pharmacy.",
            notification_type="MEDICINE_REMOVED",
            reference_type="MEDICINE",
            reference_id=medicine.id,
            priority="NORMAL",
        )

    async def get_low_stock(self, current_user: Any | None = None) -> tuple[list[LowStockAlert], int]:
        hospital_id = resolve_tenant_id(current_user)
        medicines, total_count = await self.medicine_repo.get_low_stock(hospital_id=hospital_id)
        alerts = [
            LowStockAlert(
                medicine_id=m.id, name=m.name, sku=m.sku,
                stock_quantity=m.stock_quantity, reorder_level=m.reorder_level,
            )
            for m in medicines
        ]
        return alerts, total_count

    async def get_expiry_alerts(self, days: int = 30, current_user: Any | None = None) -> tuple[list[ExpiryAlert], int]:
        from app.utils.helpers import get_today_ist
        hospital_id = resolve_tenant_id(current_user)
        today = get_today_ist()
        medicines, total_count = await self.medicine_repo.get_expiry_alerts(reference_date=today, days=days, hospital_id=hospital_id)
        alerts = [
            ExpiryAlert(
                medicine_id=m.id, name=m.name, sku=m.sku,
                expiry_date=m.expiry_date,
                stock_quantity=m.stock_quantity,
                days_until_expiry=(m.expiry_date - today).days if m.expiry_date else 0,
            )
            for m in medicines
        ]
        return alerts, total_count

    # --- Prescriptions ---

    async def create_prescription(self, data: PrescriptionCreate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> PrescriptionResponse:
        if not data.appointment_id:
            raise BadRequestException("Appointment ID is required to create prescription")
        if not data.items:
            raise BadRequestException("Prescription must contain at least one medicine item")

        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for prescription creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id

        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.doctor_model import Doctor
        from app.models.patient_model import Patient
        from app.models.appointment_model import Appointment

        # 1. Verify Doctor exists and belongs to active tenant
        doctor_stmt = select(Doctor).where(Doctor.id == data.doctor_id, Doctor.is_deleted.is_(False))
        if hospital_id is not None:
            doctor_stmt = doctor_stmt.where(Doctor.hospital_id == hospital_id)
        doctor_exists = await self.db.scalar(doctor_stmt)
        if not doctor_exists:
            raise NotFoundException("Doctor not found")

        # 2. Verify Patient exists and belongs to active tenant
        patient_stmt = select(Patient).where(Patient.id == data.patient_id, Patient.is_deleted.is_(False))
        if hospital_id is not None:
            patient_stmt = patient_stmt.where(Patient.hospital_id == hospital_id)
        patient_exists = await self.db.scalar(patient_stmt)
        if not patient_exists:
            raise NotFoundException("Patient not found")
        from app.core.guards.provisional_patient_guard import verify_patient_not_provisional
        verify_patient_not_provisional(patient_exists)

        # 3. Verify Appointment exists and belongs to active tenant
        appointment_stmt = select(Appointment).where(Appointment.id == data.appointment_id)
        if hospital_id is not None:
            appointment_stmt = appointment_stmt.where(Appointment.hospital_id == hospital_id)
        appointment_result = await self.db.execute(appointment_stmt)
        appointment = appointment_result.scalar_one_or_none()
        if not appointment:
            raise NotFoundException("Appointment not found")

        if appointment.patient_id != data.patient_id:
            raise BadRequestException("Patient ID does not match the appointment")
        if appointment.doctor_id != data.doctor_id:
            raise BadRequestException("Doctor ID does not match the appointment")
        if doctor_exists.hospital_id and patient_exists.hospital_id and doctor_exists.hospital_id != patient_exists.hospital_id:
            raise BadRequestException("Doctor and Patient belong to different hospitals")

        # 3b. Verify appointment date is not in the future
        from datetime import date
        if appointment.appointment_date is not None and appointment.appointment_date > date.today():
            raise BadRequestException("Cannot create prescription for future date appointments")

        # 3c. Verify appointment status
        appointment_status = (appointment.appointment_status or "").strip().lower()
        admission_status = (appointment.admission_status or "").strip().lower()
        appointment_type = (appointment.appointment_type or "").strip().upper()

        if (
            appointment_status not in ["confirmed", "completed", "admitted", "checked-in", "checked in", "in_consultation"]
            and admission_status not in ["admitted", "admit recommended", "admit_recommended"]
        ):
            raise BadRequestException("Prescription can only be created for active, confirmed, or checked-in appointments.")

        # 4. Verify all medicines exist, check expiry, check available stock, and perform FEFO batch selection
        prescription_items: list[PrescriptionItem] = []
        for item_data in data.items:
            medicine = await self.medicine_repo.get_by_id_for_update(item_data.medicine_id, hospital_id=hospital_id)
            if not medicine:
                raise NotFoundException(f"Medicine {item_data.medicine_id} not found")

            # Expiry Check
            if medicine.expiry_date and medicine.expiry_date < date.today():
                raise BadRequestException(f"Medicine '{medicine.name}' has expired on {medicine.expiry_date}")

            # Available Stock Check (Available = Stock - Reserved)
            avail_stock = max(0, (medicine.stock_quantity or 0) - (medicine.reserved_quantity or 0))
            if item_data.quantity > avail_stock:
                raise BadRequestException(
                    f"Insufficient available stock for medicine '{medicine.name}'. Available: {avail_stock}, Requested: {item_data.quantity}"
                )

            # FEFO Batch Selection
            batch_num = item_data.batch_number or medicine.batch_number
            available_batches = await self.batch_repo.get_available_batches_fefo(medicine.id)
            if available_batches:
                earliest_batch = available_batches[0]
                batch_num = earliest_batch.batch_number
                await self.batch_repo.update_batch_reserved_stock(earliest_batch.id, item_data.quantity)

            # Reserve stock on medicine (Physical stock_quantity remains unchanged!)
            await self.medicine_repo.update_reserved_stock(medicine.id, item_data.quantity)

            prescription_items.append(
                PrescriptionItem(
                    medicine_id=item_data.medicine_id,
                    batch_number=batch_num,
                    dosage=item_data.dosage,
                    frequency=item_data.frequency,
                    duration_days=item_data.duration_days,
                    quantity=item_data.quantity,
                    dispensed_quantity=0,
                    instructions=item_data.instructions,
                    meal_timing=item_data.meal_timing,
                    time_of_day=item_data.time_of_day,
                )
            )

        prescription = Prescription(
            patient_id=data.patient_id,
            doctor_id=data.doctor_id,
            appointment_id=data.appointment_id,
            hospital_id=hospital_id,
            prescription_number=generate_prescription_number(),
            instructions=data.instructions,
            start_date=data.start_date or date.today(),
            status="pending",
        )
        prescription = await self.prescription_repo.create(prescription, prescription_items)
        prescription = await self.prescription_repo.get_by_id(prescription.id, hospital_id=hospital_id)
        await self.audit_repo.create(
            "create",
            "pharmacy_prescription",
            user_id=user_id,
            resource_id=str(prescription.id)
        )

        try:
            from app.services.notification_service import NotificationService
            import logging
            notif_service = NotificationService(self.db)
            if patient_exists and patient_exists.user_id:
                await notif_service.dispatch_notification(
                    user_id=patient_exists.user_id,
                    title="Prescription Issued",
                    message=f"Your prescription {prescription.prescription_number} has been issued and is ready for review.",
                    notification_type="PRESCRIPTION_ISSUED",
                    reference_type="PRESCRIPTION",
                    reference_id=prescription.id,
                    priority="NORMAL",
                    email=patient_exists.email,
                    phone=patient_exists.phone,
                )

            patient_name = f"{patient_exists.first_name} {patient_exists.last_name}".strip() if patient_exists else "Patient"
            await notif_service.notify_pharmacists(
                hospital_id=hospital_id or getattr(prescription, "hospital_id", None),
                title="New Prescription Issued",
                message=f"New prescription #{prescription.prescription_number} issued for patient {patient_name}. Ready for dispensing.",
                notification_type="PHARMACY_NEW_PRESCRIPTION",
                reference_type="PRESCRIPTION",
                reference_id=prescription.id,
                priority="NORMAL",
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch prescription issued notification: %s", exc)

        return self._prescription_response(prescription)

    async def list_prescriptions(
        self,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        prescription_status: str | None = None,
        search: str | None = None,
        doctor_id: int | None = None,
        patient_id: int | None = None,
        appointment_id: int | None = None,
        department_id: int | None = None,
        assigned_patient_ids: Optional[list[int]] = None,
        start_date: date | None = None,
        end_date: date | None = None,
        current_user: Any | None = None,
    ):
        hospital_id = resolve_tenant_id(current_user)

        if prescription_status is not None and prescription_status.strip():
            clean_status = prescription_status.strip().lower()
            if clean_status not in ("active", "completed"):
                raise BadRequestException("Invalid prescription_status. Must be 'active' or 'completed'")
            prescription_status = clean_status
        else:
            prescription_status = None

        search = search.strip() if search and search.strip() else None

        # Validate doctor_id against tenant hospital
        if doctor_id is not None:
            from app.repositories.doctor_repository import DoctorRepository
            doctor = await DoctorRepository(self.db).get_by_id(doctor_id, hospital_id=hospital_id)
            if not doctor:
                raise NotFoundException("Doctor not found")

        if assigned_patient_ids == []:
            return PrescriptionListResponse(
                items=[],
                total=0,
                page=page,
                size=size,
                pages=0,
                total_prescriptions=0,
                approved=0,
                pending=0,
                completed=0,
            )

        skip = (page - 1) * size
        items = await self.prescription_repo.list_all(
            skip=skip,
            limit=size,
            status=status,
            prescription_status=prescription_status,
            search=search,
            doctor_id=doctor_id,
            patient_id=patient_id,
            appointment_id=appointment_id,
            department_id=department_id,
            assigned_patient_ids=assigned_patient_ids,
            start_date=start_date,
            end_date=end_date,
            hospital_id=hospital_id,
        )
        total = await self.prescription_repo.count_all(
            status=status,
            prescription_status=prescription_status,
            search=search,
            doctor_id=doctor_id,
            patient_id=patient_id,
            appointment_id=appointment_id,
            department_id=department_id,
            assigned_patient_ids=assigned_patient_ids,
            start_date=start_date,
            end_date=end_date,
            hospital_id=hospital_id,
        )
        stats = await self.prescription_repo.get_summary_stats(
            doctor_id=doctor_id,
            patient_id=patient_id,
            appointment_id=appointment_id,
            department_id=department_id,
            assigned_patient_ids=assigned_patient_ids,
            start_date=start_date,
            end_date=end_date,
            hospital_id=hospital_id,
            prescription_status=prescription_status,
            search=search,
        )
        pages = math.ceil(total / size) if size else 0

        return PrescriptionListResponse(
            items=[self._prescription_response(p) for p in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            total_prescriptions=stats.get("total_prescriptions", 0) if isinstance(stats, dict) else getattr(stats, "total_prescriptions", 0),
            approved=stats.get("approved", 0) if isinstance(stats, dict) else getattr(stats, "approved", 0),
            pending=stats.get("pending", 0) if isinstance(stats, dict) else getattr(stats, "pending", 0),
            completed=stats.get("completed", 0) if isinstance(stats, dict) else getattr(stats, "completed", 0),
        )

    async def get_prescription(self, prescription_id: int, doctor_id: int | None = None, current_user: Any | None = None) -> PrescriptionResponse:
        hospital_id = resolve_tenant_id(current_user)
        prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=hospital_id)
        if not prescription:
            raise NotFoundException("Prescription not found")
        if doctor_id is not None and prescription.doctor_id != doctor_id:
            raise ForbiddenException("You do not have permission to access this prescription")
        return self._prescription_response(prescription)

    async def update_prescription(
        self,
        prescription_id: int,
        data: PrescriptionUpdate,
        doctor_id: int,
        user_id: int,
        current_user: User,
        hospital_id: int | None = None,
    ) -> PrescriptionResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=hospital_id)
        if not prescription:
            raise NotFoundException("Prescription not found")
        if prescription.doctor_id != doctor_id:
            raise ForbiddenException("You do not have permission to modify this prescription")

        from app.core.constants import UserRole
        if current_user.role and current_user.role.name == UserRole.DOCTOR:
            if data.status is not None:
                status_clean = data.status.strip().lower()
                if status_clean not in {"pending", "sent_to_pharmacy"}:
                    raise BadRequestException("Doctors can only update prescription status to 'pending' or 'sent_to_pharmacy'.")

        if data.patient_id is not None:
            patient = await self.patient_repo.get_by_id(data.patient_id)
            if not patient:
                raise NotFoundException("Patient not found")
            prescription.patient_id = data.patient_id

        if data.start_date is not None:
            prescription.start_date = data.start_date
        if data.instructions is not None:
            prescription.instructions = data.instructions
        if data.status is not None:
            prescription.status = data.status

        items = None
        if data.items is not None:
            if (prescription.status or "").lower() in ["completed", "dispensed"]:
                raise BadRequestException("Cannot modify items of an already dispensed prescription")
            if (prescription.status or "").lower() == "cancelled":
                raise BadRequestException("Cannot modify items of a cancelled prescription")

            # Release previous active reservations for un-dispensed prescription items
            for old_item in prescription.items or []:
                old_med = await self.medicine_repo.get_by_id_for_update(old_item.medicine_id, hospital_id=hospital_id)
                if old_med:
                    rel_qty = min(old_med.reserved_quantity or 0, old_item.quantity)
                    if rel_qty > 0:
                        await self.medicine_repo.update_reserved_stock(old_med.id, -rel_qty)
                if old_item.batch_number:
                    old_batch = await self.batch_repo.get_by_batch_number(old_item.medicine_id, old_item.batch_number)
                    if old_batch:
                        rel_b = min(old_batch.reserved_quantity or 0, old_item.quantity)
                        if rel_b > 0:
                            await self.batch_repo.update_batch_reserved_stock(old_batch.id, -rel_b)

            # Validate and reserve new items
            new_prescription_items: list[PrescriptionItem] = []
            for item_data in data.items:
                medicine = await self.medicine_repo.get_by_id_for_update(item_data.medicine_id, hospital_id=hospital_id)
                if not medicine:
                    raise NotFoundException(f"Medicine with ID {item_data.medicine_id} not found")
                if medicine.expiry_date and medicine.expiry_date < date.today():
                    raise BadRequestException(f"Medicine '{medicine.name}' has expired on {medicine.expiry_date}")

                avail_stock = max(0, (medicine.stock_quantity or 0) - (medicine.reserved_quantity or 0))
                if item_data.quantity > avail_stock:
                    raise BadRequestException(
                        f"Insufficient available stock for medicine '{medicine.name}'. Available: {avail_stock}, Requested: {item_data.quantity}"
                    )

                batch_num = item_data.batch_number or medicine.batch_number
                available_batches = await self.batch_repo.get_available_batches_fefo(medicine.id)
                if available_batches:
                    earliest_batch = available_batches[0]
                    batch_num = earliest_batch.batch_number
                    await self.batch_repo.update_batch_reserved_stock(earliest_batch.id, item_data.quantity)

                await self.medicine_repo.update_reserved_stock(medicine.id, item_data.quantity)

                new_prescription_items.append(
                    PrescriptionItem(
                        medicine_id=item_data.medicine_id,
                        batch_number=batch_num,
                        dosage=item_data.dosage,
                        frequency=item_data.frequency,
                        duration_days=item_data.duration_days,
                        quantity=item_data.quantity,
                        dispensed_quantity=0,
                        instructions=item_data.instructions,
                        meal_timing=item_data.meal_timing,
                        time_of_day=item_data.time_of_day,
                    )
                )
            items = new_prescription_items

        prescription = await self.prescription_repo.update(prescription, items)
        prescription = await self.prescription_repo.get_by_id(prescription.id, hospital_id=hospital_id)
        await self.audit_repo.create("update", "pharmacy_prescription", user_id=user_id, resource_id=str(prescription.id))
        return self._prescription_response(prescription)

    async def update_prescription_status(
        self,
        prescription_id: int,
        data: PrescriptionStatusUpdate,
        user_id: int,
        current_user: Any | None = None,
        hospital_id: int | None = None,
    ) -> PrescriptionResponse:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.pharmacy_model import Prescription
        from app.models.inventory_model import Warehouse
        from app.services.stock_movement_service import StockMovementService
        from app.utils.helpers import utc_now
        from app.models.user_model import User
        from app.core.dependencies import resolve_tenant_id

        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            user_record = await self.db.scalar(select(User).where(User.id == user_id))
            target_hospital_id = user_record.hospital_id if user_record and user_record.hospital_id else None
        hospital_id = target_hospital_id

        # 1. Lock the prescription row
        prescription = None
        try:
            query = select(Prescription).options(selectinload(Prescription.items)).where(Prescription.id == prescription_id)
            if hospital_id is not None:
                query = query.where(Prescription.hospital_id == hospital_id)
            res = await self.db.execute(query.with_for_update())
            prescription = res.scalars().first() if res else None
        except Exception:
            pass

        if not prescription:
            prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=hospital_id)

        if not prescription:
            raise NotFoundException("Prescription not found")

        current_status = prescription.status.lower() if prescription.status else ""
        target_status = data.status.lower()

        # Duplicate dispensing protection
        if current_status == "dispensed" and target_status == "dispensed":
            raise BadRequestException("Prescription is already dispensed")

        if current_status == "cancelled" and target_status == "dispensed":
            raise BadRequestException("Cannot dispense a cancelled prescription")

        # If transitioning to cancelled, release any active reservations
        if target_status == "cancelled" and current_status not in ["completed", "dispensed", "cancelled"]:
            for item in prescription.items or []:
                med = await self.medicine_repo.get_by_id_for_update(item.medicine_id, hospital_id=hospital_id)
                if med:
                    rel_qty = min(med.reserved_quantity or 0, item.quantity)
                    if rel_qty > 0:
                        await self.medicine_repo.update_reserved_stock(med.id, -rel_qty)
                if item.batch_number:
                    batch = await self.batch_repo.get_by_batch_number(item.medicine_id, item.batch_number)
                    if batch:
                        rel_b = min(batch.reserved_quantity or 0, item.quantity)
                        if rel_b > 0:
                            await self.batch_repo.update_batch_reserved_stock(batch.id, -rel_b)

        # If transitioning to dispensed, we must perform the stock OUT
        if target_status == "dispensed" and current_status != "dispensed":
            # Locate warehouse
            warehouse_id = None
            try:
                wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
                warehouse_id = wh_res.scalar() if wh_res else None
            except Exception:
                pass

            for item in prescription.items or []:
                medicine = await self.medicine_repo.get_by_id(item.medicine_id, hospital_id=hospital_id)
                if item.quantity <= 0:
                    raise BadRequestException(f"Invalid quantity {item.quantity} for medicine {item.medicine_id}")

                # Deduct from Central Ledger if warehouse mapped
                if medicine and getattr(medicine, "inventory_item_id", None) and warehouse_id:
                    await StockMovementService.create_movement(
                        db=self.db,
                        item_id=medicine.inventory_item_id,
                        warehouse_id=warehouse_id,
                        transaction_type="DISPENSE",
                        direction="OUT",
                        quantity=item.quantity,
                        batch_id=None,
                        unit_cost=medicine.unit_price,
                        reference_type="PHARMACY_PRESCRIPTION",
                        reference_id=prescription.id,
                        notes=f"Dispensed for prescription {prescription.prescription_number}",
                        performed_by=user_id
                    )

                # Legacy mirror sync
                if medicine:
                    rel_qty = min(medicine.reserved_quantity or 0, item.quantity)
                    if rel_qty > 0:
                        await self.medicine_repo.update_reserved_stock(medicine.id, -rel_qty)
                    await self.medicine_repo.update_stock(item.medicine_id, -item.quantity)

            prescription.dispensed_at = utc_now()
        elif target_status == "completed":
            prescription.dispensed_at = utc_now()
        else:
            prescription.dispensed_at = None

        prescription.status = data.status
        await self.prescription_repo.update(prescription)
        await self.db.flush()

        await self.audit_repo.create(
            "update_status",
            "pharmacy_prescription",
            user_id=user_id,
            resource_id=str(prescription.id)
        )

        if target_status == "dispensed" and current_status != "dispensed":
            try:
                from app.services.notification_service import NotificationService
                from app.models.patient_model import Patient
                import logging

                patient = await self.db.get(Patient, prescription.patient_id)
                if patient and patient.user_id:
                    await NotificationService(self.db).dispatch_notification(
                        user_id=patient.user_id,
                        title="Prescription Dispensed",
                        message=f"Your prescription ({prescription.prescription_number}) has been dispensed and is ready for pickup/use.",
                        notification_type="PRESCRIPTION_DISPENSED",
                        reference_type="PHARMACY_PRESCRIPTION",
                        reference_id=prescription.id,
                        priority="NORMAL",
                        email=patient.email,
                        phone=patient.phone,
                    )
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning("Failed to dispatch prescription dispensed notification: %s", exc)

        return self._prescription_response(prescription)

    async def return_prescription(self, prescription_id: int, user_id: int, current_user: Any | None = None) -> PrescriptionResponse:
        from app.services.stock_movement_service import StockMovementService
        from app.models.inventory_model import Warehouse, StockTransaction
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.pharmacy_model import Prescription

        hospital_id = resolve_tenant_id(current_user)
        if hospital_id is None:
            user_record = await self.db.scalar(select(User).where(User.id == user_id))
            hospital_id = user_record.hospital_id if user_record and hasattr(user_record, "hospital_id") else None
        if not hospital_id:
            raise BadRequestException("User hospital not configured")

        res = await self.db.execute(
            select(Prescription)
            .options(selectinload(Prescription.items))
            .where(Prescription.id == prescription_id, Prescription.hospital_id == hospital_id)
            .with_for_update()
        )
        prescription = res.scalar_one_or_none()
        if not prescription:
            raise NotFoundException("Prescription not found")

        if prescription.status.lower() not in ("dispensed", "completed"):
            raise BadRequestException("Cannot return a prescription that has not been dispensed")

        if prescription.status.lower() == "returned":
            raise BadRequestException("Prescription is already returned")

        wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
        warehouse_id = wh_res.scalar()
        if not warehouse_id:
            wh = Warehouse(
                name="Pharmacy Warehouse",
                code="PHARMACY",
                hospital_id=hospital_id,
                is_active=True,
            )
            self.db.add(wh)
            await self.db.flush()
            warehouse_id = wh.id

        existing_reversal = await self.db.scalar(
            select(StockTransaction.id).where(
                StockTransaction.reference_type == "PRESCRIPTION_RETURN",
                StockTransaction.reference_id == prescription.id,
                StockTransaction.direction == "IN"
            )
        )
        if existing_reversal:
            raise BadRequestException("This prescription has already been returned")

        for item in prescription.items:
            medicine = await self.medicine_repo.get_by_id(item.medicine_id, hospital_id=hospital_id)
            if not medicine or not medicine.inventory_item_id:
                raise BadRequestException(f"Medicine {item.medicine_id} has no mapped inventory item")

            await StockMovementService.create_movement(
                db=self.db,
                item_id=medicine.inventory_item_id,
                warehouse_id=warehouse_id,
                transaction_type="RETURN",
                direction="IN",
                quantity=item.quantity,
                batch_id=None,
                unit_cost=0.0,
                reference_type="PRESCRIPTION_RETURN",
                reference_id=prescription.id,
                notes=f"Return for dispensed prescription {prescription.id}",
                performed_by=user_id
            )
            await self.medicine_repo.update_stock(item.medicine_id, item.quantity)

        prescription.status = "returned"
        prescription = await self.prescription_repo.update(prescription)
        await self.audit_repo.create("return", "prescription", user_id=user_id, resource_id=str(prescription.id))
        return self._prescription_response(prescription)


    async def delete_prescription(self, prescription_id: int, doctor_id: int, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        hospital_id = target_hospital_id
        prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=hospital_id)
        if not prescription:
            raise NotFoundException("Prescription not found")
        if prescription.doctor_id != doctor_id:
            raise ForbiddenException("You do not have permission to delete this prescription")

        # Release reserved stock if not dispensed yet
        if (prescription.status or "").lower() not in ["completed", "dispensed", "cancelled"]:
            for item in prescription.items:
                medicine = await self.medicine_repo.get_by_id_for_update(item.medicine_id, hospital_id=hospital_id)
                if medicine:
                    rel_qty = min(medicine.reserved_quantity or 0, item.quantity)
                    if rel_qty > 0:
                        await self.medicine_repo.update_reserved_stock(medicine.id, -rel_qty)
                if item.batch_number:
                    batch = await self.batch_repo.get_by_batch_number(item.medicine_id, item.batch_number)
                    if batch:
                        rel_b = min(batch.reserved_quantity or 0, item.quantity)
                        if rel_b > 0:
                            await self.batch_repo.update_batch_reserved_stock(batch.id, -rel_b)

        await self.prescription_repo.soft_delete(prescription)
        await self.audit_repo.create("delete", "pharmacy_prescription", user_id=user_id, resource_id=str(prescription.id))

    async def dispense_prescription(
        self,
        prescription_id: int,
        user_id: int,
        data: PrescriptionDispenseRequest | None = None,
        current_user: Any | None = None,
        hospital_id: int | None = None,
    ) -> dict:
        if data and getattr(data, "generate_invoice", False):
            if not data.payment_mode or not data.payment_mode.strip():
                raise BadRequestException("Payment mode is required when generating an invoice")

        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        prescription = await self.prescription_repo.get_by_id(prescription_id, hospital_id=target_hospital_id)
        if not prescription:
            raise NotFoundException("Prescription not found")
        hospital_id = target_hospital_id or prescription.hospital_id

        from app.core.guards.provisional_patient_guard import check_patient_not_provisional_by_id
        await check_patient_not_provisional_by_id(
            prescription.patient_id, hospital_id or getattr(prescription, "hospital_id", None), self.db
        )
        if (prescription.status or "").lower() in ["completed", "dispensed"]:
            raise BadRequestException("Prescription has already been dispensed")
        if (prescription.status or "").lower() == "cancelled":
            raise BadRequestException("Cannot dispense a cancelled prescription")

        if not prescription.items:
            raise BadRequestException("Prescription has no items to dispense")

        # Step 1: Pre-validation of all items before performing any stock / reservation mutations
        item_contexts: list[dict] = []
        for item in prescription.items:
            medicine = await self.medicine_repo.get_by_id_for_update(item.medicine_id, hospital_id=hospital_id)
            if not medicine:
                raise NotFoundException(f"Medicine {item.medicine_id} not found")
            if medicine.expiry_date and medicine.expiry_date < date.today():
                raise BadRequestException(f"Medicine '{medicine.name}' has expired on {medicine.expiry_date}")
            if (medicine.stock_quantity or 0) < item.quantity:
                raise BadRequestException(f"Insufficient physical stock for medicine '{medicine.name}'")

            # Validate reservation state
            current_reserved = medicine.reserved_quantity or 0
            missing_reservation = max(0, item.quantity - current_reserved)
            if missing_reservation > 0:
                avail_stock = max(0, (medicine.stock_quantity or 0) - current_reserved)
                if avail_stock < missing_reservation:
                    raise BadRequestException(
                        f"Insufficient available stock to reserve and dispense medicine '{medicine.name}'. "
                        f"Available unreserved: {avail_stock}, Missing reservation needed: {missing_reservation}"
                    )

            batch = None
            if item.batch_number:
                batch = await self.batch_repo.get_by_batch_number(medicine.id, item.batch_number)

            item_contexts.append({
                "item": item,
                "medicine": medicine,
                "missing_reservation": missing_reservation,
                "batch": batch,
            })

        # Step 2: Atomic reservation reconciliation, physical stock deduction, and invoice item creation
        invoice_items_create: list[PharmacyInvoiceItemCreate] = []
        for ctx in item_contexts:
            item = ctx["item"]
            medicine = ctx["medicine"]
            missing_reservation = ctx["missing_reservation"]
            batch = ctx["batch"]

            # Reconcile missing reservation if legacy/inconsistent
            if missing_reservation > 0:
                await self.medicine_repo.update_reserved_stock(medicine.id, missing_reservation)
                if batch:
                    batch_missing = max(0, item.quantity - (batch.reserved_quantity or 0))
                    batch_avail = max(0, (batch.stock_quantity or 0) - (batch.reserved_quantity or 0))
                    if batch_missing > 0 and batch_avail >= batch_missing:
                        await self.batch_repo.update_batch_reserved_stock(batch.id, batch_missing)

            # Release reservation and deduct physical stock atomically
            await self.medicine_repo.update_reserved_stock(medicine.id, -item.quantity)
            await self.medicine_repo.update_stock(medicine.id, -item.quantity)
            item.dispensed_quantity = item.quantity

            if batch:
                await self.batch_repo.update_batch_reserved_stock(batch.id, -item.quantity)
                await self.batch_repo.update_batch_stock(batch.id, -item.quantity)

            invoice_items_create.append(
                PharmacyInvoiceItemCreate(
                    medicine_id=item.medicine_id,
                    quantity=item.quantity,
                    unit_price=medicine.unit_price,
                    batch_number=item.batch_number,
                )
            )

        prescription.status = "dispensed"
        prescription.dispensed_at = utc_now()
        await self.prescription_repo.update(prescription)

        # Generate PharmacyInvoice only if explicitly requested (default: False)
        invoice_res = None
        should_generate_invoice = bool(data and getattr(data, "generate_invoice", False))
        if should_generate_invoice:
            invoice_create = PharmacyInvoiceCreate(
                patient_id=prescription.patient_id,
                prescription_id=prescription.id,
                payment_mode=((data.payment_mode or "Cash") if data else "Cash").strip(),
                payment_status=data.payment_status if data else PharmacyPaymentStatus.PAID,
                discount_amount=data.discount_amount if data else 0.0,
                discount_percentage=data.discount_percentage if data else 0.0,
                tax_percentage=data.tax_percentage if data else 0.0,
                items=invoice_items_create,
            )
            invoice_res = await self._create_invoice_internal(invoice_create, user_id, deduct_stock=False, current_user=current_user)

        await self.audit_repo.create(
            "dispense",
            "pharmacy_prescription",
            user_id=user_id,
            resource_id=str(prescription.id),
        )

        try:
            if prescription.doctor_id:
                from app.models.doctor_model import Doctor
                doctor = await self.db.get(Doctor, prescription.doctor_id)
                if doctor and doctor.user_id:
                    patient = await self.patient_repo.get_by_id(prescription.patient_id) if prescription.patient_id else None
                    patient_name = f"{patient.first_name} {patient.last_name}".strip() if patient else "Patient"
                    from app.services.notification_service import NotificationService
                    await NotificationService(self.db).dispatch_notification(
                        user_id=doctor.user_id,
                        title="Prescription Dispensed",
                        message=f"Prescription #{prescription.prescription_number} for patient {patient_name} has been dispensed by pharmacy.",
                        notification_type="DOCTOR_PRESCRIPTION_DISPENSED",
                        reference_type="PRESCRIPTION",
                        reference_id=prescription.id,
                        priority="NORMAL",
                    )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch doctor prescription dispensed notification: %s", notif_exc)

        # Check low stock / shortage for dispensed medicines and notify pharmacists
        try:
            from app.services.notification_service import NotificationService
            notif_service = NotificationService(self.db)
            for ctx in item_contexts:
                med = ctx.get("medicine")
                if med:
                    curr_stock = (med.stock_quantity or 0)
                    reorder_lvl = (med.reorder_level if med.reorder_level is not None else 10)
                    if curr_stock <= reorder_lvl:
                        await notif_service.notify_pharmacists(
                            hospital_id=hospital_id or getattr(med, "hospital_id", None),
                            title="Medicine Stock Alert: Low Stock",
                            message=f"Medicine '{med.name}' is running low on stock. Current stock: {curr_stock} (Reorder level: {reorder_lvl}).",
                            notification_type="MEDICINE_SHORTAGE",
                            reference_type="MEDICINE",
                            reference_id=med.id,
                            priority="HIGH",
                        )
        except Exception as low_stock_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch low stock alert to pharmacists: %s", low_stock_exc)

        return {
            "prescription": self._prescription_response(prescription),
            "invoice": invoice_res,
        }

    def _prescription_response(
        self,
        prescription: Prescription
    ) -> PrescriptionResponse:
        resp = PrescriptionResponse.model_validate(prescription)
        resp.items = [
            PrescriptionItemResponse.model_validate(i)
            for i in prescription.items
        ]
        from datetime import timedelta
        from app.utils.helpers import get_today_ist
        today = get_today_ist()
        start = prescription.start_date or (prescription.created_at.date() if prescription.created_at else today)
        durations = [i.duration_days for i in prescription.items if getattr(i, "duration_days", None)]
        max_duration = max(durations) if durations else 1
        end_date = start + timedelta(days=max_duration)
        resp.prescription_status = "active" if today <= end_date else "completed"
        return resp

    # --- Invoices ---
    async def create_invoice(self, data: PharmacyInvoiceCreate, user_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> PharmacyInvoiceResponse:
        return await self._create_invoice_internal(data, user_id, deduct_stock=True, current_user=current_user, hospital_id=hospital_id)

    async def _create_invoice_internal(
        self,
        data: PharmacyInvoiceCreate,
        user_id: int,
        deduct_stock: bool = True,
        current_user: Any | None = None,
        hospital_id: int | None = None,
    ) -> PharmacyInvoiceResponse:
        from app.models.inventory_model import Warehouse
        from app.models.user_model import User
        from app.services.stock_movement_service import StockMovementService
        from app.services.settings_service import SettingsService
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match

        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for invoice creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id

        if data.patient_id is not None:
            patient = await self.patient_repo.get_by_id(data.patient_id)
            if not patient:
                raise NotFoundException("Patient not found")
            from app.core.guards.provisional_patient_guard import verify_patient_not_provisional
            verify_patient_not_provisional(patient)

        prescription = None
        if data.prescription_id is not None:
            prescription = await self.prescription_repo.get_by_id(data.prescription_id, hospital_id=hospital_id)
            if not prescription:
                raise NotFoundException("Prescription not found")
            if data.patient_id is not None and prescription.patient_id != data.patient_id:
                raise BadRequestException("Prescription does not belong to this patient")
            if data.patient_id is None:
                data.patient_id = prescription.patient_id
                from app.core.guards.provisional_patient_guard import check_patient_not_provisional_by_id
                await check_patient_not_provisional_by_id(prescription.patient_id, hospital_id, self.db)

            # Prevent duplicate invoices for the same prescription
            existing_invoice = await self.invoice_repo.get_by_prescription_id(data.prescription_id, hospital_id=hospital_id)
            if existing_invoice:
                raise BadRequestException(
                    f"Invoice '{existing_invoice.invoice_number}' has already been generated for Prescription #{prescription.prescription_number or prescription.id}"
                )

            # Allow invoice creation even if prescription is not yet dispensed.
            # If already dispensed, medicines were already physically deducted on dispense; do NOT double-deduct stock!
            is_already_dispensed = bool(prescription.status and prescription.status.lower() in ("dispensed", "completed"))
            deduct_stock = not is_already_dispensed

            # Auto-populate items from prescription if items not supplied
            if not data.items and prescription.items:
                data.items = [
                    PharmacyInvoiceItemCreate(
                        medicine_id=p_item.medicine_id,
                        quantity=p_item.dispensed_quantity or p_item.quantity,
                        unit_price=None,
                        batch_number=p_item.batch_number,
                    )
                    for p_item in prescription.items
                ]

            if not is_already_dispensed:
                for p_item in (prescription.items or []):
                    if not p_item.dispensed_quantity:
                        p_item.dispensed_quantity = p_item.quantity

        if not data.items:
            raise BadRequestException("Invoice must contain at least one item")

        subtotal = 0.0
        invoice_items: list[PharmacyInvoiceItem] = []
        for item_data in data.items:
            medicine = await self.medicine_repo.get_by_id_for_update(item_data.medicine_id, hospital_id=hospital_id)
            if not medicine:
                raise NotFoundException(f"Medicine {item_data.medicine_id} not found")

            # For walk-in sales (no prescription), validate stock here.
            if data.prescription_id is None and medicine.stock_quantity < item_data.quantity:
                raise BadRequestException(f"Insufficient stock for {medicine.name}")

            if medicine.expiry_date and medicine.expiry_date < date.today():
                raise BadRequestException(f"Medicine {medicine.name} has expired")

            unit_price = item_data.unit_price if item_data.unit_price is not None else medicine.unit_price
            if unit_price is None or unit_price <= 0:
                raise BadRequestException(
                    f"Medicine '{medicine.name}' has no valid selling price configured. "
                    "Please set a selling price greater than zero before creating an invoice."
                )

            if deduct_stock:
                avail = max(0, (medicine.stock_quantity or 0) - (medicine.reserved_quantity or 0))
                if medicine.stock_quantity < item_data.quantity:
                    raise BadRequestException(f"Insufficient stock for {medicine.name}")
                if medicine.expiry_date and medicine.expiry_date < date.today():
                    raise BadRequestException(f"Medicine {medicine.name} has expired")

                # Release reserved stock if reserved
                if (medicine.reserved_quantity or 0) > 0:
                    rel_qty = min(medicine.reserved_quantity or 0, item_data.quantity)
                    await self.medicine_repo.update_reserved_stock(medicine.id, -rel_qty)

                await self.medicine_repo.update_stock(item_data.medicine_id, -item_data.quantity)

                # Deduct from batch
                batch_num = item_data.batch_number or medicine.batch_number
                if batch_num:
                    batch = await self.batch_repo.get_by_batch_number(medicine.id, batch_num)
                    if batch:
                        if (batch.reserved_quantity or 0) > 0:
                            rel_b = min(batch.reserved_quantity or 0, item_data.quantity)
                            await self.batch_repo.update_batch_reserved_stock(batch.id, -rel_b)
                        await self.batch_repo.update_batch_stock(batch.id, -item_data.quantity)

            line_total = round(item_data.quantity * unit_price, 2)
            subtotal += line_total

            unit_cost = float(medicine.average_unit_cost) if medicine.average_unit_cost is not None else None
            line_cost = round(item_data.quantity * unit_cost, 2) if unit_cost is not None else None

            invoice_items.append(PharmacyInvoiceItem(
                medicine_id=item_data.medicine_id,
                batch_number=item_data.batch_number or medicine.batch_number,
                quantity=item_data.quantity,
                returned_quantity=0,
                unit_price=unit_price,
                unit_cost=unit_cost,
                line_total=line_total,
                line_cost=line_cost,
            ))

        if subtotal <= 0:
            raise BadRequestException("Invoice subtotal must be greater than zero.")

        from app.models.user_model import User
        from app.services.settings_service import SettingsService
        from sqlalchemy.orm import selectinload
        from app.utils.helpers import generate_code

        billing_settings = await SettingsService(self.db).get_billing_settings(hospital_id)

        payment_mode_val = data.payment_mode or billing_settings.get("default_payment_mode", "Cash")
        tax_percentage_val = data.tax_percentage if data.tax_percentage else billing_settings.get("gst_percentage", 0.0)

        discount_amount = round((subtotal * data.discount_percentage) / 100, 2)
        tax_amount = round((subtotal - discount_amount) * tax_percentage_val / 100, 2)
        gst_amount = tax_amount
        total = round(subtotal - discount_amount + tax_amount, 2)

        status_val = data.payment_status.value if hasattr(data.payment_status, "value") else str(data.payment_status)
        paid_amount_val = total if status_val == "paid" else 0.0

        invoice = PharmacyInvoice(
            invoice_number=generate_code(billing_settings.get("receipt_prefix", "PHR")),
            patient_id=data.patient_id,
            prescription_id=data.prescription_id,
            hospital_id=hospital_id,
            payment_mode=payment_mode_val,
            subtotal=subtotal,
            discount_percentage=data.discount_percentage,
            discount_amount=discount_amount,
            tax_percentage=tax_percentage_val,
            tax_amount=tax_amount,
            gst_amount=gst_amount,
            total_amount=total,
            paid_amount=paid_amount_val,
            status=status_val,
            created_by=user_id,
        )
        invoice = await self.invoice_repo.create(invoice, invoice_items)

        # Central Ledger Integration for walk-in invoices
        if data.prescription_id is None:
            wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
            warehouse_id = wh_res.scalar()
            if not warehouse_id:
                wh = Warehouse(
                    name="Pharmacy Warehouse",
                    code="PHARMACY",
                    hospital_id=hospital_id,
                    is_active=True,
                )
                self.db.add(wh)
                await self.db.flush()
                warehouse_id = wh.id

            for item in invoice_items:
                medicine = await self.medicine_repo.get_by_id(item.medicine_id, hospital_id=hospital_id)
                if not medicine or not medicine.inventory_item_id:
                    raise BadRequestException(f"Medicine {item.medicine_id} has no mapped inventory item.")

                ws = await self.db.scalar(
                    select(WarehouseStock).where(
                        WarehouseStock.warehouse_id == warehouse_id,
                        WarehouseStock.inventory_item_id == medicine.inventory_item_id
                    )
                )
                if not ws:
                    ws = WarehouseStock(
                        warehouse_id=warehouse_id,
                        inventory_item_id=medicine.inventory_item_id,
                        quantity=(medicine.stock_quantity or 0) + item.quantity,
                    )
                    self.db.add(ws)
                    await self.db.flush()
                elif ws.quantity < item.quantity and (medicine.stock_quantity or 0) >= 0:
                    ws.quantity = (medicine.stock_quantity or 0) + item.quantity
                    await self.db.flush()

                from app.models.inventory_model import InventoryItem
                inv_rec = await self.db.scalar(select(InventoryItem).where(InventoryItem.id == medicine.inventory_item_id))
                if inv_rec and inv_rec.quantity < item.quantity:
                    inv_rec.quantity = (medicine.stock_quantity or 0) + item.quantity
                    await self.db.flush()

                await StockMovementService.create_movement(
                    db=self.db,
                    item_id=medicine.inventory_item_id,
                    warehouse_id=warehouse_id,
                    transaction_type="SALE",
                    direction="OUT",
                    quantity=item.quantity,
                    batch_id=None,
                    unit_cost=item.unit_cost or 0.0,
                    reference_type="PHARMACY_INVOICE",
                    reference_id=invoice.id,
                    notes=f"Walk-in sale for invoice {invoice.invoice_number}",
                    performed_by=user_id
                )

        if prescription:
            prescription.status = "completed"
            if not prescription.dispensed_at:
                prescription.dispensed_at = utc_now()
            await self.prescription_repo.update(prescription)

        await self.audit_repo.create("create", "pharmacy_invoice", user_id=user_id, resource_id=str(invoice.id))

        from app.services.transaction_history_service import TransactionHistoryService
        tx_service = TransactionHistoryService(self.db)
        await tx_service.create_event(
            event_type="INVOICE_CREATED",
            reference_no=invoice.invoice_number,
            description=f"Pharmacy Invoice Created: {invoice.invoice_number}",
            amount=invoice.total_amount,
            source_module="pharmacy_billing",
            source_id=invoice.id,
            status="completed" if status_val == "paid" else status_val,
            user_id=user_id,
            hospital_id=invoice.hospital_id,
        )
        if status_val == "paid":
            await tx_service.create_event(
                event_type="PAYMENT_RECEIVED",
                reference_no=invoice.invoice_number,
                description=f"Pharmacy Invoice Paid: {invoice.invoice_number}",
                amount=invoice.total_amount,
                source_module="pharmacy_billing",
                source_id=invoice.id,
                status="completed",
                user_id=user_id,
                hospital_id=invoice.hospital_id,
            )

        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_accountants(
                hospital_id=invoice.hospital_id,
                title="New Pharmacy Bill Generated",
                message=f"Pharmacy invoice ({invoice.invoice_number}) of ₹{invoice.total_amount:,.2f} generated.",
                notification_type="INVOICE_CREATED",
                reference_type="PHARMACY_INVOICE",
                reference_id=invoice.id,
                priority="NORMAL",
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch pharmacy invoice notification to accountants: %s", exc)

        await self._notify_pharmacists_safe(
            hospital_id=invoice.hospital_id,
            title="Pharmacy Bill Generated",
            message=f"Pharmacy bill ({invoice.invoice_number}) of ₹{invoice.total_amount:,.2f} generated.",
            notification_type="PHARMACY_BILL_GENERATED",
            reference_type="PHARMACY_INVOICE",
            reference_id=invoice.id,
            priority="NORMAL",
        )

        if data.prescription_id is None:
            checked_med_ids: set[int] = set()
            for inv_item in invoice_items:
                if inv_item.medicine_id in checked_med_ids:
                    continue
                checked_med_ids.add(inv_item.medicine_id)
                sold_med = await self.medicine_repo.get_by_id(inv_item.medicine_id, hospital_id=hospital_id)
                if sold_med:
                    await self._notify_medicine_stock_and_expiry_alerts(
                        sold_med,
                        hospital_id,
                        check_stock=True,
                        check_expiry=False,
                    )

        return self._invoice_response(invoice)

    # --- Returns ---
    async def process_return(
        self,
        invoice_id: int,
        data: PharmacyReturnCreate,
        user_id: int,
        current_user: Any | None = None,
        hospital_id: int | None = None,
    ) -> PharmacyReturnResponse:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        hospital_id = target_hospital_id
        invoice = await self.invoice_repo.get_by_id(invoice_id, hospital_id=hospital_id)
        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")
        if invoice.is_deleted:
            raise BadRequestException("Cannot return items for a deleted invoice")

        invoice_items_by_id = {item.id: item for item in invoice.items}
        invoice_items_by_med = {item.medicine_id: item for item in invoice.items}

        total_refund = 0.0
        return_items: list[PharmacyReturnItem] = []

        for req_item in data.items:
            inv_item = None
            if req_item.invoice_item_id and req_item.invoice_item_id in invoice_items_by_id:
                inv_item = invoice_items_by_id[req_item.invoice_item_id]
            elif req_item.medicine_id in invoice_items_by_med:
                inv_item = invoice_items_by_med[req_item.medicine_id]

            if not inv_item:
                raise BadRequestException(f"Medicine ID {req_item.medicine_id} not found on invoice {invoice.invoice_number}")

            already_returned = inv_item.returned_quantity or 0
            max_returnable = inv_item.quantity - already_returned
            if req_item.quantity > max_returnable:
                raise BadRequestException(
                    f"Requested return quantity ({req_item.quantity}) exceeds max returnable ({max_returnable}) for medicine {req_item.medicine_id}"
                )

            med = await self.medicine_repo.get_by_id_for_update(req_item.medicine_id, hospital_id=hospital_id)
            if not med:
                raise NotFoundException(f"Medicine {req_item.medicine_id} not found")

            # Restock returned quantity to physical inventory
            await self.medicine_repo.update_stock(med.id, req_item.quantity)
            inv_item.returned_quantity = already_returned + req_item.quantity

            refund_amt = round(req_item.quantity * inv_item.unit_price, 2)
            total_refund += refund_amt

            return_items.append(
                PharmacyReturnItem(
                    invoice_item_id=inv_item.id,
                    medicine_id=req_item.medicine_id,
                    batch_number=inv_item.batch_number,
                    quantity=req_item.quantity,
                    unit_price=inv_item.unit_price,
                    unit_cost=inv_item.unit_cost,
                    refund_amount=refund_amt,
                )
            )

        from app.utils.helpers import generate_code
        pharm_return = PharmacyReturn(
            return_number=generate_code("RET"),
            invoice_id=invoice.id,
            patient_id=invoice.patient_id,
            hospital_id=invoice.hospital_id or hospital_id,
            total_refund_amount=round(total_refund, 2),
            reason=data.reason,
            status="completed",
            processed_by=user_id,
        )
        pharm_return = await self.return_repo.create(pharm_return, return_items)

        # Log RETURN_PROCESSED in TransactionHistory
        from app.services.transaction_history_service import TransactionHistoryService
        tx_service = TransactionHistoryService(self.db)
        await tx_service.create_event(
            event_type="RETURN_PROCESSED",
            reference_no=pharm_return.return_number,
            description=f"Pharmacy Return Processed for Invoice {invoice.invoice_number} (Refund: ₹{pharm_return.total_refund_amount:,.2f})",
            amount=pharm_return.total_refund_amount,
            source_module="pharmacy_billing",
            source_id=pharm_return.id,
            status="completed",
            user_id=user_id,
            hospital_id=invoice.hospital_id,
        )

        await self.audit_repo.create("return", "pharmacy_invoice", user_id=user_id, resource_id=str(invoice.id))
        return self._return_response(pharm_return)

    async def list_returns(self, page: int = 1, size: int = 20, current_user: Any | None = None):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.return_repo.list_all(skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.return_repo.count_all(hospital_id=hospital_id)
        return build_paginated_result([self._return_response(r) for r in items], total, page, size)

    async def get_return_by_id(self, return_id: int, current_user: Any | None = None) -> PharmacyReturnResponse:
        hospital_id = resolve_tenant_id(current_user)
        ret = await self.return_repo.get_by_id(return_id, hospital_id=hospital_id)
        if not ret:
            raise NotFoundException("Pharmacy return record not found")
        return self._return_response(ret)

    def _return_response(self, ret: PharmacyReturn) -> PharmacyReturnResponse:
        resp = PharmacyReturnResponse.model_validate(ret)
        resp.items = [PharmacyReturnItemResponse.model_validate(i) for i in ret.items]
        return resp

    async def list_invoices(
        self,
        page: int = 1,
        size: int = 20,
        status: str | None = None,
        patient_name: str | None = None,
        invoice_date: date | None = None,
        current_user: Any | None = None,
    ):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.invoice_repo.list_all(
            skip=skip, limit=size, status=status, patient_name=patient_name, invoice_date=invoice_date, hospital_id=hospital_id
        )
        total = await self.invoice_repo.count_all(
            status=status, patient_name=patient_name, invoice_date=invoice_date, hospital_id=hospital_id
        )
        return build_paginated_result([self._invoice_response(i) for i in items], total, page, size)

    def _invoice_response(self, invoice: PharmacyInvoice) -> PharmacyInvoiceResponse:
        resp = PharmacyInvoiceResponse.model_validate(invoice)
        resp.items = [PharmacyInvoiceItemResponse.model_validate(i) for i in invoice.items]
        return resp

    async def get_invoice_by_id(self, invoice_id: int, current_user: Any | None = None) -> PharmacyInvoiceResponse:
        hospital_id = resolve_tenant_id(current_user)
        invoice = await self.invoice_repo.get_by_id(invoice_id, hospital_id=hospital_id)
        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")
        return self._invoice_response(invoice)

    async def update_invoice(self, invoice_id: int, data: PharmacyInvoiceUpdate, current_user: Any | None = None, hospital_id: int | None = None) -> PharmacyInvoiceResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        invoice = await self.invoice_repo.get_by_id(invoice_id, hospital_id=hospital_id)
        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")

        if data.payment_mode is not None:
            invoice.payment_mode = data.payment_mode
        if data.payment_status is not None:
            invoice.status = data.payment_status.value if hasattr(data.payment_status, "value") else str(data.payment_status)
        elif data.status is not None:
            invoice.status = data.status
        if data.discount_percentage is not None:
            invoice.discount_percentage = data.discount_percentage
        if data.tax_percentage is not None:
            invoice.tax_percentage = data.tax_percentage

        discount_amount = round((invoice.subtotal * invoice.discount_percentage) / 100, 2)
        tax_amount = round((invoice.subtotal - discount_amount) * invoice.tax_percentage / 100, 2)

        invoice.discount_amount = discount_amount
        invoice.tax_amount = tax_amount
        invoice.gst_amount = tax_amount
        invoice.total_amount = round(invoice.subtotal - discount_amount + tax_amount, 2)
        invoice.paid_amount = invoice.total_amount if invoice.status == "paid" else 0.0

        invoice = await self.invoice_repo.update(invoice)

        # Update transaction history
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        tx_result = await self.db.execute(
            select(TransactionHistory).where(
                TransactionHistory.source_module == "pharmacy_billing",
                TransactionHistory.source_id == invoice.id,
                TransactionHistory.is_deleted == False
            )
        )
        tx_records = tx_result.scalars().all()
        for tx in tx_records:
            tx.amount = invoice.total_amount
            await self.db.flush()

        return self._invoice_response(invoice)

    async def delete_invoice(self, invoice_id: int, current_user: Any | None = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        hospital_id = target_hospital_id
        invoice = await self.invoice_repo.get_by_id(invoice_id, hospital_id=hospital_id)
        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")
        await self.invoice_repo.soft_delete(invoice)

        # Soft delete transaction history
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        tx_result = await self.db.execute(
            select(TransactionHistory).where(
                TransactionHistory.source_module == "pharmacy_billing",
                TransactionHistory.source_id == invoice.id,
                TransactionHistory.is_deleted == False
            )
        )
        tx_records = tx_result.scalars().all()
        for tx in tx_records:
            tx.is_deleted = True
            tx.deleted_at = utc_now()
            await self.db.flush()

    async def return_invoice(self, invoice_id: int, user_id: int, current_user: Any | None = None) -> PharmacyInvoiceResponse:
        from app.services.stock_movement_service import StockMovementService
        from app.models.inventory_model import Warehouse, StockTransaction
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload

        hospital_id = resolve_tenant_id(current_user)
        if hospital_id is None:
            user_record = await self.db.scalar(select(User).where(User.id == user_id))
            hospital_id = user_record.hospital_id if user_record and hasattr(user_record, "hospital_id") else None
        if not hospital_id:
            raise BadRequestException("User hospital not configured")

        invoice = await self.invoice_repo.get_by_id(invoice_id, hospital_id=hospital_id)
        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")

        if invoice.status == "returned":
            raise BadRequestException("Invoice is already returned")

        if invoice.prescription_id is not None:
            raise BadRequestException("Cannot return prescription-linked invoice here. Use prescription return workflow.")

        wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
        warehouse_id = wh_res.scalar()
        if not warehouse_id:
            wh = Warehouse(
                name="Pharmacy Warehouse",
                code="PHARMACY",
                hospital_id=hospital_id,
                is_active=True,
            )
            self.db.add(wh)
            await self.db.flush()
            warehouse_id = wh.id

        existing_reversal = await self.db.scalar(
            select(StockTransaction.id).where(
                StockTransaction.reference_type == "PHARMACY_RETURN",
                StockTransaction.reference_id == invoice.id,
                StockTransaction.direction == "IN"
            )
        )
        if existing_reversal:
            raise BadRequestException("This invoice has already been returned")

        for item in invoice.items:
            medicine = await self.medicine_repo.get_by_id(item.medicine_id, hospital_id=hospital_id)
            if not medicine or not medicine.inventory_item_id:
                raise BadRequestException(f"Medicine {item.medicine_id} has no mapped inventory item")

            await StockMovementService.create_movement(
                db=self.db,
                item_id=medicine.inventory_item_id,
                warehouse_id=warehouse_id,
                transaction_type="RETURN",
                direction="IN",
                quantity=item.quantity,
                batch_id=None,
                unit_cost=item.unit_cost or 0.0,
                reference_type="PHARMACY_RETURN",
                reference_id=invoice.id,
                notes=f"Return for walk-in invoice {invoice.invoice_number}",
                performed_by=user_id
            )
            await self.medicine_repo.update_stock(item.medicine_id, item.quantity)

        invoice.status = "returned"
        invoice = await self.invoice_repo.update(invoice)
        await self.audit_repo.create("return", "pharmacy_invoice", user_id=user_id, resource_id=str(invoice.id))
        return self._invoice_response(invoice)


    async def download_invoice(self, invoice_id: int, current_user: Any | None = None):
        import os
        from fastapi.responses import Response
        from jinja2 import Environment, FileSystemLoader
        from reportlab.pdfbase import pdfmetrics
        from reportlab.pdfbase.ttfonts import TTFont
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from xhtml2pdf import default
        from app.models.pharmacy_model import Medicine, PharmacyInvoice, PharmacyInvoiceItem, Prescription
        from app.utils.pdf_generator import html_to_pdf

        hospital_id = resolve_tenant_id(current_user)
        stmt = (
            select(PharmacyInvoice)
            .where(
                PharmacyInvoice.id == invoice_id,
                PharmacyInvoice.is_deleted.is_(False),
            )
            .options(
                selectinload(PharmacyInvoice.items)
                .selectinload(PharmacyInvoiceItem.medicine)
                .selectinload(Medicine.batches)
            )
        )
        if hospital_id is not None:
            stmt = stmt.where(PharmacyInvoice.hospital_id == hospital_id)
        res = await self.db.execute(stmt)
        invoice = res.scalar_one_or_none()

        if not invoice:
            raise NotFoundException("Pharmacy invoice not found")

        patient_name = "Walk-in Patient"
        patient_phone = "-"
        patient_code = ""
        patient_email = ""
        patient_age = ""
        patient_gender = ""
        patient_address = ""
        if invoice.patient_id:
            patient = await self.patient_repo.get_by_id(invoice.patient_id)
            if patient:
                patient_name = f"{patient.first_name or ''} {patient.last_name or ''}".strip() or "Walk-in Patient"
                patient_phone = patient.phone or "-"
                patient_code = getattr(patient, "patient_code", None) or getattr(patient, "uhid", None) or ""
                patient_email = getattr(patient, "email", None) or ""
                patient_address = getattr(patient, "address", None) or ""
                if getattr(patient, "gender", None):
                    patient_gender = str(patient.gender).strip().title()
                if getattr(patient, "date_of_birth", None):
                    try:
                        today = date.today()
                        dob = patient.date_of_birth
                        age_yrs = today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))
                        if age_yrs >= 0:
                            patient_age = f"{age_yrs} Yrs"
                    except Exception:
                        patient_age = ""

        prescription_number = ""
        doctor_name = ""
        doctor_designation = ""
        doctor_qualification = ""
        doctor_license_number = ""
        if getattr(invoice, "prescription_id", None):
            try:
                from app.models.doctor_model import Doctor
                from app.models.department_model import Department

                presc_res = await self.db.execute(
                    select(Prescription).where(Prescription.id == invoice.prescription_id)
                )
                presc = presc_res.scalar_one_or_none()
                if presc:
                    prescription_number = presc.prescription_number or f"#{invoice.prescription_id}"
                    if presc.doctor_id:
                        doc_res = await self.db.execute(
                            select(Doctor)
                            .options(selectinload(Doctor.department))
                            .where(Doctor.id == presc.doctor_id)
                        )
                        doc = doc_res.scalar_one_or_none()
                        if doc:
                            full_doc = f"{doc.first_name or ''} {doc.last_name or ''}".strip()
                            if full_doc:
                                doctor_name = f"Dr. {full_doc}" if not full_doc.lower().startswith("dr.") else full_doc
                            dept_name = doc.department.department_name if (getattr(doc, "department", None) and doc.department.department_name) else ""
                            spec = doc.specialization or ""
                            if spec and dept_name:
                                doctor_designation = f"{spec} ({dept_name})"
                            else:
                                doctor_designation = spec or dept_name
                            doctor_qualification = doc.qualification or ""
                            doctor_license_number = doc.license_number or ""
            except Exception:
                prescription_number = prescription_number or f"#{invoice.prescription_id}"

        discount_pct = float(invoice.discount_percentage or 0.0)
        gst_pct = float(invoice.tax_percentage or 0.0)
        formatted_items = []
        for item in invoice.items:
            med = item.medicine
            med_name = med.name if (med and med.name) else f"Medicine #{item.medicine_id}"
            composition = (med.generic_name if med and med.generic_name else None) or "-"
            batch_no = item.batch_number or (med.batch_number if med and med.batch_number else None) or "-"

            expiry_dt = None
            if med and getattr(med, "batches", None) and batch_no != "-":
                for b in med.batches:
                    if b.batch_number == batch_no and b.expiry_date:
                        expiry_dt = b.expiry_date
                        break
            if expiry_dt is None and med and getattr(med, "expiry_date", None):
                expiry_dt = med.expiry_date
            expiry_str = expiry_dt.strftime("%d-%m-%Y") if isinstance(expiry_dt, (date, datetime)) else (str(expiry_dt) if expiry_dt else "-")

            unit_str = (med.unit if med and med.unit else None) or "-"
            unit_price = float(item.unit_price or 0.0)
            line_total = float(item.line_total or 0.0)
            item_disc = round(line_total * discount_pct / 100.0, 2) if discount_pct > 0 else 0.0
            taxable_amt = max(line_total - item_disc, 0.0)
            item_tax_amt = round(taxable_amt * gst_pct / 100.0, 2) if gst_pct > 0 else 0.0

            formatted_items.append({
                "name": med_name,
                "composition": composition,
                "batch_number": batch_no,
                "expiry_date": expiry_str,
                "quantity": item.quantity,
                "unit": unit_str,
                "mrp": f"{unit_price:.2f}",
                "discount": f"{item_disc:.2f}",
                "tax_percent": f"{gst_pct:.1f}%",
                "tax_amount": f"{item_tax_amt:.2f}",
                "amount": f"{line_total:.2f}",
            })

        payment_mode_str = invoice.payment_mode or "Cash"
        created_str = format_datetime_ist_12h(invoice.created_at, assume_utc_if_naive=True)

        subtotal = float(invoice.subtotal or 0.0)
        discount_amount = float(invoice.discount_amount or 0.0)
        raw_gst_amount = float(getattr(invoice, "gst_amount", 0.0) or 0.0)
        raw_tax_amount = float(invoice.tax_amount or 0.0)
        effective_gst_amount = raw_gst_amount if raw_gst_amount > 0 else raw_tax_amount
        total_amount = float(invoice.total_amount or 0.0)
        paid_amount = float(getattr(invoice, "paid_amount", 0.0) or 0.0)
        balance_amount = max(total_amount - paid_amount, 0.0)
        status_label = str(invoice.status or "Pending").replace("_", " ").title()

        from app.services.branding_resolver_service import BrandingResolverService
        branding = await BrandingResolverService.resolve_branding(
            self.db,
            current_user,
            hospital_id=invoice.hospital_id or hospital_id,
        )

        font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
        if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
            pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))
        default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
        default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
        default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
        default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = env.get_template("pharmacy_invoice_template.html")
        html_content = template.render(
            invoice_number=invoice.invoice_number,
            created_at=created_str,
            prescription_number=prescription_number,
            hospital_name=branding.hospital_name,
            hospital_address=branding.hospital_address,
            hospital_phone=branding.hospital_phone,
            hospital_email=branding.hospital_email,
            logo_data_uri=branding.logo_data_uri,
            logo_base64=branding.logo_base64,
            is_nabh_accredited=branding.is_nabh_accredited,
            accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
            doctor_name=doctor_name,
            doctor_designation=doctor_designation,
            doctor_qualification=doctor_qualification,
            doctor_license_number=doctor_license_number,
            patient_name=patient_name,
            patient_code=patient_code,
            patient_phone=patient_phone,
            patient_email=patient_email,
            patient_age=patient_age,
            patient_gender=patient_gender,
            patient_address=patient_address,
            status=status_label,
            payment_mode=payment_mode_str,
            items=formatted_items,
            subtotal=f"{subtotal:.2f}",
            discount_percent=f"{discount_pct:.1f}",
            discount_amount=f"{discount_amount:.2f}",
            gst_rate=f"{gst_pct:.1f}",
            gst_amount=f"{effective_gst_amount:.2f}",
            tax_amount=f"{raw_tax_amount:.2f}",
            total_amount=f"{total_amount:.2f}",
            paid_amount=f"{paid_amount:.2f}",
            balance_amount=f"{balance_amount:.2f}",
        )

        try:
            pdf_bytes = html_to_pdf(html_content)
            return Response(
                content=pdf_bytes,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": f"attachment; filename=pharmacy_invoice_{invoice.invoice_number}.pdf"
                },
            )
        except Exception as exc:
            import logging
            logging.getLogger(__name__).warning("PDF conversion failed, returning HTML fallback: %s", exc)
            from fastapi.responses import HTMLResponse
            return HTMLResponse(content=html_content)


    async def download_prescription(self, prescription_id: int, doctor_id: int | None = None, user_id: int | None = None, current_user: Any | None = None):
        from fastapi.responses import Response
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.pharmacy_model import Prescription, PrescriptionItem
        from app.models.doctor_model import Doctor
        from app.models.department_model import Department
        from app.models.patient_model import Patient
        from app.utils.pdf_generator import html_to_pdf
        from app.core.exceptions import NotFoundException, ForbiddenException
        from fastapi import HTTPException

        hospital_id = resolve_tenant_id(current_user)
        stmt = (
            select(Prescription)
            .where(
                Prescription.id == prescription_id,
                Prescription.is_deleted.is_(False),
            )
            .options(
                selectinload(Prescription.items).selectinload(PrescriptionItem.medicine)
            )
        )
        if hospital_id is not None:
            stmt = stmt.where(Prescription.hospital_id == hospital_id)
        res = await self.db.execute(stmt)
        prescription = res.scalar_one_or_none()

        if not prescription:
            raise NotFoundException("Prescription not found")

        if doctor_id is not None and prescription.doctor_id != doctor_id:
            raise ForbiddenException("You do not have permission to access this prescription")

        from datetime import date, timedelta, timezone

        patient_name = "Walk-in Patient"
        patient_code = "-"
        patient_gender_age = "-"
        patient_phone = "-"
        patient_allergies = "-"
        if prescription.patient_id:
            patient = await self.patient_repo.get_by_id(prescription.patient_id)
            if patient:
                patient_name = f"{patient.first_name} {patient.last_name}".strip() or "Walk-in Patient"
                patient_code = patient.patient_code or "-"
                gender = (patient.gender or "").strip().title()
                age_str = None
                if patient.dob:
                    today = date.today()
                    calc_age = today.year - patient.dob.year - ((today.month, today.day) < (patient.dob.month, patient.dob.day))
                    age_str = f"{calc_age} Yrs"
                if gender and age_str:
                    patient_gender_age = f"{gender} / {age_str}"
                elif gender or age_str:
                    patient_gender_age = gender or age_str
                patient_phone = (patient.phone or "").strip() or "-"
                patient_allergies = (getattr(patient, "allergies", None) or "").strip() or "-"

        doctor_name = "Attending Doctor"
        doctor_specialization = "-"
        doctor_qualification = "-"
        doctor_license = "-"
        department_name = "-"
        if prescription.doctor_id:
            from app.repositories.doctor_repository import DoctorRepository
            doctor = await DoctorRepository(self.db).get_by_id(prescription.doctor_id)
            if doctor:
                doctor_name = f"Dr. {doctor.first_name} {doctor.last_name}".strip()
                doctor_specialization = (doctor.specialization or "").strip() or "-"
                doctor_qualification = (doctor.qualification or "").strip() or "-"
                doctor_license = (doctor.license_number or "").strip() or "-"
                if doctor.department_id:
                    dept = await self.db.get(Department, doctor.department_id)
                    if dept and dept.department_name:
                        department_name = dept.department_name.strip()

        if doctor_specialization != "-" and doctor_qualification != "-":
            doctor_spec_qual = f"{doctor_qualification} - {doctor_specialization}"
        elif doctor_qualification != "-" or doctor_specialization != "-":
            doctor_spec_qual = doctor_qualification if doctor_qualification != "-" else doctor_specialization
        else:
            doctor_spec_qual = "-"

        from jinja2 import Environment, FileSystemLoader
        from app.services.branding_resolver_service import BrandingResolverService

        branding = await BrandingResolverService.resolve_branding(
            self.db, current_user, hospital_id=prescription.hospital_id or hospital_id
        )

        created_str = format_datetime_ist_12h(prescription.created_at, assume_utc_if_naive=True)

        import re

        def _format_rx_frequency(raw_freq: str | None) -> str:
            s = (raw_freq or "").strip()
            if not s:
                return "-"
            norm = " ".join(s.lower().split())
            m = re.fullmatch(r"(\d+)\s*-\s*(\d+)\s*-\s*(\d+)", norm)
            if m:
                return f"{m.group(1)} - {m.group(2)} - {m.group(3)}"
            freq_map = {
                "once daily": "1 - 0 - 0",
                "once a day": "1 - 0 - 0",
                "1 time a day": "1 - 0 - 0",
                "od": "1 - 0 - 0",
                "qd": "1 - 0 - 0",
                "daily": "1 - 0 - 0",
                "morning": "1 - 0 - 0",
                "twice daily": "1 - 0 - 1",
                "twice a day": "1 - 0 - 1",
                "2 times a day": "1 - 0 - 1",
                "bd": "1 - 0 - 1",
                "bid": "1 - 0 - 1",
                "thrice daily": "1 - 1 - 1",
                "thrice a day": "1 - 1 - 1",
                "three times daily": "1 - 1 - 1",
                "three times a day": "1 - 1 - 1",
                "3 times a day": "1 - 1 - 1",
                "tds": "1 - 1 - 1",
                "tid": "1 - 1 - 1",
                "bedtime": "0 - 0 - 1",
                "at bedtime": "0 - 0 - 1",
                "night": "0 - 0 - 1",
                "at night": "0 - 0 - 1",
                "hs": "0 - 0 - 1",
                "qhs": "0 - 0 - 1",
                "afternoon": "0 - 1 - 0",
                "noon": "0 - 1 - 0",
                "morning and afternoon": "1 - 1 - 0",
                "afternoon and night": "0 - 1 - 1",
                "afternoon and bedtime": "0 - 1 - 1",
            }
            return freq_map.get(norm, s)

        formatted_items = []
        for item in prescription.items:
            med_name = item.medicine.name if (item.medicine and item.medicine.name) else f"Medicine #{item.medicine_id}"
            dosage_raw = (item.dosage or "").strip()
            med_unit = (item.medicine.unit or "").strip() if (item.medicine and getattr(item.medicine, "unit", None)) else ""
            if dosage_raw and med_unit and med_unit.lower() not in dosage_raw.lower():
                dosage = f"{dosage_raw} ({med_unit})"
            else:
                dosage = dosage_raw or "-"
            frequency = _format_rx_frequency(item.frequency)
            duration = f"{item.duration_days} days" if item.duration_days else "-"
            item_instr = (item.instructions or "").strip() or "-"
            formatted_items.append({
                "med_name": med_name,
                "dosage": dosage,
                "frequency": frequency,
                "duration": duration,
                "instructions": item_instr,
            })

        instructions_text = (prescription.instructions or "").strip() or "-"

        env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
        template = env.get_template("prescription_template.html")
        html_content = template.render(
            hospital_name=branding.hospital_name,
            hospital_address=branding.hospital_address,
            hospital_phone=branding.hospital_phone,
            hospital_email=branding.hospital_email,
            hospital_website=branding.hospital_website,
            logo_data_uri=branding.logo_data_uri,
            logo_base64=branding.logo_base64,
            is_nabh_accredited=branding.is_nabh_accredited,
            accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
            prescription_number=prescription.prescription_number or "-",
            created_str=created_str,
            downloaded_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
            doctor_name=doctor_name,
            doctor_spec_qual=doctor_spec_qual,
            department_name=department_name,
            doctor_license=doctor_license,
            patient_name=patient_name,
            patient_code=patient_code,
            patient_gender_age=patient_gender_age,
            patient_phone=patient_phone,
            patient_allergies=patient_allergies,
            items=formatted_items,
            instructions_text=instructions_text,
        )

        try:
            pdf_bytes = html_to_pdf(html_content)
        except Exception as exc:
            import logging
            logging.getLogger(__name__).error("PDF conversion failed for prescription %s: %s", prescription.prescription_number, exc)
            raise HTTPException(status_code=500, detail="Prescription PDF generation failed")

        if user_id:
            await self.audit_repo.create("download", "pharmacy_prescription", user_id=user_id, resource_id=str(prescription.id))

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="prescription_{prescription.prescription_number}.pdf"',
                "Access-Control-Expose-Headers": "Content-Disposition",
            },
        )

    # --- Suppliers ---
    async def create_supplier(self, data: SupplierCreate, user_id: int, current_user=None, hospital_id: int | None = None) -> SupplierResponse:
        from app.core.dependencies import validate_tenant_body_match
        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        if data.phone:
            existing_phone = await self.supplier_repo.get_by_phone(data.phone, hospital_id=hospital_id)
            if existing_phone:
                raise ConflictException("Supplier with this phone number already exists")

        if data.email:
            existing_email = await self.supplier_repo.get_by_email(data.email, hospital_id=hospital_id)
            if existing_email:
                raise ConflictException("Supplier with this email already exists")

        if data.gst_number:
            existing_gst = await self.supplier_repo.get_by_gst(data.gst_number, hospital_id=hospital_id)
            if existing_gst:
                raise ConflictException("Supplier with this GST number already exists")

        supplier_data = data.model_dump()
        supplier_data["hospital_id"] = hospital_id
        supplier = Supplier(**supplier_data)
        supplier = await self.supplier_repo.create(supplier)
        await self.audit_repo.create("create", "pharmacy_supplier", user_id=user_id, resource_id=str(supplier.id))
        return SupplierResponse.model_validate(supplier)

    async def list_suppliers(self, page: int = 1, size: int = 20, current_user=None):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.supplier_repo.list_all(skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.supplier_repo.count_all(hospital_id=hospital_id)
        return build_paginated_result([SupplierResponse.model_validate(s) for s in items], total, page, size)


    async def get_supplier(self, supplier_id: int, current_user=None) -> SupplierResponse:
        hospital_id = resolve_tenant_id(current_user)
        supplier = await self.supplier_repo.get_by_id(supplier_id, hospital_id=hospital_id)

        if not supplier:
            raise NotFoundException("Supplier not found")

        return SupplierResponse.model_validate(supplier)

    async def update_supplier(self, supplier_id: int, data: SupplierUpdate, user_id: int, current_user=None, hospital_id: int | None = None) -> SupplierResponse:
        from app.core.dependencies import validate_tenant_body_match
        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        supplier = await self.supplier_repo.get_by_id(supplier_id, hospital_id=hospital_id)

        if not supplier:
            raise NotFoundException("Supplier not found")

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(supplier, key, value)

        supplier = await self.supplier_repo.update(supplier)
        await self.audit_repo.create(
            "update",
            "pharmacy_supplier",
             user_id=user_id,
             resource_id=str(supplier.id),
        )

        return SupplierResponse.model_validate(supplier)

    async def delete_supplier(self, supplier_id: int, user_id: int, current_user=None, hospital_id: int | None = None) -> None:
        hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        supplier = await self.supplier_repo.get_by_id(supplier_id, hospital_id=hospital_id)

        if not supplier:
            raise NotFoundException("Supplier not found")

        await self.supplier_repo.soft_delete(supplier)
        await self.audit_repo.create(
            "delete",
            "pharmacy_supplier",
            user_id=user_id,
            resource_id=str(supplier.id),
        )
    # --- Purchases ---
    async def create_purchase(self, data: PurchaseCreate, user_id: int, current_user=None, hospital_id: int | None = None) -> PurchaseResponse:
        from app.core.dependencies import validate_tenant_body_match
        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        # Validate Supplier
        supplier = await self.supplier_repo.get_by_id(data.supplier_id, hospital_id=hospital_id)
        if not supplier:
            raise NotFoundException(f"Supplier with ID {data.supplier_id} not found")

        total = 0.0
        purchase_items: list[PurchaseItem] = []
        for item_data in data.items:
            # Validate Medicine
            medicine = await self.medicine_repo.get_by_id(item_data.medicine_id, hospital_id=hospital_id)
            if not medicine:
                raise NotFoundException(f"Medicine with ID {item_data.medicine_id} not found")

            line_total = round(item_data.quantity * item_data.unit_price, 2)
            total += line_total
            purchase_items.append(PurchaseItem(
                medicine_id=item_data.medicine_id,
                quantity=item_data.quantity,
                unit_price=item_data.unit_price,
                expiry_date=item_data.expiry_date,
                line_total=line_total,
            ))
        is_received_status = bool(
            data.status and data.status.strip().lower() in ("delivered", "received")
        )
        purchase = Purchase(
            purchase_number=generate_purchase_number(),
            supplier_id=data.supplier_id,
            hospital_id=hospital_id,
            total_amount=total,
            ordered_at=utc_now(),
            notes=data.notes,
            status=PurchaseStatus.RECEIVED if is_received_status else (data.status or "Pending"),
            created_by=user_id,
        )
        purchase = await self.purchase_repo.create(purchase, purchase_items)

        purchase = await self.purchase_repo.get_by_id(purchase.id, hospital_id=hospital_id)
        if is_received_status:
            purchase = await self._process_stock_receipt(purchase, user_id, current_user=current_user)

        purchase = await self.purchase_repo.get_by_id(purchase.id, hospital_id=hospital_id)
        await self.audit_repo.create("create", "pharmacy_purchase", user_id=user_id, resource_id=str(purchase.id))

        from app.services.transaction_history_service import TransactionHistoryService
        await TransactionHistoryService(self.db).create_event(
            event_type="EXPENSE_RECORDED",
            reference_no=purchase.purchase_number,
            description=f"Pharmacy Purchase: {purchase.purchase_number}",
            amount=purchase.total_amount,
            source_module="pharmacy_purchases",
            source_id=purchase.id,
            status="completed",
            user_id=user_id,
            hospital_id=hospital_id,
        )

        if not is_received_status:
            await self._notify_pharmacists_safe(
                hospital_id=hospital_id or getattr(purchase, "hospital_id", None),
                title="New Purchase Order Created",
                message=(
                    f"Purchase order {purchase.purchase_number} "
                    f"(₹{purchase.total_amount or 0:,.2f}) created."
                ),
                notification_type="PURCHASE_ORDER_CREATED",
                reference_type="PURCHASE_ORDER",
                reference_id=purchase.id,
                priority="NORMAL",
            )

        return self._purchase_response(purchase)

    async def list_purchases(self, page: int = 1, size: int = 20, current_user=None) -> PurchaseListResponse:
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.purchase_repo.list_all(skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.purchase_repo.count_all(hospital_id=hospital_id)
        summary_stats = await self.purchase_repo.get_summary_stats(hospital_id=hospital_id)

        pages = math.ceil(total / size) if size > 0 else 0

        summary = PurchaseSummary(
            total_orders=summary_stats["total_orders"],
            pending_orders=summary_stats["pending_orders"],
            completed_orders=summary_stats["completed_orders"],
            total_spent=summary_stats["total_spent"],
        )

        return PurchaseListResponse(
            items=[self._purchase_response(p) for p in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            summary=summary,
        )

    def _purchase_response(self, purchase: Purchase) -> PurchaseResponse:
        items_resp = []
        for i in purchase.items:
            items_resp.append(PurchaseItemResponse(
                id=i.id,
                purchase_id=i.purchase_id,
                medicine_id=i.medicine_id,
                quantity=i.quantity or 0,
                unit_price=i.unit_price or 0.0,
                expiry_date=i.expiry_date,
                line_total=i.line_total or 0.0,
                created_at=i.created_at or utc_now(),
                updated_at=i.updated_at or utc_now()
            ))

        resp = PurchaseResponse(
            id=purchase.id,
            purchase_number=purchase.purchase_number or "",
            supplier_id=purchase.supplier_id,
            total_amount=purchase.total_amount or 0.0,
            status=purchase.status or "Pending",
            ordered_at=purchase.ordered_at or purchase.created_at or utc_now(),
            received_at=purchase.received_at,
            notes=purchase.notes,
            created_by=purchase.created_by,
            received_by=purchase.received_by,
            items=items_resp,
            created_at=purchase.created_at or utc_now()
        )
        return resp

    async def get_purchase(self, purchase_id: int, current_user=None) -> PurchaseResponse:
        hospital_id = resolve_tenant_id(current_user)
        purchase = await self.purchase_repo.get_by_id(purchase_id, hospital_id=hospital_id)

        if not purchase:
            raise NotFoundException("Purchase not found")

        return self._purchase_response(purchase)


    async def update_purchase(
        self,
        purchase_id: int,
        data: PurchaseCreate,
        user_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> PurchaseResponse:
        from app.core.dependencies import validate_tenant_body_match
        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if getattr(data, "hospital_id", None) is not None and target_hospital_id is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)
        hospital_id = target_hospital_id
        purchase = await self.purchase_repo.get_by_id(purchase_id, hospital_id=hospital_id)

        if not purchase:
            raise NotFoundException("Purchase not found")

        purchase.supplier_id = data.supplier_id
        purchase.notes = data.notes
        if data.status:
            allowed_statuses = {PurchaseStatus.ORDERED, PurchaseStatus.RECEIVED, PurchaseStatus.CANCELLED}
            if data.status not in allowed_statuses:
                raise BadRequestException(
                    f"Invalid purchase status. Must be one of: {', '.join(allowed_statuses)}"
                )
            purchase.status = data.status

        purchase = await self.purchase_repo.update(purchase)

        await self.audit_repo.create(
            "update",
            "pharmacy_purchase",
            user_id=user_id,
            resource_id=str(purchase.id),
        )

        # Update transaction history
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        tx_result = await self.db.execute(
            select(TransactionHistory).where(
                TransactionHistory.source_module == "pharmacy_purchases",
                TransactionHistory.source_id == purchase.id,
                TransactionHistory.is_deleted == False
            )
        )
        tx_records = tx_result.scalars().all()
        for tx in tx_records:
            tx.amount = purchase.total_amount
            tx.description = f"Pharmacy Purchase: {purchase.purchase_number}"
            await self.db.flush()

        purchase = await self.purchase_repo.get_by_id(purchase.id, hospital_id=hospital_id)
        return self._purchase_response(purchase)


    async def delete_purchase(self, purchase_id: int, user_id: int, current_user=None, hospital_id: int | None = None) -> None:
        hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        purchase = await self.purchase_repo.get_by_id(purchase_id, hospital_id=hospital_id)

        if not purchase:
            raise NotFoundException("Purchase not found")

        await self.purchase_repo.soft_delete(purchase)

        await self.audit_repo.create(
            "delete",
            "pharmacy_purchase",
            user_id=user_id,
            resource_id=str(purchase.id),
        )

        # Soft delete transaction history
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        tx_result = await self.db.execute(
            select(TransactionHistory).where(
                TransactionHistory.source_module == "pharmacy_purchases",
                TransactionHistory.source_id == purchase.id,
                TransactionHistory.is_deleted == False
            )
        )
        tx_records = tx_result.scalars().all()
        for tx in tx_records:
            tx.is_deleted = True
            tx.deleted_at = utc_now()
            await self.db.flush()

    async def _process_stock_receipt(self, purchase: Purchase, user_id: int, current_user: Any | None = None) -> Purchase:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.inventory_model import Warehouse
        from app.services.stock_movement_service import StockMovementService
        from app.utils.helpers import utc_now

        if purchase.received_at is not None:
            return purchase

        hospital_id = purchase.hospital_id
        if hospital_id is None:
            hospital_id = await self._resolve_hospital_id(current_user, user_id)

        # 1. Lock the purchase for concurrency safety if it has an ID
        if purchase.id:
            try:
                lock_query = select(Purchase).options(selectinload(Purchase.items)).where(Purchase.id == purchase.id)
                if hospital_id is not None:
                    lock_query = lock_query.where(Purchase.hospital_id == hospital_id)
                res = await self.db.execute(lock_query.with_for_update())
                locked = res.scalars().first() if res else None
                if locked:
                    purchase = locked
            except Exception:
                pass

        if getattr(purchase, "is_deleted", False):
            raise NotFoundException("Purchase not found")

        # Double-check idempotency after acquiring row lock
        if purchase.received_at is not None:
            return purchase

        # Ensure items are loaded
        if not purchase.items and purchase.id:
            reloaded = await self.purchase_repo.get_by_id(purchase.id, hospital_id=hospital_id)
            if reloaded and reloaded.items:
                purchase.items = reloaded.items

        # Determine the warehouse. In this architecture, we use the PHARMACY warehouse
        warehouse_id = None
        try:
            wh_query = select(Warehouse.id).where(Warehouse.code == "PHARMACY")
            if hospital_id is not None:
                wh_query = wh_query.where(Warehouse.hospital_id == hospital_id)
            wh_res = await self.db.execute(wh_query)
            warehouse_id = wh_res.scalar() if wh_res else None
        except Exception:
            pass

        purchase.status = PurchaseStatus.RECEIVED
        purchase.received_at = utc_now()
        purchase.received_by = user_id

        # Phase 4 Stock Movement: Process items and integrate with Ledger
        for item in purchase.items or []:
            medicine = await self.medicine_repo.get_by_id_for_update(item.medicine_id, hospital_id=hospital_id)
            if not medicine:
                medicine = await self.medicine_repo.get_by_id(item.medicine_id, hospital_id=hospital_id)

            if medicine and getattr(medicine, "inventory_item_id", None) and warehouse_id:
                await StockMovementService.create_movement(
                    db=self.db,
                    item_id=medicine.inventory_item_id,
                    warehouse_id=warehouse_id,
                    transaction_type="PURCHASE_RECEIPT",
                    direction="IN",
                    quantity=item.quantity,
                    batch_id=None,
                    unit_cost=item.unit_price,
                    reference_type="PHARMACY_PURCHASE_RECEIPT",
                    reference_id=purchase.id,
                    notes=f"Received from purchase {purchase.purchase_number}",
                    performed_by=user_id,
                )

            # Moving Weighted Average Cost (WAC) update and stock update
            if medicine:
                old_stock = medicine.stock_quantity or 0
                old_avg_cost = medicine.average_unit_cost
                received_qty = item.quantity or 0
                purchase_unit_cost = float(item.unit_price or 0.0)

                if old_stock <= 0 or old_avg_cost is None:
                    new_avg_cost = purchase_unit_cost
                else:
                    total_qty = old_stock + received_qty
                    if total_qty > 0:
                        new_avg_cost = round(
                            ((old_stock * float(old_avg_cost)) + (received_qty * purchase_unit_cost)) / total_qty,
                            4
                        )
                    else:
                        new_avg_cost = purchase_unit_cost

                medicine.average_unit_cost = new_avg_cost
                medicine.stock_quantity = old_stock + received_qty
                await self.db.flush()

        await self.purchase_repo.update(purchase)

        await self.audit_repo.create(
            "receive",
            "pharmacy_purchase",
            user_id=user_id,
            resource_id=str(purchase.id),
        )

        await self._notify_pharmacists_safe(
            hospital_id=hospital_id or getattr(purchase, "hospital_id", None),
            title="Purchase Order Received",
            message=f"Purchase order {purchase.purchase_number} has been received and stock updated.",
            notification_type="PURCHASE_ORDER_RECEIVED",
            reference_type="PURCHASE_ORDER",
            reference_id=purchase.id,
            priority="NORMAL",
        )

        today = get_today_ist()
        for item in purchase.items or []:
            exp_date = getattr(item, "expiry_date", None)
            if exp_date:
                if isinstance(exp_date, datetime):
                    exp_date = exp_date.date()
                days_left = (exp_date - today).days
                if days_left <= 30:
                    status_msg = f"expired on {exp_date}" if days_left < 0 else f"expires in {days_left} day(s) on {exp_date}"
                    await self._notify_pharmacists_safe(
                        hospital_id=hospital_id or getattr(purchase, "hospital_id", None),
                        title="Medicine Expiry Alert (PO Received)",
                        message=f"Item in PO {purchase.purchase_number} (Medicine ID: {item.medicine_id}) {status_msg}.",
                        notification_type="MEDICINE_EXPIRY_ALERT",
                        reference_type="PURCHASE_ORDER",
                        reference_id=purchase.id,
                        priority="HIGH",
                    )

        await self.db.flush()
        reloaded = await self.purchase_repo.get_by_id(purchase.id)
        return reloaded or purchase

    async def receive_purchase_order(
        self,
        purchase_order_id: int,
        current_user,
        hospital_id: int | None = None,
    ) -> PurchaseResponse:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from app.models.pharmacy_model import Purchase
        from app.core.dependencies import resolve_tenant_id

        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        hospital_id = target_hospital_id

        # 1. Lock the purchase for concurrency safety
        purchase = None
        try:
            stmt = select(Purchase).options(selectinload(Purchase.items)).where(Purchase.id == purchase_order_id, Purchase.is_deleted.is_(False))
            if hospital_id is not None:
                stmt = stmt.where(Purchase.hospital_id == hospital_id)
            res = await self.db.execute(stmt.with_for_update())
            purchase = res.scalars().first() if res else None
        except Exception:
            pass

        if not purchase:
            purchase = await self.purchase_repo.get_by_id(purchase_order_id, hospital_id=hospital_id)

        if not purchase:
            raise NotFoundException("Purchase not found")

        if getattr(purchase, "is_deleted", False):
            raise NotFoundException("Purchase not found")

        current_status = purchase.status.lower() if purchase.status else ""
        if current_status in ("received", "delivered") or purchase.received_at is not None:
            raise BadRequestException("Purchase Order already received")

        allowed_statuses = {
            "ordered",
            "pending",
            "partially_received",
            "draft",
            "in transit",   # space-separated variant (e.g. DB value "In Transit")
            "in_transit",   # underscore variant (e.g. DB value "in_transit")
        }
        if current_status not in allowed_statuses:
            raise BadRequestException("Invalid Purchase Order status")

        user_id = current_user.id if hasattr(current_user, "id") else int(current_user)
        purchase = await self._process_stock_receipt(purchase, user_id, current_user=current_user)
        return self._purchase_response(purchase)

    async def get_sales_report(self, period: str = "all", current_user=None) -> SalesReport:
        from datetime import timedelta
        from app.core.exceptions import BadRequestException

        if not period or period.strip() == "":
            period = "all"

        valid_periods = {"daily", "weekly", "monthly", "yearly", "all", "overall"}
        if period not in valid_periods:
            raise BadRequestException(
                f"Invalid period parameter. Allowed values: {', '.join(sorted(valid_periods))}"
            )

        hospital_id = resolve_tenant_id(current_user)
        now = utc_now()
        start = None
        if period == "daily":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif period == "weekly":
            start = now - timedelta(days=7)
        elif period == "monthly":
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif period == "yearly":
            start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        elif period in ("all", "overall"):
            start = None

        data = await self.invoice_repo.get_sales_report(start, now, hospital_id=hospital_id)
        return SalesReport(period=period, **data)

    async def get_dashboard_summary(
        self,
        time_filter: str = "7_days",
        start_date: date | None = None,
        end_date: date | None = None,
        current_user=None,
    ) -> PharmacyDashboardResponse:
        start_dt, end_dt = self.get_date_range(time_filter, start_date, end_date)
        return await self.get_dashboard_overview(time_filter=time_filter, start_dt=start_dt, end_dt=end_dt, current_user=current_user)

    async def get_dashboard_overview(
        self,
        time_filter: str = "7_days",
        start_dt: Optional[datetime] = None,
        end_dt: Optional[datetime] = None,
        current_user=None,
    ) -> PharmacyDashboardResponse:
        from datetime import timezone, timedelta, time, date as dt_date
        from sqlalchemy import select, func, or_, cast, Date
        from sqlalchemy.orm import selectinload
        from app.utils.helpers import get_today_ist

        today_ist = get_today_ist()
        hospital_id = resolve_tenant_id(current_user)

        # 1. Total Medicines (active, created in period if filtered)
        total_medicines_query = select(func.count(Medicine.id)).where(
            Medicine.is_deleted.is_(False),
            Medicine.is_active.is_(True)
        )
        if hospital_id is not None:
            total_medicines_query = total_medicines_query.where(Medicine.hospital_id == hospital_id)
        total_medicines = (await self.db.scalar(total_medicines_query)) or 0

        # 2. Low Stock Alerts (Medicine.stock_quantity <= Medicine.reorder_level, created in period if filtered)
        low_stock_query = select(func.count(Medicine.id)).where(
            Medicine.is_deleted.is_(False),
            Medicine.is_active.is_(True),
            Medicine.stock_quantity <= Medicine.reorder_level
        )
        if hospital_id is not None:
            low_stock_query = low_stock_query.where(Medicine.hospital_id == hospital_id)
        low_stock_alerts = (await self.db.scalar(low_stock_query)) or 0

        # 3. Expired Alerts (Medicine.expiry_date in period or near expiry, stock_quantity > 0)
        expired_alerts_query = select(func.count(Medicine.id)).where(
            Medicine.is_deleted.is_(False),
            Medicine.is_active.is_(True),
            Medicine.stock_quantity > 0,
            Medicine.expiry_date.isnot(None),
        )
        threshold_date = today_ist + timedelta(days=30)
        expired_alerts_query = expired_alerts_query.where(Medicine.expiry_date <= threshold_date)
        if hospital_id is not None:
            expired_alerts_query = expired_alerts_query.where(Medicine.hospital_id == hospital_id)
        expired_alerts = (await self.db.scalar(expired_alerts_query)) or 0

        # Expired medicines count (strictly expired in period)
        expired_medicines_query = select(func.count(Medicine.id)).where(
            Medicine.is_deleted.is_(False),
            Medicine.is_active.is_(True),
            Medicine.stock_quantity > 0,
            Medicine.expiry_date.isnot(None),
        )
        expired_medicines_query = expired_medicines_query.where(Medicine.expiry_date < today_ist)
        if hospital_id is not None:
            expired_medicines_query = expired_medicines_query.where(Medicine.hospital_id == hospital_id)
        expired_medicines_alerts = (await self.db.scalar(expired_medicines_query)) or 0

        # Convert IST boundary to UTC boundary for MySQL created_at (which is stored in UTC)
        start_utc = (start_dt - timedelta(hours=5, minutes=30)) if start_dt else None
        end_utc = (end_dt - timedelta(hours=5, minutes=30)) if end_dt else None

        # 4. Period Sales (Today Sales / Period Sales for selected filter)
        today_sales_query = select(func.coalesce(func.sum(PharmacyInvoice.total_amount), 0.0)).where(
            PharmacyInvoice.is_deleted.is_(False),
            PharmacyInvoice.status != "cancelled",
        )
        if hospital_id is not None:
            today_sales_query = today_sales_query.where(PharmacyInvoice.hospital_id == hospital_id)
        if start_utc:
            today_sales_query = today_sales_query.where(PharmacyInvoice.created_at >= start_utc)
        if end_utc:
            today_sales_query = today_sales_query.where(PharmacyInvoice.created_at <= end_utc)
        today_sales = (await self.db.scalar(today_sales_query)) or 0.0

        # Subtext for period sales
        tf = (time_filter or "").lower()
        if tf == "today":
            today_sales_subtext = "Today's sales"
        elif tf in ("7_days", "last_7_days", "week", "this_week"):
            today_sales_subtext = "Last 7 days sales"
        elif tf in ("30_days", "last_30_days"):
            today_sales_subtext = "Last 30 days sales"
        elif tf in ("month", "month_to_date", "this_month"):
            today_sales_subtext = "Month to date sales"
        elif tf in ("3_month", "3_months", "90_days"):
            today_sales_subtext = "Last 3 months sales"
        elif tf in ("6_month", "6_months", "180_days"):
            today_sales_subtext = "Last 6 months sales"
        elif tf in ("1_year", "year", "12_months", "365_days"):
            today_sales_subtext = "Last 1 year sales"
        elif tf in ("overall", "all", "all_time"):
            today_sales_subtext = "Overall sales"
        elif start_dt and end_dt:
            today_sales_subtext = f"Sales ({start_dt.strftime('%d %b %Y')} - {end_dt.strftime('%d %b %Y')})"
        else:
            today_sales_subtext = "Paid invoices only"

        # 5. Monthly Sales (Invoice/billing amount for month of selected period or current month)
        target_month_date = end_dt.date() if end_dt else (start_dt.date() if start_dt else today_ist)
        month_start = datetime.combine(target_month_date.replace(day=1), time.min)
        if month_start.month == 12:
            next_month_start = month_start.replace(year=month_start.year + 1, month=1)
        else:
            next_month_start = month_start.replace(month=month_start.month + 1)

        month_start_utc = month_start - timedelta(hours=5, minutes=30)
        next_month_start_utc = next_month_start - timedelta(hours=5, minutes=30)

        monthly_sales_query = select(func.coalesce(func.sum(PharmacyInvoice.total_amount), 0.0)).where(
            PharmacyInvoice.is_deleted.is_(False),
            PharmacyInvoice.status != "cancelled",
            PharmacyInvoice.created_at >= month_start_utc,
            PharmacyInvoice.created_at < next_month_start_utc,
        )
        if hospital_id is not None:
            monthly_sales_query = monthly_sales_query.where(PharmacyInvoice.hospital_id == hospital_id)

        monthly_sales = (await self.db.scalar(monthly_sales_query)) or 0.0

        if target_month_date.month != today_ist.month or target_month_date.year != today_ist.year:
            monthly_sales_subtext = f"{month_start.strftime('%B %Y')} revenue"
        else:
            monthly_sales_subtext = "Current month revenue"

        # 6. Pending Purchases (Count status: Pending, Ordered)
        pending_purchases_query = select(func.count(Purchase.id)).where(
            Purchase.status.in_(["Pending", "Ordered"])
        )
        if hospital_id is not None:
            pending_purchases_query = pending_purchases_query.where(Purchase.hospital_id == hospital_id)
        pending_purchases = (await self.db.scalar(pending_purchases_query)) or 0

        # 7. Total Suppliers (Count active suppliers)
        total_suppliers_query = select(func.count(Supplier.id)).where(
            Supplier.is_deleted.is_(False)
        )
        if hospital_id is not None:
            total_suppliers_query = total_suppliers_query.where(Supplier.hospital_id == hospital_id)
        total_suppliers = (await self.db.scalar(total_suppliers_query)) or 0

        # 8. Prescriptions (Count active prescriptions pending to be dispensed)
        prescriptions_query = select(func.count(Prescription.id)).where(
            Prescription.is_deleted.is_(False),
            Prescription.status == "pending"
        )
        if hospital_id is not None:
            prescriptions_query = prescriptions_query.where(Prescription.hospital_id == hospital_id)
        prescriptions = (await self.db.scalar(prescriptions_query)) or 0

        # 9. Low Stock Items (All low stock medicines ordered by stock ascending)
        low_stock_items_query = (
            select(Medicine)
            .where(
                Medicine.is_deleted.is_(False),
                Medicine.is_active.is_(True),
                Medicine.stock_quantity <= Medicine.reorder_level
            )
        )
        if hospital_id is not None:
            low_stock_items_query = low_stock_items_query.where(Medicine.hospital_id == hospital_id)
        low_stock_items_query = low_stock_items_query.order_by(Medicine.stock_quantity.asc())
        low_stock_res = await self.db.execute(low_stock_items_query)
        low_stock_items = [
            {
                "medicine_id": m.id,
                "medicine_name": m.name,
                "current_stock": m.stock_quantity,
                "minimum_stock": m.reorder_level,
                # Backward compatibility fields
                "id": m.id,
                "name": m.name,
                "stock_quantity": m.stock_quantity,
                "reorder_level": m.reorder_level,
                "unit": m.unit or "Unit",
                "status_label": f"{m.stock_quantity} Left" if m.stock_quantity > 0 else "Out of Stock"
            }
            for m in low_stock_res.scalars().all()
        ]

        # 10. Today Sales Trend (Hourly sales for today in IST)
        today_start_ist = datetime.combine(today_ist, time.min)
        tomorrow_start_ist = today_start_ist + timedelta(days=1)
        today_start_utc = today_start_ist - timedelta(hours=5, minutes=30)
        tomorrow_start_utc = tomorrow_start_ist - timedelta(hours=5, minutes=30)
        today_trend_query = (
            select(
                PharmacyInvoice.created_at,
                PharmacyInvoice.total_amount
            )
            .where(
                PharmacyInvoice.is_deleted.is_(False),
                PharmacyInvoice.status != "cancelled",
                PharmacyInvoice.created_at >= today_start_utc,
                PharmacyInvoice.created_at < tomorrow_start_utc
            )
        )
        if hospital_id is not None:
            today_trend_query = today_trend_query.where(PharmacyInvoice.hospital_id == hospital_id)
        today_trend_res = await self.db.execute(today_trend_query)
        hourly_totals: dict[int, float] = {}
        for inv_created, inv_amt in today_trend_res.all():
            if inv_created:
                ist_dt = inv_created + timedelta(hours=5, minutes=30)
                hr_val = ist_dt.hour
                hourly_totals[hr_val] = hourly_totals.get(hr_val, 0.0) + float(inv_amt or 0.0)
        today_sales_trend = [
            {
                "hour": f"{hr_val:02d}",
                "amount": round(hourly_totals[hr_val], 2),
                "label": f"{hr_val:02d}:00"
            }
            for hr_val in sorted(hourly_totals.keys())
        ]

        # 11. Monthly Sales Trend (Daily sales for selected period/current month in IST)
        monthly_trend_query = (
            select(
                PharmacyInvoice.created_at,
                PharmacyInvoice.total_amount
            )
            .where(
                PharmacyInvoice.is_deleted.is_(False),
                PharmacyInvoice.status != "cancelled",
            )
        )
        if hospital_id is not None:
            monthly_trend_query = monthly_trend_query.where(PharmacyInvoice.hospital_id == hospital_id)
        if start_utc:
            monthly_trend_query = monthly_trend_query.where(PharmacyInvoice.created_at >= start_utc)
        if end_utc:
            monthly_trend_query = monthly_trend_query.where(PharmacyInvoice.created_at <= end_utc)

        monthly_trend_res = await self.db.execute(monthly_trend_query)
        daily_totals: dict[str, float] = {}
        for inv_created, inv_amt in monthly_trend_res.all():
            if inv_created:
                ist_date_str = (inv_created + timedelta(hours=5, minutes=30)).strftime("%Y-%m-%d")
                daily_totals[ist_date_str] = daily_totals.get(ist_date_str, 0.0) + float(inv_amt or 0.0)
        monthly_sales_trend = [
            {
                "date": dt_str,
                "amount": round(daily_totals[dt_str], 2),
                "label": dt_str
            }
            for dt_str in sorted(daily_totals.keys())
        ]

        today_sales = round(float(today_sales or 0.0), 2)
        monthly_sales = round(float(monthly_sales or 0.0), 2)
        status_mix_raw = await self.dashboard_repo.get_inventory_status_mix(reference_date=today_ist, start_dt=start_utc, end_dt=end_utc, hospital_id=hospital_id)
        inventory_status_mix = InventoryStatusMix(**status_mix_raw)

        total_mix = (
            inventory_status_mix.expiring_soon
            + inventory_status_mix.in_stock
            + inventory_status_mix.low_stock
            + inventory_status_mix.out_of_stock
        )
        if total_mix > 0:
            in_stock_pct = round((inventory_status_mix.in_stock / total_mix) * 100, 2)
            low_stock_pct = round((inventory_status_mix.low_stock / total_mix) * 100, 2)
            out_of_stock_pct = round((inventory_status_mix.out_of_stock / total_mix) * 100, 2)
            expiring_soon_pct = round((inventory_status_mix.expiring_soon / total_mix) * 100, 2)
        else:
            in_stock_pct = 0.0
            low_stock_pct = 0.0
            out_of_stock_pct = 0.0
            expiring_soon_pct = 0.0

        inventory_health_progress = InventoryHealthProgress(
            in_stock=in_stock_pct,
            low_stock=low_stock_pct,
            out_of_stock=out_of_stock_pct,
            expiring_soon=expiring_soon_pct,
        )

        return PharmacyDashboardResponse(
            total_medicines=total_medicines,
            low_stock_alerts=low_stock_alerts,
            expired_alerts=expired_alerts,
            today_sales=today_sales,
            today_sales_subtext=today_sales_subtext,
            monthly_sales=monthly_sales,
            monthly_sales_subtext=monthly_sales_subtext,
            pending_purchases=pending_purchases,
            total_suppliers=total_suppliers,
            prescriptions_count=prescriptions,
            expired_medicines_alerts=expired_medicines_alerts,
            low_stock_items=low_stock_items,
            today_sales_trend=today_sales_trend,
            monthly_sales_trend=monthly_sales_trend,
            inventory_status_mix=inventory_status_mix,
            inventory_health_progress=inventory_health_progress,
        )

    async def get_analytics_trends(
        self,
        year: Optional[int] = None,
        days: int = 30,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
        current_user: Any = None,
    ) -> PharmacyAnalyticsTrendsResponse:
        from app.utils.helpers import get_today_ist
        today = get_today_ist()
        resolved_year = year or today.year
        hospital_id = resolve_tenant_id(current_user)

        # 1. Daily sales trend
        if not start_date or not end_date:
            resolved_end_date = today
            resolved_start_date = today - timedelta(days=max(1, days) - 1)
        else:
            resolved_start_date = start_date
            resolved_end_date = end_date

        daily_trend_raw = await self.dashboard_repo.get_daily_sales_trend_range(
            start_date=resolved_start_date,
            end_date=resolved_end_date,
            hospital_id=hospital_id,
        )
        daily_sales_trend = [DailySalesTrendItem(**item) for item in daily_trend_raw]

        # 2. Monthly sales trend
        monthly_trend_raw = await self.dashboard_repo.get_monthly_sales_trend_year(
            year=resolved_year,
            hospital_id=hospital_id,
        )
        monthly_sales_trend = [MonthlySalesTrendItem(**item) for item in monthly_trend_raw]

        # 3. Medicine category analysis
        category_analysis_raw = await self.dashboard_repo.get_medicine_category_analysis(
            hospital_id=hospital_id,
        )
        medicine_category_analysis = [MedicineCategoryAnalysisItem(**item) for item in category_analysis_raw]

        # 4. Inventory status distribution
        status_mix_raw = await self.dashboard_repo.get_inventory_status_mix(
            reference_date=today,
            hospital_id=hospital_id,
        )
        in_stock = status_mix_raw.get("in_stock", 0)
        low_stock = status_mix_raw.get("low_stock", 0)
        out_of_stock = status_mix_raw.get("out_of_stock", 0)
        expiring_soon = status_mix_raw.get("expiring_soon", 0)
        total_medicines = in_stock + low_stock + out_of_stock + expiring_soon

        if total_medicines > 0:
            in_stock_pct = round((in_stock / total_medicines) * 100, 2)
            low_stock_pct = round((low_stock / total_medicines) * 100, 2)
            out_of_stock_pct = round((out_of_stock / total_medicines) * 100, 2)
            expiring_soon_pct = round((expiring_soon / total_medicines) * 100, 2)
        else:
            in_stock_pct = 0.0
            low_stock_pct = 0.0
            out_of_stock_pct = 0.0
            expiring_soon_pct = 0.0

        inventory_status_distribution = InventoryStatusDistribution(
            in_stock=in_stock,
            low_stock=low_stock,
            out_of_stock=out_of_stock,
            expiring_soon=expiring_soon,
            total_medicines=total_medicines,
            in_stock_percentage=in_stock_pct,
            low_stock_percentage=low_stock_pct,
            out_of_stock_percentage=out_of_stock_pct,
            expiring_soon_percentage=expiring_soon_pct,
        )

        # 5. Yearly revenue trend
        yearly_trend_raw = await self.dashboard_repo.get_yearly_revenue_trend(
            current_year=resolved_year,
            years_back=5,
            hospital_id=hospital_id,
        )
        yearly_revenue_trend = [YearlyRevenueTrendItem(**item) for item in yearly_trend_raw]

        return PharmacyAnalyticsTrendsResponse(
            year=resolved_year,
            daily_sales_trend=daily_sales_trend,
            monthly_sales_trend=monthly_sales_trend,
            medicine_category_analysis=medicine_category_analysis,
            inventory_status_distribution=inventory_status_distribution,
            yearly_revenue_trend=yearly_revenue_trend,
        )

    async def get_inventory_overview(self, current_user=None) -> PharmacyInventoryOverviewResponse:
        from app.utils.helpers import get_today_ist
        today = get_today_ist()
        hospital_id = resolve_tenant_id(current_user)
        counts = await self.medicine_repo.get_inventory_counts(reference_date=today, hospital_id=hospital_id)
        daily_deductions = await self.invoice_repo.get_daily_stock_deductions(hospital_id=hospital_id)
        most_selling = await self.invoice_repo.get_most_selling_medicines(hospital_id=hospital_id)
        date_wise = await self.invoice_repo.get_date_wise_medicines(hospital_id=hospital_id)

        return PharmacyInventoryOverviewResponse(
            **counts,
            daily_stock_deductions=daily_deductions,
            most_selling_medicines=most_selling,
            date_wise_medicines=date_wise
        )

    async def generate_medicine_bulk_template(self) -> BytesIO:
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Medicines Template"

        headers = [
            "name", "generic_name", "category", "barcode", "batch_number",
            "expiry_date", "manufacturer", "unit", "unit_price",
            "stock_quantity", "reorder_level", "description"
        ]
        ws.append(headers)

        # Add a valid sample medicine row
        sample_row = [
            "Paracetamol", "Acetaminophen", "Analgesics", "8901234567890", "BATCH-001",
            "2028-12-31", "Nexa Pharma", "Tablets", 5.5, 100, 10,
            "Take one tablet as directed by physician"
        ]
        ws.append(sample_row)

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_medicines_from_excel(
        self,
        file,
        user_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> dict:
        from io import BytesIO
        import openpyxl
        from datetime import date, datetime
        from pydantic import ValidationError
        from app.schemas.pharmacy_schema import MedicineCreate
        from app.models.pharmacy_model import Medicine
        from app.core.exceptions import ConflictException

        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant context is required for bulk medicine upload.")
        hospital_id = target_hospital_id

        content = await file.read()
        try:
            wb = openpyxl.load_workbook(BytesIO(content), data_only=True)
            ws = wb.active
        except Exception as e:
            raise BadRequestException(f"Invalid Excel file format: {str(e)}")

        if not ws:
            raise BadRequestException("The uploaded Excel workbook contains no active worksheet")

        # Extract headers from the first row
        headers = [str(cell.value).strip().lower() for cell in ws[1] if cell.value is not None]
        required_headers = {"name", "category", "unit"}
        missing_headers = required_headers - set(headers)
        if missing_headers:
            raise BadRequestException(f"Missing required columns in Excel: {', '.join(missing_headers)}")

        total_rows = 0
        created = 0
        failed = 0
        errors = []

        # We will track barcodes processed in this batch to prevent duplicate barcode insert within the same file
        batch_barcodes = set()

        # Iterate through rows starting from row 2
        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            # Check if the row is completely empty/None
            if all(cell is None for cell in row):
                continue

            total_rows += 1
            row_dict = {}
            for header, val in zip(headers, row):
                # normalize empty/None values
                if val is None or str(val).strip() == "":
                    row_dict[header] = None
                else:
                    row_dict[header] = val

            try:
                async with self.db.begin_nested():
                    # Pre-processing/normalization for the schema:
                    # 1. Barcode: handle float numeric representations safely (e.g. 1234567890123.0 -> "1234567890123")
                    barcode_raw = row_dict.get("barcode")
                    if barcode_raw is not None:
                        if isinstance(barcode_raw, float):
                            # Convert float to int string without adding padding/zeros or removing digits
                            barcode_raw = str(int(barcode_raw))
                        else:
                            barcode_raw = str(barcode_raw).strip()
                        row_dict["barcode"] = barcode_raw

                    # 2. Expiry date: handle datetime.datetime or datetime.date objects from Excel cells
                    expiry_raw = row_dict.get("expiry_date")
                    if expiry_raw is not None:
                        if isinstance(expiry_raw, (datetime, date)):
                            row_dict["expiry_date"] = expiry_raw.strftime("%Y-%m-%d")
                        else:
                            row_dict["expiry_date"] = str(expiry_raw).strip()

                    # 3. Numeric values: unit_price, stock_quantity, reorder_level
                    price_raw = row_dict.get("unit_price")
                    if price_raw is not None:
                        try:
                            row_dict["unit_price"] = float(price_raw)
                        except ValueError:
                            pass

                    qty_raw = row_dict.get("stock_quantity")
                    if qty_raw is not None:
                        try:
                            row_dict["stock_quantity"] = int(float(qty_raw))
                        except ValueError:
                            pass

                    reorder_raw = row_dict.get("reorder_level")
                    if reorder_raw is not None:
                        try:
                            row_dict["reorder_level"] = int(float(reorder_raw))
                        except ValueError:
                            pass

                    # Validate using MedicineCreate schema
                    validated_data = MedicineCreate(**row_dict)

                    # Check duplicate barcode in DB and current batch
                    if validated_data.barcode:
                        if validated_data.barcode in batch_barcodes:
                            raise ConflictException("Duplicate barcode in the uploaded file")

                        existing = await self.medicine_repo.get_by_barcode(validated_data.barcode, hospital_id=hospital_id)
                        if existing:
                            raise ConflictException("Medicine with this barcode already exists")

                        batch_barcodes.add(validated_data.barcode)

                    # Create the linked inventory item
                    from app.models.inventory_model import InventoryItem, WarehouseStock, Warehouse
                    sku = generate_medicine_sku()
                    val_dict = validated_data.model_dump()
                    val_dict.pop("hospital_id", None)
                    purchase_cost = val_dict.pop("purchase_cost", None)
                    avg_cost = None
                    if purchase_cost is not None and (validated_data.stock_quantity or 0) > 0:
                        avg_cost = float(purchase_cost)

                    inv_item = InventoryItem(
                        name=validated_data.name,
                        sku=sku,
                        barcode=validated_data.barcode,
                        category=validated_data.category,
                        quantity=validated_data.stock_quantity if validated_data.stock_quantity is not None else 0,
                        unit=validated_data.unit,
                        unit_cost=avg_cost if avg_cost is not None else (validated_data.unit_price or 0.0),
                        reorder_level=validated_data.reorder_level if validated_data.reorder_level is not None else 10,
                        expiry_date=validated_data.expiry_date,
                        hospital_id=hospital_id,
                    )
                    self.db.add(inv_item)
                    await self.db.flush()

                    # Create the medicine
                    medicine = Medicine(
                        hospital_id=hospital_id,
                        sku=sku,
                        inventory_item_id=inv_item.id,
                        average_unit_cost=avg_cost,
                        **val_dict,
                    )
                    medicine = await self.medicine_repo.create(medicine)

                    if hospital_id is not None and (medicine.stock_quantity or 0) > 0:
                        wh_res = await self.db.execute(select(Warehouse.id).where(Warehouse.code == 'PHARMACY', Warehouse.hospital_id == hospital_id, Warehouse.hospital_id.isnot(None)))
                        warehouse_id = wh_res.scalar()
                        if not warehouse_id:
                            wh = Warehouse(
                                name="Pharmacy Warehouse",
                                code="PHARMACY",
                                hospital_id=hospital_id,
                                is_active=True,
                            )
                            self.db.add(wh)
                            await self.db.flush()
                            warehouse_id = wh.id
                        ws = WarehouseStock(
                            warehouse_id=warehouse_id,
                            inventory_item_id=inv_item.id,
                            quantity=medicine.stock_quantity,
                        )
                        self.db.add(ws)
                        if inv_item.warehouse_id is None:
                            inv_item.warehouse_id = warehouse_id
                        await self.db.flush()

                    await self.audit_repo.create("create", "pharmacy", user_id=user_id, resource_id=str(medicine.id))
                    created += 1

            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({"row": row_idx, "error": err_msg})
            except ConflictException as e:
                failed += 1
                errors.append({"row": row_idx, "error": str(e.detail)})
            except Exception as e:
                failed += 1
                errors.append({"row": row_idx, "error": str(e)})

        await self.db.flush()

        if created > 0:
            await self._notify_pharmacists_safe(
                hospital_id=hospital_id,
                title="Medicines Bulk Imported",
                message=f"{created} medicine(s) imported into pharmacy inventory.",
                notification_type="INVENTORY_ITEM_ADDED",
                reference_type="MEDICINE",
                reference_id=None,
                priority="NORMAL",
            )

        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors,
        }

    async def export_medicines(self, format_type: str, current_user=None) -> tuple[BytesIO | bytes, str]:
        from io import BytesIO
        from datetime import datetime, date
        from app.utils.helpers import utc_now
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell

        hospital_id = resolve_tenant_id(current_user)
        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        medicines = await self.medicine_repo.get_all_active(hospital_id=hospital_id)

        if format_type == "excel":
            import openpyxl
            import base64
            import os
            from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Medicines Inventory"

            headers = [
                "Sr. No.", "SKU", "Medicine Name", "Generic Name", "Category", "Barcode", "Batch Number",
                "Expiry Date", "Manufacturer", "Unit", "Unit Price", "Stock Qty.", "Reorder Level", "Description"
            ]
            last_col_letter = get_column_letter(len(headers))
            hdr_row = 5

            # Resolve hospital logo (50 mm width at 96 DPI ≈ 189 px, preserving aspect ratio)
            logo_img = None
            try:
                from openpyxl.drawing.image import Image as XLImage

                logo_source = None
                raw_logo_path = getattr(branding, "logo_path", None)
                raw_data_uri = getattr(branding, "logo_data_uri", None)
                if raw_logo_path and os.path.exists(raw_logo_path):
                    logo_source = raw_logo_path
                elif raw_data_uri and "," in raw_data_uri:
                    b64_part = raw_data_uri.split(",", 1)[1].strip()
                    logo_source = BytesIO(base64.b64decode(b64_part))

                if logo_source is not None:
                    logo_img = XLImage(logo_source)
                    target_w_px = round(50 * 96 / 25.4)  # 50 mm -> ~189 px
                    orig_w = getattr(logo_img, "width", 0) or 0
                    orig_h = getattr(logo_img, "height", 0) or 0
                    if orig_w > 0 and orig_h > 0:
                        scale = target_w_px / orig_w
                        logo_img.width = target_w_px
                        logo_img.height = max(1, int(round(orig_h * scale)))
                    else:
                        logo_img.width = target_w_px
                        logo_img.height = 60
                    ws.add_image(logo_img, "A1")
            except Exception:
                logo_img = None

            # Set row dimensions for header area; expand if needed so logo never overlaps Row 5
            r1_h, r2_h, r3_h, r4_h = 26.0, 22.0, 20.0, 12.0
            if logo_img is not None:
                needed_pt = (logo_img.height * 72.0 / 96.0) + 6.0
                current_pt = r1_h + r2_h + r3_h
                if needed_pt > current_pt:
                    r4_h = max(r4_h, round(needed_pt - current_pt + 6.0, 1))
            ws.row_dimensions[1].height = r1_h
            ws.row_dimensions[2].height = r2_h
            ws.row_dimensions[3].height = r3_h
            ws.row_dimensions[4].height = r4_h

            text_start_col = 2 if logo_img is not None else 1
            text_start_letter = get_column_letter(text_start_col)

            hospital_name = getattr(branding, "hospital_name", None) or "NexaCare Hospital"
            hospital_address = getattr(branding, "hospital_address", None)
            hospital_phone = getattr(branding, "hospital_phone", None)
            hospital_email = getattr(branding, "hospital_email", None)
            hospital_website = getattr(branding, "hospital_website", None)

            # Row 1: Hospital Name
            c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(hospital_name))
            c1.font = Font(size=14, bold=True, color="2563EB")
            c1.alignment = Alignment(horizontal="left", vertical="center")

            # Row 2: Hospital Address + Phone + Email + Website
            sub_info = []
            if hospital_address:
                sub_info.append(hospital_address)
            if hospital_phone:
                sub_info.append(f"Phone: {hospital_phone}")
            if hospital_email:
                sub_info.append(f"Email: {hospital_email}")
            if hospital_website:
                sub_info.append(f"Web: {hospital_website}")
            c2 = ws.cell(row=2, column=text_start_col, value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Pharmacy Management System"))
            c2.font = Font(size=9, italic=True, color="475569")
            c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # Row 3: Export Title + Generated Date + Total Records
            gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            c3 = ws.cell(
                row=3,
                column=text_start_col,
                value=sanitize_excel_cell(f"PHARMACY MEDICINES REPORT  |  Generated At: {gen_time}  |  Total Records: {len(medicines)}"),
            )
            c3.font = Font(size=10, bold=True, color="1E293B")
            c3.alignment = Alignment(horizontal="left", vertical="center")

            # Merge header text across B-<last> (or A-<last> when no logo) so text sits immediately beside Column A logo
            ws.merge_cells(f"{text_start_letter}1:{last_col_letter}1")
            ws.merge_cells(f"{text_start_letter}2:{last_col_letter}2")
            ws.merge_cells(f"{text_start_letter}3:{last_col_letter}3")

            # Row 5: Table Headers (matching Bed Allocation Export styling)
            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=10)
            header_align = Alignment(horizontal="left", vertical="center", wrap_text=True)
            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=hdr_row, column=col_idx, value=sanitize_excel_cell(header))
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align
            ws.row_dimensions[hdr_row].height = 24

            for idx, item in enumerate(medicines, 1):
                row = [
                    sanitize_excel_cell(idx),
                    sanitize_excel_cell(item.sku),
                    sanitize_excel_cell(item.name),
                    sanitize_excel_cell(item.generic_name or ""),
                    sanitize_excel_cell(item.category),
                    sanitize_excel_cell(item.barcode or ""),
                    sanitize_excel_cell(item.batch_number or ""),
                    sanitize_excel_cell(item.expiry_date.strftime("%d-%m-%Y") if isinstance(item.expiry_date, (date, datetime)) else (item.expiry_date or "")),
                    sanitize_excel_cell(item.manufacturer or ""),
                    sanitize_excel_cell(item.unit),
                    sanitize_excel_cell(float(item.unit_price) if item.unit_price is not None else 0.0),
                    sanitize_excel_cell(int(item.stock_quantity) if item.stock_quantity is not None else 0),
                    sanitize_excel_cell(int(item.reorder_level) if item.reorder_level is not None else 0),
                    sanitize_excel_cell(item.description or "")
                ]
                ws.append(row)

            # Styling definitions
            wrap_alignment = Alignment(wrap_text=True, vertical="center")
            center_alignment = Alignment(horizontal="center", vertical="center")
            left_alignment = Alignment(horizontal="left", vertical="center")

            thin_side = Side(style='thin', color='DDDDDD')
            thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
            zebra_fill = PatternFill(start_color="F9FAFB", end_color="F9FAFB", fill_type="solid") # subtle shading

            # Freeze below the table header row
            ws.freeze_panes = f"A{hdr_row + 1}"

            # Enable auto-filter on the table header and data range
            ws.auto_filter.ref = f"A{hdr_row}:N{hdr_row + len(medicines)}"

            # Set custom column widths
            column_widths = {
                1: 8,   # Sr. No.
                2: 20,  # SKU
                3: 22,  # Medicine Name
                4: 22,  # Generic Name
                5: 16,  # Category
                6: 18,  # Barcode
                7: 16,  # Batch Number
                8: 14,  # Expiry Date
                9: 20,  # Manufacturer
                10: 10, # Unit
                11: 13, # Unit Price
                12: 12, # Stock Qty.
                13: 13, # Reorder Level
                14: 30  # Description
            }
            for col_idx, width in column_widths.items():
                ws.column_dimensions[get_column_letter(col_idx)].width = width
            if logo_img is not None:
                ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 8, 28)

            try:
                ws.print_title_rows = "5:5"
                ws.sheet_view.showGridLines = True
                ws.oddFooter.center.text = f"{hospital_name} - Pharmacy Medicines Report | Page &P of &N"
            except Exception:
                pass

            # Apply data row styling, borders and formatting
            for row_idx in range(hdr_row + 1, hdr_row + len(medicines) + 1):
                ws.row_dimensions[row_idx].height = 22
                is_shaded_row = ((row_idx - hdr_row) % 2 == 0) # Alternating rows: first data row white, second shaded
                for col_idx in range(1, 15):
                    cell = ws.cell(row=row_idx, column=col_idx)
                    cell.border = thin_border
                    if is_shaded_row:
                        cell.fill = zebra_fill

                    # Alignments and wrapping
                    # Center: Sr. No. (1), SKU (2), Category (5), Barcode (6), Batch (7), Expiry (8), Unit (10), Price (11), Stock (12), Reorder (13)
                    # Left: Name (3), Generic Name (4), Manufacturer (9), Description (14)
                    if col_idx in (3, 4, 9, 14): # wrap-text columns
                        cell.alignment = wrap_alignment
                    elif col_idx in (1, 2, 5, 6, 7, 8, 10, 11, 12, 13): # center aligned
                        cell.alignment = center_alignment
                    else:
                        cell.alignment = left_alignment

                # Currency formatting for price column
                price_cell = ws.cell(row=row_idx, column=11)
                price_cell.number_format = '"₹"#,##0.00'

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif format_type == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default
            import os

            font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
            if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))

            default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"

            env = Environment(loader=FileSystemLoader("app/templates"))
            template = env.get_template("medicines_export_template.html")

            # Format datetime dates for the Jinja template rendering
            formatted_medicines = []
            for item in medicines:
                expiry_str = "-"
                if item.expiry_date:
                    if isinstance(item.expiry_date, (date, datetime)):
                        expiry_str = item.expiry_date.strftime("%Y-%m-%d")
                    else:
                        expiry_str = str(item.expiry_date)

                formatted_medicines.append({
                    "id": item.id,
                    "sku": item.sku,
                    "name": item.name,
                    "generic_name": item.generic_name,
                    "category": item.category,
                    "barcode": item.barcode,
                    "batch_number": item.batch_number,
                    "expiry_date": expiry_str,
                    "unit": item.unit,
                    "unit_price": float(item.unit_price) if item.unit_price is not None else 0.0,
                    "stock_quantity": int(item.stock_quantity) if item.stock_quantity is not None else 0,
                    "reorder_level": int(item.reorder_level) if item.reorder_level is not None else 0,
                    "manufacturer": item.manufacturer or "-",
                    "description": item.description or "-",
                    "is_active": "Yes" if item.is_active else "No",
                    "created_at": format_datetime_ist_12h(item.created_at, assume_utc_if_naive=True),
                    "updated_at": format_datetime_ist_12h(item.updated_at, assume_utc_if_naive=True),
                })


            html = template.render(
                medicines=formatted_medicines,
                generated_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
                hospital_name=branding.hospital_name,
                hospital_address=branding.hospital_address,
                hospital_phone=branding.hospital_phone,
                hospital_email=branding.hospital_email,
                hospital_website=branding.hospital_website,
                logo_data_uri=branding.logo_data_uri,
                logo_base64=branding.logo_base64,
                is_nabh_accredited=branding.is_nabh_accredited,
                accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
                report_title="Medicine Inventory Report",
                total_records=len(medicines),
            )

            pdf_bytes = html_to_pdf(html)
            return pdf_bytes, "application/pdf"

        else:
            raise BadRequestException("Invalid format specified for export")

    async def generate_supplier_bulk_template(self):
        from io import BytesIO
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Suppliers Bulk Import"

        headers = [
            "name", "contact_person", "phone", "email", "address", "gst_number"
        ]
        ws.append(headers)

        # One valid sample row
        ws.append([
            "Alpha Pharma Distributors",
            "Jane Doe",
            "9876543211",
            "janedoe@alphapharma.com",
            "456 Medical Park, Sector 4",
            "27AAAAA1111A1Z1"
        ])

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_suppliers_from_excel(
        self,
        file,
        user_id: int,
        current_user=None,
        hospital_id: int | None = None,
    ) -> dict:
        from io import BytesIO
        from pydantic import ValidationError
        import openpyxl

        target_hospital_id = await self._resolve_hospital_id(current_user, user_id, hospital_id=hospital_id)
        if target_hospital_id is None:
            raise BadRequestException("Target hospital tenant context is required for bulk supplier upload.")

        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")

        headers = [str(h).strip().lower() for h in header_row if h is not None]
        required_headers = {"name"}
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers in the upload template.")

        total_rows = 0
        created = 0
        failed = 0
        errors = []

        seen_phones = set()
        seen_emails = set()
        seen_gsts = set()

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue

            total_rows += 1
            row_dict = {}
            for header, val in zip(headers, row):
                if val is None or str(val).strip() == "":
                    row_dict[header] = None
                else:
                    row_dict[header] = str(val).strip()

            try:
                name_raw = row_dict.get("name")
                if not name_raw:
                    raise BadRequestException("name is required.")
                name = str(name_raw).strip()

                phone_raw = row_dict.get("phone")
                email_raw = row_dict.get("email")
                gst_raw = row_dict.get("gst_number")

                # Check duplicate in file
                if phone_raw:
                    norm_phone = phone_raw.strip()
                    if norm_phone.startswith("+91"):
                        raw_ph = norm_phone[3:]
                    elif norm_phone.startswith("91") and len(norm_phone) == 12:
                        raw_ph = norm_phone[2:]
                    else:
                        raw_ph = norm_phone
                    if raw_ph in seen_phones:
                        raise BadRequestException(f"Duplicate phone number '{phone_raw}' found in upload file.")
                    seen_phones.add(raw_ph)

                if email_raw:
                    norm_email = email_raw.strip().lower()
                    if norm_email in seen_emails:
                        raise BadRequestException(f"Duplicate email '{email_raw}' found in upload file.")
                    seen_emails.add(norm_email)

                if gst_raw:
                    norm_gst = gst_raw.strip().upper()
                    if norm_gst in seen_gsts:
                        raise BadRequestException(f"Duplicate GST number '{gst_raw}' found in upload file.")
                    seen_gsts.add(norm_gst)

                # Build SupplierCreate model to run validations
                supplier_create = SupplierCreate(
                    name=name,
                    contact_person=row_dict.get("contact_person"),
                    phone=phone_raw,
                    email=email_raw,
                    address=row_dict.get("address"),
                    gst_number=gst_raw
                )

                await self.create_supplier(supplier_create, user_id, current_user=current_user, hospital_id=target_hospital_id)
                created += 1

            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({
                    "row": row_idx,
                    "error": err_msg
                })
            except ConflictException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except NotFoundException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except BadRequestException as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.detail)
                })
            except Exception as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e)
                })

        await self.db.flush()
        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors
        }

    async def export_suppliers(self, format_type: str, current_user=None):
        from io import BytesIO
        from datetime import datetime, date
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import apply_excel_hospital_header, style_excel_header_row, auto_fit_columns

        hospital_id = resolve_tenant_id(current_user)
        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        suppliers = await self.supplier_repo.get_all_active(hospital_id=hospital_id)

        if format_type == "excel":
            import openpyxl
            from openpyxl.styles import Font

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Suppliers Export"

            headers = [
                "Sr. No.", "name", "contact_person", "phone", "email",
                "address", "gst_number", "is_active", "created_at"
            ]
            hdr_row = apply_excel_hospital_header(ws, branding, "Suppliers Export", total_records=len(suppliers))
            style_excel_header_row(ws, headers, header_row_idx=hdr_row)

            for sr_no, s in enumerate(suppliers, start=1):
                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(s.name),
                    sanitize_excel_cell(s.contact_person or ""),
                    sanitize_excel_cell(s.phone or ""),
                    sanitize_excel_cell(s.email or ""),
                    sanitize_excel_cell(s.address or ""),
                    sanitize_excel_cell(s.gst_number or ""),
                    sanitize_excel_cell("Active" if s.is_active else "Inactive"),
                    sanitize_excel_cell(format_datetime_ist_12h(s.created_at, assume_utc_if_naive=True, empty="") if isinstance(s.created_at, datetime) else str(s.created_at))
                ]
                ws.append(row)

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif format_type == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from app.utils.helpers import utc_now
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default
            import os

            font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
            if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))

            default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"

            env = Environment(loader=FileSystemLoader("app/templates"), autoescape=True)
            template = env.get_template("suppliers_export_template.html")

            formatted_suppliers = []
            for s in suppliers:
                formatted_suppliers.append({
                    "id": s.id,
                    "name": s.name or "-",
                    "contact_person": s.contact_person or "-",
                    "phone": s.phone or "-",
                    "email": s.email or "-",
                    "address": s.address or "-",
                    "gst_number": s.gst_number or "-",
                    "is_active": s.is_active,
                    "created_at": format_datetime_ist_12h(s.created_at, assume_utc_if_naive=True) if isinstance(s.created_at, datetime) else (str(s.created_at) if s.created_at else "-")
                })

            html_content = template.render(
                suppliers=formatted_suppliers,
                generated_at=format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True),
                hospital_name=branding.hospital_name,
                hospital_address=branding.hospital_address,
                hospital_phone=branding.hospital_phone,
                hospital_email=branding.hospital_email,
                hospital_website=branding.hospital_website,
                logo_data_uri=branding.logo_data_uri,
                logo_base64=branding.logo_base64,
                is_nabh_accredited=branding.is_nabh_accredited,
                accreditation_logo_data_uri=branding.accreditation_logo_data_uri,
                report_title="Suppliers Report",
                total_records=len(suppliers),
            )

            pdf_data = html_to_pdf(html_content)
            return pdf_data, "application/pdf"
            raise BadRequestException("Invalid format specified for export")
