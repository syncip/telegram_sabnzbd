"""Connection tests of the settings page: one harmless question to each service, with the values just typed.

`probe` never raises. It also says what is wrong with the chosen profile or folder and which ones there are."""

from __future__ import annotations

import contextlib
import re
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx

from ..ai.llm import LLMError, Turn, make_provider
from ..config import Config, load_config
from ..core.settings import FIELDS, Group
from ..sources.arr import ArrError, Radarr, Sonarr
from ..sources.chaptarr import Chaptarr
from ..sources.sabnzbd import SABnzbd, SabError
from ..sources.tmdb import TMDB, TmdbError


@dataclass
class Check:
    state: str  # ok | warn (answers, but something is missing) | bad | leer (not set up)
    text: str
    lists: dict[str, list[str]] = field(default_factory=dict)  # field name -> values the service offers


async def _arr(cls: Any, cfg: Any, name: str) -> Check:
    svc, prefix = cls(cfg), name.upper()
    try:
        try:
            v = await svc._req("GET", "/system/status")
        except ValueError:  # a web page instead of JSON
            v = None
        app = v.get("appName") if isinstance(v, dict) else None
        if not isinstance(v, dict) or not v.get("version"):
            return Check("bad", f"Unter dieser Adresse antwortet etwas anderes als {name}.")
        if app and name != "Chaptarr" and str(app).lower() != name.lower():
            return Check("bad", f"Unter dieser Adresse läuft {app}, nicht {name}.")
        profiles = [str(p["name"]) for p in await svc.quality_profiles()]
        folders = await svc._req("GET", "/rootfolder") or []
        paths = [str(f["path"]) for f in folders]
        lists = {f"{prefix}_ROOT_FOLDER": paths, **({f"{prefix}_QUALITY_PROFILE": profiles} if name != "Chaptarr" else {})}
        head, wrong = f"{name} antwortet (Version {v['version']}).", ""
        if cfg.quality_profile and cfg.quality_profile.lower() not in (p.lower() for p in profiles):
            return Check("bad", f"{head} Das Profil „{cfg.quality_profile}“ gibt es dort nicht.", lists)
        if cfg.root_folder and cfg.root_folder.rstrip("/\\") not in (p.rstrip("/\\") for p in paths):
            return Check("bad", f"{head} Den Ordner „{cfg.root_folder}“ gibt es dort nicht.", lists)
        used = [f for f in folders if not cfg.root_folder or str(f["path"]).rstrip("/\\") == cfg.root_folder.rstrip("/\\")]
        if not folders:
            wrong = f"In {name} ist noch kein Ordner angelegt."
        elif used and not any(f.get("accessible", True) for f in used):
            wrong = f"{name} kommt nicht an den Ordner „{used[0]['path']}“."
        elif not profiles and name != "Chaptarr":
            wrong = f"In {name} ist noch kein Qualitätsprofil angelegt."
        else:
            with contextlib.suppress(ArrError):
                clients = await svc._req("GET", "/downloadclient")
                if isinstance(clients, list) and not any(c.get("enable") for c in clients):
                    wrong = f"In {name} ist noch kein Download-Programm eingetragen, z. B. SABnzbd."
        return Check("warn" if wrong else "ok", f"{head} {wrong}".strip(), lists)
    finally:
        await svc.close()


async def ki(cfg: Config) -> Check:
    turn = await make_provider(cfg.llm).complete("Antworte nur mit: ok", [Turn("user", text="Test")], [])
    return Check("ok", f"{cfg.llm.model} antwortet.") if turn else Check("bad", f"{cfg.llm.model} antwortet nicht.")


async def sab(cfg: Config) -> Check:
    s = SABnzbd(cfg.sabnzbd_url or "", cfg.sabnzbd_api_key or "")
    try:
        n = len((await s.queue()).slots)  # needs the right key, unlike the version
        return Check("ok", f"SABnzbd antwortet ({n} Download{'s' if n != 1 else ''} in der Warteschlange).")
    finally:
        await s.close()


async def tmdb(cfg: Config) -> Check:
    t = TMDB(cfg.tmdb_api_key or "")
    try:
        await t._get("/configuration")
        return Check("ok", "TMDB antwortet.")
    finally:
        await t.close()


