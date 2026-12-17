"""Критические сбои FBS и защита журнала от секретов.

Строка сбоя всегда пишется в SQLite. Telegram — если заданы токен и чат.
Один и тот же код по одному отправлению повторно в Telegram не уходит.
"""

from __future__ import annotations

import logging

log = logging.getLogger("ozon_connect.alerts")

MASK = "***"


def redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in sorted(secrets, key=len, reverse=True):
        if len(secret) >= 4:
            text = text.replace(secret, MASK)
    return text


class RedactSecrets(logging.Filter):
    """Маскирует значения секретов в тексте записи и в traceback."""

    def __init__(self, secrets: tuple[str, ...]):
        super().__init__()
        self.secrets = tuple(secrets)

    def filter(self, record: logging.LogRecord) -> bool:
        if not self.secrets:
            return True
        record.msg = redact(record.getMessage(), self.secrets)
        record.args = None
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(record.exc_info)
            record.exc_text = redact(text, self.secrets)
            record.exc_info = None
        if record.stack_info:
            record.stack_info = redact(record.stack_info, self.secrets)
        return True


def install_redaction(secrets: tuple[str, ...]) -> None:
    # httpx на INFO печатает полный URL, а в URL Telegram лежит токен бота.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    guard = RedactSecrets(secrets)
    for handler in logging.getLogger().handlers:
        handler.addFilter(guard)


async def send_alert(store, settings, account_id: str, posting_number: str, code: str, message: str, now: str) -> None:
    fresh = store.add_alert(account_id, posting_number, code, message, now)
    if fresh is None:
        return
    token = settings.alert_telegram_token
    chat = settings.alert_telegram_chat
    if not token or not chat:
        return
    text = f"ozon-connect {code}\n{account_id} {posting_number}\n{message}"[:4000]
    text = redact(text, settings.secrets())
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text},
            )
        if response.status_code == 200:
            store.mark_alert_sent(fresh)
        else:
            log.warning("Telegram ответил %s на %s", response.status_code, code)
    except Exception as error:
        # Без traceback: в нём бывает URL запроса с токеном бота.
        log.warning("Telegram не принял %s: %s", code, type(error).__name__)
