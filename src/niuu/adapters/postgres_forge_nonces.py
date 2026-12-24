"""PostgreSQL store of the signed cross-Forge requests already served."""

from __future__ import annotations

from datetime import datetime

import asyncpg

from niuu.ports.forge_peering import ForgeRequestNonces


class PostgresForgeRequestNonces(ForgeRequestNonces):
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def claim(
        self,
        *,
        audience: str,
        signer: str,
        nonce: str,
        expires_at: datetime,
        forget_before: datetime,
    ) -> bool:
        async with self._pool.acquire() as connection:
            await connection.execute(
                "DELETE FROM forge_request_nonces WHERE expires_at < $1", forget_before
            )
            inserted = await connection.fetchval(
                """
                INSERT INTO forge_request_nonces (audience, signer, nonce, expires_at)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (audience, signer, nonce) DO NOTHING
                RETURNING nonce
                """,
                audience,
                signer,
                nonce,
                expires_at,
            )
        return inserted is not None
