"""Сервер доставки Ozon для Тильды на поддельном Ozon. Живой кабинет не вызывается."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import httpx
import pytest

from tilda_delivery.ozon import OzonDelivery, OzonError, summarize
from tilda_delivery.server import App, RateLimiter, make_server
from tilda_delivery.settings import Settings, SettingsError, load
from tilda_delivery.signing import BadQuote, sign, verify

KEY = "k" * 40


def checkout_ok(amount="111.20", reason="UNSPECIFIED"):
    return {"splits": [{
        "commissions": {"total": {"amount": amount, "currency": "RUB"}},
        "delivery_method": {"id": 77, "timeslots": [{"client_date_range": {
            "from": "2027-01-04T10:00:00Z", "to": "2027-01-06T18:00:00Z"}}]},
        "delivery_schema": "FBS",
        "items": [{"offer_id": "BRAZIL1000", "quantity": 2, "unavailable_reason": "UNSPECIFIED"}],
        "unavailable_reason": reason,
        "warehouse_id": 5,
    }]}


class FakeOzon:
    def __init__(self):
        self.calls: list[tuple[str, dict, str]] = []
        self.checkout = checkout_ok()
        self.status = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content or b"{}")
        self.calls.append((request.url.path, body, request.headers.get("authorization", "")))
        if self.status != 200:
            return httpx.Response(self.status, json={"message": "nope"})
        path = request.url.path
        if path == "/v1/delivery/map":
            return httpx.Response(200, json={"clusters": [{
                "coordinate": {"lat": 59.93, "long": 30.35}, "is_same_building": False,
                "map_point_ids": ["1001", "1002"], "points_count": 2,
                "viewport": {"left_bottom": {"lat": 59.9, "long": 30.3},
                             "right_top": {"lat": 59.95, "long": 30.4}}}]})
        if path == "/v1/delivery/point/info":
            return httpx.Response(200, json={"points": [{"enabled": True, "delivery_method": {
                "map_point_id": int(i), "address": "Невский проспект, 71", "name": "ПВЗ",
                "address_details": {"city": "Санкт-Петербург"},
                "coordinates": {"lat": 59.93, "long": 30.35}, "delivery_type": {"id": 1, "name": "ПВЗ"},
                "storage_period": 7,
                "working_hours": [{"periods": [{"min": {"hours": 9, "minutes": 0},
                                                "max": {"hours": 21, "minutes": 0}}]}],
            }} for i in body["map_point_ids"]]})
        if path == "/v2/delivery/checkout":
            return httpx.Response(200, json=self.checkout)
        return httpx.Response(404)


@pytest.fixture
def fake():
    return FakeOzon()


@pytest.fixture
def app(fake):
    settings = Settings(ozon_token="tok", signing_key=KEY, sku_map={"BRAZILGRIND": "BRAZIL1000"})
    oz = OzonDelivery("tok", "https://ozon.test", transport=httpx.MockTransport(fake))
    return App(settings, ozon=oz)


VIEW = {"viewport": {"left_bottom": {"lat": 59.9, "long": 30.25},
                     "right_top": {"lat": 59.97, "long": 30.4}}, "zoom": 12}


def test_map_uses_oauth_bearer_and_caches(app, fake):
    first = app.map(VIEW)
    app.map(VIEW)
    assert first["clusters"][0]["ids"] == ["1001", "1002"]
    assert first["clusters"][0]["lon"] == 30.35
    assert len(fake.calls) == 1
    path, body, auth = fake.calls[0]
    assert path == "/v1/delivery/map" and auth == "Bearer tok"
    assert body["viewport"]["left_bottom"] == {"lat": 59.9, "long": 30.25}


def test_points_normalized_and_cached(app, fake):
    pts = app.points({"ids": ["1001", 1002]})["points"]
    assert {p["id"] for p in pts} == {"1001", "1002"}
    assert pts[0]["hours"] == "09:00–21:00" and pts[0]["city"] == "Санкт-Петербург"
    app.points({"ids": ["1001"]})
    assert len(fake.calls) == 1


@pytest.mark.parametrize("body", [{"ids": []}, {"ids": ["x"]}, {"ids": [str(i) for i in range(51)]}])
def test_points_rejects_bad_ids(app, body):
    from tilda_delivery.server import ApiError
    with pytest.raises(ApiError):
        app.points(body)


def test_options_maps_sku_merges_and_signs(app, fake):
    res = app.options({"point_id": 1001, "products": [
        {"sku": "BRAZILGRIND", "quantity": 1}, {"sku": "BRAZIL1000", "quantity": 1}]})
    assert res["available"] and res["price"] == 112  # округление вверх
    assert res["date_from"] == "2027-01-04" and res["date_to"] == "2027-01-06"
    path, body, _ = fake.calls[-1]
    assert path == "/v2/delivery/checkout"
    assert body["items"] == [{"offer_id": "BRAZIL1000", "quantity": 2}]
    assert body["delivery_type"] == {"pick_up": {"map_point_id": 1001}}
    assert "methods" not in res
    data = verify(res["quote"], KEY)
    assert data["price"] == 112 and data["point_id"] == "1001"


def test_options_unavailable_has_no_quote(app, fake):
    fake.checkout = checkout_ok(reason="PICKUP_POINT_DISABLED")
    res = app.options({"point_id": 1, "products": [{"sku": "A", "quantity": 1}]})
    assert res == {"available": False, "reason": "PICKUP_POINT_DISABLED"}


def test_courier_request(app, fake):
    app.options({"courier": {"lat": 59.9, "lon": 30.3}, "products": [{"sku": "A", "quantity": 1}]})
    assert fake.calls[-1][1]["delivery_type"] == {
        "courier": {"coordinates": {"latitude": 59.9, "longitude": 30.3}}}


def test_verify_catches_price_and_items_tampering(app):
    q = app.options({"point_id": 1001, "products": [{"sku": "A", "quantity": 1}]})["quote"]
    assert app.verify({"quote": q, "price": 112})["ok"]
    assert not app.verify({"quote": q, "price": 1})["ok"]
    assert not app.verify({"quote": q, "price": 112, "products": [{"sku": "A", "quantity": 5}]})["ok"]
    assert not app.verify({"quote": q[:-3] + "AAA", "price": 112})["ok"]


def test_signature_expiry():
    tok = sign({"price": 1}, KEY, ttl=60, now=1000)
    assert verify(tok, KEY, now=1050)["price"] == 1
    with pytest.raises(BadQuote):
        verify(tok, KEY, now=1100)
    with pytest.raises(BadQuote):
        verify(tok, "x" * 40, now=1000)


def test_summarize_empty_and_bad():
    assert summarize({})["available"] is False
    assert summarize({"splits": [{"commissions": None}]})["available"] is False


def test_ozon_errors_are_typed(fake):
    oz = OzonDelivery("tok", "https://ozon.test", transport=httpx.MockTransport(fake))
    fake.status = 403
    with pytest.raises(OzonError) as e:
        oz.clusters(VIEW["viewport"], 10)
    assert e.value.status == 503


def test_not_configured_without_token():
    app = App(Settings(signing_key=KEY))
    assert app.ready()["status"] == "not_configured"


def test_settings_validation():
    s = load({"TILDA_DELIVERY_SKU_MAP": '{"a":"b"}', "TILDA_DELIVERY_ORIGINS": "https://x.ru/"})
    assert s.sku_map == {"a": "b"} and s.origins == ("https://x.ru",)
    for env in ({"TILDA_DELIVERY_SCHEMA": "XYZ"}, {"TILDA_DELIVERY_SKU_MAP": "[1]"},
                {"TILDA_DELIVERY_SIGNING_KEY": "short"}, {"PORT": "abc"}):
        with pytest.raises(SettingsError):
            load(env)


def test_rate_limiter():
    rl = RateLimiter(2)
    assert rl.allow("ip", 0) and rl.allow("ip", 1) and not rl.allow("ip", 2)
    assert rl.allow("ip", 61.5)


def _req(port, path, body=None, origin="https://cultura-coffee.ru", method=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json", "Origin": origin})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, dict(r.headers), json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        return e.code, dict(e.headers), json.loads(raw) if raw else {}


def test_http_cors_and_errors(app):
    httpd = make_server(app, "127.0.0.1", 0)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    try:
        status, headers, body = _req(port, "/api/map", VIEW)
        assert status == 200 and headers["Access-Control-Allow-Origin"] == "https://cultura-coffee.ru"
        status, headers, _ = _req(port, "/api/map", VIEW, origin="https://evil.example")
        assert "Access-Control-Allow-Origin" not in headers
        assert _req(port, "/api/options", {"point_id": "abc", "products": []})[0] == 400
        assert _req(port, "/api/nope", {})[0] == 404
        assert _req(port, "/readyz")[2]["status"] == "ready"
        assert _req(port, "/api/map", method="OPTIONS", origin="https://evil.example")[0] == 403
    finally:
        httpd.shutdown()
        httpd.server_close()


class FakeOAuth:
    def __init__(self, expires_in=3600):
        self.calls = []
        self.n = 0
        self.expires_in = expires_in

    def __call__(self, request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs
        self.calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        self.n += 1
        return httpx.Response(200, json={"access_token": f"t{self.n}", "expires_in": self.expires_in})


def test_client_credentials_caches_and_refreshes():
    from tilda_delivery.ozon import ClientCredentials
    now = [0.0]
    fake = FakeOAuth(expires_in=600)
    auth = ClientCredentials("https://xapi.test/oauth/token", "cid", "sec",
                             transport=httpx.MockTransport(fake), clock=lambda: now[0])
    assert auth() == "t1" and auth() == "t1"
    assert fake.calls[0] == {"grant_type": "client_credentials", "client_id": "cid", "client_secret": "sec"}
    now[0] = 600 - 60 + 1  # срок минус запас
    assert auth() == "t2"


def test_oauth_bearer_used_and_401_retries_once():
    from tilda_delivery.ozon import ClientCredentials
    oauth = FakeOAuth()
    auth = ClientCredentials("https://xapi.test/oauth/token", "cid", "sec", transport=httpx.MockTransport(oauth))
    seen = []

    def api(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(401) if len(seen) == 1 else httpx.Response(200, json={"clusters": []})

    oz = OzonDelivery(auth, "https://ozon.test", transport=httpx.MockTransport(api))
    assert oz.clusters(VIEW["viewport"], 10) == []
    assert seen == ["Bearer t1", "Bearer t2"]


def test_oauth_bad_response_is_typed():
    from tilda_delivery.ozon import ClientCredentials
    auth = ClientCredentials("https://xapi.test/oauth/token", "c", "s",
                             transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"x": 1})))
    with pytest.raises(OzonError):
        auth()


def test_oauth_settings():
    s = load({"OZON_DELIVERY_CLIENT_ID": "a", "OZON_DELIVERY_CLIENT_SECRET": "b"})
    assert s.ozon_oauth and s.ozon_ready and s.ozon_token_url == "https://xapi.ozon.ru/oauth/token"
    for env in ({"OZON_DELIVERY_CLIENT_ID": "a"},
                {"OZON_DELIVERY_CLIENT_ID": "a", "OZON_DELIVERY_CLIENT_SECRET": "b",
                 "OZON_DELIVERY_TOKEN_URL": "http://x"}):
        with pytest.raises(SettingsError):
            load(env)
