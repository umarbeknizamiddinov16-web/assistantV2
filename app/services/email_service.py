import smtplib
import ssl
from email.message import EmailMessage

import httpx

from app.config import settings


class EmailDeliveryError(Exception):
    """Email could not be sent through the configured mail provider."""


def is_email_configured() -> bool:
    if settings.brevo_api_key.strip() and settings.gmail_address.strip():
        return True
    if settings.resend_api_key.strip() and (settings.resend_from.strip() or settings.gmail_address.strip()):
        return True
    if settings.email_webhook_url.strip():
        return True
    return bool(settings.gmail_address.strip() and settings.gmail_app_password.strip())


def _send_via_brevo(to: str, subject: str, body: str) -> None:
    payload = {
        "sender": {
            "name": settings.gmail_sender_name.strip() or "SmartAI Assistent",
            "email": settings.gmail_address.strip(),
        },
        "to": [{"email": to}],
        "subject": subject,
        "textContent": body,
    }
    try:
        resp = httpx.post(
            "https://api.brevo.com/v3/smtp/email",
            headers={
                "api-key": settings.brevo_api_key.strip(),
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
            json=payload,
            timeout=15.0,
        )
        if resp.status_code >= 400:
            raise EmailDeliveryError(f"Brevo API error {resp.status_code}: {resp.text[:200]}")
    except httpx.HTTPError as exc:
        raise EmailDeliveryError("Не удалось отправить письмо через Brevo.") from exc


def _send_via_resend(to: str, subject: str, body: str) -> None:
    sender_email = settings.resend_from.strip() or settings.gmail_address.strip()
    sender_name = settings.gmail_sender_name.strip() or "SmartAI Assistent"
    from_header = sender_email if "<" in sender_email else f"{sender_name} <{sender_email}>"
    try:
        resp = httpx.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {settings.resend_api_key.strip()}",
                "Content-Type": "application/json",
            },
            json={
                "from": from_header,
                "to": [to],
                "subject": subject,
                "text": body,
            },
            timeout=15.0,
        )
        if resp.status_code >= 400:
            raise EmailDeliveryError(f"Resend API error {resp.status_code}: {resp.text[:200]}")
    except httpx.HTTPError as exc:
        raise EmailDeliveryError("Не удалось отправить письмо через Resend.") from exc


def _send_via_webhook(to: str, subject: str, body: str) -> None:
    payload = {
        "to": to,
        "subject": subject,
        "body": body,
        "sender_name": settings.gmail_sender_name.strip() or "SmartAI Assistent",
    }
    secret = settings.email_webhook_secret.strip()
    if secret:
        payload["secret"] = secret
    try:
        resp = httpx.post(
            settings.email_webhook_url.strip(),
            json=payload,
            follow_redirects=True,
            timeout=20.0,
        )
        if resp.status_code >= 400:
            raise EmailDeliveryError(f"Email webhook error {resp.status_code}: {resp.text[:200]}")
        content_type = resp.headers.get("content-type", "")
        if "application/json" in content_type:
            data = resp.json()
            if isinstance(data, dict) and data.get("ok") is False:
                raise EmailDeliveryError(str(data.get("error") or "Webhook rejected email"))
    except (httpx.HTTPError, ValueError) as exc:
        raise EmailDeliveryError("Не удалось отправить письмо через Email Webhook.") from exc


def send_email(to: str, subject: str, body: str) -> None:
    if settings.brevo_api_key.strip():
        if not settings.gmail_address.strip():
            raise EmailDeliveryError("Укажите GMAIL_ADDRESS для отправки через Brevo.")
        _send_via_brevo(to, subject, body)
        return

    if settings.resend_api_key.strip():
        if not (settings.resend_from.strip() or settings.gmail_address.strip()):
            raise EmailDeliveryError("Укажите RESEND_FROM или GMAIL_ADDRESS для отправки через Resend.")
        _send_via_resend(to, subject, body)
        return

    if settings.email_webhook_url.strip():
        _send_via_webhook(to, subject, body)
        return

    if not settings.gmail_address.strip() or not settings.gmail_app_password.strip():
        raise EmailDeliveryError("Настройте GMAIL_ADDRESS и GMAIL_APP_PASSWORD для отправки писем.")

    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = f"{settings.gmail_sender_name} <{settings.gmail_address}>"
    message["To"] = to
    message.set_content(body)
    try:
        context = ssl.create_default_context()
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=context, timeout=15) as smtp:
            smtp.login(settings.gmail_address.strip(), settings.gmail_app_password.replace(" ", ""))
            smtp.send_message(message)
    except (OSError, smtplib.SMTPException) as exc:
        raise EmailDeliveryError("Не удалось отправить письмо через Gmail.") from exc
