"""Shared contract for a session asking the user's device to open a link (LEX-3032/3033).

A session runs ``open-url <url> --reason "…"``; its Skuld broker validates the URL,
records an ``open_url`` tool_use turn (the card every client renders) and, once the
user's device opens or declines it, or it expires, a ``tool_result`` turn answering
that tool_use. The Lexi app posts the outcome through Forge
(``POST /sessions/{id}/open-url/{request_id}/result``). The limits below are wire
contract shared by the broker, Forge and the apps, not tunables.
"""

from __future__ import annotations

import ipaddress
import json
import re
import unicodedata
from dataclasses import dataclass
from enum import StrEnum
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

import idna

#: The ``tool_use`` name of the card and the turn metadata flag that marks its turns.
OPEN_URL_TOOL_NAME = "open_url"
OPEN_URL_METADATA_KEY = "open_url"
#: The longest URL a session may ask to open, before and after normalisation.
MAX_OPEN_URL_CHARS = 2048
#: The longest reason, counted after whitespace is collapsed.
MAX_OPEN_URL_REASON_CHARS = 280
#: The longest device name the app may report with a result.
MAX_DEVICE_NAME_CHARS = 120
#: A request id: ``ou_`` and 32 hex digits from a CSPRNG (unguessable, like ``pf_``).
OPEN_URL_REQUEST_ID_PATTERN = r"^ou_[0-9a-f]{32}$"
OPEN_URL_REQUEST_ID_RE = re.compile(OPEN_URL_REQUEST_ID_PATTERN)
ALLOWED_SCHEMES = frozenset({"http", "https"})


class OpenUrlStatus(StrEnum):
    PENDING = "pending"
    OPENED = "opened"
    DECLINED = "declined"
    EXPIRED = "expired"


#: What the app may report: it opened the link, or the user declined it.
OUTCOMES = frozenset({OpenUrlStatus.OPENED.value, OpenUrlStatus.DECLINED.value})
DEVICES = frozenset({"iphone", "mac", "ipad"})


class RefusalCode(StrEnum):
    """Why a request was refused (the ``code`` of a 400)."""

    SCHEME = "scheme"
    USERINFO = "userinfo"
    LENGTH = "length"
    HOST = "host"
    CHARS = "chars"
    REASON = "reason"
    TTL = "ttl"
    WAIT = "wait"
    OUTCOME = "outcome"
    DEVICE = "device"


class OpenUrlRefusedError(ValueError):
    """A request or result the contract refuses; ``code`` is a :class:`RefusalCode`."""

    def __init__(self, code: RefusalCode, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class NormalizedUrl:
    """A URL accepted for opening: the stored ASCII form and what to show and log."""

    url: str
    scheme: str
    host: str
    display_host: str


def _forbidden_char(char: str) -> bool:
    # Whitespace, C0/C1 controls, format characters (zero-width, bidi overrides that
    # can disguise a host) and line/paragraph separators.
    return char.isspace() or unicodedata.category(char) in {"Cc", "Cf", "Zl", "Zp"}


def _has_format_or_control(text: str) -> bool:
    # Controls and format characters (bidi overrides, zero-width) in display text.
    return any(unicodedata.category(char) in {"Cc", "Cf"} for char in text)


def _ascii_escape(text: str) -> str:
    """Percent-encode every non-ASCII character (UTF-8); ASCII is kept as written."""
    return "".join(char if ord(char) < 128 else quote(char, safe="") for char in text)


#: One DNS label as the browser will look it up: letters, digits, ``-`` and ``_``.
_LDH_LABEL_RE = re.compile(r"^[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?$")
#: A WHATWG "ends in a number" last label: decimal, or ``0x`` hex. Such a host is parsed
#: by browsers as IPv4 (``0x7f.1`` is 127.0.0.1), so only strict dotted-decimal passes.
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0[xX][0-9a-fA-F]*)$")
_IPV4_OCTET_RE = re.compile(r"^(?:0|[1-9][0-9]{0,2})$")
#: Longest host name (RFC 1035) in its ASCII form, without a trailing dot.
MAX_HOST_CHARS = 253

