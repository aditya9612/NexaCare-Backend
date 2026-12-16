from app.core.config import settings
from app.core.logger import logger
from app.utils.exotel_client import exotel_client
from app.utils.twilio_client import twilio_client


async def send_whatsapp_detailed(
    phone: str,
    message: str,
    media_url: str | None = None,
    *,
    template_name: str | None = None,
    template_params: list[str] | None = None,
    template_language: str = "en",
    content_sid: str | None = None,
    content_variables: dict[str, str] | None = None,
    allow_sms_fallback: bool = False,
) -> tuple[bool, str | None, str | None]:
    """
    Send WhatsApp message via active telephony provider and return
    (success, provider_message_id, error_reason).
    """
    if not phone:
        return False, None, "Phone number is empty"

    clean_phone = phone.strip().replace(" ", "").replace("-", "")

    # Exotel Provider (Primary for India)
    if settings.DEFAULT_TELEPHONY_PROVIDER == "exotel" and exotel_client.is_configured:
        try:
            logger.info("Sending WhatsApp via Exotel to %s", clean_phone)
            res = await exotel_client.send_whatsapp(
                to=clean_phone,
                body=message,
                media_url=media_url,
                template_name=template_name,
                template_params=template_params,
                template_language=template_language,
                allow_sms_fallback=allow_sms_fallback,
            )
            if res.get("simulated"):
                return False, None, "Exotel WhatsApp provider not configured"
            ok = bool(res.get("sid") or res.get("status") in ("queued", "sent", "delivered", "success"))
            err = None if ok else str(res.get("error") or f"Exotel returned status={res.get('status')}")
            return ok, (str(res["sid"]) if res.get("sid") else None), err
        except Exception as exc:
            logger.error("Exotel WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return False, None, str(exc)

    # Twilio Provider (Fallback / International)
    if settings.DEFAULT_TELEPHONY_PROVIDER == "twilio" and twilio_client.is_configured:
        try:
            logger.info("Sending WhatsApp via Twilio to %s", clean_phone)
            res = await twilio_client.send_whatsapp(
                to=clean_phone,
                body=message,
                media_url=media_url,
                content_sid=content_sid,
                content_variables=content_variables,
            )
            if res.get("simulated"):
                return False, None, "Twilio WhatsApp provider not configured"
            ok = bool(res.get("sid"))
            err = None if ok else "Twilio did not return message SID"
            return ok, (str(res["sid"]) if res.get("sid") else None), err
        except Exception as exc:
            logger.error("Twilio WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return False, None, str(exc)

    logger.warning("No active WhatsApp provider configured; skipping message to %s", clean_phone)
    return False, None, "No active WhatsApp provider configured"


async def send_whatsapp(
    phone: str,
    message: str,
    media_url: str | None = None,
    *,
    template_name: str | None = None,
    template_params: list[str] | None = None,
    template_language: str = "en",
    content_sid: str | None = None,
    content_variables: dict[str, str] | None = None,
) -> bool:
    """Send WhatsApp message using the active telephony provider (Exotel / Twilio)."""
    if not phone:
        return False

    clean_phone = phone.strip().replace(" ", "").replace("-", "")

    # Exotel Provider (Primary for India)
    if settings.DEFAULT_TELEPHONY_PROVIDER == "exotel" and exotel_client.is_configured:
        try:
            logger.info("Sending WhatsApp via Exotel to %s", clean_phone)
            res = await exotel_client.send_whatsapp(
                to=clean_phone,
                body=message,
                media_url=media_url,
                template_name=template_name,
                template_params=template_params,
                template_language=template_language,
            )
            return bool(res.get("sid") or res.get("status") in ("queued", "sent", "delivered", "success"))
        except Exception as exc:
            logger.error("Exotel WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return False

    # Twilio Provider (Fallback / International)
    if settings.DEFAULT_TELEPHONY_PROVIDER == "twilio" and twilio_client.is_configured:
        try:
            logger.info("Sending WhatsApp via Twilio to %s", clean_phone)
            res = await twilio_client.send_whatsapp(
                to=clean_phone,
                body=message,
                media_url=media_url,
                content_sid=content_sid,
                content_variables=content_variables,
            )
            return bool(res.get("sid"))
        except Exception as exc:
            logger.error("Twilio WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return False

    logger.warning("No active WhatsApp provider configured; skipping message to %s", clean_phone)
    return False

