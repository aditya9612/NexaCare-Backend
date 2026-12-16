from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from html import escape
import re
from types import SimpleNamespace
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.constants import (
    ReminderChannel,
    ReminderDeliveryStatus,
    SubscriptionReminderStatus,
)
from app.core.database import AsyncSessionLocal
from app.core.logger import logger
from app.models.notification_model import Notification
from app.models.subscription_model import (
    Subscription,
    SubscriptionExpiryReminder,
    SubscriptionExpiryReminderDelivery,
)
from app.repositories.notification_repository import NotificationRepository
from app.repositories.subscription_repository import SubscriptionRepository
from app.schemas.notification_schema import NotificationResponse
from app.services.subscription_service import SubscriptionService, _to_utc_naive
from app.utils.email_sender import send_email
from app.utils.helpers import utc_now
from app.utils.whatsapp_sender import send_whatsapp_detailed
from app.websocket.notification_socket import notification_manager

_IST_FALLBACK = timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata")


def get_reminder_timezone(tz_name: str | None = None) -> tzinfo:
    name = (tz_name or getattr(settings, "SUBSCRIPTION_EXPIRY_REMINDER_TIMEZONE", "Asia/Kolkata") or "Asia/Kolkata").strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name.lower() in ("asia/kolkata", "asia/calcutta", "ist"):
            return _IST_FALLBACK
        return timezone.utc


