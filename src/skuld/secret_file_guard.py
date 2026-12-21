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
  (Edit and Write record the file's previous text) and ``Grep`` in the store;
* ``Grep`` from a directory holding a store that no ``.ignore`` file keeps out;
* a Bash command that prints a store file: a program of :data:`READ_PROGRAMS` given the
  file (as an operand, ``opt=path`` or ``< path``), ``cp path /dev/stdout``,
  ``tee``/``read`` or a loop fed ``< path``, ``echo $(< path)``, and a recursive
  ``grep``/``rg`` from a directory holding a store that the command does not exclude.
  The judge splits lines, steps over shell keywords and wrappers (with their option
  values), and judges ``bash -c``/``eval`` strings, ``cd`` into the store, variables set
  earlier in the command, ``find -exec`` and ``xargs``.

Text is not a path: grep/rg/sed/awk patterns and scripts and heredoc bodies are not
judged. Allowed: ``mv``, ``cp``, ``ls``, ``chmod``, passing the path to any other
program, and ``program < path``. This is a guard against reading by mistake, not a
sandbox: a program that is not in the list (an interpreter told to print the file) and a
copy moved out of the store are not judged.

The guard fails closed: input it cannot read and any error of its own exit 2, which
Claude treats as a refusal, and the hook command maps every other failure (a missing
interpreter) to 2 as well (:func:`secret_file_guard_hook`).
"""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import re
import shlex
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from skuld.host_path_links import SECRET_STORE_PARENT, in_secret_store

MODULE = "skuld.secret_file_guard"
#: ``niuu platform secret-file-guard``: the entry point of a compiled (Nuitka) niuu.
FROZEN_SUBCOMMAND = ("platform", "secret-file-guard")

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
        "mawk",
        "more",
        "most",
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
#: Programs whose first operand is a pattern or script, not a file, with the options
#: that take a value and the ones among them that name a file.
_PATTERN_PROGRAMS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "grep": (
        frozenset(
            {"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file"}
            | {"--include", "--exclude", "--exclude-dir", "--exclude-from", "--label"}
        ),
        frozenset({"-f", "--file", "--exclude-from"}),
    ),
    "rg": (
        frozenset(
            {"-e", "-f", "-g", "-t", "-T", "-m", "-A", "-B", "-C", "-j", "-M", "-E", "-r"}
            | {"--regexp", "--file", "--glob", "--iglob", "--type", "--type-not"}
            | {"--max-count", "--max-depth", "--replace", "--type-add", "--sort", "--pre"}
            | {"--ignore-file", "--encoding", "--threads", "--max-columns"}
        ),
        frozenset({"-f", "--file", "--ignore-file"}),
    ),
    "sed": (
        frozenset({"-e", "-f", "-l", "--expression", "--file", "--line-length"}),
        frozenset({"-f", "--file"}),
    ),
    "awk": (frozenset({"-f", "-v", "-F", "--file", "--assign"}), frozenset({"-f", "--file"})),
}
_PATTERN_PROGRAMS["egrep"] = _PATTERN_PROGRAMS["fgrep"] = _PATTERN_PROGRAMS["grep"]
_PATTERN_PROGRAMS["gawk"] = _PATTERN_PROGRAMS["mawk"] = _PATTERN_PROGRAMS["awk"]
#: Options that hold the pattern, so no operand is the pattern.
_PATTERN_OPTIONS = frozenset({"-e", "-f", "--regexp", "--file", "--expression"})
#: Programs that print what they read on stdin.
_STDIN_PRINTERS = frozenset({"tee", "read", "mapfile", "readarray"})
#: Programs that print their arguments: ``echo "$(< path)"`` prints the file.
_ECHO_PROGRAMS = frozenset({"echo", "printf"})
#: Where a copy goes when it is printed (``cp path /dev/stdout``).
_STDOUT_DEVICES = frozenset(
    {"/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/1", "/dev/fd/2"}
    | {"/proc/self/fd/1", "/proc/self/fd/2"}
)
_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
#: Shell words that start or close a compound command; the program follows them.
_KEYWORDS = frozenset(
    {"if", "then", "elif", "else", "fi", "do", "done", "while", "until", "case", "esac"}
    | {"!", "{", "}", "[[", "]]", "function", "coproc"}
)
#: Closing words: a redirect after one feeds the whole compound command.
_CLOSERS = frozenset({"done", "fi", "}", "esac"})
_LOOP_HEADS = frozenset({"for", "select"})
#: Programs that run the rest of their words as the command, with their options that
#: take a value (``sudo -u root cat x``) and how many operands precede the command.
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "sudo": (frozenset({"-u", "-g", "-C", "-h", "-p", "-U", "-r", "-t", "-D"}), 0),
    "doas": (frozenset({"-u", "-C"}), 0),
    "env": (frozenset({"-u", "-C", "-S", "--unset", "--chdir", "--split-string"}), 0),
    "timeout": (frozenset({"-s", "-k", "--signal", "--kill-after"}), 1),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "stdbuf": (frozenset({"-i", "-o", "-e"}), 0),
    "time": (frozenset({"-f", "-o", "--format", "--output"}), 0),
    "nohup": (frozenset(), 0),
    "command": (frozenset(), 0),
    "builtin": (frozenset(), 0),
    "exec": (frozenset({"-a"}), 0),
    "xargs": (
        frozenset({"-I", "-n", "-L", "-P", "-d", "-E", "-s", "-a"})
        | {"--max-args", "--max-lines", "--max-procs", "--delimiter", "--arg-file"},
        0,
    ),
}
#: ``find`` actions that run a program on each file found.
_FIND_EXEC = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_INPUT_REDIRECTS = frozenset({"<", "<>", "<&"})
_REDIRECTS = frozenset({"<", ">", ">>", "<<<", "<>", ">|", "&>", "&>>", ">&", "<&"})
_HEREDOC = frozenset({"<<", "<<-"})
_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)
_VARIABLE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_HEREDOC_START = re.compile(r"<<(-?)\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\2")
_SUBSTITUTION = re.compile(r"\$\(|`")
_SUBSTITUTION_SPLIT = re.compile(r"[\s$()<>`|;&]+")
_GLOB_CHARS = frozenset("*?[")
_PUNCTUATION = ";&|()<>\n"
#: Shell operators, longest first: shlex returns a run of punctuation as one token
#: (``$(<`` reads as ``$``, ``(<``), so runs are cut into these.
_OPERATORS = sorted(
    {"&&", "||", "|&", ";;", ">>", "<<<", "<<-", "<<", "&>>", "&>", ">&", "<&", "<>", ">|"}
    | set(_PUNCTUATION),
    key=len,
    reverse=True,
)
_SEPARATORS = frozenset({";", "&&", "||", "|", "|&", "&", "(", ")", "\n", ";;"})

#: Tool input keys naming the file a tool reads or rewrites.
_FILE_TOOLS = {
    "Read": "file_path",
    "Edit": "file_path",
    "MultiEdit": "file_path",
    "Write": "file_path",
    "NotebookRead": "notebook_path",
    "NotebookEdit": "notebook_path",
}

REASON = (
    "Refused by Forge: {target} would show a file in a secret store (.lexi/secrets/). Its "
    "contents must never be shown, so they stay out of the session logs. Use the file by "
    "path instead: move or copy it (mv, cp), pass the path to the program that needs it, "
    "or redirect it into one (program < path). After moving or copying it out of the "
    "store, do not print or Read the destination either. Report only where it went."
)
SEARCH_REASON = (
    "Refused by Forge: {target} searches {root}, which holds the secret store {store}; a "
    "match there would print a secret into the session logs. Search a narrower path, or "
    "keep the store out: {remedy}."
)


class GuardInputError(ValueError):
    """The hook input is not a PreToolUse call this guard can judge."""


def _expand(raw: str, env: dict[str, str], home: str) -> str:
    text = _VARIABLE.sub(lambda m: env.get(m.group(1) or m.group(2), m.group(0)), raw)
    if text == "~" or text.startswith("~/"):
        text = home + text[1:]
    return text


def _spellings(raw: str, cwd: str, home: str, env: dict[str, str]) -> list[str]:
    """Absolute spellings of one written path: as written, canonical, and glob matches."""
    absolute = os.path.normpath(os.path.join(cwd, _expand(raw, env, home)))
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


def _store_ignored(store: str) -> bool:
    """Whether ripgrep skips *store*: its own ``.ignore`` (a regular file) holds ``*``."""
    ignore = os.path.join(store, ".ignore")
    if os.path.islink(ignore) or not os.path.isfile(ignore):
        return False
    with open(ignore, encoding="utf-8", errors="replace") as handle:
        return any(line.strip() == "*" for line in handle)


def stores_under(root: str, cwd: str, home: str) -> list[str]:
    """Existing secret stores at or below the directory *root*.

    Only the ``.lexi`` directories of *root*, its parent, the session's working directory
    and home are looked at: that is where a store is created. No tree is walked.
    """
    real_root = os.path.realpath(root)
    if not os.path.isdir(real_root):
        return []
    prefix = real_root.rstrip(os.sep) + os.sep
    found: list[str] = []
    bases = (real_root, os.path.dirname(real_root), os.path.realpath(cwd), os.path.realpath(home))
    for base in dict.fromkeys(bases):
        parent = os.path.join(base, SECRET_STORE_PARENT)
        if not os.path.isdir(parent):
            continue
        for entry in sorted(os.listdir(parent)):
            store = os.path.join(parent, entry)
            if not os.path.isdir(store) or not in_secret_store(store):
                continue
            real = os.path.realpath(store)
            if real == real_root or real.startswith(prefix):
                found.append(store)
    return list(dict.fromkeys(found))


def _strip_heredocs(command: str) -> str:
    """The command without heredoc bodies: their text is input, not words of a command."""
    out: list[str] = []
    pending: list[tuple[bool, str]] = []
    for line in command.split("\n"):
        if pending:
            strip_tabs, word = pending[0]
            if (line.lstrip("\t") if strip_tabs else line).strip() == word:
                pending.pop(0)
            continue
        out.append(line)
        for match in _HEREDOC_START.finditer(line):
            if line[max(0, match.start() - 1) : match.start()] == "<":
                continue  # ``<<<`` is a here-string
            pending.append((match.group(1) == "-", match.group(3)))
    return "\n".join(out)


def _cut_operators(token: str) -> Iterable[str]:
    while token:
        operator = next(op for op in _OPERATORS if token.startswith(op))
        yield operator
        token = token[len(operator) :]


def _words(command: str) -> list[str]:
    text = _strip_heredocs(command.replace("\\\n", " "))
    lexer = shlex.shlex(text, posix=True, punctuation_chars=_PUNCTUATION)
    lexer.whitespace = " \t\r"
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


@dataclass
class _Command:
    """One simple command, read the way the shell runs it."""

    keyword: str = ""
    assignments: list[tuple[str, str]] = field(default_factory=list)
    program: str = ""
    operands: list[str] = field(default_factory=list)
    inputs: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    via_xargs: bool = False


def _parse(words: list[str], env: dict[str, str]) -> _Command:
    command = _Command()
    rest: list[str] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word in _REDIRECTS or word in _HEREDOC:
            target = words[index + 1] if index + 1 < len(words) else ""
            if word in _INPUT_REDIRECTS:
                command.inputs.append(target)
            elif word not in _HEREDOC and word != "<<<":
                command.outputs.append(target)
            elif word == "<<<":
                rest.append(target)
            index += 2
            continue
        rest.append(word)
        index += 1
    index = 0
    while index < len(rest) and rest[index] in _KEYWORDS:
        command.keyword = rest[index]
        index += 1
    while index < len(rest):
        match = _ASSIGNMENT.match(rest[index])
        if not match:
            break
        command.assignments.append((match.group(1), match.group(2)))
        index += 1
    while index < len(rest):
        name = os.path.basename(_expand(rest[index], env, ""))
        if name not in _WRAPPERS:
            break
        value_options, positionals = _WRAPPERS[name]
        command.via_xargs = command.via_xargs or name == "xargs"
        index += 1
        while index < len(rest) and (rest[index].startswith("-") or _ASSIGNMENT.match(rest[index])):
            index += 2 if rest[index] in value_options else 1
        index += positionals
    if index < len(rest):
        command.program = os.path.basename(_expand(rest[index], env, ""))
        command.operands = rest[index + 1 :]
    return command


def _file_operands(program: str, operands: list[str]) -> list[str]:
    """The operands that name files (patterns and scripts dropped), and ``opt=path``
    values, and the words of a quoted command substitution."""
    out: list[str] = []
    value_options, file_options = _PATTERN_PROGRAMS.get(program, (frozenset(), frozenset()))
    pattern_given = any(
        word in _PATTERN_OPTIONS or word.split("=", 1)[0] in _PATTERN_OPTIONS for word in operands
    )
    pattern_pending = program in _PATTERN_PROGRAMS and not pattern_given
    index = 0
    while index < len(operands):
        word = operands[index]
        if word in value_options:
            if word in file_options and index + 1 < len(operands):
                out.append(operands[index + 1])
            index += 2
            continue
        index += 1
        if word.startswith("-") and len(word) > 1:
            if "=" in word:
                option, value = word.split("=", 1)
                if option not in value_options or option in file_options:
                    out.append(value)
            continue
        if pattern_pending:
            pattern_pending = False
            continue
        out.append(word)
    expanded: list[str] = []
    for word in out:
        expanded.append(word)
        if "=" in word:
            expanded.append(word.split("=", 1)[1])
        if _SUBSTITUTION.search(word):
            expanded.extend(piece for piece in _SUBSTITUTION_SPLIT.split(word) if piece)
    return expanded


def _search_roots(command: _Command) -> list[str]:
    roots = [w for w in _file_operands(command.program, command.operands) if w != "-"]
    return roots or ["."]


def _recursive_grep(operands: list[str]) -> bool:
    for word in operands:
        if word in {"--recursive", "--dereference-recursive", "--directories=recurse"}:
            return True
        if word.startswith("-") and not word.startswith("--") and ("r" in word or "R" in word):
            return True
    return any(
        word == "-d" and following == "recurse"
        for word, following in zip(operands, operands[1:], strict=False)
    )


def _option_values(operands: list[str], names: set[str]) -> list[str]:
    values: list[str] = []
    for index, word in enumerate(operands):
        option, _, attached = word.partition("=")
        if option in names:
            if attached:
                values.append(attached)
            elif index + 1 < len(operands):
                values.append(operands[index + 1])
    return values


def _excluded(store: str, patterns: list[str]) -> bool:
    """Whether an exclude pattern (``--exclude-dir=.lexi``, ``-g '!.lexi'``) names the
    store or its ``.lexi`` parent."""
    names = (SECRET_STORE_PARENT, os.path.basename(store))
    for pattern in patterns:
        for part in pattern.lstrip("!").strip("/").split("/"):
            if part in ("", "*", "**"):
                continue
            if any(fnmatch.fnmatch(name, part) for name in names):
                return True
    return False


_RG_NO_IGNORE_SHORT = re.compile(r"-[a-zA-Z]*u[a-zA-Z]*")


class _BashJudge:
    def __init__(self, cwd: str, home: str, env: dict[str, str] | None = None) -> None:
        self.cwd = cwd
        self.home = home
        self.env: dict[str, str] = env if env is not None else {"HOME": home}

    def _guarded(self, word: str) -> bool:
        return is_guarded(word, self.cwd, self.home, self.env)

    def _search(self, command: _Command) -> tuple[str, str, str] | None:
        """``(root, store, remedy)`` for a recursive search that reaches a store."""
        program, operands = command.program, command.operands
        if program in {"grep", "egrep", "fgrep"}:
            if not _recursive_grep(operands):
                return None
            excludes = _option_values(operands, {"--exclude-dir"})
            remedy = "add --exclude-dir=.lexi"
            rg_ignored = False
        elif program == "rg":
            excludes = [
                v for v in _option_values(operands, {"-g", "--glob", "--iglob"}) if v[:1] == "!"
            ]
            remedy = "add -g '!.lexi'"
            no_ignore = any(
                w.startswith("--no-ignore") or _RG_NO_IGNORE_SHORT.fullmatch(w) is not None
                for w in operands
            )
            rg_ignored = not no_ignore
        else:
            return None
        for root in _search_roots(command):
            path = os.path.normpath(os.path.join(self.cwd, _expand(root, self.env, self.home)))
            for store in stores_under(path, self.cwd, self.home):
                if _excluded(store, excludes) or (rg_ignored and _store_ignored(store)):
                    continue
                return root, store, remedy
        return None

    def _reads(self, command: _Command) -> str | None:
        """The offending part of one simple command, or None."""
        program = command.program
        files = _file_operands(program, command.operands)
        if program in READ_PROGRAMS:
            for word in [*files, *command.inputs]:
                if self._guarded(word):
                    return f"{program} {word}"
        if program in _STDIN_PRINTERS and any(self._guarded(w) for w in command.inputs):
            return f"{program} < ..."
        if any(w in _STDOUT_DEVICES for w in [*command.operands, *command.outputs]) and any(
            self._guarded(w) for w in [*files, *command.inputs]
        ):
            return f"{program} to the terminal"
        if program == "find" and self._find_reads_store(command.operands):
            return "find -exec"
        if program in _ECHO_PROGRAMS:
            for word in command.operands:
                if _SUBSTITUTION.search(word) and any(
                    self._guarded(piece) for piece in _file_operands("", [word])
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

    def judge(self, command: str) -> tuple[str, str | None] | None:
        """``(offending part, search root)`` for *command*, or None when it reads no
        secret store. The search root is set when a recursive search was refused."""
        try:
            tokens = _words(command)
        except ValueError:
            # Unbalanced quotes: Bash would refuse it too. Judge the plain words.
            tokens = command.split()
        pipeline_touches_store = False
        # One entry per open "(": the program a "$(" substitution feeds, "" for a subshell.
        parens: list[str | None] = []
        after_subshell = False
        for words, separator in _split_commands(tokens):
            command_ = _parse(words, self.env)
            program = command_.program
            for name, value in command_.assignments:
                self.env[name] = value
            if program == "export":
                for word in command_.operands:
                    match = _ASSIGNMENT.match(word)
                    if match:
                        self.env[match.group(1)] = match.group(2)
            if command_.keyword in _LOOP_HEADS or program in _LOOP_HEADS:
                loop = command_.operands if program in _LOOP_HEADS else words[1:]
                if len(loop) >= 2 and loop[1] == "in":
                    items = loop[2:]
                    chosen = next((i for i in items if self._guarded(i)), items[0] if items else "")
                    self.env[loop[0]] = chosen
                program = ""
            touches = any(
                self._guarded(w)
                for w in [*_file_operands(program, command_.operands), *command_.inputs]
            )
            in_substitution = bool(parens) and parens[-1] is not None
            outer = parens[-1] if in_substitution else None
            if outer and outer in READ_PROGRAMS and touches:
                return f"{outer} $(...)", None
            if (
                outer in _ECHO_PROGRAMS
                and not program
                and any(self._guarded(w) for w in command_.inputs)
            ):
                return f"{outer} $(< ...)", None
            if not program and any(self._guarded(w) for w in command_.inputs):
                if command_.keyword in _CLOSERS or (after_subshell and not in_substitution):
                    return "a loop or group fed < ...", None
            if program in _SHELLS and "-c" in command_.operands:
                index = command_.operands.index("-c")
                if index + 1 < len(command_.operands):
                    found = _BashJudge(self.cwd, self.home, self.env).judge(
                        command_.operands[index + 1]
                    )
                    if found is not None:
                        return found
            if program == "eval":
                found = _BashJudge(self.cwd, self.home, self.env).judge(" ".join(command_.operands))
                if found is not None:
                    return found
            offending = self._reads(command_)
            if offending is not None:
                return offending, None
            search = self._search(command_)
            if search is not None:
                root, store, remedy = search
                return f"`{program} {' '.join(command_.operands)}`", f"{root}\0{store}\0{remedy}"
            if pipeline_touches_store and command_.via_xargs and program in READ_PROGRAMS:
                return f"xargs {program}", None
            pipeline_touches_store = (pipeline_touches_store or touches) and separator in {
                "|",
                "|&",
            }
            if program in {"cd", "pushd"} and command_.operands:
                self.cwd = _spellings(command_.operands[0], self.cwd, self.home, self.env)[0]
            after_subshell = False
            if separator == "(":
                substitution = bool(words) and words[-1].endswith("$")
                parens.append(program if substitution else None)
            elif separator == ")":
                if parens and parens.pop() is None:
                    after_subshell = True
        return None


def _search_reason(target: str, packed: str) -> str:
    root, store, remedy = packed.split("\0")
    return SEARCH_REASON.format(target=target, root=root, store=store, remedy=remedy)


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
    if tool == "Grep":
        return _judge_grep(tool_input, cwd, home)
    if tool != "Bash":
        return None
    command = tool_input.get("command")
    if not isinstance(command, str):
        raise GuardInputError("Bash hook input has no command")
    found = _BashJudge(cwd, home).judge(command)
    if found is None:
        return None
    offending, search = found
    if search is not None:
        return _search_reason(offending, search)
    return REASON.format(target=f"`{offending}`")


def _judge_grep(tool_input: dict[str, Any], cwd: str, home: str) -> str | None:
    """Claude's Grep runs ``rg --hidden``: it honours ``.ignore`` but not outside git
    ``.gitignore``, so a store is safe from it only when its ``.ignore`` keeps it out."""
    raw = tool_input.get("path")
    root = raw if isinstance(raw, str) and raw else "."
    if is_guarded(root, cwd, home):
        return REASON.format(target=f"Grep {root}")
    pattern = tool_input.get("glob")
    excludes = [pattern] if isinstance(pattern, str) and pattern.startswith("!") else []
    path = os.path.normpath(os.path.join(cwd, _expand(root, {}, home)))
    for store in stores_under(path, cwd, home):
        if _store_ignored(store) or _excluded(store, excludes):
            continue
        return SEARCH_REASON.format(
            target="Grep", root=root, store=store, remedy="pass glob '!.lexi'"
        )
    return None


def secret_file_guard_hook() -> dict[str, Any]:
    """The ``PreToolUse`` entry that runs this guard, for a Claude settings overlay.

    The interpreter or binary is the broker's own (it has Skuld): Python runs the module
    with ``-I`` so a module in the workspace (the hook's working directory) cannot be
    imported instead; a compiled niuu runs ``niuu platform secret-file-guard``. Claude
    runs the command through a shell, and ``|| exit 2`` turns every failure to start the
    guard (a missing interpreter, a broken install) into a refusal.
    """
    if getattr(sys, "frozen", False) or "__compiled__" in globals():
        argv = [sys.executable, *FROZEN_SUBCOMMAND]
    else:
        argv = [sys.executable, "-I", "-m", MODULE]
    return {
        "matcher": "|".join([*_FILE_TOOLS, "Grep", "Bash"]),
        "hooks": [{"type": "command", "command": f"{shlex.join(argv)} || exit 2"}],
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
    except Exception as exc:  # noqa: BLE001 - fail closed: an error must block, not allow
        stderr.write(f"Forge secret-file guard failed ({type(exc).__name__}); call blocked\n")
        return 2
    if reason is not None:
        stdout.write(json.dumps(decision(reason)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
