"""Настройки из окружения. Секретов в коде нет, значения по умолчанию закрывают запись."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ozon_connect.errors import OzonError

ACCOUNT_ID = re.compile(r"^[A-Za-z0-9_]+$")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


def sqlite_path(url: str) -> Path:
    """Путь из OZON_DATABASE_URL. Файл этот выпуск не создаёт и не открывает."""
    for prefix in ("sqlite+aiosqlite:///", "sqlite:///"):
        if url.startswith(prefix):
            return Path(url[len(prefix):])
    raise OzonError(
        "OZON_DATABASE_URL должен быть sqlite+aiosqlite:///… или sqlite:///…",
        "DATABASE_URL",
    )


def _flag(name: str, default: str) -> bool:
    raw = os.environ.get(name, default).strip().lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    raise OzonError(f"{name} должен быть 0 или 1", "BAD_FLAG")


@dataclass(frozen=True)
class Route:
    """Куда кабинет ляжет в МойСклад, когда запись разрешат. Сейчас это только подпись строки."""

    organization: str = ""
    project: str = ""
    store: str = ""
    warehouse_stores: tuple[tuple[str, str], ...] = ()
    counterparty: str = ""
    contract: str = ""
    sales_channel: str = ""
    fbo_project: str = ""
    fbo_store: str = ""
    fbo_sales_channel: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.organization and self.project and self.store)

    @property
    def fbo_ready(self) -> bool:
        return bool(self.organization and self.counterparty and self.fbo_project and self.fbo_store)


@dataclass(frozen=True)
class Account:
    id: str
    client_id: str
    api_key: str
    route: Route = field(default_factory=Route)


@dataclass(frozen=True)
class Settings:
    database_path: Path
    dry_run: bool
    fbs_enabled: bool
    fbo_enabled: bool
    moysklad_token: str
    moysklad_rps: int | None
    accounts: tuple[Account, ...]
    port: int
    host: str = "0.0.0.0"
    pilot_write: bool = False
    pilot_account: str = ""
    pilot_posting: str = ""
    pilot_topseller_paused: bool = False
    write_since: str = ""
    alert_telegram_token: str = ""
    alert_telegram_chat: str = ""
    fbo_since: str = ""
    fbo_state_new: str = "Ожидает сборки  озон / фбо/"
    fbo_state_ready: str = "Готов к отгрузке / ФБО /"
    fbo_state_delivering: str = "Доставляется озон ФБО"
    fbo_state_delivered: str = "ДОСТАВЛЕН / ОЗОН"
    fbo_state_cancel: str = "ОТМЕНЕН / ФБО"
    fbo_state_return: str = "ВОЗВРАТ / ФБО"

    @property
    def fbo_writes_allowed(self) -> bool:
        """FBO пишет в МойСклад только без сухого прогона и только отправления с OZON_FBO_SINCE."""
        return bool(self.fbo_enabled and not self.dry_run and _since(self.fbo_since))

    def fbo_open(self, in_process_at: str) -> bool:
        since, taken = _since(self.fbo_since), _since(in_process_at)
        return since is not None and taken is not None and taken >= since

    @property
    def external_writes_allowed(self) -> bool:
        """Один кабинет: одно отправление (OZON_PILOT_POSTING) или все, принятые Ozon
        начиная с OZON_WRITE_SINCE. Сухой прогон это закрывает.

        Чужие заказы по API не заблокировать: владелец подтверждает флагом
        OZON_PILOT_TOPSELLER_PAUSED=1, что TopSeller и ручной ввод FBS по кабинету выключены.
        """
        return bool(
            self.pilot_write
            and not self.dry_run
            and self.pilot_account
            and bool(self.pilot_posting) != bool(_since(self.write_since))
            and self.pilot_topseller_paused
        )

    def secrets(self) -> tuple[str, ...]:
        values = [self.moysklad_token, self.alert_telegram_token]
        for account in self.accounts:
            values.extend((account.api_key, account.client_id))
        return tuple(value for value in values if value)

    def pilot_open(self, account_id: str, posting_number: str, in_process_at: str = "") -> bool:
        if not self.external_writes_allowed or account_id != self.pilot_account:
            return False
        if self.pilot_posting:
            return posting_number == self.pilot_posting
        since = _since(self.write_since)
        taken = _since(in_process_at)
        return since is not None and taken is not None and taken >= since


def load_settings() -> Settings:
    url = os.environ.get("OZON_DATABASE_URL", "sqlite+aiosqlite:////data/ozon.sqlite3")
    database_path = sqlite_path(url)
    rps_raw = os.environ.get("OZON_MOYSKLAD_RPS", "").strip()
    rps = int(rps_raw) if rps_raw else None
    if rps is not None and rps < 1:
        raise OzonError("OZON_MOYSKLAD_RPS должен быть пустым или целым больше нуля", "BAD_RPS")
    port = int(os.environ.get("PORT", "8080"))
    settings = Settings(
        database_path=database_path,
        dry_run=_flag("OZON_DRY_RUN", "1"),
        fbs_enabled=_flag("OZON_FBS_ENABLED", "0"),
        fbo_enabled=_flag("OZON_FBO_ENABLED", "0"),
        moysklad_token=os.environ.get("OZON_MOYSKLAD_TOKEN", "").strip(),
        moysklad_rps=rps,
        accounts=tuple(_accounts()),
        port=port,
        pilot_write=_flag("OZON_PILOT_WRITE", "0"),
        pilot_account=os.environ.get("OZON_PILOT_ACCOUNT", "").strip(),
        pilot_posting=os.environ.get("OZON_PILOT_POSTING", "").strip(),
        pilot_topseller_paused=_flag("OZON_PILOT_TOPSELLER_PAUSED", "0"),
        write_since=_checked_since(os.environ.get("OZON_WRITE_SINCE", "").strip()),
        alert_telegram_token=os.environ.get("OZON_ALERT_TELEGRAM_TOKEN", "").strip(),
        alert_telegram_chat=os.environ.get("OZON_ALERT_TELEGRAM_CHAT", "").strip(),
        fbo_since=_checked_since(os.environ.get("OZON_FBO_SINCE", "").strip(), "OZON_FBO_SINCE"),
        fbo_state_new=_clean_label(
            os.environ.get("OZON_FBO_STATE_NEW", "Ожидает сборки  озон / фбо/"), "статус FBO ожидает сборки",
        ) or "Ожидает сборки  озон / фбо/",
        fbo_state_ready=_clean_label(
            os.environ.get("OZON_FBO_STATE_READY", "Готов к отгрузке / ФБО /"), "статус FBO готов к отгрузке",
        ) or "Готов к отгрузке / ФБО /",
        fbo_state_delivering=_clean_label(
            os.environ.get("OZON_FBO_STATE_DELIVERING", "Доставляется озон ФБО"), "статус FBO доставляется",
        ) or "Доставляется озон ФБО",
        fbo_state_delivered=_clean_label(
            os.environ.get("OZON_FBO_STATE_DELIVERED", "ДОСТАВЛЕН / ОЗОН"), "статус FBO доставлен",
        ) or "ДОСТАВЛЕН / ОЗОН",
        fbo_state_cancel=_clean_label(
            os.environ.get("OZON_FBO_STATE_CANCEL", "ОТМЕНЕН / ФБО"), "статус FBO отменён",
        ) or "ОТМЕНЕН / ФБО",
        fbo_state_return=_clean_label(
            os.environ.get("OZON_FBO_STATE_RETURN", "ВОЗВРАТ / ФБО"), "статус FBO возврат",
        ) or "ВОЗВРАТ / ФБО",
    )
    if settings.pilot_posting and settings.write_since:
        raise OzonError("OZON_PILOT_POSTING и OZON_WRITE_SINCE вместе не задаются: выберите один режим", "BAD_WRITE_MODE")
    return settings


def _since(value: str) -> datetime | None:
    """Момент с поясом. Без пояса не принимаем: граница суток зависит от зоны."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _checked_since(value: str, name: str = "OZON_WRITE_SINCE") -> str:
    if value and _since(value) is None:
        raise OzonError(f"{name}: ISO-время с поясом, например 2026-12-21T00:00:00+03:00", "BAD_SINCE")
    return value


