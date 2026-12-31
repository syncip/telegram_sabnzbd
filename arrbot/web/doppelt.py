"""Page "Aufräumen", list "Doppelt": every version side by side, one wish for all, own choices, deleting in the background."""

from __future__ import annotations

import asyncio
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
PATIENCE = 4.0  # seconds: what takes longer goes on in the background and ends in a message
CHOICE = "dupes:wahl"  # {group: {"all": [keys], "drop": [keys]}}
SOUND = {"": "egal", "de": "Deutsch", "en": "Englisch", "de en": "Deutsch und Englisch"}
MIN = {"0": "egal", "480": "480p oder besser", "720": "720p oder besser", "1080": "1080p oder besser", "2160": "4K"}
MAX = {"0": "egal", "720": "720p", "1080": "1080p", "2160": "4K"}
SIZE = {"0": "egal", "1": "1 GB pro Stunde", "2": "2 GB pro Stunde", "4": "4 GB pro Stunde", "8": "8 GB pro Stunde", "15": "15 GB pro Stunde"}
GOAL = {"mix": "Kompromiss: gutes Bild, kleine Datei", "quality": "Bestes Bild, Größe egal", "small": "Kleinste Datei"}
ENOUGH = {"low": "sparsam, ab etwa 2,5 Mbit/s", "mid": "ausgewogen, ab etwa 4,5 Mbit/s", "high": "anspruchsvoll, ab etwa 8 Mbit/s"}
MULTI = {"0": "egal", "1": "mehrsprachig ist besser"}
STAY = {"eine": "Nur die beste Version", "je": "Je Auflösung eine Version"}
SAME = {"99": "ab 99 % gleicher Laufzeit", "97": "ab 97 % gleicher Laufzeit", "95": "ab 95 % gleicher Laufzeit", "90": "ab 90 % gleicher Laufzeit"}
NAMES = {"0": "Immer selbst entscheiden", "1": "Zählt, wenn auch die Laufzeit stimmt"}
FORMATS = {"je": "Von jedem Format eines", "eine": "Nur ein Format, EPUB zuerst"}
KINDS = {"": "Alles", "movie": "Filme", "series": "Serien", "book": "Bücher"}
SHOW = {"": "Alles Doppelte", "weg": "Mit Auswahl zum Löschen", "offen": "Ohne Vorschlag"}


# ---- one wish for all --------------------------------------------------------------------------------------------------
def wish_of(p: dict) -> dict[str, str]:
    return {"ton": " ".join(p["must_languages"]), "von": str(p["min_res"]), "bis": str(p["max_res"]), "gross": f"{p['max_gb_hour']:g}",
            "ziel": p["goal"], "genug": p["enough"], "mehr": str(int(p["multi"])), "bleibt": "je" if p["per_resolution"] else "eine",
            "gleich": f"{float(p['similarity']):g}", "name": str(int(p["trust_names"])), "buecher": "eine" if p["one_format"] else "je"}


def with_own(options: dict[str, str], value: str, label: str) -> dict[str, str]:
    """A value that was set by the bot and is not among the choices."""
    return options if value in options else {**options, value: label}


def fields(p: dict, w: dict[str, str], has_books: bool) -> list[tuple[str, str, list]]:
    """The three steps: what must be, what is best then, the rest."""
    best = [("ziel", "Die beste ist", GOAL)]
    if w["ziel"] == "mix":
        best.append(("genug", "Gut genug ist das Bild (bei 1080p)", ENOUGH))
    more = [("bleibt", "Es bleibt", STAY), ("gleich", "Gilt als doppelt", with_own(SAME, w["gleich"], f"ab {w['gleich']} % gleicher Laufzeit")),
            ("name", "Nur am Namen erkannt", NAMES)]
    return [("1. Das muss sein", "Was das nicht erfüllt, verliert immer gegen eine Version, die es erfüllt.",
             [("ton", "Ton muss enthalten", with_own(SOUND, w["ton"], " und ".join(dupes.LANG_NAME.get(x, x) for x in p["must_languages"]))),
              ("von", "Auflösung mindestens", with_own(MIN, w["von"], f"{w['von']}p oder besser")),
              ("bis", "Auflösung höchstens", with_own(MAX, w["bis"], f"{w['bis']}p")),
              ("gross", "Größe höchstens", with_own(SIZE, w["gross"], f"{w['gross']} GB pro Stunde"))]),
            ("2. Davon bleibt die beste", {
                "mix": "Es bleibt die kleinste Datei, deren Bild noch gut genug ist. Für 4K wird mehr verlangt, für 720p weniger. HEVC und AV1 brauchen "
                       "weniger Bitrate, das ist eingerechnet.",
                "quality": "Es bleibt die höchste Auflösung mit der höchsten Bitrate, auch wenn die Datei sehr groß ist.",
                "small": "Es bleibt die kleinste Datei, auch wenn das Bild schwächer ist."}[w["ziel"]], [*best, ("mehr", "Weitere Tonspuren", MULTI)]),
            ("Mehr Einstellungen", "", more + ([("buecher", "Bücher", FORMATS)] if has_books else []))]


