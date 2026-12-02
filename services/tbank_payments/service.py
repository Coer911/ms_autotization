"""Сервис tbank-payments: цикл импорта, health-эндпоинты, отчёты.

Режимы:
  * serve  — бесконечный цикл: каждые TP_POLL_SECONDS (по умолчанию 10 минут)
             дочитывает выписку по каждому счёту с курсора + перекрытие;
  * import — разовый импорт за явный период (для сухого прогона и догона);
  * audit  — отчёт по журналу: сколько привязано, что в карантине и почему.

Первый запуск всегда в dry-run: отчёт показываем владельцу, запись включаем
явно (TP_DRY_RUN=0) после сверки отчёта с реальностью.
"""
from __future__ import annotations

import asyncio
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from .matching import PayInvoice, Quarantine, Skip, Transfer, decide
from .msops import MSSide
from .settings import Settings
from .storage import Storage
from .tbank import TBank

log = logging.getLogger("tbank_payments")


@dataclass
class Report:
    """Итог одного прогона импорта."""

    operations: int = 0
    duplicates: int = 0
    decisions: Counter = field(default_factory=Counter)
    quarantine: list[tuple[str, str]] = field(default_factory=list)   # (операция, причина)
    journal: list[dict] = field(default_factory=list)                 # записи МойСклад (из MSSide)
    errors: list[str] = field(default_factory=list)

    def text(self, dry_run: bool) -> str:
        lines = ["Режим: DRY-RUN — в МойСклад ничего не записано" if dry_run
                 else "Режим: БОЕВОЙ — записи в МойСклад выполнены",
                 f"Операций из банка: {self.operations}, дублей пропущено: {self.duplicates}"]
        for decision, count in sorted(self.decisions.items()):
            lines.append(f"  {decision}: {count}")
        if self.quarantine:
            lines.append(f"Карантин ({len(self.quarantine)}):")
            for op_id, reason in self.quarantine:
                lines.append(f"  {op_id}: {reason}")
        if self.errors:
            lines.append(f"Ошибки ({len(self.errors)}):")
            lines += [f"  {e}" for e in self.errors]
        return "\n".join(lines)


