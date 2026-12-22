"""Чистая логика без MT5: проверки сигнала, выбор типа входа, число сделок."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .models import Signal


@dataclass
class Check:
    ok: bool
    reason: str = ""
    tps: list[float] | None = None     # цели, прошедшие проверку
    dropped: list[str] | None = None   # какие цели отброшены и почему
    nums: list[int] | None = None      # номера прошедших целей из сообщения (TP2 остаётся TP2)


def check_signal(sig: Signal, checks) -> Check:
    """Отсеивает опечатки: SL не с той стороны или слишком далеко, слишком широкая зона,
    цели не с той стороны или слишком далеко (эти цели отбрасываются по одной)."""
    mid = sig.entry_mid
    if sig.entry_high - sig.entry_low > checks.max_entry_width:
        return Check(False, f"зона входа шире {checks.max_entry_width} $: {sig.entry_low}-{sig.entry_high}")
    if sig.is_buy and sig.sl >= sig.entry_low:
        return Check(False, f"SL {sig.sl} не ниже входа для LONG")
    if not sig.is_buy and sig.sl <= sig.entry_high:
        return Check(False, f"SL {sig.sl} не выше входа для SHORT")
    if abs(sig.sl - mid) > checks.max_sl_distance:
        return Check(False, f"SL {sig.sl} дальше {checks.max_sl_distance} $ от входа")

    good, nums, dropped = [], [], []
    for idx, tp in enumerate(sig.tps):
        i = sig.tp_num(idx)
        right_side = tp > sig.entry_high if sig.is_buy else tp < sig.entry_low
        if not right_side:
            dropped.append(f"TP{i} {tp}: не с той стороны от входа")
        elif abs(tp - mid) > checks.max_tp_distance:
            dropped.append(f"TP{i} {tp}: дальше {checks.max_tp_distance} $ от входа")
        else:
            good.append(tp)
            nums.append(i)
    if not good:
        return Check(False, "нет ни одной правдоподобной цели", [], dropped)
    dropped += [f"«{line}»: не удалось разобрать" for line in sig.lost_tps]
    return Check(True, "", good, dropped, nums)


@dataclass
class EntryPlan:
    kind: str                 # market | limit | skip
    price: float = 0.0
    reason: str = ""


def plan_entry(sig: Signal, tps: list[float], bid: float, ask: float, entry_cfg,
               fresh: bool = True) -> EntryPlan:
    """Рынок, лимитки на границе зоны или пропуск.

    Свежий сигнал (fresh) не пропускается из-за того, что цена уже за TP1: сигналы дают
    заранее, ставим лимитку. Старый сигнал, у которого цена уже за TP1, пропускается.
    Пропуск и для свежего: цена за SL или ушла от зоны дальше max_away_sl_multiple × стоп.

    «Сторона целей» для LONG — выше зоны, для SHORT — ниже зоны.
    """
    price = ask if sig.is_buy else bid
    tp1 = tps[0]
    # цена за SL — сигнал неактуален
    if (sig.is_buy and price <= sig.sl) or (not sig.is_buy and price >= sig.sl):
        return EntryPlan("skip", reason=f"цена {price} уже за SL {sig.sl}")

    if sig.entry_low <= price <= sig.entry_high:
        return EntryPlan("market", price)

    toward_tp = price > sig.entry_high if sig.is_buy else price < sig.entry_low
    if not toward_tp:
        # цена со стороны стопа, но стоп не задет: вход по рынку по лучшей цене
        return EntryPlan("market", price)

    gap = price - sig.entry_high if sig.is_buy else sig.entry_low - price
    past_tp1 = price >= tp1 if sig.is_buy else price <= tp1
    if past_tp1 and not fresh:
        return EntryPlan("skip", reason=f"сигнал не свежий, а цена {price} уже за TP1 {tp1}")
    k = getattr(entry_cfg, "max_away_sl_multiple", 0) or 0
    sl_dist = abs(sig.near_edge - sig.sl)
    if k and gap > k * sl_dist:
        return EntryPlan("skip", reason=f"цена {price} ушла от зоны на {gap:.2f} $, это больше {k:g} × стоп ({sl_dist:.2f} $)")
    if gap <= entry_cfg.chase_tolerance and not past_tp1:
        return EntryPlan("market", price)
    if entry_cfg.outside_zone == "limit":
        # даже если цена уже за TP1, ставим лимитку: сигнал может отработать на откате
        note = f", уже за TP1 {tp1}" if past_tp1 else ""
        return EntryPlan("limit", sig.near_edge, reason=f"цена {price} вне зоны на {gap:.2f} ${note}")
    return EntryPlan("skip", reason=f"цена {price} ушла из зоны на {gap:.2f} $")


def entry_levels(sig: Signal, n: int, split: bool) -> list[float]:
    """Цена входа для каждой сделки TP1..TPn.

    split: TP1-TP2 на ближней границе зоны (SHORT — нижняя, LONG — верхняя),
    TP3-TP4 в середине, TP5 и дальше — на дальней границе. Иначе все на ближней границе.
    """
    near = sig.near_edge
    far = sig.entry_low if near == sig.entry_high else sig.entry_high
    if not split:
        return [near] * n
    return [near if k <= 2 else sig.entry_mid if k <= 4 else far for k in range(1, n + 1)]


def spread_levels(is_buy: bool, low: float, high: float, n: int, digits: int = 2) -> list[float]:
    """Равномерно по диапазону: от границы, ближней к целям (LONG — верхней, SHORT — нижней),
    до дальней."""
    near, far = (high, low) if is_buy else (low, high)
    if n <= 1:
        return [near] * n
    return [round(near + (far - near) * i / (n - 1), digits) for i in range(n)]


@dataclass
class Totals:
    trades: int
    profit_points: float   # сумма по всем TP, пунктов
    profit_usd: float
    risk_points: float     # сумма по всем сделкам до SL, пунктов
    risk_usd: float


def manual_totals(is_buy: bool, levels: list[float], tps: list[float], sl: float,
                  lot: float, contract_size: float = 100.0, point: float = 0.01) -> Totals:
    """Итог по сделкам: k-я сделка входит по levels[k], выходит по tps[k] или по sl."""
    sign = 1 if is_buy else -1
    profit = sum(sign * (tp - e) for e, tp in zip(levels, tps))
    risk = sum(abs(e - sl) for e in levels[: len(tps)])
    k = lot * contract_size
    return Totals(min(len(levels), len(tps)), profit / point, profit * k, risk / point, risk * k)


def trades_within_risk(n: int, lot: float, contract_size: float, entry: float, sl: float,
                       balance: float, max_risk_pct: float) -> int:
    """Уменьшает число сделок, пока убыток по стопу не уложится в max_risk_pct баланса."""
    per_trade = lot * contract_size * abs(entry - sl)
    limit = balance * max_risk_pct / 100
    while n > 0 and n * per_trade > limit:
        n -= 1
    return n


def breakeven_price(is_buy: bool, open_price: float, offset: float) -> float:
    return open_price + offset if is_buy else open_price - offset


def better_sl(is_buy: bool, new_sl: float, old_sl: Optional[float]) -> bool:
    """Новый стоп ближе к прибыли, чем старый (стоп только подтягиваем)."""
    if not old_sl:
        return True
    return new_sl > old_sl if is_buy else new_sl < old_sl
