"""Что делать со статусом FBS, когда запись в МойСклад ещё закрыта.

Код ничего не отправляет в МойСклад. Статус «ДОСТАВЛЕН / ОЗОН» и комментарий потери
здесь только обязательные будущие действия: без них запись останется закрытой.
"""

from __future__ import annotations

from ozon_connect.errors import OzonError

# Имя статуса заказа покупателя для доставленного FBS. Точное, как в справочнике
# заказа на скрине 15.12.2026. Общий «ДОСТАВЛЕН / ВЫПОЛНЕН» не используем.
# FBO выключен. Для него назван «ВЫПОЛНЕН / FBO»: в видимом списке этой строки нет,
# у соседних статусов кириллическое «ФБО». Пока FBO выключен, имя в сверку не входит.
DELIVERED_STATE = "ДОСТАВЛЕН / ОЗОН"
NEW_STATE = "НОВЫЙ ОЗОН / ФБС /"
ASSEMBLED_STATE = "СОБРАН НА СКЛАДЕ / ОЖИДАЕТ ОТГРУЗКИ"
DELIVERING_STATE = "ДОСТАВЛЯЕТСЯ / ОЗОН"
CANCEL_STATE = "ОТМЕНЕН"
ORDER_STATES = (NEW_STATE, ASSEMBLED_STATE, DELIVERING_STATE, DELIVERED_STATE, CANCEL_STATE)
OURS = "ozon"
LOSS_COMMENT = (
    "Ozon {posting}: товар потерян. На остаток не возвращать. "
    "Прежний комментарий сотрудника не затирать."
)


def outcome_of(status: str, substatus: str) -> str:
    """Потеря из этих кодов не выводится: в перечислении FBS её нет."""
    if status == "delivered" or substatus in {
        "posting_delivered", "posting_received", "posting_conditionally_delivered",
    }:
        return "delivered"
    if status in {"cancelled", "cancelled_from_split_pending"} or substatus == "posting_canceled":
        return "cancelled"
    if substatus == "posting_returned_to_warehouse":
        return "returned_to_warehouse"
    return "open"


def classify(status: str, substatus: str) -> dict:
    outcome = outcome_of(status, substatus)
    return {
        "outcome": outcome,
        "ms_state_required": DELIVERED_STATE if outcome == "delivered" else "",
        "loss_comment": "",
        "stock_return_allowed": False,
        "ms_write": False,
    }


def loss_plan(posting_number: str) -> dict:
    """Комментарий обязателен. На продаваемый остаток потеря не возвращается."""
    posting_number = posting_number.strip()
    if not posting_number:
        raise OzonError("для потери нужен номер отправления", "LOSS")
    comment = LOSS_COMMENT.format(posting=posting_number)
    if not comment.strip():
        raise OzonError("комментарий потери пуст", "LOSS")
    return {
        "outcome": "loss",
        "ms_state_required": "",
        "loss_comment": comment,
        "stock_return_allowed": False,
        "ms_write": False,
    }


def placement(current: dict | None, new: dict) -> str:
    """Более позднее наблюдение меняет снимок, даже если статус «откатился».

    Граф переходов Seller API не публикует. Условный порядок статусов снимок не держит.
    stale — только наблюдение раньше уже записанного. Одинаковое время и разный статус
    остаются conflict: какое из двух позже, по часам не видно.
    note пишет смену даты и не стирает уже известный статус.
    """
    new_outcome = new.get("outcome") or outcome_of(new.get("status", ""), new.get("substatus", ""))
    if new_outcome == "loss":
        if current is not None and new.get("order_at", "") < current.get("order_at", ""):
            return "stale"
        return "current"
    if not new.get("status") and not new.get("substatus"):
        return "current" if current is None else "note"
    if current is None:
        return "current"
    if current.get("outcome") == "loss":
        # Потерю подтвердил сотрудник. Снимок Ozon её не снимает: в FBS такого статуса нет.
        return "note"
    if new.get("order_at", "") < current.get("order_at", ""):
        return "stale"
    if new.get("order_at", "") == current.get("order_at", ""):
        same = new.get("status") == current.get("status") and new.get("substatus") == current.get("substatus")
        return "current" if same else "conflict"
    return "current"
