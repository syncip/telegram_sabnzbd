"""Tidying up: lists, protection, the full list before deleting, duplicates on both servers, rules as sentences."""

import re

import pytest

from arrbot.core import dupes, tidy
from arrbot.core.servers import Contents
from arrbot.core.state import utcnow

from .webworld import ADMIN, LENA, Web

JELLY = {"jellyfin_url": "http://jelly", "jellyfin_api_key": "jf-key"}


@pytest.fixture
def go(tmp_path, monkeypatch):
    def run(fn, plex=True, ai=None, **cfg):
        async def inner(w):
            if plex:
                w.link_plex()
            await fn(w)

        Web(tmp_path, monkeypatch, ai=ai, **cfg).run(inner)

    return run


def titles(html):
    return re.findall(r'aria-label="(.*?) \(\d{4}\) auswählen"( disabled)?', html)


@pytest.mark.parametrize("text,want", [
    ("Filme, die alle gesehen haben, nach 60 Tagen löschen", ("watched", "movie", 60, None, False)),
    ("Lösch Serien, die keiner nach einem Jahr angeschaut hat, nur wenn der Platz knapp wird", ("unwatched", "series", 365, 50, False)),
    ("Filme die seit 2 Jahren niemand mehr geschaut hat automatisch löschen", ("stale", "movie", 730, None, True)),
    ("Nie angeschaute Filme und Serien nach 6 Monaten weg, wenn unter 200 GB frei sind", ("unwatched", "all", 180, 200, False)),
    ("alles lange nicht angeschaut, nach einem halben Jahr", ("stale", "all", 182, None, False)),
    ("Gesehenes nach drei Wochen ohne Nachfrage löschen", ("watched", "all", 21, None, True)),
    ("Gesehene Filme nach 30 Tagen löschen, aber nicht automatisch", ("watched", "movie", 30, None, False)),
])
def test_rule_sentences(text, want):
    r = tidy.rule_from(text, 50)
    assert (r["what"], r["kind"], r["days"], r["low_space_gb"], r["auto"]) == want


@pytest.mark.parametrize("text", ["Räum mal auf", "Filme löschen", "gesehene Filme löschen", ""])
def test_unclear_sentences(text):
    assert tidy.rule_from(text, 50) is None


def test_lists_and_protection(go):
    async def t(w):
        assert (await w.lena.get("/aufraeumen")).status_code == 403
        r = await w.admin.get("/aufraeumen")
        assert {x[0] for x in titles(r.text)} == {"Windstille", "Nachtfähre", "Der Leuchtturmwärter", "Zweite Reihe", "Winterhafen"}
        assert {x[0] for x in titles((await w.admin.get("/aufraeumen?liste=lange&tage=365")).text)} == {"Der Leuchtturmwärter", "Winterhafen"}
        never = {x[0] for x in titles((await w.admin.get("/aufraeumen?liste=nie&tage=180")).text)}
        assert never == {"Sand im Getriebe", "Stille Wasser", "Das blaue Haus", "Sturmkinder: Der Turm"}
        # kept, just asked for by somebody else, somebody is in the middle of it
        await w.admin.post("/aufraeumen/behalten", {"titel": f"radarr:{w.world.ids['Windstille']}", "name": "Windstille", "an": "1"})
        w.hub.store.state.requests.append({"kind": "series", "tvdb": 75, "chat_id": LENA, "at": utcnow().isoformat(), "title": "Winterhafen"})
        locked = {x[0] for x in titles((await w.admin.get("/aufraeumen")).text) if x[1]}
        assert locked == {"Windstille", "Winterhafen"}
        w.world.on_server["movie"][13]["seen"].pop("tok-lena")
        w.world.on_server["movie"][13]["half"] = {"tok-lena": 1}
        report = await w.hub.media_report(fresh=True)
        assert w.hub.locked(next(t for t in report.titles if t.title == "Nachtfähre"), ADMIN) == "Lena schaut gerade"
        w.hub.plex_store.remove(LENA)
        assert "Noch kein Plex oder Jellyfin verbunden: Lena" in (await w.admin.get("/aufraeumen")).text

    go(t)


def test_delete_shows_everything_first_and_checks_again(go):
    async def t(w):
        ids = [f"radarr:{w.world.ids['Nachtfähre']}", f"radarr:{w.world.ids['Windstille']}", f"sonarr:{w.world.ids['Winterhafen']}"]
        form = {"liste": "gesehen", "tage": "180", "id": ids}
        assert "nichts ausgewählt" in (await w.admin.post("/aufraeumen/pruefen", {"liste": "gesehen"})).text
        r = await w.admin.post("/aufraeumen/pruefen", form)
        assert all(x in r.text for x in ("Nachtfähre", "Windstille", "Winterhafen", "3 Titel endgültig löschen?")) and not w.world.deleted
        w.hub.rules.keep("radarr", w.world.ids["Windstille"], "Windstille")  # meanwhile
        form["id"].append(f"radarr:{w.world.ids['Kupferberg']}")  # not in this list at all
        r = await w.admin.post("/aufraeumen/loeschen", form)
        assert "2 gelöscht" in r.text and "2 passen nicht mehr" in r.text
        assert sorted(w.world.deleted) == [("radarr", "Nachtfähre"), ("sonarr", "Winterhafen")]

    go(t)


