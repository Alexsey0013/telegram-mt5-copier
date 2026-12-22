"""Настройки: значения по умолчанию встроены в программу, ваши лежат в config.yaml."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

DEFAULT_YAML = r'''
# Настройки копировщика. Скопируйте этот файл в config.yaml и заполните.

telegram:
  api_id: 0                 # с https://my.telegram.org -> API development tools
  api_hash: ""
  session: "tg2mt5"         # имя файла сессии (tg2mt5.session), не передавайте его никому
  channel: ""               # название канала, @username или числовой id (см. python run.py --list-channels)
  notify_chat: ""           # куда слать уведомления и где принимать команды: название или id чата/группы.
                            # Пусто = «Избранное» (Saved Messages).
  bot_token: ""             # необязательно: токен своего бота от @BotFather (уведомления со звуком и кнопками).
                            # Если задан, бот пишет в notify_chat (бот должен быть в этой группе) или вам в личку.

mt5:
  path: ""                  # путь к terminal64.exe, если терминалов несколько; иначе пусто
  login: 0                  # 0 = использовать счёт, на котором уже вошли в терминале
  password: ""
  server: ""
  symbol: "XAUUSD"
  magic: 770077             # метка сделок программы; чужие и ручные сделки программа не трогает

mode: "dry"                 # dry = только журнал, без ордеров; live = торговать

trading:
  lot_per_trade: 0.01       # объём каждой сделки
  max_trades_per_signal: 4  # сделок на сигнал: TP1..TP4, дальние цели отбрасываются
  max_risk_pct: 10          # если убыток по стопу больше X% баланса, число сделок уменьшается
  max_active_signals: 2     # больше одновременно открытых сигналов не берём
  daily_loss_limit_pct: 10  # после такого дневного убытка новые сигналы не открываются
  fresh_signal_minutes: 60  # сигнал моложе этого — свежий: ставим лимитку, даже если цена уже за TP1.
                            # старше — берём, только если цена ещё не за TP1; старше срока лимиток — пропуск

entry:
  chase_tolerance: 1.0      # насколько $ цена может уйти из зоны в сторону целей для входа по рынку
  outside_zone: "limit"     # если ушла дальше: limit = лимитки на границе зоны, skip = пропустить
  split_entries: true       # TP1-2 на ближней границе зоны, TP3-4 в середине, TP5+ на дальней; false = все на ближней
  limit_ttl_hours: 4        # неисполненные лимитки удаляются через столько часов
  max_away_sl_multiple: 3   # цена ушла от зоны в сторону целей дальше N × размер стопа = пропуск (0 = не проверять)
  deviation_points: 30      # допустимое проскальзывание рыночного ордера, в пунктах
  max_spread_points: 50     # при спреде больше ждём до 60 секунд, потом пропускаем

checks:
  max_sl_distance: 40       # SL дальше от входа = опечатка, сигнал отклоняется
  ask_sl_distance: 20       # SL дальше этого, но ближе max_sl_distance: сначала спросить (0 = не спрашивать)
  max_tp_distance: 100      # цель дальше от входа = опечатка, эта цель отбрасывается
  max_entry_width: 15       # зона входа шире = опечатка, сигнал отклоняется

management:
  breakeven_after_tp1: true # после TP1 перенести SL остальных сделок в безубыток
  cancel_limits_after_tp1: true  # после TP1 снять неисполненные лимитки этого же сигнала (другие сигналы не трогаются)
  breakeven_offset: 0.2     # запас в $ от цены открытия (на спред и комиссию)
  far_stop_after_tp1: false # галочка на вкладке «Работа»: на TP1 стоп уходит за самую дальнюю лимитку сигнала,
                            # безубыток и снятие оставшихся лимиток этого сигнала — на TP2
  far_stop_offset: 1.0      # на сколько $ за дальней лимиткой ставить этот стоп
  follow_channel_be: true   # выполнять «стоп в б/у» из канала сразу (не дожидаясь TP1)
  auto_cancel: true         # «убрал лимитку», «отмена» в ответ на сигнал — снимать лимитки сразу
  confirm_other_updates: true  # новые TP, «закрыть», новый SL, правка сигнала — только после вашего подтверждения
  close_before_weekend: true
  weekend_close_time: "23:00"  # пятница, время компьютера

logging:
  db: "tg2mt5.sqlite"
  file: "tg2mt5.log"
'''

DEFAULTS: dict = yaml.safe_load(DEFAULT_YAML)


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for key, value in (override or {}).items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


class Config(dict):
    """Словарь с доступом через точку: cfg.trading.lot_per_trade.
    Вложенные разделы сами являются Config, поэтому изменения попадают в исходный словарь."""

    def __init__(self, data: dict):
        super().__init__({k: Config(v) if isinstance(v, dict) and not isinstance(v, Config) else v
                          for k, v in data.items()})

    def __getattr__(self, name: str) -> Any:
        try:
            return self[name]
        except KeyError as exc:
            raise AttributeError(name) from exc

    def plain(self) -> dict:
        return {k: v.plain() if isinstance(v, Config) else v for k, v in self.items()}


def validate(cfg: Config) -> None:
    if cfg.mode not in ("dry", "live"):
        raise ValueError("mode должен быть dry или live")
    if cfg.entry.outside_zone not in ("limit", "skip"):
        raise ValueError("entry.outside_zone должен быть limit или skip")
    if int(cfg.trading.max_trades_per_signal) < 1:
        raise ValueError("сделок на сигнал должно быть не меньше 1")
    if float(cfg.trading.lot_per_trade) <= 0:
        raise ValueError("лот должен быть больше 0")
    if float(cfg.management.far_stop_offset) < 0:
        raise ValueError("отступ стопа за дальней лимиткой не может быть меньше 0")


def load_config(path: str | Path) -> Config:
    path = Path(path)
    user = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    user = user or {}
    (user.get("trading") or {}).pop("max_signal_age_sec", None)  # старая настройка, заменена fresh_signal_minutes
    cfg = Config(_merge(DEFAULTS, user))
    validate(cfg)
    return cfg


def save_config(cfg: Config, path: str | Path) -> None:
    validate(cfg)
    Path(path).write_text(
        "# Настройки tg2mt5. Удобнее менять во вкладке «Настройки» программы.\n"
        + yaml.safe_dump(cfg.plain(), allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
