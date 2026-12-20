"""Расходы Ozon по отправлению FBS: доп. поля заказа и накладные расходы отгрузки.

Сначала расчётная комиссия из financial_data отправления, после начисления Ozon — фактические
суммы из /v1/finance/accrual/postings и эквайринг из /v1/finance/accrual/by-day.
"""

from __future__ import annotations

import asyncio
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from ozon_connect.errors import OzonError
from ozon_connect.store import Store

FIELDS = (
    ("commission", "Комиссия Ozon"),
    ("logistics", "Логистика Ozon"),
    ("acquiring", "Эквайринг Ozon"),
    ("other", "Прочие расходы Ozon"),
)
COMMISSION_TYPE = 69
ACQUIRING_TYPE = 1
LOGISTICS = re.compile(r"logistic|lastmile|delivery|drop-?off|courier|pick-?up|return|flow|transit|shipment", re.I)
WATCH = timedelta(days=45)
SETTLED_DAYS = 2
BATCH = 200
MSK = ZoneInfo("Europe/Moscow")
ZERO = Decimal("0")


def _amount(value) -> Decimal:
    if isinstance(value, dict):
        value = value.get("amount")
    try:
        return Decimal(str(value if value not in (None, "") else 0))
    except ArithmeticError:
        return ZERO


def empty() -> dict[str, Decimal]:
    return {key: ZERO for key, _ in FIELDS}


def bucket(type_id, names: dict[int, str]) -> str:
    if type_id == COMMISSION_TYPE:
        return "commission"
    if type_id == ACQUIRING_TYPE:
        return "acquiring"
    return "logistics" if LOGISTICS.search(names.get(type_id, "")) else "other"


def actual(accruals: list[dict], names: dict[int, str], acquiring: list[str]) -> dict[str, Decimal]:
    """Расход положительный: Ozon отдаёт удержания со знаком минус."""
    costs = empty()
    for item in accruals:
        costs[bucket(item.get("type_id"), names)] -= _amount(item.get("accrued"))
    if costs["acquiring"] == ZERO:
        costs["acquiring"] = -sum((_amount(value) for value in acquiring), ZERO)
    return costs


def estimate(posting: dict) -> dict[str, Decimal] | None:
    products = ((posting.get("financial_data") or {}).get("products")) or []
    commission = -sum((_amount(item.get("commission_amount")) for item in products), ZERO)
    if commission == ZERO:
        return None
    costs = empty()
    costs["commission"] = commission
    return costs


def acquiring_rows(payload: dict) -> list[tuple[str, str, str]]:
    """Одна строка на начисление: несколько товаров внутри складываются, ключ в базе — accrual_id."""
    rows = []
    for item in payload.get("accruals") or []:
        if item.get("accrued_category") != "ITEM":
            continue
        parts = [
            _amount(part.get("accrued"))
            for fee in ((item.get("item_fees") or {}).get("fees")) or []
            for part in fee.get("fees") or []
            if part.get("type_id") == ACQUIRING_TYPE
        ]
        if parts:
            rows.append((str(item.get("accrual_id")), str(item.get("unit_number") or ""), str(sum(parts))))
    return rows


def overhead_kopecks(costs: dict[str, Decimal]) -> int:
    return max(0, int((sum(costs.values(), ZERO) * 100).quantize(Decimal("1"))))


def _same(row, source: str, costs: dict[str, Decimal]) -> bool:
    return row is not None and row["source"] == source and all(
        Decimal(row[key]) == costs[key] for key, _ in FIELDS
    )


def _msk_day(moment: datetime) -> date:
    return moment.astimezone(MSK).date()


class Ozon:
    """Обёртка над синхронными запросами Seller API, чтобы в тестах подменять одним объектом."""

    def __init__(self, account):
        from ozon_connect import ozon_read

        self._read = ozon_read
        self._account = account

    def posting(self, number: str) -> dict:
        return (self._read.post_fbs_get(self._account.client_id, self._account.api_key, number) or {}).get("result") or {}

    def accruals(self, numbers: list[str]) -> dict[str, list[dict]]:
        payload = self._read.post_accruals(self._account.client_id, self._account.api_key, numbers) or {}
        return {row.get("posting_number"): row.get("accruals") or [] for row in payload.get("posting_accruals") or []}

    def by_day(self, day: str) -> list[tuple[str, str, str]]:
        rows, last_id = [], ""
        for _ in range(200):
            payload = self._read.post_accruals_by_day(self._account.client_id, self._account.api_key, day, last_id) or {}
            rows.extend(acquiring_rows(payload))
            last_id = payload.get("last_id") or ""
            if not last_id:
                return rows
        raise OzonError(f"by-day {day}: слишком много страниц", "ACCRUAL_PAGES")

    def types(self) -> dict[int, str]:
        payload = self._read.post_accrual_types(self._account.client_id, self._account.api_key) or {}
        return {item.get("id"): str(item.get("name") or "") for item in payload.get("accrual_types") or []}


async def field_meta(ms) -> dict[str, dict]:
    payload = await ms.get("entity/customerorder/metadata/attributes")
    rows = payload.get("rows") if isinstance(payload, dict) else payload
    return {row.get("name"): row.get("meta") for row in rows or [] if isinstance(row, dict)}


