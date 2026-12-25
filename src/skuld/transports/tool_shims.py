"""Helpers for exposing workflow-specific shell shims to CLI transports."""

from __future__ import annotations

import os
import shlex
import stat
import sys
from collections.abc import Mapping
from pathlib import Path

import yaml

from skuld.transports.notify_shims import FORGE_NOTIFY_SHIM, PRESENT_FILE_SHIM
from skuld.transports.open_url_shim import OPEN_URL_SHIM


def _ravn_config_has_mimir(config_path: str) -> bool:
    if not config_path:
        return False
    try:
        payload = yaml.safe_load(Path(config_path).read_text(encoding="utf-8")) or {}
    except Exception:
        return False
    mimir = payload.get("mimir")
    return isinstance(mimir, dict) and any(bool(value) for value in mimir.values())


def _install_present_file_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``present-file`` PATH shim into ``bin_dir``."""
    _install_executable(bin_dir, "present-file", PRESENT_FILE_SHIM)


def _install_forge_notify_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``forge-notify`` PATH shim into ``bin_dir`` (LEX-3058)."""
    _install_executable(bin_dir, "forge-notify", FORGE_NOTIFY_SHIM)


# The `forge-describe` command — engine-agnostic like present-file. It sets the session's
# agent-maintained descriptions through the broker's loopback Forge MCP route (URL from
# FORGE_DESCRIBE_URL, exported only when the broker serves the Forge MCP), so the broker's
# session token — never anything the agent holds — authorizes the Forge write.
_FORGE_DESCRIBE_SHIM = '''#!/usr/bin/env python3
"""forge-describe --short "..." [--long "..." | --long-file <path>] — say what this session does."""
import json, os, sys, urllib.request, urllib.error

USAGE = 'usage: forge-describe [--short "..."] [--long "..." | --long-file <path|->]'


def _value(args, i, flag):
    if i + 1 >= len(args):
        print("forge-describe: " + flag + " needs a value\\n" + USAGE, file=sys.stderr)
        sys.exit(2)
    return args[i + 1]


def main() -> None:
    args = sys.argv[1:]
    payload = {}
    long_file = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"):
            print(USAGE + "\\nAn empty value clears that description.")
            return
        if a == "--short":
            payload["short_description"] = _value(args, i, a); i += 2
        elif a == "--long":
            payload["description"] = _value(args, i, a); i += 2
        elif a == "--long-file":
            long_file = _value(args, i, a); i += 2
        elif a.startswith("--short="):
            payload["short_description"] = a.split("=", 1)[1]; i += 1
        elif a.startswith("--long="):
            payload["description"] = a.split("=", 1)[1]; i += 1
        elif a.startswith("--long-file="):
            long_file = a.split("=", 1)[1]; i += 1
        else:
            print("forge-describe: unexpected argument " + repr(a) + "\\n" + USAGE, file=sys.stderr)
            sys.exit(2)
    if long_file is not None:
        if "description" in payload:
            print("forge-describe: pass --long or --long-file, not both", file=sys.stderr)
            sys.exit(2)
        try:
            if long_file == "-":
                payload["description"] = sys.stdin.read()
            else:
                with open(os.path.expanduser(long_file), encoding="utf-8") as handle:
                    payload["description"] = handle.read()
        except OSError as e:
            print("forge-describe: cannot read", long_file + ":", e, file=sys.stderr)
            sys.exit(2)
    if not payload:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    url = os.environ.get("FORGE_DESCRIBE_URL")
    if not url:
        print("forge-describe: not available in this session", file=sys.stderr)
        sys.exit(3)
    headers = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never from argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                headers["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            print("forge-describe: cannot read the broker token:", e, file=sys.stderr)
            sys.exit(3)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            result = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        sys.stderr.write(e.read().decode()); sys.stderr.write("\\n"); sys.exit(1)
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        print("forge-describe:", e, file=sys.stderr); sys.exit(1)
    text = "".join(
        part.get("text", "") for part in result.get("content") or [] if isinstance(part, dict)
    )
    if result.get("isError"):
        print("forge-describe:", text, file=sys.stderr); sys.exit(1)
    stored = result.get("structuredContent")
    sys.stdout.write(json.dumps(stored, indent=2) if stored is not None else text)
    sys.stdout.write("\\n")


main()
'''


