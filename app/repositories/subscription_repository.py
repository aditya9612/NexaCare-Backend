from datetime import datetime
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.core.constants import SubscriptionStatus
from app.models.doctor_model import Doctor
from app.models.hospital_model import Hospital
from app.models.patient_model import Patient
from app.models.subscription_model import Subscription, SubscriptionPayment, SubscriptionPlan


class SubscriptionRepository:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_plan(self, plan: SubscriptionPlan) -> SubscriptionPlan:
        self.db.add(plan)
        await self.db.flush()
        await self.db.refresh(plan)
        return plan

    async def get_plan_by_id(self, plan_id: int) -> SubscriptionPlan | None:
        result = await self.db.execute(select(SubscriptionPlan).where(SubscriptionPlan.id == plan_id))
        return result.scalar_one_or_none()

    async def get_plan_by_name(self, name: str) -> SubscriptionPlan | None:
        normalized = name.strip().lower()
        result = await self.db.execute(
            select(SubscriptionPlan).where(func.lower(SubscriptionPlan.name) == normalized)
        )
        return result.scalar_one_or_none()

    async def list_plans(self, active_only: bool = True) -> list[SubscriptionPlan]:
        query = select(SubscriptionPlan).order_by(SubscriptionPlan.id.asc())
        if active_only:
            query = query.where(SubscriptionPlan.is_active.is_(True))
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def update_plan(self, plan: SubscriptionPlan) -> SubscriptionPlan:
        await self.db.flush()
        await self.db.refresh(plan)
        return plan

    async def lock_hospital(self, hospital_id: int) -> Hospital | None:
        """Acquire a row lock on the hospital to serialize concurrent subscription/limit writes."""
        stmt = (
            select(Hospital)
            .where(Hospital.id == hospital_id, Hospital.is_deleted.is_(False))
            .with_for_update()
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def lock_subscription(self, sub_id: int) -> Subscription | None:
        stmt = (
            select(Subscription)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .where(Subscription.id == sub_id)
            .with_for_update()
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_subscription(self, sub: Subscription) -> Subscription:
        self.db.add(sub)
        await self.db.flush()
        await self.db.refresh(sub)
        return sub

    async def get_subscription_by_id(self, sub_id: int) -> Subscription | None:
        result = await self.db.execute(
            select(Subscription)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .where(Subscription.id == sub_id)
        )
        return result.scalar_one_or_none()

    async def update_subscription(self, sub: Subscription) -> Subscription:
        await self.db.flush()
        await self.db.refresh(sub)
        return sub

    async def list_subscriptions(self, hospital_id: int | None = None) -> list[Subscription]:
        query = (
            select(Subscription)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .order_by(desc(Subscription.id))
        )
        if hospital_id is not None:
            query = query.where(Subscription.hospital_id == hospital_id)
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def get_active_subscriptions_for_hospital(self, hospital_id: int) -> list[Subscription]:
        query = (
            select(Subscription)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .where(
                Subscription.hospital_id == hospital_id,
                Subscription.status.in_([SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value]),
            )
            .order_by(desc(Subscription.id))
        )
        result = await self.db.execute(query)
        return list(result.scalars().unique().all())

    async def get_latest_subscription_for_hospital(self, hospital_id: int) -> Subscription | None:
        query = (
            select(Subscription)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .where(Subscription.hospital_id == hospital_id)
            .order_by(desc(Subscription.id))
            .limit(1)
        )
        result = await self.db.execute(query)
        return result.scalar_one_or_none()

    async def count_active_doctors(self, hospital_id: int) -> int:
        stmt = select(func.count(Doctor.id)).where(
            Doctor.hospital_id == hospital_id,
            Doctor.is_deleted.is_(False),
        )
        return int(await self.db.scalar(stmt) or 0)

    async def count_active_patients(self, hospital_id: int) -> int:
        stmt = select(func.count(Patient.id)).where(
            Patient.hospital_id == hospital_id,
            Patient.is_deleted.is_(False),
        )
        return int(await self.db.scalar(stmt) or 0)

    async def create_payment(self, payment: SubscriptionPayment) -> SubscriptionPayment:
        self.db.add(payment)
        await self.db.flush()
        await self.db.refresh(payment)
        return payment

    async def get_payment_by_id(self, payment_id: int) -> SubscriptionPayment | None:
        result = await self.db.execute(
            select(SubscriptionPayment).where(SubscriptionPayment.id == payment_id)
        )
        return result.scalar_one_or_none()

    async def get_payment_by_order_id(
        self, gateway_order_id: str, *, for_update: bool = False
    ) -> SubscriptionPayment | None:
        stmt = select(SubscriptionPayment).where(
            SubscriptionPayment.gateway_order_id == gateway_order_id
        )
        if for_update:
            stmt = stmt.with_for_update()
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_payment_by_idempotency_key(self, idempotency_key: str) -> SubscriptionPayment | None:
        result = await self.db.execute(
            select(SubscriptionPayment).where(
                SubscriptionPayment.idempotency_key == idempotency_key
            )
        )
        return result.scalar_one_or_none()

    async def get_payment_by_transaction_id(self, transaction_id: str) -> SubscriptionPayment | None:
        result = await self.db.execute(
            select(SubscriptionPayment).where(
                SubscriptionPayment.transaction_id == transaction_id
            )
        )
        return result.scalar_one_or_none()

    async def list_payments_for_subscription(
        self, subscription_id: int, hospital_id: int | None = None
    ) -> list[SubscriptionPayment]:
        stmt = (
            select(SubscriptionPayment)
            .where(SubscriptionPayment.subscription_id == subscription_id)
            .order_by(desc(SubscriptionPayment.id))
        )
        if hospital_id is not None:
            stmt = stmt.where(SubscriptionPayment.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return list(result.scalars().all())

    async def update_payment(self, payment: SubscriptionPayment) -> SubscriptionPayment:
        await self.db.flush()
        await self.db.refresh(payment)
        return payment
