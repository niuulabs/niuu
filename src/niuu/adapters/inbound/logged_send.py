"""A send route with the message log around it. The caller's answer passes through untouched."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable
from typing import Any

from fastapi import HTTPException, Response

from niuu.domain.services.message_log import LoggedMessage

_ERROR_CODE_HEADER = "x-forge-error-code"


async def send_logged(logged: LoggedMessage | None, sending: Awaitable[Response]) -> Response:
    """Await ``sending`` and add what its answer, returned or raised, says to the entry."""
    if logged is None:
        return await sending
    try:
        response = await sending
    except HTTPException as exc:
        code = (exc.headers or {}).get(_ERROR_CODE_HEADER) or _code(exc.detail)
        await logged.answered(exc.status_code, code=code)
        raise
    except asyncio.CancelledError:
        logged.cancelled()
        raise
    except Exception:
        await logged.failed()
        raise
    answer = _object(response)
    await logged.answered(
        response.status_code,
        said=answer.get("status"),
        delivery=answer.get("delivery"),
        code=_code(answer) or _code(answer.get("detail")),
    )
    return response


def _object(response: Response) -> dict[str, Any]:
    answer = json.loads(bytes(response.body))
    return answer if isinstance(answer, dict) else {}


def _code(detail: object) -> str | None:
    code = detail.get("code") if isinstance(detail, dict) else None
    return code if isinstance(code, str) else None
