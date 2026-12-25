"""The StandBy slide show (LEX-3037 S2 / LEX-3052): what the phone's full-screen Live
Activity shows, one session message at a time.

The push gateway runs one :class:`SlideShow` per owner. A *slide* is one notification
of an allowed session, shown as the session wrote it (its own Markdown, never
transcript or tool output). The order and timing are pure and clock-driven here:

- the newest message not shown yet goes first;
- when nothing is new, the show cycles the last ``cycle_slides`` messages;
- after a full cycle with nothing new, it holds the last slide (no more pushes);
- each slide dwells ``dwell_seconds``; a message arriving mid-dwell waits for the end.

Before anything leaves the server, :class:`StandbyPolicy` decides which sessions may
show at all, and :func:`build_slide` redacts every string it ships and trims the
Markdown at a block boundary. :func:`fit_slide` keeps the whole ``aps`` payload within
:data:`STANDBY_PAYLOAD_MAX_BYTES`.

The ``slide`` keys and limits are a wire contract with the app's Swift ``Slide``
(``ForgeNotificationsActivityContent.slide``), so they are constants here, not
configuration. Everything in this module is pure.
"""

from __future__ import annotations

import fnmatch
import re
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from volundr.domain.push import GuildNotification, clip, swift_reference_seconds

# -- Contract with the app ------------------------------------------------------

#: ``Slide.markdown``: the most UTF-8 bytes of the message's Markdown a slide carries.
SLIDE_MARKDOWN_MAX_BYTES = 1500
#: ``Slide.agentName`` / ``Slide.sessionName`` / ``Slide.Media.caption`` lengths.
SLIDE_AGENT_NAME_CHARS = 20
SLIDE_SESSION_NAME_CHARS = 32
SLIDE_CAPTION_CHARS = 60
#: The whole encoded ``aps`` payload with a slide (ActivityKit refuses over 4 KB).
STANDBY_PAYLOAD_MAX_BYTES = 3800
#: ``Slide.kind`` values the app knows; anything else is sent as ``info``.
SLIDE_KINDS: frozenset[str] = frozenset(
    {"milestone", "reply_ready", "attention", "decision", "error", "info"}
)
SLIDE_FALLBACK_KIND = "info"
#: ``Slide.Media.shape``: an image at least this wide for its height IS the slide.
MEDIA_WIDE_ASPECT = 1.3
MEDIA_WIDE = "wide"
MEDIA_TALL = "tall"
#: The file name a thumbnail is stored under in the app group, and the alert key the
#: app's notification service reads it from (``standby_thumbnail`` = ``{key, url}``).
STANDBY_THUMBNAIL_PAYLOAD_KEY = "standby_thumbnail"
STANDBY_THUMBNAIL_SUFFIX = ".png"


def thumbnail_key(notification_id: str) -> str:
    """The thumbnail's file name in the app group: the notification id plus ``.png``."""
    return notification_id + STANDBY_THUMBNAIL_SUFFIX


# -- Redaction --------------------------------------------------------------------

REDACTED = "[redacted]"
EMAIL_REDACTED = "[email]"