#: Script groups that may share a label (UTS #39 "highly restrictive"): Latin with the
#: Japanese, Korean or Chinese scripts. Any other mix shows the ``xn--`` A-label.
_SCRIPT_GROUPS = (
    frozenset({"LATIN", "CJK", "HIRAGANA", "KATAKANA", "KATAKANA-HIRAGANA"}),
    frozenset({"LATIN", "CJK", "HANGUL"}),
    frozenset({"LATIN", "CJK", "BOPOMOFO"}),
)


def _host_refused(message: str) -> OpenUrlRefusedError:
    return OpenUrlRefusedError(RefusalCode.HOST, message)


#: Characters UTS #46 maps to the label separator "." (ideographic and full-width stops).
_DOT_EQUIVALENTS = str.maketrans({"\u3002": ".", "\uff0e": ".", "\uff61": "."})


def _ascii_host(host: str) -> str:
    """The host's lower-case ASCII form, by non-transitional UTS #46 like browsers.

    ``host`` is the spelling as written (not ``urlsplit().hostname``, whose contextual
    lowercasing turns a final ``Σ`` into ``ς``: ``ΟΣ.中国`` must be ``xn--0xai…``, not
    ``xn--0xag…``). Each Unicode label is mapped on its own, so an ASCII label keeps the
    LDH rules (``_`` allowed) of :func:`_check_dns_host`. ``faß.de`` stays
    ``xn--fa-hia.de`` (IDNA2003 would map it to ``fass.de``, another site)."""
    labels = []
    for label in host.translate(_DOT_EQUIVALENTS).split("."):
        if label.isascii():
            labels.append(label.lower())
            continue
        try:
            # idna (>= 3.19 here) maps UTS #46 non-transitionally only (its
            # ``transitional`` argument is deprecated and ignored), as browsers do.
            labels.append(idna.encode(label, uts46=True).decode("ascii").lower())
        except (idna.IDNAError, UnicodeError):
            raise _host_refused("the host is not a valid domain name") from None
    return ".".join(labels)


def _check_dns_host(ascii_host: str) -> None:
    """Refuse a host a browser would read differently than it is shown.

    Allowed: LDH labels (letters, digits, ``-``, ``_``; IDN as A-labels), or, when the
    last label is numeric, a strict dotted-decimal IPv4 (no octal, hex or short forms).
    """
    name = ascii_host[:-1] if ascii_host.endswith(".") else ascii_host
    if not name or len(name) > MAX_HOST_CHARS:
        raise _host_refused("url has an invalid host name")
    labels = name.split(".")
    if _NUMERIC_LABEL_RE.fullmatch(labels[-1]):
        if len(labels) != 4 or not all(
            _IPV4_OCTET_RE.fullmatch(label) and int(label) <= 255 for label in labels
        ):
            raise _host_refused("an IPv4 host must be four decimal numbers 0-255")
        return
    if not all(_LDH_LABEL_RE.fullmatch(label) for label in labels):
        raise _host_refused("url host may hold only letters, digits, '-', '_' and dots")


#: Characters Chrome's IDN spoof checker blocks next to Latin letters: they read as
#: "/", "-" or "." beside them (``comノevil``, ``loginーgoogle``, ``accounts一google``).
_LATIN_ADJACENT_LOOKALIKES = frozenset("ノンソゾー一丶丿〳〴〵ゝゞヽヾ・")


def _label_scripts(label: str) -> set[str]:
    """The scripts of a U-label's letters and non-ASCII digits (UTS #39: ``०`` is
    Devanagari). ASCII digits, ``-`` and combining marks are script-neutral."""
    scripts: set[str] = set()
    for char in label:
        category = unicodedata.category(char)
        if not (category.startswith("L") or (category == "Nd" and not char.isascii())):
            continue
        scripts.add(unicodedata.name(char, "UNKNOWN").split(" ", 1)[0])
    return scripts


def _single_script(scripts: set[str]) -> bool:
    return len(scripts) <= 1 or any(scripts <= group for group in _SCRIPT_GROUPS)


