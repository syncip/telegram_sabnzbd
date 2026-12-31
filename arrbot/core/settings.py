"""Settings from the web page: data/settings.json over the environment variables of docker-compose.yml.

Both use the same names (RADARR_URL …), so an existing docker-compose.yml keeps working and shows up in the page.
A value saved in the page wins. Keys are never sent back to the browser."""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from ..config import KEY_VARS

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Field:
    name: str
    label: str
    kind: str = "text"  # text | url | key | number | check | select
    hint: str = ""
    default: str = ""
    options: tuple[tuple[str, str], ...] = ()

    @property
    def secret(self) -> bool:
        return self.kind == "key"


@dataclass(frozen=True)
class Group:
    key: str
    title: str
    text: str
    fields: tuple[Field, ...]
    test: str = ""  # name of the connection test


GROUPS = (
    Group("ki", "KI", "Versteht Wünsche, schlägt vor, baut Profile und Regeln", (
        Field("LLM_PROVIDER", "Anbieter", "select", options=(("openai", "OpenAI"), ("gemini", "Gemini"), ("anthropic", "Claude")), default="gemini"),
        Field("LLM_API_KEY", "API-Schlüssel", "key"),
        Field("LLM_MODEL", "Modell", hint="leer = Standard des Anbieters"),
        Field("LLM_BASE_URL", "Adresse eines eigenen Servers", "url", hint="nur für OpenAI-kompatible Server, z. B. http://ollama:11434/v1"),
    ), "ki"),
    Group("radarr", "Radarr", "Sucht, lädt und sortiert Filme ein", (
        Field("RADARR_URL", "Adresse", "url", hint="z. B. http://192.168.1.10:7878"),
        Field("RADARR_API_KEY", "API-Schlüssel", "key", hint="Radarr → Settings → General"),
        Field("RADARR_QUALITY_PROFILE", "Standardprofil", hint="leer = das erste Profil"),
        Field("RADARR_ROOT_FOLDER", "Ordner für Filme", hint="leer = der erste Ordner"),
    ), "radarr"),
    Group("sonarr", "Sonarr", "Sucht, lädt und sortiert Serien ein", (
        Field("SONARR_URL", "Adresse", "url", hint="z. B. http://192.168.1.10:8989"),
        Field("SONARR_API_KEY", "API-Schlüssel", "key", hint="Sonarr → Settings → General"),
        Field("SONARR_QUALITY_PROFILE", "Standardprofil", hint="leer = das erste Profil"),
        Field("SONARR_ROOT_FOLDER", "Ordner für Serien", hint="leer = der erste Ordner"),
    ), "sonarr"),
    Group("sab", "SABnzbd", "Lädt, prüft und entpackt", (
        Field("SABNZBD_URL", "Adresse", "url", hint="z. B. http://192.168.1.10:8080"),
        Field("SABNZBD_API_KEY", "API-Schlüssel", "key", hint="SABnzbd → Config → General"),
    ), "sab"),
    Group("medien", "Plex und Jellyfin", "Zeigt, was wirklich da ist und was gesehen wurde. Sein Konto verbindet jeder Nutzer selbst.", (
        Field("PLEX_URL", "Adresse von Plex", "url", hint="leer = automatisch finden"),
        Field("JELLYFIN_URL", "Adresse von Jellyfin", "url", hint="z. B. http://192.168.1.10:8096"),
        Field("JELLYFIN_API_KEY", "API-Schlüssel von Jellyfin", "key", hint="Jellyfin → Übersicht → API-Schlüssel"),
    ), "medien"),
    Group("tmdb", "TMDB", "Deutsche Titel, Termine und Vorschläge, kostenlos", (
        Field("TMDB_API_KEY", "API-Schlüssel", "key", hint="themoviedb.org → Einstellungen → API"),
    ), "tmdb"),
    Group("chaptarr", "Chaptarr", "Bücher und Hörbücher", (
        Field("CHAPTARR_URL", "Adresse", "url"),
        Field("CHAPTARR_API_KEY", "API-Schlüssel", "key"),
        Field("CHAPTARR_ROOT_FOLDER", "Ordner für Bücher", hint="leer = Standard in Chaptarr"),
        Field("BOOK_PATHS", "Pfade der Bücher", hint="Pfad in Chaptarr = Pfad hier, z. B. /media=/books"),
    ), "chaptarr"),
    Group("telegram", "Telegram", "Bot und Webseite zeigen dieselben Wünsche", (
        Field("TELEGRAM", "Telegram-Bot läuft mit", "check", default="1"),
        Field("TELEGRAM_BOT_TOKEN", "Token des Bots", "key", hint="von @BotFather"),
        Field("ADMIN_USER_ID", "Deine Telegram-ID", hint="über @userinfobot"),
    ), "telegram"),
    Group("plan", "Suchplan und Verhalten", "Wer sucht wann, wer hört was", (
        Field("AUTOPILOT", "Bei erfolgloser Suche selbst weitersuchen", "check", default="1"),
        Field("SEARCH_PLAN", "Abstände zwischen den Versuchen", hint="in Minuten oder Stunden, der letzte wiederholt sich", default="30 Min, 2 Std, 6 Std, 12 Std, 24 Std"),
        Field("SEARCH_RARE_DAYS", "Nach 30 Versuchen nur noch alle … Tage", "number", default="3"),
        Field("DISK_WARN_GB", "Warnen unter … GB freiem Platz", "number", hint="0 = nie", default="50"),
        Field("UNWATCHED_DAYS", "„Nie angeschaut“ ab … Tagen", "number", default="180"),
        Field("WEB_URL", "Adresse dieser Webseite", "url", hint="für Links in Nachrichten, z. B. http://192.168.1.10:8765"),
    )),
)
FIELDS = {f.name: f for g in GROUPS for f in g.fields}


class Settings:
    def __init__(self, data_dir: str, env: Mapping[str, str] | None = None):
        self.path = Path(data_dir) / "settings.json"
        self.env = dict(os.environ if env is None else env)
        self.own: dict[str, str] = {}
        try:
            self.own = {str(k): str(v) for k, v in json.loads(self.path.read_text(encoding="utf-8")).items()}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, AttributeError) as e:
            log.error("settings.json unlesbar (%s), es gelten die Werte aus docker-compose.yml", e)

    def merged(self) -> dict[str, str]:
        return {**self.env, **self.own}

    def get(self, name: str) -> str:
        v = self.own.get(name, self.env.get(name, "")).strip()
        return v or (FIELDS[name].default if name in FIELDS else "")

    def _env_key(self, name: str) -> bool:
        """The AI key may also stand in docker-compose.yml as OPENAI_API_KEY and so on."""
        return name == "LLM_API_KEY" and bool(self.env.get(KEY_VARS.get(self.get("LLM_PROVIDER"), ""), "").strip())

    def has(self, name: str) -> bool:
        return bool(self.own.get(name, self.env.get(name, "")).strip()) or self._env_key(name)

    def from_env(self, name: str) -> bool:
        return name not in self.own and (bool(self.env.get(name, "").strip()) or self._env_key(name))

    def save(self, values: Mapping[str, str]) -> list[str]:
        """Store what differs from the environment. Returns the names that changed."""
        changed = []
        for name, value in values.items():
            value = value.strip()
            if value == self.own.get(name, self.env.get(name, "")).strip():
                continue
            changed.append(name)
            if value == self.env.get(name, "").strip():
                self.own.pop(name, None)
            else:
                self.own[name] = value
        if changed:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")  # mode 0600: there are keys in it
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(self.own, f, indent=2, ensure_ascii=False, sort_keys=True)
            os.replace(tmp, self.path)
        return changed
