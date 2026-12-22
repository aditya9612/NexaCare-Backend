"""Official Meta WhatsApp Cloud API (Graph API) async client & webhook security helpers."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import re
from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx

from app.core.config import settings
from app.core.logger import logger

# Transient Meta Graph API error codes safe to retry with backoff
META_TRANSIENT_ERROR_CODES = {
    "1",
    "2",        # API Unknown / Temporary service issue
    "4",        # API Too Many Calls
    "17",       # API User Too Many Calls
    "130429",   # Cloud API throughput rate limit
    "131016",   # Service temporarily unavailable
}

# Known permanent Meta Graph API error codes (must NOT be retried blindly)
META_PERMANENT_ERROR_CODES = {
    "10",       # Permission denied
    "100",      # Invalid parameter
    "190",      # Invalid/expired OAuth access token
    "200",      # Permissions error
    "131000",   # Something went wrong (non-retryable parameter/generic error unless 131016)
    "131005",   # Access denied
    "131008",   # Required parameter missing
    "131009",   # Parameter value is not valid (e.g. invalid phone number)
    "131021",   # Recipient cannot be sender
    "131026",   # Message undeliverable / invalid WhatsApp number
    "131047",   # Re-engagement message: >24h customer service window expired; template required
    "131051",   # Unsupported message type
    "132000",   # Template param count mismatch
    "132001",   # Template does not exist in given language / unapproved
    "132005",   # Template hydrated text too long
    "132007",   # Template format character policy violated
    "132012",   # Template parameter format mismatch
    "132015",   # Template is paused
    "132016",   # Template is disabled
    "133010",   # Phone number not registered on WhatsApp Business platform
}

_VERSION_RE = re.compile(r"^v\d+\.\d+$")


class WhatsAppProviderError(Exception):
    """Base error raised for WhatsApp provider failures."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        http_status: int | None = None,
        retryable: bool = False,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.error_code = error_code
        self.http_status = http_status
        self.retryable = retryable
        self.retry_after_seconds = retry_after_seconds


