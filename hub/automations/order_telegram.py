"""Новый заказ покупателя → одно уведомление в Telegram в формате TopSeller.

Срабатывает один раз на заказ: вебхук CREATE, первый снимок при опросе или
создание, которое хаб увидел как UPDATE. Повтор того же заказа не шлёт второе
сообщение. Позиции читаются из МойСклад; пустой заказ и сбой Telegram уходят
в повтор, заказ из очереди не пропадает.

После пробного режима заказ, который уже отметился ключом dry:…, досылается
на ближайшем тике воркера: живой ключ dry-run не занимает.

Чат — HUB_NOTIFY_CHAT (пусто — HUB_ALERT_CHAT). Токен — TELEGRAM_BOT_TOKEN.
В МойСклад автоматизация не пишет.
"""
from __future__ import annotations

from uuid import uuid4

from ..channels import ChannelError
from ..entities import Entity, money
from ..events import Event
from ..moysklad import entity_id
from . import Automation, Context, register, run_mode

TELEGRAM_LIMIT = 4096


def _ref_name(raw: dict, key: str) -> str:
    return str((raw.get(key) or {}).get("name") or "").strip()


def channel_label(obj: Entity) -> str:
    """Канал продаж и проект, без повторов: «RUBY FBS fbs»."""
    names: list[str] = []
    for key in ("salesChannel", "project"):
        name = _ref_name(obj.raw, key)
        if name and name not in names:
            names.append(name)
    return " ".join(names)


def barcodes_of(assortment: dict) -> str:
    values: list[str] = []
    for item in assortment.get("barcodes") or []:
        if isinstance(item, dict):
            values.extend(str(v).strip() for v in item.values() if str(v).strip())
        elif str(item).strip():
            values.append(str(item).strip())
    return ", ".join(values)


def qty_text(quantity) -> str:
    value = float(quantity or 0)
    return str(int(value)) if value == int(value) else str(value)


def price_text(price_kop, discount=0) -> str:
    """Цена позиции в рублях после скидки. 132200 коп. → «1322»."""
    rub = money(float(price_kop or 0) * (1 - float(discount or 0) / 100))
    return str(int(rub)) if rub == int(rub) else f"{rub:.2f}"


def article_of(assortment: dict) -> str:
    return str(assortment.get("article") or assortment.get("code") or "").strip() or "—"


def format_position(row: dict, assortment: dict, date: str) -> str:
    name = str(assortment.get("name") or "").strip() or "без названия"
    codes = barcodes_of(assortment) or "—"
    return "\n".join([
        article_of(assortment),
        qty_text(row.get("quantity")),
        price_text(row.get("price"), row.get("discount")),
        name,
        date,
        codes,
    ])


def format_order_message(obj: Entity, blocks: list[str]) -> str:
    channel = channel_label(obj)
    head = f"Заказ <{obj.name}> ({channel}) добавлен:" if channel else f"Заказ <{obj.name}> добавлен:"
    body = "\n\n".join(blocks) if blocks else "позиций нет"
    return f"{head}\n{body}"


def split_telegram(text: str, limit: int = TELEGRAM_LIMIT) -> list[str]:
    """Режет длинный текст по строкам, чтобы Telegram не обрезал молча."""
    if len(text) <= limit:
        return [text]
    parts: list[str] = []
    current = ""
    for line in text.split("\n"):
        candidate = line if not current else f"{current}\n{line}"
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            parts.append(current)
        while len(line) > limit:
            parts.append(line[:limit])
            line = line[limit:]
        current = line
    if current:
        parts.append(current)
    return parts


def _kind(assortment: dict) -> str:
    return str((assortment.get("meta") or {}).get("type") or "")


async def _fetch(ctx: Context, assortment: dict) -> dict:
    meta = assortment.get("meta") or {}
    href, kind = meta.get("href", ""), meta.get("type", "")
    if href and kind:
        return await ctx.ms.entity(kind, entity_id(href))
    return assortment


async def load_assortment(ctx: Context, row: dict) -> dict:
    assortment = dict(row.get("assortment") or {})
    if not assortment.get("name"):
        assortment = await _fetch(ctx, assortment)
    if _kind(assortment) != "consignment":
        return assortment
    parent_ref = dict(assortment.get("assortment") or {})
    parent = parent_ref if parent_ref.get("article") or parent_ref.get("name") else await _fetch(ctx, parent_ref)
    merged = dict(parent)
    merged["name"] = assortment.get("name") or parent.get("name") or ""
    merged["article"] = parent.get("article") or assortment.get("article") or ""
    merged["code"] = parent.get("code") or assortment.get("code") or ""
    merged["barcodes"] = assortment.get("barcodes") or parent.get("barcodes") or []
    merged["meta"] = assortment.get("meta") or parent.get("meta") or {}
    return merged


@register
class OrderTelegram(Automation):
    kind = "order_telegram"
    title = "Заказ в Telegram"
    entities = ("customerorder",)
    defaults = {
        "entity": "customerorder",
    }

    async def wants(self, obj: Entity, event: Event) -> bool:
        if event.is_new or event.action == "CREATE":
            return True
        settings = getattr(self, "_settings", None)
        storage = getattr(self, "_storage", None)
        if settings is None or storage is None or settings.dry_run:
            return False
        live = await storage.run(self.name, obj.id)
        if live and live.status in ("done", "skipped", "dead", "running"):
            return False
        dry = await storage.run(self.name, f"dry:{obj.id}")
        return bool(dry and dry.status == "done")

    def key(self, obj: Entity, event: Event | None) -> str:
        return obj.id

    def _chat(self, ctx: Context) -> str:
        return (ctx.settings.notify_chat or ctx.settings.alert_chat or "").strip()

    async def run(self, obj: Entity, ctx: Context) -> str:
        key = ctx.run_key(self, self.key(obj, None))
        force = run_mode.get() == "force"
        gen_key = f"order_telegram:gen:{self.name}:{key}"
        if force:
            # поколение пишем до любых проверок: повтор после сбоя force не должен
            # принять шаги прошлой отправки за уже сделанные
            gen = uuid4().hex
            await ctx.storage.set(gen_key, gen)
        else:
            gen = await ctx.storage.get(gen_key) or "0"
        chat = self._chat(ctx)
        if not chat:
            raise ChannelError("не задан чат: HUB_NOTIFY_CHAT или HUB_ALERT_CHAT")
        text_key = f"order_telegram:text:{self.name}:{key}:{gen}"
        saved = await ctx.storage.get(text_key)
        if saved:
            text = saved
        else:
            rows = await ctx.ms.positions(obj.type, obj.id)
            if not rows:
                raise ChannelError(f"у заказа {obj.name} ещё нет позиций")
            blocks = []
            for row in rows:
                assortment = await load_assortment(ctx, row)
                blocks.append(format_position(row, assortment, obj.date))
            text = format_order_message(obj, blocks)
            await ctx.storage.set(text_key, text)
        sent = []
        for i, part in enumerate(split_telegram(text)):
            step = f"telegram:{gen}:{i}"
            if await ctx.step_done(self, key, step):
                sent.append(f"telegram {chat}: часть {i + 1} уже ушла")
                continue
            result = await ctx.channels.telegram_message(chat, part)
            await ctx.mark_step(self, key, step, result)
            sent.append(result)
        return "; ".join(sent)
