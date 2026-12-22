from types import SimpleNamespace

from copier.models import Signal
from copier.planner import plan_entry

CFG = SimpleNamespace(chase_tolerance=1.0, outside_zone="limit")
LONG = Signal("BUY", 2643.0, 2646.0, 2638.0, [2649.0, 2652.0, 2655.0, 2660.0])


def test_price_past_tp1_places_limit():
    # цена 2654.73 выше TP1, вход ещё не достигнут -> лимитка на 2646
    p = plan_entry(LONG, LONG.tps, 2654.6, 2654.73, CFG)
    assert p.kind == "limit" and p.price == 2646.0
    assert "TP1" in p.reason


def test_price_past_tp1_skips_when_limits_off():
    cfg = SimpleNamespace(chase_tolerance=1.0, outside_zone="skip")
    assert plan_entry(LONG, LONG.tps, 2654.6, 2654.73, cfg).kind == "skip"


def test_short_past_tp1_places_limit():
    s = Signal("SELL", 2658.0, 2660.0, 2663.6, [2655.0, 2652.0])
    p = plan_entry(s, s.tps, 2650.0, 2650.2, CFG)
    assert p.kind == "limit" and p.price == 2658.0


def test_past_sl_still_skipped():
    assert plan_entry(LONG, LONG.tps, 2637.0, 2637.2, CFG).kind == "skip"


def test_old_signal_past_tp1_skipped():
    assert plan_entry(LONG, LONG.tps, 2654.6, 2654.73, CFG, fresh=False).kind == "skip"


def test_old_signal_not_past_tp1_limit():
    assert plan_entry(LONG, LONG.tps, 2647.8, 2648.0, CFG, fresh=False).kind == "limit"


def test_price_too_far_skipped():
    cfg = SimpleNamespace(chase_tolerance=1.0, outside_zone="limit", max_away_sl_multiple=3)
    # стоп 8 $ от 2646, ушла на 25 $ > 24 $
    assert plan_entry(LONG, LONG.tps, 2670.8, 2671.0, cfg).kind == "skip"
    assert plan_entry(LONG, LONG.tps, 2669.8, 2669.9, cfg).kind == "limit"


def test_manual_totals_short():
    from copier.planner import manual_totals, spread_levels
    lv = spread_levels(False, 2749, 2752, 4)
    assert lv == [2749, 2750, 2751, 2752]
    t = manual_totals(False, lv, [2746, 2743, 2737, 2730], 2758, 0.01)
    # прибыль: 3+7+14+22 = 46 $ цены = 4600 п., 46 $ при 0.01 лота; риск: 9+8+7+6 = 30
    assert round(t.profit_points) == 4600 and round(t.profit_usd, 2) == 46.0
    assert round(t.risk_points) == 3000 and round(t.risk_usd, 2) == 30.0
