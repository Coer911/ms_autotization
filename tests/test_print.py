"""python -m hub print: PDF по шаблону, при --telegram — в чат логиста, в dry-run только файл."""
import pytest
from conftest import RecordingChannels

from hub.__main__ import cmd_print, find_print_template, main
from hub.moysklad import FieldError, MoySklad, MoySkladError
from hub.settings import Settings

CHAT = "-1001234567890"


def settings(dry_run: bool, chat: str = CHAT) -> Settings:
    return Settings(ms_token="test-token", dry_run=dry_run, telegram_token="tg" if chat else "",
                    notify_chat=chat, database_url="sqlite+aiosqlite:///:memory:")


@pytest.fixture
def sent(fake, monkeypatch, tmp_path):
    """Подделка МС вместо сети, каналы без сети; PDF пишутся во временную папку."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("hub.__main__.client",
                        lambda s: MoySklad(s.ms_token, transport=fake.transport()))
    made = []

    def channels(s):
        made.append(RecordingChannels(s))
        return made[-1]

    monkeypatch.setattr("hub.__main__.channels", channels)
    return made


def writes(fake):
    return [(m, p) for m, p in fake.calls if m != "GET"]


async def test_order_invoice_dry_run_saves_pdf_only(fake, sent, tmp_path, capsys):
    order = fake.add_order("1155 (2)19")
    code = await cmd_print(settings(dry_run=True), "orders", "1155 (2)19", "", True, "")
    out = capsys.readouterr().out
    assert code == 0, out
    pdf = tmp_path / "Счет покупателю лого + печать 1155 (2)19.pdf"
    assert pdf.read_bytes().startswith(b"%PDF")
    assert fake.exported == [
        "https://api.moysklad.ru/api/remap/1.2/entity/invoiceout/metadata/customtemplate/tpl-invoiceout-0"]
    assert writes(fake) == [("POST", f"entity/customerorder/{order['id']}/export")]
    assert fake.violations == []
    ch = sent[0]
    assert ch.documents == []
    assert ch.sent == [{"kind": "telegram", "dry_run": True, "chat": CHAT,
                        "file": pdf.name, "caption": "Заказ 1155 (2)19 · ООО «Кофейня» · 12\xa0345,60 ₽"}]
    assert "HUB_DRY_RUN" in out and CHAT not in out


async def test_order_invoice_live_goes_to_notify_chat(fake, sent, capsys):
    fake.add_order("0042")
    code = await cmd_print(settings(dry_run=False), "orders", "0042", "", True, "")
    assert code == 0
    assert sent[0].documents == [{"chat": CHAT, "filename": "Счет покупателю лого + печать 0042.pdf",
                                  "caption": "Заказ 0042 · ООО «Кофейня» · 12\xa0345,60 ₽"}]
    assert CHAT not in capsys.readouterr().out


async def test_without_telegram_nothing_is_sent(fake, sent, tmp_path):
    fake.add_demand("00123")
    code = await cmd_print(settings(dry_run=False), "shipments", "00123", "УПД", False,
                           str(tmp_path / "upd.pdf"))
    assert code == 0
    assert (tmp_path / "upd.pdf").exists() and sent == []
    assert fake.exported[0].endswith("/entity/demand/metadata/embeddedtemplate/tpl-demand-2")


async def test_live_telegram_without_chat_stops_before_print(fake, sent, capsys):
    fake.add_order("0042")
    code = await cmd_print(settings(dry_run=False, chat=""), "orders", "0042", "", True, "")
    assert code == 1
    assert "HUB_NOTIFY_CHAT" in capsys.readouterr().out
    assert fake.exports == 0 and sent == []


async def test_shipment_needs_template(fake, sent, capsys):
    fake.add_demand("00123")
    assert await cmd_print(settings(dry_run=True), "shipments", "00123", "", False, "") == 1
    assert "--template" in capsys.readouterr().out and fake.exports == 0


async def test_unknown_template_lists_names(fake, sent):
    fake.add_order("0042")
    with pytest.raises(FieldError) as e:
        await cmd_print(settings(dry_run=True), "orders", "0042", "Акт", False, "")
    assert "Счет покупателю лого + печать" in str(e.value)
    # пользовательские шаблоны отгрузки к заказу не подставляются (documents/_print.md)
    assert fake.exports == 0


async def test_order_not_found(fake, sent):
    with pytest.raises(FieldError, match="не найден"):
        await cmd_print(settings(dry_run=True), "orders", "9999", "", False, "")


async def test_counterparty_is_not_printable(fake, sent, capsys):
    assert await cmd_print(settings(dry_run=True), "counterparties", "7800000000", "", False, "") == 1
    assert fake.calls == []


def test_cli_template_prefix(fake, sent, monkeypatch, tmp_path, capsys):
    fake.add_order("0042")
    monkeypatch.setenv("MOYSKLAD_TOKEN", "test-token")
    monkeypatch.setenv("HUB_DRY_RUN", "1")
    assert main(["print", "orders", "0042", "--template", "Счет покупателю с QR"]) == 0
    assert (tmp_path / "Счет покупателю с QR 0042.pdf").exists()
    assert main(["print", "orders", "0042", "--template", "Нет такого"]) == 1
    assert "нет шаблона печати" in capsys.readouterr().out


async def test_related_template_only_as_set(fake):
    """Шаблон invoiceout на заказе: одиночный export не по _print.md, комплект — да."""
    order = fake.add_order("0042")
    async with MoySklad("test-token", transport=fake.transport()) as ms:
        tpl = await find_print_template(ms, "customerorder", "Счет покупателю лого + печать")
        with pytest.raises(MoySkladError):
            await ms.export("customerorder", order["id"], tpl)
        data = await ms.export_set("customerorder", order["id"], [tpl])
    assert data.startswith(b"%PDF") and data.endswith(b"0042-pdf")
