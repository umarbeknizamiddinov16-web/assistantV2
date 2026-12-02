import smtplib
import ssl
from email.message import EmailMessage

from app.config import settings


class EmailDeliveryError(Exception):
    """Email could not be sent through the configured Gmail account."""


def send_email(to: str, subject: str, body: str) -> None:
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
