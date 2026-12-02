"""Чтение и запись МойСклад для сервиса tbank-payments.

Реализует MsView для движка привязки (matching.py) и все записи:
контрагенты, входящие/исходящие платежи, статусы счетов.

Дисциплина dry-run: при dry_run=True чтение работает как обычно,
а каждая запись не уходит в API, а попадает в журнал journal — из него
собирается отчёт «что бы сервис сделал».

Идемпотентность: у каждого созданного платежа externalCode = "tbank:<счёт>:<operationId>".
Перед записью проверяем и локальный журнал (storage), и сам МойСклад.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from hub.moysklad import MoySklad, meta_of

from .settings import Rules
from .tbank import Operation

MSK = ZoneInfo("Europe/Moscow")


def moment_of(dt: datetime) -> str:
    """МойСклад ждёт даты по Москве: «ГГГГ-ММ-ДД ЧЧ:мм:сс.ммм»."""
    return dt.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S.000")


@dataclass
class MSSide:
    ms: MoySklad
    rules: Rules
    dry_run: bool = True
    journal: list[dict] = field(default_factory=list)   # записи, которые сделали или сделали бы

    def _ref(self, doc: dict, type_: str) -> dict:
        """meta-ссылка на объект; у свежесозданного в dry-run meta нет — собираем из id."""
        if doc.get("meta"):
            return meta_of(doc)
        return {"meta": {"href": f"{self.ms.base}/entity/{type_}/{doc.get('id')}",
                         "type": type_, "mediaType": "application/json"}}

    # ── чтение (интерфейс MsView) ────────────────────────────────────────────

    async def counterparties_by_inn(self, inn: str) -> list[dict]:
        return await self.ms.find("counterparty", f"inn={inn}")

    async def invoices_by_name(self, name: str) -> list[dict]:
        return [inv async for inv in self.ms.list("invoiceout", filter=f"name={name}",
                                                  expand="agent")]

    async def unpaid_invoices(self, agent_id: str) -> list[dict]:
        flt = f"agent={self.ms.base}/entity/counterparty/{agent_id};applicable=true"
        return [inv async for inv in self.ms.list("invoiceout", filter=flt, expand="agent")
                if int(inv.get("sum", 0)) - int(inv.get("payedSum", 0)) > 0]

    # ── справочники ──────────────────────────────────────────────────────────

    async def organization(self, name: str) -> dict:
        """Юрлицо по точному имени из конфига."""
        async def load():
            rows = [o async for o in self.ms.list("organization", filter=f"name={name}")]
            if len(rows) != 1:
                raise LookupError(f"юрлицо «{name}» в МойСклад: найдено {len(rows)}, нужно ровно одно")
            return rows[0]
        return await self.ms.cached(f"org:{name}", load)

    async def expense_item(self, name: str) -> dict:
        async def load():
            rows = await self.ms.find("expenseitem", f"name={name}")
            if not rows:
                raise LookupError(f"статья «{name}» не найдена в МойСклад (Справочники → Статьи)")
            return rows[0]
        return await self.ms.cached(f"expense:{name}", load)

    async def state(self, entity: str, name: str) -> dict:
        """Статус документа по имени из конфига."""
        meta = await self.ms.metadata(entity)
        for st in meta.get("states", []):
            if st.get("name") == name:
                return st
        names = ", ".join(s.get("name", "") for s in meta.get("states", []))
        raise LookupError(f"статус «{name}» не найден у {entity}. Есть: {names}")

    async def payment_exists(self, external_code: str) -> bool:
        """Защита от дублей по самому МойСкладу (помимо локального журнала)."""
        return bool(await self.ms.find("paymentin", f"externalCode={external_code}")) or \
            bool(await self.ms.find("paymentout", f"externalCode={external_code}"))

    # ── записи (в dry-run — только журнал) ───────────────────────────────────

    async def _write(self, action: str, body: dict, path: str) -> dict:
        if self.dry_run:
            self.journal.append({"action": action, "dry_run": True, "body": body})
            return {"id": "dry-run", **body}
        doc = await self.ms.post(path, body)
        self.journal.append({"action": action, "dry_run": False, "id": doc.get("id"), "body": body})
        return doc

    async def create_counterparty(self, inn: str, name: str) -> dict:
        body = {"name": name, "inn": inn,
                "companyType": "legal" if len(inn) == 10 else "entrepreneur",
                "description": "Создан автоматически сервисом tbank-payments из банковской выписки",
                "tags": ["tbank-import"]}
        return await self._write("create_counterparty", body, "entity/counterparty")

    async def create_paymentin(self, op: Operation, *, organization: dict, agent: dict,
                               invoice: dict | None = None, note: str = "") -> dict:
        body = {
            "organization": meta_of(organization),
            "agent": self._ref(agent, "counterparty"),
            "sum": op.amount_kop,
            "moment": moment_of(op.date),
            "paymentPurpose": op.purpose[:255],
            "incomingNumber": op.operation_id[:255],
            "incomingDate": moment_of(op.date),
            "externalCode": f"tbank:{op.account}:{op.operation_id}",
            "description": note or f"Импорт из Т-Банка, операция {op.operation_id}",
        }
        if invoice is not None:
            body["operations"] = [{"meta": invoice["meta"], "linkedSum": op.amount_kop}]
        return await self._write("create_paymentin", body, "entity/paymentin")

    async def create_paymentout(self, op: Operation, *, organization: dict, agent: dict,
                                expense_item: dict, note: str) -> dict:
        body = {
            "organization": meta_of(organization),
            "agent": self._ref(agent, "counterparty"),
            "sum": op.amount_kop,
            "moment": moment_of(op.date),
            "paymentPurpose": op.purpose[:255],
            "externalCode": f"tbank:{op.account}:{op.operation_id}:out",
            "expenseItem": meta_of(expense_item),
            "description": note,
        }
        return await self._write("create_paymentout", body, "entity/paymentout")

    async def set_invoice_state(self, invoice: dict, state_name: str) -> None:
        st = await self.state("invoiceout", state_name)
        if self.dry_run:
            self.journal.append({"action": "set_invoice_state", "dry_run": True,
                                 "invoice": invoice.get("name"), "state": state_name})
            return
        await self.ms.update("invoiceout", invoice["id"], {"state": {"meta": st["meta"]}})
        self.journal.append({"action": "set_invoice_state", "dry_run": False,
                             "invoice": invoice.get("name"), "state": state_name})
