---
name: present-file
description: Hand the user a file from a Forge session — it appears in their Lexi app as a tappable card that opens in the file preview. Use for finished deliverables (reports, images, PDFs, diagrams, screenshots, charts, build artifacts).
---

# present-file — deliver a file to the user

In a Forge coding session you can hand the user a file and it shows up in their app
as a tappable card that opens in the built-in file preview (QuickLook). This is the in-app,
durable analogue of the harness `SendUserFile` tool — it works over the Forge data plane, so it
reaches the Lexi app (not just claude.ai).

## Usage

```bash
present-file <path> [--caption "short note"] [--title "Display Name.ext"]
```

- `<path>` — absolute or relative, but it **must be under the session workspace or your home
  directory**. Anything else (including `/tmp`, on macOS and Linux) is refused with
  `path is outside the session roots`. Write scratch artifacts to `~/tmp/` instead
  (`mkdir -p ~/tmp`); the broker stages its own copy either way.
- `--caption` — a short line shown under the card (optional).
- `--title` — override the display name (defaults to the file's basename).

On success it prints `{"file_id": "...", "name": "...", "size": ..., "mime": "..."}`. On failure it
prints the error and exits 1: missing file → 404, outside the workspace and home → 400
(the message names both roots and the remedy), too large → 413, and the host's presented-file quota
full → 507 (`presented_files.max_total_bytes`).

## Examples

```bash
present-file ~/tmp/report.pdf --caption "The Q3 analysis you asked for."
present-file apps/chat/build-screenshots/build-42/dashboard.png --title "Build 42 — Dashboard"
mkdir -p ~/tmp && cp /tmp/diagram.svg ~/tmp/ && present-file ~/tmp/diagram.svg
```

## The document is the notification: `--notify`

When the file IS the outcome the user should hear about (a digest, a report, a finished
analysis), add `--notify "title"`: the file is presented as above (same card), then one
`milestone` notification is sent with that file as its primary attachment, so one tap on the
phone opens it. This needs the session's Forge MCP (exit 3 otherwise, and nothing is presented).

```bash
present-file out/digest-1400.md --notify "Afternoon digest: 3 things need you" \
  --summary "Pricing call moved to Thu; 2 PRs shipped." --stream digest --passive
```

- `--summary` — the notification body (one short sentence).
- `--private` — `sensitivity=private`, only when the content itself is sensitive.
- `--passive` — `delivery=passive`, for routine reports and digests.
- `--stream <s>` — grouping key (`[a-z0-9-]`, up to 40), e.g. `digest`.
- `--correlation-id <id>` / `--supersedes <id>` — name this one, and replace an earlier one.

It prints the present-file result with a `notification` key (`{notification_id, state,
attachments}`). If the notification is refused, the card stays in the conversation, the
command exits 1 and says so, with the command that sends only the notification with the
copy already presented (`forge-notify … --attach-file-id pf_…`); do not present the file
again. A bad `--stream`, a title that is too long or a file over the attachment limit is
refused before anything is presented (exit 2).

Same etiquette as the notify tool: notify for milestones, decisions, blockers and failures,
never for progress. For several files, or a notification without a card, use
`forge-notify --kind milestone --title "..." --attach a.pdf --attach b.png` (`forge-notify --help`).

## When to use it

- **Do** use it for finished deliverables the user would want to open or keep: a generated report,
  a rendered chart/diagram, a screenshot, a produced PDF, an exported artifact.
- **Don't** use it for routine tool output, logs, or intermediate scratch files — those belong in
  the normal transcript, not as a delivered file.

## How it works (for the curious)

A per-session broker PATH shim POSTs the resolved absolute path to a loopback endpoint. The broker
stages a copy under the session home (outside the workspace, survives restart), mints an opaque
`file_id`, and emits the file as a self-contained assistant turn carrying a `present_file` tool_use
block. The app renders that as the card and fetches the bytes by opaque id (never by path). Engine-
agnostic: it works the same in Claude Code and Codex sessions.
