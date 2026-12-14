"""What a response means, operation by operation.

An HTTP status alone does not say whether a call did what was asked, and for a
paid call it does not say whether a credit was spent. This module reads the
status together with the body and gives one of four verdicts:

``SUCCESS``
    The status is one the operation documents as success *and* the body is the
    JSON object the documentation describes, recognisable by a field only that
    response carries. For a paid call the credit is spent.

``REFUSED``
    The status is one the operation documents as a refusal *and* the body is
    Rentometer's own error object. Rentometer's pricing page says each
    successful call uses a credit, so a refusal is treated as free; the spend
    journal counts refusals anyway (see ``journal.py``).

``RATE_LIMITED``
    A 429. The request was turned away before it ran.

``UNKNOWN``
    Anything else: a status the operation doesn't document, a documented status
    with a body that isn't what it should be (an HTML page from a network edge,
    truncated JSON), a redirect. For a paid call the credit is counted as spent
    and the same call is blocked, because nothing here proves it wasn't charged.

The table errs toward ``UNKNOWN``. A wrong ``REFUSED`` would hand a credit back
to the cap that Rentometer had in fact taken.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final

from .client import ApiResponse, UnreadableBody, parse_json_object
from .netpolicy import PDF, SEGMENT_PATTERN, Operation


class Verdict(StrEnum):
    SUCCESS = "success"
    REFUSED = "refused"
    RATE_LIMITED = "rate_limited"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Classified:
    """A response, read."""

    verdict: Verdict
    status: int
    #: The decoded body, when it was a JSON object.
    body: dict[str, Any] = field(default_factory=dict)


def _number(value: Any) -> bool:
    return isinstance(value, int | float) and not isinstance(value, bool)


def _has_any(*names: str) -> Callable[[dict[str, Any]], bool]:
    return lambda body: any(name in body for name in names)


def _has_list(name: str) -> Callable[[dict[str, Any]], bool]:
    return lambda body: isinstance(body.get(name), list)


def _summary(body: dict[str, Any]) -> bool:
    return any(_number(body.get(name)) for name in ("mean", "median", "samples"))


def _batch_accepted(body: dict[str, Any]) -> bool:
    batch_id = body.get("batch_id")
    return isinstance(batch_id, str) and SEGMENT_PATTERN.fullmatch(batch_id) is not None


def _report_queued(body: dict[str, Any]) -> bool:
    status = body.get("status")
    return isinstance(status, str) and "queue" in status.lower()


def _screener(body: dict[str, Any]) -> bool:
    # Not documented; observed live on 2026-12-14 with a ``results`` list, a
    # match count and a balance. Any list that isn't part of Rentometer's
    # error body still counts as rows, in case the name changes: an error
    # body's own lists (errors, links) never do, or every refusal would look
    # like a success.
    rows = any(
        isinstance(value, list)
        for name, value in body.items()
        if name not in (*_ERROR_NAMES, "links")
    )
    return rows or _number(body.get("credits_remaining"))


#: How to recognise each operation's success body.
_SIGNATURES: Final[dict[str, Callable[[dict[str, Any]], bool]]] = {
    "summary": _summary,
    "nearby_comps": _has_list("nearby_properties"),
    "property_rents": lambda body: (
        isinstance(body.get("property_listings"), list) or _number(body.get("count"))
    ),
    "batch_submit": _batch_accepted,
    "batch_status": lambda body: isinstance(body.get("status"), str),
    "pro_report_request": _report_queued,
    "atlas_search": _has_list("results"),
    "atlas_facts": lambda body: any(
        isinstance(body.get(name), dict) for name in ("area", "rent_breakdown", "facts")
    ),
    "atlas_rankings": _has_list("rankings"),
    "atlas_screener": _screener,
    "atlas_metrics": _has_list("metrics"),
    "rate_limit": _has_any("windows", "tier"),
    # The docs say ``authorized`` is always true on a 200.
    "auth": lambda body: body.get("authorized") is True,
    "whats_new": _has_list("release_notes"),
}

_ERROR_NAMES: Final = ("errors", "error", "error_type")


def is_error_body(body: dict[str, Any]) -> bool:
    """Whether ``body`` is Rentometer's documented error object, with something in it."""
    errors = body.get("errors")
    if isinstance(errors, list) and errors and all(isinstance(item, str) for item in errors):
        return True
    error_type = body.get("error_type")
    return isinstance(error_type, str) and error_type.strip() != ""


def _mentions_error(body: dict[str, Any]) -> bool:
    """Whether ``body`` carries any error field at all, well-formed or not."""
    return any(body.get(name) for name in _ERROR_NAMES)


def _classify_report_status(response: ApiResponse) -> Classified:
    """The report-status poll: three success statuses, each its own shape."""
    status = response.status
    try:
        body = parse_json_object(response.body) if response.body.strip() else {}
    except UnreadableBody:
        # A 303 is the documented "ready" signal. Its target is never read or
        # followed, so a body this server can't parse doesn't change the signal.
        if status == 303:
            return Classified(Verdict.SUCCESS, status)
        return Classified(Verdict.UNKNOWN, status)
    if _mentions_error(body):
        # "Queued", "ready" and "not requested" are states, not errors. A body
        # that reports an error under one of those statuses contradicts itself.
        return Classified(Verdict.UNKNOWN, status, body)
    if status == 400 and not _has_any("status", "token")(body):
        # Only the documented "not requested" body may be read as that state.
        return Classified(Verdict.UNKNOWN, status, body)
    return Classified(Verdict.SUCCESS, status, body)


def classify(operation: Operation, response: ApiResponse) -> Classified:
    """Read ``response`` as an answer to ``operation``."""
    status = response.status
    if status == 429:
        # A rate limit turns a request away before it runs. One that comes
        # with the operation's own data contradicts that, and proves nothing.
        try:
            limited = parse_json_object(response.body) if response.body.strip() else {}
        except UnreadableBody:
            limited = {}
        if limited and operation.key in _SIGNATURES and _SIGNATURES[operation.key](limited):
            return Classified(Verdict.UNKNOWN, status, limited)
        return Classified(Verdict.RATE_LIMITED, status)

    if status in operation.success:
        if operation.accept == PDF:
            return Classified(Verdict.SUCCESS, status)
        if operation.key == "pro_report_status":
            return _classify_report_status(response)
        try:
            body = parse_json_object(response.body)
        except UnreadableBody:
            return Classified(Verdict.UNKNOWN, status)
        if _mentions_error(body) or not _SIGNATURES[operation.key](body):
            return Classified(Verdict.UNKNOWN, status, body)
        return Classified(Verdict.SUCCESS, status, body)

    if status in operation.refusals:
        try:
            body = parse_json_object(response.body)
        except UnreadableBody:
            return Classified(Verdict.UNKNOWN, status)
        # A refusal must be an error and nothing else. An error body that also
        # carries the operation's own data may have run, and may have charged.
        signature = _SIGNATURES.get(operation.key)
        if is_error_body(body) and not (signature is not None and signature(body)):
            return Classified(Verdict.REFUSED, status, body)
        return Classified(Verdict.UNKNOWN, status, body)

    return Classified(Verdict.UNKNOWN, status)
