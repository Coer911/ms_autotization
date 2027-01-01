"""Локальный стенд: копия живой страницы + widget.js + прокси к серверу доставки.

python tilda_delivery/widget/stand.py  ->  http://127.0.0.1:4817
Заказы с этой страницы не уходят: CSP разрешает запросы только к стенду, статике Тильды и карте.
"""

from __future__ import annotations

import os
import re
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SITE = os.environ.get("STAND_SITE", "https://cultura-coffee.ru/")
API = os.environ.get("STAND_API", "https://31d3-cb78-bfox.gw-1a.dockhost.net")
CSP = "script-src 'self' 'unsafe-inline' 'unsafe-eval' https://static.tildacdn.com https://neo.tildacdn.com https://*.yandex.ru https://yastatic.net; connect-src 'self' https://static.tildacdn.com https://*.yandex.ru https://*.yandex.net; form-action 'none'; frame-src 'none'"
RADIO = ('<label class="t-radio__control t-text"><input type="radio" name="DILIVERY VARIANT" value="{0} = {1}" '
         'class="t-radio t-radio_delivery js-tilda-rule" data-delivery-price="{1}"><div class="t-radio__indicator">'
         '</div>{0}</label>')

PHONE = b'<!doctype html><body style="margin:0"><iframe src="/" style="width:390px;height:740px;border:0"></iframe>'


def page() -> bytes:
    req = urllib.request.Request(SITE, headers={"User-Agent": "Mozilla/5.0"})
    html = urllib.request.urlopen(req, timeout=20).read().decode()
    rows = RADIO.format("Ozon", 200) + RADIO.format("СДЭК", 0) + RADIO.format("Самовывоз Курляндская 49", 0)
    # Поле доставки в том виде, в каком оно будет с обычными вариантами вместо служб Тильды.
    field = r'<div\s+class="t-radio__wrapper t-radio__wrapper-delivery".*?(?=<style>#rec\d+ \.t706 [^{]*#customdelivery)'
    plain = f'<div class="t-radio__wrapper t-radio__wrapper-delivery" data-delivery-variants-hook="y">{rows}</div>'
    html, n = re.subn(field, lambda _: plain, html, count=1, flags=re.S)
    if not n:
        raise RuntimeError("в странице не найдено поле доставки ST100")
    # Счётчики и чаты стенду не нужны и тормозят загрузку.
    html = re.sub(r'<script[^>]*\ssrc=["\'](?!https://(?:static|neo)\.tildacdn\.)[^"\']+["\'][^>]*>\s*</script>', "", html)
    return html.replace("</body>", '<script src="/widget.js"></script></body>').encode()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status: int, body: bytes, kind: str, csp: str = CSP) -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", csp)
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/":
            self._send(200, page(), "text/html; charset=utf-8")
        elif path == "/phone":  # та же страница в ширину телефона
            self._send(200, PHONE, "text/html; charset=utf-8", "default-src 'self' 'unsafe-inline'")
        elif path == "/widget.js":
            self._send(200, Path(__file__).with_name("widget.js").read_bytes(), "text/javascript; charset=utf-8")
        else:
            self._send(404, b"", "text/plain")

    def do_POST(self):
        if not self.path.startswith("/api/"):
            return self._send(404, b"{}", "application/json")
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        req = urllib.request.Request(API + self.path, body, {"Content-Type": "application/json", "User-Agent": "stand"})
        try:
            with urllib.request.urlopen(req, timeout=40) as r:
                self._send(r.status, r.read(), "application/json")
        except urllib.error.HTTPError as exc:
            self._send(exc.code, exc.read(), "application/json")


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 4817), Handler).serve_forever()
