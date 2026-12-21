"""The secret-file guard: Claude never shows a secret-store file (LEX-3019)."""

from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from skuld.file_routes import SECRET_STORE_GITIGNORE
from skuld.host_path_links import in_secret_store
from skuld.secret_file_guard import (
    READ_PROGRAMS,
    GuardInputError,
    judge,
    main,
    secret_file_guard_hook,
)
from skuld.transports.tmux_interactive import TmuxInteractiveTransport

MARKER = "LEX3019-SYNTHETIC-0000"
WORKSPACE = "/w/project"


def _call(tool: str, cwd: str = WORKSPACE, **tool_input: Any) -> dict[str, Any]:
    return {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "tool_input": tool_input,
        "cwd": cwd,
    }


def _bash(command: str, cwd: str = WORKSPACE) -> str | None:
    return judge(_call("Bash", cwd, command=command))


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("/w/.lexi/secrets/K-abcdef12.txt", True),
        ("/home/u/.lexi/secrets/x", True),
        ("/w/.LEXI/Secrets/x", True),
        ("/w/.lexi/tokens/x", True),
        ("/w/.lexi/secrets", True),
        ("/w/.lexi/config/agents.json", False),
        ("/w/src/skuld/token_scope.py", False),
        ("/w/secrets/x", False),
        ("/w/.lexi", False),
    ],
)
def test_in_secret_store_follows_the_secret_substring_rule(path: str, expected: bool) -> None:
    assert in_secret_store(path) is expected


@pytest.mark.parametrize("tool", ["Read", "Edit", "MultiEdit", "Write"])
@pytest.mark.parametrize(
    "path",
    [
        ".lexi/secrets/x",
        "~/.lexi/secrets/x",
        "../.lexi/secrets/x",
        "/w/project/.lexi/secrets/OPENAI_API_KEY-abcdef12.txt",
        "./sub/../.lexi/secrets/x",
    ],
)
def test_file_tools_are_refused_in_a_secret_store(tool: str, path: str) -> None:
    reason = judge(_call(tool, file_path=path))
    assert reason is not None
    assert path in reason
    assert "mv, cp" in reason


@pytest.mark.parametrize(
    ("tool", "key"), [("NotebookRead", "notebook_path"), ("NotebookEdit", "notebook_path")]
)
def test_notebook_tools_are_refused_in_a_secret_store(tool: str, key: str) -> None:
    assert judge(_call(tool, **{key: ".lexi/secrets/n.ipynb"})) is not None


def test_grep_of_a_secret_store_is_refused_and_elsewhere_allowed() -> None:
    assert judge(_call("Grep", pattern="sk-", path=".lexi/secrets")) is not None
    assert judge(_call("Grep", pattern="sk-", path="src")) is None
    assert judge(_call("Grep", pattern="sk-")) is None


@pytest.mark.parametrize(
    "path",
    [
        "src/skuld/token_scope.py",
        "README.md",
        ".lexi/config/agents.json",
        "/home/u/notes/secrets.md",
        "credentials_test.py",
    ],
)
def test_reads_of_ordinary_files_are_allowed(path: str) -> None:
    assert judge(_call("Read", file_path=path)) is None
    assert _bash(f"cat {path}") is None


def test_a_symlink_into_a_secret_store_is_refused(tmp_path: Path) -> None:
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    (store / "k.txt").write_text(MARKER, encoding="utf-8")
    (tmp_path / "innocent.txt").symlink_to(store / "k.txt")

    assert judge(_call("Read", str(tmp_path), file_path="innocent.txt")) is not None
    assert _bash("cat innocent.txt", str(tmp_path)) is not None


