"""The ``present-file`` and ``forge-notify`` PATH shims, as the script text they install.

Both are engine-agnostic pure-stdlib python3 scripts (Claude Code, Codex, any engine
whose transport installs the shims) that call the broker's loopback routes with the
broker's per-start secret read from the 0600 file named by ``FORGE_BROKER_TOKEN_FILE``,
never from argv or the environment.

``present-file <path>`` stages a file and puts a card in the conversation
(``FORGE_PRESENT_FILE_URL``). Its request, output and exit codes without ``--notify``
are those it always had. With ``--notify "title"`` (LEX-3058) it then sends one
``milestone`` notification with that file as the primary attachment, through the same
``notify`` tool route the Forge MCP uses (``FORGE_NOTIFY_URL``).

``forge-notify`` sends a notification from the session's shell (any engine, and the
scripts the session runs). Each ``--attach`` file is staged exactly as present-file
stages it (same roots, same refusals, same durable copy) but without a conversation card
(``card: false``); the notification that carries them is what the user sees. With
``--idempotency-key`` each file is staged under the id that key and position always
get, so a retry reuses the copy instead of leaving another one behind.

Both check everything they can before anything is staged or presented (the limits
below come from :mod:`niuu.domain.notifications`, so they cannot drift), and a refusal
after staging lists the ``file_id``s already staged so they can be reused.

When Forge's store is full (507 ``storage_full``) while a file is staged, both send the
notification text-only through the broker's ``notify/storage-full`` route instead of
failing (design section 10, LEX-3065 r2): no file, the note in the body, and
``attachments_error_code: "storage_full"`` in what they print. present-file shows no
card then (``presented: false``); without ``--notify`` it fails on a full store as it
always did.

Exit codes of both: 0 done, 1 refused or failed (the error is printed), 2 usage,
3 not available in this session. A refusal prints one JSON line on standard output,
``{"status": "error", "stage": "attach"|"notify", "error": {"status", "code", ...}}``,
and a human line on standard error.
"""

import json

from niuu.domain.notifications import (
    AGENT_KINDS,
    IDEMPOTENCY_KEY_PATTERN,
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS,
    MAX_BODY_CHARS,
    MAX_CORRELATION_ID_CHARS,
    MAX_DETAILS_BYTES,
    MAX_NOTIFICATION_ATTACHMENT_BYTES,
    MAX_TITLE_CHARS,
    PRESENTED_FILE_ID_PATTERN,
    STREAM_PATTERN,
    NotificationDeliveryLevel,
    NotificationSeverity,
)

#: What the notify tool accepts, baked into the scripts so they refuse a bad call
#: before staging anything (LEX-3058 r1).
NOTIFY_LIMITS = {
    "kinds": sorted(kind.value for kind in AGENT_KINDS),
    "severities": [level.value for level in NotificationSeverity],
    "deliveries": [level.value for level in NotificationDeliveryLevel],
    "title_chars": MAX_TITLE_CHARS,
    "body_chars": MAX_BODY_CHARS,
    "correlation_chars": MAX_CORRELATION_ID_CHARS,
    "stream_pattern": STREAM_PATTERN,
    "key_pattern": IDEMPOTENCY_KEY_PATTERN,
    "file_id_pattern": PRESENTED_FILE_ID_PATTERN,
    "attachments": MAX_ATTACHMENTS,
    "attachment_bytes": MAX_ATTACHMENT_BYTES,
    "notification_attachment_bytes": MAX_NOTIFICATION_ATTACHMENT_BYTES,
    "details_bytes": MAX_DETAILS_BYTES,
}

