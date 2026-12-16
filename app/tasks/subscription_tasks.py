from app.celery_app import celery_app
from app.core.celery_async import run_celery_async
from app.core.database import AsyncSessionLocal
from app.core.logger import logger
from app.services.subscription_reminder_service import SubscriptionReminderService


@celery_app.task(
    name="app.tasks.subscription_tasks.process_subscription_expiry_reminders",
    bind=True,
    max_retries=2,
)
def process_subscription_expiry_reminders(self):
    try:
        return run_celery_async(_run_subscription_expiry_reminders())
    except Exception as exc:
        logger.error("Subscription expiry reminder task failed: %s", exc, exc_info=True)
        raise self.retry(exc=exc, countdown=60)


async def _run_subscription_expiry_reminders() -> dict:
    service = SubscriptionReminderService(session_factory=AsyncSessionLocal)
    summary = await service.process_expiring_subscriptions()
    logger.info(
        "Subscription expiry reminders processed: scanned=%s matched=%s retried=%s sent=%s partial=%s failed=%s",
        summary["scanned"],
        summary["matched"],
        summary["retried"],
        summary["reminders_sent"],
        summary["reminders_partial"],
        summary["reminders_failed"],
    )
    return summary
