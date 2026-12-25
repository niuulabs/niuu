"""Forge notification service: projection, the reader feed, watermarks and rules.

Producers never write the feed directly. A notification is *projected* from a
durable source (a stored session-log row, a needs-input transition, or a direct
submit carrying an idempotency key) into ``forge_notifications`` together with
its scheduled deliveries (and a pending image copy when it carries an image), in
one transaction. Only newly inserted rows are then broadcast as
``session_notification``, so producer retries never duplicate a row, a delivery or
a live event. A new row with an image is broadcast by the image worker once its
image settles (:mod:`volundr.domain.services.notification_images`).
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from niuu.domain.guild_membership import GuildInstance
from niuu.domain.models import IntegrationType, Principal
from niuu.domain.notifications import (
    AGENT_KINDS,
    MAX_BODY_CHARS,
    MAX_TITLE_CHARS,
    NotificationAttachmentRef,
    NotificationDraft,
    NotificationKind,
    NotificationLink,
    NotificationSeverity,
    NotificationSource,
    QuestionAction,
    draft_from_log_payload,
    notification_id,
    parse_question_ref,
    question_ref,
    summarize_reply,
    turn_dedupe_key,
)
from niuu.domain.person_question import ASKED_PERSON_KEY, PERSON_QUESTION_ID_KEY
from volundr.domain.models import (
    ResidentRuntime,
    Session,
    SessionLogEntry,
)
from volundr.domain.notification_ports import (
    NotificationDeliveryRepository,
    NotificationImageRenderer,
    NotificationImageRepository,
    NotificationImageScheduler,
    NotificationRecorder,
    NotificationRepository,
    NotificationRuleRepository,
    NotificationThumbnailRepository,
    NotificationThumbnailScheduler,
)
from volundr.domain.notifications import (
    COPY_OF_KEY,
    INTEGRATION_SINK,
    MEMORY_PROPOSAL_KEY,
    PARTICIPANT_INVITATION_KEY,
    RESIDENT_ID_KEY,
    RESIDENT_SESSION_ID_KEY,
    AttachmentThumbContent,
    Notification,
    NotificationAttachment,
    NotificationAttachmentError,
    NotificationCandidate,
    NotificationDelivery,
    NotificationDeliveryFeed,
    NotificationFeed,
    NotificationImageContent,
    NotificationImageError,
    NotificationImageState,
    NotificationImageVariant,
    NotificationNotFoundError,
    NotificationNotSpokenError,
    NotificationQuery,
    NotificationReadState,
    NotificationRule,
    NotificationRuleSpec,
    NotificationScope,
    NotificationSentTextOnlyError,
    NotificationSinkInfo,
    NotificationThumbState,
    NotificationValidationError,
    asks_for_approver,
    attention_push_rule,
    initial_thumb_state,
)
from volundr.domain.ports import EventBroadcaster, IntegrationRepository
from volundr.domain.push import APNS_MAX_COLLAPSE_ID_BYTES
from volundr.domain.question_ports import QuestionRepository
from volundr.domain.questions import (
    ANSWERED_RESOLUTION,
    SETTLED_IN_SESSION_RESOLUTION,
    AnsweredBy,
    NotAQuestionError,
    QuestionAnswer,
    QuestionAnsweredError,
    QuestionClosedError,
    QuestionRecord,
    QuestionState,
)
from volundr.domain.services.notification_attachments import (
    CODE_STORAGE_FULL,
    CODE_UNAVAILABLE,
    NotificationAttachmentResolver,
    StagedAttachments,
    legacy_attachment_refs,
)
from volundr.domain.services.notification_images import notification_event
from volundr.domain.services.room_grants import RoomGrantSource
from volundr.domain.session_participants import SessionParticipant
from volundr.domain.session_read_state import is_final_output
from volundr.domain.standby_links import StandbyImageLinks, StandbyLinkError

logger = logging.getLogger(__name__)

#: ``about_question`` actions that close a question (LEX-1932).
_CLOSING_ACTIONS = frozenset({QuestionAction.RESOLVED.value, QuestionAction.WITHDRAWN.value})


class QuestionStoreUnavailableError(Exception):
    """This node was wired without question state (LEX-1932)."""


def _same_answer(
    record: QuestionRecord, request_id: str, content: str, device: AnsweredBy
) -> QuestionRecord:
    """``record`` when it holds this very answer; else why a new one is refused.

    A retry repeats the answer exactly: the same ``request_id`` with other text or from
    another device is a second answer, refused like any other.
    """
    if record.state.closed:
        raise QuestionClosedError(record)
    answer = record.answer
    if (
        answer is None
        or answer.request_id != request_id
        or answer.content != content
        or answer.device != device
    ):
        raise QuestionAnsweredError(record)
    return record


EngineResolver = Callable[[Session], str | None]


def engine_resolver_for(
    cli_types: Mapping[str, str | None], default_definition: str
) -> EngineResolver:
    """Map a session to its engine through its session definition's broker CLI type.

    ``cli_types`` maps a session-definition key to ``defaults.broker.cliType``
    (``claude``, ``codex-ws``, ``grok`` ...). The engine is the CLI family, so
    ``codex-ws`` is reported as ``codex``. Sessions persisted before definitions
    were recorded ran on the default definition.
    """

    def resolve(session: Session) -> str | None:
        cli_type = cli_types.get(session.session_definition or default_definition)
        if not cli_type:
            return None
        return cli_type.split("-", 1)[0]

    return resolve


@dataclass(frozen=True)
class _SessionContext:
    """Who a notification belongs to and what it is about.

    ``session_id`` is null for a resident's notification: it is anchored by
    ``anchor`` (the resident and its channel) instead.
    """

    session_id: UUID | None
    session_name: str
    owner_id: str
    tenant_id: str | None
    project_id: str | None
    engine: str | None
    model: str | None
    anchor: dict[str, str] = field(default_factory=dict)


def _bounded(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(limit - 1, 0)].rstrip() + "…"


#: Body of an attention item whose request carries no prompt (it is also the push body).
_DEFAULT_ATTENTION_PROMPTS = {
    "question": "The agent is asking you a question",
    "confirmation": "The agent needs your confirmation",
    "permission": "The agent needs permission to continue",
}
_DEFAULT_ATTENTION_PROMPT = "The agent needs your attention"


def attention_dedupe_key(session_id: UUID, state_since: datetime, request_id: str) -> str:
    """Dedupe key for one needs-input request.

    ``attention:{session_id}:{state_since ISO}``, suffixed with the pending
    ``request_id`` when the broker reports one: a second question raised while the
    session is still awaiting input keeps the same ``state_since`` and must not be
    swallowed as a duplicate of the first.
    """
    key = f"attention:{session_id}:{state_since.isoformat()}"
    if not request_id:
        return key
    return f"{key}:{request_id}"


def submit_dedupe_key(session_id: UUID | None, principal_id: str, idempotency_key: str) -> str:
    return f"submit:{session_id or '-'}:{principal_id}:{idempotency_key}"


def person_question_dedupe_key(session_id: UUID, question_id: str) -> str:
    """Dedupe key of the notification for one question put to one person."""
    return f"person-question:{session_id}:{question_id}"


def memory_proposal_dedupe_key(proposal_id: str) -> str:
    """Dedupe key of the notification for one memory proposal waiting for its deciders."""
    return f"memory-proposal:{proposal_id}"


def participant_invitation_dedupe_key(session_id: UUID, user_id: str, invited_at: datetime) -> str:
    """Dedupe key of the notification for one invitation of one person to one session.

    Stamped with the grant's own time, so inviting someone again after they declined or
    were removed is a new invitation and tells them again.
    """
    return f"participant-invite:{session_id}:{user_id}:{invited_at.isoformat()}"


def _resident_anchor(resident_id: UUID, resident_session_id: UUID | None) -> str:
    return f"{resident_id}:{resident_session_id or 'room'}"


def resident_attention_dedupe_key(
    resident_id: UUID, resident_session_id: UUID | None, request_id: str
) -> str:
    """Dedupe key for one request a resident waits on its owner for.

    ``resident-attention:{resident}:{channel or 'room'}:{request_id}``. The resident
    names the request, so a re-published question stays one notification and its
    answer retires exactly that one.
    """
    if not request_id:
        raise ValueError("A resident attention request needs a request_id")
    return f"resident-attention:{_resident_anchor(resident_id, resident_session_id)}:{request_id}"


def resident_notify_dedupe_key(
    resident_id: UUID, resident_session_id: UUID | None, idempotency_key: str
) -> str:
    """Dedupe key for a notification a resident's agent sent on purpose."""
    if not idempotency_key:
        raise ValueError("A resident notification needs an idempotency_key")
    return f"resident-notify:{_resident_anchor(resident_id, resident_session_id)}:{idempotency_key}"


@dataclass
class SpeakReportStats:
    """Spoken reports since start (LEX-3067), for ``/health``."""

    reports: int = 0
    duplicates: int = 0
    refused: int = 0


