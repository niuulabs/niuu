"""One entry per message Forge is asked to send to a session (P-35).

Written just before the message leaves, completed with what became of it. Whether a message
runs is decided by the delivery claims alone; nothing reads an entry to decide that.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from niuu.domain.message_sender import SUB_KIND_AUTOMATION, SUB_KIND_SESSION

#: How Forge knows the sender: its session credential, the home node that relays it, the
#: caller's own word, or the shape of the request id. ``answer`` is a question card's.
SenderProof = Literal["credential", "relay", "named", "inferred", "answer"]

#: ``unknown`` until Forge has an answer, and whenever its answer says it does not know.
#: ``delivered`` means put into the session, not read.
Outcome = Literal["unknown", "delivered", "pending", "refused"]

#: Senders whose text is kept. The owner's own words, and those of a sender nobody named (who
#: may be the owner), stay in the conversation only.
_KEPT_TEXTS = frozenset({SUB_KIND_SESSION, SUB_KIND_AUTOMATION})

_REASONS = {403: "not_allowed", 404: "session_not_found"}
#: Forge's own refusals to say what happened.
_UNCERTAIN_CODES = frozenset({"message_unconfirmed", "message_claim_unavailable"})
#: The codes an entry may name. Any other could be the message itself, sent back.
_CODES = _UNCERTAIN_CODES | {
    "forbidden",
    "human_input_only",
    "internal_error",
    "invalid_sender",
    "malformed_message",
    "message_not_taken",
    "native_control_pending",
    "no_active_endpoint",
    "request_id_conflict",
    "session_starting",
    "session_stopping",
    "session_unreachable",
    "user_delivery_failed",
}


def keeps_text(sender: dict[str, Any]) -> bool:
    return sender.get("sub_kind") in _KEPT_TEXTS


@dataclass(frozen=True)
class MessageEntry:
    session_id: UUID
    sender: dict[str, Any]
    sender_proof: SenderProof
    request_id: str
    #: ``None`` when the text is not kept.
    body: str | None = None
    session_name: str | None = None
    session_owner: str | None = None
    session_host: str | None = None

    @property
    def sender_session_id(self) -> UUID | None:
        if self.sender.get("sub_kind") != SUB_KIND_SESSION:
            return None
        return UUID(self.sender["id"])


@dataclass(frozen=True)
class MessageOutcome:
    outcome: Outcome
    answer_status: int | None = None
    #: A code, never a sentence: an error's own words can quote the message.
    reason: str | None = None


NO_OUTCOME = MessageOutcome("unknown")


def new_entry_id() -> str:
    return f"msg_{uuid4().hex}"


def outcome_of(
    status: int,
    *,
    said: str | None = None,
    delivery: str | None = None,
    code: str | None = None,
    elsewhere: bool = False,
) -> MessageOutcome:
    """What an answer says about its message.

    ``said`` and ``delivery`` are the answer's own ``status`` and ``delivery`` fields.
    ``elsewhere``: the message left for another machine, where a server error can come from
    anything on the way.
    """
    if status < 400:
        if (status, said) == (200, "delivered") and delivery not in ("pending", "failed"):
            return MessageOutcome("delivered", status)
        if (status, said) == (202, "pending") and delivery in (None, "pending"):
            return MessageOutcome("pending", status)
        return MessageOutcome("unknown", status)
    reason = code if code in _CODES else _REASONS.get(status, "not_accepted")
    if code in _UNCERTAIN_CODES or (elsewhere and status >= 500):
        return MessageOutcome("unknown", status, reason)
    return MessageOutcome("refused", status, reason)


@dataclass(frozen=True)
class LogQuery:
    """What a reader looks for; everything given has to fit."""

    #: Part of a name, a whole session id, or a kind of sender such as ``user``.
    sender: str = ""
    recipient: str = ""
    #: Each has to be somewhere in the text.
    words: tuple[str, ...] = ()
    since: datetime | None = None
    until: datetime | None = None
    #: Go on after this entry, towards older ones.
    after: tuple[datetime, str] | None = None


@dataclass(frozen=True)
class KeptEntry:
    id: str
    sent_at: datetime
    entry: MessageEntry
    outcome: MessageOutcome
    outcome_at: datetime | None
    #: Where a ``pending`` message ended by now, from its delivery claim if that still exists.
    later: str | None = None


@dataclass(frozen=True)
class LogPage:
    entries: tuple[KeptEntry, ...]
    #: More entries fit, older than the last one here.
    more: bool = False
    #: The search ran out of time; everything newer than this was searched.
    searched_back_to: datetime | None = None
    #: The oldest entry of all.
    first_at: datetime | None = None