#: Secrets of a well-known shape (keys, bearer tokens, JWTs, provider tokens), wherever
#: they appear; assignments are :data:`_CREDENTIAL_ASSIGNMENT`. Each match is replaced
#: whole.
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9\-._~+/]+=*"),
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(
        r"\b(sk-(ant-)?[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
        r"|glpat-[A-Za-z0-9_-]{16,}|xox[abposr]-[A-Za-z0-9-]{10,}|AIza[0-9A-Za-z_-]{30,})"
    ),
)
#: A credential assignment (LEX-3052 r2): a key naming a secret, bare or quoted (JSON,
#: Python, YAML, env files, inside code blocks too), then ``=`` or ``:``, then any value,
#: however short. The key stays; the value goes. ``db_password`` and ``client_secret``
#: match (words joined by ``_``/``-``); ``max_tokens`` does not.
_CREDENTIAL_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<key>
        (?P<quote>["'`]?)
        (?<![A-Za-z0-9])(?:[A-Za-z0-9]+[_-])*
        (?:password|passwd|passphrase|pwd|secret|token|api[_-]?key|apikey
           |credentials?|private[_-]?key)
        (?:[_-][A-Za-z0-9]+)*(?![A-Za-z0-9])
        (?P=quote)
    )
    (?P<separator>[ \t]*[=:][ \t]*)
    (?P<value>"(?:[^"\\\n]|\\.)*"|'(?:[^'\\\n]|\\.)*'|[^\s"',;}\])]+)
    """
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
#: A Markdown link or image whose target is a URL: kept as its label and the host.
_MARKDOWN_URL_LINK = re.compile(r"!?\[([^\]]*)\]\((https?://[^)\s]+)[^)]*\)")
_URL = re.compile(r"\bhttps?://[^\s<>()\[\]`'\"]+")
#: Long hex runs (keys, digests); commit shas (7–12 digits) stay.
_LONG_HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")
#: Long base64/base64url runs; redacted when they mix letters and digits.
_LONG_BASE64 = re.compile(r"(?<![A-Za-z0-9+/_=-])[A-Za-z0-9+/_-]{40,}={0,2}")
#: A user's home directory: the user name is dropped, the rest of the path kept.
_HOME_PATH = re.compile(r"(?:/home|/Users)/[^/\s`'\")]+")


def _host(url: str) -> str:
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return REDACTED
    return host or REDACTED


def _redact_mixed_run(match: re.Match[str]) -> str:
    run = match.group(0)
    mixed = any(c.isdigit() for c in run) and any(c.isalpha() for c in run)
    return REDACTED if mixed else run


def redact(text: str) -> str:
    """``text`` with secrets, e-mail addresses, URL paths, long hex/base64 runs and
    home-directory user names removed. URLs keep their host."""
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(REDACTED, text)
    text = _MARKDOWN_URL_LINK.sub(
        lambda m: f"{m.group(1)} ({_host(m.group(2))})" if m.group(1) else _host(m.group(2)),
        text,
    )
    text = _URL.sub(lambda m: _host(m.group(0)), text)
    text = _CREDENTIAL_ASSIGNMENT.sub(
        lambda m: f"{m.group('key')}{m.group('separator')}{REDACTED}", text
    )
    text = _EMAIL.sub(EMAIL_REDACTED, text)
    text = _LONG_HEX.sub(REDACTED, text)
    text = _LONG_BASE64.sub(_redact_mixed_run, text)
    return _HOME_PATH.sub("~", text)


# -- Markdown blocks --------------------------------------------------------------

_FENCE = re.compile(r"^\s{0,3}(```|~~~)")


def markdown_blocks(markdown: str) -> list[str]:
    """Split Markdown into blocks at blank lines; a fenced code block stays whole."""
    blocks: list[str] = []
    current: list[str] = []
    fence: str | None = None
    for line in markdown.splitlines():
        marker = _FENCE.match(line)
        if fence is not None:
            current.append(line)
            if marker and marker.group(1) == fence:
                fence = None
            continue
        if marker:
            fence = marker.group(1)
            current.append(line)
            continue
        if not line.strip():
            if current:
                blocks.append("\n".join(current))
                current = []
            continue
        current.append(line)
    if current:
        blocks.append("\n".join(current))
    return blocks


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _cut_utf8(text: str, limit: int) -> str:
    """The longest prefix of ``text`` within ``limit`` UTF-8 bytes."""
    return text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")


def _cut_block(block: str, limit: int) -> str:
    """A single block over ``limit``: whole lines first, then whole words, then bytes.

    A cut fenced code block is closed again so the rest of the slide still renders.
    """
    fence = _FENCE.match(block)
    closing = "\n" + fence.group(1) if fence else ""
    budget = limit - _utf8_len(closing)
    lines = block.split("\n")
    kept: list[str] = []
    for line in lines:
        candidate = "\n".join([*kept, line])
        if _utf8_len(candidate) > budget:
            break
        kept.append(line)
    if kept and not (fence and len(kept) == 1):
        return "\n".join(kept) + closing
    first = _cut_utf8(lines[0], budget)
    words = first.rsplit(" ", 1)[0] if " " in first else first
    return (words or first) + closing


@dataclass(frozen=True)
class TrimmedMarkdown:
    """Markdown within a byte budget, and whether anything was cut to get there."""

    text: str
    trimmed: bool


def trim_markdown(markdown: str, limit: int) -> TrimmedMarkdown:
    """``markdown`` within ``limit`` UTF-8 bytes, cut at a block boundary.

    Whole blocks are kept while they fit; when even the first block does not, it is
    cut at a line (then a word) boundary.
    """
    text = markdown.strip()
    if _utf8_len(text) <= limit:
        return TrimmedMarkdown(text, trimmed=False)
    if limit <= 0:
        return TrimmedMarkdown("", trimmed=True)
    blocks = markdown_blocks(text)
    kept: list[str] = []
    for block in blocks:
        candidate = "\n\n".join([*kept, block])
        if _utf8_len(candidate) > limit:
            break
        kept.append(block)
    if kept:
        return TrimmedMarkdown("\n\n".join(kept), trimmed=True)
    return TrimmedMarkdown(_cut_block(blocks[0], limit), trimmed=True)


def message_markdown(title: str, body: str) -> str:
    """A notification as the slide's Markdown: its title as a section heading over its
    body. A body that already starts with the title is used as it is."""
    title, body = title.strip(), body.strip()
    if not body:
        return f"## {title}"
    first = body.split("\n", 1)[0].lstrip("#").strip()
    if first == title:
        return body
    return f"## {title}\n\n{body}"


# -- Agents -----------------------------------------------------------------------


@dataclass(frozen=True)
class AgentIdentity:
    """A registered agent (the Lexi agent registry): its id, display name and the
    session it runs as. A session of a registered agent is titled by the agent's name."""

    agent_id: str
    display_name: str
    session: str
    host: str | None = None
    role: str = ""
    aliases: tuple[str, ...] = ()

    def words(self) -> set[str]:
        """Lowercase words of its id, names and role, for the exclusion rule."""
        return _words(" ".join([self.agent_id, self.display_name, self.role, *self.aliases]))


