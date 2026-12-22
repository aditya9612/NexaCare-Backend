import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import json
import time
from typing import Any
import uuid

import httpx
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.constants import (
    BillingCycle,
    SubscriptionPaymentGateway,
    SubscriptionPaymentStatus,
    SubscriptionStatus,
)
from app.core.exceptions import (
    BadRequestException,
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ServiceUnavailableException,
)
from app.core.logger import logger
from app.models.subscription_model import Subscription, SubscriptionPayment, SubscriptionPlan
from app.repositories.audit_repository import AuditRepository
from app.repositories.hospital_repository import HospitalRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.subscription_schema import (
    ManualPaymentRecordRequest,
    PlanCreate,
    PlanResponse,
    PlanUpdate,
    RazorpayOrderCreateRequest,
    RazorpayOrderResponse,
    RazorpayPaymentVerifyRequest,
    SubscriptionAssignRequest,
    SubscriptionCancelRequest,
    SubscriptionExpiryReminderResponse,
    SubscriptionPaymentResponse,
    SubscriptionRenewRequest,
    SubscriptionResponse,
)
from app.services.module_service import ALL_MODULES
from app.utils.helpers import utc_now
from app.utils.redis_service import get_redis


_BILLING_CYCLE_DAYS: dict[str, int] = {
    BillingCycle.MONTHLY.value: 30,
    BillingCycle.QUARTERLY.value: 90,
    BillingCycle.YEARLY.value: 365,
}
_VALID_STATUSES = {s.value for s in SubscriptionStatus}

# Local L1 subscription cache: hospital_id -> (payload_dict, monotonic_expires_at)
_l1_subscription_cache: dict[int, tuple[dict[str, Any], float]] = {}


