"""HTTP для корзины Тильды.

GET  /healthz, /readyz
GET  /oauth/start, /oauth/callback                      -> вход владельца магазина в Ozon
POST /api/map      {viewport, zoom}                     -> кластеры пунктов на области карты
POST /api/points   {ids: [...]}                         -> адреса и часы пунктов
POST /api/options  {point_id | courier:{lat,lon}, products:[{sku, quantity}], city_code?, amount?}
                                                        -> цена, срок и подписанный расчёт
POST /api/cities   {query}                              -> подсказки городов (справочник СДЭК)
POST /api/city     {code}                               -> название и координаты города
POST /api/cdek/points  {city_code}                      -> пункты и постаматы СДЭК в городе
POST /api/cdek/options {city_code, type: pickup|postamat|courier, point_id?, products:[{sku, quantity}], amount}
                                                        -> цена, срок и подписанный расчёт
POST /api/verify   {quote, price, amount, products?}                       -> проверка подписи и цены перед заказом

Заказы в Ozon и СДЭК не создаются. Ключи наружу не отдаются.
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from tilda_delivery.cdek import Cdek, CdekError
from tilda_delivery.oauth import STATE_TTL, OAuthError, SellerOAuth
from tilda_delivery.ozon import Item, OzonDelivery, OzonError, UnknownProduct, summarize
from tilda_delivery.settings import Settings, is_far
from tilda_delivery.signing import BadQuote, sign, verify

log = logging.getLogger("tilda_delivery")

MAX_BODY = 32 * 1024
MAX_IDS = 50
MAX_PRODUCTS = 100
CACHE_TTL = 600
POINTS_TTL = 6 * 60 * 60
MAX_GRAMS = 30_000
CDEK_PER_MINUTE = 120  # общий потолок запросов к СДЭК мимо кэша
WEIGHTS = json.loads((Path(__file__).parent / "weights.json").read_text(encoding="utf-8"))


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class RateLimiter:
    def __init__(self, per_minute: int):
        self.per_minute = per_minute
        self._hits: dict[str, deque] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            q = self._hits.setdefault(key, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= self.per_minute:
                return False
            q.append(now)
            if len(self._hits) > 10_000:
                self._hits = {k: v for k, v in self._hits.items() if v and now - v[-1] <= 60}
            return True


class Cache:
    def __init__(self, ttl: float = CACHE_TTL, size: int = 2000):
        self.ttl, self.size = ttl, size
        self._data: dict[str, tuple[float, object]] = {}
        self._lock = threading.Lock()

    def get(self, key: str):
        with self._lock:
            hit = self._data.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl:
                return hit[1]
            return None

    def put(self, key: str, value) -> None:
        with self._lock:
            if len(self._data) >= self.size:
                self._data.clear()
            self._data[key] = (time.monotonic(), value)


def build_oauth(settings: Settings) -> SellerOAuth | None:
    if not settings.ozon_oauth:
        return None
    return SellerOAuth(
        token_url=settings.ozon_token_url,
        client_id=settings.ozon_client_id,
        client_secret=settings.ozon_client_secret,
        redirect_uri=settings.ozon_redirect_uri,
        scopes=settings.ozon_scopes,
        seller_id=settings.ozon_seller_id,
        token_file=settings.ozon_token_file,
    )


def build_client(settings: Settings, oauth: SellerOAuth | None = None) -> OzonDelivery | None:
    oauth = oauth or build_oauth(settings)
    if oauth:
        return OzonDelivery(oauth, settings.ozon_base_url)
    if settings.ozon_token:
        return OzonDelivery(settings.ozon_token, settings.ozon_base_url)
    return None


class App:
    def __init__(self, settings: Settings, ozon: OzonDelivery | None = None,
                 oauth: SellerOAuth | None = None, cdek: Cdek | None = None):
        self.settings = settings
        self.oauth = oauth or (None if ozon else build_oauth(settings))
        self.ozon = ozon or build_client(settings, self.oauth)
        self.limiter = RateLimiter(settings.rate_per_minute)
        self.cache = Cache()
        self.cdek = cdek or (Cdek(settings.cdek_account, settings.cdek_password, settings.cdek_base_url)
                             if settings.cdek_ready else None)
        self.cdek_limiter = RateLimiter(CDEK_PER_MINUTE)
        self.places = Cache(ttl=POINTS_TTL, size=300)

    def _auth_state(self) -> str:
        if not self.ozon:
            return "missing"
        if not self.oauth:
            return "token"
        if self.oauth.authorized:
            return "oauth"
        return "login_required" if self.oauth.can_start else "oauth_settings_missing"

    def ready(self) -> dict:
        auth = self._auth_state()
        return {
            "status": "ready" if auth in ("token", "oauth") and self.settings.signing_ready else "not_configured",
            "service": "tilda-delivery",
            "ozon_auth": auth,
            "cdek": "set" if self.cdek else "missing",
            "signing_key": "set" if self.settings.signing_ready else "missing",
            "schema": self.settings.delivery_schema,
            "orders": "off",
        }

    def _need_ozon(self) -> OzonDelivery:
        if not self.ozon:
            raise ApiError(503, "Доставка Ozon не настроена")
        return self.ozon

    def map(self, body: dict) -> dict:
        vp = body.get("viewport")
        zoom = body.get("zoom")
        try:
            lb, rt = vp["left_bottom"], vp["right_top"]
            viewport = {
                "left_bottom": {"lat": float(lb["lat"]), "long": float(lb["long"])},
                "right_top": {"lat": float(rt["lat"]), "long": float(rt["long"])},
            }
            zoom = int(zoom)
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(400, "Нужны viewport.left_bottom, viewport.right_top и zoom") from exc
        if not 0 <= zoom <= 19:
            raise ApiError(400, "zoom от 0 до 19")
        for corner in viewport.values():
            if not (-90 <= corner["lat"] <= 90 and -180 <= corner["long"] <= 180):
                raise ApiError(400, "Координаты вне диапазона")
        # Округляем, чтобы соседние сдвиги карты попадали в кэш.
        key = "map:" + json.dumps([zoom] + [round(c[k], 3) for c in viewport.values() for k in ("lat", "long")])
        cached = self.cache.get(key)
        if cached is None:
            cached = {"clusters": self._need_ozon().clusters(viewport, zoom)}
            self.cache.put(key, cached)
        return cached

    def points(self, body: dict) -> dict:
        ids = body.get("ids")
        if not isinstance(ids, list) or not ids or len(ids) > MAX_IDS:
            raise ApiError(400, f"ids: от 1 до {MAX_IDS} идентификаторов")
        ids = [str(i) for i in ids]
        if not all(i.isdigit() and len(i) <= 20 for i in ids):
            raise ApiError(400, "ids: только числа")
        found, missing = [], []
        for i in ids:
            hit = self.cache.get("pt:" + i)
            (found.append(hit) if hit else missing.append(i))
        if missing:
            for p in self._need_ozon().points(missing):
                self.cache.put("pt:" + p["id"], p)
                found.append(p)
        return {"points": found}

    def _items(self, products) -> list[Item]:
        if not isinstance(products, list) or not products or len(products) > MAX_PRODUCTS:
            raise ApiError(400, "products: от 1 до 100 товаров")
        merged: dict[str, int] = {}
        for p in products:
            if not isinstance(p, dict):
                raise ApiError(400, "products: нужны объекты {sku, quantity}")
            sku = str(p.get("sku") or "").strip()
            try:
                qty = int(p.get("quantity"))
            except (TypeError, ValueError) as exc:
                raise ApiError(400, "quantity должен быть числом") from exc
            if not sku or not 1 <= qty <= 999:
                raise ApiError(422, "У товара нет артикула или неверное количество")
            offer = self.settings.sku_map.get(sku, sku)
            merged[offer] = merged.get(offer, 0) + qty
        return [Item(k, v) for k, v in sorted(merged.items())]

    def options(self, body: dict) -> dict:
        if not self.settings.signing_ready:
            raise ApiError(503, "Доставка Ozon не настроена")
        items = self._items(body.get("products"))
        point_id = body.get("point_id")
        courier = body.get("courier")
        target: dict
        if point_id is not None:
            point_id = str(point_id)
            if not point_id.isdigit():
                raise ApiError(400, "point_id: только число")
            target = {"point_id": point_id}
            kwargs = {"point_id": point_id}
        elif isinstance(courier, dict):
            try:
                lat, lon = float(courier["lat"]), float(courier["lon"])
            except (KeyError, TypeError, ValueError) as exc:
                raise ApiError(400, "courier: нужны lat и lon") from exc
            target = {"courier": [round(lat, 6), round(lon, 6)]}
            kwargs = {"courier": (lat, lon)}
        else:
            raise ApiError(400, "Нужен point_id или courier")
        try:
            result = summarize(self._need_ozon().checkout(items, self.settings.delivery_schema, **kwargs))
        except UnknownProduct:
            return {"available": False, "reason": "UNKNOWN_PRODUCT"}
        if not result["available"]:
            return result
        if self.settings.fixed_price is not None:
            log.info("расчёт Ozon %s, покупателю %s", result["price"], self.settings.fixed_price)
            result["price"], result["currency"] = self.settings.fixed_price, "RUB"
        city_code = self._city_code(body["city_code"]) if body.get("city_code") is not None else None
        amount = self._amount(body)
        # Регион берём у самого пункта: карту можно сдвинуть далеко от выбранного города.
        result["free"] = self._free_point(amount, point_id) if point_id else self._free(amount, city_code)
        if result["free"]:
            result["price"] = 0
        payload = {
            **target,
            "service": "ozon", "free": result["free"], "city_code": city_code,
            "items": [[i.offer_id, i.quantity] for i in items],
            "price": result["price"],
            "methods": result["methods"],
        }
        result["quote"] = sign(payload, self.settings.signing_key, self.settings.quote_ttl)
        result.pop("methods")
        return result

    def _need_cdek(self) -> Cdek:
        if not self.cdek:
            raise ApiError(503, "Доставка СДЭК не настроена")
        if not self.cdek_limiter.allow("cdek"):
            raise ApiError(503, "Слишком много запросов, попробуйте через минуту")
        return self.cdek

    @staticmethod
    def _city_code(raw) -> int:
        if isinstance(raw, bool) or not re.fullmatch(r"[0-9]{1,7}", str(raw)) or int(raw) == 0:
            raise ApiError(400, "Нужен код города")
        return int(raw)

    def cities(self, body: dict) -> dict:
        query = " ".join(str(body.get("query") or "").split())
        if not 2 <= len(query) <= 60:
            raise ApiError(400, "query: от 2 до 60 символов")
        key = "q:" + query.lower()
        found = self.places.get(key)
        if found is None:
            found = {"cities": self._need_cdek().suggest(query)}
            self.places.put(key, found)
        return found

    def city(self, body: dict) -> dict:
        code = self._city_code(body.get("code"))
        found = self.places.get(f"c:{code}")
        if found is None:
            found = self._need_cdek().city(code)
            if not found:
                raise ApiError(404, "Город не найден")
            self.places.put(f"c:{code}", found)
        return found

    def cdek_points(self, body: dict) -> dict:
        code = self._city_code(body.get("city_code"))
        found = self.places.get(f"p:{code}")
        if found is None:
            found = {"points": self._need_cdek().points(code)}
            self.places.put(f"p:{code}", found)
        return found

    def _grams(self, products: list[dict]) -> int:
        """Вес берём со своей стороны: из браузера его можно занизить."""
        total = 0
        for p in products:
            grams = WEIGHTS.get(str(p["sku"]).strip())
            if grams is None:
                try:
                    grams = max(int(p.get("grams") or 0), self.settings.default_grams)
                except (TypeError, ValueError) as exc:
                    raise ApiError(400, "grams должен быть числом") from exc
            total += grams * int(p["quantity"])
        return total

    def _amount(self, body: dict) -> int:
        """Сумма товаров со слов корзины. Попадает в подпись, перед заказом сверяется в verify."""
        try:
            return max(0, int(float(body.get("amount") or 0)))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ApiError(400, "amount должен быть числом") from exc

    def _free(self, amount: int, city_code: int | None) -> bool:
        if not self.settings.free_from or amount < self.settings.free_from or city_code is None:
            return False
        try:
            region = self.city({"code": city_code}).get("region_code")
        except (ApiError, CdekError):
            return False
        return region is not None and region not in self.settings.far_regions

    def _free_point(self, amount: int, point_id: str) -> bool:
        if not self.settings.free_from or amount < self.settings.free_from:
            return False
        try:
            points = self.points({"ids": [point_id]})["points"]
        except OzonError:
            return False
        return bool(points) and not is_far(points[0]["address"], self.settings.far_regions)

    def cdek_options(self, body: dict) -> dict:
        if not self.settings.signing_ready:
            raise ApiError(503, "Доставка СДЭК не настроена")
        items = self._items(body.get("products"))
        code, kind = self._city_code(body.get("city_code")), body.get("type")
        grams = self._grams(body["products"])
        tariffs = {"pickup": self.settings.cdek_tariff_pickup, "postamat": self.settings.cdek_tariff_postamat,
                   "courier": self.settings.cdek_tariff_courier}
        if kind not in tariffs:
            raise ApiError(400, "type: pickup, postamat или courier")
        point_id, limit = None, MAX_GRAMS
        if kind != "courier":
            point_id = str(body.get("point_id") or "")
            point = next((p for p in self.cdek_points({"city_code": code})["points"]
                          if p["id"] == point_id and p["type"] == kind), None)
            if not point:
                return {"available": False, "reason": "POINT_NOT_FOUND"}
            limit = min(limit, point["max_grams"] or limit)
        if grams > limit:
            return {"available": False, "reason": "TOO_HEAVY"}
        side = min(60, max(10, math.ceil((grams * 4) ** (1 / 3))))  # около 4 см³ на грамм
        key = f"t:{code}:{grams}:{tariffs[kind]}"
        found = self.cache.get(key)
        if found is None:
            found = self._need_cdek().tariff(self.settings.cdek_from, code, grams, (side, side, side),
                                             tariffs[kind]) or {}
            self.cache.put(key, found)
        if not found:
            return {"available": False, "reason": "NO_TARIFF"}
        amount = self._amount(body)
        free = self._free(amount, code)
        found = {**found, "price": 0 if free else found["price"], "free": free}
        payload = {
            "service": "cdek", "free": free, "type": kind, "city_code": code, "tariff": tariffs[kind], "grams": grams,
            "items": [[i.offer_id, i.quantity] for i in items], "price": found["price"],
        }
        if point_id:
            payload["point_id"] = point_id
        return {"available": True, "currency": "RUB", **found,
                "quote": sign(payload, self.settings.signing_key, self.settings.quote_ttl)}

    def verify(self, body: dict) -> dict:
        if not self.settings.signing_ready:
            raise ApiError(503, "Доставка Ozon не настроена")
        try:
            data = verify(str(body.get("quote") or ""), self.settings.signing_key)
        except BadQuote as exc:
            return {"ok": False, "reason": str(exc)}
        try:
            price = int(body.get("price"))
        except (TypeError, ValueError):
            return {"ok": False, "reason": "нет цены доставки"}
        if price != data["price"]:
            return {"ok": False, "reason": "цена не совпадает с расчётом"}
        if data.get("free") and self._amount(body) < self.settings.free_from:
            return {"ok": False, "reason": "сумма заказа не указана или меньше порога бесплатной доставки"}
        products = body.get("products")
        if products is not None:
            items = [[i.offer_id, i.quantity] for i in self._items(products)]
            if items != data["items"]:
                return {"ok": False, "reason": "состав заказа изменился"}
        return {"ok": True, "price": data["price"], "service": data.get("service", "ozon"),
                "type": data.get("type"), "city_code": data.get("city_code"),
                "point_id": data.get("point_id"), "courier": data.get("courier")}


ROUTES = {"/api/cities": "cities", "/api/city": "city", "/api/cdek/points": "cdek_points",
          "/api/cdek/options": "cdek_options", "/api/map": "map", "/api/points": "points", "/api/options": "options", "/api/verify": "verify"}


COOKIE = "ozon_oauth_state"


def _cookie(value: str, max_age: int) -> str:
    # Lax: cookie должна прийти при возврате с сайта Ozon.
    return f"{COOKIE}={value}; Max-Age={max_age}; Path=/oauth; Secure; HttpOnly; SameSite=Lax"


def _handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "tilda-delivery"
        sys_version = ""

        def log_message(self, fmt, *args):  # без IP и тел запросов в логах
            log.debug("%s %s", self.command, urlparse(self.path).path)

        def _origin(self) -> str | None:
            origin = (self.headers.get("Origin") or "").rstrip("/")
            return origin if origin in app.settings.origins else None

        def _send(self, status: int, body: dict) -> None:
            raw = json.dumps(body, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            origin = self._origin()
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")
            self.end_headers()
            self.wfile.write(raw)

        def do_OPTIONS(self):
            origin = self._origin()
            self.send_response(204 if origin else 403)
            if origin:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Access-Control-Allow-Methods", "POST")
                self.send_header("Access-Control-Allow-Headers", "Content-Type")
                self.send_header("Access-Control-Max-Age", "600")
                self.send_header("Vary", "Origin")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _page(self, status: int, text: str, cookie: str = "") -> None:
            raw = text.encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Content-Type-Options", "nosniff")
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(raw)

        def _ip(self) -> str:
            return (self.headers.get("X-Forwarded-For") or self.client_address[0]).split(",")[0].strip()

        def _oauth_start(self) -> None:
            try:
                url, state = app.oauth.start()
            except OAuthError as exc:
                return self._page(503, str(exc))
            self.send_response(302)
            self.send_header("Location", url)
            self.send_header("Set-Cookie", _cookie(state, STATE_TTL))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _oauth_callback(self) -> None:
            query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
            try:
                jar = SimpleCookie(self.headers.get("Cookie") or "")
            except CookieError:
                jar = SimpleCookie()
            saved = jar[COOKIE].value if COOKIE in jar else ""
            try:
                app.oauth.finish(query.get("code", ""), query.get("state", ""), saved)
            except OAuthError as exc:
                log.warning("oauth: %s", exc)
                return self._page(400, f"Не получилось: {exc}", _cookie("", 0))
            log.info("oauth: доступ магазина получен")
            self._page(200, "Готово: Ozon Доставка подключена. Вкладку можно закрыть.", _cookie("", 0))

        def do_GET(self):
            path = urlparse(self.path).path
            if path == "/healthz":
                self._send(200, {"status": "ok"})
            elif path == "/readyz":
                self._send(200, app.ready())
            elif path in ("/oauth/start", "/oauth/callback") and app.oauth:
                if not app.limiter.allow(self._ip()):
                    return self._page(429, "Слишком много запросов")
                self._oauth_start() if path == "/oauth/start" else self._oauth_callback()
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):
            path = urlparse(self.path).path
            name = ROUTES.get(path)
            if not name:
                return self._send(404, {"error": "not found"})
            if not app.limiter.allow(self._ip()):
                return self._send(429, {"error": "Слишком много запросов"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 < length <= MAX_BODY:
                return self._send(413 if length > MAX_BODY else 400, {"error": "Неверный размер запроса"})
            try:
                body = json.loads(self.rfile.read(length))
                if not isinstance(body, dict):
                    raise ValueError
            except ValueError:
                return self._send(400, {"error": "Нужен JSON-объект"})
            try:
                self._send(200, getattr(app, name)(body))
            except ApiError as exc:
                self._send(exc.status, {"error": str(exc)})
            except CdekError as exc:
                log.warning("cdek %s: %s", path, exc)
                self._send(exc.status, {"error": "СДЭК сейчас недоступен, попробуйте ещё раз"})
            except OzonError as exc:
                log.warning("ozon %s: %s", path, exc)
                self._send(exc.status, {"error": "Ozon сейчас недоступен, попробуйте ещё раз"})
            except Exception:
                log.exception("ошибка %s", path)
                self._send(500, {"error": "Внутренняя ошибка"})

    return Handler


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), _handler(app))
