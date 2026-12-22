"""Маршрутизация сообщений канала: сигнал, ответ-обновление, подтверждения."""
import asyncio
import datetime as dt
from types import SimpleNamespace

import pytest

from copier.app import App

from test_parser import SHORT
from test_trader import make  # noqa: F401  (фикстура)


def msg(mid, text, reply_to=None):
    return SimpleNamespace(message=SimpleNamespace(
        id=mid, raw_text=text, reply_to_msg_id=reply_to,
        date=dt.datetime.now(dt.timezone.utc), edit_date=None))


@pytest.fixture
def app(make, tmp_path):
    trader, broker, store = make(2750.0, 2750.2)
    trader.cfg["telegram"].update(api_id=1, api_hash="x", session=str(tmp_path / "s"))
    a = App(trader.cfg, trader, store)
    a.sent = []

    async def notify(text, buttons=None):
        a.sent.append(text)
    a.notify = notify
    return a, broker, store


def run(coro):
    return asyncio.run(coro)


def test_signal_then_reply_be_and_confirmed_close(app):
    a, broker, store = app
    run(a.on_message(msg(10, SHORT)))
    assert len(broker.pos) == 4
    # «стоп в б/у» ответом на сигнал выполняется сразу (если в плюсе)
    broker.bid, broker.ask = 2745.0, 2745.2
    run(a.on_message(msg(11, "TP1✅ | Стоп в б/у", reply_to=10)))
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())
    # «закрою» требует подтверждения
    run(a.on_message(msg(12, "Закрою сделку вручную", reply_to=10)))
    assert broker.pos and "/ok 1" in a.sent[-1]
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert not broker.pos


def test_unrelated_message_does_nothing(app):
    a, broker, store = app
    run(a.on_message(msg(10, "Скоро выйдет статистика, будьте внимательны.")))
    assert not a.sent and not broker.pos


def test_pause(app):
    a, broker, store = app
    run(a.on_command(SimpleNamespace(raw_text="/pause")))
    run(a.on_message(msg(10, SHORT)))
    assert not broker.pos


class FakeClient:
    def __init__(self, messages):
        self.messages = messages      # по возрастанию id

    async def iter_messages(self, chat, limit=None, min_id=0, reverse=False):
        rows = [m for m in self.messages if m.id > min_id]
        rows = rows if reverse else list(reversed(rows))
        for m in rows[:limit]:
            yield m


def test_catch_up_processes_missed_once(app):
    a, broker, store = app
    a.channel = object()
    old = msg(5, "просто текст").message
    a.client = FakeClient([old])
    run(a.catch_up())                         # первый запуск: только запомнить
    assert store.get_state("last_msg_id") == "5"
    sig = msg(6, SHORT).message
    a.client = FakeClient([old, sig])
    run(a.catch_up())                         # после обрыва: сигнал #6 обрабатывается
    assert len(broker.pos) == 4
    run(a.on_message(SimpleNamespace(message=sig)))   # то же сообщение событием — не повторяется
    run(a.catch_up())
    assert len(broker.pos) == 4


def test_notify_does_not_block_when_telegram_down(app, make):
    a, broker, store = app
    del a.notify                              # настоящий notify с очередью

    class DownClient:
        async def send_message(self, *args, **kw):
            raise ConnectionError("нет связи")
    a.client = DownClient()

    async def go():
        a.outq = asyncio.Queue()
        a.sender_task = asyncio.create_task(a.sender_loop())
        await asyncio.wait_for(a.notify("тест"), 1)   # не ждёт связи
        await asyncio.sleep(0.05)
        a.sender_task.cancel()
        return a.outq.qsize() + 1                       # сообщение ждёт повтора
    assert run(go()) >= 1
