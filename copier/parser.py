"""Разбор сообщений канала: сигналы и сообщения-обновления.

Сигнал канала выглядит так:

    🔴 SHORT
    GOLD  | XAUUSD
    ТОЧКА ВХОДА: 2749-2751 (жду вход)
    🎯 ЦЕЛИ:
    → TP1: 2746
    → TP2: 2743
    SL: 2759

Сигналом считается только блок, в котором есть направление (SHORT/LONG),
упоминание золота, точка входа с числами, хотя бы одна цель и SL с числом.
Всё остальное (сетапы, правила, комментарии) игнорируется.
"""
from __future__ import annotations

import re

from .models import Signal, Update

NUM = r"\d+(?:[.,]\d+)?"

_DIRECTION = re.compile(r"\b(SHORT|LONG)\b", re.I)
_GOLD = re.compile(r"XAUUSD|GOLD", re.I)
_ENTRY = re.compile(r"ТОЧКА\s+ВХОДА\s*:?\s*([^\n]*)", re.I)
PRICE = r"\d{3,5}(?:[.,]\d+)?"
# после двоеточия любое число; без двоеточия или с тире — только похожее на цену (от 3 цифр)
_TP = re.compile(rf"\bTP\s*(\d{{1,2}})(?:\s*[:：]\s*({NUM})|\s*[-–—=]\s*({PRICE})|\s+({PRICE}))", re.I)
_TP_LINE = re.compile(r"^\W*TP\s*\d.*\d{3,5}.*$", re.I | re.M)
_SL = re.compile(rf"\bSL(?:\s*[:：]\s*({NUM})|\s*[-–—=]\s*({PRICE})|\s+({PRICE}))", re.I)
# строка-заголовок сигнала: направление в её начале, перед ним только значки, и строка короткая
_HEADER = re.compile(r"^[^\w\n]*(SHORT|LONG)\b(?=[^\n]{0,40}$)", re.I | re.M)
_OTHER_METAL = re.compile(r"SILVER|XAG|СЕРЕБР", re.I)
_DOUBT = [
    (re.compile(r"не\s+(?:заходим|заходите|входим|входите|открываем|открывайте|торгуем)\b", re.I),
     "в тексте написано не входить"),
    (re.compile(r"\bпример\w*\s+(?:оформлен|сигнал|сделк)|\bитог\w*\s+(?:вчера|сделк|дня|недел)|"
                r"\bвчерашн\w*\s+(?:сделк|сигнал)|\bотч[её]т\b", re.I),
     "похоже на пример или отчёт"),
    (re.compile(r"^\W*(?:TP\s*\d|SL)[^\n]*[✅☑✔❌]", re.I | re.M), "у целей или SL стоит отметка о результате"),
]
_NUMBER = re.compile(NUM)


def _f(s: str) -> float:
    return float(s.replace(",", "."))


def _first(m: re.Match, start: int = 1) -> str:
    return next(g for g in m.groups()[start - 1:] if g)


def _tps(text: str) -> list[tuple[int, float]]:
    return [(int(m.group(1)), _f(_first(m, 2))) for m in _TP.finditer(text)]


def _split_blocks(text: str) -> list[str]:
    """Режет сообщение на блоки, начиная каждый со строки-заголовка SHORT/LONG.
    Слова SHORT/LONG внутри пояснений блок не начинают. Если заголовков нет, блоки
    начинаются с любого упоминания направления."""
    starts = [m.start(1) for m in _HEADER.finditer(text)] or [m.start() for m in _DIRECTION.finditer(text)]
    if not starts:
        return []
    starts.append(len(text))
    return [text[a:b] for a, b in zip(starts, starts[1:])]


def _parse_entry(line: str) -> tuple[float, float, str] | None:
    note = ""
    m = re.search(r"\((.*?)\)", line)
    if m:
        note = m.group(1).strip()
        line = line[: m.start()]
    nums = [_f(x) for x in _NUMBER.findall(line)]
    if not nums or len(nums) > 2:
        return None
    return min(nums), max(nums), note


def parse_signals(text: str) -> list[Signal]:
    """Возвращает все сигналы из сообщения (обычно 0 или 1, бывает 2)."""
    if not text:
        return []
    result: list[Signal] = []
    doubt = "; ".join(why for rx, why in _DOUBT if rx.search(text))
    blocks = _split_blocks(text)
    preamble = text[: text.find(blocks[0])] if blocks else ""
    for block in blocks:
        direction = _DIRECTION.search(block).group(1).upper()
        # «GOLD» может стоять и над направлением
        if not _GOLD.search(block) and (_OTHER_METAL.search(block) or not _GOLD.search(preamble)):
            continue
        em = _ENTRY.search(block)
        sm = _SL.search(block)
        tps = sorted(_tps(block), key=lambda t: t[0])
        if not (em and sm and tps):
            continue
        entry = _parse_entry(em.group(1))
        if entry is None:
            continue
        low, high, note = entry
        lost = [ln.strip() for ln in _TP_LINE.findall(block) if not _TP.search(ln)]
        result.append(Signal(
            direction="BUY" if direction == "LONG" else "SELL",
            entry_low=low, entry_high=high, sl=_f(_first(sm)),
            tps=[p for _, p in tps], note=note, block=len(result),
            tp_nums=[n for n, _ in tps], lost_tps=lost, doubt=doubt,
        ))
    return result