_WORD = re.compile(r"[a-z0-9]+")


def _words(text: str) -> set[str]:
    return set(_WORD.findall(text.lower()))


# -- Privacy ----------------------------------------------------------------------


@dataclass(frozen=True)
class StandbyPolicy:
    """Which notifications may become slides (``push.gateway.live_activity.standby``).

    Nothing shows unless its session's Forge project is allow-listed. Sessions whose
    name matches an excluded pattern or carries an excluded word, and sessions of an
    excluded agent (by id, or by a word of its names or role), never show.
    """

    projects: frozenset[str]
    kinds: frozenset[str]
    sources: frozenset[str]
    exclude_words: frozenset[str]
    exclude_session_patterns: tuple[str, ...]
    exclude_agents: frozenset[str]

    def hidden_reason(
        self, notification: GuildNotification, agent: AgentIdentity | None
    ) -> str | None:
        """Why ``notification`` may not be a slide, else ``None``."""
        if not notification.session_id or not notification.session_name:
            return "not a session message"
        if notification.private:
            # LEX-3059: a private notification never shows its content on a lock screen.
            return "it is private"
        if notification.kind not in self.kinds:
            return f"kind {notification.kind!r} is not shown"
        if notification.source not in self.sources:
            return f"source {notification.source!r} is not shown"
        if notification.project_id is None or notification.project_id not in self.projects:
            return "its project is not on the StandBy allowlist"
        name = notification.session_name.lower()
        patterns = self.exclude_session_patterns
        if any(fnmatch.fnmatchcase(name, pattern.lower()) for pattern in patterns):
            return "its session name is excluded"
        if _words(name) & self.exclude_words:
            return "its session name carries an excluded word"
        if agent is None:
            return None
        return self.agent_hidden_reason(agent)

    def agent_hidden_reason(self, agent: AgentIdentity) -> str | None:
        """Why the sessions of ``agent`` may not be slides, else ``None``."""
        if agent.agent_id.lower() in self.exclude_agents:
            return f"agent {agent.agent_id!r} is excluded"
        if agent.words() & self.exclude_words:
            return f"agent {agent.agent_id!r} carries an excluded word"
        return None


# -- Slides -----------------------------------------------------------------------


@dataclass(frozen=True)
class SlideImage:
    """A message's image as a slide may show it: the node's signed link to its StandBy
    rendition (``None`` when its node serves none: the slide stays text), its aspect
    (width / height) and its caption."""

    path: str | None
    aspect: float
    caption: str | None

    @property
    def shape(self) -> str:
        return MEDIA_WIDE if self.aspect >= MEDIA_WIDE_ASPECT else MEDIA_TALL


