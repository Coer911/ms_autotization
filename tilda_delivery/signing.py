"""Подпись расчёта доставки. Браузер может подменить цену, подпись — нет."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time


class BadQuote(ValueError):
    pass


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def sign(payload: dict, key: str, ttl: int, now: float | None = None) -> str:
    body = dict(payload, exp=int((time.time() if now is None else now) + ttl))
    raw = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    mac = hmac.new(key.encode(), raw, hashlib.sha256).digest()
    return f"{_b64(raw)}.{_b64(mac)}"


def verify(token: str, key: str, now: float | None = None) -> dict:
    try:
        raw_b64, mac_b64 = token.split(".", 1)
        raw, mac = _unb64(raw_b64), _unb64(mac_b64)
    except (ValueError, TypeError) as exc:
        raise BadQuote("подпись повреждена") from exc
    expected = hmac.new(key.encode(), raw, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise BadQuote("подпись не сходится")
    body = json.loads(raw)
    if int(body.get("exp", 0)) < (time.time() if now is None else now):
        raise BadQuote("расчёт устарел")
    return body
