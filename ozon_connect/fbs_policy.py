"""Что делать со статусом FBS, когда запись в МойСклад ещё закрыта.

Код ничего не отправляет в МойСклад. Статус «Доставлен» и комментарий потери
здесь только обязательные будущие действия: без них запись останется закрытой.
"""

from __future__ import annotations

from ozon_connect.errors import OzonError

# Имя статуса заказа покупателя, которое нужно в МойСклад до первой записи.
# Живой справочник этим модулем не проверялся: в config.yaml у заказа другие имена,
# «Доставлен» встречается у отгрузки в тестовом двойнике, не у заказа.
DELIVERED_STATE = "Доставлен"
LOCKED = frozenset({"delivered", "cancelled", "loss"})
# Монотонный ход сборки и доставки. Отмена и доставка сюда не входят: это отдельные исходы.
RANK = {
    "acceptance_in_progress": 10,
    "awaiting_approve": 20,
    "awaiting_verification": 30,
    "awaiting_registration": 40,
    "awaiting_packaging": 50,
    "awaiting_deliver": 60,
    "sent_by_seller": 70,
    "driver_pickup": 80,
    "delivering": 90,
}
TERMINAL_STATUS = frozenset({"delivered", "cancelled", "cancelled_from_split_pending"})
SIDE = frozenset({"arbitration", "client_arbitration", "not_accepted"})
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
    """current обновляет снимок. stale и conflict остаются в истории и снимок не двигают.

    note пишет историю дат, но не стирает уже известный статус.
    """
    new_outcome = new.get("outcome") or outcome_of(new.get("status", ""), new.get("substatus", ""))
    if new_outcome == "loss":
        if current is not None and current.get("outcome") == "loss" and new.get("order_at", "") < current.get("order_at", ""):
            return "stale"
        return "current"
    if not new.get("status") and not new.get("substatus"):
        return "current" if current is None else "note"
    if current is None:
        return "current"
    if current.get("outcome") in LOCKED and new_outcome != current.get("outcome"):
        if new.get("order_at", "") < current.get("order_at", ""):
            return "stale"
        return "conflict"
    if new.get("order_at", "") < current.get("order_at", ""):
        return "stale"
    if new.get("order_at", "") == current.get("order_at", ""):
        same = new.get("status") == current.get("status") and new.get("substatus") == current.get("substatus")
        return "current" if same else "conflict"
    new_rank = RANK.get(new.get("status", ""))
    current_rank = RANK.get(current.get("status", ""))
    if new_rank is not None and current_rank is not None and new_rank < current_rank:
        return "stale"
    known = set(RANK) | set(TERMINAL_STATUS) | set(SIDE)
    if new.get("status") and new.get("status") not in known and current.get("status") in known:
        return "conflict"
    return "current"