@dataclass(frozen=True)
class SlideMessage:
    """One session message the show may put on screen."""

    notification_id: str
    owner_id: str
    session_id: str
    instance_id: str
    session_name: str
    engine: str | None
    kind: str
    at: datetime
    title: str
    body: str
    image: SlideImage | None = None
    agent: AgentIdentity | None = None
    #: The node's slug and name, to look its agent up again (LEX-3052 r2).
    nodes: tuple[str, ...] = ()


def standby_image_path(notification: GuildNotification) -> str | None:
    """The node's signed, node-routed link to ``notification``'s StandBy rendition
    (LEX-3052 r1), when it has a stored image of a known size; ``None`` while the
    image is copied, or when its node serves no signed links (the phone fetches the
    thumbnail without a credential, so an unsigned path would never load)."""
    if not notification.image_url or not notification.image_width or not notification.image_height:
        return None
    return notification.image_standby_url


def standby_link_expires(link: str) -> int | None:
    """The expiry (Unix seconds) a signed StandBy link carries, ``None`` if none."""
    values = parse_qs(urlsplit(link).query).get("expires", [""])
    return int(values[0]) if values[0].isdigit() else None


def slide_message(
    notification: GuildNotification, agent: AgentIdentity | None, *, now: datetime
) -> SlideMessage:
    """``notification`` (of an allowed session) as a show message."""
    if not notification.session_id or not notification.session_name:
        raise ValueError(f"Notification {notification.id} is not a session message")
    image: SlideImage | None = None
    if notification.image_url and notification.image_width and notification.image_height:
        image = SlideImage(
            path=standby_image_path(notification),
            aspect=notification.image_width / notification.image_height,
            caption=notification.image_alt,
        )
    return SlideMessage(
        notification_id=notification.id,
        owner_id=notification.owner_id,
        session_id=notification.session_id,
        instance_id=notification.instance_id,
        session_name=notification.session_name,
        engine=notification.engine,
        kind=notification.kind,
        at=notification.created_at or now,
        title=notification.title,
        body=notification.body,
        image=image,
        agent=agent,
        nodes=tuple(
            node for node in (notification.instance_slug, notification.instance_name) if node
        ),
    )


@dataclass(frozen=True)
class BuiltSlide:
    """A slide ready for the content-state, and what building it did."""

    slide: dict[str, Any]
    markdown_trimmed: bool
    media: bool
    #: The message has an image that this slide shows as text (not yet notified,
    #: images off or discreet are not counted: see :func:`build_slide`).
    text_fallback: bool


def build_slide(
    message: SlideMessage,
    *,
    dwell_ends: datetime,
    discreet: bool,
    images: bool,
    media_ready: bool,
) -> BuiltSlide:
    """The ``slide`` object for ``message``: every string redacted, the Markdown trimmed
    to :data:`SLIDE_MARKDOWN_MAX_BYTES` at a block boundary.

    ``media`` is set only when images are on, the slide is not discreet, the message
    has an image and ``media_ready`` (its thumbnail's notification has gone out).
    """
    agent = message.agent
    slide: dict[str, Any] = {
        "sessionID": message.session_id,
        "instanceID": message.instance_id,
        "sessionName": clip(redact(message.session_name), SLIDE_SESSION_NAME_CHARS),
        "kind": message.kind if message.kind in SLIDE_KINDS else SLIDE_FALLBACK_KIND,
        "at": swift_reference_seconds(message.at),
        "dwellEnds": swift_reference_seconds(dwell_ends),
        "discreet": discreet,
    }
    if agent is not None:
        slide["agentID"] = agent.agent_id
        slide["agentName"] = clip(redact(agent.display_name), SLIDE_AGENT_NAME_CHARS)
    if message.engine:
        slide["provider"] = redact(message.engine.lower())
    trimmed = False
    if discreet:
        slide["markdown"] = ""
    else:
        fitted = trim_markdown(
            redact(message_markdown(message.title, message.body)), SLIDE_MARKDOWN_MAX_BYTES
        )
        slide["markdown"] = fitted.text
        trimmed = fitted.trimmed
    wants_media = images and not discreet and message.image is not None
    media = wants_media and media_ready
    if media and message.image is not None:
        entry: dict[str, Any] = {
            "key": thumbnail_key(message.notification_id),
            "shape": message.image.shape,
            "aspect": round(message.image.aspect, 4),
        }
        if message.image.caption:
            entry["caption"] = clip(redact(message.image.caption), SLIDE_CAPTION_CHARS)
        slide["media"] = entry
    return BuiltSlide(
        slide=slide,
        markdown_trimmed=trimmed,
        media=media,
        text_fallback=wants_media and not media,
    )