_ANY_DIRECTION = re.compile(r"\b(SHORT|LONG|SELL|BUY|ШОРТ|ЛОНГ)\b", re.I)
_ANY_SL = re.compile(r"\b(?:SL|[СC]ТОП\w*|СЛ|[СC]L)\b\W{0,4}\d{3,5}", re.I)
_ANY_TP = re.compile(r"\b(?:[TТ][PРП]\s*\d|ЦЕЛ[ИЬ]|ТЕЙК\w*)\W{0,6}(?:\d{1,2}\W{1,3})?\d{3,5}", re.I)


def looks_like_signal(text: str) -> bool:
    """Есть направление, стоп с ценой и цель с ценой, но parse_signals ничего не нашёл:
    автор мог изменить оформление, об этом надо сообщить."""
    text = text or ""
    if _OTHER_METAL.search(text) and not _GOLD.search(text):
        return False
    return bool(_ANY_DIRECTION.search(text) and _ANY_SL.search(text) and _ANY_TP.search(text))


# --- Сообщения-обновления -------------------------------------------------

_CANCEL = re.compile(
    r"(лимит\w*\s+(?:пока\s+|уже\s+)?(убрал|убираю|убираем|снял|сним\w*|удал\w*))"
    r"|((убрал|убираю|убираем|снял|снимаю|снимаем|удалил|удаляю|удалите)\s+(лимит\w*|ордер\w*))"
    r"|\bотмен(а|яю|яем|ил|или|[её]н|ена)\b",
    re.I,
)
_CANCEL_NEGATIVE = re.compile(
    r"\bне\s+(?:убира|убрал|сним|снял|удал|отмен)|\bбез\s+отмен|\bотмен\w*\s+(?:нет|не\s+будет)\b", re.I)
# «отмена сценария — закреп выше 2759», «если ..., отмена»: это условие, а не команда
_CONDITION = re.compile(r"\bесли\b|\bкогда\b|\bпри\s+(?:закреп|пробо|достиж|уход|взят)|\bзакреп\w*\s+(?:выше|ниже|над|под)|"
                        r"\bпосле\s+(?:TP|ТП|\d|перв|втор|трет|взят|частичн|достиж|выход)", re.I)
_NOT_ACTUAL = re.compile(r"\bне\s?актуал\w*", re.I)
_CLOSE_NEGATIVE = re.compile(r"\bне\s+(?:закрою|закрываю|закройте|закрыть|закрываем|буду\s+закрыва|надо\s+закрыва)", re.I)
_CLOSE = re.compile(r"\b(закрою|закрываю|закройте|закрыть|закрываем)\b", re.I)
_BE = re.compile(r"б\s*/\s*у|безубыт|\bстоп\w*\s+в\s+бу\b", re.I)
_BE_NEGATIVE = re.compile(
    r"не\s+(двига|став|буду|перенош)|по[\s-]?желанию|выб|закрыл|закрыло|ушло"
    r"|\bбез\s+(?:б\s*/\s*у|безубыт)|\bрано\b|\bне\s+(?:надо|нужно|спеш|торопи)",
    re.I,
)
_SET_SL = re.compile(rf"(?:кинул|поставил|переставил|двинул|перенес|перенёс)?\s*стоп\s+(?:за|на)\s+({NUM})", re.I)
_ENTRY_FIX = re.compile(rf"(?:исправил|испарвил|изменил|поменял)\s+вход\w*\s*:?\s*({NUM})\s*[-–—/]\s*({NUM})", re.I)


def _phrases(text: str) -> list[str]:
    """Фразы сообщения: строки и предложения (точка внутри числа фразу не рвёт)."""
    return [p for p in re.split(r"\n|(?<=[.!?])\s+", text) if p.strip()]


def parse_update(text: str) -> list[Update]:
    """Ищет в сообщении команды для уже открытого сигнала.

    Вызывается только для сообщений, где нет нового сигнала.
    """
    if not text:
        return []
    updates: list[Update] = []

    # здесь только запись с двоеточием: «TP1 2746 забрали» — это отчёт, а не новая цель
    tps = [(int(m.group(1)), _f(m.group(2))) for m in _TP.finditer(text) if m.group(2)]
    if tps and not _SL.search(text):
        updates.append(Update("set_tps", tps=dict(tps)))

    m = _ENTRY_FIX.search(text)
    if m:
        a, b = _f(m.group(1)), _f(m.group(2))
        updates.append(Update("entry", entry=(min(a, b), max(a, b))))

    # отрицание и условие ищем в той же фразе, что и команду
    for part in _phrases(text):
        if _CANCEL_NEGATIVE.search(part):
            continue
        m = _CANCEL.search(part)
        if m:
            # «лимитку убрал» — уже сделано; условие возможно только у «отмена ...»
            conditional = m.group(0).lower().startswith("отмен") and _CONDITION.search(part)
            updates.append(Update("cancel", unsure=bool(conditional)))
            break
        if _NOT_ACTUAL.search(part):
            updates.append(Update("cancel", unsure=True))
            break

    if any(_CLOSE.search(p) and not _CLOSE_NEGATIVE.search(p) for p in _phrases(text)):
        updates.append(Update("close"))

    m = _SET_SL.search(text)
    if m and not _BE.search(text):
        updates.append(Update("set_sl", price=_f(m.group(1))))

    for line in text.splitlines():
        if _BE.search(line) and not _BE_NEGATIVE.search(line):
            # уровень автор обычно пишет в скобках, поэтому числа из скобок идут первыми
            inside = [_f(x) for part in re.findall(r"\(([^)]*)\)", line) for x in re.findall(PRICE, part)]
            outside = [_f(x) for x in re.findall(PRICE, re.sub(r"\([^)]*\)", " ", line))]
            updates.append(Update("be", numbers=inside + outside, unsure=bool(_CONDITION.search(line))))
            break

    return updates
