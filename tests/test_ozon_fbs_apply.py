"""Исполнитель FBS. Сеть не используется: поддельный МойСклад."""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx

from hub.moysklad.client import MoySklad
from ozon_connect.alerts import send_alert
from ozon_connect.fbs_apply import apply_posting
from ozon_connect.fbs_events import poll_row, seal
from ozon_connect.fbs_policy import CANCEL_STATE, DELIVERED_STATE, DELIVERING_STATE, NEW_STATE
from ozon_connect.mapping import Link
from ozon_connect.settings import Account, Route, Settings, load_settings
from ozon_connect.store import Store
from tests.fake_moysklad import FakeMoySklad, meta
from tests.test_ozon_connect import _clear

NOW = "2026-12-16T12:00:00Z"
ORG = "11111111-1111-1111-1111-111111111111"
PROJECT = "22222222-2222-2222-2222-222222222222"
STORE_ID = "33333333-3333-3333-3333-333333333333"
AGENT = "44444444-4444-4444-4444-444444444444"
CONTRACT = "55555555-5555-5555-5555-555555555555"
CHANNEL = "66666666-6666-6666-6666-666666666666"
PRODUCT = "77777777-7777-7777-7777-777777777777"
NEW = "88888888-8888-8888-8888-888888888888"
DELIVERING = "99999999-9999-9999-9999-999999999999"
DELIVERED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CANCEL = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"


def _settings(path: Path) -> Settings:
    route = Route(
        "ИП Краснояров Данил Сергеевич",
        "OZON FBS CCR",
        "К 49 (СКЛАД ГОТОВАЯ ПРОДУКЦИЯ)",
        (("10", "К 49 (СКЛАД ГОТОВАЯ ПРОДУКЦИЯ)"),),
        'ООО "ИНТЕРНЕТ РЕШЕНИЯ" ПЕРЕМЕЩНИЕ  $',
        "25/30 1111",
        "FBS OZON CCR",
    )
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


def _raw(number: str, status: str, quantity: int = 2, substatus: str = "") -> dict:
    return {
        "posting_number": number,
        "status": status,
        "substatus": substatus,
        "in_process_at": "2026-12-01T10:00:00Z",
        "shipment_date": "2026-12-02T10:00:00Z",
        "delivery_method": {"warehouse_id": 10},
        "products": [{
            "offer_id": "ART-1",
            "sku": 9,
            "quantity": quantity,
            "price": "100.50",
            "currency_code": "RUB",
        }],
    }


def _prepare(tmp_path, fake: FakeMoySklad, number: str = "100-1-1", status: str = "awaiting_packaging", quantity: int = 2, substatus: str = ""):
    path = tmp_path / "ozon.sqlite3"
    settings = _settings(path)
    store = Store(path)
    route = settings.accounts[0].route
    row = seal("CCR", poll_row("CCR", _raw(number, status, quantity, substatus)), NOW, route)
    assert store.record_fbs(row) == "inserted"
    store.publish(
        "CCR",
        store.begin_run("CCR", NOW),
        [Link(
            offer_id="ART-1", ozon_product_id="1", ozon_skus=(),
            ms_id=PRODUCT, ms_type="product", ms_article="ART-1",
            status="matched", reason=None, candidates=(),
            created_at=NOW, last_verified_at=NOW,
        )],
        [],
        NOW,
    )
    names = (
        (NEW, NEW_STATE),
        (DELIVERING, DELIVERING_STATE),
        (DELIVERED, DELIVERED_STATE),
        (CANCEL, CANCEL_STATE),
    )
    for ident, name in names:
        fake.states["customerorder"].append({
            **meta("state", ident, "customerorder/metadata/states"),
            "id": ident, "name": name, "stateType": "Regular", "color": 1,
        })
    store.save_directory([
        {"account_id": "CCR", "role": "organization", "name": route.organization, "uuid": ORG, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "project", "name": route.project, "uuid": PROJECT, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "store", "name": route.store, "uuid": STORE_ID, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "counterparty", "name": route.counterparty, "uuid": AGENT, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "contract", "name": route.contract, "uuid": CONTRACT, "status": "matched", "checked_at": NOW},
        {"account_id": "CCR", "role": "saleschannel", "name": route.sales_channel, "uuid": CHANNEL, "status": "matched", "checked_at": NOW},
        *[{"account_id": "CCR", "role": "customerorder_state", "name": name, "uuid": ident, "status": "matched", "checked_at": NOW} for ident, name in names],
    ])
    fake.free_stock[(PRODUCT, STORE_ID)] = 10
    return settings, store


