"""Галочка «на TP1 стоп за самую дальнюю лимитку, на TP2 безубыток и снятие лимиток»."""
import pytest

from copier.broker import BrokerError
from copier.parser import parse_signals
from copier.store import Store
from copier.trader import Trader

from test_app import app, msg, run  # noqa: F401
from test_parser import LONG, SHORT
from test_trader import make  # noqa: F401

ON = {"management": {"far_stop_after_tp1": True}}


def ticket(broker, tp):
    return next(t for t, p in broker.pos.items() if p.tp == tp)


def price(broker, bid):
    broker.bid, broker.ask = bid, round(bid + 0.2, 2)


def short(make, **kw):
    """SHORT 2749-2751: TP1-2 по рынку 2749.5, TP3-4 лимитки 2750; TP1 взят."""
    trader, broker, store = make(2749.5, 2749.7, **{**ON, **kw})
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    price(broker, 2745.7)
    broker.hit_tp(ticket(broker, 2746))
    trader.monitor()
    return trader, broker, store


def test_tp1_moves_stops_behind_far_limit_and_keeps_limits(make):
    trader, broker, store = short(make)
    assert [p.sl for p in broker.pos.values()] == [2751]          # лимитка 2750 + 1 $
    assert [(o.price, o.sl) for o in broker.pend.values()] == [(2750, 2751), (2750, 2751)]
    assert not store.active_signals()[0]["be_done"]


def test_long_is_mirrored(make):
    trader, broker, _ = make(2781.3, 2781.5, **ON)                # LONG 2779-2781.6, лимитки 2780.3
    trader.open_signal(1, parse_signals(LONG)[0], 1)
    price(broker, 2783.7)
    broker.hit_tp(ticket(broker, 2783.6))
    trader.monitor()
    assert {o.price for o in broker.pend.values()} == {2780.3}
    assert {x.sl for x in [*broker.pos.values(), *broker.pend.values()]} == {2779.3}


def test_tp2_breakeven_and_only_own_limits_cancelled(make):
    trader, broker, store = short(make)
    foreign = broker.place_limit(False, 2770, 0.01, 2780, 2760, "чужая")
    opposite = broker.place_limit(True, 2730, 0.01, 2720, 2740, "противоположная")
    filled = next(iter(broker.pend))                              # одна лимитка исполнилась на откате
    o = broker.pend.pop(filled)
    from copier.broker import Position
    broker.pos[filled] = Position(filled, filled, False, 0.01, o.price, o.sl, o.tp)
    price(broker, 2742.7)
    broker.hit_tp(ticket(broker, 2743))
    trader.monitor()
    assert set(broker.pend) == {foreign, opposite}
    assert broker.pos[filled].sl == pytest.approx(2749.8)
    assert store.active_signals()[0]["be_done"]


def test_stop_is_never_widened(make):
    trader, broker, _ = short(make, management={"far_stop_after_tp1": True, "far_stop_offset": 50})
    assert all(p.sl == 2759 for p in broker.pos.values())


def test_off_by_default_keeps_old_rule(make):
    trader, broker, _ = make(2749.5, 2749.7)
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    price(broker, 2745.7)
    broker.hit_tp(ticket(broker, 2746))
    trader.monitor()
    assert not broker.pend and all(p.sl == pytest.approx(2749.3) for p in broker.pos.values())


def test_switch_off_after_tp1_finishes_by_started_rule(make):
    trader, broker, _ = short(make)
    trader.cfg.management["far_stop_after_tp1"] = False
    trader.monitor()
    assert len(broker.pend) == 2 and [p.sl for p in broker.pos.values()] == [2751]
    price(broker, 2742.7)
    broker.hit_tp(ticket(broker, 2743))
    trader.monitor()
    assert not broker.pend


def test_switch_on_after_tp1_does_not_undo_breakeven(make):
    trader, broker, _ = make(2750.0, 2750.2)
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    price(broker, 2745.7)
    broker.hit_tp(ticket(broker, 2746))
    trader.monitor()
    trader.cfg.management["far_stop_after_tp1"] = True
    trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


def test_refused_move_is_retried_without_spam(make):
    trader, broker, _ = make(2749.5, 2749.7, **ON)
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    price(broker, 2745.7)
    broker.hit_tp(ticket(broker, 2746))
    real = broker.modify_order

    def refuse(*a):
        raise BrokerError("requote")
    broker.modify_order = refuse
    trader.monitor()
    trader.monitor()
    assert sum("requote" in m for m in trader.outbox) == 1
    broker.modify_order = real
    trader.monitor()
    assert all(o.sl == 2751 for o in broker.pend.values())


def test_restart_between_tp1_and_tp2(make, tmp_path):
    trader, broker, store = short(make)
    again = Trader(trader.cfg, broker, Store(str(tmp_path / "t.sqlite")))
    again.reconcile()
    price(broker, 2742.7)
    broker.hit_tp(ticket(broker, 2743))
    again.monitor()
    assert not broker.pend
    assert again.store.signal(1)["be_done"]


def test_both_targets_between_checks_go_straight_to_breakeven(make):
    trader, broker, _ = make(2750.0, 2750.2, **ON)
    trader.open_signal(1, parse_signals(SHORT)[0], 1)
    price(broker, 2742.7)
    broker.hit_tp(ticket(broker, 2746))
    broker.hit_tp(ticket(broker, 2743))
    trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


def test_channel_breakeven_is_held_until_tp2(app):
    a, broker, _ = app
    a.cfg.management["far_stop_after_tp1"] = True
    run(a.on_message(msg(10, SHORT)))
    price(broker, 2745.7)
    broker.hit_tp(ticket(broker, 2746))
    a.trader.monitor()
    run(a.on_message(msg(11, "TP1✅ Стоп в б/у", 10)))
    a.trader.monitor()
    assert all(p.sl == 2751 for p in broker.pos.values())         # вход по рынку 2750 + 1 $
    price(broker, 2742.7)
    broker.hit_tp(ticket(broker, 2743))
    a.trader.monitor()
    assert all(p.sl == pytest.approx(2749.8) for p in broker.pos.values())


def test_single_target_signal_follows_channel_breakeven(app):
    a, broker, _ = app
    a.cfg.management["far_stop_after_tp1"] = True
    a.cfg.trading["max_trades_per_signal"] = 1
    run(a.on_message(msg(10, SHORT)))
    price(broker, 2747.0)
    run(a.on_message(msg(11, "Стоп в б/у", 10)))
    assert [p.sl for p in broker.pos.values()] == [pytest.approx(2749.8)]
