"""Сервер доставки Ozon для Тильды на поддельном Ozon. Живой кабинет не вызывается."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import httpx
import pytest

from tilda_delivery.ozon import OzonDelivery, OzonError, summarize
from tilda_delivery.server import App, Cache, RateLimiter, make_server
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
    address = "Россия, Санкт-Петербург, Невский проспект, 71"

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
                "map_point_id": int(i), "address": self.address, "name": "ПВЗ",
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


def test_options_fixed_price_is_signed(fake):
    settings = Settings(ozon_token="tok", signing_key=KEY, fixed_price=200)
    app = App(settings, ozon=OzonDelivery("tok", "https://ozon.test", transport=httpx.MockTransport(fake)))
    r = app.options({"point_id": "1", "products": [{"sku": "A", "quantity": 4}]})
    assert r["price"] == 200 and app.verify({"quote": r["quote"], "price": 200})["ok"]
    assert not app.verify({"quote": r["quote"], "price": 112})["ok"]
    assert load({"TILDA_DELIVERY_FIXED_PRICE": "200"}).fixed_price == 200
    assert load({"TILDA_DELIVERY_FIXED_PRICE": "0"}).fixed_price == 0 and load({}).fixed_price is None


def test_options_unknown_product_is_not_an_outage():
    api = httpx.MockTransport(lambda r: httpx.Response(400, json={"code": 3, "message": "invalid offer id X"}))
    app = App(Settings(ozon_token="t", signing_key=KEY), ozon=OzonDelivery("t", "https://ozon.test", transport=api))
    r = app.options({"point_id": "1", "products": [{"sku": "X", "quantity": 1}]})
    assert r == {"available": False, "reason": "UNKNOWN_PRODUCT"}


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


def _jwt(sub, n=1):
    import base64
    body = base64.urlsafe_b64encode(json.dumps({"sub": sub, "n": n}).encode()).rstrip(b"=").decode()
    return f"h.{body}.s"


class FakeOAuth:
    """Как Ozon: expires_in абсолютным временем, refresh_token каждый раз новый."""

    def __init__(self, clock, sub="60328"):
        self.calls, self.clock, self.sub, self.fail = [], clock, sub, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        from urllib.parse import parse_qs
        assert request.headers["accept"] == "application/json"
        self.calls.append({k: v[0] for k, v in parse_qs(request.content.decode()).items()})
        if self.fail:
            return httpx.Response(self.fail)
        n = len(self.calls)
        return httpx.Response(200, json={"access_token": _jwt(self.sub, n), "refresh_token": f"r{n}",
                                         "expires_in": str(int(self.clock() + 3600))})


@pytest.fixture
def seller(tmp_path):
    from types import SimpleNamespace

    from tilda_delivery.oauth import SellerOAuth
    now = [1_798_715_085.0]
    fake = FakeOAuth(lambda: now[0])

    def make():
        return SellerOAuth(token_url="https://xapi.test/oauth/token", client_id="cid", client_secret="sec",
                           redirect_uri="https://srv.test/oauth/callback", scopes="scope.a", seller_id="60328",
                           token_file=str(tmp_path / "t.json"),
                           transport=httpx.MockTransport(fake), clock=lambda: now[0])
    return SimpleNamespace(now=now, fake=fake, make=make, file=tmp_path / "t.json")


def _login(auth):
    _, state = auth.start()
    auth.finish("code1", state, state)


def test_oauth_login_refresh_and_restart(seller):
    auth = seller.make()
    with pytest.raises(OzonError):
        auth()
    _login(auth)
    assert seller.fake.calls[0] == {
        "grant_type": "authorization_code", "code": "code1", "client_id": "cid", "client_secret": "sec",
        "redirect_uri": "https://srv.test/oauth/callback"}
    assert auth() == _jwt("60328", 1) and len(seller.fake.calls) == 1
    assert seller.file.stat().st_mode & 0o777 == 0o600
    seller.now[0] += 3600 - 60 + 1  # срок минус запас: expires_in понят как дата, не как секунды
    assert auth() == _jwt("60328", 2)
    assert seller.fake.calls[1]["refresh_token"] == "r1"
    again = seller.make()  # перезапуск контейнера: берём последнюю пару с диска
    assert again.authorized and again() == _jwt("60328", 2)
    seller.now[0] += 3600
    again()
    assert seller.fake.calls[2]["refresh_token"] == "r2"


def test_oauth_refresh_failure_keeps_refresh_token(seller):
    auth = seller.make()
    _login(auth)
    seller.now[0] += 3600
    seller.fake.fail = 502
    with pytest.raises(OzonError):
        auth()
    seller.fake.fail = 0
    auth()
    assert seller.fake.calls[-1]["refresh_token"] == "r1"


def test_oauth_state_is_single_use_bound_and_expires(seller):
    from tilda_delivery.oauth import OAuthError
    auth = seller.make()
    _, state = auth.start()
    with pytest.raises(OAuthError):
        auth.finish("c", state, "другой браузер")
    with pytest.raises(OAuthError):
        auth.finish("c", state, state)  # уже использован
    with pytest.raises(OAuthError):
        auth.finish("c", "", "")
    _, state = auth.start()
    seller.now[0] += 15 * 60 + 1
    with pytest.raises(OAuthError):
        auth.finish("c", state, state)
    assert seller.fake.calls == []


def test_oauth_rejects_other_shop(seller):
    from tilda_delivery.oauth import OAuthError
    seller.fake.sub = "999"
    auth = seller.make()
    with pytest.raises(OAuthError):
        _login(auth)
    assert not auth.authorized and not seller.file.exists()


def test_oauth_401_retries_once_with_new_token(seller):
    auth = seller.make()
    _login(auth)
    seen = []

    def api(request):
        seen.append(request.headers["authorization"])
        return httpx.Response(401) if len(seen) == 1 else httpx.Response(200, json={"clusters": []})

    oz = OzonDelivery(auth, "https://ozon.test", transport=httpx.MockTransport(api))
    assert oz.clusters(VIEW["viewport"], 10) == []
    assert seen == [f"Bearer {_jwt('60328', 1)}", f"Bearer {_jwt('60328', 2)}"]


def test_oauth_unwritable_disk_fails_login(seller):
    from tilda_delivery.oauth import OAuthError
    auth = seller.make()
    auth._file = seller.file.parent / "нет" / "t.json"
    with pytest.raises(OAuthError):
        _login(auth)
    assert not auth.authorized


def test_oauth_refresh_survives_disk_error(seller):
    auth = seller.make()
    _login(auth)
    auth._file = seller.file.parent / "нет" / "t.json"
    for n in (2, 3):
        seller.now[0] += 3600
        assert auth() == _jwt("60328", n)
    assert seller.fake.calls[2]["refresh_token"] == "r2"


def test_oauth_saved_token_of_other_shop_ignored(seller):
    auth = seller.make()
    _login(auth)
    data = json.loads(seller.file.read_text())
    seller.file.write_text(json.dumps({**data, "access_token": _jwt("999")}))
    assert not seller.make().authorized


def test_oauth_two_processes_share_rotated_token(seller):
    server = seller.make()
    _login(server)
    probe = seller.make()
    seller.now[0] += 3600
    probe()
    assert server() == _jwt("60328", 2) and len(seller.fake.calls) == 2


def test_oauth_http_flow(seller):
    from urllib.parse import parse_qs, urlparse
    app = App(Settings(signing_key=KEY, ozon_client_id="cid", ozon_client_secret="sec"), oauth=seller.make())
    assert app.ready()["ozon_auth"] == "login_required" and app.ready()["status"] == "not_configured"
    httpd = make_server(app, "127.0.0.1", 0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{httpd.server_port}", trust_env=False) as c:
            r = c.get("/oauth/start")
            target = urlparse(r.headers["location"])
            q = {k: v[0] for k, v in parse_qs(target.query).items()}
            assert r.status_code == 302 and target.hostname == "seller.ozon.ru"
            assert q["access_type"] == "offline" and q["scope"] == "scope.a" and q["client_id"] == "cid"
            assert "HttpOnly" in r.headers["set-cookie"] and "Secure" in r.headers["set-cookie"]
            back = {"code": "c", "state": q["state"]}
            r = c.get("/oauth/callback", params=back, headers={"Cookie": f"ozon_oauth_state={q['state']}"})
            assert r.status_code == 200 and "sec" not in r.text
            assert c.get("/readyz").json()["status"] == "ready"
            assert c.get("/oauth/callback", params=back).status_code == 400
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_oauth_settings():
    ok = {"OZON_DELIVERY_CLIENT_ID": "a", "OZON_DELIVERY_CLIENT_SECRET": "b"}
    s = load({**ok, "OZON_DELIVERY_SCOPES": "x, y"})
    assert s.ozon_oauth and s.ozon_scopes == "x y" and s.ozon_token_url == "https://xapi.ozon.ru/oauth/token"
    assert App(s).ready()["ozon_auth"] == "oauth_settings_missing"
    for env in ({"OZON_DELIVERY_CLIENT_ID": "a"}, {**ok, "OZON_DELIVERY_TOKEN_URL": "http://x"},
                {**ok, "OZON_DELIVERY_REDIRECT_URI": "http://x"}, {**ok, "OZON_DELIVERY_SELLER_ID": "abc"}):
        with pytest.raises(SettingsError):
            load(env)


class FakeCdek:
    def __init__(self):
        self.calls, self.tokens, self.expire_once = [], 0, False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/v2/oauth/token":
            self.tokens += 1
            return httpx.Response(200, json={"access_token": f"c{self.tokens}", "expires_in": 3599})
        self.calls.append((path, dict(request.url.params), request.content))
        if self.expire_once:
            self.expire_once = False
            return httpx.Response(401)
        if path == "/v2/location/suggest/cities":
            return httpx.Response(200, json=[{"code": 137, "full_name": "Санкт-Петербург, Россия"}])
        if path == "/v2/location/cities":
            code = int(request.url.params["code"])
            return httpx.Response(200, json=[{"code": code, "city": "Г", "region_code": {137: 82, 270: 23}[code]}])
        if path == "/v2/deliverypoints":
            page = int(request.url.params["page"])
            loc = {"city": "СПб", "address": "Невский, 1", "latitude": 59.9, "longitude": 30.3}
            row = {"code": f"SPB{page}", "type": "PVZ", "status": "ACTIVE", "work_time": "Пн-Вс 10-20",
                   "weight_max": 5.0, "location": loc}
            extra = [{**row, "code": "OFF", "status": "INACTIVE"}] if page else []
            return httpx.Response(200, json=[row, *extra], headers={"X-Total-Pages": "2"})
        if path == "/v2/calculator/tarifflist":
            return httpx.Response(200, json={"tariff_codes": [
                {"tariff_code": 136, "delivery_sum": 244.1, "period_min": 2, "period_max": 4}]})
        return httpx.Response(404)


@pytest.fixture
def cdek():
    from tilda_delivery.cdek import Cdek
    fake = FakeCdek()
    client = Cdek("acc", "pwd", "https://cdek.test", transport=httpx.MockTransport(fake))
    return App(Settings(signing_key=KEY, cdek_from=137, default_grams=500), cdek=client), fake


def test_cdek_cities_and_points_paged_and_cached(cdek):
    app, fake = cdek
    assert app.cities({"query": "Санкт"}) == {"cities": [{"code": 137, "name": "Санкт-Петербург"}]}
    for _ in range(2):
        assert [p["id"] for p in app.cdek_points({"city_code": 137})["points"]] == ["SPB0", "SPB1"]
    assert len(fake.calls) == 3 and fake.tokens == 1


def test_cdek_options_price_weight_and_quote(cdek):
    app, fake = cdek
    body = {"city_code": 137, "type": "pickup", "point_id": "SPB0",
            "products": [{"sku": "ALTAYMOUNTH500", "quantity": 1, "grams": 1}, {"sku": "B", "quantity": 1, "grams": 1}]}
    r = app.cdek_options(body)
    assert r["available"] and r["price"] == 245 and (r["days_min"], r["days_max"]) == (2, 4)
    assert json.loads(fake.calls[-1][2])["packages"][0]["weight"] == 1000
    ok = app.verify({"quote": r["quote"], "price": 245})
    assert ok["ok"] and ok["service"] == "cdek" and ok["point_id"] == "SPB0"
    assert not app.verify({"quote": r["quote"], "price": 1})["ok"]


def test_cdek_options_unavailable(cdek):
    app, _ = cdek
    base = {"city_code": 137, "products": [{"sku": "A", "quantity": 1, "grams": 250}]}
    assert app.cdek_options({**base, "type": "pickup", "point_id": "нет"})["reason"] == "POINT_NOT_FOUND"
    assert app.cdek_options({**base, "type": "courier"})["reason"] == "NO_TARIFF"
    heavy = [{"sku": "A", "quantity": 6, "grams": 1000}]
    assert app.cdek_options({"city_code": 137, "type": "pickup", "point_id": "SPB0",
                             "products": heavy})["reason"] == "TOO_HEAVY"


def test_cdek_refreshes_rejected_token(cdek):
    app, fake = cdek
    fake.expire_once = True
    assert app.cities({"query": "Санкт"})["cities"] and fake.tokens == 2


def test_cdek_settings():
    s = load({"CDEK_ACCOUNT": "a", "CDEK_PASSWORD": "b", "CDEK_FROM_CITY": "137"})
    assert s.cdek_ready and s.cdek_base_url == "https://api.cdek.ru" and App(s).ready()["cdek"] == "set"
    assert App(Settings(signing_key=KEY)).ready()["cdek"] == "missing"
    with pytest.raises(SettingsError):
        load({"CDEK_ACCOUNT": "a"})


def test_free_delivery_threshold_and_far_regions(cdek, fake):
    from dataclasses import replace
    app, _ = cdek
    app.settings = replace(app.settings, free_from=3000, fixed_price=200)
    app.ozon = OzonDelivery("t", "https://ozon.test", transport=httpx.MockTransport(fake))
    goods = [{"sku": "ALTAYMOUNTH500", "quantity": 1}]

    def cdek_price(code, amount):
        return app.cdek_options({"city_code": code, "type": "pickup", "point_id": "SPB0",
                                 "products": goods, "amount": amount})

    def ozon_price(code, amount):
        return app.options({"point_id": "1", "products": goods, "city_code": code, "amount": amount})

    for price, full in ((cdek_price, 245), (ozon_price, 200)):
        assert price(137, 2999)["price"] == full
        assert price(137, 3000)["price"] == 0 and price(137, 3000)["free"]
        quote = price(137, 3000)["quote"]
        assert app.verify({"quote": quote, "price": 0, "amount": 3000})["ok"]
        assert not app.verify({"quote": quote, "price": 0, "amount": 500})["ok"]
        assert not app.verify({"quote": quote, "price": 0})["ok"]  # сумму не передали
    assert cdek_price(270, 9000)["price"] == 245  # Новосибирск: дальний регион

    # Ozon: решает регион самого пункта, а не город, который искал покупатель.
    fake.address = "Россия, Приморский Край, Владивосток, Четвёртая улица, 6д"
    app.cache = Cache()
    assert ozon_price(137, 9000)["price"] == 200
    fake.address = "Россия, Московская Область, Котельники, 30"
    app.cache = Cache()
    assert ozon_price(270, 9000)["price"] == 0


@pytest.mark.parametrize("region,far", [
    ("Санкт-Петербург", False), ("Москва", False), ("Костромская Область", False), ("Свердловская", False),
    ("Мурманская Область", False), ("Ханты-Мансийский Автономный округ - Югра", False), ("Томская Область", True),
    ("Омская Область", True), ("Новосибирская", True), ("Ямало-Ненецкий", True), ("Республика Саха (Якутия)", True),
    ("Ненецкий Автономный округ", True), ("Республика Алтай", True), ("Алтайский Край", True), ("Сахалинская", True),
])
def test_far_region_by_address(region, far):
    from tilda_delivery.settings import FAR_REGIONS, REGION_NAMES, is_far
    assert REGION_NAMES.keys() == FAR_REGIONS
    assert is_far(f"Россия, {region}, Город, улица, 1", FAR_REGIONS) is far


def test_far_region_unclear_address_is_paid():
    from tilda_delivery.settings import FAR_REGIONS, is_far
    assert is_far("", FAR_REGIONS) and is_far("Казахстан, Астана, улица, 1", FAR_REGIONS)


def test_cdek_global_limit(cdek):
    from tilda_delivery.server import ApiError
    app, _ = cdek
    app.cdek_limiter = RateLimiter(1)
    app.cities({"query": "Санкт"})
    with pytest.raises(ApiError):
        app.cities({"query": "Москва"})
    assert app.cities({"query": "Санкт"})["cities"]  # из кэша
