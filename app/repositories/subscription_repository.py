from datetime import datetime, timedelta
from sqlalchemy import desc, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.core.constants import SubscriptionReminderStatus, SubscriptionStatus
from app.models.doctor_model import Doctor
from app.models.hospital_model import Hospital
from app.models.patient_model import Patient
from app.models.role_model import Role
from app.models.subscription_model import (
    Subscription,
    SubscriptionExpiryReminder,
    SubscriptionExpiryReminderDelivery,
    SubscriptionPayment,
    SubscriptionPlan,
)
from app.models.user_model import User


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

    # ── Expiry Reminder Queries ──────────────────────────────────────────────
    async def get_candidate_expiring_subscriptions(
        self,
        now_utc: datetime,
        max_days: int,
        hospital_id: int | None = None,
    ) -> list[Subscription]:
        upper_cutoff = now_utc + timedelta(days=max_days + 2)
        stmt = (
            select(Subscription)
            .join(Hospital, Subscription.hospital_id == Hospital.id)
            .options(joinedload(Subscription.plan), joinedload(Subscription.hospital))
            .where(
                Hospital.is_deleted.is_(False),
                Hospital.is_active.is_(True),
                Subscription.status.in_(
                    [SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value]
                ),
                or_(
                    Subscription.end_date <= upper_cutoff,
                    Subscription.trial_end_date <= upper_cutoff,
                ),
            )
            .order_by(Subscription.id.asc())
        )
        if hospital_id is not None:
            stmt = stmt.where(Subscription.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return list(result.scalars().unique().all())

    async def get_active_hospital_admins(self, hospital_id: int) -> list[User]:
        stmt = (
            select(User)
            .join(Role, User.role_id == Role.id)
            .where(
                User.hospital_id == hospital_id,
                User.is_active.is_(True),
                or_(
                    func.lower(Role.name) == "hospital admin",
                    func.upper(Role.base_role_type) == "HOSPITAL_ADMIN",
                ),
            )
            .order_by(User.id.asc())
        )
        result = await self.db.execute(stmt)
        return list({u.id: u for u in result.scalars().all()}.values())

    async def get_expiry_reminder_by_key(
        self, subscription_id: int, days_before: int, target_expiry_at: datetime
    ) -> SubscriptionExpiryReminder | None:
        stmt = (
            select(SubscriptionExpiryReminder)
            .options(selectinload(SubscriptionExpiryReminder.deliveries))
            .where(
                SubscriptionExpiryReminder.subscription_id == subscription_id,
                SubscriptionExpiryReminder.days_before == days_before,
                SubscriptionExpiryReminder.target_expiry_at == target_expiry_at,
            )
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_expiry_reminder_by_id(self, reminder_id: int) -> SubscriptionExpiryReminder | None:
        stmt = (
            select(SubscriptionExpiryReminder)
            .options(selectinload(SubscriptionExpiryReminder.deliveries))
            .where(SubscriptionExpiryReminder.id == reminder_id)
        )
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def has_any_reminder_for_cycle(
        self, subscription_id: int, target_expiry_at: datetime
    ) -> bool:
        stmt = select(func.count(SubscriptionExpiryReminder.id)).where(
            SubscriptionExpiryReminder.subscription_id == subscription_id,
            SubscriptionExpiryReminder.target_expiry_at == target_expiry_at,
        )
        return int(await self.db.scalar(stmt) or 0) > 0

    async def list_incomplete_reminders_for_retry(
        self, now_utc: datetime, hospital_id: int | None = None
    ) -> list[SubscriptionExpiryReminder]:
        stmt = (
            select(SubscriptionExpiryReminder)
            .join(Subscription, SubscriptionExpiryReminder.subscription_id == Subscription.id)
            .join(Hospital, SubscriptionExpiryReminder.hospital_id == Hospital.id)
            .options(
                selectinload(SubscriptionExpiryReminder.deliveries),
                joinedload(SubscriptionExpiryReminder.subscription).joinedload(Subscription.plan),
                joinedload(SubscriptionExpiryReminder.subscription).joinedload(Subscription.hospital),
            )
            .where(
                Hospital.is_deleted.is_(False),
                Hospital.is_active.is_(True),
                Subscription.status.in_(
                    [SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value]
                ),
                or_(
                    SubscriptionExpiryReminder.status.in_(
                        [
                            SubscriptionReminderStatus.PARTIAL.value,
                            SubscriptionReminderStatus.FAILED.value,
                        ]
                    ),
                    (
                        (SubscriptionExpiryReminder.status == SubscriptionReminderStatus.PROCESSING.value)
                        & (
                            SubscriptionExpiryReminder.locked_until.is_(None)
                            | (SubscriptionExpiryReminder.locked_until <= now_utc)
                        )
                    ),
                ),
            )
            .order_by(SubscriptionExpiryReminder.id.asc())
        )
        if hospital_id is not None:
            stmt = stmt.where(SubscriptionExpiryReminder.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return list(result.scalars().unique().all())

    async def claim_existing_reminder(
        self, reminder_id: int, now_utc: datetime, locked_until: datetime
    ) -> bool:
        stmt = (
            update(SubscriptionExpiryReminder)
            .where(
                SubscriptionExpiryReminder.id == reminder_id,
                or_(
                    SubscriptionExpiryReminder.status.in_(
                        [
                            SubscriptionReminderStatus.PARTIAL.value,
                            SubscriptionReminderStatus.FAILED.value,
                        ]
                    ),
                    (
                        (SubscriptionExpiryReminder.status == SubscriptionReminderStatus.PROCESSING.value)
                        & (
                            SubscriptionExpiryReminder.locked_until.is_(None)
                            | (SubscriptionExpiryReminder.locked_until <= now_utc)
                        )
                    ),
                ),
            )
            .values(
                status=SubscriptionReminderStatus.PROCESSING.value,
                locked_until=locked_until,
                attempt_count=SubscriptionExpiryReminder.attempt_count + 1,
                last_attempt_at=now_utc,
            )
        )
        result = await self.db.execute(stmt)
        return int(result.rowcount or 0) == 1

    async def list_expiry_reminders(
        self, subscription_id: int, hospital_id: int | None = None
    ) -> list[SubscriptionExpiryReminder]:
        stmt = (
            select(SubscriptionExpiryReminder)
            .options(selectinload(SubscriptionExpiryReminder.deliveries))
            .where(SubscriptionExpiryReminder.subscription_id == subscription_id)
            .order_by(desc(SubscriptionExpiryReminder.id))
        )
        if hospital_id is not None:
            stmt = stmt.where(SubscriptionExpiryReminder.hospital_id == hospital_id)
        result = await self.db.execute(stmt)
        return list(result.scalars().unique().all())