@dataclass(frozen=True)
class FittedSlide:
    """A slide whose payload fits, and every trim it took (for the logs)."""

    slide: dict[str, Any]
    trims: tuple[str, ...]


class SlideTooLargeError(ValueError):
    """Even with an empty body and no caption, the payload is over the limit."""


def fit_slide(
    slide: Mapping[str, Any], measure: Callable[[dict[str, Any]], int], limit: int
) -> FittedSlide:
    """``slide`` trimmed until ``measure`` (the encoded payload carrying it) is within
    ``limit``: the Markdown loses whole blocks from the end (the last one cut at a line
    or word), then the media caption goes. Raises :class:`SlideTooLargeError` when it
    cannot fit, naming what is left."""
    current = dict(slide)
    trims: list[str] = []
    size = measure(current)
    while size > limit and current.get("markdown"):
        markdown = str(current["markdown"])
        target = _utf8_len(markdown) - (size - limit)
        fitted = trim_markdown(markdown, target)
        if fitted.text == markdown:
            fitted = TrimmedMarkdown(_cut_utf8(markdown, max(target, 0)), trimmed=True)
        current["markdown"] = fitted.text
        trims.append(f"markdown {_utf8_len(markdown)} -> {_utf8_len(fitted.text)} bytes")
        size = measure(current)
    media = current.get("media")
    if size > limit and isinstance(media, Mapping) and "caption" in media:
        current["media"] = {key: value for key, value in media.items() if key != "caption"}
        trims.append("caption dropped")
        size = measure(current)
    if size > limit:
        raise SlideTooLargeError(
            f"The StandBy payload is {size} bytes with an empty slide body; the limit is {limit}"
        )
    return FittedSlide(slide=current, trims=tuple(trims))


# -- The show ---------------------------------------------------------------------

SHOW_NEW = "new"
SHOW_CYCLE = "cycle"
#: The newest slide put back up after a gateway restart (see :meth:`SlideShow.restore`).
SHOW_RESUME = "resume"


@dataclass(frozen=True)
class ShowStep:
    """The slide to put on screen now, until ``dwell_ends``."""

    message: SlideMessage
    dwell_ends: datetime
    source: str


@dataclass(frozen=True)
class ShowAdvance:
    """What one call to :meth:`SlideShow.advance` decided."""

    step: ShowStep | None = None
    #: The show just ran out of slides and holds the last one (counted once per hold).
    hold_started: bool = False
    #: The hold follows a full cycle of the last slides.
    cycle_completed: bool = False


def _newest_first(message: SlideMessage) -> tuple[datetime, str]:
    return (message.at, message.notification_id)


