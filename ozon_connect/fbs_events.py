"""Нормализованное событие FBS и запись в очередь SQLite.

Push сюда не подписывается и HTTP-маршрут не открывает. Повтор того же факта
даёт duplicate. Состояние очереди held: строка сохранена и в МойСклад не уходит.
"""

from __future__ import annotations

import hashlib
import json
import re
from decimal import Decimal

from ozon_connect.errors import OzonError
from ozon_connect.fbs_policy import classify, loss_plan
from ozon_connect.fbs_statuses import split_state
from ozon_connect.settings import Route

# Типы из описания пушей Seller API (зеркало etozhearut/ozon-seller-api, 02.12.2026)
# и полей github.com/diphantxm/ozon-api-client/ozon/notifications.
_STORED = frozenset({
    "TYPE_NEW_POSTING",
    "TYPE_POSTING_CANCELLED",
    "TYPE_STATE_CHANGED",
    "TYPE_CUTOFF_DATE_CHANGED",
    "TYPE_DELIVERY_DATE_CHANGED",
})
_IGNORED = frozenset({
    "TYPE_CREATE_OR_UPDATE_ITEM",
    "TYPE_CREATE_ITEM",
    "TYPE_UPDATE_ITEM",
    "TYPE_PRICE_INDEX_CHANGED",
    "TYPE_STOCKS_CHANGED",
    "TYPE_NEW_MESSAGE",
    "TYPE_UPDATE_MESSAGE",
    "TYPE_MESSAGE_READ",
    "TYPE_CHAT_CLOSED",
})


def parse_push(body: object) -> tuple[str, dict | None]:
    """ping, ignore или event. Лишние поля, чат и цены не сохраняются."""
    if not isinstance(body, dict):
        raise OzonError("push FBS не объект", "PUSH")
    message_type = body.get("message_type")
    if message_type == "TYPE_PING":
        return "ping", None
    if message_type in _IGNORED:
        return "ignore", None
    if message_type not in _STORED:
        return "ignore", None
    posting = _text(body.get("posting_number"), "posting_number")
    warehouse = _id(body.get("warehouse_id"), "warehouse_id")
    row = _blank(posting, "push", message_type)
    row["warehouse_id"] = warehouse
    if message_type == "TYPE_NEW_POSTING":
        row["in_process_at"] = _text(body.get("in_process_at"), "in_process_at")
        row["observed_at"] = row["in_process_at"]
        row["lines_json"] = _lines(body.get("products"))
    elif message_type == "TYPE_POSTING_CANCELLED":
        row["ozon_state"] = _text(body.get("new_state"), "new_state")
        row["previous_state"] = _optional(body.get("old_state"), "old_state")
        row["observed_at"] = _text(body.get("changed_state_date"), "changed_state_date")
        row["lines_json"] = _lines(body.get("products"))
        _apply_state(row)
        reason = body.get("reason")
        if reason is not None and not isinstance(reason, dict):
            raise OzonError("reason должен быть объектом", "PUSH")
        if isinstance(reason, dict) and reason.get("id") is not None:
            row["cancel_reason_id"] = _id(reason.get("id"), "reason.id")
    elif message_type == "TYPE_STATE_CHANGED":
        row["ozon_state"] = _text(body.get("new_state"), "new_state")
        row["observed_at"] = _text(body.get("changed_state_date"), "changed_state_date")
        _apply_state(row)
    elif message_type == "TYPE_CUTOFF_DATE_CHANGED":
        row["shipment_date"] = _text(body.get("new_cutoff_date"), "new_cutoff_date")
        row["observed_at"] = row["shipment_date"]
        row["previous_state"] = _text(body.get("old_cutoff_date"), "old_cutoff_date")
    else:
        row["delivering_date"] = _text(body.get("new_delivery_date_begin"), "new_delivery_date_begin")
        row["delivery_end"] = _text(body.get("new_delivery_date_end"), "new_delivery_date_end")
        row["observed_at"] = row["delivering_date"]
        row["previous_state"] = _text(body.get("old_delivery_date_begin"), "old_delivery_date_begin")
    return "event", row


