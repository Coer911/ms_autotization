"""Коды возврата из Seller API. Сеть не вызывается, статусы отправления не пополняются.

Снимок swagger https://docs.ozon.ru/api/seller/swagger.json от 2026-10-18,
sha256 ef61016684019c711e701955c34b2640695f2fdfd0adcf6eb079a6897edf7ab1.
Живой кабинет из этой среды не вызывался.
"""

from __future__ import annotations

# POST /v1/returns/list, фильтр visual_status_name. Это статус возврата, не статус FBS.
RETURN_VISUAL = frozenset({
    "DisputeOpened",
    "OnSellerApproval",
    "ArrivedAtReturnPlace",
    "OnSellerClarification",
    "OnSellerClarificationAfterPartialCompensation",
    "OfferedPartialCompensation",
    "ReturnMoneyApproved",
    "PartialCompensationReturned",
    "CancelledDisputeNotOpen",
    "Rejected",
    "CrmRejected",
    "Cancelled",
    "Approved",
    "ApprovedByOzon",
    "ReceivedBySeller",
    "MovingToSeller",
    "ReturningToSellerByCourier",
    "Utilizing",
    "Utilized",
    "MoneyReturned",
    "PartialCompensationInProcess",
    "DisputeYouOpened",
    "CompensationRejected",
    "DisputeOpening",
    "CompensationOffered",
    "WaitingCompensation",
    "SendingError",
    "CompensationRejectedBySla",
    "CompensationRejectedBySeller",
    "MovingToOzon",
    "ReturnedToOzon",
    "MoneyReturnedBySystem",
    "WaitingShipment",
})

# Есть в enum фильтра отчёта /v2, в описании фильтра /v1/returns/list этого кода нет.
REPORT_ONLY_VISUAL = frozenset({"ReturnCompensated"})

# Утилизация возврата. Не статус отправления и не документ потери МойСклад.
UTILIZATION_VISUAL = frozenset({"Utilizing", "Utilized"})


def return_signal(code: str) -> str:
    """unknown не считается потерей. Неизвестный код сюда не дописывается."""
    if code in UTILIZATION_VISUAL:
        return "utilization"
    if code in RETURN_VISUAL or code in REPORT_ONLY_VISUAL:
        return "return"
    return "unknown"


def cancel_reason_id(item: dict) -> int:
    """Из ответа списка причин остаётся только числовой id. Текст причины не хранится."""
    raw = item.get("id")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("id")
    return raw
