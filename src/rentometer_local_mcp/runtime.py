"""The path every remote call takes.

Two paths, and no third:

:meth:`Runtime.read`
    A call that spends nothing. Cooldown check, build, wire check, send once,
    classify, project.

:meth:`Runtime.spend`
    A call that spends credits. The same, wrapped in the spend journal: the
    machine-wide lock is taken, duplicates and the cap are checked, the intent
    is written to disk, and only then is the request sent. Whatever comes back,
    the intent is settled before the lock is dropped: committed, released, held
    as a queued job, or marked unknown. If the task is cancelled while the
    request is in flight, the intent is marked unknown first.

A tool never talks to the HTTP client or the journal directly. It describes
the call (operation, parameters, identity, how to shape the answer) and one of
these two methods does the rest, so there is one place where a credit can be
spent and one place to read to see how.

Early exits are :class:`Reply` exceptions that carry a finished envelope. A
refusal, a failure and an unknown outcome are results with a receipt, not bare
error strings: "nothing was charged" and "a credit may have been charged" are
exactly what a caller needs to hear.
"""

from __future__ import annotations

import copy
import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final

import anyio
import httpx
from mcp_types import CallToolResult

from . import __version__, downloads
from .client import ApiResponse, NotSent, OutcomeUnknown, RentometerClient
from .config import CAP_VARIABLES, ConfigurationError, Settings, read_api_key
from .costs import PRICES, CreditType, cost_of
from .envelopes import (
    ATTRIBUTION,
    Budget,
    Completeness,
    Cost,
    Envelope,
    ErrorBlock,
    NextStep,
    Source,
    provider_text,
    to_result,
    usd_estimate,
)
from .journal import (
    Blocked,
    CapReached,
    Hold,
    Journal,
    JournalError,
    Kind,
    OpenItem,
    PoolView,
    RefusalLimit,
    Transaction,
    UnknownLimit,
    describe,
    fingerprint,
    refusal_limit,
)
from .netpolicy import Operation, PolicyError, Scalar, build_request
from .projection import ERROR_BODY, Spec, Stats, project
from .redaction import redact
from .session import Session, StoredAnswer
from .settlement import Classified, Verdict, classify
from .validation import InputError

log = logging.getLogger("rentometer_local_mcp")

#: Which response field carries the wallet balance, per operation.
#: The field of a paid answer that holds the balance of the pool the call
#: spent from, after the charge. Each entry was observed live on 2026-12-14 to
#: be exactly one below the account's balance before the call.
#:
#: Two operations are left out on purpose. The ``credits_remaining`` of a comps
#: answer is not the Premium balance, and the ``premium_credits_remaining`` of
#: a listing-history answer did not include that call's own charge. Neither is
#: used: after those calls the balance is unknown until Rentometer reports it
#: again.
WALLET_FIELDS: Final[dict[str, str]] = {
    "summary": "credits_remaining",
    "atlas_facts": "credits_remaining",
    "atlas_rankings": "credits_remaining",
    "atlas_screener": "credits_remaining",
    "pro_report_request": "pro_report_credits_remaining",
}

BASIS_FREE: Final = "none: this call uses no credits"
BASIS_NOT_SENT: Final = "none: nothing was sent"
BASIS_MEMORY: Final = "none: answered from this session's memory"
BASIS_QUOTE: Final = "none: a quote only, nothing was sent"
BASIS_REFUSED: Final = (
    "none: Rentometer refused the call, and its pricing page says only successful "
    "calls use a credit"
)
BASIS_RATE_LIMITED: Final = "none: Rentometer turned the call away before running it"
BASIS_DOCUMENTED: Final = "Rentometer's documented price for a successful call"
BASIS_CONFIRMED: Final = (
    "Rentometer's documented price, and the wallet balance fell by the same amount"
)
BASIS_UNKNOWN: Final = (
    "unknown: the request was sent and no usable answer came back, so the credit is "
    "counted as spent"
)
BASIS_PENDING: Final = (
    "pending: Rentometer charges a batch when it completes; the credits are held until then"
)


