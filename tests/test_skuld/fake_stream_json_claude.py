"""A fake ``claude -p --input-format stream-json`` for transport tests (LEX-3002).

It models what Claude Code 2.1.331 was observed to do (evidence in the LEX-3002
DONE note):

* with ``--replay-user-messages`` it echoes each user message when it takes it,
  as ``{"type": "user", "isReplay": true, "uuid": <the message's uuid>, ...}``;
* a user line written while a turn runs is folded into that turn at its next
  tool boundary: echoed there, and the turn ends with ONE ``result`` for both;
* a ``control_request`` with subtype ``interrupt`` is answered at once (no
  ``initialize`` needed) and ends the turn with a ``result`` of subtype
  ``error_during_execution``.

With ``FAKE_CLAUDE_SILENT_INTERRUPT=1`` it acknowledges an interrupt and ends the
turn without any ``result`` (a CLI that drops it; LEX-3002 r1 M2). With
``FAKE_CLAUDE_LATE_INTERRUPT_S=<seconds>`` the interrupted turn's ``result`` comes
that much later instead (LEX-3002 r2 M1).

Message scripts: ``TOOL <seconds> ...`` calls a sleeping tool for that long;
``BG <delay> <seconds> ...`` answers at once and, ``delay`` seconds after its
turn, starts a turn of its own (what a finished background task does in CLI
2.1.331, LEX-3029 r1 M2): output, then ``seconds`` later a ``result`` of
``background finished``, folding any line written meanwhile into it (an interrupt
ends it like any turn); ``SUB <delay> <seconds> ...`` answers at once and,
``delay`` seconds later, emits a background subagent's frames (``parent_tool_use_id``
set, no ``result``) for ``seconds`` while the session is idle (LEX-3029 r2 C1);
anything else answers at once. Every stdin line is appended to
``$FAKE_CLAUDE_LOG_DIR/stdin.jsonl`` with its arrival time, and the argv and a
few env values to ``argv.json``.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from collections import deque
from pathlib import Path

LOG_DIR = Path(os.environ["FAKE_CLAUDE_LOG_DIR"])
SESSION_ID = "fake-stream-session"


def emit(event: dict) -> None:
    event.setdefault("session_id", SESSION_ID)
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def text_of(message: dict) -> str:
    content = (message.get("message") or {}).get("content")
    return content if isinstance(content, str) else json.dumps(content)


class FakeClaude:
    def __init__(self, argv: list[str]) -> None:
        self.replay = "--replay-user-messages" in argv
        self.silent_interrupt = os.environ.get("FAKE_CLAUDE_SILENT_INTERRUPT") == "1"
        self.late_interrupt_s = float(os.environ.get("FAKE_CLAUDE_LATE_INTERRUPT_S") or 0)
        self.pending: deque[dict] = deque()
        self.background_tasks: list[asyncio.Task] = []
        self.turn: asyncio.Task | None = None
        self.mcp_servers: list[str] = []
        if "--mcp-config" in argv:
            config = argv[argv.index("--mcp-config") + 1]
            servers = json.loads(Path(config).read_text()).get("mcpServers") or {}
            self.mcp_servers = sorted(servers)

    def echo(self, message: dict) -> None:
        if self.replay:
            emit(
                {
                    "type": "user",
                    "isReplay": True,
                    "uuid": message.get("uuid"),
                    "message": message.get("message"),
                }
            )

    def start_turn(self) -> None:
        if self.turn is None and self.pending:
            self.turn = asyncio.get_running_loop().create_task(self.run_turn())

    async def background(self, delay: float, seconds: float) -> None:
        await asyncio.sleep(delay)
        while self.turn is not None:
            await asyncio.sleep(0.01)
        self.turn = asyncio.current_task()
        try:
            emit({"type": "system", "subtype": "task_notification", "status": "completed"})
            emit(
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "background task finished"}],
                    },
                }
            )
            await asyncio.sleep(seconds)
            folded = []
            while self.pending:
                message = self.pending.popleft()
                self.echo(message)
                folded.append(text_of(message))
            answer = " | ".join(["background finished", *folded])
            emit({"type": "result", "subtype": "success", "is_error": False, "result": answer})
        except asyncio.CancelledError:
            if not self.silent_interrupt:
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True})
        finally:
            self.turn = None
            self.start_turn()

    async def subagent(self, delay: float, seconds: float) -> None:
        await asyncio.sleep(delay)
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            emit(
                {
                    "type": "assistant",
                    "parent_tool_use_id": "toolu_task",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "subagent working"}],
                    },
                }
            )
            await asyncio.sleep(0.05)

    async def run_turn(self) -> None:
        first = self.pending.popleft()
        taken = [first]
        self.echo(first)
        try:
            words = text_of(first).split()
            if words and words[0] == "SUB":
                self.background_tasks.append(
                    asyncio.get_running_loop().create_task(
                        self.subagent(float(words[1]), float(words[2]))
                    )
                )
            if words and words[0] == "BG":
                self.background_tasks.append(
                    asyncio.get_running_loop().create_task(
                        self.background(float(words[1]), float(words[2]))
                    )
                )
            if words and words[0] == "TOOL":
                emit(
                    {
                        "type": "assistant",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_sleep",
                                    "name": "mcp__t__sleep",
                                    "input": {"seconds": float(words[1])},
                                }
                            ],
                        },
                    }
                )
                await asyncio.sleep(float(words[1]))
                emit(
                    {
                        "type": "user",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_sleep",
                                    "content": "slept",
                                }
                            ],
                        },
                    }
                )
                # The tool boundary: lines written during the tool join this turn.
                while self.pending:
                    folded = self.pending.popleft()
                    self.echo(folded)
                    taken.append(folded)
            answer = "done: " + " | ".join(text_of(m) for m in taken)
            emit(
                {
                    "type": "assistant",
                    "message": {"role": "assistant", "content": [{"type": "text", "text": answer}]},
                }
            )
            emit({"type": "result", "subtype": "success", "is_error": False, "result": answer})
        except asyncio.CancelledError:
            if self.late_interrupt_s:
                await asyncio.sleep(self.late_interrupt_s)
            if not self.silent_interrupt:
                emit({"type": "result", "subtype": "error_during_execution", "is_error": True})
        finally:
            self.turn = None
            self.start_turn()

    async def main(self) -> None:
        emit(
            {
                "type": "system",
                "subtype": "init",
                "mcp_servers": [{"name": n, "status": "connected"} for n in self.mcp_servers],
                "slash_commands": [],
                "skills": [],
            }
        )
        loop = asyncio.get_running_loop()
        reader = asyncio.StreamReader()
        await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
        with (LOG_DIR / "stdin.jsonl").open("a") as log:
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                line = raw.decode().strip()
                if not line:
                    continue
                log.write(
                    json.dumps({"t": time.time(), "pid": os.getpid(), "line": json.loads(line)})
                    + "\n"
                )
                log.flush()
                message = json.loads(line)
                if message.get("type") == "user":
                    self.pending.append(message)
                    self.start_turn()
                elif message.get("type") == "control_request":
                    request = message.get("request") or {}
                    emit(
                        {
                            "type": "control_response",
                            "response": {
                                "subtype": "success",
                                "request_id": message.get("request_id"),
                                "response": {"still_queued": []},
                            },
                        }
                    )
                    if request.get("subtype") == "interrupt" and self.turn is not None:
                        self.turn.cancel()
        while self.turn is not None:
            await asyncio.sleep(0.01)


if __name__ == "__main__":
    (LOG_DIR / "argv.json").write_text(
        json.dumps(
            {
                "argv": sys.argv[1:],
                "env": {
                    key: os.environ.get(key)
                    for key in ("ENABLE_TOOL_SEARCH", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS")
                },
            }
        )
    )
    asyncio.run(FakeClaude(sys.argv[1:]).main())
