"""Критические сбои FBS. Строка всегда пишется в SQLite. Telegram — если задан чат."""

from __future__ import annotations

import logging

log = logging.getLogger("ozon_connect.alerts")


async def send_alert(store, settings, account_id: str, posting_number: str, code: str, message: str, now: str) -> None:
    alert_id = store.add_alert(account_id, posting_number, code, message, now)
    token = settings.alert_telegram_token
    chat = settings.alert_telegram_chat
    if not token or not chat:
        return
    text = f"ozon-connect {code}\n{account_id} {posting_number}\n{message}"[:4000]
    try:
        import httpx

        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={"chat_id": chat, "text": text},
            )
        if response.status_code == 200:
            store.mark_alert_sent(alert_id)
        else:
            log.warning("Telegram ответил %s", response.status_code)
    except Exception:
        log.exception("Telegram не принял уведомление %s", code)
