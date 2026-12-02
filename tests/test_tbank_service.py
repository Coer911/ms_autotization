"""Сборка сервиса на фейках + сценарии привязки платежей.

Сеть не нужна: Т-Банк и МойСклад — httpx.MockTransport. Проверяем и dry-run
(журнал намерений, в МойСклад пусто), и боевой режим (документы в фейке).
"""
from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fake_tbank import FakeBank, FakeMS

from hub.moysklad import MoySklad
from services.tbank_payments.msops import MSSide
from services.tbank_payments.service import Service
from services.tbank_payments.settings import Rules, Settings
from services.tbank_payments.storage import Storage
from services.tbank_payments.tbank import TBank

ACC_A = "40702810000000000001"
ACC_B = "40702810000000000002"
OWN_INN = "7800000000"
BUYER_INN = "7707083893"
SINCE = datetime(2026, 11, 1, tzinfo=UTC)

PATTERNS = (re.compile(r"(?i)сч[её]т[а-я]*\.?\s*[№#]?\s*([0-9][0-9A-Za-z\-/]*)"),)


def make_rules(**kw) -> Rules:
    return Rules(accounts={ACC_A: "ООО «Первая компания»", ACC_B: "ИП Вторая компания"},
                 own_inns=(OWN_INN,), invoice_patterns=PATTERNS, **kw)


async def make_service(fake_ms: FakeMS, fake_bank: FakeBank, *, dry_run=True,
                       rules: Rules | None = None, db_url="sqlite+aiosqlite:///:memory:"):
    rules = rules or make_rules()
    settings = Settings(dry_run=dry_run, rules=rules)
    ms_client = MoySklad("test-token", transport=fake_ms.transport(), rps=45)
    bank = TBank("test-tbank-token", "https://business.tbank.ru/openapi",
                 transport=fake_bank.transport())
    storage = await Storage.open(db_url)
    service = Service(settings, bank, MSSide(ms_client, rules, dry_run=dry_run), storage)
    return service, storage, ms_client, bank


def buyer_op(fake_bank: FakeBank, op_id="op-1", *, account=ACC_A, amount="1000.00",
             purpose="Оплата по счёту № 100 от 20.11.2026. В том числе НДС", inn=BUYER_INN):
    return fake_bank.add_operation(account, op_id, direction="Credit", amount=amount,
                                   purpose=purpose,
                                   payer={"inn": inn, "name": "ООО «Покупатель»",
                                          "account": "40702810500000000099"})


# ── привязка к счёту ─────────────────────────────────────────────────────────

