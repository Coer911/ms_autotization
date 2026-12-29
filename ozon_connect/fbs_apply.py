"""Исполнитель FBS → МойСклад по схеме TopSeller.

Заказ в статусе «НОВЫЙ ОЗОН / ФБС /» резервирует количество. Проведённая отгрузка
с тем же номером создаётся, только когда Ozon уже принял отправление в доставку
(delivering или delivered). awaiting_deliver фактическую передачу не доказывает.
Статус заказа меняется только после отгрузки. Чужой документ не переписывается.

Создание документа не повторяется вслепую: перед POST в SQLite пишется намерение,
при обрыве или 5xx документ ищется по externalCode.

OZON_DRY_RUN=1 или закрытый пилот не вызывают POST и PUT.
"""

from __future__ import annotations

import asyncio
import os
import socket
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import resolve_route
from ozon_connect.fbs_plan import _lines
from ozon_connect.fbs_policy import (
    ASSEMBLED_STATE,
    CANCEL_STATE,
    DELIVERED_STATE,
    DELIVERING_STATE,
    LOSS_COMMENT,
    NEW_STATE,
    OURS,
)
from ozon_connect.store import Store

BASE = "https://api.moysklad.ru/api/remap/1.2"
MSK = ZoneInfo("Europe/Moscow")
SNAPSHOT_MAX_AGE = timedelta(minutes=15)
MAPPING_MAX_AGE = timedelta(hours=24)
LEASE = timedelta(minutes=10)
DESCRIPTION_MAX = 4096
COMMENT_MAX = DESCRIPTION_MAX - 512
DEMAND_STATUSES = frozenset({"delivering", "delivered"})
NOT_UNIQUE = 3006  # docs/moysklad-api/_errors.md: нарушено ограничение уникальности параметра


class Uncertain(Exception):
    """POST мог пройти, документа по externalCode не нашли. Следующий проход ищет снова."""


class Duplicate(Exception):
    pass


class NameTaken(Exception):
    """МойСклад не принял номер отправления: в серии этого юрлица он занят другим документом."""


class LeaseLost(Exception):
    """Аренда истекла и перешла другому исполнителю: дальше не пишем."""


def our_code(account_id: str, posting_number: str) -> str:
    return f"{OURS}-{account_id}-{posting_number}"


def kopecks(price: str) -> int:
    return int((Decimal(price) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def owner_id() -> str:
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def demand_due(status: str, outcome: str) -> bool:
    return outcome == "delivered" or status in DEMAND_STATUSES


def target_state(status: str, outcome: str) -> str:
    if outcome == "delivered" or status == "delivered":
        return DELIVERED_STATE
    if status == "delivering":
        return DELIVERING_STATE
    return NEW_STATE


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: str) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def ms_moment(value: str) -> datetime | None:
    """Время МойСклад без пояса — московское."""
    if not value:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(value, fmt).replace(tzinfo=MSK).astimezone(UTC)
        except ValueError:
            continue
    return None


def _ref(kind: str, ident: str, path: str | None = None) -> dict:
    return {"meta": {
        "href": f"{BASE}/entity/{path or kind}/{ident}",
        "type": kind,
        "mediaType": "application/json",
    }}


def _state_ref(ident: str) -> dict:
    return _ref("state", ident, "customerorder/metadata/states")


def _href_id(ref: dict | None) -> str:
    href = ((ref or {}).get("meta") or {}).get("href") or ""
    return href.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]


def taken_at(store, account_id: str, posting_number: str) -> str:
    """Самое раннее in_process_at отправления: отметка потери и снимки без даты не сдвигают."""
    row = store.conn.execute(
        """
        SELECT MIN(in_process_at) AS taken FROM fbs_status_history
        WHERE account_id = ? AND posting_number = ? AND in_process_at <> ''
        """,
        (account_id, posting_number),
    ).fetchone()
    return (row["taken"] if row else "") or ""


def _uncertain(error: Exception) -> bool:
    import httpx

    from hub.moysklad.client import MoySkladError

    if isinstance(error, httpx.TransportError):
        return True
    return isinstance(error, MoySkladError) and error.status >= 500


def name_taken(error: Exception) -> bool:
    return NOT_UNIQUE in getattr(error, "codes", ())


def need_by_id(lines: list[dict]) -> dict[str, int]:
    """Две строки Ozon на один товар МойСклад — одно требование к остатку."""
    need: dict[str, int] = defaultdict(int)
    for line in lines:
        need[line["ms_id"]] += line["quantity"]
    return dict(need)