@dataclass
class SlideShow:
    """One owner's show (see the module docstring). Drive it with :meth:`offer` and
    :meth:`advance`; :meth:`next_due` says when it next needs a call."""

    dwell_seconds: float
    cycle_slides: int
    current: ShowStep | None = None
    holding: bool = False
    #: Messages offered but never shown that fell out of the newest ``cycle_slides``.
    superseded: int = 0
    _pending: list[SlideMessage] = field(default_factory=list)
    _history: list[SlideMessage] = field(default_factory=list)
    _cycle: deque[SlideMessage] | None = None
    _resume: SlideMessage | None = None

    def __post_init__(self) -> None:
        if self.dwell_seconds <= 0 or self.cycle_slides < 1:
            raise ValueError("dwell_seconds must be positive and cycle_slides at least 1")

    def _known(self, notification_id: str) -> bool:
        return any(
            message.notification_id == notification_id
            for message in (*self._pending, *self._history)
        )

    def offer(self, message: SlideMessage) -> bool:
        """Queue a new message; ``False`` when it is already in the show.

        Only the newest ``cycle_slides`` unshown messages are kept: an older one could
        never come round before it left the last slides (counted in ``superseded``).
        """
        if self._known(message.notification_id):
            return False
        self._pending.append(message)
        self._pending.sort(key=_newest_first, reverse=True)
        dropped = self._pending[self.cycle_slides :]
        del self._pending[self.cycle_slides :]
        self.superseded += len(dropped)
        return message not in dropped

    @property
    def pending(self) -> tuple[SlideMessage, ...]:
        return tuple(self._pending)

    @property
    def history(self) -> tuple[SlideMessage, ...]:
        """The last slides shown, newest message first."""
        return tuple(self._history)

    def restore(self, messages: list[SlideMessage]) -> None:
        """Add messages already alerted before a gateway restart (LEX-3052 r1/r2).

        They join the last slides (none is new). A show with nothing on screen puts
        the newest back up at the next :meth:`advance`, then holds. Called once per
        node as each node first answers after the restart, so a show may already
        hold another node's messages: those are kept and merged by age.
        """
        unique = {
            message.notification_id: message
            for message in messages
            if not self._known(message.notification_id)
        }
        if not unique:
            return
        history = sorted([*self._history, *unique.values()], key=_newest_first, reverse=True)
        self._history = history[: self.cycle_slides]
        self._cycle = None
        if self.current is None and not self._pending:
            self._resume = self._history[0]

    def drop(self, keep: Callable[[SlideMessage], bool]) -> bool:
        """Remove every message ``keep`` refuses (LEX-3052 r2: a session that may no
        longer show). True when the slide on screen was one: it is taken down, and the
        newest message left goes back up at the next :meth:`advance`."""
        self._pending = [message for message in self._pending if keep(message)]
        self._history = [message for message in self._history if keep(message)]
        if self._cycle is not None:
            self._cycle = deque(message for message in self._cycle if keep(message))
        if self._resume is not None and not keep(self._resume):
            self._resume = None
        if self.current is None or keep(self.current.message):
            return False
        self.current = None
        self.holding = False
        self._cycle = None
        self._resume = self._history[0] if self._history and not self._pending else None
        return True

    def next_due(self, now: datetime) -> datetime | None:
        """When :meth:`advance` can next put a slide up; ``None`` when nothing would
        change until a new message is offered (an empty show, or holding)."""
        if self.current is None:
            return now if self._pending or self._resume is not None else None
        if self.holding and not self._pending:
            return None
        return self.current.dwell_ends

    def advance(self, now: datetime) -> ShowAdvance:
        """The next slide when the current one's dwell is over, else nothing.

        New messages first (newest first); with none, one cycle over the last slides,
        starting after the newest and ending on it; then hold.
        """
        if self.current is not None and now < self.current.dwell_ends:
            return ShowAdvance()
        if self._resume is not None and not self._pending:
            message, self._resume = self._resume, None
            self.holding = True  # A restart puts the newest back, it starts no cycle.
            return ShowAdvance(step=self._show(message, now, SHOW_RESUME))
        self._resume = None
        if self._pending:
            message = self._pending.pop(0)
            history = sorted([message, *self._history], key=_newest_first, reverse=True)
            self._history = history[: self.cycle_slides]
            self._cycle = None
            self.holding = False
            return ShowAdvance(step=self._show(message, now, SHOW_NEW))
        if self.holding or not self._history:
            return ShowAdvance()
        if self._cycle is None:
            newest, *older = self._history
            self._cycle = deque([*older, newest] if older else [])
        if self._cycle:
            return ShowAdvance(step=self._show(self._cycle.popleft(), now, SHOW_CYCLE))
        self.holding = True
        return ShowAdvance(hold_started=True, cycle_completed=len(self._history) > 1)

    def _show(self, message: SlideMessage, now: datetime, source: str) -> ShowStep:
        self.current = ShowStep(
            message=message,
            dwell_ends=now + timedelta(seconds=self.dwell_seconds),
            source=source,
        )
        return self.current

    def message_ids(self) -> set[str]:
        """Every notification id the show still refers to."""
        ids = {message.notification_id for message in (*self._pending, *self._history)}
        if self.current is not None:
            ids.add(self.current.message.notification_id)
        return ids
