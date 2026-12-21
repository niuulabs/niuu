# Secret files in Forge sessions (LEX-3019)

A Lexi secret attachment lands in the session workspace as `.lexi/secrets/<NAME>-<id8>.txt`
(LEX-3016). The agent uses it by path and never reads it. Skuld keeps its contents out of the
logs in three ways. A secret store is a directory directly under a `.lexi` directory whose name
contains `secret`, `token` or `credential` (`skuld.host_path_links.in_secret_store`, the same
words as the presented-file secret rule). A plain file such as `.lexi/tokenizer.py` is not a
store.

## Claude Code keeps no diff of a Bash command's files

Claude Code records a `bashEditDiff` in its own session log for the files a Bash command
changed (`~/.claude/projects/<workspace>/<id>.jsonl`, at
`toolUseResult.bashEditDiff.files[].hunks[].lines`). In `auto` and `bypassPermissions` modes,
which Forge sessions run in, it is on by default. The diff of a moved file holds its whole
text, so a plain `mv .lexi/secrets/x dest/` kept the secret in that log. Forge then copied it as
well: into the `PostToolUse` hook payload (`tool_response.bashEditDiff`), into the terminal
frames (the CLI draws the diff on screen) and into the transcript rows of `session_event_log`.

Skuld turns this off for every Claude CLI it launches (`TmuxInteractiveTransport`). It sets
`"bashEditDiffEnabled": false` in the per-launch `--settings` overlay and
`CLAUDE_CODE_BASH_EDIT_DIFF=0` in the CLI's environment. The environment variable wins over
every settings source, so an inherited value cannot turn it back on. `~/.claude/settings.json`
is not changed. Both switches exist in Claude Code 2.1.309 (the version the images pin) and in
2.1.331.

## The read guard (a PreToolUse hook)

The same overlay adds a `PreToolUse` command hook next to the broker's own hook. Claude runs
the hooks of an event concurrently, and a `deny` from any of them refuses the call. The broker
hook still receives the tool input (the command text or path, never file contents). The hook
command is `<broker python> -I -m skuld.secret_file_guard || exit 2`. A compiled niuu runs
`niuu platform secret-file-guard || exit 2` instead.

It refuses:

- `Read`, `Edit`, `MultiEdit`, `Write`, `NotebookRead` and `NotebookEdit` of a store file, and
  `Grep` inside a store.
- `Grep` with no path, or from a directory that holds a store, when ripgrep would open a store
  file. Claude Code 2.1.331's Grep runs `rg --hidden --no-follow` with its `glob` and `type`, so:
  - with no filter, it is refused unless the store's own `.ignore` holds the seeded `*` with no
    later `!` line;
  - a positive `glob` overrides ignore files: it is refused when it matches a store file
    (`*.txt`), and allowed when it does not (`*.py`);
  - a `type` only narrows (`py` is allowed);
  - a negative `glob` that names `.lexi` or the store itself (`!.lexi/**`) keeps it out.

  ripgrep reads `.gitignore` only inside a git repository but always reads `.ignore`. The reason
  asks for a narrower path.
- Bash commands that print a store file:
  - a program that prints, searches, encodes or edits files (`cat`, `head`, `less`, `grep`, `rg`,
    `sed`, `awk`, `base64`, `xxd`, `vim`, `source`, the rest of `READ_PROGRAMS`) given the file
    as an operand, as `opt=path`, or as `< path`;
  - `cp path /dev/stdout` (also `/dev/stderr`, `/dev/tty`, `/dev/fd/1|2`);
  - `tee`, `read`, `mapfile`, a loop or a group fed `< path`;
  - `echo $(< path)` and `cat $(ls .lexi/secrets/*)`;
  - a recursive `grep -r/-R` in a store or from a directory that holds one, including the cwd
    left by an earlier `cd`, unless `--exclude-dir` names `.lexi` or the store. GNU grep matches
    directory names, so `--exclude-dir=.lexi/cache` does not count;
  - `rg` that would open a store file. rg skips the hidden `.lexi` unless `--hidden`, `-.` or
    `-uu` is given, or the search starts inside it. Then the store's `.ignore` keeps it out
    unless `--no-ignore*` or `-u` is given. A positive `-g` that matches a store file overrides
    both. Only a negative `-g` naming `.lexi` or the store passes (`-g '!.lexi/cache/**'` does
    not);
  - `find` from a directory that holds a store, with `-exec`, `-execdir`, `-ok` or `-okdir` of a
    reading program, or piped into `xargs cat`. This is allowed when the store is pruned
    (`-path ./.lexi -prune`), negated (`-not -path '*/.lexi/*'`), or no store file matches its
    `-name`.

