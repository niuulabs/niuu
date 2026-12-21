"""The secret-file guard: Claude never shows a secret-store file (LEX-3019)."""

from __future__ import annotations

import io
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import skuld.file_routes as file_routes
import skuld.secret_file_guard as guard
from skuld.host_path_links import in_secret_store
from skuld.transports.tmux_interactive import TmuxInteractiveTransport

MARKER = "LEX3019-SYNTHETIC-0000"
SECRET = ".lexi/secrets/k.txt"


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    """A workspace holding one store file, ``README.md`` and ``src/x.py``."""
    workspace = tmp_path / "ws"
    (workspace / ".lexi" / "secrets").mkdir(parents=True)
    (workspace / SECRET).write_text(MARKER, encoding="utf-8")
    (workspace / "README.md").write_text("readme\n", encoding="utf-8")
    (workspace / "src").mkdir()
    (workspace / "src" / "x.py").write_text("STORE = '.lexi/secrets'\n", encoding="utf-8")
    return workspace


def _call(tool: str, cwd: Path | str, **tool_input: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": str(cwd),
    }


def _bash(command: str, cwd: Path | str) -> str | None:
    return guard.judge(_call("Bash", cwd, command=command))


def _seed_ignore(store: Path) -> None:
    (store / ".ignore").write_text("*\n", encoding="utf-8")


# --- What a store is ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        (".lexi/secrets/K-abcdef12.txt", True),
        (".LEXI/Secrets/x", True),
        (".lexi/tokens/x", True),
        (".lexi/secrets", True),
        (".lexi/config/agents.json", False),
        ("src/skuld/token_scope.py", False),
        ("secrets/x", False),
        (".lexi", False),
    ],
)
def test_in_secret_store_follows_the_secret_substring_rule(
    ws: Path, relative: str, expected: bool
) -> None:
    assert in_secret_store(str(ws / relative)) is expected


@pytest.mark.parametrize("name", ["tokenizer.py", "secrets.md", "credentials-README.md"])
def test_a_plain_file_directly_under_lexi_is_not_a_store(ws: Path, name: str) -> None:
    (ws / ".lexi" / name).write_text("x", encoding="utf-8")

    assert in_secret_store(str(ws / ".lexi" / name)) is False
    assert guard.judge(_call("Read", ws, file_path=f".lexi/{name}")) is None


# --- File tools -----------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["Read", "Edit", "MultiEdit", "Write"])
@pytest.mark.parametrize(
    "path",
    [SECRET, "../ws/.lexi/secrets/k.txt", "./src/../.lexi/secrets/k.txt", ".lexi/secrets/new.txt"],
)
def test_file_tools_are_refused_in_a_secret_store(ws: Path, tool: str, path: str) -> None:
    reason = guard.judge(_call(tool, ws, file_path=path))
    assert reason is not None
    assert path in reason
    assert "mv, cp" in reason


def test_home_and_parent_spellings_are_refused(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(ws))
    sub = ws / "src"

    assert guard.judge(_call("Read", sub, file_path="~/.lexi/secrets/k.txt")) is not None
    assert guard.judge(_call("Read", sub, file_path="../.lexi/secrets/k.txt")) is not None
    assert _bash("cat ~/.lexi/secrets/k.txt", sub) is not None


@pytest.mark.parametrize("tool", ["NotebookRead", "NotebookEdit"])
def test_notebook_tools_are_refused_in_a_secret_store(ws: Path, tool: str) -> None:
    assert guard.judge(_call(tool, ws, notebook_path=".lexi/secrets/n.ipynb")) is not None


@pytest.mark.parametrize(
    "path",
    [
        "src/x.py",
        "README.md",
        ".lexi/config/agents.json",
        "notes/secrets.md",
        "credentials_test.py",
    ],
)
def test_reads_of_ordinary_files_are_allowed(ws: Path, path: str) -> None:
    assert guard.judge(_call("Read", ws, file_path=path)) is None
    assert _bash(f"cat {path}", ws) is None


