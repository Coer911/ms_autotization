"""Клиент СДЭК API v2. Только чтение: города, пункты, тарифы. Заказы не создаются.

Документация: https://apidoc.cdek.ru/. Формат проверен на тестовой среде api.edu.cdek.ru.
"""

from __future__ import annotations

import logging
import threading
import time
from decimal import ROUND_CEILING, Decimal, InvalidOperation

import httpx

log = logging.getLogger("tilda_delivery")

MARGIN = 60
MAX_PAGES = 20
KINDS = {"PVZ": "pickup", "POSTAMAT": "postamat"}


class CdekError(RuntimeError):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.status = status


class Cdek:
    def __init__(self, account: str, password: str, base_url: str,
                 transport: httpx.BaseTransport | None = None, clock=time.monotonic):
        self._account, self._password = account, password
        self._http = httpx.Client(base_url=base_url, timeout=httpx.Timeout(20.0, connect=5.0), transport=transport)
        self._clock = clock
        self._lock = threading.Lock()
        self._token, self._expires = "", 0.0
        self._slots = threading.BoundedSemaphore(4)  # не занимаем СДЭК всеми потоками сразу

    def close(self) -> None:
        self._http.close()

    def _bearer(self, rejected: str = "") -> str:
        with self._lock:
            if self._token and self._token != rejected and self._clock() < self._expires:
                return self._token
            try:
                resp = self._http.post("/v2/oauth/token", data={
                    "grant_type": "client_credentials",
                    "client_id": self._account,
                    "client_secret": self._password,
                })
                if resp.status_code >= 400:
                    raise CdekError(f"СДЭК не выдал токен: {resp.status_code}", 503)
                data = resp.json()
                self._token = str(data["access_token"])
                self._expires = self._clock() + max(int(data.get("expires_in") or 1800) - MARGIN, 30)
            except httpx.HTTPError as exc:
                raise CdekError(f"СДЭК не ответил: {type(exc).__name__}", 503) from exc
            except (ValueError, KeyError, TypeError) as exc:
                raise CdekError("СДЭК вернул ответ без токена", 503) from exc
            return self._token

    def _call(self, method: str, path: str, **kwargs) -> httpx.Response:
        if not self._slots.acquire(timeout=5):
            raise CdekError("Слишком много запросов к СДЭК", 503)
        try:
            return self._send(method, path, **kwargs)
        finally:
            self._slots.release()

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        token = self._bearer()
        for attempt in (1, 2):
            try:
                resp = self._http.request(method, path, headers={"Authorization": f"Bearer {token}"}, **kwargs)
            except httpx.HTTPError as exc:
                raise CdekError(f"СДЭК не ответил: {type(exc).__name__}") from exc
            if resp.status_code != 401 or attempt == 2:
                break
            token = self._bearer(rejected=token)
        if resp.status_code >= 400:
            log.warning("cdek %s: %s", path, resp.status_code)
            raise CdekError(f"СДЭК вернул {resp.status_code}", 503 if resp.status_code in (401, 403, 429) else 502)
        return resp

    @staticmethod
    def _json(resp: httpx.Response, kind: type):
        try:
            data = resp.json()
        except ValueError as exc:
            raise CdekError("СДЭК вернул не JSON") from exc
        if not isinstance(data, kind):
            raise CdekError("СДЭК вернул неожиданный ответ")
        return data

    def suggest(self, name: str) -> list[dict]:
        resp = self._call("GET", "/v2/location/suggest/cities", params={"name": name, "country_code": "RU"})
        return [{"code": c["code"], "name": str(c.get("full_name") or "").removesuffix(", Россия")}
                for c in self._json(resp, list) if isinstance(c.get("code"), int)][:10]

    def city(self, code: int) -> dict | None:
        rows = self._json(self._call("GET", "/v2/location/cities", params={"code": code}), list)
        if not rows:
            return None
        c = rows[0]
        return {"code": code, "name": c.get("city") or "", "region": c.get("region") or "",
                "region_code": c.get("region_code"),
                "lat": c.get("latitude"), "lon": c.get("longitude")}

    def points(self, city_code: int) -> list[dict]:
        out: list[dict] = []
        for page in range(MAX_PAGES):
            resp = self._call("GET", "/v2/deliverypoints",
                              params={"city_code": city_code, "is_handout": "true", "size": 1000, "page": page})
            for p in self._json(resp, list):
                loc = p.get("location") or {}
                kind = KINDS.get(p.get("type"))
                if not kind or p.get("status", "ACTIVE") != "ACTIVE" or loc.get("latitude") is None:
                    continue
                out.append({
                    "id": str(p.get("code") or ""),
                    "type": kind,
                    "city": loc.get("city") or "",
                    "address": loc.get("address") or "",
                    "hours": p.get("work_time") or "",
                    "lat": loc.get("latitude"),
                    "lon": loc.get("longitude"),
                    "max_grams": round(float(p["weight_max"]) * 1000) if p.get("weight_max") else None,
                })
            try:
                total = int(resp.headers.get("X-Total-Pages") or 1)
            except ValueError:
                total = 1
            if page + 1 >= total:
                break
        return [p for p in out if p["id"]]

    def tariff(self, from_code: int, to_code: int, grams: int, size: tuple[int, int, int], tariff: int) -> dict | None:
        """Цена и срок одного тарифа. None: СДЭК не возит этим тарифом по такому направлению."""
        data = self._json(self._call("POST", "/v2/calculator/tarifflist", json={
            "type": 1,
            "from_location": {"code": from_code},
            "to_location": {"code": to_code},
            "packages": [{"weight": grams, "length": size[0], "width": size[1], "height": size[2]}],
        }), dict)
        row = next((t for t in data.get("tariff_codes") or [] if t.get("tariff_code") == tariff), None)
        if not row:
            return None
        try:
            price = int(Decimal(str(row["delivery_sum"])).to_integral_value(ROUND_CEILING))
        except (KeyError, InvalidOperation) as exc:
            raise CdekError("СДЭК вернул тариф без цены") from exc
        return {"price": price, "days_min": row.get("period_min"), "days_max": row.get("period_max")}
