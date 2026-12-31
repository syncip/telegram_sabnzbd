"""The web page with an invented household, to click through: python -m tests.demo [port]. Login: martin or lena, password sehr-geheim.

"leer": the first start instead, with nothing set up (services: http://radarr, http://sonarr, http://sab …, any key)."""

import asyncio
import logging
import os
import sys
import tempfile
from datetime import timedelta

from arrbot import __main__ as main
from arrbot.core.state import utcnow
from arrbot.sources.plex import Account

from .fakeworld import FakeAI, FakeWorld

SETTINGS = {"RADARR_URL": "http://radarr", "RADARR_API_KEY": "k", "SONARR_URL": "http://sonarr", "SONARR_API_KEY": "k", "SABNZBD_URL": "http://sab",
            "SABNZBD_API_KEY": "k", "TMDB_API_KEY": "t", "CHAPTARR_URL": "http://chaptarr", "CHAPTARR_API_KEY": "k", "PLEX_URL": "http://plex:32400",
            "JELLYFIN_URL": "http://jelly", "JELLYFIN_API_KEY": "jf-key", "INDEXER_URL": "http://ix1", "INDEXER_API_KEY": "eins", "LLM_API_KEY": "k",
            "UPDATE_REPO": "", "MONITOR_MINUTES": "0"}


async def play(world):
    """The household lives: downloads move on."""
    pct = 0
    while True:
        await asyncio.sleep(4)
        if world.slots:
            pct = pct + 6 if pct < 100 else 0
            world.step(min(pct, 100))