def parse_reminder_milestones(raw: str | None = None) -> list[int]:
    source = raw if raw is not None else getattr(settings, "SUBSCRIPTION_EXPIRY_REMINDER_DAYS", "3,2")
    days: set[int] = set()
    for part in str(source or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        try:
            val = int(cleaned)
        except ValueError:
            continue
        if val >= 1:
            days.add(val)
    return sorted(days, reverse=True) if days else [3, 2]


def compute_calendar_days_left(
    expiry_utc_naive: datetime,
    now_utc_naive: datetime,
    tz_name: str | None = None,
) -> int:
    tz = get_reminder_timezone(tz_name)
    exp_local = _to_utc_naive(expiry_utc_naive).replace(tzinfo=timezone.utc).astimezone(tz)
    now_local = _to_utc_naive(now_utc_naive).replace(tzinfo=timezone.utc).astimezone(tz)
    return (exp_local.date() - now_local.date()).days


def _normalize_email(email: str | None) -> str | None:
    if not email:
        return None
    cleaned = email.strip().lower()
    if "@" not in cleaned or len(cleaned) < 5:
        return None
    return cleaned


def _normalize_phone(phone: str | None) -> str | None:
    if not phone:
        return None
    raw = phone.strip()
    if raw.lower().startswith("whatsapp:"):
        raw = raw[9:].strip()
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 10:
        return None
    if len(digits) == 10:
        return f"+91{digits}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    if raw.startswith("+"):
        return f"+{digits}"
    return digits


@dataclass
class _DeliveryTargetDTO:
    delivery_id: int
    channel: str
    recipient_user_id: int | None
    recipient_address: str


@dataclass
class _ClaimedJobDTO:
    reminder_id: int
    subscription_id: int
    hospital_id: int
    hospital_name: str
    plan_name: str
    subscription_status: str
    cancel_at_period_end: bool
    days_before: int
    actual_days_left: int
    target_expiry_at: datetime
    expiry_local_str: str
    pending_targets: list[_DeliveryTargetDTO]
    is_retry: bool


@dataclass
class _AttemptOutcomeDTO:
    delivery_id: int
    channel: str
    success: bool
    provider_message_id: str | None = None
    error_message: str | None = None


class SubscriptionReminderService:
    """
    Processes subscription expiry reminders (default 3,2 days in Asia/Kolkata calendar days)
    using strict claim-before-send DB idempotency and multi-channel recipient-level retries.
    """

    def __init__(
        self,
        session_factory: Callable[[], Any] | None = None,
    ):
        self.session_factory = session_factory or AsyncSessionLocal

    @staticmethod
    def _select_catchup_or_exact_milestone(
        days_left: int,
        milestones_desc: list[int],
        already_has_any_reminder: bool,
    ) -> int | None:
        if days_left <= 0 or not milestones_desc:
            return None
        if days_left in milestones_desc:
            return days_left
        max_m = max(milestones_desc)
        if 0 < days_left < max_m and not already_has_any_reminder:
            passed = [m for m in milestones_desc if m >= days_left]
            return min(passed) if passed else None
        return None

    @staticmethod
    def _build_messages(job: _ClaimedJobDTO) -> dict[str, Any]:
        hosp = job.hospital_name
        plan = job.plan_name
        exp_date = job.expiry_local_str
        days_rem = job.actual_days_left
        day_word = "day" if days_rem == 1 else "days"

        if job.cancel_at_period_end:
            in_app_title = f"Subscription Scheduled to End in {days_rem} {day_word}"
            in_app_msg = (
                f"Your hospital ({hosp}) subscription plan '{plan}' is scheduled to end on {exp_date} "
                f"({days_rem} {day_word} left, auto-renewal is off). Renew or reactivate before expiry "
                "to avoid blocking staff login and API access."
            )
            email_subject = (
                f"Notice: Your NexaCare {plan} subscription ends on {exp_date} ({hosp})"
            )
            action_line = (
                "Auto-renewal is currently disabled due to scheduled cancellation. "
                "To prevent service interruption, contact Super Admin or renew your plan in Billing & Subscriptions."
            )
        else:
            in_app_title = f"Subscription Expiring in {days_rem} {day_word}"
            in_app_msg = (
                f"Your hospital ({hosp}) subscription plan '{plan}' expires on {exp_date} "
                f"({days_rem} {day_word} remaining). Please renew before expiry; all hospital staff "
                "login and API access will be blocked once expired."
            )
            email_subject = (
                f"Action Required: Your NexaCare {plan} subscription expires in {days_rem} {day_word} ({exp_date})"
            )
            action_line = (
                "To keep your hospital running without interruption, please complete renewal via "
                "Subscriptions / Razorpay Billing in NexaCare or contact the Super Admin before the expiry date."
            )

        email_html = f"""
        <div style="font-family: Arial, sans-serif; line-height: 1.6; color: #1f2937; max-width: 640px;">
            <h2 style="color: #b91c1c; margin-bottom: 12px;">Subscription Expiry Reminder</h2>
            <p>Dear Team <strong>{escape(hosp)}</strong>,</p>
            <p>This is a reminder that your NexaCare HMS subscription is approaching expiry:</p>
            <table style="border-collapse: collapse; width: 100%; margin: 16px 0;">
                <tr><td style="padding: 8px; border: 1px solid #e5e7eb;"><strong>Hospital Name</strong></td><td style="padding: 8px; border: 1px solid #e5e7eb;">{escape(hosp)}</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #e5e7eb;"><strong>Subscription Plan</strong></td><td style="padding: 8px; border: 1px solid #e5e7eb;">{escape(plan)} ({escape(job.subscription_status)})</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #e5e7eb;"><strong>Expiry Date</strong></td><td style="padding: 8px; border: 1px solid #e5e7eb;">{escape(exp_date)} (IST)</td></tr>
                <tr><td style="padding: 8px; border: 1px solid #e5e7eb;"><strong>Remaining Days</strong></td><td style="padding: 8px; border: 1px solid #e5e7eb;">{days_rem} {day_word}</td></tr>
            </table>
            <p style="background: #fef2f2; border-left: 4px solid #dc2626; padding: 12px; color: #7f1d1d;">
                <strong>Important Warning:</strong> Once your subscription expires, all hospital staff login
                (Hospital Admin, Doctors, Nurses, Receptionists, Pharmacists, Lab Technicians, and Billing Staff)
                and API access will be automatically blocked until renewed.
            </p>
            <p><strong>Renewal Instructions:</strong> {escape(action_line)}</p>
            <p style="color: #6b7280; font-size: 12px;">Sent automatically by NexaCare HMS Subscription Billing.</p>
        </div>
        """

        email_plain = (
            f"Subscription Expiry Reminder - NexaCare HMS\n\n"
            f"Hospital Name: {hosp}\n"
            f"Subscription Plan: {plan} ({job.subscription_status})\n"
            f"Expiry Date: {exp_date} (IST)\n"
            f"Remaining Days: {days_rem} {day_word}\n\n"
            f"WARNING: All hospital staff login and API access will be blocked once your subscription expires.\n\n"
            f"Renewal Instructions: {action_line}\n"
        )

        whatsapp_text = (
            f"NexaCare Subscription Alert for {hosp}: Your '{plan}' subscription expires on {exp_date} "
            f"({days_rem} {day_word} left). Please renew now or contact Super Admin — hospital staff login "
            f"and API access will be blocked after expiry."
        )

        return {
            "in_app_title": in_app_title,
            "in_app_message": in_app_msg,
            "email_subject": email_subject,
            "email_html": email_html,
            "email_plain": email_plain,
            "whatsapp_text": whatsapp_text,
            "template_params": [hosp, plan, exp_date, str(days_rem)],
            "content_variables": {
                "1": hosp,
                "2": plan,
                "3": exp_date,
                "4": str(days_rem),
            },
        }

    @staticmethod
    def _resolve_recipients(
        admins: list[Any],
        hospital: Any,
    ) -> tuple[list[tuple[int, str]], list[tuple[int | None, str]], list[tuple[int | None, str]]]:
        """
        Return deduplicated (user_id, address) tuples for:
        - in_app_targets: [(admin.id, f"user:{admin.id}")]
        - email_targets: [(admin_id_or_None, normalized_email)]
        - whatsapp_targets: [(admin_id_or_None, normalized_phone)]
        """
        in_app_targets: list[tuple[int, str]] = []
        seen_users: set[int] = set()

        email_targets: list[tuple[int | None, str]] = []
        seen_emails: set[str] = set()

        whatsapp_targets: list[tuple[int | None, str]] = []
        seen_phones: set[str] = set()

        for admin in admins:
            uid = int(admin.id)
            if uid not in seen_users:
                seen_users.add(uid)
                in_app_targets.append((uid, f"user:{uid}"))

            norm_email = _normalize_email(getattr(admin, "email", None))
            if norm_email and norm_email not in seen_emails:
                seen_emails.add(norm_email)
                email_targets.append((uid, norm_email))

            norm_phone = _normalize_phone(getattr(admin, "phone", None))
            if norm_phone and norm_phone not in seen_phones:
                seen_phones.add(norm_phone)
                whatsapp_targets.append((uid, norm_phone))

        if hospital is not None:
            hosp_email = _normalize_email(getattr(hospital, "email", None))
            if hosp_email and hosp_email not in seen_emails:
                seen_emails.add(hosp_email)
                email_targets.append((None, hosp_email))

            hosp_phone = _normalize_phone(getattr(hospital, "phone", None))
            if hosp_phone and hosp_phone not in seen_phones:
                seen_phones.add(hosp_phone)
                whatsapp_targets.append((None, hosp_phone))

        return in_app_targets, email_targets, whatsapp_targets

    @staticmethod
    def _ensure_delivery_rows(
        db: AsyncSession,
        reminder_id: int,
        hospital_id: int,
        existing_deliveries: list[SubscriptionExpiryReminderDelivery],
        in_app_targets: list[tuple[int, str]],
        email_targets: list[tuple[int | None, str]],
        whatsapp_targets: list[tuple[int | None, str]],
    ) -> list[SubscriptionExpiryReminderDelivery]:
        existing_keys = {
            (d.channel, d.recipient_address): d for d in existing_deliveries
        }

        def _maybe_add(channel: str, uid: int | None, addr: str) -> None:
            key = (channel, addr)
            if key not in existing_keys:
                row = SubscriptionExpiryReminderDelivery(
                    reminder_id=reminder_id,
                    hospital_id=hospital_id,
                    channel=channel,
                    recipient_user_id=uid,
                    recipient_address=addr,
                    status=ReminderDeliveryStatus.PENDING.value,
                    attempt_count=0,
                )
                db.add(row)
                existing_keys[key] = row

        for uid, addr in in_app_targets:
            _maybe_add(ReminderChannel.IN_APP.value, uid, addr)
        for uid, addr in email_targets:
            _maybe_add(ReminderChannel.EMAIL.value, uid, addr)
        for uid, addr in whatsapp_targets:
            _maybe_add(ReminderChannel.WHATSAPP.value, uid, addr)

        return list(existing_keys.values())

    @staticmethod
    def _format_local_date(expiry_utc: datetime) -> str:
        tz = get_reminder_timezone()
        local_dt = _to_utc_naive(expiry_utc).replace(tzinfo=timezone.utc).astimezone(tz)
        return local_dt.strftime("%d-%m-%Y")

    async def _claim_jobs(
        self,
        *,
        now_utc: datetime,
        hospital_id: int | None,
        dry_run: bool,
    ) -> tuple[list[_ClaimedJobDTO], dict[str, Any]]:
        milestones = parse_reminder_milestones()
        max_days = max(milestones)
        include_cancel_eop = bool(
            getattr(settings, "SUBSCRIPTION_REMINDER_INCLUDE_CANCELLED_AT_PERIOD_END", True)
        )
        lease_seconds = max(
            30,
            int(getattr(settings, "SUBSCRIPTION_REMINDER_PROCESSING_LEASE_SECONDS", 300)),
        )
        locked_until = now_utc + timedelta(seconds=lease_seconds)

        jobs: list[_ClaimedJobDTO] = []
        stats = {
            "scanned": 0,
            "matched": 0,
            "retried": 0,
            "skipped_already_sent": 0,
            "dry_run_previews": [],
        }

        async with self.session_factory() as db:
            repo = SubscriptionRepository(db)

            # 1. Recover / retry previously PARTIAL, FAILED, or expired-lease PROCESSING records
            # Snapshot plain attributes upfront so subsequent commits do not expire loop items.
            incomplete_rows = await repo.list_incomplete_reminders_for_retry(
                now_utc=now_utc,
                hospital_id=hospital_id,
            )
            incomplete_snaps: list[dict[str, Any]] = []
            for rem in incomplete_rows:
                sub = rem.subscription
                if not sub:
                    continue
                expiry_utc = SubscriptionService.effective_expiry(sub)
                if expiry_utc is None or expiry_utc <= now_utc:
                    continue
                if _to_utc_naive(rem.target_expiry_at) != expiry_utc:
                    continue
                if sub.cancel_at_period_end and not include_cancel_eop:
                    continue
                days_left = compute_calendar_days_left(expiry_utc, now_utc)
                if days_left <= 0:
                    continue
                incomplete_snaps.append(
                    {
                        "reminder_id": rem.id,
                        "days_before": rem.days_before,
                        "subscription_id": sub.id,
                        "hospital_id": sub.hospital_id,
                        "hospital": sub.hospital,
                        "hospital_name": sub.hospital.name if sub.hospital else f"Hospital #{sub.hospital_id}",
                        "hospital_email": sub.hospital.email if sub.hospital else None,
                        "hospital_phone": sub.hospital.phone if sub.hospital else None,
                        "plan_name": sub.plan.name if sub.plan else f"Plan #{sub.plan_id}",
                        "subscription_status": str(sub.status).upper(),
                        "cancel_at_period_end": bool(sub.cancel_at_period_end),
                        "expiry_utc": expiry_utc,
                        "days_left": days_left,
                        "pending_dtos": [
                            _DeliveryTargetDTO(
                                delivery_id=d.id,
                                channel=d.channel,
                                recipient_user_id=d.recipient_user_id,
                                recipient_address=d.recipient_address,
                            )
                            for d in rem.deliveries
                            if d.status != ReminderDeliveryStatus.SENT.value
                        ],
                    }
                )

            # 2. Scan active/trialing subscriptions and snapshot upfront before claiming
            candidate_rows = await repo.get_candidate_expiring_subscriptions(
                now_utc=now_utc,
                max_days=max_days,
                hospital_id=hospital_id,
            )
            stats["scanned"] = len(candidate_rows)
            candidate_snaps: list[dict[str, Any]] = []
            for sub in candidate_rows:
                if sub.cancel_at_period_end and not include_cancel_eop:
                    continue
                expiry_utc = SubscriptionService.effective_expiry(sub)
                if expiry_utc is None or expiry_utc <= now_utc:
                    continue
                days_left = compute_calendar_days_left(expiry_utc, now_utc)
                if days_left <= 0 or days_left > max_days:
                    continue
                candidate_snaps.append(
                    {
                        "subscription_id": sub.id,
                        "hospital_id": sub.hospital_id,
                        "hospital_name": sub.hospital.name if sub.hospital else f"Hospital #{sub.hospital_id}",
                        "hospital_email": sub.hospital.email if sub.hospital else None,
                        "hospital_phone": sub.hospital.phone if sub.hospital else None,
                        "plan_id": sub.plan_id,
                        "plan_name": sub.plan.name if sub.plan else f"Plan #{sub.plan_id}",
                        "subscription_status": str(sub.status).upper(),
                        "cancel_at_period_end": bool(sub.cancel_at_period_end),
                        "expiry_utc": expiry_utc,
                        "days_left": days_left,
                    }
                )

            seen_reminder_ids: set[int] = set()
            for snap in incomplete_snaps:
                if dry_run:
                    if snap["pending_dtos"]:
                        stats["retried"] += 1
                        stats["dry_run_previews"].append(
                            {
                                "subscription_id": snap["subscription_id"],
                                "hospital_id": snap["hospital_id"],
                                "hospital_name": snap["hospital_name"],
                                "days_before": snap["days_before"],
                                "action": "retry",
                                "pending_channels": sorted({d.channel for d in snap["pending_dtos"]}),
                            }
                        )
                    continue

                claimed = await repo.claim_existing_reminder(snap["reminder_id"], now_utc, locked_until)
                if not claimed:
                    await db.rollback()
                    continue

                admins = await repo.get_active_hospital_admins(snap["hospital_id"])
                hosp_contact = SimpleNamespace(
                    email=snap["hospital_email"],
                    phone=snap["hospital_phone"],
                )
                in_app_t, email_t, wa_t = self._resolve_recipients(admins, hosp_contact)
                reloaded = await repo.get_expiry_reminder_by_id(snap["reminder_id"])
                all_deliveries = self._ensure_delivery_rows(
                    db,
                    reloaded.id,
                    reloaded.hospital_id,
                    list(reloaded.deliveries or []),
                    in_app_t,
                    email_t,
                    wa_t,
                )
                await db.flush()
                pending_dtos = [
                    _DeliveryTargetDTO(
                        delivery_id=d.id,
                        channel=d.channel,
                        recipient_user_id=d.recipient_user_id,
                        recipient_address=d.recipient_address,
                    )
                    for d in all_deliveries
                    if d.status != ReminderDeliveryStatus.SENT.value
                ]
                await db.commit()
                seen_reminder_ids.add(snap["reminder_id"])
                stats["retried"] += 1
                jobs.append(
                    _ClaimedJobDTO(
                        reminder_id=snap["reminder_id"],
                        subscription_id=snap["subscription_id"],
                        hospital_id=snap["hospital_id"],
                        hospital_name=snap["hospital_name"],
                        plan_name=snap["plan_name"],
                        subscription_status=snap["subscription_status"],
                        cancel_at_period_end=snap["cancel_at_period_end"],
                        days_before=snap["days_before"],
                        actual_days_left=snap["days_left"],
                        target_expiry_at=snap["expiry_utc"],
                        expiry_local_str=self._format_local_date(snap["expiry_utc"]),
                        pending_targets=pending_dtos,
                        is_retry=True,
                    )
                )

            for csnap in candidate_snaps:
                sub_id = csnap["subscription_id"]
                hosp_id = csnap["hospital_id"]
                expiry_utc = csnap["expiry_utc"]
                days_left = csnap["days_left"]

                has_any = await repo.has_any_reminder_for_cycle(sub_id, expiry_utc)
                milestone = self._select_catchup_or_exact_milestone(days_left, milestones, has_any)
                if milestone is None:
                    continue

                existing = await repo.get_expiry_reminder_by_key(sub_id, milestone, expiry_utc)
                if existing is not None:
                    if existing.id in seen_reminder_ids:
                        continue
                    if existing.status == SubscriptionReminderStatus.SENT.value:
                        stats["skipped_already_sent"] += 1
                    continue

                stats["matched"] += 1
                admins = await repo.get_active_hospital_admins(hosp_id)
                hosp_contact = SimpleNamespace(
                    email=csnap["hospital_email"],
                    phone=csnap["hospital_phone"],
                )
                in_app_t, email_t, wa_t = self._resolve_recipients(admins, hosp_contact)

                if dry_run:
                    stats["dry_run_previews"].append(
                        {
                            "subscription_id": sub_id,
                            "hospital_id": hosp_id,
                            "hospital_name": csnap["hospital_name"],
                            "plan_name": csnap["plan_name"],
                            "days_before": milestone,
                            "actual_days_left": days_left,
                            "target_expiry_at": expiry_utc.isoformat(),
                            "action": "create",
                            "in_app_recipients": [u for u, _ in in_app_t],
                            "email_recipients": [addr for _, addr in email_t],
                            "whatsapp_recipients": [addr for _, addr in wa_t],
                        }
                    )
                    continue

                new_rem = SubscriptionExpiryReminder(
                    subscription_id=sub_id,
                    hospital_id=hosp_id,
                    days_before=milestone,
                    target_expiry_at=expiry_utc,
                    status=SubscriptionReminderStatus.PROCESSING.value,
                    in_app_status=(
                        ReminderDeliveryStatus.PENDING.value if in_app_t else ReminderDeliveryStatus.SKIPPED.value
                    ),
                    email_status=(
                        ReminderDeliveryStatus.PENDING.value if email_t else ReminderDeliveryStatus.SKIPPED.value
                    ),
                    whatsapp_status=(
                        ReminderDeliveryStatus.PENDING.value if wa_t else ReminderDeliveryStatus.SKIPPED.value
                    ),
                    attempt_count=1,
                    locked_until=locked_until,
                    last_attempt_at=now_utc,
                )
                try:
                    db.add(new_rem)
                    await db.flush()
                    all_deliveries = self._ensure_delivery_rows(
                        db,
                        new_rem.id,
                        new_rem.hospital_id,
                        [],
                        in_app_t,
                        email_t,
                        wa_t,
                    )
                    await db.flush()
                    pending_dtos = [
                        _DeliveryTargetDTO(
                            delivery_id=d.id,
                            channel=d.channel,
                            recipient_user_id=d.recipient_user_id,
                            recipient_address=d.recipient_address,
                        )
                        for d in all_deliveries
                    ]
                    new_rem_id = new_rem.id
                    await db.commit()
                except IntegrityError:
                    await db.rollback()
                    race_existing = await repo.get_expiry_reminder_by_key(sub_id, milestone, expiry_utc)
                    if race_existing and race_existing.status == SubscriptionReminderStatus.SENT.value:
                        stats["skipped_already_sent"] += 1
                    continue

                jobs.append(
                    _ClaimedJobDTO(
                        reminder_id=new_rem_id,
                        subscription_id=sub_id,
                        hospital_id=hosp_id,
                        hospital_name=csnap["hospital_name"],
                        plan_name=csnap["plan_name"],
                        subscription_status=csnap["subscription_status"],
                        cancel_at_period_end=csnap["cancel_at_period_end"],
                        days_before=milestone,
                        actual_days_left=days_left,
                        target_expiry_at=expiry_utc,
                        expiry_local_str=self._format_local_date(expiry_utc),
                        pending_targets=pending_dtos,
                        is_retry=False,
                    )
                )

        return jobs, stats

    async def _dispatch_in_app_target(
        self,
        job: _ClaimedJobDTO,
        target: _DeliveryTargetDTO,
        messages: dict[str, Any],
    ) -> _AttemptOutcomeDTO:
        if not target.recipient_user_id:
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=False,
                error_message="Missing user_id for in-app notification",
            )

        notif_type = "SUBSCRIPTION_EXPIRING_SOON"
        ref_type = f"subscription_expiry_{job.days_before}d"
        priority = "HIGH" if job.days_before <= 2 else "NORMAL"
        created_notif: Notification | None = None

        try:
            async with self.session_factory() as db:
                n_repo = NotificationRepository(db)
                dup = await n_repo.exists_duplicate(
                    user_id=target.recipient_user_id,
                    notification_type=notif_type,
                    reference_type=ref_type,
                    reference_id=job.subscription_id,
                    window_seconds=None,
                )
                if not dup:
                    notif = Notification(
                        user_id=target.recipient_user_id,
                        hospital_id=job.hospital_id,
                        title=messages["in_app_title"],
                        message=messages["in_app_message"],
                        notification_type=notif_type,
                        reference_type=ref_type,
                        reference_id=job.subscription_id,
                        priority=priority,
                        is_read=False,
                    )
                    created_notif = await n_repo.create(notif)
                    await db.commit()
                else:
                    await db.rollback()
        except Exception as exc:
            logger.error("In-app subscription notification failed for user %s: %s", target.recipient_user_id, exc)
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=False,
                error_message=str(exc)[:490],
            )

        if created_notif is not None:
            try:
                payload = {
                    "type": "notification",
                    "data": NotificationResponse.model_validate(created_notif).model_dump(mode="json"),
                }
                await notification_manager.send_to_user(target.recipient_user_id, payload)
            except Exception as ws_exc:
                logger.warning(
                    "WebSocket push failed for user %s (in-app DB row saved): %s",
                    target.recipient_user_id,
                    ws_exc,
                )

        return _AttemptOutcomeDTO(
            delivery_id=target.delivery_id,
            channel=target.channel,
            success=True,
            provider_message_id=str(created_notif.id) if created_notif else "already_exists",
        )

    async def _dispatch_email_target(
        self,
        target: _DeliveryTargetDTO,
        messages: dict[str, Any],
    ) -> _AttemptOutcomeDTO:
        try:
            ok = await send_email(
                to=target.recipient_address,
                subject=messages["email_subject"],
                body=messages["email_html"],
                plain_body=messages["email_plain"],
            )
            if ok:
                return _AttemptOutcomeDTO(
                    delivery_id=target.delivery_id,
                    channel=target.channel,
                    success=True,
                    provider_message_id="smtp_accepted",
                )
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=False,
                error_message="Email delivery returned False",
            )
        except Exception as exc:
            logger.error("Email subscription reminder failed for %s: %s", target.recipient_address, exc)
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=False,
                error_message=str(exc)[:490],
            )

    async def _dispatch_whatsapp_target(
        self,
        target: _DeliveryTargetDTO,
        messages: dict[str, Any],
    ) -> _AttemptOutcomeDTO:
        template_name = (getattr(settings, "SUBSCRIPTION_WHATSAPP_TEMPLATE_NAME", "") or "").strip() or None
        template_lang = (getattr(settings, "SUBSCRIPTION_WHATSAPP_TEMPLATE_LANG", "en") or "en").strip()
        content_sid = (getattr(settings, "TWILIO_SUBSCRIPTION_EXPIRY_CONTENT_SID", "") or "").strip() or None
        try:
            ok, provider_id, err = await send_whatsapp_detailed(
                phone=target.recipient_address,
                message=messages["whatsapp_text"],
                template_name=template_name,
                template_params=messages["template_params"] if template_name else None,
                template_language=template_lang,
                content_sid=content_sid,
                content_variables=messages["content_variables"] if content_sid else None,
                allow_sms_fallback=False,
            )
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=ok,
                provider_message_id=provider_id,
                error_message=err[:490] if err else None,
            )
        except Exception as exc:
            logger.error("WhatsApp subscription reminder failed for %s: %s", target.recipient_address, exc)
            return _AttemptOutcomeDTO(
                delivery_id=target.delivery_id,
                channel=target.channel,
                success=False,
                error_message=str(exc)[:490],
            )

    @staticmethod
    def _aggregate_channel_status(deliveries: list[SubscriptionExpiryReminderDelivery], channel: str) -> str:
        scoped = [d for d in deliveries if d.channel == channel]
        if not scoped:
            return ReminderDeliveryStatus.SKIPPED.value
        sent_count = sum(1 for d in scoped if d.status == ReminderDeliveryStatus.SENT.value)
        if sent_count == len(scoped):
            return ReminderDeliveryStatus.SENT.value
        if sent_count > 0:
            return SubscriptionReminderStatus.PARTIAL.value
        return ReminderDeliveryStatus.FAILED.value

    async def _finalize_job(
        self,
        job: _ClaimedJobDTO,
        outcomes: list[_AttemptOutcomeDTO],
    ) -> str:
        finished_at = utc_now()
        outcome_map = {o.delivery_id: o for o in outcomes}

        async with self.session_factory() as db:
            repo = SubscriptionRepository(db)
            rem = await repo.get_expiry_reminder_by_id(job.reminder_id)
            if not rem:
                return SubscriptionReminderStatus.FAILED.value

            errors: list[str] = []
            for d in rem.deliveries:
                out = outcome_map.get(d.id)
                if not out:
                    if d.status == ReminderDeliveryStatus.FAILED.value and d.error_message:
                        errors.append(f"{d.channel}:{d.error_message}")
                    continue
                d.attempt_count = int(d.attempt_count or 0) + 1
                d.last_attempt_at = finished_at
                if out.success:
                    d.status = ReminderDeliveryStatus.SENT.value
                    d.sent_at = finished_at
                    d.provider_message_id = out.provider_message_id
                    d.error_message = None
                else:
                    d.status = ReminderDeliveryStatus.FAILED.value
                    d.error_message = out.error_message
                    if out.error_message:
                        errors.append(f"{d.channel}({d.recipient_address}): {out.error_message}")

            rem.in_app_status = self._aggregate_channel_status(rem.deliveries, ReminderChannel.IN_APP.value)
            rem.email_status = self._aggregate_channel_status(rem.deliveries, ReminderChannel.EMAIL.value)
            rem.whatsapp_status = self._aggregate_channel_status(rem.deliveries, ReminderChannel.WHATSAPP.value)

            applicable = [d for d in rem.deliveries]
            if not applicable:
                final_status = SubscriptionReminderStatus.FAILED.value
                errors.append("No eligible Hospital Admin or Hospital contact recipients found")
            else:
                sent_total = sum(1 for d in applicable if d.status == ReminderDeliveryStatus.SENT.value)
                if sent_total == len(applicable):
                    final_status = SubscriptionReminderStatus.SENT.value
                elif sent_total > 0:
                    final_status = SubscriptionReminderStatus.PARTIAL.value
                else:
                    final_status = SubscriptionReminderStatus.FAILED.value

            rem.status = final_status
            rem.locked_until = None
            rem.last_attempt_at = finished_at
            rem.last_error = "; ".join(errors)[:490] if errors else None
            if final_status == SubscriptionReminderStatus.SENT.value:
                rem.completed_at = finished_at

            await db.commit()
            return final_status

    async def process_expiring_subscriptions(
        self,
        *,
        hospital_id: int | None = None,
        dry_run: bool = False,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        now = _to_utc_naive(now_utc) or utc_now()
        jobs, stats = await self._claim_jobs(
            now_utc=now,
            hospital_id=hospital_id,
            dry_run=dry_run,
        )

        if dry_run:
            return {
                "dry_run": True,
                "scanned": stats["scanned"],
                "matched": stats["matched"],
                "retried": stats["retried"],
                "reminders_sent": 0,
                "reminders_partial": 0,
                "reminders_failed": 0,
                "skipped_already_sent": stats["skipped_already_sent"],
                "details": stats["dry_run_previews"],
            }

        sent_count = 0
        partial_count = 0
        failed_count = 0
        details: list[dict[str, Any]] = []

        for job in jobs:
            # Phase 2 runs purely outside any claimed DB transaction
            messages = self._build_messages(job)
            outcomes: list[_AttemptOutcomeDTO] = []

            for target in job.pending_targets:
                if target.channel == ReminderChannel.IN_APP.value:
                    outcomes.append(await self._dispatch_in_app_target(job, target, messages))
                elif target.channel == ReminderChannel.EMAIL.value:
                    outcomes.append(await self._dispatch_email_target(target, messages))
                elif target.channel == ReminderChannel.WHATSAPP.value:
                    outcomes.append(await self._dispatch_whatsapp_target(target, messages))

            final_status = await self._finalize_job(job, outcomes)
            if final_status == SubscriptionReminderStatus.SENT.value:
                sent_count += 1
            elif final_status == SubscriptionReminderStatus.PARTIAL.value:
                partial_count += 1
            else:
                failed_count += 1

            details.append(
                {
                    "reminder_id": job.reminder_id,
                    "subscription_id": job.subscription_id,
                    "hospital_id": job.hospital_id,
                    "days_before": job.days_before,
                    "is_retry": job.is_retry,
                    "status": final_status,
                    "attempted_deliveries": len(outcomes),
                }
            )

        return {
            "dry_run": False,
            "scanned": stats["scanned"],
            "matched": stats["matched"],
            "retried": stats["retried"],
            "reminders_sent": sent_count,
            "reminders_partial": partial_count,
            "reminders_failed": failed_count,
            "skipped_already_sent": stats["skipped_already_sent"],
            "details": details,
        }