def _to_utc_naive(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        return dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _to_utc_epoch(dt: datetime) -> float:
    naive = _to_utc_naive(dt)
    assert naive is not None
    return naive.replace(tzinfo=timezone.utc).timestamp()


def parse_plan_entitled_modules(features: str | None) -> set[str]:
    """
    Strictly parse explicit module entitlement codes from SubscriptionPlan.features.
    NULL or empty features grant ZERO modules (never auto-grants foundational or all modules).
    """
    if not features or not str(features).strip():
        return set()

    raw = str(features).strip()
    if raw.upper() == "ALL":
        return set(ALL_MODULES)

    tokens: list[str] = []
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                tokens = [str(item).strip().upper() for item in parsed if str(item).strip()]
        except Exception:
            tokens = []
    else:
        for part in raw.replace(";", ",").replace("\n", ",").split(","):
            cleaned = part.strip().upper()
            if cleaned:
                tokens.append(cleaned)

    if "ALL" in tokens:
        return set(ALL_MODULES)

    all_set = set(ALL_MODULES)
    return {tok for tok in tokens if tok in all_set}


def compute_cycle_duration_days(plan: SubscriptionPlan, billing_cycle: str) -> int:
    plan_cycle = str(getattr(plan, "billing_cycle", BillingCycle.MONTHLY.value) or BillingCycle.MONTHLY.value).upper()
    if billing_cycle == plan_cycle and getattr(plan, "duration_days", None):
        return int(plan.duration_days)
    return _BILLING_CYCLE_DAYS.get(billing_cycle, int(getattr(plan, "duration_days", 30) or 30))


class SubscriptionService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.repo = SubscriptionRepository(db)
        self.hospital_repo = HospitalRepository(db)
        self.audit_repo = AuditRepository(db)

    # ── Status & Expiry Helpers ──────────────────────────────────────────────
    @staticmethod
    def effective_expiry(sub: Subscription) -> datetime | None:
        status_val = str(sub.status or "").upper()
        if status_val == SubscriptionStatus.TRIALING.value:
            t_end = _to_utc_naive(sub.trial_end_date)
            e_end = _to_utc_naive(sub.end_date)
            if t_end is None:
                return None
            return min(t_end, e_end) if e_end is not None else t_end
        if status_val == SubscriptionStatus.ACTIVE.value:
            return _to_utc_naive(sub.end_date)
        return None

    @classmethod
    def is_subscription_valid(cls, sub: Subscription | None, now_utc: datetime | None = None) -> bool:
        if sub is None:
            return False
        now = now_utc or utc_now()
        expiry = cls.effective_expiry(sub)
        if expiry is None:
            return False
        return expiry > now

    @staticmethod
    def _blocked_message_for_status(status_val: str | None) -> str:
        norm = str(status_val or "").upper()
        if norm == SubscriptionStatus.SUSPENDED.value:
            return "Your hospital subscription has been suspended. Please contact the Super Admin."
        if norm == SubscriptionStatus.CANCELLED.value:
            return "Your hospital subscription has been cancelled. Please contact the Super Admin."
        if norm == SubscriptionStatus.PAST_DUE.value:
            return "Your hospital subscription payment is past due. Please contact the Super Admin."
        if norm == SubscriptionStatus.EXPIRED.value:
            return "Your hospital subscription has expired. Please contact the Super Admin."
        return "Your hospital does not have an active subscription. Please contact the Super Admin."

    async def _transition_if_expired(self, sub: Subscription, now_utc: datetime) -> bool:
        status_val = str(sub.status or "").upper()
        if status_val not in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value):
            return False
        if self.is_subscription_valid(sub, now_utc):
            return False

        sub.status = (
            SubscriptionStatus.CANCELLED.value
            if getattr(sub, "cancel_at_period_end", False)
            else SubscriptionStatus.EXPIRED.value
        )
        await self.repo.update_subscription(sub)
        return True

    def _to_response(self, sub: Subscription, now_utc: datetime | None = None) -> SubscriptionResponse:
        now = now_utc or utc_now()
        plan = sub.plan if "plan" in sub.__dict__ else None
        hospital = sub.hospital if "hospital" in sub.__dict__ else None
        valid = self.is_subscription_valid(sub, now)
        return SubscriptionResponse(
            id=sub.id,
            hospital_id=sub.hospital_id,
            plan_id=sub.plan_id,
            status=str(sub.status).upper(),
            start_date=sub.start_date,
            end_date=sub.end_date,
            trial_end_date=sub.trial_end_date,
            price_paid=Decimal(sub.price_paid).quantize(Decimal("0.01")),
            billing_cycle=sub.billing_cycle,
            auto_renew=bool(sub.auto_renew),
            cancelled_at=sub.cancelled_at,
            cancel_at_period_end=bool(sub.cancel_at_period_end),
            transaction_id=sub.transaction_id,
            created_at=sub.created_at,
            updated_at=sub.updated_at,
            plan_name=plan.name if plan else None,
            hospital_name=hospital.name if hospital else None,
            max_doctors=plan.max_doctors if plan else None,
            max_patients=plan.max_patients if plan else None,
            features=plan.features if plan else None,
            is_currently_valid=valid,
        )

    @staticmethod
    def _generate_invoice_number(hospital_id: int) -> str:
        return f"SUBINV-{hospital_id}-{utc_now().strftime('%Y%m%d')}-{uuid.uuid4().hex[:6].upper()}"

    # ── Cache Helpers (Expiry-Bounded) ───────────────────────────────────────
    @classmethod
    async def invalidate_subscription_cache(cls, hospital_id: int) -> None:
        _l1_subscription_cache.pop(hospital_id, None)
        redis = await get_redis()
        if redis:
            try:
                pipe = redis.pipeline()
                pipe.incr(f"hosp:{hospital_id}:sub_ver")
                pipe.delete(f"hosp:{hospital_id}:sub_state")
                await asyncio.wait_for(pipe.execute(), timeout=0.15)
            except Exception as exc:
                logger.warning("Failed to invalidate subscription cache for hospital %s: %s", hospital_id, exc)

    @classmethod
    def clear_all_in_memory_cache(cls) -> None:
        _l1_subscription_cache.clear()

    async def _get_cached_access_state(self, hospital_id: int) -> dict[str, Any] | None:
        now_ts = time.time()
        now_mono = time.monotonic()
        l1 = _l1_subscription_cache.get(hospital_id)
        if l1:
            payload, mono_exp = l1
            if now_mono < mono_exp:
                exp_ts = payload.get("effective_expiry_ts")
                if not payload.get("valid") or (exp_ts is not None and now_ts < float(exp_ts)):
                    return payload
            _l1_subscription_cache.pop(hospital_id, None)

        redis = await get_redis()
        if redis:
            try:
                raw = await asyncio.wait_for(redis.get(f"hosp:{hospital_id}:sub_state"), timeout=0.15)
                if raw:
                    data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
                    exp_ts = data.get("effective_expiry_ts")
                    if not data.get("valid") or (exp_ts is not None and now_ts < float(exp_ts)):
                        ttl_left = max(1.0, min(float(settings.SUBSCRIPTION_CACHE_TTL_SECONDS), float(exp_ts - now_ts) if exp_ts else 5.0))
                        _l1_subscription_cache[hospital_id] = (data, now_mono + ttl_left)
                        return data
            except Exception as exc:
                logger.warning("Redis subscription cache read failed for hospital %s: %s", hospital_id, exc)
        return None

    async def _set_cached_access_state(self, hospital_id: int, state: dict[str, Any]) -> None:
        now_ts = time.time()
        max_ttl = max(1, int(settings.SUBSCRIPTION_CACHE_TTL_SECONDS))
        if state.get("valid") and state.get("effective_expiry_ts") is not None:
            remaining = int(float(state["effective_expiry_ts"]) - now_ts)
            if remaining <= 0:
                return
            ttl = min(max_ttl, remaining)
        else:
            ttl = min(max_ttl, 10)

        _l1_subscription_cache[hospital_id] = (state, time.monotonic() + ttl)
        redis = await get_redis()
        if redis:
            try:
                await asyncio.wait_for(
                    redis.set(f"hosp:{hospital_id}:sub_state", json.dumps(state), ex=ttl),
                    timeout=0.15,
                )
            except Exception as exc:
                logger.warning("Redis subscription cache write failed for hospital %s: %s", hospital_id, exc)

    # ── Access, Module Entitlement & Usage Enforcement ───────────────────────
    async def resolve_valid_subscription_state(self, hospital_id: int, *, bypass_cache: bool = False) -> dict[str, Any]:
        if not bypass_cache:
            cached = await self._get_cached_access_state(hospital_id)
            if cached is not None:
                return cached

        now = utc_now()
        active_subs = await self.repo.get_active_subscriptions_for_hospital(hospital_id)
        for s in active_subs:
            if await self._transition_if_expired(s, now):
                continue
            if self.is_subscription_valid(s, now):
                exp_dt = self.effective_expiry(s)
                plan = s.plan if "plan" in s.__dict__ and s.plan else await self.repo.get_plan_by_id(s.plan_id)
                entitled = sorted(parse_plan_entitled_modules(plan.features if plan else None))
                state = {
                    "valid": True,
                    "status": str(s.status).upper(),
                    "subscription_id": s.id,
                    "plan_id": s.plan_id,
                    "effective_expiry_ts": _to_utc_epoch(exp_dt) if exp_dt else None,
                    "max_doctors": plan.max_doctors if plan else 0,
                    "max_patients": plan.max_patients if plan else 0,
                    "entitled_modules": entitled,
                    "reason": None,
                }
                await self._set_cached_access_state(hospital_id, state)
                return state

        latest = await self.repo.get_latest_subscription_for_hospital(hospital_id)
        if latest and str(latest.status).upper() in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value):
            await self._transition_if_expired(latest, now)
        latest_status = str(latest.status).upper() if latest else None
        state = {
            "valid": False,
            "status": latest_status,
            "subscription_id": latest.id if latest else None,
            "plan_id": latest.plan_id if latest else None,
            "effective_expiry_ts": None,
            "max_doctors": 0,
            "max_patients": 0,
            "entitled_modules": [],
            "reason": self._blocked_message_for_status(latest_status),
        }
        await self._set_cached_access_state(hospital_id, state)
        return state

    async def validate_hospital_access(self, hospital_id: int | None) -> dict[str, Any] | None:
        if hospital_id is None:
            return None
        state = await self.resolve_valid_subscription_state(hospital_id)
        if not state.get("valid"):
            raise ForbiddenException(state.get("reason") or self._blocked_message_for_status(state.get("status")))
        return state

    async def is_module_entitled(self, hospital_id: int | None, module_code: str) -> bool:
        if hospital_id is None:
            return True
        state = await self.validate_hospital_access(hospital_id)
        assert state is not None
        return module_code.upper() in set(state.get("entitled_modules") or [])

    async def enforce_doctor_limit(self, hospital_id: int | None) -> None:
        if hospital_id is None:
            return
        hospital = await self.repo.lock_hospital(hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        state = await self.resolve_valid_subscription_state(hospital_id, bypass_cache=True)
        if not state.get("valid"):
            raise ForbiddenException(state.get("reason") or self._blocked_message_for_status(state.get("status")))
        max_doctors = state.get("max_doctors")
        if max_doctors is not None and int(max_doctors) > 0:
            current_count = await self.repo.count_active_doctors(hospital_id)
            if current_count >= int(max_doctors):
                raise ForbiddenException(
                    f"Doctor limit reached ({current_count}/{int(max_doctors)}) for your hospital's current subscription plan."
                )

    async def enforce_patient_limit(self, hospital_id: int | None) -> None:
        if hospital_id is None:
            return
        hospital = await self.repo.lock_hospital(hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        state = await self.resolve_valid_subscription_state(hospital_id, bypass_cache=True)
        if not state.get("valid"):
            raise ForbiddenException(state.get("reason") or self._blocked_message_for_status(state.get("status")))
        max_patients = state.get("max_patients")
        if max_patients is not None and int(max_patients) > 0:
            current_count = await self.repo.count_active_patients(hospital_id)
            if current_count >= int(max_patients):
                raise ForbiddenException(
                    f"Patient limit reached ({current_count}/{int(max_patients)}) for your hospital's current subscription plan."
                )

    # ── Plan CRUD ────────────────────────────────────────────────────────────
    async def create_plan(self, data: PlanCreate, user_id: int) -> PlanResponse:
        existing = await self.repo.get_plan_by_name(data.name)
        if existing:
            raise BadRequestException("Plan with this name already exists")
        dump = data.model_dump()
        dump["name"] = data.name.strip()
        dump["billing_cycle"] = data.billing_cycle.value
        plan = SubscriptionPlan(**dump)
        plan = await self.repo.create_plan(plan)
        await self.audit_repo.create("create", "subscription_plans", user_id=user_id, resource_id=str(plan.id))
        return PlanResponse.model_validate(plan)

    async def list_plans(self, active_only: bool = True) -> list[PlanResponse]:
        plans = await self.repo.list_plans(active_only=active_only)
        return [PlanResponse.model_validate(p) for p in plans]

    async def update_plan(self, plan_id: int, data: PlanUpdate, user_id: int) -> PlanResponse:
        plan = await self.repo.get_plan_by_id(plan_id)
        if not plan:
            raise NotFoundException("Subscription plan not found")

        updates = data.model_dump(exclude_unset=True)
        if "name" in updates and updates["name"] is not None:
            cleaned_name = updates["name"].strip()
            existing = await self.repo.get_plan_by_name(cleaned_name)
            if existing and existing.id != plan_id:
                raise ConflictException("Plan with this name already exists")
            updates["name"] = cleaned_name
        if "billing_cycle" in updates and updates["billing_cycle"] is not None:
            bc = updates["billing_cycle"]
            updates["billing_cycle"] = bc.value if isinstance(bc, BillingCycle) else str(bc).upper()
        for limit_field in ("max_doctors", "max_patients"):
            if limit_field in updates and updates[limit_field] is None:
                updates[limit_field] = 0

        for k, v in updates.items():
            setattr(plan, k, v)

        plan = await self.repo.update_plan(plan)
        await self.audit_repo.create("update", "subscription_plans", user_id=user_id, resource_id=str(plan.id))
        # Clear caches so any existing active subscription picks up updated limits/features cleanly
        _l1_subscription_cache.clear()
        return PlanResponse.model_validate(plan)

    async def set_plan_active_status(self, plan_id: int, is_active: bool, user_id: int) -> PlanResponse:
        """Activate/deactivate a plan for future assignments without terminating existing valid subscriptions."""
        plan = await self.repo.get_plan_by_id(plan_id)
        if not plan:
            raise NotFoundException("Subscription plan not found")
        plan.is_active = is_active
        plan = await self.repo.update_plan(plan)
        await self.audit_repo.create(
            "activate" if is_active else "deactivate",
            "subscription_plans",
            user_id=user_id,
            resource_id=str(plan.id),
        )
        return PlanResponse.model_validate(plan)

    # ── Subscription Assignment & Lifecycle ──────────────────────────────────
    async def assign_subscription(self, data: SubscriptionAssignRequest, user_id: int) -> SubscriptionResponse:
        hospital = await self.repo.lock_hospital(data.hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")
        plan = await self.repo.get_plan_by_id(data.plan_id)
        if not plan:
            raise NotFoundException("Subscription plan not found")
        if not plan.is_active:
            raise BadRequestException("Cannot assign an inactive subscription plan")

        now = utc_now()
        # Supersede any prior ACTIVE/TRIALING subscription cleanly while preserving full history
        existing_actives = await self.repo.get_active_subscriptions_for_hospital(data.hospital_id)
        for old_sub in existing_actives:
            if not await self._transition_if_expired(old_sub, now):
                old_sub.status = SubscriptionStatus.CANCELLED.value
                old_sub.cancelled_at = now
                old_sub.auto_renew = False
                await self.repo.update_subscription(old_sub)

        billing_cycle = (
            data.billing_cycle.value
            if data.billing_cycle is not None
            else str(plan.billing_cycle or BillingCycle.MONTHLY.value).upper()
        )
        duration_days = compute_cycle_duration_days(plan, billing_cycle)

        if data.is_trial:
            t_days = data.trial_days or 14
            trial_end = now + timedelta(days=t_days)
            end_date = trial_end
            status_val = SubscriptionStatus.TRIALING.value
            price_paid = data.price_paid if data.price_paid is not None else Decimal("0.00")
        else:
            trial_end = None
            end_date = now + timedelta(days=duration_days)
            status_val = SubscriptionStatus.ACTIVE.value
            price_paid = data.price_paid if data.price_paid is not None else Decimal(plan.price).quantize(Decimal("0.01"))

        sub = Subscription(
            hospital_id=data.hospital_id,
            plan_id=data.plan_id,
            status=status_val,
            start_date=now,
            end_date=end_date,
            trial_end_date=trial_end,
            price_paid=price_paid,
            billing_cycle=billing_cycle,
            auto_renew=data.auto_renew,
            cancel_at_period_end=False,
            transaction_id=data.transaction_id,
        )
        sub = await self.repo.create_subscription(sub)
        await self.audit_repo.create("assign", "subscriptions", user_id=user_id, resource_id=str(sub.id))
        await self.invalidate_subscription_cache(data.hospital_id)

        loaded = await self.repo.get_subscription_by_id(sub.id)
        return self._to_response(loaded or sub, now)

    async def get_current_subscription(self, hospital_id: int) -> SubscriptionResponse:
        hospital = await self.hospital_repo.get_by_id(hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")

        now = utc_now()
        actives = await self.repo.get_active_subscriptions_for_hospital(hospital_id)
        for sub in actives:
            if await self._transition_if_expired(sub, now):
                await self.invalidate_subscription_cache(hospital_id)
                continue
            if self.is_subscription_valid(sub, now):
                return self._to_response(sub, now)

        latest = await self.repo.get_latest_subscription_for_hospital(hospital_id)
        if not latest:
            raise NotFoundException("No subscription found for this hospital")
        if await self._transition_if_expired(latest, now):
            await self.invalidate_subscription_cache(hospital_id)
        return self._to_response(latest, now)

    async def list_subscription_history(self, hospital_id: int | None = None) -> list[SubscriptionResponse]:
        now = utc_now()
        subs = await self.repo.list_subscriptions(hospital_id)
        results: list[SubscriptionResponse] = []
        for s in subs:
            if await self._transition_if_expired(s, now):
                await self.invalidate_subscription_cache(s.hospital_id)
            results.append(self._to_response(s, now))
        return results

    async def update_subscription_status(
        self, sub_id: int, status: str, user_id: int
    ) -> SubscriptionResponse:
        normalized = str(status or "").strip().upper()
        if normalized not in _VALID_STATUSES:
            raise BadRequestException(
                f"Invalid subscription status '{status}'. Allowed: {', '.join(sorted(_VALID_STATUSES))}"
            )

        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")

        now = utc_now()
        if normalized in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value):
            if normalized == SubscriptionStatus.ACTIVE.value and (_to_utc_naive(sub.end_date) or now) <= now:
                raise BadRequestException("Cannot mark an expired subscription ACTIVE without renewal")
            if normalized == SubscriptionStatus.TRIALING.value and (
                not sub.trial_end_date or _to_utc_naive(sub.trial_end_date) <= now
            ):
                raise BadRequestException("Cannot mark subscription TRIALING without a future trial_end_date")

        sub.status = normalized
        if normalized == SubscriptionStatus.CANCELLED.value and sub.cancelled_at is None:
            sub.cancelled_at = now
            sub.auto_renew = False
        sub = await self.repo.update_subscription(sub)
        await self.audit_repo.create("update", "subscriptions", user_id=user_id, resource_id=str(sub_id))
        await self.invalidate_subscription_cache(sub.hospital_id)
        return self._to_response(sub, now)

    async def cancel_subscription(
        self,
        sub_id: int,
        data: SubscriptionCancelRequest,
        user_id: int,
        *,
        hospital_id_scope: int | None = None,
    ) -> SubscriptionResponse:
        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        if hospital_id_scope is not None and sub.hospital_id != hospital_id_scope:
            raise ForbiddenException("Access denied: Cannot cancel another hospital's subscription")
        if str(sub.status).upper() == SubscriptionStatus.CANCELLED.value:
            raise BadRequestException("Subscription is already cancelled")

        now = utc_now()
        sub.cancelled_at = now
        sub.auto_renew = False
        if data.cancel_immediately:
            sub.status = SubscriptionStatus.CANCELLED.value
            sub.cancel_at_period_end = False
        else:
            if not self.is_subscription_valid(sub, now):
                sub.status = SubscriptionStatus.CANCELLED.value
                sub.cancel_at_period_end = False
            else:
                sub.cancel_at_period_end = True

        sub = await self.repo.update_subscription(sub)
        await self.audit_repo.create("cancel", "subscriptions", user_id=user_id, resource_id=str(sub.id))
        await self.invalidate_subscription_cache(sub.hospital_id)
        return self._to_response(sub, now)

    async def suspend_subscription(self, sub_id: int, user_id: int) -> SubscriptionResponse:
        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        if str(sub.status).upper() == SubscriptionStatus.CANCELLED.value:
            raise BadRequestException("Cannot suspend a cancelled subscription")
        sub.status = SubscriptionStatus.SUSPENDED.value
        sub = await self.repo.update_subscription(sub)
        await self.audit_repo.create("suspend", "subscriptions", user_id=user_id, resource_id=str(sub.id))
        await self.invalidate_subscription_cache(sub.hospital_id)
        return self._to_response(sub)

    async def reactivate_subscription(self, sub_id: int, user_id: int) -> SubscriptionResponse:
        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        now = utc_now()
        current_status = str(sub.status).upper()
        if current_status not in (SubscriptionStatus.SUSPENDED.value, SubscriptionStatus.PAST_DUE.value):
            raise BadRequestException(
                f"Only SUSPENDED or PAST_DUE subscriptions can be reactivated (current: {current_status})"
            )
        end_naive = _to_utc_naive(sub.end_date)
        if end_naive is None or end_naive <= now:
            raise BadRequestException("Subscription period has already ended; please renew instead")

        await self.repo.lock_hospital(sub.hospital_id)
        other_actives = await self.repo.get_active_subscriptions_for_hospital(sub.hospital_id)
        for other in other_actives:
            if other.id != sub.id and self.is_subscription_valid(other, now):
                raise ConflictException("Hospital already has another active subscription")

        sub.status = SubscriptionStatus.ACTIVE.value
        sub.cancel_at_period_end = False
        sub = await self.repo.update_subscription(sub)
        await self.audit_repo.create("reactivate", "subscriptions", user_id=user_id, resource_id=str(sub.id))
        await self.invalidate_subscription_cache(sub.hospital_id)
        return self._to_response(sub, now)

    async def renew_subscription(
        self, sub_id: int, data: SubscriptionRenewRequest, user_id: int
    ) -> SubscriptionResponse:
        old_sub = await self.repo.lock_subscription(sub_id)
        if not old_sub:
            raise NotFoundException("Subscription not found")

        hospital = await self.repo.lock_hospital(old_sub.hospital_id)
        if not hospital:
            raise NotFoundException("Hospital not found")

        target_plan_id = data.plan_id or old_sub.plan_id
        plan = await self.repo.get_plan_by_id(target_plan_id)
        if not plan:
            raise NotFoundException("Subscription plan not found")
        if not plan.is_active:
            raise BadRequestException("Cannot renew onto an inactive subscription plan")

        now = utc_now()
        billing_cycle = (
            data.billing_cycle.value
            if data.billing_cycle is not None
            else str(old_sub.billing_cycle or plan.billing_cycle or BillingCycle.MONTHLY.value).upper()
        )
        duration_days = compute_cycle_duration_days(plan, billing_cycle)

        # Preserve historical old subscription cleanly
        old_end = _to_utc_naive(old_sub.end_date)
        base_start = old_end if (old_end is not None and old_end > now and str(old_sub.status).upper() == SubscriptionStatus.ACTIVE.value) else now
        new_end = base_start + timedelta(days=duration_days)

        # Close any currently active/trialing subscription without overwriting history
        actives = await self.repo.get_active_subscriptions_for_hospital(old_sub.hospital_id)
        for active_sub in actives:
            if str(active_sub.status).upper() in (SubscriptionStatus.ACTIVE.value, SubscriptionStatus.TRIALING.value):
                active_sub.status = SubscriptionStatus.EXPIRED.value if (_to_utc_naive(active_sub.end_date) or now) <= now else SubscriptionStatus.CANCELLED.value
                active_sub.cancelled_at = active_sub.cancelled_at or now
                active_sub.auto_renew = False
                await self.repo.update_subscription(active_sub)

        amount = Decimal(plan.price).quantize(Decimal("0.01"))
        new_sub = Subscription(
            hospital_id=old_sub.hospital_id,
            plan_id=plan.id,
            status=SubscriptionStatus.ACTIVE.value,
            start_date=base_start,
            end_date=new_end,
            trial_end_date=None,
            price_paid=amount,
            billing_cycle=billing_cycle,
            auto_renew=data.auto_renew if data.auto_renew is not None else bool(old_sub.auto_renew),
            cancel_at_period_end=False,
        )
        new_sub = await self.repo.create_subscription(new_sub)
        await self.audit_repo.create("renew", "subscriptions", user_id=user_id, resource_id=str(new_sub.id))
        await self.invalidate_subscription_cache(old_sub.hospital_id)

        loaded = await self.repo.get_subscription_by_id(new_sub.id)
        return self._to_response(loaded or new_sub, now)

    # ── Verified Payment Processing & History ────────────────────────────────
    async def create_razorpay_order(
        self,
        sub_id: int,
        data: RazorpayOrderCreateRequest,
        user_id: int,
        *,
        hospital_id_scope: int | None = None,
    ) -> RazorpayOrderResponse:
        sub = await self.repo.get_subscription_by_id(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        if hospital_id_scope is not None and sub.hospital_id != hospital_id_scope:
            raise ForbiddenException("Access denied: Cannot initiate payment for another hospital's subscription")

        if data.idempotency_key:
            existing = await self.repo.get_payment_by_idempotency_key(data.idempotency_key)
            if existing:
                return RazorpayOrderResponse(
                    payment_id=existing.id,
                    subscription_id=existing.subscription_id,
                    hospital_id=existing.hospital_id,
                    gateway_order_id=existing.gateway_order_id or "",
                    amount=Decimal(existing.amount).quantize(Decimal("0.01")),
                    key_id=settings.RAZORPAY_KEY_ID,
                    payment_status=SubscriptionPaymentStatus(existing.payment_status),
                    invoice_number=existing.invoice_number,
                )

        if not settings.RAZORPAY_KEY_ID or not settings.RAZORPAY_KEY_SECRET:
            raise ServiceUnavailableException("Razorpay credentials are not configured")

        plan_price = Decimal(sub.plan.price).quantize(Decimal("0.01")) if sub.plan else Decimal(sub.price_paid).quantize(Decimal("0.01"))
        amount = plan_price
        if amount <= Decimal("0.00"):
            raise BadRequestException("Subscription plan price must be greater than 0.00 for online payment")

        invoice_number = self._generate_invoice_number(sub.hospital_id)
        amount_paise = int((amount * Decimal("100")).quantize(Decimal("1")))
        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.post(
                "https://api.razorpay.com/v1/orders",
                auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
                json={
                    "amount": amount_paise,
                    "currency": "INR",
                    "receipt": invoice_number,
                    "notes": {
                        "subscription_id": str(sub.id),
                        "hospital_id": str(sub.hospital_id),
                    },
                },
            )
            if resp.status_code not in (200, 201):
                raise ServiceUnavailableException(f"Failed to create Razorpay order ({resp.status_code})")
            order_data = resp.json()

        order_id = str(order_data["id"])
        payment = SubscriptionPayment(
            subscription_id=sub.id,
            hospital_id=sub.hospital_id,
            amount=amount,
            payment_gateway=SubscriptionPaymentGateway.RAZORPAY.value,
            gateway_order_id=order_id,
            idempotency_key=data.idempotency_key or f"rzp_order:{order_id}",
            payment_status=SubscriptionPaymentStatus.PENDING.value,
            invoice_number=invoice_number,
            gateway_payload=order_data,
        )
        payment = await self.repo.create_payment(payment)
        await self.audit_repo.create("payment_order", "subscription_payments", user_id=user_id, resource_id=str(payment.id))
        return RazorpayOrderResponse(
            payment_id=payment.id,
            subscription_id=payment.subscription_id,
            hospital_id=payment.hospital_id,
            gateway_order_id=order_id,
            amount=amount,
            key_id=settings.RAZORPAY_KEY_ID,
            payment_status=SubscriptionPaymentStatus(payment.payment_status),
            invoice_number=payment.invoice_number,
        )

    async def _activate_subscription_on_verified_payment(
        self, sub: Subscription, payment: SubscriptionPayment, now: datetime
    ) -> None:
        plan = sub.plan if "plan" in sub.__dict__ and sub.plan else await self.repo.get_plan_by_id(sub.plan_id)
        duration_days = compute_cycle_duration_days(plan, sub.billing_cycle) if plan else 30

        # Lock hospital and supersede any other active/trialing subscription
        await self.repo.lock_hospital(sub.hospital_id)
        others = await self.repo.get_active_subscriptions_for_hospital(sub.hospital_id)
        for other in others:
            if other.id != sub.id and self.is_subscription_valid(other, now):
                other.status = SubscriptionStatus.CANCELLED.value
                other.cancelled_at = now
                other.auto_renew = False
                await self.repo.update_subscription(other)

        current_status = str(sub.status).upper()
        current_end = _to_utc_naive(sub.end_date)
        if current_status == SubscriptionStatus.ACTIVE.value and current_end and current_end > now:
            sub.end_date = current_end + timedelta(days=duration_days)
        else:
            sub.start_date = now
            sub.end_date = now + timedelta(days=duration_days)
        sub.status = SubscriptionStatus.ACTIVE.value
        sub.price_paid = Decimal(payment.amount).quantize(Decimal("0.01"))
        sub.transaction_id = payment.transaction_id
        sub.cancel_at_period_end = False
        await self.repo.update_subscription(sub)
        await self.invalidate_subscription_cache(sub.hospital_id)

    async def verify_razorpay_payment(
        self,
        sub_id: int,
        data: RazorpayPaymentVerifyRequest,
        user_id: int,
        *,
        hospital_id_scope: int | None = None,
    ) -> SubscriptionPaymentResponse:
        if not settings.RAZORPAY_KEY_SECRET:
            raise ServiceUnavailableException("Razorpay secret is not configured")

        payment = await self.repo.get_payment_by_order_id(data.razorpay_order_id, for_update=True)
        if not payment or payment.subscription_id != sub_id:
            raise NotFoundException("Pending payment order not found for this subscription")
        if hospital_id_scope is not None and payment.hospital_id != hospital_id_scope:
            raise ForbiddenException("Access denied: Cannot verify another hospital's payment")

        # Verify cryptographic HMAC-SHA256 signature BEFORE mutating any state
        message = f"{data.razorpay_order_id}|{data.razorpay_payment_id}".encode("utf-8")
        expected_sig = hmac.new(
            settings.RAZORPAY_KEY_SECRET.encode("utf-8"),
            message,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected_sig, data.razorpay_signature.strip()):
            raise ForbiddenException("Invalid Razorpay payment signature")

        # Idempotent replay protection
        if payment.payment_status == SubscriptionPaymentStatus.SUCCESS.value:
            if payment.transaction_id == data.razorpay_payment_id:
                return SubscriptionPaymentResponse.model_validate(payment)
            raise ConflictException("Payment order is already settled with another transaction")

        existing_txn = await self.repo.get_payment_by_transaction_id(data.razorpay_payment_id)
        if existing_txn and existing_txn.id != payment.id:
            if existing_txn.payment_status == SubscriptionPaymentStatus.SUCCESS.value:
                return SubscriptionPaymentResponse.model_validate(existing_txn)
            raise ConflictException("Duplicate transaction_id already recorded")

        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")

        now = utc_now()
        payment.transaction_id = data.razorpay_payment_id
        payment.payment_status = SubscriptionPaymentStatus.SUCCESS.value
        payment.paid_at = now
        payment.failure_reason = None
        payment = await self.repo.update_payment(payment)

        await self._activate_subscription_on_verified_payment(sub, payment, now)
        await self.audit_repo.create("payment_verified", "subscription_payments", user_id=user_id, resource_id=str(payment.id))
        return SubscriptionPaymentResponse.model_validate(payment)

    async def handle_razorpay_webhook(
        self,
        raw_body: bytes,
        signature: str | None,
        event_id: str | None = None,
    ) -> dict[str, Any]:
        if not settings.RAZORPAY_WEBHOOK_SECRET:
            raise ServiceUnavailableException("Razorpay webhook secret is not configured")
        if not signature:
            raise ForbiddenException("Missing X-Razorpay-Signature header")

        expected = hmac.new(
            settings.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
            raw_body,
            hashlib.sha256,
        ).hexdigest()
        if not hmac.compare_digest(expected, signature.strip()):
            raise ForbiddenException("Invalid Razorpay webhook signature")

        payload = json.loads(raw_body.decode("utf-8"))
        event_type = str(payload.get("event") or "")
        entity = ((payload.get("payload") or {}).get("payment") or {}).get("entity") or {}
        order_id = entity.get("order_id")
        payment_id_ext = entity.get("id")
        dedup_key = event_id or (f"rzp_wh:{event_type}:{payment_id_ext}" if payment_id_ext else None)

        if dedup_key:
            dup = await self.repo.get_payment_by_idempotency_key(dedup_key)
            if dup:
                return {"status": "duplicate_ignored", "payment_id": dup.id}

        if not order_id:
            return {"status": "ignored", "reason": "No order_id in webhook payload"}

        payment = await self.repo.get_payment_by_order_id(str(order_id), for_update=True)
        if not payment:
            return {"status": "ignored", "reason": "Order not found"}

        sub = await self.repo.lock_subscription(payment.subscription_id)
        if not sub:
            return {"status": "ignored", "reason": "Subscription not found"}

        now = utc_now()
        if event_type == "payment.captured":
            if payment.payment_status == SubscriptionPaymentStatus.SUCCESS.value:
                return {"status": "already_processed", "payment_id": payment.id}
            payment.transaction_id = payment_id_ext
            payment.gateway_event_id = dedup_key
            payment.payment_status = SubscriptionPaymentStatus.SUCCESS.value
            payment.paid_at = now
            payment.failure_reason = None
            payment.gateway_payload = payload
            payment = await self.repo.update_payment(payment)
            await self._activate_subscription_on_verified_payment(sub, payment, now)
            return {"status": "activated", "payment_id": payment.id, "subscription_id": sub.id}

        if event_type == "payment.failed":
            if payment.payment_status == SubscriptionPaymentStatus.SUCCESS.value:
                return {"status": "already_settled", "payment_id": payment.id}
            payment.transaction_id = payment_id_ext
            payment.gateway_event_id = dedup_key
            payment.payment_status = SubscriptionPaymentStatus.FAILED.value
            payment.failure_reason = entity.get("error_description") or "Payment failed at gateway"
            payment.gateway_payload = payload
            payment = await self.repo.update_payment(payment)

            sub.status = SubscriptionStatus.PAST_DUE.value
            await self.repo.update_subscription(sub)
            await self.invalidate_subscription_cache(sub.hospital_id)
            return {"status": "marked_past_due", "payment_id": payment.id, "subscription_id": sub.id}

        return {"status": "ignored", "event": event_type}

    async def record_manual_payment(
        self, sub_id: int, data: ManualPaymentRecordRequest, user_id: int
    ) -> SubscriptionPaymentResponse:
        if data.payment_gateway == SubscriptionPaymentGateway.RAZORPAY:
            raise BadRequestException(
                "Razorpay payments cannot be marked successful manually; use /payments/order and /payments/verify"
            )

        existing = await self.repo.get_payment_by_idempotency_key(data.idempotency_key)
        if existing:
            return SubscriptionPaymentResponse.model_validate(existing)

        dup_txn = await self.repo.get_payment_by_transaction_id(data.transaction_id)
        if dup_txn:
            raise ConflictException("Transaction ID already recorded")

        sub = await self.repo.lock_subscription(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")

        amount = (
            data.amount
            if data.amount is not None
            else (Decimal(sub.plan.price).quantize(Decimal("0.01")) if sub.plan else Decimal(sub.price_paid).quantize(Decimal("0.01")))
        )
        now = utc_now()
        payment = SubscriptionPayment(
            subscription_id=sub.id,
            hospital_id=sub.hospital_id,
            amount=amount,
            payment_gateway=data.payment_gateway.value,
            transaction_id=data.transaction_id,
            idempotency_key=data.idempotency_key,
            payment_status=SubscriptionPaymentStatus.SUCCESS.value,
            paid_at=now,
            invoice_number=self._generate_invoice_number(sub.hospital_id),
            gateway_payload={"notes": data.notes} if data.notes else None,
        )
        payment = await self.repo.create_payment(payment)
        await self._activate_subscription_on_verified_payment(sub, payment, now)
        await self.audit_repo.create("manual_payment", "subscription_payments", user_id=user_id, resource_id=str(payment.id))
        return SubscriptionPaymentResponse.model_validate(payment)

    async def list_payments(
        self, sub_id: int, *, hospital_id_scope: int | None = None
    ) -> list[SubscriptionPaymentResponse]:
        sub = await self.repo.get_subscription_by_id(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        if hospital_id_scope is not None and sub.hospital_id != hospital_id_scope:
            raise ForbiddenException("Access denied: Cannot view another hospital's payment history")
        payments = await self.repo.list_payments_for_subscription(sub_id, hospital_id=hospital_id_scope)
        return [SubscriptionPaymentResponse.model_validate(p) for p in payments]

    async def list_expiry_reminders(
        self, sub_id: int, *, hospital_id_scope: int | None = None
    ) -> list[SubscriptionExpiryReminderResponse]:
        sub = await self.repo.get_subscription_by_id(sub_id)
        if not sub:
            raise NotFoundException("Subscription not found")
        if hospital_id_scope is not None and sub.hospital_id != hospital_id_scope:
            raise ForbiddenException("Access denied: Cannot view another hospital's reminder history")
        reminders = await self.repo.list_expiry_reminders(sub_id, hospital_id=hospital_id_scope)
        return [SubscriptionExpiryReminderResponse.model_validate(r) for r in reminders]
