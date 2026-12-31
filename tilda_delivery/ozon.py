"""Клиент раздела «Ozon Доставка» Seller API. Только чтение: карта, точки, варианты доставки.

Методы и поля взяты из сохранённой документации Seller API (раздел «Ozon Доставка»):
POST /v1/delivery/map, /v1/delivery/point/info, /v2/delivery/checkout.
Вложенные схемы `items` и `delivery_type` у /v2/delivery/checkout в сохранённой странице свёрнуты,
их формат здесь собран по примеру запроса и не проверен живым кабинетом. Проверка: `probe`.
"""

from __future__ import annotations

import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation

import httpx


class OzonError(RuntimeError):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


@dataclass(frozen=True)
class Item:
    offer_id: str
    quantity: int


class ClientCredentials:
    """OAuth2 client_credentials: POST token_url, кэш токена до истечения минус запас.

    Формат по стандарту OAuth2 (RFC 6749, 4.4): форма grant_type/client_id/client_secret,
    в ответе access_token и expires_in. Живым кабинетом не проверено.
    """

    MARGIN = 60

    def __init__(self, token_url: str, client_id: str, client_secret: str,
                 transport: httpx.BaseTransport | None = None, clock=time.monotonic):
        self._url, self._id, self._secret = token_url, client_id, client_secret
        self._http = httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), transport=transport)
        self._clock = clock
        self._token = ""
        self._expires = 0.0
        self._lock = threading.Lock()

    def close(self) -> None:
        self._http.close()

    def invalidate(self) -> None:
        with self._lock:
            self._token, self._expires = "", 0.0

    def __call__(self) -> str:
        with self._lock:
            if self._token and self._clock() < self._expires:
                return self._token
            try:
                resp = self._http.post(self._url, data={
                    "grant_type": "client_credentials",
                    "client_id": self._id,
                    "client_secret": self._secret,
                })
            except httpx.HTTPError as exc:
                raise OzonError(f"Ozon OAuth не ответил: {type(exc).__name__}", 503) from exc
            if resp.status_code >= 400:
                raise OzonError(f"Ozon OAuth вернул {resp.status_code}", 503)
            try:
                data = resp.json()
                token = str(data["access_token"])
                ttl = int(data.get("expires_in") or 1800)
            except (ValueError, KeyError, TypeError) as exc:
                raise OzonError("Ozon OAuth вернул ответ без access_token", 503) from exc
            if not token:
                raise OzonError("Ozon OAuth вернул пустой токен", 503)
            self._token = token
            self._expires = self._clock() + max(ttl - self.MARGIN, 30)
            return token


