"""Состояние сервиса: журнал операций банка, карантин, курсоры выписок.

Только SQLite, одна реплика: WAL, busy timeout, короткие транзакции.
Главная гарантия — уникальный ключ операции банка: повторный импорт той же
выписки не создаёт в МойСклад ничего дважды, даже после рестарта контейнера.
"""
from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from sqlalchemy import (
    Column,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    event,
    func,
    select,
)
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import create_async_engine

metadata = MetaData()

# операция банка → что с ней стало. id = operationId из T-API (плюс счёт на всякий случай)
payments = Table(
    "payments", metadata,
    Column("id", String(128), primary_key=True),        # "<account>:<operationId>"
    Column("account", String(32), nullable=False),
    Column("direction", String(8), nullable=False),     # credit | debit
    Column("date", String(20), nullable=False),         # ISO UTC
    Column("amount_kop", Integer, nullable=False),
    Column("purpose", Text, nullable=False, default=""),
    Column("cp_inn", String(12), nullable=False, default=""),
    Column("cp_name", String(255), nullable=False, default=""),
    Column("decision", String(24), nullable=False),     # pay_invoice | transfer | quarantine | duplicate
    Column("detail", Text, nullable=False, default=""), # json: созданные документы / причина карантина
    Column("processed_at", String(20), nullable=False),
)

kv = Table(
    "kv", metadata,
    Column("key", String(255), primary_key=True),
    Column("value", Text, nullable=False),
)


def iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Storage:
    def __init__(self, engine):
        self.engine = engine
        # SQLite — один процесс и один писатель: транзакции по очереди
        self._lock = asyncio.Lock()

    @asynccontextmanager
    async def _tx(self):
        async with self._lock, self.engine.begin() as conn:
            yield conn

    @asynccontextmanager
    async def _ro(self):
        async with self._lock, self.engine.connect() as conn:
            yield conn

    @classmethod
    async def open(cls, url: str) -> Storage:
        if "://" not in url:
            url = f"sqlite+aiosqlite:///{url}"
        if url.startswith("sqlite") and ":memory:" not in url:
            from pathlib import Path
            Path(url.split("///", 1)[1]).parent.mkdir(parents=True, exist_ok=True)
        engine = create_async_engine(url)

        @event.listens_for(engine.sync_engine, "connect")
        def _pragmas(dbapi, _):
            cur = dbapi.cursor()
            cur.execute("PRAGMA journal_mode=WAL")
            cur.execute("PRAGMA busy_timeout=5000")
            cur.close()

        async with engine.begin() as conn:
            await conn.run_sync(metadata.create_all)
        return cls(engine)

    async def close(self) -> None:
        await self.engine.dispose()

    # ── журнал операций ──────────────────────────────────────────────────────

    async def seen(self, op_id: str) -> dict | None:
        """Операция уже обработана? Возвращает строку журнала или None."""
        async with self._ro() as conn:
            row = (await conn.execute(select(payments).where(payments.c.id == op_id))).first()
        return dict(row._mapping) if row else None

    async def record(self, op_id: str, *, account: str, direction: str, date: datetime,
                     amount_kop: int, purpose: str, cp_inn: str, cp_name: str,
                     decision: str, detail: dict) -> bool:
        """Записать исход операции. False — такая операция уже есть (дубль)."""
        stmt = sqlite_insert(payments).values(
            id=op_id, account=account, direction=direction, date=iso(date),
            amount_kop=amount_kop, purpose=purpose, cp_inn=cp_inn, cp_name=cp_name,
            decision=decision, detail=json.dumps(detail, ensure_ascii=False),
            processed_at=iso(datetime.now(UTC)),
        ).on_conflict_do_nothing(index_elements=["id"])
        async with self._tx() as conn:
            return (await conn.execute(stmt)).rowcount == 1

    async def quarantine(self, limit: int = 200) -> list[dict]:
        async with self._ro() as conn:
            rows = (await conn.execute(select(payments).where(payments.c.decision == "quarantine")
                                       .order_by(payments.c.processed_at.desc())
                                       .limit(limit))).all()
        return [dict(r._mapping) for r in rows]

    async def stats(self) -> dict:
        async with self._ro() as conn:
            by_decision = dict((await conn.execute(
                select(payments.c.decision, func.count()).group_by(payments.c.decision))).all())
        return {"payments": by_decision}

    # ── курсоры выписок ──────────────────────────────────────────────────────

    async def get(self, key: str, default: str | None = None) -> str | None:
        async with self._ro() as conn:
            value = (await conn.execute(select(kv.c.value).where(kv.c.key == key))).scalar()
        return default if value is None else value

    async def set(self, key: str, value: str) -> None:
        stmt = sqlite_insert(kv).values(key=key, value=value)
        stmt = stmt.on_conflict_do_update(index_elements=["key"], set_={"value": value})
        async with self._tx() as conn:
            await conn.execute(stmt)
