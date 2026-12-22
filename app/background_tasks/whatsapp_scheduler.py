from app.core.logger import logger
from app.utils.whatsapp_sender import send_whatsapp


async def run_whatsapp_scheduler(messages: list[dict]):
    for msg in messages:
        await send_whatsapp(
            msg["phone"],
            msg.get("text", ""),
            media_url=msg.get("media_url"),
            template_name=msg.get("template_name"),
            template_params=msg.get("template_params"),
            template_language=msg.get("template_language", "en"),
            message_type=msg.get("message_type"),
            hospital_config=msg.get("hospital_config"),
        )
        logger.info("Scheduled WhatsApp processed for %s", msg["phone"])
