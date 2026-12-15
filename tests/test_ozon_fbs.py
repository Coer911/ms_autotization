"""Очередь FBS и отчёт артикулов. Сеть и МойСклад не вызываются."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ozon_connect.errors import OzonError
from ozon_connect.fbs_events import loss_row, parse_push, poll_row, seal
from ozon_connect.fbs_policy import loss_plan
from ozon_connect.fbs_poll import collect, parse_fbs_list, pull_account, windows
from ozon_connect.ozon_read import post_json
from ozon_connect.report import compare_topseller, run_report
from ozon_connect.server import ready_body
from ozon_connect.settings import Account, Route, load_settings
from ozon_connect.store import Store
from tests.test_ozon_mapping import _ms, _ozon, _run, _settings


def _posting(number: str, status: str, substatus: str = "", warehouse: int = 10) -> dict:
    return {
        "posting_number": number,
        "status": status,
        "substatus": substatus,
        "in_process_at": "2026-12-01T10:00:00Z",
        "shipment_date": "2026-12-02T10:00:00Z",
        "delivering_date": None,
        "delivery_method": {"warehouse_id": warehouse, "name": "курьер"},
        "customer": {"name": "Иван", "phone": "+79990000000"},
        "products": [{
            "offer_id": "ART-1",
            "sku": 5,
            "quantity": 1,
            "price": "100.00",
            "currency_code": "RUB",
            "name": "секретное имя",
        }],
        "cancellation": {
            "cancel_reason_id": 352,
            "cancel_reason": "покупатель передумал",
            "cancellation_type": "client",
            "cancelled_after_ship": False,
        },
    }


def _keep(account: str, raw: dict, moment: str, route: Route | None = None) -> dict:
    return seal(account, poll_row(account, raw), moment, route)


def test_poll_accepts_price_formats():
    raw = _posting("100", "awaiting_packaging")
    raw["products"][0]["price"] = 0
    raw["products"].append({**raw["products"][0], "offer_id": "ART-2", "price": 1390.5})
    lines = json.loads(poll_row("CCR", raw)["lines_json"])
    assert [line["price"] for line in lines] == ["0", "1390.5"]
    del raw["products"][1]
    del raw["products"][0]["currency_code"]
    raw["products"][0]["price"] = {"amount": 845.0, "currency": "RUB"}
    line = json.loads(poll_row("CCR", raw)["lines_json"])[0]
    assert (line["price"], line["currency_code"]) == ("845.0", "RUB")
    raw["products"][0]["price"] = {"amount": "845.00", "currency": "RUB"}
    assert json.loads(poll_row("CCR", raw)["lines_json"])[0]["price"] == "845.00"
    raw["products"][0]["price"] = {"amount": [1]}
    with pytest.raises(OzonError):
        poll_row("CCR", raw)
    raw["products"][0]["price"] = True
    with pytest.raises(OzonError):
        poll_row("CCR", raw)


def test_report_lists_unmatched_and_does_not_create_database(tmp_path):
    missing = tmp_path / "нет.sqlite3"
    with pytest.raises(OzonError) as caught:
        run_report(_settings(missing))
    assert caught.value.code == "NO_DATABASE"
    assert not missing.exists()

    settings, _, code = _run(tmp_path, [_ozon("001"), _ozon("НЕТ")], [_ms("p-1", "001")])
    assert code == 0
    text = run_report(settings, limit=1)
    assert "Несопоставлено: 1" in text
    assert "НЕТ\tmissing" in text
    assert "секрет" not in text
    assert "test-token" not in text


def test_cutoff_push_does_not_erase_status(tmp_path):
    store = Store(tmp_path / "ozon.sqlite3")
    route = Route("ООО", "Проект", "Склад")
    assert store.record_fbs(_keep("CCR", _posting("100", "delivering"), "2026-12-02T00:00:00Z", route)) == "inserted"
    kind, parsed = parse_push({
        "message_type": "TYPE_CUTOFF_DATE_CHANGED",
        "posting_number": "100",
        "warehouse_id": 10,
        "new_cutoff_date": "2026-12-03T10:00:00Z",
        "old_cutoff_date": "2026-12-02T10:00:00Z",
    })
    assert kind == "event"
    assert store.record_fbs(seal("CCR", parsed, "2026-12-03T00:00:00Z", route)) == "note"
    assert store.posting("CCR", "100")["status"] == "delivering"
    store.close()


def test_push_drops_name_and_ignores_chat():
    kind, row = parse_push({
        "message_type": "TYPE_NEW_POSTING",
        "posting_number": "A-1",
        "in_process_at": "2026-12-01T10:00:00Z",
        "warehouse_id": 10,
        "seller_id": 99,
        "products": [{"sku": 5, "quantity": 1, "name": "секретное имя"}],
    })
    assert kind == "event"
    assert row is not None
    dumped = json.dumps(row, ensure_ascii=False)
    assert "секретное имя" not in dumped
    assert "seller_id" not in row
    assert parse_push({"message_type": "TYPE_PING"}) == ("ping", None)
    assert parse_push({"message_type": "TYPE_NEW_MESSAGE", "text": "телефон"})[0] == "ignore"
    with pytest.raises(OzonError):
        parse_push({"message_type": "TYPE_NEW_POSTING", "products": []})


def test_duplicate_restart_stale_and_two_accounts(tmp_path):
    path = tmp_path / "ozon.sqlite3"
    route = Route("ООО Ромашка", "Ozon", "Основной", (("10", "FBS"), ("20", "Брак")))
    other = Route("ИП Второй", "Ozon 2", "Второй", ())
    store = Store(path)
    first = _keep("CCR", _posting("100", "delivering", "posting_on_way_to_city"), "2026-12-02T00:00:00Z", route)
    assert store.record_fbs(first) == "inserted"
    assert store.record_fbs(first) == "duplicate"
    assert "секретное имя" not in first["lines_json"]
    assert "Иван" not in first["lines_json"]
    assert json.loads(first["lines_json"])[0]["price"] == "100.00"
    back = _keep("CCR", _posting("100", "awaiting_packaging"), "2026-12-03T00:00:00Z", route)
    assert store.record_fbs(back) == "inserted"
    late = _keep("CCR", _posting("100", "delivered", "posting_received"), "2026-12-04T00:00:00Z", route)
    assert store.record_fbs(late) == "inserted"
    older = _keep("CCR", _posting("100", "awaiting_deliver"), "2026-12-01T00:00:00Z", route)
    assert store.record_fbs(older) == "stale"
    rolled = _keep("CCR", _posting("100", "delivering"), "2026-12-05T00:00:00Z", route)
    assert store.record_fbs(rolled) == "inserted"
    second = _keep("SHOP", _posting("100", "awaiting_packaging", warehouse=20), "2026-12-04T00:00:00Z", other)
    assert store.record_fbs(second) == "inserted"
    store.close()

    again = Store(path)
    snapshot = again.posting("CCR", "100")
    assert snapshot["outcome"] == "open"
    assert snapshot["status"] == "delivering"
    assert snapshot["ms_state_required"] == ""
    assert snapshot["organization"] == "ООО Ромашка"
    assert snapshot["project"] == "Ozon"
    assert snapshot["ms_store"] == "FBS"
    assert snapshot["route_ready"] == 1
    assert again.posting("SHOP", "100")["organization"] == "ИП Второй"
    assert again.posting("SHOP", "100")["ms_store"] == "Второй"
    assert again.fbs_counts()["history"] == 6
    assert again.record_fbs(first) == "duplicate"
    marked = loss_row("CCR", "100", "2026-12-05T00:00:00Z", route)
    assert marked["stock_return_allowed"] is False
    assert "На остаток не возвращать" in marked["loss_comment"]
    assert again.record_fbs(marked) == "inserted"
    lost = again.posting("CCR", "100")
    assert lost["outcome"] == "loss"
    assert lost["loss_comment"]
    assert again.record_fbs(_keep(
        "CCR", _posting("100", "delivering"), "2026-12-06T00:00:00Z", route,
    )) == "duplicate"
    picked = again.record_fbs(_keep(
        "CCR", _posting("100", "driver_pickup"), "2026-12-06T00:00:00Z", route,
    ))
    assert picked == "inserted"
    assert again.posting("CCR", "100")["status"] == "driver_pickup"
    assert any(row["loss_comment"] for row in again.fbs_history("CCR"))
    again.close()
    with pytest.raises(OzonError) as caught:
        loss_plan("  ")
    assert caught.value.code == "LOSS"


def test_poll_recovers_gap_and_rejects_v3(tmp_path, monkeypatch):
    moment = datetime(2026, 12, 2, tzinfo=UTC)
    covered = "2026-11-12T00:00:00Z"
    chunks = windows(covered, moment, 7)
    assert chunks[0] == ("2026-11-11T00:00:00Z", "2026-11-18T00:00:00Z")
    assert chunks[-1][1] == "2026-12-02T00:00:00Z"
    assert len(chunks) == 3
    with pytest.raises(OzonError) as bad:
        parse_fbs_list({"result": {"postings": []}})
    assert bad.value.code == "FBS"

    calls: list[dict] = []

    def fake(client_id, api_key, body):
        assert api_key == "key"
        calls.append(body["filter"]["since"])
        if body["filter"]["since"] != "2026-11-11T00:00:00Z":
            raise OzonError("обрыв", "HTTP_500")
        if body["cursor"] == "":
            return {
                "postings": [_posting("100", "awaiting_packaging")],
                "has_next": True,
                "cursor": "c1",
            }
        return {"postings": [_posting("101", "delivering")], "has_next": False, "cursor": "c2"}

    monkeypatch.setattr("ozon_connect.fbs_poll.post_fbs_list", fake)
    path = tmp_path / "ozon.sqlite3"
    account = Account("CCR", "id", "key", Route("ООО", "Проект", "Склад"))
    store = Store(path)
    store.complete_poll(store.begin_poll("CCR", covered, covered, covered), 0, covered, covered)
    with pytest.raises(OzonError):
        pull_account(store, account, 7, moment)
    assert store.watermark("CCR") == "2026-11-18T00:00:00Z"
    runs = store.poll_runs("CCR")
    assert runs[-1]["status"] == "incomplete"
    assert runs[-1]["error"] == "HTTP_500"
    calls.clear()

    def second(client_id, api_key, body):
        calls.append(body)
        assert body["with"]["financial_data"] is False
        page = [_posting("100", "awaiting_packaging")] if body["cursor"] == "" else []
        has_next = body["cursor"] == ""
        return {"postings": page, "has_next": has_next, "cursor": "c2" if has_next else ""}

    monkeypatch.setattr("ozon_connect.fbs_poll.post_fbs_list", second)
    text = pull_account(store, account, 7, moment)
    assert "новых" in text
    assert store.watermark("CCR") == "2026-12-02T00:00:00Z"
    assert calls[0]["filter"]["since"] == "2026-11-17T00:00:00Z"
    numbers = {row["posting_number"] for row in store.postings("CCR")}
    assert numbers == {"100", "101"}
    store.close()
    again = Store(path)
    assert again.watermark("CCR") == "2026-12-02T00:00:00Z"
    again.close()


def test_collect_stops_on_stuck_cursor():
    def post(body):
        return {"postings": [_posting("1", "delivering")], "has_next": True, "cursor": ""}

    with pytest.raises(OzonError) as caught:
        collect(post, "2026-11-25T00:00:00Z", "2026-12-02T00:00:00Z")
    assert caught.value.code == "FBS"


def test_compare_file_rejects_extra_fields():
    ours = [{
        "account_id": "CCR",
        "posting_number": "100",
        "status": "delivering",
    }, {
        "account_id": "CCR",
        "posting_number": "101",
        "status": "delivered",
    }]
    text = compare_topseller(ours, [
        {"posting_number": "100", "status": "awaiting_deliver"},
        {"posting_number": "200", "status": "delivered"},
    ])
    assert "Только у нас: 1" in text
    assert "Только в файле: 1" in text
    assert "Статус различается: 1" in text
    with pytest.raises(OzonError) as caught:
        compare_topseller(ours, [{"posting_number": "100", "status": "delivering", "name": "Иван"}])
    assert caught.value.code == "COMPARE"
    assert "Иван" not in str(caught.value)


def test_compare_requires_single_account():
    ours = [
        {"account_id": "CCR", "posting_number": "100", "status": "delivering"},
        {"account_id": "OTHER", "posting_number": "100", "status": "cancelled"},
    ]
    with pytest.raises(OzonError) as caught:
        compare_topseller(ours, [{"posting_number": "100", "status": "delivering"}])
    assert caught.value.code == "COMPARE"
    assert "--account" in str(caught.value)


def test_product_client_rejects_posting_method():
    with pytest.raises(OzonError) as caught:
        post_json("client", "secret", "/v4/posting/fbs/unfulfilled/list", {})
    assert caught.value.code == "READ_ONLY"
    assert "secret" not in str(caught.value)


def test_ready_stays_closed_when_fbs_flag_on(tmp_path, monkeypatch):
    monkeypatch.delenv("OZON_MOYSKLAD_TOKEN", raising=False)
    monkeypatch.setenv("OZON_FBS_ENABLED", "1")
    monkeypatch.setenv("OZON_DATABASE_URL", "sqlite+aiosqlite:///" + (tmp_path / "ozon.sqlite3").as_posix())
    monkeypatch.setenv("OZON_ACCOUNTS", "")
    settings = load_settings()
    assert settings.fbs_enabled is True
    body = ready_body(settings)
    assert body["database"] == "not_opened"
    assert body["observer"] == "fbs-5m"
    assert not (tmp_path / "ozon.sqlite3").exists()


def test_route_rejects_duplicate_warehouse(monkeypatch):
    for name in (
        "OZON_DRY_RUN", "OZON_FBS_ENABLED", "OZON_FBO_ENABLED", "OZON_DATABASE_URL",
        "OZON_MOYSKLAD_TOKEN", "OZON_ACCOUNTS", "OZON_ACCOUNT_CCR_CLIENT_ID",
        "OZON_ACCOUNT_CCR_API_KEY", "OZON_ACCOUNT_CCR_WAREHOUSE_STORES",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("OZON_ACCOUNTS", "CCR")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_CLIENT_ID", "id")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_API_KEY", "key")
    monkeypatch.setenv("OZON_ACCOUNT_CCR_WAREHOUSE_STORES", "10=A,10=B")
    with pytest.raises(OzonError) as caught:
        load_settings()
    assert caught.value.code == "BAD_ROUTE"


def test_dockerignore_keeps_secrets_out_of_context():
    text = Path(".dockerignore").read_text(encoding="utf-8")
    for pattern in ("**/.env", "**/.env.*", "**/*.sqlite3", "**/*.db", "**/*.pem", "**/*.key", "!ozon_connect/**"):
        assert pattern in text.splitlines()