def test_duplicates_in_plex(go):
    async def t(w):
        r = await w.admin.get("/aufraeumen?liste=doppelt")
        ident = re.search(r'name="id" value="(Plex:[^"]+)"', r.text)[1]
        assert "Bleibt: 1080p" in r.text and "Weg: 720p" in r.text
        await w.admin.post("/aufraeumen/loeschen", {"liste": "doppelt", "id": ident})
        assert w.world.deleted == [("plex", ident.rsplit(":", 1)[1])] and w.world.on_server["movie"][16]["copies"] == 1
        assert ("radarr", {"name": "RescanMovie", "movieIds": [w.world.ids["Sand im Getriebe"]]}) in w.world.commands
        await w.admin.post("/aufraeumen/loeschen", {"liste": "doppelt", "id": ident})
        assert len(w.world.deleted) == 1  # the last one is never deleted

    go(t)


def meta(*files):
    return {"type": "movie", "ratingKey": "x", "title": "Zwei", "Guid": [{"id": "tmdb://7"}], "Media": [
        {"id": f"v{i}", "videoResolution": res, "duration": 6_000_000, "bitrate": 5000, "Part": [{"file": f, "size": 5}]} for i, (f, res) in enumerate(files)]}


def test_jellyfin_never_takes_the_good_file_along():
    prefs = dupes.load_prefs(None)
    find = lambda *f: tidy.copies(Contents(metas={"Jellyfin": [meta(*f)]}), prefs)  # noqa: E731
    assert "selben Ordner" in find(("/m/Zwei/a.mkv", "1080"), ("/m/Zwei/b.mkv", "720"))[0].locked
    assert "selben Ordner" in find(("/m/Zwei/gut/a.mkv", "1080"), ("/m/Zwei/b.mkv", "720"))[0].locked
    assert find(("/m/Zwei/a.mkv", "1080"), ("/m/Zwei alt/b.mkv", "720"))[0].locked == ""
    assert find(("/m/Zwei/a.mkv", "1080"), ("/m/Zwei/a.mkv", "1080")) == []  # one file in two libraries is no duplicate


def test_jellyfin_duplicate_page(go):
    async def t(w):
        assert "Jellyfin würde beide löschen" in (await w.admin.get("/aufraeumen?liste=doppelt")).text
        ident = "Jellyfin:m16:m16-1"
        await w.admin.post("/aufraeumen/loeschen", {"liste": "doppelt", "id": ident})
        assert not w.world.deleted

    go(t, plex=False, **JELLY)


def test_rules(go):
    async def t(w):
        r = await w.admin.post("/aufraeumen/regel", {"text": "Filme, die alle gesehen haben, nach 45 Tagen löschen"})
        assert "kommt eine Frage" in r.text
        rule = w.hub.rules.rules()[0]
        assert not rule.auto and "45 Tage" in (await w.admin.get("/teil/regeln")).text
        await w.hub.cleanup_job()
        assert not w.world.deleted  # only asked
        m = w.hub.db.all("SELECT * FROM messages WHERE uid=? ORDER BY id DESC", (ADMIN,))[0]
        assert "Nachtfähre" in m["text"] and "Der Leuchtturmwärter" in m["text"]
        # something else fits by now: it was not in the question, so it stays
        w.hub.db.set(f"cleanup_asked:{rule.id}", [("radarr", w.world.ids["Nachtfähre"])])
        await w.admin.post(f"/meldungen/{m['id']}", {"data": f"c:all:{rule.id}"})
        assert w.world.deleted == [("radarr", "Nachtfähre")]
        # without a question, but never what is protected
        await w.admin.post(f"/aufraeumen/regel/{rule.id}", {"was": "auto"})
        w.hub.store.state.requests.append({"kind": "movie", "tmdb": 15, "chat_id": ADMIN, "at": utcnow().isoformat(), "title": "x"})
        await w.hub.cleanup_job()
        assert ("radarr", "Der Leuchtturmwärter") not in w.world.deleted
        w.hub.store.state.requests.clear()
        await w.hub.cleanup_job()
        assert ("radarr", "Der Leuchtturmwärter") in w.world.deleted
        await w.admin.post(f"/aufraeumen/regel/{rule.id}", {"was": "weg"})
        assert not w.hub.rules.rules()
        assert "nicht verstanden" in (await w.admin.post("/aufraeumen/regel", {"text": "mach sauber"})).text

    go(t)


def test_ai_understands_but_never_deletes_by_itself(go):
    async def t(w):
        await w.admin.post("/aufraeumen/regel", {"text": "Alles, was hier nur rumliegt, sollte irgendwann verschwinden"})
        r = w.hub.rules.rules()[0]
        assert (r.what, r.kind, r.days, r.auto) == ("unwatched", "all", 200, False)

    go(t, ai=lambda s, p: '{"what":"unwatched","kind":"all","days":200,"low_space_gb":null,"auto":true}')
