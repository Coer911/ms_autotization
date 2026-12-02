"""Движок привязки платежей: банковская операция → решение.

Чистая логика без записей: на вход — операция и интерфейс чтения МойСклад,
на выход — решение (привязка к счёту / перевод / карантин / пропуск).
Записи делает msops. Правила строгие: всё, что не сматчилось однозначно,
уходит в карантин с причиной, а не привязывается «как-нибудь».
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from .settings import Rules
from .tbank import Operation


class MsView(Protocol):
    """Чтение МойСклад, нужное движку. Реализация — msops.MSSide."""

    async def counterparties_by_inn(self, inn: str) -> list[dict]: ...
    async def invoices_by_name(self, name: str) -> list[dict]:
        """Счета с таким номером, expand=agent (ИНН агента доступен вложенно)."""
    async def unpaid_invoices(self, agent_id: str) -> list[dict]: ...


# ── решения ──────────────────────────────────────────────────────────────────

@dataclass
class PayInvoice:
    invoice: dict
    amount_kop: int
    new_state: str                       # имя статуса: «Оплачен» / «Частично оплачен»
    create_agent: tuple[str, str] | None = None   # (inn, name) — контрагента сначала создать
    kind: str = "pay_invoice"


@dataclass
class Transfer:
    """Перевод между своими счетами: пара исходящий+входящий со статьёй «Перемещение»."""
    src_account: str
    dst_account: str
    amount_kop: int
    kind: str = "transfer"


@dataclass
class Quarantine:
    reason: str
    kind: str = "quarantine"


@dataclass
class Skip:
    reason: str
    kind: str = "skip"


Decision = PayInvoice | Transfer | Quarantine | Skip


def extract_invoice_number(purpose: str, patterns: tuple[re.Pattern, ...]) -> str | None:
    """Номер счёта из назначения платежа — первый сработавший шаблон."""
    for pattern in patterns:
        m = pattern.search(purpose)
        if m:
            return m.group(1).strip().lstrip("№# ")
    return None


def _remaining(invoice: dict) -> int:
    """Сколько осталось доплатить по счёту, копейки."""
    return int(invoice.get("sum", 0)) - int(invoice.get("payedSum", 0))


def _invoice_inn(invoice: dict) -> str:
    """ИНН агента счёта (нужен expand=agent при выборке)."""
    return str((invoice.get("agent") or {}).get("inn") or "")


def _by_amount(op: Operation, invoice: dict, rules: Rules,
               create_agent: tuple[str, str] | None) -> Decision:
    left = _remaining(invoice)
    if left <= 0:
        return Quarantine(f"счёт {invoice.get('name')} уже полностью оплачен — проверьте, не повторная ли это оплата")
    if op.amount_kop > left:
        return Quarantine(f"переплата по счёту {invoice.get('name')}: "
                          f"{op.amount_kop / 100:.2f} при остатке {left / 100:.2f}")
    state = rules.status_paid if op.amount_kop == left else rules.status_partial
    return PayInvoice(invoice=invoice, amount_kop=op.amount_kop, new_state=state,
                      create_agent=create_agent)


async def decide(op: Operation, rules: Rules, ms: MsView) -> Decision:
    """Одно решение по операции. Без записей и без исключений наружу."""
    cp = op.counterparty

    # служебные: перевод между своими счетами (ИНН контрагента — наш)
    if cp.inn and cp.inn in rules.own_inns:
        if not op.is_incoming:
            return Skip("плечо перевода: пара создаётся по поступлению на другой счёт")
        if cp.account not in rules.accounts:
            return Quarantine(f"свой перевод, но счёт плательщика {cp.account} не в конфиге accounts")
        return Transfer(src_account=cp.account, dst_account=op.account, amount_kop=op.amount_kop)

    # исходящие платежи поставщикам — этап 2, сейчас только журналируем
    if not op.is_incoming:
        return Skip("исходящий платёж: пока только журнал, привязка — следующий этап")

    # контрагент — строго по ИНН
    if not cp.inn:
        return Quarantine("в операции нет ИНН плательщика — контрагента не определить")
    found = await ms.counterparties_by_inn(cp.inn)
    if len(found) > 1:
        return Quarantine(f"в МойСклад {len(found)} контрагента с ИНН {cp.inn} — удалите дубль вручную")
    create_agent = None if found else (cp.inn, cp.name or f"ИНН {cp.inn}")

    # счёт покупателя — по номеру из назначения платежа, ИНН агента счёта должен совпасть
    number = extract_invoice_number(op.purpose, rules.invoice_patterns)
    if number:
        invoices = await ms.invoices_by_name(number)
        mine = [inv for inv in invoices if _invoice_inn(inv) == cp.inn]
        if len(mine) > 1:
            return Quarantine(f"номеру {number} соответствует {len(mine)} счёта этого контрагента — уточните вручную")
        if not mine:
            return Quarantine(f"счёт {number} для ИНН {cp.inn} не найден "
                              f"(всего счетов с таким номером: {len(invoices)})")
        return _by_amount(op, mine[0], rules, create_agent)

    # номер не распознан
    if create_agent is not None:
        return Quarantine(f"новый контрагент ИНН {cp.inn} ({cp.name or 'без названия'}); "
                          "без номера счёта в назначении привязать нельзя")
    if not rules.allow_without_number:
        return Quarantine("номер счёта в назначении платежа не распознан "
                          f"(назначение: {op.purpose[:120]})")
    candidates = [inv for inv in await ms.unpaid_invoices(found[0]["id"])
                  if _remaining(inv) == op.amount_kop]
    if len(candidates) == 1:
        return _by_amount(op, candidates[0], rules, create_agent)
    return Quarantine(f"без номера счёта однозначной привязки нет: кандидатов {len(candidates)}")