async def ensure_fields(ms) -> list[str]:
    """Создаёт недостающие поля заказа. Нужны права администратора МойСклад."""
    have = await field_meta(ms)
    missing = [name for _, name in FIELDS if name not in have]
    if missing:
        await ms.post(
            "entity/customerorder/metadata/attributes",
            [{"name": name, "type": "double", "required": False, "description": "ozon-connect: расход Ozon по отправлению FBS"}
             for name in missing],
        )
    return missing


def _candidates(store: Store, settings, account, moment: datetime) -> list[tuple[dict, object]]:
    from ozon_connect.fbs_apply import _parse, taken_at

    found = []
    for posting in store.postings(account.id):
        number = posting["posting_number"]
        row = store.apply_row(account.id, number)
        if row is None or not row["ms_demand_id"] or not row["ms_order_id"]:
            continue
        taken = taken_at(store, account.id, number)
        when = _parse(taken)
        if when is None or moment - when > WATCH:
            continue
        if not settings.pilot_open(account.id, number, taken):
            continue
        found.append((dict(posting), row))
    return found


async def _sync_days(store: Store, account, ozon: Ozon, first: date, moment: datetime) -> None:
    """Закрытые дни читаются один раз, последние SETTLED_DAYS — каждый проход: начисления дописываются."""
    today = _msk_day(moment)
    day = first
    while day < today:
        text = day.isoformat()
        if not store.day_fetched(account.id, text):
            rows = await asyncio.to_thread(ozon.by_day, text)
            store.save_acquiring(account.id, rows, text, (today - day).days >= SETTLED_DAYS, moment.isoformat())
        day += timedelta(days=1)


async def costs_once(store: Store, settings, account, ms, moment: datetime, ozon: Ozon | None = None) -> list[str]:
    from ozon_connect.fbs_apply import _parse, taken_at

    candidates = _candidates(store, settings, account, moment)
    if not candidates:
        return []
    meta = await field_meta(ms)
    missing = [name for _, name in FIELDS if name not in meta]
    if missing:
        return [f"{account.id}: нет доп. полей заказа {', '.join(missing)}, расходы не записаны"]
    ozon = ozon or Ozon(account)
    first = min(_msk_day(_parse(taken_at(store, account.id, p["posting_number"]))) for p, _ in candidates)
    await _sync_days(store, account, ozon, first, moment)
    names = await asyncio.to_thread(ozon.types)
    numbers = [posting["posting_number"] for posting, _ in candidates]
    accruals: dict[str, list[dict]] = {}
    for start in range(0, len(numbers), BATCH):
        accruals.update(await asyncio.to_thread(ozon.accruals, numbers[start:start + BATCH]))
    lines = []
    for posting, row in candidates:
        number = posting["posting_number"]
        if accruals.get(number):
            units = (number, number.rsplit("-", 1)[0])
            source, costs = "actual", actual(accruals[number], names, store.acquiring_for(account.id, units))
        else:
            previous = store.costs_row(account.id, number)
            if previous is not None and previous["source"] == "actual":
                continue
            costs = estimate(await asyncio.to_thread(ozon.posting, number))
            source = "estimate"
            if costs is None:
                continue
        if _same(store.costs_row(account.id, number), source, costs):
            continue
        attributes = [{"meta": meta[name], "value": float(costs[key])} for key, name in FIELDS]
        await ms.put(f"entity/customerorder/{row['ms_order_id']}", {"attributes": attributes})
        await ms.put(f"entity/demand/{row['ms_demand_id']}",
                     {"overhead": {"sum": overhead_kopecks(costs), "distribution": "price"}})
        store.save_costs(account.id, number, source, costs, moment.isoformat())
        lines.append(f"{account.id} {number}: расходы {source} {sum(costs.values(), ZERO)}")
    return lines


def run_costs(settings, account: str | None = None, moment: datetime | None = None) -> str:
    from ozon_connect.fbs_apply import _chosen, _client

    async def go() -> list[str]:
        store = Store(settings.database_path)
        ms = await _client(settings)
        try:
            if ms is None:
                return ["нет токена МойСклад"]
            lines = []
            for chosen in _chosen(settings, account):
                lines.extend(await costs_once(store, settings, chosen, ms, moment or datetime.now(UTC)))
            return lines
        finally:
            if ms is not None:
                await ms.close()
            store.close()

    return "\n".join(asyncio.run(go()) or ["расходы без изменений"]) + "\n"


def run_ensure_fields(settings) -> str:
    from ozon_connect.fbs_apply import _client

    if not settings.external_writes_allowed:
        raise OzonError("запись в МойСклад закрыта", "WRITES_BLOCKED")

    async def go() -> list[str]:
        ms = await _client(settings)
        if ms is None:
            raise OzonError("OZON_MOYSKLAD_TOKEN пуст", "MOYSKLAD_TOKEN")
        try:
            return await ensure_fields(ms)
        finally:
            await ms.close()

    created = asyncio.run(go())
    return ("созданы поля: " + ", ".join(created) if created else "все поля уже есть") + "\n"
