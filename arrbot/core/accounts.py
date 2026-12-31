"""🔑 Logins for the web page. A login belongs to a user of users.json (a Telegram user or a web-only one).

Passwords are stored as scrypt hashes, session and invitation tokens only as SHA-256. Wrong passwords slow down further
tries per login name and per address."""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..config import WEB_ADMIN
from .db import Database, ago, now
from .users import USER, UserStore

N, R, P = 2**14, 8, 1
MIN_PASSWORD = 8
SESSION_DAYS = 30
INVITE_DAYS = 7
FREE_TRIES, WINDOW = 5, 15 * 60  # wrong passwords before waiting, forgotten after WINDOW seconds
LOGIN = re.compile(r"[\w.@+ -]{2,40}")


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.scrypt(password.encode(), salt=salt, n=N, r=R, p=P, dklen=32)
    return f"scrypt${N}${R}${P}${base64.b64encode(salt).decode()}${base64.b64encode(h).decode()}"


def check_password(password: str, stored: str) -> bool:
    try:
        _, n, r, p, salt, want = stored.split("$")
        have = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p), dklen=32)
    except ValueError:
        return False
    return hmac.compare_digest(have, base64.b64decode(want))


_DUMMY = hash_password(secrets.token_hex(8))  # unknown login: takes as long as a wrong password


