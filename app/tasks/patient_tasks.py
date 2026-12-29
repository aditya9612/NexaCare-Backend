from app.celery_app import celery_app
from app.core.celery_async import run_celery_async
from app.core.database import AsyncSessionLocal
from app.core.logger import logger


@celery_app.task(
    name="app.tasks.patient_tasks.process_patient_bulk_upload_task",
    bind=True,
    max_retries=0,
)
def process_patient_bulk_upload_task(self, job_id: str) -> dict:
    """Process a queued patient Excel bulk upload job in the background."""
    return run_celery_async(_process_patient_bulk_upload(job_id))


async def _process_patient_bulk_upload(job_id: str) -> dict:
    from app.services.patient_service import PatientService

    async with AsyncSessionLocal() as db:
        try:
            service = PatientService(db)
            result = await service.process_bulk_upload_job(job_id)
            return result
        except Exception as exc:
            await db.rollback()
            logger.error(
                "Patient bulk upload task failed for job %s: %s",
                job_id,
                exc,
                exc_info=True,
            )
            raise