def held_by_id(positions: list[dict], field: str) -> dict[str, float]:
    have: dict[str, float] = defaultdict(float)
    for position in positions:
        have[_href_id(position.get("assortment"))] += float(position.get(field) or 0)
    return dict(have)


def _positions(lines: list[dict], *, reserve: bool | None) -> list[dict]:
    rows = []
    for line in lines:
        row = {
            "quantity": line["quantity"],
            "price": kopecks(line["price"]),
            "assortment": _ref(line["ms_type"], line["ms_id"]),
        }
        if reserve is not None:
            row["reserve"] = line["quantity"] if reserve else 0
        rows.append(row)
    return rows


def _uuid(directory: dict, role: str, name: str) -> str:
    row = directory.get((role, name))
    if not row or row["status"] != "matched" or not row["uuid"]:
        return ""
    return row["uuid"]


async def _rows(ms, path: str, **params) -> list[dict]:
    found: list[dict] = []
    async for row in ms.iterate(path, limit=100, **params):
        found.append(row)
        if len(found) > 5:
            break
    return found


async def _positions_of(ms, entity: str, ident: str) -> list[dict]:
    """Позиции документа отдельным запросом: в самом документе это MetaArray без rows."""
    payload = await ms.get(f"entity/{entity}/{ident}/positions", limit=1000)
    rows = payload.get("rows") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise OzonError(f"позиции {entity} без rows", "MS_SHAPE")
    return rows


async def free_stock(ms, store_id: str, assortment_ids: list[str]) -> dict[str, float]:
    if not assortment_ids:
        return {}
    payload = await ms.get(
        "report/stock/bystore/current",
        stockType="freeStock",
        filter="assortmentId=" + ",".join(sorted(assortment_ids)) + f";storeId={store_id}",
    )
    if not isinstance(payload, list):
        raise OzonError("отчёт остатков не списком", "MS_SHAPE")
    found = {item: 0.0 for item in assortment_ids}
    for row in payload:
        if isinstance(row, dict) and row.get("storeId") == store_id and row.get("assortmentId") in found:
            found[row["assortmentId"]] += float(row.get("freeStock") or 0)
    return found


def _short(need: dict[str, int], free: dict[str, float], mine: dict[str, float] | None = None) -> list[str]:
    mine = mine or {}
    return sorted(ident for ident, qty in need.items() if free.get(ident, 0) + mine.get(ident, 0) < qty)


class _Run:
    def __init__(self, store, settings, account, posting, ms, now, writes, alert, owner, details=None):
        self.details = details
        self.store = store
        self.owner = owner
        self.settings = settings
        self.account = account
        self.posting = posting
        self.ms = ms
        self.now = now
        self.number = posting["posting_number"]
        self.account_id = posting["account_id"]
        self.code = our_code(self.account_id, self.number)
        if writes is None:
            writes = settings.pilot_open(self.account_id, self.number, taken_at(store, self.account_id, self.number))
        self.writes = writes
        self.alert = alert

    async def finish(self, phase: str, detail: str, **ids) -> dict:
        self.store.save_apply(self.account_id, self.number, phase, detail, self.now, **ids)
        return {"posting_number": self.number, "phase": phase, "detail": detail, **ids}

    async def warn(self, code: str, message: str) -> None:
        # Сухой прогон по всем отправлениям в Telegram не пишет: там ничего не теряется.
        if self.alert is not None and self.writes:
            await self.alert(self.store, self.settings, self.account_id, self.number, code, message, self.now)

    async def ours(self, entity: str) -> list[dict]:
        return await _rows(self.ms, f"entity/{entity}", filter=f"externalCode={self.code}")

    async def foreign(self, entity: str) -> list[dict]:
        """Документы Ozon с этим номером, созданные не нами.

        Одного номера мало: счётчик МойСклад даёт обычным заказам номера вида «отправление + 1».
        Если контрагент Ozon или контрагент документа неизвестен, документ считается чужим.
        """
        rows = await _rows(self.ms, f"entity/{entity}", filter=f"name={self.number}")
        directory = {(row["role"], row["name"]): dict(row) for row in self.store.directory(self.account_id)}
        ozon = _uuid(directory, "counterparty", self.account.route.counterparty)
        return [
            row for row in rows
            if row.get("externalCode") != self.code and (not ozon or _href_id(row.get("agent")) in ("", ozon))
        ]

    def renew(self) -> None:
        now = datetime.now(UTC)
        if not self.store.take_lease(self.account_id, self.number, self.owner, _stamp(now), _stamp(now + LEASE)):
            raise LeaseLost()

    async def put(self, path: str, body: dict) -> dict:
        self.renew()
        return await self.ms.put(path, body)

    async def create(self, entity: str, body: dict, **ids) -> dict:
        self.renew()
        self.store.save_apply(self.account_id, self.number, f"{entity}_pending", "post", self.now, **ids)
        try:
            return await self.ms.post(f"entity/{entity}", body, retry=False)
        except Exception as error:
            if name_taken(error):
                raise NameTaken(entity) from None
            if not _uncertain(error):
                raise
            found = await self.ours(entity)
            if len(found) == 1:
                return found[0]
            if len(found) > 1:
                raise Duplicate(entity) from None
            raise Uncertain(entity) from None


