"""Работа с терминалом MetaTrader 5 через официальную Python-библиотеку MetaTrader5.

Все вызовы синхронные; приложение выполняет их в одном отдельном потоке.
В режиме dry ордера не отправляются, только пишутся в журнал.
"""
from __future__ import annotations

import datetime as dt
import itertools
import logging
from dataclasses import dataclass
from typing import Optional

log = logging.getLogger(__name__)


class BrokerError(RuntimeError):
    pass


class MarketClosed(BrokerError):
    """Торговля сейчас невозможна: рынок закрыт или нет котировок (ночной перерыв, выходные)."""


# 10018 рынок закрыт, 10021 нет котировок, 10017/10044 торговля запрещена
CLOSED_RETCODES = {10017, 10018, 10021, 10044}


@dataclass
class Spec:
    digits: int
    point: float
    volume_min: float
    volume_step: float
    volume_max: float
    contract_size: float
    stops_level: float   # минимальная дистанция стопов в цене ($)
    spread_points: int


@dataclass
class Position:
    ticket: int          # тикет позиции
    identifier: int      # = тикет ордера, который её открыл
    is_buy: bool
    volume: float
    price_open: float
    sl: float
    tp: float


@dataclass
class PendingOrder:
    ticket: int
    is_buy: bool
    price: float
    sl: float
    tp: float
    volume: float