def test_a_symlink_into_a_secret_store_is_refused(ws: Path) -> None:
    (ws / "innocent.txt").symlink_to(ws / SECRET)

    assert guard.judge(_call("Read", ws, file_path="innocent.txt")) is not None
    assert _bash("cat innocent.txt", ws) is not None


def test_the_deny_reason_warns_about_copies_out_of_the_store(ws: Path) -> None:
    reason = guard.judge(_call("Read", ws, file_path=SECRET))

    assert reason is not None
    assert "do not print or Read the destination" in reason


# --- Grep (ripgrep) ---------------------------------------------------------------------


def test_grep_inside_a_store_is_refused(ws: Path) -> None:
    assert guard.judge(_call("Grep", ws, pattern="sk-", path=".lexi/secrets")) is not None


def test_grep_from_a_parent_of_an_unignored_store_is_refused(ws: Path) -> None:
    """Claude's Grep runs rg --hidden; outside git only .ignore keeps the store out."""
    for kwargs in ({}, {"path": "."}, {"path": ".lexi"}, {"path": str(ws)}):
        reason = guard.judge(_call("Grep", ws, pattern="sk-", **kwargs))
        assert reason is not None, kwargs
        assert "narrower path" in reason
    # Only a store that exists under the root counts: other trees are never refused.
    plain = ws.parent / "plain"
    (plain / "src").mkdir(parents=True)
    assert guard.judge(_call("Grep", plain, pattern="sk-")) is None
    assert guard.judge(_call("Grep", ws, pattern="sk-", path="src")) is None
    assert _bash("grep -rn sk- .", plain) is None


def test_grep_is_allowed_once_the_store_is_ignored_or_excluded(ws: Path) -> None:
    assert guard.judge(_call("Grep", ws, pattern="sk-")) is not None
    assert guard.judge(_call("Grep", ws, pattern="sk-", glob="!.lexi/**")) is None
    _seed_ignore(ws / ".lexi" / "secrets")
    assert guard.judge(_call("Grep", ws, pattern="sk-")) is None
    assert guard.judge(_call("Grep", ws, pattern="sk-", path=".lexi")) is None


# --- Bash: what is refused -------------------------------------------------------------

P = SECRET


@pytest.mark.parametrize(
    "command",
    [
        f"cat {P}",
        f"cat $HOME/../ws/{P}",
        f"head -c 10 ./src/../{P}",
        f"less {P}",
        f"tail -n1 {P}",
        f"grep sk- {P}",
        "rg -uu sk- .lexi/secrets",
        f"base64 {P}",
        f"xxd {P}",
        f"sed -n 1p {P}",
        f"awk 1 {P}",
        f"vim {P}",
        f"source {P}",
        f". {P}",
        "cat .lexi/secrets/*",
        f"cat < {P}",
        f"< {P} cat",
        f"sudo cat {P}",
        f"env -i cat {P}",
        f"timeout 5 cat {P}",
        f"dd if={P}",
        f"mv {P} d && cat {P}",
        f"F={P}; cat $F",
        f"export F={P} && head ${{F}}",
        "cd .lexi/secrets && cat k.txt",
        "ls .lexi/secrets | xargs cat",
        "find .lexi/secrets -type f -exec cat {} \\;",
        f"echo $(< {P})",
        f'echo "$(< {P})"',
        f'printf %s "`cat {P}`"',
        f'cat "$(echo {P})"',
        f"diff <(cat {P}) other",
        f"/usr/bin/cat {P}",
        f"( cat {P} )",
    ],
)
def test_bash_reads_of_a_secret_store_are_refused(ws: Path, command: str) -> None:
    assert _bash(command, ws) is not None


