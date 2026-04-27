"""SMTP email notifications.

Plain stdlib smtplib + email.message — no SES SDK dependency. Works against
any SMTP provider: Amazon SES, Gmail (with app password), Postmark,
self-hosted, Northwell relay, etc. Configure via env vars:

    SMTP_HOST       hostname (e.g. email-smtp.us-east-1.amazonaws.com)
    SMTP_PORT       port (default 587 for STARTTLS)
    SMTP_USER       SMTP username
    SMTP_PASSWORD   SMTP password
    SMTP_FROM       From address (must be authorized for SES)
    SMTP_TO         comma-separated recipient list
    SMTP_TLS_MODE   'starttls' (default), 'ssl' (port 465), or 'none'

For Amazon SES specifically, SMTP credentials are NOT the same as your
AWS access keys. Generate them at:
    https://console.aws.amazon.com/ses/home#/smtp
"""

from __future__ import annotations

import os
import smtplib
import ssl
from email.message import EmailMessage
from typing import Optional


class SMTPConfigError(RuntimeError):
    """Raised when required SMTP env vars are missing."""


def _resolve(name: str, override: Optional[str]) -> Optional[str]:
    if override is not None and override != "":
        return override
    val = os.getenv(name)
    return val if val else None


def send_email(
    subject: str,
    body_text: str,
    *,
    body_html: Optional[str] = None,
    smtp_host: Optional[str] = None,
    smtp_port: Optional[int] = None,
    smtp_user: Optional[str] = None,
    smtp_password: Optional[str] = None,
    from_addr: Optional[str] = None,
    to_addrs: Optional[list[str]] = None,
    tls_mode: Optional[str] = None,
) -> None:
    """Send an email via SMTP. Missing args fall back to env vars.

    Raises SMTPConfigError if required configuration is missing,
    or smtplib.SMTPException for transport errors.
    """
    smtp_host = _resolve("SMTP_HOST", smtp_host)
    smtp_port = smtp_port or int(os.getenv("SMTP_PORT", "587"))
    smtp_user = _resolve("SMTP_USER", smtp_user)
    smtp_password = _resolve("SMTP_PASSWORD", smtp_password)
    from_addr = _resolve("SMTP_FROM", from_addr)
    tls_mode = (tls_mode or os.getenv("SMTP_TLS_MODE") or "starttls").lower()

    if to_addrs is None:
        to_env = os.getenv("SMTP_TO", "")
        to_addrs = [a.strip() for a in to_env.split(",") if a.strip()]

    missing = [
        name for name, val in {
            "SMTP_HOST": smtp_host,
            "SMTP_USER": smtp_user,
            "SMTP_PASSWORD": smtp_password,
            "SMTP_FROM": from_addr,
            "SMTP_TO": to_addrs,
        }.items() if not val
    ]
    if missing:
        raise SMTPConfigError(f"Missing required SMTP config: {', '.join(missing)}")

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(body_text)
    if body_html:
        msg.add_alternative(body_html, subtype="html")

    if tls_mode == "ssl":
        # Implicit TLS, port 465
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL(smtp_host, smtp_port, context=context, timeout=30) as smtp:
            smtp.login(smtp_user, smtp_password)
            smtp.send_message(msg)
    elif tls_mode == "none":
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as smtp:
            smtp.login(smtp_user, smtp_password)
            smtp.send_message(msg)
    else:  # starttls (default)
        context = ssl.create_default_context()
        with smtplib.SMTP(smtp_host, smtp_port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(smtp_user, smtp_password)
            smtp.send_message(msg)