def poll_row(account_id: str, posting: dict, message_type: str = "POLL_SNAPSHOT") -> dict:
    """Снимок списка v4. Имя покупателя и сырой ответ не входят в строку."""
    if not re.fullmatch(r"[A-Z_]{1,40}", message_type):
        raise OzonError("тип снимка FBS задан неверно", "FBS")
    number = _text(posting.get("posting_number"), "posting_number")
    row = _blank(number, "poll", message_type)
    row["account_id"] = account_id
    row["status"] = _text(posting.get("status"), "status")
    row["substatus"] = _optional(posting.get("substatus"), "substatus")
    row["ozon_state"] = row["status"]
    delivery = posting.get("delivery_method") or {}
    if not isinstance(delivery, dict):
        raise OzonError("delivery_method должен быть объектом", "FBS")
    row["warehouse_id"] = _id(delivery.get("warehouse_id"), "warehouse_id") if delivery.get("warehouse_id") is not None else ""
    row["in_process_at"] = _optional(posting.get("in_process_at"), "in_process_at")
    row["shipment_date"] = _optional(posting.get("shipment_date"), "shipment_date")
    row["delivering_date"] = _optional(posting.get("delivering_date"), "delivering_date")
    row["cancel_reason_id"] = _cancel_id(posting)
    row["cancellation_type"] = _cancel_type(posting)
    row["cancelled_after_ship"] = _after_ship(posting)
    row["observed_at"] = row["in_process_at"] or row["shipment_date"]
    row["lines_json"] = _poll_lines(posting.get("products", []))
    return row


def seal(account_id: str, row: dict, received_at: str, route: Route | None = None) -> dict:
    row = dict(row)
    row["account_id"] = account_id
    row["received_at"] = received_at
    row["order_at"] = received_at if row["source"] == "poll" else row["observed_at"]
    row.update(classify(row["status"], row["substatus"]))
    _apply_route(row, route)
    row["event_key"] = _key(row)
    return row


def loss_row(account_id: str, posting_number: str, received_at: str, route: Route | None = None) -> dict:
    """Отметка потери в своей базе. МойСклад не вызывается, остаток не возвращается."""
    plan = loss_plan(posting_number)
    row = _blank(posting_number.strip(), "loss", "LOSS_MARK")
    row["outcome"] = plan["outcome"]
    row["loss_comment"] = plan["loss_comment"]
    row["ms_state_required"] = plan["ms_state_required"]
    row["stock_return_allowed"] = plan["stock_return_allowed"]
    row["ms_write"] = plan["ms_write"]
    row["observed_at"] = received_at
    row["account_id"] = account_id
    row["received_at"] = received_at
    row["order_at"] = received_at
    _apply_route(row, route)
    row["event_key"] = _key(row)
    if plan["stock_return_allowed"] or plan["ms_write"] or not row["loss_comment"]:
        raise OzonError("отметка потери собрана неверно", "LOSS")
    return row


def _blank(posting_number: str, source: str, message_type: str) -> dict:
    return {
        "posting_number": posting_number,
        "source": source,
        "message_type": message_type,
        "status": "",
        "substatus": "",
        "ozon_state": "",
        "previous_state": "",
        "warehouse_id": "",
        "shipment_date": "",
        "in_process_at": "",
        "delivering_date": "",
        "delivery_end": "",
        "cancel_reason_id": "",
        "cancellation_type": "",
        "cancelled_after_ship": "",
        "observed_at": "",
        "lines_json": "[]",
        "organization": "",
        "project": "",
        "ms_store": "",
        "route_ready": 0,
        "outcome": "open",
        "ms_state_required": "",
        "loss_comment": "",
    }


def _apply_state(row: dict) -> None:
    status, substatus = split_state(row["ozon_state"])
    row["status"] = status
    row["substatus"] = substatus


def _key(row: dict) -> str:
    fact = "|".join((
        row["account_id"], "fbs", row["posting_number"], row["message_type"],
        row["status"], row["substatus"], row["ozon_state"], row["previous_state"],
        row["warehouse_id"], row["shipment_date"], row["in_process_at"],
        row["delivering_date"], row["delivery_end"], row["cancel_reason_id"],
        row["cancellation_type"], row["cancelled_after_ship"], row["observed_at"], row["lines_json"],
        row["organization"], row["project"], row["ms_store"], row["loss_comment"],
    ))
    if len(fact) <= 255 and "\n" not in fact:
        return fact
    return hashlib.sha256(fact.encode()).hexdigest()


def resolve_route(route: Route | None, warehouse_id: str = "") -> dict:
    """Актуальные поля маршрута. Для плана не брать устаревший route_ready из снимка."""
    if route is None:
        return {"organization": "", "project": "", "ms_store": "", "route_ready": 0}
    mapping = dict(route.warehouse_stores)
    warehouse = warehouse_id or ""
    exact = not (warehouse and mapping and warehouse not in mapping)
    store = mapping.get(warehouse, route.store) if warehouse else route.store
    return {
        "organization": route.organization,
        "project": route.project,
        "ms_store": store,
        "route_ready": 1 if route.ready and exact else 0,
    }