async def apply_posting(
    store: Store,
    settings,
    account,
    posting: dict,
    ms,
    now: str,
    *,
    writes: bool | None = None,
    alert=None,
    owner: str | None = None,
    details=None,
) -> dict:
    """Один номер под арендой. Второй исполнитель того же номера получает busy."""
    owner = owner or owner_id()
    moment = _parse(now) or datetime.now(UTC)
    number = posting["posting_number"]
    account_id = posting["account_id"]
    if not store.take_lease(account_id, number, owner, now, _stamp(moment + LEASE)):
        return {"posting_number": number, "phase": "busy", "detail": "lease"}
    run = _Run(store, settings, account, posting, ms, now, writes, alert, owner, details)
    try:
        return await _apply(run, moment)
    except LeaseLost:
        return {"posting_number": number, "phase": "busy", "detail": "lease_lost"}
    except Uncertain as error:
        await run.warn("UNCERTAIN", f"{account_id} {number}: {error} не подтверждён, повтор после поиска")
        return await run.finish("uncertain", str(error))
    except Duplicate as error:
        await run.warn("DUPLICATE", f"{account_id} {number}: несколько своих {error}")
        return await run.finish("hold", f"duplicate_{error}")
    except NameTaken as error:
        await run.warn("NAME_TAKEN", (
            f"{account_id} {number}: номер занят другим документом, {error} не создан. Включите в МойСклад "
            "«Независимая нумерация документов для юрлиц» или смените номер того документа, повтор пройдёт сам"
        ))
        return await run.finish("hold", f"name_taken_{error}")
    except Exception as error:
        await run.warn("APPLY", f"{account_id} {number}: сбой {type(error).__name__}")
        return await run.finish("failed", type(error).__name__)
    finally:
        store.drop_lease(account_id, number, owner)


def _fresh(run: _Run, moment: datetime, lines: list[dict]) -> str:
    seen = _parse(run.store.seen_at(run.posting["event_key"]) or run.posting.get("received_at") or "")
    if seen is None or moment - seen > SNAPSHOT_MAX_AGE:
        return "snapshot_stale"
    latest = run.store.latest_complete_run(run.account_id)
    finished = _parse(latest["finished_at"] or "") if latest is not None else None
    if finished is None or moment - finished > MAPPING_MAX_AGE:
        return "mapping_stale"
    for line in lines:
        verified = _parse(line.get("verified_at") or "")
        if verified is None or moment - verified > MAPPING_MAX_AGE:
            return "mapping_stale"
    return ""


