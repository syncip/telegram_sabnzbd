"""The web page as a front end of the hub: messages land in its message centre, their buttons do the same as in Telegram."""

from __future__ import annotations

import html
import logging
import re
from typing import Any

from ..ai.llm import ToolCall
from ..ai.tooltypes import Flow, Offer, View
from ..bot import fmt
from ..core.hub import Hub, Rows
from ..core.users import BLOCKED, USER
from ..sources.arr import ArrError

log = logging.getLogger(__name__)

PICTURES = re.compile("[\U0001F000-\U0001FAFF\u2190-\u21FF\u2300-\u23FF\u2460-\u24FF\u2600-\u27BF\u2B00-\u2BFF\uFE0F\u200D]+ ?")
TAGS = re.compile(r"</?(b|i|code|pre|u|s)>")


def plain(text: str) -> str:
    """The page has its own signs for good and bad: no pictures in the text."""
    return "\n".join(x.rstrip() for x in PICTURES.sub("", text or "").split("\n")).strip()


def to_html(text: str, style: str) -> str:
    """Escaped text with a few allowed tags. plain: nothing; md: the AI's light Markdown; html: our own markup, but it is
    filtered all the same."""
    text = plain(text)
    if style == "plain":
        return html.escape(text).replace("\n", "<br>")
    raw = fmt.to_html(text) if style == "md" else text
    out, last = [], 0
    for m in TAGS.finditer(raw):
        out += [html.escape(html.unescape(raw[last:m.start()])), m[0]]
        last = m.end()
    out.append(html.escape(html.unescape(raw[last:])))
    return "".join(out).replace("\n", "<br>")


# what Telegram draws as a message is a page of its own here
PAGES = {"downloads": ("Downloads", "/downloads"), "calendar": ("Kalender", "/kalender"), "users": ("Nutzer", "/nutzer"), "usercard": ("Nutzer", "/nutzer"),
         "cleanup": ("Aufräumen", "/aufraeumen"), "media": ("Aufräumen", "/aufraeumen"), "notify": ("Mein Konto", "/ich"), "plex_link": ("Mein Konto", "/ich"),
         "stats": ("Verbrauch", "/zustand/verbrauch"), "check": ("Zustand", "/zustand"), "admin": ("Zustand", "/zustand"), "disk": ("Zustand", "/zustand"),
         "activity": ("Aktivität", "/zustand/aktivitaet"), "approvals": ("Freigaben", "/zustand/regeln"), "profile": ("Was zu mir passt", "/ich/vorlieben")}


class WebFront:
    name = "web"

    def __init__(self, hub: Hub, accounts: Any):
        self.hub, self.accounts = hub, accounts

    def reaches(self, uid: int) -> bool:
        return self.accounts.login_of(uid) is not None

    async def send(self, uid: int, text: str, rows: Rows | None, style: str) -> None:
        self.hub.db.message(uid, text, rows, style)

    async def started(self, t: Any, uid: int, text: str) -> None:
        """Nothing: the page shows what is loading."""

    async def files(self, uid: int, files: list[tuple[str, str]]) -> None:
        names = ", ".join(n for _, n in files)
        self.hub.db.message(uid, f"Zum Herunterladen: {names}", None, "plain", [list(f) for f in files])

    async def outbox(self, uid: int, items: list[Any]) -> None:
        for x in items:
            if isinstance(x, Flow) and x.step is not None:
                self.hub.db.message(uid, x.step.text, flow_rows(x) or None, "plain")
            elif isinstance(x, Offer):
                rows = [[(c.label, f"o:{x.id}:{i}")] for i, c in enumerate(x.cands)]
                if x.suggest:
                    rows.append([("Nichts davon", f"o:{x.id}:none")])
                self.hub.db.message(uid, x.text, rows, "plain")
            elif isinstance(x, View) and x.kind == "file":
                await self.files(uid, x.arg)
            elif isinstance(x, View) and x.kind == "html":
                self.hub.db.message(uid, x.arg, None, "html")
            elif isinstance(x, View) and x.kind == "plex" and (x.arg or {}).get("html"):
                self.hub.db.message(uid, x.arg["html"], None, "html")
            elif isinstance(x, View) and x.kind == "plex" and (x.arg or {}).get("text"):
                self.hub.db.message(uid, x.arg["text"], None, "plain")
            elif isinstance(x, View) and x.kind in PAGES:
                self.hub.db.message(uid, f"Das findest du auf der Seite „{PAGES[x.kind][0]}“.", None, "plain")


def flow_rows(flow: Flow) -> Rows:
    if flow.step is None or flow.step.done:
        return []
    return [[(label, f"f:{flow.id}:{value}")] for label, value in flow.step.buttons]