async def test_full_payment_dry_run():
    """Полная оплата в dry-run: намерения в журнале, в МойСклад ничего не записано."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank)
    report = await service.import_range(SINCE)

    assert report.decisions["pay_invoice"] == 1
    assert all(item["dry_run"] for item in report.journal)
    assert [i["action"] for i in report.journal] == ["create_paymentin", "set_invoice_state"]
    assert report.journal[1]["state"] == "Оплачен"
    assert ms.payments() == []                       # dry-run ничего не создал
    assert ms.invoice("100")["payedSum"] == 0
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_full_payment_live():
    """Боевой режим: платёж создан, payedSum и статус счёта обновлены."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    org = ms.add_organization("ООО «Первая компания»")
    inv = ms.add_invoice("100", agent, 100_000, organization=org)
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["pay_invoice"] == 1
    payment = ms.payments()[0]
    assert payment["sum"] == 100_000
    assert payment["externalCode"] == f"tbank:{ACC_A}:op-1"
    assert payment["organization"]["meta"]["href"] == org["meta"]["href"]
    assert ms.invoice("100")["payedSum"] == 100_000
    assert ms.state_name("invoiceout", inv["id"]) == "Оплачен"

    # повторный импорт той же выписки — ничего не создаётся
    report2 = await service.import_range(SINCE)
    assert report2.decisions["duplicate"] == 1
    assert len(ms.payments()) == 1
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_partial_payment():
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    inv = ms.add_invoice("100", agent, 100_000)
    buyer_op(bank, amount="400.00")

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    await service.import_range(SINCE)

    assert ms.invoice("100")["payedSum"] == 40_000
    assert ms.state_name("invoiceout", inv["id"]) == "Частично оплачен"
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_overpayment_quarantine():
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    buyer_op(bank, amount="1500.00")

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1
    assert "переплата" in report.quarantine[0][1]
    assert ms.payments() == []
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_already_paid_quarantine():
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000, payed_kop=100_000, state="Оплачен")
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1
    assert "уже полностью оплачен" in report.quarantine[0][1]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_unknown_number_quarantine():
    """Номера в назначении нет → карантин, даже если контрагент известен."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    buyer_op(bank, purpose="Оплата за товар")

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1
    assert "не распознан" in report.quarantine[0][1]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_without_number_single_invoice():
    """allow_without_number: единственный неоплаченный счёт на эту сумму → привязка."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    inv = ms.add_invoice("100", agent, 100_000)
    buyer_op(bank, purpose="Оплата за товар")

    rules = make_rules(allow_without_number=True)
    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False,
                                                                  rules=rules)
    report = await service.import_range(SINCE)

    assert report.decisions["pay_invoice"] == 1
    assert ms.state_name("invoiceout", inv["id"]) == "Оплачен"
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_duplicate_inn_quarantine():
    ms, bank = FakeMS(), FakeBank()
    ms.add_counterparty(inn=BUYER_INN)
    ms.add_counterparty(name="Дубль", inn=BUYER_INN)
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1
    assert "удалите дубль" in report.quarantine[0][1]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_new_counterparty_created():
    """Контрагента нет — создаём по ИНН и привязываем к счёту этого ИНН."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    # плательщик — другая компания с тем же ИНН? нет: удалим и проверим создание
    ms.db["counterparty"].clear()
    agent = {**agent, "inn": BUYER_INN}
    ms.db["counterparty"][agent["id"]] = {**agent, "inn": ""}   # карточка без ИНН
    inv = ms.invoice("100")
    inv["agent"] = {**inv["agent"], "inn": BUYER_INN}            # а у счёта агент с ИНН
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["pay_invoice"] == 1
    created = [c for c in ms.db["counterparty"].values() if c.get("inn") == BUYER_INN]
    assert len(created) == 1
    assert created[0]["companyType"] == "legal"
    assert "tbank-import" in created[0]["tags"]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_invoice_of_other_agent_quarantine():
    """Номер счёта есть, но счёт принадлежит другому ИНН → карантин."""
    ms, bank = FakeMS(), FakeBank()
    other = ms.add_counterparty(inn="7700000001")
    ms.add_invoice("100", other, 100_000)
    buyer_op(bank)

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1
    assert "не найден" in report.quarantine[0][1]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


# ── служебные операции ───────────────────────────────────────────────────────

async def test_own_transfer_creates_pair():
    """Перевод между своими счетами: пара исходящий+входящий со статьёй «Перемещение»."""
    ms, bank = FakeMS(), FakeBank()
    own_cp = ms.add_counterparty(name="Своя компания", inn=OWN_INN)
    src_org = ms.add_organization("ООО «Первая компания»", inn=OWN_INN)
    dst_org = ms.add_organization("ИП Вторая компания", inn=OWN_INN)
    expense = ms.add_expense_item("Перемещение")
    fake_rules = make_rules()
    fake_rules.accounts[ACC_A] = "ООО «Первая компания»"
    fake_rules.accounts[ACC_B] = "ИП Вторая компания"
    bank.add_operation(ACC_B, "op-t1", direction="Credit", amount="5000.00",
                       purpose="Перевод собственных средств",
                       payer={"inn": OWN_INN, "name": "ООО «Первая компания»", "account": ACC_A})
    bank.add_operation(ACC_A, "op-t1-out", direction="Debit", amount="5000.00",
                       purpose="Перевод собственных средств",
                       payee={"inn": OWN_INN, "name": "ИП Вторая компания", "account": ACC_B})

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False,
                                                                  rules=fake_rules)
    report = await service.import_range(SINCE)

    assert report.decisions["transfer"] == 1
    assert report.decisions["skip"] == 1                    # дебетовое плечо пропущено
    pin = ms.payments("paymentin")[0]
    pout = ms.payments("paymentout")[0]
    assert pin["organization"]["meta"]["href"] == dst_org["meta"]["href"]
    assert pout["organization"]["meta"]["href"] == src_org["meta"]["href"]
    assert pin["agent"]["inn"] == OWN_INN == own_cp["inn"]
    assert pout["expenseItem"]["meta"]["href"] == expense["meta"]["href"]
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_outgoing_supplier_skipped():
    """Исходящий платёж поставщику — этап 2: журналируется, ничего не создаётся."""
    ms, bank = FakeMS(), FakeBank()
    bank.add_operation(ACC_A, "op-out", direction="Debit", amount="700.00",
                       purpose="Оплата поставщику по счёту 55",
                       payee={"inn": "7700000002", "name": "Поставщик",
                              "account": "40702810000000000077"})

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["skip"] == 1
    assert ms.payments() == [] and ms.payments("paymentout") == []
    await storage.close()
    await ms_client.close()
    await bank_client.close()


# ── инфраструктура ───────────────────────────────────────────────────────────

async def test_cursor_advances_and_restart_keeps_dedup(tmp_path: Path):
    """Курсор сдвигается, журнал переживает рестарт (файловая база)."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    buyer_op(bank)
    db_url = f"sqlite+aiosqlite:///{tmp_path}/tbank.sqlite3"

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False,
                                                                  db_url=db_url)
    await service.poll_once()
    assert await storage.get(f"cursor:{ACC_A}")
    await storage.close()

    # «рестарт»: новое подключение к тому же файлу — операция не обрабатывается повторно
    service2, storage2, _, _ = await make_service(ms, bank, dry_run=False, db_url=db_url)
    report = await service2.import_range(SINCE)
    assert report.decisions["duplicate"] == 1
    assert len(ms.payments()) == 1
    await storage2.close()
    await ms_client.close()
    await bank_client.close()


