"""data/zentrale.db: what is new with the web page (logins, messages, indexers, search log, comparison results).

One connection, short statements under a lock. The older stores (users.json, state.json, profiles.db) stay as they are,
so going back to an older version of the bot remains possible."""

from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS accounts (uid INTEGER PRIMARY KEY, login TEXT NOT NULL UNIQUE COLLATE NOCASE, hash TEXT NOT NULL,
    created TEXT NOT NULL, last_login TEXT);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, uid INTEGER NOT NULL, csrf TEXT NOT NULL, created TEXT NOT NULL,
    seen TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS invites (token TEXT PRIMARY KEY, uid INTEGER NOT NULL, expires TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS messages (id INTEGER PRIMARY KEY, uid INTEGER NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL,
    rows TEXT, style TEXT NOT NULL, files TEXT, read INTEGER DEFAULT 0, done INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS messages_uid ON messages(uid, id);
CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, key TEXT NOT NULL, at TEXT NOT NULL, text TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_key ON events(key, id);
"""
EVENTS_KEEP = 40  # per title
MESSAGES_KEEP = 200  # per user


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Database:
    def __init__(self, data_dir: str):
        path = Path(data_dir) / "zentrale.db"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)
        self._db.commit()
        try:
            path.chmod(0o600)  # password hashes and indexer keys
        except OSError:
            pass

    def close(self) -> None:
        self._db.close()

    def script(self, sql: str) -> None:
        with self._lock:
            self._db.executescript(sql)

    def run(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock, self._db:
            return self._db.execute(sql, tuple(args))

    def all(self, sql: str, args: Iterable[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchall()

    def one(self, sql: str, args: Iterable[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._db.execute(sql, tuple(args)).fetchone()

    # ---- small values --------------------------------------------------------------------------------------
    def get(self, key: str, default: Any = None) -> Any:
        row = self.one("SELECT value FROM kv WHERE key=?", (key,))
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value: Any) -> None:
        self.run("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value, ensure_ascii=False)))

    # ---- what happened to a title ("radarr:12") --------------------------------------------------------------
    def event(self, key: str, text: str) -> None:
        last = self.one("SELECT id, text FROM events WHERE key=? ORDER BY id DESC LIMIT 1", (key,))
        if last and last["text"] == text:  # the same again: only newer
            self.run("UPDATE events SET at=? WHERE id=?", (now(), last["id"]))
            return
        self.run("INSERT INTO events(key, at, text) VALUES (?,?,?)", (key, now(), text))
        self.run("DELETE FROM events WHERE key=? AND id NOT IN (SELECT id FROM events WHERE key=? ORDER BY id DESC LIMIT ?)",
                 (key, key, EVENTS_KEEP))

    def events(self, key: str) -> list[sqlite3.Row]:
        return self.all("SELECT at, text FROM events WHERE key=? ORDER BY id DESC", (key,))

    def drop_events(self, key: str) -> None:
        self.run("DELETE FROM events WHERE key=?", (key,))

    # ---- messages in the web page --------------------------------------------------------------------------------
    def message(self, uid: int, text: str, rows: list | None, style: str, files: list | None = None) -> int:
        cur = self.run("INSERT INTO messages(uid, at, text, rows, style, files) VALUES (?,?,?,?,?,?)",
                       (uid, now(), text, json.dumps(rows) if rows else None, style, json.dumps(files) if files else None))
        self.run("DELETE FROM messages WHERE uid=? AND id NOT IN (SELECT id FROM messages WHERE uid=? ORDER BY id DESC LIMIT ?)",
                 (uid, uid, MESSAGES_KEEP))
        return int(cur.lastrowid or 0)

    def messages(self, uid: int, limit: int = 60, open_only: bool = False) -> list[dict]:
        rows = self.all("SELECT * FROM messages WHERE uid=?" + (" AND done=0 AND rows IS NOT NULL" if open_only else "")
                        + " ORDER BY id DESC LIMIT ?", (uid, limit))
        return [{**dict(r), "rows": json.loads(r["rows"] or "[]"), "files": json.loads(r["files"] or "[]")} for r in rows]

    def message_of(self, uid: int, mid: int) -> dict | None:
        r = self.one("SELECT * FROM messages WHERE uid=? AND id=?", (uid, mid))
        return {**dict(r), "rows": json.loads(r["rows"] or "[]"), "files": json.loads(r["files"] or "[]")} if r else None

    def unread(self, uid: int) -> int:
        return self.one("SELECT COUNT(*) AS n FROM messages WHERE uid=? AND read=0", (uid,))["n"]  # type: ignore[index]


def ago(**kw: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")
