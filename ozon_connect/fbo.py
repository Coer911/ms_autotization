"""FBO → МойСклад: заказ покупателя на отправление, отгрузка после доставки.

Товар FBO лежит на складе Ozon, поэтому сборки и промежуточных статусов нет.
Новое отправление даёт заказ с резервом на складе FBO из маршрута кабинета.
Ozon отдал delivered — по заказу создаётся проведённая отгрузка, заказ получает «ДОСТАВЛЕН / ВЫПОЛНЕН».
Отмена до доставки снимает резерв. Отмену после отгрузки не трогаем.

Наш документ узнаётся по externalCode ozon-fbo-<кабинет>-<номер>. После обрыва POST
документ ищется по нему, поэтому повтор не создаёт дубль.
Запись только при OZON_FBO_ENABLED=1, OZON_DRY_RUN=0 и для отправлений с OZON_FBO_SINCE.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

from ozon_connect.errors import OzonError
from ozon_connect.fbs_apply import (
    _client,
    _href_id,
    _positions_of,
    _ref,
    _rows,
    _stamp,
    _uncertain,
    kopecks,
)
from ozon_connect.fbs_events import _poll_lines, _text
from ozon_connect.fbs_poll import _collect
from ozon_connect.ozon_read import post_fbo_list
from ozon_connect.store import Store

DAYS = 30
CANCELLED = frozenset({"cancelled"})
DELIVERED = "delivered"
DELIVERED_STATE = "ДОСТАВЛЕН / ВЫПОЛНЕН"


def fbo_code(account_id: str, posting_number: str) -> str:
    return f"ozon-fbo-{account_id}-{posting_number}"


def fbo_row(posting: dict) -> dict:
    """Имя покупателя, адрес и финансы в базу не попадают."""
    return {
        "posting_number": _text(posting.get("posting_number"), "posting_number"),
        "status": _text(posting.get("status"), "status"),
        "in_process_at": posting.get("in_process_at") or posting.get("created_at") or "",
        "lines_json": _poll_lines(posting.get("products", [])),
    }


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


def pull_fbo(store: Store, account, moment: datetime, poster=None, days: int = DAYS) -> int:
    def post(body: dict) -> dict:
        if poster is not None:
            return poster(body)
        return post_fbo_list(account.client_id, account.api_key, body)

    end = moment.astimezone(UTC).replace(microsecond=0)
    found: list[dict] = []
    cursor = end - timedelta(days=days)
    while cursor < end:
        chunk = min(cursor + timedelta(days=7), end)
        found.extend(collect_fbo(post, _stamp(cursor), _stamp(chunk)))
        cursor = chunk
    observed = _stamp(end)
    for raw in found:
        store.save_fbo(account.id, fbo_row(raw), observed)
    return len(found)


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
        lines.append({**item, "ms_id": link.ms_id, "ms_type": link.ms_type})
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


def _body(code: str, number: str, refs: dict, lines: list[dict], *, reserve: bool | None) -> dict:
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
    return await _rows(ms, f"entity/{entity}", filter=f"externalCode={code}")


async def _create(ms, entity: str, body: dict) -> dict:
    try:
        return await ms.post(f"entity/{entity}", body, retry=False)
    except Exception as error:
        if not _uncertain(error):
            raise
        found = await _ours(ms, entity, body["externalCode"])
        if len(found) == 1:
            return found[0]
        raise OzonError(f"{entity} не подтверждён, следующий проход найдёт или создаст", "UNCERTAIN") from None


async def apply_fbo(settings, account, posting: dict, refs: dict, lines: list[dict], ms, writes: bool) -> dict:
    number = posting["posting_number"]
    status = posting["status"]
    code = fbo_code(account.id, number)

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

    if status in CANCELLED:
        if demand is not None:
            return result("hold", "cancel_after_demand", order_id, demand_id)
        if order is None:
            return result("skip", "cancelled_without_order")
        reserved = [
            row for row in await _positions_of(ms, "customerorder", order_id)
            if float(row.get("reserve") or 0) > 0
        ]
        if not reserved:
            return result("done", "cancelled", order_id)
        if not writes:
            return result("dry_run", "release_reserve", order_id)
        for row in reserved:
            await ms.put(f"entity/customerorder/{order_id}/positions/{row['id']}", {"reserve": 0})
        return result("done", "cancelled", order_id)

    if order is None:
        if not writes:
            return result("dry_run", "create_order")
        order = await _create(ms, "customerorder", _body(code, number, refs, lines, reserve=True))
        order_id = order["id"]

    if status != DELIVERED:
        return result("done", "order", order_id)

    if demand is not None:
        if _href_id(demand.get("customerOrder")) != order_id:
            return result("hold", "demand_wrong_order", order_id, demand_id)
    elif not writes:
        return result("dry_run", "create_demand", order_id)
    else:
        body = _body(code, number, refs, lines, reserve=None)
        body["customerOrder"] = _ref("customerorder", order_id)
        demand_id = (await _create(ms, "demand", body))["id"]
    order = await ms.get(f"entity/customerorder/{order_id}")
    if ((order.get("state") or {}).get("name") or "") == DELIVERED_STATE:
        return result("done", "demand", order_id, demand_id)
    if not writes:
        return result("dry_run", "set_state", order_id, demand_id)
    meta = await ms.metadata("customerorder")
    states = [row for row in (meta.get("states") or []) if row.get("name") == DELIVERED_STATE]
    if len(states) != 1:
        return result("hold", "state_missing", order_id, demand_id)
    await ms.put(f"entity/customerorder/{order_id}", {"state": {"meta": states[0]["meta"]}})
    return result("done", "demand", order_id, demand_id)


async def apply_account(settings, store: Store, account, ms, now: str) -> list[dict]:
    refs, missing = _refs(store, account)
    mappings = store.load_mappings(account.id)
    writes = settings.fbo_writes_allowed
    out: list[dict] = []
    for row in store.fbo_postings(account.id):
        posting = dict(row)
        number = posting["posting_number"]
        if not settings.fbo_open(posting["in_process_at"]):
            continue
        if posting["phase"] == "done" and posting["detail"] in {"demand", "cancelled"}:
            continue
        lines, blockers = _lines(posting, mappings)
        if missing:
            res = {"posting_number": number, "phase": "blocked", "detail": "directory:" + ",".join(missing)}
        elif blockers:
            res = {"posting_number": number, "phase": "blocked", "detail": ",".join(blockers)}
        elif ms is None:
            res = {"posting_number": number, "phase": "blocked", "detail": "no_client"}
        else:
            try:
                res = await apply_fbo(settings, account, posting, refs, lines, ms, writes)
            except Exception as error:
                code = error.code if isinstance(error, OzonError) else type(error).__name__
                res = {"posting_number": number, "phase": "failed", "detail": code}
        store.save_fbo_result(account.id, number, res, now)
        out.append(res)
    return out


def fbo_accounts(settings) -> list:
    return [account for account in settings.accounts if account.route.fbo_ready]


def fbo_once(settings, store: Store, moment: datetime, poster=None, ms=None) -> list[str]:
    """Один проход: прочитать FBO из Ozon и провести в МойСклад то, что разрешено."""
    lines: list[str] = []
    now = _stamp(moment)

    async def apply(account) -> list[dict]:
        client = ms if ms is not None else await _client(settings)
        try:
            return await apply_account(settings, store, account, client, now)
        finally:
            if ms is None and client is not None:
                await client.close()

    for account in fbo_accounts(settings):
        try:
            count = pull_fbo(store, account, moment, poster)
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
    store = Store(settings.database_path)
    try:
        return "\n".join(fbo_once(settings, store, datetime.now(UTC))) + "\n"
    finally:
        store.close()
