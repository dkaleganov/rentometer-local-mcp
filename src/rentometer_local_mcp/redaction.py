"""Keeping the credential out of everything a person or a model can read.

The API key is the one secret this server holds. It is registered here the
moment it is read, and every string that leaves the process by a route other
than the ``Authorization`` header passes through :func:`redact` first: tool
results, error text, and every log line including tracebacks.

Redaction is by value and by shape. By value catches the configured key
wherever it turns up. By shape catches a bearer token or a signed query
parameter that is not the configured key, such as one a caller pasted into an
argument by mistake.

This is the last line, not the first. The first is that no code path formats
the key into a string at all; ``tests/test_privacy.py`` checks both.
"""

from __future__ import annotations

import logging
import os
import re
import sys
import traceback
from types import TracebackType
from typing import Any, Final

from .config import ENV_API_KEY

PLACEHOLDER: Final = "[redacted]"

#: Shorter values are not registered: replacing every occurrence of a
#: three-letter string would corrupt ordinary text, and no real key is that short.
_MIN_SECRET_LENGTH: Final = 8

_secrets: set[str] = set()

#: Sixteen characters at least, so the words that follow "bearer" in ordinary
#: prose ("bearer authentication") are left alone.
_BEARER: Final = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{16,}")
#: ``_`` may arrive percent-encoded inside a URL quoted in prose.
_SIGNED_PARAMETER: Final = re.compile(
    r"(?i)\b((?:api|auth)(?:_|%5f)key|access(?:_|%5f)token)=[^&\s\"'<>\\]+"
)


def register_secret(value: str) -> None:
    """Remember a value so it is removed from all output."""
    if len(value) >= _MIN_SECRET_LENGTH:
        _secrets.add(value)


def register_environment_secret() -> None:
    """Register the key from the environment, if one is set, before anything can log."""
    register_secret(os.environ.get(ENV_API_KEY, "").strip())


def forget_secrets() -> None:
    """Drop every registered value. For tests."""
    _secrets.clear()


def redact_tree(value: Any) -> Any:
    """``value`` with every string inside it redacted. For data about to be serialized.

    Redacting the serialized text instead would be simpler and wrong: a
    replacement that ends at a JSON escape leaves the document unparseable.
    """
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        # Names as well as values: a secret used as a field name is still a secret.
        return {
            (redact(key) if isinstance(key, str) else key): redact_tree(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [redact_tree(item) for item in value]
    return value


def redact(text: str) -> str:
    """``text`` with every registered secret and every credential-shaped run removed."""
    # Longest first, so a secret that contains another is replaced whole.
    for secret in sorted(_secrets, key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, PLACEHOLDER)
    text = _BEARER.sub(rf"\1 {PLACEHOLDER}", text)
    return _SIGNED_PARAMETER.sub(rf"\1={PLACEHOLDER}", text)


class RedactingFormatter(logging.Formatter):
    """Formats a record, then redacts the whole line.

    An exception is reduced to its chain of type names and the places it passed
    through. Its message is left out: an exception raised while handling a
    response can quote the response, and a response holds what a person asked
    about. Source lines are left out for the same reason.
    """

    def formatException(self, ei: object) -> str:
        if not isinstance(ei, tuple) or len(ei) != 3 or ei[1] is None:
            return ""
        parts: list[str] = []
        seen: set[int] = set()
        error: BaseException | None = ei[1]
        while error is not None and id(error) not in seen:
            seen.add(id(error))
            frames = traceback.extract_tb(error.__traceback__)
            where = ", ".join(f"{frame.name}:{frame.lineno}" for frame in frames[-4:])
            parts.append(f"{type(error).__name__} at {where or 'unknown'}")
            error = error.__cause__ or error.__context__
        return "exception: " + " <- ".join(parts)

    def format(self, record: logging.LogRecord) -> str:
        # Another handler may have formatted this record first and left a full
        # traceback cached on it. Format the exception again, this way.
        cached, record.exc_text = record.exc_text, None
        try:
            return redact(super().format(record))
        finally:
            record.exc_text = cached


def install_logging(level: str) -> None:
    """Send logs to stderr through the redacting formatter.

    stdout belongs to the MCP transport: one stray line there corrupts the
    protocol stream. The handler is installed on the root logger before the MCP
    SDK is imported into a server, so the SDK's own ``basicConfig`` finds a
    handler already present and adds none of its own.
    """
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        RedactingFormatter("%(asctime)s %(levelname)s %(name)s: %(message)s", "%Y-%m-%dT%H:%M:%S%z")
    )
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    # httpx logs each request line at INFO, URL and query string included, and
    # a query string holds the address a person asked about. Both libraries are
    # silenced outright, whatever level the owner chose.
    for name in ("httpx", "httpcore"):
        quiet = logging.getLogger(name)
        quiet.disabled = True
        quiet.propagate = False


def _redacting_excepthook(
    kind: type[BaseException], value: BaseException, trace: TracebackType | None
) -> None:
    # The exception's type is safe to print. Its text is not: it can quote
    # whatever was being handled. No traceback either: frames print source lines.
    sys.stderr.write(f"rentometer-local-mcp stopped: {kind.__name__}\n")


def install_excepthook() -> None:
    """Make an uncaught exception one redacted line on stderr."""
    sys.excepthook = _redacting_excepthook
