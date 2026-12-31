"""Addresses of the other programs, as the browser of the user reaches them.

The settings hold the address inside the Docker network ("http://radarr:7878"). A browser does not know that name, so the
name of the machine this page runs on is used with the same port. What the admin entered under LINKS always wins."""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from .server import Ctx

NAMES = {"radarr": "Radarr", "sonarr": "Sonarr", "chaptarr": "Chaptarr", "sab": "SABnzbd", "jellyfin": "Jellyfin"}
INSIDE = ("localhost", "127.0.0.1", "host.docker.internal")


def own(raw: str | None) -> dict[str, str]:
    """"radarr=https://radarr.example;sab=http://…" """
    out = {}
    for part in (raw or "").replace("\n", ";").split(";"):
        name, _, url = part.partition("=")
        name = {"sabnzbd": "sab"}.get(name.strip().lower(), name.strip().lower())
        if name in NAMES and url.strip().startswith(("http://", "https://")):
            out[name] = url.strip().rstrip("/")
    return out


def base(c: Ctx, app: str) -> str:
    """Empty when it is not set up."""
    cfg = c.hub.cfg
    if url := own(cfg.links).get(app):
        return url
    svc = getattr(cfg, app, None)
    url = {"sab": cfg.sabnzbd_url, "jellyfin": cfg.jellyfin_url}.get(app) or getattr(svc, "url", None) or ""
    u = urlsplit(url)
    if not u.hostname or u.scheme not in ("http", "https"):
        return ""
    if u.hostname in INSIDE or "." not in u.hostname and ":" not in u.hostname:
        here = c.request.url.hostname or u.hostname
        here = f"[{here}]" if ":" in here else here
        url = f"{u.scheme}://{here}{f':{u.port}' if u.port else ''}{u.path}"
    return url.rstrip("/")


def resolve(c: Ctx, link: str) -> str:
    """"app:radarr/settings" -> address, "" if it is not known. Everything else stays."""
    if not link.startswith("app:"):
        return link
    app, slash, path = link[4:].partition("/")
    b = base(c, app)
    return b + slash + path if b else ""


def of_title(c: Ctx, kind: str, item: dict) -> list[tuple[str, str]]:
    """Where else this title can be seen. The programs behind it only for admins."""
    out: list[tuple[str, str]] = []
    server = {"Plex": "plex", "Jellyfin": "jellyfin"}
    there = item.get("hasFile") if kind == "movie" else (item.get("statistics") or {}).get("episodeFileCount")
    if there:
        out += [(f"In {n} öffnen", f"/titel/{kind}/{item['id']}/in/{server[n]}") for n in c.hub.servers.names]
    if c.admin and (b := base(c, "radarr" if kind == "movie" else "sonarr")):
        slug = item.get("titleSlug") or item.get("tmdbId")
        if slug:
            out.append(("Radarr" if kind == "movie" else "Sonarr", f"{b}/{'movie' if kind == 'movie' else 'series'}/{slug}"))
    if item.get("tmdbId"):
        out.append(("TMDB", f"https://www.themoviedb.org/{'movie' if kind == 'movie' else 'tv'}/{item['tmdbId']}?language=de-DE"))
    elif kind == "series" and item.get("tvdbId"):
        out.append(("TheTVDB", f"https://www.thetvdb.com/dereferrer/series/{item['tvdbId']}"))
    if str(item.get("imdbId") or "").startswith("tt"):
        out.append(("IMDb", f"https://www.imdb.com/title/{item['imdbId']}/"))
    return out


async def on_server(c: Ctx, kind: str, item: dict, server: str) -> str:
    """The page of this title in Plex or Jellyfin, "" if it is not there (yet)."""
    s = c.hub.servers
    acc: Any = None
    if server == "plex":
        acc = s.store.get(c.uid) or s.plex_owner()
    elif s.jelly is not None:
        acc = s.jelly_of(c.uid)
    if server == "jellyfin" and s.jelly is not None:
        items = await s.jelly.library(acc.ident if acc else await s.jelly.admin())
    elif acc is not None:
        items = await s.library(acc)
    else:
        return ""
    ext = "tmdb" if kind == "movie" else "tvdb"
    hit = next((i for i in items if i.kind == kind and getattr(i, ext) and getattr(i, ext) == item.get(f"{ext}Id")), None)
    if hit is None:
        return ""
    if server == "plex":
        return c.hub.plex_client.web_link(acc, hit.rating_key)
    b = base(c, "jellyfin")
    return f"{b}/web/#/details?id={hit.rating_key}" if b else ""