async def _apply(run: _Run, moment: datetime) -> dict:
    store, number, account_id = run.store, run.number, run.account_id
    if (run.posting.get("outcome") or "") == "loss":
        return await _loss_mark(run)
    route = resolve_route(run.account.route, run.posting.get("warehouse_id") or "")
    directory = {(row["role"], row["name"]): dict(row) for row in store.directory(account_id)}
    lines, blockers = _lines(store, account_id, run.posting["event_key"], store.load_mappings(account_id))
    if blockers or not route["route_ready"]:
        reason = ",".join(blockers or ["route_not_ready"])
        await run.warn("MAPPING", f"{account_id} {number}: {reason}")
        return await run.finish("blocked", reason)
    refs = {
        "organization": _uuid(directory, "organization", route["organization"]),
        "project": _uuid(directory, "project", route["project"]),
        "store": _uuid(directory, "store", route["ms_store"]),
        "counterparty": _uuid(directory, "counterparty", run.account.route.counterparty),
        "contract": _uuid(directory, "contract", run.account.route.contract) if run.account.route.contract else "",
        "saleschannel": _uuid(directory, "saleschannel", run.account.route.sales_channel),
        "new_state": _uuid(directory, "customerorder_state", NEW_STATE),
    }
    # Договор необязателен: у юрлица «для МП» договора с Ozon в МойСклад нет.
    missing = [name for name, ident in refs.items() if not ident and (name != "contract" or run.account.route.contract)]
    if missing:
        detail = "directory:" + ",".join(missing)
        await run.warn("DIRECTORY", f"{account_id} {number}: {detail}")
        return await run.finish("blocked", detail)
    stale = _fresh(run, moment, lines)
    if stale:
        return await run.finish("blocked", stale)
    if run.ms is None:
        return await run.finish("blocked", "no_client")

    outcome = run.posting.get("outcome") or ""
    status = run.posting.get("status") or ""
    need = need_by_id(lines)

    ours = await run.ours("customerorder")
    if len(ours) > 1:
        raise Duplicate("customerorder")
    foreign = await run.foreign("customerorder")
    order = ours[0] if ours else None
    our_demands = await run.ours("demand")
    if len(our_demands) > 1:
        raise Duplicate("demand")
    demand = our_demands[0] if our_demands else None
    foreign_demands = await run.foreign("demand")
    order_id = (order or {}).get("id", "")
    demand_id = (demand or {}).get("id", "")

    if foreign or foreign_demands:
        if order is not None and demand is None and run.writes:
            await _release(run, order)
        await run.warn("TOPSELLER", f"{account_id} {number}: документ TopSeller с этим номером, свой не веду")
        return await run.finish("hold", "topseller_exists", ms_order_id=order_id, ms_demand_id=demand_id)

    if order is not None:
        order = await run.ms.get(f"entity/customerorder/{order_id}")
        mismatch = _order_mismatch(order, refs)
        if mismatch:
            await run.warn("ORDER_MISMATCH", f"{account_id} {number}: {mismatch}")
            return await run.finish("hold", f"order_mismatch:{mismatch}", ms_order_id=order_id)

    if outcome == "returned_to_warehouse":
        await run.warn("RETURN", f"{account_id} {number}: возврат на склад Ozon, документ возврата не создаю")
        return await run.finish("hold", "return", ms_order_id=order_id, ms_demand_id=demand_id)
    if outcome == "cancelled":
        if demand is not None:
            await run.warn("CANCEL_AFTER_SHIP", f"{account_id} {number}: отмена после отгрузки, списание не трогаю")
            return await run.finish("hold", "cancel_after_ship", ms_order_id=order_id, ms_demand_id=demand_id)
        if order is None:
            return await run.finish("skip", "cancel_without_order")
        cancel_id = _uuid(directory, "customerorder_state", CANCEL_STATE)
        if not cancel_id:
            await run.warn("DIRECTORY", f"{account_id} {number}: нет статуса {CANCEL_STATE}")
            return await run.finish("blocked", f"state:{CANCEL_STATE}", ms_order_id=order_id)
        positions = await _positions_of(run.ms, "customerorder", order_id)
        if _state_id(order) == cancel_id and not any(held_by_id(positions, "reserve").values()):
            return await run.finish("done", "cancelled", ms_order_id=order_id)
        if not run.writes:
            return await run.finish("blocked", "cancel_order", ms_order_id=order_id)
        await _put_positions(run, order_id, lines, reserve=False, state_id=cancel_id)
        return await run.finish("done", "cancelled", ms_order_id=order_id)

    if order is None:
        if not run.writes:
            return await run.finish("blocked", "create_order")
        short = _short(need, await free_stock(run.ms, refs["store"], list(need)))
        if short:
            await run.warn("STOCK", f"{account_id} {number}: свободного остатка мало, заказ без резерва, отгрузка уйдёт в минус")
        body = _order_body(run, lines, refs, reserve=not short)
        comment = await _comment(run)
        if comment:
            body["description"] = comment
        order = await run.create("customerorder", body)
        order_id = order["id"]
        store.save_apply(account_id, number, "order_created", "order", run.now, ms_order_id=order_id)
        if await run.foreign("customerorder"):
            await _release(run, order)
            await run.warn("TOPSELLER", f"{account_id} {number}: TopSeller создал заказ параллельно, резерв снят")
            return await run.finish("hold", "topseller_race", ms_order_id=order_id)

    positions = await _positions_of(run.ms, "customerorder", order_id)
    if demand is None and held_by_id(positions, "quantity") != {k: float(v) for k, v in need.items()}:
        if not run.writes:
            return await run.finish("blocked", "update_qty", ms_order_id=order_id)
        mine = held_by_id(positions, "reserve")
        short = _short(need, await free_stock(run.ms, refs["store"], list(need)), mine)
        await _put_positions(run, order_id, lines, reserve=not short, state_id="")
        positions = await _positions_of(run.ms, "customerorder", order_id)

    reserved = held_by_id(positions, "reserve")
    # Склад FBS один (К49), отгрузка в минус разрешена: нехватка не держит заказ, резерв ставится, когда товар появился.
    if demand is None and any(reserved.get(ident, 0) < qty for ident, qty in need.items()):
        short = _short(need, await free_stock(run.ms, refs["store"], list(need)), reserved)
        if short:
            # send_alert шлёт код один раз на отправление; повтор нужен, чтобы дослать неотправленное.
            await run.warn("STOCK", f"{account_id} {number}: свободного остатка мало, заказ без резерва, отгрузка уйдёт в минус")
        else:
            if not run.writes:
                return await run.finish("blocked", "reserve", ms_order_id=order_id)
            await _put_positions(run, order_id, lines, reserve=True, state_id="")
            positions = await _positions_of(run.ms, "customerorder", order_id)

    if not demand_due(status, outcome):
        if status != "awaiting_deliver" or _state_id(order) != refs["new_state"]:
            return await run.finish("done", "order_only", ms_order_id=order_id)
        assembled_id = _uuid(directory, "customerorder_state", ASSEMBLED_STATE)
        if not assembled_id:
            await run.warn("DIRECTORY", f"{account_id} {number}: нет статуса {ASSEMBLED_STATE}")
            return await run.finish("done", "order_only", ms_order_id=order_id)
        if not run.writes:
            return await run.finish("blocked", "set_state", ms_order_id=order_id)
        await run.put(f"entity/customerorder/{order_id}", {"state": _state_ref(assembled_id)})
        return await run.finish("done", ASSEMBLED_STATE, ms_order_id=order_id)

    if demand is not None:
        demand = await run.ms.get(f"entity/demand/{demand_id}")
        problem = await _demand_problem(run, demand, order_id, need)
        if problem:
            await run.warn("DEMAND_MISMATCH", f"{account_id} {number}: {problem}, списание не меняю")
            return await run.finish("hold", f"demand_mismatch:{problem}", ms_order_id=order_id, ms_demand_id=demand_id)
    else:
        if not run.writes:
            return await run.finish("blocked", "create_demand", ms_order_id=order_id)
        if await run.foreign("demand"):
            await run.warn("TOPSELLER", f"{account_id} {number}: TopSeller уже создал отгрузку")
            return await run.finish("hold", "topseller_race", ms_order_id=order_id)
        demand = await run.create("demand", _demand_body(run, lines, refs, order_id), ms_order_id=order_id)
        demand_id = demand["id"]
        store.save_apply(account_id, number, "demand_created", "demand", run.now,
                         ms_order_id=order_id, ms_demand_id=demand_id)

    state_name = target_state(status, outcome)
    state_id = _uuid(directory, "customerorder_state", state_name)
    if not state_id:
        await run.warn("DIRECTORY", f"{account_id} {number}: нет статуса {state_name}")
        return await run.finish("blocked", f"state:{state_name}", ms_order_id=order_id, ms_demand_id=demand_id)
    if _state_id(order) != state_id:
        if not run.writes:
            return await run.finish("blocked", "set_state", ms_order_id=order_id, ms_demand_id=demand_id)
        await run.put(f"entity/customerorder/{order_id}", {"state": _state_ref(state_id)})
    return await run.finish("done", state_name, ms_order_id=order_id, ms_demand_id=demand_id)


