"""Forge MCP tool definitions and dispatch, independent of the MCP transport.

The Skuld broker serves these tools to its own session over stdio (via
``python -m skuld.forge_mcp``); Forge can later serve the same toolbox over
Streamable HTTP for external agents. A transport only has to turn
:meth:`ForgeMcpToolbox.list_tools` / :meth:`ForgeMcpToolbox.call` into protocol
frames.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from niuu.domain.artifact_reports import ARTIFACT_REPORT_TYPES, ArtifactReport
from niuu.domain.notifications import (
    AGENT_KINDS,
    ASK_DEFAULT_NONE,
    ASK_ITEM_ID_PATTERN,
    IDEMPOTENCY_KEY_PATTERN,
    MAX_ASK_BYTES,
    MAX_ASK_HEADER_CHARS,
    MAX_ASK_ITEM_ID_CHARS,
    MAX_ASK_ITEMS,
    MAX_ASK_OPTION_DESCRIPTION_CHARS,
    MAX_ASK_OPTION_LABEL_CHARS,
    MAX_ASK_OPTIONS,
    MAX_ASK_TEXT_CHARS,
    MAX_ATTACHMENT_ALT_CHARS,
    MAX_ATTACHMENT_LABEL_CHARS,
    MAX_ATTACHMENTS,
    MAX_BODY_CHARS,
    MAX_CORRELATION_ID_CHARS,
    MAX_IMAGE_ALT_CHARS,
    MAX_IMAGE_URL_CHARS,
    MAX_LINK_LABEL_CHARS,
    MAX_LINK_URL_CHARS,
    MAX_LINKS,
    MAX_RESOLVES,
    MAX_SPEAK_TEXT_CHARS,
    MAX_TITLE_CHARS,
    PRESENTED_FILE_ID_PATTERN,
    QUESTION_REF_PATTERN,
    STREAM_PATTERN,
    AttachmentRole,
    NotificationDeliveryLevel,
    NotificationDraft,
    NotificationKind,
    NotificationLinkKind,
    NotificationSensitivity,
    NotificationSeverity,
    NotificationSource,
    QuestionAction,
    SpeakPriority,
)
from niuu.domain.session_description import (
    DESCRIPTION_FIELDS,
    DESCRIPTION_MAX_CHARS,
    SHORT_DESCRIPTION_MAX_CHARS,
)
from niuu.domain.session_icon import (
    ICON_INPUT_TYPES_TEXT,
    ICON_MAX_INPUT_PX,
    ICON_MIN_INPUT_PX,
    ICON_SIZE,
)
from niuu.forge_mcp.guidance import (
    COMPACT_NOTIFICATION_GUIDANCE,
    NOTIFICATION_ATTACHMENT_GUIDANCE,
    NOTIFICATION_IMAGE_GUIDANCE,
    NOTIFICATION_TRIGGER_GUIDANCE,
    QUESTION_GUIDANCE,
    QUESTION_STANDARD,
)
from niuu.forge_mcp.models import (
    ForgeApiError,
    ForgeMcpGrant,
    ForgeMcpLimits,
    ForgeMcpNotifyMode,
    ToolResult,
)
from niuu.forge_mcp.ports import ForgeClient, ForgeMcpHost
from niuu.forge_mcp.question_lint import LintedNotification, lint_question

# Wire-format patterns Forge itself enforces (request ids) or that keep ids from
# being spliced into a REST path; they are protocol shape, not tunables.
_REQUEST_ID_PATTERN = IDEMPOTENCY_KEY_PATTERN
#: How a refused tool call's arguments are reported as data (the REST equivalent).
VALIDATION_ERROR_STATUS = 422
VALIDATION_ERROR_CODE = "validation"
_ROLE_PATTERN = r"^[a-z][a-z0-9_-]{0,39}$"
_INSTANCE_ID_PATTERN = r"^[A-Za-z0-9._:-]{1,100}$"
_MCP_REQUEST_ID_PREFIX = "fmcp-"
_TRUNCATION_MARK = "…"


class UnknownToolError(KeyError):
    """The requested tool does not exist (a protocol error, not a tool failure)."""


# --------------------------------------------------------------------------- arguments


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


def _uuid_text(value: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except ValueError as exc:
        raise ValueError("must be a Forge session UUID") from exc


class _SessionRef(_Args):
    session_id: str
    instance_id: str | None = Field(default=None, pattern=_INSTANCE_ID_PATTERN)

    @field_validator("session_id")
    @classmethod
    def _session_uuid(cls, value: str) -> str:
        return _uuid_text(value)


class _NoArgs(_Args):
    pass


class _NotifyArgs(NotificationDraft):
    model_config = ConfigDict(extra="forbid")

    idempotency_key: str | None = Field(default=None, pattern=_REQUEST_ID_PATTERN)

    @field_validator("kind")
    @classmethod
    def _agent_kind(cls, value: NotificationKind) -> NotificationKind:
        if value not in AGENT_KINDS:
            allowed = ", ".join(sorted(kind.value for kind in AGENT_KINDS))
            raise ValueError(
                f"agents may raise only: {allowed} (reply_ready is reserved for Forge)"
            )
        return value


class _FeedNotifyArgs(_NotifyArgs):
    idempotency_key: str = Field(pattern=_REQUEST_ID_PATTERN)
    session_id: str | None = None
    instance_id: str | None = Field(default=None, pattern=_INSTANCE_ID_PATTERN)

    @field_validator("session_id")
    @classmethod
    def _session_uuid(cls, value: str | None) -> str | None:
        return None if value is None else _uuid_text(value)


class _ListNotificationsArgs(_Args):
    limit: int | None = Field(default=None, ge=1)
    before: int | None = Field(default=None, ge=0)
    after: int | None = Field(default=None, ge=0)
    kinds: list[NotificationKind] | None = None
    min_severity: NotificationSeverity | None = None
    sources: list[NotificationSource] | None = None
    session_id: str | None = None
    project_id: str | None = None
    unread: bool | None = None
    # LEX-1442: an agent checking "what is still open" should not see incidents that
    # are over. Ask for unresolved=false (or null) to see resolved ones too.
    unresolved: bool | None = True

    @field_validator("session_id")
    @classmethod
    def _session_uuid(cls, value: str | None) -> str | None:
        return None if value is None else _uuid_text(value)


class _ListSessionsArgs(_Args):
    limit: int | None = Field(default=None, ge=1)
    status: str | None = Field(default=None, pattern=r"^[a-z_]{1,32}$")
    project_id: str | None = None
    role: str | None = Field(default=None, pattern=_ROLE_PATTERN)
    parent_session_id: str | None = None
    scope: str = Field(default="guild", pattern=r"^(guild|local)$")
    include_archived: bool = False


class _TranscriptArgs(_SessionRef):
    turns: int | None = Field(default=None, ge=1)


class _SendMessageArgs(_SessionRef):
    content: str = Field(min_length=1)
    request_id: str | None = Field(default=None, pattern=_REQUEST_ID_PATTERN)

    @field_validator("content")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("content must not be blank")
        return value


class _MessageStatusArgs(_SessionRef):
    request_id: str = Field(pattern=_REQUEST_ID_PATTERN)


class _CreateSessionArgs(_Args):
    name: str = Field(min_length=1)
    initial_prompt: str = ""
    model: str = ""
    definition: str | None = None
    launch_spec: str | None = None
    repo: str | None = None
    branch: str | None = None
    local_path: str | None = None
    system_prompt: str = ""
    project_id: str | None = None
    role: str | None = Field(default=None, pattern=_ROLE_PATTERN)
    parent_session_id: str | None = None
    parent_instance_id: str | None = None
    objective: str = Field(default="", max_length=4000)
    standalone: bool = False

    @field_validator("local_path")
    @classmethod
    def _absolute(cls, value: str | None) -> str | None:
        if value is not None and not value.startswith("/"):
            raise ValueError("local_path must be absolute")
        return value


class _DescribeSessionArgs(_Args):
    short_description: str | None = None
    description: str | None = None

    def changes(self) -> dict[str, str | None]:
        return {
            name: getattr(self, name)
            for name in DESCRIPTION_FIELDS
            if name in self.model_fields_set
        }


class _SetSessionIconArgs(_Args):
    path: str | None = None
    file_id: str | None = Field(default=None, pattern=PRESENTED_FILE_ID_PATTERN)
    clear: bool = False

    @model_validator(mode="after")
    def _one_source(self) -> _SetSessionIconArgs:
        chosen = [self.path is not None, self.file_id is not None, self.clear]
        if sum(chosen) != 1:
            raise ValueError(
                "pass exactly one of path (an image file), file_id (a presented image) "
                "or clear: true"
            )
        if self.path is not None and not self.path.strip():
            raise ValueError("path must not be blank")
        return self


# --------------------------------------------------------------------------- schemas

_SESSION_ID_SCHEMA = {
    "type": "string",
    "format": "uuid",
    "description": "Forge session UUID (the `id` from list_sessions).",
}
_INSTANCE_ID_SCHEMA = {
    "type": "string",
    "pattern": _INSTANCE_ID_PATTERN,
    "description": "Guild instance that owns the session (the `instance_id` from list_sessions).",
}
_REQUEST_ID_SCHEMA = {"type": "string", "pattern": _REQUEST_ID_PATTERN}


def _object(properties: dict[str, Any], required: Iterable[str] = ()) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_ASK_SCHEMA = _object(
    {
        "items": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_ASK_ITEMS,
            "description": "Items with unique stable ids, in answer order.",
            "items": _object(
                {
                    "id": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_ASK_ITEM_ID_CHARS,
                        "pattern": ASK_ITEM_ID_PATTERN,
                    },
                    "kind": {"type": "string", "enum": ["question", "action"]},
                    "text": {"type": "string", "minLength": 1, "maxLength": MAX_ASK_TEXT_CHARS},
                    "header": {"type": "string", "minLength": 1, "maxLength": MAX_ASK_HEADER_CHARS},
                    "options": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_ASK_OPTIONS,
                        "description": "Choices with unique, nonblank labels within this item.",
                        "items": _object(
                            {
                                "label": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_ASK_OPTION_LABEL_CHARS,
                                },
                                "description": {
                                    "type": "string",
                                    "maxLength": MAX_ASK_OPTION_DESCRIPTION_CHARS,
                                },
                                "recommended": {
                                    "type": "boolean",
                                    "description": "Your recommendation; mark exactly one.",
                                },
                            },
                            required=("label",),
                        ),
                    },
                    "multi_select": {"type": "boolean", "default": False},
                    "allow_text": {"type": "boolean", "default": True},
                    "default": {
                        **_object(
                            {
                                "option": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": MAX_ASK_OPTION_LABEL_CHARS,
                                    "description": f"An option label, or {ASK_DEFAULT_NONE!r}.",
                                },
                                "after": {
                                    "type": "string",
                                    "minLength": 1,
                                    "maxLength": 64,
                                    "description": (
                                        "ISO-8601 timestamp with timezone, or a duration "
                                        "from now (PT4H, P1D)."
                                    ),
                                },
                            },
                            required=("option", "after"),
                        ),
                        "description": "What happens if the user does not answer, and when.",
                    },
                    "deadline": {
                        "type": "string",
                        "maxLength": 64,
                        "description": "Optional ISO-8601 timestamp the answer is needed by.",
                    },
                },
                required=("id", "kind", "text"),
            ),
        },
    },
    required=("items",),
)
_ASK_SCHEMA["description"] = (
    f"Structured question/action items; requires question=true. At most {MAX_ASK_BYTES} "
    "UTF-8 bytes as compact JSON. An action asks the user to report completion, never executes it."
)
_ASK_SCHEMA["properties"]["items"]["items"]["allOf"] = [
    {
        "if": {
            "properties": {"kind": {"const": "question"}, "allow_text": {"const": False}},
            "required": ["kind", "allow_text"],
        },
        "then": {"required": ["options"]},
    }
]

_NOTIFY_SCHEMA = _object(
    {
        "kind": {
            "type": "string",
            "enum": sorted(kind.value for kind in AGENT_KINDS),
            "description": (
                "milestone = meaningful work finished; decision = the user must choose; "
                "attention = the user must act or unblock; error = a failure the user must "
                "know about; info = a brief FYI (including a choice you already made). "
                "decision and attention require question=true and an ask with 2-4 options, "
                "one recommended, and a default; without an ask, a question in the title or "
                "options in the body, they are recorded as info."
            ),
        },
        "severity": {
            "type": "string",
            "enum": [severity.value for severity in NotificationSeverity],
            "default": NotificationSeverity.INFO.value,
            "description": "info (default), success, warning (needs a look) or critical.",
        },
        "title": {
            "type": "string",
            "minLength": 1,
            "maxLength": MAX_TITLE_CHARS,
            "description": "Key outcome or required action, standalone (aim <=72 characters).",
        },
        "body": {
            "type": "string",
            "maxLength": MAX_BODY_CHARS,
            "description": (
                "Optional one short sentence of new context/next action (aim <=160 characters). "
                "Never repeat the title or paste a report."
            ),
        },
        "links": {
            "type": "array",
            "maxItems": MAX_LINKS,
            "description": "Artifacts to open: PRs, URLs, presented files, other sessions.",
            "items": _object(
                {
                    "label": {"type": "string", "minLength": 1, "maxLength": MAX_LINK_LABEL_CHARS},
                    "url": {"type": "string", "maxLength": MAX_LINK_URL_CHARS},
                    "kind": {
                        "type": "string",
                        "enum": [kind.value for kind in NotificationLinkKind],
                        "default": NotificationLinkKind.URL.value,
                    },
                    "file_id": {
                        "type": "string",
                        "maxLength": MAX_LINK_LABEL_CHARS,
                        "description": "The file_id present-file returned, for kind=file.",
                    },
                },
                required=("label",),
            ),
        },
        "correlation_id": {
            "type": "string",
            "maxLength": MAX_CORRELATION_ID_CHARS,
            "description": (
                "One incident = one id (a ticket or PR number) on every notification about "
                "it. A later milestone with the same id resolves the incident's attention, "
                "error and critical notifications."
            ),
        },
        "image": {
            **_object(
                {
                    "file_id": {
                        "type": "string",
                        "pattern": PRESENTED_FILE_ID_PATTERN,
                        "description": "The file_id present-file returned for the image.",
                    },
                    "url": {
                        "type": "string",
                        "pattern": "^https://",
                        "maxLength": MAX_IMAGE_URL_CHARS,
                        "description": "An https:// URL of an image already online.",
                    },
                    "alt": {
                        "type": "string",
                        "maxLength": MAX_IMAGE_ALT_CHARS,
                        "description": "Short description of what the image shows.",
                    },
                }
            ),
            "description": (
                "Optional image shown with the notification: exactly one of file_id "
                "(from present-file) or url, plus alt text. Forge keeps its own copy."
            ),
        },
        "speak": {
            **_object(
                {
                    "text": {
                        "type": "string",
                        "minLength": 1,
                        "maxLength": MAX_SPEAK_TEXT_CHARS,
                        "description": "What Lexi says aloud, written to be heard.",
                    },
                    "priority": {
                        "type": "string",
                        "enum": [priority.value for priority in SpeakPriority],
                        "default": SpeakPriority.NOW.value,
                        "description": "now (default) or next_window (the next good moment).",
                    },
                },
                required=("text",),
            ),
            "description": (
                "Optional: ask for this notification to be spoken aloud to the user on "
                "their phone, only when it is worth interrupting them by voice. Forge only "
                "records the intent; the user's phone decides whether and when to speak it."
            ),
        },
        "attachments": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_ATTACHMENTS,
            "description": (
                "Documents the notification carries (the document is the notification): "
                "files you presented with present-file, or https URLs Forge copies now. "
                "Exactly one is primary, the tap target: the one you mark, else the first."
            ),
            "items": _object(
                {
                    "file_id": {
                        "type": "string",
                        "pattern": PRESENTED_FILE_ID_PATTERN,
                        "description": "The file_id present-file returned.",
                    },
                    "url": {
                        "type": "string",
                        "pattern": "^https://",
                        "maxLength": MAX_LINK_URL_CHARS,
                        "description": "An https:// URL of a file already online.",
                    },
                    "role": {
                        "type": "string",
                        "enum": [role.value for role in AttachmentRole],
                        "description": "primary (opened on tap) or supporting.",
                    },
                    "label": {
                        "type": "string",
                        "maxLength": MAX_ATTACHMENT_LABEL_CHARS,
                        "description": "Short name shown on the chip, e.g. 'Digest 14:00'.",
                    },
                    "alt": {
                        "type": "string",
                        "maxLength": MAX_ATTACHMENT_ALT_CHARS,
                        "description": "What the file shows, for an image.",
                    },
                }
            ),
        },
        "details": {
            "type": "string",
            "description": (
                "Longer Markdown (at most 32 KiB) shown when the notification is opened; "
                "never on the lock screen."
            ),
        },
        "sensitivity": {
            "type": "string",
            "enum": [value.value for value in NotificationSensitivity],
            "description": (
                "normal (default) or private: only when the content itself is sensitive. "
                "Stored and shown in the app's feed. Push alerts do not act on it yet: the "
                "lock screen still shows the title and body, so keep secrets out of both."
            ),
        },
        "delivery": {
            "type": "string",
            "enum": [value.value for value in NotificationDeliveryLevel],
            "description": (
                "auto (default, from kind), alert, passive (routine reports, digests) or "
                "silent. Stored and shown in the app's feed. Push alerts do not act on it "
                "yet: a notification your push rules match still alerts as usual."
            ),
        },
        "stream": {
            "type": "string",
            "pattern": STREAM_PATTERN,
            "description": "Grouping key, e.g. 'digest'; this session when omitted.",
        },
        "supersedes": {
            "type": "string",
            "maxLength": MAX_CORRELATION_ID_CHARS,
            "description": (
                "The correlation_id of an earlier notification this one replaces "
                "(the newer digest replaces the older)."
            ),
        },
        "idempotency_key": {
            "type": "string",
            "pattern": _REQUEST_ID_PATTERN,
            "description": (
                "Optional: your own id for this notification (a cron run, a digest slot). "
                "Sending again with the same key returns the notification already "
                "recorded instead of a second one."
            ),
        },
        "question": {
            "type": "boolean",
            "description": (
                "true: this notice asks the user a Question they must answer. It stays "
                "open in their Needs-you list until resolved. Omit it for announcements."
            ),
        },
        "ask": _ASK_SCHEMA,
        "resolves": {
            "type": "array",
            "minItems": 1,
            "maxItems": MAX_RESOLVES,
            "items": {"type": "string", "minLength": 1, "maxLength": MAX_CORRELATION_ID_CHARS},
            "description": (
                "What this notification closes: notification ids, or correlation ids (every "
                "earlier notification of that incident). A milestone with a correlation_id "
                "already closes that incident's attention, error and critical items."
            ),
        },
        "about_question": _object(
            {
                "id": {
                    "type": "string",
                    "pattern": QUESTION_REF_PATTERN,
                    "description": (
                        "The host-qualified question ref question:<host>:<notification_id>, "
                        "e.g. question:thor:<uuid>. A bare uuid is refused."
                    ),
                },
                "action": {
                    "type": "string",
                    "enum": [action.value for action in QuestionAction],
                    "description": (
                        "remind, replace, resolved, withdrawn: only the session that asked; "
                        "relay: any session filed in the same project, on any host."
                    ),
                },
            },
            required=("id", "action"),
        ),
    },
    required=("kind", "title"),
)
# Keep the root an ordinary object schema: Claude Code 2.1.309 silently drops
# this whole tool from its catalog when the root includes an allOf conditional.
# NotificationDraft still enforces ask -> question=true before any side effect;
# the ask description advertises that constraint to every MCP client.

_NOTIFY_DESCRIPTION = """\
Notify the user about THIS session. The notification appears inline in the \
conversation, in the Forge Notifications feed across every session and host, and \
may reach the user's phone or chat through their delivery rules.

