"""План будущей записи FBS в МойСклад. POST и PUT не вызываются.

Команда смотрит снимок очереди, карту артикулов и справочник UUID.
Маршрут пересчитывается из текущих настроек: route_ready в снимке может устареть.
Команда план только читает снимок. POST делает fbs-apply, и только у открытого пилота.
"""

from __future__ import annotations

import json
from collections import Counter

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import resolve_route
from ozon_connect.fbs_policy import DELIVERED_STATE
from ozon_connect.settings import Route
from ozon_connect.store import Store

# Лист логистики хаба берёт заказы покупателя в статусе сборки. Имя статуса
# в этот пакет не копируем: хаб не меняем, запись ещё закрыта.


def plan_account(store: Store, account_id: str, route: Route) -> dict:
    """Сводка по кабинету без сети. Секреты и имена покупателей не печатаются."""
    mappings = store.load_mappings(account_id)
    directory = {(row["role"], row["name"]): dict(row) for row in store.directory(account_id)}
    postings = [dict(row) for row in store.postings(account_id)]
    rows = [
        plan_posting(store, posting, mappings, directory, route)
        for posting in postings
    ]
    counts = Counter(row["verdict"] for row in rows)
    return {
        "account_id": account_id,
        "external_writes": "blocked",
        "totals": {
            "postings": len(rows),
            "candidate": counts.get("candidate", 0),
            "blocked": counts.get("blocked", 0),
            "skip": counts.get("skip", 0),
        },
        "postings": rows,
    }


def plan_posting(
    store: Store,
    posting: dict,
    mappings: dict,
    directory: dict,
    route: Route,
) -> dict:
    number = posting["posting_number"]
    account_id = posting["account_id"]
    blockers: list[str] = []
    warnings = [
        "write_closed",
        "hub_route_sheet_unresolved",
        "topseller_unverified",
    ]
    if not route.counterparty.strip():
        warnings.append("counterparty_unset")

    if posting["outcome"] in {"cancelled", "loss"}:
        return _row(
            account_id, number, posting, "skip",
            ["outcome_" + posting["outcome"]], warnings, [],
        )

    resolved = resolve_route(route, posting.get("warehouse_id") or "")
    if not resolved["route_ready"]:
        blockers.append("route_not_ready")
    blockers.extend(_directory_gaps(resolved, directory))

    lines, line_blockers = _lines(store, account_id, posting["event_key"], mappings)
    blockers.extend(line_blockers)

    verdict = "blocked" if blockers else "candidate"
    return _row(account_id, number, posting, verdict, blockers, warnings, lines)


def format_plan(report: dict) -> str:
    totals = report["totals"]
    lines = [
        f"План FBS→МойСклад, кабинет {report['account_id']}. Запись закрыта.",
        (
            f"Всего {totals['postings']}: candidate {totals['candidate']}, "
            f"blocked {totals['blocked']}, skip {totals['skip']}"
        ),
        "Пока запись закрыта кодом. Перед боем: контрагент, TopSeller, лист логистики хаба.",
        "Конфликт хаба: лист логистики ловит заказ покупателя в статусе сборки.",
        "",
    ]
    for row in report["postings"]:
        blockers = ",".join(row["blockers"]) if row["blockers"] else "-"
        lines.append(
            f"  {row['verdict']}\t{row['posting_number']}\t{row['status']}\t"
            f"{row['outcome']}\t{blockers}"
        )
        for line in row["lines"]:
            link = line["ms_id"] or "-"
            lines.append(
                f"    line\t{line['offer_id'] or '-'}\t{line['quantity']}\t"
                f"{line['mapping_status']}\t{link}"
            )
    lines.append("")
    return "\n".join(lines)


