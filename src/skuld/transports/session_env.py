"""Build the environment an agent CLI is spawned with, minus the broker's credentials.

Every transport starts its child from the broker's own environment so the CLI
inherits PATH, HOME, locale and its *own* auth (``ANTHROPIC_API_KEY``,
``OPENAI_API_KEY``, ``XAI_API_KEY``, ``GITHUB_TOKEN``…). The broker's
environment also carries the platform's credentials: the Forge service token
(``SKULD__EXTERNAL_API_TOKEN`` / ``VOLUNDR_EXTERNAL_API_TOKEN``), the scoped
Forge MCP token, and — in local mode, where Forge spawns Skuld with its own
environment — Forge's settings such as ``DATABASE__PASSWORD``. The model can
read its environment (``env`` in a shell tool), so none of those may reach it.

What is removed:

* the explicit broker credentials in :data:`BROKER_CREDENTIAL_VARS`, and
* any *platform-namespaced* variable whose name marks it as a secret. Platform
  settings are either prefixed (``SKULD__``, ``VOLUNDR``, ``NIUU_``) or use the
  pydantic nested delimiter ``__`` (``DATABASE__PASSWORD``); a secret marker is
  ``TOKEN``, ``SECRET``, ``PASSWORD``, ``API_KEY``, ``PRIVATE_KEY`` or
  ``CREDENTIAL``.

Engine auth variables are not platform-namespaced, so they pass through
untouched; whether a Claude API key is *used* stays the business of
``claude_env`` (``SKULD__CLAUDE_AUTH``). Claude OAuth credentials additionally
require an explicit Claude-only opt-in; other engines must not inherit them.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager

#: Guest capability (LEX-3383): this Skuld spawns every agent process, the Claude
#: Agent SDK's CLI and its version probe included, without the broker's
#: credentials. A VM guest is given its Forge session credential only when its
#: Skuld declares this (``volundr.adapters.outbound.forge_session_pull``).
FORGE_SESSION_CREDENTIAL_ISOLATION = 1

#: The Claude Agent SDK's own switch for its ``claude -v`` probe, which it spawns
#: with the broker's whole environment (no ``env`` of its own).
SDK_SKIP_VERSION_CHECK_ENV = "CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK"

BROKER_CREDENTIAL_VARS: frozenset[str] = frozenset(
    {
        "FORGE_EXP_CAPTURE_SECRET",
        "SKULD__EXTERNAL_API_TOKEN",
        "VOLUNDR_EXTERNAL_API_TOKEN",
        "SKULD__FORGE_MCP__TOKEN",
        "SKULD__TELEGRAM__BOT_TOKEN",
        "SKULD__DSH__API_KEY",
    }
)
_PLATFORM_PREFIXES = ("SKULD__", "VOLUNDR", "NIUU_")
_NESTED_SETTINGS_DELIMITER = "__"
_SECRET_MARKERS = ("TOKEN", "SECRET", "PASSWORD", "PASSWD", "API_KEY", "PRIVATE_KEY", "CREDENTIAL")
CLAUDE_OAUTH_ENV_VARS = frozenset(
    {"CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR"}
)


def is_broker_credential(name: str) -> bool:
    """True when ``name`` is a platform credential that must never reach the agent."""
    upper = name.upper()
    if upper in BROKER_CREDENTIAL_VARS:
        return True
    namespaced = upper.startswith(_PLATFORM_PREFIXES) or _NESTED_SETTINGS_DELIMITER in upper
    if not namespaced:
        return False
    return any(marker in upper for marker in _SECRET_MARKERS)


def scrub_broker_credentials(env: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of ``env`` without broker/platform credentials."""
    return {key: value for key, value in env.items() if not is_broker_credential(key)}


def session_process_env(*, claude_oauth: bool = False) -> dict[str, str]:
    """The broker's environment, scrubbed, as the base for a spawned agent process."""
    env = scrub_broker_credentials(os.environ)
    if not claude_oauth:
        for name in CLAUDE_OAUTH_ENV_VARS:
            env.pop(name, None)
    return env


def masking_inherited_credentials(env: Mapping[str, str]) -> dict[str, str]:
    """``env`` for a spawner that layers it over the broker's whole environment.

    The Claude Agent SDK starts its CLI with ``{**os.environ, **options.env}``, so
    scrubbing ``options.env`` alone leaves every broker credential in the child.
    Each one the broker holds is overridden with an empty value instead (unless
    ``env`` sets it on purpose), so the agent sees the name, never the secret.
    """
    masked = dict(env)
    for name in os.environ:
        if is_broker_credential(name) and name not in masked:
            masked[name] = ""
    return masked


@contextmanager
def sdk_version_probe_skipped_with_credentials() -> Iterator[bool]:
    """Turn the SDK's version probe off while the broker holds a credential.

    The probe (``claude -v``) only logs a warning for an old CLI, and the SDK
    spawns it with the broker's whole environment, so it is skipped through the
    SDK's own switch rather than run with the broker's credentials. The switch is
    set only for the connect this wraps, and the environment is restored after.
    Yields whether the probe is skipped.
    """
    if not any(is_broker_credential(name) for name in os.environ):
        yield False
        return
    previous = os.environ.get(SDK_SKIP_VERSION_CHECK_ENV)
    os.environ[SDK_SKIP_VERSION_CHECK_ENV] = "1"
    try:
        yield True
    finally:
        if previous is None:
            os.environ.pop(SDK_SKIP_VERSION_CHECK_ENV, None)
        else:
            os.environ[SDK_SKIP_VERSION_CHECK_ENV] = previous
