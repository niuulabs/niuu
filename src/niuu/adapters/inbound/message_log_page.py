"""The message log as one plain page for the owner's own devices (P-35).

The connection says who asks; a header can only refuse. No login is taken. The search is a
form that is posted, so its words are in no address, no history and no trace of a request.
"""

from __future__ import annotations

import logging
import re
from datetime import date, datetime, time, timedelta
from html import escape
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import HTMLResponse
from starlette.types import ASGIApp

from niuu.domain.message_log import KeptEntry, LogPage, LogQuery
from niuu.domain.services.message_log import MessageLog
from niuu.ports.message_log import MessageLogReader, OwnerDevices

logger = logging.getLogger(__name__)

PATH = "/api/v1/forge/message-log"
#: Any of these: the caller has a login of its own, or somebody else speaks for the device.
_REFUSED_HEADERS = re.compile(
    r"authorization|proxy-authorization|forwarded|via|x-real-ip"
    r"|(?:x-forwarded|x-original|x-auth|x-forge|x-niuu|tailscale|cf)-.+"
)
#: A name or an address, an IPv6 one in brackets, and a port.
_HOST = re.compile(r"(?P<name>[a-z0-9.-]+|\[[0-9a-f:]+\])(?::\d{1,5})?")
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    ),
    "Cross-Origin-Resource-Policy": "same-origin",
    # Not "no-referrer": a posted form would then hide its origin, which is checked.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}
#: The form's five fields, typed by hand.
_MAX_FORM_BYTES = 16 * 1024

_NEVER_IN_IT = (
    "what an app or a running voice call writes straight into a session; messages from chat "
    "apps; Claude's own messages between sessions; what other machines send each other without "
    "this one; times with the log switched off or an older release; and, after a restore from "
    "a backup, up to a day"
)
_YOU = {
    "user": "you, as stated",
    "voice_call": "you, as stated, by voice",
}
_KINDS = {
    "automation": "a program",
    "unknown": "somebody who gave no name",
}
_PROOFS = {
    "credential": "known by its login",
    "relay": "vouched for by its own machine",
    "named": "by its own word",
    "inferred": "guessed from the request number",
    "answer": "an answer on a card",
}


_MINUTE = "%a %d %b %Y, %H:%M"


class MessageLogPage:
    def __init__(
        self,
        reader: MessageLogReader,
        devices: OwnerDevices,
        *,
        log: MessageLog | None,
        host_name: str,
        time_zone: ZoneInfo,
    ) -> None:
        self._reader = reader
        self._devices = devices
        self._log = log
        host = host_name.lower()
        self._names = {host, host.split(".")[0]}
        self._time_zone = time_zone

    async def allows(self, request: Request) -> bool:
        """A listed device, on a connection of its own, asking for this page and no other."""
        if request.client is None or any(map(_REFUSED_HEADERS.fullmatch, request.headers)):
            return False
        hosts = request.headers.getlist("host")
        if len(hosts) != 1 or not self._is_own_name(hosts[0], request):
            return False
        own_origin = f"http://{hosts[0].lower()}"
        if [origin.lower() for origin in request.headers.getlist("origin")] not in (
            [],
            [own_origin],
        ):
            return False
        return await self._devices.include(request.client.host, request.client.port)

    def _is_own_name(self, host: str, request: Request) -> bool:
        """Another name that leads here would make this page part of another site."""
        found = _HOST.fullmatch(host.lower())
        own = (request.scope.get("server") or ("",))[0]
        return found is not None and found["name"].strip("[]") in self._names | {own}

    async def answer(self, form: dict[str, str]) -> HTMLResponse:
        try:
            query = self._query(form)
        except ValueError:
            page, note = None, "That isn't a day. Nothing was searched."
        else:
            page, note = await self._reader.read(query), ""
        return HTMLResponse(self._html(form, page, note), headers=_HEADERS)

    def _query(self, form: dict[str, str]) -> LogQuery:
        after = form.get("after_at"), form.get("after_id")
        until = self._midnight(form.get("until") or form.get("since"), days=1)
        return LogQuery(
            sender=form.get("sender", ""),
            recipient=form.get("recipient", ""),
            words=tuple(form.get("words", "").split()),
            since=self._midnight(form.get("since")),
            until=until,
            after=(datetime.fromisoformat(after[0]), after[1]) if all(after) else None,
        )

    def _midnight(self, day: str | None, *, days: int = 0) -> datetime | None:
        if not day:
            return None
        return datetime.combine(
            date.fromisoformat(day) + timedelta(days=days), time(), self._time_zone
        )

    def _when(self, moment: datetime | None, form: str = "%a %d %b %Y, %H:%M:%S") -> str:
        return moment.astimezone(self._time_zone).strftime(form) if moment else "never"

    def _html(self, form: dict[str, str], page: LogPage | None, note: str) -> str:
        parts = [_HEAD, self._state(page), _search_form(form)]
        if note:
            parts.append(f"<p class=note>{escape(note)}</p>")
        if page is not None:
            parts += [self._entry(kept) for kept in page.entries]
            parts.append(self._end(form, page))
        return "\n".join(parts)

    def _state(self, page: LogPage | None) -> str:
        said = ["Complete except for reported gaps."]
        if self._log is None:
            said.append("The log is switched off: nothing new is added.")
        else:
            health = self._log.health()
            last = health["last_gap_at"]
            at = f", last at {self._when(datetime.fromisoformat(last))}" if last else ""
            said.append(
                f"Since Forge's last start: {health['gaps']} messages without an entry, "
                f"{health['outcomes_missed']} without their outcome{at}."
            )
        if page is not None:
            said.append(f"The oldest entry: {self._when(page.first_at)}.")
        return (
            f"<p>{escape(' '.join(said))}</p>"
            f"<details><summary>What is never in it</summary>{escape(_NEVER_IN_IT)}.</details>"
        )

    def _entry(self, kept: KeptEntry) -> str:
        entry, outcome = kept.entry, kept.outcome
        kind = entry.sender.get("sub_kind") or entry.sender["kind"]
        name = entry.sender.get("name")
        who = name or _KINDS.get(kind) or entry.sender.get("id") or kind
        if kind in _YOU:
            who = _YOU[kind] + (f", named {name}" if name else "")
        machine = f" on {entry.sender['host']}" if entry.sender.get("host") else ""
        if entry.sender_session_id is None and entry.sender.get("id"):
            machine += f" ({entry.sender['id']})"
        to = entry.session_name or str(entry.session_id)
        there = f" on {entry.session_host}" if entry.session_host else ""
        became = outcome.outcome + (f": {outcome.reason}" if outcome.reason else "")
        if kept.outcome_at is not None:
            became += f", {self._when(kept.outcome_at, '%H:%M:%S')}"
        if kept.later is not None:
            became += f"; later {kept.later}"
        text = (
            f"<pre>{escape(entry.body)}</pre>"
            if entry.body is not None
            else "<p class=none>The text isn't kept here.</p>"
        )
        return (
            f"<article><h2>{escape(who + machine)} → {escape(to + there)}</h2>"
            f"<p>{escape(self._when(kept.sent_at))} · <b>{escape(became)}</b> · "
            f"{escape(_PROOFS.get(entry.sender_proof, entry.sender_proof))}</p>{text}"
            f"<p class=none>{escape(kept.id)} · {escape(entry.request_id or '')}</p></article>"
        )

    def _end(self, form: dict[str, str], page: LogPage) -> str:
        if page.searched_back_to is not None:
            start = form.get("after_at")
            begin = self._when(datetime.fromisoformat(start), _MINUTE) if start else "the newest"
            back = self._when(page.searched_back_to, _MINUTE)
            return (
                f"<p class=note>Not finished: narrow it down. Searched only from {escape(begin)} "
                f"back to {escape(back)}; nothing older was looked at.</p>"
            )
        if page.more:
            last = page.entries[-1]
            place = {"after_at": last.sent_at.isoformat(), "after_id": last.id}
            fields = "".join(_hidden(name, value) for name, value in (form | place).items())
            return f"<form method=post>{fields}<p>There are more.</p><button>Older</button></form>"
        return f"<p>{'That is all.' if page.entries else 'Nothing found.'}</p>"


