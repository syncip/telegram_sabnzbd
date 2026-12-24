"""🗂 Quiet admin notices: collected and sent once a day, only what the bot could not solve by itself.

What needs a decision (access, approvals, blocked users, a service down for long, disk full) is still sent at
once by bot.py. A problem that is gone before the evening is never mentioned; one that was told is not repeated
for REPEAT_DAYS.
"""

from __future__ import annotations

import html
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

log = logging.getLogger(__name__)

REPEAT_DAYS = 7
MAX_SHOWN = 12


class Inbox:
    def __init__(self, data_dir: str, quiet: bool = True):
        self.path = Path(data_dir) / "inbox.json"
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = {}
        self.quiet: bool = bool(raw.get("quiet", quiet))
        self.items: dict[str, dict] = raw.get("items") or {}

    def _save(self) -> None:
        try:
            self.path.write_text(json.dumps({"quiet": self.quiet, "items": self.items}, ensure_ascii=False, indent=1),
                                 encoding="utf-8")
        except OSError as e:
            log.warning("inbox.json nicht geschrieben: %s", e)

    def set_quiet(self, on: bool) -> None:
        self.quiet = on
        self._save()

    def add(self, key: str, text: str, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        old = self.items.get(key)
        if old and old.get("told") and now - datetime.fromisoformat(old["told"]) < timedelta(days=REPEAT_DAYS):
            return
        plain = html.unescape(re.sub(r"</?(b|i|code)>", "", text)).strip()
        self.items[key] = {"text": plain[:400], "at": now.isoformat(), "told": None}
        self._save()

    def resolve(self, key: str) -> None:
        if self.items.pop(key, None) is not None:
            self._save()

    def open(self) -> list[str]:
        return [v["text"] for v in self.items.values() if not v.get("told")]

    def take(self, now: datetime | None = None) -> str | None:
        """The daily message, or None when there is nothing to say (then nothing is sent)."""
        now = now or datetime.now(timezone.utc)
        for k, v in list(self.items.items()):
            if v.get("told") and now - datetime.fromisoformat(v["told"]) > timedelta(days=REPEAT_DAYS):
                self.items.pop(k)
        texts = self.open()
        for v in self.items.values():
            v["told"] = v.get("told") or now.isoformat()
        self._save()
        if not texts:
            return None
        more = f"\n\n… und {len(texts) - MAX_SHOWN} weitere (Details: /aktivitaet, /check)" if len(texts) > MAX_SHOWN else ""
        return "🗂 Tagesüberblick – das solltest du wissen:\n\n" + "\n\n".join(f"• {t}" for t in texts[:MAX_SHOWN]) + more