@pytest.mark.parametrize(
    "command",
    [
        "cat .lexi/secrets/x",
        "cat ~/.lexi/secrets/x",
        "cat $HOME/.lexi/secrets/x",
        "head -c 10 ../.lexi/secrets/x",
        "less .lexi/secrets/x",
        "tail -n1 .lexi/secrets/x",
        "grep sk- .lexi/secrets/x",
        "rg -uu sk- .lexi/secrets",
        "base64 .lexi/secrets/x",
        "xxd .lexi/secrets/x",
        "sed -n 1p .lexi/secrets/x",
        "awk 1 .lexi/secrets/x",
        "vim .lexi/secrets/x",
        "source .lexi/secrets/x",
        ". .lexi/secrets/x",
        "cat .lexi/secrets/*",
        "cat < .lexi/secrets/x",
        "< .lexi/secrets/x cat",
        "sudo cat .lexi/secrets/x",
        "env -i cat .lexi/secrets/x",
        "timeout 5 cat .lexi/secrets/x",
        "dd if=.lexi/secrets/x",
        "mv .lexi/secrets/x d && cat d/../.lexi/secrets/y",
        "F=.lexi/secrets/x; cat $F",
        "export F=.lexi/secrets/x && head ${F}",
        "cd .lexi/secrets && cat x",
        "ls .lexi/secrets | xargs cat",
        "find .lexi/secrets -type f -exec cat {} \\;",
        "echo $(< .lexi/secrets/x)",
        'echo "$(< .lexi/secrets/x)"',
        'printf %s "`cat .lexi/secrets/x`"',
        'cat "$(echo .lexi/secrets/x)"',
        "diff <(cat .lexi/secrets/x) other",
        "/usr/bin/cat .lexi/secrets/x",
    ],
)
def test_bash_reads_of_a_secret_store_are_refused(command: str) -> None:
    assert _bash(command) is not None


@pytest.mark.parametrize(
    "command",
    [
        "mv .lexi/secrets/x dest/x",
        "mv .lexi/secrets/OPENAI_API_KEY-abcdef12.txt ~/.config/app/key",
        "cp ~/.lexi/secrets/x /tmp/y",
        "cp ../.lexi/secrets/x .",
        "ls -la .lexi/secrets",
        "chmod 600 .lexi/secrets/x",
        "gh auth login --with-token < .lexi/secrets/x",
        "tool --token-file .lexi/secrets/x",
        "export T=$(<.lexi/secrets/x)",
        "mkdir -p .lexi/secrets && mv a .lexi/secrets/",
        "cat src/skuld/token_scope.py",
        "grep -rn token src/",
        "mv .lexi/secrets/x d && echo moved",
        "wc -c .lexi/secrets/x",
        "cd .lexi/secrets && ls",
    ],
)
def test_bash_use_by_path_is_allowed(command: str) -> None:
    assert _bash(command) is None


def test_other_tools_are_not_judged() -> None:
    assert judge(_call("Glob", pattern=".lexi/secrets/*")) is None
    assert judge(_call("WebFetch", url="https://example.com")) is None


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"tool_name": "Read", "cwd": WORKSPACE},
        {"tool_name": "Read", "tool_input": {}, "cwd": "relative"},
        {"tool_name": "Bash", "tool_input": {}, "cwd": WORKSPACE},
    ],
)
def test_input_it_cannot_judge_raises(payload: Any) -> None:
    with pytest.raises(GuardInputError):
        judge(payload)


def test_main_writes_a_deny_decision_for_a_secret_read() -> None:
    out = io.StringIO()
    code = main(io.StringIO(json.dumps(_call("Read", file_path=".lexi/secrets/x"))), out)

    assert code == 0
    answer = json.loads(out.getvalue())["hookSpecificOutput"]
    assert answer["hookEventName"] == "PreToolUse"
    assert answer["permissionDecision"] == "deny"
    assert ".lexi/secrets/x" in answer["permissionDecisionReason"]


def test_main_is_silent_for_an_allowed_call() -> None:
    out = io.StringIO()
    code = main(io.StringIO(json.dumps(_call("Bash", command="mv .lexi/secrets/x d/"))), out)

    assert code == 0
    assert out.getvalue() == ""


def test_main_blocks_input_it_cannot_read() -> None:
    err = io.StringIO()
    assert main(io.StringIO("not json"), io.StringIO(), err) == 2
    assert "could not judge" in err.getvalue()