def _matches_tld(scripts: set[str], tld_scripts: set[str]) -> bool:
    """Whether a label's non-Latin scripts are the TLD's (r2 lead decision): every one is
    a script of the TLD, or shares a script group (Japanese, Korean, Chinese) with it."""
    foreign = scripts - {"LATIN"}
    tld = tld_scripts - {"LATIN"}
    if not foreign:
        return True
    if not tld:
        return False
    return all(
        script in tld or any(script in group and tld <= group for group in _SCRIPT_GROUPS)
        for script in foreign
    )


def _unicode_label(label: str) -> str | None:
    if not label.startswith("xn--"):
        return None
    try:
        return idna.decode(label)
    except (idna.IDNAError, UnicodeError):
        return None  # punycode-shaped but not valid IDNA: show it as written


def _display_label(label: str, unicode_label: str | None, tld_scripts: set[str]) -> str:
    """The U-label when it cannot pass for another name, else the ``xn--`` A-label.

    Shown as the A-label (LEX-3033 r1 M1, r2 N1): a label mixing scripts (Cyrillic
    ``а`` in ``аpple``, Devanagari ``०`` in ``g००gle``); Latin beside a character that
    reads as punctuation (``comノevil``); a non-Latin label under a TLD of another
    script (``аррӏе.com``, ``例え.com``; ``пример.рф`` stays Unicode)."""
    if unicode_label is None:
        return label
    scripts = _label_scripts(unicode_label)
    if not _single_script(scripts):
        return label
    if "LATIN" in scripts and _LATIN_ADJACENT_LOOKALIKES.intersection(unicode_label):
        return label
    if not _matches_tld(scripts, tld_scripts):
        return label
    return unicode_label


def _display_host(ascii_host: str) -> str:
    labels = ascii_host.split(".")
    decoded = [_unicode_label(label) for label in labels]
    named = [(label, text) for label, text in zip(labels, decoded, strict=True) if label]
    tld_label, tld_text = named[-1] if named else ("", None)
    tld_scripts = _label_scripts(tld_text if tld_text is not None else tld_label)
    return ".".join(
        _display_label(label, text, tld_scripts)
        for label, text in zip(labels, decoded, strict=True)
    )


def normalize_open_url(raw: Any) -> NormalizedUrl:
    """Validate a URL to open and return its normalised ASCII form.

    Raises :class:`OpenUrlRefusedError` with a :class:`RefusalCode`; the message never
    repeats the URL, which can hold tokens.
    """
    if not isinstance(raw, str) or not raw:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url is required")
    if len(raw) > MAX_OPEN_URL_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.LENGTH, f"url is longer than {MAX_OPEN_URL_CHARS} characters"
        )
    if any(_forbidden_char(char) for char in raw):
        raise OpenUrlRefusedError(
            RefusalCode.CHARS, "url contains whitespace or control characters; encode them"
        )
    try:
        parts = urlsplit(raw)
    except ValueError:
        raise OpenUrlRefusedError(RefusalCode.HOST, "url could not be parsed") from None
    scheme = parts.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise OpenUrlRefusedError(RefusalCode.SCHEME, "only http and https URLs can be opened")
    if "@" in parts.netloc:
        raise OpenUrlRefusedError(
            RefusalCode.USERINFO, "url must not carry user:password@; never put credentials in it"
        )
    # Browsers read "\\" as "/" and decode "%" in a host, so "evil.org\\.example.com"
    # or "example.com%2eevil.org" would open a host other than the one shown (and "%"
    # also carries IPv6 zone ids). Neither has a place in an authority we accept.
    if "\\" in parts.netloc or "%" in parts.netloc:
        raise _host_refused("url host must not contain '\\' or '%'")
    try:
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        raise _host_refused("url has an invalid host or port") from None
    if not hostname:
        raise _host_refused("url has no host")
    # The host as written (no userinfo here; the port cut off): ``hostname`` has been
    # lowercased already, contextually for Unicode.
    written_host = parts.netloc.rsplit(":", 1)[0]
    if ":" in hostname:  # an IPv6 literal
        try:
            ascii_host = str(ipaddress.IPv6Address(hostname))
        except ValueError:
            raise _host_refused("url has an invalid IPv6 host") from None
        netloc_host = f"[{ascii_host}]"
        display = ascii_host
    else:
        ascii_host = _ascii_host(written_host)
        _check_dns_host(ascii_host)
        netloc_host = ascii_host
        display = _display_host(ascii_host)
    netloc = netloc_host if port is None else f"{netloc_host}:{port}"
    url = urlunsplit(
        (
            scheme,
            netloc,
            _ascii_escape(parts.path),
            _ascii_escape(parts.query),
            _ascii_escape(parts.fragment),
        )
    )
    if len(url) > MAX_OPEN_URL_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.LENGTH,
            f"url is longer than {MAX_OPEN_URL_CHARS} characters once encoded",
        )
    reparsed = urlsplit(url)
    if (reparsed.hostname or "").lower() != ascii_host.strip("[]") or reparsed.port != port:
        raise _host_refused("url host does not survive normalisation unchanged")
    return NormalizedUrl(url=url, scheme=scheme, host=ascii_host, display_host=display)