class WhatsAppTransientError(WhatsAppProviderError):
    """Retryable transient error (network timeout, HTTP 429, 5xx, Meta transient codes)."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        http_status: int | None = None,
        retry_after_seconds: int | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=http_status,
            retryable=True,
            retry_after_seconds=retry_after_seconds,
        )


class WhatsAppPermanentError(WhatsAppProviderError):
    """Non-retryable permanent error (bad token, invalid phone, missing/unapproved template, 24h window)."""

    def __init__(
        self,
        message: str,
        *,
        error_code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(
            message,
            error_code=error_code,
            http_status=http_status,
            retryable=False,
            retry_after_seconds=None,
        )


def _redact_secret(text: str, secret: str | None = None) -> str:
    """Prevent access tokens or app secrets from ever appearing in logs or error strings."""
    cleaned = str(text or "")
    if secret and len(secret) >= 6:
        cleaned = cleaned.replace(secret, "***")
    return re.sub(r"(Bearer\s+)[A-Za-z0-9._\-]+", r"\1***", cleaned, flags=re.IGNORECASE)


def normalize_meta_phone(phone: str, default_country_code: str | None = None) -> str:
    """
    Normalize phone number for Meta Cloud API (`to` expects digits-only E.164 without '+').
    Prepends default_country_code (e.g. '91') for 10-digit local numbers.
    """
    raw = str(phone or "").strip()
    if raw.lower().startswith("whatsapp:"):
        raw = raw[len("whatsapp:") :]
    digits = re.sub(r"\D", "", raw)
    if not digits:
        raise WhatsAppPermanentError("Recipient phone number is empty or invalid", error_code="INVALID_PHONE")

    cc = re.sub(r"\D", "", str(default_country_code or settings.META_WHATSAPP_DEFAULT_COUNTRY_CODE or "91"))
    if len(digits) == 10 and cc:
        digits = f"{cc}{digits}"
    elif len(digits) == 11 and digits.startswith("0") and cc:
        digits = f"{cc}{digits[1:]}"

    if len(digits) < 10 or len(digits) > 15 or digits.startswith("0"):
        raise WhatsAppPermanentError(
            f"Invalid recipient phone number length/format ({len(digits)} digits)",
            error_code="INVALID_PHONE",
        )
    return digits


def validate_public_https_media_url(media_url: str) -> str:
    """Validate link-based media URLs required by Meta Cloud API are public HTTPS URLs."""
    raw = str(media_url or "").strip()
    if not raw:
        raise WhatsAppPermanentError("Media URL is required", error_code="INVALID_MEDIA_URL")

    parsed = urlparse(raw)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise WhatsAppPermanentError(
            "Meta WhatsApp link-based media requires a valid public https:// URL",
            error_code="INVALID_MEDIA_URL",
        )

    host = parsed.hostname.lower().strip(".")
    if host in ("localhost", "127.0.0.1", "0.0.0.0", "::1") or host.endswith((".local", ".internal", ".localhost")):
        raise WhatsAppPermanentError(
            "Media URL must be publicly reachable (localhost/internal hosts are not allowed)",
            error_code="INVALID_MEDIA_URL",
        )

    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_private or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_reserved or ip_obj.is_multicast:
            raise WhatsAppPermanentError(
                "Media URL cannot reference a private or loopback IP address",
                error_code="INVALID_MEDIA_URL",
            )
    except ValueError:
        pass  # Hostname is a domain name

    return raw


def verify_webhook_signature(raw_body: bytes, signature_header: str | None, app_secret: str) -> bool:
    """
    Validate Meta `X-Hub-Signature-256` (`sha256=<hex>`) using HMAC-SHA256 over raw body bytes.
    Uses constant-time comparison.
    """
    if not app_secret or not signature_header:
        return False
    sig = signature_header.strip()
    if not sig.lower().startswith("sha256="):
        return False
    provided_hex = sig.split("=", 1)[1].strip().lower()
    if not provided_hex or len(provided_hex) != 64:
        return False
    expected_hex = hmac.new(app_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest().lower()
    return hmac.compare_digest(expected_hex, provided_hex)


def verify_webhook_challenge(
    mode: str | None,
    verify_token: str | None,
    challenge: str | None,
    expected_verify_token: str,
) -> tuple[bool, int, str]:
    """Validate Meta GET webhook subscription challenge."""
    if not expected_verify_token:
        return False, 503, "Meta webhook verify token is not configured"
    if not mode or not challenge:
        return False, 400, "Missing hub.mode or hub.challenge"
    if mode != "subscribe":
        return False, 403, "Invalid hub.mode"
    if not verify_token or not hmac.compare_digest(verify_token, expected_verify_token):
        return False, 403, "Invalid webhook verify token"
    return True, 200, challenge


class MetaWhatsAppClient:
    """Official Meta WhatsApp Business Cloud API (Graph API) client."""

    def __init__(
        self,
        access_token: Optional[str] = None,
        phone_number_id: Optional[str] = None,
        business_account_id: Optional[str] = None,
        graph_api_version: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_retries: Optional[int] = None,
        default_country_code: Optional[str] = None,
    ) -> None:
        self.access_token = (access_token if access_token is not None else settings.META_WHATSAPP_ACCESS_TOKEN or "").strip()
        self.phone_number_id = (phone_number_id if phone_number_id is not None else settings.META_WHATSAPP_PHONE_NUMBER_ID or "").strip()
        self.business_account_id = (
            business_account_id if business_account_id is not None else settings.META_WHATSAPP_BUSINESS_ACCOUNT_ID or ""
        ).strip()
        self.graph_api_version = (
            graph_api_version if graph_api_version is not None else settings.META_GRAPH_API_VERSION or ""
        ).strip()
        self.timeout_seconds = float(
            timeout_seconds if timeout_seconds is not None else getattr(settings, "META_WHATSAPP_TIMEOUT_SECONDS", 30.0) or 30.0
        )
        self.max_retries = int(
            max_retries if max_retries is not None else getattr(settings, "META_WHATSAPP_MAX_RETRIES", 3) or 3
        )
        self.default_country_code = (
            default_country_code if default_country_code is not None else getattr(settings, "META_WHATSAPP_DEFAULT_COUNTRY_CODE", "91") or "91"
        )

    @property
    def is_configured(self) -> bool:
        return bool(self.access_token and self.phone_number_id and self.graph_api_version)

    def validate_configuration(self) -> None:
        missing = []
        if not self.access_token:
            missing.append("META_WHATSAPP_ACCESS_TOKEN")
        if not self.phone_number_id:
            missing.append("META_WHATSAPP_PHONE_NUMBER_ID")
        if not self.graph_api_version:
            missing.append("META_GRAPH_API_VERSION")
        if missing:
            raise WhatsAppPermanentError(
                f"Meta WhatsApp Cloud API not configured: missing {', '.join(missing)}",
                error_code="CONFIG_MISSING",
            )
        if not _VERSION_RE.match(self.graph_api_version):
            raise WhatsAppPermanentError(
                f"Invalid META_GRAPH_API_VERSION format '{self.graph_api_version}'. Expected format like 'v25.0'.",
                error_code="INVALID_CONFIG",
            )

    @property
    def messages_url(self) -> str:
        return f"https://graph.facebook.com/{self.graph_api_version}/{self.phone_number_id}/messages"

    @staticmethod
    def _map_media_type(message_type: str | None) -> str:
        t = str(message_type or "").strip().lower()
        if t == "image":
            return "image"
        if t in ("pdf", "document", "doc"):
            return "document"
        if t == "video":
            return "video"
        if t == "audio":
            return "audio"
        return "document"

    def _build_payload(
        self,
        *,
        to_phone: str,
        body: str,
        media_url: Optional[str] = None,
        message_type: Optional[str] = None,
        template_name: Optional[str] = None,
        template_params: Optional[list[str]] = None,
        template_language: str = "en",
        template_components: Optional[list[dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        clean_to = normalize_meta_phone(to_phone, self.default_country_code)

        if template_name:
            tpl_name = template_name.strip()
            if not tpl_name:
                raise WhatsAppPermanentError("Template name cannot be empty", error_code="INVALID_TEMPLATE")
            template_obj: Dict[str, Any] = {
                "name": tpl_name,
                "language": {"code": (template_language or "en").strip()},
            }
            if template_components:
                template_obj["components"] = template_components
            elif template_params:
                template_obj["components"] = [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(p)} for p in template_params],
                    }
                ]
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": clean_to,
                "type": "template",
                "template": template_obj,
            }

        if media_url:
            validated_url = validate_public_https_media_url(media_url)
            meta_media_type = self._map_media_type(message_type)
            media_obj: Dict[str, Any] = {"link": validated_url}
            if meta_media_type != "audio" and body and body.strip():
                media_obj["caption"] = body.strip()[:1024]
            if meta_media_type == "document":
                filename = urlparse(validated_url).path.rsplit("/", 1)[-1]
                if filename:
                    media_obj["filename"] = filename[:240]
            return {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": clean_to,
                "type": meta_media_type,
                meta_media_type: media_obj,
            }

        clean_body = (body or "").strip()
        if not clean_body:
            raise WhatsAppPermanentError("WhatsApp message body cannot be empty", error_code="EMPTY_BODY")
        return {
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": clean_to,
            "type": "text",
            "text": {
                "preview_url": False,
                "body": clean_body,
            },
        }

    @staticmethod
    def _parse_retry_after(headers: Any) -> int | None:
        if not headers:
            return None
        val = headers.get("Retry-After") or headers.get("retry-after")
        if not val:
            return None
        try:
            sec = int(float(str(val).strip()))
            return max(1, min(sec, 120))
        except (ValueError, TypeError):
            return None

    def _classify_error_response(self, response: httpx.Response) -> WhatsAppProviderError:
        status_code = response.status_code
        retry_after = self._parse_retry_after(response.headers)
        err_code: str | None = None
        err_msg = f"Meta Graph API HTTP {status_code}"

        try:
            data = response.json()
            err_obj = data.get("error") if isinstance(data, dict) else None
            if isinstance(err_obj, dict):
                if err_obj.get("code") is not None:
                    err_code = str(err_obj["code"])
                detail = err_obj.get("error_user_msg") or err_obj.get("message") or ""
                if detail:
                    err_msg = f"Meta API error ({err_code or status_code}): {_redact_secret(detail, self.access_token)}"
        except Exception:
            err_msg = f"Meta API HTTP {status_code}: {_redact_secret(response.text[:300], self.access_token)}"

        if status_code in (401, 403, 404) or (err_code in META_PERMANENT_ERROR_CODES):
            return WhatsAppPermanentError(err_msg, error_code=err_code or str(status_code), http_status=status_code)

        if status_code == 429 or status_code >= 500 or (err_code in META_TRANSIENT_ERROR_CODES):
            return WhatsAppTransientError(
                err_msg,
                error_code=err_code or str(status_code),
                http_status=status_code,
                retry_after_seconds=retry_after,
            )

        # Other 4xx errors (e.g. malformed request) are permanent
        return WhatsAppPermanentError(err_msg, error_code=err_code or str(status_code), http_status=status_code)

    async def send_whatsapp(
        self,
        to: str,
        body: str,
        media_url: Optional[str] = None,
        *,
        message_type: Optional[str] = None,
        template_name: Optional[str] = None,
        template_params: Optional[list[str]] = None,
        template_language: str = "en",
        template_components: Optional[list[dict[str, Any]]] = None,
        retry_transient: bool = True,
        raise_on_transient: bool = False,
    ) -> Dict[str, Any]:
        """
        Send WhatsApp message via official Meta Graph API.
        Returns normalized response dict: {"sid": wamid, "status": "sent"|"failed", ...}.
        When `raise_on_transient=True`, executes 1 attempt and raises `WhatsAppTransientError`
        for coordinated upstream retry (e.g. Celery).
        """
        try:
            self.validate_configuration()
            payload = self._build_payload(
                to_phone=to,
                body=body,
                media_url=media_url,
                message_type=message_type,
                template_name=template_name,
                template_params=template_params,
                template_language=template_language,
                template_components=template_components,
            )
        except WhatsAppPermanentError as perm_err:
            logger.warning("Meta WhatsApp validation rejected message to %s: %s", to, perm_err.message)
            return {
                "sid": "",
                "status": "failed",
                "error": perm_err.message,
                "error_code": perm_err.error_code,
                "retryable": False,
                "provider": "meta",
            }

        attempts = 1 if (raise_on_transient or not retry_transient) else max(1, self.max_retries)
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json",
        }
        masked_to = payload["to"][-4:].rjust(len(payload["to"]), "*")

        for attempt in range(1, attempts + 1):
            logger.info(
                "Meta WhatsApp dispatch attempt=%s/%s to=%s phone_number_id=%s type=%s template=%s",
                attempt,
                attempts,
                masked_to,
                self.phone_number_id,
                payload.get("type"),
                template_name,
            )
            try:
                async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                    response = await client.post(self.messages_url, json=payload, headers=headers)

                if 200 <= response.status_code < 300:
                    resp_data = response.json() if response.content else {}
                    messages_list = resp_data.get("messages") if isinstance(resp_data, dict) else None
                    wamid = ""
                    if isinstance(messages_list, list) and messages_list and isinstance(messages_list[0], dict):
                        wamid = str(messages_list[0].get("id") or "")
                    if not wamid:
                        return {
                            "sid": "",
                            "status": "failed",
                            "error": "Meta Graph API succeeded without returning message ID",
                            "error_code": "MISSING_WAMID",
                            "retryable": False,
                            "provider": "meta",
                        }
                    return {
                        "sid": wamid,
                        "status": "sent",
                        "provider": "meta",
                        "raw": resp_data,
                    }

                classified = self._classify_error_response(response)
                if isinstance(classified, WhatsAppPermanentError):
                    logger.error(
                        "Meta WhatsApp permanent error to=%s code=%s http=%s: %s",
                        masked_to,
                        classified.error_code,
                        classified.http_status,
                        classified.message,
                    )
                    return {
                        "sid": "",
                        "status": "failed",
                        "error": classified.message,
                        "error_code": classified.error_code,
                        "retryable": False,
                        "provider": "meta",
                    }

                # Transient error
                if raise_on_transient:
                    raise classified
                if attempt < attempts:
                    delay = classified.retry_after_seconds or min(2 ** (attempt - 1), 8)
                    logger.warning(
                        "Meta WhatsApp transient error (%s); retrying in %ss (attempt %s/%s)",
                        classified.error_code,
                        delay,
                        attempt,
                        attempts,
                    )
                    await asyncio.sleep(delay)
                    continue
                return {
                    "sid": "",
                    "status": "failed",
                    "error": classified.message,
                    "error_code": classified.error_code,
                    "retryable": True,
                    "retry_after": classified.retry_after_seconds,
                    "provider": "meta",
                }

            except WhatsAppTransientError:
                raise
            except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as net_exc:
                err_msg = _redact_secret(f"Meta Graph API network error: {type(net_exc).__name__}", self.access_token)
                transient = WhatsAppTransientError(err_msg, error_code=type(net_exc).__name__.upper())
                if raise_on_transient:
                    raise transient from net_exc
                if attempt < attempts:
                    delay = min(2 ** (attempt - 1), 8)
                    logger.warning("Meta WhatsApp network error (%s); retrying in %ss", type(net_exc).__name__, delay)
                    await asyncio.sleep(delay)
                    continue
                return {
                    "sid": "",
                    "status": "failed",
                    "error": err_msg,
                    "error_code": transient.error_code,
                    "retryable": True,
                    "provider": "meta",
                }
            except Exception as exc:
                safe_err = _redact_secret(str(exc), self.access_token)
                logger.error("Unexpected Meta WhatsApp dispatch error: %s", safe_err)
                return {
                    "sid": "",
                    "status": "failed",
                    "error": safe_err,
                    "error_code": "UNEXPECTED_ERROR",
                    "retryable": False,
                    "provider": "meta",
                }

        return {
            "sid": "",
            "status": "failed",
            "error": "Meta WhatsApp dispatch exhausted retries",
            "error_code": "RETRY_EXHAUSTED",
            "retryable": True,
            "provider": "meta",
        }


meta_whatsapp_client = MetaWhatsAppClient()
