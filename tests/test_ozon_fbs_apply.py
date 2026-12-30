"""Исполнитель FBS. Сеть не используется: поддельный МойСклад по формам docs/moysklad-api."""

from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path

import httpx

from hub.moysklad.client import MoySklad
from ozon_connect.alerts import RedactSecrets, install_redaction, send_alert
from ozon_connect.fbs_apply import COMMENT_MAX, apply_posting, mark_loss, need_by_id, order_comment
from ozon_connect.fbs_events import poll_row, seal
from ozon_connect.fbs_policy import (
    ASSEMBLED_STATE,
    CANCEL_STATE,
    DELIVERED_STATE,
    DELIVERING_STATE,
    NEW_STATE,
)
from ozon_connect.mapping import Link
from ozon_connect.settings import Account, Route, Settings, load_settings
from ozon_connect.store import Store
from tests.fake_moysklad import FakeMoySklad, meta
from tests.test_ozon_connect import _clear

NOW = "2026-12-16T12:00:00Z"
LATER = "2026-12-16T12:05:00Z"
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
ASSEMBLED = "cccccccc-cccc-cccc-cccc-cccccccccccc"
CODE = "ozon-CCR-100-1-1"
OZON_AGENT = {**meta("counterparty", AGENT), "id": AGENT}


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


def _raw(number: str, status: str, products: list[tuple[str, int]] | None = None, substatus: str = "") -> dict:
    return {
        "posting_number": number,
        "status": status,
        "substatus": substatus,
        "in_process_at": "2026-12-01T10:00:00Z",
        "shipment_date": "2026-12-02T10:00:00Z",
        "delivery_method": {"warehouse_id": 10},
        "products": [
            {"offer_id": offer, "sku": 9, "quantity": qty, "price": "100.50", "currency_code": "RUB"}
            for offer, qty in (products or [("ART-1", 2)])
        ],
    }


def _link(offer: str, verified: str = NOW) -> Link:
    return Link(
        offer_id=offer, ozon_product_id="1", ozon_skus=(),
        ms_id=PRODUCT, ms_type="product", ms_article=offer,
        status="matched", reason=None, candidates=(),
        created_at=verified, last_verified_at=verified,
    )


def _prepare(tmp_path, fake, status="awaiting_packaging", products=None, substatus="", verified=NOW):
    path = tmp_path / "ozon.sqlite3"
    settings = _settings(path)
    store = Store(path)
    route = settings.accounts[0].route
    _observe(store, settings, status, products, substatus, NOW)
    store.publish("CCR", store.begin_run("CCR", NOW), [_link("ART-1", verified), _link("ART-2", verified)], [], NOW)
    names = ((NEW, NEW_STATE), (DELIVERING, DELIVERING_STATE), (DELIVERED, DELIVERED_STATE), (CANCEL, CANCEL_STATE),
             (ASSEMBLED, ASSEMBLED_STATE))
    for ident, name in names:
        fake.states["customerorder"].append({
            **meta("state", ident, "customerorder/metadata/states"),
            "id": ident, "name": name, "stateType": "Regular", "color": 1,
        })
    rows = [
        ("organization", route.organization, ORG),
        ("project", route.project, PROJECT),
        ("store", route.store, STORE_ID),
        ("counterparty", route.counterparty, AGENT),
        ("contract", route.contract, CONTRACT),
        ("saleschannel", route.sales_channel, CHANNEL),
        *[("customerorder_state", name, ident) for ident, name in names],
    ]
    store.save_directory([
        {"account_id": "CCR", "role": role, "name": name, "uuid": ident, "status": "matched", "checked_at": NOW}
        for role, name, ident in rows
    ])
    fake.free_stock[(PRODUCT, STORE_ID)] = 10
    return settings, store


def _observe(store, settings, status, products=None, substatus="", at=LATER):
    row = seal("CCR", poll_row("CCR", _raw("100-1-1", status, products, substatus)), at, settings.accounts[0].route)
    return store.record_fbs(row)


