"""Unified WhatsApp provider dispatcher supporting Meta Cloud API, Exotel, and Twilio."""

from __future__ import annotations

from typing import Any, Optional

from app.core.config import settings
from app.core.logger import logger
from app.utils.credential_crypto import decrypt_secret
from app.utils.exotel_client import exotel_client
from app.utils.meta_whatsapp_client import MetaWhatsAppClient, WhatsAppTransientError, meta_whatsapp_client
from app.utils.twilio_client import twilio_client


def resolve_active_whatsapp_provider(
    hospital_config: Any | None = None,
    provider_override: str | None = None,
) -> str:
    """
    Resolve active WhatsApp provider independently from Voice/SMS telephony:
    1. Explicit `provider_override`
    2. Per-hospital `hospital_config.provider` (if active)
    3. `settings.WHATSAPP_PROVIDER`
    4. Auto-detect Meta if `META_WHATSAPP_ACCESS_TOKEN` + `META_WHATSAPP_PHONE_NUMBER_ID` configured
    5. Fallback to `settings.DEFAULT_TELEPHONY_PROVIDER` for full backward compatibility
    """
    if provider_override and provider_override.strip():
        return provider_override.strip().lower()

    if hospital_config is not None and getattr(hospital_config, "is_active", True):
        hosp_prov = (getattr(hospital_config, "provider", None) or "").strip().lower()
        if hosp_prov:
            return hosp_prov

    env_wa = (getattr(settings, "WHATSAPP_PROVIDER", None) or "").strip().lower()
    if env_wa:
        return env_wa

    if (getattr(settings, "META_WHATSAPP_ACCESS_TOKEN", "") or "").strip() and (
        getattr(settings, "META_WHATSAPP_PHONE_NUMBER_ID", "") or ""
    ).strip():
        return "meta"

    return (getattr(settings, "DEFAULT_TELEPHONY_PROVIDER", "") or "exotel").strip().lower()


def _build_meta_client_for_hospital(hospital_config: Any | None = None) -> MetaWhatsAppClient:
    if hospital_config is None or not getattr(hospital_config, "is_active", True):
        # Always construct fresh from current settings so runtime env/monkeypatch overrides take effect
        return MetaWhatsAppClient()

    enc_token = getattr(hospital_config, "meta_access_token_encrypted", None)
    hosp_token = decrypt_secret(enc_token) if enc_token else None
    hosp_phone_id = getattr(hospital_config, "meta_phone_number_id", None)
    hosp_waba_id = getattr(hospital_config, "meta_waba_id", None)
    hosp_ver = getattr(hospital_config, "meta_graph_api_version", None)

    return MetaWhatsAppClient(
        access_token=hosp_token or settings.META_WHATSAPP_ACCESS_TOKEN,
        phone_number_id=hosp_phone_id or settings.META_WHATSAPP_PHONE_NUMBER_ID,
        business_account_id=hosp_waba_id or settings.META_WHATSAPP_BUSINESS_ACCOUNT_ID,
        graph_api_version=hosp_ver or settings.META_GRAPH_API_VERSION,
    )


