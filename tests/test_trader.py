"""Проверка логики сделок на фальшивом терминале (без MT5)."""
import itertools

import pytest

from copier.broker import MarketClosed, BrokerError, PendingOrder, Position, Spec
from copier.config import load_config
from copier.parser import parse_signals
from copier.store import Store
from copier.trader import Trader

from test_parser import LONG, SHORT


class FakeBroker:
    def __init__(self, bid, ask):
        self.bid, self.ask = bid, ask
        self.pos: dict[int, Position] = {}
        self.pend: dict[int, PendingOrder] = {}
        self.closed_tp: set[int] = set()
        self.ids = itertools.count(100)
        self.spread = 20
        self.closed = False
        self.lost: set[int] = set()   # ордера, которые MT5 временно «не показывает»
        self.cancel_calls = 0

    def connect(self): pass
    def ensure_connected(self): pass
    def balance(self): return 1000.0
    def today_profit(self): return 0.0
    def tick(self): return self.bid, self.ask

    def spec(self):
        return Spec(digits=2, point=0.01, volume_min=0.01, volume_step=0.01, volume_max=100,
                    contract_size=100, stops_level=0.0, spread_points=self.spread)

    def positions(self): return list(self.pos.values())
    def orders(self): return list(self.pend.values())
    def closed_by_tp(self, ident): return ident in self.closed_tp
    def finished(self, ticket): return ticket not in self.pend and ticket not in self.pos and ticket not in self.lost

    def open_market(self, is_buy, volume, sl, tp, comment, deviation):
        t = next(self.ids)
        self.pos[t] = Position(t, t, is_buy, volume, self.ask if is_buy else self.bid, sl, tp)
        return t

    def place_limit(self, is_buy, price, volume, sl, tp, comment):
        t = next(self.ids)
        self.pend[t] = PendingOrder(t, is_buy, price, sl, tp, volume)
        return t

    def modify_position(self, ticket, sl, tp):
        p = self.pos[ticket]
        p.sl, p.tp = sl, tp

    def modify_order(self, ticket, price, sl, tp):
        o = self.pend[ticket]
        o.price, o.sl, o.tp = price, sl, tp

    def cancel_order(self, ticket):
        self.cancel_calls += 1
        if self.closed:
            raise MarketClosed("рынок закрыт (retcode=10021 No prices)")
        if ticket not in self.pend:
            raise BrokerError("нет ордера")
        del self.pend[ticket]

    def close_position(self, pos, deviation):
        del self.pos[pos.ticket]

    # помощники теста
    def hit_tp(self, ticket):
        del self.pos[ticket]
        self.closed_tp.add(ticket)


@pytest.fixture
def make(tmp_path):
    def _make(bid, ask, **overrides):
        cfg = load_config(tmp_path / "none.yaml")
        cfg["mode"] = "live"
        for section, values in overrides.items():
            cfg[section].update(values)
        broker = FakeBroker(bid, ask)
        store = Store(str(tmp_path / "t.sqlite"))
        return Trader(cfg, broker, store), broker, store
    return _make


def test_market_entry_opens_four_trades_with_own_tp(make):
    trader, broker, store = make(2750.0, 2750.2)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)
    tps = sorted(p.tp for p in broker.pos.values())
    assert tps == [2730, 2737, 2743, 2746]
    assert all(p.sl == 2759 and p.volume == 0.01 for p in broker.pos.values())
    assert "Открыто 4" in trader.outbox[-1]


def test_limit_entry_when_price_not_in_zone(make):
    trader, broker, _ = make(2745.0, 2745.2)  # SHORT ждёт роста в зону 2749-2751
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    assert len(broker.pend) == 4
    assert sorted(o.price for o in broker.pend.values()) == [2749, 2749, 2750, 2750]


def test_max_trades_limit_drops_far_targets(make):
    trader, broker, _ = make(2780.0, 2780.2, trading={"max_trades_per_signal": 2})
    [sig] = parse_signals(LONG)
    trader.open_signal(1, sig, age_sec=1)
    assert sorted(p.tp for p in broker.pos.values()) == [2783.6, 2787]


