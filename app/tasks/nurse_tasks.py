from app.celery_app import celery_app
from app.core.celery_async import run_celery_async
from app.core.database import AsyncSessionLocal
from app.core.logger import logger
from app.services.nurse_service import NurseService


@celery_app.task(name="app.tasks.nurse_tasks.auto_checkout_overdue_nurse_attendance")
def auto_checkout_overdue_nurse_attendance():
    run_celery_async(_auto_checkout_overdue_nurse_attendance())


async def _auto_checkout_overdue_nurse_attendance() -> int:
    async with AsyncSessionLocal() as db:
        try:
            closed = await NurseService(db).auto_checkout_overdue_attendance()
            await db.commit()
            if closed:
                logger.info("Auto checked out %s overdue nurse attendance record(s)", closed)
            return closed
        except Exception as exc:
            await db.rollback()
            logger.error("Nurse attendance auto check-out task failed: %s", exc)
            raise
