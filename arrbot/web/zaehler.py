"""The counting post ("Zählstelle", optional): Radarr, Sonarr and Chaptarr ask the indexer through this address instead of directly.

Then every program's requests are counted, and the same question asked twice within a few minutes costs only once. No login:
each program has its own key. Nothing else can be fetched here: links to NZB files are only followed if this post wrote them."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import re
import secrets
from typing import Any
from urllib.parse import urlsplit
from xml.sax.saxutils import escape, unescape

import httpx
from fastapi import APIRouter, Request
from fastapi.responses import Response

from ..core.indexers import GRAB, Indexers
from ..sources.newznab import IndexerError
from .server import Busy, Site

log = logging.getLogger(__name__)
router = APIRouter()

PROGRAMS = ("Radarr", "Sonarr", "Chaptarr")
MAX_NZB = 60 * 2**20
LINK = re.compile(rb'(<link>|<enclosure\b[^>]*?\burl=")(\s*)(https?://[^<"]+)')


def new_keys() -> dict[str, str]:
    return {p: secrets.token_urlsafe(24) for p in PROGRAMS}


def error(code: int, text: str) -> Response:
    """The way Newznab says it; Radarr and Sonarr then pause this indexer by themselves."""
    return Response(f'<?xml version="1.0" encoding="UTF-8"?>\n<error code="{code}" description="{escape(text, {chr(34): "&quot;"})}"/>',
                    media_type="application/xml")


def _sign(key: str, ix: int, url: str) -> str:
    return hmac.new(key.encode(), f"{ix}:{url}".encode(), hashlib.sha256).hexdigest()[:40]


def rewrite(content: bytes, base: str, ix: int, key: str) -> bytes:
    """Links to NZB files lead back here, so downloads are counted too."""
    def one(m: re.Match) -> bytes:
        url = unescape(m[3].decode("utf-8", "replace"), {"&quot;": '"'}).strip()
        packed = base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")
        return m[1] + m[2] + f"{base}/zaehlstelle/{ix}/nzb/{_sign(key, ix, url)}/{packed}".encode()

    head, sep, items = content.partition(b"<item")  # the channel's own link stays
    return head + sep + LINK.sub(one, items) if sep else content


def program(pool: Indexers, key: str) -> str | None:
    return next((p for p, k in pool.posts.items() if key and hmac.compare_digest(k.encode(), key.encode())), None)


@router.get("/zaehlstelle/{ix}/api")
async def ask(ix: int, request: Request) -> Response:
    pool = _pool(request)
    key = request.query_params.get("apikey", "")
    who = program(pool, key)
    if who is None:
        return error(100, "Incorrect user credentials")
    i = pool.get(ix)
    if i is None or not i.enabled:
        return error(910, "API disabled")
    params: dict[str, Any] = {k: v for k, v in request.query_params.items() if k != "apikey"}
    try:
        content = await pool.fetch(i, params, who)
    except IndexerError as e:
        return error(500, "Request limit reached") if e.limit else error(900, str(e))
    return Response(rewrite(content, str(request.base_url).rstrip("/"), ix, key), media_type="application/rss+xml")


@router.get("/zaehlstelle/{ix}/nzb/{sign}/{packed}")
async def nzb(ix: int, sign: str, packed: str, request: Request) -> Response:
    pool = _pool(request)
    try:
        url = base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)).decode()
    except ValueError:
        return error(300, "No such item")
    who = next((p for p, k in pool.posts.items() if hmac.compare_digest(_sign(k, ix, url), sign)), None)
    if who is None or urlsplit(url).scheme not in ("http", "https"):
        return error(100, "Incorrect user credentials")
    pool.record(ix, who, GRAB)
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as http, http.stream("GET", url) as r:
            if r.status_code >= 400:
                return Response(status_code=r.status_code)
            body = b""
            async for part in r.aiter_bytes():
                body += part
                if len(body) > MAX_NZB:
                    return Response(status_code=502)
            keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-disposition",) or k.lower().startswith("x-dnzb")}
            return Response(body, media_type=r.headers.get("content-type", "application/x-nzb"), headers=keep)
    except httpx.HTTPError as e:
        log.info("NZB für %s: %s", who, type(e).__name__)  # no URL: it has the key
        return Response(status_code=502)


def _pool(request: Request) -> Indexers:
    site: Site = request.app.state.site
    if site.hub is None:
        raise Busy
    return site.hub.indexer