def _state_id(doc: dict | None) -> str:
    """Без expand=state МойСклад отдаёт статус только ссылкой, имени в нём нет."""
    href = ((((doc or {}).get("state")) or {}).get("meta") or {}).get("href") or ""
    return href.rstrip("/").rsplit("/", 1)[-1] if href else ""


def _order_mismatch(order: dict, refs: dict) -> str:
    checks = (
        ("organization", "organization"),
        ("agent", "counterparty"),
        ("project", "project"),
        ("store", "store"),
    )
    for field, role in checks:
        if _href_id(order.get(field)) != refs[role]:
            return field
    return ""


async def _demand_problem(run: _Run, demand: dict, order_id: str, need: dict[str, int]) -> str:
    if demand.get("externalCode") != run.code:
        return "foreign"
    if demand.get("applicable") is not True:
        return "not_applicable"
    if _href_id(demand.get("customerOrder")) != order_id:
        return "wrong_order"
    positions = await _positions_of(run.ms, "demand", demand["id"])
    if held_by_id(positions, "quantity") != {k: float(v) for k, v in need.items()}:
        return "quantity"
    return ""


async def _release(run: _Run, order: dict) -> None:
    """Только reserve=0 в текущих позициях заказа. Количество, цену и товар не трогаем."""
    for position in await _positions_of(run.ms, "customerorder", order["id"]):
        if float(position.get("reserve") or 0) > 0:
            await run.put(f"entity/customerorder/{order['id']}/positions/{position['id']}", {"reserve": 0})