def _hidden(name: str, value: str) -> str:
    return f'<input type=hidden name="{escape(name)}" value="{escape(value)}">'


def _search_form(form: dict[str, str]) -> str:
    def _field(name: str, label: str, kind: str = "text") -> str:
        value = escape(form.get(name, ""))
        return f'<label>{label}<input type={kind} name={name} value="{value}"></label>'

    return (
        "<form method=post>"
        + _field("sender", "From")
        + _field("recipient", "To")
        + _field("since", "Day, or from", "date")
        + _field("until", "to", "date")
        + _field("words", "Words in the text")
        + "<button>Search</button></form><p class=none>From: a part of the name, a session id, or "
        "user, voice_call, automation, unknown. All that is filled in has to fit.</p>"
    )


_HEAD = """<!doctype html><html lang=en><meta charset=utf-8>
<meta name=viewport content="width=device-width,initial-scale=1"><title>Message log</title><style>
:root{color-scheme:light dark;font:16px/1.45 system-ui,sans-serif}
body{max-width:46rem;margin:0 auto;padding:1rem}
form{display:grid;grid-template-columns:repeat(auto-fit,minmax(9rem,1fr));gap:.6rem;margin:1rem 0}
label{font-size:.85rem}input{width:100%;box-sizing:border-box;font:inherit;padding:.4rem}
button{font:inherit;padding:.6rem;align-self:end}
article{border-top:1px solid #8886;padding:.6rem 0}
h1{font-size:1.3rem}h2{font-size:1rem;margin:.2rem 0;overflow-wrap:anywhere}p{margin:.3rem 0}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;margin:.5rem 0}
.none{opacity:.65;font-size:.85rem;overflow-wrap:anywhere}.note{border-left:4px solid;padding:.5rem}
</style><h1>Message log</h1>"""


def create_message_log_page_router(embedded_forge_app: ASGIApp | None) -> APIRouter:
    """At the host's front door, because only there the device's own connection is seen."""
    router = APIRouter()

    async def _page(request: Request) -> MessageLogPage:
        state: Any = getattr(embedded_forge_app, "state", None)
        page: MessageLogPage | None = getattr(state, "message_log_page", None)
        # The same answer in both cases: who may not read it learns nothing.
        if page is None or not await page.allows(request):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
        return page

    @router.get(PATH, include_in_schema=False)
    async def show(request: Request) -> HTMLResponse:
        return await (await _page(request)).answer({})

    @router.post(PATH, include_in_schema=False)
    async def search(request: Request) -> HTMLResponse:
        page = await _page(request)
        sent = b""
        async for part in request.stream():
            sent += part
            if len(sent) > _MAX_FORM_BYTES:
                raise HTTPException(
                    status.HTTP_413_CONTENT_TOO_LARGE, f"More than {_MAX_FORM_BYTES} bytes"
                )
        fields = parse_qs(sent.decode("utf-8", "replace"))
        return await page.answer({name: values[0].strip() for name, values in fields.items()})

    return router
