"""Security and audit helpers used across Refiner services.

This module centralizes:
- log redaction of common secret formats,
- URL safety policy checks (allowlist/blocklist/private-host guards), and
- lightweight append-only audit logging.

The helpers are intentionally dependency-light so they can be reused by both
CLI and web entry points.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import socket
import string
import time
from dataclasses import dataclass
from functools import partial
from ipaddress import ip_address
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)


_DEFAULT_REDACT_KEYS = [
    "API_KEY",
    "ACCESS_TOKEN",
    "AUTH_TOKEN",
    "PASSWORD",
    "SECRET",
    "TOKEN",
    "KEY",
]

# Names whose value is a secret in any case. ``key`` alone is not among them: a
# cache key or an issue key is no secret. The names are looked up in a copy of the
# text in small letters, which is far quicker than a search without case.
_SECRET_NAME_RE = re.compile(
    r"token|password|passwd|passphrase|secret(?:[_-]?key)?|api[_-]?key|access[_-]?key|private[_-]?key"
)
_SMALL_LETTERS = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)
# A quoted value is taken with its spaces, also if the text was cut before the
# closing quote. One of the groups holds the value.
_QUOTED = r"""(?:"((?:[^"\\\n]|\\.)+)|'((?:[^'\\\n]|\\.)+)|\\+["']((?:[^"'\\\n]|\\+[^"'\\\n])+)"""
_NO_VALUE = r"""(?:[=>]|\\*["']|(?i:null|none|true|false)(?![^\s,;)\]}"']))"""
# The value has to follow the name (``token=``, ``"token": ``, ``\"token\":``), so
# ``tokens=12``, ``max_tokens: 4096`` and ``token_count`` stay readable.
_ASSIGNED_VALUE_RE = re.compile(
    r"""(?:\\*["'])?\s*(?:=|:(?!:))[=>]*\s*""" + _QUOTED + rf"|(?!{_NO_VALUE})([^\s,;]+))"
)
# On a command line only a space follows (``--token abc``), or the next element of
# a list (``'--token', 'abc'``). That counts only for a name with leading dashes.
_OPTION_VALUE_RE = re.compile(r"""(?:[ \t]+|["'],[ \t]*)""" + _QUOTED + rf"|(?!--|{_NO_VALUE})(\S+))")
_DASHES_RE = re.compile(r"(?<![\w-])-[\w-]*\Z")
_LONGEST_OPTION = 60

# In every pattern, group 1 stays and the rest is masked. No pattern may look past
# the place where its next match can begin, or a long line takes very long.

# Secrets by their place: a cookie header (to the end of the line), an Authorization
# header, after the word bearer, and user:password@ in an address (up to the last @
# before the path).
_DEFAULT_PLACE_PATTERNS = [
    r"""((?i:cookie)(?:\\*["'])?[ \t]*:[ \t]*)\S.*""",
    r"""((?i:authorization)(?:\\*["'])?\s*[:=]\s*(?:\\*["'])?(?i:(?:basic|bearer|digest|token)[ \t]+)?)[^\s,;"'\\]+""",
    r"((?i:\bbearer)[ \t]+)(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{20,}",
    r"""(://[^\s/:@"'<>]*:)[^\s/"'<>]+(?=@)""",
]

# Secrets by their own form.
_DEFAULT_SECRET_PATTERNS = [
    r"sk-[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"ya29\.[A-Za-z0-9\-_]+",
    r"AIza[0-9A-Za-z\-_]{20,}",
    r"gh[oprsu]_[A-Za-z0-9][A-Za-z0-9_.-]{19,}",
]


def _split_csv(value: str) -> List[str]:
    """Split a comma-separated env value into normalized non-empty entries."""
    return [item.strip() for item in value.split(",") if item and item.strip()]


def _rules(patterns: Iterable[str]) -> List[Callable[[str], str]]:
    """One masking step for each pattern that compiles."""
    rules: List[Callable[[str], str]] = []
    for pat in patterns:
        try:
            compiled = re.compile(pat)
        except re.error:
            continue
        rules.append(partial(compiled.sub, r"\1***" if compiled.groups else "***"))
    return rules


def _redact_named_values(text: str) -> str:
    """Mask the value after each secret name."""
    parts: List[str] = []
    done = 0
    for name in _SECRET_NAME_RE.finditer(text.translate(_SMALL_LETTERS)):
        if name.start() < done:  # part of a value that is masked already
            continue
        value = _ASSIGNED_VALUE_RE.match(text, name.end())
        if not value and _DASHES_RE.search(text[max(done, name.start() - _LONGEST_OPTION):name.start()]):
            value = _OPTION_VALUE_RE.match(text, name.end())
        if value:
            parts += [text[done:value.start(value.lastindex)], "***"]
            done = value.end()
    return "".join(parts) + text[done:]


def _redaction_rules() -> Tuple[List[Callable[[str], str]], List[Callable[[str], str]]]:
    """Build the masking steps from env overrides or secure defaults.

    Returns all of them, and those for a text that may hold program code: there
    ``token = read()`` is no secret, so only names in capitals and a secret's own
    form count.
    """
    env_keys = _split_csv(os.getenv("REFINER_REDACT_KEYS", ""))
    env_patterns = _split_csv(os.getenv("REFINER_REDACT_PATTERNS", ""))
    names = _rules(rf"({re.escape(key)}\s*[:=]\s*)[^\s,;]+" for key in env_keys or _DEFAULT_REDACT_KEYS)
    any_case = [] if env_keys else [_redact_named_values]
    places = _rules([] if env_patterns else _DEFAULT_PLACE_PATTERNS)
    forms = _rules(env_patterns or _DEFAULT_SECRET_PATTERNS)
    # The places come first: "token: Bearer abc" has two words to mask.
    return places + names + any_case + forms, names + forms


_REDACT_RULES, _REDACT_CODE_RULES = _redaction_rules()


def redact_text(text: str, *, code: bool = False) -> str:
    """Redact likely secret values from a free-form text string.

    ``code``: the text may hold program code that has to stay readable.
    """
    if not text:
        return text
    for rule in _REDACT_CODE_RULES if code else _REDACT_RULES:
        text = rule(text)
    return text


class RedactionFilter(logging.Filter):
    """Logging filter that redacts secrets in the finished message."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Apply in-place redaction and keep the record.

        The message is put together first: a name in the template and its value
        in the arguments belong together, and an argument can be an exception.
        """
        try:
            message = record.getMessage()
            redacted = redact_text(message)
            if redacted != message:
                record.msg, record.args = redacted, ()
        except Exception:
            self._redact_parts(record)
        self._redact_trace(record)
        return True

    @staticmethod
    def _redact_trace(record: logging.LogRecord) -> None:
        """The handler adds the traceback after the message, so it is written
        out here first."""
        try:
            if record.exc_info and not record.exc_text:
                record.exc_text = logging.Formatter().formatException(record.exc_info)
            record.exc_text = redact_text(record.exc_text)
            record.stack_info = redact_text(record.stack_info)
        except Exception:
            record.exc_info = record.exc_text = record.stack_info = None

    @staticmethod
    def _redact_parts(record: logging.LogRecord) -> None:
        """The arguments do not fit the template. The handler reports that and
        shows both, so each part is redacted by itself."""
        try:
            args = record.args if isinstance(record.args, tuple) else (record.args,)
            record.args = tuple(redact_text(str(arg)) for arg in args)
            record.msg = redact_text(str(record.msg))
        except Exception:
            record.msg, record.args = "log message left out: not readable", ()


def attach_redaction_filter(logger_obj: Optional[logging.Logger] = None) -> None:
    """Attach :class:`RedactionFilter` to each handler on the target logger."""
    target = logger_obj or logging.getLogger()
    for handler in target.handlers:
        handler.addFilter(RedactionFilter())


def ensure_file_permissions(path: str, mode: int = 0o600) -> None:
    """Best-effort chmod for sensitive files."""
    try:
        os.chmod(path, mode)
    except Exception:
        return


def ensure_dir_permissions(path: str, mode: int = 0o700) -> None:
    """Create a directory and enforce restrictive permissions."""
    try:
        os.makedirs(path, exist_ok=True)
        os.chmod(path, mode)
    except Exception:
        return


def is_private_host(hostname: str) -> bool:
    """Return ``True`` when hostname resolves to local/private network ranges."""
    if not hostname:
        return True
    lowered = hostname.lower()
    if lowered in {"localhost"}:
        return True
    if lowered.endswith(".local") or lowered.endswith(".internal"):
        return True
    try:
        infos = socket.getaddrinfo(hostname, None)
    except Exception:
        return False
    for info in infos:
        addr = info[4][0]
        try:
            ip = ip_address(addr)
        except Exception:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            return True
    return False


def url_allowed(url: str, *, private_urls: Iterable[str] = ()) -> bool:
    """Validate a URL against scheme, allowlist, blocklist, and private-host policy."""
    if not url:
        return False
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return False
    host = parsed.hostname or ""
    if not host:
        return False
    allowlist = _split_csv(os.getenv("REFINER_URL_ALLOWLIST", ""))
    allowed_by_list = False
    if allowlist:
        allowed_by_list = any(host == entry or host.endswith("." + entry) for entry in allowlist)
        if not allowed_by_list:
            return False
    allow_private = os.getenv("REFINER_ALLOW_PRIVATE_URLS", "").strip().lower() in {"1", "true", "yes", "y"}
    if not allow_private and not allowed_by_list and url not in private_urls and is_private_host(host):
        return False
    blocklist = _split_csv(os.getenv("REFINER_URL_BLOCKLIST", ""))
    if blocklist:
        if any(host == entry or host.endswith("." + entry) for entry in blocklist):
            return False
    return True


def mcp_url_allowed(url: str) -> bool:
    """Apply normal URL policy plus exact operator-approved private MCP URLs.

    This grants no private-network access to research/download URL consumers.
    The complete scheme, host, port, path and query must match an approved URL;
    global host allowlists and blocklists continue to constrain MCP as well.
    """
    parsed = urlparse(url)
    if parsed.username is not None or parsed.password is not None or parsed.fragment:
        return False
    return url_allowed(url, private_urls=_split_csv(os.getenv("REFINER_MCP_PRIVATE_URLS", "")))


@dataclass
class AuditEvent:
    """Structured audit record written by :class:`AuditLogger`."""

    action: str
    actor: Optional[str]
    status: str
    timestamp: float
    details: Dict[str, object]

    def to_record(self) -> Dict[str, object]:
        """Serialize the event into a JSON-ready dictionary."""
        return {
            "action": self.action,
            "actor": self.actor,
            "status": self.status,
            "ts": self.timestamp,
            "details": self.details,
        }


class AuditLogger:
    """Append-only JSONL audit logger with secure file-permission defaults."""

    def __init__(self, path: str):
        """Create the target file and ensure restrictive permissions."""
        self.path = path
        ensure_dir_permissions(os.path.dirname(path), mode=0o700)
        try:
            if not os.path.exists(path):
                with open(path, "w", encoding="utf-8") as handle:
                    handle.write("")
            ensure_file_permissions(path, 0o600)
        except Exception:
            pass

    def log(self, action: str, *, actor: Optional[str], status: str, details: Optional[Dict[str, object]] = None) -> None:
        """Write one audit event; failures are non-fatal and debug logged."""
        payload = AuditEvent(
            action=action,
            actor=actor,
            status=status,
            timestamp=time.time(),
            details=details or {},
        ).to_record()
        try:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(payload) + "\n")
        except Exception as exc:
            logger.debug("Failed to write audit log: %s", exc)


def hash_identifier(value: str) -> str:
    """Return a stable SHA-256 hash for pseudonymous identifiers."""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