# The `request-secret` command: engine-agnostic like forge-describe. It asks the user for a secret
# through the broker's loopback Forge MCP route (URL from FORGE_REQUEST_SECRET_URL, exported only
# when the broker serves the Forge MCP). The user types the value into a masked card in the chat;
# it goes to Forge, never through this command, and lands in a private file. The command prints
# that file's path only. It waits as long as the broker does (secret_requests.wait_max_s bounds
# the broker's answer), so it sets no timeout of its own.
_REQUEST_SECRET_SHIM = '''#!/usr/bin/env python3
"""request-secret NAME --purpose "..." [--target host]: ask the user for a secret.

Prints the path of the private file holding it; never the value."""
import json, os, sys, urllib.request, urllib.error

USAGE = 'usage: request-secret NAME --purpose "..." [--target host]'


def _value(args, i, flag):
    if i + 1 >= len(args):
        print("request-secret: " + flag + " needs a value\\n" + USAGE, file=sys.stderr)
        sys.exit(2)
    return args[i + 1]


def main() -> None:
    args = sys.argv[1:]
    name = purpose = target = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"):
            print(USAGE + "\\nPrints the path of the file holding the secret the user provided.")
            return
        if a == "--purpose":
            purpose = _value(args, i, a); i += 2
        elif a == "--target":
            target = _value(args, i, a); i += 2
        elif a.startswith("--purpose="):
            purpose = a.split("=", 1)[1]; i += 1
        elif a.startswith("--target="):
            target = a.split("=", 1)[1]; i += 1
        elif a.startswith("-") or name is not None:
            print(
                "request-secret: unexpected argument " + repr(a) + "\\n" + USAGE, file=sys.stderr
            )
            sys.exit(2)
        else:
            name = a; i += 1
    if not name or not purpose:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    url = os.environ.get("FORGE_REQUEST_SECRET_URL")
    if not url:
        print("request-secret: not available in this session", file=sys.stderr)
        sys.exit(3)
    headers = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never from argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                headers["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            print("request-secret: cannot read the broker token:", e, file=sys.stderr)
            sys.exit(3)
    payload = {"name": name, "purpose": purpose}
    if target:
        payload["target"] = target
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req) as r:
            result = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        sys.stderr.write(e.read().decode()); sys.stderr.write("\\n"); sys.exit(1)
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        print("request-secret:", e, file=sys.stderr); sys.exit(1)
    text = "".join(
        part.get("text", "") for part in result.get("content") or [] if isinstance(part, dict)
    )
    if result.get("isError"):
        print("request-secret:", text, file=sys.stderr); sys.exit(1)
    path = (result.get("structuredContent") or {}).get("path")
    if not path:
        print("request-secret: the broker answered without a path", file=sys.stderr); sys.exit(1)
    sys.stdout.write(path); sys.stdout.write("\\n")


main()
'''


# The `forge-icon` command — engine-agnostic like forge-describe. It registers the session's
# icon through the broker's loopback Forge MCP route (URL from FORGE_ICON_URL, exported only
# when the broker serves the Forge MCP), so the broker's session token authorizes the write.
_FORGE_ICON_SHIM = '''#!/usr/bin/env python3
"""forge-icon <path> | forge-icon --clear — register (or remove) this session's icon."""
import json, os, sys, urllib.request, urllib.error

USAGE = "usage: forge-icon <path to a square PNG/JPEG/HEIC image> | forge-icon --clear"


def main() -> None:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(USAGE + "\\n64-2048 px, 1:1, at most 2 MiB; Forge stores a 512x512 PNG.")
        return
    if len(args) != 1:
        print(USAGE, file=sys.stderr)
        sys.exit(2)
    if args[0] == "--clear":
        payload = {"clear": True}
    elif args[0].startswith("-"):
        print("forge-icon: unexpected option " + repr(args[0]) + "\\n" + USAGE, file=sys.stderr)
        sys.exit(2)
    else:
        payload = {"path": os.path.abspath(os.path.expanduser(args[0]))}
    url = os.environ.get("FORGE_ICON_URL")
    if not url:
        print("forge-icon: not available in this session", file=sys.stderr)
        sys.exit(3)
    headers = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never from argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                headers["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            print("forge-icon: cannot read the broker token:", e, file=sys.stderr)
            sys.exit(3)
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            result = json.loads(r.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        sys.stderr.write(e.read().decode()); sys.stderr.write("\\n"); sys.exit(1)
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        print("forge-icon:", e, file=sys.stderr); sys.exit(1)
    text = "".join(
        part.get("text", "") for part in result.get("content") or [] if isinstance(part, dict)
    )
    if result.get("isError"):
        print("forge-icon:", text, file=sys.stderr); sys.exit(1)
    stored = result.get("structuredContent")
    sys.stdout.write(json.dumps(stored, indent=2) if stored is not None else text)
    sys.stdout.write("\\n")


main()
'''