async def _put_positions(run: _Run, order_id: str, lines: list[dict], *, reserve: bool, state_id: str) -> None:
    body: dict = {"positions": _positions(lines, reserve=reserve)}
    if state_id:
        body["state"] = _state_ref(state_id)
    await run.put(f"entity/customerorder/{order_id}", body)


async def _loss_mark(run: _Run) -> dict:
    """Отметку ставит сотрудник командой fbs-loss. Строк и маршрута в ней нет."""
    if run.ms is None:
        return await run.finish("blocked", "no_client")
    ours = await run.ours("customerorder")
    if len(ours) > 1:
        raise Duplicate("customerorder")
    demands = await run.ours("demand")
    demand_id = demands[0]["id"] if demands else ""
    order_id = ours[0]["id"] if ours else ""
    if await run.foreign("customerorder") or await run.foreign("demand"):
        if ours and not demands and run.writes:
            await _release(run, ours[0])
        await run.warn("TOPSELLER", f"{run.account_id} {run.number}: потеря, есть документ TopSeller, свой не веду")
        return await run.finish("hold", "topseller_exists", ms_order_id=order_id, ms_demand_id=demand_id)
    order = await run.ms.get(f"entity/customerorder/{order_id}") if ours else None
    return await _loss(run, order, demand_id)


async def _loss(run: _Run, order: dict | None, demand_id: str) -> dict:
    comment = LOSS_COMMENT.format(posting=run.number)
    if order is None:
        await run.warn("LOSS", f"{run.account_id} {run.number}: потеря, своего заказа нет. {comment}")
        return await run.finish("hold", "loss_no_order", ms_demand_id=demand_id)
    current = order.get("description") or ""
    if comment in current:
        return await run.finish("done", "loss_commented", ms_order_id=order["id"], ms_demand_id=demand_id)
    text = f"{current.rstrip()}\n{comment}" if current.strip() else comment
    if len(text) > DESCRIPTION_MAX:
        await run.warn("LOSS", f"{run.account_id} {run.number}: комментарий не помещается, нужен сотрудник")
        return await run.finish("hold", "loss_comment_too_long", ms_order_id=order["id"])
    if not run.writes:
        return await run.finish("blocked", "loss_comment", ms_order_id=order["id"], ms_demand_id=demand_id)
    await run.put(f"entity/customerorder/{order['id']}", {"description": text})
    await run.warn("LOSS", comment)
    return await run.finish("done", "loss_commented", ms_order_id=order["id"], ms_demand_id=demand_id)


def _common(run: _Run, refs: dict) -> dict:
    return {
        "name": run.number,
        "externalCode": run.code,
        "applicable": True,
        "organization": _ref("organization", refs["organization"]),
        "agent": _ref("counterparty", refs["counterparty"]),
        "store": _ref("store", refs["store"]),
        "project": _ref("project", refs["project"]),
        "salesChannel": _ref("saleschannel", refs["saleschannel"]),
        **({"contract": _ref("contract", refs["contract"])} if refs["contract"] else {}),
    }


def _order_body(run: _Run, lines, refs, *, reserve: bool) -> dict:
    return {
        **_common(run, refs),
        "state": _state_ref(refs["new_state"]),
        "positions": _positions(lines, reserve=reserve),
    }


async def _comment(run: _Run) -> str:
    """Комментарий как у TopSeller. Ozon недоступен — заказ создаётся без комментария, а не встаёт."""
    if run.details is None:
        return ""
    try:
        posting = await run.details(run.number)
    except Exception as exc:
        await run.warn("COMMENT", f"{run.account_id} {run.number}: комментарий не собран: {type(exc).__name__}")
        return ""
    return order_comment(run.account_id, run.number, posting or {})