Link artifacts (PR URLs, other sessions) in `links`. Attach documents (a report, \
digest, PDF, Markdown, HTML page, image) with `attachments` (see below); a single \
picture may still go in `image: {file_id}` or `image: {url}` with `alt` text.

Returns {notification_id, turn_id, session_seq, state, attachments}. state=committed \
means Forge recorded it; state=pending means it is saved in this session's durable \
log and will reach Forge automatically when Forge is reachable — do not resend it; \
state=duplicate means an earlier call with the same idempotency_key recorded it. \
attachments lists each attached file as Forge keeps it: {index, file_id, kind, mime, \
size, sha256, state}."""
_NOTIFY_DESCRIPTION += (
    "\n\n"
    + NOTIFICATION_TRIGGER_GUIDANCE
    + "\n\nThe question standard: "
    + QUESTION_STANDARD
    + "\n\n"
    + QUESTION_GUIDANCE
    + "\n\n"
    + COMPACT_NOTIFICATION_GUIDANCE
    + "\n\n"
    + NOTIFICATION_ATTACHMENT_GUIDANCE
    + "\n\n"
    + NOTIFICATION_IMAGE_GUIDANCE
)


def _with_lint(result: dict[str, Any], linted: LintedNotification) -> dict[str, Any]:
    """The notify result plus the question-standard verdict, when there is one."""
    if not linted.warnings:
        return result
    out = {**result, "warnings": list(linted.warnings)}
    if linted.downgraded_from is not None:
        out["kind"] = linted.draft.kind.value
        out["requested_kind"] = linted.downgraded_from.value
    return out


