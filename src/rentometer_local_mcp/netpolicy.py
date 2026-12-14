"""The only requests this server can send.

One host, HTTPS, and a fixed table of operations: the calls Rentometer
documents for its API. Nothing else can leave the process, whatever a tool is
asked to do.

The table is enforced twice, by two pieces of code that share only the table:

* :func:`build_request` constructs a request for a named operation. It refuses
  a parameter the operation doesn't take and a path segment that isn't a plain
  identifier, so a tool cannot widen its own reach through an argument.
* :func:`check_request` inspects the finished request immediately before it is
  sent, against the *one operation the caller asked for*: its method, its exact
  path, its query names, whether it has a body. A request that is a perfectly
  good call to some other operation is refused. That matters here because the
  operations differ in price: the status poll and the report request are both
  GETs, and only one of them is free.

The credential travels in the ``Authorization`` header and nowhere else, and it
is attached by ``client.py`` only after the check passes. The API also accepts
a key in the query string; this server never uses that form, and the check
refuses a URL that carries one, because a URL ends up in logs a header does not.

Of the 17 operations Rentometer documents, 16 are in the table. The one left
out is the GET form of the Atlas screener, which the documentation describes as
identical to the POST form and less suitable for programs.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import httpx

from .costs import CreditType

SCHEME: Final = "https"
HOST: Final = "www.rentometer.com"
BASE_URL: Final = f"{SCHEME}://{HOST}"

#: Query parameters that would carry a credential. Never built, always refused.
CREDENTIAL_PARAMETERS: Final = frozenset({"api_key", "auth_key", "access_token"})

#: The one optional parameter that is not part of an operation's own list.
TOOL_TAG_PARAMETER: Final = "tool"

#: A path segment taken from Rentometer's own earlier answer, such as a batch id.
SEGMENT_PATTERN: Final = re.compile(r"[A-Za-z0-9_-]{1,128}")

JSON: Final = "application/json"
PDF: Final = "application/pdf"

#: Statuses Rentometer documents as refusals. With its error body they mean the
#: call did nothing and, per the pricing page, cost nothing.
_UNAUTHORIZED: Final = 401


class PolicyError(Exception):
    """A request was refused before it was sent. The message holds no caller value."""


@dataclass(frozen=True)
class Operation:
    """One documented API operation."""

    key: str
    method: str
    #: The path, with ``{name}`` for a segment taken from an earlier answer.
    path: str
    #: The credit a successful call spends, or ``None`` when it spends nothing.
    credit_type: CreditType | None = None
    #: Query parameters the operation documents. Anything else is refused.
    query: frozenset[str] = frozenset()
    #: Whether the operation takes a JSON body.
    has_body: bool = False
    #: Whether Rentometer documents its ``tool`` label for this operation.
    accepts_tool_tag: bool = False
    #: Statuses that mean the operation did what was asked.
    success: frozenset[int] = frozenset({200})
    #: Statuses Rentometer documents as refusals for this operation, besides 429.
    refusals: frozenset[int] = frozenset({_UNAUTHORIZED})
    #: What the response body is.
    accept: str = JSON
    #: Upper bound on the response body, in bytes.
    max_bytes: int = 5 * 1024 * 1024
    #: Name of the ``{...}`` segment in ``path``, when there is one.
    segment: str | None = None

    @property
    def pattern(self) -> re.Pattern[str]:
        """The exact paths this operation may be sent to."""
        escaped = re.escape(self.path)
        if self.segment is not None:
            escaped = escaped.replace(re.escape("{" + self.segment + "}"), SEGMENT_PATTERN.pattern)
        return re.compile(escaped)

    @property
    def route(self) -> str:
        """The operation as a log line may show it: method and path template."""
        return f"{self.method} {self.path}"


_LOCATION: Final = frozenset({"address", "latitude", "longitude"})
_FILTERS: Final = frozenset(
    {
        "bedrooms",
        "baths",
        "building_type",
        "look_back_days",
        "end_date",
        "min_price",
        "max_price",
        "min_sqft",
        "max_sqft",
        "radius_miles",
    }
)

_OPERATIONS: Final[tuple[Operation, ...]] = (
    Operation(
        "summary",
        "GET",
        "/api/v1/summary",
        CreditType.QUICKVIEW,
        query=_LOCATION | _FILTERS | {"slug"},
        accepts_tool_tag=True,
        refusals=frozenset({401, 402, 403, 404, 422}),
    ),
    Operation(
        "nearby_comps",
        "GET",
        "/api/v1/nearby_comps",
        CreditType.PREMIUM,
        query=_LOCATION | _FILTERS | {"token"},
        accepts_tool_tag=True,
        refusals=frozenset({401, 402, 403, 404, 422}),
    ),
    Operation(
        "property_rents",
        "GET",
        "/api/v1/property_rents",
        CreditType.PREMIUM,
        query=frozenset({"address", "max_age"}),
        accepts_tool_tag=True,
        refusals=frozenset({401, 402, 404}),
    ),
    Operation(
        "batch_submit",
        "POST",
        "/api/v1/batch_summary",
        CreditType.QUICKVIEW,
        has_body=True,
        success=frozenset({202}),
        refusals=frozenset({401, 402, 403, 422}),
    ),
    Operation(
        "batch_status",
        "GET",
        "/api/v1/batch_summary/{batch_id}",
        segment="batch_id",
        refusals=frozenset({401, 404}),
        # A finished batch of 1,000 properties carries 1,000 summaries.
        max_bytes=32 * 1024 * 1024,
    ),
    Operation(
        "pro_report_request",
        "GET",
        "/api/v1/request_pro_report",
        CreditType.PRO_REPORT,
        query=frozenset({"token"}),
        accepts_tool_tag=True,
        success=frozenset({202}),
        refusals=frozenset({401, 402, 404}),
    ),
    Operation(
        "pro_report_status",
        "GET",
        "/api/v1/pro_report_status",
        query=frozenset({"token"}),
        # 202 queued, 303 ready (read, never followed), 400 not requested yet.
        success=frozenset({202, 303, 400}),
        # 404 for a token Rentometer doesn't know (observed live 2026-12-14).
        refusals=frozenset({401, 404}),
    ),
    Operation(
        "pro_report_pdf",
        "GET",
        "/api/v1/download_pro_report",
        query=frozenset({"token", "download"}),
        accept=PDF,
        refusals=frozenset({401, 404}),
        max_bytes=25 * 1024 * 1024,
    ),
    Operation(
        "atlas_search",
        "GET",
        "/api/v1/atlas/search",
        query=frozenset({"q", "limit", "geoid", "area_type"}),
        accepts_tool_tag=True,
    ),
    Operation(
        "atlas_facts",
        "GET",
        "/api/v1/atlas/facts",
        CreditType.QUICKVIEW,
        query=frozenset({"slug", "geoid", "area_type"}),
        accepts_tool_tag=True,
        refusals=frozenset({400, 401, 402, 404, 422}),
    ),
    Operation(
        "atlas_rankings",
        "GET",
        "/api/v1/atlas/rankings",
        CreditType.QUICKVIEW,
        query=frozenset({"area_type", "metric", "within", "order", "limit", "offset"}),
        accepts_tool_tag=True,
        refusals=frozenset({400, 401, 402, 403, 404, 422}),
    ),
    Operation(
        "atlas_screener",
        "POST",
        "/api/v1/atlas/screener",
        CreditType.QUICKVIEW,
        has_body=True,
        accepts_tool_tag=True,
        refusals=frozenset({400, 401, 402, 403, 404, 422}),
    ),
    Operation("atlas_metrics", "GET", "/api/v1/atlas/metrics", accepts_tool_tag=True),
    Operation("rate_limit", "GET", "/api/v1/rate_limit"),
    Operation("auth", "GET", "/api/v1/auth"),
    Operation(
        "whats_new",
        "GET",
        "/api/v1/whats_new",
        query=frozenset({"category", "limit"}),
    ),
)

OPERATIONS: Final[dict[str, Operation]] = {op.key: op for op in _OPERATIONS}

Scalar = str | int | float | bool


def _render(value: Scalar) -> str:
    """A query value as Rentometer expects it."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def build_request(
    operation: Operation,
    *,
    query: Mapping[str, Scalar | None] | None = None,
    segment: str | None = None,
    body: Mapping[str, Any] | None = None,
    tool_tag: str | None = None,
) -> httpx.Request:
    """Build the request for ``operation``. No credential is attached here.

    ``None`` values in ``query`` are left out. A parameter the operation does not
    document, a missing or malformed path segment, or a body on an operation
    that takes none is a :class:`PolicyError`.
    """
    path = operation.path
    if operation.segment is None:
        if segment is not None:
            raise PolicyError(f"The {operation.key} operation takes no path parameter.")
    else:
        if segment is None or not SEGMENT_PATTERN.fullmatch(segment):
            raise PolicyError(
                f"{operation.segment} must be 1 to 128 letters, digits, '_' or '-'. "
                "Nothing was sent."
            )
        path = path.replace("{" + operation.segment + "}", segment)

    params: dict[str, str] = {}
    for name, value in (query or {}).items():
        if value is None:
            continue
        if name not in operation.query:
            raise PolicyError(f"The {operation.key} operation does not take that parameter.")
        params[name] = _render(value)
    if tool_tag and operation.accepts_tool_tag:
        params[TOOL_TAG_PARAMETER] = tool_tag

    if body is not None and not operation.has_body:
        raise PolicyError(f"The {operation.key} operation takes no request body.")
    if body is None and operation.has_body:
        raise PolicyError(f"The {operation.key} operation needs a request body.")

    return httpx.Request(
        operation.method,
        f"{BASE_URL}{path}",
        params=params or None,
        json=dict(body) if body is not None else None,
        headers={"Accept": operation.accept},
    )


