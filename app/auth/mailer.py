"""Outgoing mail for set-password and reset-password links.

SMTP settings come from config (SMTP_HOST, ...). With SMTP_HOST unset (dev),
nothing is sent: the link is logged on the server and `send()` returns False,
so admin-triggered flows can hand the link back to the admin instead.
"""
from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from urllib.parse import urlencode

from app.core.config import (
    FRONTEND_BASE_URL, SMTP_FROM, SMTP_HOST, SMTP_PASSWORD, SMTP_PORT, SMTP_SECURITY, SMTP_USER,
)

logger = logging.getLogger("rpm.auth.mail")

SMTP_CONFIGURED = bool(SMTP_HOST and SMTP_FROM)


def link(path: str, token: str) -> str:
    return f"{FRONTEND_BASE_URL}{path}?{urlencode({'token': token})}"


def send(to: str, subject: str, text: str) -> bool:
    """True when the message was handed to the SMTP server."""
    if not SMTP_CONFIGURED:
        return False
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = SMTP_FROM, to, subject
    msg.set_content(text)
    try:
        if SMTP_SECURITY == "ssl":
            server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, timeout=15, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15)
        with server:
            if SMTP_SECURITY == "starttls":
                server.starttls(context=ssl.create_default_context())
            if SMTP_USER:
                server.login(SMTP_USER, SMTP_PASSWORD)
            server.send_message(msg)
        return True
    except (smtplib.SMTPException, OSError) as e:
        logger.error("mail to one recipient failed: %s", e)
        return False


def _deliver(to: str, subject: str, text: str, url: str, what: str) -> bool:
    sent = send(to, subject, text)
    if not sent:
        # Dev fallback / delivery failure: the link is recoverable from the server log.
        logger.warning("%s link NOT emailed (%s). Link: %s", what,
                       "SMTP not configured" if not SMTP_CONFIGURED else "send failed", url)
    return sent


def send_set_password(to: str, name: str | None, url: str, ttl_hours: int) -> bool:
    text = (f"Hello {name or ''},\n\nAn account was created for you on the QuickMoney Analytics "
            f"dashboard.\nSet your password here (the link works once and expires in {ttl_hours} "
            f"hours):\n\n{url}\n\nIf you were not expecting this, ignore this email.\n")
    return _deliver(to, "Set your QuickMoney Analytics password", text, url, "set-password")


def send_reset_password(to: str, name: str | None, url: str, ttl_minutes: int) -> bool:
    text = (f"Hello {name or ''},\n\nA password reset was requested for your QuickMoney Analytics "
            f"account.\nChoose a new password here (the link works once and expires in "
            f"{ttl_minutes} minutes):\n\n{url}\n\nIf you did not ask for this, ignore this email; "
            f"your password is unchanged.\n")
    return _deliver(to, "Reset your QuickMoney Analytics password", text, url, "reset-password")