_FEED_NOTIFY_SCHEMA = {
    **_NOTIFY_SCHEMA,
    "properties": {
        **_NOTIFY_SCHEMA["properties"],
        "idempotency_key": {
            "type": "string",
            "pattern": _REQUEST_ID_PATTERN,
            "description": (
                "Your own id for this notification. Retrying with the same key returns "
                "the notification already recorded instead of a second one."
            ),
        },
        "session_id": {
            **_SESSION_ID_SCHEMA,
            "description": (
                "The session the notification is about. Defaults to your own session "
                "when you are a Forge session; required otherwise."
            ),
        },
        "instance_id": _INSTANCE_ID_SCHEMA,
    },
    "required": [*_NOTIFY_SCHEMA["required"], "idempotency_key"],
}

_FEED_NOTIFY_DESCRIPTION = """\
Record a notification in the Forge Notifications feed for a session you own \
(your own session by default when you are a Forge session). It is feed-only: it \
is not added to the session's transcript. It appears in the feed across every \
host and may reach the owner's phone or chat through their delivery rules.

Link artifacts in `links`. Attach documents with `attachments` (see below); a single \
picture may still go in `image: {file_id}` or `image: {url}` with `alt` text.

idempotency_key is required: retrying with the same key returns the notification \
already recorded. Returns {notification_id, seq, session_id, state, attachments}."""
_FEED_NOTIFY_DESCRIPTION += (
    "\n\n"
    + NOTIFICATION_TRIGGER_GUIDANCE
    + "\n\nThe question standard: "
    + QUESTION_STANDARD
    + "\n\n"
    + QUESTION_GUIDANCE
    + "\n\n"
    + COMPACT_NOTIFICATION_GUIDANCE
    + "\n\n"
    + NOTIFICATION_ATTACHMENT_GUIDANCE
    + "\n\n"
    + NOTIFICATION_IMAGE_GUIDANCE
)