class NotificationService(NotificationRecorder):
    """Projects, stores and serves Forge notifications."""

    def __init__(
        self,
        repository: NotificationRepository,
        rule_repository: NotificationRuleRepository,
        delivery_repository: NotificationDeliveryRepository,
        *,
        image_repository: NotificationImageRepository,
        image_scheduler: NotificationImageScheduler,
        image_renderer: NotificationImageRenderer | None = None,
        standby_links: StandbyImageLinks | None = None,
        standby_cache_entries: int = 0,
        broadcaster: EventBroadcaster | None = None,
        reply_ready_enabled: bool,
        reply_title_chars: int,
        reply_body_chars: int,
        sinks: list[NotificationSinkInfo],
        stale_after_seconds: float | None = None,
        engine_resolver: EngineResolver | None = None,
        integration_repository: IntegrationRepository | None = None,
        attention_retire_page_size: int = 200,
        guild_instance: GuildInstance | None = None,
        room_grants: RoomGrantSource | None = None,
        questions: QuestionRepository | None = None,
        question_host: str = "",
        attachments_enabled: bool = True,
        attachments: NotificationAttachmentResolver | None = None,
        thumbnails: NotificationThumbnailRepository | None = None,
        thumbnail_scheduler: NotificationThumbnailScheduler | None = None,
        spoken_max_skew_seconds: float = 60.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if attention_retire_page_size < 1:
            raise ValueError("attention_retire_page_size must be positive")
        if stale_after_seconds is not None and stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be positive")
        self._stale_after = (
            timedelta(seconds=stale_after_seconds) if stale_after_seconds is not None else None
        )
        self._attention_retire_page_size = attention_retire_page_size
        if spoken_max_skew_seconds < 0:
            raise ValueError("spoken_max_skew_seconds must not be negative")
        #: LEX-3067: how far a reported spoken time may lie outside [created, now].
        self._spoken_skew = timedelta(seconds=spoken_max_skew_seconds)
        self._clock = clock
        self.speak_stats = SpeakReportStats()
        self._repository = repository
        self._rules = rule_repository
        self._deliveries = delivery_repository
        self._images = image_repository
        self._image_scheduler = image_scheduler
        self._image_renderer = image_renderer
        if standby_links is not None and image_renderer is None:
            raise ValueError(
                "notifications.images.standby_links needs the notification image renderer"
            )
        self._standby_links = standby_links
        if standby_cache_entries < 0:
            raise ValueError("standby_cache_entries must not be negative")
        #: LEX-3052 r2: the newest StandBy renditions, so a held link (fetched again by
        #: the phone, or by anyone holding it for its 15 minutes) does not decode and
        #: resize the original on every request. Stored images never change.
        self._standby_cache: OrderedDict[UUID, NotificationImageContent] = OrderedDict()
        self._standby_cache_entries = standby_cache_entries
        self._broadcaster = broadcaster
        self._reply_ready_enabled = reply_ready_enabled
        self._reply_title_chars = reply_title_chars
        self._reply_body_chars = reply_body_chars
        self._sinks = list(sinks)
        self._engine_resolver = engine_resolver
        self._integrations = integration_repository
        self._instance_fields = guild_instance.fields() if guild_instance else {}
        # Who may answer a session's gates and questions, besides its owner: its approvers
        # (per-session grants and the roles of its project's members). ``None`` is a
        # service built without room roles; it tells only the session's owner.
        self._room_grants = room_grants
        # LEX-1932. None: this node keeps no question state (unit-test wiring); the
        # answer route then refuses with 503 and nothing records a question's state.
        self._questions = questions
        if questions is not None and not question_host:
            raise ValueError(
                "Question state needs this Forge's host key (host_identity.host, else "
                "projects.instance_id) to name questions question:<host>:<id>"
            )
        self._question_host = question_host
        # LEX-3057. Off: the rich fields are accepted and ignored (an operator's
        # decision). On without a resolver (no presented-file store): a send with
        # attachments is refused with the remedy; old-shape sends are unchanged.
        self._attachments_enabled = attachments_enabled
        self._attachments = attachments if attachments_enabled else None
        # LEX-3062. ``thumbnails`` serves the thumbnails rendered so far; the scheduler
        # renders new ones. No scheduler: notifications.attachments.thumbnails.enabled is
        # off (an operator's decision), so new attachments are recorded with none, and
        # thumbnails already rendered stay served. A scheduler with nothing to read its
        # renders back is a wiring defect.
        if thumbnail_scheduler is not None and thumbnails is None:
            raise ValueError("a thumbnail_scheduler needs the thumbnails repository")
        self._thumbnails = thumbnails if self._attachments is not None else None
        self._thumbnail_scheduler = thumbnail_scheduler if self._thumbnails is not None else None
        longest = question_ref(question_host, UUID(int=0))
        if questions is not None and len(longest.encode("utf-8")) > APNS_MAX_COLLAPSE_ID_BYTES:
            raise ValueError(
                f"Question refs on this Forge ({longest!r}) exceed APNs' "
                f"{APNS_MAX_COLLAPSE_ID_BYTES}-byte apns-collapse-id, so phones could not "
                "replace or remove a question's alert: shorten host_identity.host"
            )

    # -- Projection --------------------------------------------------------

    def is_projectable(self, payload: dict) -> bool:
        """Cheap pre-filter: could this log frame produce a notification?"""
        if draft_from_log_payload(payload) is not None:
            return True
        return self._reply_ready_enabled and is_final_output(payload)

    async def project_log_entries(
        self, session: Session, entries: list[SessionLogEntry]
    ) -> list[Notification]:
        """Project STORED session-log rows; returns (and broadcasts) only new rows."""
        context = self._context(session)
        candidates: list[NotificationCandidate] = []
        for entry in sorted(entries, key=lambda item: item.seq):
            if entry.session_id != session.id:
                raise ValueError("Every projected log row must belong to the session")
            candidates.extend(self._candidates_for_entry(context, entry))
        return await self._record(candidates, session)

    def _candidates_for_entry(
        self, context: _SessionContext, entry: SessionLogEntry
    ) -> list[NotificationCandidate]:
        candidates: list[NotificationCandidate] = []
        parsed = draft_from_log_payload(entry.payload)
        if parsed is not None:
            turn_id, draft = parsed
            candidates.append(
                self._candidate(
                    context,
                    attachments=self._attachments_enabled,
                    dedupe_key=turn_dedupe_key(context.session_id, turn_id, draft.kind),
                    draft=draft,
                    source=NotificationSource.AGENT,
                    session_seq=entry.seq,
                    metadata={"turn_id": turn_id},
                )
            )
        if self._reply_ready_enabled and is_final_output(entry.payload):
            turn = entry.payload["turn"]
            title, body = summarize_reply(
                turn["content"],
                title_chars=self._reply_title_chars,
                body_chars=self._reply_body_chars,
            )
            draft = NotificationDraft(
                kind=NotificationKind.REPLY_READY,
                severity=NotificationSeverity.SUCCESS,
                title=title,
                body=body,
            )
            candidates.append(
                self._candidate(
                    context,
                    attachments=self._attachments_enabled,
                    dedupe_key=turn_dedupe_key(
                        context.session_id, turn["id"], NotificationKind.REPLY_READY
                    ),
                    draft=draft,
                    source=NotificationSource.SYSTEM,
                    session_seq=entry.seq,
                    metadata={"turn_id": turn["id"]},
                )
            )
        return candidates

    async def record_attention(
        self,
        session: Session,
        *,
        state_since: datetime,
        kind: str,
        prompt: str,
        request_id: str,
        urgent: bool = False,
    ) -> Notification | None:
        context = self._context(session)
        draft = NotificationDraft(
            kind=NotificationKind.ATTENTION,
            # An urgent request (one the CLI denies by itself in about two minutes)
            # says so in its title. Its severity stays warning, so the owner's quiet
            # hours still apply: the prompt fails closed, and no one should be woken
            # for a decision that has expired by the time they could answer.
            severity=NotificationSeverity.WARNING,
            title=_bounded(
                f"{context.session_name} needs your input"
                + (" now (denied by itself in about 2 minutes)" if urgent else ""),
                MAX_TITLE_CHARS,
            ),
            body=_bounded(
                prompt.strip() or _DEFAULT_ATTENTION_PROMPTS.get(kind, _DEFAULT_ATTENTION_PROMPT),
                MAX_BODY_CHARS,
            ),
        )
        candidate = self._candidate(
            context,
            attachments=self._attachments_enabled,
            dedupe_key=attention_dedupe_key(session.id, state_since, request_id),
            draft=draft,
            source=NotificationSource.SYSTEM,
            session_seq=None,
            metadata={"input_kind": kind, "request_id": request_id},
        )
        created = await self._record([candidate], session)
        return created[0] if created else None

    async def retire_attention(self, session: Session) -> int:
        """Acknowledge everyone's unread attention items once the question is settled.

        The question was put to the session's owner and to every approver who was told
        (their recipient copies); it is settled for all of them at once. Only items above
        a person's read watermark can be unread; each is marked read individually, so the
        rest of the feed's read state is untouched. Returns how many were acknowledged.
        """
        owner = session.owner_id or ""
        # LEX-1932: the session waits for nothing now, so its runtime questions are settled.
        await self._settle_runtime_questions(session)
        recipients = [owner] if owner else []
        recipients += [
            person
            for person in await self._repository.copy_recipients(session.id)
            if person != owner
        ]
        retired = 0
        for recipient in recipients:
            retired += await self._retire_attention_of(recipient, session)
        return retired

    async def _retire_attention_of(self, recipient: str, session: Session) -> int:
        after = (await self._repository.get_watermark(recipient)).read_through_seq
        retired = 0
        while True:
            page = await self._repository.list_for_session(
                session.id, after=after, limit=self._attention_retire_page_size
            )
            attention = [
                item
                for item in page
                if item.kind == NotificationKind.ATTENTION and item.owner_id == recipient
            ]
            if attention:
                already = await self._repository.read_ids(
                    recipient, [item.id for item in attention]
                )
                for item in attention:
                    if item.id not in already:
                        await self._repository.mark_read(recipient, item.id)
                        retired += 1
            if len(page) < self._attention_retire_page_size:
                return retired
            after = page[-1].seq

    async def ask_person(
        self,
        session: Session,
        *,
        addressee_id: str,
        question: str,
        question_id: str,
    ) -> tuple[Notification, bool]:
        """Tell one person a session's agent put a question to them; ``(row, created)``.

        One row, owned by the addressee and by nobody else: the question is theirs, not
        the project approvers' (the room shows it to everyone). Idempotent per question id,
        so asking again with the same ``request_id`` neither notifies nor posts twice. It
        stays open until the question is answered (:meth:`settle_person_question`).
        """
        context = replace(self._context(session), owner_id=addressee_id)
        draft = NotificationDraft(
            kind=NotificationKind.DECISION,
            severity=NotificationSeverity.WARNING,
            title=_bounded(f"{context.session_name} asks you a question", MAX_TITLE_CHARS),
            body=question,
            question=True,
        )
        candidate = self._candidate(
            context,
            dedupe_key=person_question_dedupe_key(session.id, question_id),
            draft=draft,
            source=NotificationSource.AGENT,
            session_seq=None,
            metadata={PERSON_QUESTION_ID_KEY: question_id, ASKED_PERSON_KEY: addressee_id},
        )
        created = await self._record([candidate])
        if created:
            return created[0], True
        existing = await self._repository.get(candidate.id)
        if existing is None:
            raise RuntimeError(f"Deduplicated notification {candidate.id} is not readable")
        return existing, False

    async def settle_person_question(
        self, session: Session, *, question_id: str, answered_by: str
    ) -> Notification:
        """The question was answered: its notification settles (idempotent).

        ``answered_by`` is the name of the person who answered, which may be a person
        other than the addressee (an approver). Raises
        :class:`NotificationNotFoundError` when no notification was recorded for the
        question, which means it was never put to a person through Forge.
        """
        row_id = notification_id(person_question_dedupe_key(session.id, question_id))
        notification = await self._repository.get(row_id)
        if notification is None:
            raise NotificationNotFoundError(
                f"No notification was recorded for question {question_id} of session {session.id}"
            )
        if notification.resolved:
            return notification
        changed = await self._repository.resolve(
            notification.owner_id,
            [notification.id],
            resolved_at=datetime.now(UTC),
            resolved_by=None,
            resolution=f"Answered by {answered_by}.",
        )
        for row in changed:
            await self._broadcast(row)
        return await self._repository.get(notification.id) or notification

    async def invitation_sent(
        self, session: Session, participant: SessionParticipant, *, invited_by_name: str
    ) -> None:
        """Tell the invitee they were invited into this session's chat.

        One row, owned by the invitee and nobody else (the owner knows; they invited).
        Idempotent per invitation, and open until the invitation is answered or withdrawn
        (:meth:`invitation_settled`).
        """
        context = replace(self._context(session), owner_id=participant.user_id)
        draft = NotificationDraft(
            kind=NotificationKind.DECISION,
            severity=NotificationSeverity.INFO,
            title=_bounded(
                f"{invited_by_name} invited you to {context.session_name}", MAX_TITLE_CHARS
            ),
            body=f"You can join this chat as {participant.role.value}.",
        )
        candidate = self._candidate(
            context,
            dedupe_key=participant_invitation_dedupe_key(
                session.id, participant.user_id, participant.updated_at
            ),
            draft=draft,
            source=NotificationSource.SYSTEM,
            session_seq=None,
            metadata={PARTICIPANT_INVITATION_KEY: participant.role.value},
        )
        await self._record([candidate])

    async def invitation_settled(
        self, session: Session, participant: SessionParticipant, *, resolution: str
    ) -> None:
        """The invitation was accepted, declined or withdrawn: its notification settles.

        A missing row is not an error: an invitation made before invitations were
        announced, or while this host ran without the feed, never had one.
        """
        row_id = notification_id(
            participant_invitation_dedupe_key(
                session.id, participant.user_id, participant.updated_at
            )
        )
        notification = await self._repository.get(row_id)
        if notification is None or notification.resolved:
            return
        changed = await self._repository.resolve(
            notification.owner_id,
            [notification.id],
            resolved_at=datetime.now(UTC),
            resolved_by=None,
            resolution=resolution,
        )
        for row in changed:
            await self._broadcast(row)

    # -- Memory proposals --------------------------------------------------

    async def memory_proposal_waiting(
        self,
        session: Session,
        *,
        proposal_id: str,
        project_name: str,
        title: str,
        why: str,
        deciders: list[str],
        review_url: str,
    ) -> list[str]:
        """Tell a project's deciders that a change the session proposed waits for them.

        One item for everyone who may decide it: a row for the first decider and a copy
        for each other, so deciding settles them all (:meth:`memory_proposal_decided`).
        Idempotent per proposal. Returns who was told; nobody when the project has no
        decider to tell (a tenant admin still finds it on the Review page).
        """
        people = sorted({person for person in deciders if person})
        if not people:
            return []
        context = replace(self._context(session), owner_id=people[0])
        body = title if not why else f"{title}\n{why}"
        draft = NotificationDraft(
            kind=NotificationKind.DECISION,
            severity=NotificationSeverity.INFO,
            title=_bounded(f"{project_name}: a change to its memory waits", MAX_TITLE_CHARS),
            body=_bounded(body, MAX_BODY_CHARS),
            links=[NotificationLink(label="Review", url=review_url)],
        )
        candidate = self._candidate(
            context,
            dedupe_key=memory_proposal_dedupe_key(proposal_id),
            draft=draft,
            source=NotificationSource.AGENT,
            session_seq=None,
            metadata={MEMORY_PROPOSAL_KEY: proposal_id},
        )
        if await self._repository.get(candidate.id) is not None:
            return people
        await self._record(
            [candidate, *(self._copy_for(candidate, person) for person in people[1:])]
        )
        return people

    async def memory_proposal_decided(self, proposal_id: str, *, resolution: str) -> int:
        """The proposal was decided: every decider's row settles (idempotent).

        A proposal that was never announced (the feed was off, the announcement failed,
        a person promoted it) has no row; that is not an error. Returns rows settled.
        """
        notification = await self._repository.get(
            notification_id(memory_proposal_dedupe_key(proposal_id))
        )
        if notification is None:
            return 0
        now = datetime.now(UTC)
        changed: list[Notification] = []
        if not notification.resolved:
            changed = await self._repository.resolve(
                notification.owner_id,
                [notification.id],
                resolved_at=now,
                resolved_by=None,
                resolution=resolution,
            )
        changed += await self._settle_group(
            [notification], resolved_at=now, resolved_by=None, resolution=resolution
        )
        for row in changed:
            await self._broadcast(row)
        return len(changed)

    # -- Residents ---------------------------------------------------------
    #
    # A resident (a long-lived Ravn) is not a Forge session, so its notifications
    # carry no session_id. They are anchored to the resident and, when they come
    # from one of its channels, that channel (metadata resident_id /
    # resident_session_id, on the wire as top-level fields). Ownership comes from
    # the resident's own record; everything else (dedupe, delivery scheduling, the
    # live event) is the same path a session's notification takes.

    async def record_resident_attention(
        self,
        resident: ResidentRuntime,
        *,
        resident_session_id: UUID | None,
        kind: str,
        prompt: str,
        request_id: str,
    ) -> Notification | None:
        """Record (idempotently) that ``resident`` waits for its owner on ``request_id``.

        The same ``attention`` / ``system`` item a waiting session raises, so the
        owner's "Needs-input pushes" rule delivers it. ``None`` when it was already
        recorded.
        """
        context = self._resident_context(resident, resident_session_id)
        draft = NotificationDraft(
            kind=NotificationKind.ATTENTION,
            severity=NotificationSeverity.WARNING,
            title=_bounded(f"{context.session_name} needs your input", MAX_TITLE_CHARS),
            body=_bounded(
                prompt.strip() or _DEFAULT_ATTENTION_PROMPTS.get(kind, _DEFAULT_ATTENTION_PROMPT),
                MAX_BODY_CHARS,
            ),
        )
        candidate = self._candidate(
            context,
            attachments=self._attachments_enabled,
            dedupe_key=resident_attention_dedupe_key(resident.id, resident_session_id, request_id),
            draft=draft,
            source=NotificationSource.SYSTEM,
            session_seq=None,
            metadata={"input_kind": kind, "request_id": request_id},
        )
        created = await self._record([candidate])
        return created[0] if created else None

    async def retire_resident_attention(
        self,
        resident: ResidentRuntime,
        *,
        resident_session_id: UUID | None,
        request_ids: list[str],
    ) -> int:
        """Acknowledge the owner's unread attention items for these settled requests.

        Mirrors :meth:`retire_attention`: once the resident stops waiting (its owner
        answered), its "needs your input" items must not stay unread. Each is marked
        read individually, so the rest of the owner's read state is untouched. A
        request that was never recorded has nothing to retire.
        """
        owner = resident.owner_id
        ids: list[UUID] = []
        for request_id in request_ids:
            candidate_id = notification_id(
                resident_attention_dedupe_key(resident.id, resident_session_id, request_id)
            )
            if await self._repository.get(candidate_id) is not None:
                ids.append(candidate_id)
        if not ids:
            return 0
        already = await self._repository.read_ids(owner, ids)
        retired = 0
        for item_id in ids:
            if item_id not in already:
                await self._repository.mark_read(owner, item_id)
                retired += 1
        return retired

    async def submit_for_resident(
        self,
        resident: ResidentRuntime,
        draft: NotificationDraft,
        *,
        resident_session_id: UUID | None,
        idempotency_key: str,
    ) -> tuple[Notification, bool]:
        """Record a notification the resident's agent sent on purpose (``source=agent``).

        The resident counterpart of a session submitting for itself: the same kinds
        are allowed and a retry with the same key returns the recorded notification.
        Returns ``(notification, created)``.
        """
        if draft.kind not in AGENT_KINDS:
            raise NotificationValidationError(
                f"Kind {draft.kind.value!r} is derived by Forge and cannot be submitted"
            )
        context = self._resident_context(resident, resident_session_id)
        candidate = self._candidate(
            context,
            attachments=self._attachments_enabled,
            dedupe_key=resident_notify_dedupe_key(
                resident.id, resident_session_id, idempotency_key
            ),
            draft=draft,
            source=NotificationSource.AGENT,
            session_seq=None,
            metadata={"submitted_by": f"resident:{resident.id}"},
        )
        created = await self._record([candidate])
        if created:
            return created[0], True
        existing = await self._repository.get(candidate.id)
        if existing is None:
            raise RuntimeError(f"Deduplicated notification {candidate.id} is not readable")
        return existing, False

    @staticmethod
    def _resident_context(
        resident: ResidentRuntime, resident_session_id: UUID | None
    ) -> _SessionContext:
        anchor = {RESIDENT_ID_KEY: str(resident.id)}
        if resident_session_id is not None:
            anchor[RESIDENT_SESSION_ID_KEY] = str(resident_session_id)
        return _SessionContext(
            session_id=None,
            session_name=resident.name,
            owner_id=resident.owner_id,
            tenant_id=resident.tenant_id,
            project_id=None,
            engine=resident.engine.value,
            model=resident.model or None,
            anchor=anchor,
        )

    async def submit(
        self,
        session: Session,
        principal: Principal,
        draft: NotificationDraft,
        *,
        idempotency_key: str,
        source: NotificationSource = NotificationSource.OPERATOR,
    ) -> tuple[Notification, bool]:
        """Direct submit; returns ``(notification, created)`` (False when deduped).

        ``source`` is ``agent`` when the session itself submits (with its own session
        credential); its idempotency keys then live apart from its owner's.
        """
        if draft.kind not in AGENT_KINDS:
            raise NotificationValidationError(
                f"Kind {draft.kind.value!r} is derived by Forge and cannot be submitted"
            )
        submitter = (
            principal.user_id
            if source is NotificationSource.OPERATOR
            else f"{source.value}:{principal.user_id}"
        )
        context = self._context(session)
        dedupe_key = submit_dedupe_key(session.id, submitter, idempotency_key)
        existing = await self._repository.get(notification_id(dedupe_key))
        if existing is not None:
            return existing, False
        staged: StagedAttachments | None = None
        not_stored: NotificationAttachmentError | None = None
        if self._attachments_enabled and draft.attachments:
            try:
                staged = await self.stage_attachments(session, draft.attachments)
            except NotificationAttachmentError as exc:
                if exc.code != CODE_STORAGE_FULL:
                    raise
                # Design §10: a full store sends the notification text-only, saying
                # so, and the sender still gets storage_full (LEX-3065).
                not_stored = exc
                draft = draft.text_only_storage_full()
        candidate = self._candidate(
            context,
            attachments=self._attachments_enabled,
            dedupe_key=dedupe_key,
            draft=draft,
            source=source,
            session_seq=None,
            metadata={"submitted_by": principal.user_id},
        )
        if staged is not None:
            candidate = candidate.model_copy(
                update={"attachments": staged.attachments, "attachment_refs": []}
            )
        try:
            created = await self._record([candidate], session)
        except BaseException:
            # Nothing half-written: what this send staged goes back (LEX-3057 r1).
            if staged is not None:
                await self._release(staged)
            raise
        if staged is not None:
            if created:
                self._attachments.settle(staged)
            else:
                await self._release(staged)  # a concurrent submit recorded it first
        if created:
            if not_stored is not None:
                raise NotificationSentTextOnlyError(not_stored, created[0])
            return created[0], True
        existing = await self._repository.get(candidate.id)
        if existing is None:
            raise RuntimeError(f"Deduplicated notification {candidate.id} is not readable")
        return existing, False

    async def record_system_notice(
        self,
        *,
        owner_id: str,
        tenant_id: str | None,
        draft: NotificationDraft,
        dedupe_key: str,
        sender_name: str,
        metadata: dict | None = None,
    ) -> bool:
        """Record a ``system`` notice for ``owner_id`` that belongs to no session (the
        storage watch, LEX-3065). ``dedupe_key`` makes it idempotent; returns whether
        it was recorded now (``False``: already recorded under that key)."""
        context = _SessionContext(
            session_id=None,
            session_name=sender_name,
            owner_id=owner_id,
            tenant_id=tenant_id,
            project_id=None,
            engine=None,
            model=None,
        )
        candidate = self._candidate(
            context,
            attachments=self._attachments_enabled,
            dedupe_key=dedupe_key,
            draft=draft,
            source=NotificationSource.SYSTEM,
            session_seq=None,
            metadata=dict(metadata or {}),
        )
        return bool(await self._record([candidate]))

    @property
    def attachments_enabled(self) -> bool:
        return self._attachments_enabled

    @property
    def attachment_resolver(self) -> NotificationAttachmentResolver | None:
        """The resolver keeping attachments (``None`` when off or without a store)."""
        return self._attachments

    async def stage_attachments(
        self, session: Session, refs: list[NotificationAttachmentRef]
    ) -> StagedAttachments:
        """Check, copy and pin a draft's attachments at send time (LEX-3057).

        Raises :class:`NotificationAttachmentError` (with its HTTP status and code)
        and keeps nothing new when any attachment is refused. The caller settles the
        batch once its notification is recorded or handed on (:meth:`settle_staged`).
        """
        if self._attachments is None:
            raise NotificationAttachmentError(
                "this Forge keeps no attachments: notification attachments need the "
                "durable presented-file store (presented_files.enabled with "
                "presented_files.max_total_bytes); send the notification without them",
                status=503,
                code=CODE_UNAVAILABLE,
            )
        return await self._attachments.stage(session.id, list(refs))

    def settle_staged(self, staged: StagedAttachments) -> None:
        """The staged attachments are handed on (the broker writes the turn)."""
        if self._attachments is not None:
            self._attachments.settle(staged)

    async def _release(self, staged: StagedAttachments) -> None:
        if self._attachments is None:
            return
        try:
            await self._attachments.release(staged)
        except Exception:
            logger.error(
                "could not release the attachments of a failed send; the sweep frees them",
                exc_info=True,
            )

    async def attachment_content(
        self, principal: Principal, notification_id: UUID, index: int
    ) -> tuple[NotificationAttachment, Path]:
        """One attachment and where its bytes are, for whoever may read the item."""
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows(notification.owner_id, notification.tenant_id):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        attachment = next((a for a in notification.attachments if a.index == index), None)
        if attachment is None:
            raise NotificationNotFoundError(
                f"Notification {notification_id} has no attachment {index}"
            )
        if self._attachments is None or not attachment.sha256:
            raise NotificationNotFoundError(
                f"The bytes of attachment {index} of {notification_id} are not kept here"
            )
        path = await self._attachments.pinned_path(attachment)
        if path is None:
            logger.error(
                "attachment %d of notification %s (sha256 %s) is recorded but its bytes "
                "are gone from the presented-file store",
                index,
                notification_id,
                attachment.sha256,
            )
            raise NotificationNotFoundError(
                f"The bytes of attachment {index} of {notification_id} are no longer on this Forge"
            )
        return attachment, path

    @property
    def thumbnails_enabled(self) -> bool:
        """Whether new attachments get thumbnails rendered."""
        return self._thumbnail_scheduler is not None

    async def attachment_thumb(
        self, principal: Principal, notification_id: UUID, index: int
    ) -> AttachmentThumbContent:
        """One attachment's thumbnail, for whoever may read the item (LEX-3062).

        Raises :class:`NotificationNotFoundError` unless the thumbnail is ``ready``.
        Like the attachment, it works after the session is deleted.
        """
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows(notification.owner_id, notification.tenant_id):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        attachment = next((a for a in notification.attachments if a.index == index), None)
        if attachment is None:
            raise NotificationNotFoundError(
                f"Notification {notification_id} has no attachment {index}"
            )
        content = None
        if self._thumbnails is not None and attachment.thumb_ready:
            content = await self._thumbnails.get_thumb(notification_id, index)
        if content is None:
            raise NotificationNotFoundError(
                f"Attachment {index} of notification {notification_id} has no thumbnail "
                f"(thumb_state {attachment.thumb_state.value})"
            )
        return content

    def burst_candidate(
        self,
        session: Session,
        *,
        dedupe_key: str,
        draft: NotificationDraft,
        metadata: dict,
    ) -> NotificationCandidate:
        """A ``system`` notice about ``session`` that another store commits (F1n).

        The artifact hold inserts it in its own emission transaction, then hands the
        committed row back to :meth:`broadcast_created`.
        """
        return self._candidate(
            self._context(session),
            attachments=self._attachments_enabled,
            dedupe_key=dedupe_key,
            draft=draft,
            source=NotificationSource.SYSTEM,
            session_seq=None,
            metadata=metadata,
        )

    async def broadcast_created(self, notification: Notification) -> None:
        """Broadcast a notification committed outside :meth:`_record` (post-commit)."""
        await self._broadcast(notification)

    def _context(self, session: Session) -> _SessionContext:
        coordination = session.coordination
        return _SessionContext(
            session_id=session.id,
            session_name=session.name,
            owner_id=session.owner_id or "",
            tenant_id=session.tenant_id,
            project_id=str(coordination.project_id) if coordination else None,
            engine=self._engine_resolver(session) if self._engine_resolver else None,
            model=session.effective_model or None,
        )

    @staticmethod
    def _candidate(
        context: _SessionContext,
        *,
        dedupe_key: str,
        draft: NotificationDraft,
        source: NotificationSource,
        session_seq: int | None,
        metadata: dict,
        attachments: bool = True,
    ) -> NotificationCandidate:
        # ``attachments=False``: notifications.attachments.enabled is off, so the rich
        # fields are accepted and ignored (LEX-3057).
        refs: list = []
        if not attachments:
            draft = draft.without_rich_fields()
        else:
            refs = list(draft.attachments or []) or legacy_attachment_refs(draft)
        return NotificationCandidate(
            dedupe_key=dedupe_key,
            session_id=context.session_id,
            session_seq=session_seq,
            session_name=context.session_name,
            owner_id=context.owner_id,
            tenant_id=context.tenant_id,
            project_id=context.project_id,
            kind=draft.kind,
            severity=draft.severity,
            source=source,
            title=draft.title,
            body=draft.body,
            links=draft.links,
            engine=context.engine,
            model=context.model,
            correlation_id=draft.correlation_id,
            metadata={
                **metadata,
                **context.anchor,
                **draft.question_metadata(),
                **draft.resolution_metadata(),
                **draft.rich_metadata(),
            },
            image=draft.image,
            speak=draft.speak,
            attachment_refs=refs,
        )

    async def _resolve_refs(
        self, candidate: NotificationCandidate, holds: list[str]
    ) -> NotificationCandidate:
        """Resolve the references a candidate still carries (missing ones reported)."""
        if not candidate.attachment_refs or self._attachments is None:
            return candidate
        resolved = await self._attachments.resolve_recorded(
            candidate.session_id, candidate.attachment_refs, holds=holds
        )
        return candidate.model_copy(update={"attachments": resolved, "attachment_refs": []})

    async def _resolve_new_refs(
        self, candidates: list[NotificationCandidate], holds: list[str]
    ) -> list[NotificationCandidate]:
        """Resolve the references of the candidates not recorded yet.

        A replayed projection finds its rows already recorded: their files are not
        pinned again and a missing one is not reported again.
        """
        pending = [c.id for c in candidates if c.attachment_refs]
        if not pending or self._attachments is None:
            return candidates
        known = await self._repository.existing_ids(pending)
        return [c if c.id in known else await self._resolve_refs(c, holds) for c in candidates]

    def _with_thumb_states(self, candidate: NotificationCandidate) -> NotificationCandidate:
        """Record renderable attachments as ``pending`` thumbnails (LEX-3062)."""
        if self._thumbnail_scheduler is None or not candidate.attachments:
            return candidate
        return candidate.model_copy(
            update={
                "attachments": [
                    attachment.model_copy(
                        update={
                            "thumb_state": initial_thumb_state(attachment.kind, attachment.state)
                        }
                    )
                    for attachment in candidate.attachments
                ]
            }
        )

    async def _record(
        self, candidates: list[NotificationCandidate], session: Session | None = None
    ) -> list[Notification]:
        """Record ``candidates`` (with their recipients' copies); return the originals.

        ``session`` is what the candidates are about; it decides who else is told of an
        item that asks someone to act. Copies are stored, delivered and broadcast like any
        row, but callers hear only of the originals they produced.
        """
        if not candidates:
            return []
        # The digests resolved here stay held until the projection returns, so a
        # sweep or release cannot free a pin this transaction is committing (r2).
        holds: list[str] = []
        try:
            candidates = await self._resolve_new_refs(candidates, holds)
            candidates = [self._with_thumb_states(candidate) for candidate in candidates]
            created = await self._repository.project(
                await self._with_recipients(candidates, session)
            )
        finally:
            if holds and self._attachments is not None:
                self._attachments.unhold(holds)
        images_pending = False
        for notification in created:
            if (
                notification.image is not None
                and notification.image.state is NotificationImageState.PENDING
            ):
                # Announced by the image worker once the image settles, so the live
                # event carries the stored image (or its failure) like the feed does.
                images_pending = True
                continue
            await self._broadcast(notification)
        if images_pending:
            self._image_scheduler.wake()
        if self._thumbnail_scheduler is not None and any(
            attachment.thumb_state is NotificationThumbState.PENDING
            for notification in created
            for attachment in notification.attachments
        ):
            # Rendered in the background; the notification is already recorded and
            # announced, and is announced again when a thumbnail is ready.
            self._thumbnail_scheduler.wake()
        originals = [n for n in created if n.copy_of is None]
        for notification in originals:
            await self._apply_resolutions(notification)
            await self._apply_supersedes(notification)
        return originals

    async def _with_recipients(
        self, candidates: list[NotificationCandidate], session: Session | None
    ) -> list[NotificationCandidate]:
        """Add a copy for every approver of ``session`` to each candidate that needs one.

        An item that asks someone to decide or act (:func:`asks_for_approver`) goes to
        everyone whose role may answer it: the session's owner (the candidate itself) and
        each approver, whether per-session or through the session's project. Members who
        may only watch or chat are not told, and a session with no project and no invited
        approvers tells only its owner.

        Copies are made only for an original this call is about to record: a replay of a
        producer's retry finds the original already stored and adds nobody who became an
        approver since, so an item already settled is never raised again.
        """
        if session is None or self._room_grants is None:
            return candidates
        if not any(asks_for_approver(c.kind, c.metadata) for c in candidates):
            return candidates
        approvers = (await self._room_grants.for_session(session)).approver_ids
        expanded: list[NotificationCandidate] = []
        for candidate in candidates:
            expanded.append(candidate)
            if not asks_for_approver(candidate.kind, candidate.metadata):
                continue
            if await self._repository.get(candidate.id) is not None:
                continue
            for person in sorted(approvers - {candidate.owner_id, ""}):
                expanded.append(self._copy_for(candidate, person))
        return expanded

    @staticmethod
    def _copy_for(candidate: NotificationCandidate, person: str) -> NotificationCandidate:
        """``person``'s own row of ``candidate``: same item, theirs to read and settle."""
        return candidate.model_copy(
            update={
                "dedupe_key": f"{candidate.dedupe_key}:copy:{person}",
                "owner_id": person,
                "metadata": {**candidate.metadata, COPY_OF_KEY: str(candidate.id)},
            }
        )

    async def _apply_supersedes(self, notification: Notification) -> None:
        """Announce the earlier notifications this one replaced (``supersedes``).

        The projection marked them in its own transaction: every earlier notification
        of the same owner, in the same stream, whose ``correlation_id`` is the
        ``supersedes`` value. Each is sent again on the live stream so clients grey it
        out in place.
        """
        if not notification.supersedes:
            return
        for row in await self._repository.list_superseded_by(notification.id):
            await self._broadcast(row)

    async def _apply_resolutions(self, notification: Notification) -> None:
        """Resolve what a new notification closes (LEX-1442).

        * Its ``resolves`` refs: notification ids, or correlation ids standing for
          every earlier notification of that incident (any kind).
        * A milestone with a ``correlation_id`` closes that incident's earlier
          problems: attention and error notifications and anything critical.

        Only the same owner's notifications are touched. Every row resolved is sent
        again on the live stream, so clients replace it in place.
        """
        refs = notification.metadata.get("resolves") or []
        ids: list[UUID] = []
        resolved: list[Notification] = []
        now = datetime.now(UTC)
        for ref in refs:
            try:
                ids.append(UUID(ref))
            except ValueError:
                resolved += await self._repository.resolve_correlated(
                    notification.owner_id,
                    ref,
                    before_seq=notification.seq,
                    problems_only=False,
                    resolved_at=now,
                    resolved_by=notification.id,
                )
        if ids:
            resolved += await self._repository.resolve(
                notification.owner_id,
                [i for i in ids if i != notification.id],
                resolved_at=now,
                resolved_by=notification.id,
                resolution=None,
            )
        if notification.kind is NotificationKind.MILESTONE and notification.correlation_id:
            resolved += await self._repository.resolve_correlated(
                notification.owner_id,
                notification.correlation_id,
                before_seq=notification.seq,
                problems_only=True,
                resolved_at=now,
                resolved_by=notification.id,
            )
        about = notification.metadata.get("about_question")
        if isinstance(about, Mapping) and about.get("action") in _CLOSING_ACTIONS:
            resolved += await self._close_question(notification, about)
        resolved += await self._settle_group(
            resolved, resolved_at=now, resolved_by=notification.id, resolution=None
        )
        for row in resolved:
            await self._broadcast(row)

    async def _settle_group(
        self,
        touched: list[Notification],
        *,
        resolved_at: datetime,
        resolved_by: UUID | None,
        resolution: str | None,
    ) -> list[Notification]:
        """Resolve everyone's row of each item in ``touched``; return the rows changed.

        An item that went to several people is one item: once it is decided, every
        recipient's row settles, whichever of them (or Ting, or a later notice) decided
        it. Rows already resolved keep their first resolution, so this is safe to repeat
        and finishes a group an earlier, interrupted call left half settled.
        """
        originals = {row.copy_of or row.id for row in touched}
        rows = await self._repository.list_copies(sorted(originals, key=str))
        for original_id in sorted({row.copy_of for row in touched if row.copy_of}, key=str):
            original = await self._repository.get(original_id)
            if original is not None:
                rows.append(original)
        open_by_owner: dict[str, list[UUID]] = {}
        for row in rows:
            if not row.resolved:
                open_by_owner.setdefault(row.owner_id, []).append(row.id)
        changed: list[Notification] = []
        for owner, ids in open_by_owner.items():
            changed += await self._repository.resolve(
                owner,
                ids,
                resolved_at=resolved_at,
                resolved_by=resolved_by,
                resolution=resolution,
            )
        return changed

    # -- Questions (LEX-1932) ----------------------------------------------

    @property
    def question_host(self) -> str:
        """This Forge's host key in question refs; empty without question state."""
        return self._question_host

    def question_ref(self, notification_id: UUID) -> str:
        """``question:<host>:<id>``, the ref the asking session and the app use."""
        return question_ref(self._question_host, notification_id)

    def _question_store(self) -> QuestionRepository:
        if self._questions is None:
            raise QuestionStoreUnavailableError(
                "This Forge keeps no question state: wire a QuestionRepository "
                "(migration 000129) into NotificationService"
            )
        return self._questions

    async def answer_question(
        self,
        principal: Principal,
        notification_id: UUID,
        *,
        request_id: str,
        device: AnsweredBy,
        content: str,
        answers: list[Any] | None,
        before_claim: Callable[[Notification], Awaitable[None]] | None = None,
    ) -> tuple[Notification, QuestionRecord, bool]:
        """Record the first answer to a notice question (LEX-1932).

        Returns the question's notification, its record and whether this answer is new.
        ``False`` is the same answer again (the same ``request_id``, ``content`` and
        device): the caller delivers the recorded answer again, idempotently. A
        different answer raises :class:`QuestionAnsweredError` with the first; a closed
        question raises :class:`QuestionClosedError`. A new answer resolves the
        notification ("Answered on <device>"), as the feed and older app builds expect.

        Only the question's owner answers it (a tenant admin reads the feed but does not
        answer for someone). ``before_claim`` runs once the question is known to be open,
        before anything is recorded: the caller refuses there what could never be
        delivered (no such session, not running, not the caller's), so an answer that
        cannot reach the asking session never closes the question for every device.
        """
        notification = await self._repository.get(notification_id)
        if notification is None or notification.owner_id != principal.user_id:
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        if notification.copy_of is not None:
            # An approver answers through their own copy; the question is the original's,
            # so the first answer wins whichever row it came through.
            original = await self._repository.get(notification.copy_of)
            if original is None:
                raise NotificationNotFoundError(
                    f"Notification {notification_id} is a copy of {notification.copy_of}, "
                    "which no longer exists"
                )
            notification = original
            notification_id = original.id
        if notification.metadata.get("question") is not True:
            raise NotAQuestionError(
                f"Notification {notification_id} is not a question"
                + (
                    "; a runtime question is answered on the session socket "
                    "(ask_user_answer with its request_id)"
                    if notification.input_request is not None
                    else ""
                )
            )
        if notification.session_id is None:
            raise NotAQuestionError(
                f"Notification {notification_id} has no asking session to deliver the answer to"
            )
        store = self._question_store()
        record = await store.get(notification_id)
        if record is None and notification.resolved:
            raise QuestionClosedError(None, notification.resolution or "resolved")
        if record is None:
            if before_claim is not None:
                await before_claim(notification)
            now = datetime.now(UTC)
            record, recorded = await store.claim_answer(
                notification_id=notification_id,
                owner_id=notification.owner_id,
                tenant_id=notification.tenant_id,
                session_id=notification.session_id,
                answer=QuestionAnswer(
                    request_id=request_id,
                    device=device,
                    content=content,
                    answers=answers,
                    at=now,
                ),
            )
            if recorded:
                await self._resolve_question_notice(
                    notification, ANSWERED_RESOLUTION.format(label=device.device_label), now
                )
                return notification, record, True
        return notification, _same_answer(record, request_id, content, device), False

    async def _settle_runtime_questions(self, session: Session) -> None:
        """The session waits for nothing any more: its runtime questions are settled.

        Forge sees only that the session stopped waiting (an answer on the session
        socket, an interrupt, a stop), not which, so each open runtime question is
        recorded ``resolved``, never ``answered``. Read or not, every open one is found.
        """
        if self._questions is None or not session.owner_id:
            return
        scope = NotificationScope(
            user_id=session.owner_id, tenant_id=session.tenant_id or "", is_admin=False
        )
        query = NotificationQuery(
            limit=self._attention_retire_page_size,
            session_id=session.id,
            kinds=(NotificationKind.ATTENTION,),
            sources=(NotificationSource.SYSTEM,),
            unresolved=True,
        )
        while True:
            page = await self._repository.list_feed(scope, query, read_through_seq=0)
            now = datetime.now(UTC)
            for item in page.items:
                if item.input_request is None:
                    continue
                await self._questions.close(
                    notification_id=item.id,
                    owner_id=item.owner_id,
                    tenant_id=item.tenant_id,
                    session_id=item.session_id,
                    state=QuestionState.RESOLVED,
                    at=now,
                    closed_by_notification_id=None,
                )
                await self._resolve_question_notice(item, SETTLED_IN_SESSION_RESOLUTION, now)
            if page.next_before is None:
                return
            query = replace(query, before=page.next_before)

    async def _close_question(
        self, notice: Notification, about: Mapping[str, Any]
    ) -> list[Notification]:
        """Apply ``about_question`` resolved/withdrawn from the asking session."""
        ref = about.get("id")
        parsed = parse_question_ref(ref) if isinstance(ref, str) else None
        if parsed is None:
            return []
        host, question_id = parsed
        if host != self._question_host:
            # Another Forge's question: only the Forge that recorded it holds its state,
            # and the asking session reports to that one.
            return []
        question = await self._repository.get(question_id)
        if (
            question is None
            or question.owner_id != notice.owner_id
            or question.metadata.get("question") is not True
        ):
            return []
        if question.session_id is None or question.session_id != notice.session_id:
            logger.error(
                "Not applied: about_question %s on %s came from session %s, not the asking "
                "session %s (only the asking session may close its question)",
                about.get("action"),
                ref,
                notice.session_id,
                question.session_id,
            )
            return []
        state = QuestionState(about["action"])
        record = await self._question_store().close(
            notification_id=question.id,
            owner_id=question.owner_id,
            tenant_id=question.tenant_id,
            session_id=question.session_id,
            state=state,
            at=notice.created_at,
            closed_by_notification_id=notice.id,
        )
        if record is None or question.resolved:
            return []
        return await self._repository.resolve(
            question.owner_id,
            [question.id],
            resolved_at=notice.created_at,
            resolved_by=notice.id,
            resolution=None,
        )

    async def _resolve_question_notice(
        self, notification: Notification, resolution: str, at: datetime
    ) -> None:
        if notification.resolved:
            return
        rows = await self._repository.resolve(
            notification.owner_id,
            [notification.id],
            resolved_at=at,
            resolved_by=None,
            resolution=resolution,
        )
        # The question went to the owner and to every approver told of it (their copies):
        # settled once, it is settled for all of them.
        rows += await self._settle_group(
            rows, resolved_at=at, resolved_by=None, resolution=resolution
        )
        for row in rows:
            await self._broadcast(row)

    async def question_events(
        self, principal: Principal, *, after: int, limit: int
    ) -> tuple[list[dict[str, Any]], int]:
        """The caller's question changes after ``after``, and the newest position."""
        store = self._question_store()
        scope = NotificationScope.for_principal(principal)
        events = await store.events_after(scope, after=after, limit=limit)
        head = await store.head_seq(scope)
        return [event.wire(self.question_ref(event.notification_id)) for event in events], head

    async def resolve(
        self, principal: Principal, notification_id: UUID, *, resolution: str | None
    ) -> Notification:
        """An operator resolves one notification by hand (idempotent)."""
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows_notification(notification):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        now = datetime.now(UTC)
        changed: list[Notification] = []
        if not notification.resolved:
            changed = await self._repository.resolve(
                notification.owner_id,
                [notification_id],
                resolved_at=now,
                resolved_by=None,
                resolution=resolution,
            )
        changed += await self._settle_group(
            [notification], resolved_at=now, resolved_by=None, resolution=resolution
        )
        for row in changed:
            await self._broadcast(row)
        return await self._repository.get(notification_id) or notification

    async def mark_spoken(
        self, principal: Principal, notification_id: UUID, *, spoken_at: datetime | None
    ) -> Notification:
        """A voice client reports it spoke the notification's ``speak`` (LEX-3067).

        Only the owner's own notifications, and only one that carries ``speak``. The
        first report wins: a repeat answers the stored row unchanged. ``spoken_at``
        omitted is the time the report arrived; a given one must lie within
        ``speak.spoken_max_skew_seconds`` of [the notification's creation, now], and
        one ahead of now (the allowance is for client clock drift) is stored as now. The
        changed row is sent again on the live stream so the app draws "Spoken 14:02";
        the push gateway reads it when it decides the alert (passive once spoken).
        """
        notification = await self._repository.get(notification_id)
        if notification is None or notification.owner_id != principal.user_id:
            # Another owner's notification reads as missing: its existence is not told.
            self.speak_stats.refused += 1
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        if notification.speak is None:
            self.speak_stats.refused += 1
            raise NotificationNotSpokenError(
                f"Notification {notification_id} carries no speak: there is nothing to speak"
            )
        if notification.spoken_at is not None:
            self.speak_stats.duplicates += 1
            return notification
        now = self._clock()
        at = now if spoken_at is None else spoken_at
        if at.tzinfo is None:
            self.speak_stats.refused += 1
            raise NotificationValidationError("spoken_at must carry a timezone")
        if at > now + self._spoken_skew or at < notification.created_at - self._spoken_skew:
            self.speak_stats.refused += 1
            raise NotificationValidationError(
                f"spoken_at {at.isoformat()} is outside the notification's life "
                f"({notification.created_at.isoformat()} to now, give or take "
                f"{self._spoken_skew.total_seconds():g}s: "
                "notifications.speak.spoken_max_skew_seconds); omit it to use the time "
                "the report arrives"
            )
        changed = await self._repository.mark_spoken(
            notification.owner_id, notification_id, spoken_at=min(at, now)
        )
        if changed is None:
            # A concurrent report won: answer what it stored.
            self.speak_stats.duplicates += 1
            current = await self._repository.get(notification_id)
            if current is None:
                raise NotificationNotFoundError(f"Notification not found: {notification_id}")
            return current
        self.speak_stats.reports += 1
        await self._broadcast(changed)
        return changed

    @property
    def instance_fields(self) -> dict[str, str]:
        """This node's Guild instance (``instance_id``/``_name``/``_slug``) for every
        notification it serves, so a client reading the node directly gets the same
        item shape as the Guild feed. Empty when the node belongs to no Guild."""
        return dict(self._instance_fields)

    async def _broadcast(self, notification: Notification) -> None:
        if self._broadcaster is None:
            return
        await self._broadcaster.publish(
            notification_event(notification, self._instance_fields, rich=self._attachments_enabled)
        )

    # -- Reading -----------------------------------------------------------

    async def list_feed(self, principal: Principal, query: NotificationQuery) -> NotificationFeed:
        scope = NotificationScope.for_principal(principal)
        watermark = await self._repository.get_watermark(principal.user_id)
        page = await self._repository.list_feed(
            scope, query, read_through_seq=watermark.read_through_seq
        )
        page = replace(page, items=await self._mark_stale(page.items))
        head, unread = await self._repository.feed_counts(
            scope, read_through_seq=watermark.read_through_seq
        )
        return NotificationFeed(
            items=page.items,
            next_before=page.next_before,
            head_seq=head,
            read_through_seq=watermark.read_through_seq,
            unread_count=unread,
            revision=watermark.revision,
            read_ids=await self.read_ids(principal, page.items),
        )

    async def list_delivery_feed(self, query: NotificationQuery) -> NotificationDeliveryFeed:
        """Every owner's notifications for the push gateway, each read as its owner reads it.

        Only a ``forge:notifications:deliver`` credential (or an AllowAll host, where
        every caller is everyone) reaches this; the route checks it.
        """
        if query.unread is not None:
            raise NotificationValidationError(
                "The delivery view has no single reader: filter by unread per owner instead"
            )
        scope = NotificationScope.for_delivery()
        page = await self._repository.list_feed(scope, query, read_through_seq=0)
        items = await self._mark_stale(page.items)
        head, _ = await self._repository.feed_counts(scope, read_through_seq=0)
        owners = sorted({n.owner_id for n in items})
        return NotificationDeliveryFeed(
            items=items,
            next_before=page.next_before,
            head_seq=head,
            read_ids=await self._repository.read_by_owners(items),
            owner_unread_counts=await self._repository.owner_unread_counts(owners),
        )

    async def list_for_session(
        self, principal: Principal, session_id: UUID, *, after: int, limit: int
    ) -> tuple[list[Notification], int]:
        """A session's notifications (ascending) and the reader's watermark.

        The caller has already authorized ``principal`` for the session.
        """
        watermark = await self._repository.get_watermark(principal.user_id)
        items = await self._repository.list_for_session(
            session_id, after=after, limit=limit, reader=principal.user_id
        )
        return await self._mark_stale(items), watermark.read_through_seq

    async def _mark_stale(self, items: list[Notification]) -> list[Notification]:
        """Flag alarms whose session has moved on (LEX-1442 item 4); display only."""
        if self._stale_after is None:
            return items
        cutoff = datetime.now(UTC) - self._stale_after
        candidates = [
            n
            for n in items
            if n.resolved_at is None
            and n.session_id is not None
            and n.created_at <= cutoff
            and (
                n.kind in (NotificationKind.ATTENTION, NotificationKind.ERROR)
                or n.severity is NotificationSeverity.CRITICAL
            )
        ]
        if not candidates:
            return items
        latest = await self._repository.latest_milestone_seqs(
            sorted({n.session_id for n in candidates}, key=str)
        )
        stale = {n.id for n in candidates if latest.get(n.session_id, 0) > n.seq}
        return [n.model_copy(update={"stale": True}) if n.id in stale else n for n in items]

    async def read_through_seq(self, principal: Principal) -> int:
        watermark = await self._repository.get_watermark(principal.user_id)
        return watermark.read_through_seq

    async def get_read_state(self, principal: Principal) -> NotificationReadState:
        scope = NotificationScope.for_principal(principal)
        watermark = await self._repository.get_watermark(principal.user_id)
        head, unread = await self._repository.feed_counts(
            scope, read_through_seq=watermark.read_through_seq
        )
        return NotificationReadState(
            read_through_seq=watermark.read_through_seq,
            revision=watermark.revision,
            unread_count=unread,
            head_seq=head,
        )

    async def update_read_state(
        self, principal: Principal, *, read_through_seq: int, expected_revision: int
    ) -> NotificationReadState:
        """Move the reader's watermark forward (compare-and-swap on ``revision``)."""
        scope = NotificationScope.for_principal(principal)
        current = await self._repository.get_watermark(principal.user_id)
        head, _ = await self._repository.feed_counts(
            scope, read_through_seq=current.read_through_seq
        )
        if read_through_seq > head:
            raise NotificationValidationError(
                f"Cannot mark unseen notifications as read (head is {head})"
            )
        watermark = await self._repository.advance_watermark(
            principal.user_id,
            read_through_seq=read_through_seq,
            expected_revision=expected_revision,
        )
        head, unread = await self._repository.feed_counts(
            scope, read_through_seq=watermark.read_through_seq
        )
        return NotificationReadState(
            read_through_seq=watermark.read_through_seq,
            revision=watermark.revision,
            unread_count=unread,
            head_seq=head,
        )

    async def read_ids(self, principal: Principal, items: list[Notification]) -> set[UUID]:
        return await self._repository.read_ids(principal.user_id, [item.id for item in items])

    async def mark_read(self, principal: Principal, notification_id: UUID) -> NotificationReadState:
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows_notification(notification):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        await self._repository.mark_read(principal.user_id, notification_id)
        return await self.get_read_state(principal)

    async def image_content(
        self,
        principal: Principal,
        notification_id: UUID,
        variant: NotificationImageVariant,
    ) -> NotificationImageContent:
        """The stored image bytes, readable by exactly those who may read the item."""
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows_notification(notification):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        if variant is NotificationImageVariant.STANDBY:
            return await self._standby_image(notification_id)
        content = await self._images.get_content(notification_id, variant)
        if content is None:
            raise NotificationNotFoundError(f"Notification {notification_id} has no stored image")
        return content

    def standby_link(self, notification_id: UUID) -> str | None:
        """The signed StandBy image link the feed serves with a stored image (LEX-3052
        r1); ``None`` when this node serves none (``notifications.images.standby_links``)."""
        if self._standby_links is None:
            return None
        return self._standby_links.link(notification_id)

    async def standby_image_by_link(
        self, notification_id: UUID, *, expires: int, signature: str
    ) -> NotificationImageContent:
        """The StandBy rendition for whoever holds a valid signed link, with no
        principal: the link is the authority, for this one rendition only.

        Raises :class:`StandbyLinkError` for a link this node did not sign, or one
        that expired or names another notification.
        """
        if self._standby_links is None:
            raise StandbyLinkError("This node serves no StandBy image links")
        self._standby_links.verify(notification_id, expires, signature)
        if await self._repository.get(notification_id) is None:
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        return await self._standby_image(notification_id)

    async def _standby_image(self, notification_id: UUID) -> NotificationImageContent:
        """The StandBy rendition (LEX-3052), rendered from the stored original.

        Raises :class:`NotificationImageError` when this Forge has no renderer or the
        rendition cannot be made within its bounds.
        """
        if self._image_renderer is None:
            raise NotificationImageError(
                "This Forge renders no StandBy images (no notification image renderer)"
            )
        cached = self._standby_cache.get(notification_id)
        if cached is not None:
            self._standby_cache.move_to_end(notification_id)
            return cached
        original = await self._images.get_content(
            notification_id, NotificationImageVariant.ORIGINAL
        )
        if original is None:
            raise NotificationNotFoundError(f"Notification {notification_id} has no stored image")
        rendered = await self._image_renderer.standby(original.content)
        if self._standby_cache_entries:
            self._standby_cache[notification_id] = rendered
            while len(self._standby_cache) > self._standby_cache_entries:
                self._standby_cache.popitem(last=False)  # Rendered again if asked again.
        return rendered

    async def list_deliveries(
        self, principal: Principal, notification_id: UUID
    ) -> list[NotificationDelivery]:
        notification = await self._repository.get(notification_id)
        scope = NotificationScope.for_principal(principal)
        if notification is None or not scope.allows_notification(notification):
            raise NotificationNotFoundError(f"Notification not found: {notification_id}")
        return await self._deliveries.list_for_notification(notification_id)

    # -- Rules and sinks ---------------------------------------------------

    async def list_sinks(self, principal: Principal) -> list[NotificationSinkInfo]:
        sinks = list(self._sinks)
        if await self._messaging_connections(principal):
            sinks.append(INTEGRATION_SINK)
        return sinks

    async def ensure_attention_push_rule(self, owner_id: str, sink: str) -> NotificationRule | None:
        """Give ``owner_id`` the needs-input push rule unless they already route to ``sink``.

        Called when an owner registers a device while ``push.enabled`` is on. Any
        existing rule naming ``sink``, enabled or not, means the owner has decided
        how pushes reach them, so nothing is added; disabling the rule is how an
        owner opts out. Returns the rule it created, if any.
        """
        if sink not in {info.name for info in self._sinks}:
            raise NotificationValidationError(
                f"Sink {sink!r} is not configured; add it under notifications.sinks"
            )
        existing = await self._rules.list_for_owner(owner_id)
        if any(rule.sink == sink for rule in existing):
            return None
        return await self._rules.create_if_absent(
            attention_push_rule(owner_id, sink, datetime.now(UTC))
        )

    async def retire_attention_push_rules(self, sink: str) -> int:
        """Delete the needs-input push rules Forge gave owners for ``sink``, now gone.

        A node that no longer pushes through ``sink`` (the Guild push gateway alerts
        instead, or ``push.enabled`` was turned off) still holds the rules
        :meth:`ensure_attention_push_rule` created, and each would fail every
        delivery against a sink it does not have. Only those rules go: they are
        recognised by their derived id, so a rule an owner wrote stays, failing
        loudly until they change it. Their deliveries go with them (cascade).
        Nothing is retired while ``sink`` is configured here. Returns how many went.
        """
        if sink in {info.name for info in self._sinks}:
            return 0
        retired = 0
        now = datetime.now(UTC)
        for rule in await self._rules.list_for_sink(sink):
            if rule.id != attention_push_rule(rule.owner_id, sink, now).id:
                continue
            if await self._rules.delete(rule.owner_id, rule.id):
                retired += 1
        return retired

    async def list_rules(self, principal: Principal) -> list[NotificationRule]:
        return await self._rules.list_for_owner(principal.user_id)

    async def create_rule(
        self, principal: Principal, spec: NotificationRuleSpec
    ) -> NotificationRule:
        await self._validate_rule(principal, spec)
        now = datetime.now(UTC)
        rule = NotificationRule(
            **spec.model_dump(),
            id=uuid4(),
            owner_id=principal.user_id,
            created_at=now,
            updated_at=now,
        )
        return await self._rules.create(rule)

    async def update_rule(
        self, principal: Principal, rule_id: UUID, spec: NotificationRuleSpec
    ) -> NotificationRule:
        existing = await self._rules.get(principal.user_id, rule_id)
        if existing is None:
            raise NotificationNotFoundError(f"Notification rule not found: {rule_id}")
        await self._validate_rule(principal, spec)
        updated = await self._rules.update(
            NotificationRule(
                **spec.model_dump(),
                id=rule_id,
                owner_id=principal.user_id,
                created_at=existing.created_at,
                updated_at=datetime.now(UTC),
            )
        )
        if updated is None:
            raise NotificationNotFoundError(f"Notification rule not found: {rule_id}")
        return updated

    async def delete_rule(self, principal: Principal, rule_id: UUID) -> None:
        if not await self._rules.delete(principal.user_id, rule_id):
            raise NotificationNotFoundError(f"Notification rule not found: {rule_id}")

    async def _validate_rule(self, principal: Principal, spec: NotificationRuleSpec) -> None:
        if spec.integration_connection_id is None:
            if spec.sink == INTEGRATION_SINK.name:
                raise NotificationValidationError(
                    "The integration sink needs an integration_connection_id"
                )
            if spec.sink not in {sink.name for sink in self._sinks}:
                raise NotificationValidationError(
                    f"Unknown sink {spec.sink!r}; configure it under notifications.sinks"
                )
            return
        connections = await self._messaging_connections(principal)
        if spec.integration_connection_id not in {conn.id for conn in connections}:
            raise NotificationValidationError(
                "integration_connection_id must name one of your enabled messaging integrations"
            )

    async def _messaging_connections(self, principal: Principal) -> list:
        if self._integrations is None:
            return []
        connections = await self._integrations.list_connections(
            principal.user_id, IntegrationType.MESSAGING
        )
        return [conn for conn in connections if conn.enabled]
