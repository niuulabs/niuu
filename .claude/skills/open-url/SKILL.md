---
name: open-url
description: Ask the user's iPhone or Mac to open a web page from a Forge session — it arrives in the Lexi app as a card they open with one tap. Use when the user must see or act on a page themselves (a login, OAuth consent, a dashboard, a review page).
---

# open-url — ask the user's device to open a link

A Forge session cannot click for the user. When the next step needs them on a page — signing
in, approving an OAuth consent, looking at a dashboard, reviewing a PR or a preview — ask their
device to open it instead of pasting the URL in prose and hoping they see it. The request reaches
the Lexi app on their iPhone and Mac as a durable card (and an attention notification); they open
it with one tap, and you learn what happened.

## Usage

```bash
open-url <url> [--reason "why they should open it"] [--ttl SECS] [--wait [SECS]]
open-url --status <request_id>
```

- `<url>` — `http` or `https` only, with a host. No `user:password@`, no spaces or control
  characters, at most 2048 characters. The host is a domain name (letters, digits, `-`, `_`), a
  dotted-decimal IPv4 or a bracketed IPv6; `%` and `\` are refused in the host part.
  International domain names are fine. The card shows a label decoded only when it cannot pass
  for another name: its letters and digits are in one script, and a non-Latin label sits under a
  TLD of the same script (`пример.рф`, `bücher.de`). Otherwise it shows `xn--…`: a mixed label
  (Cyrillic `аpple.com`, Devanagari digits in `g००gle.com`), Latin beside `ノ`, `ー` or `一`, or a
  non-Latin label under another script's TLD (`аррӏе.com`, `例え.com`).
- `--reason` — one plain line (at most 280 characters) shown on the card and in the notification.
  Say what they will do there: "Sign in to Grafana so I can read the latency panel."
- `--ttl` — how long the card stays actionable: default 600 s, at most 3600 s. It then expires.
- `--wait` — block until they open or decline it, or it expires (default 90 s, never past the
  ttl). Use it when your next step depends on the page, such as a login whose session you then use.
  The request id is printed on standard error as soon as the request exists. Claude Code's Bash
  tool stops a command at 120 s, so for anything longer than about 110 s, run without `--wait` (or
  with a short one) and poll `open-url --status <request_id>`.
- `--status <request_id>` — read a request's state later.

Standard output is always one JSON line, `{"request_id", "status", "device"?, "resolved_at"?, …}`,
or for a refusal or error `{"status": "refused"|"error", "code"?, "detail"}`; a short human line
goes to standard error.

| Exit | Meaning |
|---|---|
| 0 | opened (with `--wait`), or the request was created (without it) |
| 3 | declined |
| 4 | expired, or the `--wait` ended before they answered |
| 2 | refused: a bad URL or usage (the message names why: `scheme`, `userinfo`, `length`, `host`, `chars`, `reason`, `ttl`) |
| 1 | any other error (no broker in this session, a transport failure) |

## Examples

```bash
open-url https://grafana.example.com/d/latency --reason "The p99 spike is on this panel; take a look."
open-url "https://github.com/login/device" --reason "Enter code WDJB-MJHT to sign this session in to GitHub." --wait 90
open-url --status ou_3f2a…
```

## When to use it — and when not

- **Do** use it for a page the user must see or act on: logins and device-code sign-ins, OAuth
  consent screens, dashboards, a PR or a preview to review.
- **Don't** use it for anything you can fetch or read yourself — fetch it.
- **Never** use it to send them ads, unrelated pages, or anything they did not need to open.
- **Never** put secrets in the URL or the reason: no tokens, passwords, API keys or signed
  query strings that grant access. The transcript keeps the full URL so they see what they open.
- One request per page; do not repeat a request they declined — ask them in the chat instead.

## How it works (for the curious)

A per-session broker PATH shim POSTs the URL to the broker's loopback with the broker's per-start
token (read from a 0600 file, never argv or env). The broker validates and normalises the URL,
emits a durable `open_url` tool_use turn (the card) and an `attention` notification. The app posts
the outcome through Forge (`POST /sessions/{id}/open-url/{request_id}/result`); the first answer
wins, and the broker records a `tool_result` answering the card (opened, declined or expired), and
an `info` notice that resolves the attention one, so every device shows the final state.

The result is not proof that the user acted: the broker refuses a result that carries the
session's own loopback token (403), but a process in the session can still post one to the
broker's loopback without any token, and it is accepted as the owner's. Never post a result
yourself. Making the result provably the device's needs a credential from Forge to the broker,
which does not exist yet (a follow-up to LEX-3033). Engine-agnostic: it works the same in Claude Code and Codex.
