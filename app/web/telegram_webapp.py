import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl


class TelegramWebAppAuthError(ValueError):
    """Telegram Mini App initialization data is invalid or expired."""


def validate_init_data(
    init_data: str,
    bot_token: str,
    *,
    now: int | None = None,
    max_age_seconds: int = 86400,
) -> dict:
    if not bot_token or not init_data or len(init_data) > 8192:
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True, strict_parsing=True, max_num_fields=20)
    except ValueError as exc:
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.") from exc

    if len({key for key, _ in pairs}) != len(pairs):
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")
    fields = dict(pairs)
    received_hash = fields.pop("hash", "")
    if len(received_hash) != 64:
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")

    data_check_string = "\n".join(f"{key}={value}" for key, value in sorted(fields.items()))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(received_hash, expected_hash):
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")

    current_time = int(time.time()) if now is None else now
    try:
        auth_date = int(fields["auth_date"])
        user = json.loads(fields["user"])
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.") from exc
    if auth_date > current_time + 60 or current_time - auth_date > max_age_seconds:
        raise TelegramWebAppAuthError("Expired Telegram Mini App data.")
    if not isinstance(user, dict) or type(user.get("id")) is not int or user["id"] <= 0:
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")
    if user.get("is_bot") not in (None, False):
        raise TelegramWebAppAuthError("Invalid Telegram Mini App data.")
    return user
