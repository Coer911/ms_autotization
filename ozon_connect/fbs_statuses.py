"""Коды статуса FBS, как они записаны в публичных перечислениях Seller API.

Сверка 02.12.2026. Официальный docs.ozon.ru из этой среды снова не открылся.
Списки взяты из перечисления PostingStatus и PostingSubstatus
(packify-org/marketplace_apis, reference/ozon/posting/enums).
Неизвестный код сохраняется как есть и не превращается в потерю или возврат.

Потери и утилизации в этих списках нет. Подстатус posting_returned_to_warehouse
означает «вернулось на склад», а не документ возврата МойСклад.
"""

from __future__ import annotations

STATUSES = frozenset({
    "acceptance_in_progress",
    "arbitration",
    "awaiting_approve",
    "awaiting_deliver",
    "awaiting_packaging",
    "awaiting_registration",
    "awaiting_verification",
    "cancelled",
    "cancelled_from_split_pending",
    "client_arbitration",
    "delivered",
    "delivering",
    "driver_pickup",
    "not_accepted",
    "sent_by_seller",
})

SUBSTATUSES = frozenset({
    "posting_acceptance_in_progress",
    "posting_in_arbitration",
    "posting_created",
    "posting_in_carriage",
    "posting_not_in_carriage",
    "posting_registered",
    "posting_transferring_to_delivery",
    "posting_awaiting_passport_data",
    "posting_awaiting_registration",
    "posting_registration_error",
    "posting_split_pending",
    "posting_canceled",
    "posting_in_client_arbitration",
    "posting_delivered",
    "posting_received",
    "posting_conditionally_delivered",
    "posting_in_courier_service",
    "posting_in_pickup_point",
    "posting_on_way_to_city",
    "posting_on_way_to_pickup_point",
    "posting_returned_to_warehouse",
    "posting_transferred_to_courier_service",
    "posting_driver_pick_up",
    "posting_not_in_sort_center",
    "sent_by_seller",
})


def split_state(value: str) -> tuple[str, str]:
    """Вернуть (status, substatus). Чужой код остаётся только в ozon_state вызывающего кода."""
    if value in STATUSES and value not in SUBSTATUSES:
        return value, ""
    if value in SUBSTATUSES and value not in STATUSES:
        return "", value
    if value in STATUSES:
        return value, ""
    return "", ""
