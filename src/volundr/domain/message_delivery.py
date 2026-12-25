"""Durable at-most-once claims for user-message dispatch.

A pending claim is deliberately never stolen after a restart: the native process
may have received the message before its acknowledgement was persisted. Keeping
that state uncertain is safer than executing the same user instruction twice.

Forge says "not delivered" only after ``refuse`` took the identity itself: a broker that
reads the message later finds it refused and never dispatches it.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Literal
from uuid import NAMESPACE_URL, UUID, uuid5

DeliveryStatus = Literal["pending", "delivered", "failed"]


class MessageDeliveryConflictError(ValueError):
    """An identity was reused for different content or by a different claimant."""


@dataclass(frozen=True)
class MessageDelivery:
    request_id: str
    status: DeliveryStatus
    claimed: bool = False
    error: str | None = None


def refusal_token(session_id: UUID, request_id: str) -> UUID:
    """The claim token of Forge's own refusal, which no broker ever holds.

    A row with it is ``failed`` while the refusal stands and ``pending`` once it is lifted:
    then the identity still belongs to its content, and the next claim takes the row over.
    """
    return uuid5(NAMESPACE_URL, f"forge:message-refusal:{session_id}:{request_id}")


class MessageDeliveryRepository(ABC):
    @abstractmethod
    async def claim(
        self, session_id: UUID, request_id: str, payload_hash: str, claim_token: UUID
    ) -> MessageDelivery: ...

    @abstractmethod
    async def settle(
        self,
        session_id: UUID,
        request_id: str,
        claim_token: UUID,
        status: DeliveryStatus,
        error: str | None = None,
    ) -> MessageDelivery: ...

    @abstractmethod
    async def refuse(
        self, session_id: UUID, request_id: str, payload_hash: str, error: str
    ) -> MessageDelivery | None:
        """Take an identity no broker claimed, as failed. ``None``: refused, and it stays so.

        Otherwise the claim a broker already holds, which decides instead. Other content
        under the identity is a ``MessageDeliveryConflictError``.
        """

    @abstractmethod
    async def reopen(self, session_id: UUID, request_id: str, payload_hash: str) -> None:
        """Lift Forge's own refusal, so the same content may be sent again under it."""

    @abstractmethod
    async def get(
        self, session_id: UUID, request_id: str, payload_hash: str | None = None
    ) -> MessageDelivery | None:
        """The record; with ``payload_hash``, a conflict when it is for other content."""