# Shared by both scripts: the loopback secret, one JSON call and the local checks.
_COMMON = (
    r"""
import json, os, re, shlex, sys, urllib.error, urllib.request

LIMITS = json.loads("""
    + repr(json.dumps(NOTIFY_LIMITS))
    + r''')


def broker_headers(prog):
    out = {"content-type": "application/json"}
    token_file = os.environ.get("FORGE_BROKER_TOKEN_FILE")
    if token_file:
        # The broker's per-start loopback secret; read from the 0600 file, never from argv/env.
        try:
            with open(token_file, encoding="utf-8") as handle:
                out["authorization"] = "Bearer " + handle.read().strip()
        except OSError as e:
            print(prog + ": cannot read the broker token:", e, file=sys.stderr)
            sys.exit(3)
    return out


def call_timeout(prog):
    # forge_mcp.broker_request_timeout_s: longer than notify's slowest legal send, so a
    # send the broker still commits never reads as a timeout (a retry would send twice).
    raw = os.environ.get("FORGE_NOTIFY_TIMEOUT_S", "")
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if value <= 0:
        print(prog + ": FORGE_NOTIFY_TIMEOUT_S is not set by this session's broker",
              file=sys.stderr)
        sys.exit(3)
    return value


def post_json(url, payload, headers, timeout):
    """POST and return (http_status, parsed body); a transport failure is status None."""
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            status = r.status
    except urllib.error.HTTPError as e:
        raw = e.read()
        status = e.code
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        return None, {"detail": str(e)}
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {"detail": raw.decode(errors="replace")}
    return status, body if isinstance(body, dict) else {"detail": body}


def http_error(status, body):
    """The broker's refusal as {status, code, detail}: coded ({code, message}) or text."""
    detail = body.get("detail")
    if isinstance(detail, dict):
        return {"status": status, "code": detail.get("code"), "detail": detail.get("message")}
    return {"status": status, "code": None, "detail": detail}


def send_storage_full(url, payload, detail, headers, timeout):
    """Staging a file was refused because Forge's store is full (507 storage_full):
    send the notification text-only, as the notify tool does on the same refusal
    (design section 10). The broker drops every file and adds the note to the body."""
    note = {k: v for k, v in payload.items() if k != "attachments"}
    return send_notify(url + "/storage-full", {"arguments": note, "detail": detail},
                       headers, timeout)


def storage_full(status, body):
    """The refusal's text when it is the store being full, else None."""
    if status != 507:
        return None
    detail = body.get("detail")
    if isinstance(detail, dict):
        if detail.get("code") != "storage_full":
            return None
        return detail.get("message") or "storage full"
    return str(detail or "storage full")


def send_notify(url, payload, headers, timeout):
    """Run the notify tool; return (result, None) or (None, error dict)."""
    status, body = post_json(url, payload, headers, timeout)
    if status is None:
        return None, {"status": None, "code": "unreachable", "detail": body.get("detail")}
    if status != 200:
        return None, http_error(status, body)
    text = "".join(
        part.get("text", "") for part in body.get("content") or [] if isinstance(part, dict)
    )
    structured = body.get("structuredContent")
    if body.get("isError"):
        error = (structured or {}).get("error") if isinstance(structured, dict) else None
        error = dict(error) if isinstance(error, dict) else {"status": None, "code": None}
        error["message"] = text
        return None, error
    return structured if isinstance(structured, dict) else {"result": text}, None


def describe(error):
    where = "HTTP " + str(error["status"]) if error.get("status") else "error"
    code = " " + error["code"] if error.get("code") else ""
    text = error.get("message") or error.get("detail") or ""
    fields = error.get("fields") or []
    if fields:
        text += " (" + "; ".join(f["field"] + ": " + f["message"] for f in fields) + ")"
    return where + code + ": " + str(text)


def print_warnings(prog, result):
    for warning in result.get("warnings") or []:
        print(prog + ": warning: " + str(warning), file=sys.stderr)
    if result.get("attachments_warning"):
        print(prog + ": warning: " + str(result["attachments_warning"]), file=sys.stderr)


def check_note(note, flags, files=(), file_ids=()):
    """Why the notify tool would refuse this, or None: checked before anything is staged.

    ``flags`` names the option that sets each field (for the message); ``files`` are the
    local paths to attach, ``file_ids`` the already staged ids.
    """
    def named(field):
        return flags.get(field, field)
    for field, allowed in (("kind", "kinds"), ("severity", "severities"),
                           ("delivery", "deliveries")):
        if field in note and note[field] not in LIMITS[allowed]:
            return named(field) + " must be one of " + ", ".join(LIMITS[allowed])
    for field, limit in (("title", "title_chars"), ("body", "body_chars"),
                         ("correlation_id", "correlation_chars"),
                         ("supersedes", "correlation_chars")):
        if len(note.get(field) or "") > LIMITS[limit]:
            return (named(field) + " is " + str(len(note[field])) + " characters; at most "
                    + str(LIMITS[limit]) + " are allowed")
    if "supersedes" in note and not note["supersedes"]:
        return named("supersedes") + " needs a correlation id"
    if "stream" in note and not re.fullmatch(LIMITS["stream_pattern"], note["stream"]):
        return named("stream") + " must be [a-z0-9-], 1 to 40 characters (e.g. digest)"
    key = note.get("idempotency_key")
    if key is not None and not re.fullmatch(LIMITS["key_pattern"], key):
        return named("idempotency_key") + " must be [A-Za-z0-9._:-], 1 to 200 characters"
    if "\x00" in (note.get("details") or ""):
        return "the details must not contain NUL"
    details = note.get("details")
    if details is not None and len(details.strip().encode("utf-8")) > LIMITS["details_bytes"]:
        return ("the details are more than " + str(LIMITS["details_bytes"]) + " UTF-8 bytes; "
                "shorten them, or attach the full document")
    for file_id in file_ids:
        if not re.fullmatch(LIMITS["file_id_pattern"], file_id):
            return "not a presented file id: " + repr(file_id) + " (pf_ and 32 hex digits)"
    if len(files) + len(file_ids) > LIMITS["attachments"]:
        return ("a notification carries at most " + str(LIMITS["attachments"])
                + " attachments; " + str(len(files) + len(file_ids)) + " were given")
    total = 0
    for path in files:
        if not os.path.isfile(path):
            return "no such file: " + path
        size = os.path.getsize(path)
        if size > LIMITS["attachment_bytes"]:
            return (path + " is " + str(size) + " bytes; one attachment may be at most "
                    + str(LIMITS["attachment_bytes"]) + " bytes. Shrink or split it")
        total += size
    if total > LIMITS["notification_attachment_bytes"]:
        return ("the attachments add up to " + str(total) + " bytes; a notification may carry "
                "at most " + str(LIMITS["notification_attachment_bytes"]) + ". Send fewer or "
                "smaller files, or split them over several notifications")
    return None
'''
)


