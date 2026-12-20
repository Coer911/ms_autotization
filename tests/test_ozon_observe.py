"""Автономный опрос, сверка незавершённых, справочник и копия базы. Сеть не вызывается."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hub.automations.logistics_sheet import LogisticsSheet
from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import poll_row, seal
from ozon_connect.fbs_policy import DELIVERED_STATE
from ozon_connect.fbs_poll import cutoff_windows, reconcile_unfulfilled
from ozon_connect.observe import INTERVAL, observe_once
from ozon_connect.returns_catalog import cancel_reason_id, return_signal
from ozon_connect.settings import Account, Route, Settings
from ozon_connect.store import Store, backup_file, restore_file

ORG = "11111111-1111-1111-1111-111111111111"
STORE_A = "22222222-2222-2222-2222-222222222222"
STORE_B = "33333333-3333-3333-3333-333333333333"
STATE = "44444444-4444-4444-4444-444444444444"
MOMENT = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)


def _settings(path: Path, token: str = "") -> Settings:
    route = Route("ООО Ромашка", "Ozon", "Основной", (("10", "FBS"),))
    return Settings(
        database_path=path,
        dry_run=True,
        fbs_enabled=True,
        fbo_enabled=False,
        moysklad_token=token,
        moysklad_rps=None,
        accounts=(Account("CCR", "client", "key", route),),
        port=8080,
    )


def _page(number: str, status: str) -> dict:
    return {
        "postings": [{
            "posting_number": number,
            "status": status,
            "substatus": "",
            "in_process_at": "2026-11-01T10:00:00Z",
            "shipment_date": "2026-11-02T10:00:00Z",
            "delivery_method": {"warehouse_id": 10},
            "addressee": {"name": "Пётр", "address": "секретный адрес"},
            "products": [{"offer_id": "ART-1", "sku": 5, "quantity": 1, "price": "10.00", "currency_code": "RUB", "name": "имя"}],
        }],
        "has_next": False,
        "cursor": "",
        "count": 1,
    }


def test_interval_is_five_minutes():
    assert INTERVAL == 300


def test_empty_fbs_page_with_has_next_stops():
    from ozon_connect.fbs_poll import collect

    calls = {"n": 0}

    def post(_body):
        calls["n"] += 1
        return {"postings": [], "has_next": True, "cursor": f"c{calls['n']}"}

    with pytest.raises(OzonError) as caught:
        collect(post, "2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z")
    assert caught.value.code == "FBS"
    assert calls["n"] == 1


def test_unfulfilled_uses_cutoff_and_keeps_old_orders(tmp_path):
    spans = cutoff_windows(MOMENT)
    assert len(spans) == 2
    for start, end in spans:
        opened = datetime.strptime(start, "%Y-%m-%dT%H:%M:%SZ")
        closed = datetime.strptime(end, "%Y-%m-%dT%H:%M:%SZ")
        assert (closed - opened).days <= 364
    bodies = []

    def post(body):
        bodies.append(body)
        return _page("OLD-1", "awaiting_packaging")

    store = Store(tmp_path / "ozon.sqlite3")
    store.conn.execute(
        "INSERT INTO fbs_poll_watermark (account_id, covered_until, updated_at) VALUES (?, ?, ?)",
        ("CCR", "2026-12-02T12:00:00Z", "2026-12-02T12:00:00Z"),
    )
    store.conn.commit()
    account = _settings(tmp_path / "ozon.sqlite3").accounts[0]
    text = reconcile_unfulfilled(store, account, MOMENT, post)
    assert "новых 1" in text
    assert store.watermark("CCR") == "2026-12-02T12:00:00Z"
    assert len(bodies) == 2
    for body in bodies:
        assert set(body["filter"]) == {"cutoff_from", "cutoff_to"}
        assert "since" not in body["filter"]
        assert "delivering_date_from" not in body
        assert body["sort_dir"] == "ASC"
        assert body["with"]["analytics_data"] is False
    saved = json_row(store.posting("CCR", "OLD-1"))
    assert "Пётр" not in saved
    assert "секретный адрес" not in saved
    assert "имя" not in saved
    assert reconcile_unfulfilled(store, account, MOMENT, post).find("новых 0") >= 0
    store.close()


def test_newer_real_status_replaces_snapshot_and_same_clock_conflicts(tmp_path):
    route = Route("ООО Ромашка", "Ozon", "Основной")
    store = Store(tmp_path / "ozon.sqlite3")
    first = seal("CCR", poll_row("CCR", _raw("1", "delivered", "posting_received")), "2026-12-02T00:00:00Z", route)
    assert store.record_fbs(first) == "inserted"
    assert store.posting("CCR", "1")["ms_state_required"] == DELIVERED_STATE
    same_clock = seal("CCR", poll_row("CCR", _raw("1", "cancelled")), "2026-12-02T00:00:00Z", route)
    assert store.record_fbs(same_clock) == "conflict"
    assert store.posting("CCR", "1")["status"] == "delivered"
    later = seal("CCR", poll_row("CCR", _raw("1", "awaiting_packaging")), "2026-12-03T00:00:00Z", route)
    assert store.record_fbs(later) == "inserted"
    assert store.posting("CCR", "1")["status"] == "awaiting_packaging"
    store.close()


def test_observe_once_polls_reconciles_and_copies(tmp_path):
    calls = {"list": 0, "open": 0}

    def listed(_body):
        calls["list"] += 1
        return {"postings": [], "has_next": False, "cursor": ""}

    def opened(body):
        calls["open"] += 1
        return _page("OLD-2", "awaiting_deliver")

    settings = _settings(tmp_path / "ozon.sqlite3")
    text = observe_once(settings, MOMENT, listed, opened, ms=None)
    assert "Seller API не вызывался" not in text
    assert calls["list"] >= 1
    assert calls["open"] == 2
    assert "копия базы: ozon.sqlite3.bak" in text
    assert (tmp_path / "ozon.sqlite3.bak").exists()
    copy = Store(tmp_path / "ozon.sqlite3.bak")
    assert copy.posting("CCR", "OLD-2")["status"] == "awaiting_deliver"
    copy.close()


def test_directory_saves_uuid_and_does_not_write(tmp_path):
    class Reader:
        def __init__(self):
            self.writes = []
            self.closed = 0

        async def iterate(self, path, limit=100, filter=""):
            name = filter.removeprefix("name=")
            if path == "entity/organization" and name == "ООО Ромашка":
                yield {"name": name, "id": ORG}
            elif path == "entity/store" and name == "FBS":
                yield {"name": name, "id": STORE_A}
                yield {"name": name, "id": STORE_B}
            elif path == "entity/project":
                return
            if False:
                yield {}

        async def metadata(self, type_):
            assert type_ == "customerorder"
            return {"states": [{"name": DELIVERED_STATE, "id": STATE}, {"name": "Новый", "id": ORG}]}

        async def post(self, *args, **kwargs):
            self.writes.append("post")

        async def put(self, *args, **kwargs):
            self.writes.append("put")

        async def close(self):
            self.closed += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await self.close()

    reader = Reader()
    settings = _settings(tmp_path / "ozon.sqlite3", token="token")
    from ozon_connect.ms_check import check_directories

    store = Store(settings.database_path)
    text = check_directories(settings, store, MOMENT, reader)
    assert reader.writes == []
    assert reader.closed == 0
    assert "token" not in text
    saved = {row["role"]: row for row in store.directory("CCR") if row["name"] in {"ООО Ромашка", "Ozon", "Основной", "FBS", DELIVERED_STATE}}
    assert saved["organization"]["uuid"] == ORG
    assert saved["organization"]["status"] == "matched"
    assert saved["project"]["status"] == "missing"
    assert saved["project"]["uuid"] == ""
    main_store = [row for row in store.directory("CCR") if row["role"] == "store" and row["name"] == "Основной"][0]
    assert main_store["status"] == "missing"
    fbs = [row for row in store.directory("CCR") if row["role"] == "store" and row["name"] == "FBS"][0]
    assert fbs["status"] == "ambiguous"
    assert fbs["uuid"] == ""
    state = [row for row in store.directory("CCR") if row["role"] == "customerorder_state"][0]
    assert state["status"] == "matched"
    assert state["uuid"] == STATE
    store.close()


def test_directory_closes_owned_moysklad_client(tmp_path, monkeypatch):
    closed = {"n": 0}

    class FakeMs:
        def __init__(self, *args, **kwargs):
            pass

        async def iterate(self, path, limit=100, filter=""):
            if False:
                yield {}

        async def metadata(self, type_):
            return {"states": []}

        async def close(self):
            closed["n"] += 1

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            await self.close()

    monkeypatch.setattr("hub.moysklad.client.MoySklad", FakeMs)
    settings = _settings(tmp_path / "ozon.sqlite3", token="token")
    from ozon_connect.ms_check import check_directories

    store = Store(settings.database_path)
    check_directories(settings, store, MOMENT)
    assert closed["n"] == 1
    store.close()


def test_backup_restore_skips_uncommitted_row(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    route = Route("ООО Ромашка", "Ozon", "Основной")
    store = Store(path)
    row = seal("CCR", poll_row("CCR", _raw("9", "awaiting_deliver")), "2026-12-02T00:00:00Z", route)
    assert store.record_fbs(row) == "inserted"
    store.close()
    live = sqlite3.connect(path)
    live.execute("BEGIN IMMEDIATE")
    live.execute(
        "INSERT INTO fbs_poll_watermark (account_id, covered_until, updated_at) VALUES (?, ?, ?)",
        ("OPEN", "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z"),
    )
    backup = tmp_path / "ozon.sqlite3.bak"
    backup_file(path, backup)
    live.rollback()
    live.close()
    path.unlink()
    restore_file(backup, path)
    again = Store(path)
    assert again.posting("CCR", "9")["status"] == "awaiting_deliver"
    assert again.watermark("OPEN") is None
    again.close()


def test_return_codes_are_not_invented_as_loss():
    assert return_signal("Utilizing") == "utilization"
    assert return_signal("Utilized") == "utilization"
    assert return_signal("DisputeOpened") == "return"
    assert return_signal("ReturnCompensated") == "return"
    assert return_signal("LOST") == "unknown"
    assert return_signal("OZON_LOSS") == "unknown"
    with pytest.raises(ValueError):
        cancel_reason_id({"id": "покупатель передумал", "title": "текст"})
    assert cancel_reason_id({"id": 15, "title": "текст"}) == 15
    source = "\n".join(path.read_text(encoding="utf-8") for path in Path("ozon_connect").glob("*.py"))
    assert "utilization/update" not in source
    assert "/v2/posting/fbs/cancel" not in source


def test_logistics_sheet_is_unchanged_and_not_used():
    assert LogisticsSheet.defaults["entity"] == "customerorder"
    assert LogisticsSheet.defaults["state"] == "ПОДТВЕРЖДЕН / ОЖИДАЕТ СБОРКИ"
    config = Path("config.yaml").read_text(encoding="utf-8")
    block = config.split("logistics_sheet:", 1)[1][:240]
    assert "enabled: true" in block
    assert "state: \"ПОДТВЕРЖДЕН / ОЖИДАЕТ СБОРКИ\"" in block
    source = "\n".join(path.read_text(encoding="utf-8") for path in Path("ozon_connect").glob("*.py"))
    assert "logistics_sheet" not in source
    assert "ПОДТВЕРЖДЕН / ОЖИДАЕТ СБОРКИ" not in source


def _raw(number: str, status: str, substatus: str = "") -> dict:
    return {
        "posting_number": number,
        "status": status,
        "substatus": substatus,
        "in_process_at": "2026-12-01T10:00:00Z",
        "delivery_method": {"warehouse_id": 10},
        "products": [{"offer_id": "ART-1", "sku": 5, "quantity": 1, "price": "10.00", "currency_code": "RUB"}],
    }


def json_row(row) -> str:
    return str(tuple(row))


def test_mapping_refresh_only_when_old_and_throttled_after_failure(tmp_path):
    from types import SimpleNamespace

    from ozon_connect.observe import _refresh_mapping
    from ozon_connect.store import Store

    store = Store(tmp_path / "ozon.sqlite3")
    settings = SimpleNamespace(pilot_account="CCR")
    calls = []

    def execute(_settings, account):
        calls.append(account)
        return {}, 0

    now = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    try:
        assert _refresh_mapping(settings, store, now, execute) == "CCR: карта обновлена"
        store.conn.execute(
            "INSERT INTO import_runs (account_id, started_at, finished_at, status) VALUES ('CCR', ?, ?, 'complete')",
            ("2026-12-21T05:00:00+00:00", "2026-12-21T05:10:00+00:00"),
        )
        assert _refresh_mapping(settings, store, now, execute) == ""
        late = datetime(2026, 12, 21, 17, 11, tzinfo=UTC)
        assert _refresh_mapping(settings, store, late, execute) == "CCR: карта обновлена"
        store.conn.execute(
            "INSERT INTO import_runs (account_id, started_at, status, reason) VALUES ('CCR', ?, 'incomplete', 'x')",
            ("2026-12-21T17:00:00+00:00",),
        )
        assert _refresh_mapping(settings, store, late, execute) == ""
        store.conn.execute(
            "UPDATE import_runs SET started_at = ? WHERE status = 'incomplete'", ("2026-12-21T16:00:00+00:00",),
        )
        assert _refresh_mapping(settings, store, late, execute) == ""
        store.conn.execute("UPDATE import_runs SET finished_at = started_at WHERE status = 'incomplete'")
        assert _refresh_mapping(settings, store, late, execute) == "CCR: карта обновлена"
    finally:
        store.close()
    assert calls == ["CCR", "CCR", "CCR"]

    def broken(_settings, account):
        raise OzonError("нет", "MOYSKLAD_TOKEN")

    store = Store(tmp_path / "other.sqlite3")
    try:
        assert _refresh_mapping(settings, store, now, broken) == "CCR: карта не обновлена MOYSKLAD_TOKEN"
    finally:
        store.close()
