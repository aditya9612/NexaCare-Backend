import asyncio
from email.mime.application import MIMEApplication
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
import os
import re
import smtplib

from app.core.config import settings
from app.core.logger import logger


def _send_sync_email(
    to: str,
    subject: str,
    html_body: str,
    plain_body: str | None = None,
    attachment_path: str | None = None,
) -> bool:
    if not getattr(settings, "ENABLE_EMAIL_OTP", False) and not getattr(settings, "is_production", False):
        logger.info("ENABLE_EMAIL_OTP is False; skipping email delivery to %s", to)
        return True

    smtp_host = (settings.SMTP_HOST or "").strip()
    smtp_user = (settings.SMTP_USERNAME or settings.SMTP_USER or "").strip()
    smtp_password = (settings.SMTP_PASSWORD or "").replace(" ", "").strip()
    if not smtp_user or not smtp_host or not smtp_password:
        missing = [
            name
            for name, val in (
                ("SMTP_HOST", smtp_host),
                ("SMTP_USERNAME/SMTP_USER", smtp_user),
                ("SMTP_PASSWORD", smtp_password),
            )
            if not val
        ]
        logger.warning("SMTP not configured (%s missing); skipping email delivery to %s", ", ".join(missing), to)
        return False

    from_addr = (settings.SMTP_FROM_EMAIL or settings.SMTP_FROM or smtp_user).strip()
    sender_name = settings.APP_NAME or "NexaCare"

    try:
        if attachment_path and os.path.exists(attachment_path):
            msg = MIMEMultipart("mixed")
            body_container = MIMEMultipart("alternative")
            if plain_body:
                body_container.attach(MIMEText(plain_body, "plain", "utf-8"))
            else:
                clean_text = re.sub(r"<[^>]+>", " ", html_body)
                clean_text = re.sub(r"\s+", " ", clean_text).strip()
                body_container.attach(MIMEText(clean_text, "plain", "utf-8"))
            body_container.attach(MIMEText(html_body, "html", "utf-8"))
            msg.attach(body_container)

            with open(attachment_path, "rb") as f:
                part = MIMEApplication(f.read(), Name=os.path.basename(attachment_path))
            part["Content-Disposition"] = f'attachment; filename="{os.path.basename(attachment_path)}"'
            msg.attach(part)
        else:
            msg = MIMEMultipart("alternative")
            if plain_body:
                msg.attach(MIMEText(plain_body, "plain", "utf-8"))
            else:
                clean_text = re.sub(r"<[^>]+>", " ", html_body)
                clean_text = re.sub(r"\s+", " ", clean_text).strip()
                msg.attach(MIMEText(clean_text, "plain", "utf-8"))
            msg.attach(MIMEText(html_body, "html", "utf-8"))

        msg["From"] = formataddr((sender_name, from_addr))
        msg["To"] = to
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = make_msgid(domain="gmail.com")
        msg["Reply-To"] = formataddr((f"{sender_name} Support", from_addr))
        msg["Auto-Submitted"] = "auto-generated"
        msg["X-Auto-Response-Suppress"] = "All"
        msg["MIME-Version"] = "1.0"

        # 1. Attempt STARTTLS on configured port (e.g. 587)
        try:
            with smtplib.SMTP(smtp_host, settings.SMTP_PORT, timeout=10) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                server.login(smtp_user, smtp_password)
                server.send_message(msg)
            logger.info("Email delivered successfully to %s (subject: %s)", to, subject)
            return True
        except (smtplib.SMTPException, OSError) as port_err:
            logger.warning(
                "SMTP via port %s failed (%s: %s). Attempting SSL port 465 fallback...",
                settings.SMTP_PORT,
                type(port_err).__name__,
                port_err,
            )
            try:
                with smtplib.SMTP_SSL(smtp_host, 465, timeout=10) as server:
                    server.login(smtp_user, smtp_password)
                    server.send_message(msg)
                logger.info("Email delivered successfully to %s via fallback SSL port 465", to)
                return True
            except Exception as ssl_err:
                logger.error(
                    "SMTP error sending email to %s: %s (Please check Google App Password in .env)",
                    to,
                    type(ssl_err).__name__,
                )
                return False
    except Exception as exc:
        logger.error("Unexpected error sending email to %s: %s", to, type(exc).__name__)
        return False


async def send_email(
    to: str,
    subject: str,
    body: str,
    plain_body: str | None = None,
    attachment_path: str | None = None,
) -> bool:
    """
    Asynchronously send an email using Gmail SMTP via asyncio.to_thread
    to prevent blocking the event loop. Supports optional file attachments (e.g. PDF reports).
    """
    return await asyncio.to_thread(_send_sync_email, to, subject, body, plain_body, attachment_path)