def check_request(
    request: httpx.Request, operation: Operation, *, secret: str | None = None
) -> None:
    """Refuse anything that is not exactly a call to ``operation`` over HTTPS.

    Called on the finished request immediately before the credential is
    attached and the request is sent. It trusts nothing about how the request
    was built, and it does not accept a request merely because some operation
    would allow it.

    ``secret`` is the API key. A request that carries it anywhere but the
    header it is about to be given (a key pasted into an address, say) is
    refused: a URL and a body are logged in places a header is not.
    """
    url = request.url
    if secret:
        carried = str(url) + url.query.decode("ascii", errors="replace")
        for name, value in url.params.multi_items():
            carried += f" {name} {value}"
        if secret in carried or secret.encode() in request.content:
            raise PolicyError(
                "Refused: an argument holds the API key. The key belongs only in the "
                "server's environment."
            )
    if url.scheme != SCHEME:
        raise PolicyError("Refused: only HTTPS requests are sent.")
    if url.host != HOST:
        raise PolicyError("Refused: requests go to www.rentometer.com only.")
    if url.port not in (None, 443):
        raise PolicyError("Refused: requests go to the standard HTTPS port only.")
    if url.userinfo:
        raise PolicyError("Refused: a URL must not carry a user name or password.")
    if url.fragment:
        raise PolicyError("Refused: a URL must not carry a fragment.")
    if "authorization" in request.headers:
        raise PolicyError("Refused: the credential is attached after this check, not before.")

    if request.method.upper() != operation.method:
        raise PolicyError(f"Refused: the {operation.key} operation uses another method.")

    # raw_path is what goes on the request line. Comparing it, not a decoded
    # form, means an encoded slash or a dot segment can't pass as the path.
    raw_path = url.raw_path.split(b"?", 1)[0].decode("ascii", errors="replace")
    if not operation.pattern.fullmatch(raw_path):
        raise PolicyError(f"Refused: that is not the path of the {operation.key} operation.")

    allowed = set(operation.query)
    if operation.accepts_tool_tag:
        allowed.add(TOOL_TAG_PARAMETER)
    for name in url.params:
        if name.lower() in CREDENTIAL_PARAMETERS:
            raise PolicyError("Refused: a credential must never travel in a URL.")
        if name not in allowed:
            raise PolicyError(
                f"Refused: the {operation.key} operation does not take that parameter."
            )

    has_content = bool(request.headers.get("content-length", "0").strip("0"))
    if has_content != operation.has_body:
        raise PolicyError(f"Refused: the {operation.key} operation's body rule was broken.")
