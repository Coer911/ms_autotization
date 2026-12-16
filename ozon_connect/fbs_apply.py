"""Исполнитель FBS → МойСклад по схеме TopSeller.

Заказ в статусе «НОВЫЙ ОЗОН / ФБС /» резервирует количество. Отгрузка с тем же
номером проводится позже и списывает резерв. Статус заказа меняется только когда
отгрузка уже есть. Чужой документ с этим номером не переписывается.

OZON_DRY_RUN=1 или выключенный пилот не вызывают POST и PUT.
Пилот: OZON_PILOT_WRITE=1, OZON_DRY_RUN=0, один кабинет и один номер отправления.
"""

from __future__ import annotations

import asyncio
from decimal import ROUND_HALF_UP, Decimal

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import resolve_route
from ozon_connect.fbs_plan import _lines
from ozon_connect.fbs_policy import (
    CANCEL_STATE,
    DELIVERED_STATE,
    DELIVERING_STATE,
    LOSS_COMMENT,
    NEW_STATE,
    OURS,
)
from ozon_connect.store import Store

BASE = "https://api.moysklad.ru/api/remap/1.2"
_SHIPPED = {"awaiting_deliver", "delivering", "delivered"}


def our_code(account_id: str, posting_number: str) -> str:
    return f"{OURS}:{account_id}:{posting_number}"