@pytest.mark.parametrize(
    "command",
    [
        f"set -e\ncat {P}",
        f"echo start\n\nhead -c 4 {P}\necho end",
        f"echo a && \\\ncat {P}",
        f"if [ -f {P} ]; then cat {P}; fi",
        f"if true\nthen\n  cat {P}\nfi",
        'for f in .lexi/secrets/*; do cat "$f"; done',
        f"while true; do head {P}; break; done",
        f"{{ cat {P}; }}",
        f"! cat {P}",
        f"bash -c 'cat {P}'",
        f'sh -c "head {P}"',
        f"zsh -c 'set -e; cat {P}'",
        f"eval cat {P}",
        f"sudo -u root cat {P}",
        f"timeout -s KILL 5 cat {P}",
        f"nice -n 5 cat {P}",
        f"env -u X cat {P}",
        f"printf '%s\\n' {P} | xargs -n 1 cat",
        "ls .lexi/secrets/* | xargs -I {} cat {}",
        "pushd .lexi/secrets && cat k.txt",
        f"CAT=cat; $CAT {P}",
        "cat $(ls .lexi/secrets/*)",
    ],
)
def test_bash_reads_behind_shell_syntax_are_refused(ws: Path, command: str) -> None:
    """Newlines, keywords, grouping, -c strings, eval and wrapper options (review r1)."""
    assert _bash(command, ws) is not None


@pytest.mark.parametrize(
    "command",
    [
        f"cp {P} /dev/stdout",
        f"cp {P} /dev/stderr",
        f"install {P} /dev/tty",
        f"tee /dev/null < {P}",
        f"read -r T < {P}; echo $T",
        f'while read l; do echo "$l"; done < {P}',
        f"mapfile -t L < {P}",
    ],
)
def test_bash_copies_to_the_terminal_and_stdin_printers_are_refused(ws: Path, command: str) -> None:
    assert _bash(command, ws) is not None


@pytest.mark.parametrize(
    ("command", "fixed"),
    [
        ("grep -rn SYNTHETIC .", "grep -rn --exclude-dir=.lexi SYNTHETIC ."),
        ("grep -R x", "grep -R --exclude-dir=.lexi x"),
        ("grep --recursive -n x .lexi", "grep --recursive --exclude-dir=secrets -n x .lexi"),
        ("rg --no-ignore --hidden x .", "rg --no-ignore --hidden -g '!.lexi' x ."),
        ("rg -uu x", "rg -uu --glob '!.lexi' x"),
        ("rg --no-ignore-dot --hidden x .", "rg --no-ignore-dot --hidden -g '!.lexi/**' x ."),
    ],
)
def test_recursive_searches_from_a_parent_pass_once_the_store_is_excluded(
    ws: Path, command: str, fixed: str
) -> None:
    _seed_ignore(ws / ".lexi" / "secrets")
    reason = _bash(command, ws)

    assert reason is not None
    assert "narrower path" in reason
    assert "exclude-dir=.lexi" in reason or "'!.lexi'" in reason
    assert _bash(fixed, ws) is None


# --- Bash: what is allowed ---------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        f"mv {P} dest/x",
        f"mv {P} ~/.config/app/key",
        f"cp {P} /tmp/y",
        "ls -la .lexi/secrets",
        f"chmod 600 {P}",
        f"gh auth login --with-token < {P}",
        f"tool --token-file {P}",
        f"export T=$(<{P})",
        "mkdir -p .lexi/secrets && mv a .lexi/secrets/",
        "cat src/x.py",
        "grep -rn token src/",
        f"mv {P} d && echo moved",
        f"wc -c {P}",
        "cd .lexi/secrets && ls",
        "sed -n '/.lexi\\/secrets/p' src/x.py",
        "sed -e 's|.lexi/secrets/k.txt|X|' src/x.py",
        "awk '/.lexi\\/secrets/' src/x.py",
        "echo 'see .lexi/secrets/k.txt'",
    ],
)
def test_bash_use_by_path_is_allowed(ws: Path, command: str) -> None:
    assert _bash(command, ws) is None