PRESENT_FILE_SHIM = (
    r'''#!/usr/bin/env python3
"""present-file <path> [--caption ...] [--title ...] [--notify "title" ...] — show a file to the
user in Lexi, and with --notify also send it as a notification."""
'''
    + _COMMON
    + r'''

USAGE = 'usage: present-file <path> [--caption "..."] [--title "..."]'
HELP = USAGE + """
       present-file <path> --notify "title" [--summary "..."] [--private] [--passive]
                    [--stream <s>] [--supersedes <correlation_id>] [--correlation-id <id>]

Shows the file in the user's app as a card in this conversation. With --notify, also sends
one milestone notification whose primary attachment is that file (one tap opens it):
  --summary         the notification body (one short sentence)
  --private         sensitivity=private (only when the content itself is sensitive)
  --passive         delivery=passive (routine reports, digests)
  --stream          grouping key, [a-z0-9-] up to 40 (e.g. digest)
  --correlation-id  this notification's id, so a later one can --supersedes it
  --supersedes      the correlation id of an earlier notification this one replaces
The path must be under the session workspace or your home (not /tmp).
Exit: 0 done, 1 refused or failed, 2 usage, 3 not available in this session."""
# --notify and its options: flag -> notify field.
NOTIFY_VALUES = {
    "--notify": "title",
    "--summary": "body",
    "--stream": "stream",
    "--supersedes": "supersedes",
    "--correlation-id": "correlation_id",
}
NOTIFY_SWITCHES = {"--private": ("sensitivity", "private"), "--passive": ("delivery", "passive")}
FLAGS = {field: flag for flag, field in NOTIFY_VALUES.items()}


def usage_error(message):
    print("present-file: " + message + "\n" + HELP, file=sys.stderr)
    sys.exit(2)


# notify field -> the forge-notify option that sets it (for the remedy line).
FORGE_NOTIFY_VALUES = {
    "title": "--title",
    "body": "--body",
    "stream": "--stream",
    "correlation_id": "--correlation-id",
    "supersedes": "--supersedes",
}


def remedy(note, file_id):
    """The forge-notify command that sends this same notification with the presented copy.

    Every field is carried, each value quoted and written --option=value, so a value
    that starts with -- survives forge-notify's parser."""
    words = ["forge-notify", "--kind", "milestone"]
    for field, option in FORGE_NOTIFY_VALUES.items():
        if field in note:
            words.append(option + "=" + shlex.quote(note[field]))
    if note.get("sensitivity") == "private":
        words.append("--private")
    if note.get("delivery") == "passive":
        words.append("--passive")
    words += ["--attach-file-id", file_id]
    return " ".join(words)


def parse_plain(args):
    """Without --notify: exactly as present-file always parsed (the last word is the path)."""
    path = caption = title = None
    note = {}
    i = 0
    while i < len(args):
        a = args[i]
        flag = a.split("=", 1)[0]
        if a == "--caption":
            caption = args[i + 1] if i + 1 < len(args) else None; i += 2
        elif a == "--title":
            title = args[i + 1] if i + 1 < len(args) else None; i += 2
        elif a.startswith("--caption="):
            caption = a.split("=", 1)[1]; i += 1
        elif a.startswith("--title="):
            title = a.split("=", 1)[1]; i += 1
        elif a in NOTIFY_VALUES:
            if i + 1 >= len(args):
                usage_error(a + " needs a value")
            note[NOTIFY_VALUES[a]] = args[i + 1]; i += 2
        elif flag in NOTIFY_VALUES and "=" in a:
            note[NOTIFY_VALUES[flag]] = a.split("=", 1)[1]; i += 1
        elif a in NOTIFY_SWITCHES:
            field, value = NOTIFY_SWITCHES[a]
            note[field] = value; i += 1
        else:
            path = a; i += 1
    return path, caption, title, note


def parse_strict(args):
    """With --notify: a flag never takes another flag as its value, and one path only."""
    path = caption = title = None
    note = {}
    i = 0
    while i < len(args):
        a = args[i]
        flag, has_value, inline = a.partition("=")
        if a in NOTIFY_SWITCHES:
            field, value = NOTIFY_SWITCHES[a]
            note[field] = value; i += 1
            continue
        if flag in ("--caption", "--title") or flag in NOTIFY_VALUES:
            if has_value:
                value = inline; i += 1
            elif i + 1 < len(args) and not args[i + 1].startswith("--"):
                value = args[i + 1]; i += 2
            else:
                usage_error(flag + " needs a value (write " + flag + "=... for one that "
                            "starts with --)")
            if flag == "--caption":
                caption = value
            elif flag == "--title":
                title = value
            else:
                note[NOTIFY_VALUES[flag]] = value
            continue
        if a.startswith("-") and a != "-":
            usage_error("unexpected option " + repr(a))
        if path is not None:
            usage_error("one file at a time: " + repr(path) + " and " + repr(a) + " were given")
        path = a; i += 1
    return path, caption, title, note


def main() -> None:
    args = sys.argv[1:]
    if args in (["-h"], ["--help"]):
        print(HELP)
        return
    notifying = any(a.partition("=")[0] == "--notify" for a in args)
    path, caption, title, note = (parse_strict if notifying else parse_plain)(args)
    if not path:
        print('usage: present-file <path> [--caption "..."] [--title "..."]', file=sys.stderr)
        sys.exit(2)
    if note and "title" not in note:
        usage_error('--summary, --private, --passive, --stream, --supersedes and '
                    '--correlation-id go with --notify "title"')
    if note and not note["title"].strip():
        usage_error("--notify needs a title")
    if note:
        source = os.path.abspath(os.path.expanduser(path))
        # Everything the notification could be refused for, before the file is presented.
        problem = check_note(note, FLAGS, [source] if os.path.isfile(source) else [])
        if problem is not None:
            usage_error(problem + "; nothing was presented")
    url = os.environ.get("FORGE_PRESENT_FILE_URL")
    if not url:
        print("present-file: not available in this session", file=sys.stderr)
        sys.exit(3)
    notify_url = None
    if note:
        notify_url = os.environ.get("FORGE_NOTIFY_URL")
        if not notify_url:
            print("present-file: --notify needs the Forge MCP, which this session does not "
                  "have; nothing was presented", file=sys.stderr)
            sys.exit(3)
        timeout = call_timeout("present-file")
    headers = broker_headers("present-file")
    payload = {"path": os.path.abspath(os.path.expanduser(path))}
    if caption:
        payload["caption"] = caption
    if title:
        payload["title"] = title
    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers=headers, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            presented = r.read().decode()
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        try:
            refused = json.loads(raw or "{}")
        except ValueError:
            refused = {"detail": raw}
        full = storage_full(e.code, refused if isinstance(refused, dict) else {"detail": raw})
        if notify_url is not None and full is not None:
            # The store is full: no card, and the notification goes text-only, saying so.
            note["kind"] = "milestone"
            result, error = send_storage_full(notify_url, note, full, headers, timeout)
            if error is not None:
                print(json.dumps({"presented": False, "notification": {"status": "error",
                                                                       "error": error}}))
                print("present-file: the file was NOT presented (Forge's storage is full: "
                      + full + ") and the notification was NOT sent: " + describe(error),
                      file=sys.stderr)
                sys.exit(1)
            print("present-file: the file was NOT presented (Forge's storage is full: " + full
                  + "); the notification was sent without it", file=sys.stderr)
            print_warnings("present-file", result)
            print(json.dumps({"presented": False, "notification": result}))
            return
        sys.stderr.write(raw); sys.stderr.write("\n"); sys.exit(1)
    except Exception as e:  # noqa: BLE001 - surface any transport error to the agent
        print("present-file:", e, file=sys.stderr); sys.exit(1)
    if notify_url is None:
        sys.stdout.write(presented); sys.stdout.write("\n")
        return
    shown = json.loads(presented)
    note["kind"] = "milestone"
    note["attachments"] = [{"file_id": shown["file_id"], "role": "primary"}]
    result, error = send_notify(notify_url, note, headers, timeout)
    if error is not None:
        print(json.dumps({**shown, "notification": {"status": "error", "error": error}}))
        print("present-file: the file was presented (" + shown["file_id"] + "; its card stays "
              "in the conversation), but the notification was NOT sent: " + describe(error)
              + ". To send only the notification, with the copy already presented, run: "
              + remedy(note, shown["file_id"]) + " (do not present the file again).",
              file=sys.stderr)
        sys.exit(1)
    print_warnings("present-file", result)
    print(json.dumps({**shown, "notification": result}))


main()
'''
)