class Service:
    def __init__(self, settings: Settings, bank: TBank, ms_side: MSSide, storage: Storage):
        self.settings = settings
        self.bank = bank
        self.ms = ms_side
        self.storage = storage
        self.rules = settings.rules

    # ── одна операция ────────────────────────────────────────────────────────

    async def process(self, op) -> str:
        """Обработать операцию банка. Возвращает код исхода для статистики."""
        op_key = f"{op.account}:{op.operation_id}"
        if await self.storage.seen(op_key):
            return "duplicate"

        decision = await decide(op, self.rules, self.ms)

        if isinstance(decision, Skip):
            await self._record(op, "skip", {"reason": decision.reason})
            return "skip"

        if isinstance(decision, Quarantine):
            await self._record(op, "quarantine", {"reason": decision.reason})
            return "quarantine"

        if not self.settings.dry_run and await self.ms.payment_exists(
                f"tbank:{op.account}:{op.operation_id}"):
            await self._record(op, "duplicate", {"reason": "платёж уже есть в МойСклад"})
            return "duplicate"

        if isinstance(decision, PayInvoice):
            return await self._pay_invoice(op, decision)
        if isinstance(decision, Transfer):
            return await self._transfer(op, decision)
        raise AssertionError(f"неизвестное решение {decision}")

    async def _pay_invoice(self, op, decision: PayInvoice) -> str:
        agent = decision.invoice.get("agent") or {}
        if decision.create_agent is not None:
            inn, name = decision.create_agent
            again = await self.ms.counterparties_by_inn(inn)   # вдруг создали, пока мы думали
            agent = again[0] if again else await self.ms.create_counterparty(inn, name)
        organization = (decision.invoice.get("organization")
                        or await self.ms.organization(self.rules.accounts[op.account]))
        payment = await self.ms.create_paymentin(op, organization=organization, agent=agent,
                                                 invoice=decision.invoice)
        await self.ms.set_invoice_state(decision.invoice, decision.new_state)
        await self._record(op, "pay_invoice", {
            "paymentin": payment.get("id"), "invoice": decision.invoice.get("name"),
            "state": decision.new_state, "created_agent": bool(decision.create_agent)})
        return "pay_invoice"

    async def _transfer(self, op, decision: Transfer) -> str:
        own = await self.ms.counterparties_by_inn(op.counterparty.inn)
        if len(own) != 1:
            await self._record(op, "quarantine", {
                "reason": f"перевод своим: контрагент с ИНН {op.counterparty.inn} "
                          f"в МойСклад найден в {len(own)} экземплярах, нужен ровно один"})
            return "quarantine"
        expense = await self.ms.expense_item(self.rules.expense_transfer)
        src_org = await self.ms.organization(self.rules.accounts[decision.src_account])
        dst_org = await self.ms.organization(self.rules.accounts[decision.dst_account])
        note = f"Перевод между своими счетами {decision.src_account} → {decision.dst_account}"
        payment_in = await self.ms.create_paymentin(op, organization=dst_org, agent=own[0],
                                                    note=note)
        payment_out = await self.ms.create_paymentout(op, organization=src_org, agent=own[0],
                                                      expense_item=expense, note=note)
        await self._record(op, "transfer", {"paymentin": payment_in.get("id"),
                                            "paymentout": payment_out.get("id")})
        return "transfer"

    async def _record(self, op, decision: str, detail: dict) -> None:
        ok = await self.storage.record(
            op_key := f"{op.account}:{op.operation_id}", account=op.account,
            direction=op.direction, date=op.date, amount_kop=op.amount_kop,
            purpose=op.purpose, cp_inn=op.counterparty.inn, cp_name=op.counterparty.name,
            decision=decision, detail=detail)
        if not ok:
            log.warning("операция %s уже записана в журнал параллельным процессом", op_key)

    # ── прогоны ──────────────────────────────────────────────────────────────

    async def import_range(self, since: datetime, until: datetime | None = None,
                           accounts: list[str] | None = None) -> Report:
        """Импорт за явный период. Не двигает курсоры — для сухого прогона и догона."""
        self.ms.journal.clear()
        report = Report()
        for account in (accounts or list(self.rules.accounts)):
            async for op in self.bank.statement(account, since, until):
                report.operations += 1
                try:
                    result = await self.process(op)
                except Exception as e:  # одна плохая операция не останавливает прогон
                    report.errors.append(f"{account}/{op.operation_id}: {e}")
                    log.exception("операция %s/%s упала", account, op.operation_id)
                    continue
                report.decisions[result] += 1
                if result == "duplicate":
                    report.duplicates += 1
                elif result == "quarantine":
                    seen_row = await self.storage.seen(f"{op.account}:{op.operation_id}")
                    reason = (seen_row or {}).get("detail", "")
                    report.quarantine.append((f"{account}/{op.operation_id}", reason))
        report.journal = list(self.ms.journal)
        return report

    async def poll_once(self) -> Report:
        """Один цикл по всем счетам: дочитать выписку с курсора и сдвинуть курсор."""
        until = datetime.now(UTC)
        report = Report()
        for account in self.rules.accounts:
            key = f"cursor:{account}"
            cursor = await self.storage.get(key)
            if cursor:
                since = datetime.fromisoformat(cursor) - timedelta(
                    hours=self.settings.overlap_hours)
            else:
                since = until - timedelta(days=self.settings.lookback_days)
            part = await self.import_range(since, until, accounts=[account])
            report.operations += part.operations
            report.duplicates += part.duplicates
            report.decisions.update(part.decisions)
            report.quarantine += part.quarantine
            report.errors += part.errors
            report.journal += part.journal
            if not part.errors:
                await self.storage.set(key, until.isoformat())
        return report


# ── HTTP: health/ready/report ────────────────────────────────────────────────

def build_app(service: Service):
    from fastapi import FastAPI

    app = FastAPI(title="tbank-payments", docs_url=None, redoc_url=None)

    @app.get("/healthz")
    async def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    async def readyz():
        stats = await service.storage.stats()
        return {"status": "ready", "dry_run": service.settings.dry_run,
                "accounts": len(service.rules.accounts), **stats}

    @app.get("/quarantine")
    async def quarantine():
        return {"rows": await service.storage.quarantine()}

    return app


async def serve(settings: Settings) -> None:
    """Бесконечный цикл: планировщик импорта + HTTP-эндпоинты."""
    import uvicorn

    from hub.moysklad import MoySklad

    storage = await Storage.open(settings.database_url)
    async with TBank(settings.tbank_token, settings.tbank_base) as bank, \
            MoySklad(settings.ms_token, settings.ms_base, rps=settings.ms_rps) as ms_client:
        ms_side = MSSide(ms_client, settings.rules, dry_run=settings.dry_run)
        service = Service(settings, bank, ms_side, storage)

        async def loop():
            while True:
                try:
                    report = await service.poll_once()
                    log.info("цикл импорта: %s", report.text(settings.dry_run))
                except Exception:
                    log.exception("цикл импорта упал целиком")
                await asyncio.sleep(settings.poll_seconds)

        task = asyncio.create_task(loop())
        config = uvicorn.Config(build_app(service), host="0.0.0.0", port=settings.port,
                                log_level="warning")
        try:
            await uvicorn.Server(config).serve()
        finally:
            task.cancel()
            await storage.close()