def kopecks(price: str) -> int:
    return int((Decimal(price) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _ref(kind: str, uuid: str, path: str | None = None) -> dict:
    return {"meta": {
        "href": f"{BASE}/entity/{path or kind}/{uuid}",
        "type": kind,
        "mediaType": "application/json",
    }}


def _state_ref(uuid: str) -> dict:
    return _ref("state", uuid, "customerorder/metadata/states")


def _needs_demand(status: str, outcome: str) -> bool:
    return outcome == "delivered" or status in _SHIPPED or status == "delivered"


def _target_state(status: str, outcome: str) -> str:
    if outcome == "delivered" or status == "delivered":
        return DELIVERED_STATE
    if status in {"awaiting_deliver", "delivering"}:
        return DELIVERING_STATE
    return NEW_STATE


def _is_ours(doc: dict, account_id: str, posting_number: str) -> bool:
    return doc.get("externalCode") == our_code(account_id, posting_number)


def _href_id(ref: dict | None) -> str:
    href = ((ref or {}).get("meta") or {}).get("href") or ""
    return href.rstrip("/").rsplit("/", 1)[-1]


async def _named(ms, entity: str, name: str) -> list[dict]:
    rows: list[dict] = []
    async for row in ms.iterate(f"entity/{entity}", limit=100, filter=f"name={name}"):
        rows.append(row)
        if len(rows) > 5:
            break
    return rows


async def _free_stock(ms, store_id: str, assortment_ids: list[str]) -> dict[str, float]:
    if not assortment_ids:
        return {}
    filt = "assortmentId=" + ",".join(assortment_ids) + f";storeId={store_id}"
    payload = await ms.get(
        "report/stock/bystore/current",
        stockType="freeStock",
        filter=filt,
    )
    rows = payload if isinstance(payload, list) else []
    found: dict[str, float] = {item: 0.0 for item in assortment_ids}
    for row in rows:
        if not isinstance(row, dict) or row.get("storeId") != store_id:
            continue
        assortment = row.get("assortmentId")
        if assortment in found:
            found[assortment] = float(row.get("freeStock") or 0)
    return found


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


class _Gate:
    def __init__(self, settings, account_id: str, posting_number: str, writes: bool | None):
        self.settings = settings
        self.account_id = account_id
        self.posting_number = posting_number
        self.writes = settings.pilot_open(account_id, posting_number) if writes is None else writes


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
) -> dict:
    """Один номер. Обрыв после заказа оставляет id в fbs_apply, повтор отгрузку не дублирует."""
    number = posting["posting_number"]
    account_id = posting["account_id"]
    gate = _Gate(settings, account_id, number, writes)
    saved = store.apply_row(account_id, number)
    route = resolve_route(account.route, posting.get("warehouse_id") or "")
    directory = {(row["role"], row["name"]): dict(row) for row in store.directory(account_id)}
    lines, blockers = _lines(store, account_id, posting["event_key"], store.load_mappings(account_id))

    async def finish(phase: str, detail: str, **ids) -> dict:
        store.save_apply(account_id, number, phase, detail, now, **ids)
        return {"posting_number": number, "phase": phase, "detail": detail, **ids}

    async def warn(code: str, message: str) -> None:
        if alert is not None:
            await alert(store, settings, account_id, number, code, message, now)

    if blockers or not route["route_ready"]:
        reason = ",".join(blockers or ["route_not_ready"])
        await warn("MAPPING", f"{account_id} {number}: {reason}")
        return await finish("blocked", reason)

    refs = {
        "organization": _uuid(directory, "organization", route["organization"]),
        "project": _uuid(directory, "project", route["project"]),
        "store": _uuid(directory, "store", route["ms_store"]),
        "counterparty": _uuid(directory, "counterparty", account.route.counterparty),
        "contract": _uuid(directory, "contract", account.route.contract),
        "saleschannel": _uuid(directory, "saleschannel", account.route.sales_channel),
        "new_state": _uuid(directory, "customerorder_state", NEW_STATE),
    }
    missing = [name for name, uuid in refs.items() if not uuid]
    if missing:
        detail = "directory:" + ",".join(missing)
        await warn("DIRECTORY", f"{account_id} {number}: {detail}")
        return await finish("blocked", detail)

    outcome = posting.get("outcome") or ""
    status = posting.get("status") or ""
    if ms is None:
        return await finish("blocked", "no_client")

    orders = await _named(ms, "customerorder", number)
    ours = [row for row in orders if _is_ours(row, account_id, number)]
    foreign = [row for row in orders if not _is_ours(row, account_id, number)]
    if foreign and not ours:
        await warn("TOPSELLER", f"{account_id} {number}: документ уже есть, новый не создаю")
        return await finish("hold", "topseller_exists")
    if len(ours) > 1:
        await warn("DUPLICATE", f"{account_id} {number}: несколько своих заказов")
        return await finish("hold", "duplicate_order")

    order = ours[0] if ours else None
    if order is None and saved and saved["ms_order_id"]:
        try:
            loaded = await ms.get(f"entity/customerorder/{saved['ms_order_id']}")
        except Exception as error:
            await warn("RESUME", f"{account_id} {number}: не прочитать заказ после обрыва")
            return await finish("failed", type(error).__name__)
        if _is_ours(loaded, account_id, number):
            order = loaded

    if outcome == "returned_to_warehouse":
        await warn("RETURN", f"{account_id} {number}: возврат на склад Ozon, документ возврата не создаю")
        return await finish("hold", "return")
    if outcome == "loss":
        await warn("LOSS", LOSS_COMMENT.format(posting=number))
        return await finish("hold", "loss")

    demands = await _named(ms, "demand", number)
    our_demands = [row for row in demands if _is_ours(row, account_id, number)]
    foreign_demands = [row for row in demands if not _is_ours(row, account_id, number)]
    if foreign_demands:
        await warn("TOPSELLER", f"{account_id} {number}: отгрузка уже есть, вторую не создаю")
        return await finish("hold", "topseller_demand", ms_order_id=(order or {}).get("id", ""))
    demand = our_demands[0] if our_demands else None

    if outcome == "cancelled":
        if demand is not None or (saved and saved["ms_demand_id"]):
            await warn("CANCEL_AFTER_SHIP", f"{account_id} {number}: отмена после отгрузки, списание не трогаю")
            return await finish("hold", "cancel_after_ship", ms_order_id=(order or {}).get("id", ""))
        if order is None:
            return await finish("skip", "cancel_without_order")
        cancel_id = _uuid(directory, "customerorder_state", CANCEL_STATE)
        if not cancel_id:
            await warn("DIRECTORY", f"{account_id} {number}: нет статуса {CANCEL_STATE}")
            return await finish("blocked", f"state:{CANCEL_STATE}", ms_order_id=order["id"])
        if not gate.writes:
            return await finish("blocked", "cancel_order", ms_order_id=order["id"])
        await _put_order(ms, order, lines, cancel_id, reserve_zero=True)
        return await finish("done", "cancelled", ms_order_id=order["id"])

    if order is None:
        if not gate.writes:
            return await finish("blocked", "create_order")
        stock = await _free_stock(ms, refs["store"], [line["ms_id"] for line in lines])
        short = [line["offer_id"] for line in lines if stock.get(line["ms_id"], 0) < line["quantity"]]
        reserve = not short
        if short:
            await warn("STOCK", f"{account_id} {number}: не хватает остатка, заказ без резерва и без отгрузки")
        try:
            order = await ms.post("entity/customerorder", _order_body(
                account_id, number, lines, refs, reserve=reserve,
            ))
        except Exception as error:
            await warn("APPLY", f"{account_id} {number}: заказ не создан")
            return await finish("failed", type(error).__name__)
        store.save_apply(account_id, number, "order_created", "order", now, ms_order_id=order["id"])
        if short:
            return await finish("hold", "stock_short", ms_order_id=order["id"])

    if demand is None and _qty_differs(order, lines) and outcome != "cancelled":
        if not gate.writes:
            return await finish("blocked", "update_qty", ms_order_id=order["id"])
        await _put_order(ms, order, lines, refs["new_state"], reserve_zero=False)
        order = await ms.get(f"entity/customerorder/{order['id']}")

    if not _needs_demand(status, outcome):
        return await finish("done", "order_only", ms_order_id=order["id"])

    if demand is None and saved and saved["ms_demand_id"]:
        try:
            demand = await ms.get(f"entity/demand/{saved['ms_demand_id']}")
        except Exception:
            demand = None
    if demand is not None and _qty_differs(order, lines):
        await warn("PARTIAL", f"{account_id} {number}: количество изменилось после отгрузки, списание не меняю")
        return await finish(
            "hold", "partial_after_ship", ms_order_id=order["id"], ms_demand_id=demand["id"],
        )

    if demand is None:
        if not gate.writes:
            return await finish("blocked", "create_demand", ms_order_id=order["id"])
        fresh = await ms.get(f"entity/customerorder/{order['id']}")
        if not _reserved_enough(fresh, lines):
            stock = await _free_stock(ms, refs["store"], [line["ms_id"] for line in lines])
            short = [line["offer_id"] for line in lines if stock.get(line["ms_id"], 0) < line["quantity"]]
            if short:
                await warn("STOCK", f"{account_id} {number}: отгрузка не создана, остатка не хватает")
                return await finish("hold", "stock_short", ms_order_id=order["id"])
        state_name = _target_state(status, outcome)
        state_id = _uuid(directory, "customerorder_state", state_name)
        if not state_id:
            await warn("DIRECTORY", f"{account_id} {number}: нет статуса {state_name}")
            return await finish("blocked", f"state:{state_name}", ms_order_id=order["id"])
        try:
            demand = await ms.post("entity/demand", _demand_body(
                account_id, number, lines, refs, order["id"],
            ))
        except Exception as error:
            await warn("APPLY", f"{account_id} {number}: отгрузка не создана, заказ уже есть")
            return await finish("failed", type(error).__name__, ms_order_id=order["id"])
        store.save_apply(
            account_id, number, "demand_created", "demand", now,
            ms_order_id=order["id"], ms_demand_id=demand["id"],
        )
    elif not gate.writes:
        return await finish(
            "blocked", "set_state", ms_order_id=order["id"], ms_demand_id=demand["id"],
        )

    state_name = _target_state(status, outcome)
    state_id = _uuid(directory, "customerorder_state", state_name)
    if not state_id:
        await warn("DIRECTORY", f"{account_id} {number}: нет статуса {state_name}")
        return await finish(
            "blocked", f"state:{state_name}",
            ms_order_id=order["id"], ms_demand_id=demand["id"],
        )
    if not gate.writes:
        return await finish(
            "blocked", "set_state", ms_order_id=order["id"], ms_demand_id=demand["id"],
        )
    current_state = ((order.get("state") or {}).get("name")) or ""
    if current_state != state_name:
        await ms.put(f"entity/customerorder/{order['id']}", {"state": _state_ref(state_id)})
    return await finish(
        "done", state_name, ms_order_id=order["id"], ms_demand_id=demand["id"],
    )


def _qty_differs(order: dict, lines: list[dict]) -> bool:
    have: dict[str, float] = {}
    for position in order.get("positions") or []:
        have[_href_id(position.get("assortment"))] = float(position.get("quantity") or 0)
    return any(have.get(line["ms_id"], 0) != line["quantity"] for line in lines)


def _reserved_enough(order: dict, lines: list[dict]) -> bool:
    have: dict[str, float] = {}
    for position in order.get("positions") or []:
        assortment = _href_id(position.get("assortment"))
        have[assortment] = float(position.get("reserve") or 0)
    return all(have.get(line["ms_id"], 0) >= line["quantity"] for line in lines)


def _order_body(account_id, number, lines, refs, *, reserve: bool) -> dict:
    return {
        "name": number,
        "externalCode": our_code(account_id, number),
        "applicable": True,
        "organization": _ref("organization", refs["organization"]),
        "agent": _ref("counterparty", refs["counterparty"]),
        "store": _ref("store", refs["store"]),
        "project": _ref("project", refs["project"]),
        "contract": _ref("contract", refs["contract"]),
        "salesChannel": _ref("saleschannel", refs["saleschannel"]),
        "state": _state_ref(refs["new_state"]),
        "positions": _positions(lines, reserve=reserve),
    }


def _demand_body(account_id, number, lines, refs, order_id: str) -> dict:
    return {
        "name": number,
        "externalCode": our_code(account_id, number),
        "applicable": True,
        "organization": _ref("organization", refs["organization"]),
        "agent": _ref("counterparty", refs["counterparty"]),
        "store": _ref("store", refs["store"]),
        "project": _ref("project", refs["project"]),
        "contract": _ref("contract", refs["contract"]),
        "salesChannel": _ref("saleschannel", refs["saleschannel"]),
        "customerOrder": _ref("customerorder", order_id),
        "positions": _positions(lines, reserve=None),
    }


async def _put_order(ms, order, lines, state_id: str, *, reserve_zero: bool) -> None:
    if not state_id:
        raise OzonError("нет статуса заказа", "DIRECTORY")
    positions = []
    for line in lines:
        row = {
            "quantity": line["quantity"],
            "price": kopecks(line["price"]),
            "assortment": _ref(line["ms_type"], line["ms_id"]),
            "reserve": 0 if reserve_zero else line["quantity"],
        }
        positions.append(row)
    await ms.put(f"entity/customerorder/{order['id']}", {
        "state": _state_ref(state_id),
        "positions": positions,
    })


def run_apply(settings, account: str | None = None) -> str:
    path = settings.database_path
    if not path.exists():
        raise OzonError("базы ещё нет, сначала fbs-poll и import", "NO_DATABASE")
    chosen = [item for item in settings.accounts if account in (None, "", item.id)]
    if account and account not in {item.id for item in settings.accounts}:
        raise OzonError(f"кабинет {account} не задан в OZON_ACCOUNTS", "BAD_ACCOUNT")
    if not chosen:
        raise OzonError("в OZON_ACCOUNTS нет кабинетов", "BAD_ACCOUNT")
    return asyncio.run(_run(settings, chosen))


async def _run(settings, accounts) -> str:
    from datetime import UTC, datetime

    from ozon_connect.alerts import send_alert

    now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    store = Store(settings.database_path)
    ms = None
    try:
        if settings.moysklad_token:
            from hub.moysklad.client import MoySklad

            ms = MoySklad(settings.moysklad_token, rps=settings.moysklad_rps)
            await ms.__aenter__()
        lines = []
        for account in accounts:
            for posting in store.postings(account.id):
                if settings.external_writes_allowed and not settings.pilot_open(account.id, posting["posting_number"]):
                    continue
                result = await apply_posting(
                    store, settings, account, dict(posting), ms, now, alert=send_alert,
                )
                lines.append(f"{result['phase']}\t{result['posting_number']}\t{result['detail']}")
        if not lines:
            lines.append("отправлений нет")
        return "\n".join(lines) + "\n"
    finally:
        if ms is not None:
            await ms.__aexit__(None, None, None)
        store.close()
