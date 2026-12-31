"""At best 1080p, at least 480p: understood, turned into a profile, kept by the autopilot. And the speed limit typed by hand."""

import pytest

from arrbot.ai.understand import rules
from arrbot.core import qprofiles
from arrbot.core.autopilot import from_arr

from .fakeworld import items, release
from .webworld import LENA, Web


@pytest.mark.parametrize("text, title, best, least", [
    ("Dune mindestens 480p besser bis 1080p", "Dune", 1080, 480),
    ("Dune in 1080p, zur Not auch 720p", "Dune", 1080, 720),
    ("Dune 1080p oder schlechter", "Dune", 1080, 480),
    ("Dune nur 1080p", "Dune", 1080, 1080),
    ("Dune 480p bis 1080p", "Dune", 1080, 480),
    ("Dune zwischen 720p und 4K auf Deutsch", "Dune", 2160, 720),
    ("Dune am liebsten 4K, mindestens 1080p", "Dune", 2160, 1080),
    ("Dune ab 720p", "Dune", 0, 720),
    ("Dune in 1080p", "Dune", 1080, 0),
    ("Dune", "Dune", 0, 0),
    ("Dune 480p", "Dune", 720, 480),
    ("1917", "1917", 0, 0),
    ("Ab durch die Hecke", "Ab durch die Hecke", 0, 0),
    ("Nur 48 Stunden", "Nur 48 Stunden", 0, 0)])
def test_understood(text, title, best, least):
    a = rules(text)
    assert (a.title, a.res, a.floor) == (title, best, least)


@pytest.mark.parametrize("name, res, low, want", [("1080p Deutsch", 1080, 480, "1080p Deutsch"), ("1080p Deutsch", 1080, 720, "1080p Deutsch, ab 720p"),
                                                  ("4K Deutsch", 2160, 2160, "Nur 4K Deutsch"), ("1080p Nur Englisch", 1080, 1080, "Nur 1080p, nur Englisch")])
def test_the_limit_stands_in_the_name(name, res, low, want):
    assert qprofiles.floor_name(name, res, low) == want
    assert qprofiles.floor({"name": want}) == (0 if low == 480 else low)


def test_the_autopilot_keeps_to_it():
    r = release("Rote.Erde.2016.German.480p.WEB.h264", 480, size=2)
    assert from_arr(r, 1080, "movie", []) and not from_arr(r, 1080, "movie", [], least=720)


def wish(**kw):
    return {"kind": "movie", "id": "43", "umfang": "all", "ton": "de", **kw}


def test_as_a_profile(tmp_path, monkeypatch):
    async def go(w):
        p = w.world.profiles["radarr"]
        n = len(p)
        r = await w.admin.post("/neu/stand", wish(res="1080", ab="480"))
        assert "am liebsten 1080p, mindestens 480p" in r.text and "Standard Deutsch" in r.text and "neu angelegt" not in r.text
        r = await w.admin.post("/neu/stand", wish(res="1080", ab="720"))
        assert "1080p Deutsch, ab 720p" in r.text and "neu angelegt" in r.text and len(p) == n
        await w.admin.post("/neu/wuenschen", wish(res="1080", ab="1080"))
        assert len(p) == n + 1 and p[-1]["name"] == "Nur 1080p Deutsch"
        assert (qprofiles.min_resolution(p[-1]), qprofiles.max_resolution(p[-1])) == (1080, 1080)
        m = next(m for m in w.world.movies.values() if m["tmdbId"] == 43)
        assert m["qualityProfileId"] == p[-1]["id"] and (await w.hub.pilot._wants(w.hub.radarr, m))[2] == 1080
        # remembered for the next wish, and never above what is wanted
        r = (await w.admin.get("/neu/karte/movie/44?res=720", hx=True)).text
        assert 'value="720" checked' in r.split("Mindestens")[1]
        r = (await w.lena.get("/neu/karte/movie/44?res=1080", hx=True)).text  # everybody for themselves
        assert 'value="480" checked' in r.split("Mindestens")[1]
        assert w.hub.db.get(f"floor:{LENA}") is None

    Web(tmp_path, monkeypatch).run(go)


def test_the_search_field_fills_both(tmp_path, monkeypatch):
    async def go(w):
        r = (await w.admin.post("/neu/suche", {"q": "Der Fahrplan mindestens 720p, besser bis 1080p"})).text
        best, least = r.split("Mindestens")
        assert 'value="1080" checked' in best and 'value="720" checked' in least

    Web(tmp_path, monkeypatch).run(go)


def test_without_autopilot_the_profile_itself_reaches_down(tmp_path, monkeypatch):
    async def go(w):
        w.world.profiles["radarr"][0]["items"] = items(720, 1080)
        r = await w.admin.post("/neu/stand", wish(res="1080", ab="480"))
        assert "neu angelegt" in r.text and "Standard Deutsch" not in r.text

    Web(tmp_path, monkeypatch, autopilot=False).run(go)


@pytest.mark.parametrize("typed, sent, shown", [("12", "12288K", "12"), ("2,5", "2560K", "2,5"), ("7.5 MB/s", "7680K", "7,5"), ("", "0", ""), ("0", "0", ""),
                                                ("schnell", None, ""), ("-3", None, "")])
def test_speed_by_hand(tmp_path, monkeypatch, typed, sent, shown):
    async def go(w):
        await w.lena.post("/downloads/tempo", {"mb": typed})
        assert not w.world.speed_limits  # only the admin
        await w.admin.post("/downloads/tempo", {"mb": typed})
        assert w.world.speed_limits == ([sent] if sent else [])
        page = (await w.admin.get("/downloads")).text
        assert f'value="{shown}"' in page.split('name="mb"')[1][:90] and 'name="mb"' not in (await w.lena.get("/downloads")).text

    Web(tmp_path, monkeypatch).run(go)