def furnish(h, db, world):
    """Users, wishes and one running download."""
    admin = h.cfg.admin_id
    h.users.touch_name(admin, "Martin")
    for uid, name in ((2, "Lena"), (3, "Oma")):
        h.users.set_role(uid, "user", name)
    h.users.users[2].quality = 1080
    h.users.set_limit(2, "filme_woche", 3)
    h.users.set_limit(2, "staffeln_monat", 4)
    for uid, login in ((admin, "martin"), (2, "lena")):
        h.accounts.set_login(uid, login, "sehr-geheim")
    for uid, tok in ((admin, "tok-admin"), (2, "tok-lena")):
        h.plex_store.save(Account(uid, tok, f"plex{uid}", "http://plex:32400", tok, "maschine", "Regal", utcnow().isoformat()))
    for title, uid, tries, minutes in (("Das letzte Stellwerk", 2, 3, 95), ("Rote Erde", admin, 8, 1500)):
        t = h.store.track("radarr", world.ids[title], title, uid)
        t.tries, t.next_try = tries, (utcnow() + timedelta(minutes=minutes)).isoformat()
        db.event(t.key, "3 Versionen gefunden, keine passt: nur Englisch")
    world.twice(16, {"res": 2160, "langs": ["German"], "gb": 41, "min": 118, "rate": 48000, "codec": "hevc", "file": "/data/4k/Sand im Getriebe (2018)/Sand.im.Getriebe.2018.German.2160p.UHD.BluRay.mkv"},
                {"res": 1080, "langs": ["German", "English"], "gb": 9.4, "min": 118, "rate": 11000, "file": "/data/movies/Sand im Getriebe (2018)/Sand.im.Getriebe.2018.German.DL.1080p.BluRay.mkv"},
                {"res": 720, "langs": ["German"], "gb": 3.8, "min": 118, "rate": 4300, "file": "/data/movies/Sand im Getriebe (2018)/Sand.im.Getriebe.2018.German.720p.WEB.mkv"}, arr=1)
    world.twice(11, {"res": 2160, "langs": ["English"], "gb": 52, "min": 131, "rate": 55000, "codec": "hevc", "file": "/data/movies/Salz und Eisen (2025)/Salz.und.Eisen.2025.2160p.WEB.mkv"},
                {"res": 1080, "langs": ["German", "English"], "gb": 8, "min": 131, "rate": 8400, "file": "/data/movies/Salz und Eisen (2025)/Salz.und.Eisen.2025.German.DL.1080p.WEB.mkv"}, arr=1)
    world.twice(13, {"res": 1080, "langs": ["German"], "gb": 14.2, "min": 124, "rate": 15000, "file": "/data/movies/Nachtfähre (2021)/Nachtfaehre.2021.German.1080p.BluRay.mkv"},
                {"res": 1080, "langs": ["German", "English"], "gb": 12, "min": 147, "rate": 11600, "file": "/data/movies/Nachtfähre (2021)/Nachtfaehre.2021.Extended.German.DL.1080p.BluRay.mkv"}, arr=0)
    world.twice(14, {"res": 1080, "langs": ["German", "English"], "gb": 28.6, "min": 117, "rate": 34800, "file": "/data/movies/Kupferberg (2022)/Kupferberg.2022.BluRay.1080p.AVC.DL.Remux.mkv"},
                {"res": 1080, "langs": ["German", "English"], "gb": 4.1, "min": 117, "rate": 4700, "codec": "hevc", "file": "/data/movies/Kupferberg (2022)/Kupferberg.2022.German.DL.1080p.BluRay.x265.mkv"},
                {"res": 1080, "langs": ["German", "English"], "gb": 1.5, "min": 117, "rate": 1800, "codec": "none", "file": "/data/movies/Kupferberg (2022)/Kupferberg.2022.German.DL.1080p.BDRip.h266.mkv"}, arr=0)
    world.warnings["radarr"] = [{"source": "IndexerStatusCheck", "type": "warning", "message": "Indexers unavailable due to failures: Schatzkarte", "wikiUrl": "https://wiki.servarr.com/radarr/system#indexers-are-unavailable-due-to-failures"}]
    world.warnings["sonarr"] = [{"source": "RemotePathMappingCheck", "type": "error", "message": "SABnzbd places downloads in /downloads but this directory does not appear to exist", "wikiUrl": ""}]
    # wishes that are done already: better than asked for, only season 1, a book
    world.on_server["movie"][21] = {"res": 2160, "langs": ["German"], "seen": {}, "added": 1, "copies": 1, "jelly": True}
    world.on_server["movie"][20] = {"res": 720, "langs": ["German"], "seen": {}, "added": 1, "copies": 1, "jelly": True}
    arktis = world.shows[world.ids["Station Arktis"]]
    arktis.update(plan={1: "xxx", 2: "---"}, seasons=[{"seasonNumber": n, "monitored": True} for n in (1, 2)])
    world._episodes(arktis, ("German",), 2.0)
    h.store.record_request(2, "series", "Station Arktis", arktis["tmdbId"], arktis["tvdbId"], [1])
    h.store.track("sonarr", arktis["id"], "Station Arktis", 2, seasons=[1])
    for i, title, have in ((502, "Hochdruck", False), (503, "Flaute", True), (504, "Morgenrot am Deich", True)):
        world.book(i, title, "Mara Beispiel", have=have)
    world.book_files = {503: [{"id": 1, "path": "/books/Mara Beispiel/Flaute/Flaute.epub", "size": 3 * 2**20},
                              {"id": 2, "path": "/books/Mara Beispiel/Flaute/Flaute (1).epub", "size": 2 * 2**20},
                              {"id": 3, "path": "/books/Mara Beispiel/Flaute/Flaute.pdf", "size": 9 * 2**20}]}
    h.tools.books.add(503, 2, "Flaute – Mara Beispiel (2020)", "")
    m = world.movies[world.ids["Nordlicht"]]
    h.store.track("radarr", m["id"], "Nordlicht", 2)
    world.start("radarr", m, "Nordlicht.2024.German.DL.1080p.WEB", size=9.2)
    world.step(42)
    db.message(admin, "Für „Rote Erde“ gibt es nur englische Versionen. Soll ich eine davon laden?",
               [[("Ja, laden", "n:ok"), ("Weiter warten", "n:ok")]], "plain", [])


async def go(port: int, frozen: bool, empty: bool = False) -> None:
    data = tempfile.mkdtemp(prefix="medienzentrale-")
    os.environ.update({"UPDATE_REPO": "", "MONITOR_MINUTES": "0"} if empty else SETTINGS)
    world = FakeWorld()
    world.install()
    world.auto |= {41, 42, 43, 44, 81}
    real = main.Hub
    real.__init__.__globals__["make_provider"] = lambda _c: FakeAI(lambda s, p: "{}")

    def hub(cfg, db):
        h = real(cfg, db)
        if not empty and not db.get("demo"):
            db.set("demo", 1)
            furnish(h, db, world)
        return h

    main.Hub = hub
    life = None if frozen else asyncio.create_task(play(world))
    print(f"http://localhost:{port}", flush=True)
    await main.serve(data, port)
    if life:
        life.cancel()


if __name__ == "__main__":
    logging.basicConfig(level="WARNING")
    asyncio.run(go(int(sys.argv[1]) if len(sys.argv) > 1 else 8765, "frozen" in sys.argv, "leer" in sys.argv))