@pytest.mark.parametrize(
    "command",
    [
        "grep -n '.lexi/secrets' src/x.py",
        "grep -e .lexi/secrets/k.txt -n src/x.py",
        "rg -F '.lexi/secrets/' src",
        "rg -n '.lexi/secrets/k.txt' src/x.py",
        "cat > docs/x.md <<'EOF'\nAttachments land in .lexi/secrets/<NAME>.txt.\n"
        "Never run cat .lexi/secrets/k.txt.\nEOF",
        "cat <<-EOF > notes.md\n\tcat .lexi/secrets/k.txt\n\tEOF\necho done",
    ],
)
def test_text_that_names_the_store_is_not_refused(ws: Path, command: str) -> None:
    """Patterns, scripts and heredoc bodies are text, not paths (review r1)."""
    assert _bash(command, ws) is None


def test_an_absolute_read_while_cwd_is_in_the_store_is_allowed(ws: Path) -> None:
    store = ws / ".lexi" / "secrets"

    assert _bash(f"cat {ws / 'README.md'}", store) is None
    assert _bash("cat k.txt", store) is not None


def test_other_tools_are_not_judged(ws: Path) -> None:
    assert guard.judge(_call("Glob", ws, pattern=".lexi/secrets/*")) is None
    assert guard.judge(_call("WebFetch", ws, url="https://example.com")) is None


# --- Failing closed ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"tool_name": "Read", "cwd": "/w"},
        {"tool_name": "Read", "tool_input": {}, "cwd": "relative"},
        {"tool_name": "Bash", "tool_input": {}, "cwd": "/w"},
    ],
)
def test_input_it_cannot_judge_raises(payload: Any) -> None:
    with pytest.raises(guard.GuardInputError):
        guard.judge(payload)


def test_main_writes_a_deny_decision_for_a_secret_read(ws: Path) -> None:
    out = io.StringIO()
    code = guard.main(io.StringIO(json.dumps(_call("Read", ws, file_path=SECRET))), out)

    assert code == 0
    answer = json.loads(out.getvalue())["hookSpecificOutput"]
    assert answer["hookEventName"] == "PreToolUse"
    assert answer["permissionDecision"] == "deny"
    assert SECRET in answer["permissionDecisionReason"]


def test_main_is_silent_for_an_allowed_call(ws: Path) -> None:
    out = io.StringIO()
    code = guard.main(io.StringIO(json.dumps(_call("Bash", ws, command=f"mv {P} d/"))), out)

    assert code == 0
    assert out.getvalue() == ""


def test_main_blocks_input_it_cannot_read() -> None:
    err = io.StringIO()
    assert guard.main(io.StringIO("not json"), io.StringIO(), err) == 2
    assert "could not judge" in err.getvalue()


def test_main_blocks_when_the_guard_itself_fails(ws: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_payload: Any) -> str | None:
        raise RuntimeError("a bug in the judge")

    monkeypatch.setattr(guard, "judge", broken)
    err = io.StringIO()
    code = guard.main(io.StringIO(json.dumps(_call("Bash", ws, command="ls"))), io.StringIO(), err)

    assert code == 2
    assert "RuntimeError" in err.getvalue()
    assert "a bug in the judge" not in err.getvalue()


