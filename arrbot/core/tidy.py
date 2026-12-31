"""Tidying up: the four lists, what is protected, duplicates of both servers, rules said as a sentence."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable

from ..sources.arr import ArrError
from ..sources.plex import PlexError
from . import dupes
from .cleanup import Rule
from .mediamgr import PROTECT_DAYS
from .media import Report, Title
from .servers import Contents, Servers

log = logging.getLogger(__name__)

SEEN, STALE, NEVER, DOUBLE = "gesehen", "lange", "nie", "doppelt"
LISTS = {SEEN: "Von allen gesehen", STALE: "Lange nicht angeschaut", NEVER: "Nie angeschaut", DOUBLE: "Doppelt"}


def lock(t: Title, kept: set[tuple[str, int]], requests: dict[tuple[str, int], set[int]], name_of: Callable[[int], str], uid: int | None,
         now: datetime) -> str:
    """Why this title must not be deleted ("" = it may). uid: who wants to delete, None: a rule."""
    if (t.service, t.arr_id) in kept:
        return "Immer behalten"
    since = now - timedelta(days=PROTECT_DAYS)
    watcher = next((u for u, seen in t.viewed_by.items() if u in t.started_by and u not in t.complete_by and seen > since), None)
    if watcher is not None:
        return f"{name_of(watcher)} schaut gerade"
    if asker := next((u for u in requests.get((t.kind, t.ext_id or 0), ()) if u != uid), None):
        return f"Vor Kurzem gewünscht von {name_of(asker)}"
    return ""


def pick(report: Report, what: str, days: int) -> list[Title]:
    if what == SEEN:
        return report.section("watched")
    if what == NEVER:
        return report.section("unwatched", days)
    return sorted(report.section("stale", days), key=lambda t: t.last_viewed or report.made)


# ---- duplicates -----------------------------------------------------------------------------------------------------
@dataclass
class Copy:
    id: str  # Plex:<title>:<version>
    server: str
    d: dupes.Dupe
    locked: str = ""


def folder(path: str) -> str:
    return re.split(r"[\\/][^\\/]*$", path)[0]


def copies(there: Contents, prefs: dict) -> list[Copy]:
    """Plex first: both servers usually show the same files, and only Plex deletes a single file safely."""
    server = next((s for s in ("Plex", "Jellyfin") if s in there.metas), None)
    if server is None:
        return []
    out = []
    for d in dupes.find(there.metas[server], prefs).items:
        c = Copy(f"{server}:{d.drop.rating_key}:{d.drop.media_id}", server, d)
        if server == "Jellyfin":
            a, b = folder(d.drop.file), folder(d.keep.file)
            # Jellyfin deletes the whole folder of a film. That must never take the good file along.
            if not d.ext or d.ext[0] != "movie":
                c.locked = "Einzelne Folgen löscht Jellyfin nicht sicher, bitte von Hand"
            elif not a or a == b or b.startswith((a + "/", a + "\\")):
                c.locked = "Beide liegen im selben Ordner, Jellyfin würde beide löschen"
        out.append(c)
    return out


async def delete_copies(servers: Servers, radarr: Any, sonarr: Any, items: list[Copy]) -> list[str]:
    """Returns what did not work. Radarr/Sonarr look at the folders again afterwards."""
    failed, rescan = [], set()
    for c in items:
        try:
            if c.locked:
                raise PlexError(c.locked)
            if c.server == "Plex":
                acc = servers.plex_owner()
                if acc is None:
                    raise PlexError("Plex ist nicht mehr verbunden.")
                await servers.plex.delete_media(acc, c.d.drop.rating_key, c.d.drop.media_id)
            else:
                assert servers.jelly is not None
                await servers.jelly.delete(str(c.d.drop.media_id))
            if c.d.ext:
                rescan.add(c.d.ext)
        except PlexError as e:
            failed.append(f"{c.d.name}: {e}")
    try:
        films = {e for k, e in rescan if k == "movie"}
        shows = {str(e).lower() for k, e in rescan if k == "series"}
        if films and radarr and (ids := [m["id"] for m in await radarr.library() if m.get("tmdbId") in films]):
            await radarr.command("RescanMovie", movieIds=ids)
        if shows and sonarr:
            for s in await sonarr.library():
                if (s.get("title") or "").lower() in shows:
                    await sonarr.command("RescanSeries", seriesId=s["id"])
    except ArrError as e:
        log.info("Neu einlesen nach dem Aufräumen: %s", e)
    return failed


# ---- "Filme, die alle gesehen haben, nach 60 Tagen löschen" -------------------------------------------------------------
UNITS = {"tag": 1, "woche": 7, "monat": 30, "jahr": 365}
WORDS = {"ein": 1, "zwei": 2, "drei": 3, "vier": 4, "fünf": 5, "sechs": 6, "sieben": 7, "acht": 8, "neun": 9, "zehn": 10, "zwölf": 12}


def rule_from(text: str, low_gb: int) -> dict | None:
    """A sentence → what RuleStore.add needs. None: not understood. low_gb: what "wenig Platz" means."""
    low = " ".join(text.lower().split())
    ask = bool(re.search(r"nicht (automatisch|von (allein|selbst))|(erst|vorher) fragen", low))
    low = re.sub(r"(aber )?nicht (automatisch|von (allein|selbst))", "", low)
    film, show = bool(re.search(r"\bfilme?\b", low)), bool(re.search(r"\bserien?\b", low))
    kind = "movie" if film and not show else "series" if show and not film else "all"
    days = None
    if re.search(r"halbe[nmsr]? jahr", low):
        days = 182
    elif m := re.search(r"(\d+|" + "|".join(WORDS) + r")(?:e[nmrs]?)? ?(tag|woche|monat|jahr)", low):
        days = (int(m[1]) if m[1].isdigit() else WORDS[m[1]]) * UNITS[m[2]]
    if "seit" in low and not re.search(r"\bnie(mals)?\b", low) and re.search(r"\b(nicht|niemand|keiner)\b", low):
        what = "stale"
    elif re.search(r"\b(nie|niemals|niemand|keiner|ungesehen\w*|noch nicht|nie(mand)? angeschaut)\b", low):
        what = "unwatched"
    elif re.search(r"\bnicht( mehr)?\b", low):
        what = "stale"
    elif re.search(r"gesehen|geschaut|angeschaut|geguckt", low):
        what = "watched"
    else:
        return None
    if not days or not 1 <= days <= 3650:
        return None
    space = None
    if m := re.search(r"unter (\d+) ?(gb|tb|gigabyte|terabyte)", low):
        space = int(m[1]) * (1024 if m[2].startswith("t") else 1)
    elif re.search(r"(platz|speicher)\w* .*(knapp|wenig|voll|eng)|(knapp|wenig)\w* .*(platz|speicher)", low):
        space = low_gb or 50
    auto = bool(re.search(r"automatisch|ohne (nach|zu )?frage|von (allein|selbst)", low)) and not ask
    return {"what": what, "kind": kind, "days": days, "low_space_gb": space, "auto": auto}


def rule_text(r: Rule) -> str:
    what = {"watched": "die alle gesehen haben", "unwatched": "die nie jemand angeschaut hat", "stale": "die lange niemand mehr angeschaut hat"}[r.what]
    kind = {"movie": "Filme", "series": "Serien", "all": "Filme und Serien"}[r.kind]
    since = "nach dem letzten Anschauen" if r.what != "unwatched" else "nach dem Laden"
    return f"{kind}, {what}, {r.days} Tage {since}" + (f", nur wenn weniger als {r.low_space_gb} GB frei sind" if r.low_space_gb else "")