def run_plan(settings, account: str | None) -> str:
    path = settings.database_path
    if not path.exists():
        raise OzonError("базы ещё нет, сначала fbs-poll и import", "NO_DATABASE")
    chosen = [item for item in settings.accounts if account in (None, "", item.id)]
    if account and account not in {item.id for item in settings.accounts}:
        raise OzonError(f"кабинет {account} не задан в OZON_ACCOUNTS", "BAD_ACCOUNT")
    if not chosen:
        raise OzonError("в OZON_ACCOUNTS нет кабинетов", "BAD_ACCOUNT")
    store = Store(path)
    try:
        chunks = []
        for item in chosen:
            report = plan_account(store, item.id, item.route)
            chunks.append(format_plan(report))
        return "".join(chunks)
    finally:
        store.close()


def _directory_gaps(resolved: dict, directory: dict) -> list[str]:
    gaps: list[str] = []
    checks = (
        ("organization", resolved.get("organization") or ""),
        ("project", resolved.get("project") or ""),
        ("store", resolved.get("ms_store") or ""),
    )
    for role, name in checks:
        if not name:
            gaps.append(f"directory_{role}_empty")
            continue
        row = directory.get((role, name))
        if row is None:
            gaps.append(f"directory_{role}_unchecked")
        elif row["status"] != "matched" or not row["uuid"]:
            gaps.append(f"directory_{role}_{row['status']}")
    state_rows = [
        row for (role, name), row in directory.items()
        if role == "customerorder_state" and name == DELIVERED_STATE
    ]
    if not state_rows:
        gaps.append("directory_delivered_unchecked")
    elif any(row["status"] != "matched" or not row["uuid"] for row in state_rows):
        gaps.append("directory_delivered_unmatched")
    return gaps


def _lines(store: Store, account_id: str, event_key: str, mappings: dict) -> tuple[list[dict], list[str]]:
    history = store.conn.execute(
        "SELECT lines_json FROM fbs_status_history WHERE event_key = ?",
        (event_key,),
    ).fetchone()
    if history is None:
        return [], ["lines_missing"]
    try:
        raw = json.loads(history["lines_json"] or "[]")
    except json.JSONDecodeError:
        return [], ["lines_broken"]
    if not isinstance(raw, list) or not raw:
        return [], ["lines_empty"]
    rows: list[dict] = []
    blockers: list[str] = []
    for item in raw:
        if not isinstance(item, dict):
            blockers.append("line_broken")
            continue
        offer_id = item.get("offer_id") if isinstance(item.get("offer_id"), str) else ""
        quantity = item.get("quantity")
        price = item.get("price") if isinstance(item.get("price"), str) else ""
        link = mappings.get(offer_id) if offer_id else None
        status = link.status if link is not None else ("empty_offer_id" if not offer_id else "unmapped")
        ms_id = link.ms_id if link is not None and link.status == "matched" else None
        rows.append({
            "offer_id": offer_id,
            "sku": item.get("sku") if isinstance(item.get("sku"), str) else "",
            "quantity": quantity if isinstance(quantity, int) else None,
            "price": price,
            "mapping_status": status,
            "ms_id": ms_id,
            "ms_type": link.ms_type if link is not None and link.status == "matched" else None,
            "verified_at": link.last_verified_at if link is not None else "",
        })
        if not offer_id:
            blockers.append("line_empty_offer_id")
        elif link is None:
            blockers.append(f"unmapped:{offer_id}")
        elif link.status != "matched" or not link.ms_id:
            blockers.append(f"mapping_{link.status}:{offer_id}")
        if not isinstance(quantity, int) or quantity < 1:
            blockers.append(f"bad_qty:{offer_id or '-'}")
        if not price:
            blockers.append(f"bad_price:{offer_id or '-'}")
    return rows, blockers


def _row(account_id, number, posting, verdict, blockers, warnings, lines) -> dict:
    return {
        "account_id": account_id,
        "posting_number": number,
        "status": posting.get("status") or "",
        "outcome": posting.get("outcome") or "",
        "verdict": verdict,
        "blockers": blockers,
        "warnings": warnings,
        "lines": lines,
    }
