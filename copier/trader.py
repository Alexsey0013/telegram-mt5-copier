"""Открытие и сопровождение сделок по сигналам.

Класс синхронный: приложение вызывает его методы в одном рабочем потоке.
Сообщения для владельца складываются в self.outbox и отправляются приложением.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import time
from dataclasses import asdict, replace
from typing import Optional

from .broker import BrokerError, MarketClosed, Position
from .models import Signal
from .planner import (better_sl, breakeven_price, check_signal, entry_levels, plan_entry, spread_levels,
                      trades_within_risk)
from .store import Store

log = logging.getLogger(__name__)


def _round_volume(volume: float, spec) -> float:
    steps = math.floor(volume / spec.volume_step + 1e-9)
    v = round(steps * spec.volume_step, 8)
    return min(max(v, spec.volume_min), spec.volume_max)


def _fmt(sig: Signal) -> str:
    side = "LONG" if sig.is_buy else "SHORT"
    entry = f"{sig.entry_low}" if sig.entry_low == sig.entry_high else f"{sig.entry_low}-{sig.entry_high}"
    return f"{side} вход {entry}, SL {sig.sl}, цели {', '.join(map(str, sig.tps))}"


class Trader:
    def __init__(self, cfg, broker, store: Store):
        self.cfg = cfg
        self.broker = broker
        self.store = store
        self.outbox: list[str] = []
        self._weekend_closed_on: Optional[dt.date] = None
        self._closed_until = 0.0        # рынок закрыт: до этого времени ничего не отправляем
        self._closed_said = False
        self._retry_at: dict[int, float] = {}   # тикет -> когда повторить неудачное снятие
        self.paused = False                     # пауза: отложенные сигналы не открываются
        self._waiting_at = 0.0                  # когда снова пробовать сигналы, ждущие открытия рынка
        self._be_errors: set[int] = set()       # сигналы, об ошибке безубытка которых уже сказано

    # --- рынок закрыт ---------------------------------------------------
    def market_closed(self) -> bool:
        return time.time() < self._closed_until

    def _on_closed(self, exc: Exception) -> None:
        self._closed_until = time.time() + 60
        if not self._closed_said:
            self._closed_said = True
            self.say(f"🌙 {exc}. Действия отложены, повторю, когда торговля откроется", kind="closed")

    def _on_open(self) -> None:
        if self._closed_said:
            self._closed_said = False
            self.say("☀️ Торговля открылась, продолжаю сопровождение", kind="open")

    def say(self, text: str, msg_id: Optional[int] = None, kind: str = "info") -> None:
        log.info(text)
        self.store.event(kind, text, msg_id)
        self.outbox.append(text)

    # --- новый сигнал ---------------------------------------------------
    def open_signal(self, msg_id: int, sig: Signal, age_sec: float, confirmed: bool = False,
                    retry: bool = False) -> str:
        """Открывает сделки по сигналу. Если сигнал сомнительный, ничего не открывает и
        возвращает вопрос для владельца (confirmed=True — владелец уже согласился).
        retry — повторная попытка сигнала, который ждал открытия рынка или был исправлен."""
        if self.store.has_signal(msg_id, sig.block) and not (confirmed or retry):
            return ""
        t = self.cfg.trading
        head = f"Сигнал #{msg_id}: {_fmt(sig)}"

        def reject(reason: str) -> str:
            self.store.add_signal(msg_id, sig, "rejected", reason)
            self.say(f"⛔ {head}\nПропущен: {reason}", msg_id, "rejected")
            return ""

        max_old = self.cfg.entry.limit_ttl_hours * 3600
        if age_sec > max_old:
            return reject(f"сигналу {age_sec / 3600:.1f} ч, это больше {self.cfg.entry.limit_ttl_hours} ч")
        fresh = age_sec <= t.fresh_signal_minutes * 60
        check = check_signal(sig, self.cfg.checks)
        if not check.ok:
            return reject(check.reason)
        if self._after_weekend_close():
            return reject(f"пятница, после {self.cfg.management.weekend_close_time} новые сделки не открываются")
        if self.cfg.mode == "live" and len(self.store.active_signals()) >= t.max_active_signals:
            return reject(f"уже открыто сигналов: {t.max_active_signals} (лимит)")

        self.broker.ensure_connected()
        balance = self.broker.balance()
        if self.broker.today_profit() < -balance * t.daily_loss_limit_pct / 100:
            return reject(f"дневной убыток больше {t.daily_loss_limit_pct}% баланса")

        spec = self._wait_spread()
        if spec is None:
            return reject(f"спред дольше 60 с больше {self.cfg.entry.max_spread_points} пунктов")

        bid, ask = self.broker.tick()
        plan = plan_entry(sig, check.tps, bid, ask, self.cfg.entry, fresh)
        if plan.kind == "skip":
            return reject(plan.reason)

        doubt = "" if confirmed else self._doubt(sig)
        if doubt:
            self.store.add_signal(msg_id, sig, "asked", doubt)
            return doubt

        tps = check.tps[: t.max_trades_per_signal]
        lot = _round_volume(t.lot_per_trade, spec)
        levels = entry_levels(sig, len(tps), self.cfg.entry.split_entries)
        if plan.kind == "market":
            levels = [plan.price if lv == sig.near_edge else lv for lv in levels]
        worst = max(levels, key=lambda lv: abs(lv - sig.sl))
        n = trades_within_risk(len(tps), lot, spec.contract_size, worst, sig.sl, balance, t.max_risk_pct)
        if n == 0:
            return reject(f"даже одна сделка {lot} лота рискует больше {t.max_risk_pct}% баланса")
        tps = tps[:n]
        now_price = bid if not sig.is_buy else ask

        # по рынку, если цена уже на уровне сделки или лучше; иначе лимитка на уровне
        signal_id, opened, errors = self._place(
            msg_id, sig, tps, levels, lot, spec, now_price,
            lambda level, reached: plan.kind == "market" and (reached or level == plan.price), check.nums)

        if not opened and self._place_closed:
            self.store.set_signal(signal_id, status="waiting", reason="рынок закрыт")
            self.store.set_state(f"posted:{signal_id}", time.time() - age_sec)
            self._waiting_at = time.time() + 60
            if not retry:
                self.say(f"🌙 {head}\nРынок закрыт. Открою, когда начнётся торговля, если сигналу "
                         f"будет не больше {self.cfg.entry.limit_ttl_hours} ч", msg_id, "waiting")
            return ""
        if not opened:
            self.say(f"⛔ {head}\nНи одна сделка не открылась: {'; '.join(errors)}", msg_id, "error")
            return ""

        lines = [f"✅ {head}", f"Открыто {len(opened)} × {lot} лота:"] + opened
        if self.cfg.mode == "dry":
            lines.append("(режим dry: ордера не отправлялись)")
        if check.dropped:
            lines.append("Отброшены цели: " + "; ".join(check.dropped))
        if len(check.tps) > n:
            lines.append(f"Дальние цели не открывались (лимит {t.max_trades_per_signal} сделки или риск)")
        if errors:
            lines.append("Ошибки: " + "; ".join(errors))
        self.say("\n".join(lines), msg_id, "opened")
        return ""

    def _doubt(self, sig: Signal) -> str:
        """Почему перед открытием стоит спросить владельца; пустая строка — вопросов нет."""
        if sig.doubt:
            return sig.doubt
        limit = self.cfg.checks.ask_sl_distance
        if limit and abs(sig.sl - sig.entry_mid) > limit:
            return f"SL {sig.sl} в {abs(sig.sl - sig.entry_mid):g} $ от входа, это необычно далеко"
        for row in self.store.active_signals() + self.store.signals_with("waiting"):
            old = Store.to_signal(row)
            if (old.direction, old.entry_low, old.entry_high, old.sl) == (sig.direction, sig.entry_low, sig.entry_high, sig.sl):
                return f"такой же сигнал #{row['msg_id']} уже открыт"
        return ""

    def _after_weekend_close(self) -> bool:
        m = self.cfg.management
        now = dt.datetime.now()
        hh, mm = map(int, str(m.weekend_close_time).split(":"))
        return bool(m.close_before_weekend) and now.weekday() == 4 and now.time() >= dt.time(hh, mm)

    def _open_waiting(self) -> None:
        """Сигналы, пришедшие при закрытом рынке: раз в минуту пробуем снова."""
        if self.paused or time.time() < self._waiting_at:
            return
        rows = self.store.signals_with("waiting")
        if not rows:
            return
        self._waiting_at = time.time() + 60
        ttl = self.cfg.entry.limit_ttl_hours * 3600
        for row in rows:
            age = time.time() - float(self.store.get_state(f"posted:{row['id']}", str(row["created_at"])))
            # сразу после открытия спред бывает широким: ждём следующей попытки, а не отказываемся
            if age <= ttl and self.broker.spec().spread_points > self.cfg.entry.max_spread_points:
                continue
            self.open_signal(row["msg_id"], Store.to_signal(row), age, confirmed=True, retry=True)
            if self.store.signal(row["id"])["status"] != "waiting":
                self.store.del_state(f"posted:{row['id']}")

    def drop_waiting(self, signal_id: int, reason: str) -> None:
        self.store.set_signal(signal_id, status="rejected", reason=reason)
        self.store.del_state(f"posted:{signal_id}")

    def _place(self, msg_id: int, sig: Signal, tps: list[float], levels: list[float], lot: float,
               spec, now_price: float, use_market, nums=None) -> tuple[int, list[str], list[str]]:
        """Создаёт сигнал в базе и выставляет сделки: i-я сделка входит по levels[i].
        nums — номера целей из сообщения (если TP1 отброшена, первой будет TP2).
        use_market(level, reached) решает, открыть сделку по рынку или лимиткой."""
        self._place_closed = False
        signal_id = self.store.add_signal(msg_id, sig, "active")
        opened, errors = [], []
        for i, tp in enumerate(tps):
            k, level = nums[i] if nums else i + 1, levels[i]
            reached = now_price <= level if sig.is_buy else now_price >= level
            kind = "market" if use_market(level, reached) else "limit"
            if kind == "market" and abs(tp - now_price) <= spec.stops_level:
                errors.append(f"TP{k} {tp} ближе минимальной дистанции брокера")
                continue
            comment = f"tg{msg_id}.{sig.block}.{k}"
            try:
                if kind == "market":
                    ticket = self.broker.open_market(sig.is_buy, lot, sig.sl, tp, comment, self.cfg.entry.deviation_points)
                else:
                    ticket = self.broker.place_limit(sig.is_buy, level, lot, sig.sl, tp, comment)
            except MarketClosed as exc:
                errors.append(str(exc))
                self._place_closed = True
                break
            except BrokerError as exc:
                errors.append(f"TP{k}: {exc}")
                continue
            self.store.add_trade(signal_id, k, tp, ticket, kind, lot)
            opened.append(f"TP{k} {tp} — " + ("по рынку" if kind == "market" else f"лимитка {level:g}"))
        if not opened:
            self.store.set_signal(signal_id, status="rejected", reason="; ".join(errors))
        return signal_id, opened, errors

    # --- ручной вход из окна программы ---------------------------------
    def open_manual(self, sig: Signal, market: bool) -> str:
        """Вход по кнопке LONG/SHORT. market: все сделки сразу по рынку.
        Иначе лимитки равномерно по диапазону (от ближней к целям границы к дальней);
        если цена уже на уровне сделки или лучше, эта сделка открывается по рынку."""
        t = self.cfg.trading
        msg_id = -int(time.time() * 10)          # ручные входы: отрицательные номера
        head = f"Ручной вход: {_fmt(sig)}"
        sig.note = "ручной вход"

        def fail(reason: str) -> str:
            self.say(f"⛔ {head}\nНе открыт: {reason}", msg_id, "rejected")
            return reason

        self.broker.ensure_connected()
        spec = self.broker.spec()
        bid, ask = self.broker.tick()
        now_price = ask if sig.is_buy else bid
        if not sig.entry_low:                     # вход не указан: текущая цена
            if not market:
                return fail("для лимиток укажите цену или диапазон входа")
            sig.entry_low = sig.entry_high = now_price
            head = f"Ручной вход: {_fmt(sig)}"
        if sig.is_buy and sig.sl >= sig.entry_low or not sig.is_buy and sig.sl <= sig.entry_high:
            return fail("SL должен быть " + ("ниже входа для LONG" if sig.is_buy else "выше входа для SHORT"))
        if (sig.is_buy and now_price <= sig.sl) or (not sig.is_buy and now_price >= sig.sl):
            return fail(f"цена {now_price} уже за SL {sig.sl}")
        ref = now_price if market else sig.near_edge
        tps = [tp for tp in sig.tps if (tp > ref if sig.is_buy else tp < ref)]
        if not tps:
            return fail("все цели уже позади цены входа")
        tps = tps[: t.max_trades_per_signal]
        n = len(tps)
        if market:
            levels = [now_price] * n
        else:
            levels = spread_levels(sig.is_buy, sig.entry_low, sig.entry_high, n, spec.digits)
        lot = _round_volume(t.lot_per_trade, spec)
        worst = max(levels, key=lambda lv: abs(lv - sig.sl))
        n_risk = trades_within_risk(n, lot, spec.contract_size, worst, sig.sl, self.broker.balance(), t.max_risk_pct)
        if n_risk == 0:
            return fail(f"даже одна сделка {lot} лота рискует больше {t.max_risk_pct}% баланса")
        tps = tps[:n_risk]
        _, opened, errors = self._place(msg_id, sig, tps, levels, lot, spec, now_price,
                                        lambda level, reached: market or reached)
        if not opened:
            return fail("; ".join(errors))
        lines = [f"✅ {head}", f"Открыто {len(opened)} × {lot} лота:"] + opened
        if self.cfg.mode == "dry":
            lines.append("(режим dry: ордера не отправлялись)")
        if n_risk < n:
            lines.append(f"Сделок меньше из-за лимита риска {t.max_risk_pct}%")
        if errors:
            lines.append("Ошибки: " + "; ".join(errors))
        self.say("\n".join(lines), msg_id, "opened")
        return ""

    def _wait_spread(self):
        deadline = time.time() + 60
        while True:
            spec = self.broker.spec()
            if spec.spread_points <= self.cfg.entry.max_spread_points:
                return spec
            if time.time() > deadline:
                return None
            time.sleep(2)

    # --- состояние сделок сигнала --------------------------------------
    def _state(self, signal_id: int):
        positions = {p.identifier: p for p in self.broker.positions()}
        pending = {o.ticket: o for o in self.broker.orders()}
        rows = self.store.trades(signal_id)
        return rows, positions, pending

    # --- сопровождение (вызывается каждую секунду) ----------------------
    def monitor(self) -> None:
        if self.cfg.mode == "dry":
            # в режиме dry сделок нет: сигнал считается завершённым через 12 часов
            for row in self.store.active_signals():
                if time.time() - row["created_at"] > 12 * 3600:
                    self.store.set_signal(row["id"], status="done")
            return
        if self.market_closed():
            return
        try:
            self._monitor()
        except MarketClosed as exc:
            self._on_closed(exc)
            return
        self._on_open()

    def _monitor(self) -> None:
        self.broker.ensure_connected()
        m = self.cfg.management
        for row in self.store.active_signals():
            sid, msg_id = row["id"], row["msg_id"]
            sig = Store.to_signal(row)
            trades, positions, pending = self._state(sid)

            if not row["be_done"]:
                self._after_targets(sid, msg_id, sig, trades, positions, pending)
            moved, _, _ = self._secure(sid)
            if moved:
                self.say(f"🛡 Сигнал #{msg_id}: SL ещё {moved} сделок перенесён в безубыток", msg_id, "be")

            # просроченные лимитки
            ttl = self.cfg.entry.limit_ttl_hours * 3600
            for t in trades:
                if t["ticket"] in pending and time.time() - t["created_at"] > ttl:
                    if not self._cancel(t["ticket"]):
                        continue
                    self.say(f"⌛ Сигнал #{msg_id}: лимитка TP{t['k']} не исполнилась за {self.cfg.entry.limit_ttl_hours} ч, снята", msg_id, "expired")

            trades, positions, pending = self._state(sid)
            gone = [t for t in trades if t["ticket"] not in positions and t["ticket"] not in pending]
            if len(gone) == len(trades) and all(self.broker.finished(t["ticket"]) for t in gone):
                self.store.set_signal(sid, status="done")
                self.store.del_state(f"be:{sid}")
                self.store.del_state(f"far:{sid}")
                self.say(f"🏁 Сигнал #{msg_id} завершён, открытых сделок нет", msg_id, "done")

        self._weekend_close()
        self._open_waiting()        # последним: сбой здесь не должен мешать сопровождению

    # --- что делать на TP1 и TP2 -----------------------------------------
    def _after_targets(self, sid: int, msg_id: int, sig: Signal, trades, positions, pending) -> None:
        """Обычное правило: на TP1 безубыток и снятие лимиток сигнала. С галочкой
        far_stop_after_tp1: на TP1 стоп за самую дальнюю лимитку, остальное на TP2."""
        m = self.cfg.management
        far = self.store.get_state(f"far:{sid}")
        if far is None:
            if not (m.breakeven_after_tp1 or m.far_stop_after_tp1):
                return
            taken = self._first_target_taken(sig, trades, positions, pending)
            if not taken:
                return
            second = self._second_target(sig, trades) if m.far_stop_after_tp1 else None
            if second is None:
                if m.breakeven_after_tp1:
                    self._to_breakeven(sid, msg_id, taken, trades, m.cancel_limits_after_tp1)
                return
            if not self._second_target_taken(sig, second, trades, positions, pending):
                self._start_far(sid, msg_id, taken, sig, trades, positions, pending)
                return
        else:
            second = self._second_target(sig, trades)
            if second and not self._second_target_taken(sig, second, trades, positions, pending):
                self._hide_stops(sid, positions, pending)
                return
        self._to_breakeven(sid, msg_id, f"TP{second[0]}" if second else "TP2", trades, True)
        self.store.del_state(f"far:{sid}")

    def _to_breakeven(self, sid: int, msg_id: int, taken: str, trades, cancel: bool) -> None:
        # сначала записываем намерение: если MT5 откажет или программу закроют, доделаем позже
        self._want_be(sid, [t["ticket"] for t in trades], None, cancel)
        self.store.set_signal(sid, be_done=1)
        moved, left, cancelled = self._secure(sid)
        if moved or left or cancelled:
            text = f"🎯 Сигнал #{msg_id}: {taken} взят, SL {moved} сделок перенесён в безубыток"
            if cancelled:
                text += f", снято лимиток этого сигнала: {cancelled}"
            if left:
                text += f". Ещё {left} не удалось, буду повторять"
            self.say(text, msg_id, "be")

    def _second_target(self, sig: Signal, trades) -> Optional[tuple[int, float]]:
        """(номер, цена) второй цели; None — после первой цели беречь больше нечего."""
        check = check_signal(sig, self.cfg.checks)
        nums = check.nums if check.ok else [t["k"] for t in trades]
        if len(nums) < 2 or not any(t["k"] >= nums[1] for t in trades):
            return None
        price = next((t["tp"] for t in trades if t["k"] == nums[1]), check.tps[1] if check.ok else None)
        return nums[1], price

    def _second_target_taken(self, sig: Signal, second: tuple[int, float], trades, positions, pending) -> bool:
        k, price = second
        if any(t["k"] >= k and t["ticket"] not in positions and t["ticket"] not in pending
               and self.broker.closed_by_tp(t["ticket"]) for t in trades):
            return True
        # сделка второй цели могла не открыться (её лимитка дальше): смотрим на цену
        bid, ask = self.broker.tick()
        return bid >= price if sig.is_buy else ask <= price

    def _start_far(self, sid: int, msg_id: int, taken: str, sig: Signal, trades, positions, pending) -> None:
        mine = [t["ticket"] for t in trades if t["ticket"] in positions or t["ticket"] in pending]
        levels = [positions[t].price_open if t in positions else pending[t].price for t in mine]
        offset = float(self.cfg.management.far_stop_offset)
        price = 0.0
        if levels:
            price = min(levels) - offset if sig.is_buy else max(levels) + offset
            price = round(price, self.broker.spec().digits)
        self.store.set_state(f"far:{sid}", json.dumps({"price": price, "tickets": mine}))
        self._be_errors.discard(sid)
        moved, left = self._hide_stops(sid, positions, pending)
        if moved or left:
            text = (f"🎯 Сигнал #{msg_id}: {taken} взят, SL {moved} сделок и лимиток поставлен на {price:g}, "
                    f"за дальнюю лимитку. Безубыток и снятие лимиток на TP2")
            if left:
                text += f". Ещё {left} не удалось, буду повторять"
            self.say(text, msg_id, "far")

    def _hide_stops(self, sid: int, positions, pending) -> tuple[int, int]:
        """Доводит до конца перенос стопа за дальнюю лимитку: (перенесено, осталось).
        Каждую сделку двигает один раз, стоп только приближается к цене входа."""
        want = json.loads(self.store.get_state(f"far:{sid}"))
        price, moved, left = want["price"], 0, []
        for ticket in want["tickets"]:
            order = positions.get(ticket) or pending.get(ticket)
            if order is None or not better_sl(order.is_buy, price, order.sl):
                continue
            try:
                if ticket in positions:
                    self.broker.modify_position(order.ticket, price, order.tp)
                else:
                    self.broker.modify_order(order.ticket, order.price, price, order.tp)
                moved += 1
            except MarketClosed:
                raise
            except BrokerError as exc:
                left.append(ticket)
                if sid not in self._be_errors:
                    self._be_errors.add(sid)
                    self.say(f"Ошибка переноса SL {ticket} за дальнюю лимитку: {exc}. Повторяю каждую секунду", kind="error")
        if left != want["tickets"]:
            self.store.set_state(f"far:{sid}", json.dumps({**want, "tickets": left}))
        return moved, len(left)

    def holds_be(self, signal_id: int) -> bool:
        """Команда канала «стоп в б/у» ждёт TP2: включён стоп за дальнюю лимитку, а TP2 ещё не взят."""
        row = self.store.signal(signal_id)
        if row is None or row["status"] != "active" or row["be_done"]:
            return False
        if self.store.get_state(f"far:{signal_id}") is not None:
            return True
        return bool(self.cfg.management.far_stop_after_tp1
                    and self._second_target(Store.to_signal(row), self.store.trades(signal_id)))

    # --- безубыток, который надо довести до конца ------------------------
    def _first_target_taken(self, sig: Signal, trades, positions, pending) -> str:
        """Название взятой первой цели или пустая строка."""
        if not trades:
            return ""
        check = check_signal(sig, self.cfg.checks)
        first_k = check.nums[0] if check.ok else 1
        first = trades[0]
        gone = [t for t in trades if t["ticket"] not in pending and t["ticket"] not in positions]
        if first["k"] <= first_k:
            return f"TP{first['k']}" if first in gone and self.broker.closed_by_tp(first["ticket"]) else ""
        # сделка с первой целью не открылась: смотрим на цену или на следующие цели
        if not check.ok:
            return ""
        if any(self.broker.closed_by_tp(t["ticket"]) for t in gone):
            return f"TP{first_k}"
        if any(t["ticket"] in positions for t in trades):
            bid, ask = self.broker.tick()
            if (bid >= check.tps[0]) if sig.is_buy else (ask <= check.tps[0]):
                return f"TP{first_k}"
        return ""

    def _want_be(self, signal_id: int, tickets: list[int], price: Optional[float], cancel: bool) -> None:
        self.store.set_state(f"be:{signal_id}", json.dumps({"tickets": tickets, "price": price, "cancel": cancel}))
        self._be_errors.discard(signal_id)

    def _secure(self, signal_id: int) -> tuple[int, int, int]:
        """Доводит до конца перенос в безубыток: (перенесено, осталось, снято лимиток).
        Берёт только сделки самого сигнала, лимитки и позиции других сигналов не трогает."""
        raw = self.store.get_state(f"be:{signal_id}")
        if not raw:
            return 0, 0, 0
        want = json.loads(raw)
        cancelled = 0
        if want["cancel"]:
            _, _, pending = self._state(signal_id)
            for ticket in want["tickets"]:
                if ticket in pending and self._cancel(ticket):
                    cancelled += 1
        _, positions, pending = self._state(signal_id)
        bid, ask = self.broker.tick()
        spec = self.broker.spec()
        moved, left = 0, []
        for ticket in want["tickets"]:
            pos = positions.get(ticket)
            if pos is None:
                if ticket in pending:
                    left.append(ticket)
                continue
            new_sl = want["price"] if want["price"] is not None else breakeven_price(
                pos.is_buy, pos.price_open, self.cfg.management.breakeven_offset)
            new_sl = round(new_sl, spec.digits)
            if not better_sl(pos.is_buy, new_sl, pos.sl):
                continue
            wrong_side = new_sl >= bid - spec.stops_level if pos.is_buy else new_sl <= ask + spec.stops_level
            if not wrong_side:
                try:
                    self.broker.modify_position(pos.ticket, new_sl, pos.tp)
                    moved += 1
                    continue
                except MarketClosed:
                    raise
                except BrokerError as exc:
                    if signal_id not in self._be_errors:
                        self._be_errors.add(signal_id)
                        self.say(f"Ошибка переноса SL позиции {pos.ticket}: {exc}. Повторяю каждую секунду", kind="error")
            left.append(ticket)
        if left:
            if left != want["tickets"]:
                self.store.set_state(f"be:{signal_id}", json.dumps({**want, "tickets": left}))
        else:
            self.store.del_state(f"be:{signal_id}")
        return moved, sum(t in positions for t in left), cancelled

    def _weekend_close(self) -> None:
        m = self.cfg.management
        now = dt.datetime.now()
        if not m.close_before_weekend or now.weekday() != 4:
            return
        hh, mm = map(int, str(m.weekend_close_time).split(":"))
        if now.time() < dt.time(hh, mm) or self._weekend_closed_on == now.date():
            return
        for row in self.store.active_signals():
            self.cancel_pending(row["id"])      # при закрытом рынке выбросит MarketClosed, повторим позже
            self.close_all(row["id"])
            self.say(f"📅 Пятница {m.weekend_close_time}: сделки сигнала #{row['msg_id']} закрыты перед выходными", row["msg_id"], "weekend")
        self._weekend_closed_on = now.date()

    # --- после перезапуска ----------------------------------------------
    def reconcile(self) -> None:
        """Находит в MT5 ордера и позиции программы (по magic) и возвращает их сигналы
        в сопровождение. Чужие для базы ордера просто перечисляет: их закроет «Закрыть все»."""
        if self.cfg.mode == "dry":
            return
        self.broker.ensure_connected()
        tickets = [o.ticket for o in self.broker.orders()] + [p.identifier for p in self.broker.positions()]
        revived, unknown = set(), 0
        for ticket in tickets:
            tr = self.store.trade_by_ticket(ticket)
            if tr is None:
                unknown += 1
                continue
            row = self.store.signal(tr["signal_id"])
            if row is not None and row["status"] != "active":
                self.store.set_signal(row["id"], status="active")
                revived.add(row["msg_id"])
        n_act = len(self.store.active_signals())
        text = f"🔄 В MT5 найдено ордеров и позиций программы: {len(tickets)}, сигналов на сопровождении: {n_act}"
        if revived:
            text += f". Возвращены в работу: {', '.join('#' + str(m) for m in sorted(revived))}"
        if unknown:
            text += f". Без сигнала в базе: {unknown} (их закроет «Закрыть все сделки»)"
        if tickets or n_act:
            self.say(text, kind="reconcile")

    def breakeven_everything(self) -> str:
        """Переносит SL всех открытых позиций программы (по magic) на цену входа + запас.
        Позиции, которые ещё не ушли в плюс дальше запаса, пропускаются: стоп оказался бы
        с неправильной стороны от цены."""
        bid, ask = self.broker.tick()
        spec = self.broker.spec()
        off = self.cfg.management.breakeven_offset
        moved, already, early = 0, 0, 0
        for p in self.broker.positions():
            new_sl = round(breakeven_price(p.is_buy, p.price_open, off), spec.digits)
            if not better_sl(p.is_buy, new_sl, p.sl):
                already += 1
                continue
            if (p.is_buy and new_sl >= bid - spec.stops_level) or (not p.is_buy and new_sl <= ask + spec.stops_level):
                early += 1
                continue
            try:
                self.broker.modify_position(p.ticket, new_sl, p.tp)
                moved += 1
            except BrokerError as exc:
                self.say(f"Ошибка переноса SL позиции {p.ticket}: {exc}", kind="error")
                if isinstance(exc, MarketClosed):
                    break
        text = f"🛡 В безубыток переведено позиций: {moved}"
        if already:
            text += f", уже были в б/у или лучше: {already}"
        if early:
            text += f", ещё не в плюсе (стоп не перенести): {early}"
        self.say(text, kind="be")
        return text

    def close_everything(self) -> int:
        """Снимает все лимитки и закрывает все позиции с magic программы, даже если их
        нет в базе. Сигналы, ждущие открытия рынка, отменяются."""
        n = 0
        for row in self.store.signals_with("waiting"):
            self.drop_waiting(row["id"], "закрыто владельцем")
        for o in self.broker.orders():
            try:
                self.broker.cancel_order(o.ticket)
                n += 1
            except BrokerError as exc:
                self.say(f"Ошибка при снятии лимитки {o.ticket}: {exc}", kind="error")
                if isinstance(exc, MarketClosed):
                    return n
        for p in self.broker.positions():
            try:
                self.broker.close_position(p, self.cfg.entry.deviation_points)
                n += 1
            except BrokerError as exc:
                self.say(f"Ошибка при закрытии позиции {p.ticket}: {exc}", kind="error")
                if isinstance(exc, MarketClosed):
                    return n
        return n

    # --- действия --------------------------------------------------------
    def _cancel(self, ticket: int) -> bool:
        """Снимает лимитку. MarketClosed пробрасывается: сопровождение подождёт открытия.
        При другой ошибке сообщает один раз и повторяет не чаще раза в 5 минут."""
        if time.time() < self._retry_at.get(ticket, 0):
            return False
        try:
            self.broker.cancel_order(ticket)
        except MarketClosed:
            raise
        except BrokerError as exc:
            if ticket not in self._retry_at:
                self.say(f"Ошибка при снятии лимитки {ticket}: {exc}. Повторю позже", kind="error")
            self._retry_at[ticket] = time.time() + 300
            return False
        self._retry_at.pop(ticket, None)
        return True

    def cancel_pending(self, signal_id: int) -> int:
        trades, _, pending = self._state(signal_id)
        n = 0
        for t in trades:
            if t["ticket"] in pending and self._cancel(t["ticket"]):
                n += 1
        return n

    def close_all(self, signal_id: int) -> int:
        try:
            n = self.cancel_pending(signal_id)
        except MarketClosed as exc:
            self.say(f"Не удалось закрыть сделки: {exc}", kind="error")
            return 0
        trades, positions, _ = self._state(signal_id)
        for t in trades:
            pos = positions.get(t["ticket"])
            if pos:
                try:
                    self.broker.close_position(pos, self.cfg.entry.deviation_points)
                    n += 1
                except BrokerError as exc:
                    self.say(f"Ошибка при закрытии позиции {pos.ticket}: {exc}", kind="error")
        return n

    def move_sl(self, signal_id: int, sig: Signal, price: Optional[float], force: bool = False) -> int:
        """Переносит SL открытых позиций сигнала. price=None — безубыток каждой позиции.
        Без force стоп только подтягивается к прибыли."""
        bid, ask = self.broker.tick()
        spec = self.broker.spec()
        trades, positions, pending = self._state(signal_id)
        moved = 0
        for t in trades:
            pos: Optional[Position] = positions.get(t["ticket"])
            if pos is not None:
                new_sl = price if price is not None else breakeven_price(pos.is_buy, pos.price_open, self.cfg.management.breakeven_offset)
                new_sl = round(new_sl, spec.digits)
                # стоп должен оставаться по нужную сторону от текущей цены
                if pos.is_buy and new_sl >= bid - spec.stops_level:
                    continue
                if not pos.is_buy and new_sl <= ask + spec.stops_level:
                    continue
                if not force and not better_sl(pos.is_buy, new_sl, pos.sl):
                    continue
                try:
                    self.broker.modify_position(pos.ticket, new_sl, pos.tp)
                    moved += 1
                except MarketClosed:
                    raise
                except BrokerError as exc:
                    self.say(f"Ошибка переноса SL позиции {pos.ticket}: {exc}", kind="error")
            elif force and price is not None and t["ticket"] in pending:
                o = pending[t["ticket"]]
                try:
                    self.broker.modify_order(o.ticket, o.price, price, o.tp)
                    moved += 1
                except BrokerError as exc:
                    self.say(f"Ошибка изменения SL лимитки {o.ticket}: {exc}", kind="error")
        return moved

    def check_tps(self, sig: Signal, tps: dict[int, float]) -> tuple[dict[int, float], list[str]]:
        """Те же проверки целей, что и у нового сигнала: (подходящие, отброшенные с причиной)."""
        nums = sorted(tps)
        check = check_signal(replace(sig, tps=[tps[k] for k in nums], tp_nums=nums, lost_tps=[]), self.cfg.checks)
        return dict(zip(check.nums or [], check.tps or [])), check.dropped or []

    def sl_problem(self, sig: Signal, sl: float) -> str:
        """Почему новый SL похож на опечатку; пустая строка — всё в порядке.
        Стоп может стоять и в прибыли, поэтому сторона здесь не проверяется: неверную отклонит MT5."""
        limit = self.cfg.checks.max_sl_distance
        return f"SL {sl} дальше {limit} $ от входа" if abs(sl - sig.entry_mid) > limit else ""

    def set_tps(self, signal_id: int, tps: dict[int, float]) -> int:
        trades, positions, pending = self._state(signal_id)
        good, bad = self.check_tps(Store.to_signal(self.store.signal(signal_id)), tps)
        if bad:
            self.say("Цели не изменены: " + "; ".join(bad), kind="error")
        changed = 0
        for t in trades:
            new_tp = good.get(t["k"])
            if new_tp is None:
                continue
            if abs(new_tp - t["tp"]) < 1e-9:
                continue
            try:
                if t["ticket"] in positions:
                    p = positions[t["ticket"]]
                    self.broker.modify_position(p.ticket, p.sl, new_tp)
                elif t["ticket"] in pending:
                    o = pending[t["ticket"]]
                    self.broker.modify_order(o.ticket, o.price, o.sl, new_tp)
                else:
                    continue
                self.store.set_trade_tp(t["id"], new_tp)
                changed += 1
            except BrokerError as exc:
                self.say(f"Ошибка изменения TP{t['k']}: {exc}", kind="error")
        return changed

    def move_entry(self, signal_id: int, sig: Signal, low: float, high: float) -> int:
        sig.entry_low, sig.entry_high = low, high
        self.store.set_signal(signal_id, data=sig)
        trades, _, pending = self._state(signal_id)
        # место сделки среди целей, прошедших проверку: по нему определялся уровень входа
        nums = check_signal(sig, self.cfg.checks).nums or [t["k"] for t in trades]
        levels = entry_levels(sig, len(nums), self.cfg.entry.split_entries)
        changed = 0
        for t in trades:
            o = pending.get(t["ticket"])
            if o and t["k"] in nums:
                try:
                    self.broker.modify_order(o.ticket, levels[nums.index(t["k"])], o.sl, o.tp)
                    changed += 1
                except BrokerError as exc:
                    self.say(f"Ошибка переноса лимитки {o.ticket}: {exc}", kind="error")
        return changed

    def apply(self, signal_id: int, payload: dict) -> str:
        """Выполняет команду (из канала или подтверждённую вами). Возвращает отчёт."""
        try:
            return self._apply(signal_id, payload)
        except MarketClosed as exc:
            return f"не выполнено: {exc}. Повторите после открытия торговли"

    def _apply(self, signal_id: int, payload: dict) -> str:
        row = self.store.signal(signal_id)
        if row is not None and payload["kind"] == "open":
            return self._open_asked(row, payload)
        if row is None or row["status"] != "active":
            return "сигнал уже завершён, делать нечего"
        sig = Store.to_signal(row)
        kind = payload["kind"]
        if self.cfg.mode == "dry":
            return f"(dry) выполнил бы: {kind} {payload}"
        if kind == "cancel":
            return f"снято лимиток: {self.cancel_pending(signal_id)}"
        if kind == "close":
            return f"закрыто позиций и снято лимиток: {self.close_all(signal_id)}"
        if kind == "be":
            _, positions, _ = self._state(signal_id)
            mine = [t["ticket"] for t in self.store.trades(signal_id) if t["ticket"] in positions]
            old = json.loads(self.store.get_state(f"be:{signal_id}") or "{}")
            # незаконченное снятие лимиток после TP1 не теряем
            self._want_be(signal_id, sorted({*mine, *old.get("tickets", [])}), payload.get("price"), old.get("cancel", False))
            moved, left, _ = self._secure(signal_id)
            text = f"SL перенесён в безубыток у {moved} сделок"
            return text + (f", ещё у {left} перенесу, когда цена позволит" if left else "")
        if kind == "set_sl":
            if self.sl_problem(sig, payload["price"]):
                return f"не выполнено: {self.sl_problem(sig, payload['price'])}, похоже на опечатку"
            return f"SL {payload['price']} поставлен у {self.move_sl(signal_id, sig, payload['price'], force=True)} сделок"
        if kind == "set_tps":
            tps = {int(k): float(v) for k, v in payload["tps"].items()}
            return f"TP изменены у {self.set_tps(signal_id, tps)} сделок"
        if kind == "entry":
            low, high = payload["entry"]
            return f"лимитки перенесены: {self.move_entry(signal_id, sig, low, high)}"
        if kind == "edit":
            new = Signal(**payload["signal"])
            check = check_signal(new, self.cfg.checks)
            if not check.ok:
                return f"не выполнено: {check.reason}"
            if new.direction != sig.direction:
                return "не выполнено: в правке другое направление"
            c = 0
            if (new.entry_low, new.entry_high) != (sig.entry_low, sig.entry_high):
                c = self.move_entry(signal_id, new, new.entry_low, new.entry_high)
            self.store.set_signal(signal_id, data=new)
            # неизменённый SL не трогаем: иначе правка целей вернула бы стоп из безубытка назад
            a = self.move_sl(signal_id, new, new.sl, force=True) if new.sl != sig.sl else 0
            b = self.set_tps(signal_id, dict(zip(check.nums, check.tps)))
            return f"по правке сигнала изменены SL у {a} и TP у {b} сделок, перенесено лимиток: {c}"
        return f"неизвестная команда {kind}"

    def _open_asked(self, row, payload: dict) -> str:
        if row["status"] != "asked":
            return "сигнал уже обработан"
        if self.paused:
            return "не выполнено: включена пауза"
        if payload["signal"] != asdict(Store.to_signal(row)):
            return "сигнал с тех пор изменился, ответьте на последний вопрос о нём"
        n = len(self.outbox)
        self.open_signal(row["msg_id"], Store.to_signal(row), time.time() - payload["posted"], confirmed=True)
        return "открываю сигнал" if len(self.outbox) > n else "сигнал не открыт"

    @staticmethod
    def signal_payload(sig: Signal) -> dict:
        return {"kind": "edit", "signal": asdict(sig)}
