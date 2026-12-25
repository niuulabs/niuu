"""A VM guest's broker fetches its own Forge session credential at launch.

A VM runtime cannot carry the session credential (``SessionSpec.forge_session``)
in what it sends a guest: bootstraps are persisted and replayed on recovery, and
guest commands may be audited in clear (HGX's exec log). Instead the runtime
launches Skuld through :func:`broker_launch_program`, a short Python program run
by the guest's Skuld interpreter. It

1. drops every empty or relative ``sys.path`` / ``PYTHONPATH`` entry and
   ``PYTHONSAFEPATH`` before importing anything, so neither it nor Skuld imports
   from the checkout, and Skuld's agents get an ordinary Python environment,
2. asks Forge for the credential of the launch it was started for
   (``POST /api/v1/forge/sessions/{id}/forge-session-credential`` with that
   ``launch_id``; Forge refuses any launch but the session's current one),
3. records a one-line, non-secret result in a state file the runtime reads
   before it reports the start (see :data:`STATE_OK` and the other states),
4. puts the token and its grants into its own environment only
   (``SKULD__FORGE_MCP__TOKEN`` / ``SKULD__FORGE_MCP__GRANTS``, as a local
   session's broker gets them; any other spelling of those names is removed),
5. changes into the workspace and replaces itself with Skuld (``python -P``, run
   as ``-m skuld`` is), whose config files are pinned to the ones the launcher
   read: the operator's ``NIUU_CONFIG``, else the first existing of the launcher's
   own ``config.yaml`` and ``/etc/skuld/config.yaml``, never the checkout's.
   ``NIUU_CONFIG`` then gets its original value back, so agents inherit nothing.

The token never touches argv, a file, the runtime's commands or a log line.
Every broker launch fetches again, so a recovered broker gets a valid token, and
a restart (new launch) or stop revokes the previous one exactly as for local
sessions.

The request goes straight to the configured Forge URL: proxy environment
variables are ignored and redirects are refused, so neither the caller's bearer
nor the token in the answer can reach another host. The bearer, when the guest
has one, is resolved as Skuld resolves its own (``SkuldSettings.external_api_token``:
``SKULD__EXTERNAL_API_TOKEN``, ``VOLUNDR_EXTERNAL_API_TOKEN`` or YAML), read in the
launcher's own directory: a ``config.yaml`` in the checkout is never consulted.

Only a broker that declares :data:`CREDENTIAL_ISOLATION` is given a token. Any
other (an older Skuld) is told apart up front: the program reports it, Forge
logs one warning, and Skuld starts on its own credential, as before. A 200 whose
body is not a valid credential for this launch is a refusal. Forge being
unreachable or answering 5xx is retried until the fetch deadline; any refusal, or
the deadline passing, exits non-zero without starting Skuld, with the reason in
the state file and on stderr.
"""

from __future__ import annotations

import json
from urllib.parse import urlsplit
from uuid import UUID

from volundr.adapters.outbound.local_process import FORGE_MCP_GRANTS_ENV, FORGE_MCP_TOKEN_ENV

FORGE_SESSION_CREDENTIAL_PATH = "/api/v1/forge/sessions/{session_id}/forge-session-credential"

#: First word of the state file's line. Each line is ``<state> <launch id> <detail>``.
STATE_OK = "ok"  # credential received; detail = its grants
STATE_NONE = "none"  # Skuld runs without a credential of its own (older Skuld, 204)
STATE_REFUSED = "refused"  # Forge refused (4xx, redirect, bad answer): retrying cannot help
STATE_UNREACHABLE = "unreachable"  # Forge unreachable or 5xx until the deadline
STATE_FAILED = "failed"  # the guest's own Skuld settings could not be read
STARTED_STATES = frozenset({STATE_OK, STATE_NONE})

#: The guest capability a broker must declare to be given a credential:
#: ``skuld.transports.session_env.<name> >= <version>``. Version 1 = every agent
#: process (the SDK's CLI and its version probe included) is spawned without the
#: broker's credentials. Merely having ``ForgeMcpConfig.token`` does not count:
#: earlier Skulds have the field but leak the environment to SDK agents.
CREDENTIAL_ISOLATION = ("FORGE_SESSION_CREDENTIAL_ISOLATION", 1)

