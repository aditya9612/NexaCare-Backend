from typing import Any

from fastapi import APIRouter, Depends, Query, status

from app.core.constants import UserRole
from app.core.dependencies import CurrentUser, DbSession, require_module, resolve_tenant_id
from app.schemas.common_schema import APIResponse
from app.schemas.notification_schema import (
    NotificationResponse,
    UnreadCountResponse,
    CategoryCountsResponse,
    PushSubscriptionCreate,
    PushSubscriptionDelete
)
from app.services.notification_service import NotificationService
from app.services.push_notification_service import PushNotificationService
from app.utils.pagination import PaginatedResult

router = APIRouter(dependencies=[Depends(require_module("NOTIFICATIONS"))])


@router.get("", response_model=APIResponse[PaginatedResult[NotificationResponse]])
async def list_notifications(
    db: DbSession,
    current_user: CurrentUser,
    page: int = Query(1, ge=1, description="Page number"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    is_read: bool | None = Query(None, description="Filter by read status"),
    notification_type: str | None = Query(None, description="Filter by type: CRITICAL_VALUE, PENDING_TEST, DOCTOR_APPOINTMENT_REMINDER"),
    category: str | None = Query(None, description="Filter by category (e.g. critical, medication, doctors, vitals, updates, tasks, system, unread, completed)"),
) -> APIResponse[PaginatedResult[NotificationResponse]]:
    """Get logged-in user's notifications (newest first)."""
    hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    is_super_admin = (role_name == UserRole.SUPER_ADMIN)
    is_hospital_admin = (role_name == UserRole.HOSPITAL_ADMIN)

    result = await NotificationService(db).list_user_notifications(
        user_id=current_user.id,
        page=page,
        limit=limit,
        is_read=is_read,
        notification_type=notification_type,
        category=category,
        hospital_id=hospital_id,
        is_super_admin=is_super_admin,
        is_hospital_admin=is_hospital_admin,
    )
    return APIResponse(message="Notifications retrieved successfully", data=result)


@router.get("/category-counts", response_model=APIResponse[CategoryCountsResponse])
async def get_category_counts(
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[CategoryCountsResponse]:
    """Get notification count for each category for the logged-in user."""
    hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    is_super_admin = (role_name == UserRole.SUPER_ADMIN)
    is_hospital_admin = (role_name == UserRole.HOSPITAL_ADMIN)

    counts = await NotificationService(db).get_category_counts(
        user_id=current_user.id,
        hospital_id=hospital_id,
        is_super_admin=is_super_admin,
        is_hospital_admin=is_hospital_admin,
    )
    return APIResponse(message="Category counts retrieved successfully", data=CategoryCountsResponse(**counts))


@router.get("/unread-count", response_model=APIResponse[UnreadCountResponse])
async def get_unread_notification_count(
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[UnreadCountResponse]:
    """Get unread notification count for the logged-in user."""
    hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    is_super_admin = (role_name == UserRole.SUPER_ADMIN)
    is_hospital_admin = (role_name == UserRole.HOSPITAL_ADMIN)

    unread_data = await NotificationService(db).get_unread_count(
        user_id=current_user.id,
        hospital_id=hospital_id,
        is_super_admin=is_super_admin,
        is_hospital_admin=is_hospital_admin,
    )
    return APIResponse(message="Unread notification count retrieved", data=unread_data)


@router.patch("/{notification_id}/read", response_model=APIResponse[NotificationResponse])
async def mark_notification_as_read(
    notification_id: int,
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[NotificationResponse]:
    """Mark a specific notification as read."""
    hospital_id = resolve_tenant_id(current_user)
    updated = await NotificationService(db).mark_as_read(
        notification_id=notification_id,
        user_id=current_user.id,
        hospital_id=hospital_id,
    )
    return APIResponse(message="Notification marked as read", data=updated)


@router.patch("/read-all", response_model=APIResponse[dict[str, Any]])
async def mark_all_notifications_as_read(
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[dict[str, Any]]:
    """Mark all unread notifications as read for the logged-in user."""
    hospital_id = resolve_tenant_id(current_user)
    role_name = current_user.role.name if current_user.role else ""
    is_super_admin = (role_name == UserRole.SUPER_ADMIN)
    is_hospital_admin = (role_name == UserRole.HOSPITAL_ADMIN)

    result = await NotificationService(db).mark_all_as_read(
        user_id=current_user.id,
        hospital_id=hospital_id,
        is_super_admin=is_super_admin,
        is_hospital_admin=is_hospital_admin,
    )
    return APIResponse(message="All notifications marked as read", data=result)


@router.post("/push/subscribe", response_model=APIResponse[dict[str, str]])
async def subscribe_push_notifications(
    payload: PushSubscriptionCreate,
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[dict[str, str]]:
    """Subscribe to browser push notifications."""
    result = await PushNotificationService(db).subscribe(current_user.id, payload)
    return APIResponse(message=result["message"], data=result)


@router.delete("/push/unsubscribe", response_model=APIResponse[dict[str, str]])
async def unsubscribe_push_notifications(
    payload: PushSubscriptionDelete,
    db: DbSession,
    current_user: CurrentUser,
) -> APIResponse[dict[str, str]]:
    """Unsubscribe from browser push notifications by endpoint."""
    result = await PushNotificationService(db).unsubscribe(current_user.id, payload.endpoint)
    return APIResponse(message=result["message"], data=result)
