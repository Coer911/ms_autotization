"""Настройки сервиса tbank-payments.

Секреты (токены МойСклад и Т-Банка) — только из переменных окружения.
Правила (счета, организации, статусы, шаблоны номеров) — в yaml-конфиге,
его удобно держать в git и ревьюить. Пример — config.tbank.example.yaml.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

APP_DIR = Path(__file__).resolve().parent.parent.parent


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in ("1", "true", "yes", "on", "да")


@dataclass
class Rules:
    """Содержимое yaml-конфига, проверенное и разложенное по местам."""

    accounts: dict[str, str] = field(default_factory=dict)   # номер счёта → имя организации в МС
    own_inns: tuple[str, ...] = ()                           # свои ИНН — переводы между своими счетами
    status_paid: str = "Оплачен"
    status_partial: str = "Частично оплачен"
    expense_transfer: str = "Перемещение"
    expense_fee: str = "Банковская комиссия"
    invoice_patterns: tuple[re.Pattern, ...] = ()
    allow_without_number: bool = False

    @classmethod
    def load(cls, path: str | Path) -> Rules:
        data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        accounts = {str(acc).strip(): str(org).strip()
                    for acc, org in (data.get("accounts") or {}).items()}
        if not accounts:
            raise ValueError(f"{path}: пустой раздел accounts — некуда относить платежи")
        statuses = data.get("statuses") or {}
        expenses = data.get("expense_items") or {}
        matching = data.get("matching") or {}
        patterns = tuple(re.compile(p) for p in matching.get("invoice_patterns") or [])
        if not patterns:
            raise ValueError(f"{path}: нет matching.invoice_patterns — не по чему искать номер счёта")
        return cls(
            accounts=accounts,
            own_inns=tuple(str(i).strip() for i in data.get("own_inns") or []),
            status_paid=str(statuses.get("invoice_paid") or cls.status_paid),
            status_partial=str(statuses.get("invoice_partial") or cls.status_partial),
            expense_transfer=str(expenses.get("transfer") or cls.expense_transfer),
            expense_fee=str(expenses.get("fee") or cls.expense_fee),
            invoice_patterns=patterns,
            allow_without_number=bool(matching.get("allow_without_number") or False),
        )


@dataclass
class Settings:
    ms_token: str = ""
    ms_base: str = "https://api.moysklad.ru/api/remap/1.2"
    ms_rps: int | None = None          # запросов за 3 с; None — по графику МойСклад для токена пользователя
    tbank_token: str = ""
    tbank_base: str = "https://business.tbank.ru/openapi"
    database_url: str = f"sqlite+aiosqlite:///{APP_DIR / 'data' / 'tbank.sqlite3'}"
    config_path: str = str(APP_DIR / "config.tbank.yaml")
    port: int = 8080
    poll_seconds: int = 600            # импорт раз в 10 минут
    lookback_days: int = 3             # первый старт / потерянный курсор: глубина первой выписки
    overlap_hours: int = 24            # перекрытие курсора назад: банк иногда догружает операции задним числом
    dry_run: bool = True               # True — в МойСклад ничего не пишется, только чтение и отчёт
    rules: Rules = field(default_factory=Rules)

    @classmethod
    def from_env(cls, env: dict | None = None) -> Settings:
        env = os.environ if env is None else env
        s = cls(
            ms_token=env.get("MOYSKLAD_TOKEN", ""),
            ms_base=env.get("MOYSKLAD_BASE", cls.ms_base),
            ms_rps=int(env["MOYSKLAD_RPS"]) if env.get("MOYSKLAD_RPS") else None,
            tbank_token=env.get("TBANK_TOKEN", ""),
            tbank_base=env.get("TBANK_BASE", cls.tbank_base).rstrip("/"),
            database_url=env.get("TP_DATABASE_URL", cls.database_url),
            config_path=env.get("TP_CONFIG", cls.config_path),
            port=int(env.get("PORT", cls.port)),
            poll_seconds=int(env.get("TP_POLL_SECONDS", cls.poll_seconds)),
            lookback_days=int(env.get("TP_LOOKBACK_DAYS", cls.lookback_days)),
            overlap_hours=int(env.get("TP_OVERLAP_HOURS", cls.overlap_hours)),
            dry_run=_flag(env.get("TP_DRY_RUN"), True),
        )
        s.rules = Rules.load(s.config_path)
        return s
