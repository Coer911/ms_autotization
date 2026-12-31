"""OAuth продавца Ozon: Authorization Code Flow с refresh_token.

Токен client_credentials методы «Ozon Доставка» не принимают
(«token must be issued for seller, not oauth-client»), поэтому владелец магазина один раз
открывает /oauth/start и подтверждает доступ. Дальше пара токенов обновляется сама.
Описание: https://dev.ozon.ru/start/450-Protsess-OAuth-avtorizatsii-dlia-dostupa-k-Seller-API-Ozon/

- access_token живёт час, refresh_token 6 месяцев и меняется при каждом обновлении,
  поэтому новая пара сразу пишется на диск.
- expires_in у Ozon приходит абсолютным unix-временем, а не числом секунд.
- Токен принимается, только если в нём sub = ожидаемый Seller ID: иначе посторонний мог бы
  привязать к серверу свой магазин.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import urlencode

import httpx

from tilda_delivery.ozon import OzonError

log = logging.getLogger("tilda_delivery")

AUTHORIZE_URL = "https://seller.ozon.ru/app/appstore/oauth/authorize"
STATE_TTL = 15 * 60
MAX_STATES = 1000
MARGIN = 60


class OAuthError(RuntimeError):
    """Вход не удался. Текст можно показать в браузере: секретов в нём нет."""


def _claims(token: str) -> dict:
    """Поля JWT без проверки подписи: токен получен напрямую от Ozon по TLS."""
    try:
        part = token.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError) as exc:
        raise OAuthError("Ozon вернул токен в неизвестном формате") from exc
    return data if isinstance(data, dict) else {}


def _expires_at(raw, now: float) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return now + 1800
    return value if value > 1_000_000_000 else now + value


class SellerOAuth:
    def __init__(self, *, token_url: str, client_id: str, client_secret: str, redirect_uri: str,
                 scopes: str, seller_id: str, token_file: str,
                 transport: httpx.BaseTransport | None = None, clock=time.time):
        self._url, self._id, self._secret = token_url, client_id, client_secret
        self._redirect, self._scopes, self._seller = redirect_uri, scopes, seller_id
        self._file = Path(token_file)
        self._http = httpx.Client(timeout=httpx.Timeout(10.0, connect=5.0), transport=transport)
        self._clock = clock
        self._lock = threading.Lock()
        self._states: dict[str, float] = {}
        self._access, self._refresh, self._expires = "", "", 0.0
        self._rejected = ""  # access_token, на который Ozon ответил 401
        self._unsaved = False  # пара в памяти новее, чем на диске
        self._load()

    def close(self) -> None:
        self._http.close()

    @property
    def authorized(self) -> bool:
        return bool(self._refresh)

    @property
    def can_start(self) -> bool:
        return bool(self._redirect and self._scopes and self._seller)

    # --- вход продавца ---

    def start(self) -> tuple[str, str]:
        """Возвращает (адрес страницы согласия Ozon, state для cookie)."""
        if not self.can_start:
            raise OAuthError("Не заданы OZON_DELIVERY_REDIRECT_URI, OZON_DELIVERY_SCOPES или OZON_DELIVERY_SELLER_ID")
        state = secrets.token_urlsafe(32)
        now = self._clock()
        with self._lock:
            self._states = {s: t for s, t in self._states.items() if t > now}
            if len(self._states) >= MAX_STATES:
                raise OAuthError("Слишком много незавершённых входов, попробуйте через 15 минут")
            self._states[state] = now + STATE_TTL
        query = urlencode({
            "response_type": "code",
            "access_type": "offline",
            "prompt": "select_company",
            "client_id": self._id,
            "redirect_uri": self._redirect,
            "scope": self._scopes,
            "state": state,
        })
        return f"{AUTHORIZE_URL}?{query}", state

    def finish(self, code: str, state: str, cookie_state: str) -> None:
        with self._lock:
            known = self._states.pop(state, 0.0) if state else 0.0
        if known <= self._clock() or not secrets.compare_digest(state.encode(), cookie_state.encode()):
            raise OAuthError("Ссылка входа устарела или открыта в другом браузере. Начните заново с /oauth/start")
        if not code:
            raise OAuthError("Ozon не вернул код авторизации")
        try:
            data = self._request({"grant_type": "authorization_code", "code": code,
                                  "redirect_uri": self._redirect})
        except OzonError as exc:
            raise OAuthError(str(exc)) from exc
        if str(_claims(data["access_token"]).get("sub") or "") != self._seller:
            raise OAuthError("Доступ выдан не тем магазином. Выберите магазин, указанный в настройках сервера")
        if not data.get("refresh_token"):
            raise OAuthError("Ozon не вернул refresh_token")
        with self._lock:
            before = (self._access, self._refresh, self._expires)
            try:
                with self._file_lock():
                    self._apply(data)
            except OSError as exc:
                self._access, self._refresh, self._expires = before
                log.error("oauth: токен не сохранён на диск: %s", type(exc).__name__)
                raise OAuthError("Доступ получен, но не сохранился на диск: проверьте том /data") from exc

    # --- выдача токена клиенту Ozon ---

    def __call__(self) -> str:
        with self._lock:
            if self._fresh():
                return self._access
            if not self._refresh:
                raise OzonError("Магазин не подтвердил доступ: откройте /oauth/start", 503)
            lock = self._file_lock()
            try:
                lock.__enter__()
            except OSError:
                lock = contextlib.nullcontext()
            try:
                # Пару мог обновить другой процесс (probe): тогда берём её с диска.
                if not self._unsaved:
                    self._load()
                    if self._fresh():
                        return self._access
                data = self._request({"grant_type": "refresh_token", "refresh_token": self._refresh})
                try:
                    self._apply(data)
                    self._unsaved = False
                except OSError as exc:
                    # Работаем с парой в памяти; старый refresh_token на диске Ozon держит ещё 1 ч 5 мин.
                    self._unsaved = True
                    log.error("oauth: новая пара токенов не сохранена на диск: %s", type(exc).__name__)
                return self._access
            finally:
                lock.__exit__(None, None, None)

    def invalidate(self, token: str) -> None:
        """Сбрасывает access_token, если его ещё не обновил другой поток."""
        with self._lock:
            self._rejected = token

    # --- внутреннее ---

    def _fresh(self) -> bool:
        return bool(self._access) and self._access != self._rejected and self._clock() < self._expires - MARGIN

    @contextlib.contextmanager
    def _file_lock(self):
        with open(self._file.with_name(self._file.name + ".lock"), "w") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            yield

    def _request(self, params: dict) -> dict:
        try:
            resp = self._http.post(
                self._url,
                data={**params, "client_id": self._id, "client_secret": self._secret},
                headers={"Accept": "application/json"},  # иначе ответ приходит формой, не JSON
            )
        except httpx.HTTPError as exc:
            raise OzonError(f"Ozon OAuth не ответил: {type(exc).__name__}", 503) from exc
        if resp.status_code >= 400:
            raise OzonError(f"Ozon OAuth вернул {resp.status_code}", 503)
        try:
            data = resp.json()
        except ValueError as exc:
            raise OzonError("Ozon OAuth вернул не JSON", 503) from exc
        if not isinstance(data, dict) or not isinstance(data.get("access_token"), str) or not data["access_token"]:
            raise OzonError("Ozon OAuth вернул ответ без access_token", 503)
        return data

    def _apply(self, data: dict) -> None:
        self._access = data["access_token"]
        self._refresh = str(data.get("refresh_token") or self._refresh)
        self._expires = _expires_at(data.get("expires_in"), self._clock())
        self._save()

    def _save(self) -> None:
        tmp = self._file.with_name(self._file.name + ".tmp")
        raw = json.dumps({"access_token": self._access, "refresh_token": self._refresh,
                          "expires_at": self._expires}).encode()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self._file)

    def _load(self) -> None:
        try:
            data = json.loads(self._file.read_text())
            access, refresh, expires = str(data["access_token"]), str(data["refresh_token"]), float(data["expires_at"])
            if self._seller and str(_claims(access).get("sub") or "") != self._seller:
                log.error("oauth: сохранённый токен от другого магазина, нужен новый вход")
                return
            self._access, self._refresh, self._expires = access, refresh, expires
        except FileNotFoundError:
            return
        except (OSError, ValueError, KeyError, TypeError, OAuthError) as exc:
            log.error("oauth: файл токена не прочитан: %s", type(exc).__name__)
