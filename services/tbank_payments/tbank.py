"""Клиент Т-Банк Бизнес API (T-API): счета и выписка операций.

Хост и токен: Т-Бизнес → Интеграции → T-API (business.tbank.ru/openapi).
Авторизация — Bearer-токен, лимит выписки ~20 вызовов/с; пагинация курсорная
(nextCursor). Песочница: TBANK_BASE=https://business.tbank.ru/openapi/sandbox,
токен TBankSandboxToken.

ВНИМАНИЕ: точные имена полей операции сверить по живой выписке — нормализация
собрана в одном месте (normalize_operation) и терпимо относится к вариантам
имён; путь и версию API при необходимости поменять здесь, а не по коду.
"""
from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import httpx

STATEMENT_PATH = "/api/v1/statement"          # GET: accountNumber, from, to, cursor
ACCOUNTS_PATH = "/api/v1/bank-accounts"       # GET: список счетов компании
USER_AGENT = "tbank-payments/1.0 (+https://github.com/Coer911/ms_autotization)"
WINDOW_SECONDS = 1.0
RPS = 18                                       # с запасом под лимит ~20/с на выписку


class TBankError(Exception):
    def __init__(self, status: int, message: str, error_id: str = ""):
        super().__init__(f"Т-Банк {status}: {message}" + (f" (errorId {error_id})" if error_id else ""))
        self.status = status
        self.error_id = error_id

    @classmethod
    def from_response(cls, r: httpx.Response) -> TBankError:
        message, error_id = r.reason_phrase, ""
        try:
            body = r.json()
            message = str(body.get("errorMessage") or body.get("message") or message)
            error_id = str(body.get("errorId") or "")
        except Exception:
            pass
        return cls(r.status_code, message, error_id)


@dataclass
class Party:
    inn: str = ""
    name: str = ""
    account: str = ""


@dataclass
class Operation:
    """Нормализованная банковская операция. Сумма — копейки, дата — UTC."""

    operation_id: str
    date: datetime
    direction: str                 # credit (поступление) | debit (списание)
    amount_kop: int
    purpose: str
    payer: Party
    payee: Party
    account: str                   # наш счёт, по которому выписка
    status: str = ""
    raw: dict | None = None

    @property
    def is_incoming(self) -> bool:
        return self.direction == "credit"

    @property
    def counterparty(self) -> Party:
        """Для поступления контрагент — плательщик, для списания — получатель."""
        return self.payer if self.is_incoming else self.payee


def _digits(value: Any) -> str:
    return "".join(ch for ch in str(value or "") if ch.isdigit())


def _money_kop(value: Any) -> int:
    """Суммы T-API — рубли с копейками в дробной части; в МойСклад нужны копейки."""
    if isinstance(value, dict):
        value = value.get("value", value.get("amount", 0))
    return int(Decimal(str(value or 0)) * 100)


def _party(raw: dict, *keys: str) -> Party:
    for key in keys:
        block = raw.get(key)
        if isinstance(block, dict):
            return Party(inn=_digits(block.get("inn")), name=str(block.get("name") or ""),
                         account=_digits(block.get("account")))
    # плоский вариант: payerInn / payerName / payerAccount — пробуем все ключи
    for key in keys:
        inn, name = _digits(raw.get(f"{key}Inn")), str(raw.get(f"{key}Name") or "")
        account = _digits(raw.get(f"{key}Account"))
        if inn or name or account:
            return Party(inn=inn, name=name, account=account)
    return Party()


def normalize_operation(raw: dict, account: str) -> Operation:
    """Сырую запись T-API → Operation. Неизвестные поля не роняют разбор."""
    direction = str(raw.get("typeOfOperation") or raw.get("direction") or "").lower()
    direction = "credit" if direction.startswith("cred") else "debit"
    date_raw = str(raw.get("operationDate") or raw.get("date") or "")
    try:
        date = datetime.fromisoformat(date_raw.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        date = datetime.now(UTC)
    return Operation(
        operation_id=str(raw.get("operationId") or raw.get("id") or ""),
        date=date,
        direction=direction,
        amount_kop=_money_kop(raw.get("operationAmount", raw.get("amount"))),
        purpose=str(raw.get("paymentPurpose") or raw.get("purpose") or raw.get("description") or ""),
        payer=_party(raw, "payer", "drawer"),
        payee=_party(raw, "payee", "receiver", "counterparty"),
        account=account,
        status=str(raw.get("operationStatus") or raw.get("status") or ""),
        raw=raw,
    )


class TBank:
    def __init__(self, token: str, base: str, *,
                 transport: httpx.AsyncBaseTransport | None = None, retries: int = 4):
        if not token:
            raise ValueError("не задан токен Т-Банка (TBANK_TOKEN)")
        self.base = base.rstrip("/")
        self._retries = retries
        self._stamps: list[float] = []
        self._http = httpx.AsyncClient(
            base_url=self.base,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json",
                     "User-Agent": USER_AGENT},
            timeout=httpx.Timeout(30.0, connect=10.0),
            transport=transport,
        )

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> TBank:
        return self

    async def __aexit__(self, *exc) -> None:
        await self.close()

    async def _throttle(self) -> None:
        now = time.monotonic()
        self._stamps = [t for t in self._stamps if now - t <= WINDOW_SECONDS]
        if len(self._stamps) >= RPS:
            await asyncio.sleep(WINDOW_SECONDS - (now - self._stamps[0]))
        self._stamps.append(time.monotonic())

    async def get(self, path: str, **params) -> dict:
        for attempt in range(self._retries):
            await self._throttle()
            try:
                r = await self._http.get(path, params={k: v for k, v in params.items() if v is not None})
            except httpx.TransportError:
                if attempt == self._retries - 1:
                    raise
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or (r.status_code >= 500 and attempt < self._retries - 1):
                await asyncio.sleep(max(2 ** attempt, 1))
                continue
            if r.status_code >= 400:
                raise TBankError.from_response(r)
            return r.json()
        raise TBankError(429, "лимит запросов не отпустил после повторов")

    async def accounts(self) -> list[dict]:
        """Счета компании: номер, валюта, статус, остатки."""
        body = await self.get(ACCOUNTS_PATH)
        return body.get("accounts", body if isinstance(body, list) else [])

    async def statement(self, account: str, since: datetime, until: datetime | None = None,
                        ) -> AsyncIterator[Operation]:
        """Все операции по счёту за период, страницы по курсору. since/until — UTC."""
        until = until or datetime.now(UTC)
        cursor = None
        while True:
            body = await self.get(
                STATEMENT_PATH, accountNumber=account,
                **{"from": since.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   "to": until.strftime("%Y-%m-%dT%H:%M:%SZ")}, cursor=cursor)
            for raw in body.get("operations", []):
                yield normalize_operation(raw, account)
            cursor = body.get("nextCursor")
            if not cursor:
                return