async def send_whatsapp_with_metadata(
    phone: str,
    message: str,
    media_url: str | None = None,
    *,
    message_type: str | None = None,
    template_name: str | None = None,
    template_params: list[str] | None = None,
    template_language: str = "en",
    template_components: list[dict[str, Any]] | None = None,
    content_sid: str | None = None,
    content_variables: dict[str, str] | None = None,
    allow_sms_fallback: bool = False,
    hospital_config: Any | None = None,
    provider_override: str | None = None,
    raise_on_transient: bool = False,
) -> dict[str, Any]:
    """
    Dispatch WhatsApp message through the resolved provider and return detailed outcome metadata:
    {success, provider, message_id, error, error_code, retryable, retry_after}.
    """
    if not phone or not str(phone).strip():
        return {
            "success": False,
            "provider": resolve_active_whatsapp_provider(hospital_config, provider_override),
            "message_id": None,
            "error": "Phone number is empty",
            "error_code": "INVALID_PHONE",
            "retryable": False,
            "retry_after": None,
        }

    clean_phone = str(phone).strip().replace(" ", "").replace("-", "")
    provider = resolve_active_whatsapp_provider(hospital_config, provider_override)

    if provider == "meta":
        client = _build_meta_client_for_hospital(hospital_config)
        res = await client.send_whatsapp(
            to=clean_phone,
            body=message,
            media_url=media_url,
            message_type=message_type,
            template_name=template_name,
            template_params=template_params,
            template_language=template_language,
            template_components=template_components,
            retry_transient=not raise_on_transient,
            raise_on_transient=raise_on_transient,
        )
        ok = bool(res.get("sid") and res.get("status") == "sent")
        return {
            "success": ok,
            "provider": "meta",
            "message_id": str(res["sid"]) if res.get("sid") else None,
            "error": None if ok else str(res.get("error") or "Meta WhatsApp dispatch failed"),
            "error_code": res.get("error_code"),
            "retryable": bool(res.get("retryable", False)),
            "retry_after": res.get("retry_after"),
        }

    if provider == "exotel" and exotel_client.is_configured:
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
                return {
                    "success": False,
                    "provider": "exotel",
                    "message_id": None,
                    "error": "Exotel WhatsApp provider not configured",
                    "error_code": "CONFIG_MISSING",
                    "retryable": False,
                    "retry_after": None,
                }
            ok = bool(res.get("sid") and res.get("status") in ("queued", "sent", "delivered", "success"))
            err = None if ok else str(res.get("error") or f"Exotel returned status={res.get('status')}")
            return {
                "success": ok,
                "provider": "exotel",
                "message_id": str(res["sid"]) if res.get("sid") else None,
                "error": err,
                "error_code": None if ok else "EXOTEL_ERROR",
                "retryable": False,
                "retry_after": None,
            }
        except Exception as exc:
            logger.error("Exotel WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return {
                "success": False,
                "provider": "exotel",
                "message_id": None,
                "error": str(exc),
                "error_code": "EXOTEL_EXCEPTION",
                "retryable": False,
                "retry_after": None,
            }

    if provider == "twilio" and twilio_client.is_configured:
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
                return {
                    "success": False,
                    "provider": "twilio",
                    "message_id": None,
                    "error": "Twilio WhatsApp provider not configured",
                    "error_code": "CONFIG_MISSING",
                    "retryable": False,
                    "retry_after": None,
                }
            ok = bool(res.get("sid"))
            err = None if ok else "Twilio did not return message SID"
            return {
                "success": ok,
                "provider": "twilio",
                "message_id": str(res["sid"]) if res.get("sid") else None,
                "error": err,
                "error_code": None if ok else "TWILIO_ERROR",
                "retryable": False,
                "retry_after": None,
            }
        except Exception as exc:
            logger.error("Twilio WhatsApp dispatch failed for %s: %s", clean_phone, exc)
            return {
                "success": False,
                "provider": "twilio",
                "message_id": None,
                "error": str(exc),
                "error_code": "TWILIO_EXCEPTION",
                "retryable": False,
                "retry_after": None,
            }

    logger.warning("No active WhatsApp provider configured (%s); skipping message to %s", provider, clean_phone)
    return {
        "success": False,
        "provider": provider or "none",
        "message_id": None,
        "error": f"WhatsApp provider '{provider or 'none'}' is not configured",
        "error_code": "CONFIG_MISSING",
        "retryable": False,
        "retry_after": None,
    }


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
    message_type: str | None = None,
    template_components: list[dict[str, Any]] | None = None,
    hospital_config: Any | None = None,
    provider_override: str | None = None,
) -> tuple[bool, str | None, str | None]:
    """
    Send WhatsApp message via active WhatsApp provider and return
    (success, provider_message_id, error_reason).
    """
    outcome = await send_whatsapp_with_metadata(
        phone=phone,
        message=message,
        media_url=media_url,
        message_type=message_type,
        template_name=template_name,
        template_params=template_params,
        template_language=template_language,
        template_components=template_components,
        content_sid=content_sid,
        content_variables=content_variables,
        allow_sms_fallback=allow_sms_fallback,
        hospital_config=hospital_config,
        provider_override=provider_override,
        raise_on_transient=False,
    )
    return outcome["success"], outcome["message_id"], outcome["error"]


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
    message_type: str | None = None,
    template_components: list[dict[str, Any]] | None = None,
    hospital_config: Any | None = None,
    provider_override: str | None = None,
) -> bool:
    """Send WhatsApp message using the active WhatsApp provider (Meta / Exotel / Twilio)."""
    try:
        ok, _, _ = await send_whatsapp_detailed(
            phone=phone,
            message=message,
            media_url=media_url,
            template_name=template_name,
            template_params=template_params,
            template_language=template_language,
            content_sid=content_sid,
            content_variables=content_variables,
            message_type=message_type,
            template_components=template_components,
            hospital_config=hospital_config,
            provider_override=provider_override,
        )
        return ok
    except WhatsAppTransientError:
        return False
