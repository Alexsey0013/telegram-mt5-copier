"""tg2mt5 — окно программы: запуск копировщика, настройки, список чатов."""
from __future__ import annotations

import logging
import os
import queue
import sys
import threading
import tkinter as tk
from logging.handlers import RotatingFileHandler
from pathlib import Path
from tkinter import messagebox, simpledialog, ttk

# файлы (config.yaml, сессия, журнал) лежат рядом с exe или со скриптом
BASE = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent
os.chdir(BASE)

from copier.config import Config, load_config, save_config  # noqa: E402
from copier.runner import Runner  # noqa: E402

CONFIG = BASE / "config.yaml"
APP_TITLE = "tg2mt5 — копировщик сигналов Telegram → MT5"

# (раздел, ключ, подпись, тип, варианты/подсказка)
FIELDS = [
    ("Telegram", None, None, None, None),
    ("telegram", "api_id", "API ID", "int", "с my.telegram.org → API development tools"),
    ("telegram", "api_hash", "API hash", "secret", ""),
    ("telegram", "channel", "Канал-источник сигналов", "str", "название или id (вкладка «Чаты»)"),
    ("telegram", "notify_chat", "Чат для уведомлений", "str", "название или id; пусто = «Избранное»"),
    ("telegram", "bot_token", "Токен бота (необязательно)", "secret", "для уведомлений со звуком и кнопками"),
    ("Режим", None, None, None, None),
    ("", "mode", "Режим работы", "choice", ["dry", "live"]),
    ("Сделки", None, None, None, None),
    ("trading", "lot_per_trade", "Лот на каждую сделку", "float", ""),
    ("trading", "max_trades_per_signal", "Сделок на сигнал (TP1…TPn)", "int", "дальние цели отбрасываются"),
    ("trading", "max_risk_pct", "Макс. убыток сигнала по стопу, % баланса", "float", "иначе сделок меньше"),
    ("trading", "max_active_signals", "Одновременно открытых сигналов", "int", ""),
    ("trading", "daily_loss_limit_pct", "Дневной лимит убытка, % баланса", "float", ""),
    ("trading", "fresh_signal_minutes", "Сигнал свежий, если ему меньше, минут", "int", "старый берём, только если цена не за TP1"),
    ("Вход", None, None, None, None),
    ("entry", "chase_tolerance", "Вход по рынку, если цена ушла из зоны не больше, $", "float", ""),
    ("entry", "outside_zone", "Если ушла дальше", "choice", ["limit", "skip"]),
    ("entry", "split_entries", "Распределять входы по зоне (TP1-2 край, TP3-4 середина, TP5+ дальний край)", "bool", ""),
    ("entry", "limit_ttl_hours", "Снимать неисполненные лимитки через, часов", "float", ""),
    ("entry", "deviation_points", "Допустимое проскальзывание, пунктов", "int", ""),
    ("entry", "max_away_sl_multiple", "Пропуск, если цена ушла от зоны дальше N × стоп", "float", "0 = не проверять"),
    ("entry", "max_spread_points", "Максимальный спред, пунктов", "int", ""),
    ("Защита от опечаток", None, None, None, None),
    ("checks", "max_sl_distance", "SL не дальше от входа, $", "float", ""),
    ("checks", "ask_sl_distance", "Спросить, если SL дальше от входа, $", "float", "0 = не спрашивать"),
    ("checks", "max_tp_distance", "Цель не дальше от входа, $", "float", ""),
    ("checks", "max_entry_width", "Зона входа не шире, $", "float", ""),
    ("Сопровождение", None, None, None, None),
    ("management", "breakeven_after_tp1", "Безубыток после TP1", "bool", ""),
    ("management", "cancel_limits_after_tp1", "После TP1 снимать оставшиеся лимитки этого сигнала", "bool", "другие сигналы не трогаются"),
    ("management", "breakeven_offset", "Запас безубытка от цены открытия, $", "float", ""),
    ("management", "far_stop_offset", "Стоп за дальнюю лимитку: отступ, $", "float", "для галочки на вкладке «Работа»"),
    ("management", "follow_channel_be", "Выполнять «стоп в б/у» из канала сразу", "bool", ""),
    ("management", "auto_cancel", "Снимать лимитки по «убрал лимитку» сразу", "bool", ""),
    ("management", "confirm_other_updates", "Прочие команды канала — только после /ok", "bool", ""),
    ("management", "close_before_weekend", "Закрывать сделки в пятницу", "bool", ""),
    ("management", "weekend_close_time", "Время закрытия в пятницу (ЧЧ:ММ)", "str", "время компьютера"),
    ("MetaTrader 5", None, None, None, None),
    ("mt5", "symbol", "Символ", "str", ""),
    ("mt5", "path", "Путь к terminal64.exe", "str", "пусто = запущенный терминал"),
    ("mt5", "login", "Логин счёта", "int", "0 = счёт, открытый в терминале"),
    ("mt5", "password", "Пароль счёта", "secret", ""),
    ("mt5", "server", "Сервер", "str", ""),
    ("mt5", "magic", "Метка сделок (magic)", "int", "чужие сделки программа не трогает"),
]


