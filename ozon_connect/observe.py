"""Фоновый опрос FBS. В МойСклад пишет только открытый кабинет: один номер или отправления с OZON_WRITE_SINCE."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime

from ozon_connect.errors import OzonError
from ozon_connect.fbs_poll import pull_account, reconcile_unfulfilled
from ozon_connect.ms_check import check_directories
from ozon_connect.store import Store, backup_file

log = logging.getLogger("ozon_connect.observe")

INTERVAL = 300
_DAYS = 7


def observe_once(settings, moment: datetime | None = None, list_poster=None, unfulfilled_poster=None, ms=None) -> str:
    moment = moment or datetime.now(UTC)
    lines: list[str] = []
    store = Store(settings.database_path)
    try:
        try:
            lines.append(check_directories(settings, store, moment, ms))
        except Exception as error:
            lines.append(f"справочник МойСклад: {getattr(error, 'code', None) or type(error).__name__}")
        if not settings.accounts:
            lines.append("кабинетов нет, Seller API не вызывался")
        for account in settings.accounts:
            lines.append(_safe(account.id, lambda account=account: pull_account(
                store, account, _DAYS, moment, list_poster,
            )))
            lines.append(_safe(account.id, lambda account=account: reconcile_unfulfilled(
                store, account, moment, unfulfilled_poster,
            )))
        if settings.external_writes_allowed:
            lines.append(_safe(settings.pilot_account, lambda: _resume_pilot(settings)))
    finally:
        store.close()
    backup = settings.database_path.with_name(settings.database_path.name + ".bak")
    try:
        backup_file(settings.database_path, backup)
        lines.append(f"копия базы: {backup.name}")
    except OzonError as error:
        lines.append(f"копия базы не записана: {error.code}")
    return "\n".join(lines) + "\n"


def observe_loop(settings, stop: threading.Event, interval: int = INTERVAL) -> None:
    while not stop.is_set():
        try:
            log.info("%s", " | ".join(line for line in observe_once(settings).splitlines() if line))
        except Exception:
            log.exception("цикл наблюдения не прошёл и будет повторён")
        if stop.wait(interval):
            return


def _resume_pilot(settings) -> str:
    from ozon_connect.fbs_apply import run_apply

    return run_apply(settings, account=settings.pilot_account).strip()


def _safe(account_id: str, action) -> str:
    try:
        return action()
    except OzonError as error:
        return f"{account_id}: ошибка {error.code}"
