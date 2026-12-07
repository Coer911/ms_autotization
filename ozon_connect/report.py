"""Текстовый отчёт уже сохранённой карты. Внешние API не вызываются."""

from __future__ import annotations

import json
from pathlib import Path

from ozon_connect.errors import OzonError
from ozon_connect.importer import _account_report
from ozon_connect.settings import Settings
from ozon_connect.store import Store


def run_report(settings: Settings, account: str | None = None, limit: int = 50) -> str:
    path = settings.database_path
    if not path.exists():
        raise OzonError("базы ещё нет, сначала python -m ozon_connect import", "NO_DATABASE")
    if limit < 0:
        raise OzonError("limit не может быть отрицательным", "BAD_LIMIT")
    store = Store(path)
    try:
        saved = [
            row["account_id"]
            for row in store.conn.execute("SELECT DISTINCT account_id FROM import_runs ORDER BY account_id")
        ]
        if account:
            if account not in saved:
                raise OzonError(f"кабинет {account} в базе не найден", "BAD_ACCOUNT")
            ids = [account]
        else:
            ids = saved
        if not ids:
            return "Импорта ещё не было.\n"
        return "".join(format_account(_account_report(store, item), limit) for item in ids)
    finally:
        store.close()


def run_fbs_report(settings: Settings, account: str | None = None, limit: int = 50) -> str:
    path = settings.database_path
    if not path.exists():
        raise OzonError("базы ещё нет, сначала python -m ozon_connect fbs-poll", "NO_DATABASE")
    if limit < 0:
        raise OzonError("limit не может быть отрицательным", "BAD_LIMIT")
    store = Store(path)
    try:
        rows = [dict(row) for row in store.fbs_history(account or None)]
        snapshots = [dict(row) for row in store.postings(account or None)]
        counts = store.fbs_counts()
        directory = [dict(row) for row in store.directory(account or None)]
        return (
            f"Очередь held: {counts['inbox']}\n"
            + format_fbs(rows, snapshots, limit)
            + format_directory(directory)
        )
    finally:
        store.close()


def format_account(shop: dict, limit: int) -> str:
    lines = [
        f"Кабинет {shop['account_id']}",
        f"Карта свежая: {'да' if shop['fresh'] else 'нет'}",
        f"Прогон: {shop['run_status'] or 'нет'}",
    ]
    if shop.get("reason"):
        lines.append(f"Причина: {shop['reason']}")
    unmatched = shop["totals"] - shop["matched"]
    lines.append(f"Связей: {shop['totals']}")
    lines.append(f"Несопоставлено: {unmatched}")
    for name in ("matched", "ambiguous", "missing", "archived", "conflict"):
        lines.append(f"  {name}: {shop[name]}")
    diagnostics = shop.get("diagnostics") or {}
    lines.append(
        "Без ключа: "
        + ", ".join(f"{name} {diagnostics.get(name, 0)}" for name in ("empty_offer_id", "service", "empty_article"))
    )
    problems = shop.get("problems") or []
    shown = problems if limit == 0 else problems[:limit]
    lines.append(f"Несопоставленные артикулы: показано {len(shown)} из {len(problems)}")
    for item in shown:
        lines.append(f"  {item['offer_id']}\t{item['status']}\t{item.get('reason') or ''}")
    unkeyed = shop.get("unkeyed") or []
    shown_unkeyed = unkeyed if limit == 0 else unkeyed[:limit]
    lines.append(f"Диагностика без ключа: показано {len(shown_unkeyed)} из {len(unkeyed)}")
    for item in shown_unkeyed:
        lines.append(
            f"  {item['source']}\t{item['source_id']}\t{item['kind']}\t{item.get('entity_type') or ''}"
        )
    lines.append("")
    return "\n".join(lines)