@dataclass(frozen=True)
class ToolSpec:
    """One tool: its MCP metadata, argument model and required grant."""

    name: str
    description: str
    input_schema: dict[str, Any]
    args_model: type[BaseModel]
    grant: ForgeMcpGrant | None = None

    def to_mcp(self) -> dict[str, Any]:
        description = self.description
        if self.grant is not None:
            description += (
                f"\n\nRequires the '{self.grant.value}' grant; without it the call returns "
                "an error explaining how an operator can grant it."
            )
        return {"name": self.name, "description": description, "inputSchema": self.input_schema}


_DESCRIBE_SESSION_DESCRIPTION = (
    "Set what your own Forge session is doing, so anyone glancing at the session list "
    "(web, phone) can tell. Keep `short_description` current: set it when you start, "
    "whenever the phase of the work changes, when you are blocked ('Blocked on …') and "
    "when you finish ('Done: …'). One plain-text line naming the current step and the "
    f"goal; it is folded to one line and cut at {SHORT_DESCRIPTION_MAX_CHARS} characters. "
    "Use `description` for the fuller status someone opening the session would want "
    f"(markdown, up to {DESCRIPTION_MAX_CHARS} characters). Send only the keys you are "
    "changing: an omitted key is kept, null clears it. Setting the same text again is "
    "harmless. This is not a notification and interrupts no one."
)

_DESCRIBE_SESSION_SCHEMA = _object(
    {
        "short_description": {
            "type": ["string", "null"],
            "description": (
                "One line: what this session is doing now and its goal, e.g. "
                "'Adding retry to the upload client; tests next'. null clears it."
            ),
        },
        "description": {
            "type": ["string", "null"],
            "description": "Fuller status in markdown: progress, decisions, next steps. "
            "null clears it.",
        },
    }
)


_SET_SESSION_ICON_DESCRIPTION = (
    "Register your own Forge session's icon, shown for the session on every device (the "
    "phone shows pinned sessions as an icon grid). Set once when the session starts, if "
    "it has a clear identity (a project, a person, a product). Never generate a new icon "
    "every turn. Pass `path` (an image file in your workspace or home), or `file_id` (an "
    f"image you already showed with present-file), or `clear: true` to remove it. The "
    f"image must be a {ICON_INPUT_TYPES_TEXT}, square (1:1), {ICON_MIN_INPUT_PX} to "
    f"{ICON_MAX_INPUT_PX} px on a side and at most 2 MiB; Forge stores it as a "
    f"{ICON_SIZE}x{ICON_SIZE} PNG. Setting the same image again changes nothing. This is "
    "not a notification and interrupts no one."
)

_SET_SESSION_ICON_SCHEMA = _object(
    {
        "path": {
            "type": "string",
            "description": "Absolute (or ~) path of a square image in your workspace or home.",
        },
        "file_id": {
            "type": "string",
            "pattern": PRESENTED_FILE_ID_PATTERN,
            "description": "The file_id present-file returned for a square image.",
        },
        "clear": {
            "type": "boolean",
            "description": "true removes the session's icon.",
        },
    }
)


class _ReportArtifactArgs(_Args):
    url: str
    title: str
    provider_version: str | None = None
    version_label: str | None = None
    type: str | None = None


_REPORT_ARTIFACT_DESCRIPTION = (
    "Report a claude.ai artifact this session made or updated, when Forge cannot see "
    "the publish itself (it was published another way, or your engine has no Artifact "
    "tool). Publishes made with the claude.ai Artifact tool, and files you present with "
    "present-file, are recorded automatically: do not report those. The report appears "
    "in the control plane's Artifacts list with this session as its producer. It is not "
    "a notification; use `notify` to tell the user about it. Reporting the same version "
    "again is harmless."
)

_REPORT_ARTIFACT_SCHEMA = _object(
    {
        "url": {
            "type": "string",
            "description": "The artifact's durable URL: https://claude.ai/artifact/<id>.",
        },
        "title": {"type": "string", "description": "The artifact's title, one line."},
        "provider_version": {
            "type": ["string", "null"],
            "description": "The provider's version string, when the publish returned one.",
        },
        "version_label": {
            "type": ["string", "null"],
            "description": "A human label for this version (e.g. 'v21'), if you use one.",
        },
        "type": {
            "type": ["string", "null"],
            "enum": [*ARTIFACT_REPORT_TYPES, None],
            "description": "What kind of artifact it is, when you know.",
        },
    },
    required=("url", "title"),
)

