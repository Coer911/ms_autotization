"""FBO → МойСклад: заказ покупателя на отправление, отгрузка когда Ozon уже везёт.

Товар FBO лежит на складе Ozon, сборки на нашем складе нет. Статусы — отдельные
имена справочника, не статусы FBS:
- awaiting_packaging → «Ожидает сборки  озон / фбо/» с резервом;
- awaiting_deliver → «Готов к отгрузке / ФБО /», отгрузки ещё нет;
- delivering → проведённая отгрузка и «Доставляется озон ФБО»;
- delivered → «ДОСТАВЛЕН / ОЗОН»;
- отмена до отгрузки снимает резерв и ставит «ОТМЕНЕН / ФБО»;
- возврат на склад ставит «ВОЗВРАТ / ФБО» и остаётся в hold.

«ПОТЕРЯЛИ / ФБО /», «ВОЗВРАЩЕН НА ПВЗ / ФБО» и «ВЫПОЛНЕН /FBO» ставит сотрудник:
у отправления Ozon нет надёжного сигнала потери, возврата на ПВЗ и выплаты.
Если заказ уже в одном из этих статусов, автоматика его не двигает.

Имена статусов задаются окружением. Чужой документ с тем же номером и контрагентом
Ozon не трогаем и второй не создаём. Свой документ узнаётся по externalCode
ozon-fbo-<кабинет>-<номер>. После обрыва POST документ ищется по нему.

Запись только при OZON_FBO_ENABLED=1, OZON_DRY_RUN=0 и для отправлений с OZON_FBO_SINCE.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import UTC, datetime, timedelta

from ozon_connect.alerts import send_alert
from ozon_connect.errors import OzonError
from ozon_connect.fbs_apply import (
    LEASE,
    MAPPING_MAX_AGE,
    SNAPSHOT_MAX_AGE,
    LeaseLost,
    _client,
    _href_id,
    _parse,
    _positions_of,
    _ref,
    _rows,
    _stamp,
    _state_id,
    _uncertain,
    free_stock,
    held_by_id,
    kopecks,
    name_taken,
    need_by_id,
    owner_id,
)
from ozon_connect.fbs_events import _poll_lines, _text
from ozon_connect.fbs_poll import _collect
from ozon_connect.ozon_read import post_fbo_list
from ozon_connect.store import Store

log = logging.getLogger("ozon_connect.fbo")

DAYS = 30
POSTING = re.compile(r"\d{1,20}-\d{1,10}-\d{1,5}")
OPEN = frozenset({"awaiting_packaging", "awaiting_deliver"})
SHIPPED = frozenset({"delivering", "delivered"})
CANCELLED = frozenset({"cancelled"})
DELIVERED_SUB = frozenset({"posting_delivered", "posting_received", "posting_conditionally_delivered"})
KNOWN = OPEN | SHIPPED | CANCELLED
FINAL = frozenset({"delivered", "cancelled", "cancelled_without_order"})
# В справочнике между «сборки» и «озон» два пробела. Одинарный пробел — другое имя.
DEFAULT_NEW = "Ожидает сборки  озон / фбо/"
DEFAULT_READY = "Готов к отгрузке / ФБО /"
DEFAULT_DELIVERING = "Доставляется озон ФБО"
DEFAULT_DELIVERED = "ДОСТАВЛЕН / ОЗОН"
DEFAULT_CANCEL = "ОТМЕНЕН / ФБО"
DEFAULT_RETURN = "ВОЗВРАТ / ФБО"
# Эти статусы автоматика не ставит и не снимает: их выбирает сотрудник.
STAFF_STATES = (
    "ПОТЕРЯЛИ / ФБО /",
    "ВОЗВРАЩЕН НА ПВЗ / ФБО",
    "ВЫПОЛНЕН /FBO",
)


def fbo_code(account_id: str, posting_number: str) -> str:
    return f"ozon-fbo-{account_id}-{posting_number}"


def fbo_states(settings) -> dict[str, str]:
    return {
        "new": settings.fbo_state_new or DEFAULT_NEW,
        "ready": settings.fbo_state_ready or DEFAULT_READY,
        "delivering": settings.fbo_state_delivering or DEFAULT_DELIVERING,
        "delivered": settings.fbo_state_delivered or DEFAULT_DELIVERED,
        "cancel": settings.fbo_state_cancel or DEFAULT_CANCEL,
        "return": settings.fbo_state_return or DEFAULT_RETURN,
    }


def _states_needed(outcome: str) -> tuple[str, ...]:
    """Статус этого шага. Создание заказа берёт статус текущего отправления."""
    if outcome == "packaging":
        return ("new",)
    if outcome == "ready":
        return ("ready",)
    if outcome == "delivering":
        return ("delivering",)
    if outcome == "delivered":
        return ("delivered",)
    return ()


def _open_key(outcome: str) -> str:
    return "new" if outcome == "packaging" else "ready"


def _alert_code(phase: str, detail: str) -> str:
    """Один код на причину: повтор той же фазы с другим detail снова уходит в Telegram."""
    return f"FBO_{phase.upper()}:{detail}"[:200]


def outcome_of(status: str, substatus: str) -> str:
    if status == "delivered" or substatus in DELIVERED_SUB:
        return "delivered"
    if status in CANCELLED or substatus == "posting_canceled":
        return "cancelled"
    if substatus == "posting_returned_to_warehouse":
        return "returned"
    if status == "delivering":
        return "delivering"
    if status == "awaiting_deliver":
        return "ready"
    if status == "awaiting_packaging":
        return "packaging"
    return "unknown"


def fbo_row(posting: dict) -> dict:
    """Имя покупателя, адрес и финансы в базу не попадают."""
    number = _text(posting.get("posting_number"), "posting_number")
    if not POSTING.fullmatch(number):
        raise OzonError("posting_number FBO не вида цифры-цифры-цифры", "FBO")
    substatus = posting.get("substatus") or ""
    if substatus and (not isinstance(substatus, str) or len(substatus) > 80):
        raise OzonError("substatus FBO длиннее 80", "FBO")
    return {
        "posting_number": number,
        "status": _text(posting.get("status"), "status"),
        "substatus": substatus if isinstance(substatus, str) else "",
        "in_process_at": posting.get("in_process_at") or posting.get("created_at") or "",
        "lines_json": _poll_lines(_int_quantities(posting.get("products", []))),
    }


def _int_quantities(products: object) -> object:
    """В v3 quantity — int64 строкой."""
    if not isinstance(products, list):
        return products
    fixed = []
    for item in products:
        if isinstance(item, dict) and isinstance(item.get("quantity"), str) and item["quantity"].isdigit():
            item = {**item, "quantity": int(item["quantity"])}
        fixed.append(item)
    return fixed


def collect_fbo(post, since: str, until: str) -> list[dict]:
    def body_for(cursor: str) -> dict:
        return {
            "cursor": cursor,
            "filter": {"since": since, "to": until},
            "limit": 100,
            "sort_dir": "ASC",
            "translit": False,
            "with": {"analytics_data": False, "financial_data": False, "legal_info": False},
        }

    return _collect(post, body_for)


def window_start(store: Store, account_id: str, end: datetime, since: str, days: int = DAYS) -> datetime:
    """Последние days суток, но не позже самого старого незакрытого отправления.

    Первый проход после OZON_FBO_SINCE читает всё с этой даты. Seller API длиннее года не отдаёт.
    Отправление с отгрузкой ещё не закрыто, пока Ozon не отдал delivered: иначе финальный статус не догоним.
    """
    start = end - timedelta(days=days)
    rows = store.fbo_postings(account_id)
    candidates: list[str] = []
    if since and store.fbo_since_read(account_id) != since:
        candidates.append(since)
    for row in rows:
        final = row["phase"] in {"done", "skip"} and row["detail"] in FINAL
        taken, cut = _parse(row["in_process_at"]), _parse(since)
        if not final and taken is not None and cut is not None and taken >= cut:
            candidates.append(row["in_process_at"])
    for value in candidates:
        moment = _parse(value)
        if moment is not None and moment < start:
            start = moment
    return max(start, end - timedelta(days=364))


def pull_fbo(store: Store, account, moment: datetime, poster=None, days: int = DAYS, since: str = "") -> int:
    def post(body: dict) -> dict:
        if poster is not None:
            return poster(body)
        return post_fbo_list(account.client_id, account.api_key, body)

    end = moment.astimezone(UTC).replace(microsecond=0)
    found: list[dict] = []
    cursor = window_start(store, account.id, end, since, days)
    while cursor < end:
        chunk = min(cursor + timedelta(days=7), end)
        found.extend(collect_fbo(post, _stamp(cursor), _stamp(chunk)))
        cursor = chunk
    observed = _stamp(end)
    saved = 0
    for raw in found:
        try:
            row = fbo_row(raw)
        except OzonError as error:
            number = raw.get("posting_number") if isinstance(raw, dict) else None
            log.warning("FBO %s: отправление %r не прочитано: %s", account.id, str(number)[:40], error.code)
            continue
        store.save_fbo(account.id, row, observed)
        saved += 1
    if since:
        store.set_fbo_since_read(account.id, since)
    return saved


def _lines(posting: dict, mappings: dict) -> tuple[list[dict], list[str]]:
    try:
        raw = json.loads(posting["lines_json"] or "[]")
    except json.JSONDecodeError:
        return [], ["lines_broken"]
    if not raw:
        return [], ["lines_empty"]
    lines: list[dict] = []
    blockers: list[str] = []
    for item in raw:
        offer = item.get("offer_id") or ""
        link = mappings.get(offer) if offer else None
        if link is None or link.status != "matched" or not link.ms_id:
            blockers.append(f"unmapped:{offer or '-'}")
            continue
        if not isinstance(item.get("quantity"), int) or item["quantity"] < 1 or not item.get("price"):
            blockers.append(f"bad_line:{offer}")
            continue
        lines.append({**item, "ms_id": link.ms_id, "ms_type": link.ms_type, "verified_at": link.last_verified_at})
    return lines, blockers


def _refs(store: Store, account) -> tuple[dict, list[str]]:
    route = account.route
    directory = {(row["role"], row["name"]): dict(row) for row in store.directory(account.id)}

    def uuid(role: str, name: str) -> str:
        row = directory.get((role, name))
        return row["uuid"] if row and row["status"] == "matched" and row["uuid"] else ""

    refs = {
        "organization": uuid("organization", route.organization),
        "project": uuid("project", route.fbo_project),
        "store": uuid("store", route.fbo_store),
        "counterparty": uuid("counterparty", route.counterparty),
        "contract": uuid("contract", route.contract) if route.contract else "",
        "saleschannel": uuid("saleschannel", route.fbo_sales_channel) if route.fbo_sales_channel else "",
    }
    optional = {"contract": route.contract, "saleschannel": route.fbo_sales_channel}
    missing = [
        name for name, ident in refs.items()
        if not ident and (name not in optional or optional[name])
    ]
    return refs, missing


def _body(code: str, number: str, refs: dict, lines: list[dict], *, reserve: bool | None, state_id: str = "") -> dict:
    body = {
        "name": number,
        "externalCode": code,
        "applicable": True,
        "organization": _ref("organization", refs["organization"]),
        "agent": _ref("counterparty", refs["counterparty"]),
        "store": _ref("store", refs["store"]),
        "project": _ref("project", refs["project"]),
    }
    if refs["contract"]:
        body["contract"] = _ref("contract", refs["contract"])
    if refs["saleschannel"]:
        body["salesChannel"] = _ref("saleschannel", refs["saleschannel"])
    if state_id:
        body["state"] = _ref("state", state_id, "customerorder/metadata/states")
    positions = []
    for line in lines:
        row = {
            "quantity": line["quantity"],
            "price": kopecks(line["price"]),
            "assortment": _ref(line["ms_type"], line["ms_id"]),
        }
        if reserve is not None:
            row["reserve"] = line["quantity"] if reserve else 0
        positions.append(row)
    body["positions"] = positions
    return body


async def _ours(ms, entity: str, code: str) -> list[dict]:
    rows = await _rows(ms, f"entity/{entity}", filter=f"externalCode={code}")
    return [row for row in rows if row.get("externalCode") == code]


async def _foreign(ms, entity: str, number: str, code: str, agent_id: str) -> list[dict]:
    """Документ Ozon с этим номером, созданный не нами.

    Одного номера мало: счётчик МойСклад даёт обычным заказам похожие номера.
    Если контрагент документа неизвестен, документ считается чужим.
    """
    if not POSTING.fullmatch(number):
        return [{"id": "bad-number"}]
    rows = await _rows(ms, f"entity/{entity}", filter=f"name={number}")
    found = []
    for row in rows:
        if row.get("name") != number or row.get("externalCode") == code:
            continue
        agent = _href_id(row.get("agent"))
        if not agent_id or not agent or agent == agent_id:
            found.append(row)
    return found


class _Leased:
    """Клиент МойСклад на одно отправление: перед каждой записью продлевает аренду или останавливает проход."""

    def __init__(self, ms, store: Store, account_id: str, key: str, owner: str):
        self._ms = ms
        self._store = store
        self._lease = (account_id, key, owner)

    def __getattr__(self, name: str):
        return getattr(self._ms, name)

    def _renew(self) -> None:
        if not self._store.renew_lease(*self._lease, _stamp(datetime.now(UTC) + LEASE)):
            raise LeaseLost()

    async def put(self, path: str, body: dict) -> dict:
        self._renew()
        return await self._ms.put(path, body)

    async def post(self, path: str, body: dict, *, retry: bool = True) -> dict:
        self._renew()
        return await self._ms.post(path, body, retry=retry)


async def _create(ms, entity: str, body: dict) -> dict:
    try:
        return await ms.post(f"entity/{entity}", body, retry=False)
    except Exception as error:
        if name_taken(error):
            raise OzonError(f"{entity}: номер занят другим документом", "NAME_TAKEN") from None
        if not _uncertain(error):
            raise
        found = await _ours(ms, entity, body["externalCode"])
        if len(found) == 1:
            return found[0]
        raise OzonError(f"{entity} не подтверждён, следующий проход найдёт или создаст", "UNCERTAIN") from None


async def _state_ids(ms, names: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    meta = await ms.metadata("customerorder")
    rows = meta.get("states") if isinstance(meta, dict) else None
    found: dict[str, str] = {}
    missing: list[str] = []
    for key, name in names.items():
        matched = [row for row in (rows or []) if isinstance(row, dict) and row.get("name") == name and row.get("id")]
        if len(matched) == 1:
            found[key] = matched[0]["id"]
        else:
            missing.append(name)
    return found, missing


async def _staff_ids(ms) -> dict[str, str]:
    """Статусы сотрудника: id → имя. Нет имени в справочнике — этот статус просто не узнаём."""
    meta = await ms.metadata("customerorder")
    rows = meta.get("states") if isinstance(meta, dict) else None
    found: dict[str, str] = {}
    for name in STAFF_STATES:
        matched = [row for row in (rows or []) if isinstance(row, dict) and row.get("name") == name and row.get("id")]
        if len(matched) == 1:
            found[matched[0]["id"]] = name
    return found


async def _release(ms, order_id: str) -> None:
    for row in await _positions_of(ms, "customerorder", order_id):
        if float(row.get("reserve") or 0) > 0:
            await ms.put(f"entity/customerorder/{order_id}/positions/{row['id']}", {"reserve": 0})


async def _unpost(ms, demand_id: str) -> None:
    """Снимаем проведение своей отгрузки: чужая с тем же номером уже списала остаток."""
    demand = await ms.get(f"entity/demand/{demand_id}")
    if demand.get("applicable") is True:
        await ms.put(f"entity/demand/{demand_id}", {"applicable": False})


async def _demand_problem(ms, demand: dict, order_id: str, code: str, need: dict[str, int]) -> str:
    if demand.get("externalCode") != code:
        return "foreign"
    if demand.get("applicable") is not True:
        return "not_applicable"
    if _href_id(demand.get("customerOrder")) != order_id:
        return "wrong_order"
    positions = await _positions_of(ms, "demand", demand["id"])
    if held_by_id(positions, "quantity") != {key: float(qty) for key, qty in need.items()}:
        return "quantity"
    return ""


def _order_mismatch(order: dict, refs: dict) -> str:
    for field, role in (("organization", "organization"), ("agent", "counterparty"),
                        ("project", "project"), ("store", "store")):
        if _href_id(order.get(field)) != refs[role]:
            return field
    return ""


async def apply_fbo(
    settings, account, posting: dict, refs: dict, lines: list[dict], ms, writes: bool,
    stale: str = "", states: dict[str, str] | None = None, staff: dict[str, str] | None = None,
) -> dict:
    number = posting["posting_number"]
    status = posting["status"]
    outcome = outcome_of(status, posting.get("substatus") or "")
    code = fbo_code(account.id, number)
    names = fbo_states(settings)
    states = states or {}
    staff = staff or {}

    def result(phase: str, detail: str, order_id: str = "", demand_id: str = "") -> dict:
        return {"posting_number": number, "phase": phase, "detail": detail,
                "ms_order_id": order_id, "ms_demand_id": demand_id}

    orders = await _ours(ms, "customerorder", code)
    demands = await _ours(ms, "demand", code)
    if len(orders) > 1 or len(demands) > 1:
        return result("hold", "duplicate")
    order = orders[0] if orders else None
    demand = demands[0] if demands else None
    order_id = (order or {}).get("id", "")
    demand_id = (demand or {}).get("id", "")
    foreign = await _foreign(ms, "customerorder", number, code, refs["counterparty"])
    foreign_demands = await _foreign(ms, "demand", number, code, refs["counterparty"])
    if foreign or foreign_demands:
        if writes:
            # Чужой заказ остаток не списывает. Снимаем проведение только если есть чужая отгрузка.
            if foreign_demands and demand is not None:
                await _unpost(ms, demand_id)
            elif demand is None and order is not None:
                await _release(ms, order_id)
        return result("hold", "foreign_exists", order_id, demand_id)

    if outcome == "unknown":
        return result("hold", f"unknown_status:{status}", order_id, demand_id)

    if order is not None:
        order = await ms.get(f"entity/customerorder/{order_id}")
        mismatch = _order_mismatch(order, refs)
        # Отмена и возврат до отгрузки снимают резерв своего заказа даже после сдвига склада.
        if mismatch and outcome not in {"cancelled", "returned"}:
            return result("hold", f"order_mismatch:{mismatch}", order_id, demand_id)
        current = _state_id(order)
        return_id = states.get("return", "")
        parked = staff.get(current, "")
        if return_id and current == return_id and outcome != "returned":
            parked = names["return"]
        # Отмена и возврат доходят до снятия резерва. Чужой статус сотрудника не затираем.
        if parked and outcome not in {"cancelled", "returned"}:
            return result("hold", f"staff_state:{parked}", order_id, demand_id)

    if outcome == "returned":
        if order is None:
            return result("hold", "returned")
        return_id = states.get("return", "")
        current = _state_id(order)
        parked = staff.get(current, "")
        if not writes:
            return result("dry_run", "returned", order_id, demand_id)
        # Снятие резерва не зависит от свежей карты артикулов и от статуса возврата.
        if demand is None:
            await _release(ms, order_id)
        if parked:
            return result("hold", "returned", order_id, demand_id)
        if not return_id:
            return result("blocked", "state:" + names["return"], order_id, demand_id)
        if current != return_id:
            await ms.put(
                f"entity/customerorder/{order_id}",
                {"state": _ref("state", return_id, "customerorder/metadata/states")},
            )
        return result("hold", "returned", order_id, demand_id)

    if outcome == "cancelled":
        if demand is not None:
            return result("hold", "cancel_after_demand", order_id, demand_id)
        if order is None:
            return result("skip", "cancelled_without_order")
        reserved = [
            row for row in await _positions_of(ms, "customerorder", order_id)
            if float(row.get("reserve") or 0) > 0
        ]
        cancel_id = states.get("cancel", "")
        return_id = states.get("return", "")
        current = _state_id(order)
        # «ВОЗВРАТ / ФБО» тоже не затираем: возврат уже отмечен, отмена его не подменяет.
        parked = bool(staff.get(current, "")) or bool(return_id and current == return_id)
        if not cancel_id and not parked:
            return result("blocked", "state:" + names["cancel"], order_id)
        already = current == cancel_id and not reserved
        if already:
            return result("done", "cancelled", order_id)
        if not writes:
            return result("dry_run", "release_reserve", order_id)
        if reserved:
            await _release(ms, order_id)
        # Статус сотрудника и возврат не затираем: резерв уже снят, отмену допишет человек.
        if parked:
            return result("hold", "cancelled", order_id)
        if _state_id(order) != cancel_id:
            await ms.put(
                f"entity/customerorder/{order_id}",
                {"state": _ref("state", cancel_id, "customerorder/metadata/states")},
            )
        return result("done", "cancelled", order_id)

    if order is None:
        create_key = _open_key(outcome) if outcome in {"packaging", "ready"} else outcome
        if create_key not in {"new", "ready", "delivering", "delivered"} or not states.get(create_key):
            missing_name = names.get(create_key, names["new"])
            return result("blocked", "state:" + missing_name)
        if not writes:
            return result("dry_run", "create_order")
        if stale:
            return result("blocked", stale)
        need = need_by_id(lines)
        free = await free_stock(ms, refs["store"], list(need))
        short = [ident for ident, qty in need.items() if free.get(ident, 0) < qty]
        order = await _create(ms, "customerorder", _body(
            code, number, refs, lines, reserve=not short, state_id=states[create_key],
        ))
        order_id = order["id"]
        if await _foreign(ms, "customerorder", number, code, refs["counterparty"]):
            await _release(ms, order_id)
            return result("hold", "foreign_race", order_id)
        order = await ms.get(f"entity/customerorder/{order_id}")

    need = need_by_id(lines)
    positions = await _positions_of(ms, "customerorder", order_id)
    if demand is None and held_by_id(positions, "quantity") != {key: float(qty) for key, qty in need.items()}:
        return result("hold", "order_quantity", order_id)

    if demand is None:
        reserved = held_by_id(positions, "reserve")
        if any(reserved.get(ident, 0) < qty for ident, qty in need.items()):
            free = await free_stock(ms, refs["store"], list(need))
            mine = reserved
            can_reserve = all(free.get(ident, 0) + mine.get(ident, 0) >= qty for ident, qty in need.items())
            if can_reserve:
                if not writes:
                    return result("dry_run", "reserve", order_id)
                if stale:
                    return result("blocked", stale, order_id)
                for line, row in _pairs(lines, positions):
                    if float(row.get("reserve") or 0) < line["quantity"]:
                        await ms.put(
                            f"entity/customerorder/{order_id}/positions/{row['id']}",
                            {"reserve": line["quantity"]},
                        )

    if outcome in {"packaging", "ready"}:
        # Отправление снова открыто, а отгрузка уже есть: статус назад не двигаем.
        if demand is not None:
            return result("hold", "open_after_demand", order_id, demand_id)
        reserved = held_by_id(await _positions_of(ms, "customerorder", order_id), "reserve")
        detail = "order" if all(reserved.get(ident, 0) >= qty for ident, qty in need.items()) else "order_no_reserve"
        open_key = _open_key(outcome)
        open_id = states.get(open_key, "")
        if not open_id:
            return result("blocked", "state:" + names[open_key], order_id)
        order = await ms.get(f"entity/customerorder/{order_id}")
        if _state_id(order) != open_id:
            if not writes:
                return result("dry_run", "set_state", order_id)
            await ms.put(
                f"entity/customerorder/{order_id}",
                {"state": _ref("state", open_id, "customerorder/metadata/states")},
            )
        return result("done", detail, order_id)

    want = "delivered" if outcome == "delivered" else "delivering"
    want_id = states.get(want, "")
    if not want_id:
        return result("blocked", "state:" + names[want], order_id, demand_id)

    if demand is not None:
        demand = await ms.get(f"entity/demand/{demand_id}")
        problem = await _demand_problem(ms, demand, order_id, code, need)
        if problem:
            return result("hold", f"demand_mismatch:{problem}", order_id, demand_id)
    elif not writes:
        return result("dry_run", "create_demand", order_id)
    elif stale:
        return result("blocked", stale, order_id)
    else:
        if await _foreign(ms, "demand", number, code, refs["counterparty"]):
            return result("hold", "foreign_race", order_id)
        body = _body(code, number, refs, lines, reserve=None)
        body["customerOrder"] = _ref("customerorder", order_id)
        demand_id = (await _create(ms, "demand", body))["id"]
        if await _foreign(ms, "demand", number, code, refs["counterparty"]):
            await _unpost(ms, demand_id)
            return result("hold", "foreign_race", order_id, demand_id)

    order = await ms.get(f"entity/customerorder/{order_id}")
    current = _state_id(order)
    delivered_id = states.get("delivered", "")
    # Доставленный заказ назад не двигаем, даже если снимок Ozon откатился.
    if delivered_id and current == delivered_id:
        return result("done", "delivered", order_id, demand_id)
    if current == want_id:
        return result("done", want, order_id, demand_id)
    if not writes:
        return result("dry_run", "set_state", order_id, demand_id)
    await ms.put(
        f"entity/customerorder/{order_id}",
        {"state": _ref("state", want_id, "customerorder/metadata/states")},
    )
    return result("done", want, order_id, demand_id)


def _pairs(lines: list[dict], positions: list[dict]) -> list[tuple[dict, dict]]:
    by_id: dict[str, list[dict]] = {}
    for row in positions:
        by_id.setdefault(_href_id(row.get("assortment")), []).append(row)
    paired = []
    for line in lines:
        bucket = by_id.get(line["ms_id"]) or []
        if not bucket:
            continue
        paired.append((line, bucket.pop(0)))
    return paired


async def apply_account(settings, store: Store, account, ms, now: str, alert=None) -> list[dict]:
    refs, missing = _refs(store, account)
    mappings = store.load_mappings(account.id)
    writes = settings.fbo_writes_allowed
    owner = owner_id()
    names = fbo_states(settings)
    states: dict[str, str] = {}
    staff: dict[str, str] = {}
    if ms is not None:
        states, _ = await _state_ids(ms, names)
        staff = await _staff_ids(ms)
    out: list[dict] = []
    for row in store.fbo_postings(account.id):
        posting = dict(row)
        number = posting["posting_number"]
        if not settings.fbo_open(posting["in_process_at"]):
            continue
        if posting["phase"] in {"done", "skip"} and posting["detail"] in FINAL:
            continue
        lines, blockers = _lines(posting, mappings)
        outcome = outcome_of(posting["status"], posting.get("substatus") or "")
        stale = ""
        if writes and outcome not in {"cancelled", "returned"}:
            stale = _snapshot_stale(posting, now) or _map_stale(store, account.id, lines, now)
        need_states = [names[key] for key in _states_needed(outcome) if key not in states] if ms is not None else []
        if missing:
            res = {"posting_number": number, "phase": "blocked", "detail": "directory:" + ",".join(missing)}
        elif need_states:
            res = {"posting_number": number, "phase": "blocked", "detail": "state:" + ",".join(need_states)}
        elif blockers and outcome not in {"cancelled", "returned"}:
            res = {"posting_number": number, "phase": "blocked", "detail": ",".join(blockers)}
        elif ms is None:
            res = {"posting_number": number, "phase": "blocked", "detail": "no_client"}
        else:
            key = "fbo:" + number
            moment = _parse(now) or datetime.now(UTC)
            if not store.take_lease(account.id, key, owner, now, _stamp(moment + LEASE)):
                out.append({"posting_number": number, "phase": "busy", "detail": "lease"})
                continue
            try:
                leased = _Leased(ms, store, account.id, key, owner)
                res = await apply_fbo(settings, account, posting, refs, lines, leased, writes, stale, states, staff)
            except LeaseLost:
                out.append({"posting_number": number, "phase": "busy", "detail": "lease_lost"})
                continue
            except Exception as error:
                code = error.code if isinstance(error, OzonError) else type(error).__name__
                phase = "hold" if code == "NAME_TAKEN" else "failed"
                res = {"posting_number": number, "phase": phase, "detail": code}
            finally:
                store.drop_lease(account.id, key, owner)
        store.save_fbo_result(account.id, number, res, now)
        if alert is not None and writes and res["phase"] in {"hold", "failed", "blocked"}:
            await alert(
                store, settings, account.id, number, _alert_code(res["phase"], res["detail"]),
                f"{account.id} {number}: {res['detail']}", now,
            )
        out.append(res)
    return out


def _snapshot_stale(posting: dict, now: str) -> str:
    seen = _parse(posting.get("observed_at") or "")
    moment = _parse(now) or datetime.now(UTC)
    if seen is None or moment - seen > SNAPSHOT_MAX_AGE:
        return "snapshot_stale"
    return ""


def _map_stale(store: Store, account_id: str, lines: list[dict], now: str) -> str:
    """Не пишем по карте артикулов старше суток: товар мог переехать на другую карточку."""
    moment = _parse(now) or datetime.now(UTC)
    latest = store.latest_complete_run(account_id)
    finished = _parse(latest["finished_at"] or "") if latest is not None else None
    if finished is None or moment - finished > MAPPING_MAX_AGE:
        return "mapping_stale"
    for line in lines:
        verified = _parse(line.get("verified_at") or "")
        if verified is None or moment - verified > MAPPING_MAX_AGE:
            return "mapping_stale"
    return ""


def fbo_accounts(settings) -> list:
    return [account for account in settings.accounts if account.route.fbo_ready]


def fbo_once(settings, store: Store, moment: datetime, poster=None, ms=None) -> list[str]:
    """Один проход: прочитать FBO из Ozon и провести в МойСклад то, что разрешено."""
    lines: list[str] = []
    now = _stamp(moment)

    async def apply(account) -> list[dict]:
        client = ms if ms is not None else await _client(settings)
        try:
            alert = send_alert if settings.fbo_writes_allowed else None
            return await apply_account(settings, store, account, client, now, alert)
        finally:
            if ms is None and client is not None:
                await client.close()

    for account in fbo_accounts(settings):
        try:
            count = pull_fbo(store, account, moment, poster, since=settings.fbo_since)
        except OzonError as error:
            lines.append(f"{account.id} FBO: чтение Ozon {error.code}")
            continue
        results = asyncio.run(apply(account))
        mode = "запись" if settings.fbo_writes_allowed else "сухой прогон"
        lines.append(f"{account.id} FBO: отправлений {count}, обработано {len(results)}, {mode}")
        lines.extend(f"  {r['phase']}\t{r['posting_number']}\t{r['detail']}" for r in results)
    if not lines:
        lines.append("FBO: нет кабинета с маршрутом FBO")
    return lines


def run_fbo(settings) -> str:
    from ozon_connect.observe import _refresh_mapping

    store = Store(settings.database_path)
    try:
        if settings.fbo_writes_allowed:
            for account in fbo_accounts(settings):
                refreshed = _refresh_mapping(settings, store, datetime.now(UTC), account=account.id)
                if refreshed:
                    print(refreshed)
        return "\n".join(fbo_once(settings, store, datetime.now(UTC))) + "\n"
    finally:
        store.close()
