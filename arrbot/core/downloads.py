"""'Meine Downloads': running, waiting and finished downloads as a phone-friendly Telegram message.

Built entirely in code from Radarr/Sonarr queue + SABnzbd + the bot's own history, so
showing it costs no AI tokens.
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from typing import Callable

from ..sources.arr import ArrError
from ..sources.sabnzbd import SabQueue, SabSlot, eta_text, size_text
from .state import Store, utcnow

log = logging.getLogger(__name__)

BAR_WIDTH = 10
MAX_ACTIVE = 8
MAX_WAITING = 8
MAX_FINISHED = 8

DOWNLOADING, QUEUED, PAUSED, IMPORTING, PROBLEM = "downloading", "queued", "paused", "importing", "problem"


def bar(pct: float | None, width: int = BAR_WIDTH) -> str:
    """'█████░░░░░' – monospace so it lines up on every phone."""
    if pct is None:
        return "░" * width
    filled = max(0, min(width, round(pct / 100 * width)))
    return "█" * filled + "░" * (width - filled)


def fill(pct: float | None, state: str = "downloading", width: int = BAR_WIDTH) -> str:
    """'🟩🟩🟩⬜⬜⬜⬜⬜⬜⬜' – the bar of a download; yellow while it is paused."""
    full = max(0, min(width, int((pct or 0) / 100 * width + 0.5)))
    return ("🟨" if state == PAUSED else "🟩") * full + "⬜" * (width - full)


IMPORT_TEXT = "📦 Geladen – wird entpackt und einsortiert …"


@dataclass
class Item:
    key: str  # "radarr:12" – matches Tracked.key
    kind: str  # movie | series | book
    title: str
    episodes: list[str] = field(default_factory=list)
    state: str = QUEUED
    pct: float | None = None
    mb_total: float = 0.0
    mb_left: float = 0.0
    eta: str | None = None
    speed: str | None = None
    position: int | None = None
    problems: list[str] = field(default_factory=list)
    loaded: bool = False  # complete, only the import is missing
    owners: list[int] = field(default_factory=list)
    done: int = 0  # series with several downloads as one entry (combine): episodes ready / wanted
    want: int = 0
    nzo: str = ""  # job id in SABnzbd


@dataclass
class Snapshot:
    items: list[Item]
    searching: list[tuple[str, list[int]]]  # (title, owners): added, nothing grabbed yet
    finished: list[dict]
    paused: list[tuple[str, list[int], str | None]] = field(default_factory=list)  # (title, owners, until)
    sab_paused: bool = False
    sab_speed: str | None = None
    sab_ok: bool | None = None  # None = SABnzbd not configured
    jobs: dict[str, dict] = field(default_factory=dict)  # key -> Tracked.job of running series


def _episode(q: dict) -> str | None:
    ep = q.get("episode") or {}
    if not ep:
        return None
    return f"S{ep.get('seasonNumber', 0):02d}E{ep.get('episodeNumber', 0):02d}"


def _arr_state(q: dict) -> str:
    tracked = q.get("trackedDownloadState") or ""
    status = (q.get("status") or "").lower()
    if q.get("trackedDownloadStatus") in ("warning", "error") or tracked in ("importBlocked", "failedPending", "failed"):
        return PROBLEM
    if tracked in ("importPending", "importing") or status == "completed":
        return IMPORTING
    if status == "paused":
        return PAUSED
    if status == "downloading":
        return DOWNLOADING
    return QUEUED


def _from_slot(it: Item, slot: SabSlot, q: SabQueue, now: datetime, tz: tzinfo) -> None:
    """SABnzbd knows better than Radarr/Sonarr: live percentage, real state, finish time."""
    it.pct, it.mb_total, it.mb_left, it.position = slot.percent, slot.mb_total, slot.mb_left, slot.position
    if slot.mb_total:  # finer than SABnzbd's whole numbers
        it.pct = max(0.0, min(100.0, 100 * (slot.mb_total - slot.mb_left) / slot.mb_total)) if slot.mb_left else slot.percent
    if q.paused or slot.status == "Paused":
        it.state = PAUSED
    elif slot.status == "Downloading":
        it.state = DOWNLOADING
        it.speed = q.speed_text
    else:
        it.state = QUEUED
    it.eta = eta_text(slot, now, tz, q.paused)


def combine(items: list[Item], job: dict | None = None) -> Item:
    """All downloads of one title as one entry with one bar. Series: counted by episodes, including the ones that
    are already imported (`job`), so the bar only moves forward."""
    job = job or {}
    done = len(job.get("imported") or [])
    weights = [max(len(i.episodes), 1) for i in items]
    want = max(len(job.get("grabbed") or []), done + sum(weights)) if items[0].kind == "series" else 1
    if len(items) == 1 and want <= weights[0]:
        return items[0]
    states = {i.state for i in items}
    state = next((s for s in (DOWNLOADING, IMPORTING, QUEUED, PAUSED, PROBLEM) if s in states), QUEUED)
    part = sum(w * (100 if i.state == IMPORTING else i.pct or 0) for w, i in zip(weights, items))
    last = max((i for i in items if i.eta), key=lambda i: i.position if i.position is not None else -1, default=None)
    places = [i.position for i in items if i.position is not None]
    return Item(
        key=items[0].key, kind=items[0].kind, title=items[0].title, episodes=[e for i in items for e in i.episodes],
        state=state, pct=(100 * done + part) / want if items[0].kind == "series" else part / len(items),
        mb_total=sum(i.mb_total for i in items), mb_left=sum(i.mb_left for i in items),
        eta=last.eta if last else None, speed=next((i.speed for i in items if i.speed), None),
        position=min(places, default=None), loaded=any(i.loaded for i in items), problems=[p for i in items for p in i.problems],
        owners=items[0].owners, done=done, want=want)


def progress_lines(it: Item) -> list[str]:
    """The bar and what belongs to it (HTML), for the overview and the message that fills up."""
    e = lambda s: html.escape(str(s), quote=False)  # noqa: E731
    if it.state == PROBLEM:
        return [f"⚠️ {e(problem_text(it.problems[0] if it.problems else ''))}"]
    pct = 100.0 if it.state == IMPORTING and it.want <= 1 else it.pct
    out = [f"{fill(pct, it.state)} " + (f"{min(pct, 100):.0f} %" if pct is not None else "? %")]
    if it.want > 1:
        out.append(f"📺 {it.done} von {it.want} Folgen fertig")
    if it.state == IMPORTING:
        return out + [IMPORT_TEXT]
    if it.state == PAUSED:
        return out + ["⏸ Angehalten in SABnzbd"]
    if it.state == QUEUED:
        place = f"⏳ Warteschlange, Platz {it.position + 1}" if it.position is not None else "⏳ Wartet auf den Start"
        return out + [place + (f" · {size_text(it.mb_total)}" if it.mb_total else "")]
    if it.mb_total:
        out.append(f"{size_text(it.mb_total - it.mb_left)} von {size_text(it.mb_total)}"
                   + (f" · ⚡ {e(it.speed)}" if it.speed else ""))
    if it.eta:
        out.append(f"⏱ {e(it.eta)}")
    return out


async def collect(radarr, sonarr, store: Store, sab_queue: SabQueue | None, sab_configured: bool,
                  tz: tzinfo, now: datetime | None = None, chaptarr=None,
                  book_owners: dict[int, list[int]] | None = None) -> Snapshot:
    now = now or utcnow()
    tracked = store.state.tracked
    by_download: dict[str, Item] = {}
    items: list[Item] = []
    for service, svc in (("radarr", radarr), ("sonarr", sonarr), ("chaptarr", chaptarr)):
        if svc is None:
            continue
        try:
            records = await svc.queue()
        except ArrError as e:
            if service != "chaptarr":
                raise
            log.warning("%s", e)  # books are optional: the movie/series overview still comes
            continue
        for q in records:
            arr_id = {"radarr": q.get("movieId"), "sonarr": q.get("seriesId")}.get(service, q.get("bookId"))
            key = f"{service}:{arr_id}"
            did = q.get("downloadId") or f"{key}:{q.get('id')}"
            ep = _episode(q)
            if did in by_download:  # season pack: one download, many episode records
                if ep and ep not in by_download[did].episodes:
                    by_download[did].episodes.append(ep)
                continue
            if service == "chaptarr":
                b, a = q.get("book") or {}, (q.get("author") or {}).get("authorName")
                title = (b.get("title") or q.get("title", "?")) + (f" – {a}" if a else "")
            elif service == "radarr":
                m = q.get("movie") or {}
                title = f"{m.get('title') or q.get('title', '?')}" + (f" ({m['year']})" if m.get("year") else "")
            else:
                title = (q.get("series") or {}).get("title") or q.get("title", "?")
            t = tracked.get(key)
            size, left = float(q.get("size") or 0), float(q.get("sizeleft") or 0)
            it = Item(
                key=key, kind={"radarr": "movie", "sonarr": "series"}.get(service, "book"), title=title,
                episodes=[ep] if ep else [], state=_arr_state(q),
                pct=100 * (size - left) / size if size else None,
                mb_total=size / 2**20, mb_left=left / 2**20,
                owners=list(t.chat_ids) if t else list((book_owners or {}).get(arr_id) or []),
            )
            it.loaded = (q.get("trackedDownloadState") or "").lower() in ("importpending", "importblocked", "importfailed", "importing")
            it.problems = [m for sm in q.get("statusMessages") or [] for m in sm.get("messages") or []]
            if q.get("errorMessage"):
                it.problems.insert(0, q["errorMessage"])
            slot = sab_queue.slots.get(q.get("downloadId") or "") if sab_queue else None
            if slot and it.state != PROBLEM:
                _from_slot(it, slot, sab_queue, now, tz)
            elif it.state == DOWNLOADING and sab_queue and size and left <= 0:
                it.state = IMPORTING  # left SABnzbd's queue: unpacking, Radarr/Sonarr have not noticed yet
            elif it.state == DOWNLOADING and q.get("timeleft"):
                it.eta = f"noch {q['timeleft']}"
            it.nzo = str(q.get("downloadId") or "")
            by_download[did] = it
            items.append(it)

    # Sent to SABnzbd by the bot itself: Radarr/Sonarr do not always list these
    for t in tracked.values() if sab_queue else ():
        for d in t.direct:
            slot = sab_queue.slots.get(d.get("nzo") or "")
            if slot and d["nzo"] not in by_download:
                it = Item(key=t.key, kind="movie" if t.service == "radarr" else "series", title=t.title,
                          owners=list(t.chat_ids), nzo=d["nzo"])
                _from_slot(it, slot, sab_queue, now, tz)
                items.append(it)

    queued_keys = {i.key for i in items}
    searching = [
        (t.title, list(t.chat_ids))
        for t in tracked.values()
        if not t.grabbed and not t.completed and t.key not in queued_keys and t.key not in store.state.paused
    ]
    paused = [(p.get("title", "?"), list(p.get("chat_ids") or []), p.get("until")) for p in store.state.paused.values()]
    return Snapshot(
        items=items,
        searching=searching,
        paused=paused,
        finished=list(reversed(store.state.finished)),
        sab_paused=bool(sab_queue and sab_queue.paused),
        sab_speed=sab_queue.speed_text if sab_queue else None,
        sab_ok=(sab_queue is not None) if sab_configured else None,
        jobs={t.key: t.job for t in tracked.values() if t.job},
    )


def moving(snap: Snapshot, viewer: int, show_all: bool, query: str | None = None) -> bool:
    """Is there a bar in this view that will still change?"""
    return any((show_all or viewer in i.owners) and title_matches(query, i.title) and i.state != PROBLEM
               for i in snap.items)


def without_time(text: str) -> str:
    """The view without its "Stand 12:03" line: only a real change is worth an edit."""
    return text.rsplit("\n\n<i>", 1)[0] if text.endswith("</i>") and "Stand " in text[-60:] else text


def _when(iso: str, now: datetime, tz: tzinfo) -> str:
    t = datetime.fromisoformat(iso).astimezone(tz)
    days = (now.astimezone(tz).date() - t.date()).days
    if days == 0:
        return f"heute {t:%H:%M}"
    if days == 1:
        return f"gestern {t:%H:%M}"
    return f"{t:%d.%m.}"


def _icon(it: Item) -> str:
    return {"movie": "🎬", "book": "📚"}.get(it.kind, "📺")


def _eps(it: Item) -> str:
    if not it.episodes:
        return ""
    eps = sorted(it.episodes)
    txt = ", ".join(eps[:4]) + (f" +{len(eps) - 4}" if len(eps) > 4 else "")
    return f" · {txt}"




# Common Radarr/Sonarr import messages in plain German (the original text follows in italics).
PROBLEM_TEXT = [
    ("matched to series by id", "Release passt nur per ID, nicht per Name"),
    ("matched to movie by id", "Release passt nur per ID, nicht per Name"),
    ("automatic import is not possible", "Automatischer Import nicht möglich"),
    ("no files found are eligible for import", "Keine importierbaren Dateien gefunden"),
    ("not an upgrade", "Keine Verbesserung zur vorhandenen Datei"),
    ("sample", "Nur ein Sample heruntergeladen"),
    ("unknown series", "Serie nicht erkannt"),
    ("unknown movie", "Film nicht erkannt"),
    ("unable to parse", "Dateiname nicht erkannt"),
    ("episode was not found", "Folge nicht gefunden"),
    ("download client", "Problem mit dem Download-Programm"),
    ("password", "Archiv ist passwortgeschützt"),
    ("already imported", "Schon einmal übernommen"),
    ("found archive file", "Archiv ist nicht entpackt"),
    ("was unexpected considering", "Die Folgen in den Dateinamen passen nicht zum Release"),
    ("not imported or missing", "Nicht alle Folgen ließen sich zuordnen"),
    ("does not exist", "Der Ordner ist für das Programm nicht sichtbar"),
    ("couldn't find similar", "Buch nicht sicher erkannt"),
    ("match is not close enough", "Buch nicht sicher erkannt"),
    ("unknown book", "Buch nicht erkannt"),
    ("unknown author", "Autor nicht erkannt"),
    ("has unmatched tracks", "Mehrere Dateien, nicht alle erkannt"),
]


def problem_text(msg: str) -> str:
    low = msg.lower()
    for needle, text in PROBLEM_TEXT:
        if needle in low:
            return text
    return "Problem beim Download"


TOOLS = {"movie": "Radarr", "series": "Sonarr", "book": "Chaptarr"}


def explain(it: Item) -> tuple[str, str]:
    """(in German, the words of the program itself if they say more). Loaded is loaded: not "a problem with the download"."""
    raw = next((p for p in it.problems if problem_text(p) != "Problem beim Download"), it.problems[0] if it.problems else "")
    text = problem_text(raw)
    if text == "Problem beim Download" and it.loaded:
        text = f"Fertig geladen, aber {TOOLS[it.kind]} übernimmt es nicht"
    return text, raw[:300]


def _norm(s: str) -> str:
    return re.sub(r"[^0-9a-zäöüß]+", " ", s.lower()).strip()


def title_matches(query: str | None, title: str) -> bool:
    """Every word of the query appears in the title ('married children' ~ 'Married... with Children (1987)')."""
    if not query:
        return True
    t = _norm(title)
    return all(w in t for w in _norm(query).split())


def render(snap: Snapshot, viewer: int, show_all: bool, name_of: Callable[[int], str],
           tz: tzinfo, now: datetime | None = None, show_finished: bool = True, query: str | None = None,
           live: bool = False) -> str:
    """live: the message updates itself (live.py). HTML for Telegram. show_all: everybody's downloads (admin). show_finished: include the done list.
    query: only titles matching it (status of one search)."""
    now = now or utcnow()
    e = lambda s: html.escape(str(s), quote=False)  # noqa: E731

    def mine(owners: list[int], title: str = "") -> bool:
        return (show_all or viewer in owners) and title_matches(query, title)

    def who(owners: list[int], inline: bool = False) -> str:
        if not show_all:
            return ""
        others = [name_of(o) for o in owners if o != viewer]
        if not others:
            return ""
        return (" " if inline else "\n") + f"👤 {e(', '.join(others))}"

    items = [i for i in snap.items if mine(i.owners, i.title)]
    # One entry per title: ten episodes are one bar, not ten
    by_key: dict[str, list[Item]] = {}
    for i in items:
        if i.state != PROBLEM:
            by_key.setdefault(i.key, []).append(i)
    items = [i for i in items if i.state == PROBLEM] + [combine(v, snap.jobs.get(k)) for k, v in by_key.items()]
    running = [i for i in items if i.state in (DOWNLOADING, IMPORTING)]
    problems = [i for i in items if i.state == PROBLEM]
    waiting = sorted((i for i in items if i.state in (QUEUED, PAUSED)),
                     key=lambda i: i.position if i.position is not None else 999)
    searching = [(t, o) for t, o in snap.searching if mine(o, t)]
    finished = [f for f in snap.finished if mine(f.get("chat_ids") or [], f.get("title") or "")]
    paused = [(t, o, u) for t, o, u in snap.paused if mine(o, t)]

    if query:
        out = [f"<b>📥 Status: {e(query)}</b>"]
    else:
        out = [f"<b>📥 {'Alle Downloads' if show_all else 'Deine Downloads'}</b>"]
    if snap.sab_ok is False:
        out.append("<i>⚠️ SABnzbd gerade nicht erreichbar – Angaben aus Radarr/Sonarr.</i>")
    elif snap.sab_paused:
        out.append("⏸ <b>SABnzbd ist pausiert</b>")
    elif snap.sab_speed and any(i.state == DOWNLOADING for i in items):
        out.append(f"⚡ {e(snap.sab_speed)} gesamt")

    if running:
        out.append("\n<b>⬇️ Läuft gerade</b>")
        for n, it in enumerate(running[:MAX_ACTIVE]):
            out.append(("\n" if n else "") + "\n".join([f"{_icon(it)} <b>{e(it.title)}</b>{e(_eps(it))}", *progress_lines(it)]) + who(it.owners))
        if len(running) > MAX_ACTIVE:
            out.append(f"<i>… und {len(running) - MAX_ACTIVE} weitere</i>")

    if problems:
        # One entry per title and problem, not one per episode.
        groups: dict[tuple[str, str], list[Item]] = {}
        for it in problems:
            raw = it.problems[0] if it.problems else ""
            groups.setdefault((it.title, problem_text(raw)), []).append(it)
        out.append("\n<b>⚠️ Braucht Eingriff</b>")
        for (title, text), its in list(groups.items())[:MAX_ACTIVE]:
            eps = sorted({ep for i in its for ep in i.episodes})
            ep_txt = (" · " + ", ".join(eps[:4]) + (f" +{len(eps) - 4}" if len(eps) > 4 else "")) if eps else ""
            tool = {"movie": "Radarr", "book": "Chaptarr"}.get(its[0].kind, "Sonarr")
            raw = its[0].problems[0] if its[0].problems else ""
            detail = f"\n   <i>{e(raw[:110] + ('…' if len(raw) > 110 else ''))}</i>" if raw and text == "Problem beim Download" else ""
            owners = sorted({o for i in its for o in i.owners})
            out.append(
                f"{_icon(its[0])} <b>{e(title)}</b>{e(ep_txt)}\n"
                f"   {e(text)}{detail}\n"
                f"   👉 {tool} → Aktivität → Warteschlange → manuell importieren" + who(owners)
            )

    if waiting:
        out.append("\n<b>⏳ Warteschlange</b>")
        for it in waiting[:MAX_WAITING]:
            state = "⏸ pausiert" if it.state == PAUSED else (f"Platz {it.position + 1}" if it.position is not None else "wartet")
            size = f" · {size_text(it.mb_total)}" if it.mb_total else ""
            some = f"\n    {fill(it.pct, it.state)} {it.pct:.0f} %" if it.pct else ""  # started, now waiting
            out.append(f"{_icon(it)} {e(it.title)}{e(_eps(it))}{some}\n    {state}{size}" + who(it.owners))
        if len(waiting) > MAX_WAITING:
            out.append(f"<i>… und {len(waiting) - MAX_WAITING} weitere</i>")

    if searching:
        out.append("\n<b>🔍 Gesucht, noch kein Release</b>")
        out += [f"• {e(t)}" + who(o, inline=True) for t, o in searching[:MAX_WAITING]]
        if len(searching) > MAX_WAITING:
            out.append(f"<i>… und {len(searching) - MAX_WAITING} weitere</i>")

    if paused:
        out.append("\n<b>⏸ Pausiert</b>")
        for t, o, until in paused[:MAX_WAITING]:
            when = f"sucht wieder ab {datetime.fromisoformat(until).astimezone(tz):%d.%m.}" if until else "bis du „weiter“ sagst"
            out.append(f"• {e(t)} <i>– {when}</i>" + who(o, inline=True))

    if show_finished and finished:
        out.append("\n<b>✅ Fertig</b>")
        for f in finished[:MAX_FINISHED]:
            out.append(f"• {e(f['title'])} <i>– {_when(f['at'], now, tz)}</i>" + who(f.get("chat_ids") or [], inline=True))

    if query and not (running or problems or waiting or searching or paused or finished):
        out.append(f"\nZu „{e(query)}“ läuft gerade nichts – weder Download noch Suche."
                   "\nSchon fertig oder noch nicht hinzugefügt? Frag mich einfach. 🎬")
    elif not (running or problems or waiting or searching or paused):
        if show_finished and finished:
            pass
        elif finished:
            out.append("\nGerade läuft nichts. ✅ Fertige Downloads zeigt der Button unten.")
        else:
            out.append("\nGerade läuft nichts. Schreib mir einfach, was du sehen willst. 🎬")
    foot = f"\n<i>Stand {now.astimezone(tz):%H:%M} Uhr" + (" · läuft von selbst weiter" if live else "") + "</i>"
    body = "\n".join(out)
    while len(body) + len(foot) + 2 > 4096:  # whole lines only: a cut tag would make Telegram refuse the message
        body = body.rsplit("\n", 1)[0]
    return f"{body}\n{foot}"
