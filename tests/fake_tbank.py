"""Фейки для тестов tbank-payments: Т-Банк (T-API) и МойСклад с созданием документов.

FakeBank — httpx.MockTransport: выписка со страницами по курсору, как в T-API.
FakeMS — расширение FakeMoySklad: добавлены invoiceout, paymentin, paymentout,
organization, expenseitem; POST создаёт документы, входящий платёж увеличивает
payedSum счёта — как настоящий МойСклад.
"""
from __future__ import annotations

import re
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
from fake_moysklad import FakeMoySklad, meta

# ── Т-Банк ───────────────────────────────────────────────────────────────────

class FakeBank:
    def __init__(self):
        self.operations: dict[str, list[dict]] = {}   # номер счёта → сырые операции T-API
        self.page_size = 2                            # маленькая страница — проверяем курсор
        self.calls: list[str] = []

    def add_operation(self, account: str, op_id: str, *, direction: str = "Credit",
                      amount: str = "1000.00", purpose: str = "", date: str = "2026-11-20T10:00:00Z",
                      payer: dict | None = None, payee: dict | None = None,
                      status: str = "Transaction") -> dict:
        op = {"operationId": op_id, "operationDate": date, "typeOfOperation": direction,
              "operationAmount": amount, "paymentPurpose": purpose, "operationStatus": status,
              "payer": payer or {}, "payee": payee or {}}
        self.operations.setdefault(account, []).append(op)
        return op

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.calls.append(url.path)
        if request.headers.get("authorization", "") != "Bearer test-tbank-token":
            return httpx.Response(401, json={"errorMessage": "bad token", "errorId": "t-1"})
        if url.path.endswith("/api/v1/bank-accounts"):
            return httpx.Response(200, json={"accounts": [
                {"accountNumber": acc} for acc in self.operations]})
        if url.path.endswith("/api/v1/statement"):
            account = q.get("accountNumber", "")
            ops = self.operations.get(account, [])
            start = int(q.get("cursor") or 0)
            page = ops[start:start + self.page_size]
            body = {"operations": page}
            if start + self.page_size < len(ops):
                body["nextCursor"] = str(start + self.page_size)
            return httpx.Response(200, json=body)
        return httpx.Response(404, json={"errorMessage": f"нет ресурса {url.path}"})


# ── МойСклад ─────────────────────────────────────────────────────────────────

class FakeMS(FakeMoySklad):
    def __init__(self):
        super().__init__()
        self.db.update({t: {} for t in
                        ("invoiceout", "paymentin", "paymentout", "organization", "expenseitem")})
        self.states["invoiceout"] = [
            {**meta("state", f"st-inv-{i}", "invoiceout/metadata/states"),
             "id": f"st-inv-{i}", "name": n, "stateType": "Regular", "color": 1}
            for i, n in enumerate(["Выставлен", "Частично оплачен", "Оплачен"])]

    def add_organization(self, name: str, inn: str = "7800000000") -> dict:
        id_ = str(uuid.uuid4())
        org = {**meta("organization", id_), "id": id_, "name": name, "inn": inn}
        self.db["organization"][id_] = org
        return org

    def add_expense_item(self, name: str) -> dict:
        id_ = str(uuid.uuid4())
        item = {**meta("expenseitem", id_), "id": id_, "name": name}
        self.db["expenseitem"][id_] = item
        return item

    def add_invoice(self, number: str, agent: dict, sum_kop: int, payed_kop: int = 0,
                    organization: dict | None = None, state: str = "Выставлен") -> dict:
        id_ = str(uuid.uuid4())
        inv = {**meta("invoiceout", id_), "id": id_, "name": number, "sum": sum_kop,
               "payedSum": payed_kop, "applicable": True, "agent": agent,
               "organization": organization or self.add_organization("ООО «Первая компания»"),
               "state": self.state("invoiceout", state), "updated": self.tick(),
               "attributes": []}
        self.db["invoiceout"][id_] = inv
        return inv

    def _create(self, t: str, body: dict) -> dict:
        id_ = str(uuid.uuid4())
        doc = {**meta(t, id_), "id": id_, "updated": self.tick(), **body}
        agent_href = (body.get("agent") or {}).get("meta", {}).get("href", "")
        agent_id = agent_href.rstrip("/").rsplit("/", 1)[-1]
        if agent_id in self.db["counterparty"]:
            doc["agent"] = self.db["counterparty"][agent_id]
        if t == "paymentin":
            for link in body.get("operations", []):
                href = link["meta"]["href"]
                inv_id = href.rstrip("/").rsplit("/", 1)[-1]
                inv = self.db["invoiceout"].get(inv_id)
                if inv is not None:
                    inv["payedSum"] = int(inv.get("payedSum", 0)) + int(link.get("linkedSum", 0))
        self.db[t][id_] = doc
        return doc

    def route(self, method: str, path: str, q: dict, body) -> httpx.Response:
        if method == "POST" and (m := re.fullmatch(r"entity/(counterparty|paymentin|paymentout)", path)):
            if m.group(1) == "counterparty" and any(
                    c.get("inn") == body.get("inn") for c in self.db["counterparty"].values()):
                return httpx.Response(412, json={"errors": [{"error": "ИНН уже занят"}]})
            return httpx.Response(200, json=self._create(m.group(1), body))
        return super().route(method, path, q, body)

    def listing(self, t: str, q: dict) -> httpx.Response:
        # agent=<href> и applicable=true — вложенные поля, общий фильтр их не понимает;
        # отбираем их здесь, остальное отдаём общей реализации
        rows = list(self.db[t].values())
        rest = []
        for cond in filter(None, q.get("filter", "").split(";")):
            if cond.startswith("agent="):
                want = cond.split("=", 1)[1]
                rows = [d for d in rows
                        if (d.get("agent") or {}).get("meta", {}).get("href", "") == want]
            elif cond == "applicable=true":
                rows = [d for d in rows if d.get("applicable")]
            else:
                rest.append(cond)
        saved = self.db[t]
        self.db[t] = {d["id"]: d for d in rows}
        try:
            return super().listing(t, {**q, "filter": ";".join(rest)})
        finally:
            self.db[t] = saved

    # удобство для проверок
    def payments(self, t: str = "paymentin") -> list[dict]:
        return list(self.db[t].values())

    def invoice(self, number: str) -> dict:
        return next(d for d in self.db["invoiceout"].values() if d["name"] == number)

    def state_name(self, t: str, id_: str) -> str:
        return self.db[t][id_]["state"]["name"]