def test_the_hook_command_runs_the_guard_from_any_directory(tmp_path: Path) -> None:
    """The settings entry is the command Claude runs; run it as Claude would."""
    # A module in the hook's working directory must not shadow the guard (-I).
    (tmp_path / "skuld.py").write_text("raise SystemExit(0)\n", encoding="utf-8")
    entry = secret_file_guard_hook()
    command = entry["hooks"][0]["command"]
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    def run(payload: dict[str, Any]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            shell=True,
            cwd=tmp_path,
            env=env,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
        )

    denied = run(_call("Bash", str(tmp_path), command="cat .lexi/secrets/x"))
    allowed = run(_call("Bash", str(tmp_path), command="mv .lexi/secrets/x d/"))

    assert entry["hooks"][0]["type"] == "command"
    assert set(entry["matcher"].split("|")) >= {"Read", "Edit", "Write", "Grep", "Bash"}
    assert denied.returncode == 0, denied.stderr
    assert json.loads(denied.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stdout == ""


def test_read_programs_hold_the_named_readers() -> None:
    assert {"cat", "head", "less", "grep"} <= READ_PROGRAMS
    assert not {"mv", "cp", "ls", "chmod"} & READ_PROGRAMS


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


def test_overlay_turns_bash_edit_diff_off_and_installs_the_guard_first(tmp_path: Path) -> None:
    settings, _ = _overlay(tmp_path, sdk_port=8081, skip_permissions=True)

    assert settings["bashEditDiffEnabled"] is False
    pre_tool = settings["hooks"]["PreToolUse"]
    assert pre_tool[0] == secret_file_guard_hook()
    # The broker's own HTTP hook still sees every tool call.
    assert any(hook["type"] == "http" for entry in pre_tool for hook in entry["hooks"])


def test_overlay_is_written_and_passed_without_broker_hooks(tmp_path: Path) -> None:
    settings, argv = _overlay(tmp_path)

    assert "--settings" in argv
    assert settings == {
        "bashEditDiffEnabled": False,
        "hooks": {"PreToolUse": [secret_file_guard_hook()]},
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


# --- The upload route seeds the store's .gitignore --------------------------------


@pytest.fixture
def upload_client(tmp_path: Path):
    from skuld.broker import app, broker

    original = broker.workspace_dir
    broker.workspace_dir = str(tmp_path)
    yield TestClient(app, raise_server_exceptions=False, headers={"x-niuu-room-role": "owner"})
    broker.workspace_dir = original


def test_raw_upload_into_a_secret_store_seeds_its_gitignore(
    tmp_path: Path, upload_client: TestClient
) -> None:
    response = upload_client.put(
        "/api/files/upload",
        params={"path": ".lexi/secrets/K-abcdef12.txt"},
        content=MARKER.encode(),
    )

    assert response.status_code == 200
    ignore = tmp_path / ".lexi" / "secrets" / ".gitignore"
    assert ignore.read_text(encoding="utf-8") == SECRET_STORE_GITIGNORE
    git = ["git", "-C", str(tmp_path)]
    subprocess.run([*git, "init", "-q"], check=True)
    status = subprocess.run(
        [*git, "status", "--porcelain", "--untracked-files=all"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert ".lexi" not in status.stdout


def test_multipart_upload_into_a_secret_store_seeds_its_gitignore(
    tmp_path: Path, upload_client: TestClient
) -> None:
    (tmp_path / ".lexi" / "secrets").mkdir(parents=True)
    response = upload_client.post(
        "/api/files/upload",
        params={"path": ".lexi/secrets"},
        files=[("files", ("K-abcdef12.txt", io.BytesIO(MARKER.encode()), "text/plain"))],
    )

    assert response.status_code == 200
    assert (tmp_path / ".lexi" / "secrets" / ".gitignore").is_file()


def test_an_existing_store_gitignore_is_kept(tmp_path: Path, upload_client: TestClient) -> None:
    store = tmp_path / ".lexi" / "secrets"
    store.mkdir(parents=True)
    (store / ".gitignore").write_text("mine\n", encoding="utf-8")

    upload_client.put("/api/files/upload", params={"path": ".lexi/secrets/a"}, content=b"x")

    assert (store / ".gitignore").read_text(encoding="utf-8") == "mine\n"


def test_an_ordinary_upload_seeds_nothing(tmp_path: Path, upload_client: TestClient) -> None:
    upload_client.put("/api/files/upload", params={"path": ".lexi/config/a.json"}, content=b"{}")

    assert not (tmp_path / ".lexi" / "config" / ".gitignore").exists()
    assert not (tmp_path / ".gitignore").exists()