def format_fbs(rows: list[dict], snapshots: list[dict], limit: int) -> str:
    lines = [
        f"Событий FBS: {len(rows)}",
        "Очередь: held. В МойСклад не отправлялись. Подписка Push не менялась.",
    ]
    by_apply: dict[str, int] = {}
    for row in rows:
        by_apply[row["apply_state"]] = by_apply.get(row["apply_state"], 0) + 1
    for label in sorted(by_apply):
        lines.append(f"  история {label}: {by_apply[label]}")
    shown = snapshots if limit == 0 else snapshots[:limit]
    lines.append(f"Текущие отправления: показано {len(shown)} из {len(snapshots)}")
    for row in shown:
        ready = "маршрут" if row["route_ready"] else "маршрут не задан"
        state = row["ms_state_required"] or "-"
        lines.append(
            f"  {row['account_id']}\t{row['posting_number']}\t{row['outcome']}\t"
            f"{row['status'] or '-'}\t{row['substatus'] or '-'}\t"
            f"{row['organization'] or '-'}\t{row['project'] or '-'}\t{row['ms_store'] or '-'}\t"
            f"{ready}\tстатус МС {state}"
        )
        if row["outcome"] == "loss" and row["loss_comment"]:
            lines.append(f"    комментарий: {row['loss_comment']}")
    lines.append("")
    return "\n".join(lines)


def format_directory(rows: list[dict]) -> str:
    if not rows:
        return "Справочник МойСклад ещё не сверялся.\n"
    lines = ["Справочник МойСклад:"]
    for row in rows:
        uuid = row["uuid"] if row["status"] == "matched" else "-"
        lines.append(f"  {row['account_id']}\t{row['role']}\t{row['name'] or '-'}\t{row['status']}\t{uuid}")
    return "\n".join(lines) + "\n"


def load_compare_file(path: str) -> list:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise OzonError("файл сверки не читается", "COMPARE") from error
    if not isinstance(payload, list):
        raise OzonError("файл сверки должен быть списком", "COMPARE")
    return payload


def run_compare(settings: Settings, external: list, account: str | None = None) -> str:
    path = settings.database_path
    if not path.exists():
        raise OzonError("базы ещё нет, сначала python -m ozon_connect fbs-poll", "NO_DATABASE")
    store = Store(path)
    try:
        snapshots = [dict(row) for row in store.postings(account or None)]
        return compare_topseller(snapshots, external)
    finally:
        store.close()


def compare_topseller(snapshots: list[dict], external: list[dict]) -> str:
    """Сверка списка, который оператор выгрузил сам. TopSeller по сети не вызывается.

    Файл без account_id: снимок должен быть одного кабинета, иначе номера смешаются.
    """
    accounts = sorted({row["account_id"] for row in snapshots})
    if len(accounts) > 1:
        raise OzonError("для сверки укажите --account: в снимке несколько кабинетов", "COMPARE")
    ours = {row["posting_number"]: row for row in snapshots}
    if len(ours) != len(snapshots):
        raise OzonError("в снимке один posting_number дважды", "COMPARE")
    theirs: dict[str, str] = {}
    for item in external:
        if not isinstance(item, dict) or set(item) - {"posting_number", "status"}:
            raise OzonError("в файле сверки только posting_number и status", "COMPARE")
        number = item.get("posting_number")
        status = item.get("status")
        if not isinstance(number, str) or not number or not isinstance(status, str) or not status:
            raise OzonError("в строке сверки нужны непустые posting_number и status", "COMPARE")
        if number in theirs and theirs[number] != status:
            raise OzonError(f"в файле сверки два статуса у {number}", "COMPARE")
        theirs[number] = status
    only_ours = sorted(number for number in ours if number not in theirs)
    only_file = sorted(number for number in theirs if number not in ours)
    differ = sorted(
        number for number, status in theirs.items()
        if number in ours and ours[number]["status"] != status
    )
    lines = [
        "Сверка с выгрузкой TopSeller. Сеть не вызывалась.",
        f"Только у нас: {len(only_ours)}",
        f"Только в файле: {len(only_file)}",
        f"Статус различается: {len(differ)}",
    ]
    for number in only_ours:
        lines.append(f"  наш\t{number}")
    for number in only_file:
        lines.append(f"  файл\t{number}\t{theirs[number]}")
    for number in differ:
        lines.append(f"  статус\t{number}\tнаш {ours[number]['status']}\tфайл {theirs[number]}")
    lines.append("")
    return "\n".join(lines)
