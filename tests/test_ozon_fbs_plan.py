"""План FBS→МойСклад без внешней записи."""

from __future__ import annotations

from pathlib import Path

import pytest

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import poll_row, seal
from ozon_connect.fbs_plan import plan_account, run_plan
from ozon_connect.fbs_policy import DELIVERED_STATE
from ozon_connect.mapping import Link
from ozon_connect.settings import Account, Route, Settings
from ozon_connect.store import Store

NOW = "2026-12-15T09:00:00Z"
ORG = "11111111-1111-1111-1111-111111111111"
PROJECT = "22222222-2222-2222-2222-222222222222"
STORE = "33333333-3333-3333-3333-333333333333"
STATE = "44444444-4444-4444-4444-444444444444"
PRODUCT = "55555555-5555-5555-5555-555555555555"


def _settings(path: Path, counterparty: str = "") -> Settings:
    route = Route("ООО Ромашка", "Ozon", "Основной", (("10", "FBS"),), counterparty)
    return Settings(
        database_path=path,
        dry_run=True,
        fbs_enabled=False,
        fbo_enabled=False,
        moysklad_token="",
        moysklad_rps=None,
        accounts=(Account("CCR", "client", "key", route),),
        port=8080,
    )


def _posting(number: str = "5001-1", offer_id: str = "ART-1", status: str = "awaiting_packaging") -> dict:
    return {
        "posting_number": number,
        "status": status,
        "substatus": "",
        "in_process_at": "2026-12-01T10:00:00Z",
        "shipment_date": "2026-12-02T10:00:00Z",
        "delivery_method": {"warehouse_id": 10},
        "products": [{
            "offer_id": offer_id,
            "sku": 9,
            "quantity": 2,
            "price": "100.00",
            "currency_code": "RUB",
        }],
    }


def _seed(store: Store, *, offer_id: str = "ART-1", mapped: bool = True) -> None:
    row = seal("CCR", poll_row("CCR", _posting(offer_id=offer_id)), NOW, _settings(Path(".")).accounts[0].route)
    assert store.record_fbs(row) == "inserted"
    if mapped:
        store.publish(
            "CCR",
            store.begin_run("CCR", NOW),
            [Link(
                offer_id=offer_id,
                ozon_product_id="1",
                ozon_skus=(),
                ms_id=PRODUCT,
                ms_type="product",
                ms_article=offer_id,
                status="matched",
                reason=None,
                candidates=(),
                created_at=NOW,
                last_verified_at=NOW,
            )],
            [],
            NOW,
        )
    store.save_directory([
        {"account_id": "CCR", "role": "organization", "name": "ООО Ромашка",
         "uuid": ORG, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "project", "name": "Ozon",
         "uuid": PROJECT, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "store", "name": "FBS",
         "uuid": STORE, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "customerorder_state", "name": DELIVERED_STATE,
         "uuid": STATE, "status": "matched", "checked_at": NOW},
    ])


def test_plan_candidate_when_mapping_and_directory_ready(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    store = Store(path)
    try:
        _seed(store)
        report = plan_account(store, "CCR", _settings(path, counterparty="ИНТЕРНЕТ РЕШЕНИЯ").accounts[0].route)
    finally:
        store.close()
    assert report["totals"] == {"postings": 1, "candidate": 1, "blocked": 0, "skip": 0}
    row = report["postings"][0]
    assert row["verdict"] == "candidate"
    assert row["blockers"] == []
    assert "write_closed" in row["warnings"]
    assert "hub_route_sheet_unresolved" in row["warnings"]
    assert row["lines"][0]["ms_id"] == PRODUCT


def test_plan_blocks_unmapped_offer(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    store = Store(path)
    try:
        _seed(store, mapped=False)
        report = plan_account(store, "CCR", _settings(path, counterparty="X").accounts[0].route)
    finally:
        store.close()
    row = report["postings"][0]
    assert row["verdict"] == "blocked"
    assert any(item.startswith("unmapped:") for item in row["blockers"])


def test_plan_skips_cancelled(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    store = Store(path)
    try:
        route = _settings(path).accounts[0].route
        raw = _posting(status="cancelled")
        row = seal("CCR", poll_row("CCR", raw), NOW, route)
        store.record_fbs(row)
        report = plan_account(store, "CCR", route)
    finally:
        store.close()
    assert report["postings"][0]["verdict"] == "skip"
    assert report["postings"][0]["blockers"] == ["outcome_cancelled"]


def test_plan_recomputes_route_after_settings_change(tmp_path):
    """Повторный poll с тем же фактом не обновляет route_ready; план смотрит текущий Route."""
    path = tmp_path / "ozon.sqlite3"
    store = Store(path)
    try:
        _seed(store)
        stale = Route("", "", "", (("10", "FBS"),), "X")
        assert plan_account(store, "CCR", stale)["postings"][0]["verdict"] == "blocked"
        fresh = Route("ООО Ромашка", "Ozon", "Основной", (("10", "FBS"),), "X")
        assert plan_account(store, "CCR", fresh)["postings"][0]["verdict"] == "candidate"
        # Снимок в базе по-прежнему может быть «готовым» от первого опроса.
        assert store.posting("CCR", "5001-1")["route_ready"] == 1
    finally:
        store.close()


def test_run_plan_cli_text(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    store = Store(path)
    try:
        _seed(store)
    finally:
        store.close()
    text = run_plan(_settings(path, counterparty="X"), "CCR")
    assert "candidate 1" in text
    assert "5001-1" in text
    assert "Запись закрыта" in text


def test_run_plan_needs_database(tmp_path):
    with pytest.raises(OzonError) as caught:
        run_plan(_settings(tmp_path / "missing.sqlite3"), "CCR")
    assert caught.value.code == "NO_DATABASE"
