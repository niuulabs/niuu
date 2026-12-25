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
from pathlib import Path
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
    """Whether ripgrep's ignore rules skip *store*: its own ``.ignore`` (a regular file)
    holds the seeded ``*`` rule and no later ``!`` line re-includes anything."""
    ignore = os.path.join(store, ".ignore")
    if os.path.islink(ignore) or not os.path.isfile(ignore):
        return False
    with open(ignore, encoding="utf-8", errors="replace") as handle:
        lines = [line.strip() for line in handle]
    if "*" not in lines:
        return False
    after = lines[len(lines) - lines[::-1].index("*") :]
    return not any(line.startswith("!") for line in after)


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


def _store_files(store: str, root: str) -> list[tuple[str, str]]:
    """``(name, path relative to root)`` of every file in *store*."""
    out: list[tuple[str, str]] = []
    real_root = os.path.realpath(root)
    for directory, _dirs, files in os.walk(store):
        for name in files:
            path = os.path.realpath(os.path.join(directory, name))
            out.append((name, os.path.relpath(path, real_root)))
    return out


def _expand_braces(pattern: str) -> list[str]:
    match = re.search(r"\{([^{}]*)\}", pattern)
    if match is None:
        return [pattern]
    head, tail = pattern[: match.start()], pattern[match.end() :]
    return [x for part in match.group(1).split(",") for x in _expand_braces(head + part + tail)]


def _glob_matches(pattern: str, name: str, relative: str) -> bool:
    return any(
        fnmatch.fnmatch(name, p) or fnmatch.fnmatch(relative, p.lstrip("/"))
        for p in _expand_braces(pattern)
    )


def _covers_store(pattern: str, store: str) -> bool:
    """Whether an exclusion (``!.lexi``, ``!.lexi/secrets/**``, ``.lexi``) names the
    store or its ``.lexi`` parent itself, not just something inside it."""
    core = pattern.lstrip("!").strip()
    while core.startswith(("./", "**/")):
        core = core[2:] if core.startswith("./") else core[3:]
    for suffix in ("/**", "/*", "/"):
        if core.endswith(suffix):
            core = core[: -len(suffix)]
    targets = (SECRET_STORE_PARENT, f"{SECRET_STORE_PARENT}/{os.path.basename(store)}")
    return any(fnmatch.fnmatch(target, p) for p in _expand_braces(core) for target in targets)


#: rg type names whose files a secret could be, by extension (``rg -t txt``).
_TYPE_EXTENSIONS = {"txt": (".txt",), "text": (".txt",), "all": ("",)}


def _rg_reaches(
    store: str,
    root: str,
    *,
    hidden: bool,
    no_ignore: bool,
    globs: list[str],
    types: list[str],
) -> bool:
    """Whether ripgrep searching *root* with these flags opens a file of *store*.

    A negative glob naming the store keeps it out. A positive glob is an override: it beats
    ignore files and the hidden rule, so it reaches the store when it matches a store file
    and keeps everything else out when it does not. Types only narrow. Otherwise rg skips
    the hidden ``.lexi`` unless ``--hidden`` (or the root is inside it), and then skips the
    store when its ``.ignore`` holds and ``--no-ignore`` is not given.
    """
    if any(g.startswith("!") and _covers_store(g, store) for g in globs):
        return False
    files = _store_files(store, root)
    if not files:
        return False
    positives = [g for g in globs if not g.startswith("!")]
    if positives:
        return any(_glob_matches(g, name, rel) for g in positives for name, rel in files)
    if types:
        extensions = tuple(ext for t in types for ext in _TYPE_EXTENSIONS.get(t, (f".{t}",)))
        if not any(name.endswith(extensions) for name, _rel in files):
            return False
    root_parts = Path(os.path.realpath(root)).parts
    inside_lexi = SECRET_STORE_PARENT in root_parts
    if not hidden and not inside_lexi:
        return False
    return no_ignore or not _store_ignored(store)


@dataclass
class _Options:
    """A program's operands read the way its option parser reads them."""

    positionals: list[str] = field(default_factory=list)
    values: dict[str, list[str]] = field(default_factory=dict)
    flags: list[str] = field(default_factory=list)
    pattern_given: bool = False


