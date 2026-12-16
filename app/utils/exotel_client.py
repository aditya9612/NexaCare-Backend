from typing import Any, Dict, Optional
import httpx
from app.core.config import settings
from app.core.logger import logger


class ExotelClient:
    """Exotel WhatsApp & SMS Client"""

    def __init__(
        self,
        sid: Optional[str] = None,
        api_key: Optional[str] = None,
        api_token: Optional[str] = None,
        subdomain: Optional[str] = None,
        from_number: Optional[str] = None,
        whatsapp_number: Optional[str] = None,
    ):
        self.sid = sid or settings.EXOTEL_SID
        self.api_key = api_key or settings.EXOTEL_API_KEY
        self.api_token = api_token or settings.EXOTEL_API_TOKEN
        self.subdomain = subdomain or settings.EXOTEL_SUBDOMAIN
        self.from_number = from_number or settings.EXOTEL_PHONE_NUMBER
        self.whatsapp_number = whatsapp_number or getattr(settings, "EXOTEL_WHATSAPP_NUMBER", None) or self.from_number

    @property
    def is_configured(self) -> bool:
        return bool(self.sid and self.api_key and self.api_token)

    async def send_whatsapp(
        self,
        to: str,
        body: str,
        media_url: Optional[str] = None,
        *,
        template_name: Optional[str] = None,
        template_params: Optional[list[str]] = None,
        template_language: str = "en",
        allow_sms_fallback: bool = True,
    ) -> Dict[str, Any]:
        """Send WhatsApp message using Exotel WhatsApp V2 API (supports approved templates)."""
        clean_to = to.replace("whatsapp:", "").replace("+", "").strip()
        from_num = (self.whatsapp_number or self.from_number or "").replace("whatsapp:", "").replace("+", "").strip()

        if not self.is_configured:
            logger.warning("Exotel WhatsApp not configured; simulating message to %s", to)
            return {
                "sid": f"EXO-WA-SIM-{clean_to[-4:]}",
                "status": "queued",
                "simulated": True,
            }

        # Exotel WhatsApp V2 endpoint
        url = f"https://{self.subdomain}/v2/accounts/{self.sid}/messages"

        # Format E.164 without leading plus or standard India formatting
        if not clean_to.startswith("91") and len(clean_to) == 10:
            clean_to = f"91{clean_to}"

        if template_name:
            template_obj: Dict[str, Any] = {
                "name": template_name,
                "language": {
                    "policy": "deterministic",
                    "code": template_language or "en",
                },
            }
            if template_params:
                template_obj["components"] = [
                    {
                        "type": "body",
                        "parameters": [{"type": "text", "text": str(p)} for p in template_params],
                    }
                ]
            msg_content: Dict[str, Any] = {
                "type": "template",
                "template": template_obj,
            }
        elif media_url:
            msg_content = {
                "type": "media",
                "media": {
                    "url": media_url,
                    "caption": body
                }
            }
        else:
            msg_content = {
                "type": "text",
                "text": {
                    "body": body
                }
            }

        payload = {
            "whatsapp": {
                "messages": [
                    {
                        "from": from_num,
                        "to": clean_to,
                        "content": msg_content
                    }
                ]
            }
        }

        logger.info("========== EXOTEL WHATSAPP REQUEST ==========")
        logger.info("TO: %s | FROM: %s | URL: %s | TEMPLATE: %s", clean_to, from_num, url, template_name)

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    url,
                    json=payload,
                    auth=(self.api_key, self.api_token),
                )
                logger.info("EXOTEL WA STATUS: %s", response.status_code)
                logger.info("EXOTEL WA RESPONSE: %s", response.text)

                if response.status_code in (200, 201, 202):
                    resp_data = response.json()
                    msg_id = ""
                    if isinstance(resp_data, dict):
                        msg_id = resp_data.get("sid") or resp_data.get("message_id") or resp_data.get("id") or ""
                    return {
                        "sid": msg_id or f"EXO-WA-{clean_to[-4:]}",
                        "status": "sent",
                        "raw": resp_data,
                    }
                else:
                    if not allow_sms_fallback:
                        return {
                            "sid": "",
                            "status": "failed",
                            "error": f"Exotel HTTP {response.status_code}: {response.text[:300]}",
                        }
                    # Fallback to SMS if WhatsApp service is not enabled on account
                    logger.warning("Exotel WhatsApp endpoint returned %s; falling back to Exotel SMS", response.status_code)
                    try:
                        return await self.send_sms(to=to, body=body)
                    except Exception as sms_err:
                        logger.error("Exotel SMS fallback also failed: %s", sms_err)
                        return {
                            "sid": "",
                            "status": "failed",
                            "error": response.text,
                        }
        except Exception as exc:
            if not allow_sms_fallback:
                return {
                    "sid": "",
                    "status": "failed",
                    "error": str(exc),
                }
            logger.error("Exotel WhatsApp dispatch error: %s; falling back to SMS", exc)
            try:
                return await self.send_sms(to=to, body=body)
            except Exception as sms_err:
                logger.error("Exotel SMS fallback also failed: %s", sms_err)
                return {
                    "sid": "",
                    "status": "failed",
                    "error": str(exc),
                }

    async def send_sms(
        self,
        to: str,
        body: str,
    ) -> Dict[str, Any]:
        """Send SMS using Exotel SMS API."""
        clean_to = to.replace("whatsapp:", "").replace("+", "").strip()
        from_num = self.from_number or ""

        if not self.is_configured:
            logger.warning("Exotel SMS not configured; simulating SMS to %s", to)
            return {
                "sid": f"EXO-SMS-SIM-{clean_to[-4:]}",
                "status": "queued",
                "simulated": True,
            }

        url = f"https://{self.subdomain}/v1/Accounts/{self.sid}/Sms/send.json"
        data = {
            "From": from_num,
            "To": clean_to,
            "Body": body,
        }

        async with httpx.AsyncClient(timeout=30.0) as client:
            response = await client.post(
                url,
                data=data,
                auth=(self.api_key, self.api_token),
            )
            logger.info("EXOTEL SMS STATUS: %s", response.status_code)
            logger.info("EXOTEL SMS BODY: %s", response.text)
            response.raise_for_status()
            resp_data = response.json()
            sms_obj = resp_data.get("SMSMessage") or resp_data
            return {
                "sid": sms_obj.get("Sid") or f"EXO-SMS-{clean_to[-4:]}",
                "status": sms_obj.get("Status") or "sent",
                "raw": resp_data,
            }


exotel_client = ExotelClient()
