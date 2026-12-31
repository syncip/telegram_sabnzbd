""""Verbindung testen" on the settings page: one harmless question to each service. Returns (ok, one line)."""

from __future__ import annotations

from typing import Any, Callable

import httpx

from ..ai.llm import LLMError, Turn, make_provider
from ..config import Config, load_config
from ..sources.arr import ArrError, Radarr, Sonarr
from ..sources.chaptarr import Chaptarr
from ..sources.sabnzbd import SABnzbd, SabError
from ..sources.tmdb import TMDB, TmdbError

Result = tuple[bool, str]


async def _arr(cls: Any, cfg: Any, name: str) -> Result:
    if cfg is None:
        return False, f"{name}: Adresse und API-Schlüssel eintragen."
    svc = cls(cfg)
    try:
        v = await svc._req("GET", "/system/status") or {}
        return True, f"{name} antwortet (Version {v.get('version', '?')})."
    finally:
        await svc.close()


async def ki(cfg: Config) -> Result:
    if not (cfg.llm.api_key or cfg.llm.base_url):
        return False, "API-Schlüssel eintragen."
    turn = await make_provider(cfg.llm).complete("Antworte nur mit: ok", [Turn("user", text="Test")], [])
    return True, f"{cfg.llm.model} antwortet." if turn else ""


async def sab(cfg: Config) -> Result:
    if not (cfg.sabnzbd_url and cfg.sabnzbd_api_key):
        return False, "Adresse und API-Schlüssel eintragen."
    s = SABnzbd(cfg.sabnzbd_url, cfg.sabnzbd_api_key)
    try:
        q = await s.queue()  # needs the right key, unlike the version
        return True, f"SABnzbd antwortet ({len(q.slots)} Download{'s' if len(q.slots) != 1 else ''} in der Warteschlange)."
    finally:
        await s.close()


async def tmdb(cfg: Config) -> Result:
    if not cfg.tmdb_api_key:
        return False, "API-Schlüssel eintragen."
    t = TMDB(cfg.tmdb_api_key)
    try:
        await t._get("/configuration")
        return True, "TMDB antwortet."
    finally:
        await t.close()


async def medien(cfg: Config) -> Result:
    out, ok = [], True
    async with httpx.AsyncClient(timeout=8) as http:
        if cfg.plex_url:
            r = await http.get(f"{cfg.plex_url.rstrip('/')}/identity", headers={"Accept": "application/json"})
            good = r.status_code == 200
            ok &= good
            out.append("Plex antwortet." if good else f"Plex: HTTP {r.status_code}.")
        if getattr(cfg, "jellyfin_url", None):
            r = await http.get(f"{cfg.jellyfin_url}/Users", headers={"Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key or ""}"'})
            good = r.status_code == 200
            ok &= good
            out.append("Jellyfin antwortet." if good else "Jellyfin: Der API-Schlüssel stimmt nicht." if r.status_code == 401
                       else f"Jellyfin: HTTP {r.status_code}.")
    return (ok, " ".join(out)) if out else (True, "Plex wird automatisch gefunden, sobald jemand sein Konto verbindet.")


async def telegram(cfg: Config) -> Result:
    if not cfg.telegram_token:
        return False, "Token eintragen."
    from telegram import Bot
    from telegram.error import TelegramError

    try:
        me = await Bot(cfg.telegram_token).get_me()
    except TelegramError as e:
        return False, f"Telegram: {e}"
    return True, f"Der Bot heißt @{me.username}."


TESTS: dict[str, Callable[[Config], Any]] = {
    "ki": ki, "sab": sab, "tmdb": tmdb, "medien": medien, "telegram": telegram,
    "radarr": lambda c: _arr(Radarr, c.radarr, "Radarr"), "sonarr": lambda c: _arr(Sonarr, c.sonarr, "Sonarr"),
    "chaptarr": lambda c: _arr(Chaptarr, c.chaptarr, "Chaptarr"),
}


async def probe(name: str, values: dict[str, str]) -> Result:
    try:
        return await TESTS[name](load_config(values, lenient=True))
    except (ArrError, SabError, TmdbError, LLMError) as e:
        return False, str(e)
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        return False, f"Keine Antwort ({type(e).__name__}). Stimmt die Adresse?"
    except Exception as e:  # noqa: BLE001 - e.g. a provider that does not like the key at all
        return False, f"{type(e).__name__}: {e}"[:200]
