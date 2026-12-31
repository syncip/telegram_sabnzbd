"""Jellyfin: what is on the server (languages, resolution, versions) and what each user has watched. Needs an API key."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import httpx

from .plex import Item, PlexError

PAGE = 1000
CLIENT = 'MediaBrowser Client="Medienzentrale", Device="Server", DeviceId="medienzentrale", Version="1.0"'


class JellyfinError(PlexError):
    """Handled wherever a Plex error is."""


def height(stream: dict) -> int:
    """The usual name of a resolution; wide pictures are lower than their name says (1920x800 is 1080p)."""
    w, h = int(stream.get("Width") or 0), int(stream.get("Height") or 0)
    for res, wide, high in ((2160, 3200, 1700), (1080, 1800, 960), (720, 1200, 660)):
        if w >= wide or h >= high:
            return res
    return 480 if w or h else 0


def _unix(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(datetime.fromisoformat(raw[:19] + "+00:00").timestamp())  # Jellyfin sends 7 digits after the point
    except ValueError:
        return None


def _int(raw: Any) -> int | None:
    return int(raw) if str(raw or "").isdigit() else None


class Jellyfin:
    def __init__(self, url: str, api_key: str, transport: httpx.AsyncBaseTransport | None = None):
        self.url, self._key = url.rstrip("/"), api_key
        self._http = httpx.AsyncClient(base_url=self.url, timeout=httpx.Timeout(60.0, connect=10.0), transport=transport)

    async def close(self) -> None:
        await self._http.aclose()

    async def _req(self, method: str, path: str, key: bool = True, **kw: Any) -> Any:
        head = {"Authorization": CLIENT + (f', Token="{self._key}"' if key else "")}
        try:
            r = await self._http.request(method, path, headers=head, **kw)
        except httpx.HTTPError as e:
            raise JellyfinError(f"Jellyfin nicht erreichbar: {type(e).__name__}") from e
        if r.status_code in (401, 403):
            raise JellyfinError("Jellyfin lehnt den Zugang ab. Stimmt der API-Schlüssel?" if key else "Name oder Kennwort stimmt nicht.")
        if r.status_code >= 400:
            raise JellyfinError(f"Jellyfin antwortet mit HTTP {r.status_code}")
        try:
            return r.json() if r.content else {}
        except ValueError as e:
            raise JellyfinError("Unter dieser Adresse antwortet kein Jellyfin.") from e

    async def login(self, name: str, password: str) -> tuple[str, str]:
        """(user id, name). The password is only passed on, never kept."""
        u = (await self._req("POST", "/Users/AuthenticateByName", key=False, json={"Username": name, "Pw": password})).get("User") or {}
        if not u.get("Id"):
            raise JellyfinError("Jellyfin hat die Anmeldung nicht bestätigt.")
        return str(u["Id"]), str(u.get("Name") or name)

    async def admin(self) -> str:
        """A user who sees every library."""
        users = await self._req("GET", "/Users") or []
        best = next((u for u in users if (u.get("Policy") or {}).get("IsAdministrator")), users[0] if users else None)
        if best is None:
            raise JellyfinError("Jellyfin hat noch keine Nutzer.")
        return str(best["Id"])

    async def items(self, user: str, types: str, **params: Any) -> list[dict]:
        out: list[dict] = []
        while True:
            data = await self._req("GET", "/Items", params={"userId": user, "recursive": "true", "includeItemTypes": types, "startIndex": len(out),
                                                             "limit": PAGE, "enableImages": "false", **params}) or {}
            got = data.get("Items") or []
            out += got
            if not got or len(out) >= int(data.get("TotalRecordCount") or 0):
                return out

    async def library(self, user: str) -> list[Item]:
        """All movies and shows with this user's watched state, in the shape Plex has them."""
        seen: dict[str, int] = {}  # a show has no date of its own: the last episode counts
        for e in await self.items(user, "Episode", filters="IsPlayed"):
            at = _unix((e.get("UserData") or {}).get("LastPlayedDate"))
            if at and e.get("SeriesId"):
                seen[e["SeriesId"]] = max(at, seen.get(e["SeriesId"], 0))
        out = []
        for x in await self.items(user, "Movie,Series", fields="ProviderIds,Genres,RecursiveItemCount"):
            d, ids = x.get("UserData") or {}, {k.lower(): v for k, v in (x.get("ProviderIds") or {}).items()}
            movie = x.get("Type") == "Movie"
            n = int(x.get("RecursiveItemCount") or 0)
            viewed = 0 if movie else max(0, n - int(d.get("UnplayedItemCount") or 0)) if n else 0
            played = bool(d.get("Played"))
            out.append(Item("movie" if movie else "series", x.get("Name") or "?", x.get("ProductionYear"), str(x.get("Id")), _int(ids.get("tmdb")),
                            _int(ids.get("tvdb")), list(x.get("Genres") or []), played if movie else viewed > 0, n, viewed,
                            movie and not played and bool(d.get("PlaybackPositionTicks")),
                            _unix(d.get("LastPlayedDate")) or seen.get(x.get("Id") or "")))
        return out

    async def refresh(self) -> None:
        await self._req("POST", "/Library/Refresh")

    async def updated(self, folders: list[str]) -> None:
        """Say that something changed in these folders (what Radarr/Sonarr do as well). Works without real-time monitoring; Jellyfin
        starts reading after about a minute, and only there."""
        await self._req("POST", "/Library/Media/Updated", json={"Updates": [{"Path": f, "UpdateType": "Created"} for f in folders]})

    async def roots(self, kind: str) -> list[str]:
        """Folders of the libraries of a kind (movies | tvshows); mixed ones count for both."""
        out = []
        for v in await self._req("GET", "/Library/VirtualFolders") or []:
            if (v.get("CollectionType") or "mixed") in (kind, "mixed"):
                out += [str(x) for x in v.get("Locations") or [] if x]
        return out

    async def episodes(self, user: str, show: str) -> list[dict]:
        return (await self._req("GET", f"/Shows/{show}/Episodes", params={"userId": user, "fields": "MediaSources,Path"}) or {}).get("Items") or []

    async def delete(self, item_id: str) -> None:
        try:
            await self._req("DELETE", f"/Items/{item_id}")
        except JellyfinError as e:
            raise JellyfinError(f"Jellyfin hat nicht gelöscht: {e}") from e
