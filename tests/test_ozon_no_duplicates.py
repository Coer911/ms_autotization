"""Сбой, повтор или второй проход не создают второй заказ и вторую отгрузку Ozon.

Одни сценарии для FBS и FBO. Каждый проход открывает базу заново, как после перезапуска.
Имена статусов и detail не проверяются: важен итог в МойСклад.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

import httpx
import pytest

from hub.moysklad.client import MoySklad
from ozon_connect.fbo import apply_account, pull_fbo
from ozon_connect.fbs_apply import apply_posting
from ozon_connect.store import Store
from tests import test_ozon_fbo as fbo
from tests import test_ozon_fbs_apply as fbs
from tests.fake_moysklad import FakeMoySklad

ENTITIES = ("customerorder", "demand")


class Killed(BaseException):
    """Процесс убит: обработчики ошибок не срабатывают."""


class Clock(datetime):
    """Часы кода записи: по ним продлевается аренда."""

    current = ""

    @classmethod
    def now(cls, tz=None):
        return cls.fromisoformat(cls.current.replace("Z", "+00:00")).astimezone(tz)


class Fbs:
    code = fbs.CODE
    now, soon, after_lease = "2026-12-16T12:00:00Z", "2026-12-16T12:01:00Z", "2026-12-16T12:11:00Z"

    def __init__(self, tmp_path, status="delivered"):
        self.fake = FakeMoySklad()
        self.settings, store = fbs._prepare(tmp_path, self.fake, status=status)
        store.close()

    def observe(self, status):
        store = Store(self.settings.database_path)
        fbs._observe(store, self.settings, status, at=self.soon)
        store.close()

    async def apply(self, store, ms, now) -> str:
        posting = dict(store.posting("CCR", "100-1-1"))
        account = self.settings.accounts[0]
        return (await apply_posting(store, self.settings, account, posting, ms, now, writes=True))["phase"]


class Fbo:
    code = fbo.fbo_code("CCR", fbo.NUMBER)
    now, soon, after_lease = "2026-12-20T12:00:00Z", "2026-12-20T12:01:00Z", "2026-12-20T12:11:00Z"

    def __init__(self, tmp_path, status="delivered"):
        self.fake = fbo._fake()
        self.settings = fbo._settings(tmp_path / "ozon.sqlite3")
        fbo._store(tmp_path).close()
        self.observe(status)

    def observe(self, status):
        store = Store(self.settings.database_path)
        poster = fbo._poster(fbo._posting(status))
        pull_fbo(store, self.settings.accounts[0], fbo.MOMENT, poster, since=self.settings.fbo_since)
        store.close()

    async def apply(self, store, ms, now) -> str:
        [result] = await apply_account(self.settings, store, self.settings.accounts[0], ms, now)
        return result["phase"]


@pytest.fixture(params=[Fbs, Fbo], ids=["fbs", "fbo"])
def kind(request, monkeypatch):
    monkeypatch.setattr("ozon_connect.fbs_apply.datetime", Clock)
    monkeypatch.setattr("ozon_connect.fbo.datetime", Clock)
    return request.param


@pytest.fixture
def flow(kind, tmp_path):
    return kind(tmp_path)


async def _pass(flow, now, before=None, *, killed=False) -> str:
    """Один проход. before(request) срабатывает до МойСклад и может ответить вместо него."""

    async def handler(request):
        answer = await before(request) if before else None
        return answer or flow.fake.handle(request)

    Clock.current = now
    store = Store(flow.settings.database_path)
    if killed:
        store.drop_lease = lambda *args: None
    ms = MoySklad("test-token", transport=httpx.MockTransport(handler), retries=1, rps=20)
    try:
        return await flow.apply(store, ms, now)
    finally:
        await ms.close()
        store.close()


def _run(flow, now, before=None, **kwargs) -> str:
    return asyncio.run(_pass(flow, now, before, **kwargs))


def _is_create(request, entity) -> bool:
    return request.method == "POST" and request.url.path.endswith(f"/entity/{entity}")


def _assert_one_order_and_demand(flow) -> None:
    ours = {
        entity: [doc for doc in flow.fake.db[entity].values() if doc.get("externalCode") == flow.code]
        for entity in ENTITIES
    }
    assert {entity: len(docs) for entity, docs in ours.items()} == {"customerorder": 1, "demand": 1}
    [order], [demand] = ours["customerorder"], ours["demand"]
    assert demand["customerOrder"]["meta"]["href"] == order["meta"]["href"]
    assert demand["applicable"] is True


def _second_pass_during_create(flow, entity, now, phases):
    """Второй проход целиком выполняется, пока первый создаёт документ."""

    async def before(request):
        if _is_create(request, entity) and not phases:
            phases.append("started")
            phases.append(await _pass(flow, now))

    return before


@pytest.mark.parametrize("entity", ENTITIES)
def test_second_pass_at_the_same_time_waits(flow, entity):
    phases: list[str] = []
    first = _run(flow, flow.now, _second_pass_during_create(flow, entity, flow.soon, phases))
    assert (first, phases) == ("done", ["started", "busy"])
    _assert_one_order_and_demand(flow)


@pytest.mark.parametrize("entity", ENTITIES)
def test_second_pass_during_slow_first_one(flow, entity):
    """Первый проход идёт дольше аренды: до создания документа прошло 11 минут."""
    phases: list[str] = []
    second = _second_pass_during_create(flow, entity, flow.after_lease, phases)

    async def slow(req):
        Clock.current = flow.after_lease
        return await second(req)

    first = _run(flow, flow.now, slow)
    assert (first, phases) == ("done", ["started", "busy"])
    _assert_one_order_and_demand(flow)


@pytest.mark.parametrize("entity", ENTITIES)
def test_second_pass_finished_while_first_was_stuck(flow, entity):
    """Второй проход забрал просроченную аренду, всё создал и снял её. Первый проснулся со старым поиском."""
    phases: list[str] = []

    async def before(request):
        if request.method == "GET" and request.url.path.endswith(f"/entity/{entity}") and not phases:
            old_answer = flow.fake.handle(request)
            phases.append(await _pass(flow, flow.after_lease))
            return old_answer

    assert _run(flow, flow.now, before) == "busy"
    assert phases == ["done"]
    _assert_one_order_and_demand(flow)


@pytest.mark.parametrize("entity", ENTITIES)
def test_moysklad_error_before_create(flow, entity):
    flow.fake.fail_posts[entity] = 1
    assert _run(flow, flow.now) != "done"
    assert _run(flow, flow.soon) == "done"
    _assert_one_order_and_demand(flow)


@pytest.mark.parametrize("entity", ENTITIES)
def test_answer_and_search_lost_after_create(flow, entity):
    """Документ создан, ответ потерян, и поиск сразу после этого тоже не отвечает."""
    flow.fake.drop_after_create[entity] = 1
    posted = []

    async def before(request):
        if posted:
            return httpx.Response(503, json={"errors": [{"error": "недоступен", "code": 503}]})
        if _is_create(request, entity):
            posted.append(entity)

    assert _run(flow, flow.now, before) != "done"
    assert _run(flow, flow.soon) == "done"
    _assert_one_order_and_demand(flow)


@pytest.mark.parametrize("entity", ENTITIES)
def test_process_killed_after_create(flow, entity):
    """Аренда убитого процесса держится до срока, потом следующий проход доводит работу."""

    def kill(type_, doc):
        if type_ == entity:
            raise Killed

    flow.fake.after_create.append(kill)
    with pytest.raises(Killed):
        _run(flow, flow.now, killed=True)
    flow.fake.after_create.clear()
    assert _run(flow, flow.soon) == "busy"
    assert _run(flow, flow.after_lease) == "done"
    _assert_one_order_and_demand(flow)


def test_order_status_fails_after_shipment(kind, tmp_path):
    flow = kind(tmp_path, status="awaiting_deliver")
    assert _run(flow, flow.now) == "done"
    flow.observe("delivered")

    async def before(request):
        if request.method == "PUT":
            return httpx.Response(503, json={"errors": [{"error": "недоступен", "code": 503}]})

    assert _run(flow, flow.soon, before) != "done"
    assert len(flow.fake.db["demand"]) == 1
    assert _run(flow, flow.soon) == "done"
    _assert_one_order_and_demand(flow)