class QueueLogHandler(logging.Handler):
    def __init__(self, q: queue.Queue):
        super().__init__()
        self.q = q

    def emit(self, record: logging.LogRecord) -> None:
        self.q.put(self.format(record))


class Gui:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.runner = Runner()
        self.log_q: queue.Queue = queue.Queue()
        self.ask_q: queue.Queue = queue.Queue()
        self.cfg: Config = load_config(CONFIG)
        self.run_cfg: Config | None = None      # настройки, с которыми запущен копировщик
        self.vars: dict[tuple[str, str], tk.Variable] = {}
        self.paused = False

        root.title(APP_TITLE)
        root.geometry("1000x680")
        root.minsize(760, 520)
        self._setup_logging()

        nb = ttk.Notebook(root)
        nb.pack(fill="both", expand=True, padx=8, pady=8)
        self.tab_work = ttk.Frame(nb, padding=8)
        self.tab_cfg = ttk.Frame(nb, padding=8)
        self.tab_chats = ttk.Frame(nb, padding=8)
        nb.add(self.tab_work, text="Работа")
        nb.add(self.tab_cfg, text="Настройки")
        nb.add(self.tab_chats, text="Чаты")
        self.nb = nb
        self._build_work()
        self._build_cfg()
        self._build_chats()

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        root.after(100, self._poll)

    # --- журнал ------------------------------------------------------------
    def _setup_logging(self) -> None:
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%d.%m %H:%M:%S")
        root_log = logging.getLogger()
        root_log.setLevel(logging.INFO)
        fh = RotatingFileHandler(self.cfg.logging.file, maxBytes=5_000_000, backupCount=5, encoding="utf-8")
        fh.setFormatter(fmt)
        qh = QueueLogHandler(self.log_q)
        qh.setFormatter(fmt)
        root_log.addHandler(fh)
        root_log.addHandler(qh)
        logging.getLogger("telethon").setLevel(logging.WARNING)

    def _poll(self) -> None:
        while not self.log_q.empty():
            line = self.log_q.get_nowait()
            self.log.configure(state="normal")
            self.log.insert("end", line + "\n")
            if int(self.log.index("end-1c").split(".")[0]) > 3000:
                self.log.delete("1.0", "500.0")
            self.log.see("end")
            self.log.configure(state="disabled")
        while not self.ask_q.empty():
            text, secret, holder, done = self.ask_q.get_nowait()
            holder.append(simpledialog.askstring("Вход в Telegram", text, parent=self.root,
                                                 show="*" if secret else None) or "")
            done.set()
        self.root.after(200, self._poll)

    def ask(self, text: str, secret: bool = False) -> str:
        """Вызывается из фонового потока: показывает окно ввода и ждёт ответ."""
        holder: list[str] = []
        done = threading.Event()
        self.ask_q.put((text, secret, holder, done))
        done.wait()
        return holder[0]

    # --- вкладка «Работа» --------------------------------------------------
    def _build_work(self) -> None:
        bar = ttk.Frame(self.tab_work)
        bar.pack(fill="x")
        self.btn_start = ttk.Button(bar, text="▶ Старт", command=self.start)
        self.btn_stop = ttk.Button(bar, text="■ Стоп", command=self.stop, state="disabled")
        self.btn_pause = ttk.Button(bar, text="⏸ Пауза", command=self.toggle_pause, state="disabled")
        self.btn_close = ttk.Button(bar, text="Закрыть все сделки", command=self.close_all, state="disabled")
        self.btn_be = ttk.Button(bar, text="Перевести в б/у", command=self.breakeven_all, state="disabled")
        self.btn_status = ttk.Button(bar, text="Статус в Telegram", command=lambda: self._cmd("/status"), state="disabled")
        self.btn_check = ttk.Button(bar, text="Проверить MT5", command=self.check_mt5)
        for b in (self.btn_start, self.btn_stop, self.btn_pause, self.btn_close, self.btn_be, self.btn_status, self.btn_check):
            b.pack(side="left", padx=(0, 6))
        self.status = tk.StringVar(value="Остановлен")
        ttk.Label(self.tab_work, textvariable=self.status, font=("Segoe UI", 11, "bold")).pack(anchor="w", pady=(10, 4))
        self.summary = tk.StringVar()
        ttk.Label(self.tab_work, textvariable=self.summary, foreground="#555").pack(anchor="w", pady=(0, 6))
        self._update_summary()
        self.far_stop = tk.BooleanVar(value=bool(self.cfg.management.far_stop_after_tp1))
        ttk.Checkbutton(self.tab_work, variable=self.far_stop, command=self.toggle_far_stop,
                        text="На TP1 стоп за самую дальнюю лимитку, на TP2 безубыток и снятие лимиток сигнала"
                        ).pack(anchor="w", pady=(0, 6))

        frame = ttk.Frame(self.tab_work)
        frame.pack(fill="both", expand=True)
        self._build_manual(frame)
        self.log = tk.Text(frame, wrap="word", state="disabled", font=("Consolas", 9))
        sb = ttk.Scrollbar(frame, command=self.log.yview)
        self.log.configure(yscrollcommand=sb.set)
        self.log.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _build_manual(self, parent) -> None:
        """Панель ручного входа справа от журнала."""
        box = ttk.LabelFrame(parent, text=" Ручной вход ", padding=8)
        box.pack(side="right", fill="y", padx=(8, 0))
        self.m_entry = tk.StringVar()
        self.m_sl = tk.StringVar()
        self.m_tps = [tk.StringVar() for _ in range(4)]
        self.m_market = tk.BooleanVar(value=False)

        def row(r, text, var, hint=""):
            ttk.Label(box, text=text).grid(row=r, column=0, sticky="w", pady=2)
            ttk.Entry(box, textvariable=var, width=14).grid(row=r, column=1, sticky="w", pady=2)
            if hint:
                ttk.Label(box, text=hint, foreground="#777").grid(row=r + 1, column=0, columnspan=2, sticky="w")

        ttk.Radiobutton(box, text="Лимитки по диапазону", variable=self.m_market, value=False).grid(row=0, column=0, columnspan=2, sticky="w")
        ttk.Radiobutton(box, text="Сразу по рынку", variable=self.m_market, value=True).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 6))
        row(2, "Вход", self.m_entry, "цена или диапазон 2640-2645;\nдля рынка можно пусто")
        for i, var in enumerate(self.m_tps):
            row(4 + i, f"TP{i + 1}", var)
        row(8, "SL", self.m_sl)
        btns = ttk.Frame(box)
        btns.grid(row=9, column=0, columnspan=2, pady=(10, 4), sticky="we")
        tk.Button(btns, text="LONG", bg="#2e9d4f", fg="white", width=8, font=("Segoe UI", 10, "bold"),
                  command=lambda: self.manual("BUY")).pack(side="left", padx=(0, 6))
        tk.Button(btns, text="SHORT", bg="#c8372d", fg="white", width=8, font=("Segoe UI", 10, "bold"),
                  command=lambda: self.manual("SELL")).pack(side="left")
        ttk.Button(box, text="Очистить", command=self._manual_clear).grid(row=10, column=0, columnspan=2, sticky="we")
        ttk.Label(box, text="Лот и число сделок — из «Настроек».\nЛимитки равномерно от ближней\nк целям границы до дальней.",
                  foreground="#777", justify="left").grid(row=11, column=0, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Separator(box).grid(row=12, column=0, columnspan=2, sticky="we", pady=8)
        self.m_calc = tk.StringVar()
        ttk.Label(box, textvariable=self.m_calc, justify="left", font=("Consolas", 9)).grid(
            row=13, column=0, columnspan=2, sticky="w")
        for v in (self.m_entry, self.m_sl, self.m_market, *self.m_tps):
            v.trace_add("write", lambda *_: self._manual_calc())
        self._manual_calc()

    def _manual_calc(self) -> None:
        """Итог внизу панели: прибыль, если возьмутся все TP, и убыток, если все уйдут в SL."""
        from copier.planner import manual_totals, spread_levels

        def num(text: str) -> float:
            return float(text.strip().replace(",", "."))
        try:
            sl = num(self.m_sl.get())
            tps = [num(v.get()) for v in self.m_tps if v.get().strip()]
            raw = self.m_entry.get().replace("—", "-").replace("–", "-")
            parts = [num(x) for x in raw.split("-") if x.strip()]
        except ValueError:
            self.m_calc.set("Итог: проверьте числа в полях")
            return
        if not tps or not parts or len(parts) > 2 or not self.m_sl.get().strip():
            self.m_calc.set("Итог появится, когда заданы\nвход, цели и SL")
            return
        is_buy = tps[0] > sl
        low, high = min(parts), max(parts)
        n = min(len(tps), int(self.cfg.trading.max_trades_per_signal))
        tps = tps[:n]
        if self.m_market.get():
            levels = [(low + high) / 2] * n
        else:
            levels = spread_levels(is_buy, low, high, n)
        lot = float(self.cfg.trading.lot_per_trade)
        t = manual_totals(is_buy, levels, tps, sl, lot)
        self.m_calc.set(
            f"{'LONG' if is_buy else 'SHORT'}: {t.trades} × {lot:g} лота\n"
            f"Все TP:  {t.profit_points:+.0f} п.  {t.profit_usd:+.2f} $\n"
            f"Все SL:  {-t.risk_points:+.0f} п.  {-t.risk_usd:+.2f} $\n"
            f"(1 п. = 0.01 $ цены, контракт 100)")

    def _manual_clear(self) -> None:
        for v in (self.m_entry, self.m_sl, *self.m_tps):
            v.set("")

    def manual(self, direction: str) -> None:
        from copier.models import Signal

        def num(text: str) -> float:
            return float(text.strip().replace(",", "."))

        side = "LONG" if direction == "BUY" else "SHORT"
        try:
            entry = self.m_entry.get().strip()
            if entry:
                parts = [num(x) for x in entry.replace("—", "-").replace("–", "-").split("-") if x.strip()]
                if len(parts) not in (1, 2):
                    raise ValueError("вход: одна цена или диапазон A-B")
                low, high = min(parts), max(parts)
            else:
                low = high = 0.0
            tps = [num(v.get()) for v in self.m_tps if v.get().strip()]
            if not tps:
                raise ValueError("укажите хотя бы TP1")
            if not self.m_sl.get().strip():
                raise ValueError("укажите SL")
            sl = num(self.m_sl.get())
        except ValueError as exc:
            messagebox.showwarning(APP_TITLE, f"Проверьте поля: {exc}")
            return
        if not self.runner.running:
            messagebox.showwarning(APP_TITLE, "Сначала нажмите «Старт»: нужна связь с MT5.")
            return
        market = self.m_market.get()
        how = "сразу по рынку" if market else "лимитками равномерно по диапазону"
        where = f"{low:g}" if low == high else f"{low:g}-{high:g}"
        text = (f"{side} {how}\nВход: {where if low else 'текущая цена'}\nSL: {sl:g}\n"
                f"Цели: {', '.join(f'{t:g}' for t in tps)}\nЛот {self.cfg.trading.lot_per_trade} на сделку, режим {self.cfg.mode}.\n\nОткрыть?")
        if not messagebox.askyesno(APP_TITLE, text):
            return
        sig = Signal(direction, low, high, sl, tps)

        def work():
            try:
                err = self.runner.manual(sig, market)
            except Exception as exc:
                err = str(exc) or exc.__class__.__name__
            if err:
                self.root.after(0, messagebox.showerror, APP_TITLE, f"Сделка не открыта: {err}")

        threading.Thread(target=work, daemon=True).start()

    def _update_summary(self) -> None:
        c = self.cfg
        target = c.telegram.notify_chat or "Избранное"
        self.summary.set(
            f"Режим: {c.mode} · канал: {c.telegram.channel or 'не выбран'} · уведомления: {target} · "
            f"лот {c.trading.lot_per_trade} × до {c.trading.max_trades_per_signal} сделок · {c.mt5.symbol}")

    def check_mt5(self) -> None:
        if not self.save_settings(quiet=True):
            return

        def work():
            try:
                from copier.broker import check_report
                text, ok = check_report(self.cfg.mt5, self.cfg.trading.lot_per_trade), True
            except Exception as exc:
                text, ok = f"Нет связи с MT5: {exc}\nОткройте терминал и войдите в счёт.", False
            logging.info(text)
            self.root.after(0, (messagebox.showinfo if ok else messagebox.showerror), APP_TITLE, text)

        threading.Thread(target=work, daemon=True).start()

    def _set_running(self, running: bool) -> None:
        self.btn_start.configure(state="disabled" if running else "normal")
        self.btn_check.configure(state="disabled" if running else "normal")
        for b in (self.btn_stop, self.btn_pause, self.btn_close, self.btn_be, self.btn_status):
            b.configure(state="normal" if running else "disabled")
        if not running:
            self.paused = False
            self.btn_pause.configure(text="⏸ Пауза")

    def start(self) -> None:
        if not self.save_settings(quiet=True):
            return
        if not self.cfg.telegram.api_id or not self.cfg.telegram.api_hash:
            messagebox.showwarning(APP_TITLE, "Заполните API ID и API hash на вкладке «Настройки».")
            self.nb.select(self.tab_cfg)
            return
        if not str(self.cfg.telegram.channel or "").strip():
            messagebox.showwarning(APP_TITLE, "Выберите канал-источник на вкладке «Чаты».")
            self.nb.select(self.tab_chats)
            return
        if self.cfg.mode == "live" and not messagebox.askyesno(
                APP_TITLE, "Режим live: программа будет отправлять реальные ордера. Запустить?"):
            return
        self.status.set("Запускается…")
        self._set_running(True)
        self.run_cfg = self.cfg
        self.runner.start(self.cfg, self.ask, lambda err: self.root.after(0, self._stopped, err))
        self.root.after(3000, self._mark_started)

    def _mark_started(self) -> None:
        if self.runner.running:
            self.status.set("Работает" + (" (пауза)" if self.paused else ""))

    def _stopped(self, error) -> None:
        self._set_running(False)
        if error:
            self.status.set("Остановлен из-за ошибки")
            messagebox.showerror(APP_TITLE, f"Копировщик остановлен:\n{error}")
        else:
            self.status.set("Остановлен")

    def stop(self) -> None:
        self.status.set("Останавливается…")
        threading.Thread(target=self.runner.stop, daemon=True).start()

    def _cmd(self, text: str) -> None:
        threading.Thread(target=self.runner.command, args=(text,), daemon=True).start()

    def toggle_pause(self) -> None:
        self.paused = not self.paused
        self._cmd("/pause" if self.paused else "/resume")
        self.btn_pause.configure(text="▶ Продолжить" if self.paused else "⏸ Пауза")
        self.status.set("Работает (пауза: новые сигналы не открываются)" if self.paused else "Работает")

    def breakeven_all(self) -> None:
        if messagebox.askyesno(APP_TITLE, "Перенести SL всех открытых сделок программы в безубыток?"):
            self._cmd("/be")

    def toggle_far_stop(self) -> None:
        """Галочка действует сразу, перезапуск не нужен. Несохранённые поля «Настроек» не трогает."""
        on = bool(self.far_stop.get())
        new = load_config(CONFIG)
        new.management["far_stop_after_tp1"] = on
        try:
            save_config(new, CONFIG)
        except OSError as exc:
            self.far_stop.set(not on)
            messagebox.showerror(APP_TITLE, f"Настройка не сохранена: {exc}")
            return
        for cfg in (self.cfg, self.run_cfg):
            if cfg is not None:
                cfg.management["far_stop_after_tp1"] = on
        logging.info("Стоп за дальнюю лимитку на TP1, безубыток на TP2: %s", "включено" if on else "выключено")

    def close_all(self) -> None:
        if messagebox.askyesno(APP_TITLE, "Закрыть все сделки программы и снять её лимитки?"):
            self._cmd("/closeall")

    # --- вкладка «Настройки» -----------------------------------------------
    def _build_cfg(self) -> None:
        canvas = tk.Canvas(self.tab_cfg, highlightthickness=0)
        sb = ttk.Scrollbar(self.tab_cfg, command=canvas.yview)
        form = ttk.Frame(canvas)
        form.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.create_window((0, 0), window=form, anchor="nw")
        canvas.configure(yscrollcommand=sb.set)
        canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
        bottom = ttk.Frame(self.tab_cfg)
        bottom.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Button(bottom, text="Сохранить", command=self.save_settings).pack(side="left")
        ttk.Button(bottom, text="Отменить изменения", command=self.load_into_form).pack(side="left", padx=6)
        ttk.Label(bottom, text="Изменения вступают в силу после «Стоп» и «Старт».", foreground="#555").pack(side="left", padx=6)
        canvas.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        row = 0
        for section, key, label, kind, extra in FIELDS:
            if key is None:
                ttk.Label(form, text=section, font=("Segoe UI", 10, "bold")).grid(
                    row=row, column=0, columnspan=3, sticky="w", pady=(12, 4))
                row += 1
                continue
            ttk.Label(form, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=2)
            if kind == "bool":
                var = tk.BooleanVar()
                widget = ttk.Checkbutton(form, variable=var)
            elif kind == "choice":
                var = tk.StringVar()
                widget = ttk.Combobox(form, textvariable=var, values=extra, state="readonly", width=12)
            else:
                var = tk.StringVar()
                widget = ttk.Entry(form, textvariable=var, width=30, show="*" if kind == "secret" else "")
            widget.grid(row=row, column=1, sticky="w", pady=2)
            if isinstance(extra, str) and extra:
                ttk.Label(form, text=extra, foreground="#777").grid(row=row, column=2, sticky="w", padx=8)
            self.vars[(section, key)] = var
            row += 1
        self.load_into_form()

    def _section(self, cfg: Config, section: str) -> Config:
        return cfg if section == "" else cfg[section]

    def load_into_form(self) -> None:
        for (section, key), var in self.vars.items():
            value = self._section(self.cfg, section)[key]
            var.set(bool(value) if isinstance(var, tk.BooleanVar) else ("" if value is None else str(value)))

    def save_settings(self, quiet: bool = False) -> bool:
        new = load_config(CONFIG)
        kinds = {(s, k): t for s, k, _, t, _ in FIELDS if k}
        try:
            for (section, key), var in self.vars.items():
                kind, raw = kinds[(section, key)], var.get()
                if kind == "int":
                    value = int(str(raw).strip() or 0)
                elif kind == "float":
                    value = float(str(raw).replace(",", ".").strip() or 0)
                elif kind == "bool":
                    value = bool(raw)
                else:
                    value = str(raw).strip()
                self._section(new, section)[key] = value
            save_config(new, CONFIG)
        except ValueError as exc:
            messagebox.showerror(APP_TITLE, f"Настройки не сохранены: {exc}")
            return False
        self.cfg = new
        self._update_summary()
        if not quiet:
            note = "\nКопировщик работает: перезапустите его, чтобы применить." if self.runner.running else ""
            messagebox.showinfo(APP_TITLE, "Настройки сохранены." + note)
        return True

    # --- вкладка «Чаты» ----------------------------------------------------
    def _build_chats(self) -> None:
        top = ttk.Frame(self.tab_chats)
        top.pack(fill="x")
        self.btn_load = ttk.Button(top, text="Загрузить мои каналы и группы", command=self.load_chats)
        self.btn_load.pack(side="left")
        ttk.Label(top, text="Поиск:").pack(side="left", padx=(12, 4))
        self.filter = tk.StringVar()
        self.filter.trace_add("write", lambda *_: self._fill_chats())
        ttk.Entry(top, textvariable=self.filter, width=30).pack(side="left")

        cols = ("kind", "name", "id")
        self.tree = ttk.Treeview(self.tab_chats, columns=cols, show="headings", selectmode="browse")
        for col, title, width in (("kind", "Тип", 90), ("name", "Название", 460), ("id", "ID", 180)):
            self.tree.heading(col, text=title)
            self.tree.column(col, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, pady=8)
        self.tree.bind("<Double-1>", lambda e: self.copy_id())

        actions = ttk.Frame(self.tab_chats)
        actions.pack(fill="x")
        ttk.Button(actions, text="Копировать ID", command=self.copy_id).pack(side="left")
        ttk.Button(actions, text="Сделать каналом-источником", command=lambda: self.use_chat("channel")).pack(side="left", padx=6)
        ttk.Button(actions, text="Слать сюда уведомления", command=lambda: self.use_chat("notify_chat")).pack(side="left")
        ttk.Button(actions, text="Уведомления в «Избранное»", command=self.notify_saved).pack(side="left", padx=6)
        ttk.Label(self.tab_chats, text="Двойной щелчок копирует ID. Для уведомлений удобно создать свою закрытую группу.",
                  foreground="#555").pack(anchor="w", pady=(6, 0))
        self.chats: list[tuple[str, str, int]] = []

    def load_chats(self) -> None:
        if not self.save_settings(quiet=True):
            return
        if not self.cfg.telegram.api_id or not self.cfg.telegram.api_hash:
            messagebox.showwarning(APP_TITLE, "Сначала заполните API ID и API hash в «Настройках».")
            return
        self.btn_load.configure(state="disabled", text="Загружаю…")

        def work():
            try:
                rows = self.runner.dialogs(self.cfg, self.ask)
                self.root.after(0, self._chats_loaded, rows, None)
            except Exception as exc:
                logging.exception("не удалось загрузить чаты")
                self.root.after(0, self._chats_loaded, [], str(exc))

        threading.Thread(target=work, daemon=True).start()

    def _chats_loaded(self, rows, error) -> None:
        self.btn_load.configure(state="normal", text="Загрузить мои каналы и группы")
        if error:
            messagebox.showerror(APP_TITLE, f"Не удалось загрузить чаты:\n{error}")
            return
        self.chats = rows
        self._fill_chats()

    def _fill_chats(self) -> None:
        self.tree.delete(*self.tree.get_children())
        needle = self.filter.get().lower().strip()
        for kind, name, cid in self.chats:
            if needle and needle not in name.lower() and needle not in str(cid):
                continue
            self.tree.insert("", "end", values=(kind, name, cid))

    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo(APP_TITLE, "Выберите строку в списке.")
            return None
        return self.tree.item(sel[0], "values")

    def copy_id(self) -> None:
        row = self._selected()
        if row:
            self.root.clipboard_clear()
            self.root.clipboard_append(str(row[2]))
            self.status.set(f"ID {row[2]} скопирован")

    def use_chat(self, key: str) -> None:
        row = self._selected()
        if not row:
            return
        self.vars[("telegram", key)].set(str(row[2]))
        if self.save_settings(quiet=True):
            what = "Канал-источник" if key == "channel" else "Чат уведомлений"
            messagebox.showinfo(APP_TITLE, f"{what}: {row[1]} ({row[2]}). Сохранено.")

    def notify_saved(self) -> None:
        self.vars[("telegram", "notify_chat")].set("")
        if self.save_settings(quiet=True):
            messagebox.showinfo(APP_TITLE, "Уведомления будут приходить в «Избранное».")

    # --- выход -------------------------------------------------------------
    def on_close(self) -> None:
        if self.runner.running:
            if not messagebox.askyesno(APP_TITLE, "Копировщик работает. Остановить и выйти?\n"
                                       "Открытые сделки останутся в терминале со своими SL и TP."):
                return
            self.runner.stop()
        self.root.destroy()


def main() -> None:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    Gui(root)
    root.mainloop()


if __name__ == "__main__":
    main()
