"""Запуск копировщика в фоновом потоке, чтобы окно программы не зависало."""
from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace
from typing import Callable, Optional

from telethon import TelegramClient

from .app import App, list_dialogs

log = logging.getLogger(__name__)

Ask = Callable[[str, bool], str]


class Runner:
    def __init__(self):
        self.thread: Optional[threading.Thread] = None
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.app: Optional[App] = None
        self.broker = None

    @property
    def running(self) -> bool:
        return self.thread is not None and self.thread.is_alive()

    def start(self, cfg, ask: Ask, on_stopped: Callable[[Optional[str]], None]) -> None:
        if self.running:
            return

        def work():
            error = None
            self.loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self.loop)
            try:
                from .broker import MT5Broker
                from .store import Store
                from .trader import Trader
                store = Store(cfg.logging.db)
                self.broker = MT5Broker(cfg.mt5, dry=cfg.mode == "dry")
                trader = Trader(cfg, self.broker, store)
                self.app = App(cfg, trader, store)
                self.loop.run_until_complete(self.app.run(ask))
            except Exception as exc:  # ошибку показываем в окне
                log.exception("копировщик остановлен из-за ошибки")
                error = str(exc) or exc.__class__.__name__
            finally:
                try:
                    if self.broker is not None:
                        self.broker.shutdown()
                except Exception:
                    pass
                self.loop.close()
                self.app = None
                on_stopped(error)

        self.thread = threading.Thread(target=work, name="copier", daemon=True)
        self.thread.start()

    def _submit(self, coro, timeout: float = 60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def stop(self) -> None:
        if self.running and self.app:
            try:
                self._submit(self.app.stop(), timeout=15)
            except Exception:
                log.exception("ошибка при остановке")

    def command(self, text: str) -> None:
        """Та же команда, что в Telegram: /pause, /resume, /closeall, /status."""
        if self.running and self.app:
            self._submit(self.app.on_command(SimpleNamespace(raw_text=text)), timeout=120)

    def manual(self, sig, market: bool) -> str:
        if not (self.running and self.app):
            return "сначала нажмите «Старт»"
        return self._submit(self.app.manual(sig, market), timeout=120)

    def dialogs(self, cfg, ask: Ask) -> list[tuple[str, str, int]]:
        """Список чатов. Если копировщик работает, берём его подключение,
        иначе подключаемся отдельно (файл сессии один на двоих)."""
        if self.running and self.app and self.app.owner_id:
            return self._submit(list_dialogs(self.app.client))

        async def once():
            tg = cfg.telegram
            client = TelegramClient(tg.session, int(tg.api_id), tg.api_hash)
            helper = App.__new__(App)  # нужен только метод login
            try:
                await App.login(helper, client, ask)
                return await list_dialogs(client)
            finally:
                await client.disconnect()

        return asyncio.run(once())
