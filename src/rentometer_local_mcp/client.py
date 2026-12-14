"""One HTTPS call to Rentometer.

What this module guarantees about every call:

* It is checked against its own operation's route immediately before it is
  sent, and the credential is attached only after that check passes.
* It is sent once. Nothing here retries, whatever the failure.
* No redirect is followed. A 3xx is returned to the caller as it is.
* Proxy and certificate settings in the environment are ignored
  (``trust_env=False``), so a variable set by something else on the machine
  cannot route the credential through another host.
* The response body is bounded. A body over the operation's limit is abandoned.
* The caller learns which of two things happened when a call fails:
  :class:`NotSent` when nothing left the machine, :class:`OutcomeUnknown` when
  a request went out and no usable answer came back. For a paid call that
  difference is whether a credit may have been spent.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

import anyio
import httpx

from . import __version__
from .netpolicy import Operation, check_request
from .redaction import register_secret

USER_AGENT: Final = (
    f"rentometer-local-mcp/{__version__} (+https://github.com/dkaleganov/rentometer-local-mcp)"
)

_CONNECT_TIMEOUT_SECONDS: Final = 10.0

# httpx logs every request line at INFO, URL and query string included, and a
# query string holds the address a person asked about. Both libraries are
# silenced here, at import, so it holds however this package is started.
for _name in ("httpx", "httpcore"):
    _quiet = logging.getLogger(_name)
    _quiet.disabled = True
    _quiet.propagate = False


class NotSent(Exception):
    """Nothing reached Rentometer. No credit can have been spent."""


class OutcomeUnknown(Exception):
    """A request went out and no usable answer came back.

    ``status`` is the HTTP status when one arrived before the failure.
    """

    def __init__(self, reason: str, status: int | None = None) -> None:
        super().__init__(reason)
        self.status = status


class UnreadableBody(Exception):
    """The body arrived and is not the JSON object the documentation describes."""


@dataclass(frozen=True)
class ApiResponse:
    """What came back, reduced to what the tools use."""

    status: int
    body: bytes
    content_type: str
    rate_limit_usage: str | None
    rate_limit_tier: str | None
    retry_after_seconds: int | None


def _retry_after(headers: httpx.Headers) -> int | None:
    raw = headers.get("retry-after", "").strip()
    if raw.isdigit() and len(raw) <= 6:
        return int(raw)
    return None


def _header_text(headers: httpx.Headers, name: str) -> str | None:
    """A response header as short printable ASCII, or ``None``."""
    raw = headers.get(name)
    if raw is None:
        return None
    cleaned = "".join(ch for ch in raw if " " <= ch <= "~")[:200]
    return cleaned or None


class RentometerClient:
    """Sends prepared requests. Holds no credential between calls."""

    def __init__(
        self,
        *,
        timeout_seconds: float,
        key_reader: Callable[[], str],
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        # The connect limit is at most half the limit on the whole exchange, so a
        # connection that never opens always ends as "not sent" (nothing left
        # the machine) and never as an unknown outcome.
        self._timeout = httpx.Timeout(
            timeout_seconds, connect=min(_CONNECT_TIMEOUT_SECONDS, timeout_seconds / 2)
        )
        # httpx times each read, not the exchange: a body that trickles in
        # would never trip it, and a paid call holds the journal's lock while
        # it waits. This is the limit on the whole exchange.
        self._total_seconds = timeout_seconds
        self._key_reader = key_reader
        self._transport = transport

    async def send(self, request: httpx.Request, operation: Operation) -> ApiResponse:
        """Send ``request`` once, as a call to ``operation``, and return the bounded response.

        Raises:
            ConfigurationError: no usable key is configured. Nothing was sent.
            PolicyError: the request is not a call to ``operation``. Nothing was sent.
            NotSent: the connection could not be made. Nothing was sent.
            OutcomeUnknown: the request went out; the answer was lost or too large.
        """
        max_bytes = operation.max_bytes
        key = self._key_reader()
        register_secret(key)
        request.headers["User-Agent"] = USER_AGENT
        # Checked before the credential exists on the request: a request that
        # fails the check never carried the key anywhere.
        check_request(request, operation, secret=key)
        request.headers["Authorization"] = f"Bearer {key}"

        # A fresh client per call: calls can overlap, and nothing about one
        # (a connection, a cookie) should carry into the next.
        try:
            with anyio.fail_after(self._total_seconds):
                return await self._exchange(request, max_bytes)
        except TimeoutError:
            # The request may be on the wire, or answered in part.
            raise OutcomeUnknown("TotalTimeout") from None

    async def _exchange(self, request: httpx.Request, max_bytes: int) -> ApiResponse:
        async with httpx.AsyncClient(
            transport=self._transport,
            timeout=self._timeout,
            follow_redirects=False,
            trust_env=False,
            http2=False,
        ) as http:
            try:
                response = await http.send(request, stream=True)
            except (
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.PoolTimeout,
                httpx.UnsupportedProtocol,
                httpx.ProxyError,
            ) as exc:
                raise NotSent(type(exc).__name__) from None
            except httpx.HTTPError as exc:
                # Sent, or partly sent, with no response line read back.
                raise OutcomeUnknown(type(exc).__name__) from None

            status = response.status_code
            try:
                chunks: list[bytes] = []
                received = 0
                # Decoded bytes are what gets counted, so a compressed body
                # can't expand past the limit unnoticed.
                async for chunk in response.aiter_bytes():
                    received += len(chunk)
                    if received > max_bytes:
                        raise OutcomeUnknown("ResponseTooLarge", status)
                    chunks.append(chunk)
            except httpx.HTTPError as exc:
                raise OutcomeUnknown(type(exc).__name__, status) from None
            finally:
                await response.aclose()

            return ApiResponse(
                status=status,
                body=b"".join(chunks),
                content_type=(_header_text(response.headers, "content-type") or "").lower(),
                rate_limit_usage=_header_text(response.headers, "x-ratelimit-usage"),
                rate_limit_tier=_header_text(response.headers, "x-ratelimit-tier"),
                retry_after_seconds=_retry_after(response.headers),
            )


def _reject_constant(name: str) -> Any:
    raise ValueError(name)


def parse_json_object(body: bytes) -> dict[str, Any]:
    """Decode a response body that must be a JSON object.

    ``NaN`` and ``Infinity`` are refused: Python reads them, JSON does not
    define them, and a result holding one could not be sent to a client.
    """
    try:
        parsed = json.loads(body.decode("utf-8"), parse_constant=_reject_constant)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise UnreadableBody("not JSON") from None
    if not isinstance(parsed, dict):
        raise UnreadableBody("not a JSON object")
    return parsed
