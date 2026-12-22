import json
from fastapi import APIRouter, Body, Depends, Header, Query, Request

from app.core.constants import UserRole
from app.core.database import AsyncSessionLocal
from app.core.dependencies import CurrentUser, DbSession
from app.core.exceptions import BadRequestException, ForbiddenException
from app.models.user_model import User
from app.repositories.audit_repository import AuditRepository
from app.schemas.common_schema import APIResponse
from app.schemas.subscription_schema import (
    ManualPaymentRecordRequest,
    PlanCreate,
    PlanResponse,
    PlanStatusUpdateRequest,
    PlanUpdate,
    RazorpayOrderCreateRequest,
    RazorpayOrderResponse,
    RazorpayPaymentVerifyRequest,
    SubscriptionAssignRequest,
    SubscriptionCancelRequest,
    SubscriptionExpiryReminderDispatchRequest,
    SubscriptionExpiryReminderDispatchSummaryResponse,
    SubscriptionExpiryReminderResponse,
    SubscriptionPaymentResponse,
    SubscriptionRenewRequest,
    SubscriptionResponse,
)
from app.services.subscription_reminder_service import SubscriptionReminderService
from app.services.subscription_service import SubscriptionService

router = APIRouter()


def _norm_role(user: User) -> str:
    return (user.role.name if user.role and user.role.name else "").strip().lower().replace("_", " ")


async def require_super_admin(user: CurrentUser) -> User:
    if _norm_role(user) != UserRole.SUPER_ADMIN.lower():
        raise ForbiddenException("Requires Super Admin role")
    return user


async def require_super_or_hospital_admin(user: CurrentUser) -> User:
    role_norm = _norm_role(user)
    if role_norm not in (UserRole.SUPER_ADMIN.lower(), UserRole.HOSPITAL_ADMIN.lower()):
        raise ForbiddenException("Access denied")
    return user


def _resolve_target_hospital_for_admin(
    current_user: User,
    hospital_id: int | None,
    x_hospital_id: int | None,
) -> int:
    role_norm = _norm_role(current_user)
    if role_norm == UserRole.SUPER_ADMIN.lower():
        target = hospital_id if hospital_id is not None else x_hospital_id
        if target is None or target <= 0:
            raise BadRequestException("hospital_id query parameter or X-Hospital-Id header is required")
        return target

    user_hosp = getattr(current_user, "hospital_id", None)
    if not user_hosp:
        raise ForbiddenException("User is not associated with a hospital")
    if hospital_id is not None and hospital_id != user_hosp:
        raise ForbiddenException("Access denied: Cannot access another hospital's subscription")
    if x_hospital_id is not None and x_hospital_id != user_hosp:
        raise ForbiddenException("Access denied: Cannot access another hospital's subscription")
    return user_hosp


