"""Каверзные случаи: безубыток, правки постов, отрицания, закрытый рынок, догрузка."""
import time
from types import SimpleNamespace

import pytest

from copier.broker import BrokerError, MarketClosed
from copier.parser import looks_like_signal, parse_signals, parse_update

from test_app import FakeClient, app, msg, run  # noqa: F401
from test_parser import LONG, SHORT
from test_trader import make  # noqa: F401


def old(mid, text, sec, reply_to=None):
    m = msg(mid, text, reply_to)
    m.message.date = m.message.date.fromtimestamp(time.time() - sec, m.message.date.tzinfo)
    return m


def tp1_ticket(broker, tp=2746):
    return next(t for t, p in broker.pos.items() if p.tp == tp)


# --- безубыток ---------------------------------------------------------
def test_tp1_cancels_only_limits_of_same_signal(make):
    trader, broker, store = make(2749.5, 2749.7)      # SHORT: TP1-2 по рынку, TP3-4 лимитки 2750
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    opposite = LONG.replace("2781.6-2779", "2741-2739").replace("SL: 2775", "SL: 2735")
    for a, b in (("2783.6", "2744"), ("2787", "2747"), ("2795", "2755"), ("2805", "2765")):
        opposite = opposite.replace(a, b)
    trader.open_signal(2, parse_signals(opposite)[0], 1)
    same_side = SHORT.replace("2749-2751", "2755-2757").replace("SL: 2759", "SL: 2764")
    broker_manual = broker.place_limit(False, 2770, 0.01, 2780, 2760, "без сигнала")
    trader.cfg.trading["max_active_signals"] = 3
    trader.open_signal(3, parse_signals(same_side)[0], 1)
    buys = {t for t, o in broker.pend.items() if o.is_buy}
    assert len(buys) == 4 and len(broker.pend) == 2 + 4 + 1 + 4
    broker.bid, broker.ask = 2745.7, 2745.9
    broker.hit_tp(tp1_ticket(broker))
    trader.monitor()
    assert buys <= set(broker.pend)                       # противоположное направление цело
    assert broker_manual in broker.pend
    assert len(broker.pend) == 4 + 1 + 4                  # сняты только 2 лимитки сигнала #1
    assert all(p.sl == pytest.approx(2749.3) for p in broker.pos.values())


def test_tp1_limits_kept_when_switched_off(make):
    trader, broker, _ = make(2749.5, 2749.7, management={"cancel_limits_after_tp1": False})
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    broker.bid, broker.ask = 2745.7, 2745.9
    broker.hit_tp(tp1_ticket(broker))
    trader.monitor()
    assert len(broker.pend) == 2


def test_breakeven_is_retried_after_refusal(make):
    trader, broker, _ = make(2750.0, 2750.2)
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    broker.bid, broker.ask = 2745.7, 2745.9
    broker.hit_tp(tp1_ticket(broker))
    real = broker.modify_position

    def refuse(*a):
        raise BrokerError("requote")
    broker.modify_position = refuse
    trader.monitor()
    trader.monitor()
    assert all(p.sl == 2759 for p in broker.pos.values())
    assert sum("requote" in m for m in trader.outbox) == 1        # без спама
    broker.modify_position = real
    trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


def test_breakeven_when_tp1_trade_never_opened(make):
    trader, broker, _ = make(2750.0, 2750.2)
    real, calls = broker.open_market, []

    def first_fails(*a):
        calls.append(a)
        if len(calls) == 1:
            raise BrokerError("requote")
        return real(*a)
    broker.open_market = first_fails
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    trader.monitor()
    assert all(p.sl == 2759 for p in broker.pos.values()) and len(broker.pos) == 3
    broker.bid, broker.ask = 2745.7, 2745.9                       # цена прошла TP1 = 2746
    trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


def test_channel_breakeven_waits_for_profit(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    run(a.on_message(msg(11, "Стоп в б/у", 10)))
    assert all(p.sl == 2759 for p in broker.pos.values())
    broker.bid, broker.ask = 2748.0, 2748.2
    a.trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


# --- номера целей и правки --------------------------------------------
def test_target_numbers_survive_dropped_tp1(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT.replace("2746", "2846"))))
    run(a.on_message(msg(11, "→ TP2: 2742", 10)))
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert sorted(p.tp for p in broker.pos.values()) == [2730, 2737, 2742]