def prefs_from(f: Any, old: dict) -> dict:
    """Only what is in the form changes."""
    w = {**wish_of(old), **{k: str(f.get(k)) for k in wish_of(old) if f.get(k) is not None}}
    now = wish_of(old)
    for key, options in (("ton", SOUND), ("von", MIN), ("bis", MAX), ("gross", SIZE), ("ziel", GOAL), ("genug", ENOUGH), ("mehr", MULTI),
                         ("bleibt", STAY), ("gleich", SAME), ("name", NAMES), ("buecher", FORMATS)):
        if w[key] not in options and w[key] != now[key]:
            raise HTTPException(400, "Diese Angabe passt nicht.")
    must = w["ton"].split()
    if int(w["bis"]) and int(w["von"]) > int(w["bis"]):
        raise ArrError("Die Auflösung „mindestens“ liegt über „höchstens“. So passt keine Version.")
    return {**old, "must_languages": must, "languages": [*must, *(x for x in ("de", "en") if x not in must)], "min_res": int(w["von"]),
            "max_res": int(w["bis"]), "max_gb_hour": float(w["gross"]), "goal": w["ziel"], "enough": w["genug"], "multi": w["mehr"] == "1",
            "resolutions": dupes.DEFAULT_PREFS["resolutions"], "language_first": True, "small": False, "per_resolution": w["bleibt"] == "je",
            "similarity": float(w["gleich"]), "trust_names": w["name"] == "1", "one_format": w["buecher"] == "eine"}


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


def known(c: Ctx) -> Doubles | None:
    """The last result, however old. None: nothing yet, or it is about a server that is gone."""
    s = c.hub.twice.value
    if s is not None and s.server and s.server not in c.hub.servers.names:
        c.hub.twice.forget()
        s = None
    return None if s is None else Doubles(c, s)


async def load(c: Ctx) -> Doubles:
    """For everything that is done with the list: it was on the page, so it is there."""
    d = known(c)
    if d is None and await c.hub.twice.get() is not None:
        d = known(c)
    if d is None:
        raise ArrError(c.hub.twice.error or "Es wird noch gesucht. Bitte einen Moment warten.")
    return d


def card(d: Doubles, g: Group, **more: Any) -> dict:
    gone, own = d.gone(g), d.own(g)
    return {"g": g, "gone": gone, "own": own is not None, "alike": sum(x.show == g.show for x in d.groups) if g.kind == "series" else 0,
            "lost": tidy.loses(g, gone), **more}


