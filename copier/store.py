"""Журнал в SQLite: сигналы, сделки, события, ожидающие подтверждения команды."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import asdict
from typing import Any, Optional

from .models import Signal

SCHEMA = """
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    msg_id INTEGER NOT NULL,
    block INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    data TEXT NOT NULL,
    status TEXT NOT NULL,          -- active | rejected | done | waiting (ждёт открытия рынка) | asked (ждёт /ok)
    reason TEXT DEFAULT '',
    be_done INTEGER NOT NULL DEFAULT 0,
    UNIQUE(msg_id, block)
);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    signal_id INTEGER NOT NULL,
    k INTEGER NOT NULL,            -- номер цели: 1 = TP1
    tp REAL NOT NULL,
    ticket INTEGER NOT NULL,       -- тикет ордера (= identifier позиции в MT5)
    kind TEXT NOT NULL,            -- market | limit
    volume REAL NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS links (     -- сообщение-ответ -> сообщение, с которого началась цепочка ответов
    msg_id INTEGER PRIMARY KEY,
    root INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    msg_id INTEGER,
    kind TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    signal_id INTEGER NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL           -- pending | done | rejected
);
"""


class _Locked:
    """Обёртка над соединением: execute и commit под замком, результат читается сразу."""

    def __init__(self, conn: sqlite3.Connection, lock: threading.RLock):
        self.conn, self.lock = conn, lock

    def execute(self, sql: str, params=()):
        with self.lock:
            cur = self.conn.execute(sql, params)
            return _Result(cur.fetchall(), cur.lastrowid)

    def commit(self) -> None:
        with self.lock:
            self.conn.commit()


class _Result:
    def __init__(self, rows, lastrowid):
        self.rows, self.lastrowid = rows, lastrowid

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return self.rows


class Store:
    def __init__(self, path: str):
        # журнал читают главный поток и рабочий поток MT5, поэтому общий замок
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._lock = threading.RLock()
        self.db = _Locked(self._conn, self._lock)

    # --- состояние (ключ-значение) ------------------------------------
    def get_state(self, key: str, default: Optional[str] = None) -> Optional[str]:
        row = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value) -> None:
        self.db.execute("INSERT OR REPLACE INTO state(key, value) VALUES (?,?)", (key, str(value)))
        self.db.commit()

    def del_state(self, key: str) -> None:
        self.db.execute("DELETE FROM state WHERE key=?", (key,))
        self.db.commit()

    # --- цепочки ответов ------------------------------------------------
    def link(self, msg_id: int, reply_to: int) -> int:
        """Запоминает, на что отвечает сообщение; возвращает начало цепочки."""
        root = self.root(reply_to)
        self.db.execute("INSERT OR REPLACE INTO links(msg_id, root) VALUES (?,?)", (msg_id, root))
        self.db.commit()
        return root

    def root(self, msg_id: int) -> int:
        row = self.db.execute("SELECT root FROM links WHERE msg_id=?", (msg_id,)).fetchone()
        return row["root"] if row else msg_id

    # --- события --------------------------------------------------------
    def event(self, kind: str, text: str, msg_id: Optional[int] = None) -> None:
        self.db.execute(
            "INSERT INTO events(ts, msg_id, kind, text) VALUES (?,?,?,?)",
            (time.time(), msg_id, kind, text),
        )
        self.db.commit()

    # --- сигналы --------------------------------------------------------
    def has_signal(self, msg_id: int, block: int) -> bool:
        return self.find_signal(msg_id, block) is not None

    def find_signal(self, msg_id: int, block: int) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM signals WHERE msg_id=? AND block=?", (msg_id, block)
        ).fetchone()

    def add_signal(self, msg_id: int, sig: Signal, status: str, reason: str = "") -> int:
        """Новый сигнал или повторная попытка того же (msg_id, block): id сохраняется."""
        self.db.execute(
            "INSERT INTO signals(msg_id, block, created_at, data, status, reason) VALUES (?,?,?,?,?,?) "
            "ON CONFLICT(msg_id, block) DO UPDATE SET created_at=excluded.created_at, data=excluded.data, "
            "status=excluded.status, reason=excluded.reason, be_done=0",
            (msg_id, sig.block, time.time(), json.dumps(asdict(sig)), status, reason),
        )
        self.db.commit()
        return self.find_signal(msg_id, sig.block)["id"]

    def set_signal(self, signal_id: int, **fields: Any) -> None:
        if "data" in fields and isinstance(fields["data"], Signal):
            fields["data"] = json.dumps(asdict(fields["data"]))
        cols = ", ".join(f"{k}=?" for k in fields)
        self.db.execute(f"UPDATE signals SET {cols} WHERE id=?", (*fields.values(), signal_id))
        self.db.commit()

    def signal(self, signal_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM signals WHERE id=?", (signal_id,)).fetchone()

    def signals_by_msg(self, msg_id: int, statuses: tuple = ("active",)) -> list[sqlite3.Row]:
        marks = ",".join("?" * len(statuses))
        return self.db.execute(
            f"SELECT * FROM signals WHERE msg_id=? AND status IN ({marks}) ORDER BY block", (msg_id, *statuses)
        ).fetchall()

    def signals_with(self, status: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM signals WHERE status=? ORDER BY id", (status,)).fetchall()

    def active_signals(self) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM signals WHERE status='active' ORDER BY id"
        ).fetchall()

    def last_active_signal(self, max_age_sec: float) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM signals WHERE status='active' AND created_at>? ORDER BY id DESC LIMIT 1",
            (time.time() - max_age_sec,),
        ).fetchone()

    @staticmethod
    def to_signal(row: sqlite3.Row) -> Signal:
        return Signal(**json.loads(row["data"]))

    # --- сделки ---------------------------------------------------------
    def add_trade(self, signal_id: int, k: int, tp: float, ticket: int, kind: str, volume: float) -> None:
        self.db.execute(
            "INSERT INTO trades(signal_id, k, tp, ticket, kind, volume, created_at) VALUES (?,?,?,?,?,?,?)",
            (signal_id, k, tp, ticket, kind, volume, time.time()),
        )
        self.db.commit()

    def trades(self, signal_id: int) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM trades WHERE signal_id=? ORDER BY k", (signal_id,)
        ).fetchall()

    def trade_by_ticket(self, ticket: int) -> Optional[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM trades WHERE ticket=? ORDER BY id DESC LIMIT 1", (ticket,)
        ).fetchone()

    def set_trade_tp(self, trade_id: int, tp: float) -> None:
        self.db.execute("UPDATE trades SET tp=? WHERE id=?", (tp, trade_id))
        self.db.commit()

    # --- команды на подтверждение --------------------------------------
    def add_action(self, signal_id: int, payload: dict) -> int:
        cur = self.db.execute(
            "INSERT INTO actions(ts, signal_id, payload, status) VALUES (?,?,?, 'pending')",
            (time.time(), signal_id, json.dumps(payload)),
        )
        self.db.commit()
        return cur.lastrowid

    def pending_action(self, signal_id: int, payload: dict) -> bool:
        """Такая же команда уже ждёт ответа."""
        return self.db.execute(
            "SELECT 1 FROM actions WHERE signal_id=? AND payload=? AND status='pending'",
            (signal_id, json.dumps(payload))).fetchone() is not None

    def action(self, action_id: int) -> Optional[sqlite3.Row]:
        return self.db.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()

    def set_action(self, action_id: int, status: str) -> None:
        self.db.execute("UPDATE actions SET status=? WHERE id=?", (status, action_id))
        self.db.commit()