def _client(fake: FakeMoySklad) -> MoySklad:
    return MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)


def _posts(fake: FakeMoySklad, entity: str) -> int:
    return sum(1 for method, path in fake.calls if method == "POST" and path == f"entity/{entity}")


def _run(store, settings, fake, *, writes: bool, number: str = "100-1-1"):
    posting = dict(store.posting("CCR", number))
    ms = _client(fake)

    async def go():
        try:
            return await apply_posting(
                store, settings, settings.accounts[0], posting, ms, NOW,
                writes=writes, alert=send_alert,
            )
        finally:
            await ms.close()

    return asyncio.run(go())


def test_closed_gate_does_not_post(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        result = _run(store, settings, fake, writes=False)
    finally:
        store.close()
    assert result["phase"] == "blocked"
    assert result["detail"] == "create_order"
    assert _posts(fake, "customerorder") == 0
    assert _posts(fake, "demand") == 0


def test_delivered_reserves_then_ships_once(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        first = _run(store, settings, fake, writes=True)
        second = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert first["phase"] == "done"
    assert second["detail"] == DELIVERED_STATE
    assert _posts(fake, "customerorder") == 1
    assert _posts(fake, "demand") == 1
    order = next(iter(fake.db["customerorder"].values()))
    demand = next(iter(fake.db["demand"].values()))
    assert order["positions"][0]["reserve"] == 2
    assert order["positions"][0]["price"] == 10050
    assert order["externalCode"] == "ozon:CCR:100-1-1"
    assert demand["applicable"] is True
    assert demand["customerOrder"]["meta"]["href"].endswith(order["id"])
    assert "reserve" not in demand["positions"][0]
    assert order["state"]["name"] == DELIVERED_STATE
    assert demand.get("state") is None


def test_demand_failure_resumes_without_second_order(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivering")
    fake.fail_posts["demand"] = 1
    try:
        failed = _run(store, settings, fake, writes=True)
        assert failed["phase"] == "failed"
        assert len(fake.db["customerorder"]) == 1
        assert fake.db["demand"] == {}
        saved = store.apply_row("CCR", "100-1-1")
        assert saved["ms_order_id"]
        resumed = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert resumed["phase"] == "done"
    assert len(fake.db["customerorder"]) == 1
    assert len(fake.db["demand"]) == 1
    assert next(iter(fake.db["customerorder"].values()))["state"]["name"] == DELIVERING_STATE


def test_existing_topseller_order_is_not_touched(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    fake.add_order("100-1-1")
    try:
        result = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert result["detail"] == "topseller_exists"
    assert _posts(fake, "customerorder") == 0
    assert _posts(fake, "demand") == 0


def test_short_stock_keeps_order_without_shipment(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    fake.free_stock[(PRODUCT, STORE_ID)] = 0
    try:
        result = _run(store, settings, fake, writes=True)
        alerts = list(store.conn.execute("SELECT code, sent FROM fbs_alerts"))
    finally:
        store.close()
    assert result["detail"] == "stock_short"
    order = next(iter(fake.db["customerorder"].values()))
    assert order["positions"][0]["reserve"] == 0
    assert fake.db["demand"] == {}
    assert alerts[0]["code"] == "STOCK"
    assert alerts[0]["sent"] == 0


def test_cancel_before_shipment_clears_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake, writes=True)
        later = seal(
            "CCR", poll_row("CCR", _raw("100-1-1", "cancelled")), "2026-12-16T13:00:00Z",
            settings.accounts[0].route,
        )
        assert store.record_fbs(later) == "inserted"
        result = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    order = next(iter(fake.db["customerorder"].values()))
    assert result["detail"] == "cancelled"
    assert order["state"]["name"] == CANCEL_STATE
    assert order["positions"][0]["reserve"] == 0
    assert fake.db["demand"] == {}


def test_cancel_after_shipment_does_not_undo_stock(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        _run(store, settings, fake, writes=True)
        later = seal(
            "CCR", poll_row("CCR", _raw("100-1-1", "cancelled")), "2026-12-16T13:00:00Z",
            settings.accounts[0].route,
        )
        assert store.record_fbs(later) == "inserted"
        result = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert result["detail"] == "cancel_after_ship"
    assert next(iter(fake.db["demand"].values()))["applicable"] is True
    assert not any(method == "PUT" and path.startswith("entity/demand") for method, path in fake.calls)


def test_return_and_loss_do_not_create_documents(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, substatus="posting_returned_to_warehouse")
    try:
        returned = _run(store, settings, fake, writes=True)
        store.conn.execute(
            "UPDATE fbs_postings SET outcome = 'loss', status = '' WHERE posting_number = '100-1-1'"
        )
        store.conn.commit()
        lost = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert returned["detail"] == "return"
    assert lost["detail"] == "loss"
    assert _posts(fake, "customerorder") == 0
    assert not any("salesreturn" in path for _, path in fake.calls)


def test_partial_after_shipment_does_not_change_demand(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered", quantity=2)
    try:
        _run(store, settings, fake, writes=True)
        later = seal(
            "CCR", poll_row("CCR", _raw("100-1-1", "delivered", quantity=1)),
            "2026-12-16T13:00:00Z", settings.accounts[0].route,
        )
        assert store.record_fbs(later) == "inserted"
        result = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    assert result["detail"] == "partial_after_ship"
    assert next(iter(fake.db["demand"].values()))["positions"][0]["quantity"] == 2


def test_partial_before_shipment_updates_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, quantity=2)
    try:
        _run(store, settings, fake, writes=True)
        later = seal(
            "CCR", poll_row("CCR", _raw("100-1-1", "awaiting_packaging", quantity=1)),
            "2026-12-16T13:00:00Z", settings.accounts[0].route,
        )
        assert store.record_fbs(later) == "inserted"
        result = _run(store, settings, fake, writes=True)
    finally:
        store.close()
    order = next(iter(fake.db["customerorder"].values()))
    assert result["detail"] == "order_only"
    assert order["positions"][0]["quantity"] == 1
    assert order["positions"][0]["reserve"] == 1
    assert len(fake.db["customerorder"]) == 1


def test_pilot_flags_and_telegram(tmp_path, monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OZON_DRY_RUN", "0")
    monkeypatch.setenv("OZON_PILOT_WRITE", "1")
    monkeypatch.setenv("OZON_PILOT_ACCOUNT", "CCR")
    monkeypatch.setenv("OZON_PILOT_POSTING", "100-1-1")
    settings = load_settings()
    assert settings.external_writes_allowed is True
    assert settings.pilot_open("CCR", "100-1-1") is True
    assert settings.pilot_open("CCR", "100-1-2") is False
    monkeypatch.setenv("OZON_DRY_RUN", "1")
    assert load_settings().external_writes_allowed is False

    sent = {}

    class Dummy:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, json):
            sent["url"] = url
            sent["text"] = json["text"]
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", Dummy)
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_TOKEN", "test-telegram-token")
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_CHAT", "1")
    alert_settings = load_settings()
    store = Store(tmp_path / "ozon.sqlite3")
    try:
        asyncio.run(send_alert(store, alert_settings, "CCR", "100-1-1", "STOCK", "не хватает", NOW))
        row = store.conn.execute("SELECT sent, message FROM fbs_alerts").fetchone()
    finally:
        store.close()
    assert row["sent"] == 1
    assert "test-telegram-token" not in row["message"]
    assert "test-telegram-token" not in sent["text"]
    assert sent["url"].endswith("/sendMessage")