def _accounts() -> list[Account]:
    raw = os.environ.get("OZON_ACCOUNTS", "").strip()
    if not raw:
        return []
    found: list[Account] = []
    for part in raw.split(","):
        account_id = part.strip()
        if not ACCOUNT_ID.fullmatch(account_id):
            raise OzonError(
                f"идентификатор кабинета {account_id!r} должен состоять из букв, цифр и _",
                "BAD_ACCOUNT",
            )
        suffix = account_id.upper()
        client_id = os.environ.get(f"OZON_ACCOUNT_{suffix}_CLIENT_ID", "").strip()
        api_key = os.environ.get(f"OZON_ACCOUNT_{suffix}_API_KEY", "").strip()
        if not client_id or not api_key:
            raise OzonError(
                f"для кабинета {account_id} задайте OZON_ACCOUNT_{suffix}_CLIENT_ID "
                f"и OZON_ACCOUNT_{suffix}_API_KEY",
                "ACCOUNT_SECRET",
            )
        found.append(Account(account_id, client_id, api_key, _route(suffix)))
    return found


def _clean_label(value: str, name: str) -> str:
    value = value.strip()
    if "\n" in value or "\r" in value or len(value) > 255:
        raise OzonError(f"{name} содержит перевод строки или длиннее 255", "BAD_ROUTE")
    return value


