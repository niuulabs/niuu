"""Niuu package entry point for the CLI."""

from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

#: Hidden subcommands Forge spawns once per call, run before the CLI is built: building
#: it imports most of the platform (about 0.7 s), which these must not pay.
FAST_SUBCOMMANDS = {
    # A notification attachment thumbnail (LEX-3062); also registered on the CLI.
    ("platform", "thumbnail-render"): "volundr.thumbnail_render",
}


def main() -> None:
    """Build the Typer app and run it."""
    fast = FAST_SUBCOMMANDS.get(tuple(sys.argv[1:3]))
    if fast is not None and len(sys.argv) == 3:
        raise SystemExit(importlib.import_module(fast).main())
    if "NIUU_CONFIG" not in os.environ:
        default = Path.home() / ".niuu" / "config.yaml"
        if default.exists():
            os.environ["NIUU_CONFIG"] = str(default)

    from cli.app import build_app

    app = build_app()
    app(prog_name="niuu")


if __name__ == "__main__":
    main()
