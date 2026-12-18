from typing import Any, Optional, List, Dict
import math
from datetime import datetime, timedelta
from sqlalchemy import select, func, inspect
from app.models.inventory_model import WarehouseStock
from fastapi import HTTPException
from io import BytesIO
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import ReorderAlertStatus, StockTransactionType
from app.core.exceptions import BadRequestException, NotFoundException, ConflictException
from app.services.stock_movement_service import StockMovementService
from app.models.inventory_model import InventoryItem, ReorderAlert, StockTransaction, Warehouse
from app.models.vendor_model import Vendor
from app.models.pharmacy_model import Medicine
from app.repositories.audit_repository import AuditRepository
from app.repositories.department_repository import DepartmentRepository
from app.repositories.inventory_repository import (
    InventoryRepository,
    ReorderAlertRepository,
    StockTransactionRepository,
    WarehouseRepository,
)
from app.repositories.vendor_repository import VendorRepository
from app.schemas.inventory_schema import (
    ConsumptionReport,
    InventoryItemCreate,
    InventoryItemResponse,
    InventoryItemUpdate,
    ReorderAlertResponse,
    StockTransactionCreate,
    StockTransactionResponse,
    StockTransactionUpdate,
    # Vendor schemas removed (centralized)
    WarehouseCreate,
    WarehouseResponse,
    WarehouseUpdate,
    InventoryDashboardResponse,
    StockSummary,
    InventorySummaryResponse,
    InventoryPaginatedWithSummaryResponse,
)
from app.utils.helpers import generate_code, generate_stock_transaction_number, get_today_ist, utc_now
from app.utils.pagination import build_paginated_result