def _route(suffix: str) -> Route:
    prefix = f"OZON_ACCOUNT_{suffix}_"
    raw_map = os.environ.get(prefix + "WAREHOUSE_STORES", "").strip()
    pairs: list[tuple[str, str]] = []
    if raw_map:
        for part in raw_map.split(","):
            if part.count("=") != 1:
                raise OzonError(
                    f"{prefix}WAREHOUSE_STORES: пара «склад Ozon=склад МойСклад» без лишних знаков =",
                    "BAD_ROUTE",
                )
            warehouse, store = (item.strip() for item in part.split("=", 1))
            warehouse = _clean_label(warehouse, "склад Ozon")
            store = _clean_label(store, "склад МойСклад")
            if not warehouse or not store:
                raise OzonError(f"{prefix}WAREHOUSE_STORES: пустая пара", "BAD_ROUTE")
            pairs.append((warehouse, store))
        if len({item[0] for item in pairs}) != len(pairs):
            raise OzonError(f"{prefix}WAREHOUSE_STORES: склад Ozon указан дважды", "BAD_ROUTE")
    return Route(
        organization=_clean_label(os.environ.get(prefix + "ORGANIZATION", ""), "организация"),
        project=_clean_label(os.environ.get(prefix + "PROJECT", ""), "проект"),
        store=_clean_label(os.environ.get(prefix + "STORE", ""), "склад"),
        warehouse_stores=tuple(pairs),
        counterparty=_clean_label(os.environ.get(prefix + "COUNTERPARTY", ""), "контрагент"),
        contract=_clean_label(os.environ.get(prefix + "CONTRACT", ""), "договор"),
        sales_channel=_clean_label(os.environ.get(prefix + "SALES_CHANNEL", ""), "канал продаж"),
        fbo_project=_clean_label(os.environ.get(prefix + "FBO_PROJECT", ""), "проект FBO"),
        fbo_store=_clean_label(os.environ.get(prefix + "FBO_STORE", ""), "склад FBO"),
        fbo_sales_channel=_clean_label(os.environ.get(prefix + "FBO_SALES_CHANNEL", ""), "канал продаж FBO"),
    )