def _money(value) -> str:
    try:
        return f"{Decimal(str(value)).quantize(Decimal('0.01'), ROUND_HALF_UP)}"
    except ArithmeticError:
        return ""


def order_comment(account_id: str, number: str, posting: dict) -> str:
    """Не длиннее COMMENT_MAX: остаётся место под отметку потери. Лишние товары заменяются строкой-счётчиком."""
    head = [f"ОЗОН ФБС {account_id} — отправление {number}"]
    blocks = []
    total = Decimal(0)
    for item in posting.get("products") or []:
        price = _money(item.get("price"))
        quantity = item.get("quantity")
        if price and isinstance(quantity, int):
            total += Decimal(price) * quantity
        blocks.append(_clean([
            f"{item.get('offer_id') or ''} — артикул товара",
            f"{price} — цена товара",
            f"{item.get('name') or ''} — имя товара",
            f"{quantity if quantity is not None else ''} — количество товара",
        ]))
    tail = [f"{total} — сумма заказа"] if total else []
    shipment = _parse(posting.get("shipment_date") or "")
    if shipment:
        tail.append(f"{shipment.astimezone(MSK).date().isoformat()} — дата отгрузки")
    barcodes = posting.get("barcodes") or {}
    analytics = posting.get("analytics_data") or {}
    pairs = [
        (barcodes.get("upper_barcode"), "верхний баркод наклейки"),
        (barcodes.get("lower_barcode"), "нижний баркод наклейки"),
        (analytics.get("payment_type_group_name"), "тип оплаты"),
        (analytics.get("region"), "регион доставки"),
        (analytics.get("city"), "город доставки"),
        ("юрлицо" if analytics.get("is_legal") else "", "покупатель"),
    ]
    tail += [f"{value} — {label}" for value, label in pairs if value]
    for kept in range(len(blocks), -1, -1):
        rest = [f"ещё товаров: {len(blocks) - kept}, полный список в позициях"] if kept < len(blocks) else []
        text = "\n".join(head + [line for block in blocks[:kept] for line in block] + rest + tail)
        if len(text) <= COMMENT_MAX:
            return text
    return head[0]


def _clean(lines: list[str]) -> list[str]:
    return [line for line in lines if not line.startswith(" — ")]


def _demand_body(run: _Run, lines, refs, order_id: str) -> dict:
    return {
        **_common(run, refs),
        "customerOrder": _ref("customerorder", order_id),
        "positions": _positions(lines, reserve=None),
    }


def _chosen(settings, account: str | None):
    if not settings.database_path.exists():
        raise OzonError("базы ещё нет, сначала fbs-poll и import", "NO_DATABASE")
    if account and account not in {item.id for item in settings.accounts}:
        raise OzonError(f"кабинет {account} не задан в OZON_ACCOUNTS", "BAD_ACCOUNT")
    chosen = [item for item in settings.accounts if account in (None, "", item.id)]
    if not chosen:
        raise OzonError("в OZON_ACCOUNTS нет кабинетов", "BAD_ACCOUNT")
    return chosen


async def _client(settings):
    if not settings.moysklad_token:
        return None
    from hub.moysklad.client import MoySklad

    return MoySklad(settings.moysklad_token, rps=settings.moysklad_rps)


def _details(account):
    from ozon_connect.fbs_costs import Ozon

    ozon = Ozon(account)

    async def fetch(number: str) -> dict:
        return await asyncio.to_thread(ozon.posting, number)

    return fetch


def run_apply(settings, account: str | None = None) -> str:
    return asyncio.run(_run(settings, _chosen(settings, account)))


async def _run(settings, accounts) -> str:
    from ozon_connect.alerts import send_alert

    now = _stamp(datetime.now(UTC))
    store = Store(settings.database_path)
    ms = await _client(settings)
    try:
        lines = []
        for account in accounts:
            for posting in store.postings(account.id):
                number = posting["posting_number"]
                if settings.external_writes_allowed and not settings.pilot_open(
                    account.id, number, taken_at(store, account.id, number),
                ):
                    continue
                result = await apply_posting(
                    store, settings, account, dict(posting), ms, now, alert=send_alert, details=_details(account),
                )
                lines.append(f"{result['phase']}\t{result['posting_number']}\t{result['detail']}")
        return "\n".join(lines or ["отправлений нет"]) + "\n"
    finally:
        if ms is not None:
            await ms.close()
        store.close()


