"""Запуск копировщика сигналов Telegram -> MetaTrader 5.

  python run.py                     запустить (настройки в config.yaml)
  python run.py --list-channels     показать ваши каналы и их id
  python run.py --check             проверить связь с MT5: счёт, символ, спред
  python run.py --parse файл.txt    показать, как программа понимает текст сообщения
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from copier.config import load_config


def setup_logging(path: str) -> None:
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    file_handler = RotatingFileHandler(path, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    file_handler.setFormatter(fmt)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    root.addHandler(file_handler)
    root.addHandler(console)
    logging.getLogger("telethon").setLevel(logging.WARNING)


def cmd_parse(path: str) -> None:
    from copier.parser import parse_signals, parse_update
    text = Path(path).read_text(encoding="utf-8")
    signals = parse_signals(text)
    for s in signals:
        print("СИГНАЛ:", s)
    if not signals:
        print("Обновления:", parse_update(text) or "нет")


def cmd_check(cfg) -> None:
    from copier.broker import check_report
    print(check_report(cfg.mt5, cfg.trading.lot_per_trade))


async def cmd_list_channels(cfg) -> None:
    from telethon import TelegramClient
    tg = cfg.telegram
    async with TelegramClient(tg.session, int(tg.api_id), tg.api_hash) as client:
        async for d in client.iter_dialogs():
            if d.is_channel:
                print(f"{d.id}\t{d.name}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--list-channels", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--parse")
    args = ap.parse_args()

    if args.parse:
        return cmd_parse(args.parse)
    cfg = load_config(args.config)
    if args.check:
        return cmd_check(cfg)
    if args.list_channels:
        return asyncio.run(cmd_list_channels(cfg))

    setup_logging(cfg.logging.file)
    from copier.app import App
    from copier.broker import MT5Broker
    from copier.store import Store
    from copier.trader import Trader

    store = Store(cfg.logging.db)
    broker = MT5Broker(cfg.mt5, dry=cfg.mode == "dry")
    trader = Trader(cfg, broker, store)
    app = App(cfg, trader, store)
    try:
        asyncio.run(app.run())
    except KeyboardInterrupt:
        pass
    finally:
        broker.shutdown()


if __name__ == "__main__":
    main()
