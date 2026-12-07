"""Резервное чтение FBS: один явный проход POST /v4/posting/fbs/list.

Расписание и подписка Push этой командой не включаются. v3 list с 01.06.2026
отключён. Ответ v4 лежит на верхнем уровне, не в result.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import poll_row, seal
from ozon_connect.ozon_read import post_fbs_list, post_fbs_unfulfilled
from ozon_connect.store import Store

_PAGE = 100
_MAX = 20_000
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
_COUNTS = ("inserted", "duplicate", "stale", "conflict", "note")


def windows(covered_until: str | None, moment: datetime, days: int) -> list[tuple[str, str]]:
    """Окна от последней успешной границы. Дыру между ней и запросом не перескакиваем."""
    if days < 1 or days > 7:
        raise OzonError("окно наблюдения от 1 до 7 суток", "WINDOW")
    if moment.tzinfo is None:
        raise OzonError("время окна должно быть с часовым поясом", "WINDOW")
    end = moment.astimezone(UTC).replace(microsecond=0)
    start = end - timedelta(days=days)
    if covered_until:
        covered = datetime.strptime(covered_until, _STAMP).replace(tzinfo=UTC)
        start = min(start, covered - timedelta(days=1))
    if start >= end:
        return []
    chunks: list[tuple[str, str]] = []
    cursor = start
    while cursor < end:
        chunk_end = min(cursor + timedelta(days=7), end)
        chunks.append((cursor.strftime(_STAMP), chunk_end.strftime(_STAMP)))
        cursor = chunk_end
        if len(chunks) > 54:
            raise OzonError("разрыв дольше года, окно не закрываю", "GAP")
    return chunks


def parse_fbs_list(payload: object) -> tuple[list[dict], str, bool]:
    if not isinstance(payload, dict) or "postings" not in payload:
        raise OzonError("ответ /v4/posting/fbs/list должен содержать postings на верхнем уровне", "FBS")
    postings = payload["postings"]
    has_next = payload.get("has_next")
    cursor = payload.get("cursor", "")
    if not isinstance(postings, list) or not isinstance(has_next, bool) or not isinstance(cursor, str):
        raise OzonError("страница FBS не по контракту v4", "FBS")
    if any(not isinstance(item, dict) for item in postings):
        raise OzonError("элемент postings должен быть объектом", "FBS")
    return postings, cursor, has_next


def collect(post, since: str, until: str) -> list[dict]:
    def body_for(cursor: str) -> dict:
        return {
            "cursor": cursor,
            "filter": {"since": since, "to": until},
            "limit": _PAGE,
            "sort_dir": "ASC",
            "translit": False,
            "with": _with_block(),
        }

    return _collect(post, body_for)


def collect_unfulfilled(post, cutoff_from: str, cutoff_to: str) -> list[dict]:
    """Незавершённые отправления по сроку сборки. Дату создания заказа не передаём."""

    def body_for(cursor: str) -> dict:
        return {
            "cursor": cursor,
            "filter": {"cutoff_from": cutoff_from, "cutoff_to": cutoff_to},
            "limit": _PAGE,
            "sort_dir": "ASC",
            "translit": False,
            "with": _with_block(),
        }

    return _collect(post, body_for)


def ingest(store, account_id: str, postings: list[dict], order_at: str, route, message_type: str = "POLL_SNAPSHOT") -> dict[str, int]:
    counts = {name: 0 for name in _COUNTS}
    for raw in postings:
        row = seal(account_id, poll_row(account_id, raw, message_type), order_at, route)
        counts[store.record_fbs(row)] += 1
    return counts


def cutoff_windows(moment: datetime) -> list[tuple[str, str]]:
    """Два окна времени сборки. Дата создания заказа в фильтр не входит.

    Seller API принимает период не длиннее года и запрещает смешивать cutoff
    с delivering_date. Снимок от 18.10.2026, swagger docs.ozon.ru.
    """
    if moment.tzinfo is None:
        raise OzonError("время окна должно быть с часовым поясом", "WINDOW")
    end = moment.astimezone(UTC).replace(microsecond=0)
    past = end - timedelta(days=364)
    future = end + timedelta(days=30)
    return [
        (past.strftime(_STAMP), end.strftime(_STAMP)),
        (end.strftime(_STAMP), future.strftime(_STAMP)),
    ]


def _collect(post, body_for) -> list[dict]:
    cursor = ""
    seen = {""}
    found: list[dict] = []
    pages = 0
    while True:
        payload = post(body_for(cursor))
        page, new_cursor, has_next = parse_fbs_list(payload)
        pages += 1
        if pages > _MAX:
            raise OzonError(f"за окно больше {_MAX} страниц", "FBS")
        found.extend(page)
        if len(found) > _MAX:
            raise OzonError(f"за окно больше {_MAX} отправлений", "FBS")
        if not has_next:
            return found
        if not page:
            raise OzonError("Seller API отдал пустую страницу с has_next", "FBS")
        if not new_cursor or new_cursor in seen:
            raise OzonError("Seller API не сдвинул cursor", "FBS")
        seen.add(new_cursor)
        cursor = new_cursor


def _with_block() -> dict:
    return {
        "analytics_data": False,
        "barcodes": False,
        "financial_data": False,
        "legal_info": False,
    }


def run_poll(settings, account: str | None, days: int) -> str:
    chosen = [item for item in settings.accounts if account in (None, "", item.id)]
    if account and account not in {item.id for item in settings.accounts}:
        raise OzonError(f"кабинет {account} не задан в OZON_ACCOUNTS", "BAD_ACCOUNT")
    if not chosen:
        raise OzonError("в OZON_ACCOUNTS нет кабинетов", "BAD_ACCOUNT")
    moment = datetime.now(UTC)
    store = Store(settings.database_path)
    try:
        lines = [pull_account(store, item, days, moment) for item in chosen]
        return "\n".join(lines) + "\n"
    finally:
        store.close()


def pull_account(store, account, days: int, moment: datetime, poster=None) -> str:
    def post(body: dict) -> dict:
        if poster is not None:
            return poster(body)
        return post_fbs_list(account.client_id, account.api_key, body)

    totals = {name: 0 for name in _COUNTS}
    chunks = windows(store.watermark(account.id), moment, days)
    for since, until in chunks:
        run_id = store.begin_poll(account.id, since, until, until)
        try:
            found = collect(post, since, until)
            counts = ingest(store, account.id, found, until, account.route)
        except Exception as error:
            code = error.code if isinstance(error, OzonError) else "FETCH"
            store.fail_poll(run_id, until, code)
            raise
        store.complete_poll(run_id, len(found), until, until)
        for name in totals:
            totals[name] += counts[name]
    route = "маршрут задан" if account.route.ready else "маршрут неполный, в МойСклад не пишем"
    return (
        f"{account.id}: окон {len(chunks)}, новых {totals['inserted']}, "
        f"повторов {totals['duplicate']}, устаревших {totals['stale']}, "
        f"конфликтов {totals['conflict']}, {route}"
    )


def reconcile_unfulfilled(store, account, moment: datetime, poster=None) -> str:
    """Все незавершённые, которые Seller API отдаёт по сроку сборки.

    Водяной знак опроса по дате создания не двигается: это отдельная сверка.
    Срок сборки старше 364 суток в эти окна не попадает, метод длиннее года не принимает.
    """

    def post(body: dict) -> dict:
        if poster is not None:
            return poster(body)
        return post_fbs_unfulfilled(account.client_id, account.api_key, body)

    totals = {name: 0 for name in _COUNTS}
    spans = cutoff_windows(moment)
    observed = moment.astimezone(UTC).replace(microsecond=0).strftime(_STAMP)
    for start, end in spans:
        found = collect_unfulfilled(post, start, end)
        counts = ingest(store, account.id, found, observed, account.route, "UNFULFILLED")
        for name in totals:
            totals[name] += counts[name]
    return (
        f"{account.id}: сверка незавершённых, окон {len(spans)}, "
        f"новых {totals['inserted']}, повторов {totals['duplicate']}, "
        f"устаревших {totals['stale']}, конфликтов {totals['conflict']}"
    )