TOOL_SPECS: tuple[ToolSpec, ...] = (
    ToolSpec(
        name="environment",
        description=(
            "Describe where this session runs: Forge session id and name, host/node, "
            "workspace, engine and model, project, Forge URL, runtime version, attached "
            "MCP servers and the grants this session holds. Contains no secrets. Call it "
            "before referring to your own session or acting on other sessions."
        ),
        input_schema=_object({}),
        args_model=_NoArgs,
    ),
    ToolSpec(
        name="notify",
        description=_NOTIFY_DESCRIPTION,
        input_schema=_NOTIFY_SCHEMA,
        args_model=_NotifyArgs,
    ),
    ToolSpec(
        name="report_artifact",
        description=_REPORT_ARTIFACT_DESCRIPTION,
        input_schema=_REPORT_ARTIFACT_SCHEMA,
        args_model=_ReportArtifactArgs,
    ),
    ToolSpec(
        name="describe_session",
        description=_DESCRIBE_SESSION_DESCRIPTION,
        input_schema=_DESCRIBE_SESSION_SCHEMA,
        args_model=_DescribeSessionArgs,
    ),
    ToolSpec(
        name="set_session_icon",
        description=_SET_SESSION_ICON_DESCRIPTION,
        input_schema=_SET_SESSION_ICON_SCHEMA,
        args_model=_SetSessionIconArgs,
    ),
    ToolSpec(
        name="list_notifications",
        description=(
            "List Forge notifications you can see, newest first (bounded). Use it to check "
            "what was already reported before notifying again, or what other sessions "
            "raised. Page older items with `before` (the previous next_before) or catch up "
            "with `after` (a seq). Resolved notifications (an incident that is over) are "
            "left out unless you pass unresolved=false (only resolved) or null (all)."
        ),
        input_schema=_object(
            {
                "limit": {"type": "integer", "minimum": 1},
                "before": {"type": "integer", "minimum": 0},
                "after": {"type": "integer", "minimum": 0},
                "kinds": {
                    "type": "array",
                    "items": {"type": "string", "enum": [k.value for k in NotificationKind]},
                },
                "min_severity": {
                    "type": "string",
                    "enum": [s.value for s in NotificationSeverity],
                },
                "sources": {
                    "type": "array",
                    "items": {"type": "string", "enum": [s.value for s in NotificationSource]},
                },
                "session_id": _SESSION_ID_SCHEMA,
                "project_id": {"type": "string"},
                "unread": {"type": "boolean"},
                "unresolved": {"type": ["boolean", "null"], "default": True},
            }
        ),
        args_model=_ListNotificationsArgs,
    ),
    ToolSpec(
        name="list_sessions",
        description=(
            "List Forge sessions you can see (bounded, newest activity first as Forge "
            "returns them), across every Guild host by default. Each item carries id and "
            "instance_id — pass both to the other session tools."
        ),
        input_schema=_object(
            {
                "limit": {"type": "integer", "minimum": 1},
                "status": {
                    "type": "string",
                    "description": "e.g. running, stopped, starting, failed.",
                },
                "project_id": {"type": "string"},
                "role": {"type": "string", "description": "e.g. coordinator or worker."},
                "parent_session_id": {
                    "type": "string",
                    "description": "Only sessions whose coordinator/parent is this session.",
                },
                "scope": {"type": "string", "enum": ["guild", "local"], "default": "guild"},
                "include_archived": {"type": "boolean", "default": False},
            }
        ),
        args_model=_ListSessionsArgs,
    ),
    ToolSpec(
        name="get_session",
        description="Get one Forge session's state: status, activity, model, source, project.",
        input_schema=_object(
            {"session_id": _SESSION_ID_SCHEMA, "instance_id": _INSTANCE_ID_SCHEMA},
            required=("session_id",),
        ),
        args_model=_SessionRef,
    ),
    ToolSpec(
        name="session_transcript",
        description=(
            "Read the tail of a session's conversation: the last `turns` turns, each "
            "truncated, with the tools each turn used. Use it to see what a peer session "
            "is doing before messaging it."
        ),
        input_schema=_object(
            {
                "session_id": _SESSION_ID_SCHEMA,
                "instance_id": _INSTANCE_ID_SCHEMA,
                "turns": {"type": "integer", "minimum": 1},
            },
            required=("session_id",),
        ),
        args_model=_TranscriptArgs,
    ),
    ToolSpec(
        name="send_message",
        description=(
            "Send a message into ANOTHER session as its next user input. Forge records "
            "your session as the sender (name, id, node) and starts the text the other "
            "model receives with that, so say why, not who, in the content. "
            "Reuse the same request_id when retrying so it is never delivered twice (one "
            "is generated and returned if you omit it); check delivery with message_status. "
            "A 409 'not delivered' means exactly that: the session is starting, stopping or "
            "unreachable, and the same request_id may be sent again. "
            "Who you can reach: any session of your owner on your own Forge node; on "
            "another node of your Guild, only your parent session and the sessions of your "
            "own project (your node relays it). Anything else is refused with the reason; "
            "a cross-node delivery's status is in this call's answer."
        ),
        input_schema=_object(
            {
                "session_id": _SESSION_ID_SCHEMA,
                "instance_id": _INSTANCE_ID_SCHEMA,
                "content": {"type": "string", "minLength": 1},
                "request_id": _REQUEST_ID_SCHEMA,
            },
            required=("session_id", "content"),
        ),
        args_model=_SendMessageArgs,
        grant=ForgeMcpGrant.MESSAGE,
    ),
    ToolSpec(
        name="message_status",
        description=(
            "Delivery status of a message sent with send_message (accepted, pending, "
            "delivered or failed). Delivered means the agent received it, not that it "
            "acted on it."
        ),
        input_schema=_object(
            {
                "session_id": _SESSION_ID_SCHEMA,
                "instance_id": _INSTANCE_ID_SCHEMA,
                "request_id": _REQUEST_ID_SCHEMA,
            },
            required=("session_id", "request_id"),
        ),
        args_model=_MessageStatusArgs,
        grant=ForgeMcpGrant.MESSAGE,
    ),
    ToolSpec(
        name="create_session",
        description=(
            "Create and start a new Forge session. Returns its launch state — creation is "
            "not completion; follow it with get_session and session_transcript. Give "
            "either repo (+branch) or an absolute local_path as the workspace. When you "
            "belong to a Forge project, the new session joins it as your worker (you are "
            "its parent) unless you pass standalone, another project_id or a parent."
        ),
        input_schema=_object(
            {
                "name": {
                    "type": "string",
                    "description": "Lowercase RFC 1123 label (a-z, 0-9, hyphens), max 63.",
                },
                "initial_prompt": {"type": "string", "description": "The first user message."},
                "model": {"type": "string"},
                "definition": {
                    "type": "string",
                    "description": "Session definition, e.g. skuldClaude or skuldCodex.",
                },
                "launch_spec": {"type": "string"},
                "repo": {"type": "string"},
                "branch": {"type": "string"},
                "local_path": {"type": "string"},
                "system_prompt": {"type": "string"},
                "project_id": {
                    "type": "string",
                    "description": "Project to join. Defaults to your own project.",
                },
                "role": {
                    "type": "string",
                    "description": "Project role, default worker (coordinator for a new lead).",
                },
                "parent_session_id": {
                    "type": "string",
                    "description": "Coordinator of the new session. Defaults to you.",
                },
                "parent_instance_id": {"type": "string"},
                "objective": {
                    "type": "string",
                    "description": "The assignment, recorded with the session's membership.",
                },
                "standalone": {
                    "type": "boolean",
                    "default": False,
                    "description": "Create an independent session outside any project.",
                },
            },
            required=("name",),
        ),
        args_model=_CreateSessionArgs,
        grant=ForgeMcpGrant.LIFECYCLE,
    ),
    ToolSpec(
        name="start_session",
        description="Start (or resume) a stopped Forge session.",
        input_schema=_object(
            {"session_id": _SESSION_ID_SCHEMA, "instance_id": _INSTANCE_ID_SCHEMA},
            required=("session_id",),
        ),
        args_model=_SessionRef,
        grant=ForgeMcpGrant.LIFECYCLE,
    ),
    ToolSpec(
        name="stop_session",
        description="Stop another Forge session. Its workspace and transcript are kept.",
        input_schema=_object(
            {"session_id": _SESSION_ID_SCHEMA, "instance_id": _INSTANCE_ID_SCHEMA},
            required=("session_id",),
        ),
        args_model=_SessionRef,
        grant=ForgeMcpGrant.LIFECYCLE,
    ),
)

