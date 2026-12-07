from datetime import date, datetime
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import BadRequestException, NotFoundException
from app.models.transaction_history_model import TransactionHistory
from app.repositories.audit_repository import AuditRepository
from app.repositories.transaction_history_repository import TransactionHistoryRepository
from app.schemas.transaction_history_schema import (
    TransactionHistoryCreate,
    TransactionHistoryResponse,
    DashboardSummaryResponse,
)
from app.utils.helpers import generate_code, utc_now
from app.utils.pagination import build_paginated_result
from app.core.dependencies import resolve_tenant_id


class TransactionHistoryService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = TransactionHistoryRepository(db)
        self.audit_repo = AuditRepository(db)

    async def create_transaction_history(
        self, data: TransactionHistoryCreate, user_id: int, current_user = None
    ) -> TransactionHistoryResponse:
        tx_status = (data.status or "completed").strip().lower()
        if tx_status != "completed":
            raise BadRequestException("Transaction history entry can only be created for completed transactions")

        hospital_id = resolve_tenant_id(current_user)
        payment_id = data.transaction_id
        if payment_id is None and data.source_module and data.source_module.strip().lower() in ("payments", "refunds", "transactions"):
            payment_id = data.source_id

        if payment_id is not None:
            from sqlalchemy import select
            from sqlalchemy.orm import selectinload
            from app.models.billing_model import Payment

            stmt = (
                select(Payment)
                .options(selectinload(Payment.billing))
                .where(Payment.id == payment_id)
            )
            res = await self.db.execute(stmt)
            payment = res.scalar_one_or_none()
            if not payment and data.transaction_id is not None:
                raise NotFoundException("Transaction not found")
            if payment:
                payment_hospital_id = payment.billing.hospital_id if payment.billing else None
                if hospital_id is not None and payment_hospital_id is not None and payment_hospital_id != hospital_id:
                    raise NotFoundException("Transaction not found")
                if (payment.status or "").strip().lower() != "completed":
                    raise BadRequestException("Cannot create transaction history for a transaction that is not completed")
                if hospital_id is None and payment_hospital_id is not None:
                    hospital_id = payment_hospital_id

        ref_no = data.reference_no.strip() if (data.reference_no and data.reference_no.strip()) else generate_code("TXN")
        tx_history = TransactionHistory(
            event_type=data.event_type.strip().upper(),
            reference_no=ref_no,
            description=data.description,
            amount=data.amount,
            status=data.status or "completed",
            source_module=data.source_module.strip().lower(),
            source_id=data.source_id,
            event_date=data.event_date or utc_now(),
            hospital_id=hospital_id,
        )
        tx_history = await self.repo.create(tx_history)
        await self.audit_repo.create("create", "transaction_history", user_id=user_id, resource_id=str(tx_history.id))

        try:
            from app.services.notification_service import NotificationService
            await NotificationService(self.db).notify_accountants(
                hospital_id=hospital_id,
                title=f"Transaction Recorded ({tx_history.event_type})",
                message=f"Transaction {tx_history.reference_no} of ₹{tx_history.amount:,.2f} recorded.",
                notification_type="TRANSACTION_RECORDED",
                reference_type="TRANSACTION_HISTORY",
                reference_id=tx_history.id,
                priority="NORMAL",
            )
        except Exception as notif_exc:
            import logging
            logging.getLogger(__name__).warning(
                "Failed to dispatch transaction history notification to accountants: %s",
                notif_exc,
            )

        return TransactionHistoryResponse.model_validate(tx_history)

    async def create_event(
        self,
        event_type: str,
        reference_no: str | None,
        description: str | None,
        amount: float,
        source_module: str,
        source_id: int,
        status: str = "completed",
        event_date: datetime | None = None,
        user_id: int | None = None,
        hospital_id: int | None = None,
    ) -> TransactionHistory:
        ref_no = reference_no.strip() if (reference_no and reference_no.strip()) else generate_code("TXN")
        tx_history = TransactionHistory(
            event_type=event_type.strip().upper(),
            reference_no=ref_no,
            description=description,
            amount=amount,
            status=status,
            source_module=source_module.strip().lower(),
            source_id=source_id,
            event_date=event_date or utc_now(),
            hospital_id=hospital_id,
        )
        tx_history = await self.repo.create(tx_history)
        await self.audit_repo.create("create", "transaction_history", user_id=user_id or 1, resource_id=str(tx_history.id))
        return tx_history

    async def _sync_pharmacy_transactions(self, hospital_id: int | None = None) -> None:
        from app.models.pharmacy_model import PharmacyInvoice, Purchase
        from sqlalchemy import select
        
        # Sync Invoices
        invoice_query = select(PharmacyInvoice).outerjoin(
            TransactionHistory,
            (TransactionHistory.source_module == "pharmacy_billing") &
            (TransactionHistory.source_id == PharmacyInvoice.id) &
            (TransactionHistory.is_deleted == False)
        ).where(
            TransactionHistory.id.is_(None),
            PharmacyInvoice.is_deleted == False
        )
        if hospital_id is not None:
            invoice_query = invoice_query.where(PharmacyInvoice.hospital_id == hospital_id)
        invoice_result = await self.db.execute(invoice_query)
        invoices_to_sync = invoice_result.scalars().all()
        
        for invoice in invoices_to_sync:
            # Create INVOICE_CREATED
            self.db.add(TransactionHistory(
                event_type="INVOICE_CREATED",
                reference_no=invoice.invoice_number,
                description=f"Pharmacy Invoice Created: {invoice.invoice_number}",
                amount=invoice.total_amount,
                source_module="pharmacy_billing",
                source_id=invoice.id,
                status="completed",
                event_date=invoice.created_at or utc_now(),
                created_at=invoice.created_at or utc_now(),
                updated_at=invoice.updated_at or utc_now(),
                hospital_id=invoice.hospital_id,
            ))
            # Create PAYMENT_RECEIVED
            self.db.add(TransactionHistory(
                event_type="PAYMENT_RECEIVED",
                reference_no=invoice.invoice_number,
                description=f"Pharmacy Invoice Paid: {invoice.invoice_number}",
                amount=invoice.total_amount,
                source_module="pharmacy_billing",
                source_id=invoice.id,
                status="completed",
                event_date=invoice.created_at or utc_now(),
                created_at=invoice.created_at or utc_now(),
                updated_at=invoice.updated_at or utc_now(),
                hospital_id=invoice.hospital_id,
            ))

        # Sync Purchases
        purchase_query = select(Purchase).outerjoin(
            TransactionHistory,
            (TransactionHistory.source_module == "pharmacy_purchases") &
            (TransactionHistory.source_id == Purchase.id) &
            (TransactionHistory.is_deleted == False)
        ).where(
            TransactionHistory.id.is_(None)
        )
        if hospital_id is not None:
            purchase_query = purchase_query.where(Purchase.hospital_id == hospital_id)
        purchase_result = await self.db.execute(purchase_query)
        purchases_to_sync = purchase_result.scalars().all()
        
        for purchase in purchases_to_sync:
            self.db.add(TransactionHistory(
                event_type="EXPENSE_RECORDED",
                reference_no=purchase.purchase_number,
                description=f"Pharmacy Purchase: {purchase.purchase_number}",
                amount=purchase.total_amount,
                source_module="pharmacy_purchases",
                source_id=purchase.id,
                status="completed",
                event_date=purchase.created_at or utc_now(),
                created_at=purchase.created_at or utc_now(),
                updated_at=purchase.updated_at or utc_now(),
                hospital_id=purchase.hospital_id,
            ))

        if invoices_to_sync or purchases_to_sync:
            await self.db.flush()

    async def list_transaction_histories(
        self,
        page: int = 1,
        size: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        event_type: str | None = None,
        status: str | None = None,
        start_date: date | datetime | None = None,
        end_date: date | datetime | None = None,
        reference_no: str | None = None,
        q: str | None = None,
        current_user = None,
    ):
        hospital_id = resolve_tenant_id(current_user)
        # TODO: Move pharmacy synchronization to a dedicated background task or specific trigger workflow
        # await self._sync_pharmacy_transactions(hospital_id=hospital_id)
        skip = (page - 1) * size
        items = await self.repo.list_all(
            skip=skip,
            limit=size,
            sort_by=sort_by,
            sort_order=sort_order,
            event_type=event_type,
            status=status,
            start_date=start_date,
            end_date=end_date,
            reference_no=reference_no,
            q=q,
            hospital_id=hospital_id,
        )
        total = await self.repo.count_all(
            event_type=event_type,
            status=status,
            start_date=start_date,
            end_date=end_date,
            reference_no=reference_no,
            q=q,
            hospital_id=hospital_id,
        )
        responses = [TransactionHistoryResponse.model_validate(item) for item in items]
        return build_paginated_result(responses, total, page, size)

    async def get_transaction_history(self, tx_id: int, current_user = None) -> TransactionHistoryResponse:
        hospital_id = resolve_tenant_id(current_user)
        tx_history = await self.repo.get_by_id(tx_id, hospital_id=hospital_id)
        if not tx_history:
            raise NotFoundException("Transaction History record not found")
        return TransactionHistoryResponse.model_validate(tx_history)

    async def delete_transaction_history(self, tx_id: int, user_id: int, current_user = None) -> None:
        hospital_id = resolve_tenant_id(current_user)
        tx_history = await self.repo.get_by_id(tx_id, hospital_id=hospital_id)
        if not tx_history:
            raise NotFoundException("Transaction History record not found")
        await self.repo.soft_delete(tx_history)
        await self.audit_repo.create("delete", "transaction_history", user_id=user_id, resource_id=str(tx_id))

    async def get_dashboard_summary(self, current_user = None) -> DashboardSummaryResponse:
        hospital_id = resolve_tenant_id(current_user)
        # TODO: Move pharmacy synchronization to a dedicated background task or specific trigger workflow
        # await self._sync_pharmacy_transactions(hospital_id=hospital_id)
        stats = await self.repo.get_aggregated_stats(hospital_id=hospital_id)

        counts = {
            "EXPENSE_RECORDED": 0,
            "INVOICE_CREATED": 0,
            "PAYMENT_RECEIVED": 0,
            "INSURANCE_CLAIM": 0,
            "REFUND_ISSUED": 0,
        }

        from decimal import Decimal
        total_income = Decimal("0.0")
        total_expense = Decimal("0.0")
        total_refunds = Decimal("0.0")
        total_invoices = Decimal("0.0")

        income_types = {"PAYMENT_RECEIVED", "PAYMENT RECEIVED", "PAYMENT"}
        expense_types = {"EXPENSE_RECORDED", "EXPENSE"}
        refund_types = {"REFUND_ISSUED", "REFUND_PROCESSED", "REFUND"}
        invoice_types = {"INVOICE_CREATED", "INVOICE CREATED", "INVOICE"}

        for event_type, amt, count in stats:
            upper_event = event_type.upper().strip()
            counts[upper_event] = count

            amt_dec = Decimal(str(amt))
            if upper_event in income_types:
                total_income += amt_dec
            elif upper_event in expense_types:
                total_expense += amt_dec
            elif upper_event in refund_types:
                total_refunds += amt_dec
            elif upper_event in invoice_types:
                total_invoices += amt_dec

        total_receivables = max(Decimal("0.0"), total_invoices - total_income)
        net_cash_flow = total_income - total_expense - total_refunds

        return DashboardSummaryResponse(
            total_income=float(round(total_income, 2)),
            total_expense=float(round(total_expense, 2)),
            net_cash_flow=float(round(net_cash_flow, 2)),
            total_refunds=float(round(total_refunds, 2)),
            total_receivables=float(round(total_receivables, 2)),
            event_counts=counts,
        )
