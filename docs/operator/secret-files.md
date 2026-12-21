# Secret files in Forge sessions (LEX-3019)

A Lexi secret attachment lands in the session workspace as `.lexi/secrets/<NAME>-<id8>.txt`
(LEX-3016). The agent uses it by path and never reads it. Skuld keeps its contents out of the
logs in three ways. A secret store is any `.lexi/<name>` directory whose name contains
`secret`, `token` or `credential` (`skuld.host_path_links.in_secret_store`, the same words as
the presented-file secret rule).

## Claude Code keeps no diff of a Bash command's files

Claude Code 2.1.33x records a `bashEditDiff` in its own session log
(`~/.claude/projects/<workspace>/<id>.jsonl`, `toolUseResult.bashEditDiff.files[].hunks[].lines`)
for the files a Bash command changed. In `bypassPermissions` mode, which Forge sessions run in,
it is on by default. The diff of a moved file holds its whole text, so a plain
`mv .lexi/secrets/x dest/` kept the secret in that log. Forge then copied it as well: into the
`PostToolUse` hook payload (`tool_response.bashEditDiff`), into the terminal frames (the CLI draws
the diff on screen) and into the transcript rows of `session_event_log`.

Skuld turns this off for every Claude CLI it launches (`TmuxInteractiveTransport`). It sets
`"bashEditDiffEnabled": false` in the per-launch `--settings` overlay and
`CLAUDE_CODE_BASH_EDIT_DIFF=0` in the CLI's environment. The environment variable wins over
every settings source, so an inherited value cannot turn it back on. `~/.claude/settings.json`
is not changed.

## The read guard (a PreToolUse hook)

The same overlay installs a `PreToolUse` command hook, `python -I -m skuld.secret_file_guard`.
It runs before the broker's own hook. For a path in a secret store it refuses:

- `Read`, `Edit`, `MultiEdit`, `Write`, `NotebookRead`, `NotebookEdit`, and `Grep` with that path;
- a Bash command whose program prints, searches, encodes or edits files (`cat`, `head`, `tail`,
  `less`, `grep`, `rg`, `sed`, `awk`, `base64`, `xxd`, `vim`, `source` and the rest of
  `READ_PROGRAMS`) and names the path. That includes paths given as `opt=path`, through a
  redirect (`cat < path`), behind `sudo`, `env`, `timeout` or `xargs`, in `find -exec`, after
  `cd` into the store, through a variable set earlier in the command, and in
  `echo "$(< path)"`.

The agent sees the refusal reason, which tells it to use the file by path. These stay allowed:
`mv`, `cp`, `ls`, `chmod`, `wc`, passing the path to any other program (`tool --token-file path`),
and redirecting the file into a program (`gh auth login --with-token < path`).

The guard catches reads made by mistake. It is not a sandbox: a program outside the list, such as
an interpreter told to print the file, is not judged. Hook input the guard cannot parse is
refused (exit 2).

## The store is ignored by git and search

When Skuld's upload routes (`POST` and `PUT /api/files/upload`) write a file into a secret store,
they create `.gitignore` with `*` in that store if it has none. Git does not stage the files, and
ripgrep (Claude's `Grep`) skips them in a workspace search.

## Engines covered

- **Claude Code** (tmux interactive transport, the Forge default): all three protections.
- **Codex, Grok, agy, OpenCode, pi, Muse and Claude stream-json runners**: only the `.gitignore`.
  They get no read guard and keep their own logging. Their own session logs have not been checked
  for a copy of a moved file.

## Settings and undo

| Skuld setting (chart value) | Default | Effect |
|---|---|---|
| `tmux_bash_edit_diff` (`broker.tmuxBashEditDiff`) | `false` | `true` brings back Claude Code's own default (the diff is recorded). |
| `tmux_secret_file_guard` (`broker.tmuxSecretFileGuard`) | `true` | `false` removes the read guard from the overlay. |

Both take effect the next time a session's CLI starts. To stop seeding `.gitignore` files,
revert `_seed_secret_store_gitignore` in `skuld.file_routes`. A seeded `.gitignore` can be
deleted like any other file.
