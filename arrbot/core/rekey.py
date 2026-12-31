"""A user of the web page gets a Telegram account (or the other way round): everything under the old id moves to the new one.

Runs only while the hub is stopped (the stores keep their data in memory)."""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

from ..config import WEB_ADMIN
from .users import ADMIN, USER

log = logging.getLogger(__name__)

FILES = ("state.json", "buttons.json", "books.json", "book_history.json", "book_formats.json")
COLUMNS = ("user_id", "uid", "chat_id")


def swap(obj: Any, old: int, new: int) -> Any:
    """The id as number, as key and as text. The ids are long enough not to be anything else."""
    if isinstance(obj, dict):
        out: dict = {}
        for k, v in obj.items():
            key, v = (str(new) if k == str(old) else k), swap(v, old, new)
            out[key] = {**out[key], **v} if isinstance(out.get(key), dict) and isinstance(v, dict) else v
        return out
    if isinstance(obj, list):
        out_list = [swap(x, old, new) for x in obj]
        if new in out_list and all(isinstance(x, int) for x in out_list):
            return list(dict.fromkeys(out_list))
        return out_list
    if isinstance(obj, bool):
        return obj
    return new if obj == old else str(new) if obj == str(old) else obj


def _write(path: Path, data: Any) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def rekey(data_dir: str, old: int, new: int) -> None:
    if old < WEB_ADMIN:
        raise ValueError("Nur Nutzer ohne Telegram bekommen eine neue ID.")  # short ids could be other numbers
    root = Path(data_dir)
    for name in FILES:
        path = root / name
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        _write(path, swap(data, old, new))
    _users(root / "users.json", old, new)
    for path in root.glob("*.db"):
        _database(path, old, new)
    log.info("Nutzer %s hat jetzt die ID %s", old, new)


def _users(path: Path, old: int, new: int) -> None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    users = data.get("users") or {}
    u, there = users.pop(str(old), None), users.get(str(new))
    if u is None:
        return
    u["id"] = new
    if there:  # knocked at the bot's door before: keep the settings of the web user, and the better role
        u["role"] = ADMIN if ADMIN in (u["role"], there["role"]) else USER
        u["adds"] = [*there.get("adds", []), *u.get("adds", [])]
    users[str(new)] = u
    _write(path, data)


def _database(path: Path, old: int, new: int) -> None:
    db = sqlite3.connect(path)
    try:
        with db:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall():
                for (_, col, *_rest) in db.execute(f"PRAGMA table_info({table})").fetchall():
                    if col in COLUMNS:
                        db.execute(f"UPDATE OR REPLACE {table} SET {col}=? WHERE {col}=?", (new, old))
            for table, col in (("meta", "key"), ("kv", "key")):  # "rate_off:123"
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                    for (k,) in db.execute(f"SELECT {col} FROM {table} WHERE {col} LIKE ?", (f"%:{old}",)).fetchall():
                        db.execute(f"UPDATE OR REPLACE {table} SET {col}=? WHERE {col}=?", (k[:-len(str(old))] + str(new), k))
    except sqlite3.Error as e:
        log.error("%s: Nutzer-ID nicht geändert: %s", path.name, e)
    finally:
        db.close()
