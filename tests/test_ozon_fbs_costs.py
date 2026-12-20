"""Расходы Ozon по FBS. Формы ответов Ozon сняты живьём 20.12.2026 (только чтение, кабинет CCR)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from hub.moysklad.client import MoySklad
from ozon_connect.fbs_costs import (
    FIELDS,
    acquiring_rows,
    actual,
    costs_once,
    ensure_fields,
    estimate,
    overhead_kopecks,
)
from tests.fake_moysklad import FakeMoySklad
from tests.test_ozon_fbs_apply import _only, _prepare, _run

TYPES = {
    1: "Acquiring", 17: "Drop-Off Agent", 29: "LastMileCourier", 32: "Logistic",
    69: "SaleCommission", 84: "ItemPacking", 93: "DefectFineErrors", 142: "CourierDeliveryReinvoice",
}
ACCRUALS_71723457 = [
    {"type_id": 69, "accrued": {"amount": "-304.4", "currency": "RUB"}, "seller_price": {"amount": "761"}},
    {"type_id": 17, "accrued": {"amount": "-10", "currency": "RUB"}},
    {"type_id": 29, "accrued": {"amount": "-6.12", "currency": "RUB"}},
    {"type_id": 142, "accrued": {"amount": "-4.98", "currency": "RUB"}},
    {"type_id": 32, "accrued": {"amount": "-94", "currency": "RUB"}},
    {"type_id": 93, "accrued": {"amount": "-60.88", "currency": "RUB"}},
]
BY_DAY = {"accruals": [
    {"accrual_id": 74171497430, "total_amount": {"amount": "-10.57"}, "unit_number": "71723457-0016-1",
     "accrued_category": "ITEM", "posting": None,
     "item_fees": {"fees": [{"sku": 322442235, "fees": [{"type_id": 1, "accrued": {"amount": "-10.57"}}], "quantity": 1}]}},
    {"accrual_id": 73931993902, "unit_number": "48844818-0883-1", "accrued_category": "ITEM",
     "item_fees": {"fees": [{"sku": 206049412, "fees": [{"type_id": 142, "accrued": {"amount": "-4.98"}}]}]}},
    {"accrual_id": 74087953921, "unit_number": "71723457-0016-1", "accrued_category": "NON_ITEM",
     "non_item_fee": {"type_id": 93, "accrued": {"amount": "-60.88"}}},
], "last_id": ""}


def test_actual_buckets_match_live_sample():
    costs = actual(ACCRUALS_71723457, TYPES, [row[2] for row in acquiring_rows(BY_DAY)])
    assert costs == {
        "commission": Decimal("304.4"),
        "logistics": Decimal("115.10"),
        "acquiring": Decimal("10.57"),
        "other": Decimal("60.88"),
    }
    assert overhead_kopecks(costs) == 49095


def test_acquiring_of_several_items_in_one_accrual_is_summed():
    payload = {"accruals": [{"accrual_id": 5, "unit_number": "1-1-1", "accrued_category": "ITEM", "item_fees": {"fees": [
        {"sku": 1, "fees": [{"type_id": 1, "accrued": {"amount": "-3.5"}}]},
        {"sku": 2, "fees": [{"type_id": 1, "accrued": {"amount": "-1.25"}}, {"type_id": 69, "accrued": {"amount": "-9"}}]},
    ]}}]}
    assert acquiring_rows(payload) == [("5", "1-1-1", "-4.75")]


def test_estimate_uses_commission_and_skips_zero():
    live = {"financial_data": {"products": [{"commission_amount": -4345.6, "payout": 6518.4}]}}
    assert estimate(live)["commission"] == Decimal("4345.6")
    assert estimate({"financial_data": {"products": [{"commission_amount": 0}]}}) is None


class FakeOzon:
    def __init__(self):
        self.accrued: dict[str, list[dict]] = {}
        self.estimate = {"financial_data": {"products": [{"commission_amount": -40.2}]}}
        self.days: list[str] = []

    def posting(self, number):
        return self.estimate

    def accruals(self, numbers):
        return {number: self.accrued[number] for number in numbers if number in self.accrued}

    def by_day(self, day):
        self.days.append(day)
        if day == "2026-12-03":
            return [("1", "100-1-1", "-2.5")]
        return []

    def types(self):
        return TYPES


def _pilot(settings):
    return replace(settings, dry_run=False, pilot_write=True, pilot_account="CCR",
                   pilot_posting="100-1-1", pilot_topseller_paused=True)


def _costs(store, settings, fake, ozon, moment):
    ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)

    async def go():
        try:
            return await costs_once(store, settings, settings.accounts[0], ms, moment, ozon)
        finally:
            await ms.close()

    return asyncio.run(go())


def _field_values(fake, doc):
    names = {name for _, name in FIELDS}
    return {a["name"]: a["value"] for a in doc["attributes"] if a["name"] in names}


def test_estimate_then_actual_written_to_order_and_demand(tmp_path):
    fake = FakeMoySklad()
    for _, name in FIELDS:
        fake.add_field("customerorder", name, "double")
    settings, store = _prepare(tmp_path, fake, status="delivering")
    settings = _pilot(settings)
    ozon = FakeOzon()
    moment = datetime(2026, 12, 6, 12, 0, tzinfo=UTC)
    try:
        assert _run(store, settings, fake)["phase"] == "done"
        first = _costs(store, settings, fake, ozon, moment)
        order, demand = _only(fake, "customerorder"), _only(fake, "demand")
        assert _field_values(fake, order)["Комиссия Ozon"] == 40.2
        assert demand["overhead"] == {"sum": 4020, "distribution": "price"}
        assert _costs(store, settings, fake, ozon, moment) == []
        ozon.accrued["100-1-1"] = [
            {"type_id": 69, "accrued": {"amount": "-30"}},
            {"type_id": 32, "accrued": {"amount": "-12.5"}},
        ]
        second = _costs(store, settings, fake, ozon, moment)
        ozon.accrued.clear()
        third = _costs(store, settings, fake, ozon, moment)
    finally:
        store.close()
    assert len(first) == len(second) == 1 and third == []
    assert _field_values(fake, order) == {
        "Комиссия Ozon": 30.0, "Логистика Ozon": 12.5, "Эквайринг Ozon": 2.5, "Прочие расходы Ozon": 0.0,
    }
    assert demand["overhead"]["sum"] == 4500
    assert "2026-12-01" in ozon.days and "2026-12-06" not in ozon.days


def test_missing_fields_block_costs_without_writes(tmp_path):
    fake = FakeMoySklad()
    settings, store = _prepare(tmp_path, fake, status="delivering")
    settings = _pilot(settings)
    try:
        _run(store, settings, fake)
        puts_before = sum(1 for method, _ in fake.calls if method == "PUT")
        lines = _costs(store, settings, fake, FakeOzon(), datetime(2026, 12, 6, tzinfo=UTC))
    finally:
        store.close()
    assert "нет доп. полей" in lines[0]
    assert sum(1 for method, _ in fake.calls if method == "PUT") == puts_before


def test_closed_pilot_writes_nothing(tmp_path):
    fake = FakeMoySklad()
    for _, name in FIELDS:
        fake.add_field("customerorder", name, "double")
    settings, store = _prepare(tmp_path, fake, status="delivering")
    try:
        _run(store, settings, fake)
        lines = _costs(store, settings, fake, FakeOzon(), datetime(2026, 12, 6, tzinfo=UTC))
    finally:
        store.close()
    assert lines == []
    assert "overhead" not in _only(fake, "demand")


def test_ensure_fields_creates_only_missing():
    fake = FakeMoySklad()
    fake.add_field("customerorder", "Комиссия Ozon", "double")
    ms = MoySklad("test-token", transport=fake.transport(), retries=1, rps=20)

    async def go():
        try:
            return await ensure_fields(ms), await ensure_fields(ms)
        finally:
            await ms.close()

    created, again = asyncio.run(go())
    assert created == ["Логистика Ozon", "Эквайринг Ozon", "Прочие расходы Ozon"]
    assert again == []
