"""``niuu grok-build`` commands: read a Grok Build account's model catalogue.

Grok Build serves a different model list to each account and team, and adds
models (a new Grok, a new Gemini) without any release on our side. Forge must
not hard-code that list, so ``niuu grok-build models`` asks the account itself,
through the Grok Build SDK, and prints the entries Bifrost takes as
``additional_models``, each bound to the ``skuldGrokBuild`` session type. Run it
per account (personal key, work key) on the host whose Forge uses that key.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import typer
import yaml

GROK_BUILD_VENDOR = "grok-build"
GROK_BUILD_SESSION_DEFINITION = "skuldGrokBuild"
GROK_BUILD_COLOR = "#1DA1F2"


def read_api_key(key_file: str) -> str:
    """Read a key file (mode 600, one line). An unreadable or empty file is fatal."""
    path = Path(key_file).expanduser()
    try:
        key = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise typer.BadParameter(f"cannot read {path}: {exc.strerror}") from exc
    if not key:
        raise typer.BadParameter(f"{path} is empty")
    return key


async def fetch_catalogue(api_key: str) -> list[dict[str, Any]]:
    """The account's models as transport catalogue entries (see ``catalogue_entries``)."""
    from cursor_sdk import AsyncClient, AsyncCursor

    from skuld.transports.grok_build import catalogue_entries

    async with await AsyncClient.launch_bridge() as client:
        models = await AsyncCursor.models.list(client=client, api_key=api_key)
    return catalogue_entries(list(models))


def bifrost_entries(entries: list[dict[str, Any]], *, account: str) -> list[dict[str, Any]]:
    """Map catalogue entries onto Bifrost ``ManagedModelConfig`` dicts."""
    managed: list[dict[str, Any]] = []
    for entry in entries:
        efforts = list(entry.get("efforts") or [])
        details = [f"Grok Build ({account} account)"]
        if entry.get("context_window"):
            details.append(f"{entry['context_window']:,}-token context")
        if efforts:
            details.append("effort " + "/".join(efforts))
        managed.append(
            {
                "id": entry["id"],
                "name": f"{entry['name']} (Grok Build)",
                "vendor": GROK_BUILD_VENDOR,
                "provider": "cloud",
                "tier": "frontier",
                "color": GROK_BUILD_COLOR,
                "description": ", ".join(details) + ".",
                # Billed by the Grok Build account (plan pool or prepaid credit).
                "cost_per_million_tokens": None,
                "session_definition": GROK_BUILD_SESSION_DEFINITION,
                "supports_tools": True,
                "supports_thinking": bool(efforts),
            }
        )
    return managed


def create_grok_build_commands() -> typer.Typer:
    """Create the ``grok-build`` command group."""
    app = typer.Typer(
        name="grok-build",
        help="Grok Build (SDK) helpers: the account's model catalogue.",
        no_args_is_help=True,
    )

    @app.callback()
    def _group() -> None:
        """Keep ``models`` a subcommand (Typer folds a lone command into the group)."""

    @app.command()
    def models(
        key_file: str = typer.Option(
            ...,
            "--key-file",
            help="File holding the account's Grok Build API key (never printed).",
        ),
        account: str = typer.Option(
            "personal", "--account", help="Label for the account, shown in descriptions."
        ),
        output: str = typer.Option(
            "table",
            "--output",
            help="table: id and name per line; bifrost: YAML for bifrost.additional_models.",
        ),
    ) -> None:
        """List the models a Grok Build account offers."""
        if output not in {"table", "bifrost"}:
            raise typer.BadParameter("--output must be table or bifrost")
        entries = asyncio.run(fetch_catalogue(read_api_key(key_file)))
        if output == "bifrost":
            typer.echo(
                yaml.safe_dump(
                    {"additional_models": bifrost_entries(entries, account=account)},
                    sort_keys=False,
                )
            )
            return
        for entry in entries:
            efforts = "/".join(entry.get("efforts") or [])
            typer.echo(f"{entry['id']}\t{entry['name']}\t{efforts}")

    return app
