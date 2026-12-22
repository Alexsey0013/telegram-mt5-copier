"""Главный цикл: читает канал через Telethon, передаёт сигналы в Trader,
шлёт уведомления и принимает ваши команды.

Команды (в чате уведомлений: «Избранное» или ваша группа; либо боту, если задан bot_token):
  /status    — открытые сигналы
  /pause     — не открывать новые сигналы
  /resume    — снова открывать
  /closeall  — закрыть все сделки программы и снять лимитки
  /be        — перевести все открытые сделки в безубыток
  /ok N, /no N — подтвердить или отклонить команду N
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from typing import Optional

from typing import Callable

from telethon import Button, TelegramClient, events, utils
from telethon.errors import SessionPasswordNeededError

from .models import Update
from .models import Signal
from .parser import looks_like_signal, parse_signals, parse_update
from .planner import check_signal
from .store import Store
from .trader import Trader

log = logging.getLogger(__name__)

LAST_SIGNAL_WINDOW = 6 * 3600   # обновление не ответом относится к сигналу не старше 6 ч
BE_PRICE_RANGE = 30.0           # число в «стоп в б/у (3023)» считаем уровнем, если оно в 30 $ от входа

KIND_RU = {
    "cancel": "снять лимитки", "close": "закрыть все сделки", "be": "стоп в безубыток",
    "set_sl": "перенести SL", "set_tps": "изменить цели", "entry": "перенести лимитки на новый вход",
    "edit": "применить правку сигнала", "open": "открыть сигнал",
}

# ответ автора, из которого видно, что по сигналу уже что-то произошло
_PROGRESS = re.compile(r"\bTP\s*\d[\d\s/]*[✅☑✔]|\d\s*TP\s*[✅☑✔]|\b(?:забрал|закрыл|выбил|лосс|стоп\w*\s+словил)\w*", re.I)


class LoginCancelled(Exception):
    pass


class ResolveError(Exception):
    pass


def console_ask(text: str, secret: bool = False) -> str:
    if secret:
        import getpass
        return getpass.getpass(text + " ")
    return input(text + " ")


async def list_dialogs(client: TelegramClient) -> list[tuple[str, str, int]]:
    """Все чаты аккаунта: (тип, название, id). id подходит для настроек."""
    rows = []
    async for d in client.iter_dialogs():
        kind = "канал" if d.is_channel and not d.is_group else "группа" if d.is_group else "личный"
        rows.append((kind, d.name, d.id))
    return rows


class App:
    def __init__(self, cfg, trader: Trader, store: Store):
        self.cfg = cfg
        self.trader = trader
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=1)  # все вызовы MT5 из одного потока
        tg = cfg.telegram
        # connection_retries=-1: переподключаться без ограничения (по умолчанию Telethon
        # сдаётся через ~5 минут, и копировщик останавливался)
        self.client = TelegramClient(tg.session, int(tg.api_id), tg.api_hash,
                                     connection_retries=-1, retry_delay=5, request_retries=3)
        self.bot: Optional[TelegramClient] = None
        self.owner_id: Optional[int] = None
        self.channel_id: Optional[int] = None
        self.paused = False
        self.notify_peer = "me"
        self.bot_peer = None
        self.monitor_task = None
        self.stopping = False
        self.outq: asyncio.Queue | None = None
        self.sender_task = None
        self.channel = None
        self.catch_lock = asyncio.Lock()
        self.synced = False       # пропущенные сообщения догружены

    # --- запуск ----------------------------------------------------------
    async def login(self, client: TelegramClient, ask: Callable[[str, bool], str]) -> None:
        """Вход в аккаунт. ask(вопрос, скрытый_ввод) спрашивает у пользователя
        (окно программы или консоль) и вызывается в отдельном потоке."""
        loop = asyncio.get_running_loop()

        async def prompt(text: str, secret: bool = False) -> str:
            answer = await loop.run_in_executor(None, ask, text, secret)
            if not answer:
                raise LoginCancelled()
            return answer.strip()

        await client.connect()
        if await client.is_user_authorized():
            return
        phone = await prompt("Номер телефона Telegram (например, +79991234567):")
        await client.send_code_request(phone)
        code = await prompt("Код из Telegram (придёт в приложение):")
        try:
            await client.sign_in(phone=phone, code=code)
        except SessionPasswordNeededError:
            password = await prompt("Пароль двухэтапной проверки (2FA):", True)
            await client.sign_in(password=password)

    async def run(self, ask: Callable[[str, bool], str] = console_ask) -> None:
        self.outq = asyncio.Queue()
        self.sender_task = asyncio.create_task(self.sender_loop())
        await self.login(self.client, ask)
        me = await self.client.get_me()
        self.owner_id = me.id
        channel = await self.resolve(self.cfg.telegram.channel, "Канал-источник")
        self.channel_id = channel.id
        self.channel = channel
        target = str(self.cfg.telegram.notify_chat or "").strip()
        self.notify_peer = await self.resolve(target, "Чат уведомлений") if target else "me"

        if self.cfg.telegram.bot_token:
            self.bot = TelegramClient(self.cfg.telegram.session + "_bot",
                                      int(self.cfg.telegram.api_id), self.cfg.telegram.api_hash,
                                      connection_retries=-1, retry_delay=5, request_retries=3)
            await self.bot.start(bot_token=self.cfg.telegram.bot_token)
            if self.notify_peer == "me":
                self.bot_peer = self.owner_id
            else:
                self.bot_peer = await self.bot.get_entity(utils.get_peer_id(self.notify_peer))
            self.bot.add_event_handler(self.on_command, events.NewMessage(from_users=self.owner_id, pattern=r"^/"))
            self.bot.add_event_handler(self.on_button, events.CallbackQuery())
        else:
            self.client.add_event_handler(
                self.on_command, events.NewMessage(chats=self.notify_peer, from_users=self.owner_id, pattern=r"^/"))

        self.client.add_event_handler(self.on_message, events.NewMessage(chats=channel))
        self.client.add_event_handler(self.on_edit, events.MessageEdited(chats=channel))

        await self.call(self.trader.broker.connect)
        await self.notify(f"▶️ Копировщик запущен. Канал: {getattr(channel, 'title', channel.id)}, "
                          f"режим: {self.cfg.mode}, лот {self.cfg.trading.lot_per_trade}, "
                          f"до {self.cfg.trading.max_trades_per_signal} сделок на сигнал.")
        try:
            await self.call(self.trader.reconcile)
        except Exception as exc:
            log.exception("ошибка сверки с MT5")
            await self.notify(f"❗ Не удалось сверить ордера с MT5: {exc}")
        self.monitor_task = asyncio.create_task(self.monitor_loop())
        watch_task = asyncio.create_task(self.watch_connection())
        await self.catch_up()
        try:
            # сопровождение сделок (monitor_loop) работает и без связи с Telegram;
            # если Telethon всё же отключился с ошибкой, подключаемся снова, пока не нажат «Стоп»
            while True:
                try:
                    await self.client.run_until_disconnected()
                except Exception as exc:
                    log.warning("Telegram отключился: %s", exc)
                if self.stopping:
                    break
                await asyncio.sleep(15)
                try:
                    await self.client.connect()
                except Exception as exc:
                    log.warning("переподключение к Telegram не удалось: %s", exc)
        finally:
            watch_task.cancel()
            self.monitor_task.cancel()
            self.sender_task.cancel()
            if self.bot:
                await self.bot.disconnect()

    async def stop(self) -> None:
        self.stopping = True
        try:
            await self.notify("⏹ Копировщик остановлен")
            await asyncio.wait_for(self.drain(), timeout=10)
        except Exception:
            pass
        finally:
            await self.client.disconnect()

    # --- связь с Telegram -----------------------------------------------
    async def watch_connection(self) -> None:
        """Пишет в журнал об обрыве и восстановлении связи, после восстановления
        догружает пропущенные сообщения канала."""
        lost_at = None
        while True:
            await asyncio.sleep(10)
            up = self.telegram_up()
            if not up and lost_at is None:
                lost_at = time.time()
                self.synced = False
                log.warning("Нет связи с Telegram. Переподключаюсь; сделки в MT5 сопровождаются дальше")
            elif up and lost_at is not None:
                minutes = (time.time() - lost_at) / 60
                lost_at = None
                log.info("Связь с Telegram восстановлена")
                await self.notify(f"🔌 Связь с Telegram восстановлена (обрыв ~{minutes:.0f} мин)")
                await self.catch_up()

    def telegram_up(self) -> bool:
        # is_connected() у Telethon остаётся True и во время переподключения,
        # поэтому смотрим на само соединение
        sender = getattr(self.client, "_sender", None)
        try:
            return bool(sender._transport_connected())
        except Exception:
            return self.client.is_connected()

    async def catch_up(self) -> None:
        """Обрабатывает сообщения канала, пришедшие, пока программа была без связи
        или выключена. При первом запуске только запоминает последнее сообщение."""
        if self.channel is None:
            return
        async with self.catch_lock:
            try:
                last = self.store.get_state("last_msg_id")
                if last is None:
                    async for m in self.client.iter_messages(self.channel, limit=1):
                        self.store.set_state("last_msg_id", m.id)
                    self.synced = True
                    return
                missed = [m async for m in self.client.iter_messages(
                    self.channel, min_id=int(last), limit=300, reverse=True)]
            except Exception as exc:
                log.warning("не удалось догрузить пропущенные сообщения: %s", exc)
                return
            self.synced = True
            if not missed:
                return
            await self.notify(f"🔁 Пропущено сообщений канала: {len(missed)}, обрабатываю")
            # сначала известны все сообщения, потом действуем: сигнал, который автор уже
            # отменил или отработал, не открываем вслепую
            for i, m in enumerate(missed):
                await self._handle(m, missed[i + 1:])

    # --- уведомления --------------------------------------------------------
    async def sender_loop(self) -> None:
        """Отправляет уведомления по очереди. При обрыве связи сообщения ждут,
        а сопровождение сделок не останавливается."""
        while True:
            text, buttons = await self.outq.get()
            while True:
                try:
                    if self.bot:
                        await asyncio.wait_for(self.bot.send_message(self.bot_peer, text, buttons=buttons), 30)
                    else:
                        await asyncio.wait_for(self.client.send_message(self.notify_peer, text), 30)
                    break
                except Exception as exc:
                    if self.stopping:
                        break
                    log.warning("уведомление не отправлено (%s), повторю", exc.__class__.__name__)
                    await asyncio.sleep(15)
            self.outq.task_done()

    async def drain(self) -> None:
        if self.outq is not None:
            await self.outq.join()

    async def resolve(self, ref, what: str):
        """Находит чат по id, @username, ссылке или точному названию."""
        text = str(ref).strip()
        if text.lower() in ("me", "избранное", "saved messages"):
            return "me"
        if text.lstrip("-").isdigit():
            wanted = int(text)
            async for d in self.client.iter_dialogs():
                if d.id == wanted or d.entity.id == abs(wanted):
                    return d.entity
            return await self.client.get_entity(wanted)
        if text.startswith("@") or text.startswith("https://t.me/"):
            return await self.client.get_entity(text)
        async for d in self.client.iter_dialogs():
            if d.name.strip() == text:
                return d.entity
        raise ResolveError(f"{what} «{text}» не найден среди ваших чатов. Посмотрите id на вкладке «Чаты».")

    # --- вспомогательное ------------------------------------------------
    async def call(self, fn, *args):
        """Выполняет метод Trader/брокера в рабочем потоке и рассылает накопленные сообщения."""
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self.pool, fn, *args)
        finally:
            await self.flush()

    async def flush(self) -> None:
        while self.trader.outbox:
            await self.notify(self.trader.outbox.pop(0))

    async def notify(self, text: str, buttons=None) -> None:
        """Ставит уведомление в очередь и сразу возвращается: торговля не ждёт Telegram."""
        if self.outq is None:  # не запущено (тесты): отправить сразу
            try:
                if self.bot:
                    await self.bot.send_message(self.bot_peer, text, buttons=buttons)
                else:
                    await self.client.send_message(self.notify_peer, text)
            except Exception:
                log.exception("не удалось отправить уведомление")
            return
        if self.outq.qsize() > 300:          # долгий обрыв: старые уведомления выбрасываем
            self.outq.get_nowait()
            self.outq.task_done()
        self.outq.put_nowait((text, buttons))

    async def manual(self, sig, market: bool) -> str:
        """Ручной вход из окна программы. Возвращает текст ошибки или пустую строку."""
        return await self.call(self.trader.open_manual, sig, market)

    async def monitor_loop(self) -> None:
        while True:
            try:
                await self.call(self.trader.monitor)
            except Exception as exc:
                log.exception("ошибка сопровождения")
                self.store.event("error", f"monitor: {exc}")
                await asyncio.sleep(10)
            await asyncio.sleep(1)

    # --- сообщения канала ---------------------------------------------
    async def on_message(self, event) -> None:
        # Сначала пропущенные сообщения, потом новое: иначе last_msg_id уйдёт вперёд и они потеряются
        if self.channel is not None and not self.synced and self.store.get_state("last_msg_id") is not None:
            await self.catch_up()
        async with self.catch_lock:
            await self._handle(event.message, [], remember=self.synced or self.channel is None)

    def _aftermath(self, msg_id: int, later: list) -> tuple[bool, str]:
        """Что автор написал о сигнале позже (для догрузки): (отменён, цитата)."""
        chain = {msg_id}
        for m in later:
            if m.reply_to_msg_id not in chain:
                continue
            chain.add(m.id)
            text = m.raw_text or ""
            quote = text.strip().replace("\n", " ")[:100]
            if any(u.kind == "cancel" and not u.unsure for u in parse_update(text)):
                return True, quote
            if _PROGRESS.search(text) or any(u.kind in ("close", "be", "cancel") for u in parse_update(text)):
                return False, quote
        return False, ""

    async def _open(self, msg_id: int, sig: Signal, age: float, retry: bool = False) -> None:
        """Открывает сигнал или, если он сомнительный, спрашивает владельца."""
        try:
            doubt = await self.call(lambda: self.trader.open_signal(msg_id, sig, age, retry=retry))
        except Exception as exc:
            log.exception("ошибка открытия сигнала")
            await self.notify(f"❗ Ошибка при открытии сигнала #{msg_id}: {exc}")
            return
        if doubt:
            row = self.store.find_signal(msg_id, sig.block)
            await self.ask(row, {"kind": "open", "posted": round(time.time() - age),
                                 "signal": asdict(Store.to_signal(row))}, f"⚠️ {doubt}")

    async def _handle(self, msg, later: list, remember: bool = True) -> None:
        # одно и то же сообщение может прийти и событием, и при догрузке после обрыва
        last = int(self.store.get_state("last_msg_id", "0"))
        if msg.id <= last:
            return
        if remember:             # догрузка не удалась: оставляем место, с которого её повторить
            self.store.set_state("last_msg_id", msg.id)
        text = msg.raw_text or ""
        root = None
        if msg.reply_to_msg_id is not None:
            root = self.store.link(msg.id, msg.reply_to_msg_id)
        age = time.time() - msg.date.timestamp()
        signals = parse_signals(text)
        if signals:
            if self.paused:
                for sig in signals:
                    self.store.add_signal(msg.id, sig, "rejected", "пауза")
                await self.notify(f"⏸ Пауза: сигнал #{msg.id} не открывается")
                return
            cancelled, quote = self._aftermath(msg.id, later)
            if cancelled:
                for sig in signals:
                    self.store.add_signal(msg.id, sig, "rejected", "отменён в канале")
                await self.notify(f"⛔ Пропущенный сигнал #{msg.id} автор уже отменил: «{quote}». Не открываю")
                return
            for sig in signals:
                if quote:
                    sig.doubt = "; ".join(x for x in (sig.doubt, f"сигнал пропущен, а в канале уже написали: «{quote}»") if x)
                await self._open(msg.id, sig, age)
            return
        if looks_like_signal(text):
            await self.notify(f"⚠️ Сообщение #{msg.id} похоже на сигнал, но разобрать его не удалось. "
                              f"Сделки не открыты, проверьте канал:\n{text.strip()[:300]}")

        updates = parse_update(text)
        if not updates:
            return
        replied = root is not None
        if replied:
            # автор часто отвечает на своё же «TP1✅»: идём по цепочке до сигнала
            rows = self.store.signals_by_msg(root)
            if any(u.kind in ("cancel", "close") and not u.unsure for u in updates):
                for r in self.store.signals_by_msg(root, ("waiting", "asked")):
                    self.trader.drop_waiting(r["id"], "отменён в канале")
                    await self.notify(f"⛔ Сигнал #{r['msg_id']} ещё не открыт, а автор его отменил. Не открываю")
        else:
            last = self.store.last_active_signal(LAST_SIGNAL_WINDOW)
            rows = [last] if last else []
            # «закрыть» и новый SL без ответа на сигнал слишком часто оказываются
            # рассуждениями о рынке, поэтому учитываются только ответом на сигнал
            updates = [u for u in updates if u.kind not in ("close", "set_sl")]
        for row in rows:
            for upd in updates:
                await self.handle_update(row, upd, replied, text)

    async def handle_update(self, row, upd: Update, replied: bool, text: str) -> None:
        m = self.cfg.management
        sig = Store.to_signal(row)
        payload: dict = {"kind": upd.kind}
        if upd.kind == "be":
            payload["price"] = self.be_level(sig, upd.numbers)
        elif upd.kind == "set_sl":
            payload["price"] = upd.price
        elif upd.kind == "set_tps":
            good, bad = self.trader.check_tps(sig, upd.tps)
            if not good:           # «TP1: 30 пунктов забрали» — это не новая цель
                log.info("цели из сообщения не похожи на цены: %s", "; ".join(bad))
                return
            now = {sig.tp_num(i): tp for i, tp in enumerate(sig.tps)}
            good = {k: v for k, v in good.items() if now.get(k) != v}
            if not good:           # цели те же, что и были
                return
            payload["tps"] = {str(k): v for k, v in good.items()}
        elif upd.kind == "entry":
            payload["entry"] = list(upd.entry)
        if upd.kind == "set_sl" and self.trader.sl_problem(sig, upd.price):
            await self.notify(f"⚠️ Сигнал #{row['msg_id']}: {self.trader.sl_problem(sig, upd.price)}, "
                              f"похоже на опечатку. Стоп не меняю")
            return

        auto = replied and not upd.unsure and (
            (upd.kind == "cancel" and m.auto_cancel)
            or (upd.kind == "be" and m.follow_channel_be)
            or (upd.kind not in ("cancel", "be") and not m.confirm_other_updates)
        )
        quote = text.strip().replace("\n", " ")[:150]
        if auto and upd.kind == "be" and self.trader.holds_be(row["id"]):
            await self.notify(f"📨 Сигнал #{row['msg_id']}: в канале «{quote}»\n→ придержал до TP2: включён стоп "
                              f"за дальнюю лимитку. Перевести сейчас: /be (все сделки программы)")
            return
        if auto:
            result = await self.call(self.trader.apply, row["id"], payload)
            await self.notify(f"📨 Сигнал #{row['msg_id']}: в канале «{quote}»\n→ {KIND_RU[upd.kind]}: {result}")
            self.store.event("update", f"{payload} -> {result}", row["msg_id"])
        else:
            await self.ask(row, payload, f"в канале «{quote}»")

    @staticmethod
    def be_level(sig: Signal, numbers: list[float]) -> Optional[float]:
        """Уровень безубытка из сообщения: первое число рядом со входом, которое не цель.
        Нет такого — None, тогда стоп ставится от цены открытия каждой сделки."""
        for x in numbers:
            if abs(x - sig.entry_mid) > BE_PRICE_RANGE or x in sig.tps:
                continue
            nearest_tp = min(sig.tps, key=lambda tp: abs(tp - sig.near_edge))
            if abs(x - sig.near_edge) <= abs(x - nearest_tp) or sig.entry_low <= x <= sig.entry_high:
                return x
        return None

    async def ask(self, row, payload: dict, why: str) -> None:
        if self.store.pending_action(row["id"], payload):
            return
        aid = self.store.add_action(row["id"], payload)
        text = (f"❓ Сигнал #{row['msg_id']}: {why}\n"
                f"Предлагаю: {KIND_RU[payload['kind']]} {self._details(payload)}")
        if self.bot:
            await self.notify(text, buttons=[[Button.inline("Выполнить", f"ok:{aid}".encode()),
                                              Button.inline("Отклонить", f"no:{aid}".encode())]])
        else:
            await self.notify(text + f"\nОтветьте сюда: /ok {aid} или /no {aid}")

    @staticmethod
    def _details(payload: dict) -> str:
        if payload["kind"] == "set_tps":
            return ", ".join(f"TP{k}={v}" for k, v in payload["tps"].items())
        if payload["kind"] in ("set_sl", "be") and payload.get("price"):
            return f"на {payload['price']}"
        if payload["kind"] == "entry":
            return f"{payload['entry'][0]}-{payload['entry'][1]}"
        if payload["kind"] in ("edit", "open"):
            s = payload["signal"]
            return f"вход {s['entry_low']}-{s['entry_high']}, SL {s['sl']}, цели {', '.join(map(str, s['tps']))}"
        return ""

    async def on_edit(self, event) -> None:
        async with self.catch_lock:
            msg = event.message
            # возраст считаем от публикации: правка старого поста не делает сигнал свежим
            age = time.time() - msg.date.timestamp()
            for sig in parse_signals(msg.raw_text or ""):
                await self._edited(msg.id, sig, age)

    async def _edited(self, msg_id: int, sig: Signal, age: float) -> None:
        def key(s: Signal):
            return s.direction, s.entry_low, s.entry_high, s.sl, s.tps

        expired = age > self.cfg.entry.limit_ttl_hours * 3600
        row = self.store.find_signal(msg_id, sig.block)
        if row is None:
            if expired:
                log.info("правка старого сообщения #%s, пропускаю", msg_id)
            elif self.paused:
                self.store.add_signal(msg_id, sig, "rejected", "пауза")
                await self.notify(f"⏸ Пауза: сигнал #{msg_id} не открывается")
            else:
                await self._open(msg_id, sig, age)
            return
        old = Store.to_signal(row)
        if key(old) == key(sig) or row["status"] == "done":
            return
        if row["status"] == "active":
            check = check_signal(sig, self.cfg.checks)
            if not check.ok:
                await self.notify(f"⚠️ Сигнал #{msg_id}: автор изменил пост, но {check.reason}. Правку не применяю")
            elif sig.direction != old.direction:
                await self.ask(row, {"kind": "close"}, "автор сменил направление. Новый сигнал сам не откроется")
            else:
                await self.ask(row, self.trader.signal_payload(sig), "автор отредактировал сигнал")
            return
        if row["status"] == "waiting":           # ждёт открытия рынка: откроется уже исправленным
            self.store.set_signal(row["id"], data=sig)
            await self.notify(f"✏️ Сигнал #{msg_id} ждёт открытия рынка, правка автора учтена")
            return
        # ещё не открыт: отклонён или ждёт ответа владельца
        if expired or self.paused:
            return
        if check_signal(old, self.cfg.checks).ok:     # отклонён не из-за опечатки: решает владелец
            sig.doubt = "; ".join(x for x in (sig.doubt, f"раньше сигнал не открыли ({row['reason']}), автор его изменил") if x)
        await self._open(msg_id, sig, age, retry=True)

    # --- ваши команды ----------------------------------------------------
    async def resolve_action(self, aid: int, ok: bool) -> str:
        action = self.store.action(aid)
        if action is None or action["status"] != "pending":
            return f"Команды {aid} нет или она уже обработана"
        if not ok:
            self.store.set_action(aid, "rejected")
            if json.loads(action["payload"])["kind"] == "open":
                self.trader.drop_waiting(action["signal_id"], "отклонён владельцем")
            return f"Команда {aid} отклонена"
        result = await self.call(self.trader.apply, action["signal_id"], json.loads(action["payload"]))
        self.store.set_action(aid, "done")
        return f"Команда {aid}: {result}"

    async def on_button(self, event) -> None:
        if event.sender_id != self.owner_id:
            return
        kind, _, aid = event.data.decode().partition(":")
        reply = await self.resolve_action(int(aid), kind == "ok")
        await event.answer(reply[:190])
        await self.notify(reply)

    async def on_command(self, event) -> None:
        parts = (event.raw_text or "").split()
        cmd = parts[0].lower()
        if cmd in ("/ok", "/no") and len(parts) > 1 and parts[1].isdigit():
            await self.notify(await self.resolve_action(int(parts[1]), cmd == "/ok"))
        elif cmd == "/pause":
            self.paused = self.trader.paused = True
            await self.notify("⏸ Новые сигналы не открываются. /resume — снова открывать")
        elif cmd == "/resume":
            self.paused = self.trader.paused = False
            await self.notify("▶️ Новые сигналы снова открываются")
        elif cmd == "/closeall":
            total = await self.call(self.trader.close_everything)
            await self.notify(f"🛑 Закрыто позиций и снято лимиток: {total}")
        elif cmd == "/be":
            await self.call(self.trader.breakeven_everything)
        elif cmd == "/status":
            rows = self.store.active_signals()
            lines = [f"Режим {self.cfg.mode}{', пауза' if self.paused else ''}. Активных сигналов: {len(rows)}"]
            for r in rows:
                s = Store.to_signal(r)
                lines.append(f"#{r['msg_id']}: {'LONG' if s.is_buy else 'SHORT'} SL {s.sl}, "
                             f"безубыток {'да' if r['be_done'] else 'нет'}"
                             + (", стоп за дальней лимиткой до TP2" if self.store.get_state(f"far:{r['id']}") else ""))
            await self.notify("\n".join(lines))
