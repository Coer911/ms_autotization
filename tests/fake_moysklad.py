"""Поддельный МойСклад для тестов: формы ответов — как в docs/moysklad-api.

Подключается к клиенту через httpx.MockTransport — сеть не нужна. Заодно
проверяет, что клиент соблюдает правила API (Bearer-токен, gzip, expand ≤ 100).
"""
from __future__ import annotations

import json
import re
import uuid
from urllib.parse import parse_qs, urlparse

import httpx

BASE = "https://api.moysklad.ru/api/remap/1.2"
TYPES = ("customerorder", "demand", "counterparty")
STATES = {
    "customerorder": ["Новый", "Подтверждён", "Собран", "Отгружен", "Отменён"],
    "demand": ["Новый", "Отгружен", "Доставлен", "ОТПРАВЛЕН", "ОТПРАВЛЕН В ЭДО"],
    "counterparty": ["Новый", "Постоянный", "Спящий"],
}
TEMPLATES = {
    "demand": ["ТОРГ-12", "Универсальный передаточный документ", "УПД"],
    "customerorder": ["Заказ покупателя", "Счет покупателю"],
}


def meta(kind: str, id_: str, path: str = "") -> dict:
    return {"meta": {"href": f"{BASE}/entity/{path or kind}/{id_}", "type": kind,
                     "mediaType": "application/json"}}


def error(status: int, text: str, code: int | None = None) -> httpx.Response:
    # code в теле — код API (_general.md), не HTTP. По умолчанию в подделке совпадает со статусом.
    return httpx.Response(status, json={"errors": [{
        "error": text, "code": status if code is None else code}]})