TOOL_NAMES: tuple[str, ...] = tuple(spec.name for spec in TOOL_SPECS)

#: ``notify`` as the Forge-hosted HTTP endpoint serves it (direct feed submit).
FEED_NOTIFY_SPEC = ToolSpec(
    name="notify",
    description=_FEED_NOTIFY_DESCRIPTION,
    input_schema=_FEED_NOTIFY_SCHEMA,
    args_model=_FeedNotifyArgs,
)


#: Tools that write the caller's own durable transcript, so only a session's own broker
#: (transcript mode) can serve them.
TRANSCRIPT_ONLY_TOOLS = frozenset({"report_artifact"})


def _specs_for(mode: ForgeMcpNotifyMode) -> tuple[ToolSpec, ...]:
    if mode is ForgeMcpNotifyMode.TRANSCRIPT:
        return TOOL_SPECS
    return tuple(
        FEED_NOTIFY_SPEC if spec.name == "notify" else spec
        for spec in TOOL_SPECS
        if spec.name not in TRANSCRIPT_ONLY_TOOLS
    )


# --------------------------------------------------------------------------- projections


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)] + _TRUNCATION_MARK


def _session_summary(raw: dict[str, Any]) -> dict[str, Any]:
    """The fields a model needs to reason about a session; endpoints and tokens are dropped."""
    source = raw.get("source") if isinstance(raw.get("source"), dict) else {}
    coordination = raw.get("coordination") if isinstance(raw.get("coordination"), dict) else {}
    summary = {
        "id": raw.get("id"),
        "instance_id": raw.get("instance_id"),
        "instance_name": raw.get("instance_name"),
        "name": raw.get("name"),
        "status": raw.get("status"),
        "activity_state": raw.get("activity_state"),
        "activity_state_since": raw.get("activity_state_since"),
        "needs_attention": raw.get("needs_attention"),
        "model": raw.get("model"),
        "workload_type": raw.get("workload_type"),
        "project_id": coordination.get("project_id"),
        "role": coordination.get("role"),
        "parent": coordination.get("parent") or None,
        "source": {
            key: source.get(key)
            for key in ("type", "repo", "branch", "local_path")
            if source.get(key)
        },
        "created_at": raw.get("created_at"),
        "last_active": raw.get("last_active"),
        "message_count": raw.get("message_count"),
        "error": raw.get("error"),
        "short_description": raw.get("short_description"),
        "description": raw.get("description"),
        "short_description_updated_at": raw.get("short_description_updated_at"),
        "description_updated_at": raw.get("description_updated_at"),
        "last_work_at": raw.get("last_work_at"),
        "tool_open": raw.get("tool_open") or None,
    }
    return {key: value for key, value in summary.items() if value not in (None, {}, "")}


def _turn_summary(turn: dict[str, Any], *, max_chars: int) -> dict[str, Any]:
    parts = turn.get("parts") if isinstance(turn.get("parts"), list) else []
    tools = [
        str(part.get("name"))
        for part in parts
        if isinstance(part, dict) and part.get("type") == "tool_use" and part.get("name")
    ]
    summary: dict[str, Any] = {
        "id": turn.get("id"),
        "role": turn.get("role"),
        "created_at": turn.get("created_at"),
        "content": _truncate(str(turn.get("content") or ""), max_chars),
    }
    if tools:
        summary["tools"] = tools
    return summary


def _notification_summary(raw: dict[str, Any], *, max_body_chars: int) -> dict[str, Any]:
    keys = (
        "id",
        "seq",
        "session_id",
        "session_name",
        "instance_id",
        "kind",
        "severity",
        "source",
        "title",
        "links",
        "image_state",
        "image_error",
        "speak",
        "created_at",
        "read",
        "correlation_id",
        "resolved_at",
        "resolved_by_notification_id",
        "stale",
    )
    summary = {key: raw.get(key) for key in keys if raw.get(key) is not None}
    body = str(raw.get("body") or "")
    if body:
        summary["body"] = _truncate(body, max_body_chars)
    return summary


def _forge_error_text(tool: str, exc: ForgeApiError) -> str:
    if exc.status is None:
        return f"{tool} failed: Forge is unreachable ({exc.detail}). Try again later."
    return f"{tool} failed: Forge answered {exc.status}: {exc.detail}"


def _forge_error(exc: ForgeApiError) -> dict[str, Any]:
    """The refusal as data, so a CLI can exit with Forge's status and code (LEX-3058)."""
    return {"error": {"status": exc.status, "code": exc.code, "detail": exc.detail}}


def _validation_error(exc: ValidationError) -> dict[str, Any]:
    return {
        "error": {
            "status": VALIDATION_ERROR_STATUS,
            "code": VALIDATION_ERROR_CODE,
            "fields": [
                {
                    "field": ".".join(str(loc) for loc in error["loc"]) or "arguments",
                    "message": error["msg"],
                }
                for error in exc.errors()
            ],
        }
    }


#: Tools whose refusals also come as data (``structuredContent.error``), for the
#: forge-notify and present-file --notify commands. Only these: a client that reads
#: ``structuredContent`` before the text keeps every other tool's guidance text.
STRUCTURED_ERROR_TOOLS = frozenset({"notify"})


def _refusal(tool: str, text: str, error: dict[str, Any]) -> ToolResult:
    if tool not in STRUCTURED_ERROR_TOOLS:
        return ToolResult.error(text)
    # The text rides along, so a client that shows only the structure still shows it.
    return ToolResult.error(text, structured={"error": {**error["error"], "message": text}})


def _validation_text(tool: str, exc: ValidationError) -> str:
    problems = "; ".join(
        f"{'.'.join(str(loc) for loc in error['loc']) or 'arguments'}: {error['msg']}"
        for error in exc.errors()
    )
    return f"Invalid arguments for {tool}: {problems}"


# --------------------------------------------------------------------------- dispatch


