"""Page "Aufräumen", list "Doppelt": every version side by side, one wish for all, own choices, deleting in the background."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from starlette.exceptions import HTTPException

from ..core import dupes, tidy
from ..core.dupes import Group
from ..core.media import size_text
from ..sources.arr import ArrError
from .server import Ctx, admin

log = logging.getLogger(__name__)
router = APIRouter(prefix="/aufraeumen/doppelt")

PER = 40  # titles per page
AT_ONCE = 15  # more files than that are deleted in the background
CHOICE = "dupes:wahl"  # {group: {"all": [keys], "drop": [keys]}}
RES = {"": "Die höchste", "2160": "4K", "1080": "1080p", "720": "720p"}
SOUND = {"de+": "Deutsch, gern mehrsprachig", "de": "Deutsch", "en+": "Englisch, gern mehrsprachig", "en": "Englisch",
         "": "egal"}
FIRST = {"ton": "Der Ton", "res": "Die Auflösung"}
REST = {"gut": "Bessere Bildqualität", "klein": "Kleinere Datei"}
STAY = {"eine": "Nur die beste Version", "je": "Je Auflösung eine Version"}
SAME = {"99": "ab 99 % gleicher Laufzeit", "97": "ab 97 % gleicher Laufzeit", "95": "ab 95 % gleicher Laufzeit", "90": "ab 90 % gleicher Laufzeit"}
KINDS = {"": "Filme und Serien", "movie": "Filme", "series": "Serien"}
SHOW = {"": "Alles Doppelte", "weg": "Mit Auswahl zum Löschen", "offen": "Ohne Vorschlag"}


# ---- one wish for all --------------------------------------------------------------------------------------------------
def wish_of(prefs: dict) -> dict[str, str]:
    lang = (prefs.get("languages") or [""])[0]
    sound = lang + "+" if prefs.get("multi") else lang
    res = (prefs.get("resolutions") or [""])[0]
    return {"aufloesung": "" if prefs.get("resolutions") == dupes.DEFAULT_PREFS["resolutions"] else res if res in RES else "",
            "ton": sound if sound in SOUND else "de", "zuerst": "ton" if prefs.get("language_first", True) else "res",
            "sonst": "klein" if prefs.get("small") else "gut", "bleibt": "je" if prefs.get("per_resolution") else "eine",
            "gleich": f"{float(prefs.get('similarity') or 97):g}"}


def prefs_from(f: Any, old: dict) -> dict:
    ton, res, same = str(f.get("ton") or ""), str(f.get("aufloesung") or ""), str(f.get("gleich"))
    if ton not in SOUND or res not in RES or f.get("zuerst") not in FIRST or f.get("sonst") not in REST or f.get("bleibt") not in STAY:
        raise HTTPException(400, "Diese Angabe passt nicht.")
    lang = ton.rstrip("+")
    return {**old, "languages": [lang, *(x for x in ("de", "en") if x != lang)] if lang else [], "multi": ton.endswith("+"),
            "resolutions": dupes.parse_resolutions(res), "language_first": f.get("zuerst") == "ton", "small": f.get("sonst") == "klein",
            "per_resolution": f.get("bleibt") == "je", "similarity": float(same) if same in SAME else old.get("similarity", 97)}


# ---- what is there and what goes ---------------------------------------------------------------------------------------
class Doubles:
    """All groups with the wish and the own choices applied."""

    def __init__(self, c: Ctx, scan: tidy.Scan):
        self.scan, self.db, self.prefs = scan, c.hub.db, c.tools._dupe_prefs()
        self.groups = sorted(tidy.doubles(scan, self.prefs), key=lambda g: (g.show or g.name).lower() + g.name.lower())
        self.choices: dict[str, dict] = self.db.get(CHOICE) or {}

    def own(self, g: Group) -> set[str] | None:
        """The own choice, as long as the title still has the same versions."""
        x = self.choices.get(g.id)
        return set(x["drop"]) if x and x["all"] == sorted(v.key for v in g.versions) else None

    def gone(self, g: Group) -> set[str]:
        own = self.own(g)
        return {v.key for v in g.versions if v.key in (g.drop if own is None else own) and not v.locked}

    def choose(self, g: Group, drop: set[str] | None) -> None:
        if drop is None:
            self.choices.pop(g.id, None)
        else:
            self.choices[g.id] = {"all": sorted(v.key for v in g.versions), "drop": sorted(drop)}

    def save(self) -> None:
        there = {g.id for g in self.groups}
        self.db.set(CHOICE, {k: x for k, x in self.choices.items() if k in there})

    def one(self, ident: object) -> Group:
        g = next((g for g in self.groups if g.id == str(ident)), None)
        if g is None:
            raise ArrError("Das ist nicht mehr doppelt. Bitte die Seite neu laden.")
        return g

    def filtered(self, q: Any) -> list[Group]:
        art, words = str(q.get("art") or ""), str(q.get("suche") or "").lower().split()
        return [g for g in self.groups if (not art or g.kind == art) and all(w in g.name.lower() for w in words)]

    def total(self, groups: list[Group]) -> dict[str, int]:
        gone = [v for g in groups for keys in (self.gone(g),) for v in g.versions if v.key in keys]
        return {"n": len(gone), "size": sum(v.size for v in gone)}


async def load(c: Ctx, fresh: bool = False) -> Doubles:
    if fresh:
        c.view._cache.pop("doppelt", None)
    return Doubles(c, await c.view.cached("doppelt", lambda: tidy.scan(c.hub.servers, c.hub.radarr, c.hub.sonarr), 900))


def card(d: Doubles, g: Group, **more: Any) -> dict:
    gone, own = d.gone(g), d.own(g)
    return {"g": g, "gone": gone, "own": own is not None, "alike": sum(x.show == g.show for x in d.groups) if g.kind == "series" else 0,
            "lost": tidy.loses(g, gone), **more}


async def data(c: Ctx, q: Any) -> dict:
    d = await load(c)
    groups = d.filtered(q)
    total, show = d.total(groups), str(q.get("zeigen") or "")
    if show == "weg":
        groups = [g for g in groups if d.gone(g)]
    elif show == "offen":
        groups = [g for g in groups if not d.gone(g) and d.own(g) is None]
    pages = max(1, -(-len(groups) // PER))
    page = min(max(1, int(str(q.get("seite"))) if str(q.get("seite")).isdigit() else 1), pages)
    wish = wish_of(d.prefs)
    same = SAME if wish["gleich"] in SAME else {**SAME, wish["gleich"]: f"ab {wish['gleich']} % gleicher Laufzeit"}
    return {"cards": [card(d, g) for g in groups[(page - 1) * PER:page * PER]], "found": len(d.groups), "matching": len(groups), "summe": total,
            "q": {"art": str(q.get("art") or ""), "suche": str(q.get("suche") or "")[:80], "zeigen": show}, "seite": page, "seiten": pages,
            "wish": wish, "pending": d.scan.pending, "server": d.scan.server, "own": sum(d.own(g) is not None for g in d.groups),
            "running": c.view.deleting, "fields": [("aufloesung", "Auflösung", RES), ("ton", "Ton", SOUND), ("zuerst", "Was wichtiger ist", FIRST),
                                                    ("sonst", "Bei Gleichstand", REST), ("bleibt", "Es bleibt", STAY), ("gleich", "Gilt als doppelt", same)],
            "kinds": KINDS, "shows": SHOW}


@router.post("/regel")
async def wish(c: Ctx = Depends(admin)) -> Response:
    if c.tools.cleanup is None:
        raise ArrError("Gerade nicht verfügbar.")
    c.tools.cleanup.set_setting("dupes", json.dumps(prefs_from(await c.form(), c.tools._dupe_prefs())))
    return c.note("Der Vorschlag gilt jetzt für alle. Was du selbst ausgewählt hast, bleibt.", refresh="neu")


@router.post("/wahl")
async def choose(c: Ctx = Depends(admin)) -> Response:
    f = await c.form()
    d = await load(c)
    g, what, error = d.one(f.get("gruppe")), f.get("was"), ""
    if what == "alle":
        d.choose(g, set())
    elif what == "vorschlag":
        d.choose(g, None)
    else:
        drop = {v.key for v in g.versions if f.get(f"v:{v.key}") == "weg" and not v.locked}
        if len(drop) == len(g.versions):
            error = "Eine Version muss bleiben."
        else:
            d.choose(g, drop)
    d.save()
    return c.html("doppelt_karte.html", **card(d, g, error=error), summe=d.total(d.filtered(f)), oob=True)


@router.post("/wie")
async def like_this(c: Ctx = Depends(admin)) -> Response:
    """The same choice for every episode of the show that has versions of the same kind."""
    d = await load(c)
    g = d.one((await c.form()).get("gruppe"))
    kind = lambda v: (v.resolution, frozenset(v.languages))  # noqa: E731
    gone = d.gone(g)
    away, stay = {kind(v) for v in g.versions if v.key in gone}, {kind(v) for v in g.versions if v.key not in gone}
    if away & stay:
        raise ArrError("Hier unterscheiden sich die Versionen weder in der Auflösung noch im Ton. Bitte einzeln auswählen.")
    n = 0
    for x in d.groups:
        kinds = {kind(v) for v in x.versions}
        if x.kind != "series" or x.show != g.show or not kinds <= away | stay or not kinds & stay:
            continue
        d.choose(x, {v.key for v in x.versions if kind(v) in away and not v.locked})
        n += 1
    d.save()
    rest = sum(x.show == g.show for x in d.groups) - n
    return c.note(f"Für {n} Folgen von {g.show} übernommen." + (f" {rest} haben andere Versionen und bleiben, wie sie sind." if rest else ""), refresh="neu")


@router.post("/suchen")
async def again(c: Ctx = Depends(admin)) -> Response:
    d = await load(c, fresh=True)
    return c.note(f"{len(d.groups)} Titel sind doppelt." if d.groups else "Nichts ist doppelt.", refresh="neu")


@router.post("/verwerfen")
async def forget(c: Ctx = Depends(admin)) -> Response:
    c.hub.db.set(CHOICE, {})
    return c.note("Deine Auswahl ist verworfen, es gilt wieder der Vorschlag.", refresh="neu")


# ---- deleting ----------------------------------------------------------------------------------------------------------
@router.post("/pruefen")
async def check(c: Ctx = Depends(admin)) -> Response:
    """Everything that would be deleted, file by file."""
    d = await load(c)
    hits = [(g, gone) for g in d.filtered(await c.form()) if (gone := d.gone(g))]
    if not hits:
        raise ArrError("Es ist nichts ausgewählt.")
    lost = {name: sum(tidy.loses(g, gone) == name for g, gone in hits) for name in ("Radarr", "Sonarr")}
    return c.html("doppelt_frage.html", hits=hits, summe=d.total([g for g, _ in hits]), lost={k: n for k, n in lost.items() if n})


@router.post("/loeschen")
async def delete(c: Ctx = Depends(admin)) -> Response:
    """Looked at again before deleting: only what was in the list, and one version of every title always stays."""
    if c.view.deleting:
        raise ArrError("Es wird schon gelöscht. Bitte warten, bis das fertig ist.")
    want = set(str((await c.form()).get("dateien") or "").split())
    c.view.deleting = {"n": 0, "of": len(want)}
    try:
        d = await load(c, fresh=True)
        hits = []
        for g in d.groups:
            keys = {v.key for v in g.versions if v.key in want and not v.locked}
            if keys and len(keys) < len(g.versions):
                hits.append((g, keys))
        n = sum(len(k) for _, k in hits)
        c.view.deleting["of"] = n
    except BaseException:
        c.view.deleting = None
        raise
    if n > AT_ONCE:
        c.hub.run_later(work(c, hits, len(want), True))
        return c.note(f"{n} Dateien werden gelöscht. Du bekommst eine Meldung, wenn alles fertig ist.", refresh="neu")
    text, ok = await work(c, hits, len(want), False)
    return c.note(text, ok, refresh="neu")


async def work(c: Ctx, hits: list[tuple[Group, set[str]]], asked: int, tell: bool) -> tuple[str, bool]:
    def step() -> None:
        c.view.deleting["n"] += 1

    n, failed = sum(len(k) for _, k in hits), []
    try:
        failed = await tidy.delete_copies(c.hub.servers, c.hub.radarr, c.hub.sonarr, hits, step)
        there = c.view.deleting["n"] - sum(not f.startswith("Radarr oder Sonarr") for f in failed)
    except Exception as e:  # noqa: BLE001 - in the background nobody else would hear of it
        log.exception("Doppelte löschen")
        there, failed = c.view.deleting["n"], [*failed, f"Abgebrochen ({type(e).__name__})"]
    finally:
        c.view.deleting = None
        c.view.forget()
        c.hub.compare.soon()
    size = sum(v.size for g, k in hits for v in g.versions if v.key in k)
    log.info("Doppelte gelöscht von %s: %s von %s", c.uid, there, n)
    text = f"{there} doppelte {'Datei' if there == 1 else 'Dateien'} gelöscht" + (f", {size_text(size)} frei." if there == n and n else ".")
    if asked > n:
        text += f" {asked - n} passen nicht mehr und bleiben."
    if failed:
        text += " Nicht geklappt: " + "; ".join(failed[:4]) + (f" und {len(failed) - 4} weitere" if len(failed) > 4 else "") + "."
        if any("HTTP 40" in f for f in failed):
            text += " In Plex muss unter Einstellungen, Bibliothek das Löschen von Medien erlaubt sein."
    if tell:
        await c.hub.say(c.uid, text)
    return text, not failed


@router.get("/stand")
async def progress(c: Ctx = Depends(admin)) -> Response:
    if c.view.deleting:
        return c.html("doppelt_stand.html", running=c.view.deleting)
    return Response("", headers={"HX-Trigger": "neu"})