def mark_loss(settings, account: str, posting_number: str) -> str:
    """Только своя SQLite. Комментарий в заказ допишет fbs-apply под пилотом."""
    from ozon_connect.fbs_events import loss_row

    chosen = _chosen(settings, account)[0]
    number = posting_number.strip()
    store = Store(settings.database_path)
    try:
        if store.posting(chosen.id, number) is None:
            raise OzonError(f"отправления {number} нет в базе кабинета {chosen.id}", "NO_POSTING")
        row = loss_row(chosen.id, number, _stamp(datetime.now(UTC)), chosen.route)
        return f"{chosen.id} {number}: потеря {store.record_fbs(row)}\n"
    finally:
        store.close()


def run_ms_audit(settings, account: str | None = None, limit: int = 40) -> str:
    return asyncio.run(_audit(settings, _chosen(settings, account), limit))


async def _audit(settings, accounts, limit: int) -> str:
    """Только GET. Печатает формы ответов и момент отгрузки TopSeller без идентификаторов."""
    ms = await _client(settings)
    if ms is None:
        raise OzonError("нет OZON_MOYSKLAD_TOKEN", "NO_TOKEN")
    store = Store(settings.database_path)
    out: list[str] = []
    try:
        for account in accounts:
            buckets: dict[str, int] = defaultdict(int)
            shape: dict[str, bool] = {}
            history = [dict(row) for row in store.fbs_history(account.id)]
            for posting in store.postings(account.id)[:max(1, limit)]:
                number = posting["posting_number"]
                orders = await _rows(ms, "entity/customerorder", filter=f"name={number}")
                demands = await _rows(ms, "entity/demand", filter=f"name={number}")
                if orders and "order" not in shape:
                    positions = await ms.get(f"entity/customerorder/{orders[0]['id']}/positions", limit=1000)
                    rows = positions.get("rows") if isinstance(positions, dict) else None
                    shape["order"] = True
                    shape["order.positions_is_metaarray"] = isinstance(orders[0].get("positions"), dict)
                    shape["order.positions.rows"] = isinstance(rows, list)
                    first = rows[0] if isinstance(rows, list) and rows else {}
                    shape["position.assortment.href"] = bool(_href_id(first.get("assortment")))
                    shape["position.quantity"] = "quantity" in first
                    shape["position.reserve"] = "reserve" in first
                    shape["order.externalCode"] = "externalCode" in orders[0]
                if demands and "demand" not in shape:
                    shape["demand"] = True
                    shape["demand.customerOrder"] = bool(_href_id(demands[0].get("customerOrder")))
                    shape["demand.applicable"] = "applicable" in demands[0]
                    shape["demand.created"] = ms_moment(demands[0].get("created") or "") is not None
                buckets[_trigger_bucket(history, number, demands)] += 1
            store_name = account.route.store
            ids = [row["uuid"] for row in store.directory(account.id) if row["role"] == "store" and row["name"] == store_name]
            if ids and ids[0]:
                report = await ms.get("report/stock/bystore/current", stockType="freeStock", filter=f"storeId={ids[0]}")
                shape["stock.report_is_list"] = isinstance(report, list)
            out.append(f"{account.id}: формы ответов МойСклад")
            out.extend(f"  {key}\t{value}" for key, value in sorted(shape.items()))
            out.append(f"{account.id}: отгрузка TopSeller относительно статусов Ozon (первое наблюдение опросом)")
            out.extend(f"  {key}\t{value}" for key, value in sorted(buckets.items()))
        return "\n".join(out) + "\n"
    finally:
        await ms.close()
        store.close()


def _trigger_bucket(history: list[dict], number: str, demands: list[dict]) -> str:
    if not demands:
        return "нет_отгрузки"
    created = ms_moment(demands[0].get("created") or "")
    if created is None:
        return "нет_даты_отгрузки"
    first: dict[str, datetime] = {}
    for row in history:
        if row["posting_number"] != number:
            continue
        seen = _parse(row["received_at"])
        if seen is not None and row["status"] and row["status"] not in first:
            first[row["status"]] = seen
    if not first:
        return "статусы_не_наблюдались"
    if "delivering" in first and created >= first["delivering"]:
        return "после_delivering"
    if "awaiting_deliver" in first and created >= first["awaiting_deliver"]:
        return "после_awaiting_deliver_до_delivering"
    if "awaiting_packaging" in first and created >= first["awaiting_packaging"]:
        return "после_awaiting_packaging"
    return "раньше_первого_наблюдения"