FORGE_NOTIFY_SHIM = (
    r'''#!/usr/bin/env python3
"""forge-notify --kind K --title T [...] — send the user a notification about this session."""
'''
    + _COMMON
    + r"""

MAX_DETAILS_BYTES = """
    + str(MAX_DETAILS_BYTES)
    + r'''
USAGE = (
    'usage: forge-notify --kind milestone|decision|attention|error|info --title "..."\n'
    '                    [--body "..."] [--details-file x.md|-] [--severity s]\n'
    '                    [--attach a.pdf --attach b.png ...] [--attach-file-id pf_...]\n'
    '                    [--primary b.png|pf_...] [--private]\n'
    '                    [--passive | --delivery auto|alert|passive|silent]\n'
    '                    [--stream s] [--correlation-id id] [--supersedes id]\n'
    '                    [--idempotency-key k]'
)
HELP = USAGE + """

Sends one notification about this session (inline in the conversation, in the Forge
feed and, through the user's rules, on their phone). Notify for milestones, decisions,
blockers and failures; never for progress.
  --body             one short sentence of new context
  --details-file     longer Markdown shown when the notification is opened (at most
                     """ + str(MAX_DETAILS_BYTES) + """ UTF-8 bytes; - reads standard input)
  --attach           a file to carry, repeatable, in order; the first is the primary (the
                     tap target) unless --primary names another. Paths must be under the
                     session workspace or your home (not /tmp).
  --attach-file-id   a file already presented or staged (pf_...), carried without a new
                     copy; counts in the same order as --attach
  --private          sensitivity=private (only when the content itself is sensitive)
  --passive          delivery=passive; --delivery sets any level
  --stream           grouping key, [a-z0-9-] up to 40 (e.g. digest)
  --correlation-id   one incident = one id; a later notification can --supersedes it
  --idempotency-key  your own id for this notification: sending again with it stages no
                     new copies and returns the notification Forge already has
                     (state duplicate) instead of a second one
Questions (question=true with an ask) need the Forge MCP notify tool.
Everything is checked before anything is staged. Prints the result as JSON:
{notification_id, state, attachments: [...]}. A refusal after staging lists the
staged file ids ("staged"), to reuse with --attach-file-id.
Exit: 0 sent, 1 refused or failed, 2 usage, 3 not available in this session."""
VALUES = {
    "--kind": "kind",
    "--title": "title",
    "--body": "body",
    "--severity": "severity",
    "--delivery": "delivery",
    "--stream": "stream",
    "--correlation-id": "correlation_id",
    "--supersedes": "supersedes",
    "--idempotency-key": "idempotency_key",
}
FLAGS = {field: flag for flag, field in VALUES.items()}


def usage_error(message):
    print(json.dumps({"status": "error", "stage": "usage", "detail": message}))
    print("forge-notify: " + message + "\n" + USAGE, file=sys.stderr)
    sys.exit(2)


def parse(args):
    """(note, attachments, details_file, primary_index); attachments in order, each
    ("path", absolute path, as given) or ("file_id", id, as given)."""
    note, attachments = {}, []
    details_file = primary = None
    i = 0
    while i < len(args):
        a = args[i]
        flag, has_value, inline = a.partition("=")
        if a in ("-h", "--help"):
            print(HELP)
            sys.exit(0)
        if a == "--private":
            note["sensitivity"] = "private"; i += 1
            continue
        if a == "--passive":
            if note.get("delivery") not in (None, "passive"):
                usage_error("--passive and --delivery " + note["delivery"] + " disagree")
            note["delivery"] = "passive"; i += 1
            continue
        if flag not in VALUES and flag not in ("--attach", "--attach-file-id", "--primary",
                                               "--details-file"):
            usage_error("unexpected argument " + repr(a))
        if has_value:
            value = inline; i += 1
        elif i + 1 < len(args) and not args[i + 1].startswith("--"):
            value = args[i + 1]; i += 2
        else:
            usage_error(flag + " needs a value (write " + flag + "=... for one that starts "
                        "with --)")
        if flag == "--attach":
            attachments.append(("path", os.path.abspath(os.path.expanduser(value)), value))
        elif flag == "--attach-file-id":
            attachments.append(("file_id", value, value))
        elif flag == "--primary":
            primary = value
        elif flag == "--details-file":
            details_file = value
        elif flag == "--delivery" and note.get("delivery") not in (None, value):
            usage_error("--passive and --delivery " + value + " disagree")
        else:
            note[VALUES[flag]] = value
    for required in ("kind", "title"):
        if not note.get(required, "").strip():
            usage_error("--" + required + " is required")
    primary_index = 0
    if primary is not None:
        wanted = {primary, os.path.abspath(os.path.expanduser(primary))}
        matches = [n for n, (_, ref, _) in enumerate(attachments) if ref in wanted]
        if not matches:
            usage_error("--primary " + repr(primary) + " must be one of the --attach paths "
                        "or --attach-file-id ids")
        primary_index = matches[0]
    return note, attachments, details_file, primary_index


def read_details(path):
    try:
        if path == "-":
            raw = sys.stdin.buffer.read()
        else:
            with open(os.path.expanduser(path), "rb") as handle:
                raw = handle.read()
    except OSError as e:
        usage_error("cannot read --details-file " + path + ": " + str(e))
    if len(raw) > MAX_DETAILS_BYTES:
        usage_error("--details-file " + path + " is " + str(len(raw)) + " bytes; details may be "
                    "at most " + str(MAX_DETAILS_BYTES) + " UTF-8 bytes. Shorten it, or attach "
                    "the full document with --attach")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        usage_error("--details-file " + path + " is not UTF-8 text")


def refuse(stage, error, staged, extra=None):
    out = {"status": "error", "stage": stage, "error": error, **(extra or {})}
    if staged:
        out["staged"] = staged
    print(json.dumps(out))
    print("forge-notify: " + stage + " refused: " + describe(error), file=sys.stderr)
    if staged:
        print("forge-notify: already staged, reusable with --attach-file-id (or sent again "
              "with the same --idempotency-key): "
              + ", ".join(item["file_id"] + " (" + item["attach"] + ")" for item in staged),
              file=sys.stderr)
    sys.exit(1)


def main():
    note, attachments, details_file, primary_index = parse(sys.argv[1:])
    if details_file is not None:
        note["details"] = read_details(details_file)
    files = [ref for how, ref, _ in attachments if how == "path"]
    file_ids = [ref for how, ref, _ in attachments if how == "file_id"]
    for how, ref, given in attachments:
        if how == "path" and not os.path.isfile(ref):
            refuse("attach", {"status": None, "code": "file_not_found",
                              "detail": "no such file: " + given}, [], {"attach": given})
    problem = check_note(note, FLAGS, files, file_ids)
    if problem is not None:
        usage_error(problem + "; nothing was staged or sent")
    notify_url = os.environ.get("FORGE_NOTIFY_URL")
    stage_url = os.environ.get("FORGE_PRESENT_FILE_URL")
    if not notify_url or (files and not stage_url):
        print("forge-notify: not available in this session (it needs the Forge MCP)",
              file=sys.stderr)
        sys.exit(3)
    timeout = call_timeout("forge-notify")
    headers = broker_headers("forge-notify")
    key = note.get("idempotency_key")
    refs, staged = [], []
    for index, (how, ref, given) in enumerate(attachments):
        role = "primary" if index == primary_index else "supporting"
        if how == "file_id":
            refs.append({"file_id": ref, "role": role})
            continue
        payload = {"path": ref, "card": False}
        if key is not None:
            # The id this key and position always get: a retry reuses the first copy.
            payload.update({"idempotency_key": key, "index": index})
        status, body = post_json(stage_url, payload, headers, timeout)
        full = storage_full(status, body)
        if full is not None:
            # The store is full: send the notification text-only, saying so (design
            # section 10), rather than nothing. Files staged before this one stay staged.
            result, error = send_storage_full(notify_url, note, full, headers, timeout)
            if error is not None:
                refuse("notify", error, staged)
            print_warnings("forge-notify", result)
            print(json.dumps(result))
            return
        if status != 200:
            error = (http_error(status, body) if status is not None
                     else {"status": None, "code": "unreachable", "detail": body.get("detail")})
            refuse("attach", error, staged, {"attach": given, "index": index})
        if "duplicate" in body:
            # Forge already has this key's notification (a re-run with rebuilt files):
            # that is the answer; nothing more is staged or sent.
            print_warnings("forge-notify", body["duplicate"])
            print(json.dumps(body["duplicate"]))
            return
        staged.append({"attach": given, "file_id": body["file_id"]})
        refs.append({"file_id": body["file_id"], "role": role})
    if refs:
        note["attachments"] = refs
    result, error = send_notify(notify_url, note, headers, timeout)
    if error is not None:
        refuse("notify", error, staged)
    print_warnings("forge-notify", result)
    print(json.dumps(result))


main()
'''
)
