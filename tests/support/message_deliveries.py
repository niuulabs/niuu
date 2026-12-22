"""The delivery claims in memory, with the rules of the PostgreSQL adapter."""

from __future__ import annotations

from uuid import UUID

from volundr.domain.message_delivery import (
    MessageDelivery,
    MessageDeliveryConflictError,
    MessageDeliveryRepository,
    refusal_token,
)


class InMemoryMessageDeliveries(MessageDeliveryRepository):
    def __init__(self) -> None:
        self.rows: dict[tuple[UUID, str], dict] = {}

    def _take(self, session_id, request_id, payload_hash, token, status, error) -> dict:
        row = self.rows.setdefault(
            (session_id, request_id),
            {"hash": payload_hash, "token": token, "status": status, "error": error},
        )
        if row["hash"] != payload_hash:
            raise MessageDeliveryConflictError("request_id already belongs to different content")
        return row

    async def claim(self, session_id, request_id, payload_hash, claim_token) -> MessageDelivery:
        row = self._take(session_id, request_id, payload_hash, claim_token, "pending", None)
        if row["token"] == refusal_token(session_id, request_id) and row["status"] == "pending":
            row["token"] = claim_token
        claimed = row["token"] == claim_token and row["status"] == "pending"
        return MessageDelivery(request_id, row["status"], claimed=claimed, error=row["error"])

    async def settle(self, session_id, request_id, claim_token, status, error=None):
        row = self.rows[(session_id, request_id)]
        assert row["token"] == claim_token
        row.update(status=status, error=error)
        return MessageDelivery(request_id, status, error=error)

    async def refuse(self, session_id, request_id, payload_hash, error) -> MessageDelivery | None:
        token = refusal_token(session_id, request_id)
        row = self._take(session_id, request_id, payload_hash, token, "failed", error)
        if row["token"] == token:
            row.update(status="failed", error=error)
            return None
        return MessageDelivery(request_id, row["status"], error=row["error"])

    async def reopen(self, session_id, request_id, payload_hash) -> None:
        await self.get(session_id, request_id, payload_hash)
        row = self.rows.get((session_id, request_id))
        if row is not None and row["token"] == refusal_token(session_id, request_id):
            row.update(status="pending", error=None)

    async def get(self, session_id, request_id, payload_hash=None) -> MessageDelivery | None:
        row = self.rows.get((session_id, request_id))
        if row is not None and payload_hash not in (None, row["hash"]):
            raise MessageDeliveryConflictError("request_id already belongs to different content")
        lifted = refusal_token(session_id, request_id)
        if row is None or (row["token"] == lifted and row["status"] == "pending"):
            return None
        return MessageDelivery(request_id, row["status"], error=row["error"])
