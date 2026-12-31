"""🩺 Is everything fine? What is wrong, why, what to do about it, and what can be repaired with one click.

`look` asks the services once and collects what the schedules already know. `repair` does what a point offers in `fix`.
Links are written as "app:radarr/settings/indexers" (another program) or "/downloads" (a page here); the web page turns
the first kind into an address."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

from .. import version
from ..sources.arr import ArrError
from ..sources.plex import PlexError
from ..sources.sabnzbd import SabError
from . import arrhealth, dupes, extras, health, tidy
from .compare import OK
from .overview import PROBLEM, SEARCHING

log = logging.getLogger(__name__)

BAD, WARN, HINT = "bad", "warn", "off"
LONG = 8  # tries after which a wish needs a second look
SHOWN = 8  # wishes with a problem, one by one
HEALED = 20  # what was repaired without anybody asking

RECENT = 15 * 60  # seconds: older complaints of SABnzbd are over
NO_LINE = re.compile(r"timed? ?out|connect|verbind|refused|resolve|unreachable|erreich", re.I)
MIXED = 20  # so many folders named like a release are no accident
RELEASE = re.compile(r"(?:480|576|720|1080|2160)[pi]\b.*-\w+$|[ ._-][xh]\.?26[45]\b|web-?(?:dl|rip)|blu-?ray|hdtv|dvdrip", re.I)

SETTINGS = {"Radarr": "radarr", "Sonarr": "sonarr", "Chaptarr": "chaptarr", "SABnzbd": "sab", "TMDB": "tmdb", "Plex": "medien", "Jellyfin": "medien"}
WHERE = {"indexers": "/settings/indexers", "clients": "/settings/downloadclients"}
PLACE = {"RootFolderCheck": "/settings/mediamanagement", "RemotePathMappingCheck": "/settings/downloadclients", "ImportMechanismCheck": "/settings/downloadclients",
         "UpdateCheck": "/system/updates", "IndexerCategories": "/settings/indexers", "ApiKeyValidationCheck": "/settings/general", "ProxyCheck": "/settings/general"}
JOBS = {"ueberwachung": "Dienste prüfen", "speicher": "Speicherplatz prüfen", "update": "Nach Updates sehen"}


@dataclass
class Point:
    level: str
    title: str
    text: str = ""
    advice: str = ""
    links: list[tuple[str, str]] = field(default_factory=list)
    fix: tuple[str, str] | None = None  # (label, action for `repair`)
    mute: str = ""  # Service|source: may be silenced


@dataclass
class State:
    points: list[Point] = field(default_factory=list)
    fine: list[str] = field(default_factory=list)  # what was looked at and is in order

    @property
    def bad(self) -> int:
        return sum(p.level != HINT for p in self.points)

    @property
    def fixes(self) -> list[Point]:
        return [p for p in self.points if p.fix]


def _why(name: str, detail: str) -> str:
    low = detail.lower()
    if any(x in low for x in ("401", "403", "api-key", "api key", "schlüssel", "unauthorized")):
        return f"Der API-Schlüssel passt nicht. In {name} nachsehen und in den Einstellungen neu eintragen."
    if name == "TMDB":
        return "Hat der Server Internet? Stimmt der Schlüssel?"
    if name == "Plex":
        return "Läuft Plex? Wenn ja: unter „Mein Konto“ einmal trennen und neu verbinden."
    return f"Läuft der Container von {name}? Wenn ja: Stimmen Adresse und Port in den Einstellungen?"


async def look(hub: Any, view: Any) -> State:
    out = State()
    checks, warnings, disks, wishes, usenet, mixed = await asyncio.gather(
        health.run_checks(bot=None, provider=None, model="", radarr=hub.radarr, sonarr=hub.sonarr, sab=hub.sab, tmdb=hub.tmdb,
                          plex=hub.plex_probe(), light=True, chaptarr=hub.tools.chaptarr),
        _warnings(hub), extras.disks(hub.radarr, hub.sonarr, hub.tools.chaptarr), _wishes(view),
        _usenet(hub), _mixed(hub))
    _services(hub, out, checks)
    _missing(hub, out)
    out.points += usenet + warnings + mixed
    low = extras.low_disks(disks, hub.cfg.disk_warn_gb)
    for d in low:
        out.points.append(Point(BAD, "Wenig Speicherplatz", f"{d.path}: nur noch {dupes.size_text(d.free)} frei.",
                                "Doppeltes und Gesehenes löschen schafft am schnellsten Platz.",
                                [("Doppeltes ansehen", "/aufraeumen?liste=doppelt"), ("Gesehenes ansehen", "/aufraeumen")]))
    if disks and not low:
        out.fine.append("Speicherplatz: " + ", ".join(f"{dupes.size_text(d.free)} frei" for d in disks))
    _wanted(out, wishes)
    await _books(hub, out)
    _library(hub, out)
    for j in hub.clock.jobs.values():
        if j.error:
            out.points.append(Point(WARN, f"Aufgabe „{JOBS.get(j.name, j.name)}“ ist abgebrochen", j.error, "Sie läuft beim nächsten Mal von selbst wieder an.",
                                    fix=("Jetzt noch einmal", f"job:{j.name}")))
    new = hub.update_state.get("latest")
    if new and version.newer(new, version.__version__):
        out.points.append(Point(HINT, f"Version {new} ist da", f"Hier läuft {version.__version__}.", "In Unraid beim Container auf „Update“ gehen.",
                                [("Was ist neu", f"https://github.com/{hub.cfg.update_repo}")]))
    order = {BAD: 0, WARN: 1, HINT: 2}
    out.points.sort(key=lambda p: order[p.level])
    return out


async def _wishes(view: Any) -> list[Any]:
    try:
        return await view.wishes()
    except (ArrError, PlexError) as e:
        log.info("Zustand: Wünsche nicht lesbar: %s", e)
        return []


async def _usenet(hub: Any) -> list[Point]:
    """SABnzbd runs, but gets no connection to the news server: nothing loads, and nobody says so."""
    if hub.sab is None:
        return []
    try:
        said, queue = await asyncio.gather(hub.sab.warnings(), hub.sab.queue())
    except SabError:
        return []
    new = [t for t, at in said if at > time.time() - RECENT and NO_LINE.search(t)]
    if not new or queue.speed_kbps > 1:
        return []
    server = re.search(r"@([\w.-]+)", new[-1])
    return [Point(BAD, f"SABnzbd erreicht {server[1] if server else 'den Usenet-Server'} nicht", re.sub(r"\d+@", "", new[-1])[:200] + (
        f" {len(queue.slots)} Downloads warten." if queue.slots else ""),
        "Meist hilft es, den Container von SABnzbd neu zu starten, bei einem VPN auch den. Danach in SABnzbd unter „Server“ den Server testen: Adresse, Zugang, Zahl der Verbindungen.",
        [("SABnzbd öffnen", "app:sab"), ("Server prüfen", "app:sab/config/server/")])]


async def _mixed(hub: Any) -> list[Point]:
    """Finished downloads in the library folder: the media server shows them a second time."""
    out = []
    for svc in (hub.radarr, hub.sonarr):
        try:
            roots = await svc.root_folders() if svc else []
        except ArrError:
            continue
        for r in roots:
            n = sum(bool(RELEASE.search(str(u.get("name") or ""))) for u in r.get("unmappedFolders") or [])
            if n >= MIXED:
                out.append(Point(WARN, f"{n} Download-Ordner liegen in der Bibliothek", f"{svc.kind} speichert in {r.get('path')}, und dort landen offenbar auch die fertigen Downloads. "
                                 "Der Medienserver zeigt sie dann doppelt.", "In SABnzbd unter „Kategorien“ einen eigenen Ordner eintragen, zum Beispiel fertig/"
                                 f"{'filme' if svc is hub.radarr else 'serien'}. Bestehende Ordner nicht ungesehen löschen: Manche sind vielleicht die einzige Kopie.",
                                 [("Kategorien in SABnzbd", "app:sab/config/categories/"), ("Doppeltes ansehen", "/aufraeumen?liste=doppelt")]))
    return out


async def _homeless(svc: Any, message: str) -> str:
    """Which titles still point to a root folder that is gone."""
    gone = [p.strip().rstrip("/\\") for p in message.partition(":")[2].split(",") if p.strip()]
    if not gone or not hasattr(svc, "library"):
        return ""
    try:
        items = await svc.library()
    except ArrError:
        return ""
    hit = [str(i.get("title") or i.get("authorName") or "?") for i in items if any(str(i.get("path") or "").startswith((g + "/", g + "\\")) for g in gone)]
    if not hit:
        return "Kein Titel nutzt ihn mehr. Vielleicht zeigt noch eine Importliste darauf."
    return f"{len(hit)} Titel {'zeigt' if len(hit) == 1 else 'zeigen'} noch darauf: {', '.join(hit[:8])}" + (f" und {len(hit) - 8} weitere." if len(hit) > 8 else ".")


def _services(hub: Any, out: State, checks: list[health.Check]) -> None:
    for c in checks:
        if c.ok:
            out.fine.append(f"{c.name}: {c.detail}")
        elif c.ok is False:
            links = [("Einstellungen", f"/einstellungen/{SETTINGS.get(c.name, 'system')}")]
            if c.name == "Plex":
                links.append(("Mein Konto", "/ich"))
            elif c.name != "TMDB":
                links.append((f"{c.name} öffnen", f"app:{SETTINGS[c.name]}"))
            out.points.append(Point(BAD, f"{c.name} antwortet nicht", c.detail, _why(c.name, c.detail), links))


def _missing(hub: Any, out: State) -> None:
    """Not set up: what is missed without it."""
    for on, name, text, url in (
            (hub.radarr, "Radarr", "Ohne Radarr gibt es keine Filme.", "/einstellungen/radarr"),
            (hub.sonarr, "Sonarr", "Ohne Sonarr gibt es keine Serien.", "/einstellungen/sonarr"),
            (hub.sab, "SABnzbd", "Ohne SABnzbd fehlen Fortschritt, Tempo und Uhrzeit der Downloads, und hängende Downloads werden nicht erkannt.", "/einstellungen/sab"),
            (hub.tmdb, "TMDB", "Ohne TMDB fehlen deutsche Titel, Termine und Vorschläge. Der Schlüssel ist kostenlos.", "/einstellungen/tmdb"),
            (hub.has_ai, "KI", "Ohne KI versteht „Einfach sagen“ keine freien Sätze. Alles andere läuft.", "/einstellungen/ki"),
            (hub.servers.names, "Plex oder Jellyfin", "Ohne Medienserver ist nicht bekannt, was gesehen wurde, was doppelt ist und ob Fertiges wirklich zu sehen ist.", "/ich"),
            (hub.indexer.all(), "Indexer für die Direktsuche", "Findet Titel, die Radarr und Sonarr übersehen, weil sie anders heißen.", "/indexer")):
        if not on:
            out.points.append(Point(HINT, f"{name} ist nicht eingerichtet", text, links=[("Einrichten", url)]))


async def _warnings(hub: Any) -> list[Point]:
    """What Radarr, Sonarr and Chaptarr say about themselves, explained."""
    async def one(svc: Any) -> list[Point]:
        try:
            found = await arrhealth.issues(svc)
        except ArrError:
            return []  # "does not answer" is said already
        out = []
        for i in found:
            if i.mute_key in hub.arr_watch.muted:
                continue
            setting = arrhealth.is_setting(i.source, i.message)
            text = (arrhealth.EXPLAIN_SETTING if setting else arrhealth.EXPLAIN).get(i.source, "").format(svc=svc.kind)
            advice = ""
            if i.source == "RootFolderCheck" and not setting:
                if who := await _homeless(svc, i.message):
                    text += " " + who
                advice = (f"Zuerst nachsehen, wo die Dateien liegen, und sie in den richtigen Ordner verschieben. Dann in {svc.kind} die Titel markieren, „Edit“ wählen, den neuen "
                          "Ordner eintragen und die Frage nach dem Verschieben mit Nein beantworten.")
            what = arrhealth.AUTO_FIX.get(i.source)
            fix = None
            if i.source == "IndexerCategories" and i.indexer_id is not None:
                fix = ("Unterkategorien eintragen", f"kategorien:{svc.kind}:{i.indexer_id}")
            elif what and not setting:
                fix = ("Neu testen", f"warnung:{svc.kind}:{i.source}")
            links = [(f"In {svc.kind} öffnen", f"app:{SETTINGS[svc.kind]}{PLACE.get(i.source) or WHERE.get(what or '', '/system/status')}")]
            if i.wiki.startswith("https://"):
                links.append(("Hilfe dazu", i.wiki))
            out.append(Point(BAD if i.kind == "error" else HINT if i.source == "UpdateCheck" or i.kind == "notice" else WARN,
                             f"{svc.kind}: {i.message}", text, advice, links=links, fix=fix, mute=i.mute_key))
        return out

    return [p for part in await asyncio.gather(*(one(s) for s in hub.arr_services.values())) for p in part]


def _wanted(out: State, wishes: list[Any]) -> None:
    bad = [w for w in wishes if w.state == PROBLEM]
    for w in bad[:SHOWN]:
        links = [("Titel öffnen", w.url)] if w.url else [("Wünsche", "/wuensche")]
        fix = None
        if "nicht überwacht" in w.why:
            fix = ("Überwachen und suchen", f"suchen:{w.kind}:{w.arr_id}")
        else:
            links.append(("Downloads", "/downloads"))
        out.points.append(Point(WARN, w.title, w.why, "" if fix else "Hängt der Download länger, wird von selbst eine andere Version geladen.", links, fix))
    if len(bad) > SHOWN:
        out.points.append(Point(WARN, f"Und {len(bad) - SHOWN} weitere Wünsche mit einem Problem", links=[("Alle ansehen", "/wuensche?stand=problem")]))
    old = [w for w in wishes if w.state == SEARCHING and w.tries >= LONG]
    if old:
        names = ", ".join(w.title for w in old[:4]) + (f" und {len(old) - 4} weitere" if len(old) > 4 else "")
        out.points.append(Point(HINT, f"{len(old)} {'Wunsch findet' if len(old) == 1 else 'Wünsche finden'} seit Langem nichts", names,
                                "Oft hilft eine niedrigere Mindestqualität oder eine andere Sprache. Auf der Seite des Titels steht unter „Versionen ansehen“, was es gibt "
                                "und warum es nicht passt.", [("Titel öffnen", old[0].url or "/wuensche")] if len(old) == 1 else [("Ansehen", "/wuensche?stand=sucht")]))
    if wishes and not bad:
        out.fine.append(f"Wünsche: {len(wishes)} offen, keiner mit einem Problem")


async def _books(hub: Any, out: State) -> None:
    for line in await hub.tools.book_access():
        if "❌" not in line:
            continue
        if "Calibre" in line:
            out.points.append(Point(HINT, "Bücher lassen sich nicht umwandeln", "Calibre fehlt, darum kommen Bücher nur im Originalformat."))
        else:
            out.points.append(Point(WARN, "Der Ordner mit den Büchern ist nicht lesbar", line.split("❌", 1)[1].strip().removeprefix("nicht lesbar. "), links=[("Einstellungen", "/einstellungen/chaptarr")]))


def _library(hub: Any, out: State) -> None:
    last = hub.compare.last
    if last.get("error"):
        out.points.append(Point(WARN, "Der Abgleich mit dem Medienserver ging nicht", str(last["error"]), links=[("Abgleich", "/abgleich")]))
    n = sum(v for k, v in (last.get("counts") or {}).items() if k not in (OK, "doppelt", "fremd"))
    if n:
        out.points.append(Point(WARN, f"{n} Titel {'passt' if n == 1 else 'passen'} nicht zum Medienserver", "Nicht zu sehen, falsche Sprache oder zu geringe Auflösung.",
                                "Vieles davon wird bei jedem Abgleich von selbst behoben.", [("Zum Abgleich", "/abgleich")]))
    elif last.get("at") and not last.get("error"):
        out.fine.append("Abgleich mit dem Medienserver: alles ist dort zu sehen")
    if hub.twice.value is not None:
        raw = hub.rules.setting("dupes")
        groups = [g for g in tidy.doubles(hub.twice.value, dupes.wish(raw)) if g.drop]
        if groups:
            free = sum(v.size for g in groups for v in g.versions if v.key in g.drop)
            out.points.append(Point(HINT, f"{len(groups)} Titel {'ist' if len(groups) == 1 else 'sind'} doppelt", f"Beim Löschen werden {dupes.size_text(free)} frei.",
                                    links=[("Ansehen", "/aufraeumen?liste=doppelt")]))


async def repair(hub: Any, uid: int, action: str) -> str:
    """One action of a point. ArrError if it did not work."""
    what, _, rest = action.partition(":")
    if what == "job" and rest in hub.clock.jobs:
        job = hub.clock.jobs[rest]
        await hub.clock.fire(job)
        if job.error:
            raise ArrError(f"Geht noch nicht: {job.error}")
        return "Erledigt."
    if what == "suchen":
        kind, _, arr_id = rest.partition(":")
        if kind in ("movie", "series") and arr_id.isdigit():
            return await hub.tools.resume(uid, kind, int(arr_id))
    if what in ("warnung", "kategorien"):
        name, _, arg = rest.partition(":")
        svc = hub.arr_services.get(name)
        if svc is not None and what == "kategorien" and arg.isdigit():
            return await arrhealth.add_subcategories(svc, int(arg))
        if svc is not None and what == "warnung":
            issue = next((i for i in await arrhealth.issues(svc) if i.source == arg), None)
            return "Die Warnung ist schon weg." if issue is None else await arrhealth.auto_fix(svc, issue, 8.0) or "Das geht nur von Hand."
    raise ArrError("Das gibt es nicht mehr. Bitte neu prüfen.")


def healed(db: Any, text: str, at: str) -> None:
    """Something was repaired without asking anybody: shown on the page."""
    db.set("zustand:behoben", [[at, text], *db.get("zustand:behoben", [])][:HEALED])
