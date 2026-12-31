"""Quality and language as chosen in the web page → a quality profile of Radarr/Sonarr. A missing one is created
(qprofiles.py), never above what the user may load."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..sources.arr import ArrError
from . import qprofiles
from .users import quality_label

SOUNDS = {"de": "Deutsch", "de+en": "Deutsch und Englisch", "en": "Nur Englisch"}
ANY = "any"  # the profile says nothing about languages
BEST = (720, 1080, 2160)  # what can be wanted at best
FLOORS = (480, *BEST)  # and what is taken as long as there is nothing better
NEED = {"de": ["German"], "de+en": ["German", "English"], "en": ["English"]}


def sound_of(profile: dict) -> str:
    """de | de+en | en | any"""
    lang = ((profile.get("language") or {}).get("name") or "Any").lower()
    if lang in ("german", "english"):
        return lang[:2] if lang == "english" else "de"
    scores = [((f.get("name") or "").lower(), f.get("score") or 0) for f in profile.get("formatItems") or []]
    de = max((s for n, s in scores if ("german" in n or "deutsch" in n) and s > 0), default=0)
    en = max((s for n, s in scores if ("english" in n or "englisch" in n) and s > 0), default=0)
    need = profile.get("minFormatScore") or 0
    if de and en and need > max(de, en):
        return "de+en"
    if de:
        return "de"
    return "en" if en and need > 0 else ANY


@dataclass
class Choice:
    name: str
    res: int
    sound: str
    wish: qprofiles.ProfileWish | None = None  # to be created first

    @property
    def text(self) -> str:
        return f"„{self.name}“" + (" (wird neu angelegt)" if self.wish else "")


async def default(tools: Any, kind: str, uid: int) -> tuple[int, str]:
    """Resolution and sound that are preselected: those of the standard profile, below the user's limit."""
    svc, cap = tools._svc(kind), tools.max_quality(uid)
    prof = await svc.resolve_profile(None)
    res = qprofiles.max_resolution(prof) or 1080
    if cap and res > cap:
        res = cap
    return min((r for r in BEST if r >= res), default=2160), sound_of(prof)


async def choose(tools: Any, kind: str, uid: int, res: int, sound: str, floor: int = 480) -> Choice:
    """floor: nothing below this is taken. ArrError if the quality is above the user's limit."""
    cap = tools.max_quality(uid)
    if res not in BEST or floor not in FLOORS or floor > res or sound not in (*SOUNDS, ANY):
        raise ArrError("Diese Auswahl gibt es nicht.")
    if cap and res > cap:
        raise ArrError(f"{quality_label(res)} ist für dich gesperrt. Höchstens: {quality_label(cap)}.")
    svc = tools._svc(kind)
    profiles = await svc.quality_profiles()
    standard = (await svc.resolve_profile(None))["name"]
    # without a lower limit the standard profile will do: the autopilot takes what lies below it. With one, only a profile that says so
    fits = [p for p in profiles if qprofiles.max_resolution(p) == res and sound_of(p) == sound and not qprofiles.floor(p)
            and (tools.autopilot is not None or qprofiles.min_resolution(p) <= floor)] if floor == FLOORS[0] else []
    fits.sort(key=lambda p: p["name"] != standard)
    if fits:
        return Choice(fits[0]["name"], res, sound)
    label = "4K" if res == 2160 else f"{res}p"
    name = qprofiles.floor_name(f"{label} {SOUNDS[sound]}" if sound in SOUNDS else label, res, floor)
    if same := next((p for p in profiles if p["name"].lower() == name.lower()), None):
        if cap and not 0 < qprofiles.max_resolution(same) <= cap:
            raise ArrError(f"Das Profil „{name}“ erlaubt mehr, als du darfst. Sag dem Admin Bescheid.")
        return Choice(same["name"], res, sound)
    need = NEED.get(sound, [])
    return Choice(name, res, sound, qprofiles.ProfileWish(
        name, ["radarr" if kind == "movie" else "sonarr"], floor, res, list(need), only=sound == "en"))


async def ensure(tools: Any, kind: str, c: Choice) -> str:
    """Creates the profile if needed and returns its name."""
    if c.wish is not None:
        svc = tools._svc(kind)
        text = await qprofiles.create(svc, c.wish)
        if not any(p["name"].lower() == c.name.lower() for p in await svc.quality_profiles()):
            raise ArrError(text.lstrip("⚠️ "))
        c.wish = None
    return c.name