_PROGRAM = """\
import os, sys
# Before any other import: no import from the checkout (an empty or relative
# PYTHONPATH entry), and nothing of this isolation leaks to Skuld's agents.
# Python has already made such entries absolute in sys.path, so they are
# matched by what they resolve to.
_raw = os.environ.get("PYTHONPATH", "").split(os.pathsep)
_relative = {{os.path.abspath(e or os.curdir) for e in _raw if not os.path.isabs(e)}}
sys.path[:] = [e for e in sys.path if e and os.path.abspath(e) not in _relative]
_pythonpath = [e for e in _raw if os.path.isabs(e)]
if _pythonpath:
    os.environ["PYTHONPATH"] = os.pathsep.join(_pythonpath)
else:
    os.environ.pop("PYTHONPATH", None)
os.environ.pop("PYTHONSAFEPATH", None)
# The one config file both this launcher and Skuld read, resolved here, outside
# the checkout: the operator's NIUU_CONFIG, else the first of Skuld's default
# files that exists. Skuld's own default (./config.yaml) would otherwise resolve
# in the workspace after the exec. Pinned before skuld.config is imported.
PREVIOUS_CONFIG = os.environ.get("NIUU_CONFIG")
if PREVIOUS_CONFIG:
    # As Skuld's YAML source reads it: ~ expanded, then made absolute here.
    TRUSTED_CONFIG = os.path.abspath(os.path.expanduser(PREVIOUS_CONFIG))
else:
    _defaults = (os.path.abspath("config.yaml"), "/etc/skuld/config.yaml")
    TRUSTED_CONFIG = next((p for p in _defaults if os.path.isfile(p)), _defaults[0])
os.environ["NIUU_CONFIG"] = TRUSTED_CONFIG
import json, time, urllib.error, urllib.request
URL = {url}
LAUNCH = {launch}
STATE_PATH = {state_path}
WORKSPACE = {workspace}
TOKEN_ENV = {token_env}
GRANTS_ENV = {grants_env}
CAPABILITY = {capability}
TIMEOUT = {timeout}
RETRY = {retry}
def say(text):
    sys.stderr.write("forge-session: " + text + "\\n")
    sys.stderr.flush()
def state(kind, detail=""):
    line = " ".join(part for part in (kind, LAUNCH, " ".join(str(detail).split())) if part)
    partial = STATE_PATH + ".partial"
    with open(os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
        out.write(line + "\\n")
    os.replace(partial, STATE_PATH)
def stop(kind, detail):
    state(kind, detail)
    say(detail)
    sys.exit(1)
# Skuld reads its settings case-insensitively: no spelling of these may survive.
for name in [n for n in os.environ if n.upper() in (TOKEN_ENV, GRANTS_ENV)]:
    del os.environ[name]
try:
    from skuld.config import ForgeMcpConfig
    from skuld.transports import session_env
except ImportError:
    accepts = False
else:
    accepts = "token" in getattr(ForgeMcpConfig, "model_fields", {{}}) and (
        getattr(session_env, CAPABILITY[0], 0) >= CAPABILITY[1]
    )
if accepts:
    # The grants this Skuld's settings accept: any other name is a refusal.
    try:
        from niuu.forge_mcp.models import ForgeMcpGrant
    except ImportError as exc:
        stop({failed}, "cannot read this Skuld's Forge MCP grants: %s" % type(exc).__name__)
    SUPPORTED = {{grant.value for grant in ForgeMcpGrant}}
try:
    # Read in this launcher's directory, outside the checkout: a config.yaml there
    # must never supply the bearer sent to Forge.
    from skuld.config import SkuldSettings
    bearer = getattr(SkuldSettings(), "external_api_token", "") or ""
except Exception as exc:
    stop({failed}, "cannot read this Skuld's settings: %s" % type(exc).__name__)
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}), NoRedirect())
headers = {{"Content-Type": "application/json", "Cache-Control": "no-store"}}
if bearer:
    headers["Authorization"] = "Bearer " + bearer
payload = json.dumps({{"launch_id": LAUNCH, "broker_accepts_token": accepts}}).encode()
deadline = time.monotonic() + TIMEOUT
problem = "no answer"
while True:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        stop({unreachable}, "Forge did not answer within %gs: %s" % (TIMEOUT, problem))
    request = urllib.request.Request(URL, data=payload, headers=headers, method="POST")
    try:
        with opener.open(request, timeout=remaining) as response:
            status, body = response.status, response.read()
        break
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        if exc.code < 500:
            refusal = "Forge refused this launch's credential: HTTP %d %s"
            stop({refused}, refusal % (exc.code, detail))
        problem = "HTTP %d" % exc.code
    except OSError as exc:
        problem = type(exc).__name__
    time.sleep(max(0.0, min(RETRY, deadline - time.monotonic())))
if not accepts:
    state({none}, "skuld lacks credential isolation")
    say("WARNING: this Skuld cannot keep a session credential from its agents; "
        "it runs on its own credential. Upgrade Skuld on the node to apply grants")
elif status == 200:
    try:
        issued = json.loads(body)
        token, grants = issued["token"], issued["grants"]
        valid = (
            isinstance(token, str) and token.strip() == token and bool(token)
            and isinstance(grants, list)
            and all(isinstance(g, str) and g and "," not in g for g in grants)
            and issued["launch_id"] == LAUNCH
        )
    except (ValueError, KeyError, TypeError):
        valid = False
    if not valid:
        stop({refused}, "Forge answered 200 without a valid credential for this launch")
    unknown = sorted(set(grants) - SUPPORTED)
    if unknown:
        unsupported = "Forge answered 200 with grants this Skuld does not support: %s"
        # Every name, unabridged: Forge sends a handful, and each one matters.
        stop({refused}, unsupported % ", ".join(unknown))
    os.environ[TOKEN_ENV] = token
    os.environ[GRANTS_ENV] = ",".join(grants)
    state({ok}, ",".join(grants) or "none")
    say("session credential received (grants: %s)" % (",".join(grants) or "none"))
elif status == 204:
    state({none}, "Forge issues this session no credential of its own")
    say("Forge issues this session no credential of its own")
else:
    stop({refused}, "unexpected answer from Forge: HTTP %d" % status)
os.chdir(WORKSPACE)
# Skuld fixes its config files when skuld.config is imported: import it with the
# trusted file pinned, then give NIUU_CONFIG back its value (unset when the operator
# set none, so Skuld's agents inherit nothing of this; else the operator's file as
# resolved here, never a path relative to the checkout), and run Skuld as
# python -m skuld would.
BOOT = (
    "import os, runpy\\n"
    "import skuld.config\\n"
    "previous = %s\\n"
    "if previous is None:\\n"
    "    os.environ.pop('NIUU_CONFIG', None)\\n"
    "else:\\n"
    "    os.environ['NIUU_CONFIG'] = previous\\n"
    "runpy.run_module('skuld', run_name='__main__', alter_sys=True)\\n"
) % repr(TRUSTED_CONFIG if PREVIOUS_CONFIG else None)
# -P: Skuld never imports from the checkout it runs in either.
os.execv(sys.executable, [sys.executable, "-P", "-c", BOOT])
"""