async def data(c: Ctx, q: Any) -> dict:
    known(c)
    await c.hub.twice.get()
    d, twice = known(c), c.hub.twice
    now = {"sucht": twice.running, "fortschritt": twice.progress, "fehler": twice.error, "stand": twice.at, "running": c.view.deleting}
    if d is None:
        return now
    groups = d.filtered(q)
    total, show = d.total(groups), str(q.get("zeigen") or "")
    if show == "weg":
        groups = [g for g in groups if d.gone(g)]
    elif show == "offen":
        groups = [g for g in groups if not d.gone(g) and d.own(g) is None]
    pages = max(1, -(-len(groups) // PER))
    page = min(max(1, int(str(q.get("seite"))) if str(q.get("seite")).isdigit() else 1), pages)
    wish = wish_of(d.prefs)
    kinds = {k: v for k, v in KINDS.items() if not k or (c.tools.chaptarr if k == "book" else d.scan.server)}
    return {**now, "cards": [card(d, g) for g in groups[(page - 1) * PER:page * PER]], "found": len(d.groups), "matching": len(groups), "summe": total,
            "q": {"art": str(q.get("art") or ""), "suche": str(q.get("suche") or "")[:80], "zeigen": show}, "seite": page, "seiten": pages,
            "wish": wish, "pending": d.scan.pending, "server": d.scan.server, "own": sum(d.own(g) is not None for g in d.groups),
            "steps": fields(d.prefs, wish, c.tools.chaptarr is not None), "kinds": kinds, "shows": SHOW,
            "books": c.tools.chaptarr is not None}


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
    twice = c.hub.twice
    twice.at, twice.error = None, ""
    await twice.get()
    if twice.running:
        return c.note("Die Suche läuft. Die Liste aktualisiert sich von selbst.", refresh="neu")
    if twice.error:
        raise ArrError(twice.error)
    n = len((await load(c)).groups)
    return c.note(f"{n} Titel sind doppelt." if n else "Nichts ist doppelt.", refresh="neu")


@router.get("/sucht")
async def searching(c: Ctx = Depends(admin)) -> Response:
    if c.hub.twice.running:
        return c.html("aufraeumen_sucht.html", url="/aufraeumen/doppelt/sucht", fortschritt=c.hub.twice.progress, erstes=c.hub.twice.value is None)
    return Response("", headers={"HX-Trigger": "neu"})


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
    c.view.deleting = state = {"n": 0, "of": len(want), "prueft": True, "tell": False}
    job = c.hub.run_later(work(c, want, state))
    await asyncio.wait({job}, timeout=PATIENCE)
    if not job.done():
        state["tell"] = True
        return c.note(f"{state['of']} Dateien werden gelöscht. Du bekommst eine Meldung, wenn alles fertig ist.", refresh="neu")
    text, ok = job.result()
    return c.note(text, ok, refresh="neu")


async def work(c: Ctx, want: set[str], state: dict) -> tuple[str, bool]:
    def step() -> None:
        state["n"] += 1

    hits: list[tuple[Group, set[str]]] = []
    failed: list[str] = []
    gone: set[str] = set()
    try:
        await c.hub.twice.fresh()
        for g in (await load(c)).groups:
            keys = {v.key for v in g.versions if v.key in want and not v.locked}
            if keys and len(keys) < len(g.versions):
                hits.append((g, keys))
        state.update(of=sum(len(k) for _, k in hits), prueft=False)
        failed = await tidy.delete_copies(c.hub.servers, c.hub.radarr, c.hub.sonarr, hits, step, c.tools.chaptarr, gone)
    except ArrError as e:
        failed.append(str(e))
    except Exception as e:  # noqa: BLE001 - in the background nobody else would hear of it
        log.exception("Doppelte löschen")
        failed.append(f"Abgebrochen ({type(e).__name__})")
    finally:
        c.view.deleting = None
        if gone:
            c.view.forget()
            c.hub.compare.soon()
            if c.hub.twice.value is not None:
                c.hub.twice.value.without(gone)
                c.hub.keep_doubles(c.hub.twice.value)
    n, there = sum(len(k) for _, k in hits), len(gone)
    size = sum(v.size for g, _ in hits for v in g.versions if v.key in gone)
    log.info("Doppelte gelöscht von %s: %s von %s", c.uid, there, n)
    text = f"{there} doppelte {'Datei' if there == 1 else 'Dateien'} gelöscht" + (f", {size_text(size)} frei." if there else ".")
    if len(want) > n and not (failed and not hits):
        text += f" {len(want) - n} passen nicht mehr und bleiben."
    if failed:
        text += " Nicht geklappt: " + "; ".join(failed[:4]) + (f" und {len(failed) - 4} weitere" if len(failed) > 4 else "") + "."
        if any("HTTP 40" in f for f in failed):
            text += " In Plex muss unter Einstellungen, Bibliothek das Löschen von Medien erlaubt sein."
    if state["tell"]:
        await c.hub.say(c.uid, text)
    return text, not failed


@router.get("/stand")
async def progress(c: Ctx = Depends(admin)) -> Response:
    if c.view.deleting:
        return c.html("doppelt_stand.html", running=c.view.deleting)
    return Response("", headers={"HX-Trigger": "neu"})
