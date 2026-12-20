"""Фоновый опрос FBS. В МойСклад пишет только открытый кабинет: один номер или отправления с OZON_WRITE_SINCE."""

from __future__ import annotations

import logging
import threading
from datetime import UTC, datetime, timedelta

from ozon_connect.errors import OzonError
from ozon_connect.fbs_poll import pull_account, reconcile_unfulfilled
from ozon_connect.ms_check import check_directories
from ozon_connect.store import Store, backup_file

log = logging.getLogger("ozon_connect.observe")

INTERVAL = 300
_DAYS = 7
MAPPING_REFRESH = timedelta(hours=12)
MAPPING_RETRY = timedelta(minutes=30)
MAPPING_RUNNING = timedelta(hours=2)
COSTS_EVERY = timedelta(hours=1)
_costs_at: datetime | None = None


def observe_once(
    settings, moment: datetime | None = None, list_poster=None, unfulfilled_poster=None, ms=None, fbo_poster=None,
) -> str:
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
        for account in settings.accounts if settings.fbs_enabled else ():
            lines.append(_safe(account.id, lambda account=account: pull_account(
                store, account, _DAYS, moment, list_poster,
            )))
            lines.append(_safe(account.id, lambda account=account: reconcile_unfulfilled(
                store, account, moment, unfulfilled_poster,
            )))
        if settings.external_writes_allowed:
            refreshed = _refresh_mapping(settings, store, moment)
            if refreshed:
                lines.append(refreshed)
            lines.append(_safe(settings.pilot_account, lambda: _resume_pilot(settings)))
            costs = _costs(settings, moment)
            if costs:
                lines.append(costs)
        if settings.fbo_enabled:
            from ozon_connect.fbo import fbo_accounts, fbo_once

            if settings.fbo_writes_allowed:
                for item in fbo_accounts(settings):
                    if settings.external_writes_allowed and item.id == settings.pilot_account:
                        continue
                    refreshed = _refresh_mapping(settings, store, moment, account=item.id)
                    if refreshed:
                        lines.append(refreshed)

            try:
                lines.extend(fbo_once(settings, store, moment, fbo_poster, ms))
            except Exception as error:
                lines.append(f"FBO: сбой {getattr(error, 'code', None) or type(error).__name__}")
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


def _refresh_mapping(settings, store, moment: datetime, execute=None, account: str = "") -> str:
    """Исполнитель не пишет по карте старше суток, поэтому кабинет с открытой записью
    перечитывает её раз в 12 часов; после неудачи повтор не чаще раза в 30 минут."""
    account = account or settings.pilot_account
    latest = store.latest_run(account)
    if latest is not None:
        if latest["status"] == "complete":
            finished = _moment(latest["finished_at"])
            if finished is not None and moment - finished < MAPPING_REFRESH:
                return ""
        else:
            started = _moment(latest["started_at"])
            # Незакрытый запуск может ещё идти (ручной import): два publish подряд перепутают порядок карты.
            pause = MAPPING_RETRY if latest["finished_at"] else MAPPING_RUNNING
            if started is not None and moment - started < pause:
                return ""
    if execute is None:
        from ozon_connect.importer import execute
    try:
        _, code = execute(settings, account=account)
    except Exception as error:
        return f"{account}: карта не обновлена {getattr(error, 'code', None) or type(error).__name__}"
    return f"{account}: карта обновлена" if code == 0 else f"{account}: карта не обновлена"


def _moment(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value or "").replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _costs(settings, moment: datetime, run=None) -> str:
    """Расходы Ozon раз в час: начисления меняются медленно, лишние запросы к Ozon не нужны."""
    global _costs_at
    if _costs_at is not None and moment - _costs_at < COSTS_EVERY:
        return ""
    _costs_at = moment
    if run is None:
        from ozon_connect.fbs_costs import run_costs as run
    try:
        return run(settings, account=settings.pilot_account, moment=moment).strip()
    except Exception as error:
        return f"{settings.pilot_account}: расходы не записаны {getattr(error, 'code', None) or type(error).__name__}"


def _resume_pilot(settings) -> str:
    from ozon_connect.fbs_apply import run_apply

    return run_apply(settings, account=settings.pilot_account).strip()


def _safe(account_id: str, action) -> str:
    try:
        return action()
    except OzonError as error:
        return f"{account_id}: ошибка {error.code}"