def test_points_are_not_a_target(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    n = len(a.sent)
    run(a.on_message(msg(11, "TP1: 30 пунктов забрали", 10)))
    assert len(a.sent) == n


def edit(m):
    m.message.edit_date = msg(0, "").message.date
    return m


def test_edit_of_old_post_or_on_pause_opens_nothing(app):
    a, broker, _ = app
    run(a.on_edit(edit(old(5, SHORT, 86400))))
    assert not broker.pos and not a.sent
    run(a.on_command(SimpleNamespace(raw_text="/pause")))
    run(a.on_message(msg(10, SHORT)))
    run(a.on_edit(edit(msg(10, SHORT + "\nУдачи"))))
    run(a.on_edit(edit(msg(11, SHORT))))
    assert not broker.pos
    run(a.on_command(SimpleNamespace(raw_text="/resume")))
    run(a.on_edit(edit(msg(10, SHORT + "\nУдачи всем"))))         # цены те же
    assert not broker.pos


def test_edit_fixes_typo_and_opens(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT.replace("2759", "2659"))))
    assert not broker.pos
    run(a.on_edit(edit(msg(10, SHORT))))
    assert len(broker.pos) == 4
    run(a.on_edit(edit(msg(10, SHORT))))
    assert len(broker.pos) == 4


def test_edit_of_entry_moves_limits_after_ok(app):
    a, broker, _ = app
    broker.bid, broker.ask = 2745.0, 2745.2
    run(a.on_message(msg(10, SHORT)))
    run(a.on_edit(edit(msg(10, SHORT.replace("2749-2751", "2752-2754")))))
    run(a.on_edit(edit(msg(10, SHORT.replace("2749-2751", "2752-2754")))))
    assert sum("❓" in s for s in a.sent) == 1                    # один вопрос, а не два
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert sorted(o.price for o in broker.pend.values()) == [2752, 2752, 2753, 2753]


def test_edit_of_targets_keeps_breakeven(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    broker.bid, broker.ask = 2747.0, 2747.2
    run(a.on_message(msg(11, "Стоп в б/у", 10)))
    run(a.on_edit(edit(msg(10, SHORT.replace("2730", "2725")))))
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())
    assert min(p.tp for p in broker.pos.values()) == 2725


# --- сомнительные сигналы ----------------------------------------------
@pytest.mark.parametrize("text", [
    SHORT + "\nНе заходим, пример оформления", SHORT.replace("2746", "2746 ✅"), SHORT.replace("2759", "2775")])
def test_doubtful_signal_asks_first(app, text):
    a, broker, store = app
    run(a.on_message(msg(10, text)))
    assert not broker.pos and "/ok 1" in a.sent[-1]
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert broker.pos and store.active_signals()