def _install_executable(bin_dir: Path, name: str, script: str) -> None:
    target = bin_dir / name
    target.write_text(script, encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _install_open_url_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``open-url`` PATH shim into ``bin_dir`` (LEX-3033)."""
    _install_executable(bin_dir, "open-url", OPEN_URL_SHIM)


def _install_forge_describe_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``forge-describe`` PATH shim into ``bin_dir``."""
    _install_executable(bin_dir, "forge-describe", _FORGE_DESCRIBE_SHIM)


def _install_forge_icon_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``forge-icon`` PATH shim into ``bin_dir``."""
    _install_executable(bin_dir, "forge-icon", _FORGE_ICON_SHIM)


def _install_request_secret_shim(bin_dir: Path) -> None:
    """Write the engine-agnostic ``request-secret`` PATH shim into ``bin_dir``."""
    _install_executable(bin_dir, "request-secret", _REQUEST_SECRET_SHIM)


def ensure_codex_tool_shims(
    workspace_dir: str,
    *,
    session_env: Mapping[str, str] | None = None,
) -> tuple[Path | None, dict[str, str]]:
    """Install the workspace PATH shims and return the env the agent process needs.

    ``session_env`` (the broker's :class:`SessionTools` env: present-file URL and
    loopback token file) is merged in, so every transport that installs the shims
    also makes them usable.
    """
    workspace = Path(workspace_dir).expanduser().resolve()
    bin_dir = workspace / ".skuld-tools" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    uv_cache_dir = workspace / ".skuld-tools" / ".uv-cache"
    uv_cache_dir.mkdir(parents=True, exist_ok=True)
    source_root = Path(__file__).resolve().parents[2]
    ravn_config = os.environ.get("RAVN_CONFIG", "").strip()
    mimir_configured = _ravn_config_has_mimir(ravn_config)
    # Engine-agnostic present-file / forge-notify / open-url / forge-describe / forge-icon /
    # request-secret commands (claude AND codex sessions).
    _install_present_file_shim(bin_dir)
    _install_forge_notify_shim(bin_dir)
    _install_open_url_shim(bin_dir)
    _install_forge_describe_shim(bin_dir)
    _install_forge_icon_shim(bin_dir)
    _install_request_secret_shim(bin_dir)

    commands: dict[str, tuple[str, str, str]] = {
        "tracker_issue": ("tracker.bridge", "", "Search, read and update tracker issues."),
    }
    if mimir_configured:
        commands.update(
            {
                "mimir_ingest": (
                    "mimir.bridge",
                    "ingest",
                    "Ingest a raw document into Mimir (assigns a source_id).",
                ),
                "mimir_search": (
                    "mimir.bridge",
                    "search",
                    "Full-text search across Mimir wiki pages.",
                ),
                "mimir_read": (
                    "mimir.bridge",
                    "read",
                    "Read a Mimir wiki page by path.",
                ),
                "mimir_read_source": (
                    "mimir.bridge",
                    "read-source",
                    "Read a raw ingested Mimir source by source_id.",
                ),
                "mimir_write": (
                    "mimir.bridge",
                    "write",
                    "Create or update a Mimir wiki page.",
                ),
                "mimir_publish_artifact": (
                    "mimir.bridge",
                    "publish-artifact",
                    "Publish a JSON capability artifact to the durable artifact store.",
                ),
                "mimir_publish_files": (
                    "mimir.bridge",
                    "publish-files",
                    "Publish workspace files into Mimir as wiki pages.",
                ),
                "mimir_list": (
                    "mimir.bridge",
                    "list",
                    "List Mimir wiki page paths, optionally under a prefix.",
                ),
            }
        )
    for command_name, (module_name, subcommand, description) in commands.items():
        env_parts = [
            f'PYTHONPATH="{source_root}{os.pathsep}$PYTHONPATH"',
            f'UV_CACHE_DIR="{uv_cache_dir}"',
        ]
        command = f"exec env {' '.join(env_parts)} {shlex.quote(sys.executable)} -m {module_name}"
        if subcommand:
            command += f" {subcommand}"
        command += ' "$@"'
        target = bin_dir / command_name
        target.write_text(
            "\n".join(
                [
                    "#!/bin/sh",
                    f"# {command_name}: {description}",
                    command,
                    "",
                ]
            ),
            encoding="utf-8",
        )
        target.chmod(target.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = {
        "PATH": f"{bin_dir}{os.pathsep}" + os.environ.get("PATH", ""),
        "RAVN_WORKSPACE_DIR": str(workspace),
        "UV_CACHE_DIR": str(uv_cache_dir),
    }
    if ravn_config:
        env["RAVN_CONFIG"] = ravn_config
    env.update(session_env or {})
    return bin_dir, env