class ForgeMcpToolbox:
    """Lists and runs the Forge MCP tools against a :class:`ForgeClient` and a host."""

    def __init__(
        self,
        *,
        client: ForgeClient,
        host: ForgeMcpHost,
        grants: Iterable[ForgeMcpGrant | str],
        limits: ForgeMcpLimits,
        notify_mode: ForgeMcpNotifyMode = ForgeMcpNotifyMode.TRANSCRIPT,
    ) -> None:
        self._client = client
        self._host = host
        self._grants = frozenset(ForgeMcpGrant(grant) for grant in grants)
        self._limits = limits
        self._tool_specs = _specs_for(notify_mode)
        self._specs = {spec.name: spec for spec in self._tool_specs}
        notify = self._notify if notify_mode is ForgeMcpNotifyMode.TRANSCRIPT else self._feed_notify
        self._handlers: dict[str, Callable[[Any], Awaitable[ToolResult]]] = {
            "environment": self._environment,
            "notify": notify,
            "describe_session": self._describe_session,
            "set_session_icon": self._set_session_icon,
            "report_artifact": self._report_artifact,
            "list_notifications": self._list_notifications,
            "list_sessions": self._list_sessions,
            "get_session": self._get_session,
            "session_transcript": self._session_transcript,
            "send_message": self._send_message,
            "message_status": self._message_status,
            "create_session": self._create_session,
            "start_session": self._start_session,
            "stop_session": self._stop_session,
        }

    @property
    def grants(self) -> frozenset[ForgeMcpGrant]:
        return self._grants

    @property
    def host(self) -> ForgeMcpHost:
        return self._host

    def list_tools(self) -> list[dict[str, Any]]:
        """Every tool, granted or not, so the model learns why a denied one fails."""
        return [spec.to_mcp() for spec in self._tool_specs]

    async def call(self, name: str, arguments: dict[str, Any] | None) -> ToolResult:
        spec = self._specs.get(name)
        if spec is None:
            raise UnknownToolError(name)
        if spec.grant is not None and spec.grant not in self._grants:
            return ToolResult.error(
                f"The {name} tool needs the '{spec.grant.value}' grant, which this session "
                "does not have. An operator can add it to the session's launch spec or "
                "session create request (forge_mcp.grants). Do not try to work around it; "
                "tell the user what you wanted to do instead."
            )
        try:
            args = spec.args_model.model_validate(arguments or {})
        except ValidationError as exc:
            return _refusal(name, _validation_text(name, exc), _validation_error(exc))
        try:
            return await self._handlers[name](args)
        except ForgeApiError as exc:
            return _refusal(name, _forge_error_text(name, exc), _forge_error(exc))

    def _ok(self, payload: dict[str, Any]) -> ToolResult:
        return ToolResult.of(payload, max_chars=self._limits.output_max_chars)

    def _refuse_self(self, session_id: str, action: str) -> ToolResult | None:
        if self._host.session_id and session_id == self._host.session_id:
            return ToolResult.error(f"{action} targets your own session; that is not allowed.")
        return None

    # -- own session

    async def _environment(self, _args: _NoArgs) -> ToolResult:
        environment = await self._host.environment()
        environment["grants"] = sorted(grant.value for grant in self._grants)
        environment["tools"] = [
            spec.name
            for spec in self._tool_specs
            if spec.grant is None or spec.grant in self._grants
        ]
        return self._ok(environment)

    async def _notify(self, args: _NotifyArgs) -> ToolResult:
        linted = lint_question(
            NotificationDraft.model_validate(args.model_dump(exclude={"idempotency_key"}))
        )
        recorded = await self._host.notify(linted.draft, idempotency_key=args.idempotency_key)
        return self._ok(_with_lint(recorded, linted))

    async def notify_storage_full(self, arguments: dict[str, Any], *, detail: str) -> ToolResult:
        """``notify`` with these arguments, sent text-only: staging its files was refused
        because the store is full (the shell shims' path, LEX-3065 r2). Validated and
        linted exactly as ``notify``; refusals come back as data, as they do there."""
        if self._handlers["notify"] != self._notify:
            return ToolResult.error(
                "a text-only storage-full send needs the session's own broker (transcript mode)"
            )
        try:
            args = _NotifyArgs.model_validate(arguments)
        except ValidationError as exc:
            return _refusal("notify", _validation_text("notify", exc), _validation_error(exc))
        linted = lint_question(
            NotificationDraft.model_validate(args.model_dump(exclude={"idempotency_key"}))
        )
        try:
            recorded = await self._host.notify_storage_full(
                linted.draft, detail=detail, idempotency_key=args.idempotency_key
            )
        except ForgeApiError as exc:
            return _refusal("notify", _forge_error_text("notify", exc), _forge_error(exc))
        return self._ok(_with_lint(recorded, linted))

    async def _feed_notify(self, args: _FeedNotifyArgs) -> ToolResult:
        session_id = args.session_id or self._host.session_id
        if not session_id:
            return ToolResult.error(
                "notify needs session_id: name the session the notification is about "
                "(its id from list_sessions)."
            )
        linted = lint_question(
            NotificationDraft.model_validate(
                args.model_dump(exclude={"idempotency_key", "session_id", "instance_id"})
            )
        )
        recorded = await self._client.submit_notification(
            session_id,
            linted.draft,
            idempotency_key=args.idempotency_key,
            instance_id=args.instance_id,
        )
        return self._ok(
            _with_lint(
                {
                    "notification_id": recorded.get("id"),
                    "seq": recorded.get("seq"),
                    "session_id": recorded.get("session_id"),
                    "source": recorded.get("source"),
                    "state": "committed",
                    "attachments": recorded.get("attachment_receipts") or [],
                },
                linted,
            )
        )

    async def _report_artifact(self, args: _ReportArtifactArgs) -> ToolResult:
        try:
            report = ArtifactReport.model_validate(args.model_dump())
        except ValidationError as exc:
            return ToolResult.error(_validation_text("report_artifact", exc))
        return self._ok(await self._host.report_artifact(report))

    async def _describe_session(self, args: _DescribeSessionArgs) -> ToolResult:
        session_id = self._host.session_id
        if not session_id:
            return ToolResult.error(
                "describe_session describes your own Forge session, and this agent is "
                "not running in one."
            )
        changes = args.changes()
        if not changes:
            return ToolResult.error(
                "describe_session needs short_description, description, or both (null clears one)."
            )
        stored = await self._client.update_description(session_id, changes)
        return self._ok(
            {
                "session_id": session_id,
                **{
                    key: stored.get(key)
                    for key in (
                        "short_description",
                        "description",
                        "short_description_updated_at",
                        "description_updated_at",
                    )
                },
            }
        )

    async def _set_session_icon(self, args: _SetSessionIconArgs) -> ToolResult:
        session_id = self._host.session_id
        if not session_id:
            return ToolResult.error(
                "set_session_icon sets your own Forge session's icon, and this agent is "
                "not running in one."
            )
        if args.clear:
            await self._client.clear_icon(session_id)
            return self._ok({"session_id": session_id, "icon_etag": None, "cleared": True})
        if args.path is not None:
            data = await self._host.read_icon_file(args.path)
        else:
            data = await self._host.read_presented_file(str(args.file_id))
        stored = await self._client.set_icon(session_id, data)
        return self._ok(
            {
                "session_id": session_id,
                "icon_etag": stored.get("icon_etag"),
                "size": stored.get("size"),
            }
        )

    # -- reads

    async def _list_notifications(self, args: _ListNotificationsArgs) -> ToolResult:
        limit = self._limits.clamp_list(args.limit)
        params: dict[str, str] = {"limit": str(limit)}
        if args.before is not None:
            params["before"] = str(args.before)
        if args.after is not None:
            params["after"] = str(args.after)
        if args.kinds:
            params["kind"] = ",".join(kind.value for kind in args.kinds)
        if args.min_severity is not None:
            params["min_severity"] = args.min_severity.value
        if args.sources:
            params["source"] = ",".join(source.value for source in args.sources)
        if args.session_id:
            params["session_id"] = args.session_id
        if args.project_id:
            params["project_id"] = args.project_id
        if args.unread is not None:
            params["unread"] = "true" if args.unread else "false"
        if args.unresolved is not None:
            params["unresolved"] = "true" if args.unresolved else "false"
        page = await self._client.list_notifications(params)
        items = page.get("items") if isinstance(page.get("items"), list) else []
        body_chars = self._limits.transcript_turn_max_chars
        payload = {
            "items": [
                _notification_summary(item, max_body_chars=body_chars)
                for item in items[:limit]
                if isinstance(item, dict)
            ],
            "next_before": page.get("next_before"),
            "head_seq": page.get("head_seq"),
            "unread_count": page.get("unread_count"),
        }
        return self._ok(payload)

    async def _list_sessions(self, args: _ListSessionsArgs) -> ToolResult:
        limit = self._limits.clamp_list(args.limit)
        params = {"scope": args.scope}
        if args.status:
            params["status"] = args.status
        if args.project_id:
            params["project_id"] = args.project_id
        if args.role:
            params["role"] = args.role
        if args.parent_session_id:
            params["parent_session_id"] = args.parent_session_id
        if args.include_archived:
            params["include_archived"] = "true"
        sessions = await self._client.list_sessions(params)
        summaries = [_session_summary(s) for s in sessions if isinstance(s, dict)]
        return self._ok(
            {
                "total": len(summaries),
                "returned": min(len(summaries), limit),
                "sessions": summaries[:limit],
            }
        )

    async def _get_session(self, args: _SessionRef) -> ToolResult:
        session = await self._client.get_session(args.session_id, instance_id=args.instance_id)
        return self._ok({"session": _session_summary(session)})

    async def _session_transcript(self, args: _TranscriptArgs) -> ToolResult:
        turns = self._limits.clamp_turns(args.turns)
        page = await self._client.get_conversation(
            args.session_id, turns=turns, instance_id=args.instance_id
        )
        raw_turns = page.get("turns") if isinstance(page.get("turns"), list) else []
        max_chars = self._limits.transcript_turn_max_chars
        tail = [
            _turn_summary(turn, max_chars=max_chars)
            for turn in raw_turns[-turns:]
            if isinstance(turn, dict) and not turn.get("in_progress")
        ]
        return self._ok(
            {
                "session_id": args.session_id,
                "total_turns": page.get("total_turns", len(raw_turns)),
                "turns": tail,
            }
        )

    # -- granted: message

    async def _send_message(self, args: _SendMessageArgs) -> ToolResult:
        refused = self._refuse_self(args.session_id, "send_message")
        if refused is not None:
            return refused
        request_id = args.request_id or f"{_MCP_REQUEST_ID_PREFIX}{uuid.uuid4().hex}"
        result = await self._client.send_message(
            args.session_id,
            content=args.content,
            request_id=request_id,
            instance_id=args.instance_id,
        )
        return self._ok(
            {
                "session_id": args.session_id,
                "request_id": request_id,
                "status": result.get("status"),
                "delivery": result.get("delivery"),
            }
        )

    async def _message_status(self, args: _MessageStatusArgs) -> ToolResult:
        status = await self._client.get_message_delivery(
            args.session_id, request_id=args.request_id, instance_id=args.instance_id
        )
        return self._ok({"session_id": args.session_id, "delivery": status})

    # -- granted: lifecycle

    async def _create_session(self, args: _CreateSessionArgs) -> ToolResult:
        if args.repo and args.local_path:
            return ToolResult.error("create_session takes repo or local_path, not both.")
        body: dict[str, Any] = {"name": args.name}
        for key in ("initial_prompt", "model", "system_prompt", "definition", "launch_spec"):
            value = getattr(args, key)
            if value:
                body[key] = value
        if args.repo:
            body["source"] = {"type": "git", "repo": args.repo}
            if args.branch:
                body["source"]["branch"] = args.branch
        if args.local_path:
            body["source"] = {"type": "local_mount", "local_path": args.local_path}
        coordination = await self._launch_coordination(args)
        if coordination is not None:
            body["coordination"] = coordination
        created = await self._client.create_session(body)
        return self._ok({"session": _session_summary(created)})

    async def _launch_coordination(self, args: _CreateSessionArgs) -> dict[str, Any] | None:
        """Project membership for a new session: explicit fields, else "my worker"."""
        if args.standalone:
            return None
        caller = await self._own_membership()
        project_id = args.project_id or (caller or {}).get("project_id")
        if not project_id:
            return None
        coordination: dict[str, Any] = {"project_id": project_id, "role": args.role or "worker"}
        if args.objective:
            coordination["objective"] = args.objective
        if args.parent_session_id:
            parent_instance = args.parent_instance_id or (caller or {}).get("instance_id")
            if parent_instance:
                coordination["parent"] = {
                    "instance_id": parent_instance,
                    "session_id": args.parent_session_id,
                }
        elif caller and caller.get("project_id") == project_id and caller.get("instance_id"):
            coordination["parent"] = {
                "instance_id": caller["instance_id"],
                "session_id": caller["session_id"],
            }
        return coordination

    async def _own_membership(self) -> dict[str, Any] | None:
        session_id = self._host.session_id
        if not session_id:
            return None
        try:
            own = await self._client.get_session(session_id, instance_id=None)
        except ForgeApiError:
            return None
        coordination = own.get("coordination") if isinstance(own, dict) else None
        if not isinstance(coordination, dict):
            return {"session_id": session_id, "instance_id": own.get("instance_id")}
        return {
            "session_id": session_id,
            "instance_id": own.get("instance_id"),
            "project_id": coordination.get("project_id"),
        }

    async def _start_session(self, args: _SessionRef) -> ToolResult:
        started = await self._client.start_session(args.session_id, instance_id=args.instance_id)
        return self._ok({"session": _session_summary(started)})

    async def _stop_session(self, args: _SessionRef) -> ToolResult:
        refused = self._refuse_self(args.session_id, "stop_session")
        if refused is not None:
            return refused
        stopped = await self._client.stop_session(args.session_id, instance_id=args.instance_id)
        return self._ok({"session": _session_summary(stopped)})