class OzonDelivery:
    def __init__(self, token: str | ClientCredentials, base_url: str,
                 transport: httpx.BaseTransport | None = None):
        self._auth = token if isinstance(token, ClientCredentials) else None
        self._static = token if isinstance(token, str) else ""
        self._http = httpx.Client(
            base_url=base_url,
            timeout=httpx.Timeout(10.0, connect=5.0),
            headers={"Content-Type": "application/json"},
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()
        if self._auth:
            self._auth.close()

    def _bearer(self) -> str:
        return self._auth() if self._auth else self._static

    def _post(self, path: str, body: dict, retry: bool = True) -> dict:
        try:
            resp = self._http.post(path, json=body, headers={"Authorization": f"Bearer {self._bearer()}"})
        except httpx.HTTPError as exc:
            raise OzonError(f"Ozon не ответил: {type(exc).__name__}") from exc
        if resp.status_code == 429:
            raise OzonError("Ozon: превышен лимит запросов", 503)
        if resp.status_code == 401 and self._auth and retry:
            # Токен могли отозвать раньше срока: берём новый один раз.
            self._auth.invalidate()
            return self._post(path, body, retry=False)
        if resp.status_code in (401, 403):
            raise OzonError("Ozon отклонил токен", 503)
        if resp.status_code >= 400:
            raise OzonError(f"Ozon вернул {resp.status_code}")
        try:
            data = resp.json()
        except ValueError as exc:
            raise OzonError("Ozon вернул не JSON") from exc
        if not isinstance(data, dict):
            raise OzonError("Ozon вернул неожиданный ответ")
        return data

    def clusters(self, viewport: dict, zoom: int) -> list[dict]:
        data = self._post("/v1/delivery/map", {"viewport": viewport, "zoom": zoom})
        out = []
        for c in data.get("clusters") or []:
            coord = c.get("coordinate") or {}
            out.append({
                "lat": coord.get("lat"),
                "lon": coord.get("long"),
                "count": int(c.get("points_count") or 0),
                "ids": [str(x) for x in c.get("map_point_ids") or []],
                "same_building": bool(c.get("is_same_building")),
                "viewport": c.get("viewport"),
            })
        return out

    def points(self, ids: list[str]) -> list[dict]:
        data = self._post("/v1/delivery/point/info", {"map_point_ids": ids})
        out = []
        for p in data.get("points") or []:
            m = p.get("delivery_method") or {}
            coord = m.get("coordinates") or {}
            details = m.get("address_details") or {}
            out.append({
                "id": str(m.get("map_point_id") or ""),
                "name": m.get("name") or "",
                "type": (m.get("delivery_type") or {}).get("name") or "",
                "address": m.get("address") or "",
                "city": details.get("city") or "",
                "lat": coord.get("lat"),
                "lon": coord.get("long"),
                "hours": _hours(m.get("working_hours") or []),
                "storage_days": m.get("storage_period"),
                "enabled": bool(p.get("enabled")),
            })
        return [p for p in out if p["id"]]

    def checkout(self, items: list[Item], schema: str, *, point_id: str | None = None,
                 courier: tuple[float, float] | None = None, phone: str | None = None) -> dict:
        if point_id:
            delivery_type = {"pick_up": {"map_point_id": int(point_id)}}
        elif courier:
            delivery_type = {"courier": {"coordinates": {"latitude": courier[0], "longitude": courier[1]}}}
        else:
            raise ValueError("нужен point_id или courier")
        body: dict = {
            "delivery_schema": schema,
            "delivery_type": delivery_type,
            "items": [{"offer_id": i.offer_id, "quantity": i.quantity} for i in items],
        }
        if phone:
            body["buyer_phone"] = phone
        return self._post("/v2/delivery/checkout", body)


def summarize(checkout: dict) -> dict:
    """Сводит сплиты /v2/delivery/checkout в один ответ для корзины."""
    splits = checkout.get("splits") or []
    if not splits:
        return {"available": False, "reason": "EMPTY_DELIVERY_METHODS"}
    total = Decimal(0)
    currency = ""
    date_from: datetime | None = None
    date_to: datetime | None = None
    methods = []
    for s in splits:
        reasons = [s.get("unavailable_reason")] + [
            i.get("unavailable_reason") for i in s.get("items") or []
        ]
        bad = next((r for r in reasons if r and r != "UNSPECIFIED"), None)
        commissions = s.get("commissions")
        if bad or not commissions:
            return {"available": False, "reason": bad or "DELIVERY_UNAVAILABLE"}
        amount = (commissions.get("total") or {})
        try:
            total += Decimal(str(amount.get("amount") or "0"))
        except InvalidOperation:
            return {"available": False, "reason": "BAD_PRICE"}
        currency = currency or amount.get("currency") or "RUB"
        method = s.get("delivery_method") or {}
        methods.append({"id": method.get("id"), "warehouse_id": s.get("warehouse_id"),
                        "schema": s.get("delivery_schema")})
        slots = method.get("timeslots") or []
        for slot in slots:
            rng = slot.get("client_date_range") or {}
            f, t = _dt(rng.get("from")), _dt(rng.get("to"))
            if f and (date_from is None or f < date_from):
                date_from = f
            if t and (date_to is None or t > date_to):
                date_to = t
    return {
        "available": True,
        "price": int(math.ceil(total)),
        "currency": currency,
        "date_from": date_from.date().isoformat() if date_from else None,
        "date_to": date_to.date().isoformat() if date_to else None,
        "methods": methods,
    }


def _dt(raw) -> datetime | None:
    if not raw:
        return None
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None


def _hours(days: list[dict]) -> str:
    """Часы работы первого дня в виде «09:00–21:00». Полное расписание корзине не нужно."""
    for day in days:
        for period in day.get("periods") or []:
            lo, hi = period.get("min") or {}, period.get("max") or {}
            if lo and hi:
                return f"{lo.get('hours', 0):02d}:{lo.get('minutes', 0):02d}–{hi.get('hours', 0):02d}:{hi.get('minutes', 0):02d}"
    return ""