class MT5Broker:
    def __init__(self, cfg, dry: bool):
        import MetaTrader5 as mt5  # импорт здесь, чтобы тесты работали без терминала
        self.mt5 = mt5
        self.cfg = cfg
        self.dry = dry
        self.symbol = cfg.symbol
        self.magic = int(cfg.magic)
        self._fake_tickets = itertools.count(1)

    # --- подключение ----------------------------------------------------
    def connect(self) -> None:
        kwargs = {}
        if self.cfg.path:
            kwargs["path"] = self.cfg.path
        if self.cfg.login:
            kwargs.update(login=int(self.cfg.login), password=self.cfg.password, server=self.cfg.server)
        if not self.mt5.initialize(**kwargs):
            raise BrokerError(f"MT5 initialize: {self.mt5.last_error()}")
        if not self.mt5.symbol_select(self.symbol, True):
            raise BrokerError(f"символ {self.symbol} не найден в терминале")
        info = self.mt5.terminal_info()
        if info is not None and not info.trade_allowed and not self.dry:
            raise BrokerError("в терминале выключена кнопка «Алго-торговля»")

    def ensure_connected(self) -> None:
        if self.mt5.terminal_info() is None:
            log.warning("нет связи с терминалом, переподключаюсь")
            self.connect()

    def shutdown(self) -> None:
        self.mt5.shutdown()

    # --- данные ---------------------------------------------------------
    def balance(self) -> float:
        acc = self.mt5.account_info()
        if acc is None:
            raise BrokerError(f"account_info: {self.mt5.last_error()}")
        return float(acc.balance)

    def tick(self) -> tuple[float, float]:
        t = self.mt5.symbol_info_tick(self.symbol)
        if t is None:
            raise BrokerError(f"нет котировки {self.symbol}")
        return float(t.bid), float(t.ask)

    def spec(self) -> Spec:
        s = self.mt5.symbol_info(self.symbol)
        if s is None:
            raise BrokerError(f"symbol_info: {self.mt5.last_error()}")
        return Spec(
            digits=s.digits, point=s.point, volume_min=s.volume_min, volume_step=s.volume_step,
            volume_max=s.volume_max, contract_size=s.trade_contract_size,
            stops_level=s.trade_stops_level * s.point, spread_points=s.spread,
        )

    def _rows(self, fn, what: str, **kw):
        """None от MT5 = ошибка (нет связи и т.п.), а не «ничего нет»: иначе программа
        решит, что сделки закрыты, и забудет про них."""
        rows = fn(**kw)
        if rows is None:
            code, text = self.mt5.last_error()
            if code != 1:   # 1 = RES_S_OK
                raise BrokerError(f"{what}: {code} {text}")
            return ()
        return rows

    def positions(self) -> list[Position]:
        if self.dry:
            return []
        rows = self._rows(self.mt5.positions_get, "positions_get", symbol=self.symbol)
        return [
            Position(p.ticket, p.identifier, p.type == self.mt5.POSITION_TYPE_BUY,
                     p.volume, p.price_open, p.sl, p.tp)
            for p in rows if p.magic == self.magic
        ]

    def orders(self) -> list[PendingOrder]:
        if self.dry:
            return []
        rows = self._rows(self.mt5.orders_get, "orders_get", symbol=self.symbol)
        buy_types = (self.mt5.ORDER_TYPE_BUY_LIMIT, self.mt5.ORDER_TYPE_BUY_STOP)
        return [
            PendingOrder(o.ticket, o.type in buy_types, o.price_open, o.sl, o.tp, o.volume_current)
            for o in rows if o.magic == self.magic
        ]

    def finished(self, ticket: int) -> bool:
        """Ордер есть в истории: исполнен (и позиция потом закрыта) или снят."""
        return bool(self._rows(self.mt5.history_orders_get, "history_orders_get", ticket=ticket))

    def closed_by_tp(self, identifier: int) -> bool:
        """Позиция закрылась по тейк-профиту (по истории сделок)."""
        deals = self.mt5.history_deals_get(position=identifier) or []
        for d in deals:
            if d.entry == self.mt5.DEAL_ENTRY_OUT:
                return d.reason == self.mt5.DEAL_REASON_TP or d.profit > 0
        return False

    def today_profit(self) -> float:
        now = dt.datetime.now()
        start = dt.datetime(now.year, now.month, now.day)
        deals = self.mt5.history_deals_get(start, now + dt.timedelta(days=1)) or []
        return sum(d.profit + d.commission + d.swap for d in deals if d.magic == self.magic)

    # --- торговые операции ------------------------------------------------
    def _filling(self) -> int:
        mode = self.mt5.symbol_info(self.symbol).filling_mode
        if mode & 1:
            return self.mt5.ORDER_FILLING_FOK
        if mode & 2:
            return self.mt5.ORDER_FILLING_IOC
        return self.mt5.ORDER_FILLING_RETURN

    def _send(self, request: dict) -> int:
        request.setdefault("magic", self.magic)
        request.setdefault("symbol", self.symbol)
        if self.dry:
            ticket = 900000000 + next(self._fake_tickets)
            log.info("DRY order_send %s -> тикет %s", request, ticket)
            return ticket
        result = self.mt5.order_send(request)
        if result is None:
            raise BrokerError(f"order_send: {self.mt5.last_error()}")
        if result.retcode not in (self.mt5.TRADE_RETCODE_DONE, self.mt5.TRADE_RETCODE_PLACED):
            if result.retcode in CLOSED_RETCODES:
                raise MarketClosed(f"рынок закрыт (retcode={result.retcode} {result.comment})")
            raise BrokerError(f"order_send retcode={result.retcode} {result.comment}")
        log.info("order_send ok: %s -> order=%s deal=%s price=%s", request, result.order, result.deal, result.price)
        return int(result.order)

    def open_market(self, is_buy: bool, volume: float, sl: float, tp: float, comment: str, deviation: int) -> int:
        bid, ask = self.tick()
        return self._send({
            "action": self.mt5.TRADE_ACTION_DEAL,
            "type": self.mt5.ORDER_TYPE_BUY if is_buy else self.mt5.ORDER_TYPE_SELL,
            "volume": volume, "price": ask if is_buy else bid,
            "sl": sl, "tp": tp, "deviation": deviation, "comment": comment[:31],
            "type_time": self.mt5.ORDER_TIME_GTC, "type_filling": self._filling(),
        })

    def place_limit(self, is_buy: bool, price: float, volume: float, sl: float, tp: float, comment: str) -> int:
        return self._send({
            "action": self.mt5.TRADE_ACTION_PENDING,
            "type": self.mt5.ORDER_TYPE_BUY_LIMIT if is_buy else self.mt5.ORDER_TYPE_SELL_LIMIT,
            "volume": volume, "price": price, "sl": sl, "tp": tp, "comment": comment[:31],
            "type_time": self.mt5.ORDER_TIME_GTC, "type_filling": self.mt5.ORDER_FILLING_RETURN,
        })

    def modify_position(self, ticket: int, sl: float, tp: float) -> None:
        self._send({"action": self.mt5.TRADE_ACTION_SLTP, "position": ticket, "sl": sl, "tp": tp})

    def modify_order(self, ticket: int, price: float, sl: float, tp: float) -> None:
        self._send({
            "action": self.mt5.TRADE_ACTION_MODIFY, "order": ticket, "price": price,
            "sl": sl, "tp": tp, "type_time": self.mt5.ORDER_TIME_GTC,
        })

    def cancel_order(self, ticket: int) -> None:
        self._send({"action": self.mt5.TRADE_ACTION_REMOVE, "order": ticket})

    def close_position(self, pos: Position, deviation: int) -> None:
        bid, ask = self.tick()
        self._send({
            "action": self.mt5.TRADE_ACTION_DEAL, "position": pos.ticket,
            "type": self.mt5.ORDER_TYPE_SELL if pos.is_buy else self.mt5.ORDER_TYPE_BUY,
            "volume": pos.volume, "price": bid if pos.is_buy else ask,
            "deviation": deviation, "type_filling": self._filling(),
        })

    def find_position(self, identifier: int) -> Optional[Position]:
        for p in self.positions():
            if p.identifier == identifier:
                return p
        return None


def check_report(mt5_cfg, lot: float) -> str:
    """Проверка связи с терминалом: счёт, котировка, параметры символа."""
    broker = MT5Broker(mt5_cfg, dry=True)
    broker.connect()
    try:
        acc = broker.mt5.account_info()
        spec = broker.spec()
        bid, ask = broker.tick()
        one = lot * spec.contract_size
        return (
            f"Счёт {acc.login} на {acc.server}, баланс {acc.balance} {acc.currency}, плечо 1:{acc.leverage}\n"
            f"{mt5_cfg.symbol}: bid {bid}, ask {ask}, спред {spec.spread_points} п., знаков {spec.digits}\n"
            f"Контракт {spec.contract_size}, лот мин {spec.volume_min}, шаг {spec.volume_step}, "
            f"мин. дистанция стопов {spec.stops_level}\n"
            f"При {lot} лота движение цены на 1 $ = {one:.2f} {acc.currency} на сделку"
        )
    finally:
        broker.shutdown()
