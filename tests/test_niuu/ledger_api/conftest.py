"""A reference Ledger served on a loopback port for the suite's own tests."""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
import uvicorn
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat

from niuu.ledger_api.statement import b64url, public_key_b64url
from tests.test_niuu.ledger_api.reference_ledger import Credential, ReferenceLedger

TOKENS = {
    "owner": ("tok-owner", Credential("person:alex", ("owner",))),
    "steward": ("tok-steward", Credential("person:sam", ("steward",))),
    "agent": ("tok-agent", Credential("agent:steve", ("agent",))),
    "other_agent": ("tok-other", Credential("agent:data", ("agent",))),
    "authority": ("tok-authority", Credential("authority:forge", ("answer_authority",))),
    "dispatcher": ("tok-dispatcher", Credential("authority:forge-dispatch", ("dispatcher",))),
    "read_only": ("tok-ro", Credential("agent:reader", ("agent",), read_only=True)),
}


#: The pointer target the reference Ledger can verify (a provisioned fixture).
POINTER_TARGETS = {"artifact:conformance/report": ("v3", "ab" * 32)}


@dataclass
class Served:
    url: str
    ledger: ReferenceLedger
    credentials: Path


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _write_credentials(path: Path, key: Ed25519PrivateKey, sections: tuple[str, ...]) -> None:
    seed = key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    lines = []
    for name in sections:
        lines.append(f"[{name}]")
        lines.append(f'token = "{TOKENS[name][0]}"')
        if name == "authority":
            lines.append(f'signing_key = "{b64url(seed)}"')
        lines.append("")
    lines += ["[other_owner]", 'principal = "person:blake"', ""]
    uri, (version, sha) = next(iter(POINTER_TARGETS.items()))
    lines += [
        "[evidence]",
        f'pointer_uri = "{uri}"',
        f'pointer_version = "{version}"',
        f'pointer_sha256 = "{sha}"',
        "",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


@pytest.fixture
def serve_ledger(tmp_path: Path) -> Iterator[Callable[..., Served]]:
    servers: list[tuple[uvicorn.Server, threading.Thread]] = []

    def start(
        mutations: frozenset[str] = frozenset(),
        sections: tuple[str, ...] = tuple(TOKENS),
        pointer_schemes: tuple[str, ...] = ("artifact",),
    ) -> Served:
        key = Ed25519PrivateKey.generate()
        ledger = ReferenceLedger(
            tenant="home",
            credentials={tok: replace(cred) for tok, cred in TOKENS.values()},
            authorities={"authority:forge": public_key_b64url(key)},
            mutations=mutations,
            pointer_schemes=pointer_schemes,
            pointer_targets=POINTER_TARGETS,
            persons=frozenset({"person:alex", "person:blake", "person:sam"}),
            default_decider="person:alex",
        )
        port = _free_port()
        server = uvicorn.Server(
            uvicorn.Config(ledger.app(), host="127.0.0.1", port=port, log_level="warning")
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 10
        while not server.started:
            if time.monotonic() > deadline:
                raise RuntimeError("the reference Ledger did not start")
            time.sleep(0.02)
        servers.append((server, thread))
        creds = tmp_path / f"creds-{len(servers)}.toml"
        _write_credentials(creds, key, sections)
        return Served(url=f"http://127.0.0.1:{port}", ledger=ledger, credentials=creds)

    yield start
    for server, thread in servers:
        server.should_exit = True
        thread.join(timeout=10)