#: For each pattern program: the options that take a value, and those whose value is a
#: pattern (so no operand is) or a file (judged as a path).
_OPTION_TABLE: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str]]] = {
    "grep": (
        frozenset(
            {"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--regexp", "--file"}
            | {"--include", "--exclude", "--exclude-dir", "--exclude-from", "--label"}
            | {"--max-count", "--context", "--before-context", "--after-context"}
            | {"--directories", "--devices"}
        ),
        frozenset({"-e", "-f", "--regexp", "--file"}),
        frozenset({"-f", "--file", "--exclude-from"}),
    ),
    "rg": (
        frozenset(
            {"-e", "-f", "-g", "-t", "-T", "-m", "-A", "-B", "-C", "-j", "-M", "-E", "-r"}
            | {"--regexp", "--file", "--glob", "--iglob", "--type", "--type-not"}
            | {"--max-count", "--max-depth", "--replace", "--type-add", "--sort", "--pre"}
            | {"--ignore-file", "--encoding", "--threads", "--max-columns", "--context"}
        ),
        frozenset({"-e", "-f", "--regexp", "--file"}),
        frozenset({"-f", "--file", "--ignore-file"}),
    ),
    "sed": (
        frozenset({"-e", "-f", "-l", "--expression", "--file", "--line-length"}),
        frozenset({"-e", "-f", "--expression", "--file"}),
        frozenset({"-f", "--file"}),
    ),
    "awk": (
        frozenset({"-f", "-v", "-F", "--file", "--assign", "--field-separator"}),
        frozenset({"-f", "--file"}),
        frozenset({"-f", "--file"}),
    ),
}
_OPTION_TABLE["egrep"] = _OPTION_TABLE["fgrep"] = _OPTION_TABLE["grep"]
_OPTION_TABLE["gawk"] = _OPTION_TABLE["mawk"] = _OPTION_TABLE["awk"]


def _read_options(program: str, operands: list[str]) -> _Options:
    """Split *operands* into positionals, option values (attached ``-eX``, ``--x=y`` or
    the next word) and flags, as getopt would for *program*."""
    value_options, pattern_options, _files = _OPTION_TABLE.get(
        program, (frozenset(), frozenset(), frozenset())
    )
    short_values = {o[1] for o in value_options if len(o) == 2}
    out = _Options()

    def add(option: str, value: str) -> None:
        out.values.setdefault(option, []).append(value)
        if option in pattern_options:
            out.pattern_given = True

    index = 0
    while index < len(operands):
        word = operands[index]
        index += 1
        if word == "--":
            out.positionals.extend(operands[index:])
            break
        if word.startswith("--"):
            option, equals, value = word.partition("=")
            if equals:
                add(option, value)
            elif option in value_options and index < len(operands):
                add(option, operands[index])
                index += 1
            else:
                out.flags.append(option)
            continue
        if word.startswith("-") and len(word) > 1:
            for position, letter in enumerate(word[1:], start=1):
                if letter not in short_values:
                    out.flags.append(f"-{letter}")
                    continue
                attached = word[position + 1 :]
                if attached:
                    add(f"-{letter}", attached)
                elif index < len(operands):
                    add(f"-{letter}", operands[index])
                    index += 1
                break
            continue
        out.positionals.append(word)
    return out


def _file_operands(program: str, operands: list[str]) -> list[str]:
    """The operands that name files (patterns and scripts dropped), file-valued option
    values, and ``opt=path`` values of other programs."""
    if program in _OPTION_TABLE:
        options = _read_options(program, operands)
        files = list(options.positionals)
        if not options.pattern_given and files:
            files = files[1:]
        for option in _OPTION_TABLE[program][2]:
            files.extend(options.values.get(option, []))
        return files
    out: list[str] = []
    for word in operands:
        if word.startswith("-") and len(word) > 1:
            if "=" in word:
                out.append(word.split("=", 1)[1])
            continue
        out.append(word)
        if "=" in word:
            out.append(word.split("=", 1)[1])
    return out


def _substitutions(text: str) -> list[str]:
    """The commands inside ``$(…)``, ``<(…)``, ``>(…)`` and backticks of *text*, outside
    single quotes (``$((…))`` arithmetic is not a command)."""
    found: list[str] = []
    index = 0
    quote = ""
    while index < len(text):
        char = text[index]
        if char == "\\" and quote != "'":
            index += 2
            continue
        if quote == "'":
            quote = "" if char == "'" else quote
            index += 1
            continue
        if char == "'" and not quote:
            quote = "'"
            index += 1
            continue
        if char == '"':
            quote = "" if quote == '"' else '"'
            index += 1
            continue
        if char == "`":
            end = text.find("`", index + 1)
            if end == -1:
                break
            found.append(text[index + 1 : end])
            index = end + 1
            continue
        if (
            char in "$<>"
            and text[index + 1 : index + 2] == "("
            and text[index + 2 : index + 3] != "("
        ):
            depth, cursor = 1, index + 2
            while cursor < len(text) and depth:
                depth += {"(": 1, ")": -1}.get(text[cursor], 0)
                cursor += 1
            found.append(text[index + 2 : cursor - 1])
            index = cursor
            continue
        index += 1
    return found