The Bash judge splits lines and `;`/`&&`/`|`. It steps over shell keywords (`if`, `then`, `do`,
`{`, `!`, …) and wrappers with their option values (`sudo -u X`, `timeout -s KILL 5`,
`nice -n 5`, `xargs -n 1`, `env -u X`). It judges the script of `bash -c '…'`, `sh -c` and combined options such as `-lc`, `-ec`, `-ic`
and `-xc`, `eval`, `cd` and
`pushd` into the store, `for f in .lexi/secrets/*`, variables set earlier in the same command,
`find -exec` and `xargs`.

Text is not judged as a path: grep/rg patterns (the first operand, or an `-e`/`-f`/`--regexp`
value, attached or not), sed and awk scripts, quoted heredoc bodies, and plain `echo` arguments.
Every `$(…)`, `<(…)` and backtick runs wherever it is written, so the guard judges it as a
command: inside a pattern, a sed script, an echo argument or an unquoted heredoc body. A `<<`
inside quotes starts no heredoc.

The agent sees a reason that tells it to use the file by path. These stay allowed: `mv`, `cp`,
`ls`, `chmod`, `wc`, passing the path to a program (`tool --token-file path`), redirecting it
into one (`gh auth login --with-token < path`), and `export T=$(< path)`.

### Fails closed

Input the guard cannot read, and any error of its own, exit 2, which Claude treats as a
refusal. In a compiled niuu each call starts the binary, about 1 s per tool call. `|| exit 2`
turns every failure to start it (a missing interpreter after a release
directory was removed, an unimportable module) into a refusal too, so a broken guard blocks
tools rather than letting them through.

### What it does not cover

It catches reads made by mistake. It is not a sandbox.

- **Copies out of the store are not followed.** After `mv`/`cp` of a secret to its destination
  (`~/.config/tool/key`, `.env`), reading that destination (`cat`, `Read`, `Edit`) shows the
  secret. Use it by path; never print or Read the destination. The deny reason says so too.
- **`set -x`** prints the expansion of an allowed `export T=$(< path)` to stderr.
- A program outside the list is not judged: interpreters told to print the file (`python`,
  `node`, …), `git diff --no-index`, `tar … -O`, and a file descriptor opened with `exec 3<`.
  Neither are PowerShell and MCP file tools.
- An unquoted path built from a substitution (`cat $(pwd)/.lexi/…`) is not resolved.
- Store discovery for searches looks only at `.lexi` in the search root, its parent, the session
  directory and home; no tree is walked. A store elsewhere deeper in the tree is kept out of
  Grep only by its `.ignore`.
- **Sessions adopted across a broker restart** keep the CLI they had: no guard and the old diff
  setting until their CLI restarts. New sessions and `--resume` restarts get both.

## The store is ignored by git and search

Before Skuld's upload routes (`POST` and `PUT /api/files/upload`) write a file into a secret
store, they create `.gitignore` and `.ignore` (each holding `*`) in that store. Each one is written to a
fresh temp name (`O_EXCL|O_NOFOLLOW`), synced, then linked into place, so a failed write never
leaves a partial file that reads as seeded. An existing file or a symlink is left alone, except a
regular file holding a strict prefix of the seed (an earlier failed write), which is completed.
If seeding fails, the upload is refused (500) before anything is written, and a retry seeds
normally. Git does
not stage the store's files, and ripgrep skips them in a workspace search, inside or outside a
git repository. `grep -r` ignores both files; the guard handles that case.

## Engines covered

- **Claude Code** on the tmux interactive transport (`skuldClaudeInteractive`, the Forge
  default on Thor): all three protections.
- **The Claude SDK transport (`skuldClaude`), Claude stream-json runners, Codex, Grok, agy,
  OpenCode, pi and Muse**: only the ignore files. They get no read guard and keep their own
  logging.

## Settings and undo

| Skuld setting (chart value) | Default | Effect |
|---|---|---|
| `tmux_bash_edit_diff` (`broker.tmuxBashEditDiff`) | `false` | `true` brings back Claude Code's own default (the diff is recorded). |
| `tmux_secret_file_guard` (`broker.tmuxSecretFileGuard`) | `true` | `false` removes the read guard from the overlay. |

Both take effect the next time a session's CLI starts. To stop seeding the ignore files, revert
`_seed_secret_store_ignores` in `skuld.file_routes`. A seeded file can be deleted like any other.
