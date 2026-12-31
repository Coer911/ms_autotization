"""HTTP для корзины Тильды.

GET  /healthz, /readyz
GET  /oauth/start, /oauth/callback                      -> вход владельца магазина в Ozon
POST /api/map      {viewport, zoom}                     -> кластеры пунктов на области карты
POST /api/points   {ids: [...]}                         -> адреса и часы пунктов
POST /api/options  {point_id | courier:{lat,lon}, products:[{sku, quantity}]}
                                                        -> цена, срок и подписанный расчёт
POST /api/verify   {quote, price}                       -> проверка подписи и цены перед заказом

Заказы в Ozon не создаются. Ключ Ozon наружу не отдаётся.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from tilda_delivery.oauth import STATE_TTL, OAuthError, SellerOAuth
from tilda_delivery.ozon import Item, OzonDelivery, OzonError, UnknownProduct, summarize
from tilda_delivery.settings import Settings
from tilda_delivery.signing import BadQuote, sign, verify

log = logging.getLogger("tilda_delivery")

MAX_BODY = 32 * 1024
MAX_IDS = 50
MAX_PRODUCTS = 100
CACHE_TTL = 600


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
                 oauth: SellerOAuth | None = None):
        self.settings = settings
        self.oauth = oauth or (None if ozon else build_oauth(settings))
        self.ozon = ozon or build_client(settings, self.oauth)
        self.limiter = RateLimiter(settings.rate_per_minute)
        self.cache = Cache()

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
        payload = {
            **target,
            "items": [[i.offer_id, i.quantity] for i in items],
            "price": result["price"],
            "methods": result["methods"],
        }
        result["quote"] = sign(payload, self.settings.signing_key, self.settings.quote_ttl)
        result.pop("methods")
        return result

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
        products = body.get("products")
        if products is not None:
            items = [[i.offer_id, i.quantity] for i in self._items(products)]
            if items != data["items"]:
                return {"ok": False, "reason": "состав заказа изменился"}
        return {"ok": True, "price": data["price"],
                "point_id": data.get("point_id"), "courier": data.get("courier")}


ROUTES = {"/api/map": "map", "/api/points": "points", "/api/options": "options", "/api/verify": "verify"}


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
            except OzonError as exc:
                log.warning("ozon %s: %s", path, exc)
                self._send(exc.status, {"error": "Ozon сейчас недоступен, попробуйте ещё раз"})
            except Exception:
                log.exception("ошибка %s", path)
                self._send(500, {"error": "Внутренняя ошибка"})

    return Handler


def make_server(app: App, host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), _handler(app))