def _heredocs(command: str) -> tuple[str, list[str]]:
    """The command without heredoc bodies, and the bodies the shell expands (unquoted
    delimiter): their ``$(…)`` run. A ``<<`` inside quotes is not a heredoc."""
    out: list[str] = []
    expanded: list[str] = []
    pending: list[tuple[bool, str, bool]] = []
    body: list[str] = []
    quote = ""
    for line in command.split("\n"):
        if pending:
            strip_tabs, word, quoted = pending[0]
            if (line.lstrip("\t") if strip_tabs else line).strip() == word:
                pending.pop(0)
                if not quoted:
                    expanded.append("\n".join(body))
                body = []
            else:
                body.append(line)
            continue
        out.append(line)
        index = 0
        while index < len(line):
            char = line[index]
            if char == "\\" and quote != "'":
                index += 2
                continue
            if quote:
                quote = "" if char == quote else quote
                index += 1
                continue
            if char in "'\"":
                quote = char
                index += 1
                continue
            if line.startswith("<<", index) and not line.startswith("<<<", index):
                match = _HEREDOC_START.match(line, index)
                if match:
                    pending.append((match.group(1) == "-", match.group(3), bool(match.group(2))))
                    index = match.end()
                    continue
            index += 1
    return "\n".join(out), expanded


def _cut_operators(token: str) -> Iterable[str]:
    while token:
        operator = next(op for op in _OPERATORS if token.startswith(op))
        yield operator
        token = token[len(operator) :]


def _words(text: str) -> list[str]:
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


def _shell_script(operands: list[str]) -> str | None:
    """The ``-c`` string of ``bash -c``, ``bash -lc``, ``sh -ec`` … or None."""
    for index, word in enumerate(operands):
        if word == "--" or not word.startswith("-") or word.startswith("--"):
            if not word.startswith("--"):
                return None
            continue
        if "c" in word[1:] and index + 1 < len(operands):
            return operands[index + 1]
    return None


def _grep_recursive(options: _Options) -> bool:
    return (
        any(f in options.flags for f in ("-r", "-R", "--recursive", "--dereference-recursive"))
        or "recurse" in options.values.get("-d", [])
        or "recurse" in options.values.get("--directories", [])
    )


_FIND_FILTERS = frozenset({"-path", "-ipath", "-name", "-iname", "-wholename", "-iwholename"})
_FIND_NAMES = frozenset({"-name", "-iname"})


