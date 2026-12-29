"""FBO → МойСклад. Сеть не используется: Ozon подменён функцией, МойСклад поддельный."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime

from hub.moysklad.client import MoySklad
from ozon_connect.alerts import send_alert
from ozon_connect.fbo import apply_account, fbo_code, fbo_once, pull_fbo
from ozon_connect.mapping import Link
from ozon_connect.settings import Account, Route, Settings
from ozon_connect.store import Store
from tests.fake_moysklad import FakeMoySklad, meta

NOW = "2026-12-20T12:00:00Z"
MOMENT = datetime(2026, 12, 20, 12, tzinfo=UTC)
ORG = "11111111-1111-1111-1111-111111111111"
PROJECT = "22222222-2222-2222-2222-222222222222"
STORE_ID = "33333333-3333-3333-3333-333333333333"
AGENT = "44444444-4444-4444-4444-444444444444"
CHANNEL = "66666666-6666-6666-6666-666666666666"
PRODUCT = "77777777-7777-7777-7777-777777777777"
NUMBER = "500-1-1"
ROUTE = Route(
    organization="ИП Краснояров Данил Сергеевич",
    project="OZON FBS CCR",
    store="К 49 (СКЛАД ГОТОВАЯ ПРОДУКЦИЯ)",
    counterparty='ООО "ИНТЕРНЕТ РЕШЕНИЯ" ПЕРЕМЕЩНИЕ  $',
    fbo_project="OZON FBO CCR",
    fbo_store="CCR FBO / склад для всех перемещений",
    fbo_sales_channel="FBO OZON CCR",
)


def _settings(path, *, dry_run=False, since="2026-12-01T00:00:00+03:00") -> Settings:
    return Settings(
        database_path=path, dry_run=dry_run, fbs_enabled=False, fbo_enabled=True,
        moysklad_token="", moysklad_rps=None,
        accounts=(Account("CCR", "client", "key", ROUTE),), port=8080, fbo_since=since,
    )


def _posting(status: str, number: str = NUMBER, at: str = "2026-12-10T10:00:00Z") -> dict:
    return {
        "posting_number": number,
        "status": status,
        "in_process_at": at,
        "products": [{
            "offer_id": "ART-1", "sku": 9, "quantity": 2, "name": "Кофе",
            "price": {"amount": "450.50", "currency": "RUB"},
        }],
    }


def _poster(*postings):
    def post(body):
        assert body["filter"]["since"] < body["filter"]["to"]
        assert body["with"]["financial_data"] is False
        found = [p for p in postings if body["filter"]["since"] <= p["in_process_at"] < body["filter"]["to"]]
        return {"postings": found, "has_next": False, "cursor": ""}
    return post


NEW_STATE = "Ожидает сборки  озон / фбо/"
READY_STATE = "Готов к отгрузке / ФБО /"
DELIVERING_STATE = "Доставляется озон ФБО"
DELIVERED_STATE = "ДОСТАВЛЕН / ОЗОН"
CANCEL_STATE = "ОТМЕНЕН / ФБО"
RETURN_STATE = "ВОЗВРАТ / ФБО"
LOST_STATE = "ПОТЕРЯЛИ / ФБО /"
OZON_AGENT = {**meta("counterparty", AGENT), "id": AGENT}


def _fake() -> FakeMoySklad:
    fake = FakeMoySklad()
    for ident, name in (
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa1", NEW_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa2", DELIVERING_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa3", DELIVERED_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa4", CANCEL_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa5", READY_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa6", RETURN_STATE),
        ("aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaa7", LOST_STATE),
    ):
        fake.states["customerorder"].append({
            **meta("state", ident, "customerorder/metadata/states"),
            "id": ident, "name": name, "stateType": "Regular", "color": 1,
        })
    fake.free_stock[(PRODUCT, STORE_ID)] = 100
    return fake


def _store(tmp_path) -> Store:
    store = Store(tmp_path / "ozon.sqlite3")
    link = Link(
        offer_id="ART-1", ozon_product_id="1", ozon_skus=(), ms_id=PRODUCT, ms_type="product",
        ms_article="ART-1", status="matched", reason=None, candidates=(),
        created_at=NOW, last_verified_at=NOW,
    )
    store.publish("CCR", store.begin_run("CCR", NOW), [link], [], NOW)
    rows = [
        ("organization", ROUTE.organization, ORG),
        ("project", ROUTE.fbo_project, PROJECT),
        ("store", ROUTE.fbo_store, STORE_ID),
        ("counterparty", ROUTE.counterparty, AGENT),
        ("saleschannel", ROUTE.fbo_sales_channel, CHANNEL),
    ]
    store.save_directory([
        {"account_id": "CCR", "role": r, "name": n, "uuid": u, "status": "matched", "checked_at": NOW}
        for r, n, u in rows
    ])
    return store


def _pass(settings, store, fake, *postings) -> list[dict]:
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(*postings), since=settings.fbo_since)

    async def go():
        ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)
        try:
            return await apply_account(settings, store, settings.accounts[0], ms, NOW)
        finally:
            await ms.close()

    return asyncio.run(go())


def _posts(fake) -> list[str]:
    return [path for method, path in fake.calls if method in ("POST", "PUT")]


def test_dry_run_reads_but_never_writes(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3", dry_run=True)
    result = _pass(settings, store, fake, _posting("delivered"))
    assert [(r["phase"], r["detail"]) for r in result] == [("dry_run", "create_order")]
    assert _posts(fake) == []


def test_new_posting_creates_order_with_reserve_on_fbo_store(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    result = _pass(settings, store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done" and result[0]["detail"] == "order"
    order = fake.db["customerorder"][result[0]["ms_order_id"]]
    assert order["name"] == NUMBER
    assert order["externalCode"] == fbo_code("CCR", NUMBER)
    assert order["store"]["meta"]["href"].endswith(STORE_ID)
    assert order["project"]["meta"]["href"].endswith(PROJECT)
    assert order["salesChannel"]["meta"]["href"].endswith(CHANNEL)
    assert order["state"]["name"] == READY_STATE
    [position] = fake.position_rows(order["id"])
    assert (position["quantity"], position["reserve"], position["price"]) == (2, 2, 45050)
    assert fake.db["demand"] == {}


def test_delivered_creates_demand_once(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    moving = _pass(settings, store, fake, _posting("delivering"))
    assert moving[0]["detail"] == "delivering"
    [demand] = fake.db["demand"].values()
    assert demand["customerOrder"]["meta"]["href"].endswith(moving[0]["ms_order_id"])
    assert demand["store"]["meta"]["href"].endswith(STORE_ID)
    assert demand["applicable"] is True
    assert fake.db["customerorder"][moving[0]["ms_order_id"]]["state"]["name"] == DELIVERING_STATE
    result = _pass(settings, store, fake, _posting("delivered"))
    assert result[0]["detail"] == "delivered"
    assert fake.db["customerorder"][result[0]["ms_order_id"]]["state"]["name"] == DELIVERED_STATE
    assert _pass(settings, store, fake, _posting("delivered")) == []
    assert len(fake.db["customerorder"]) == 1 and len(fake.db["demand"]) == 1


def test_first_seen_delivered_gets_order_and_demand(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert result[0]["detail"] == "delivered"
    assert fake.db["customerorder"][result[0]["ms_order_id"]]["state"]["name"] == DELIVERED_STATE
    assert len(fake.db["customerorder"]) == 1 and len(fake.db["demand"]) == 1


def test_cancel_releases_reserve(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert (result[0]["phase"], result[0]["detail"]) == ("done", "cancelled")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == CANCEL_STATE
    assert fake.db["demand"] == {}


def test_cancel_without_order_creates_nothing(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("cancelled"))
    assert result[0]["phase"] == "skip"
    assert _posts(fake) == []


def test_postings_before_since_are_left_alone(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    old = _posting("delivered", "400-1-1", "2026-11-25T10:00:00Z")
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, old)
    assert result == [] and _posts(fake) == []


def test_without_since_nothing_is_written(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3", since="")
    assert settings.fbo_writes_allowed is False
    assert _pass(settings, store, fake, _posting("delivered")) == []
    assert _posts(fake) == []


def test_unmapped_article_blocks(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    posting = _posting("delivered")
    posting["products"][0]["offer_id"] = "NEW-9"
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, posting)
    assert (result[0]["phase"], result[0]["detail"]) == ("blocked", "unmapped:NEW-9")
    assert _posts(fake) == []


def test_missing_fbo_store_in_directory_blocks(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    store.conn.execute("DELETE FROM ms_directory WHERE role = 'store'")
    store.conn.commit()
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert result[0]["detail"] == "directory:store"
    assert _posts(fake) == []


def test_dropped_connection_after_create_does_not_duplicate(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    fake.drop_after_create["customerorder"] = 1
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done"
    assert len(fake.db["customerorder"]) == 1


def test_failed_post_retries_next_pass(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    fake.fail_posts["customerorder"] = 1
    assert _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["phase"] == "failed"
    assert _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["phase"] == "done"
    assert len(fake.db["customerorder"]) == 1


def test_fbo_once_skips_account_without_fbo_route(tmp_path):
    settings = _settings(tmp_path / "ozon.sqlite3")
    settings = replace(settings, accounts=(Account("CCR", "c", "k", replace(ROUTE, fbo_store="")),))
    store = Store(tmp_path / "ozon.sqlite3")
    assert fbo_once(settings, store, MOMENT, poster=_poster()) == ["FBO: нет кабинета с маршрутом FBO"]


def test_settings_read_fbo_route(monkeypatch):
    from ozon_connect.settings import load_settings
    from tests.test_ozon_connect import _clear

    _clear(monkeypatch)
    monkeypatch.setenv("OZON_FBO_ENABLED", "1")
    monkeypatch.setenv("OZON_DRY_RUN", "0")
    monkeypatch.setenv("OZON_FBO_SINCE", "2026-12-21T00:00:00+03:00")
    monkeypatch.setenv("OZON_ACCOUNTS", "CCR")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_CLIENT_ID", "c")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_API_KEY", "k")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_ORGANIZATION", ROUTE.organization)
    monkeypatch.setenv("OZON_ACCOUNT_CCR_COUNTERPARTY", ROUTE.counterparty)
    monkeypatch.setenv("OZON_ACCOUNT_CCR_FBO_PROJECT", ROUTE.fbo_project)
    monkeypatch.setenv("OZON_ACCOUNT_CCR_FBO_STORE", ROUTE.fbo_store)
    settings = load_settings()
    assert settings.accounts[0].route.fbo_ready
    assert settings.fbo_writes_allowed
    assert settings.fbo_open("2026-12-21T09:00:00+03:00")
    assert not settings.fbo_open("2026-12-20T23:59:00+03:00")
    assert settings.fbo_state_new == "Ожидает сборки  озон / фбо/"
    assert settings.fbo_state_ready == "Готов к отгрузке / ФБО /"
    assert settings.fbo_state_delivering == "Доставляется озон ФБО"
    assert settings.fbo_state_cancel == "ОТМЕНЕН / ФБО"
    assert settings.fbo_state_return == "ВОЗВРАТ / ФБО"


def test_missing_delivered_state_holds_after_demand(tmp_path):
    fake, store = FakeMoySklad(), _store(tmp_path)
    fake.free_stock[(PRODUCT, STORE_ID)] = 100
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert result[0]["phase"] == "blocked" and result[0]["detail"].startswith("state:")
    assert fake.db["customerorder"] == {} and fake.db["demand"] == {}


def test_open_posting_older_than_30_days_is_still_reread(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3", since="2026-10-01T00:00:00+03:00")
    old = _posting("delivering", at="2026-10-05T10:00:00Z")
    _pass(settings, store, fake, old)
    old["status"] = "delivered"
    result = _pass(settings, store, fake, old)
    assert result[0]["detail"] == "delivered"


def test_first_pass_reads_from_since(tmp_path):
    store = _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3", since="2026-10-01T00:00:00+03:00")
    count = pull_fbo(store, settings.accounts[0], MOMENT, _poster(_posting("delivered", at="2026-10-05T10:00:00Z")),
                     since=settings.fbo_since)
    assert count == 1


def test_busy_lease_skips_posting(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    store.take_lease("CCR", "fbo:" + NUMBER, "other", NOW, "2026-12-20T12:10:00Z")
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert result == [{"posting_number": NUMBER, "phase": "busy", "detail": "lease"}]
    assert _posts(fake) == []


def test_stale_article_map_blocks_writes(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(_posting("delivered")))

    async def go():
        ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)
        try:
            return await apply_account(settings, store, settings.accounts[0], ms, "2026-12-22T12:00:00Z")
        finally:
            await ms.close()

    assert asyncio.run(go())[0]["detail"] == "snapshot_stale"
    assert _posts(fake) == []


def test_posting_number_with_filter_syntax_is_rejected(tmp_path):
    import pytest

    from ozon_connect.errors import OzonError
    from ozon_connect.fbo import fbo_row

    with pytest.raises(OzonError):
        fbo_row(_posting("delivered", number="1-1-1;externalCode=x"))


def test_v3_quantity_as_string_is_read(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    posting = _posting("awaiting_deliver")
    posting["products"][0]["quantity"] = "3"
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, posting)
    [position] = fake.position_rows(result[0]["ms_order_id"])
    assert position["quantity"] == 3


def _apply_at(settings, store, fake, now):
    async def go():
        ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)
        try:
            return await apply_account(settings, store, settings.accounts[0], ms, now)
        finally:
            await ms.close()

    return asyncio.run(go())


def test_stale_map_still_releases_reserve_on_cancel(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["ms_order_id"]
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(_posting("cancelled")), since=settings.fbo_since)
    result = _apply_at(settings, store, fake, "2026-12-22T12:00:00Z")
    assert result[0]["detail"] == "cancelled"
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]


def test_earlier_since_is_backfilled(tmp_path):
    store = _store(tmp_path)
    late = _settings(tmp_path / "ozon.sqlite3", since="2026-12-01T00:00:00+03:00")
    old = _posting("delivered", "300-1-1", "2026-10-05T10:00:00Z")
    pull_fbo(store, late.accounts[0], MOMENT, _poster(_posting("delivered"), old), since=late.fbo_since)
    assert [r["posting_number"] for r in store.fbo_postings("CCR")] == [NUMBER]
    pull_fbo(store, late.accounts[0], MOMENT, _poster(_posting("delivered"), old), since="2026-10-01T00:00:00+03:00")
    assert {r["posting_number"] for r in store.fbo_postings("CCR")} == {NUMBER, "300-1-1"}


def test_failed_import_does_not_block_with_fresh_map(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    store.fail_run(store.begin_run("CCR", NOW), NOW, "boom")
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done"


def test_foreign_ozon_order_is_not_duplicated(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    fake.add_order(NUMBER, agent=OZON_AGENT)
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "foreign_exists")
    assert _posts(fake) == []
    assert len(fake.db["customerorder"]) == 1


def test_ordinary_order_with_same_number_does_not_block(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    other = fake.add_counterparty(name="Обычный покупатель")
    fake.add_order(NUMBER, agent=other)
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done"
    ours = [doc for doc in fake.db["customerorder"].values() if doc.get("externalCode") == fbo_code("CCR", NUMBER)]
    assert len(ours) == 1
    assert len(fake.db["customerorder"]) == 2


def test_unknown_status_is_held(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("arbitration"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "unknown_status:arbitration")
    assert _posts(fake) == []


def test_substatus_delivered_creates_demand(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    posting = _posting("delivering")
    posting["substatus"] = "posting_delivered"
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, posting)
    assert result[0]["detail"] == "delivered"
    assert len(fake.db["demand"]) == 1


def test_number_refused_by_moysklad_is_held_and_retried(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    fake.taken_names.add(NUMBER)
    refused = _pass(settings, store, fake, _posting("awaiting_deliver"))
    assert (refused[0]["phase"], refused[0]["detail"]) == ("hold", "NAME_TAKEN")
    fake.taken_names.clear()
    assert _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["phase"] == "done"
    assert len(fake.db["customerorder"]) == 1


def test_short_stock_creates_order_without_reserve(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    fake.free_stock[(PRODUCT, STORE_ID)] = 0
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("awaiting_deliver"))
    assert result[0]["detail"] == "order_no_reserve"
    [position] = fake.position_rows(result[0]["ms_order_id"])
    assert position["reserve"] == 0


def test_custom_delivered_state_name(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    ident = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    fake.states["customerorder"].append({
        **meta("state", ident, "customerorder/metadata/states"),
        "id": ident, "name": "ВЫПОЛНЕН /FBO", "stateType": "Regular", "color": 1,
    })
    settings = replace(_settings(tmp_path / "ozon.sqlite3"), fbo_state_delivered="ВЫПОЛНЕН /FBO")
    result = _pass(settings, store, fake, _posting("delivered"))
    assert result[0]["detail"] == "delivered"
    assert fake.db["customerorder"][result[0]["ms_order_id"]]["state"]["name"] == "ВЫПОЛНЕН /FBO"


def test_cancel_runs_when_other_states_missing(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["ms_order_id"]
    fake.states["customerorder"] = [
        row for row in fake.states["customerorder"] if row["name"] == CANCEL_STATE
    ]
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert (result[0]["phase"], result[0]["detail"]) == ("done", "cancelled")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == CANCEL_STATE


def test_open_posting_does_not_need_delivered_state(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    fake.states["customerorder"] = [
        row for row in fake.states["customerorder"] if row["name"] != DELIVERED_STATE
    ]
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done" and result[0]["detail"] == "order"


def test_later_hold_reason_is_alerted(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(_posting("arbitration")), since=settings.fbo_since)

    async def go():
        ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)
        try:
            return await apply_account(settings, store, settings.accounts[0], ms, NOW, alert=send_alert)
        finally:
            await ms.close()

    first = asyncio.run(go())
    assert first[0]["detail"] == "unknown_status:arbitration"
    fake.add_order(NUMBER, agent=OZON_AGENT)
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(_posting("awaiting_deliver")), since=settings.fbo_since)
    second = asyncio.run(go())
    assert second[0]["detail"] == "foreign_exists"
    asyncio.run(go())
    codes = [row["code"] for row in store.conn.execute("SELECT code FROM fbs_alerts ORDER BY id")]
    assert codes == [
        "FBO_HOLD:unknown_status:arbitration",
        "FBO_HOLD:foreign_exists",
    ]


def test_existing_delivered_order_does_not_need_new_state(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["ms_order_id"]
    fake.states["customerorder"] = [
        row for row in fake.states["customerorder"] if row["name"] not in {NEW_STATE, READY_STATE}
    ]
    result = _pass(settings, store, fake, _posting("delivered"))
    assert result[0]["detail"] == "delivered"
    assert fake.db["customerorder"][order_id]["state"]["name"] == DELIVERED_STATE
    assert len(fake.db["demand"]) == 1


def test_cancel_releases_reserve_after_store_drift(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["ms_order_id"]
    fake.db["customerorder"][order_id]["store"] = meta("store", "99999999-9999-9999-9999-999999999999")
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert (result[0]["phase"], result[0]["detail"]) == ("done", "cancelled")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == CANCEL_STATE


def test_open_posting_restores_new_state(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_deliver"))[0]["ms_order_id"]
    fake.set_state("customerorder", order_id, CANCEL_STATE)
    result = _pass(settings, store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done"
    assert fake.db["customerorder"][order_id]["state"]["name"] == READY_STATE


def test_foreign_demand_race_unposts_our_shipment(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    _pass(settings, store, fake, _posting("awaiting_deliver"))

    def plant_foreign(type_, doc):
        if type_ == "demand":
            fake.add_demand(NUMBER, agent=OZON_AGENT)

    fake.after_create.append(plant_foreign)
    result = _pass(settings, store, fake, _posting("delivering"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "foreign_race")
    ours = [doc for doc in fake.db["demand"].values() if doc.get("externalCode") == fbo_code("CCR", NUMBER)]
    assert len(ours) == 1 and ours[0]["applicable"] is False
    assert len(fake.db["demand"]) == 2


def test_packaging_then_ready_moves_state_without_demand(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    assert fake.db["customerorder"][order_id]["state"]["name"] == NEW_STATE
    assert "  " in NEW_STATE
    result = _pass(settings, store, fake, _posting("awaiting_deliver"))
    assert result[0]["phase"] == "done"
    assert fake.db["customerorder"][order_id]["state"]["name"] == READY_STATE
    assert fake.db["demand"] == {}


def test_first_seen_delivered_does_not_need_open_states(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    fake.states["customerorder"] = [
        row for row in fake.states["customerorder"] if row["name"] not in {NEW_STATE, READY_STATE}
    ]
    result = _pass(_settings(tmp_path / "ozon.sqlite3"), store, fake, _posting("delivered"))
    assert result[0]["detail"] == "delivered"
    assert fake.db["customerorder"][result[0]["ms_order_id"]]["state"]["name"] == DELIVERED_STATE


def test_staff_lost_state_is_not_overwritten(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("delivering"))[0]["ms_order_id"]
    fake.set_state("customerorder", order_id, LOST_STATE)
    result = _pass(settings, store, fake, _posting("delivered"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "staff_state:" + LOST_STATE)
    assert fake.db["customerorder"][order_id]["state"]["name"] == LOST_STATE
    assert fake.db["demand"][result[0]["ms_demand_id"]]["applicable"] is True


def test_return_sets_return_state_and_keeps_demand(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    moved = _pass(settings, store, fake, _posting("delivering"))[0]
    posting = _posting("delivering")
    posting["substatus"] = "posting_returned_to_warehouse"
    result = _pass(settings, store, fake, posting)
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "returned")
    assert fake.db["customerorder"][moved["ms_order_id"]]["state"]["name"] == RETURN_STATE
    assert fake.db["demand"][moved["ms_demand_id"]]["applicable"] is True
    again = _pass(settings, store, fake, posting)
    assert (again[0]["phase"], again[0]["detail"]) == ("hold", "returned")
    assert fake.db["customerorder"][moved["ms_order_id"]]["state"]["name"] == RETURN_STATE


def test_return_before_demand_releases_reserve(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    posting = _posting("awaiting_packaging")
    posting["substatus"] = "posting_returned_to_warehouse"
    result = _pass(settings, store, fake, posting)
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "returned")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == RETURN_STATE
    assert fake.db["demand"] == {}


def test_foreign_order_does_not_unpost_our_shipment(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    moved = _pass(settings, store, fake, _posting("delivering"))[0]
    fake.add_order(NUMBER, agent=OZON_AGENT)
    result = _pass(settings, store, fake, _posting("delivering"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "foreign_exists")
    assert fake.db["demand"][moved["ms_demand_id"]]["applicable"] is True
    assert fake.db["customerorder"][moved["ms_order_id"]]["state"]["name"] == DELIVERING_STATE


def test_open_snapshot_does_not_reopen_shipped_order(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    moved = _pass(settings, store, fake, _posting("delivering"))[0]
    result = _pass(settings, store, fake, _posting("awaiting_deliver"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "open_after_demand")
    assert fake.db["customerorder"][moved["ms_order_id"]]["state"]["name"] == DELIVERING_STATE
    assert fake.db["demand"][moved["ms_demand_id"]]["applicable"] is True


def test_return_releases_reserve_after_store_drift(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    fake.db["customerorder"][order_id]["store"] = meta("store", "99999999-9999-9999-9999-999999999999")
    posting = _posting("awaiting_packaging")
    posting["substatus"] = "posting_returned_to_warehouse"
    result = _pass(settings, store, fake, posting)
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "returned")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == RETURN_STATE


def test_stale_map_still_releases_reserve_on_return(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    posting = _posting("awaiting_packaging")
    posting["substatus"] = "posting_returned_to_warehouse"
    pull_fbo(store, settings.accounts[0], MOMENT, _poster(posting), since=settings.fbo_since)
    result = _apply_at(settings, store, fake, "2026-12-22T12:00:00Z")
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "returned")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == RETURN_STATE


def test_cancel_releases_reserve_under_staff_state(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    fake.set_state("customerorder", order_id, LOST_STATE)
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "cancelled")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == LOST_STATE


def test_cancel_does_not_overwrite_return_state(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    returned = _posting("awaiting_packaging")
    returned["substatus"] = "posting_returned_to_warehouse"
    _pass(settings, store, fake, returned)
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert (result[0]["phase"], result[0]["detail"]) == ("hold", "cancelled")
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [0]
    assert fake.db["customerorder"][order_id]["state"]["name"] == RETURN_STATE


def test_fbs_cancel_state_is_not_used(tmp_path):
    fake, store = _fake(), _store(tmp_path)
    settings = _settings(tmp_path / "ozon.sqlite3")
    order_id = _pass(settings, store, fake, _posting("awaiting_packaging"))[0]["ms_order_id"]
    fake.states["customerorder"] = [
        row for row in fake.states["customerorder"] if row["name"] != CANCEL_STATE
    ]
    fake.states["customerorder"].append({
        **meta("state", "cccccccc-cccc-cccc-cccc-cccccccccccc", "customerorder/metadata/states"),
        "id": "cccccccc-cccc-cccc-cccc-cccccccccccc", "name": "ОТМЕНЕН", "stateType": "Regular", "color": 1,
    })
    result = _pass(settings, store, fake, _posting("cancelled"))
    assert result[0]["phase"] == "blocked" and result[0]["detail"] == "state:" + CANCEL_STATE
    assert fake.db["customerorder"][order_id]["state"]["name"] == NEW_STATE
    assert [row["reserve"] for row in fake.position_rows(order_id)] == [2]
