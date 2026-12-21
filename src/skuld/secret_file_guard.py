"""Refuse an agent's reads of secret-store files (LEX-3019).

A Lexi secret attachment lands in the session workspace under ``.lexi/secrets/``
(LEX-3016). The agent uses it by path: it moves it, copies it, hands the path to a
command or redirects the file into one. It must never print it: whatever a tool shows
the model is kept in the CLI's session log and in Forge's transcript.

Claude Code runs this module as a ``PreToolUse`` command hook (the per-launch
``--settings`` overlay Skuld writes, ``TmuxInteractiveTransport``). It reads the hook
input on stdin and, for a call that would show a secret-store file's contents, writes a
``deny`` decision whose reason the agent sees. Every other call gets no output (allowed).

Refused, for a path in a secret store (``host_path_links.in_secret_store``):

* ``Read``, ``Edit``, ``MultiEdit``, ``Write``, ``NotebookRead``, ``NotebookEdit``
  (Edit and Write record the file's previous text) and ``Grep`` with that path;
* a Bash command whose program prints or opens files (:data:`READ_PROGRAMS`: ``cat``,
  ``head``, ``less``, ``grep``, ``sed``, ``base64``, editors, ``source`` …) and names a
  store path as an argument, an ``opt=path`` value or a redirect, also behind ``sudo``,
  ``env``, ``xargs``, ``find -exec``, ``cd`` into the store, or a variable set earlier
  in the same command.

Allowed: ``mv``, ``cp``, ``ls``, ``chmod``, passing the path to any other program, and
``program < path``. This is a guard against reading by mistake, not a sandbox: a
program that is not in the list (an interpreter told to print the file) is not judged.

Malformed hook input exits 2, which Claude treats as a refusal: a guard that cannot
judge a call does not let it through.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import sys
from collections.abc import Iterable
from typing import Any

from skuld.host_path_links import in_secret_store

#: Programs that print, page, search, encode or edit the files they are given.
READ_PROGRAMS = frozenset(
    {
        ".",
        "ack",
        "ag",
        "awk",
        "base32",
        "base64",
        "basenc",
        "bat",
        "batcat",
        "cat",
        "cmp",
        "column",
        "comm",
        "cut",
        "dd",
        "diff",
        "egrep",
        "emacs",
        "fgrep",
        "fmt",
        "fold",
        "gawk",
        "grep",
        "hd",
        "head",
        "hexdump",
        "iconv",
        "jq",
        "less",
        "more",
        "most",
        "mawk",
        "nano",
        "nl",
        "nvim",
        "od",
        "paste",
        "pr",
        "rev",
        "rg",
        "sed",
        "sort",
        "source",
        "strings",
        "tac",
        "tail",
        "uniq",
        "vi",
        "view",
        "vim",
        "xxd",
        "yq",
        "zcat",
        "zless",
        "zmore",
    }
)
#: Programs that run the rest of their words as the command (``sudo cat x``).
_WRAPPERS = frozenset({"sudo", "env", "command", "exec", "nice", "nohup", "time", "stdbuf"})
#: Wrappers whose first operand is not the command (``timeout 5 cat x``).
_WRAPPERS_WITH_ARGUMENT = frozenset({"timeout"})
#: Programs that print their arguments: ``echo "$(< path)"`` prints the file.
_ECHO_PROGRAMS = frozenset({"echo", "printf"})
#: ``find`` actions that run a program on each file found.
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
#: Tokens that end one simple command and start the next.
_SEPARATORS = frozenset({";", "&&", "||", "|", "|&", "&", "(", ")", "\n", ";;"})
_REDIRECTS = frozenset({"<", ">", ">>", "<<<", "<>", ">|", "&>", "&>>", ">&", "<&"})
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_GLOB_CHARS = frozenset("*?[")

#: Tool input keys naming the file a tool reads or rewrites.
_FILE_TOOLS = {
    "Read": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookRead": "notebook_path",
    "NotebookEdit": "notebook_path",
    "Grep": "path",
}

REASON = (
    "Refused by Forge: {target} is in a secret store (.lexi/secrets/). Its contents must "
    "never be shown, so they stay out of the session logs. Use the file by path instead: "
    "move or copy it (mv, cp), pass the path to the program that needs it, or redirect it "
    "into one (program < path). Report only where it went."
)


class GuardInputError(ValueError):
    """The hook input is not a PreToolUse call this guard can judge."""


def _spellings(raw: str, cwd: str, home: str, env: dict[str, str]) -> list[str]:
    """Absolute spellings of one written path: as written, canonical, and glob matches."""
    text = _VARIABLE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), raw)
    if text == "~" or text.startswith("~/"):
        text = home + text[1:]
    absolute = os.path.normpath(os.path.join(cwd, text))
    out = [absolute, os.path.realpath(absolute)]
    if _GLOB_CHARS & set(absolute):
        for match in glob.glob(absolute, include_hidden=True):
            out.extend((match, os.path.realpath(match)))
    return out


def is_guarded(raw: str, cwd: str, home: str, env: dict[str, str] | None = None) -> bool:
    """Whether the path written as *raw* (relative to *cwd*) is in a secret store."""
    if not raw:
        return False
    return any(in_secret_store(spelling) for spelling in _spellings(raw, cwd, home, env or {}))


_PUNCTUATION = ";&|()<>"
#: Shell operators, longest first: shlex returns a run of punctuation as one token
#: (``$(<`` reads as ``$``, ``(<``), so runs are cut into these.
_OPERATORS = sorted(
    {"&&", "||", "|&", ";;", ">>", "<<<", "<<", "&>>", "&>", ">&", "<&", "<>", ">|"}
    | set(_PUNCTUATION),
    key=len,
    reverse=True,
)


def _cut_operators(token: str) -> Iterable[str]:
    while token:
        operator = next(op for op in _OPERATORS if token.startswith(op))
        yield operator
        token = token[len(operator) :]


def _words(command: str) -> list[str]:
    lexer = shlex.shlex(command, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace_split = True
    lexer.commenters = ""
    words: list[str] = []
    for token in lexer:
        if token and all(char in _PUNCTUATION for char in token):
            words.extend(_cut_operators(token))
            continue
        words.append(token)
    return words


def _split_commands(tokens: list[str]) -> list[tuple[list[str], str]]:
    """Simple commands, each with the separator that ended it."""
    commands: list[tuple[list[str], str]] = []
    current: list[str] = []
    for token in tokens:
        if token in _SEPARATORS:
            commands.append((current, token))
            current = []
            continue
        current.append(token)
    commands.append((current, ""))
    return commands


def _program(words: list[str]) -> tuple[str, list[str]]:
    """The program a simple command runs (behind wrappers) and its operands."""
    index = 0
    while index < len(words):
        word = words[index]
        name = os.path.basename(word)
        if word in _REDIRECTS:
            index += 2
            continue
        if _ASSIGNMENT.match(word) or word.startswith("-") and index > 0:
            index += 1
            continue
        if name in _WRAPPERS:
            index += 1
            continue
        if name in _WRAPPERS_WITH_ARGUMENT:
            index += 2
            continue
        if name == "xargs":
            index += 1
            while index < len(words) and words[index].startswith("-"):
                index += 1
            continue
        return name, words[index + 1 :]
    return "", []


_SUBSTITUTION = re.compile(r"\$\(|`")
_SUBSTITUTION_SPLIT = re.compile(r"[\s$()<>`|;&]+")


def _operands(words: Iterable[str]) -> Iterable[str]:
    """Every word that may name a file: itself, the value of ``opt=value``, and the
    words of a quoted command substitution (``"$(< path)"``)."""
    for word in words:
        if word in _REDIRECTS:
            continue
        yield word
        if "=" in word:
            yield word.split("=", 1)[1]
        if _SUBSTITUTION.search(word):
            yield from (piece for piece in _SUBSTITUTION_SPLIT.split(word) if piece)


class _BashJudge:
    def __init__(self, cwd: str, home: str) -> None:
        self.cwd = cwd
        self.home = home
        self.env: dict[str, str] = {"HOME": home}

    def _guarded(self, word: str) -> bool:
        return is_guarded(word, self.cwd, self.home, self.env)

    def _reads_store(self, program: str, operands: list[str], words: list[str]) -> str | None:
        if program in READ_PROGRAMS:
            if in_secret_store(self.cwd) or in_secret_store(os.path.realpath(self.cwd)):
                return f"{program} in {self.cwd}"
            for word in _operands(words):
                if self._guarded(word):
                    return f"{program} {word}"
        if program == "find" and self._find_reads_store(operands):
            return "find -exec"
        if program in _ECHO_PROGRAMS:
            for word in operands:
                if _SUBSTITUTION.search(word) and any(
                    self._guarded(piece) for piece in _operands([word])
                ):
                    return f"{program} {word}"
        return None

    def _find_reads_store(self, operands: list[str]) -> bool:
        if not any(self._guarded(word) for word in operands):
            return False
        for index, word in enumerate(operands):
            if word in _FIND_EXEC and index + 1 < len(operands):
                if os.path.basename(operands[index + 1]) in READ_PROGRAMS:
                    return True
        return False

    def judge(self, command: str) -> str | None:
        """The offending part of *command*, or None when it reads no secret store."""
        try:
            tokens = _words(command)
        except ValueError as exc:
            # Unbalanced quotes: Bash would refuse it too. Judge the plain words.
            tokens = command.split()
            if not tokens:
                raise GuardInputError(f"cannot read the command: {exc}") from exc
        pipeline_touches_store = False
        substituting = ""
        for words, separator in _split_commands(tokens):
            program, operands = _program(words)
            if substituting and not program and any(self._guarded(w) for w in _operands(words)):
                return f"{substituting} $(< ...)"
            substituting = ""
            if separator == "(" and words and words[-1].endswith("$"):
                # ``echo $(< path)``: the next command's output becomes these words.
                if program in READ_PROGRAMS | _ECHO_PROGRAMS:
                    substituting = program
            for word in words:
                match = _ASSIGNMENT.match(word)
                if match and not program:
                    self.env[match.group(1)] = match.group(2)
            if program == "export":
                for word in operands:
                    match = _ASSIGNMENT.match(word)
                    if match:
                        self.env[match.group(1)] = match.group(2)
            offending = self._reads_store(program, operands, words)
            if offending is not None:
                return offending
            touches = any(self._guarded(word) for word in _operands(words))
            if (
                pipeline_touches_store
                and words
                and os.path.basename(words[0]) == "xargs"
                and program in READ_PROGRAMS
            ):
                return f"xargs {program}"
            pipeline_touches_store = (pipeline_touches_store or touches) and separator in {
                "|",
                "|&",
            }
            if program == "cd" and operands:
                self.cwd = _spellings(operands[0], self.cwd, self.home, self.env)[0]
        return None


def judge(payload: dict[str, Any]) -> str | None:
    """The deny reason for one PreToolUse hook input, or None to let it run."""
    if not isinstance(payload, dict):
        raise GuardInputError("hook input is not a JSON object")
    tool = payload.get("tool_name")
    tool_input = payload.get("tool_input")
    cwd = payload.get("cwd")
    if not isinstance(tool, str) or not isinstance(tool_input, dict):
        raise GuardInputError("hook input has no tool_name and tool_input")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        raise GuardInputError("hook input has no absolute cwd")
    home = os.path.expanduser("~")
    key = _FILE_TOOLS.get(tool)
    if key is not None:
        target = tool_input.get(key)
        if isinstance(target, str) and is_guarded(target, cwd, home):
            return REASON.format(target=target)
        return None
    if tool != "Bash":
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        raise GuardInputError("Bash hook input has no command")
    offending = _BashJudge(cwd, home).judge(command)
    if offending is None:
        return None
    return REASON.format(target=f"`{offending}`")


def secret_file_guard_hook() -> dict[str, Any]:
    """The ``PreToolUse`` entry that runs this guard, for a Claude settings overlay.

    The interpreter is the broker's own (it has Skuld installed); ``-I`` keeps a module
    in the workspace (the hook's working directory) from being imported instead.
    """
    command = f"{shlex.quote(sys.executable)} -I -m skuld.secret_file_guard"
    return {
        "matcher": "|".join([*_FILE_TOOLS, "Bash"]),
        "hooks": [{"type": "command", "command": command}],
    }


def decision(reason: str) -> dict[str, Any]:
    """The hook answer that refuses a call with *reason* shown to the agent."""
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def main(stdin: Any = None, stdout: Any = None, stderr: Any = None) -> int:
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    try:
        reason = judge(json.loads(stdin.read()))
    except (GuardInputError, json.JSONDecodeError) as exc:
        # Exit 2 blocks the call; stderr is the reason Claude shows.
        stderr.write(f"Forge secret-file guard could not judge this call: {exc}\n")
        return 2
    if reason is not None:
        stdout.write(json.dumps(decision(reason)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