def test_typo_target_is_dropped_and_typo_sl_rejects(make):
    trader, broker, store = make(2750.0, 2750.2)
    [sig] = parse_signals(SHORT.replace("TP4: 2730", "TP4: 2830"))
    trader.open_signal(1, sig, age_sec=1)
    assert len(broker.pos) == 3
    [bad] = parse_signals(SHORT.replace("SL: 2759", "SL: 2859"))
    trader.open_signal(2, bad, age_sec=1)
    assert "Пропущен" in trader.outbox[-1]


def test_stale_signal_is_skipped(make):
    trader, broker, _ = make(2750.0, 2750.2)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=5 * 3600)
    assert not broker.pos


def test_risk_limit_reduces_trades(make):
    # SL в 9 $: 0.01 лота = 9 $ на сделку; 2% от 1000 $ = 20 $ -> 2 сделки
    trader, broker, _ = make(2750.0, 2750.2, trading={"max_risk_pct": 2})
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)
    assert len(broker.pos) == 2


def test_breakeven_after_tp1(make):
    trader, broker, store = make(2750.0, 2750.2)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)
    tp1 = next(t for t, p in broker.pos.items() if p.tp == 2746)
    broker.bid, broker.ask = 2745.9, 2746.1
    broker.hit_tp(tp1)
    trader.monitor()
    assert all(p.sl == pytest.approx(2750.0 - 0.2) for p in broker.pos.values())
    assert any("безубыток" in m for m in trader.outbox)
    # повторно не переносит
    n = len(trader.outbox)
    trader.monitor()
    assert len(trader.outbox) == n


def test_channel_commands(make):
    trader, broker, store = make(2745.0, 2745.2)
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    sid = store.active_signals()[0]["id"]
    assert "снято лимиток: 4" == trader.apply(sid, {"kind": "cancel"})
    trader.monitor()
    assert store.signal(sid)["status"] == "done"


def test_set_tps_and_close(make):
    trader, broker, store = make(2750.0, 2750.2)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)
    sid = store.active_signals()[0]["id"]
    trader.apply(sid, {"kind": "set_tps", "tps": {"1": 2745.0}})
    assert sorted(p.tp for p in broker.pos.values())[-1] == 2745.0
    trader.apply(sid, {"kind": "close"})
    assert not broker.pos


def test_old_signal_past_tp1_skipped_fresh_placed(make):
    # SHORT, цена уже ниже TP1: свежий -> лимитка, старше часа -> пропуск
    trader, broker, _ = make(2740.0, 2740.2)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=2 * 3600)
    assert not broker.pos and not broker.pend
    trader.open_signal(2, sig, age_sec=5)
    assert broker.pend and not broker.pos


def test_split_entries_long_five_targets(make):
    # LONG 2779-2781.6, цена выше зоны: TP1-2 на 2781.6, TP3-4 на 2780.3, TP5 на 2779
    trader, broker, _ = make(2790.0, 2790.2, trading={"max_trades_per_signal": 5})
    [sig] = parse_signals(LONG.replace("SL: 2775", "→ TP5: 2815\nSL: 2775"))
    trader.open_signal(1, sig, age_sec=1)
    got = sorted((o.tp, o.price) for o in broker.pend.values())
    assert got == [(2783.6, 2781.6), (2787, 2781.6), (2795, 2780.3), (2805, 2780.3), (2815, 2779)]


def test_split_entries_price_in_zone(make):
    # SHORT 2749-2751, bid 2749.5: TP1-2 по рынку, TP3-4 лимитки на середине 2750
    trader, broker, _ = make(2749.5, 2749.7)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)
    assert len(broker.pos) == 2
    assert sorted(o.price for o in broker.pend.values()) == [2750, 2750]


def test_no_split_all_on_edge(make):
    trader, broker, _ = make(2745.0, 2745.2, entry={"split_entries": False})
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    assert {o.price for o in broker.pend.values()} == {2749}


