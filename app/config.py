import os
import re
from ipaddress import ip_address
from typing import Literal
from urllib.parse import urlparse
from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Все секреты читаются только из переменных окружения / .env."""

    model_config = SettingsConfigDict(
        env_file=None if os.getenv("VERCEL") else ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    telegram_bot_token: str
    mongodb_url: str = Field(validation_alias=AliasChoices("DB_CONNECTION_STRING", "MONGODB_URL"))
    mongodb_db: str = "job_assistant"
    app_env: Literal["development", "production"] = "production"
    trusted_proxy_ips: str = ""

    openai_api_key: str
    openai_model: str = "gpt-6-luna"
    openai_admin_assistant_model: str = "gpt-6-luna"
    openai_fallback_model: str = ""
    openrouter_api_key: str = ""
    openrouter_model: str = "openrouter/free"
    openai_live_model: str = "gpt-live-1.1"
    openai_live_backend_model: str = "gpt-6-luna"
    openai_live_reasoning_effort: str = "medium"

    gmail_address: str = ""
    gmail_app_password: str = ""
    gmail_sender_name: str = "SmartAI Assistent"
    brevo_api_key: str = ""
    resend_api_key: str = ""
    resend_from: str = ""
    email_webhook_url: str = ""
    email_webhook_secret: str = ""
    purchase_demo_mode: bool = False
    purchase_demo_password: str = ""
    adzuna_app_id: str = ""
    adzuna_app_key: str = ""
    jooble_api_key: str = ""
    rapidapi_key: str = ""
    serpapi_api_key: str = ""
    adzuna_country: str = "us"

    webhook_base_url: str = ""
    webhook_secret: str = ""
    telegram_web_app_url: str = ""

    max_vacancies_per_search: int = 5
    min_match_score: int = 40
    ai_concurrency: int = 3
    web_enabled: bool = True
    web_searches_per_hour: int = 10
    log_level: str = "INFO"
    admin_emails: str = ""
    admin_account_ids: str = ""

    @field_validator(
        "mongodb_url", "telegram_bot_token", "openai_api_key", "openrouter_api_key",
        "rapidapi_key", "serpapi_api_key", "jooble_api_key", "adzuna_app_id", "adzuna_app_key",
        "brevo_api_key", "resend_api_key", "email_webhook_secret",
        mode="before"
    )
    @classmethod
    def clean_secrets(cls, v: str) -> str:
        if isinstance(v, str):
            v = v.strip().strip('"').strip("'")
            if "=" in v and v.split("=", 1)[0].isupper():
                v = v.split("=", 1)[1].strip().strip('"').strip("'")
        return v

    @field_validator("telegram_web_app_url")
    @classmethod
    def validate_telegram_web_app_url(cls, value: str) -> str:
        value = value.strip()
        if value:
            parsed = urlparse(value)
            if parsed.scheme != "https" or not parsed.netloc:
                raise ValueError("TELEGRAM_WEB_APP_URL must be an absolute HTTPS URL.")
        return value

    @field_validator("trusted_proxy_ips")
    @classmethod
    def validate_trusted_proxy_ips(cls, value: str) -> str:
        addresses = [address.strip() for address in value.split(",") if address.strip()]
        for address in addresses:
            try:
                ip_address(address)
            except ValueError as exc:
                raise ValueError("TRUSTED_PROXY_IPS must contain comma-separated IP addresses.") from exc
        return ",".join(str(ip_address(address)) for address in addresses)

    @field_validator("admin_account_ids")
    @classmethod
    def validate_admin_account_ids(cls, value: str) -> str:
        account_ids = [account_id.strip().lower() for account_id in value.split(",") if account_id.strip()]
        if any(not re.fullmatch(r"[0-9a-f]{24}", account_id) for account_id in account_ids):
            raise ValueError("ADMIN_ACCOUNT_IDS must contain comma-separated MongoDB ObjectIds.")
        return ",".join(dict.fromkeys(account_ids))


settings = Settings()