def test_repeat_asks_and_refusal_holds(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    run(a.on_message(msg(11, SHORT)))
    assert len(broker.pos) == 4 and "#10 уже открыт" in a.sent[-1]
    run(a.on_command(SimpleNamespace(raw_text="/no 1")))
    run(a.on_command(SimpleNamespace(raw_text="/ok 1")))
    assert len(broker.pos) == 4


# --- фразы автора --------------------------------------------------------
@pytest.mark.parametrize("text,want", [
    ("Не убираю лимитку, ждём", []), ("Без отмены, сигнал в силе", []), ("Отмены нет", []),
    ("Сигнал отменён", [("cancel", False)]), ("Отменяем", [("cancel", False)]),
    ("По этой идее отмена.", [("cancel", False)]),
    ("Лимитки убрал, покупать сегодня не буду", [("cancel", False)]),
    ("Отмена сценария — закреп выше 2759", [("cancel", True)]),
    ("Пока без б/у, рано", []), ("Стоп в б/у после TP2", [("be", True)]), ("Стоп в БУ", [("be", False)]),
    ("Не закрываю, держу", []), ("TP1 2746 забрали, стоп в б/у (2750)", [("be", False)])])
def test_phrases(text, want):
    assert [(u.kind, u.unsure) for u in parse_update(text)] == want


def test_breakeven_level_is_not_a_target(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    broker.bid, broker.ask = 2746.5, 2746.7
    run(a.on_message(msg(11, "TP1 2746 забрали, стоп в б/у 2750", 10)))
    assert all(p.sl == 2750 for p in broker.pos.values())


def test_reply_to_own_reply_reaches_signal(app):
    a, broker, _ = app
    run(a.on_message(msg(10, SHORT)))
    broker.bid, broker.ask = 2746.5, 2746.7
    run(a.on_message(msg(11, "TP1✅", 10)))
    run(a.on_message(msg(12, "Стоп в б/у", 11)))
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


# --- оформление ---------------------------------------------------------
def test_format_variants():
    for text in (SHORT.replace("SL: 2759", "SL 2759"), SHORT.replace("TP1: ", "TP1 - "),
                 SHORT.replace("SL: 2759", "Выше 2759 будет LONG\nSL: 2759"),
                 "GOLD | XAUUSD\n" + SHORT.replace("GOLD  | XAUUSD", "")):
        [s] = parse_signals(text)
        assert (s.direction, s.sl, s.tps) == ("SELL", 2759, [2746, 2743, 2737, 2730])
    assert parse_signals("GOLD\n" + SHORT.replace("GOLD  | XAUUSD", "SILVER")) == []


def test_unparsed_signal_is_reported(app):
    a, broker, _ = app
    bad = SHORT.replace("ТОЧКА ВХОДА", "ТВХ")
    assert looks_like_signal(bad) and not looks_like_signal("TP1✅ стоп в б/у (2750)")
    run(a.on_message(msg(10, bad)))
    assert "похоже на сигнал" in a.sent[-1] and not broker.pos


# --- закрытый рынок, обрыв связи ----------------------------------------
def close_market(broker):
    real = broker.open_market

    def closed(*a):
        raise MarketClosed("рынок закрыт")
    broker.open_market = closed
    return real


def test_signal_waits_for_market(app):
    a, broker, store = app
    real = close_market(broker)
    run(a.on_message(msg(10, SHORT)))
    assert [r["status"] for r in store.signals_with("waiting")] == ["waiting"]
    a.trader._waiting_at = 0
    a.trader.monitor()                                     # всё ещё закрыт
    broker.open_market = real
    a.trader.monitor()                                     # минута не прошла
    assert not broker.pos
    a.trader._waiting_at = 0
    a.trader.monitor()
    assert len(broker.pos) == 4 and len(store.active_signals()) == 1


def test_waiting_signal_cancelled_or_expired(app):
    a, broker, store = app
    real = close_market(broker)
    run(a.on_message(msg(10, SHORT)))
    run(a.on_message(msg(11, "Отмена, развернули", 10)))
    run(a.on_message(msg(12, LONG.replace("2781.6-2779", "2749-2751").replace("2775", "2741"))))
    sid = store.signals_with("waiting")[0]["id"]
    store.set_state(f"posted:{sid}", time.time() - 5 * 3600)
    broker.open_market = real
    a.trader._waiting_at = 0
    a.trader.monitor()
    assert not broker.pos and not store.signals_with("waiting")


def catch(a, *messages):
    a.channel = object()
    a.synced = False
    a.store.set_state("last_msg_id", 5)
    a.client = FakeClient([m.message for m in messages])


def test_missed_signal_already_cancelled(app):
    a, broker, _ = app
    catch(a, msg(10, SHORT), msg(11, "Отмена, развернули", 10))
    run(a.catch_up())
    assert not broker.pos and any("уже отменил" in s for s in a.sent)


def test_missed_signal_already_played_asks(app):
    a, broker, _ = app
    catch(a, msg(10, SHORT), msg(11, "TP12✅", 10))
    run(a.catch_up())
    assert not broker.pos and any("❓" in s for s in a.sent)


def test_live_message_does_not_hide_missed_ones(app):
    a, broker, store = app
    live = msg(12, "Доброе утро")
    catch(a, msg(10, SHORT), live)
    run(a.on_message(live))                                # пришло раньше, чем началась догрузка
    assert len(broker.pos) == 4 and store.get_state("last_msg_id") == "12"


def test_failed_catch_up_keeps_place(app):
    a, broker, store = app
    live = msg(12, "Доброе утро")
    catch(a, msg(10, SHORT), live)
    good, a.client = a.client, None                        # история недоступна
    run(a.on_message(live))
    assert store.get_state("last_msg_id") == "5"
    a.client = good
    run(a.catch_up())
    assert len(broker.pos) == 4