def test_market_closed_no_spam(make):
    trader, broker, store = make(2745.0, 2745.2)
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    store.db.execute("UPDATE trades SET created_at = created_at - 5 * 3600")
    trader.outbox.clear()
    broker.closed = True
    for _ in range(5):
        trader.monitor()
    assert broker.cancel_calls == 1          # после отказа ждём минуту
    assert len(trader.outbox) == 1 and "рынок закрыт" in trader.outbox[0]
    assert len(broker.pend) == 4
    broker.closed = False
    trader._closed_until = 0
    trader.monitor()
    assert not broker.pend
    assert any("открылась" in m for m in trader.outbox)
    assert sum("снята" in m for m in trader.outbox) == 4


def test_signal_not_done_while_orders_unconfirmed(make):
    # MT5 на миг вернул пустой список ордеров (сбой связи): сигнал не должен завершиться
    trader, broker, store = make(2745.0, 2745.2)
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    hidden = dict(broker.pend)
    broker.lost = set(hidden)
    broker.pend.clear()
    trader.monitor()
    assert len(store.active_signals()) == 1
    broker.pend.update(hidden)
    broker.lost.clear()


def test_reconcile_after_restart_and_close_everything(make):
    trader, broker, store = make(2745.0, 2745.2)
    [sig] = parse_signals(SHORT.replace("TP1: 2746", "TP1: 2744.5"))
    trader.open_signal(1, sig, age_sec=1)
    # программа по ошибке пометила сигнал завершённым, а лимитки в MT5 остались
    store.set_signal(store.active_signals()[0]["id"], status="done")
    # и ещё один ордер с magic программы, которого нет в базе
    broker.place_limit(False, 2760, 0.01, 2770, 2740, "manual")
    trader.outbox.clear()
    trader.reconcile()
    assert len(store.active_signals()) == 1
    assert "Без сигнала в базе: 1" in trader.outbox[-1]
    assert trader.close_everything() == 5
    assert not broker.pend


def test_manual_limits_evenly_spread(make):
    from copier.models import Signal
    trader, broker, store = make(2745.0, 2745.2)
    sig = Signal("SELL", 2749.0, 2752.0, 2758.0, [2746.0, 2743.0, 2737.0, 2730.0])
    assert trader.open_manual(sig, market=False) == ""
    assert sorted(o.price for o in broker.pend.values()) == [2749, 2750, 2751, 2752]
    assert len(store.active_signals()) == 1


def test_manual_market_without_entry(make):
    from copier.models import Signal
    trader, broker, _ = make(2745.0, 2745.2)
    sig = Signal("BUY", 0.0, 0.0, 2740.0, [2750.0, 2755.0, 2760.0, 2765.0])
    assert trader.open_manual(sig, market=True) == ""
    assert len(broker.pos) == 4 and not broker.pend


def test_manual_limit_part_reached_goes_market(make):
    from copier.models import Signal
    # SHORT 2744-2747, bid 2745: уровни 2744 и 2745 уже достигнуты -> по рынку
    trader, broker, _ = make(2745.0, 2745.2)
    sig = Signal("SELL", 2744.0, 2747.0, 2752.0, [2740.0, 2737.0, 2733.0, 2730.0])
    trader.open_manual(sig, market=False)
    assert len(broker.pos) == 2
    assert sorted(o.price for o in broker.pend.values()) == [2746, 2747]


def test_manual_wrong_sl(make):
    from copier.models import Signal
    trader, broker, _ = make(2745.0, 2745.2)
    sig = Signal("BUY", 2744.0, 2744.0, 2750.0, [2760.0])
    assert "SL" in trader.open_manual(sig, market=False)
    assert not broker.pend and not broker.pos


def test_breakeven_everything(make):
    trader, broker, _ = make(2749.5, 2749.7)
    [sig] = parse_signals(SHORT)
    trader.open_signal(1, sig, age_sec=1)      # 2 по рынку по 2749.5
    broker.bid, broker.ask = 2745.0, 2745.2
    text = trader.breakeven_everything()
    assert all(p.sl == 2749.3 for p in broker.pos.values())
    assert "переведено позиций: 2" in text
    assert "уже были" in trader.breakeven_everything()