class _BashJudge:
    def __init__(self, cwd: str, home: str, env: dict[str, str] | None = None) -> None:
        self.cwd = cwd
        self.home = home
        self.env: dict[str, str] = env if env is not None else {"HOME": home}

    def _guarded(self, word: str) -> bool:
        return is_guarded(word, self.cwd, self.home, self.env)

    def _path(self, word: str) -> str:
        return os.path.normpath(os.path.join(self.cwd, _expand(word, self.env, self.home)))

    def _search(self, command: _Command) -> tuple[str, str, str] | None:
        """``(root, store, remedy)`` for a recursive search that reaches a store."""
        program, operands = command.program, command.operands
        if program in {"grep", "egrep", "fgrep"}:
            options = _read_options(program, operands)
            if not _grep_recursive(options):
                return None
            excludes = options.values.get("--exclude-dir", [])
            roots = _file_operands(program, operands) or ["."]
            for root in roots:
                if self._guarded(root):
                    return root, root, "search outside the store"
                for store in stores_under(self._path(root), self.cwd, self.home):
                    # GNU grep matches --exclude-dir against directory names only.
                    if any(
                        "/" not in e.rstrip("/")
                        and (
                            fnmatch.fnmatch(SECRET_STORE_PARENT, e.rstrip("/"))
                            or fnmatch.fnmatch(os.path.basename(store), e.rstrip("/"))
                        )
                        for e in excludes
                    ):
                        continue
                    return root, store, "add --exclude-dir=.lexi"
            return None
        if program != "rg":
            return None
        options = _read_options(program, operands)
        u_count = sum(f == "-u" for f in options.flags)
        hidden = "--hidden" in options.flags or "-." in options.flags or u_count >= 2
        no_ignore = u_count >= 1 or any(f.startswith("--no-ignore") for f in options.flags)
        globs = [
            *options.values.get("-g", []),
            *options.values.get("--glob", []),
            *options.values.get("--iglob", []),
        ]
        types = [*options.values.get("-t", []), *options.values.get("--type", [])]
        roots = _file_operands(program, operands) or ["."]
        for root in roots:
            if self._guarded(root):
                return root, root, "search outside the store"
            path = self._path(root)
            for store in stores_under(path, self.cwd, self.home):
                if _rg_reaches(
                    store, path, hidden=hidden, no_ignore=no_ignore, globs=globs, types=types
                ):
                    return root, store, "add -g '!.lexi'"
        return None

    def _find_reaches(self, operands: list[str]) -> bool:
        """Whether ``find`` walks into a store: a start path in one, or a start path
        holding one that is neither pruned nor filtered out by ``-name``."""
        roots: list[str] = []
        for word in operands:
            if word.startswith(("-", "(", "!")):
                break
            roots.append(word)
        filters: list[tuple[str, str, bool]] = []
        for index, word in enumerate(operands):
            if word in _FIND_FILTERS and index + 1 < len(operands):
                negated = index > 0 and operands[index - 1] in {"!", "-not"}
                filters.append((word, operands[index + 1], negated))
        pruned = "-prune" in operands and any(SECRET_STORE_PARENT in v for _o, v, _n in filters)
        excluded = any(n and SECRET_STORE_PARENT in v for _o, v, n in filters)
        names = [v for o, v, n in filters if o in _FIND_NAMES and not n]
        for root in roots or ["."]:
            if self._guarded(root):
                return True
            if pruned or excluded:
                continue
            path = self._path(root)
            for store in stores_under(path, self.cwd, self.home):
                files = _store_files(store, path)
                if not names or any(fnmatch.fnmatch(f, n) for n in names for f, _r in files):
                    return True
        return False

    def _reads(self, command: _Command) -> str | None:
        """The offending part of one simple command, or None."""
        program = command.program
        files = _file_operands(program, command.operands)
        if program in READ_PROGRAMS:
            # A file operand built by a substitution (``cat "$(echo path)"``) is judged by
            # the words inside it.
            pieces = [
                piece
                for word in files
                if _SUBSTITUTION.search(word)
                for piece in _SUBSTITUTION_SPLIT.split(word)
                if piece
            ]
            for word in [*files, *pieces, *command.inputs]:
                if self._guarded(word):
                    return f"{program} {word}"
        if program in _STDIN_PRINTERS and any(self._guarded(w) for w in command.inputs):
            return f"{program} < ..."
        if any(w in _STDOUT_DEVICES for w in [*command.operands, *command.outputs]) and any(
            self._guarded(w) for w in [*files, *command.inputs]
        ):
            return f"{program} to the terminal"
        if program == "find" and self._find_execs_reader(command.operands):
            return "find -exec"
        if program in _ECHO_PROGRAMS:
            for word in command.operands:
                if _SUBSTITUTION.search(word) and any(
                    self._guarded(piece) for piece in _SUBSTITUTION_SPLIT.split(word) if piece
                ):
                    return f"{program} {word}"
        return None

    def _find_execs_reader(self, operands: list[str]) -> bool:
        execs_reader = any(
            word in _FIND_EXEC
            and index + 1 < len(operands)
            and os.path.basename(operands[index + 1]) in READ_PROGRAMS
            for index, word in enumerate(operands)
        )
        return execs_reader and self._find_reaches(operands)

    def _judge_substitutions(self, text: str) -> tuple[str, str | None] | None:
        for inner in _substitutions(text):
            found = _BashJudge(self.cwd, self.home, dict(self.env)).judge(inner)
            if found is not None:
                return found
        return None

    def judge(self, command: str) -> tuple[str, str | None] | None:
        """``(offending part, search root)`` for *command*, or None when it reads no
        secret store. The search root is set when a recursive search was refused."""
        text, bodies = _heredocs(command.replace("\\\n", " "))
        # Every $(…), <(…) and `…` runs, wherever it is written: in a pattern, a sed
        # script, an echo argument or an unquoted heredoc body.
        for part in (text, *bodies):
            found = self._judge_substitutions(part)
            if found is not None:
                return found
        try:
            tokens = _words(text)
        except ValueError:
            # Unbalanced quotes: Bash would refuse it too. Judge the plain words.
            tokens = text.split()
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
            ) or (program == "find" and self._find_reaches(command_.operands))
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
            if program in _SHELLS:
                script = _shell_script(command_.operands)
                if script is not None:
                    found = _BashJudge(self.cwd, self.home, self.env).judge(script)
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
    """Claude Code's Grep (2.1.331) runs ``rg --hidden --no-follow`` with its ``glob``
    (split on whitespace) and ``type``; it honours ``.ignore`` but not ``--no-ignore``."""
    raw = tool_input.get("path")
    root = raw if isinstance(raw, str) and raw else "."
    if is_guarded(root, cwd, home):
        return REASON.format(target=f"Grep {root}")
    pattern = tool_input.get("glob")
    globs = pattern.split() if isinstance(pattern, str) else []
    kind = tool_input.get("type")
    types = [kind] if isinstance(kind, str) and kind else []
    path = os.path.normpath(os.path.join(cwd, _expand(root, {}, home)))
    for store in stores_under(path, cwd, home):
        if _rg_reaches(store, path, hidden=True, no_ignore=False, globs=globs, types=types):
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