def normalize_reason(raw: Any) -> str:
    """The reason as plain one-line text, at most :data:`MAX_OPEN_URL_REASON_CHARS`."""
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise OpenUrlRefusedError(RefusalCode.REASON, "reason must be text")
    reason = " ".join(raw.split())
    if _has_format_or_control(reason):
        raise OpenUrlRefusedError(RefusalCode.REASON, "reason must be plain text")
    if len(reason) > MAX_OPEN_URL_REASON_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.REASON, f"reason is longer than {MAX_OPEN_URL_REASON_CHARS} characters"
        )
    return reason


def normalize_result(body: Any) -> tuple[str, str, str | None]:
    """``(outcome, device, device_name)`` from the app's result body, or a refusal."""
    if not isinstance(body, dict):
        raise OpenUrlRefusedError(RefusalCode.OUTCOME, "body must be a JSON object")
    outcome = body.get("outcome")
    # Strings first: an unhashable value (a list, an object) must refuse, not raise.
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        raise OpenUrlRefusedError(RefusalCode.OUTCOME, "outcome must be opened or declined")
    device = body.get("device")
    if not isinstance(device, str) or device not in DEVICES:
        raise OpenUrlRefusedError(RefusalCode.DEVICE, "device must be iphone, mac or ipad")
    raw_name = body.get("device_name")
    if raw_name is not None and not isinstance(raw_name, str):
        raise OpenUrlRefusedError(RefusalCode.DEVICE, "device_name must be text")
    name = " ".join((raw_name or "").split()) or None
    if name is not None and _has_format_or_control(name):
        raise OpenUrlRefusedError(RefusalCode.DEVICE, "device_name must be plain text")
    if name is not None and len(name) > MAX_DEVICE_NAME_CHARS:
        raise OpenUrlRefusedError(
            RefusalCode.DEVICE, f"device_name is longer than {MAX_DEVICE_NAME_CHARS} characters"
        )
    return outcome, device, name


def request_tool_input(
    *,
    request_id: str,
    url: str,
    display_host: str,
    reason: str,
    expires_at: str,
    session_name: str,
) -> dict[str, str]:
    """The ``input`` of the card's ``open_url`` tool_use part (exactly these fields)."""
    return {
        "request_id": request_id,
        "url": url,
        "display_host": display_host,
        "reason": reason,
        "expires_at": expires_at,
        "session_name": session_name,
    }


def resolution_payload(
    *,
    status: str,
    resolved_at: str,
    device: str | None = None,
    device_name: str | None = None,
) -> dict[str, str]:
    """The JSON of a resolution ``tool_result``: ``device`` keys only when known."""
    payload = {"status": status}
    if device:
        payload["device"] = device
    if device_name:
        payload["device_name"] = device_name
    payload["resolved_at"] = resolved_at
    return payload


def resolution_part(request_id: str, payload: dict[str, str]) -> dict[str, Any]:
    """The ``tool_result`` part answering the card's tool_use."""
    return {"type": "tool_result", "tool_use_id": request_id, "content": json.dumps(payload)}


def iso_z(moment: Any) -> str:
    """An aware datetime as ISO-8601 UTC with a ``Z`` and whole seconds."""
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")
