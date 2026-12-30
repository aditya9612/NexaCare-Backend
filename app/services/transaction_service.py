from datetime import date, datetime
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import BillingStatus
from app.core.exceptions import BadRequestException, NotFoundException
from app.models.billing_model import Payment
from app.models.transaction_history_model import TransactionHistory
from app.repositories.audit_repository import AuditRepository
from app.repositories.billing_repository import BillingRepository
from app.repositories.transaction_repository import TransactionRepository
from app.schemas.transaction_schema import TransactionCreate, TransactionUpdate, TransactionResponse
from app.services.billing_service import BillingService
from app.utils.helpers import format_datetime_ist_12h, utc_now
from app.utils.pagination import build_paginated_result
from app.core.dependencies import resolve_tenant_id


class TransactionService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = TransactionRepository(db)
        self.billing_repo = BillingRepository(db)
        self.audit_repo = AuditRepository(db)

    async def create_transaction(self, data: TransactionCreate, user_id: int, current_user = None, hospital_id: int | None = None) -> TransactionResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        billing = await self.billing_repo.get_by_id(data.billing_id, hospital_id=target_hospital_id)
        if not billing:
            raise NotFoundException("Billing record not found")

        if target_hospital_id and getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        from app.core.guards.provisional_patient_guard import check_patient_not_provisional_by_id
        await check_patient_not_provisional_by_id(
            billing.patient_id, target_hospital_id or getattr(billing, "hospital_id", None), self.db
        )

        if billing.status == BillingStatus.CANCELLED:
            raise BadRequestException("Cannot add transaction to a cancelled bill")

        is_refund = data.is_refund or False
        is_completed = data.status is None or data.status.lower() == "completed"

        if is_completed:
            total_amt = billing.total_amount or 0.0
            paid_amt = billing.paid_amount or 0.0
            if is_refund:
                if data.amount > paid_amt:
                    raise BadRequestException("Refund amount exceeds paid amount")
                billing.paid_amount = round(paid_amt - data.amount, 2)
            else:
                b_status = str(billing.status).strip().lower() if billing.status else ""
                is_fully_paid = b_status == BillingStatus.PAID.lower() or (total_amt > 0 and paid_amt >= total_amt)

                from sqlalchemy import select
                existing_payments_res = await self.db.scalars(
                    select(Payment).where(
                        Payment.billing_id == data.billing_id,
                        Payment.is_refund.is_(False),
                        Payment.status == "completed",
                    )
                )
                existing_payments = list(existing_payments_res.all())

                req_method = (data.payment_method or "").strip().lower()
                if req_method == "cheques":
                    req_method = "cheque"
                req_ref = data.transaction_ref.strip() if data.transaction_ref and data.transaction_ref.strip() else None

                is_duplicate = is_fully_paid
                if not is_duplicate:
                    for p in existing_payments:
                        p_ref = p.transaction_ref.strip() if p.transaction_ref and p.transaction_ref.strip() else None
                        p_method = (p.payment_method or "").strip().lower()
                        if p_method == "cheques":
                            p_method = "cheque"

                        if req_ref and p_ref and req_ref.lower() == p_ref.lower():
                            is_duplicate = True
                            break

                        if (
                            round(p.amount, 2) == round(data.amount, 2)
                            and p_method == req_method
                            and (p_ref == req_ref or (p_ref is None and req_ref is None))
                        ):
                            is_duplicate = True
                            break

                if is_duplicate:
                    raise BadRequestException("Payment record already exists for this bill")

                balance_due = round(total_amt - paid_amt, 2)
                if data.amount > balance_due:
                    raise BadRequestException("Payment amount exceeds balance due")
                billing.paid_amount = round(paid_amt + data.amount, 2)

        payment = Payment(
            billing_id=data.billing_id,
            amount=data.amount,
            payment_method=data.payment_method,
            transaction_ref=data.transaction_ref,
            payment_date=data.payment_date or utc_now(),
            status=data.status or "completed",
            is_refund=is_refund,
            refund_reason=data.refund_reason,
            received_by=user_id,
        )

        payment = await self.repo.create(payment)

        if is_completed:
            # Create corresponding transaction history event only when transaction is completed
            from app.services.transaction_history_service import TransactionHistoryService
            event_type = "REFUND_ISSUED" if is_refund else "PAYMENT_RECEIVED"
            ref_prefix = "REF" if is_refund else "PAY"
            desc_action = "Refund Issued" if is_refund else "Payment Received"

            await TransactionHistoryService(self.db).create_event(
                event_type=event_type,
                reference_no=payment.transaction_ref or f"{ref_prefix}-{payment.id}",
                description=f"{desc_action} on bill {billing.bill_number or ''} via {payment.payment_method}",
                amount=payment.amount,
                source_module="refunds" if is_refund else "payments",
                source_id=payment.id,
                status=payment.status,
                user_id=user_id,
                hospital_id=billing.hospital_id,
            )

            await BillingService(self.db)._recalculate_billing(billing)

        await self.audit_repo.create("create", "transaction", user_id=user_id, resource_id=str(payment.id))

        try:
            from app.services.notification_service import NotificationService
            action_desc = "Refund" if is_refund else "Payment"
            method_desc = f" via {payment.payment_method}" if payment.payment_method else ""
            bill_desc = f" for bill #{billing.bill_number}" if getattr(billing, "bill_number", None) else ""
            await NotificationService(self.db).notify_accountants(
                hospital_id=getattr(billing, "hospital_id", None) or getattr(payment, "hospital_id", None) or target_hospital_id,
                title=f"Transaction Recorded ({action_desc})",
                message=f"{action_desc} of ₹{payment.amount:,.2f} recorded{bill_desc}{method_desc}.",
                notification_type="TRANSACTION_RECORDED",
                reference_type="TRANSACTION",
                reference_id=payment.id,
                priority="NORMAL",
            )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning("Failed to dispatch transaction notification to accountants: %s", notif_exc)

        return TransactionResponse.model_validate(payment)

    async def get_transaction(self, transaction_id: int, current_user = None) -> TransactionResponse:
        hospital_id = resolve_tenant_id(current_user)
        payment = await self.repo.get_by_id(transaction_id, hospital_id=hospital_id)
        if not payment:
            raise NotFoundException("Transaction not found")
        return TransactionResponse.model_validate(payment)

    async def update_transaction(self, transaction_id: int, data: TransactionUpdate, user_id: int, current_user = None, hospital_id: int | None = None) -> TransactionResponse:
        from app.core.dependencies import resolve_tenant_id, validate_tenant_body_match
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        payment = await self.repo.get_by_id(transaction_id, hospital_id=target_hospital_id)
        if not payment:
            raise NotFoundException("Transaction not found")

        if target_hospital_id and getattr(data, "hospital_id", None) is not None:
            validate_tenant_body_match(data.hospital_id, target_hospital_id)

        billing = await self.billing_repo.get_by_id(payment.billing_id, hospital_id=target_hospital_id)
        if not billing:
            raise NotFoundException("Billing record not found")

        old_completed = payment.status.lower() == "completed"
        old_is_refund = payment.is_refund or False
        old_amount = payment.amount

        # Update the payment properties
        for key, value in data.model_dump(exclude_unset=True).items():
            setattr(payment, key, value)

        new_completed = payment.status.lower() == "completed"
        new_is_refund = payment.is_refund or False
        new_amount = payment.amount

        # Recalculate billing balance & status if completion or amount changed
        if old_completed or new_completed:
            temp_paid = billing.paid_amount
            if old_completed:
                if old_is_refund:
                    temp_paid = round(temp_paid + old_amount, 2)
                else:
                    temp_paid = round(temp_paid - old_amount, 2)

            if new_completed:
                if new_is_refund:
                    temp_paid = round(temp_paid - new_amount, 2)
                else:
                    temp_paid = round(temp_paid + new_amount, 2)

            if temp_paid < 0:
                raise BadRequestException("Invalid transaction update: paid amount cannot be negative")
            if temp_paid > round(billing.total_amount, 2):
                raise BadRequestException("Invalid transaction update: paid amount exceeds bill total amount")

            billing.paid_amount = temp_paid
            await BillingService(self.db)._recalculate_billing(billing)

        payment = await self.repo.update(payment)

        # Update corresponding transaction history entry
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import select

        source_module = "refunds" if payment.is_refund else "payments"
        hist_res = await self.db.execute(
            select(TransactionHistory).where(
                TransactionHistory.source_module == source_module,
                TransactionHistory.source_id == payment.id,
                TransactionHistory.is_deleted.is_(False)
            )
        )
        hist = hist_res.scalar_one_or_none()
        if hist:
            hist.amount = payment.amount
            hist.status = payment.status
            hist.event_type = "REFUND_ISSUED" if payment.is_refund else "PAYMENT_RECEIVED"
            if payment.transaction_ref:
                hist.reference_no = payment.transaction_ref
            if billing.hospital_id:
                hist.hospital_id = billing.hospital_id
        elif new_completed:
            from app.services.transaction_history_service import TransactionHistoryService
            event_type = "REFUND_ISSUED" if payment.is_refund else "PAYMENT_RECEIVED"
            ref_prefix = "REF" if payment.is_refund else "PAY"
            desc_action = "Refund Issued" if payment.is_refund else "Payment Received"
            await TransactionHistoryService(self.db).create_event(
                event_type=event_type,
                reference_no=payment.transaction_ref or f"{ref_prefix}-{payment.id}",
                description=f"{desc_action} on bill {billing.bill_number or ''} via {payment.payment_method}",
                amount=payment.amount,
                source_module=source_module,
                source_id=payment.id,
                status=payment.status,
                user_id=user_id,
                hospital_id=billing.hospital_id,
            )

        await self.audit_repo.create("update", "transaction", user_id=user_id, resource_id=str(payment.id))
        return TransactionResponse.model_validate(payment)

    async def delete_transaction(self, transaction_id: int, user_id: int, current_user = None, hospital_id: int | None = None) -> None:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        payment = await self.repo.get_by_id(transaction_id, hospital_id=target_hospital_id)
        if not payment:
            raise NotFoundException("Transaction not found")

        billing = await self.billing_repo.get_by_id(payment.billing_id, hospital_id=target_hospital_id)
        if not billing:
            raise NotFoundException("Billing record not found")

        if payment.status.lower() == "completed":
            if payment.is_refund:
                billing.paid_amount = round(billing.paid_amount + payment.amount, 2)
            else:
                billing.paid_amount = round(billing.paid_amount - payment.amount, 2)

            if billing.paid_amount < 0:
                billing.paid_amount = 0.0

            await BillingService(self.db)._recalculate_billing(billing)

        await self.repo.delete(payment)

        # Soft delete corresponding transaction history entry
        from app.models.transaction_history_model import TransactionHistory
        from sqlalchemy import update

        source_module = "refunds" if payment.is_refund else "payments"
        stmt = update(TransactionHistory).where(
            TransactionHistory.source_module == source_module,
            TransactionHistory.source_id == payment.id,
            TransactionHistory.is_deleted.is_(False)
        # pyrefly: ignore [unexpected-keyword]
        ).values(is_deleted=True, deleted_at=utc_now())
        await self.db.execute(stmt)

        await self.audit_repo.create("delete", "transaction", user_id=user_id, resource_id=str(transaction_id))

    async def list_transactions(
        self,
        page: int = 1,
        size: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        billing_id: int | None = None,
        payment_method: str | None = None,
        status: str | None = None,
        start_date: date | datetime | None = None,
        end_date: date | datetime | None = None,
        q: str | None = None,
        current_user = None,
    ):
        hospital_id = resolve_tenant_id(current_user)
        skip = (page - 1) * size
        items = await self.repo.list_all(
            skip=skip,
            limit=size,
            sort_by=sort_by,
            sort_order=sort_order,
            billing_id=billing_id,
            payment_method=payment_method,
            status=status,
            start_date=start_date,
            end_date=end_date,
            q=q,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_all(
            billing_id=billing_id,
            payment_method=payment_method,
            status=status,
            start_date=start_date,
            end_date=end_date,
            q=q,
            hospital_id=hospital_id,
        )
        responses = [TransactionResponse.model_validate(item) for item in items]
        return build_paginated_result(responses, total, page, size)

    async def generate_transactions_bulk_template(self, current_user = None):
        hospital_id = resolve_tenant_id(current_user)
        from io import BytesIO
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from sqlalchemy import select
        from app.models.billing_model import Billing

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Transactions Bulk Import"

        headers = [
            "Bill Number", "amount", "payment_method", "transaction_ref", "payment_date", "status", "is_refund", "refund_reason"
        ]
        ws.append(headers)

        # Apply Header Styling
        ws.row_dimensions[1].height = 32
        ws.freeze_panes = "A2"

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

        # Prefer an actual active/existing bill number from the database.
        # If no bill exists, leave the sample cell blank.
        stmt = select(Billing.bill_number).where(Billing.is_deleted == False)
        if hospital_id is not None:
            stmt = stmt.where(Billing.hospital_id == hospital_id)
        stmt = stmt.limit(1)
        res = await self.db.execute(stmt)
        bill_number = res.scalar_one_or_none()

        # One valid sample row
        ws.append([
            bill_number if bill_number is not None else "",
            1500.00,
            "upi",
            "TXN12345678",
            "2026-08-18 11:30:00",
            "completed",
            "false",
            ""
        ])

        # Set custom column widths
        column_widths = {
            1: 22,  # Bill Number
            2: 12,  # amount
            3: 18,  # payment_method
            4: 22,  # transaction_ref
            5: 22,  # payment_date
            6: 15,  # status
            7: 12,  # is_refund
            8: 25   # refund_reason
        }
        for col_idx, width in column_widths.items():
            col_letter = openpyxl.utils.get_column_letter(col_idx)
            ws.column_dimensions[col_letter].width = width

        # Set AutoFilter covering A1:H2
        ws.auto_filter.ref = "A1:H2"

        stream = BytesIO()
        wb.save(stream)
        stream.seek(0)
        return stream

    async def import_transactions_from_excel(self, file, user_id: int, current_user = None, hospital_id: int | None = None) -> dict:
        from app.core.dependencies import resolve_tenant_id
        target_hospital_id = hospital_id if hospital_id is not None else resolve_tenant_id(current_user)
        hospital_id = target_hospital_id
        from io import BytesIO
        from pydantic import ValidationError
        import openpyxl

        contents = await file.read()
        wb = openpyxl.load_workbook(BytesIO(contents))
        ws = wb.active

        header_row = next(ws.iter_rows(max_row=1, values_only=True), None)
        if not header_row:
            raise BadRequestException("The uploaded file is empty or has no headers.")

        headers = [str(h).strip().lower() for h in header_row if h is not None]
        required_headers = {"bill number", "amount", "payment_method"}
        if not required_headers.issubset(set(headers)):
            raise BadRequestException("Missing required headers in the upload template.")

        total_rows = 0
        created = 0
        failed = 0
        errors = []

        seen_refs = set()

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
                # 1. Bill Number parsing & resolution
                bill_number_raw = row_dict.get("bill number")
                if bill_number_raw is None:
                    raise BadRequestException("Bill Number is required.")
                bill_number = str(bill_number_raw).strip()

                from app.models.billing_model import Billing
                from app.core.constants import BillingStatus
                from sqlalchemy import select

                stmt = select(Billing).where(Billing.bill_number == bill_number, Billing.is_deleted == False)
                if hospital_id is not None:
                    stmt = stmt.where(Billing.hospital_id == hospital_id)
                res = await self.db.execute(stmt)
                billing = res.scalar_one_or_none()
                if not billing:
                    raise BadRequestException(f"Bill '{bill_number}' not found")

                # Allow transaction creation only when billing.status == BillingStatus.PAID
                if billing.status != BillingStatus.PAID:
                    raise BadRequestException("Transactions can only be added to completed bills")

                billing_id = billing.id

                # 2. amount parsing
                amount_raw = row_dict.get("amount")
                if amount_raw is None:
                    raise BadRequestException("amount is required.")
                try:
                    amount = round(float(amount_raw), 2)
                except (ValueError, TypeError):
                    raise BadRequestException(f"Invalid numeric value for amount: {amount_raw}")

                # 3. payment_method parsing
                pm_raw = row_dict.get("payment_method")
                if pm_raw is None:
                    raise BadRequestException("payment_method is required.")
                payment_method = str(pm_raw).strip()

                # 4. transaction_ref parsing & sheet duplicate check
                ref_val = row_dict.get("transaction_ref")
                transaction_ref = None
                if ref_val is not None and str(ref_val).strip() != "":
                    transaction_ref = str(ref_val).strip()
                    if transaction_ref in seen_refs:
                        raise BadRequestException(f"Duplicate transaction_ref found in upload file: {transaction_ref}")
                    seen_refs.add(transaction_ref)

                # 5. payment_date parsing
                payment_date_val = row_dict.get("payment_date")
                payment_date = None
                if payment_date_val is not None:
                    if isinstance(payment_date_val, datetime):
                        payment_date = payment_date_val
                    elif isinstance(payment_date_val, date) and not isinstance(payment_date_val, datetime):
                        payment_date = datetime.combine(payment_date_val, datetime.min.time())
                    elif isinstance(payment_date_val, (int, float)) and not isinstance(payment_date_val, bool):
                        try:
                            from openpyxl.utils.datetime import from_excel
                            payment_date = from_excel(payment_date_val)
                        except Exception:
                            raise BadRequestException(f"Invalid numeric date value for payment_date: {payment_date_val}")
                    else:
                        try:
                            p_str = str(payment_date_val).strip()
                            # Check if string represents an Excel serial date number
                            try:
                                float_val = float(p_str)
                                from openpyxl.utils.datetime import from_excel
                                payment_date = from_excel(float_val)
                            except ValueError:
                                # Try standard string date formats
                                for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d"):
                                    try:
                                        payment_date = datetime.strptime(p_str, fmt)
                                        break
                                    except ValueError:
                                        continue
                                if payment_date is None:
                                    payment_date = datetime.fromisoformat(p_str)
                        except Exception:
                            raise BadRequestException(f"Invalid datetime format for payment_date: {payment_date_val}")

                # 6. status
                status = "completed"
                status_raw = row_dict.get("status")
                if status_raw is not None:
                    status = str(status_raw).strip()

                # 7. is_refund
                is_refund_val = row_dict.get("is_refund")
                is_refund = False
                if is_refund_val is not None:
                    if isinstance(is_refund_val, bool):
                        is_refund = is_refund_val
                    else:
                        is_refund_str = str(is_refund_val).strip().lower()
                        if is_refund_str in ("true", "1", "yes"):
                            is_refund = True
                        elif is_refund_str in ("false", "0", "no"):
                            is_refund = False
                        else:
                            raise BadRequestException(f"Invalid boolean value for is_refund: {is_refund_val}")

                # 8. refund_reason
                refund_reason = None
                rr_raw = row_dict.get("refund_reason")
                if rr_raw is not None:
                    refund_reason = str(rr_raw).strip()

                # Validate using TransactionCreate schema
                txn_create = TransactionCreate(
                    billing_id=billing_id,
                    amount=amount,
                    payment_method=payment_method,
                    transaction_ref=transaction_ref,
                    payment_date=payment_date,
                    status=status,
                    is_refund=is_refund,
                    refund_reason=refund_reason
                )

                # Process row sequentially using existing financial validations
                await self.create_transaction(txn_create, user_id, current_user=current_user)
                created += 1

            except ValidationError as e:
                failed += 1
                err_msg = "; ".join([f"{'.'.join(str(loc) for loc in error['loc'])}: {error['msg']}" for error in e.errors()])
                errors.append({
                    "row": row_idx,
                    "error": err_msg
                })
            except BadRequestException as e:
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
            except Exception as e:
                failed += 1
                errors.append({
                    "row": row_idx,
                    "error": str(e.error if hasattr(e, 'error') else str(e))
                })

        await self.db.flush()
        return {
            "total_rows": total_rows,
            "created": created,
            "failed": failed,
            "errors": errors
        }

    async def export_transactions(
        self,
        format_type: str,
        billing_id: int | None = None,
        payment_method: str | None = None,
        status: str | None = None,
        start_date: date | None = None,
        end_date: date | None = None,
        q: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        current_user = None,
    ):
        hospital_id = resolve_tenant_id(current_user)
        from io import BytesIO
        from datetime import datetime, date
        from sqlalchemy import select

        # Retrieve all active transactions matching filters
        payments = await self.repo.get_all_active(
            billing_id=billing_id,
            payment_method=payment_method,
            status=status,
            start_date=start_date,
            end_date=end_date,
            q=q,
            sort_by=sort_by,
            sort_order=sort_order,
            hospital_id=hospital_id,
        )

        # Load associated billing records and patients for bill_number/patient lookup
        from app.models.billing_model import Billing
        from app.models.patient_model import Patient

        billing_ids = {p.billing_id for p in payments if p.billing_id}
        billing_map = {}
        patients_map = {}

        if billing_ids:
            b_stmt = select(Billing.id, Billing.bill_number, Billing.patient_id).where(
                Billing.id.in_(billing_ids)
            )
            if hospital_id is not None:
                b_stmt = b_stmt.where(Billing.hospital_id == hospital_id)
            b_res = await self.db.execute(b_stmt)
            billing_map = {row[0]: (row[1], row[2]) for row in b_res.all()}

            patient_ids = {p_id for _, p_id in billing_map.values() if p_id}
            if patient_ids:
                p_stmt = select(Patient.id, Patient.first_name, Patient.last_name).where(
                    Patient.id.in_(patient_ids),
                    Patient.is_deleted == False
                )
                if hospital_id is not None:
                    p_stmt = p_stmt.where(Patient.hospital_id == hospital_id)
                p_res = await self.db.execute(p_stmt)
                patients_map = {
                    row[0]: f"{row[1] or ''} {row[2] or ''}".strip()
                    for row in p_res.all()
                }

        from app.services.branding_resolver_service import BrandingResolverService
        from app.utils.excel_security import sanitize_excel_cell
        from app.utils.excel_branding import apply_excel_hospital_header, style_excel_header_row, auto_fit_columns

        branding = await BrandingResolverService.resolve_branding(self.db, current_user, hospital_id=hospital_id)

        if format_type == "excel":
            import openpyxl
            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Transactions Report"

            headers = [
                "Sr. No.", "Bill Number", "Patient Name", "Amount", "Payment Method",
                "Transaction Ref", "Payment Date", "Status", "Is Refund", "Refund Reason",
                "Created At", "Updated At"
            ]

            hdr_row = apply_excel_hospital_header(ws, branding, "Transactions Report", total_records=len(payments))
            style_excel_header_row(ws, headers, header_row_idx=hdr_row)
            for sr_no, p in enumerate(payments, start=1):
                bill_number, p_id = billing_map.get(p.billing_id, ("", None))
                pat_name = patients_map.get(p_id, "") if p_id else ""

                row = [
                    sanitize_excel_cell(sr_no),
                    sanitize_excel_cell(bill_number or "-"),
                    sanitize_excel_cell(pat_name or "-"),
                    sanitize_excel_cell(f"₹{p.amount:.2f}"),
                    sanitize_excel_cell(p.payment_method),
                    sanitize_excel_cell(p.transaction_ref or ""),
                    sanitize_excel_cell(format_datetime_ist_12h(p.payment_date, assume_utc_if_naive=True, empty="") if isinstance(p.payment_date, datetime) else str(p.payment_date)),
                    sanitize_excel_cell(p.status),
                    sanitize_excel_cell("Yes" if p.is_refund else "No"),
                    sanitize_excel_cell(p.refund_reason or ""),
                    sanitize_excel_cell(format_datetime_ist_12h(p.created_at, assume_utc_if_naive=True, empty="") if isinstance(p.created_at, datetime) else str(p.created_at)),
                    sanitize_excel_cell(format_datetime_ist_12h(p.updated_at, assume_utc_if_naive=True, empty="") if isinstance(p.updated_at, datetime) else str(p.updated_at))
                ]
                ws.append(row)

            auto_fit_columns(ws)
            stream = BytesIO()
            wb.save(stream)
            stream.seek(0)
            return stream, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

        elif format_type == "pdf":
            from jinja2 import Environment, FileSystemLoader
            from app.utils.pdf_generator import html_to_pdf
            from app.utils.helpers import format_datetime_ist_12h, utc_now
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
            template = env.get_template("transactions_export_template.html")

            formatted_txns = []
            for p in payments:
                bill_number, p_id = billing_map.get(p.billing_id, ("", None))
                pat_name = patients_map.get(p_id, "") if p_id else ""

                formatted_txns.append({
                    "id": p.id,
                    "billing_id": p.billing_id,
                    "bill_number": bill_number,
                    "patient_name": pat_name,
                    "amount": p.amount,
                    "payment_method": p.payment_method,
                    "transaction_ref": p.transaction_ref,
                    "payment_date": format_datetime_ist_12h(p.payment_date, assume_utc_if_naive=True, empty="") if isinstance(p.payment_date, datetime) else str(p.payment_date),
                    "status": p.status,
                    "is_refund": p.is_refund,
                    "refund_reason": p.refund_reason,
                    "created_at": format_datetime_ist_12h(p.created_at, assume_utc_if_naive=True, empty="") if isinstance(p.created_at, datetime) else str(p.created_at),
                    "updated_at": format_datetime_ist_12h(p.updated_at, assume_utc_if_naive=True, empty="") if isinstance(p.updated_at, datetime) else str(p.updated_at)
                })

            html_content = template.render(
                transactions=formatted_txns,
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
                report_title="Transactions Report",
                total_records=len(payments),
            )

            pdf_data = html_to_pdf(html_content)
            return pdf_data, "application/pdf"
        else:
            raise BadRequestException("Invalid format specified for export")
