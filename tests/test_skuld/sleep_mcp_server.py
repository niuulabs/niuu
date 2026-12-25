"""Minimal stdio MCP server with one tool, ``sleep`` (seconds), for live transport tests."""

from __future__ import annotations

import json
import sys
import time

SLEEP_TOOL = {
    "name": "sleep",
    "description": "Sleep for N seconds, then return 'slept N'.",
    "inputSchema": {
        "type": "object",
        "properties": {"seconds": {"type": "number"}},
        "required": ["seconds"],
    },
}


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        request = json.loads(line)
        request_id = request.get("id")
        method = request.get("method")
        if method == "initialize":
            version = request["params"].get("protocolVersion", "2025-06-18")
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "sleep-test", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": [SLEEP_TOOL]}
        elif method == "tools/call":
            seconds = float(request["params"]["arguments"].get("seconds", 1))
            time.sleep(seconds)
            result = {"content": [{"type": "text", "text": f"slept {seconds}"}]}
        elif request_id is not None:
            result = {}
        else:
            continue
        send({"jsonrpc": "2.0", "id": request_id, "result": result})


if __name__ == "__main__":
    main()
