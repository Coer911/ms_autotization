"""Новый заказ → Telegram в формате TopSeller: один раз, с повтором при сбое."""
from conftest import webhook

from hub.automations.order_telegram import format_order_message, split_telegram
from hub.entities import from_api
from hub.events import Event
from hub.storage import runs

PARAMS = {"order_telegram": {}}


def _ready(hub, chat: str = "-100") -> None:
    hub.settings.notify_chat = chat
    hub.settings.telegram_token = "tg"


def _order(fake, number: str = "49623708-0144-1", channel: str = "RUBY FBS fbs"):
    order = fake.add_order(number)
    if channel:
        order["salesChannel"] = {"name": channel, "meta": {"href": "https://example/channel"}}
    product = fake.add_product("Чашка PET 300", article="PETCUP300/CAP100",
                               barcodes=["4601234567890"])
    fake.add_order_line(order, product, quantity=1, price_kop=132200)
    return order, product


async def test_new_order_goes_to_telegram_in_topseller_format(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake)
    await webhook(hub, fake, "customerorder", order["id"], "r1", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    assert hub.channels.messages == [{
        "chat": "-100",
        "text": (
            "Заказ <49623708-0144-1> (RUBY FBS fbs) добавлен:\n"
            "PETCUP300/CAP100\n"
            "1\n"
            "1322\n"
            "Чашка PET 300\n"
            "25.10.2026\n"
            "4601234567890"
        ),
    }]
    assert [m for m, _ in fake.calls if m in ("PUT", "POST", "PATCH", "DELETE")] == []


async def test_repeat_webhook_does_not_send_second_message(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake, "0001")
    await webhook(hub, fake, "customerorder", order["id"], "same", action="CREATE")
    await webhook(hub, fake, "customerorder", order["id"], "same", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    await webhook(hub, fake, "customerorder", order["id"], "again", action="UPDATE")
    assert await hub.tick() == []
    obj = await hub.engine.load("customerorder", order["id"])
    again = await hub.engine.execute(hub.engine.by_name["order_telegram"], obj,
                                     Event("customerorder", order["id"], "CREATE"))
    assert again.status == "already"
    assert len(hub.channels.messages) == 1


async def test_telegram_failure_retries_and_does_not_lose_order(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    hub.channels.fail["telegram"] = 1
    order, _ = _order(fake, "0002")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["failed"]
    assert hub.channels.messages == []
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 1
    assert "Заказ <0002>" in hub.channels.messages[0]["text"]


async def test_empty_positions_retry_until_lines_appear(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order = fake.add_order("0003")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["failed"]
    product = fake.add_product("Чай", article="TEA-1", barcodes=["111"])
    fake.add_order_line(order, product, quantity=2, price_kop=50000)
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    text = hub.channels.messages[0]["text"]
    assert "TEA-1" in text and "\n2\n" in text and "500" in text


async def test_unexpanded_assortment_is_loaded_from_product(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order = fake.add_order("0004")
    product = fake.add_product("Сироп", article="SYR-700", barcodes=["222"])
    fake.add_order_line(order, product, quantity=1, price_kop=10000, expand=False)
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    assert "SYR-700" in hub.channels.messages[0]["text"]
    assert "Сироп" in hub.channels.messages[0]["text"]
    assert "222" in hub.channels.messages[0]["text"]


async def test_update_of_known_order_is_ignored(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake, "0005")
    await webhook(hub, fake, "customerorder", order["id"], "seen", action="CREATE")
    await hub.tick()
    fake.set_state("customerorder", order["id"], "Подтверждён")
    await webhook(hub, fake, "customerorder", order["id"], "later", action="UPDATE")
    assert await hub.tick() == []
    assert len(hub.channels.messages) == 1


async def test_dry_run_does_not_send_telegram(fake, make_hub):
    hub = await make_hub(PARAMS, dry_run=True)
    _ready(hub)
    order, _ = _order(fake, "0006")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    out = await hub.tick()
    assert out[0].status == "done" and "dry-run" in out[0].detail
    assert hub.channels.messages == []
    assert hub.channels.sent[0]["kind"] == "telegram" and hub.channels.sent[0]["dry_run"] is True
    assert fake.db["customerorder"][order["id"]]["state"]["name"] == "Новый"


async def test_missing_chat_fails_and_retries(fake, make_hub):
    hub = await make_hub(PARAMS)
    hub.settings.notify_chat = ""
    hub.settings.alert_chat = ""
    order, _ = _order(fake, "0007")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    out = await hub.tick()
    assert out[0].status == "failed" and "HUB_NOTIFY_CHAT" in out[0].detail
    assert hub.channels.messages == []


async def test_poll_sees_new_order_once(fake, make_hub):
    from hub.ingest import poll

    hub = await make_hub(PARAMS)
    _ready(hub)
    await hub.storage.set("cursor:customerorder", "2026-10-25 00:00:00")
    order, _ = _order(fake, "0008")
    await poll(hub.ms, hub.storage, "customerorder")
    assert [x.status for x in await hub.tick()] == ["done"]
    await poll(hub.ms, hub.storage, "customerorder")
    assert await hub.tick() == []
    assert len(hub.channels.messages) == 1
    assert order["name"] in hub.channels.messages[0]["text"]


def test_split_keeps_long_text_under_telegram_limit():
    text = "\n".join(f"строка {i} " + "x" * 80 for i in range(80))
    parts = split_telegram(text)
    assert len(parts) > 1
    assert all(len(p) <= 4096 for p in parts)
    assert "\n".join(parts) == text


def test_header_without_channel(fake):
    order = fake.add_order("0009")
    obj = from_api("customerorder", order)
    assert format_order_message(obj, ["A"]) == "Заказ <0009> добавлен:\nA"


async def test_dry_run_order_is_sent_after_going_live(fake, make_hub):
    hub = await make_hub(PARAMS, dry_run=True)
    _ready(hub)
    order, product = _order(fake, "0010")
    await webhook(hub, fake, "customerorder", order["id"], "dry", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    assert hub.channels.messages == []
    hub.settings.dry_run = False
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 1
    assert product["article"] in hub.channels.messages[0]["text"]
    await webhook(hub, fake, "customerorder", order["id"], "live2", action="UPDATE")
    assert await hub.tick() == []
    assert len(hub.channels.messages) == 1


async def test_consignment_takes_article_from_product(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order = fake.add_order("0011")
    product = fake.add_product("Зерно", article="BEAN-1", barcodes=["333"])
    batch = fake.add_consignment(product, label="март")
    fake.add_order_line(order, batch, quantity=1, price_kop=25000)
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    text = hub.channels.messages[0]["text"]
    assert text.split("\n")[1] == "BEAN-1"
    assert "333" in text
    assert "Зерно / март" in text


async def test_retry_resends_saved_text_not_changed_lines(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    hub.channels.fail["telegram"] = 1
    order, product = _order(fake, "0012")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["failed"]
    product["name"] = "Другое имя"
    product["article"] = "OTHER"
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    assert "PETCUP300/CAP100" in hub.channels.messages[0]["text"]
    assert "OTHER" not in hub.channels.messages[0]["text"]


async def test_force_run_sends_again(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake, "0013")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    obj = await hub.engine.load("customerorder", order["id"])
    again = await hub.engine.execute(hub.engine.by_name["order_telegram"], obj,
                                     Event("customerorder", order["id"], "MANUAL"), mode="force")
    assert again.status == "done"
    assert len(hub.channels.messages) == 2


async def test_failed_force_retry_still_resends(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake, "0014")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    hub.channels.fail["telegram"] = 1
    obj = await hub.engine.load("customerorder", order["id"])
    failed = await hub.engine.execute(hub.engine.by_name["order_telegram"], obj,
                                      Event("customerorder", order["id"], "MANUAL"), mode="force")
    assert failed.status == "failed"
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 2


async def test_catch_up_skips_deleted_order(fake, make_hub):
    hub = await make_hub(PARAMS, dry_run=True)
    _ready(hub)
    order, _ = _order(fake, "0015")
    await webhook(hub, fake, "customerorder", order["id"], "dry", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    del fake.db["customerorder"][order["id"]]
    hub.settings.dry_run = False
    assert [x.status for x in await hub.tick()] == ["skipped"]
    before = len(fake.calls)
    assert await hub.tick() == []
    assert len(fake.calls) == before
    assert hub.channels.messages == []


async def test_catch_up_respects_worker_batch(fake, make_hub):
    hub = await make_hub(PARAMS, dry_run=True)
    _ready(hub)
    first, _ = _order(fake, "0016")
    second, _ = _order(fake, "0017")
    await webhook(hub, fake, "customerorder", first["id"], "a", action="CREATE")
    await webhook(hub, fake, "customerorder", second["id"], "b", action="CREATE")
    assert sorted(x.status for x in await hub.tick()) == ["done", "done"]
    hub.settings.dry_run = False
    hub.settings.worker_batch = 1
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 1
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 2


async def test_force_without_chat_retries_after_chat_returns(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, _ = _order(fake, "0018")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    hub.settings.notify_chat = ""
    hub.settings.alert_chat = ""
    obj = await hub.engine.load("customerorder", order["id"])
    failed = await hub.engine.execute(hub.engine.by_name["order_telegram"], obj,
                                      Event("customerorder", order["id"], "MANUAL"), mode="force")
    assert failed.status == "failed"
    _ready(hub)
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    assert len(hub.channels.messages) == 2


async def test_force_retry_rebuilds_text_if_snapshot_was_not_saved(fake, make_hub):
    hub = await make_hub(PARAMS)
    _ready(hub)
    order, product = _order(fake, "0019")
    await webhook(hub, fake, "customerorder", order["id"], "r", action="CREATE")
    assert [x.status for x in await hub.tick()] == ["done"]
    fake.positions[order["id"]] = []
    obj = await hub.engine.load("customerorder", order["id"])
    failed = await hub.engine.execute(hub.engine.by_name["order_telegram"], obj,
                                      Event("customerorder", order["id"], "MANUAL"), mode="force")
    assert failed.status == "failed"
    product["article"] = "NEW-ART"
    fake.add_order_line(order, product, quantity=1, price_kop=132200)
    async with hub.storage._tx() as conn:
        await conn.execute(runs.update().values(next_at="2000-01-01T00:00:00Z"))
    assert [x.status for x in await hub.tick()] == ["done"]
    assert "NEW-ART" in hub.channels.messages[-1]["text"]
    assert len(hub.channels.messages) == 2