class FakeMoySklad:
    def __init__(self):
        self.db: dict[str, dict[str, dict]] = {t: {} for t in TYPES}
        self.states = {t: [{**meta("state", f"st-{t}-{i}", f"{t}/metadata/states"),
                            "id": f"st-{t}-{i}", "name": n, "stateType": "Regular", "color": 1}
                           for i, n in enumerate(names)] for t, names in STATES.items()}
        self.attributes: dict[str, list[dict]] = {t: [] for t in TYPES}
        self.customentities: dict[str, list[dict]] = {}
        self.publications: dict[str, list] = {}
        self.webhooks: list[dict] = []
        self.contactpersons: dict[str, list[dict]] = {}
        self.audit: dict[str, list[dict]] = {}      # id сущности → события аудита
        self.calls: list[tuple[str, str]] = []
        self.violations: list[str] = []
        self.template_names = {kind: list(names) for kind, names in TEMPLATES.items()}
        # path → (HTTP, текст, код API или None). Любой метод на этом пути отвечает ошибкой.
        self.http_errors: dict[str, tuple[int, str, int | None]] = {}
        self.exports = 0
        self.throttle_next = 0
        self.fail_posts: dict[str, int] = {}
        # создать документ и оборвать соединение до ответа
        self.drop_after_create: dict[str, int] = {}
        self.taken_names: set[str] = set()  # номера, занятые в серии юрлица: создание даёт 3006
        self.after_create: list = []
        self.free_stock: dict[tuple[str, str], float] = {}
        self.positions: dict[str, list[dict]] = {}
        self.products: dict[str, dict] = {}
        self.consignments: dict[str, dict] = {}
        self._clock = 0
        self.add_field("demand", "УПД отправлен", "string")

    # ── справочники ──────────────────────────────────────────────────────────

    def add_field(self, type_: str, name: str, kind: str, values: list[str] | None = None) -> dict:
        id_ = f"attr-{type_}-{len(self.attributes[type_])}"
        d = {**meta("attributemetadata", id_, f"{type_}/metadata/attributes"), "id": id_,
             "name": name, "type": kind, "required": False}
        if kind == "customentity":
            ce = f"ce-{len(self.customentities)}"
            d["customEntityMeta"] = {"href": f"{BASE}/entity/companysettings/metadata/customEntities/{ce}",
                                     "type": "customentitymetadata"}
            self.customentities[ce] = [{**meta("customentity", f"{ce}-{i}", f"customentity/{ce}"),
                                        "id": f"{ce}-{i}", "name": v}
                                       for i, v in enumerate(values or [])]
        self.attributes[type_].append(d)
        return d

    def state(self, type_: str, name: str) -> dict:
        st = next(s for s in self.states[type_] if s["name"] == name)
        return {"meta": st["meta"], "name": st["name"]}

    # ── данные ───────────────────────────────────────────────────────────────

    def tick(self) -> str:
        self._clock += 1
        return f"2026-10-25 12:{self._clock // 60:02d}:{self._clock % 60:02d}.000"

    def add_counterparty(self, name: str = "ООО «Кофейня»", email: str = "buyer@example.ru",
                         inn: str = "7800000000", state: str | None = None,
                         company_type: str = "legal") -> dict:
        id_ = str(uuid.uuid4())
        c = {**meta("counterparty", id_), "id": id_, "name": name, "email": email, "inn": inn,
             "phone": "+7 900 000-00-00", "companyType": company_type, "updated": self.tick(),
             "attributes": [], "tags": []}
        if state:
            c["state"] = self.state("counterparty", state)
        self.db["counterparty"][id_] = c
        return c

    def _document(self, type_: str, number: str, state: str, agent: dict | None, sum_kop: int,
                  organization: str, applicable: bool) -> dict:
        agent = agent or self.add_counterparty()
        id_ = str(uuid.uuid4())
        d = {**meta(type_, id_), "id": id_, "name": number, "moment": "2026-10-25 10:00:00.000",
             "updated": self.tick(), "applicable": applicable, "sum": sum_kop,
             "state": self.state(type_, state), "agent": agent,
             "organization": {**meta("organization", "org"), "name": organization},
             "attributes": [], "shipmentAddress": "СПб, Невский 1"}
        self.db[type_][id_] = d
        return d

    def add_order(self, number: str, state: str = "Новый", agent: dict | None = None,
                  sum_kop: int = 1234560, organization: str = "ИП Культура") -> dict:
        return self._document("customerorder", number, state, agent, sum_kop, organization, True)

    def add_product(self, name: str, article: str = "", barcodes: list[str] | None = None,
                    code: str = "") -> dict:
        id_ = str(uuid.uuid4())
        product = {**meta("product", id_), "id": id_, "name": name, "article": article, "code": code,
                   "barcodes": [{"ean13": b} for b in (barcodes or [])]}
        self.products[id_] = product
        return product

    def add_consignment(self, product: dict, label: str = "партия",
                        barcodes: list[str] | None = None) -> dict:
        id_ = str(uuid.uuid4())
        consignment = {**meta("consignment", id_), "id": id_,
                       "name": f"{product['name']} / {label}", "label": label,
                       "code": f"batch-{label}", "barcodes": [{"ean13": b} for b in (barcodes or [])],
                       "assortment": {"meta": product["meta"]}}
        self.consignments[id_] = consignment
        return consignment

    def add_order_line(self, order: dict, product: dict, quantity: float = 1,
                       price_kop: int = 0, discount: float = 0, expand: bool = True) -> dict:
        """Позиция заказа. expand=False — как без expand=assortment: только meta."""
        assortment = product if expand else {"meta": product["meta"]}
        rows = list(self.positions.get(order["id"], []))
        rows.append({"quantity": quantity, "price": price_kop, "discount": discount,
                     "assortment": assortment})
        self.set_positions("customerorder", order["id"], rows)
        stored = self.positions[order["id"]][-1]
        stored["discount"] = discount
        if expand:
            stored["assortment"] = product
        return stored

    def add_demand(self, number: str, state: str = "Отгружен", agent: dict | None = None,
                   order: dict | None = None, email: str | None = None, sum_kop: int = 1234560,
                   organization: str = "ИП Культура", applicable: bool = True) -> dict:
        if agent is None and email is not None:
            agent = self.add_counterparty(email=email)
        d = self._document("demand", number, state, agent, sum_kop, organization, applicable)
        if order:
            d["customerOrder"] = {"meta": order["meta"], "name": order["name"]}
            order.setdefault("demands", []).append({"meta": d["meta"]})
        return d

    def set_state(self, type_: str, id_: str, name: str) -> None:
        obj = self.db[type_][id_]
        obj["state"] = self.state(type_, name)
        obj["updated"] = self.tick()

    def field(self, type_: str, id_: str, name: str):
        for a in self.db[type_][id_]["attributes"]:
            if a["name"] == name:
                v = a["value"]
                return v.get("name") if isinstance(v, dict) else v
        return None

    def webhook_payload(self, type_: str, id_: str, action: str = "UPDATE",
                        fields: list[str] | None = None,
                        moment: str | None = "2026-10-25 12:00:00") -> dict:
        event = {**meta(type_, id_), "action": action, "accountId": "acc"}
        if fields is not None:
            event["updatedFields"] = fields
        payload = {"events": [event]}
        if moment is not None:
            payload["auditContext"] = {"moment": moment, "uid": "admin@cultura"}
        return payload

    # ── транспорт ────────────────────────────────────────────────────────────

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        url = urlparse(str(request.url))
        path = url.path.replace("/api/remap/1.2/", "", 1).rstrip("/")
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.calls.append((request.method, path))
        if url.netloc == "files.moysklad.example":
            if "authorization" in request.headers:
                self.violations.append("токен ушёл на чужой хост")
            return httpx.Response(200, content=b"%PDF-1.4 fake " + path.encode())
        if request.headers.get("authorization", "") != "Bearer test-token":
            return error(401, "Ошибка аутентификации")
        if request.headers.get("accept-encoding") != "gzip":
            self.violations.append(f"Accept-Encoding={request.headers.get('accept-encoding')}")
            return httpx.Response(415)
        if self.throttle_next > 0:
            self.throttle_next -= 1
            return httpx.Response(429, headers={"X-Lognex-Retry-After": "10"},
                                  json={"errors": [{"error": "Превышен лимит"}]})
        if "expand" in q and int(q.get("limit", 100)) > 100:
            self.violations.append(f"expand при limit={q['limit']}")
        body = json.loads(request.content) if request.content else None
        return self.route(request.method, path, q, body)

    def route(self, method: str, path: str, q: dict, body) -> httpx.Response:
        if path in self.http_errors:
            status, text, code = self.http_errors[path]
            return error(status, text, code)
        if path == "context/employee":
            return httpx.Response(200, json={"name": "Робот хаба", "uid": "robot@cultura"})
        if m := re.fullmatch(r"entity/(\w+)/metadata", path):
            t = m.group(1)
            # как настоящий API: доп. поля — ссылкой, сами они по /metadata/attributes
            return httpx.Response(200, json={"states": self.states.get(t, []), "attributes": {
                "meta": {"href": f"{BASE}/entity/{t}/metadata/attributes", "type": "attributemetadata",
                         "size": len(self.attributes.get(t, [])), "limit": 1000, "offset": 0}}})
        if m := re.fullmatch(r"entity/(\w+)/metadata/(embeddedtemplate|customtemplate)", path):
            t, kind = m.groups()
            names = self.template_names.get(t, []) if kind == "embeddedtemplate" else []
            return httpx.Response(200, json={"rows": [
                {**meta(kind, f"tpl-{t}-{i}", f"{t}/metadata/{kind}"), "id": f"tpl-{t}-{i}", "name": n}
                for i, n in enumerate(names)]})
        if m := re.fullmatch(r"entity/(\w+)/metadata/attributes", path):
            if method == "POST":
                if isinstance(body, list):
                    return httpx.Response(200, json=[self.add_field(m.group(1), b["name"], b["type"]) for b in body])
                return httpx.Response(200, json=self.add_field(m.group(1), body["name"], body["type"]))
            rows = self.attributes[m.group(1)]
            return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows})
        if m := re.fullmatch(r"entity/customentity/([\w-]+)", path):
            rows = self.customentities.get(m.group(1), [])
            return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows})
        if m := re.fullmatch(r"entity/counterparty/([\w-]+)/contactpersons", path):
            rows = list(self.contactpersons.get(m.group(1), []))
            return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows})
        if m := re.fullmatch(r"entity/\w+/([\w-]+)/audit", path):
            rows = list(self.audit.get(m.group(1), []))
            return httpx.Response(200, json={"meta": {"size": len(rows)}, "rows": rows})
        if path == "report/stock/bystore/current":
            stock_type = q.get("stockType", "freeStock")
            rows = [
                {"assortmentId": assortment, "storeId": store, stock_type: qty}
                for (assortment, store), qty in self.free_stock.items()
            ]
            return httpx.Response(200, json=rows)
        if path == "entity/webhook":
            if method == "POST":
                hook = {"id": str(uuid.uuid4()), "enabled": True, **body}
                self.webhooks.append(hook)
                return httpx.Response(200, json=hook)
            return httpx.Response(200, json={"rows": self.webhooks})
        if m := re.fullmatch(r"entity/webhook/([\w-]+)", path):
            self.webhooks = [h for h in self.webhooks if h["id"] != m.group(1)]
            return httpx.Response(200)
        if path.startswith("download/"):
            return httpx.Response(302, headers={
                "Location": "https://files.moysklad.example/" + path.split("/", 1)[1]})
        if m := re.fullmatch(r"entity/product/([\w-]+)", path):
            product = self.products.get(m.group(1))
            return httpx.Response(200, json=product) if product else error(404, "нет товара")
        if m := re.fullmatch(r"entity/consignment/([\w-]+)", path):
            consignment = self.consignments.get(m.group(1))
            return httpx.Response(200, json=consignment) if consignment else error(404, "нет партии")
        if m := re.fullmatch(r"entity/(\w+)", path):
            if method == "POST" and m.group(1) in self.db:
                return self.create_doc(m.group(1), body or {})
            if m.group(1) in self.db:
                return self.listing(m.group(1), q)
        if m := re.fullmatch(r"entity/(customerorder|demand)/([\w-]+)/positions/([\w-]+)", path):
            row = next((r for r in self.positions.get(m.group(2), []) if r["id"] == m.group(3)), None)
            if row is None:
                return error(404, "нет позиции")
            if method == "PUT":
                row.update({k: v for k, v in (body or {}).items() if k in ("quantity", "price", "reserve", "assortment")})
            return httpx.Response(200, json=row)
        if m := re.fullmatch(r"entity/(customerorder|demand)/([\w-]+)/positions", path):
            if m.group(2) not in self.db[m.group(1)]:
                return error(404, "нет документа")
            rows = list(self.positions.get(m.group(2), []))
            expand = q.get("expand", "")
            if "assortment" in expand.split(","):
                filled = []
                for row in rows:
                    item = dict(row)
                    assortment = dict(item.get("assortment") or {})
                    href = (assortment.get("meta") or {}).get("href", "")
                    pid = href.rstrip("/").rsplit("/", 1)[-1] if href else assortment.get("id", "")
                    if pid in self.products and not assortment.get("name"):
                        item["assortment"] = self.products[pid]
                    elif pid in self.consignments and not assortment.get("name"):
                        item["assortment"] = self.consignments[pid]
                    filled.append(item)
                rows = filled
            limit, offset = int(q.get("limit", 1000)), int(q.get("offset", 0))
            return httpx.Response(200, json={"meta": {
                "href": f"{BASE}/{path}", "type": f"{m.group(1)}position", "size": len(rows),
                "limit": limit, "offset": offset}, "rows": rows[offset:offset + limit]})
        if m := re.fullmatch(r"entity/(\w+)/([\w-]+)(?:/(export|publication))?", path):
            t, id_, sub = m.groups()
            if t in self.db:
                return self.one(method, t, id_, sub, body)
        return error(404, f"нет такого ресурса {path}")

    def create_doc(self, type_: str, body: dict) -> httpx.Response:
        if self.fail_posts.get(type_, 0) > 0:
            self.fail_posts[type_] -= 1
            return error(500, "обрыв соединения")
        if body.get("name") in self.taken_names:
            return error(412, "нарушено ограничение уникальности параметра 'name'", 3006)
        id_ = str(uuid.uuid4())
        doc = {
            **meta(type_, id_),
            "id": id_,
            "name": body.get("name", ""),
            "externalCode": body.get("externalCode", ""),
            "applicable": body.get("applicable", True),
            "description": body.get("description", ""),
            "organization": body.get("organization"),
            "agent": body.get("agent"),
            "store": body.get("store"),
            "project": body.get("project"),
            "contract": body.get("contract"),
            "salesChannel": body.get("salesChannel"),
            "customerOrder": body.get("customerOrder"),
            "updated": self.tick(),
            "attributes": [],
        }
        if "state" in body:
            href = body["state"]["meta"]["href"]
            st = next((s for s in self.states.get(type_, []) if s["meta"]["href"] == href), None)
            if st is None:
                return error(412, "неизвестный статус")
            doc["state"] = {"meta": st["meta"], "name": st["name"]}
        self.db[type_][id_] = doc
        self.set_positions(type_, id_, body.get("positions") or [])
        for hook in list(self.after_create):
            hook(type_, doc)
        if self.drop_after_create.get(type_, 0) > 0:
            self.drop_after_create[type_] -= 1
            raise httpx.ReadError("соединение оборвано после создания")
        return httpx.Response(200, json=doc)

    def set_positions(self, type_: str, id_: str, rows: list[dict]) -> None:
        """Как в API: в документе позиции — MetaArray без rows, сами строки — по /positions."""
        stored = []
        for row in rows:
            pid = str(uuid.uuid4())
            item = {**meta(f"{type_}position", pid, f"{type_}/{id_}/positions"), "id": pid,
                    "quantity": row.get("quantity", 0), "price": row.get("price", 0),
                    "assortment": row.get("assortment")}
            if type_ == "customerorder":
                item["reserve"] = row.get("reserve", 0)
                item["shipped"] = 0
            stored.append(item)
        self.positions[id_] = stored
        self.db[type_][id_]["positions"] = {"meta": {
            "href": f"{BASE}/entity/{type_}/{id_}/positions", "type": f"{type_}position",
            "mediaType": "application/json", "size": len(stored), "limit": 1000, "offset": 0}}

    def position_rows(self, id_: str) -> list[dict]:
        return self.positions.get(id_, [])

    def listing(self, t: str, q: dict) -> httpx.Response:
        rows = list(self.db[t].values())
        for cond in filter(None, q.get("filter", "").split(";")):
            if m := re.fullmatch(r"(\w+)(>=|<=|=|~)(.*)", cond):
                key, op, val = m.groups()
                def get(d, key=key):
                    return str(d.get(key, ""))
                if op == "=":
                    rows = [d for d in rows if get(d) == val]
                elif op == "~":
                    rows = [d for d in rows if val.lower() in get(d).lower()]
                elif op == ">=":
                    rows = [d for d in rows if get(d)[:19] >= val[:19]]
                else:
                    rows = [d for d in rows if get(d)[:19] <= val[:19]]
        order = q.get("order", "")
        if order.startswith("updated"):
            rows.sort(key=lambda d: d["updated"], reverse=order.endswith("desc"))
        limit, offset = int(q.get("limit", 1000)), int(q.get("offset", 0))
        return httpx.Response(200, json={"meta": {"size": len(rows), "limit": limit, "offset": offset},
                                         "rows": rows[offset:offset + limit]})

    def resolve_value(self, d: dict, value):
        if isinstance(value, dict) and d["type"] == "customentity":
            href = value["meta"]["href"]
            for rows in self.customentities.values():
                for row in rows:
                    if row["meta"]["href"] == href:
                        return {"meta": row["meta"], "name": row["name"]}
            raise KeyError(href)
        return value

    def one(self, method: str, t: str, id_: str, sub: str | None, body) -> httpx.Response:
        obj = self.db[t].get(id_)
        if obj is None:
            return error(404, f"Объект с UUID {id_} не найден")
        if sub == "export":
            self.exports += 1
            assert body["template"]["meta"]["type"] in ("embeddedtemplate", "customtemplate")
            return httpx.Response(303, headers={
                "Location": f"{BASE}/download/{obj['name']}-{body['extension']}"})
        if sub == "publication":
            pubs = self.publications.setdefault(id_, [])
            if method == "POST":
                pub = {"template": body["template"], "href": f"https://mskld.ru/{obj['name']}"}
                pubs.append(pub)
                return httpx.Response(200, json=pub)
            return httpx.Response(200, json={"rows": pubs})
        if method == "PUT":
            if body and "positions" in body:
                self.set_positions(t, id_, body["positions"])
            for key in ("applicable", "description", "overhead"):
                if body and key in body:
                    obj[key] = body[key]
            if "state" in body:
                href = body["state"]["meta"]["href"]
                st = next((s for s in self.states[t] if s["meta"]["href"] == href), None)
                if st is None:
                    return error(412, "неизвестный статус")
                obj["state"] = {"meta": st["meta"], "name": st["name"]}
            for a in body.get("attributes", []):
                d = next(x for x in self.attributes[t] if x["meta"]["href"] == a["meta"]["href"])
                obj["attributes"] = [x for x in obj["attributes"] if x["name"] != d["name"]]
                if a["value"] is not None:
                    obj["attributes"].append({"meta": d["meta"], "name": d["name"], "type": d["type"],
                                              "value": self.resolve_value(d, a["value"])})
            obj["updated"] = self.tick()
        return httpx.Response(200, json=obj)
