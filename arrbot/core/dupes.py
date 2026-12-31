"""🧬 Duplicate finder (admin): the same film or episode more than once in Plex. The best version stays.

What counts as "the same" is decided by the content Plex measured, not by file names or sizes:
  - Plex itself put several versions under one title (it matched them to the same film/episode), or two
    titles point to the same film (TMDB/IMDb id) or the same episode of a show (season + number);
  - and the running times are alike: similarity = shorter / longer running time. At or above the
    threshold (default 97 %) it is a duplicate. Somewhat below (down to threshold - 10) it might be
    another cut (Extended, Director's Cut): the bot only offers it one by one and asks. Further apart:
    different content, left alone.
Which version stays: first what must be (`misses`: audio, resolution from/to, size), then what "the best" means
(`goal`): "mix" = the smallest file whose picture is still good enough, "quality" = preferred audio, then
resolution, then bitrate, "small" = the smallest file. All of it can be changed by the admin.

Deleting goes through Plex (the server setting "Allow media deletion" must be on). Radarr/Sonarr rescan
the title afterwards, so they notice which file is left.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from . import books
from .media import size_text

DEFAULT_PREFS = {"languages": ["de", "en"], "resolutions": ["2160", "1080", "720", "576", "480", "sd"],
                 "language_first": True, "similarity": 97,
                 "multi": False, "small": False, "per_resolution": False,
                 "one_format": False,  # books: one of every format stays
                 "must_languages": [], "min_res": 0, "max_res": 0, "max_gb_hour": 0,  # what a version must have (0 = does not matter)
                 "goal": "quality", "enough": "mid",
                 "trust_names": False}  # recognised by its name and just as long: counts as the same
START = {"must_languages": ["de"], "min_res": 1080, "goal": "mix"}  # as long as nobody has chosen anything
ENOUGH = {"low": 2500, "mid": 4500, "high": 8000}  # kbit/s of H.264 at 1080p from which the picture is good enough
RES_SHARE = {"2160": 2.5, "1080": 1.0, "720": 0.5}  # other resolutions need this share of it
CODEC_GAIN = {"HEVC": 1.7, "H265": 1.7, "AV1": 2.1, "VP9": 1.5, "VC1": 0.9, "MPEG4": 0.7, "MSMPEG4V3": 0.6, "MPEG2VIDEO": 0.5, "MPEG2": 0.5}
ODD = ("NONE", "UNKNOWN", "VVC", "H266")  # the server does not know the video: it will hardly play it
LANG = {"ger": "de", "deu": "de", "de": "de", "german": "de", "deutsch": "de", "eng": "en", "en": "en",
        "english": "en", "englisch": "en", "fre": "fr", "fra": "fr", "fr": "fr", "spa": "es", "es": "es",
        "ita": "it", "it": "it", "jpn": "ja", "ja": "ja"}
LANG_NAME = {"de": "Deutsch", "en": "Englisch", "fr": "Französisch", "es": "Spanisch", "it": "Italienisch",
             "ja": "Japanisch"}
UNSURE_SPAN = 10  # percent below the threshold that still get asked about
PREVIEW_LINES = 15
PAGE = 8  # duplicates per page of the full list (with file names: Telegram allows 4096 characters)


def load_prefs(raw: str | None) -> dict:
    out = dict(DEFAULT_PREFS)
    if raw:
        try:
            out.update(json.loads(raw))
        except ValueError:
            pass
    return out


def wish(raw: str | None) -> dict:
    """The saved wish, or what most people want if nobody has changed anything yet."""
    p = load_prefs(raw)
    try:
        saved = json.loads(raw or "{}")
    except ValueError:
        saved = {}
    if "goal" not in saved and all(p[k] == DEFAULT_PREFS[k] for k in ("languages", "resolutions", "language_first", "multi", "small")):
        p.update(START)
    return p


def norm_resolution(r: Any) -> str:
    s = str(r or "").lower().rstrip("p")
    return {"4k": "2160", "uhd": "2160", "fhd": "1080", "hd": "720"}.get(s, s or "sd")


def norm_language(x: Any) -> str | None:
    s = str(x or "").strip().lower()
    return LANG.get(s) or LANG.get(s[:3]) or (s[:2] if len(s) == 2 else None)


@dataclass
class Version:
    rating_key: str  # the Plex title it belongs to
    media_id: int | str  # Jellyfin has letters in it
    title: str
    file: str
    size: int
    duration: int  # ms
    resolution: str
    bitrate: int
    languages: list[str] = field(default_factory=list)
    open_audio: bool = False  # a track without a language: could be German
    codec: str = ""
    library: str = ""
    show_id: int | None = None  # TVDB
    locked: str = ""  # why it must not be deleted
    guess: bool = False  # the title was only recognised by its name
    arr: str = ""  # Radarr | Sonarr: the file it knows
    home: str = ""  # folder of the title that Radarr/Sonarr look into
    fmt: str = ""  # books: epub, pdf …

    @property
    def key(self) -> str:
        return f"{self.rating_key}:{self.media_id}"

    @property
    def height(self) -> int:
        return int(self.resolution) if self.resolution.isdigit() else 480

    @property
    def odd(self) -> bool:
        return self.codec in ODD

    @property
    def picture(self) -> float:
        """Bitrate as if it were H.264: newer codecs need less for the same picture."""
        rate = self.bitrate or (self.size * 8 / self.duration if self.duration else 0)
        return rate * CODEC_GAIN.get(self.codec, 1.0)

    @property
    def gb_hour(self) -> float:
        return self.size / 2**30 / (self.duration / 3_600_000) if self.duration else 0.0

    @property
    def res_text(self) -> str:
        return "4K" if self.resolution == "2160" else f"{self.resolution}p" if self.resolution.isdigit() else "SD"

    @property
    def sound(self) -> str:
        return " + ".join([LANG_NAME.get(x, x) for x in self.languages] + (["unbekannt"] if self.open_audio else [])) or "Ton unbekannt"

    @property
    def head(self) -> str:
        return self.fmt.upper() if self.fmt else f"{self.res_text}, {self.sound}"

    @property
    def label(self) -> str:
        langs = "/".join(LANG_NAME.get(x, x) for x in self.languages) or "Sprache ?"
        return f"{self.res_text} · {langs} · {self.duration // 60000} Min. · {size_text(self.size)}"


@dataclass
class Dupe:
    """One version to delete because a better one of the same content stays."""

    name: str  # "Dune (2021)" / "Dark S01E03"
    keep: Version
    drop: Version
    similarity: float  # percent
    sure: bool
    ext: tuple[str, int | str] | None = None  # ("movie", tmdb) / ("series", show title) for the rescan
    why: str = ""  # not sure: what makes it different


@dataclass
class DupeJob:
    items: list[Dupe] = field(default_factory=list)
    other_cuts: int = 0  # same title, but clearly different running time: left alone
    pos: int = 0
    deleted: list[Dupe] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: int = 0
    page: int = 0
    no_details: int = 0  # titles whose audio languages were not fetched (very big libraries)


def similarity(a: Version, b: Version) -> float:
    if not a.duration or not b.duration:
        return 0.0
    return 100.0 * min(a.duration, b.duration) / max(a.duration, b.duration)


def good_enough(v: Version, prefs: dict) -> bool:
    return v.picture >= ENOUGH.get(str(prefs.get("enough")), ENOUGH["mid"]) * RES_SHARE.get(v.resolution, 0.25)


def misses(v: Version, prefs: dict) -> list[str]:
    """What this version lacks of what it must have, worst first."""
    out = [f"Kein Ton auf {LANG_NAME.get(x, x)}" for x in prefs.get("must_languages") or [] if x not in v.languages]
    low, high, big = (prefs.get(k) or 0 for k in ("min_res", "max_res", "max_gb_hour"))
    if low and v.height < low:
        out.append(f"Unter {'4K' if low == 2160 else f'{low}p'}")
    if high and v.height > high:
        out.append(f"Über {'4K' if high == 2160 else f'{high}p'}")
    if big and v.gb_hour > big:
        out.append(f"Mehr als {big:g} GB pro Stunde")
    return out


def rank(v: Version, prefs: dict) -> tuple:
    """Smaller is better. First that it can be played, then what it must have, then what "the best" means."""
    low, high, big = (prefs.get(k) or 0 for k in ("min_res", "max_res", "max_gb_hour"))
    must = (v.odd, sum(x not in v.languages for x in prefs.get("must_languages") or []), max(0, low - v.height),
            bool(high and v.height > high), bool(big and v.gb_hour > big))
    return must + _best(v, prefs)


def _best(v: Version, prefs: dict) -> tuple:
    langs = prefs.get("languages") or []
    lang = min((langs.index(x) for x in v.languages if x in langs), default=len(langs))
    resolutions = prefs.get("resolutions") or DEFAULT_PREFS["resolutions"]
    res = resolutions.index(v.resolution) if v.resolution in resolutions else len(resolutions)
    first = (lang, res) if prefs.get("language_first", True) else (res, lang)
    more = 0 if prefs.get("multi") and len(v.languages) > 1 else 1
    if prefs.get("goal") == "small":
        return (lang, more, v.size, -v.picture)
    if prefs.get("goal") == "mix":
        enough = good_enough(v, prefs)
        return (lang, not enough, more if enough else 1, v.size if enough else -v.picture, -v.picture)
    return (*first, more, v.size, -v.bitrate) if prefs.get("small") else (*first, more, -v.picture, -v.size)


def reason(v: Version, best: Version, prefs: dict) -> str:
    """Why this one goes and the other one stays."""
    have = misses(best, prefs)
    if lacks := [x for x in misses(v, prefs) if x not in have]:
        return ", ".join(lacks)
    if v.odd and not best.odd:
        return "Videoformat unbekannt, läuft vielleicht nicht"
    more = v.size - best.size
    bigger = f"{size_text(more)} größer" if more > 0 else ""
    if prefs.get("goal") == "mix":
        if good_enough(v, prefs) and bigger:
            return f"{bigger}, das kleinere Bild ist gut genug" if v.height > best.height else f"{bigger}, das Bild der anderen reicht"
        if not good_enough(v, prefs) and good_enough(best, prefs):
            return "Bild zu stark verkleinert"
    if v.height < best.height:
        return "Geringere Auflösung"
    if prefs.get("goal") != "small" and v.picture < best.picture:
        return "Schwächeres Bild"
    return bigger or "Weniger passend"


def versions_of(meta: dict) -> list[Version]:
    out = []
    for m in meta.get("Media") or []:
        parts = m.get("Part") or []
        langs: list[str] = []
        unknown = False
        for p in parts:
            for st in p.get("Stream") or []:
                if st.get("streamType") == 2:
                    code = norm_language(st.get("languageCode") or st.get("language"))
                    unknown = unknown or code is None
                    if code and code not in langs:
                        langs.append(code)
        out.append(Version(str(meta.get("ratingKey")), m.get("id") or 0, meta.get("title") or "?",
                           (parts[0].get("file") or "") if parts else "", sum(int(p.get("size") or 0) for p in parts),
                           int(m.get("duration") or meta.get("duration") or 0), norm_resolution(m.get("videoResolution")),
                           int(m.get("bitrate") or 0), langs, unknown or not langs,
                           str(m.get("videoCodec") or "").upper(), str(meta.get("_library") or ""), meta.get("_show")))
    return out


def _ids(meta: dict) -> list[str]:
    return [i for g in meta.get("Guid") or [] if (i := str(g.get("id") or "")).startswith(("tmdb://", "imdb://", "tvdb://"))]


def name_of(meta: dict) -> str:
    if meta.get("type") == "episode":
        return f"{meta.get('grandparentTitle', '?')} S{int(meta.get('parentIndex') or 0):02d}E{int(meta.get('index') or 0):02d}"
    return f"{meta.get('title', '?')} ({meta['year']})" if meta.get("year") else meta.get("title", "?")


def _titles(metas: list[dict]) -> list[list[dict]]:
    """Every title once, with all its entries: other libraries, one shared id is enough, at last the same name and year."""
    by: dict[tuple, list[dict]] = {}  # token -> its title
    names: dict[tuple, list[list[dict]]] = {}
    out: list[list[dict]] = []
    nameless: list[dict] = []
    for m in metas:
        tokens: list[tuple]
        if m.get("type") == "episode":
            show = f"tvdb:{m['_show']}" if m.get("_show") else m.get("grandparentRatingKey") or m.get("grandparentTitle")
            tokens = [("ep", str(show), int(m.get("parentIndex") or 0), int(m["index"]))] if show and m.get("index") is not None else []
        else:
            tokens = [("movie", i) for i in _ids(m)]
            if not tokens:
                nameless.append(m)
                continue
        known = list({id(by[t]): by[t] for t in tokens if t in by}.values())
        if known:
            g, *others = known
        else:
            g, others = [], []
            out.append(g)
        for old in others:  # this entry has the id of both: they were the same title all along
            g += old
            by.update({t: g for t, x in by.items() if x is old})
            old.clear()
        g.append(m)
        by.update({t: g for t in tokens})
    out = [g for g in out if g]
    for g in out:
        if g[0].get("type") != "episode":
            for k in {_name_key(m) for m in g} - {None}:
                names.setdefault(k, []).append(g)  # type: ignore[arg-type]
    for m in nameless:  # the server did not recognise it
        k = _name_key(m)
        same = names.get(k, []) if k else []
        if len(same) == 1:
            same[0].append(m)
        else:
            out.append([m])
            if k and not same:
                names[k] = [out[-1]]
    return out


def _name_key(m: dict) -> tuple | None:
    name = re.sub(r"[^a-z0-9äöüß]+", "", str(m.get("title") or "").lower())
    return (name, int(m["year"])) if name and m.get("year") else None


def groups(metas: list[dict]) -> list[list[dict]]:
    """Titles that are the same content: one title with several versions, or several entries of one title."""
    return [g for g in _titles(metas) if sum(len(x.get("Media") or []) for x in g) > 1]


@dataclass
class Group:
    """One film or episode with all its versions, best first, and what the wishes say about them."""

    id: str
    name: str
    kind: str  # movie | series | book
    show: str  # title of the show
    ext: tuple[str, int | str] | None
    versions: list[Version]
    drop: set[str] = field(default_factory=set)  # keys that may go
    why: dict[str, str] = field(default_factory=dict)  # key -> why it stays although it is not the best one
    better: dict[str, Version] = field(default_factory=dict)  # key -> the version that stays instead of it
    ask: set[str] = field(default_factory=set)  # stays, but a person might see it differently
    lacks: list[str] = field(default_factory=list)  # what even the best version does not have

    @property
    def tvdb(self) -> int | None:
        return self.versions[0].show_id


def collect(metas: list[dict], prefs: dict) -> list[Group]:
    """Everything that is there more than once. Files are never counted twice, however many libraries show them."""
    titles = _titles(metas)
    inside: dict[str, list[str]] = {}  # file -> what is in it: a double episode belongs to both
    for g in titles:
        for path in {p.get("file") for m in g for x in m.get("Media") or [] for p in x.get("Part") or []}:
            if path:
                inside.setdefault(path, []).append(name_of(g[0]))
    out = []
    for g in titles:
        if sum(len(x.get("Media") or []) for x in g) < 2:
            continue
        seen: dict[str, Version] = {}
        for m in g:
            for v in versions_of(m):
                old = seen.setdefault(v.file or v.key, v)
                if old is not v and v.library and v.library not in old.library.split(", "):
                    old.library = f"{old.library}, {v.library}".strip(", ")
        if len(seen) < 2:
            continue
        name = name_of(g[0])
        for v in seen.values():
            if others := [n for n in inside.get(v.file, []) if n != name]:
                v.locked = f"Enthält auch {', '.join(others[:3])}"
        out.append(_group(g, name, list(seen.values())))
        plan(out[-1], prefs)
    return out


def _group(g: list[dict], name: str, versions: list[Version]) -> Group:
    first, ext = g[0], None
    series = first.get("type") == "episode"
    if series:
        ext = ("series", first.get("grandparentTitle") or "")
    elif tm := next((i[7:] for m in g for i in _ids(m) if i.startswith("tmdb://") and i[7:].isdigit()), None):
        ext = ("movie", int(tm))
    out = Group(min(v.key for v in versions), name, "series" if series else "movie", str(first.get("grandparentTitle") or "") if series else "",
                ext, versions)
    if not series and len({bool(_ids(m)) for m in g}) == 2:
        for v in versions:
            v.guess = True
    return out


def plan(g: Group, prefs: dict) -> None:
    """What stays, what may go. Only versions of the same length compete: a longer cut is something else."""
    threshold = float(prefs.get("similarity") or DEFAULT_PREFS["similarity"])
    g.versions.sort(key=lambda v: rank(v, prefs))
    g.drop, g.why, g.better, g.ask = set(), {}, {}, set()
    best = g.versions[0]
    g.lacks = misses(best, prefs)
    cuts: list[list[Version]] = []  # what stays of each length, best first
    for v in g.versions:
        cut = next((c for c in cuts if similarity(c[0], v) >= threshold), None)
        if cut is None:
            if cuts:
                sim = similarity(best, v)
                g.better[v.key] = best
                g.why[v.key] = ("Laufzeit unbekannt" if not sim else f"{abs(v.duration - best.duration) / 60000:.0f} Min. "
                                f"{'länger' if v.duration > best.duration else 'kürzer'}, vielleicht eine andere Fassung")
                if sim >= threshold - UNSURE_SPAN:
                    g.ask.add(v.key)
            cuts.append([v])
            continue
        g.better[v.key] = cut[0]
        german = any("de" in x.languages for x in cut)
        if v.locked:
            g.why[v.key] = v.locked
        elif v.guess and not (prefs.get("trust_names") and similarity(cut[0], v) >= max(99.0, threshold)):
            g.why[v.key] = "Nur am Namen erkannt"
            g.ask.add(v.key)
        elif not german and "de" in v.languages:
            g.why[v.key] = "Einzige Version mit deutschem Ton"
            g.ask.add(v.key)
            cut.append(v)
        elif not german and v.open_audio:
            g.why[v.key] = "Tonspur unbekannt, vielleicht Deutsch"
            g.ask.add(v.key)
        elif prefs.get("per_resolution") and all(x.resolution != v.resolution for x in cut):
            g.why[v.key] = "Beste in dieser Auflösung"
            cut.append(v)
        else:
            g.why[v.key] = reason(v, cut[0], prefs)
            g.drop.add(v.key)


# ---- books ---------------------------------------------------------------------------------------------------------
def collect_books(shelf: list[dict], prefs: dict) -> list[Group]:
    """shelf: [{"id", "title", "author", "files": [{"id", "path", "size"}]}]. The same book may have several entries in Chaptarr."""
    by: dict[tuple, list[dict]] = {}
    for b in shelf:
        by.setdefault(books._key({"title": b["title"], "authorTitle": b["author"]}), []).append(b)
    out = []
    for same in by.values():
        seen: dict[str, Version] = {}
        for b in same:
            for f in b["files"]:
                path = str(f.get("path") or "")
                seen.setdefault(path or str(f["id"]), Version(f"buch{b['id']}", f["id"], b["title"], path, int(f.get("size") or 0), 0, "", 0,
                                                              fmt=books.ext_of(path.replace("\\", "/")) or "Buch"))
        if len(seen) < 2:
            continue
        vs = list(seen.values())
        out.append(Group(min(v.key for v in vs), " – ".join(x for x in (same[0]["title"], same[0]["author"]) if x), "book", "", None, vs))
        plan_books(out[-1], prefs)
    return out


def _numbers(path: str) -> list[str]:
    """The numbers in a file name; "Titel (1).epub" is a copy, not a first volume."""
    name = path.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
    return re.findall(r"\d+", re.sub(r"[ _]\(\d\)$", "", name))


def plan_books(g: Group, prefs: dict) -> None:
    """Only a second file of the same format in the same entry is surely too much. Everything else a person decides."""
    order = {f: i for i, f in enumerate(books.FORMATS)}
    g.versions.sort(key=lambda v: (order.get(v.fmt, len(order)), -v.size))
    g.drop, g.why, g.better, g.ask = set(), {}, {}, set()
    stay: list[Version] = []
    for v in g.versions:
        better = next((x for x in stay if x.fmt == v.fmt), stay[0] if stay and prefs.get("one_format") else None)
        if better is None:
            if stay:
                g.better[v.key], g.why[v.key] = stay[0], "Anderes Format"
            stay.append(v)
            continue
        g.better[v.key] = better
        if v.rating_key != better.rating_key:
            g.why[v.key] = "Eigener Eintrag in Chaptarr, vielleicht eine andere Ausgabe"
        elif _numbers(v.file) != _numbers(better.file):
            g.why[v.key] = "Andere Zahl im Dateinamen, vielleicht ein anderer Band"
        else:
            g.why[v.key] = "Dasselbe noch einmal" if v.fmt == better.fmt else "Anderes Format"
            g.drop.add(v.key)
            continue
        g.ask.add(v.key)
        stay.append(v)


def find(metas: list[dict], prefs: dict) -> DupeJob:
    """metas: Plex titles with their Media (and audio streams for the groups that matter)."""
    job = DupeJob()
    for g in collect(metas, prefs):
        for v in g.versions[1:]:
            best = g.better[v.key]
            sure = v.key in g.drop
            if sure or v.key in g.ask:
                job.items.append(Dupe(g.name, best, v, similarity(best, v), sure, g.ext, "" if sure else g.why[v.key]))
            elif not v.locked and similarity(best, v) < float(prefs.get("similarity") or DEFAULT_PREFS["similarity"]):
                job.other_cuts += 1
    job.items.sort(key=lambda d: (not d.sure, -d.drop.size))
    return job


# ---- texts -----------------------------------------------------------------------------------
def _res(n: int) -> str:
    return "4K" if n == 2160 else f"{n}p"


def must_text(prefs: dict) -> str:
    out = []
    if prefs.get("must_languages"):
        out.append("Ton auf " + " und ".join(LANG_NAME.get(x, x) for x in prefs["must_languages"]))
    if prefs.get("min_res"):
        out.append(f"mindestens {_res(prefs['min_res'])}")
    if prefs.get("max_res"):
        out.append(f"höchstens {_res(prefs['max_res'])}")
    if prefs.get("max_gb_hour"):
        out.append(f"höchstens {prefs['max_gb_hour']:g} GB pro Stunde")
    return ", ".join(out)


def prefs_text(prefs: dict) -> str:
    must = must_text(prefs)
    if prefs.get("goal") in ("mix", "small"):
        best = "die kleinste Datei, deren Bild noch gut genug ist" if prefs["goal"] == "mix" else "die kleinste Datei"
        more = "; mehrere Sprachen bevorzugt" if prefs.get("multi") else ""
        more += "; je Auflösung bleibt eine" if prefs.get("per_resolution") else ""
        return (f"Muss haben: {must or 'nichts Bestimmtes'}. Davon bleibt {best}{more}. Gleich ab {prefs.get('similarity'):g} % gleicher Laufzeit.")
    langs = " vor ".join(LANG_NAME.get(x, x) for x in prefs.get("languages") or []) or "egal"
    res = prefs.get("resolutions") or []
    res_t = " vor ".join(("4K" if r == "2160" else f"{r}p" if r.isdigit() else r.upper()) for r in res[:3])
    more = "".join(text for k, text in (("multi", "; mehrere Sprachen bevorzugt"), ("small", "; sonst die kleinere Datei"),
                                        ("per_resolution", "; je Auflösung bleibt eine")) if prefs.get(k))
    order = "Sprache zuerst" if prefs.get("language_first", True) else "Auflösung zuerst"
    return ((f"Muss haben: {must}. " if must else "") + f"Behalten wird: {langs}; Auflösung {res_t}; {order}{more}. Gleich ab {prefs.get('similarity')} % "
            "gleicher Laufzeit.")


def preview(job: DupeJob, prefs: dict) -> tuple[str, list[tuple[str, str]]]:
    sure = [d for d in job.items if d.sure]
    unsure = [d for d in job.items if not d.sure]
    lines = ["🧬 Duplikate in Plex", prefs_text(prefs)]
    if not job.items:
        lines.append("\n👍 Keine Duplikate gefunden.")
    if sure:
        lines.append(f"\n🗑 {len(sure)} doppelte Versionen · {size_text(sum(d.drop.size for d in sure))}:")
        lines += [f"• {d.name}: weg {d.drop.label} – bleibt {d.keep.label}" for d in sure[:PREVIEW_LINES]]
        if len(sure) > PREVIEW_LINES:
            lines.append(f"… und {len(sure) - PREVIEW_LINES} weitere")
    if unsure:
        lines.append(f"\n❓ {len(unsure)} ähnlich, aber nicht sicher gleich (andere Schnittfassung?) – "
                     "die frage ich einzeln:")
        lines += [f"• {d.name}: {d.why or f'{d.similarity:.0f} % ähnlich'}" for d in unsure[:6]]
    if job.other_cuts:
        lines.append(f"\nℹ️ {job.other_cuts}× gleicher Titel mit deutlich anderer Laufzeit – lasse ich in Ruhe.")
    if job.no_details:
        lines.append(f"ℹ️ Bei {job.no_details} Titeln kenne ich die Tonspuren nicht (sehr große Bibliothek) – "
                     "dort entscheidet die Auflösung.")
    buttons: list[tuple[str, str]] = []
    if sure:
        buttons.append((f"🗑 Alle {len(sure)} sicheren löschen ({size_text(sum(d.drop.size for d in sure))})", "all"))
    if job.items:
        buttons += [("📋 Alle anzeigen (mit Dateien)", "list"), ("👆 Einzeln durchgehen", "one"),
                    ("✖️ Abbrechen", "no")]
    return "\n".join(lines), buttons


def _short(path: str, n: int = 70) -> str:
    name = path.replace("\\", "/").rsplit("/", 1)[-1]
    return name if len(name) <= n else name[: n - 1] + "…"


def full_list(job: DupeJob) -> tuple[str, list[tuple[str, str]]]:
    """One page of all duplicates: what goes, what stays, with the file names. Nothing is deleted here."""
    pages = max(1, -(-len(job.items) // PAGE))
    job.page = max(0, min(job.page, pages - 1))
    start = job.page * PAGE
    lines = [f"📋 Duplikate {start + 1}–{min(start + PAGE, len(job.items))} von {len(job.items)}"
             + (f" (Seite {job.page + 1}/{pages})" if pages > 1 else "")]
    for i, d in enumerate(job.items[start:start + PAGE], start + 1):
        mark = "" if d.sure else f" ❓ {d.why}"
        lines.append(f"\n{i}. {d.name}{mark}")
        lines.append(f"   🗑 {d.drop.label}\n      {_short(d.drop.file)}")
        lines.append(f"   ✅ {d.keep.label}\n      {_short(d.keep.file)}")
    nav: list[tuple[str, str]] = []
    if job.page > 0:
        nav.append(("◀️ Zurück", "pg:prev"))
    if job.page < pages - 1:
        nav.append(("Weiter ▶️", "pg:next"))
    sure = [d for d in job.items if d.sure]
    buttons = nav + [("👆 Einzeln durchgehen", "one")]
    if sure:
        buttons.append((f"🗑 Alle {len(sure)} sicheren löschen ({size_text(sum(d.drop.size for d in sure))})", "all"))
    buttons.append(("✖️ Fertig", "no"))
    return "\n".join(lines), buttons


def one(job: DupeJob) -> tuple[str, list[tuple[str, str]]]:
    d = job.items[job.pos]
    head = f"🧬 {job.pos + 1}/{len(job.items)}: {d.name}"
    if not d.sure:
        head += f"\n❓ {d.why}."
    text = f"{head}\n🗑 Weg: {d.drop.label}\n✅ Bleibt: {d.keep.label}"
    return text, [("🗑 Schlechtere löschen", "del"), ("➡️ Beide behalten", "skip"), ("⏹ Stopp", "stop")]


def summary(job: DupeJob, cancelled: bool = False) -> str:
    if cancelled and not job.deleted:
        return "✖️ Abgebrochen – nichts gelöscht."
    lines = [f"🗑 {len(job.deleted)} doppelte Versionen gelöscht · {size_text(sum(d.drop.size for d in job.deleted))} frei."]
    if job.skipped:
        lines.append(f"➡️ Beide behalten: {job.skipped}")
    if job.failed:
        lines.append("⚠️ Nicht gelöscht: " + "; ".join(job.failed[:5]))
        if any("403" in f or "401" in f for f in job.failed):
            lines.append("Tipp: In Plex unter Einstellungen → Bibliothek „Löschen von Medien durch Clients "
                         "erlauben“ einschalten.")
    return "\n".join(lines)


def res_number(text: Any) -> int:
    """'1080p oder besser' -> 1080, 'egal' -> 0."""
    m = re.search(r"4k|uhd|2160|1080|720|576|480", str(text or "").lower())
    return int(norm_resolution(m[0])) if m else 0


def parse_resolutions(text: str) -> list[str]:
    """'1080p vor 4K' -> ['1080', '2160', ...rest]."""
    found = [norm_resolution(x) for x in re.findall(r"4k|uhd|2160p?|1080p?|720p?|576p?|480p?|sd", text.lower())]
    rest = [r for r in DEFAULT_PREFS["resolutions"] if r not in found]
    return list(dict.fromkeys(found)) + rest