@router.post("/plans", response_model=APIResponse[PlanResponse], status_code=201)
async def create_plan(
    data: PlanCreate,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    plan = await SubscriptionService(db).create_plan(data, current_user.id)
    return APIResponse(message="Subscription plan created successfully", data=plan)


@router.get("/plans", response_model=APIResponse[list[PlanResponse]])
async def list_plans(
    db: DbSession,
    _: CurrentUser,
    active_only: bool = Query(True, description="Filter to active plans only"),
):
    plans = await SubscriptionService(db).list_plans(active_only=active_only)
    return APIResponse(message="Subscription plans retrieved successfully", data=plans)


@router.put("/plans/{plan_id}", response_model=APIResponse[PlanResponse])
async def update_plan(
    plan_id: int,
    data: PlanUpdate,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    plan = await SubscriptionService(db).update_plan(plan_id, data, current_user.id)
    return APIResponse(message="Subscription plan updated successfully", data=plan)


@router.patch("/plans/{plan_id}/status", response_model=APIResponse[PlanResponse])
async def update_plan_status(
    plan_id: int,
    data: PlanStatusUpdateRequest,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    plan = await SubscriptionService(db).set_plan_active_status(plan_id, data.is_active, current_user.id)
    return APIResponse(message="Subscription plan status updated successfully", data=plan)


@router.post("/assign", response_model=APIResponse[SubscriptionResponse], status_code=201)
async def assign_subscription(
    data: SubscriptionAssignRequest,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    sub = await SubscriptionService(db).assign_subscription(data, current_user.id)
    return APIResponse(message="Subscription assigned successfully", data=sub)


@router.get("/current", response_model=APIResponse[SubscriptionResponse])
async def get_current_subscription(
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
    hospital_id: int | None = Query(None, gt=0),
    x_hospital_id: int | None = Header(None, alias="X-Hospital-Id"),
):
    target_hospital_id = _resolve_target_hospital_for_admin(current_user, hospital_id, x_hospital_id)
    sub = await SubscriptionService(db).get_current_subscription(target_hospital_id)
    return APIResponse(message="Current subscription retrieved successfully", data=sub)


@router.get("/history", response_model=APIResponse[list[SubscriptionResponse]])
async def list_subscription_history(
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
    hospital_id: int | None = Query(None, gt=0),
):
    role_norm = _norm_role(current_user)
    if role_norm == UserRole.HOSPITAL_ADMIN.lower():
        if hospital_id is not None and hospital_id != current_user.hospital_id:
            raise ForbiddenException("Access denied: Cannot view another hospital's subscription history")
        h_id = current_user.hospital_id
        if not h_id:
            raise ForbiddenException("User is not associated with a hospital")
    else:
        h_id = hospital_id

    history = await SubscriptionService(db).list_subscription_history(hospital_id=h_id)
    return APIResponse(message="Subscription history retrieved successfully", data=history)


@router.post("/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    db: DbSession,
    x_razorpay_signature: str | None = Header(None, alias="X-Razorpay-Signature"),
    x_razorpay_event_id: str | None = Header(None, alias="X-Razorpay-Event-Id"),
):
    raw_body = await request.body()
    result = await SubscriptionService(db).handle_razorpay_webhook(
        raw_body=raw_body,
        signature=x_razorpay_signature,
        event_id=x_razorpay_event_id,
    )
    return APIResponse(message="Webhook processed", data=result)


def get_reminder_session_factory():
    return AsyncSessionLocal


@router.post(
    "/expiry-reminders/dispatch",
    response_model=APIResponse[SubscriptionExpiryReminderDispatchSummaryResponse],
)
async def dispatch_subscription_expiry_reminders(
    db: DbSession,
    data: SubscriptionExpiryReminderDispatchRequest = Body(
        default=SubscriptionExpiryReminderDispatchRequest()
    ),
    current_user: User = Depends(require_super_admin),
    session_factory=Depends(get_reminder_session_factory),
):
    summary = await SubscriptionReminderService(
        session_factory=session_factory
    ).process_expiring_subscriptions(
        hospital_id=data.hospital_id,
        dry_run=data.dry_run,
    )
    if not data.dry_run:
        await AuditRepository(db).create(
            action="dispatch_expiry_reminders",
            resource="subscription_expiry_reminders",
            user_id=current_user.id,
            hospital_id=data.hospital_id,
            details=json.dumps(
                {
                    "scanned": summary["scanned"],
                    "matched": summary["matched"],
                    "retried": summary["retried"],
                    "reminders_sent": summary["reminders_sent"],
                    "reminders_partial": summary["reminders_partial"],
                    "reminders_failed": summary["reminders_failed"],
                }
            ),
        )
        await db.commit()
    return APIResponse(
        message="Dry-run expiry reminder preview generated"
        if data.dry_run
        else "Subscription expiry reminders processed successfully",
        data=SubscriptionExpiryReminderDispatchSummaryResponse(**summary),
    )


@router.put("/{id}", response_model=APIResponse[SubscriptionResponse])
async def update_subscription_status(
    id: int,
    status: str,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    sub = await SubscriptionService(db).update_subscription_status(id, status, current_user.id)
    return APIResponse(message="Subscription status updated successfully", data=sub)


@router.post("/{id}/renew", response_model=APIResponse[SubscriptionResponse])
async def renew_subscription(
    id: int,
    data: SubscriptionRenewRequest,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    sub = await SubscriptionService(db).renew_subscription(id, data, current_user.id)
    return APIResponse(message="Subscription renewed successfully", data=sub)


@router.post("/{id}/cancel", response_model=APIResponse[SubscriptionResponse])
async def cancel_subscription(
    id: int,
    data: SubscriptionCancelRequest,
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
):
    scope_hosp = None if _norm_role(current_user) == UserRole.SUPER_ADMIN.lower() else current_user.hospital_id
    sub = await SubscriptionService(db).cancel_subscription(
        id, data, current_user.id, hospital_id_scope=scope_hosp
    )
    return APIResponse(message="Subscription cancelled successfully", data=sub)


@router.post("/{id}/suspend", response_model=APIResponse[SubscriptionResponse])
async def suspend_subscription(
    id: int,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    sub = await SubscriptionService(db).suspend_subscription(id, current_user.id)
    return APIResponse(message="Subscription suspended successfully", data=sub)


@router.post("/{id}/reactivate", response_model=APIResponse[SubscriptionResponse])
async def reactivate_subscription(
    id: int,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    sub = await SubscriptionService(db).reactivate_subscription(id, current_user.id)
    return APIResponse(message="Subscription reactivated successfully", data=sub)


@router.post("/{id}/payments/order", response_model=APIResponse[RazorpayOrderResponse], status_code=201)
async def create_subscription_payment_order(
    id: int,
    data: RazorpayOrderCreateRequest,
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
):
    scope_hosp = None if _norm_role(current_user) == UserRole.SUPER_ADMIN.lower() else current_user.hospital_id
    order = await SubscriptionService(db).create_razorpay_order(
        id, data, current_user.id, hospital_id_scope=scope_hosp
    )
    return APIResponse(message="Razorpay payment order created successfully", data=order)


@router.post("/{id}/payments/verify", response_model=APIResponse[SubscriptionPaymentResponse])
async def verify_subscription_payment(
    id: int,
    data: RazorpayPaymentVerifyRequest,
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
):
    scope_hosp = None if _norm_role(current_user) == UserRole.SUPER_ADMIN.lower() else current_user.hospital_id
    payment = await SubscriptionService(db).verify_razorpay_payment(
        id, data, current_user.id, hospital_id_scope=scope_hosp
    )
    return APIResponse(message="Payment verified and subscription activated", data=payment)


@router.post("/{id}/payments/manual", response_model=APIResponse[SubscriptionPaymentResponse], status_code=201)
async def record_manual_subscription_payment(
    id: int,
    data: ManualPaymentRecordRequest,
    db: DbSession,
    current_user: User = Depends(require_super_admin),
):
    payment = await SubscriptionService(db).record_manual_payment(id, data, current_user.id)
    return APIResponse(message="Manual subscription payment recorded successfully", data=payment)


@router.get("/{id}/payments", response_model=APIResponse[list[SubscriptionPaymentResponse]])
async def list_subscription_payments(
    id: int,
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
):
    scope_hosp = None if _norm_role(current_user) == UserRole.SUPER_ADMIN.lower() else current_user.hospital_id
    payments = await SubscriptionService(db).list_payments(id, hospital_id_scope=scope_hosp)
    return APIResponse(message="Subscription payments retrieved successfully", data=payments)


@router.get(
    "/{id}/expiry-reminders",
    response_model=APIResponse[list[SubscriptionExpiryReminderResponse]],
)
async def list_subscription_expiry_reminders(
    id: int,
    db: DbSession,
    current_user: User = Depends(require_super_or_hospital_admin),
):
    scope_hosp = None if _norm_role(current_user) == UserRole.SUPER_ADMIN.lower() else current_user.hospital_id
    reminders = await SubscriptionService(db).list_expiry_reminders(id, hospital_id_scope=scope_hosp)
    return APIResponse(
        message="Subscription expiry reminders retrieved successfully",
        data=reminders,
    )
