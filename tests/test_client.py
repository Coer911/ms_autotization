"""Клиент МойСклад соблюдает правила API."""
import pytest

from hub.moysklad import MoySklad, NotFound, WriteNotAllowed

WRITES = ("POST", "PUT", "DELETE", "PATCH")


async def test_headers_paging_and_429(fake):
    for i in range(250):
        fake.add_order(f"{i:05d}")
    fake.throttle_next = 1
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        rows = [r async for r in ms.list("customerorder", expand="state", limit=1000)]
    assert len(rows) == 250
    assert not fake.violations, fake.violations           # expand урезал limit до 100
    assert fake.calls.count(("GET", "entity/customerorder")) == 4   # 429 + 3 страницы


async def test_export_follows_303_and_keeps_token_home(fake):
    d = fake.add_demand("00042")
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        tpl = await ms.find_template("demand", "Универсальный передаточный документ")
        data = await ms.export("demand", d["id"], tpl, "pdf")
    assert data.startswith(b"%PDF") and b"00042-pdf" in data
    assert not fake.violations, fake.violations


async def test_templates_per_type_and_prefix_match(fake):
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        assert (await ms.find_template("customerorder", "счет"))["name"] == "Счет покупателю"
        with pytest.raises(NotFound, match="ТОРГ-12"):
            await ms.find_template("demand", "Акт")


async def test_publication_is_reused(fake):
    d = fake.add_demand("00043")
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        tpl = await ms.find_template("demand", "Универсальный")
        assert await ms.publish("demand", d["id"], tpl) == await ms.publish("demand", d["id"], tpl)
    assert len(fake.publications[d["id"]]) == 1


async def test_metadata_is_cached(fake):
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        await ms.metadata("demand")
        await ms.metadata("demand")
    assert fake.calls.count(("GET", "entity/demand/metadata")) == 1


async def test_not_found(fake):
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        with pytest.raises(NotFound):
            await ms.entity("demand", "00000000-0000-0000-0000-000000000000")


def test_budget_follows_moysklad_schedule():
    from datetime import date

    from hub.moysklad.client import user_token_budget
    assert user_token_budget(date(2026, 1, 10)) == 44
    assert user_token_budget(date(2026, 5, 12)) == 21
    assert user_token_budget(date(2026, 10, 25)) == 14
    assert user_token_budget(date(2026, 12, 1)) == 10
    assert MoySklad("t", rps=45).budget == 45


async def test_dry_run_client_reads_and_prints_but_does_not_write(fake):
    o = fake.add_order("0100", state="Новый")
    d = fake.add_demand("00100")
    async with MoySklad("test-token", transport=fake.transport(), dry_run=True) as ms:
        assert (await ms.entity("customerorder", o["id"]))["name"] == "0100"
        tpl = await ms.find_template("demand", "УПД")
        assert (await ms.export("demand", d["id"], tpl)).startswith(b"%PDF")   # печать — можно
        state = fake.state("customerorder", "Собран")
        echo = await ms.update("customerorder", o["id"], {"state": {"meta": state["meta"]}})
        assert echo["dryRun"] is True
        assert await ms.publish("demand", d["id"], tpl) == ""
        await ms.create_webhook("https://hub.example.ru/h", "demand", "CREATE")
        await ms.delete_webhook("hook-1")
        await ms.post("entity/demand/metadata/attributes", {"name": "x", "type": "string"})
    assert [m for m, _ in fake.calls if m in WRITES] == ["POST"]       # только export
    assert fake.calls.count(("POST", f"entity/demand/{d['id']}/export")) == 1
    assert fake.db["customerorder"][o["id"]]["state"]["name"] == "Новый"
    assert not fake.webhooks and not fake.publications.get(d["id"])
    assert [w["method"] for w in ms.dry_writes] == ["PUT", "POST", "POST", "DELETE", "POST"]


async def test_dry_view_shares_client_and_live_client_still_writes(fake):
    o = fake.add_order("0101", state="Новый")
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        await ms.dry_view().update("customerorder", o["id"], {"description": "проба"})
        assert "description" not in fake.db["customerorder"][o["id"]]
        await ms.create_webhook("https://hub.example.ru/h", "demand", "CREATE")
    assert len(fake.webhooks) == 1 and ms.dry_writes[0]["method"] == "PUT"


async def test_create_returns_duplicates_instead_of_creating(fake):
    p = fake.add_product("Экватор Уганда Бузи 1 кг", code="00042", article="UG-1")
    c = fake.add_counterparty(name="ООО «Верле»", inn="7812345678")
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        by_code = await ms.create("product", {"name": "Совсем другое", "code": "00042"},
                                  allow_create=True)
        by_article = await ms.create("product", {"name": "Другое", "article": "UG-1"})
        by_words = await ms.create("product", {"name": "Уганда Бузи зерно 250 г"})
        by_inn = await ms.create("counterparty", {"name": "Верле ООО", "inn": "7812345678"})
    for result, obj in ((by_code, p), (by_article, p), (by_words, p), (by_inn, c)):
        assert result["created"] is False and result["found"][0]["id"] == obj["id"]
    assert by_code["found"][0]["_match"] == "code=00042"
    assert len(fake.db["product"]) == 1 and len(fake.db["counterparty"]) == 1
    assert ("POST", "entity/product") not in fake.calls


async def test_create_needs_explicit_permission(fake):
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        with pytest.raises(WriteNotAllowed, match="не подтверждено"):
            await ms.create("product", {"name": "Кения АА 1 кг", "code": "00077"})
        assert not fake.db["product"]
        result = await ms.create("product", {"name": "Кения АА 1 кг", "code": "00077"},
                                 allow_create=True)
    assert result["created"] is True and result["entity"]["code"] == "00077"
    assert len(fake.db["product"]) == 1


async def test_create_in_dry_run_logs_only(fake):
    async with MoySklad("test-token", transport=fake.transport(), dry_run=True) as ms:
        result = await ms.create("product", {"name": "Кения АА 1 кг"}, allow_create=True)
    assert result["created"] is True and result["dry_run"] is True
    assert not fake.db["product"] and ms.dry_writes[0]["path"] == "entity/product"