class InventoryService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.item_repo = InventoryRepository(db)
        self.transaction_repo = StockTransactionRepository(db)
        self.vendor_repo = VendorRepository(db)
        self.warehouse_repo = WarehouseRepository(db)
        self.alert_repo = ReorderAlertRepository(db)
        self.audit_repo = AuditRepository(db)
        self.dept_repo = DepartmentRepository(db)

    async def _validate_department(self, department_id: int | None) -> None:
        if department_id is not None:
            dept = await self.dept_repo.get_by_id(department_id)
            if not dept:
                raise NotFoundException(f"Department with ID {department_id} not found")

    async def _validate_warehouse(self, warehouse_id: int | None) -> None:
        if warehouse_id is not None:
            wh = await self.warehouse_repo.get_by_id(warehouse_id)
            if not wh:
                raise NotFoundException(f"Warehouse with ID {warehouse_id} not found")

    async def _validate_vendor(self, vendor_id: int | None) -> None:
        if vendor_id is not None:
            vendor = await self.vendor_repo.get_by_id(vendor_id)
            if not vendor:
                raise NotFoundException(f"Vendor with ID {vendor_id} not found")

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
        """Dispatch a pharmacist notification defensively without failing inventory operations."""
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

    async def _notify_item_stock_and_expiry_alerts(
        self,
        item: InventoryItem,
        hospital_id: int | None,
        check_stock: bool = True,
        check_expiry: bool = True,
    ) -> None:
        """Send immediate low-stock and expiry alerts for an inventory item when thresholds are breached."""
        target_hid = hospital_id or getattr(item, "hospital_id", None)
        if check_stock:
            curr_qty = item.quantity if item.quantity is not None else 0
            reorder_lvl = item.reorder_level if item.reorder_level is not None else 10
            if curr_qty <= reorder_lvl:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Inventory Low Stock Alert",
                    message=(
                        f"Inventory item '{item.name}' (SKU: {item.sku or 'N/A'}) is running low on stock. "
                        f"Current quantity: {curr_qty} (Reorder level: {reorder_lvl})."
                    ),
                    notification_type="MEDICINE_SHORTAGE",
                    reference_type="INVENTORY_ITEM",
                    reference_id=item.id,
                    priority="HIGH",
                )

        if check_expiry and getattr(item, "expiry_date", None):
            exp_date = item.expiry_date
            if isinstance(exp_date, datetime):
                exp_date = exp_date.date()
            today = get_today_ist()
            days_left = (exp_date - today).days
            sku_label = item.sku or "N/A"
            if days_left < 0:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Inventory Item Expired Alert",
                    message=f"Inventory item '{item.name}' (SKU: {sku_label}) expired on {exp_date}.",
                    notification_type="MEDICINE_EXPIRY_ALERT",
                    reference_type="INVENTORY_ITEM",
                    reference_id=item.id,
                    priority="HIGH",
                )
            elif days_left <= 30:
                await self._notify_pharmacists_safe(
                    hospital_id=target_hid,
                    title="Inventory Item Expiring Soon",
                    message=(
                        f"Inventory item '{item.name}' (SKU: {sku_label}) "
                        f"expires in {days_left} day(s) on {exp_date}."
                    ),
                    notification_type="MEDICINE_EXPIRY_ALERT",
                    reference_type="INVENTORY_ITEM",
                    reference_id=item.id,
                    priority="HIGH",
                )

    async def create_item(self, data: InventoryItemCreate, user_id: int, hospital_id: int | None = None) -> InventoryItemResponse:
        await self._validate_department(data.department_id)
        await self._validate_warehouse(data.warehouse_id)
        await self._validate_vendor(data.vendor_id)

        # Check duplicate name case-insensitive ignoring leading/trailing spaces
        existing_name = await self.item_repo.get_by_name(data.name)
        if existing_name:
            raise ConflictException("Inventory item with this name already exists.")

        sku = data.sku
        existing = await self.item_repo.get_by_sku(sku)
        if existing:
            raise ConflictException("Inventory item with this SKU already exists")

        existing_med_sku = await self.db.scalar(
            select(Medicine.id).where(Medicine.sku == sku, Medicine.is_deleted.is_(False))
        )
        if existing_med_sku:
            raise ConflictException("Medicine with this SKU already exists")

        barcode = data.barcode
        if barcode:
            existing_barcode = await self.item_repo.get_by_barcode(barcode)
            if existing_barcode:
                raise ConflictException("Inventory item with this barcode already exists")
            existing_med_barcode = await self.db.scalar(
                select(Medicine.id).where(Medicine.barcode == barcode, Medicine.is_deleted.is_(False))
            )
            if existing_med_barcode:
                raise ConflictException("Medicine with this barcode already exists")

        item_hospital_id = hospital_id
        if item_hospital_id is None and data.warehouse_id:
            wh = await self.warehouse_repo.get_by_id(data.warehouse_id)
            if wh and wh.hospital_id:
                item_hospital_id = wh.hospital_id
        if item_hospital_id is None and data.department_id:
            dept = await self.dept_repo.get_by_id(data.department_id)
            if dept and dept.hospital_id:
                item_hospital_id = dept.hospital_id

        item_data = data.model_dump(exclude={"sku", "status"})
        if getattr(data, "status", None) is not None:
            item_data["is_active"] = str(data.status).strip().lower() == "active"
        elif getattr(data, "is_active", None) is not None:
            item_data["is_active"] = bool(data.is_active)
        else:
            item_data["is_active"] = True

        item = InventoryItem(sku=sku, hospital_id=item_hospital_id, **item_data)
        item = await self.item_repo.create(item)
        if item.warehouse_id:
            ws = WarehouseStock(
                warehouse_id=item.warehouse_id,
                inventory_item_id=item.id,
                quantity=item.quantity or 0,
            )
            self.db.add(ws)
            await self.db.flush()

        # Synchronize newly created InventoryItem to Pharmacy Medicine table
        medicine = Medicine(
            name=item.name,
            generic_name=item.name,
            sku=item.sku,
            barcode=item.barcode,
            category=item.category,
            unit=item.unit,
            unit_price=item.unit_cost or 0.0,
            average_unit_cost=item.unit_cost or 0.0,
            stock_quantity=item.quantity or 0,
            reserved_quantity=0,
            reorder_level=item.reorder_level or 10,
            expiry_date=item.expiry_date,
            description=item.description,
            is_active=item.is_active,
            hospital_id=item_hospital_id,
            inventory_item_id=item.id,
        )
        self.db.add(medicine)
        await self.db.flush()

        await self._check_reorder_alert(item)
        await self.audit_repo.create("create", "inventory", user_id=user_id, resource_id=str(item.id))

        await self._notify_pharmacists_safe(
            hospital_id=item_hospital_id,
            title="New Inventory Item Added",
            message=f"New inventory item '{item.name}' (SKU: {item.sku or 'N/A'}, Qty: {item.quantity or 0}) added to inventory.",
            notification_type="INVENTORY_ITEM_ADDED",
            reference_type="INVENTORY_ITEM",
            reference_id=item.id,
            priority="NORMAL",
        )
        await self._notify_item_stock_and_expiry_alerts(
            item,
            item_hospital_id,
            check_stock=True,
            check_expiry=True,
        )

        return InventoryItemResponse.model_validate(item)

    async def list_items(
        self, page: int = 1, size: int = 20, sort_by: str = "created_at",
        sort_order: str = "desc", category: str | None = None, warehouse_id: int | None = None,
        hospital_id: int | None = None,
    ) -> InventoryPaginatedWithSummaryResponse:
        skip = (page - 1) * size
        items = await self.item_repo.list_all(
            skip=skip, limit=size, sort_by=sort_by, sort_order=sort_order,
            category=category, warehouse_id=warehouse_id, hospital_id=hospital_id,
        )
        total = await self.item_repo.count_all(category=category, warehouse_id=warehouse_id, hospital_id=hospital_id)
        summary_dict = await self.item_repo.get_inventory_summary(hospital_id=hospital_id)
        pages = math.ceil(total / size) if size else 0

        return InventoryPaginatedWithSummaryResponse(
            items=[InventoryItemResponse.model_validate(i) for i in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            summary=InventorySummaryResponse(**summary_dict),
        )

    async def search_items(self, q: str, page: int = 1, size: int = 20, hospital_id: int | None = None) -> InventoryPaginatedWithSummaryResponse:
        skip = (page - 1) * size
        items = await self.item_repo.search(q, skip=skip, limit=size, hospital_id=hospital_id)
        total = await self.item_repo.count_search(q, hospital_id=hospital_id)
        summary_dict = await self.item_repo.get_inventory_summary(hospital_id=hospital_id)
        pages = math.ceil(total / size) if size else 0

        return InventoryPaginatedWithSummaryResponse(
            items=[InventoryItemResponse.model_validate(i) for i in items],
            total=total,
            page=page,
            size=size,
            pages=pages,
            summary=InventorySummaryResponse(**summary_dict),
        )

    async def get_item(self, item_id: int, hospital_id: int | None = None) -> InventoryItemResponse:
        item = await self.item_repo.get_by_id(item_id, hospital_id=hospital_id)
        if not item:
            raise NotFoundException("Inventory item not found")
        return InventoryItemResponse.model_validate(item)

    async def update_item(self, item_id: int, data: InventoryItemUpdate, user_id: int, hospital_id: int | None = None) -> InventoryItemResponse:
        item = await self.item_repo.get_by_id(item_id, hospital_id=hospital_id)
        if not item:
            raise NotFoundException("Inventory item not found")
        await self._validate_department(data.department_id)
        await self._validate_warehouse(data.warehouse_id)
        await self._validate_vendor(data.vendor_id)

        if data.barcode:
            existing_barcode = await self.item_repo.get_by_barcode(data.barcode)
            if existing_barcode and existing_barcode.id != item_id:
                raise ConflictException("Inventory item with this barcode already exists")

        update_data = data.model_dump(exclude_unset=True)
        if "status" in update_data and update_data["status"] is not None:
            update_data["is_active"] = str(update_data.pop("status")).strip().lower() == "active"
        elif "status" in update_data:
            update_data.pop("status")

        for key, value in update_data.items():
            if hasattr(item, key):
                setattr(item, key, value)
        item = await self.item_repo.update(item)

        # Synchronize updates to linked Medicine if it exists
        med = await self.db.scalar(
            select(Medicine).where(Medicine.inventory_item_id == item.id, Medicine.is_deleted.is_(False))
        )
        if med:
            update_dict = data.model_dump(exclude_unset=True)
            if "name" in update_dict:
                med.name = update_dict["name"]
            if "category" in update_dict:
                med.category = update_dict["category"]
            if "unit" in update_dict:
                med.unit = update_dict["unit"]
            if "unit_cost" in update_dict:
                med.unit_price = update_dict["unit_cost"]
                med.average_unit_cost = update_dict["unit_cost"]
            if "quantity" in update_dict:
                med.stock_quantity = update_dict["quantity"]
            if "reorder_level" in update_dict:
                med.reorder_level = update_dict["reorder_level"]
            if "expiry_date" in update_dict:
                med.expiry_date = update_dict["expiry_date"]
            if "barcode" in update_dict:
                med.barcode = update_dict["barcode"]
            if "description" in update_dict:
                med.description = update_dict["description"]
            await self.db.flush()

        await self._check_reorder_alert(item)
        await self.audit_repo.create("update", "inventory", user_id=user_id, resource_id=str(item.id))

        check_stock = "quantity" in update_data or "reorder_level" in update_data
        check_expiry = "expiry_date" in update_data
        if check_stock or check_expiry:
            await self._notify_item_stock_and_expiry_alerts(
                item,
                getattr(item, "hospital_id", None) or hospital_id,
                check_stock=check_stock,
                check_expiry=check_expiry,
            )

        return InventoryItemResponse.model_validate(item)

    async def delete_item(self, item_id: int, user_id: int, hospital_id: int | None = None) -> None:
        item = await self.item_repo.get_by_id(item_id, hospital_id=hospital_id)
        if not item:
            raise NotFoundException("Inventory item not found")
        await self.item_repo.soft_delete(item)

        # Soft-delete linked Medicine if it exists
        med = await self.db.scalar(
            select(Medicine).where(Medicine.inventory_item_id == item.id, Medicine.is_deleted.is_(False))
        )
        if med:
            med.is_deleted = True
            med.deleted_at = utc_now()
            await self.db.flush()

        await self.audit_repo.create("delete", "inventory", user_id=user_id, resource_id=str(item.id))

        await self._notify_pharmacists_safe(
            hospital_id=getattr(item, "hospital_id", None) or hospital_id,
            title="Inventory Item Removed",
            message=f"Inventory item '{item.name}' (SKU: {item.sku or 'N/A'}) has been removed from inventory.",
            notification_type="INVENTORY_ITEM_REMOVED",
            reference_type="INVENTORY_ITEM",
            reference_id=item.id,
            priority="NORMAL",
        )

    async def _check_reorder_alert(self, item: InventoryItem) -> None:
        if item.quantity <= item.reorder_level:
            alert = ReorderAlert(
                item_id=item.id,
                current_quantity=item.quantity,
                reorder_level=item.reorder_level,
                status=ReorderAlertStatus.ACTIVE,
            )
            await self.alert_repo.create(alert)
        else:
            await self.alert_repo.resolve_for_item(item.id)

    async def create_transaction(
        self, data: StockTransactionCreate, user_id: int, hospital_id: int | None = None
    ) -> StockTransactionResponse:
        item = await self.item_repo.get_by_id(data.item_id)
        if not item:
            raise NotFoundException("Inventory item not found")

        tx_type_raw = data.transaction_type or data.type or "INWARD"
        tx_type = str(tx_type_raw).strip().lower()
        warehouse_id = data.warehouse_id or item.warehouse_id
        if not warehouse_id:
            # Check if any warehouse has stock for this item
            available_wh = await self.db.scalar(
                select(WarehouseStock.warehouse_id)
                .where(WarehouseStock.inventory_item_id == item.id, WarehouseStock.quantity > 0)
                .order_by(WarehouseStock.quantity.desc())
                .limit(1)
            )
            warehouse_id = available_wh or item.warehouse_id
            if not warehouse_id:
                raise BadRequestException("Warehouse ID is required for stock transaction")

        wh = await self.warehouse_repo.get_by_id(warehouse_id)
        if not wh:
            raise NotFoundException("Warehouse not found")

        quantity = data.quantity
        if tx_type == StockTransactionType.ADJUSTMENT:
            # We must reject direct API usage of adjustment here, it's safer to only allow explicit references
            raise BadRequestException("Direct adjustment transactions are not supported. Use physical IN/OUT.")

        # Handle complete TRANSFER between warehouses if target_warehouse_id is provided
        if tx_type == StockTransactionType.TRANSFER and data.target_warehouse_id:
            if data.target_warehouse_id == warehouse_id:
                raise BadRequestException("Source and target warehouse cannot be the same for transfer")

            target_wh = await self.warehouse_repo.get_by_id(data.target_warehouse_id)
            if not target_wh:
                raise NotFoundException("Target warehouse not found")

            source_wh = await self.warehouse_repo.get_by_id(warehouse_id)
            source_wh_name = source_wh.name if source_wh else f"Warehouse #{warehouse_id}"

            # 1. OUT from source warehouse
            source_tx = await StockMovementService.create_movement(
                db=self.db,
                item_id=data.item_id,
                warehouse_id=warehouse_id,
                transaction_type=StockTransactionType.TRANSFER,
                direction="OUT",
                quantity=abs(quantity),
                batch_id=getattr(data, "batch_id", None),
                unit_cost=data.unit_cost,
                reference_type=data.reference_type or "Transfer",
                reference_id=data.reference_id,
                notes=f"Transfer OUT to {target_wh.name}. {data.notes or ''}".strip(),
                performed_by=user_id,
            )

            # 2. IN to target warehouse
            target_tx = await StockMovementService.create_movement(
                db=self.db,
                item_id=data.item_id,
                warehouse_id=data.target_warehouse_id,
                transaction_type=StockTransactionType.TRANSFER,
                direction="IN",
                quantity=abs(quantity),
                batch_id=getattr(data, "batch_id", None),
                unit_cost=data.unit_cost,
                reference_type="Transfer",
                reference_id=source_tx.id,
                notes=f"Transfer IN from {source_wh_name}. {data.notes or ''}".strip(),
                performed_by=user_id,
            )
            # Sync updated stock quantity to linked Medicine if exists
            med = await self.db.scalar(
                select(Medicine).where(Medicine.inventory_item_id == data.item_id, Medicine.is_deleted.is_(False))
            )
            if med:
                refreshed_item = await self.item_repo.get_by_id(data.item_id)
                if refreshed_item:
                    med.stock_quantity = refreshed_item.quantity
                    await self.db.flush()

            source_tx = await self.transaction_repo.get_by_id(source_tx.id) or source_tx
            return self._to_transaction_response(source_tx)

        # Standard physical mutations (INWARD, OUTWARD, CONSUMPTION, RETURN, or single-sided TRANSFER)
        direction = "IN"
        if tx_type in (StockTransactionType.OUTWARD, StockTransactionType.CONSUMPTION, StockTransactionType.TRANSFER):
            direction = "OUT"

        transaction = await StockMovementService.create_movement(
            db=self.db,
            item_id=data.item_id,
            warehouse_id=warehouse_id,
            transaction_type=tx_type,
            direction=direction,
            quantity=abs(quantity),
            batch_id=getattr(data, "batch_id", None),
            unit_cost=data.unit_cost,
            reference_type=data.reference_type,
            reference_id=data.reference_id,
            notes=data.notes,
            performed_by=user_id,
        )
        # Sync updated stock quantity to linked Medicine if exists
        med = await self.db.scalar(
            select(Medicine).where(Medicine.inventory_item_id == data.item_id, Medicine.is_deleted.is_(False))
        )
        refreshed_item = await self.item_repo.get_by_id(data.item_id)
        if med and refreshed_item:
            med.stock_quantity = refreshed_item.quantity
            await self.db.flush()

        if direction == "OUT" and refreshed_item:
            await self._notify_item_stock_and_expiry_alerts(
                refreshed_item,
                getattr(refreshed_item, "hospital_id", None) or hospital_id,
                check_stock=True,
                check_expiry=False,
            )

        transaction = await self.transaction_repo.get_by_id(transaction.id) or transaction
        return self._to_transaction_response(transaction)

    def _to_transaction_response(self, transaction: StockTransaction) -> StockTransactionResponse:
        data = StockTransactionResponse.model_validate(transaction)
        data.type = transaction.transaction_type
        state = inspect(transaction)
        if "item" in state.dict and transaction.item:
            data.item_name = transaction.item.name
        if "warehouse" in state.dict and transaction.warehouse:
            data.warehouse_name = transaction.warehouse.name

        data.total_value = round(abs(transaction.quantity) * transaction.unit_cost, 2)
        return data

    async def list_transactions(
        self, page: int = 1, size: int = 20, item_id: int | None = None, transaction_type: str | None = None,
        hospital_id: int | None = None,
    ):
        skip = (page - 1) * size
        items = await self.transaction_repo.list_all(
            skip=skip, limit=size, item_id=item_id, transaction_type=transaction_type, hospital_id=hospital_id,
        )
        total = await self.transaction_repo.count_all(item_id=item_id, transaction_type=transaction_type, hospital_id=hospital_id)
        return build_paginated_result(
            [self._to_transaction_response(t) for t in items], total, page, size
        )

    async def get_transaction(self, transaction_id: int, hospital_id: int | None = None) -> StockTransactionResponse:
        transaction = await self.transaction_repo.get_by_id(transaction_id, hospital_id=hospital_id)
        if not transaction:
            raise NotFoundException("Stock transaction not found")
        return self._to_transaction_response(transaction)

    async def update_transaction(
        self,
        transaction_id: int,
        data: StockTransactionUpdate,
        user_id: int,
        hospital_id: int | None = None,
    ) -> StockTransactionResponse:
        raise BadRequestException("Stock transactions are immutable and cannot be updated.")

    async def delete_stock_transaction(self, transaction_id: int, user_id: int) -> None:
        raise BadRequestException("Stock transactions are immutable and cannot be deleted.")

    async def get_dashboard_summary(self, hospital_id: int | None = None) -> InventoryDashboardResponse:
        stock_alerts = await self.alert_repo.count_active(hospital_id=hospital_id)
        active_warehouse_units = await self.warehouse_repo.count_active(hospital_id=hospital_id)
        inactive_warehouse_units = await self.warehouse_repo.count_inactive(hospital_id=hospital_id)
        total_warehouses = active_warehouse_units + inactive_warehouse_units
        total_vendors = await self.vendor_repo.count_all(hospital_id=hospital_id)
        stock_summary = await self.item_repo.get_stock_summary(hospital_id=hospital_id)

        return InventoryDashboardResponse(
            stock_alerts=stock_alerts,
            active_warehouse_units=active_warehouse_units,
            inactive_warehouse_units=inactive_warehouse_units,
            total_warehouses=total_warehouses,
            total_vendors=total_vendors,
            total_items=stock_summary["total_items"],
            registered_items=stock_summary["total_items"],
            total_quantity=stock_summary["total_quantity"],
            low_stock_count=stock_summary["low_stock_count"],
            expired_count=stock_summary["expired_count"],
            total_value=stock_summary["total_value"],
        )

    async def generate_items_bulk_template(self) -> BytesIO:
        import openpyxl

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Inventory Items Bulk Import"

        headers = [
            "name", "sku", "barcode", "category", "quantity", "unit",
            "unit_cost", "reorder_level", "expiry_date", "warehouse_id",
            "vendor_id", "department_id", "description"
        ]
        ws.append(headers)


        # Configure Header Row Height
        ws.row_dimensions[1].height = 32

        # Header Style definition
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        header_font = Font(name="Calibri", size=12, bold=True, color="000000")
        header_fill = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
        header_alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        thin_side = Side(style="thin", color="D3D3D3")
        header_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        for col_idx in range(1, len(headers) + 1):
            cell = ws.cell(row=1, column=col_idx)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            cell.border = header_border

        # Add sample row
        sample_row = [
            "Disposable Syringes 10ml",
            "SKU-SYRINGE-10ML",
            "8901234567890",
            "Surgicals",
            150,
            "Box",
            12.50,
            20,
            "2028-12-31",
            1,
            1,
            1,
            "10ml syringes box of 100 units"
        ]
        ws.append(sample_row)


        # Freeze panes at A2
        ws.freeze_panes = "A2"

        # AutoFilter (using openpyxl get_column_letter dynamically based on actual header length)
        ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}2"

        # Set custom column widths
        col_widths = {
            1: 25,  # name
            2: 20,  # sku
            3: 18,  # barcode
            4: 15,  # category
            5: 12,  # quantity
            6: 12,  # unit
            7: 12,  # unit_cost
            8: 15,  # reorder_level
            9: 15,  # expiry_date
            10: 15, # warehouse_id
            11: 15, # vendor_id
            12: 15, # department_id
            13: 30  # description
        }
        for col_idx, width in col_widths.items():
            col_letter = openpyxl.utils.get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = width

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_items_from_excel(self, file, user_id: int, hospital_id: int | None = None) -> dict:
        from pydantic import ValidationError
        import openpyxl
        from datetime import date, datetime

        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active

        # Read headers
        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")

        headers = [str(h).strip().lower() for h in header_row if h is not None]
        required_headers = {"name", "category", "unit"}
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers. File must contain name, category, and unit headers.")

        total_rows = 0
        created = 0
        failed = 0
        errors = []
        batch_skus = set()
        batch_barcodes = set()
        batch_names = set()

        for row_idx, row in enumerate(ws.iter_rows(min_row=2, values_only=True), start=2):
            if all(cell is None for cell in row):
                continue

            total_rows += 1
            row_dict = {}
            for header, val in zip(headers, row):
                if val is None or str(val).strip() == "":
                    row_dict[header] = None
                else:
                    row_dict[header] = val

            try:
                # Normalization
                barcode_raw = row_dict.get("barcode")
                if barcode_raw is not None:
                    if isinstance(barcode_raw, float):
                        barcode_raw = str(int(barcode_raw))
                    else:
                        barcode_raw = str(barcode_raw).strip()
                    row_dict["barcode"] = barcode_raw

                expiry_raw = row_dict.get("expiry_date")
                if expiry_raw is not None:
                    if isinstance(expiry_raw, (datetime, date)):
                        row_dict["expiry_date"] = expiry_raw.strftime("%Y-%m-%d")
                    else:
                        row_dict["expiry_date"] = str(expiry_raw).strip()

                cost_raw = row_dict.get("unit_cost")
                if cost_raw is not None:
                    try:
                        row_dict["unit_cost"] = float(cost_raw)
                    except ValueError:
                        pass

                qty_raw = row_dict.get("quantity")
                if qty_raw is not None:
                    try:
                        row_dict["quantity"] = int(float(qty_raw))
                    except ValueError:
                        pass

                reorder_raw = row_dict.get("reorder_level")
                if reorder_raw is not None:
                    try:
                        row_dict["reorder_level"] = int(float(reorder_raw))
                    except ValueError:
                        pass

                wh_raw = row_dict.get("warehouse_id")
                if wh_raw is not None:
                    try:
                        row_dict["warehouse_id"] = int(float(wh_raw))
                    except ValueError:
                        pass

                vendor_raw = row_dict.get("vendor_id")
                if vendor_raw is not None:
                    try:
                        row_dict["vendor_id"] = int(float(vendor_raw))
                    except ValueError:
                        pass

                dept_raw = row_dict.get("department_id")
                if dept_raw is not None:
                    try:
                        row_dict["department_id"] = int(float(dept_raw))
                    except ValueError:
                        pass

                # Validation using schema
                validated_data = InventoryItemCreate(**row_dict)

                # Check entity existence (department, warehouse, vendor)
                await self._validate_department(validated_data.department_id)
                await self._validate_warehouse(validated_data.warehouse_id)
                await self._validate_vendor(validated_data.vendor_id)

                # Name uniqueness
                name_key = validated_data.name.strip().lower()
                if name_key in batch_names:
                    raise ConflictException("Duplicate name in the uploaded file")
                existing_name = await self.item_repo.get_by_name(validated_data.name)
                if existing_name:
                    raise ConflictException("Inventory item with this name already exists")
                batch_names.add(name_key)

                # SKU uniqueness
                sku = validated_data.sku
                if sku:
                    sku_key = sku.strip().lower()
                    if sku_key in batch_skus:
                        raise ConflictException("Duplicate SKU in the uploaded file")
                    existing_sku = await self.item_repo.get_by_sku(sku)
                    existing_med_sku = await self.db.scalar(
                        select(Medicine.id).where(Medicine.sku == sku, Medicine.is_deleted.is_(False))
                    )
                    if existing_sku or existing_med_sku:
                        raise ConflictException("Inventory item or Medicine with this SKU already exists")
                    batch_skus.add(sku_key)
                else:
                    while True:
                        sku = generate_code("SKU")
                        existing_sku = await self.item_repo.get_by_sku(sku)
                        existing_med = await self.db.scalar(
                            select(Medicine.id).where(Medicine.sku == sku)
                        )
                        if not existing_sku and not existing_med and sku.strip().lower() not in batch_skus:
                            break
                    batch_skus.add(sku.strip().lower())

                # Barcode uniqueness
                barcode = validated_data.barcode
                if barcode:
                    barcode_key = barcode.strip().lower()
                    if barcode_key in batch_barcodes:
                        raise ConflictException("Duplicate barcode in the uploaded file")
                    existing_barcode = await self.item_repo.get_by_barcode(barcode)
                    if existing_barcode:
                        raise ConflictException("Inventory item with this barcode already exists")
                    batch_barcodes.add(barcode_key)

                item_hospital_id = hospital_id
                if item_hospital_id is None and validated_data.warehouse_id:
                    wh = await self.warehouse_repo.get_by_id(validated_data.warehouse_id)
                    if wh and wh.hospital_id:
                        item_hospital_id = wh.hospital_id
                if item_hospital_id is None and validated_data.department_id:
                    dept = await self.dept_repo.get_by_id(validated_data.department_id)
                    if dept and dept.hospital_id:
                        item_hospital_id = dept.hospital_id

                # Insert item
                item = InventoryItem(sku=sku, hospital_id=item_hospital_id, **validated_data.model_dump(exclude={"sku"}))
                item = await self.item_repo.create(item)

                # Synchronize to Pharmacy Medicine table
                medicine = Medicine(
                    name=item.name,
                    generic_name=item.name,
                    sku=item.sku,
                    barcode=item.barcode,
                    category=item.category,
                    unit=item.unit,
                    unit_price=item.unit_cost or 0.0,
                    average_unit_cost=item.unit_cost or 0.0,
                    stock_quantity=item.quantity or 0,
                    reserved_quantity=0,
                    reorder_level=item.reorder_level or 10,
                    expiry_date=item.expiry_date,
                    description=item.description,
                    is_active=item.is_active,
                    hospital_id=item_hospital_id,
                    inventory_item_id=item.id,
                )
                self.db.add(medicine)

                await self.audit_repo.create("create", "inventory", user_id=user_id, resource_id=str(item.id))
                created += 1

            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({"row": row_idx, "error": err_msg})
            except ConflictException as e:
                failed += 1
                errors.append({"row": row_idx, "error": str(e.detail)})
            except NotFoundException as e:
                failed += 1
                errors.append({"row": row_idx, "error": str(e.detail)})
            except Exception as e:
                failed += 1
                errors.append({"row": row_idx, "error": str(e)})

        await self.db.flush()

        if created > 0:
            await self._notify_pharmacists_safe(
                hospital_id=hospital_id,
                title="Inventory Items Bulk Imported",
                message=f"{created} inventory item(s) imported into inventory.",
                notification_type="INVENTORY_ITEM_ADDED",
                reference_type="INVENTORY_ITEM",
                reference_id=None,
                priority="NORMAL",
            )

        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors,
        }

    async def export_items(self, format_type: str, hospital_id: int | None = None, current_user: Any | None = None) -> tuple[BytesIO | bytes, str]:
        from datetime import date, datetime, timedelta, timezone
        from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import apply_excel_hospital_header, style_excel_header_row, auto_fit_columns
        from app.utils.helpers import format_datetime_ist_12h

        def format_datetime_ist(dt: Any, default: str = "") -> str:
            return format_datetime_ist_12h(dt, assume_utc_if_naive=True, empty=default)

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)
        items = await self.item_repo.get_all_active(hospital_id=hospital_id)

        if format_type == "excel":
            import base64
            import os
            import openpyxl
            from openpyxl.styles import Alignment, Font, PatternFill
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Inventory Items"

            # Resolve hospital logo (50 mm width at 96 DPI, preserving aspect ratio)
            logo_img = None
            try:
                from openpyxl.drawing.image import Image as XLImage

                logo_source = None
                hospital_logo = getattr(branding, "logo_file_path", None)
                raw_data_uri = getattr(branding, "logo_data_uri", None)
                if hospital_logo and os.path.exists(hospital_logo):
                    logo_source = hospital_logo
                elif raw_data_uri and "," in raw_data_uri:
                    b64_part = raw_data_uri.split(",", 1)[1].strip()
                    logo_source = BytesIO(base64.b64decode(b64_part))

                if logo_source is not None:
                    logo_img = XLImage(logo_source)
                    target_w_px = round(50 * 96 / 25.4)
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

            # Row heights matching Patient/Expenses Excel Export; expand Row 4 if needed for logo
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

            text_start_col = 3 if logo_img is not None else 1
            text_start_letter = get_column_letter(text_start_col)

            # Row 1: Hospital Name
            h_name = getattr(branding, "hospital_name", None) or "NexaCare Hospital"
            c1 = ws.cell(row=1, column=text_start_col, value=sanitize_excel_cell(h_name))
            c1.font = Font(size=14, bold=True, color="2563EB")
            c1.alignment = Alignment(horizontal="left", vertical="center")

            # Row 2: Hospital Address, Phone, Email and Website
            sub_info = []
            if getattr(branding, "hospital_address", None):
                sub_info.append(branding.hospital_address)
            if getattr(branding, "hospital_phone", None):
                sub_info.append(f"Phone: {branding.hospital_phone}")
            if getattr(branding, "hospital_email", None):
                sub_info.append(f"Email: {branding.hospital_email}")
            if getattr(branding, "hospital_website", None):
                sub_info.append(f"Web: {branding.hospital_website}")
            c2 = ws.cell(
                row=2,
                column=text_start_col,
                value=sanitize_excel_cell(" | ".join(sub_info) if sub_info else "Inventory Management System"),
            )
            c2.font = Font(size=9, italic=True, color="475569")
            c2.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            # Row 3: Report Details
            gen_time = format_datetime_ist_12h(utc_now(), assume_utc_if_naive=True)
            c3 = ws.cell(
                row=3,
                column=text_start_col,
                value=sanitize_excel_cell(f"INVENTORY ITEMS REPORT | Generated At: {gen_time} | Total Records: {len(items)}"),
            )
            c3.font = Font(size=10, bold=True, color="1E293B")
            c3.alignment = Alignment(horizontal="left", vertical="center")

            ws.merge_cells(f"{text_start_letter}1:O1")
            ws.merge_cells(f"{text_start_letter}2:O2")
            ws.merge_cells(f"{text_start_letter}3:O3")

            # Clean white header backdrop on A1:O4 so Column B has no gridline box/border
            header_bg = PatternFill(start_color="FFFFFF", end_color="FFFFFF", fill_type="solid")
            for r_idx in range(1, 5):
                for c_idx in range(1, 16):
                    ws.cell(row=r_idx, column=c_idx).fill = header_bg

            headers = [
                "Sr. No.", "name", "sku", "barcode", "category", "quantity", "unit",
                "unit_cost", "reorder_level", "expiry_date", "warehouse_id",
                "vendor_id", "department_id", "created_at", "updated_at"
            ]

            header_fill = PatternFill(start_color="2563EB", end_color="2563EB", fill_type="solid")
            header_font = Font(color="FFFFFF", bold=True, size=10)
            header_align = Alignment(horizontal="left", vertical="center", wrap_text=True)

            for col_idx, header in enumerate(headers, start=1):
                cell = ws.cell(row=5, column=col_idx, value=sanitize_excel_cell(header))
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = header_align
            ws.row_dimensions[5].height = 24

            for sr_no, item in enumerate(items, start=1):
                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(item.name),
                    sanitize_excel_cell(item.sku),
                    sanitize_excel_cell(item.barcode or ""),
                    sanitize_excel_cell(item.category),
                    sanitize_excel_cell(int(item.quantity) if item.quantity is not None else 0),
                    sanitize_excel_cell(item.unit),
                    sanitize_excel_cell(float(item.unit_cost) if item.unit_cost is not None else 0.0),
                    sanitize_excel_cell(int(item.reorder_level) if item.reorder_level is not None else 0),
                    sanitize_excel_cell(item.expiry_date.strftime("%Y-%m-%d") if isinstance(item.expiry_date, (date, datetime)) else (item.expiry_date or "")),
                    sanitize_excel_cell(int(item.warehouse_id) if item.warehouse_id is not None else ""),
                    sanitize_excel_cell(int(item.vendor_id) if item.vendor_id is not None else ""),
                    sanitize_excel_cell(int(item.department_id) if item.department_id is not None else ""),
                    sanitize_excel_cell(format_datetime_ist(item.created_at, default="")),
                    sanitize_excel_cell(format_datetime_ist(item.updated_at, default="")),
                ]
                ws.append(row)

            ws.freeze_panes = "A6"
            ws.auto_filter.ref = f"A5:O{len(items) + 5}"

            auto_fit_columns(ws)
            if logo_img is not None:
                ws.column_dimensions["A"].width = max(ws.column_dimensions["A"].width or 12, 24)
                ws.column_dimensions["B"].width = max(min(ws.column_dimensions["B"].width or 18, 22), 18)
                for r_idx in range(6, len(items) + 6):
                    b_cell = ws.cell(row=r_idx, column=2)
                    b_cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)

            ws.oddFooter.center.text = f"{h_name} - Inventory Items Report | Page &P of &N"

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
            template = env.get_template("inventory_items_export_template.html")

            formatted_items = []
            for item in items:
                expiry_str = "-"
                if item.expiry_date:
                    if isinstance(item.expiry_date, (date, datetime)):
                        expiry_str = item.expiry_date.strftime("%Y-%m-%d")
                    else:
                        expiry_str = str(item.expiry_date)

                created_str = format_datetime_ist(item.created_at, default="-")
                updated_str = format_datetime_ist(item.updated_at, default="-")

                formatted_items.append({
                    "id": item.id,
                    "name": item.name,
                    "sku": item.sku,
                    "barcode": item.barcode,
                    "category": item.category,
                    "quantity": int(item.quantity) if item.quantity is not None else 0,
                    "unit": item.unit,
                    "unit_cost": float(item.unit_cost) if item.unit_cost is not None else 0.0,
                    "reorder_level": int(item.reorder_level) if item.reorder_level is not None else 0,
                    "expiry_date": expiry_str,
                    "warehouse_id": item.warehouse_id,
                    "vendor_id": item.vendor_id,
                    "department_id": item.department_id,
                    "warehouse_name": item.warehouse.name if item.warehouse else "-",
                    "vendor_name": item.vendor.name if item.vendor else "-",
                    "department_name": item.department.department_name if item.department else "-",
                    "description": item.description or "",
                    "is_active": "Yes" if item.is_active else "No",
                    "created_at": created_str,
                    "updated_at": updated_str,
                })

            html = template.render(
                items=formatted_items,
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
                report_title="Inventory Items Report",
                total_records=len(items),
            )

            pdf_bytes = html_to_pdf(html)
            return pdf_bytes, "application/pdf"

        else:
            raise BadRequestException("Invalid format specified for export")

    async def create_warehouse(self, data: WarehouseCreate, hospital_id: int | None) -> WarehouseResponse:
        code = data.code.strip() if hasattr(data, 'code') and data.code else generate_code('WH')
        existing_code = await self.warehouse_repo.get_by_code(code, hospital_id=hospital_id)
        if existing_code:
            raise ConflictException(f"Warehouse with code '{code}' already exists")

        name = data.name.strip()
        existing_name = await self.warehouse_repo.get_by_name(name, hospital_id=hospital_id)
        if existing_name:
            raise ConflictException(f"Warehouse with name '{name}' already exists")

        warehouse = Warehouse(
            name=name,
            code=code,
            location=data.location,
            capacity=data.capacity,
            hospital_id=hospital_id
        )
        self.db.add(warehouse)
        await self.db.flush()
        return WarehouseResponse.model_validate(warehouse)

    async def list_warehouses(self, hospital_id: int | None, page: int = 1, size: int = 20):
        query = select(Warehouse)
        if hospital_id is not None:
            query = query.where(Warehouse.hospital_id == hospital_id)
        else:
            query = query.where(Warehouse.hospital_id.is_(None))
        result = await self.db.execute(query.offset((page - 1) * size).limit(size))
        items = result.scalars().all()

        total_query = select(func.count(Warehouse.id))
        if hospital_id is not None:
            total_query = total_query.where(Warehouse.hospital_id == hospital_id)
        else:
            total_query = total_query.where(Warehouse.hospital_id.is_(None))

        total = await self.db.execute(total_query)
        total_count = total.scalar() or 0
        return build_paginated_result([WarehouseResponse.model_validate(w) for w in items], total_count, page, size)

    async def get_warehouse(self, warehouse_id: int, hospital_id: int | None) -> WarehouseResponse:
        warehouse = await self.db.get(Warehouse, warehouse_id)
        if not warehouse or warehouse.hospital_id != hospital_id:
            raise HTTPException(status_code=404, detail="Warehouse not found")
        return WarehouseResponse.model_validate(warehouse)

    async def update_warehouse(self, warehouse_id: int, data: WarehouseUpdate, hospital_id: int | None) -> WarehouseResponse:
        warehouse = await self.db.get(Warehouse, warehouse_id)
        if not warehouse or warehouse.hospital_id != hospital_id or getattr(warehouse, 'is_deleted', False):
            raise HTTPException(status_code=404, detail="Warehouse not found")

        update_data = data.model_dump(exclude_unset=True)
        if "code" in update_data and update_data["code"] is not None:
            new_code = update_data["code"].strip()
            if new_code.lower() != (warehouse.code or "").lower():
                existing = await self.warehouse_repo.get_by_code(new_code, hospital_id=hospital_id)
                if existing and existing.id != warehouse_id:
                    raise ConflictException(f"Warehouse with code '{new_code}' already exists")
                warehouse.code = new_code

        if "name" in update_data and update_data["name"] is not None:
            new_name = update_data["name"].strip()
            if new_name.lower() != (warehouse.name or "").lower():
                existing = await self.warehouse_repo.get_by_name(new_name, hospital_id=hospital_id)
                if existing and existing.id != warehouse_id:
                    raise ConflictException(f"Warehouse with name '{new_name}' already exists")
                warehouse.name = new_name

        if "location" in update_data:
            warehouse.location = update_data["location"]
        if "capacity" in update_data:
            warehouse.capacity = update_data["capacity"]
        if "is_active" in update_data:
            warehouse.is_active = update_data["is_active"]

        await self.db.flush()
        return WarehouseResponse.model_validate(warehouse)

    async def delete_warehouse(self, warehouse_id: int, hospital_id: int | None) -> None:
        warehouse = await self.db.get(Warehouse, warehouse_id)
        if not warehouse or warehouse.hospital_id != hospital_id:
            raise HTTPException(status_code=404, detail="Warehouse not found")

        # Soft delete logic or check if empty
        stock_count = await self.db.execute(select(func.count(WarehouseStock.id)).where(WarehouseStock.warehouse_id == warehouse_id, WarehouseStock.quantity > 0))
        if stock_count.scalar() > 0:
            raise HTTPException(status_code=400, detail="Cannot delete warehouse with active stock")

        await self.db.delete(warehouse)
        await self.db.flush()


    async def get_reorder_alerts(
        self, hospital_id: int | None = None, page: int = 1, size: int = 50
    ) -> list[ReorderAlertResponse]:
        skip = (page - 1) * size
        alerts = await self.alert_repo.list_active(hospital_id=hospital_id, skip=skip, limit=size)
        result = []
        for alert in alerts:
            item = await self.item_repo.get_by_id(alert.item_id)
            result.append(ReorderAlertResponse(
                id=alert.id,
                item_id=alert.item_id,
                item_name=item.name if item else "",
                sku=item.sku if item else "",
                current_quantity=alert.current_quantity,
                reorder_level=alert.reorder_level,
                status=alert.status,
                created_at=alert.created_at,
            ))
        return result

    async def get_stock_summary(self, hospital_id: int | None) -> StockSummary:
        total_items = await self.db.scalar(select(func.count(WarehouseStock.id)).join(Warehouse).where(Warehouse.hospital_id == hospital_id)) or 0
        total_quantity = await self.db.scalar(select(func.sum(WarehouseStock.quantity)).join(Warehouse).where(Warehouse.hospital_id == hospital_id)) or 0
        total_value = await self.db.scalar(select(func.sum(WarehouseStock.quantity * InventoryItem.unit_cost)).join(Warehouse).join(InventoryItem, WarehouseStock.inventory_item_id == InventoryItem.id).where(Warehouse.hospital_id == hospital_id)) or 0.0
        low_stock_count = await self.db.scalar(select(func.count(WarehouseStock.id)).join(Warehouse).join(InventoryItem, WarehouseStock.inventory_item_id == InventoryItem.id).where(Warehouse.hospital_id == hospital_id, WarehouseStock.quantity < InventoryItem.reorder_level)) or 0
        active_wh = await self.warehouse_repo.count_active(hospital_id=hospital_id)
        inactive_wh = await self.warehouse_repo.count_inactive(hospital_id=hospital_id)
        total_wh = active_wh + inactive_wh

        return StockSummary(
            total_items=total_items,
            total_quantity=int(total_quantity),
            low_stock_count=low_stock_count,
            expired_count=0,
            total_value=float(total_value),
            stock_alerts=low_stock_count,
            active_warehouse_units=active_wh,
            inactive_warehouse_units=inactive_wh,
            total_warehouses=total_wh,
            total_vendors=0
        )

    async def get_consumption_report(
        self, period: str = "monthly", hospital_id: int | None = None
    ) -> list[ConsumptionReport]:
        normalized_period = (period or "monthly").strip().lower()
        valid_periods = {"daily", "weekly", "monthly", "yearly", "all", "overall"}
        if normalized_period not in valid_periods:
            raise BadRequestException(
                f"Invalid period parameter. Allowed values: {', '.join(sorted(valid_periods))}"
            )

        from datetime import timedelta
        now = utc_now()
        start = None
        end = now.replace(hour=23, minute=59, second=59, microsecond=999999)

        if normalized_period == "daily":
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        elif normalized_period == "weekly":
            start = (now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        elif normalized_period == "monthly":
            start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        elif normalized_period == "yearly":
            start = now.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
        elif normalized_period in ("all", "overall"):
            start = None
            end = None

        raw_data = await self.transaction_repo.get_consumption_report(start, end, hospital_id=hospital_id)
        return [
            ConsumptionReport(
                period=normalized_period,
                item_id=item["item_id"],
                item_name=item["item_name"],
                sku=item["sku"],
                total_consumed=item["total_consumed"],
                total_value=item["total_value"],
            )
            for item in raw_data
        ]