async def press(hub: Hub, uid: int, data: str) -> tuple[str, Rows]:
    """A button of a message. Returns the text that replaces the buttons, and the next buttons if there is another question.
    Rights are checked here again: the message may be old."""
    tools, users, admin = hub.tools, hub.users, hub.users.is_admin(uid)
    kind, _, rest = data.partition(":")
    parts = rest.split(":")
    if kind == "f":
        fid, _, value = rest.partition(":")
        if not tools.owner_ok("flow", fid, uid, uid):
            return "Das darfst du nicht.", []
        flow = await tools.choose(fid, value)
        if flow is None or flow.step is None:
            return "Diese Auswahl ist abgelaufen.", []
        await hub.deliver(uid)
        return flow.step.text, flow_rows(flow)
    if kind == "o":
        oid, idx = parts[0], parts[1]
        if not tools.owner_ok("offer", oid, uid, uid):
            return "Das darfst du nicht.", []
        if idx == "none":
            return tools.reject_offer(oid, uid) or "Diese Auswahl ist abgelaufen.", []
        if not idx.isdigit():
            return "", []
        res = await tools.choose_offer(oid, int(idx))
        if res is None:
            return "Diese Auswahl ist abgelaufen.", []
        nxt = res[1]
        return (nxt.step.text, flow_rows(nxt)) if isinstance(nxt, Flow) else (nxt.text, [])
    if kind == "n":
        if parts[0] == "ok" or len(parts) != 3:
            return "", []
        if parts[0] == "lg":
            return await hub.pick_language(uid, parts[1], int(parts[2])), []
        what, arr_id = "movie" if parts[1] == "radarr" else "series", int(parts[2])
        if parts[0] == "rm":
            flow = await tools.start_remove(uid, what, arr_id)
            return flow.step.text, flow_rows(flow)
        if parts[0].startswith("p") and parts[0][1:].isdigit():
            return await tools.pause(uid, what, arr_id, int(parts[0][1:])), []
        if parts[0] == "w":
            item = await tools._svc(what).get(arr_id)
            res = await tools.run(ToolCall("w", "notify_german", {
                "kind": what, "id": item.get("tmdbId") if what == "movie" else item.get("tvdbId")}), uid)
            await hub.deliver(uid)
            return res.final or res.content, []
        return "", []
    if kind == "rt":
        if parts[0] == "off":
            hub.plex_store.set_meta(f"rate_off:{uid}", "1")
            return "Danach frage ich nicht mehr.", []
        return tools.rate(parts[0], int(parts[1]), uid) or "Danke.", []
    if data == "x:noff":
        hub.plex_store.set_meta(f"new_off:{uid}", "1")
        return "Neues in Plex melde ich dir nicht mehr.", []
    if not admin:
        return "Das darf nur der Admin.", []
    if kind == "r":
        _, text = await tools.decide(parts[1], parts[0] == "ok")
        return text, []
    if kind == "u":
        target = int(parts[1])
        if parts[0] == "rm":
            users.remove(target)
            return "Entfernt.", []
        users.set_role(target, USER if parts[0] == "ok" else BLOCKED)
        if parts[0] == "ok":
            await hub.notify_user(target, "Dein Zugang ist freigegeben.")
        return f"{users.name(target)} ist " + ("freigegeben." if parts[0] == "ok" else "gesperrt."), []
    if kind == "m" and parts[0] == "gf":  # after listening: look for a German version
        res = await tools.run(ToolCall("g", "german_fix", {"tmdb_id" if parts[1] == "m" else "tvdb_id": int(parts[2])}), uid)
        await hub.deliver(uid)
        return res.final or (res.content if res.is_error else "Geprüft. Die Auswahl steht oben."), []
    if kind == "h":
        if parts[0] == "mute":
            hub.arr_watch.mute(parts[1], parts[2])
            return "Das melde ich nicht mehr.", []
        from ..core import arrhealth

        svc = hub.arr_services.get(parts[1])
        return (await arrhealth.add_subcategories(svc, int(parts[2])) if svc else ""), []
    if kind == "c":
        if not admin:
            return "Nur für Admins.", []
        if parts[0] == "all":
            return await hub.cleanup_apply(int(parts[1])), []
        if parts[0] == "keep":
            hub.rules.keep(parts[1], int(parts[2]), await hub.title_of(parts[1], int(parts[2])))
            return "Bleibt für immer.", []
        return "Das geht jetzt unter „Aufräumen“.", []
    return "", []


async def press_safe(hub: Hub, uid: int, data: str) -> tuple[str, Rows]:
    try:
        text, rows = await press(hub, uid, data)
    except (ArrError, ValueError) as e:
        text, rows = str(e), []
    except (IndexError, KeyError) as e:
        log.warning("Knopf %s: %r", data, e)
        text, rows = "Diese Auswahl ist abgelaufen.", []
    return text, rows