async def medien(cfg: Config) -> Check:
    out: list[str] = []
    bad = False

    async def ask(name: str, url: str, headers: dict, good: Callable[[Any], bool]) -> None:
        nonlocal bad
        text = f"{name} antwortet."
        try:
            r = await http.get(url, headers=headers)
            if r.status_code in (401, 403):
                text = f"{name}: Der API-Schlüssel stimmt nicht."
            elif r.status_code != 200 or not good(r.json()):
                text = f"Unter dieser Adresse antwortet etwas anderes als {name}."
        except ValueError:
            text = f"Unter dieser Adresse antwortet etwas anderes als {name}."
        except (httpx.HTTPError, httpx.InvalidURL):
            text = away(name, url)
        bad |= not text.endswith("antwortet.") or "anderes" in text
        out.append(text)

    async with httpx.AsyncClient(timeout=8) as http:
        if cfg.plex_url:
            await ask("Plex", f"{cfg.plex_url.rstrip('/')}/identity", {"Accept": "application/json"}, lambda d: "MediaContainer" in d)
        if cfg.jellyfin_url:
            if cfg.jellyfin_api_key:
                await ask("Jellyfin", f"{cfg.jellyfin_url}/Users", {"Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"'},
                          lambda d: isinstance(d, list))
            else:
                bad = True
                out.append("Jellyfin: Es fehlt noch der API-Schlüssel.")
    if not out:
        return Check("leer", "Plex findet sich von selbst, sobald du dein Konto verbindest.")
    return Check("bad" if bad else "ok", " ".join(out))


async def telegram(cfg: Config) -> Check:
    from telegram import Bot
    from telegram.error import InvalidToken, TelegramError

    try:
        me = await Bot(cfg.telegram_token).get_me()
    except InvalidToken:
        return Check("bad", "Telegram kennt diesen Token nicht.")
    except TelegramError as e:
        return Check("bad", f"Telegram antwortet nicht ({e}).")
    return Check("ok", f"Der Bot heißt @{me.username}." + ("" if cfg.bot_on else " Er ist ausgeschaltet."))


TESTS: dict[str, Callable[[Config], Any]] = {
    "ki": ki, "sab": sab, "tmdb": tmdb, "medien": medien, "telegram": telegram,
    "radarr": lambda c: _arr(Radarr, c.radarr, "Radarr"), "sonarr": lambda c: _arr(Sonarr, c.sonarr, "Sonarr"),
    "chaptarr": lambda c: _arr(Chaptarr, c.chaptarr, "Chaptarr"),
}


def away(name: str, url: str) -> str:
    text = f"{name} antwortet unter dieser Adresse nicht. Stimmen Adresse und Port?"
    if re.match(r"https?://(localhost|127\.)", url):
        text += " „localhost“ meint hier den Container selbst: Nimm die IP-Adresse des Servers."
    return text


def missing(g: Group, values: dict[str, str]) -> Check | None:
    """Not everything is there yet: nothing to ask."""
    empty = [n for n in g.needs if not values.get(n, "").strip()]
    if g.key == "ki":
        cfg = load_config(values, lenient=True)
        empty = [] if cfg.llm.api_key or (cfg.llm.base_url and cfg.llm.provider == "openai") else ["LLM_API_KEY"]
    if not empty:
        return None
    if len(empty) >= len(g.needs):
        return Check("leer", "Noch nicht eingerichtet.")
    return Check("leer", f"Es fehlt noch: {' und '.join(FIELDS[n].label for n in empty)}.")


async def probe(g: Group, values: dict[str, str]) -> Check:
    if (gap := missing(g, values)) is not None:
        return gap
    url = next((values.get(f.name, "") for f in g.fields if f.kind == "url"), "")
    try:
        return await TESTS[g.test](load_config(values, lenient=True))
    except (ArrError, SabError, TmdbError, LLMError, httpx.HTTPError, httpx.InvalidURL) as e:
        text = str(e)
        if re.search(r"\b(401|403)\b|unauthorized|api key (incorrect|required)", text, re.I) and g.key != "ki":
            return Check("bad", f"{g.title}: Der API-Schlüssel stimmt nicht.")
        if "nicht erreichbar" in text or isinstance(e, (httpx.HTTPError, httpx.InvalidURL)):
            return Check("bad", away(g.title, url))
        return Check("bad", text[:300])
    except ValueError:
        return Check("bad", f"Unter dieser Adresse antwortet etwas anderes als {g.title}.")
    except Exception as e:  # noqa: BLE001 - e.g. a provider that does not like the key at all
        return Check("bad", f"{type(e).__name__}: {e}"[:200])
