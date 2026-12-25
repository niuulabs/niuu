"""The ``open-url`` PATH shim every session gets (LEX-3033), as the script text it installs.

Engine-agnostic like ``present-file``: a pure-stdlib python3 script that calls the
broker's loopback ``/api/open-url`` routes (URL from ``FORGE_OPEN_URL_URL``) with the
broker's per-start secret read from the 0600 file named by ``FORGE_BROKER_TOKEN_FILE``,
never from argv or the environment.

Exit codes: 0 opened (or created / still pending without ``--wait``), 3 declined,
4 expired or the wait ended unresolved, 2 refused (bad URL or usage), 1 any other error.
Standard output is always one JSON line (a refusal or error is
``{"status": "refused"|"error", "code"?, "detail"}``); a short human line goes to standard
error. With ``--wait`` the request id is printed to standard error as soon as the request
exists, and the wait is a series of short polls (the broker answers each within
``open_url.server_wait_seconds``) until the shim's own deadline.
"""

OPEN_URL_SHIM = r'''#!/usr/bin/env python3
"""open-url <url> [--reason "..."] [--ttl SECS] [--wait [SECS]] | open-url --status <request_id>

Ask the user's iPhone or Mac (Lexi app) to open a link. See the open-url skill."""
import json, os, sys, time, urllib.error, urllib.parse, urllib.request

USAGE = (
    'usage: open-url <url> [--reason "..."] [--ttl SECS] [--wait [SECS]]\n'
    "       open-url --status <request_id>"
)
# 0 opened, 3 declined, 4 expired; "pending" depends on the mode (see main).
EXIT_BY_STATUS = {"opened": 0, "declined": 3, "expired": 4}
EXIT_OTHER, EXIT_REFUSED, EXIT_DECLINED, EXIT_EXPIRED = 1, 2, 3, 4
# The HTTP timeout of a call; a status poll is answered within the broker's
# open_url.server_wait_seconds, well inside it.
CALL_TIMEOUT_S = 30


def fail(code, message, refusal=None):
    # stdout is always one JSON line, so a caller parsing it sees why it failed.
    out = {"status": "refused" if code == EXIT_REFUSED else "error", "detail": message}
    if code == EXIT_REFUSED:
        out["code"] = refusal or "usage"
    print(json.dumps(out))
    print("open-url: " + message, file=sys.stderr)
    sys.exit(code)


def value(args, i, flag):
    if i + 1 >= len(args):
        fail(EXIT_REFUSED, flag + " needs a value\n" + USAGE)
    return args[i + 1]


def seconds(text, flag):
    if not text.isdigit() or int(text) <= 0:
        fail(EXIT_REFUSED, flag + " takes a positive number of seconds\n" + USAGE)
    return int(text)


def parse(args):
    opts = {"url": None, "reason": None, "ttl": None, "wait": False, "wait_s": None}
    opts["status"] = None
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-h", "--help"):
            print(USAGE)
            sys.exit(0)
        if a == "--reason":
            opts["reason"] = value(args, i, a); i += 2
        elif a.startswith("--reason="):
            opts["reason"] = a.split("=", 1)[1]; i += 1
        elif a == "--ttl":
            opts["ttl"] = seconds(value(args, i, a), a); i += 2
        elif a.startswith("--ttl="):
            opts["ttl"] = seconds(a.split("=", 1)[1], "--ttl"); i += 1
        elif a == "--wait":
            opts["wait"] = True
            if i + 1 < len(args) and args[i + 1].isdigit():
                opts["wait_s"] = seconds(args[i + 1], a); i += 2
            else:
                i += 1
        elif a.startswith("--wait="):
            opts["wait"] = True
            opts["wait_s"] = seconds(a.split("=", 1)[1], "--wait"); i += 1
        elif a == "--status":
            opts["status"] = value(args, i, a); i += 2
        elif a.startswith("--status="):
            opts["status"] = a.split("=", 1)[1]; i += 1
        elif a.startswith("--"):
            fail(EXIT_REFUSED, "unknown option " + a + "\n" + USAGE)
        elif opts["url"] is not None:
            fail(EXIT_REFUSED, "give one url\n" + USAGE)
        else:
            opts["url"] = a; i += 1
    if opts["status"] is None and not opts["url"]:
        fail(EXIT_REFUSED, "a url is required\n" + USAGE)
    if opts["status"] is not None and opts["url"]:
        fail(EXIT_REFUSED, "--status takes a request id, not a url\n" + USAGE)
    return opts


def headers():
    out = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                out["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            fail(EXIT_OTHER, "cannot read the broker token: " + str(e))
    return out


def call(method, url, payload=None, timeout=CALL_TIMEOUT_S):
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            body = json.loads(raw or b"{}")
        except ValueError:
            body = {"detail": raw.decode(errors="replace")}
        return e.code, body if isinstance(body, dict) else {"detail": str(body)}
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        fail(EXIT_OTHER, str(e))


def detail(body):
    text = body.get("detail")
    return text if isinstance(text, str) else json.dumps(text)


def report(state):
    print(json.dumps(state))
    status = state.get("status")
    where = state.get("device_name") or state.get("device")
    line = state.get("request_id", "?") + ": " + str(status)
    if where:
        line += " on " + where
    print("open-url: " + line, file=sys.stderr)


def read_state(base, request_id, wait_s=None):
    url = base + "/" + urllib.parse.quote(request_id, safe="")
    if wait_s is not None:
        url += "?wait=" + str(wait_s)
    code, body = call("GET", url)
    if code == 404:
        fail(EXIT_OTHER, "no such request: " + request_id)
    if code != 200:
        fail(EXIT_OTHER, "HTTP " + str(code) + ": " + detail(body))
    return body


def main():
    opts = parse(sys.argv[1:])
    base = os.environ.get("FORGE_OPEN_URL_URL")
    if not base:
        fail(EXIT_OTHER, "not available in this session (no Forge broker)")
    if opts["status"] is not None:
        state = read_state(base, opts["status"])
        report(state)
        sys.exit(EXIT_BY_STATUS.get(state.get("status"), 0))
    payload = {"url": opts["url"]}
    if opts["reason"]:
        payload["reason"] = opts["reason"]
    if opts["ttl"] is not None:
        payload["ttl"] = opts["ttl"]
    code, created = call("POST", base, payload)
    if code == 400:
        why = str(created.get("code") or "invalid")
        fail(EXIT_REFUSED, "refused (" + why + "): " + detail(created), refusal=why)
    if code != 200:
        fail(EXIT_OTHER, "HTTP " + str(code) + ": " + detail(created))
    request_id = created["request_id"]
    if not opts["wait"]:
        report({k: created[k] for k in ("request_id", "status", "expires_at") if k in created})
        sys.exit(0)
    wait_s = opts["wait_s"] or created.get("default_wait_seconds") or 0
    # The id first, so an agent whose tool stops the wait can still run --status <id>.
    early = {k: created[k] for k in ("request_id", "expires_at") if k in created}
    print(json.dumps(early), file=sys.stderr)
    print(
        "open-url: waiting up to " + str(wait_s) + "s for the user to open "
        + str(created.get("display_host")) + " (open-url --status " + request_id + ")",
        file=sys.stderr,
    )
    sys.stderr.flush()
    deadline = time.monotonic() + wait_s
    while True:
        left = int(deadline - time.monotonic() + 0.999)
        state = read_state(base, request_id, max(left, 0))
        if state.get("status") != "pending" or left <= 0:
            break
    report(state)
    if state.get("status") == "pending":
        print("open-url: the wait ended before the user answered", file=sys.stderr)
        sys.exit(EXIT_EXPIRED)
    sys.exit(EXIT_BY_STATUS.get(state.get("status"), EXIT_OTHER))


main()
'''