def _apply_route(row: dict, route: Route | None) -> None:
    row.update(resolve_route(route, row.get("warehouse_id") or ""))


def _cancel_id(posting: dict) -> str:
    value = posting.get("cancel_reason_id")
    nested = posting.get("cancellation")
    if nested is not None and not isinstance(nested, dict):
        raise OzonError("cancellation должен быть объектом", "FBS")
    if isinstance(nested, dict) and nested.get("cancel_reason_id") is not None:
        nested_id = nested.get("cancel_reason_id")
        if value not in (None, "", nested_id) and str(value) != str(nested_id):
            raise OzonError("cancel_reason_id расходится", "FBS")
        value = nested_id
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        raise OzonError("cancel_reason_id должен быть числом", "FBS")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value.isdigit() and len(value) <= 20:
        return value
    raise OzonError("cancel_reason_id должен быть числом", "FBS")


def _cancel_type(posting: dict) -> str:
    nested = posting.get("cancellation")
    if not isinstance(nested, dict):
        return ""
    return _optional(nested.get("cancellation_type"), "cancellation_type")


def _after_ship(posting: dict) -> str:
    nested = posting.get("cancellation")
    if not isinstance(nested, dict) or nested.get("cancelled_after_ship") is None:
        return ""
    value = nested["cancelled_after_ship"]
    if value is True:
        return "1"
    if value is False:
        return "0"
    raise OzonError("cancelled_after_ship должен быть bool", "FBS")


def _lines(products: object) -> str:
    if not isinstance(products, list):
        raise OzonError("products должен быть списком", "PUSH")
    rows = []
    for index, item in enumerate(products):
        if not isinstance(item, dict):
            raise OzonError(f"товар {index} не объект", "PUSH")
        quantity = item.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
            raise OzonError(f"quantity товара {index} должно быть целым", "PUSH")
        rows.append({"quantity": quantity, "sku": _id(item.get("sku"), f"sku товара {index}")})
    rows.sort(key=lambda item: (item["sku"], item["quantity"]))
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"))


def _poll_lines(products: object) -> str:
    if products is None:
        return "[]"
    if not isinstance(products, list) or len(products) > 500:
        raise OzonError("products должен быть списком не длиннее 500", "FBS")
    rows = []
    for index, item in enumerate(products):
        if not isinstance(item, dict):
            raise OzonError(f"товар {index} не объект", "FBS")
        quantity = item.get("quantity")
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 0:
            raise OzonError(f"quantity товара {index} должно быть целым", "FBS")
        price = item.get("price", "")
        currency = item.get("currency_code", "")
        if isinstance(price, dict):
            if not currency:
                currency = price.get("currency", "")
            price = price.get("amount", "")
        if price is None:
            price = ""
        if isinstance(price, (int, float)) and not isinstance(price, bool):
            price = str(Decimal(str(price)))
        if not isinstance(price, str):
            raise OzonError(f"price товара {index} должна быть строкой, числом или amount", "FBS")
        if currency is None:
            currency = ""
        if not isinstance(currency, str) or len(currency) > 8:
            raise OzonError(f"currency_code товара {index} должна быть короткой строкой", "FBS")
        rows.append({
            "currency_code": currency,
            "offer_id": _optional(item.get("offer_id"), "offer_id", 255),
            "price": price,
            "quantity": quantity,
            "sku": _id(item.get("sku"), f"sku товара {index}") if item.get("sku") is not None else "",
        })
    rows.sort(key=lambda item: (item["offer_id"], item["sku"], item["quantity"]))
    return json.dumps(rows, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _text(value: object, field: str, limit: int = 80) -> str:
    if not isinstance(value, str) or value == "":
        raise OzonError(f"в событии нет {field}", "FBS")
    if len(value) > limit:
        raise OzonError(f"{field} длиннее {limit}", "FBS")
    return value


def _optional(value: object, field: str, limit: int = 80) -> str:
    if value is None or value == "":
        return ""
    return _text(value, field, limit)


def _id(value: object, field: str) -> str:
    if isinstance(value, bool) or value is None:
        raise OzonError(f"в событии нет {field}", "PUSH")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str) and value != "" and len(value) <= 64:
        return value
    raise OzonError(f"{field} должен быть числом или строкой", "PUSH")
