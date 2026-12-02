"""Клиент Т-Банка: нормализация операций, курсорная пагинация, лимиты."""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fake_tbank import FakeBank

from services.tbank_payments.tbank import TBank, TBankError, normalize_operation

ACC = "40702810000000000001"


def test_normalize_credit_operation():
    raw = {"operationId": "op-1", "operationDate": "2026-11-20T10:00:00Z",
           "typeOfOperation": "Credit", "operationAmount": "1234.56",
           "paymentPurpose": "Оплата по счёту № 100", "operationStatus": "Transaction",
           "payer": {"inn": "7707 083893", "name": "ООО Покупатель", "account": "4070 2810 5000 0000 0099"},
           "payee": {"inn": "7800000000", "name": "Мы", "account": ACC}}
    op = normalize_operation(raw, ACC)
    assert op.operation_id == "op-1"
    assert op.is_incoming
    assert op.amount_kop == 123_456                       # рубли → копейки, без float
    assert op.counterparty.inn == "7707083893"            # ИНН чистится от пробелов
    assert op.counterparty.account == "40702810500000000099"
    assert op.date.tzinfo == UTC


def test_normalize_debit_and_variants():
    raw = {"id": "op-2", "date": "2026-11-20T10:00:00+03:00", "direction": "debit",
           "amount": {"value": "10.00"}, "description": "Комиссия",
           "payerInn": "7800000000", "payerName": "Мы",
           "receiverInn": "7700000002", "receiverName": "Банк", "receiverAccount": "3010"}
    op = normalize_operation(raw, ACC)
    assert not op.is_incoming
    assert op.amount_kop == 1000
    assert op.counterparty.inn == "7700000002"            # для списания контрагент — получатель
    assert op.date == datetime(2026, 11, 20, 7, 0, tzinfo=UTC)


async def test_statement_pagination():
    bank = FakeBank()
    for i in range(5):                                    # при page_size=2 — 3 страницы
        bank.add_operation(ACC, f"op-{i}", amount="1.00")
    async with TBank("test-tbank-token", "https://business.tbank.ru/openapi",
                     transport=bank.transport()) as client:
        ops = [op async for op in client.statement(ACC, datetime(2026, 11, 1, tzinfo=UTC))]
    assert [op.operation_id for op in ops] == [f"op-{i}" for i in range(5)]
    assert bank.calls.count("/openapi/api/v1/statement") == 3


async def test_bad_token_raises():
    bank = FakeBank()
    async with TBank("wrong-token", "https://business.tbank.ru/openapi",
                     transport=bank.transport()) as client:
        with pytest.raises(TBankError) as exc:
            await client.accounts()
    assert exc.value.status == 401
    assert exc.value.error_id == "t-1"


async def test_accounts_listing():
    bank = FakeBank()
    bank.add_operation(ACC, "op-1")
    async with TBank("test-tbank-token", "https://business.tbank.ru/openapi",
                     transport=bank.transport()) as client:
        accounts = await client.accounts()
    assert accounts == [{"accountNumber": ACC}]
