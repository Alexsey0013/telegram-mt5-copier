from copier.parser import parse_signals, parse_update

SHORT = """🔴 SHORT

GOLD  | XAUUSD

ТОЧКА ВХОДА: 2749-2751 (жду вход)
🎯 ЦЕЛИ:
→ TP1: 2746
→ TP2: 2743
→ TP3: 2737
→ TP4: 2730
SL: 2759

Комментарий автора к сигналу."""

LONG = """🟢 LONG

GOLD  | XAUUSD

ТОЧКА ВХОДА: 2781.6-2779 (жду вход)
🎯 ЦЕЛИ:
→ TP1: 2783.6
→ TP2: 2787
→ TP3: 2795
→ TP4: 2805
SL: 2775"""


def test_short_signal():
    [s] = parse_signals(SHORT)
    assert s.direction == "SELL"
    assert (s.entry_low, s.entry_high) == (2749, 2751)
    assert s.tps == [2746, 2743, 2737, 2730]
    assert s.sl == 2759
    assert s.note == "жду вход"


def test_long_signal_with_decimals_and_reversed_range():
    [s] = parse_signals(LONG)
    assert s.direction == "BUY"
    assert (s.entry_low, s.entry_high) == (2779, 2781.6)
    assert s.tps[0] == 2783.6
    assert s.near_edge == 2781.6


def test_two_signals_in_one_message():
    text = SHORT + "\n\n" + SHORT.replace("2749-2751", "2759-2761").replace("SL: 2759", "SL: 2768")
    sigs = parse_signals(text)
    assert len(sigs) == 2
    assert [s.block for s in sigs] == [0, 1]
    assert sigs[1].sl == 2768


def test_spelling_variants():
    text = """🔴 SHORT
GOLD  | XAUUSD
ТОЧКА ВХОДА: 2880-2890(лимитка)
🎯ЦЕЛИ:
→ TP1: 2877
→ TP 6: 2860
-TP7: 2835
SL: 2900"""
    [s] = parse_signals(text)
    assert s.tps == [2877, 2860, 2835]
    assert s.note == "лимитка"


def test_single_price_and_slash_entry():
    [a] = parse_signals(SHORT.replace("2749-2751 (жду вход)", "2446 (жду вход)"))
    assert a.entry_low == a.entry_high == 2446
    [b] = parse_signals(SHORT.replace("2749-2751", "2749/2751"))
    assert (b.entry_low, b.entry_high) == (2749, 2751)


def test_not_signals():
    rules = "🔴 SHORT / 🟢 LONG\nGOLD | XAUUSD\nТОЧКА ВХОДА: здесь пишется цена\n→ TP1\nSL: здесь пишется стоп"
    setup = "#GOLD\nИдея на день\nТОЧКА ВХОДА: 3023-3030\nПока смотрю в SHORT."
    assert parse_signals(rules) == []
    assert parse_signals(setup) == []
    assert parse_signals("TP1✅\nСтоп в б/у.") == []


def kinds(text):
    return [u.kind for u in parse_update(text)]


def test_updates():
    assert kinds("TP1✅ | Стоп в б/у (3023)") == ["be"]
    assert parse_update("Забрали TP1✅\nСтоп в б/у (3023)")[0].numbers == [3023]
    assert kinds("Лимитку снял") == ["cancel"]
    assert kinds("Отмена, цена не дошла до входа.") == ["cancel"]
    assert kinds("Закрою вручную 3043.") == ["close"]
    assert kinds("испарвил вход 2645-2647") == ["entry"]
    assert kinds("Переставил стоп за 2534.7 (вход был 2531)") == ["set_sl"]
    [u] = parse_update("Новые цели:\n→ TP1: 2441\n→ TP2: 2437")
    assert u.kind == "set_tps" and u.tps == {1: 2441, 2: 2437}


def test_breakeven_negations_are_ignored():
    assert kinds("TP1✅ | Стоп в б/у пока не двигаю.") == []
    assert kinds("Вторая часть закрылась в б/у.") == []
    assert kinds("Снова выбило в б/у.") == []
    assert kinds("TP1✅ | По-желанию стоп в безубыток.") == []