def utc_now_text(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Reply(Exception):
    """A finished result that ends a tool call early."""

    def __init__(self, envelope: Envelope, *, is_error: bool) -> None:
        super().__init__(envelope.state)
        self.envelope = envelope
        self.is_error = is_error

    def result(self) -> CallToolResult:
        return to_result(self.envelope, is_error=self.is_error)


class Remembered(Exception):
    """The answer turned up in this session's memory while waiting for the lock."""

    def __init__(self, stored: StoredAnswer) -> None:
        super().__init__("remembered")
        self.stored = stored


@dataclass
class Shaped:
    """What a tool makes of a projected response."""

    state: str = "ok"
    summary: str | None = None
    data: dict[str, Any] | None = None
    next_steps: list[NextStep] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


Shaper = Callable[[dict[str, Any]], Shaped]


@dataclass
class Call:
    """One remote call, described by a tool."""

    tool: str
    operation: Operation
    spec: Spec
    shape: Shaper
    query: Mapping[str, Scalar | None] | None = None
    segment: str | None = None
    body: Mapping[str, Any] | None = None
    #: Values the caller supplied, to be scrubbed from any relayed error text.
    caller_values: tuple[str, ...] = ()


class Runtime:
    """Everything a tool needs, and the two paths a call can take."""

    def __init__(
        self,
        settings: Settings,
        *,
        journal: Journal | None,
        transport: httpx.AsyncBaseTransport | None = None,
        env: Mapping[str, str] | None = None,
        now: Callable[[], datetime] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.journal = journal
        self._env = env
        self.now = now or (lambda: datetime.now(UTC))
        self.session = Session(ttl_seconds=settings.cache_ttl_seconds, clock=clock)
        self.client = RentometerClient(
            timeout_seconds=settings.timeout_seconds,
            key_reader=self.api_key,
            transport=transport,
        )
        self._paid_lock: anyio.Lock | None = None
        self._warned: set[tuple[str, str, str]] = set()

    # ------------------------------------------------------------- basics

    def api_key(self) -> str:
        return read_api_key(self._env)

    def fingerprint(self, identity: str) -> str:
        """The journal's name for a call. Needs the key, so it can raise the
        same refusal a send would."""
        try:
            return fingerprint(self.api_key(), identity)
        except ConfigurationError as exc:
            raise self.refusal("no_api_key", str(exc)) from None

    def enabled(self, tool: str) -> bool:
        """Whether ``tool`` is registered under the owner's settings."""
        entry = cost_of(tool)
        if tool == "rentometer_save_pro_report":
            return self.settings.download_dir is not None and downloads.SUPPORTED
        if tool == "rentometer_get_batch":
            # It reads only batches this install submitted, and the journal is
            # the record of those. Without one it could only refuse.
            return self.journal is not None
        if entry.credit_type is None:
            return True
        if self.journal is None or self.settings.cap(entry.credit_type) <= 0:
            return False
        if tool == "rentometer_submit_batch":
            return self.settings.max_batch_size > 0
        return True

    # ----------------------------------------------------------- receipts

    def budget(self, pool: CreditType, view: PoolView | None = None) -> Budget | None:
        """Today's standing for ``pool``; ``None`` when it can't be read."""
        if view is None:
            if self.journal is None:
                return None
            try:
                view = self.journal.peek(pool)
            except JournalError:
                return None
        return Budget(**describe(view))

    def cost(
        self,
        pool: CreditType | None,
        *,
        quoted: int,
        charged: int | None,
        basis: str,
        view: PoolView | None = None,
    ) -> Cost:
        if pool is None:
            return Cost(quoted_credits=0, charged_this_call=0, basis=basis)
        wallet = self.session.balance(pool)
        return Cost(
            pool=pool.value,
            quoted_credits=quoted,
            charged_this_call=charged,
            basis=basis,
            estimated_usd=usd_estimate(pool, quoted, self.settings.usd_per_credit),
            today=self.budget(pool, view),
            wallet_remaining=None if wallet is None else wallet[0],
            wallet_as_of=None if wallet is None else wallet[1],
        )

    def source(self, operation: Operation | None, response: ApiResponse | None = None) -> Source:
        usage = None if response is None else response.rate_limit_usage
        tier = None if response is None else response.rate_limit_tier
        return Source(
            route=None if operation is None else operation.route,
            fetched_at=None if response is None else utc_now_text(self.now()),
            # A header is passed on only in the shape Rentometer documents, so
            # nothing else it might carry (a key prefix, say) comes along.
            rate_limit_usage=usage if usage and _USAGE_HEADER.fullmatch(usage) else None,
            rate_limit_tier=tier if tier and _TIER_HEADER.fullmatch(tier) else None,
        )

    # ------------------------------------------------------------ refusals

    def refusal(
        self,
        code: str,
        message: str,
        *,
        pool: CreditType | None = None,
        quoted: int = 0,
        charged: int | None = 0,
        basis: str = BASIS_NOT_SENT,
        state: str = "refused",
        field_name: str | None = None,
        retry_after: int | None = None,
        says: list[str] | None = None,
        view: PoolView | None = None,
        operation: Operation | None = None,
        response: ApiResponse | None = None,
        next_steps: list[NextStep] | None = None,
        data: dict[str, Any] | None = None,
    ) -> Reply:
        """A finished result for a call that did not succeed."""
        envelope = Envelope(
            state=state,
            summary=message,
            cost=self.cost(pool, quoted=quoted, charged=charged, basis=basis, view=view),
            data=data,
            next_steps=next_steps or None,
            error=ErrorBlock(
                code=code,
                message=message,
                field=field_name,
                retry_after_seconds=retry_after,
                rentometer_says=says or None,
            ),
            source=self.source(operation, response),
        )
        return Reply(envelope, is_error=True)

    def invalid(self, error: InputError) -> Reply:
        return self.refusal(
            "invalid_argument",
            f"{error.text} Nothing was sent.",
            field_name=error.field,
        )

    def _cooldown(self, pool: CreditType | None, quoted: int) -> None:
        left = self.session.cooldown_left()
        if left > 0:
            raise self.refusal(
                "rate_limited",
                f"Rentometer asked for a pause. No request was sent. Try again in {left} seconds.",
                pool=pool,
                quoted=quoted,
                retry_after=left,
            )

    def _from_refusal(
        self,
        call: Call,
        classified: Classified,
        response: ApiResponse,
        *,
        pool: CreditType | None,
        quoted: int,
        view: PoolView | None,
    ) -> Reply:
        """Rentometer answered with a documented refusal."""
        body = project(classified.body, ERROR_BODY, Stats())
        says = provider_text(body.get("errors") or [], call.caller_values, guard=self._guard())
        error_type = body.get("error_type")
        code, message = _REFUSALS.get(
            classified.status, ("refused", "Rentometer refused the call.")
        )
        if isinstance(error_type, str) and error_type == "HISTORICAL_SEARCH_NOT_AVAILABLE":
            code = "historical_search_not_available"
            message = "Historical searches (end_date) aren't enabled for this Rentometer account."
        data: dict[str, Any] | None = None
        candidates = body.get("candidates")
        if candidates:
            data = {"candidates": candidates}
            code = "ambiguous_geoid"
            message = (
                "That geoid matches more than one kind of area. Call again with area_type, "
                "or with one of the candidate slugs."
            )
        return self.refusal(
            code,
            f"{message} Nothing was charged.",
            pool=pool,
            quoted=quoted,
            basis=BASIS_REFUSED if pool is not None else BASIS_FREE,
            says=says,
            view=view,
            operation=call.operation,
            response=response,
            data=data,
        )

    # --------------------------------------------------------------- send

    def _build(self, call: Call) -> httpx.Request:
        """The request for ``call``. Raises :class:`Reply` when it can't be built.

        Building comes before the journal is touched: a request that can't be
        built was never sent, and must not leave an intent behind.
        """
        try:
            return build_request(
                call.operation,
                query=call.query,
                segment=call.segment,
                body=call.body,
                tool_tag=self.settings.tool_tag,
            )
        except PolicyError as exc:
            raise self._not_sent(exc, None, 0) from None
        except (ValueError, TypeError, OverflowError):
            raise self.refusal(
                "invalid_argument",
                "An argument holds a value that can't be sent, such as a number that isn't "
                "finite. Nothing was sent.",
            ) from None

    async def _send(self, call: Call, request: httpx.Request | None = None) -> ApiResponse:
        if request is None:
            request = self._build(call)
        started = time.monotonic()
        try:
            response = await self.client.send(request, call.operation)
        finally:
            log.info(
                "tool=%s route=%s seconds=%.2f version=%s",
                call.tool,
                call.operation.route,
                time.monotonic() - started,
                __version__,
            )
        return response

    def _not_sent(self, error: Exception, pool: CreditType | None, quoted: int) -> Reply:
        if isinstance(error, ConfigurationError):
            return self.refusal(
                "no_api_key", f"{error} Nothing was sent.", pool=pool, quoted=quoted
            )
        if isinstance(error, PolicyError):
            return self.refusal("refused_by_policy", redact(str(error)), pool=pool, quoted=quoted)
        return self.refusal(
            "not_connected",
            "Could not connect to www.rentometer.com. Nothing was sent, so nothing was charged.",
            pool=pool,
            quoted=quoted,
            state="error",
        )

    # --------------------------------------------------------------- read

    async def read(self, call: Call) -> tuple[Shaped, Classified, ApiResponse, Stats]:
        """A call that spends nothing. Raises :class:`Reply` on anything but success."""
        self._cooldown(None, 0)
        try:
            response = await self._send(call)
        except (ConfigurationError, PolicyError, NotSent) as exc:
            raise self._not_sent(exc, None, 0) from None
        except OutcomeUnknown:
            raise self.refusal(
                "no_answer",
                "The request was sent and no usable answer came back. This call uses no "
                "credits, so nothing was charged.",
                basis=BASIS_FREE,
                state="error",
                operation=call.operation,
            ) from None

        classified = classify(call.operation, response)
        if classified.verdict is Verdict.RATE_LIMITED:
            wait = self.session.start_cooldown(response.retry_after_seconds)
            raise self.refusal(
                "rate_limited",
                f"Rentometer rate-limited the call. Try again in {wait} seconds.",
                basis=BASIS_FREE,
                retry_after=wait,
                operation=call.operation,
                response=response,
            )
        if classified.verdict is Verdict.REFUSED:
            raise self._from_refusal(call, classified, response, pool=None, quoted=0, view=None)
        if classified.verdict is Verdict.UNKNOWN:
            what = (
                f"with a redirect (HTTP {classified.status}), which this server never follows"
                if 300 <= classified.status < 400
                else f"HTTP {classified.status} in a form this server doesn't recognise"
            )
            raise self.refusal(
                "unexpected_answer",
                f"Rentometer answered {what}. This call uses no credits, so nothing was charged.",
                basis=BASIS_FREE,
                state="error",
                operation=call.operation,
                response=response,
            )
        stats = self.stats()
        shaped = call.shape(project(classified.body, call.spec, stats))
        return shaped, classified, response, stats

    def stats(self) -> Stats:
        """A fresh projection record that carries the credential guard."""
        return Stats(guard=self._guard())

    def _guard(self) -> Callable[[str], str]:
        """Removes the key's first six characters where they stand alone as a word.

        Rentometer reports that prefix in one field, which is on no allowlist.
        This catches it echoed under another name, without rewriting ordinary
        words that merely contain the same letters.
        """
        try:
            prefix = self.api_key()[:6]
        except ConfigurationError:
            return redact
        if len(prefix) < 6:
            return redact

        alone = re.compile(rf"(?<![A-Za-z0-9]){re.escape(prefix)}(?![A-Za-z0-9])")

        def guard(text: str) -> str:
            return alone.sub("[redacted]", redact(text))

        return guard

    def finish(
        self,
        shaped: Shaped,
        *,
        cost: Cost,
        source: Source,
        stats: Stats | None = None,
        attributed: bool = True,
    ) -> CallToolResult:
        """Wrap a shaped answer in the envelope."""
        completeness = None
        if stats is not None and (stats.omitted_fields or stats.truncated_text or shaped.notes):
            completeness = Completeness(
                omitted_fields=stats.omitted_fields,
                truncated_text=stats.truncated_text,
                notes=shaped.notes,
            )
        elif shaped.notes:
            completeness = Completeness(notes=shaped.notes)
        envelope = Envelope(
            state=shaped.state,
            attribution=ATTRIBUTION if attributed and shaped.data is not None else None,
            summary=shaped.summary,
            cost=cost,
            data=shaped.data,
            completeness=completeness,
            next_steps=shaped.next_steps or None,
            source=source,
        )
        return to_result(envelope)

    # -------------------------------------------------------------- spend

    def quote(
        self,
        pool: CreditType,
        credits: int,
        fp: str,
        kind: Kind,
        *,
        refresh: bool,
        also: Sequence[str] = (),
    ) -> Reply:
        """What this exact call would cost now. Sends nothing, writes nothing."""
        label = PRICES[pool].label
        view: PoolView | None = None
        problem: str | None = None
        pause = self.session.cooldown_left()
        if self.journal is None:
            problem = "paid calls are not available on this machine"
        else:
            try:
                view = self.journal.peek(pool)
                blocked = next(
                    (
                        found
                        for name in (fp, *also)
                        if (found := self.journal.peek_blocked(name, kind, allow_recent=refresh))
                    ),
                    None,
                )
                paused = self.journal.peek_unknown_pause(pool)
                if pause > 0:
                    problem = f"Rentometer asked for a pause, with {pause} seconds left"
                elif blocked is not None:
                    problem = _blocked_words(blocked, label)
                elif paused is not None:
                    problem = (
                        f"{paused.count} {label} calls have unknown outcomes, so {label} calls "
                        f"are paused until {paused.until}"
                    )
                elif self.journal.peek_refused(pool) >= refusal_limit(view.cap):
                    problem = f"{label} calls are paused for today after too many refusals"
                elif view.used + credits > view.cap:
                    problem = f"it would pass today's {label} cap of {view.cap}"
            except JournalError as exc:
                problem = str(exc)
        if problem is None:
            summary = (
                f"A fresh call would spend {credits} {label} "
                f"credit{'s' if credits != 1 else ''}. Nothing was sent."
            )
        else:
            summary = f"This call would be refused: {problem}. Nothing was sent."
        envelope = Envelope(
            state="quote",
            summary=summary,
            cost=self.cost(pool, quoted=credits, charged=0, basis=BASIS_QUOTE, view=view),
            source=self.source(None),
        )
        return Reply(envelope, is_error=False)

    async def _lock(self) -> anyio.Lock:
        if self._paid_lock is None:
            self._paid_lock = anyio.Lock()
        return self._paid_lock

    def _reserve(
        self,
        txn: Transaction,
        pool: CreditType,
        credits: int,
        fp: str,
        kind: Kind,
        *,
        refresh: bool,
        also: Sequence[str] = (),
        tool: str = "",
    ) -> OpenItem:
        label = PRICES[pool].label
        try:
            return txn.reserve(pool, credits, fp, kind, allow_recent=refresh, also=also, tool=tool)
        except CapReached as exc:
            self._warn_once("cap", pool, "tool=%s pool=%s refused: daily cap reached", tool)
            holds = txn.holds(pool)
            raise self.refusal(
                "daily_cap_reached",
                f"This call needs {exc.requested} {label} credit"
                f"{'s' if exc.requested != 1 else ''} and today's cap of {exc.cap} has "
                f"{max(0, exc.cap - exc.used)} left. Nothing was sent.{_holds_words(holds)} "
                f"The owner sets the cap with {CAP_VARIABLES[pool]}.",
                pool=pool,
                quoted=credits,
                view=txn.view(pool),
                data={"holds": [hold_block(hold) for hold in holds]} if holds else None,
            ) from None
        except UnknownLimit as exc:
            self._warn_once("unknowns", pool, "tool=%s pool=%s refused: unknown outcomes", tool)
            raise self.refusal(
                "paused_after_unknown_outcomes",
                f"{exc.count} {label} calls have unknown outcomes, so {label} calls are paused "
                f"until {exc.until}. Nothing was sent. Something is wrong with the connection "
                "or with Rentometer: check the account on rentometer.com before going on.",
                pool=pool,
                quoted=credits,
                view=txn.view(pool),
                data={"holds": [hold_block(hold) for hold in txn.holds(pool)]},
            ) from None
        except RefusalLimit as exc:
            raise self.refusal(
                "too_many_refusals",
                f"Rentometer refused {exc.limit} {label} calls today, so {label} calls are "
                "paused until tomorrow. Nothing was sent. Check the inputs, and the account "
                "if a refused call may have been charged.",
                pool=pool,
                quoted=credits,
                view=txn.view(pool),
            ) from None
        except Blocked as exc:
            raise self.refusal(
                f"blocked_{exc.reason}",
                f"Nothing was sent: {_blocked_words(exc, label)}.",
                pool=pool,
                quoted=credits,
                view=txn.view(pool),
                data={"batch_id": exc.ref} if exc.ref and exc.item_kind == "batch" else None,
            ) from None

    async def spend(
        self,
        call: Call,
        *,
        pool: CreditType,
        credits: int,
        fp: str,
        kind: Kind,
        refresh: bool = False,
        settle: Callable[[Transaction, OpenItem, Classified], str | None] | None = None,
        also: Sequence[str] = (),
        recall: Callable[[], StoredAnswer | None] | None = None,
    ) -> tuple[Classified, ApiResponse, PoolView, str | None]:
        """Send one paid call inside the journal. See the module docstring.

        ``settle`` decides what a success means for the journal; the default
        commits the credits. It returns a note for the caller when the outcome
        needs one, and may leave the item unknown.

        ``also`` holds the journal's other names for this call. ``recall`` looks
        in this session's memory once more after the lock is held: two copies
        of one lookup can start together, and the second must get the first
        one's answer, not a refusal. It raises :class:`Remembered`.

        Returns the classified success, the response, the pool's standing after
        settlement, and the note. Anything but a success is a :class:`Reply`.
        """
        self._cooldown(pool, credits)
        if self.journal is None:
            raise self.refusal(
                "paid_calls_unavailable",
                "Paid calls are not available: no daily cap is set, or this platform lacks "
                "the file locking the spend journal needs. Nothing was sent.",
                pool=pool,
                quoted=credits,
            )
        lock = await self._lock()
        async with lock:
            stored = None if recall is None else recall()
            if stored is not None:
                raise Remembered(stored)
            try:
                async with self.journal.locked() as txn:
                    return await self._spend_locked(
                        txn,
                        call,
                        pool=pool,
                        credits=credits,
                        fp=fp,
                        kind=kind,
                        refresh=refresh,
                        settle=settle,
                        also=also,
                    )
            except JournalError as exc:
                raise self.refusal(
                    "journal_unavailable", f"{exc} Nothing was sent.", pool=pool, quoted=credits
                ) from None

    async def _spend_locked(
        self,
        txn: Transaction,
        call: Call,
        *,
        pool: CreditType,
        credits: int,
        fp: str,
        kind: Kind,
        refresh: bool,
        settle: Callable[[Transaction, OpenItem, Classified], str | None] | None,
        also: Sequence[str] = (),
    ) -> tuple[Classified, ApiResponse, PoolView, str | None]:
        request = self._build(call)
        item = self._reserve(
            txn, pool, credits, fp, kind, refresh=refresh, also=also, tool=call.tool
        )
        # From here the intent is on disk. Every exit below settles it, and a
        # journal that can't be written leaves it pending, which the next
        # holder of the lock reads as unknown.
        try:
            response = await self._send(call, request)
        except (ConfigurationError, PolicyError, NotSent) as exc:
            self._release(txn, item, refused=False)
            raise self._not_sent(exc, pool, credits) from None
        except OutcomeUnknown:
            self._mark_unknown(txn, item, pool)
            raise self._unknown(call, pool, credits, txn.view(pool), None) from None
        except BaseException:
            # Cancelled, or failed in a way nothing above names, with the
            # request possibly on the wire.
            self._mark_unknown(txn, item, pool)
            raise

        classified = classify(call.operation, response)
        if classified.verdict is Verdict.RATE_LIMITED:
            self._release(txn, item, refused=False, status=classified.status)
            wait = self.session.start_cooldown(response.retry_after_seconds)
            raise self.refusal(
                "rate_limited",
                f"Rentometer rate-limited the call before running it. Nothing was charged. "
                f"Try again in {wait} seconds.",
                pool=pool,
                quoted=credits,
                basis=BASIS_RATE_LIMITED,
                retry_after=wait,
                view=txn.view(pool),
                operation=call.operation,
                response=response,
            )
        if classified.verdict is Verdict.REFUSED:
            self._release(txn, item, refused=True, status=classified.status)
            raise self._from_refusal(
                call, classified, response, pool=pool, quoted=credits, view=txn.view(pool)
            )
        if classified.verdict is Verdict.UNKNOWN:
            self._mark_unknown(txn, item, pool, status=classified.status)
            raise self._unknown(call, pool, credits, txn.view(pool), response)

        note: str | None = None
        try:
            if settle is None:
                txn.commit(
                    item,
                    status=classified.status,
                    wallet=_reported_balance(call.operation, classified.body),
                )
            else:
                note = settle(txn, item, classified)
        except JournalError:
            # The answer is in hand and was paid for. Return it; the intent
            # stays on disk as pending and will be read as unknown.
            note = (
                "The spend journal could not record this call's outcome. The credit is "
                "counted as unknown until the journal can be written."
            )
        return classified, response, txn.view(pool), note

    def _release(
        self, txn: Transaction, item: OpenItem, *, refused: bool, status: int | None = None
    ) -> None:
        """Hand a reservation back. If the journal can't be written the intent
        stays on disk as pending and is later read as unknown: the safe side,
        and the reason a write failure here must not be reported as "nothing
        was sent"."""
        try:
            txn.release(item, refused=refused, status=status)
        except JournalError:
            log.warning("journal write failed while releasing a reservation")

    def _mark_unknown(
        self, txn: Transaction, item: OpenItem, pool: CreditType, *, status: int | None = None
    ) -> None:
        self.session.taint_balance(pool)
        try:
            # The journal logs every unknown outcome itself, whichever path
            # leads to it.
            txn.mark_unknown(item, status=status)
        except JournalError:
            log.warning("journal write failed while marking an outcome unknown")

    def _warn_once(self, what: str, pool: CreditType, message: str, tool: str) -> None:
        """Log a tripped limit once per pool per UTC day, not once per refused call."""
        key = (what, pool.value, self.now().astimezone(UTC).date().isoformat())
        if key not in self._warned:
            self._warned.add(key)
            log.warning(message, tool, pool.value)

    def _unknown(
        self,
        call: Call,
        pool: CreditType,
        credits: int,
        view: PoolView,
        response: ApiResponse | None,
    ) -> Reply:
        label = PRICES[pool].label
        detail = (
            "no answer came back"
            if response is None
            else f"Rentometer answered HTTP {response.status} in a form this server "
            "doesn't recognise"
        )
        return self.refusal(
            "outcome_unknown",
            f"The request was sent and {detail}. {credits} {label} credit"
            f"{'s are' if credits != 1 else ' is'} counted as spent, and the same call is "
            "blocked for 24 hours. Don't retry it another way without checking the account "
            "on rentometer.com.",
            pool=pool,
            quoted=credits,
            charged=None,
            basis=BASIS_UNKNOWN,
            state="unknown",
            view=view,
            operation=call.operation,
            response=response,
        )

    def note_wallet(
        self, operation: Operation, pool: CreditType, body: Mapping[str, Any], credits: int
    ) -> tuple[str, str | None]:
        """Record the balance a paid response reported.

        Returns the charge's basis, and a note when the balance fell by more
        than this call costs: the one sign this server can see that a call
        cost more than documented, or that something else is spending.
        """
        before = self.session.clean_balance(pool)
        after = _reported_balance(operation, body)
        if after is not None:
            self.session.note_balance(pool, after, utc_now_text(self.now()))
            if before is not None and before - after == credits:
                return BASIS_CONFIRMED, None
            if before is not None and before - after > credits:
                label = PRICES[pool].label
                return BASIS_DOCUMENTED, (
                    f"Rentometer's {label} balance fell by {before - after} since this server "
                    f"last read it, and this call costs {credits}. Something else spent from "
                    "the same wallet, or the call cost more than documented."
                )
        else:
            self.session.taint_balance(pool)
        return BASIS_DOCUMENTED, None

    async def lookup(
        self,
        call: Call,
        *,
        pool: CreditType,
        identity_text: str,
        refresh: bool,
        quote_only: bool,
        aliases: Sequence[str] = (),
    ) -> CallToolResult:
        """A one-credit paid lookup: memory, quote, spend, shape, remember.

        ``identity_text`` names the call as the caller made it, so the name is
        the same in every process and after a restart. ``aliases`` are other
        identities this session knows to be the same call.
        """
        fp = self.fingerprint(identity_text)
        also = tuple(
            dict.fromkeys(self.fingerprint(alias) for alias in aliases if alias != identity_text)
        )

        def recall() -> StoredAnswer | None:
            if refresh:
                return None
            return next(
                (found for name in (fp, *also) if (found := self.session.recall(name))), None
            )

        stored = recall()
        if stored is not None:
            return self._from_memory(stored, call, pool, quote_only=quote_only)
        if quote_only:
            raise self.quote(pool, 1, fp, "lookup", refresh=refresh, also=also)

        try:
            classified, response, view, note = await self.spend(
                call,
                pool=pool,
                credits=1,
                fp=fp,
                kind="lookup",
                refresh=refresh,
                also=also,
                recall=recall,
            )
        except Remembered as remembered:
            return self._from_memory(remembered.stored, call, pool, quote_only=False)
        basis, wallet_note = self.note_wallet(call.operation, pool, classified.body, 1)
        stats = self.stats()
        data = project(classified.body, call.spec, stats)
        source = self.source(call.operation, response)
        # What is remembered is the projected data, before the tool shaped it.
        # A repeat that asks for a different view of the same answer (more
        # detail, say) is then served from memory and not bought again.
        answer = StoredAnswer(
            payload={"data": data, "stats": stats, "source": source},
            fetched_at=source.fetched_at or utc_now_text(self.now()),
        )
        for name in (fp, *also):
            self.session.remember(name, answer)
        shaped = call.shape(copy.deepcopy(data))
        shaped.notes.extend(text for text in (note, wallet_note) if text)
        return self.finish(
            shaped,
            cost=self.cost(pool, quoted=1, charged=1, basis=basis, view=view),
            source=source,
            stats=stats,
        )

    def _from_memory(
        self, stored: StoredAnswer, call: Call, pool: CreditType, *, quote_only: bool
    ) -> CallToolResult:
        """Answer from this session's memory, with a receipt rebuilt for now."""
        cost = self.cost(pool, quoted=1, charged=0, basis=BASIS_MEMORY)
        if quote_only:
            envelope = Envelope(
                state="quote",
                summary=(
                    "This exact call is in this session's memory, so it would spend nothing. "
                    "Nothing was sent."
                ),
                cost=cost,
                source=self.source(None),
            )
            return to_result(envelope)
        shaped = call.shape(copy.deepcopy(stored.payload["data"]))
        source: Source = stored.payload["source"].model_copy(update={"from_session_memory": True})
        return self.finish(shaped, cost=cost, source=source, stats=stored.payload["stats"])


#: ``minute=4/60;hour=87/1000;day=412/10000``, in any order, and nothing else.
_USAGE_HEADER: Final = re.compile(
    r"(?:minute|hour|day)=\d{1,12}/\d{1,12}(?:; ?(?:minute|hour|day)=\d{1,12}/\d{1,12}){0,2}"
)
_TIER_HEADER: Final = re.compile(r"[a-z][a-z_]{0,23}")

_REFUSALS: Final[dict[int, tuple[str, str]]] = {
    400: ("bad_request", "Rentometer rejected the request."),
    401: (
        "not_authorized",
        "Rentometer rejected the API key, or the account has no active Pro plan with API access.",
    ),
    402: ("insufficient_credits", "The Rentometer wallet doesn't have enough credits for this."),
    403: ("not_available", "This feature isn't available to the Rentometer account."),
    404: ("not_found", "Rentometer couldn't find what was asked for."),
    422: (
        "unprocessable",
        "Rentometer couldn't process the request: an input it rejects, or too few comps.",
    ),
}


def _reported_balance(operation: Operation, body: Mapping[str, Any]) -> int | None:
    """The balance a paid answer reported for the pool it spent from, if it did."""
    name = WALLET_FIELDS.get(operation.key)
    value = body.get(name) if name else None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def hold_block(hold: Hold) -> dict[str, Any]:
    """A hold as a result block."""
    block: dict[str, Any] = {
        "credits": hold.credits,
        "state": hold.state,
        "since": hold.since,
        "kind": hold.kind,
    }
    if hold.sent != hold.since:
        # The request left earlier than the state began: a call found
        # unsettled after a crash. This is the time to look for at Rentometer.
        block["sent"] = hold.sent
    if hold.until is not None:
        block["stops_counting_at"] = hold.until
    if hold.tool:
        block["tool"] = hold.tool
    if hold.ref is not None:
        block["batch_id"] = hold.ref
    return block


def _holds_words(holds: Sequence[Hold]) -> str:
    """What is using the cap without having been charged, as sentences.

    A cap that reads "0 left" with nothing spent is otherwise a riddle, and
    the way out differs: a batch settles when it is polled to its end, an
    unknown outcome stops counting after 24 hours.
    """
    if not holds:
        return ""
    parts: list[str] = []
    for hold in holds[:3]:
        amount = f"{hold.credits} credit{'s' if hold.credits != 1 else ''}"
        if hold.state == "queued":
            parts.append(
                f"{amount} held by batch {hold.ref} since {hold.since} (poll it with "
                "rentometer_get_batch until it finishes, and they settle)"
            )
        elif hold.state == "unknown":
            parts.append(
                f"{amount} for a call sent at {hold.sent} whose outcome is unknown (counted "
                f"until {hold.until})"
            )
        else:
            parts.append(f"{amount} reserved by a call sent at {hold.sent} that hasn't settled")
    if len(holds) > 3:
        parts.append(f"{len(holds) - 3} more, listed by rentometer_get_costs")
    return " Counted against the cap without a charge so far: " + "; ".join(parts) + "."


def _blocked_words(blocked: Blocked, label: str) -> str:
    when = blocked.at
    if blocked.reason == "unknown":
        return (
            f"the same call was sent at {when} and its outcome is unknown, so its credit is "
            "counted as spent and the call is blocked for 24 hours from then. Check the "
            "account on rentometer.com before trying another way"
        )
    if blocked.reason == "queued":
        return (
            f"this batch was submitted at {when} and is still running. Poll it with "
            "rentometer_get_batch"
        )
    if blocked.item_kind == "batch":
        return (
            f"this batch was already submitted at {when}. Read it with rentometer_get_batch; "
            "the same rows can be submitted again after 24 hours"
        )
    if blocked.item_kind == "report":
        return (
            f"a report for this search token was already requested at {when}. Check it with "
            "rentometer_get_pro_report_status"
        )
    return (
        f"this exact lookup was bought at {when} on this machine and its result is no longer "
        f"in memory. Buying it again costs 1 {label} credit: tell the user, then call with "
        "refresh=true"
    )
