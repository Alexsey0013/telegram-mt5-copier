"""Структуры данных: сигнал и команда-обновление."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class Signal:
    direction: str            # "BUY" или "SELL"
    entry_low: float
    entry_high: float
    sl: float
    tps: list[float]          # TP1..TPn в порядке из сообщения
    note: str = ""            # текст в скобках у входа: "жду вход", "лимитная заявка"...
    block: int = 0            # номер блока, если в сообщении несколько сигналов
    tp_nums: list[int] = field(default_factory=list)   # номера целей из сообщения (TP1 = 1...)
    lost_tps: list[str] = field(default_factory=list)  # строки с целями, которые не удалось разобрать
    doubt: str = ""           # почему сигнал сомнительный (тогда программа сначала спросит)

    def tp_num(self, i: int) -> int:
        """Номер i-й (с нуля) цели так, как он написан в сообщении."""
        return self.tp_nums[i] if i < len(self.tp_nums) else i + 1

    @property
    def is_buy(self) -> bool:
        return self.direction == "BUY"

    @property
    def entry_mid(self) -> float:
        return (self.entry_low + self.entry_high) / 2

    @property
    def near_edge(self) -> float:
        """Граница зоны, ближайшая к целям (на ней ставятся лимитные ордера).

        LONG ждёт падения в зону: BUY LIMIT на верхней границе.
        SHORT ждёт роста в зону: SELL LIMIT на нижней границе.
        """
        return self.entry_high if self.is_buy else self.entry_low


@dataclass
class Update:
    """Команда из сообщения-обновления канала."""
    kind: str                       # cancel | close | be | set_sl | set_tps | entry
    price: Optional[float] = None   # для be (если указан уровень) и set_sl
    tps: dict[int, float] = field(default_factory=dict)  # для set_tps: {1: 2441.0, ...}
    entry: Optional[tuple[float, float]] = None          # для entry
    numbers: list[float] = field(default_factory=list)   # все числа из строки (для be), уровень стопа первым
    unsure: bool = False            # фраза с условием или двусмысленная: сначала спросить