def forge_session_credential_url(forge_url: str, session_id: UUID | str) -> str:
    """Where a guest fetches ``session_id``'s credential through ``forge_url``."""
    parts = urlsplit(forge_url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise ValueError(f"Forge URL for session credentials must be http(s): {forge_url!r}")
    path = FORGE_SESSION_CREDENTIAL_PATH.format(session_id=UUID(str(session_id)))
    return forge_url.rstrip("/") + path


def parse_state(line: str) -> tuple[str, str, str]:
    """``(state, launch id, detail)`` of a state file line; empty strings when blank."""
    parts = line.strip().split(" ", 2)
    parts += [""] * (3 - len(parts))
    return parts[0], parts[1], parts[2]


def broker_launch_program(
    *,
    forge_url: str,
    session_id: UUID | str,
    launch_id: str,
    state_path: str,
    workspace: str,
    timeout_seconds: float,
    retry_interval_seconds: float,
) -> str:
    """Python source that fetches the credential, then becomes ``python -m skuld``.

    Run it with the guest's Skuld interpreter as ``python -P -c <program>`` from a
    directory outside the checkout (the launcher reads Skuld's settings there),
    its stdout/stderr going to the broker log. ``state_path`` receives the
    one-line result before Skuld starts in ``workspace``. It contains no secret.
    """
    if timeout_seconds <= 0:
        raise ValueError("The session credential fetch timeout must be positive")
    if retry_interval_seconds <= 0:
        raise ValueError("The session credential retry interval must be positive")
    if not launch_id or any(c.isspace() for c in launch_id):
        raise ValueError(f"Not a launch id: {launch_id!r}")
    for name, path in (("state path", state_path), ("workspace", workspace)):
        if not path.startswith("/"):
            raise ValueError(f"The credential {name} must be absolute: {path!r}")
    return _PROGRAM.format(
        url=json.dumps(forge_session_credential_url(forge_url, session_id)),
        launch=json.dumps(launch_id),
        state_path=json.dumps(state_path),
        workspace=json.dumps(workspace),
        capability=json.dumps(list(CREDENTIAL_ISOLATION)),
        token_env=json.dumps(FORGE_MCP_TOKEN_ENV),
        grants_env=json.dumps(FORGE_MCP_GRANTS_ENV),
        timeout=json.dumps(float(timeout_seconds)),
        retry=json.dumps(float(retry_interval_seconds)),
        ok=json.dumps(STATE_OK),
        none=json.dumps(STATE_NONE),
        refused=json.dumps(STATE_REFUSED),
        unreachable=json.dumps(STATE_UNREACHABLE),
        failed=json.dumps(STATE_FAILED),
    )