def _run_hook(command: str, cwd: Path, payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run(
        command,
        shell=True,
        cwd=cwd,
        env=env,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=False,
    )


def test_the_hook_command_runs_the_guard_from_any_directory(ws: Path) -> None:
    """The settings entry is the command Claude runs; run it as Claude would."""
    # A module in the hook's working directory must not shadow the guard (-I).
    (ws / "skuld.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    entry = guard.secret_file_guard_hook()
    command = entry["hooks"][0]["command"]

    denied = _run_hook(command, ws, _call("Bash", ws, command=f"cat {P}"))
    allowed = _run_hook(command, ws, _call("Bash", ws, command=f"mv {P} d/"))

    assert entry["hooks"][0]["type"] == "command"
    assert set(entry["matcher"].split("|")) >= {"Read", "Edit", "Write", "Grep", "Bash"}
    assert denied.returncode == 0, denied.stderr
    assert json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stdout == ""


def test_the_hook_command_blocks_when_its_interpreter_is_gone(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A release directory removed under a running CLI: 127 must become a refusal (2)."""
    monkeypatch.setattr(sys, "executable", str(ws / "gone" / "python"))
    command = guard.secret_file_guard_hook()["hooks"][0]["command"]

    result = _run_hook(command, ws, _call("Bash", ws, command="ls"))

    assert result.returncode == 2


def test_the_hook_command_runs_python_when_not_compiled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delattr(sys, "frozen", raising=False)
    command = guard.secret_file_guard_hook()["hooks"][0]["command"]

    assert (
        command
        == f"{shlex.join([sys.executable, '-I', '-m', 'skuld.secret_file_guard'])} || exit 2"
    )


def test_a_compiled_niuu_runs_its_platform_subcommand(monkeypatch: pytest.MonkeyPatch) -> None:
    """In a Nuitka build sys.executable is niuu itself: `niuu -I -m …` would exit 2."""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/opt/niuu/bin/niuu")
    command = guard.secret_file_guard_hook()["hooks"][0]["command"]

    assert command == "/opt/niuu/bin/niuu platform secret-file-guard || exit 2"


def test_the_platform_subcommand_judges_a_call(ws: Path) -> None:
    from typer.testing import CliRunner

    from cli.commands.platform import create_platform_commands
    from cli.config import CLISettings
    from cli.registry import PluginRegistry
    from cli.services.manager import ServiceManager

    registry = PluginRegistry()
    platform = create_platform_commands(registry, CLISettings(), ServiceManager(registry=registry))
    payload = json.dumps(_call("Read", ws, file_path=SECRET))
    result = CliRunner().invoke(platform, ["secret-file-guard"], input=payload)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_read_programs_hold_the_named_readers() -> None:
    assert {"cat", "head", "less", "grep"} <= guard.READ_PROGRAMS
    assert not {"mv", "cp", "ls", "chmod"} & guard.READ_PROGRAMS


# --- The Claude settings overlay -------------------------------------------------


class _Transport(TmuxInteractiveTransport):
    def _tmux_binary_exists(self) -> bool:
        return True


def _overlay(tmp_path: Path, **kwargs: Any) -> tuple[dict[str, Any], list[str]]:
    transport = _Transport(str(tmp_path), session_id="lex3019", **kwargs)
    transport._write_hook_settings()
    argv = transport._interactive_argv()
    path = Path(argv[argv.index("--settings") + 1])
    return json.loads(path.read_text(encoding="utf-8")), argv


def test_overlay_turns_bash_edit_diff_off_and_lists_the_guard(tmp_path: Path) -> None:
    """The guard is in the PreToolUse list next to the broker hook; Claude runs both
    concurrently and a deny from either refuses the call (list order is not run order)."""
    settings, _ = _overlay(tmp_path, sdk_port=8081, skip_permissions=True)

    assert settings["bashEditDiffEnabled"] is False
    pre_tool = settings["hooks"]["PreToolUse"]
    assert guard.secret_file_guard_hook() in pre_tool
    # The broker's own HTTP hook still sees every tool call.
    assert any(hook["type"] == "http" for entry in pre_tool for hook in entry["hooks"])


def test_overlay_is_written_and_passed_without_broker_hooks(tmp_path: Path) -> None:
    settings, argv = _overlay(tmp_path)

    assert "--settings" in argv
    assert settings == {
        "bashEditDiffEnabled": False,
        "hooks": {"PreToolUse": [guard.secret_file_guard_hook()]},
    }


def test_settings_can_turn_the_guard_off_and_bash_edit_diff_on(tmp_path: Path) -> None:
    settings, _ = _overlay(tmp_path, bash_edit_diff=True, secret_file_guard=False)

    assert settings == {"bashEditDiffEnabled": True}


@pytest.mark.parametrize(("enabled", "value"), [(False, "0"), (True, "1")])
def test_spawn_env_sets_bash_edit_diff_over_an_inherited_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enabled: bool, value: str
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_BASH_EDIT_DIFF", "1" if not enabled else "0")
    transport = _Transport(str(tmp_path), session_id="lex3019", bash_edit_diff=enabled)

    assert transport._spawn_env()["CLAUDE_CODE_BASH_EDIT_DIFF"] == value


def test_skuld_settings_default_to_the_guard_on_and_diff_off() -> None:
    from skuld.config import SkuldSettings

    settings = SkuldSettings()
    assert settings.tmux_bash_edit_diff is False
    assert settings.tmux_secret_file_guard is True


# --- The upload routes seed the store's ignore files ---------------------------


@pytest.fixture
def upload_client(tmp_path: Path):
    from skuld.broker import app, broker

    original = broker.workspace_dir
    broker.workspace_dir = str(tmp_path)
    yield TestClient(app, raise_server_exceptions=False, headers={"x-niuu-room-role": "owner"})
    broker.workspace_dir = original


def _put(client: TestClient, path: str, body: bytes) -> Any:
    return client.put("/api/files/upload", params={"path": path}, content=body)


def test_raw_upload_into_a_secret_store_seeds_both_ignore_files(
    tmp_path: Path, upload_client: TestClient
) -> None:
    response = _put(upload_client, ".lexi/secrets/K-abcdef12.txt", MARKER.encode())

    assert response.status_code == 200
    store = tmp_path / ".lexi" / "secrets"
    assert (store / "K-abcdef12.txt").read_text(encoding="utf-8") == MARKER
    for name in (".gitignore", ".ignore"):
        assert (store / name).read_text(encoding="utf-8") == file_routes.SECRET_STORE_IGNORE
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    status = subprocess.run(
        [*git, "status", "--porcelain", "--untracked-files=all"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert ".lexi" not in status.stdout


def test_multipart_upload_into_a_secret_store_seeds_both_ignore_files(
    tmp_path: Path, upload_client: TestClient
) -> None:
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    response = upload_client.post(
        "/api/files/upload",
        params={"path": ".lexi/secrets"},
        files=[("files", ("K-abcdef12.txt", io.BytesIO(MARKER.encode()), "text/plain"))],
    )

    assert response.status_code == 200
    assert (store / "K-abcdef12.txt").read_text(encoding="utf-8") == MARKER
    assert (store / ".gitignore").is_file()
    assert (store / ".ignore").is_file()


def test_an_existing_store_ignore_file_is_kept(tmp_path: Path, upload_client: TestClient) -> None:
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    (store / ".gitignore").write_text("mine\n", encoding="utf-8")

    response = _put(upload_client, ".lexi/secrets/a", b"x")

    assert response.status_code == 200
    assert (store / "a").read_bytes() == b"x"
    assert (store / ".gitignore").read_text(encoding="utf-8") == "mine\n"
    assert (store / ".ignore").read_text(encoding="utf-8") == file_routes.SECRET_STORE_IGNORE


def test_a_dangling_ignore_symlink_is_never_followed(
    tmp_path: Path, upload_client: TestClient
) -> None:
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    outside = tmp_path.parent / f"{tmp_path.name}-outside"
    outside.mkdir()
    (store / ".gitignore").symlink_to(outside / "planted")

    response = _put(upload_client, ".lexi/secrets/a", b"x")

    assert response.status_code == 200
    assert (store / "a").read_bytes() == b"x"
    assert not (outside / "planted").exists()
    assert (store / ".gitignore").is_symlink()


def test_a_seeding_failure_refuses_the_upload_before_writing_it(
    tmp_path: Path, upload_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_open = os.open

    def failing_open(path: Any, flags: int, *args: Any) -> int:
        if ".ignore" in os.path.basename(os.fspath(path)):
            raise PermissionError(13, "Permission denied")
        return real_open(path, flags, *args)

    monkeypatch.setattr(file_routes.os, "open", failing_open)
    response = _put(upload_client, ".lexi/secrets/a", MARKER.encode())

    assert response.status_code == 500
    assert ".ignore" in response.json()["detail"]
    assert not (tmp_path / ".lexi" / "secrets" / "a").exists()


def test_an_ordinary_upload_seeds_nothing(tmp_path: Path, upload_client: TestClient) -> None:
    response = _put(upload_client, ".lexi/config/a.json", b"{}")

    assert response.status_code == 200
    assert (tmp_path / ".lexi" / "config" / "a.json").read_bytes() == b"{}"
    assert not (tmp_path / ".lexi" / "config" / ".gitignore").exists()
    assert not (tmp_path / ".lexi" / "config" / ".ignore").exists()
    assert not (tmp_path / ".gitignore").exists()


# --- Review r2 (one test per item; each fails on aced9b31a) ---------------------------


def test_attached_pattern_options_leave_the_file_operand_judged(ws: Path) -> None:
    """r2 item 1: ``-eX``/``--regexp=X``/``-fF`` supply the pattern, so P is a file."""
    for command in [
        f"sed -n -e1p {P}",
        f"grep -eSYNTHETIC {P}",
        f"grep --regexp=X {P}",
        f"grep -fpat.txt {P}",
    ]:
        assert _bash(command, ws) is not None, command


@pytest.mark.parametrize(
    "command",
    [
        f"cat <<EOF\n$(cat {P})\nEOF",
        f"cat <<EOF\n`head {P}`\nEOF",
        f'echo "<<EOF"\ncat {P}',
    ],
)
def test_unquoted_heredoc_substitutions_and_quoted_markers_are_judged(
    ws: Path, command: str
) -> None:
    """r2 item 2: an unquoted body expands $(…); a quoted ``<<`` starts no heredoc."""
    assert _bash(command, ws) is not None
    assert _bash(f"cat <<'EOF'\n$(cat {P})\nEOF", ws) is None


def test_substitutions_inside_skipped_words_are_judged(ws: Path) -> None:
    """r2 item 3: a pattern, script or echo argument is text, but its $(…) runs."""
    for command in [
        f'sed "s/.*/$(cat {P})/" README.md',
        f'grep "$(cat {P})" README.md',
        f'awk "/$(head -1 {P})/" README.md',
        f'echo "$(<{P})"',
    ]:
        assert _bash(command, ws) is not None, command


def test_positive_globs_override_the_store_ignore(ws: Path) -> None:
    """r2 item 4: rg globs beat ignore files; only a negative glob of the store holds."""
    _seed_ignore(ws / ".lexi" / "secrets")
    assert guard.judge(_call("Grep", ws, pattern="X", glob="*.txt")) is not None
    assert guard.judge(_call("Grep", ws, pattern="X", glob="*.{txt,md}")) is not None
    assert _bash("rg --hidden -g '*.txt' X .", ws) is not None
    assert _bash("rg -g '*' X", ws) is not None
    assert _bash("rg --hidden -g '*.txt' -g '!.lexi' X .", ws) is None
    (ws / ".lexi" / "secrets" / ".ignore").write_text("*\n!k.txt\n", encoding="utf-8")
    assert guard.judge(_call("Grep", ws, pattern="X")) is not None


@pytest.mark.parametrize(
    "command",
    ["rg -uu -g '!.lexi/cache/**' X .", "grep -r --exclude-dir=.lexi/cache X ."],
)
def test_an_exclusion_must_cover_the_store_itself(ws: Path, command: str) -> None:
    """r2 item 5: excluding something else under .lexi is not excluding the store."""
    assert _bash(command, ws) is not None
    assert _bash("rg -uu -g '!.lexi/secrets/**' X .", ws) is None
    assert _bash("grep -r --exclude-dir=secrets X .", ws) is None


def test_plain_searches_skip_a_hidden_store_without_an_ignore(ws: Path) -> None:
    """r2 item 6: rg skips hidden directories unless --hidden; Claude Code 2.1.331's Grep
    passes --hidden, so only its no-filter search needs the store's .ignore."""
    assert not (ws / ".lexi" / "secrets" / ".ignore").exists()
    assert _bash("rg foo", ws) is None
    assert _bash("rg foo .", ws) is None
    assert guard.judge(_call("Grep", ws, pattern="X", glob="*.py")) is None
    assert guard.judge(_call("Grep", ws, pattern="X", type="py")) is None
    assert guard.judge(_call("Grep", ws, pattern="X")) is not None
    assert _bash("rg --hidden foo", ws) is not None


def test_a_recursive_search_inside_the_store_is_refused(ws: Path) -> None:
    """r2 item 7: no path operand means the cwd, including one set by an earlier cd."""
    for command in [
        "cd .lexi/secrets && grep -rn KEY",
        "cd .lexi/secrets && rg -uu KEY",
        "cd .lexi && rg KEY",
    ]:
        assert _bash(command, ws) is not None, command


def test_find_from_a_parent_of_the_store_is_judged(ws: Path) -> None:
    """r2 item 8: find walks into the store unless it is pruned or filtered out."""
    for command in [
        "find . -type f -exec cat {} +",
        "find . -type f -execdir cat {} \\;",
        "find . -type f -ok cat {} \\;",
        "find . -type f | xargs cat",
        "find . -name '*.txt' -print0 | xargs -0 head",
    ]:
        assert _bash(command, ws) is not None, command
    for command in [
        "find . -path ./.lexi -prune -o -type f -exec cat {} +",
        "find . -type f -not -path '*/.lexi/*' -exec cat {} +",
        "find . -name '*.py' | xargs cat",
        "find src -type f -exec cat {} +",
    ]:
        assert _bash(command, ws) is None, command


@pytest.mark.parametrize(
    "command",
    [f"bash -lc 'cat {P}'", f"sh -ec 'cat {P}'", f"zsh -ic 'cat {P}'", f"bash -xc 'cat {P}'"],
)
def test_combined_shell_options_judge_the_script(ws: Path, command: str) -> None:
    """r2 item 9: -lc, -ec, -ic, -xc carry a script just like -c."""
    assert _bash(command, ws) is not None


def test_a_failed_seed_write_leaves_nothing_and_a_retry_seeds(
    tmp_path: Path, upload_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    """r2 item 10: a write that fails (ENOSPC) publishes no partial ignore file."""
    real_fsync = os.fsync
    calls = {"n": 0}

    def full_disk(fd: int) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(28, "No space left on device")
        real_fsync(fd)

    monkeypatch.setattr(file_routes.os, "fsync", full_disk)
    store = tmp_path / ".lexi" / "secrets"

    failed = _put(upload_client, ".lexi/secrets/a", MARKER.encode())

    assert failed.status_code == 500
    assert not (store / "a").exists()
    assert sorted(p.name for p in store.iterdir()) == []

    retried = _put(upload_client, ".lexi/secrets/a", MARKER.encode())

    assert retried.status_code == 200
    assert (store / "a").read_text(encoding="utf-8") == MARKER
    for name in (".gitignore", ".ignore"):
        assert (store / name).read_text(encoding="utf-8") == file_routes.SECRET_STORE_IGNORE
    assert sorted(p.name for p in store.iterdir()) == [".gitignore", ".ignore", "a"]


def test_a_partial_ignore_left_by_an_earlier_failure_is_completed(
    tmp_path: Path, upload_client: TestClient
) -> None:
    """r2 item 10: an empty or truncated seed does not count as seeded."""
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    (store / ".ignore").write_text("", encoding="utf-8")
    (store / ".gitignore").write_text(file_routes.SECRET_STORE_IGNORE[:10], encoding="utf-8")

    response = _put(upload_client, ".lexi/secrets/a", b"x")

    assert response.status_code == 200
    for name in (".gitignore", ".ignore"):
        assert (store / name).read_text(encoding="utf-8") == file_routes.SECRET_STORE_IGNORE
