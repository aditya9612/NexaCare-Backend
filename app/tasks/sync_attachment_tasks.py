"""Celery background task for scanning quarantined Offline Sync attachments via clamd."""
import asyncio
import logging

from app.celery_app import celery_app
from app.core.database import AsyncSessionLocal
from app.services.sync.attachment_security import get_default_malware_scanner
from app.services.sync.sync_engine import SyncEngine

logger = logging.getLogger(__name__)


async def _run_scan(hospital_id: int, attachment_uuid: str, actor_user_id: int | None = None) -> dict:
    scanner = get_default_malware_scanner()
    async with AsyncSessionLocal() as session:
        engine = SyncEngine(session)
        return await engine.verify_quarantined_attachment(
            hospital_id=hospital_id,
            attachment_uuid=attachment_uuid,
            actor_user_id=actor_user_id,
            scanner=scanner,
        )


@celery_app.task(name="app.tasks.sync_attachment_tasks.scan_quarantined_sync_attachment")
def scan_quarantined_sync_attachment(
    hospital_id: int,
    attachment_uuid: str,
    actor_user_id: int | None = None,
) -> dict:
    """Asynchronously scans a quarantined attachment using the configured malware scanner.

    Fail-closed: when clamd is unconfigured or unreachable, the attachment remains
    quarantined (is_verified=False) and returns status='SCANNER_UNAVAILABLE'.
    """
    result = asyncio.run(_run_scan(hospital_id, attachment_uuid, actor_user_id=actor_user_id))
    logger.info(
        "sync_attachment_scan hospital=%s uuid=%s status=%s verified=%s",
        hospital_id,
        attachment_uuid,
        result.get("status"),
        result.get("is_verified"),
    )
    return result
