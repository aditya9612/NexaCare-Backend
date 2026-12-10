from typing import Any
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, NotFoundException, ConflictException
from app.core.dependencies import resolve_tenant_id
from app.models.vendor_model import Vendor
from app.models.expense_model import Expense
from app.models.inventory_model import InventoryItem
from app.repositories.vendor_repository import VendorRepository
from app.repositories.audit_repository import AuditRepository
from app.schemas.vendor_schema import VendorCreate, VendorUpdate, VendorResponse
from app.utils.pagination import build_paginated_result


class VendorService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.vendor_repo = VendorRepository(db)
        self.audit_repo = AuditRepository(db)

    def _resolve_context(self, user_id: int | None, hospital_id: int | None, current_user: Any = None):
        if current_user is not None:
            if hospital_id is None:
                hospital_id = resolve_tenant_id(current_user)
            if user_id is None:
                user_id = getattr(current_user, "id", None)
        return user_id, hospital_id

    async def create_vendor(self, data: VendorCreate, user_id: int | None = None, hospital_id: int | None = None, current_user: Any = None) -> VendorResponse:
        from app.core.dependencies import validate_tenant_body_match
        from app.core.exceptions import BadRequestException
        user_id, hospital_id = self._resolve_context(user_id, hospital_id, current_user)
        if hospital_id is None:
            raise BadRequestException("Target hospital tenant must be specified for vendor creation.")
        if getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, hospital_id)
        existing = await self.vendor_repo.get_by_name(data.name, hospital_id=hospital_id)
        if existing:
            raise ConflictException(f"Vendor with name '{data.name}' already exists")

        vendor_data = data.model_dump()
        vendor_data["hospital_id"] = hospital_id
        status_val = vendor_data.pop("status", None)
        explicit_is_active = vendor_data.get("is_active")
        if explicit_is_active is not None:
            vendor_data["is_active"] = bool(explicit_is_active)
        elif status_val is not None:
            vendor_data["is_active"] = str(status_val).strip().lower() == "active"
        else:
            vendor_data["is_active"] = True
        vendor = Vendor(**vendor_data)
        vendor = await self.vendor_repo.create(vendor)
        if user_id is not None:
            await self.audit_repo.create("create", "vendor", user_id=user_id, resource_id=str(vendor.id), hospital_id=hospital_id)

        try:
            from app.services.notification_service import NotificationService
            type_str = f" ({vendor.vendor_type})" if getattr(vendor, "vendor_type", None) else ""
            await NotificationService(self.db).notify_accountants(
                hospital_id=hospital_id or getattr(vendor, "hospital_id", None),
                title="New Vendor Added",
                message=f"New vendor '{vendor.name}'{type_str} has been added.",
                notification_type="VENDOR_CREATED",
                reference_type="VENDOR",
                reference_id=vendor.id,
                priority="NORMAL",
            )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch vendor created notification to accountants: %s", notif_exc)

        return VendorResponse.model_validate(vendor)

    async def list_vendors(
        self,
        page: int = 1,
        size: int = 20,
        vendor_type: str | None = None,
        search: str | None = None,
        hospital_id: int | None = None,
        current_user: Any = None
    ):
        _, hospital_id = self._resolve_context(None, hospital_id, current_user)
        skip = (page - 1) * size
        vendors = await self.vendor_repo.list_all(skip=skip, limit=size, vendor_type=vendor_type, hospital_id=hospital_id, search=search)
        total = await self.vendor_repo.count_all(vendor_type=vendor_type, hospital_id=hospital_id, search=search)
        return build_paginated_result(
            [VendorResponse.model_validate(v) for v in vendors], total, page, size
        )

    async def get_vendor(self, vendor_id: int, hospital_id: int | None = None, current_user: Any = None) -> VendorResponse:
        _, hospital_id = self._resolve_context(None, hospital_id, current_user)
        vendor = await self.vendor_repo.get_by_id(vendor_id, hospital_id=hospital_id)
        if not vendor:
            raise NotFoundException(f"Vendor with ID {vendor_id} not found")
        return VendorResponse.model_validate(vendor)

    async def update_vendor(self, vendor_id: int, data: VendorUpdate, user_id: int | None = None, hospital_id: int | None = None, current_user: Any = None) -> VendorResponse:
        user_id, hospital_id = self._resolve_context(user_id, hospital_id, current_user)
        vendor = await self.vendor_repo.get_by_id(vendor_id, hospital_id=hospital_id)
        if not vendor:
            raise NotFoundException(f"Vendor with ID {vendor_id} not found")

        if data.name:
            existing = await self.vendor_repo.get_by_name(data.name, hospital_id=hospital_id)
            if existing and existing.id != vendor_id:
                raise ConflictException(f"Vendor with name '{data.name}' already exists")

        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(vendor, key, value)

        vendor = await self.vendor_repo.update(vendor)
        if user_id is not None:
            await self.audit_repo.create("update", "vendor", user_id=user_id, resource_id=str(vendor.id), hospital_id=hospital_id)
        return VendorResponse.model_validate(vendor)

    async def delete_vendor(self, vendor_id: int, user_id: int | None = None, hospital_id: int | None = None, current_user: Any = None) -> None:
        user_id, hospital_id = self._resolve_context(user_id, hospital_id, current_user)
        vendor = await self.vendor_repo.get_by_id(vendor_id, hospital_id=hospital_id)
        if not vendor:
            raise NotFoundException(f"Vendor with ID {vendor_id} not found")

        # Check if linked to any expenses
        expense_exists = await self.db.scalar(
            select(func.count()).select_from(Expense).where(
                Expense.vendor_id == vendor_id,
                Expense.is_deleted.is_(False)
            )
        )
        if expense_exists and expense_exists > 0:
            raise BadRequestException("Cannot delete vendor as it is linked to one or more expenses")

        # Check if linked to any inventory items
        item_exists = await self.db.scalar(
            select(func.count()).select_from(InventoryItem).where(
                InventoryItem.vendor_id == vendor_id,
                InventoryItem.is_deleted.is_(False)
            )
        )
        if item_exists and item_exists > 0:
            raise BadRequestException("Cannot delete vendor as it is linked to one or more inventory items")

        await self.vendor_repo.soft_delete(vendor)
        await self.audit_repo.create("delete", "vendor", user_id=user_id, resource_id=str(vendor.id), hospital_id=hospital_id)

    async def generate_vendor_bulk_template(self, hospital_id: int | None = None, current_user: Any = None):
        from io import BytesIO
        import openpyxl
        from openpyxl.styles import Font, Alignment, PatternFill, Border, Side
        
        _, hospital_id = self._resolve_context(None, hospital_id, current_user)
        
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Vendors Bulk Import"
        
        headers = [
            "name", "vendor_type", "contact_person", "phone", "email", "address", "gst_number", "service_type"
        ]
        ws.append(headers)
        
        # Configure Header Row Height
        ws.row_dimensions[1].height = 32
        
        # Header Style definition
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
        
        # One valid sample row
        ws.append([
            "Acme Healthcare Solutions",
            "inventory",
            "John Doe",
            "9876543210",
            "johndoe@acme.com",
            "123 Health Ave, Suite 100",
            "27AAAAA1111A1Z1",
            "Medical Equipment"
        ])
        
        # Freeze panes at A2
        ws.freeze_panes = "A2"
        
        # AutoFilter (using openpyxl get_column_letter dynamically based on actual header length)
        ws.auto_filter.ref = f"A1:{openpyxl.utils.get_column_letter(len(headers))}2"
        
        # Set custom column widths
        col_widths = {
            1: 25,  # name
            2: 15,  # vendor_type
            3: 20,  # contact_person
            4: 15,  # phone
            5: 25,  # email
            6: 30,  # address
            7: 20,  # gst_number
            8: 20   # service_type
        }
        for col_idx, width in col_widths.items():
            col_letter = openpyxl.utils.get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = width

        # Reference instructions sheet
        ws_ref = wb.create_sheet(title="Guidelines & Reference")
        ws_ref.append(["Field Name", "Required", "Allowed Values / Format", "Description"])
        ref_rows = [
            ("name", "Yes", "Unique vendor name", "Must be unique within the hospital tenant"),
            ("vendor_type", "Yes", "inventory OR expenses", "Type of vendor (inventory or expenses)"),
            ("contact_person", "No", "Text (up to 100 chars)", "Name of primary representative"),
            ("phone", "No", "10-15 digits", "Contact phone number"),
            ("email", "No", "Valid email format", "Official business email"),
            ("address", "No", "Text", "Full physical or billing address"),
            ("gst_number", "No", "15-character GSTIN", "Government GST registration number"),
            ("service_type", "No", "Text", "Category of goods or services provided"),
        ]
        for r in ref_rows:
            ws_ref.append(list(r))
        ws_ref.row_dimensions[1].height = 24
        for col_idx in range(1, 5):
            c = ws_ref.cell(row=1, column=col_idx)
            c.font = Font(bold=True)
            c.fill = PatternFill(start_color="F2F4F7", end_color="F2F4F7", fill_type="solid")
        ws_ref.column_dimensions["A"].width = 20
        ws_ref.column_dimensions["B"].width = 12
        ws_ref.column_dimensions["C"].width = 30
        ws_ref.column_dimensions["D"].width = 45

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_vendors_from_excel(self, file, user_id: int, hospital_id: int | None = None, current_user: Any = None) -> dict:
        from io import BytesIO
        from pydantic import ValidationError
        import openpyxl
        
        user_id, hospital_id = self._resolve_context(user_id, hospital_id, current_user)
        
        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active
        
        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")
            
        headers = [str(h).replace("*", "").strip().lower() for h in header_row if h is not None]
        required_headers = {"name", "vendor_type"}
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers in the upload template.")
            
        total_rows = 0
        created = 0
        failed = 0
        errors = []
        
        seen_names = set()
        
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
                
                # Check duplicate in file
                normalized_name = name.lower()
                if normalized_name in seen_names:
                    raise BadRequestException(f"Duplicate vendor name '{name}' found in upload file.")
                seen_names.add(normalized_name)
                
                vendor_type_raw = row_dict.get("vendor_type")
                if not vendor_type_raw:
                    raise BadRequestException("vendor_type is required.")
                vendor_type = str(vendor_type_raw).strip().lower()
                if vendor_type == "expense":
                    vendor_type = "expenses"
                
                # Build VendorCreate model to execute all validators
                vendor_create = VendorCreate(
                    name=name,
                    vendor_type=vendor_type,
                    contact_person=row_dict.get("contact_person"),
                    phone=row_dict.get("phone"),
                    email=row_dict.get("email"),
                    address=row_dict.get("address"),
                    gst_number=row_dict.get("gst_number"),
                    service_type=row_dict.get("service_type")
                )
                
                await self.create_vendor(vendor_create, user_id, hospital_id=hospital_id)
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

    async def export_vendors(
        self,
        format_type: str,
        hospital_id: int | None = None,
        current_user: Any = None
    ) -> tuple[Any, str]:
        from io import BytesIO
        from datetime import datetime, date
        import os

        _, hospital_id = self._resolve_context(None, hospital_id, current_user)

        clean_format = str(format_type).strip().lower()
        if clean_format not in ("excel", "pdf"):
            raise BadRequestException("Invalid format specified for export")

        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import apply_excel_hospital_header, style_excel_header_row, auto_fit_columns

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)

        # Retrieve all non-deleted vendors strictly scoped to hospital
        vendors = await self.vendor_repo.get_all_active(hospital_id=hospital_id)

        if clean_format == "excel":
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Vendors Export"

            headers = [
                "Sr. No.", "name", "vendor_type", "contact_person", "phone",
                "email", "address", "gst_number", "service_type", "is_active",
                "created_at", "updated_at"
            ]

            hdr_row = apply_excel_hospital_header(ws, branding, "Vendors Export", total_records=len(vendors))
            style_excel_header_row(ws, headers, header_row_idx=hdr_row)

            for sr_no, v in enumerate(vendors, start=1):
                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(v.name),
                    sanitize_excel_cell(v.vendor_type),
                    sanitize_excel_cell(v.contact_person or ""),
                    sanitize_excel_cell(v.phone or ""),
                    sanitize_excel_cell(v.email or ""),
                    sanitize_excel_cell(v.address or ""),
                    sanitize_excel_cell(v.gst_number or ""),
                    sanitize_excel_cell(v.service_type or ""),
                    sanitize_excel_cell("Active" if v.is_active else "Inactive"),
                    sanitize_excel_cell(format_datetime_ist_12h(v.created_at, assume_utc_if_naive=True, empty="") if isinstance(v.created_at, datetime) else str(v.created_at)),
                    sanitize_excel_cell(format_datetime_ist_12h(v.updated_at, assume_utc_if_naive=True, empty="") if isinstance(v.updated_at, datetime) else str(v.updated_at))
                ]
                ws.append(row)

            auto_fit_columns(ws)

            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif clean_format == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from app.utils.helpers import format_datetime_ist_12h, utc_now
            from reportlab.pdfbase import pdfmetrics
            from reportlab.pdfbase.ttfonts import TTFont
            from xhtml2pdf import default

            font_path = os.path.abspath("app/static/fonts/DejaVuSans.ttf")
            if "DejaVuSans" not in pdfmetrics.getRegisteredFontNames() and os.path.exists(font_path):
                pdfmetrics.registerFont(TTFont("DejaVuSans", font_path))

            default.DEFAULT_FONT["dejavusans"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-bold"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-oblique"] = "DejaVuSans"
            default.DEFAULT_FONT["dejavusans-boldoblique"] = "DejaVuSans"

            env = Environment(loader=FileSystemLoader("app/templates"))
            template = env.get_template("vendors_export_template.html")

            def wrap_unbroken_text(text: str, max_chars: int = 12) -> str:
                if not text:
                    return ""
                words = text.split(" ")
                processed_words = []
                for word in words:
                    if len(word) > max_chars:
                        chunks = [word[i:i+max_chars] for i in range(0, len(word), max_chars)]
                        processed_words.append("​".join(chunks))
                    else:
                        processed_words.append(word)
                return " ".join(processed_words)

            def wrap_val(val, max_chars: int = 12) -> str:
                if val is None:
                    return ""
                return wrap_unbroken_text(str(val), max_chars)

            formatted_vendors = []
            for v in vendors:
                formatted_vendors.append({
                    "id": v.id,
                    "name": wrap_val(v.name, 12),
                    "vendor_type": v.vendor_type.capitalize() if v.vendor_type else "",
                    "contact_person": wrap_val(v.contact_person, 12),
                    "phone": wrap_val(v.phone, 12),
                    "email": wrap_val(v.email, 12),
                    "address": wrap_val(v.address, 12),
                    "gst_number": wrap_val(v.gst_number, 12),
                    "service_type": wrap_val(v.service_type, 12),
                    "is_active": v.is_active,
                    "created_at": format_datetime_ist_12h(v.created_at, assume_utc_if_naive=True, empty="") if isinstance(v.created_at, datetime) else str(v.created_at),
                    "updated_at": format_datetime_ist_12h(v.updated_at, assume_utc_if_naive=True, empty="") if isinstance(v.updated_at, datetime) else str(v.updated_at)
                })

            html_content = template.render(
                vendors=formatted_vendors,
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
                report_title="Vendors Report",
                total_records=len(vendors),
            )

            pdf_data = html_to_pdf(html_content)
            return pdf_data, "application/pdf"
        else:
            raise BadRequestException("Invalid format specified for export")