def _run(store, settings, fake, *, writes=True, now=NOW, retries=1, owner=None, details=None):
    posting = dict(store.posting("CCR", "100-1-1"))
    ms = MoySklad("test-token", transport=fake.transport(), retries=retries, rps=20)

    async def go():
        try:
            return await apply_posting(
                store, settings, settings.accounts[0], posting, ms, now,
                writes=writes, alert=send_alert, owner=owner, details=details,
            )
        finally:
            await ms.close()

    return asyncio.run(go())


def _posts(fake, entity):
    return sum(1 for method, path in fake.calls if method == "POST" and path == f"entity/{entity}")


def _only(fake, entity):
    docs = list(fake.db[entity].values())
    assert len(docs) == 1
    return docs[0]


def _alerts(store):
    return [row["code"] for row in store.conn.execute("SELECT code FROM fbs_alerts ORDER BY id")]


def test_closed_gate_does_not_post(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        result = _run(store, settings, fake, writes=False)
        alerts = _alerts(store)
    finally:
        store.close()
    assert result["detail"] == "create_order"
    assert not any(method in {"POST", "PUT"} for method, _ in fake.calls)
    assert alerts == []


def test_delivered_reserves_then_ships_once(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        first = _run(store, settings, fake)
        second = _run(store, settings, fake)
    finally:
        store.close()
    assert first["detail"] == second["detail"] == DELIVERED_STATE
    assert _posts(fake, "customerorder") == 1
    assert _posts(fake, "demand") == 1
    order, demand = _only(fake, "customerorder"), _only(fake, "demand")
    assert fake.position_rows(order["id"])[0]["reserve"] == 2
    assert fake.position_rows(order["id"])[0]["price"] == 10050
    assert order["externalCode"] == CODE
    assert order["contract"]["meta"]["href"].endswith(CONTRACT)
    assert order["salesChannel"]["meta"]["href"].endswith(CHANNEL)
    assert demand["applicable"] is True
    assert demand["customerOrder"]["meta"]["href"].endswith(order["id"])
    assert "reserve" not in fake.position_rows(demand["id"])[0]
    assert order["state"]["name"] == DELIVERED_STATE


def test_awaiting_deliver_is_not_a_shipment(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="awaiting_deliver")
    try:
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["detail"] == ASSEMBLED_STATE
    assert fake.db["demand"] == {}
    assert _only(fake, "customerorder")["state"]["name"] == ASSEMBLED_STATE


def test_order_created_but_answer_lost_is_found_by_external_code(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivering")
    fake.drop_after_create["customerorder"] = 1
    fake.drop_after_create["demand"] = 1
    try:
        result = _run(store, settings, fake, retries=3)
    finally:
        store.close()
    assert result["detail"] == DELIVERING_STATE
    assert _posts(fake, "customerorder") == 1
    assert _posts(fake, "demand") == 1
    assert _only(fake, "customerorder")["state"]["name"] == DELIVERING_STATE
    _only(fake, "demand")


def test_uncertain_post_is_searched_before_next_post(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivering")
    fake.fail_posts["demand"] = 1
    try:
        failed = _run(store, settings, fake, retries=3)
        assert failed["phase"] == "uncertain"
        assert _posts(fake, "demand") == 1
        assert store.apply_row("CCR", "100-1-1")["ms_order_id"]
        resumed = _run(store, settings, fake)
    finally:
        store.close()
    assert resumed["detail"] == DELIVERING_STATE
    assert _posts(fake, "customerorder") == 1
    assert len(fake.db["demand"]) == 1


def test_existing_topseller_order_is_not_touched(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    fake.add_order("100-1-1", agent=OZON_AGENT)
    try:
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["detail"] == "topseller_exists"
    assert not any(method in {"POST", "PUT"} for method, _ in fake.calls)


def test_ordinary_documents_with_posting_number_do_not_block(tmp_path):
    """Счётчик МойСклад дал обычному заказу номер вида «отправление + 1», потом Ozon прислал такое отправление."""
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    order = fake.add_order("100-1-1")
    demand = fake.add_demand("100-1-1")
    try:
        result = _run(store, settings, fake)
        alerts = _alerts(store)
    finally:
        store.close()
    assert result["phase"] == "done" and result["detail"] == DELIVERED_STATE
    for entity in ("customerorder", "demand"):
        assert [doc["name"] for doc in fake.db[entity].values() if doc.get("externalCode") == CODE] == ["100-1-1"]
    assert not any(method == "PUT" and doc["id"] in path for doc in (order, demand) for method, path in fake.calls)
    assert alerts == []


def test_topseller_demand_alone_still_blocks(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    fake.add_demand("100-1-1", agent=OZON_AGENT)
    try:
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["detail"] == "topseller_exists"
    assert _posts(fake, "customerorder") == _posts(fake, "demand") == 0


def test_loss_mark_without_known_ozon_agent_treats_same_number_as_foreign(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        mark_loss(settings, "CCR", "100-1-1")
        store.conn.execute("DELETE FROM ms_directory WHERE role = 'counterparty'")
        store.conn.commit()
        fake.add_order("100-1-1")
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["detail"] == "topseller_exists"


def test_number_refused_by_moysklad_is_reported_and_retried(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    fake.taken_names.add("100-1-1")
    try:
        refused = _run(store, settings, fake)
        assert (refused["phase"], refused["detail"]) == ("hold", "name_taken_customerorder")
        assert _alerts(store) == ["NAME_TAKEN"]
        assert fake.db["customerorder"] == {}
        fake.taken_names.clear()
        retried = _run(store, settings, fake)
    finally:
        store.close()
    assert retried["detail"] == DELIVERED_STATE


def test_topseller_race_releases_our_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")

    def topseller(type_, doc):
        if type_ == "customerorder" and doc["externalCode"] == CODE:
            fake.add_order("100-1-1", agent=OZON_AGENT)

    fake.after_create.append(topseller)
    try:
        result = _run(store, settings, fake)
        alerts = _alerts(store)
    finally:
        store.close()
    ours = next(doc for doc in fake.db["customerorder"].values() if doc["externalCode"] == CODE)
    assert result["detail"] == "topseller_race"
    assert fake.position_rows(ours["id"])[0]["reserve"] == 0
    assert fake.db["demand"] == {}
    assert "TOPSELLER" in alerts


def test_shortage_ships_into_minus_without_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered", products=[("ART-1", 1), ("ART-2", 1)])
    fake.free_stock[(PRODUCT, STORE_ID)] = 1
    try:
        result = _run(store, settings, fake)
        alerts = _alerts(store)
    finally:
        store.close()
    order = _only(fake, "customerorder")
    assert need_by_id([{"ms_id": "x", "quantity": 1}, {"ms_id": "x", "quantity": 1}]) == {"x": 2}
    assert result["phase"] == "done"
    assert [row["reserve"] for row in fake.position_rows(order["id"])] == [0, 0]
    assert len(fake.db["demand"]) == 1
    assert alerts == ["STOCK"]


def test_stale_snapshot_and_mapping_block_writes(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        stale = _run(store, settings, fake, now="2026-12-16T12:20:00Z")
        assert stale["detail"] == "snapshot_stale"
    finally:
        store.close()
    fake2 = FakeMoySklad()
    settings2, store2 = _prepare(tmp_path / "b", fake2, status="delivered", verified="2026-12-14T12:00:00Z")
    try:
        old_map = _run(store2, settings2, fake2)
    finally:
        store2.close()
    assert old_map["detail"] == "mapping_stale"
    assert fake.calls == [] and fake2.calls == []


def test_failed_refresh_keeps_published_map(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        store.fail_run(store.begin_run("CCR", NOW), NOW, "incomplete_fetch")
        outcome = _run(store, settings, fake)
    finally:
        store.close()
    assert outcome["detail"] != "mapping_stale"


def test_second_worker_gets_busy(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        assert store.take_lease("CCR", "100-1-1", "other", NOW, "2026-12-16T12:10:00Z")
        busy = _run(store, settings, fake, owner="me")
        store.drop_lease("CCR", "100-1-1", "other")
        done = _run(store, settings, fake, owner="me")
    finally:
        store.close()
    assert busy["phase"] == "busy"
    assert done["phase"] == "done"
    assert _posts(fake, "customerorder") == 1


def test_expired_lease_is_taken_over(tmp_path):
    store = Store(tmp_path / "ozon.sqlite3")
    try:
        assert store.take_lease("CCR", "1", "a", NOW, "2026-12-16T12:10:00Z")
        assert not store.take_lease("CCR", "1", "b", "2026-12-16T12:05:00Z", "2026-12-16T12:15:00Z")
        assert store.take_lease("CCR", "1", "b", "2026-12-16T12:11:00Z", "2026-12-16T12:21:00Z")
    finally:
        store.close()


def test_only_current_owner_renews_lease(tmp_path):
    store = Store(tmp_path / "ozon.sqlite3")
    try:
        assert store.take_lease("CCR", "1", "a", NOW, "2026-12-16T12:10:00Z")
        assert store.renew_lease("CCR", "1", "a", "2026-12-16T12:20:00Z")
        assert not store.take_lease("CCR", "1", "b", "2026-12-16T12:15:00Z", "2026-12-16T12:25:00Z")
        assert store.take_lease("CCR", "1", "b", "2026-12-16T12:21:00Z", "2026-12-16T12:31:00Z")
        assert not store.renew_lease("CCR", "1", "a", "2026-12-16T12:40:00Z")
        store.drop_lease("CCR", "1", "b")
        assert not store.renew_lease("CCR", "1", "a", "2026-12-16T12:40:00Z")
    finally:
        store.close()


def test_cancel_before_shipment_clears_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        assert _observe(store, settings, "cancelled") == "inserted"
        result = _run(store, settings, fake, now=LATER)
        again = _run(store, settings, fake, now=LATER)
    finally:
        store.close()
    order = _only(fake, "customerorder")
    assert result["detail"] == again["detail"] == "cancelled"
    assert order["state"]["name"] == CANCEL_STATE
    assert fake.position_rows(order["id"])[0]["reserve"] == 0
    assert fake.db["demand"] == {}


def test_awaiting_deliver_moves_new_order_to_assembled_only(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        for doc in fake.db["customerorder"].values():
            doc["state"] = {"meta": doc["state"]["meta"]}
        assert _observe(store, settings, "awaiting_deliver") == "inserted"
        result = _run(store, settings, fake, now=LATER)
        again = _run(store, settings, fake, now=LATER)
    finally:
        store.close()
    order = _only(fake, "customerorder")
    assert result["detail"] == ASSEMBLED_STATE
    assert again["detail"] == "order_only"
    assert order["state"]["name"] == ASSEMBLED_STATE
    assert fake.db["demand"] == {}
    assert fake.position_rows(order["id"])[0]["reserve"] > 0


def test_cancel_after_shipment_does_not_undo_stock(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        _run(store, settings, fake)
        assert _observe(store, settings, "cancelled") == "inserted"
        result = _run(store, settings, fake, now=LATER)
    finally:
        store.close()
    assert result["detail"] == "cancel_after_ship"
    assert _only(fake, "demand")["applicable"] is True
    assert not any(method == "PUT" and path.startswith("entity/demand") for method, path in fake.calls)


def test_partial_before_shipment_updates_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, products=[("ART-1", 2)])
    try:
        _run(store, settings, fake)
        assert _observe(store, settings, "awaiting_packaging", [("ART-1", 1)]) == "inserted"
        result = _run(store, settings, fake, now=LATER)
    finally:
        store.close()
    order = _only(fake, "customerorder")
    assert result["detail"] == "order_only"
    assert fake.position_rows(order["id"])[0]["quantity"] == 1
    assert fake.position_rows(order["id"])[0]["reserve"] == 1


def test_partial_after_shipment_does_not_change_demand(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered", products=[("ART-1", 2)])
    try:
        _run(store, settings, fake)
        assert _observe(store, settings, "delivered", [("ART-1", 1)]) == "inserted"
        result = _run(store, settings, fake, now=LATER)
    finally:
        store.close()
    assert result["detail"] == "demand_mismatch:quantity"
    assert fake.position_rows(_only(fake, "demand")["id"])[0]["quantity"] == 2


def test_existing_demand_must_be_applicable_and_linked(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")
    try:
        _run(store, settings, fake)
        demand = _only(fake, "demand")
        demand["applicable"] = False
        draft = _run(store, settings, fake)
        demand["applicable"] = True
        demand["customerOrder"] = meta("customerorder", "cccccccc-cccc-cccc-cccc-cccccccccccc")
        wrong = _run(store, settings, fake)
    finally:
        store.close()
    assert draft["detail"] == "demand_mismatch:not_applicable"
    assert wrong["detail"] == "demand_mismatch:wrong_order"
    assert _posts(fake, "demand") == 1


def test_our_order_with_other_project_is_held(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        _only(fake, "customerorder")["project"] = meta("project", "dddddddd-dddd-dddd-dddd-dddddddddddd")
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["detail"] == "order_mismatch:project"


def test_loss_comment_keeps_staff_text_and_is_not_repeated(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        order = _only(fake, "customerorder")
        order["description"] = "Звонить до 17:00"
        assert mark_loss(settings, "CCR", "100-1-1").endswith("потеря inserted\n")
        first = _run(store, settings, fake, now="2026-12-17T12:00:00Z")
        second = _run(store, settings, fake, now="2026-12-17T12:00:00Z")
    finally:
        store.close()
    text = order["description"]
    assert first["detail"] == second["detail"] == "loss_commented"
    assert text.startswith("Звонить до 17:00\n")
    assert text.count("товар потерян") == 1
    assert fake.db["demand"] == {}


def test_return_does_not_create_documents(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, substatus="posting_returned_to_warehouse")
    try:
        returned = _run(store, settings, fake)
    finally:
        store.close()
    assert returned["detail"] == "return"
    assert _posts(fake, "customerorder") == 0
    assert not any("salesreturn" in path for _, path in fake.calls)


def test_post_is_not_retried_blindly_but_get_is():
    calls = []

    def handler(request):
        calls.append(request.method)
        raise httpx.ReadError("обрыв")

    async def go():
        ms = MoySklad("t", transport=httpx.MockTransport(handler), retries=2, rps=20)
        try:
            try:
                await ms.post("entity/customerorder", {}, retry=False)
            except httpx.ReadError:
                pass
        finally:
            await ms.close()

    asyncio.run(go())
    assert calls == ["POST"]


def test_pilot_needs_topseller_pause(monkeypatch):
    _clear(monkeypatch)
    monkeypatch.setenv("OZON_DRY_RUN", "0")
    monkeypatch.setenv("OZON_PILOT_WRITE", "1")
    monkeypatch.setenv("OZON_PILOT_ACCOUNT", "CCR")
    monkeypatch.setenv("OZON_PILOT_POSTING", "100-1-1")
    assert load_settings().external_writes_allowed is False
    monkeypatch.setenv("OZON_PILOT_TOPSELLER_PAUSED", "1")
    settings = load_settings()
    assert settings.pilot_open("CCR", "100-1-1") is True
    assert settings.pilot_open("CCR", "100-1-2") is False
    monkeypatch.setenv("OZON_DRY_RUN", "1")
    assert load_settings().external_writes_allowed is False


def test_telegram_alert_is_sent_once_without_secrets(tmp_path, monkeypatch):
    _clear(monkeypatch)
    sent = []

    class Dummy:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, json):
            sent.append(json["text"])
            return httpx.Response(200, json={"ok": True})

    monkeypatch.setattr(httpx, "AsyncClient", Dummy)
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_TOKEN", "tg-secret-token")
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_CHAT", "1")
    monkeypatch.setenv("OZON_MOYSKLAD_TOKEN", "ms-secret-token")
    settings = load_settings()
    store = Store(tmp_path / "ozon.sqlite3")
    try:
        for _ in range(2):
            asyncio.run(send_alert(store, settings, "CCR", "1", "STOCK", "ключ ms-secret-token", NOW))
        rows = list(store.conn.execute("SELECT sent FROM fbs_alerts"))
    finally:
        store.close()
    assert len(sent) == 1 and len(rows) == 1 and rows[0]["sent"] == 1
    assert "ms-secret-token" not in sent[0] and "tg-secret-token" not in sent[0]


def test_logs_and_tracebacks_are_redacted():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.addFilter(RedactSecrets(("ms-secret-token", "tg-secret-token")))
    logger = logging.getLogger("ozon_connect.test_redact")
    logger.addHandler(handler)
    logger.propagate = False
    try:
        logger.warning("url https://api.telegram.org/bottg-secret-token/sendMessage")
        try:
            raise RuntimeError("Bearer ms-secret-token")
        except RuntimeError:
            logger.exception("сбой")
    finally:
        logger.removeHandler(handler)
    text = stream.getvalue()
    assert "secret-token" not in text
    assert "RuntimeError" in text
    install_redaction(())
    assert logging.getLogger("httpx").level == logging.WARNING


def test_reserve_is_restored_when_stock_returns(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    fake.free_stock[(PRODUCT, STORE_ID)] = 0
    try:
        first = _run(store, settings, fake)
        again = _run(store, settings, fake)
        empty = fake.position_rows(_only(fake, "customerorder")["id"])[0]["reserve"]
        fake.free_stock[(PRODUCT, STORE_ID)] = 5
        restored = _run(store, settings, fake)
    finally:
        store.close()
    order = _only(fake, "customerorder")
    assert first["detail"] == again["detail"] == "order_only" and empty == 0
    assert restored["detail"] == "order_only"
    assert fake.position_rows(order["id"])[0]["reserve"] == 2


def test_lost_lease_stops_before_write(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivered")

    try:
        store.renew_lease = lambda *args: False
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result == {"posting_number": "100-1-1", "phase": "busy", "detail": "lease_lost"}
    assert _posts(fake, "customerorder") == 0


def test_unsent_alert_is_retried(tmp_path, monkeypatch):
    _clear(monkeypatch)
    answers = [500, 200, 200]
    sent = []

    class Dummy:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def post(self, url, json):
            sent.append(json["text"])
            return httpx.Response(answers.pop(0), json={})

    monkeypatch.setattr(httpx, "AsyncClient", Dummy)
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_TOKEN", "tg-secret-token")
    monkeypatch.setenv("OZON_ALERT_TELEGRAM_CHAT", "1")
    settings = load_settings()
    store = Store(tmp_path / "ozon.sqlite3")
    try:
        for _ in range(3):
            asyncio.run(send_alert(store, settings, "CCR", "1", "STOCK", "мало", NOW))
        rows = list(store.conn.execute("SELECT sent FROM fbs_alerts"))
    finally:
        store.close()
    assert len(sent) == 2
    assert [row["sent"] for row in rows] == [1]


def test_interrupted_directory_migration_reopens(tmp_path):
    import sqlite3

    path = tmp_path / "ozon.sqlite3"
    Store(path).close()
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        DROP TABLE ms_directory;
        CREATE TABLE ms_directory (
            account_id TEXT NOT NULL, role TEXT NOT NULL, name TEXT NOT NULL,
            uuid TEXT NOT NULL, status TEXT NOT NULL, checked_at TEXT NOT NULL,
            PRIMARY KEY (account_id, role, name),
            CHECK (role IN ('organization', 'project', 'store', 'customerorder_state'))
        );
        CREATE TABLE ms_directory_new (x TEXT);
        """
    )
    conn.close()
    store = Store(path)
    try:
        sql = store.conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'ms_directory'"
        ).fetchone()[0]
    finally:
        store.close()
    assert "counterparty" in sql


def test_later_snapshot_does_not_clear_loss(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivering")
    try:
        mark_loss(settings, "CCR", "100-1-1")
        store.close()
        store = Store(settings.database_path)
        assert _observe(store, settings, "delivering", at="2099-01-01T00:00:00Z") in {"note", "duplicate"}
        row = seal("CCR", poll_row("CCR", _raw("100-1-1", "delivering"), "UNFULFILLED"),
                   "2099-01-02T00:00:00Z", settings.accounts[0].route)
        assert store.record_fbs(row) == "note"
        outcome = store.posting("CCR", "100-1-1")["outcome"]
    finally:
        store.close()
    assert outcome == "loss"


def test_loss_with_topseller_document_releases_our_reserve(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    try:
        _run(store, settings, fake)
        mark_loss(settings, "CCR", "100-1-1")
        store.conn.execute("DELETE FROM mappings")
        store.conn.commit()
        fake.add_order("100-1-1", agent=OZON_AGENT)
        result = _run(store, settings, fake)
    finally:
        store.close()
    ours = next(doc for doc in fake.db["customerorder"].values() if doc["externalCode"] == CODE)
    row = fake.position_rows(ours["id"])[0]
    assert result["detail"] == "topseller_exists"
    assert (row["reserve"], row["quantity"], row["price"]) == (0, 2, 10050)
    assert not any(method == "PUT" and path == f"entity/customerorder/{ours['id']}" for method, path in fake.calls)
    assert "товар потерян" not in (ours.get("description") or "")


def test_account_mode_writes_only_postings_from_since(tmp_path):
    from dataclasses import replace

    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    gate = dict(dry_run=False, pilot_write=True, pilot_account="CCR", pilot_topseller_paused=True)
    late = replace(settings, write_since="2026-12-02T00:00:00+03:00", **gate)
    early = replace(settings, write_since="2026-12-01T12:00:00+03:00", **gate)
    try:
        closed = _run(store, late, fake, writes=None)
        assert closed["detail"] == "create_order"
        assert not any(m in {"POST", "PUT"} for m, _ in fake.calls)
        opened = _run(store, early, fake, writes=None)
    finally:
        store.close()
    assert opened["detail"] == "order_only"
    assert _posts(fake, "customerorder") == 1


def test_account_mode_settings(monkeypatch):
    import pytest

    from ozon_connect.errors import OzonError

    _clear(monkeypatch)
    for key, value in {
        "OZON_DRY_RUN": "0", "OZON_PILOT_WRITE": "1", "OZON_PILOT_ACCOUNT": "CCR",
        "OZON_WRITE_SINCE": "2026-12-21T00:00:00+03:00",
    }.items():
        monkeypatch.setenv(key, value)
    assert load_settings().external_writes_allowed is False
    monkeypatch.setenv("OZON_PILOT_TOPSELLER_PAUSED", "1")
    settings = load_settings()
    assert settings.pilot_open("CCR", "1-1-1", "2026-12-20T21:00:00Z") is True
    assert settings.pilot_open("CCR", "1-1-1", "2026-12-20T20:59:59Z") is False
    assert settings.pilot_open("CCR", "1-1-1", "") is False
    assert settings.pilot_open("RUBY", "1-1-1", "2026-12-22T00:00:00Z") is False
    monkeypatch.setenv("OZON_WRITE_SINCE", "2026-12-21")
    with pytest.raises(OzonError):
        load_settings()


def test_write_modes_are_exclusive(monkeypatch):
    import pytest

    from ozon_connect.errors import OzonError
    from ozon_connect.settings import Settings

    _clear(monkeypatch)
    for key, value in {
        "OZON_DRY_RUN": "0", "OZON_PILOT_WRITE": "1", "OZON_PILOT_ACCOUNT": "CCR",
        "OZON_PILOT_TOPSELLER_PAUSED": "1", "OZON_PILOT_POSTING": "1-1-1",
        "OZON_WRITE_SINCE": "2026-12-21T00:00:00+03:00",
    }.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(OzonError):
        load_settings()
    monkeypatch.delenv("OZON_WRITE_SINCE")
    single = load_settings()
    assert single.pilot_open("CCR", "1-1-1", "2026-01-01T00:00:00Z") is True
    assert single.pilot_open("CCR", "2-2-2", "2026-12-22T00:00:00Z") is False
    both = Settings(**{**single.__dict__, "write_since": "2026-12-21T00:00:00+03:00"})
    assert both.external_writes_allowed is False


LIVE_POSTING = {
    "analytics_data": {"region": "", "city": "", "payment_type_group_name": "Банковская карта", "is_legal": True},
    "barcodes": {"upper_barcode": "851852193612000", "lower_barcode": "851852193612000"},
    "shipment_date": "2026-12-21T12:59:00Z",
    "products": [{"offer_id": "ALTAYMOUNTH500", "name": "Алтайский травяной чай Tea Dealer, 500 г",
                  "price": "1802.0000", "quantity": 1}],
}


def test_order_comment_matches_topseller_template_without_empty_lines():
    assert order_comment("CCR", "0298554874-0014-4", LIVE_POSTING) == (
        "ОЗОН ФБС CCR — отправление 0298554874-0014-4\n"
        "ALTAYMOUNTH500 — артикул товара\n"
        "1802.00 — цена товара\n"
        "Алтайский травяной чай Tea Dealer, 500 г — имя товара\n"
        "1 — количество товара\n"
        "1802.00 — сумма заказа\n"
        "2026-12-21 — дата отгрузки\n"
        "851852193612000 — верхний баркод наклейки\n"
        "851852193612000 — нижний баркод наклейки\n"
        "Банковская карта — тип оплаты\n"
        "юрлицо — покупатель"
    )


def test_new_order_gets_comment_and_ozon_failure_does_not_block(tmp_path):
    async def ok(number):
        return LIVE_POSTING

    async def broken(number):
        raise OSError("ozon down")

    for details, expected in ((ok, "ALTAYMOUNTH500 — артикул товара"), (broken, None)):
        fake = FakeMoySklad()
        settings, store = _prepare_dir(tmp_path, details.__name__, fake)
        try:
            assert _run(store, settings, fake, details=details)["phase"] == "done"
        finally:
            store.close()
        description = _only(fake, "customerorder").get("description")
        assert (expected in description) if expected else not description


def _prepare_dir(tmp_path, name, fake):
    folder = tmp_path / name
    folder.mkdir()
    return _prepare(folder, fake)


def test_long_comment_drops_items_not_tail_and_leaves_room_for_loss():
    posting = {**LIVE_POSTING, "products": [
        {"offer_id": f"ART-{i}", "name": "Ч" * 300, "price": "1", "quantity": 1} for i in range(20)
    ]}
    text = order_comment("CCR", "1-1-1", posting)
    assert len(text) <= COMMENT_MAX
    assert "ещё товаров:" in text and text.endswith("юрлицо — покупатель")
    assert "20.00 — сумма заказа" in text


def test_empty_contract_creates_order_without_contract(tmp_path):
    from dataclasses import replace

    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake)
    account = settings.accounts[0]
    settings = replace(settings, accounts=(replace(account, route=replace(account.route, contract="")),))
    try:
        result = _run(store, settings, fake)
    finally:
        store.close()
    assert result["phase"] == "done"
    assert not _only(fake, "customerorder").get("contract")