async def test_bad_operation_does_not_stop_import():
    """Одна упавшая операция — ошибка в отчёте, остальные обрабатываются."""
    ms, bank = FakeMS(), FakeBank()
    agent = ms.add_counterparty(inn=BUYER_INN)
    ms.add_invoice("100", agent, 100_000)
    bank.add_operation(ACC_A, "op-bad", purpose="Оплата по счёту № 999",  # счёта нет
                       payer={"inn": BUYER_INN, "name": "Покупатель", "account": "1"})
    buyer_op(bank, "op-ok")

    service, storage, ms_client, bank_client = await make_service(ms, bank, dry_run=False)
    report = await service.import_range(SINCE)

    assert report.decisions["quarantine"] == 1              # несуществующий счёт — карантин
    assert report.decisions["pay_invoice"] == 1
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_health_endpoints():
    """/healthz всегда 200, /readyz — со статусом базы и dry-run."""
    import httpx

    from services.tbank_payments.service import build_app

    ms, bank = FakeMS(), FakeBank()
    service, storage, ms_client, bank_client = await make_service(ms, bank)
    app = build_app(service)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://test") as http:
        assert (await http.get("/healthz")).status_code == 200
        ready = (await http.get("/readyz")).json()
        assert ready["status"] == "ready" and ready["dry_run"] is True
        assert ready["accounts"] == 2
        assert (await http.get("/quarantine")).json() == {"rows": []}
    await storage.close()
    await ms_client.close()
    await bank_client.close()


async def test_rules_load_from_yaml(tmp_path: Path):
    cfg = tmp_path / "config.tbank.yaml"
    cfg.write_text(
        "accounts:\n  '40702': 'ООО Тест'\nown_inns: ['7800000000']\n"
        "matching:\n  invoice_patterns: ['счёт № (\\\\d+)']\n  allow_without_number: true\n",
        encoding="utf-8")
    rules = Rules.load(cfg)
    assert rules.accounts == {"40702": "ООО Тест"}
    assert rules.allow_without_number is True
    assert rules.status_paid == "Оплачен"

    bad = tmp_path / "empty.yaml"
    bad.write_text("matching: {}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="accounts"):
        Rules.load(bad)