def _sha(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class LoginError(Exception):
    pass


@dataclass
class Session:
    uid: int
    csrf: str


class Accounts:
    def __init__(self, db: Database, users: UserStore):
        self.db, self.users = db, users
        self._wrong: dict[str, list[float]] = {}

    # ---- accounts --------------------------------------------------------------------------------------------
    def any(self) -> bool:
        return self.db.one("SELECT 1 FROM accounts LIMIT 1") is not None

    def login_of(self, uid: int) -> str | None:
        row = self.db.one("SELECT login FROM accounts WHERE uid=?", (uid,))
        return row["login"] if row else None

    def all(self) -> dict[int, str]:
        return {r["uid"]: r["login"] for r in self.db.all("SELECT uid, login FROM accounts")}

    def set_login(self, uid: int, login: str, password: str) -> None:
        """New account, or new name and password of an existing one. Ends its sessions."""
        login = " ".join(login.split())
        if not LOGIN.fullmatch(login):
            raise LoginError("Der Name braucht 2 bis 40 Zeichen: Buchstaben, Zahlen, Punkt, Strich oder @.")
        if len(password) < MIN_PASSWORD:
            raise LoginError(f"Das Kennwort braucht mindestens {MIN_PASSWORD} Zeichen.")
        if len(password) > 200:
            raise LoginError("Das Kennwort ist zu lang.")
        row = self.db.one("SELECT uid FROM accounts WHERE login=?", (login,))
        if row and row["uid"] != uid:
            raise LoginError("Diesen Namen gibt es schon.")
        self.db.run("INSERT INTO accounts(uid, login, hash, created) VALUES (?,?,?,?) "
                    "ON CONFLICT(uid) DO UPDATE SET login=excluded.login, hash=excluded.hash",
                    (uid, login, hash_password(password), now()))
        self.end_all(uid)

    def forget(self, uid: int) -> None:
        for table in ("accounts", "sessions", "invites", "messages"):
            self.db.run(f"DELETE FROM {table} WHERE uid=?", (uid,))

    def new_uid(self) -> int:
        """For a user without Telegram: above every Telegram id."""
        used = [u for u in self.users.users if u >= WEB_ADMIN]
        return max([WEB_ADMIN, *used]) + 1

    def add_user(self, name: str) -> int:
        name = " ".join(name.split())[:40]
        if len(name) < 2:
            raise LoginError("Der Name ist zu kurz.")
        if any(u.name.lower() == name.lower() for u in self.users.users.values()):
            raise LoginError(f"„{name}“ gibt es schon.")
        uid = self.new_uid()
        self.users.set_role(uid, USER, name)
        return uid

    # ---- invitations: a link to choose name and password --------------------------------------------------------
    def invite(self, uid: int) -> str:
        token = secrets.token_urlsafe(24)
        self.db.run("DELETE FROM invites WHERE uid=? OR expires<?", (uid, now()))
        self.db.run("INSERT INTO invites VALUES (?,?,?)", (
            _sha(token), uid, (datetime.now(timezone.utc) + timedelta(days=INVITE_DAYS)).isoformat(timespec="seconds")))
        return token

    def invited(self, token: str) -> int | None:
        row = self.db.one("SELECT uid FROM invites WHERE token=? AND expires>?", (_sha(token), now()))
        return row["uid"] if row and self.users.is_allowed(row["uid"]) else None

    def accept(self, token: str, login: str, password: str) -> int:
        uid = self.invited(token)
        if uid is None:
            raise LoginError("Dieser Link ist abgelaufen. Der Admin kann dir einen neuen geben.")
        self.set_login(uid, login, password)
        self.db.run("DELETE FROM invites WHERE uid=?", (uid,))
        return uid

    # ---- login and sessions ---------------------------------------------------------------------------------------
    def _wait(self, *keys: str) -> int:
        """Seconds until the next try is allowed."""
        t, worst = time.monotonic(), 0.0
        for k in keys:
            tries = self._wrong[k] = [x for x in self._wrong.get(k, []) if t - x < WINDOW]
            if not tries:
                self._wrong.pop(k)
            elif len(tries) >= FREE_TRIES:
                worst = max(worst, tries[-1] + min(WINDOW, 2 ** (len(tries) - FREE_TRIES) * 15) - t)
        return int(worst + 0.99)

    def log_in(self, login: str, password: str, address: str) -> str:
        """Returns the session token."""
        keys = (f"n:{login.strip().lower()[:60]}", f"a:{address}")
        if wait := self._wait(*keys):
            raise LoginError(f"Zu viele Fehlversuche. Bitte {wait} Sekunden warten.")
        row = self.db.one("SELECT uid, hash FROM accounts WHERE login=?", (" ".join(login.split()),))
        good = check_password(password[:200], row["hash"] if row else _DUMMY) and row is not None
        if not good:
            for k in keys:
                self._wrong.setdefault(k, []).append(time.monotonic())
            while len(self._wrong) > 5000:
                self._wrong.pop(next(iter(self._wrong)))
            raise LoginError("Name oder Kennwort stimmt nicht.")
        if not self.users.is_allowed(row["uid"]):  # type: ignore[index]
            raise LoginError("Dein Zugang ist nicht freigegeben. Frag den Admin.")
        for k in keys:
            self._wrong.pop(k, None)
        return self.start(row["uid"])  # type: ignore[index]

    def start(self, uid: int) -> str:
        token = secrets.token_urlsafe(32)
        self.db.run("DELETE FROM sessions WHERE seen<?", (ago(days=SESSION_DAYS),))
        self.db.run("INSERT INTO sessions VALUES (?,?,?,?,?)", (_sha(token), uid, secrets.token_urlsafe(24), now(), now()))
        self.db.run("UPDATE accounts SET last_login=? WHERE uid=?", (now(), uid))
        return token

    def session(self, token: str | None) -> Session | None:
        if not token:
            return None
        row = self.db.one("SELECT uid, csrf, seen FROM sessions WHERE token=? AND seen>?", (_sha(token), ago(days=SESSION_DAYS)))
        if row is None or not self.users.is_allowed(row["uid"]):  # blocked or removed: out at once
            return None
        if row["seen"] < ago(hours=1):
            self.db.run("UPDATE sessions SET seen=? WHERE token=?", (now(), _sha(token)))
        return Session(row["uid"], row["csrf"])

    def end(self, token: str) -> None:
        self.db.run("DELETE FROM sessions WHERE token=?", (_sha(token),))

    def end_all(self, uid: int) -> None:
        self.db.run("DELETE FROM sessions WHERE uid=?", (uid,))

    def verify(self, uid: int, password: str) -> bool:
        row = self.db.one("SELECT hash FROM accounts WHERE uid=?", (uid,))
        return bool(row) and check_password(password[:200], row["hash"])
