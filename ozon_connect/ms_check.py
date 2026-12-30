"""Сверка имён маршрута со справочником МойСклад. Только чтение, UUID сохраняется у нас."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime

from ozon_connect.fbs_policy import ORDER_STATES

_UUID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_PATHS = {
    "organization": "entity/organization",
    "project": "entity/project",
    "store": "entity/store",
}


def match_named(rows: list[dict], name: str) -> tuple[str, str]:
    found: list[str] = []
    for row in rows:
        if row.get("name") != name:
            continue
        ident = row.get("id")
        if isinstance(ident, str) and _UUID.fullmatch(ident) and ident not in found:
            found.append(ident)
    if len(found) == 1:
        return found[0], "matched"
    if not found:
        return "", "missing"
    return "", "ambiguous"


async def _named(ms, path: str, name: str) -> list[dict]:
    if not name or ";" in name:
        return []
    rows: list[dict] = []
    async for row in ms.iterate(path, limit=100, filter=f"name={name}"):
        rows.append(row)
        if len([item for item in rows if item.get("name") == name]) > 1:
            break
    return rows


async def collect_directory(ms, accounts, checked_at: str, fbo_states: tuple[str, ...] = ()) -> list[dict]:
    rows: list[dict] = []
    meta = await ms.metadata("customerorder")
    states = meta.get("states") if isinstance(meta, dict) else None
    state_list = states if isinstance(states, list) else []
    state_names = list(ORDER_STATES)
    if any(account.route.fbo_ready for account in accounts):
        state_names.extend(fbo_states or (
            "Ожидает сборки  озон / фбо/",
            "Готов к отгрузке / ФБО /",
            "Доставляется озон ФБО",
            "ДОСТАВЛЕН / ОЗОН",
            "ОТМЕНЕН / ФБО",
            "ВОЗВРАТ / ФБО",
        ))
    state_matches = {name: match_named(state_list, name) for name in dict.fromkeys(state_names)}
    for account in accounts:
        names = {
            "organization": [account.route.organization],
            "project": [account.route.project, account.route.fbo_project],
            "store": [
                account.route.store,
                *(store for _, store in account.route.warehouse_stores),
                account.route.fbo_store,
            ],
        }
        for role, path in _PATHS.items():
            seen: set[str] = set()
            for name in names[role]:
                if not name or name in seen:
                    continue
                seen.add(name)
                uuid, status = match_named(await _named(ms, path, name), name)
                rows.append(_row(account.id, role, name, uuid, status, checked_at))
        for name, (state_uuid, state_status) in state_matches.items():
            rows.append(_row(account.id, "customerorder_state", name, state_uuid, state_status, checked_at))
        for role, path, label in (
            ("counterparty", "entity/counterparty", account.route.counterparty),
            ("contract", "entity/contract", account.route.contract),
            ("saleschannel", "entity/saleschannel", account.route.sales_channel),
            ("saleschannel", "entity/saleschannel", account.route.fbo_sales_channel),
        ):
            if not label:
                continue
            uuid, status = match_named(await _named(ms, path, label), label)
            rows.append(_row(account.id, role, label, uuid, status, checked_at))
    return rows


def check_directories(settings, store, moment: datetime, ms=None) -> str:
    if ms is None and not settings.moysklad_token:
        return "МойСклад не проверялся: нет OZON_MOYSKLAD_TOKEN"
    if not settings.accounts:
        return "МойСклад не проверялся: кабинет не задан"
    checked_at = moment.strftime("%Y-%m-%dT%H:%M:%SZ")
    if ms is not None:
        rows = asyncio.run(collect_directory(ms, settings.accounts, checked_at, _fbo_state_names(settings)))
    else:
        rows = asyncio.run(_collect_with_client(settings, checked_at))
    store.save_directory(rows)
    return format_directory(rows)


async def _collect_with_client(settings, checked_at: str) -> list[dict]:
    from hub.moysklad.client import MoySklad

    async with MoySklad(settings.moysklad_token, rps=settings.moysklad_rps) as ms:
        return await collect_directory(ms, settings.accounts, checked_at, _fbo_state_names(settings))


def _fbo_state_names(settings) -> tuple[str, ...]:
    return (
        settings.fbo_state_new,
        settings.fbo_state_ready,
        settings.fbo_state_delivering,
        settings.fbo_state_delivered,
        settings.fbo_state_cancel,
        settings.fbo_state_return,
    )


def format_directory(rows: list[dict]) -> str:
    lines = ["Справочник МойСклад, только чтение:"]
    for row in rows:
        uuid = row["uuid"] if row["status"] == "matched" else "-"
        lines.append(f"  {row['account_id']}\t{row['role']}\t{row['name'] or '-'}\t{row['status']}\t{uuid}")
    return "\n".join(lines)


def _row(account_id: str, role: str, name: str, uuid: str, status: str, checked_at: str) -> dict:
    return {
        "account_id": account_id,
        "role": role,
        "name": name,
        "uuid": uuid,
        "status": status,
        "checked_at": checked_at,
    }
