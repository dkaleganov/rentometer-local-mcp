"""The spend journal: what has been spent today, and what is still unsettled.

This is the one thing the server writes to disk on its own account, and only
once its owner has allowed spending at all. It exists because the alternative
does not hold: a cap kept in memory is forgotten at every restart, and two AI
clients on one machine would each have their own.

**What it holds.** Per credit type, the credits spent today. A list of open
items: calls that were sent and are not settled yet. A list of recent jobs: the
batches and report requests made lately, so the same one is not bought twice.
Each item is identified by a keyed hash of the call. The journal never holds an
address, a search token, a result or the API key, and the hash can't be turned
back into any of them without the key.

**The ledger.** The journal is state: today's counts, and what is open now. It
forgets on purpose. So next to it, in ``ledger.jsonl``, every paid call that
was sent leaves one line when it settles: when, which tool, which credit type,
how many credits and what became of it. A day later that file can still say
what was bought, and that a call's outcome was never learned. It holds what
the journal holds about a call, plus two things from the answer: its HTTP
status, and the wallet balance when Rentometer reported one. Nothing else. It
is written after the journal, under the same lock; the journal stays the
authority, and a ledger that can't be written costs a warning in the log,
never a paid call.

**How a paid call uses it.** Under an exclusive file lock held for the whole
call: load, check the cap and the duplicate rules, write the intent to disk,
send, write the settlement. The intent is on disk before the request leaves,
so a crash at any point leaves evidence. A later process that finds an intent
still pending knows no call is in flight (it holds the lock), so it marks the
intent unknown.

**The states of an open item.**

* ``pending``: written, request not yet settled. Counts against the cap.
* ``queued``: a batch Rentometer accepted. Its credits are held until a poll
  sees it finished. Then they are replaced by what Rentometer says it charged,
  or by the whole hold when it doesn't say.
* ``unknown``: a request went out and no usable answer came back. Counts
  against the cap and blocks the same call until evidence settles it or it
  lapses.

**What settles an unknown.** Never an argument from the caller, and never a
wallet balance: other devices spend from the same wallet, and a charge for a
slow call can post after the balance was read. One kind of evidence exists: a
report's status showing the report was made. Everything else waits out
:data:`UNKNOWN_LAPSE`, counted against the cap the whole time. The lapse says
nothing about whether the credit was charged. It ends a block whose purpose is
to stop a blind retry, on a budget that is daily anyway.

**The cap is per UTC calendar day.** UTC, so that every process reads the same
date whatever time zone it was started with. The spent counters reset when the
date moves forward, never when it moves back. Open items do not reset: an
unsettled call still counts tomorrow.

**Refusals are counted too.** Rentometer's pricing page says only successful
calls use a credit, so a refused call is released. In case that is ever wrong,
and to stop a loop of failing calls, each pool allows a bounded number of
refusals a day (:func:`refusal_limit`); after that its paid tools stop until
tomorrow.

**Unknown outcomes pause a pool.** One unknown outcome is bad luck. Several at
once mean something is wrong: the connection, Rentometer, or an answer this
server no longer understands. Without a stop, a loop would turn the whole
daily cap into unknowns. So while :data:`UNKNOWN_PAUSE` calls of one credit
type are unsettled, that type's paid tools refuse before sending.

POSIX only. The lock is ``flock``; without it two processes could both pass
the cap check, so on a platform without ``fcntl`` the journal is unavailable
and the paid tools are not registered.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import logging
import os
import stat
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal

import anyio

from .costs import CreditType

try:  # pragma: no cover - exercised only where fcntl is missing
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]

#: Whether this platform can run the journal, and so the paid tools.
SUPPORTED: Final = fcntl is not None

log = logging.getLogger("rentometer_local_mcp")

JOURNAL_FILE: Final = "journal.json"
LOCK_FILE: Final = "journal.lock"
#: One line per settled paid call. See the module docstring.
LEDGER_FILE: Final = "ledger.jsonl"
#: The ledger before the last time it filled up. One older file is kept.
LEDGER_OLD_FILE: Final = "ledger.1.jsonl"
VERSION: Final = 1

Kind = Literal["lookup", "batch", "report"]

_KINDS: Final = ("lookup", "batch", "report")
State = Literal["pending", "queued", "unknown"]

#: An unknown outcome blocks its call, and counts against the cap, this long.
UNKNOWN_LAPSE: Final = timedelta(hours=24)
#: A queued batch holds its credits until a terminal status settles it, or
#: until its record can no longer be read at all.
QUEUED_LAPSE: Final = timedelta(days=30)
#: The same batch can't be submitted again inside this window. A lookup's
#: window is the owner's memory setting and is passed to :class:`Journal`.
BATCH_REPEAT_WINDOW: Final = timedelta(hours=24)
#: The same report can't be requested again inside this window, and a batch
#: stays readable for this long.
JOB_RETENTION: Final = timedelta(days=30)

#: How long a bought lookup is remembered on disk, whatever window a process
#: applies when it checks. One process must not erase what another relies on.
LOOKUP_RETENTION: Final = timedelta(days=7)
#: The most bought-lookup records kept. Oldest go first.
MAX_LOOKUP_RECORDS: Final = 5_000
#: The most batch and report records kept. Oldest go first, except a batch
#: that still holds credits: its record is what lets it be polled.
MAX_JOB_RECORDS: Final = 5_000
#: While this many calls of one credit type have unknown outcomes, that type's
#: paid tools refuse before sending.
UNKNOWN_PAUSE: Final = 3
#: The ledger is moved aside at this size, so two files hold about 10,000 calls.
MAX_LEDGER_BYTES: Final = 1024 * 1024

_LOCK_POLL_SECONDS: Final = 0.05
_MAX_JOURNAL_BYTES: Final = 4 * 1024 * 1024
_FP_LENGTH: Final = 32
_HASH_CONTEXT: Final = b"rentometer-local-mcp journal v1\x00"


class JournalError(Exception):
    """The journal can't be read, written or locked. Paid calls stop until it is fixed.

    The message is fixed text: it names what failed, never a path or a value.
    """


class CapReached(Exception):
    """The reservation would pass the owner's daily cap. Nothing was sent."""

    def __init__(self, pool: CreditType, cap: int, used: int, requested: int) -> None:
        super().__init__(pool.value)
        self.pool = pool
        self.cap = cap
        self.used = used
        self.requested = requested


class RefusalLimit(Exception):
    """Too many calls against this pool were refused today. Nothing was sent."""

    def __init__(self, pool: CreditType, limit: int) -> None:
        super().__init__(pool.value)
        self.pool = pool
        self.limit = limit


def refusal_limit(cap: int) -> int:
    """Refused calls a pool tolerates in a day before its paid tools stop."""
    return max(5, 2 * cap)


class UnknownLimit(Exception):
    """Too many calls against this pool have unknown outcomes. Nothing was sent."""

    def __init__(self, pool: CreditType, count: int, until: str) -> None:
        super().__init__(pool.value)
        self.pool = pool
        self.count = count
        #: When enough of them stop counting for the pool to open again, in UTC.
        self.until = until


class Blocked(Exception):
    """The same call is unsettled or was made recently. Nothing was sent."""

    def __init__(
        self,
        reason: Literal["unknown", "queued", "recent"],
        item_kind: str,
        at: str,
        ref: str | None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.item_kind = item_kind
        self.at = at
        self.ref = ref


@dataclass
class OpenItem:
    """A call that was sent and is not settled."""

    id: int
    fp: str
    pool: str
    credits: int
    kind: str
    state: str
    at: str
    ref: str | None = None
    #: Other names for the same call: the same comps asked for by token and
    #: by address. A repeat under any of them is the same call.
    also: list[str] = field(default_factory=list)
    #: The tool that made the call, for the ledger and for naming a hold.
    tool: str = ""
    #: When the intent was written, just before the request left. ``at`` moves
    #: when the item changes state; this never does, so a call can still be
    #: matched against Rentometer's own records.
    sent: str = ""

    def is_call(self, fp: str) -> bool:
        return fp == self.fp or fp in self.also


@dataclass
class RecentJob:
    """A batch or report request made lately."""

    fp: str
    kind: str
    at: str
    ref: str | None = None
    credits: int = 0
    #: What Rentometer said it charged, once known.
    charged: int | None = None


@dataclass
class _State:
    day: str
    spent: dict[str, int]
    refused: dict[str, int]
    next_id: int = 1
    open: list[OpenItem] = field(default_factory=list)
    recent: list[RecentJob] = field(default_factory=list)


@dataclass(frozen=True)
class PoolView:
    """One credit type's standing today."""

    cap: int
    spent: int
    held: int
    unknown: int

    @property
    def used(self) -> int:
        return self.spent + self.held + self.unknown

    @property
    def left(self) -> int:
        return max(0, self.cap - self.used)


def fingerprint(api_key: str, call_identity: str) -> str:
    """A keyed hash of one call, for the journal.

    Keyed with a digest of the API key, so the journal alone can't be searched
    for a guessed address, and a different key never matches an old entry.
    """
    key = hashlib.sha256(_HASH_CONTEXT + api_key.encode("utf-8")).digest()
    digest = hmac.new(key, call_identity.encode("utf-8"), hashlib.sha256).hexdigest()
    return digest[:_FP_LENGTH]


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _zeros() -> dict[str, int]:
    return dict.fromkeys((pool.value for pool in CreditType), 0)


def _fresh(day: str) -> _State:
    return _State(day=day, spent=_zeros(), refused=_zeros())


def _counters(value: Any) -> dict[str, int]:
    if not isinstance(value, dict) or set(value) != {pool.value for pool in CreditType}:
        raise ValueError("counters")
    if any(not isinstance(v, int) or isinstance(v, bool) or v < 0 for v in value.values()):
        raise ValueError("counters")
    return dict(value)


def _decode(raw: bytes) -> _State:
    """Read a journal file strictly. Anything unexpected is an error, not a default."""
    try:
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise ValueError("version")
        spent = _counters(data["spent"])
        refused = _counters(data["refused"])
        day = data["day"]
        datetime.strptime(day, "%Y-%m-%d")
        next_id = data["next_id"]
        if not isinstance(next_id, int) or isinstance(next_id, bool) or next_id < 1:
            raise ValueError("next_id")
        open_items = [OpenItem(**item) for item in data["open"]]
        recent = [RecentJob(**job) for job in data["recent"]]
        pools = {pool.value for pool in CreditType}
        for item in open_items:
            if (
                item.pool not in pools
                or item.state not in ("pending", "queued", "unknown")
                or item.kind not in _KINDS
                or not isinstance(item.credits, int)
                or isinstance(item.credits, bool)
                or item.credits < 1
                or not isinstance(item.fp, str)
                or not isinstance(item.also, list)
                or not all(isinstance(name, str) for name in item.also)
                or not isinstance(item.tool, str)
                or not isinstance(item.sent, str)
            ):
                raise ValueError("open")
            _parse_utc(item.at)
        for job in recent:
            if job.kind not in _KINDS or not isinstance(job.fp, str):
                raise ValueError("recent")
            _parse_utc(job.at)
        return _State(
            day=day,
            spent=spent,
            refused=refused,
            next_id=next_id,
            open=open_items,
            recent=recent,
        )
    except (ValueError, KeyError, TypeError, UnicodeDecodeError, RecursionError):
        raise JournalError(
            "The spend journal can't be read. Paid calls are off until its owner repairs "
            "or removes it."
        ) from None


def _encode(state: _State) -> bytes:
    payload = {
        "version": VERSION,
        "day": state.day,
        "spent": state.spent,
        "refused": state.refused,
        "next_id": state.next_id,
        "open": [asdict(item) for item in state.open],
        "recent": [asdict(job) for job in state.recent],
    }
    return (json.dumps(payload, sort_keys=True, indent=1) + "\n").encode("utf-8")


def _roll(
    state: _State,
    now: datetime,
    today: str,
    *,
    holder: bool,
    events: list[tuple[str, OpenItem]] | None = None,
) -> bool:
    """Apply the time rules. Returns whether anything changed.

    ``holder`` is true when the caller holds the lock. Only then is it known
    that no call is in flight, so only then may a pending item be called
    unknown. ``events`` collects what happened to open items, for the ledger.
    """
    changed = False
    seen = [] if events is None else events
    # Forward only. A clock set back, or a flight west across midnight, must
    # not hand back credits already spent "today". ISO dates compare as text.
    if today > state.day:
        state.day = today
        state.spent = _zeros()
        state.refused = _zeros()
        changed = True

    kept: list[OpenItem] = []
    for item in state.open:
        age = now - _parse_utc(item.at)
        if item.state == "pending" and holder:
            # The 24 hours run from now, when the outcome became unknown, so
            # the item counts for the whole of the day it may have been charged.
            item.state = "unknown"
            item.at = _utc_text(now)
            age = timedelta(0)
            changed = True
            seen.append(("found_unsettled", item))
        # At the limit itself the item stops counting, so "until" in a
        # message is the moment the block ends, not a second before it.
        if item.state == "unknown" and age >= UNKNOWN_LAPSE:
            changed = True
            seen.append(("lapsed", item))
            continue
        if item.state == "queued" and age >= QUEUED_LAPSE:
            changed = True
            seen.append(("lapsed", item))
            continue
        kept.append(item)
    state.open = kept

    def keep(job: RecentJob) -> bool:
        age = now - _parse_utc(job.at)
        return age <= (LOOKUP_RETENTION if job.kind == "lookup" else JOB_RETENTION)

    recent = [job for job in state.recent if keep(job)]
    lookups = [job for job in recent if job.kind == "lookup"]
    if len(lookups) > MAX_LOOKUP_RECORDS:
        drop = {id(job) for job in lookups[: len(lookups) - MAX_LOOKUP_RECORDS]}
        recent = [job for job in recent if id(job) not in drop]
    jobs = [job for job in recent if job.kind != "lookup"]
    if len(jobs) > MAX_JOB_RECORDS:
        held = {item.ref for item in state.open if item.ref is not None}
        spare = [job for job in jobs if job.ref is None or job.ref not in held]
        drop = {id(job) for job in spare[: len(jobs) - MAX_JOB_RECORDS]}
        recent = [job for job in recent if id(job) not in drop]
    if len(recent) != len(state.recent):
        state.recent = recent
        changed = True
    return changed


class Transaction:
    """The journal, loaded and locked. Every change is on disk before the method returns."""

    def __init__(self, journal: Journal, state: _State) -> None:
        self._journal = journal
        self._state = state

    # ----------------------------------------------------------------- views

    def view(self, pool: CreditType) -> PoolView:
        return self._journal._view(self._state, pool)

    def blocked(self, fp: str, kind: Kind, *, allow_recent: bool = False) -> Blocked | None:
        """Why this call may not be sent now, or ``None``."""
        return self._journal._blocked(self._state, fp, kind, allow_recent=allow_recent)

    def find_unknown(self, fp: str, kind: Kind) -> OpenItem | None:
        for item in self._state.open:
            if item.state == "unknown" and item.is_call(fp) and item.kind == kind:
                return item
        return None

    def queued_batch(self, ref: str) -> OpenItem | None:
        for item in self._state.open:
            if item.state == "queued" and item.kind == "batch" and item.ref == ref:
                return item
        return None

    def holds(self, pool: CreditType) -> list[Hold]:
        """What counts against ``pool``'s cap without having been charged."""
        return _holds(self._state, pool)

    # --------------------------------------------------------------- changes

    def reserve(
        self,
        pool: CreditType,
        credits: int,
        fp: str,
        kind: Kind,
        *,
        allow_recent: bool = False,
        also: Sequence[str] = (),
        tool: str = "",
    ) -> OpenItem:
        """Write the intent to spend ``credits``.

        Raises before anything is written when the call is blocked, too many of
        the pool's calls have unknown outcomes, the pool has been refused too
        often today, or the cap would be passed. ``allow_recent`` lets a lookup
        that was bought recently be bought again; it never overrides an
        unsettled call. ``also`` holds other names for the same call: it is
        blocked when any of them is, and it is recorded under all of them.
        ``tool`` names the caller, for the ledger.
        """
        if credits < 1:
            raise ValueError("a reservation is for at least one credit")
        others = [name for name in dict.fromkeys(also) if name != fp]
        for name in (fp, *others):
            blocked = self.blocked(name, kind, allow_recent=allow_recent)
            if blocked is not None:
                raise blocked
        paused = _unknown_pause(self._state, pool, self._journal._now())
        if paused is not None:
            raise paused
        view = self.view(pool)
        limit = refusal_limit(view.cap)
        if self._state.refused[pool.value] >= limit:
            raise RefusalLimit(pool, limit)
        if view.used + credits > view.cap:
            raise CapReached(pool, view.cap, view.used, credits)
        item = OpenItem(
            id=self._state.next_id,
            fp=fp,
            pool=pool.value,
            credits=credits,
            kind=kind,
            state="pending",
            at=(moment := _utc_text(self._journal._now())),
            also=others,
            tool=tool,
            sent=moment,
        )
        self._state.next_id += 1
        self._state.open.append(item)
        self._save()
        return item

    def _remove(self, item: OpenItem) -> None:
        self._state.open = [other for other in self._state.open if other.id != item.id]

    def _spend(self, pool: str, credits: int) -> None:
        # The date may have changed while the call was in flight. Count the
        # spend on the day it is settled, after any rollover.
        self._journal._roll_day(self._state)
        self._state.spent[pool] += credits

    def commit(
        self, item: OpenItem, *, status: int | None = None, wallet: int | None = None
    ) -> None:
        """Rentometer confirmed the call: the credits are spent.

        ``status`` and ``wallet`` go to the ledger: the HTTP status of the
        answer, and the balance it reported for this pool, when it did.
        """
        self._spend(item.pool, item.credits)
        self._remove(item)
        self._remember(item, charged=item.credits)
        self._save()
        self._record("charged", item, charged=item.credits, status=status, wallet=wallet)

    def release(self, item: OpenItem, *, refused: bool, status: int | None = None) -> None:
        """Nothing was charged: the credits are free again.

        ``refused`` is true when Rentometer answered with a refusal, as opposed
        to nothing having been sent. Refusals are counted (see the module
        docstring). ``status`` is the HTTP status of an answer that came back;
        a call that never left has none and leaves no line in the ledger.
        """
        self._remove(item)
        if refused:
            self._journal._roll_day(self._state)
            self._state.refused[item.pool] += 1
        self._save()
        if status is not None:
            self._record("refused" if refused else "turned_away", item, charged=0, status=status)

    def mark_unknown(
        self, item: OpenItem, *, ref: str | None = None, status: int | None = None
    ) -> None:
        """A request went out and its outcome can't be trusted.

        ``ref`` records a batch id Rentometer did return, so the batch can
        still be polled while its credits stay counted as unknown.
        """
        # Logged here, before anything can fail, so every path to an unknown
        # outcome is logged: it is the one result an owner has to follow up.
        log.warning(
            "tool=%s pool=%s credits=%d outcome unknown: counted as spent",
            item.tool,
            item.pool,
            item.credits,
        )
        item.state = "unknown"
        item.at = _utc_text(self._journal._now())
        if ref is not None:
            item.ref = ref
        self._save()
        self._record("unknown", item, status=status)

    def queue(self, item: OpenItem, ref: str, *, status: int | None = None) -> None:
        """A batch was accepted. Hold its credits until a terminal status."""
        item.state = "queued"
        item.ref = ref
        self._remember(item, charged=None)
        self._save()
        self._record("queued", item, status=status)

    def settle_batch(self, item: OpenItem, charged: int) -> None:
        """A queued batch finished: replace its hold with ``charged`` credits spent.

        The caller decides ``charged``: what Rentometer reported, or the whole
        hold when it reported nothing usable.
        """
        if item.state != "queued" or charged < 0:
            raise ValueError("not a settlable batch")
        self._spend(item.pool, charged)
        self._remove(item)
        for job in self._state.recent:
            if job.kind == "batch" and job.ref == item.ref:
                job.charged = charged
        self._save()
        self._record("settled", item, charged=charged)

    def confirm_unknown(self, item: OpenItem) -> None:
        """Evidence shows an unknown call did happen: count it as spent."""
        self._spend(item.pool, item.credits)
        self._remove(item)
        self._remember(item, charged=item.credits)
        self._save()
        self._record("confirmed", item, charged=item.credits)

    def note_report(self, fp: str) -> bool:
        """Record that a report exists for this search, however it came to be.

        A status poll that shows a report queued or ready is evidence enough to
        refuse a new request for it. Returns whether anything was written.
        """
        if any(job.fp == fp and job.kind == "report" for job in self._state.recent):
            return False
        self._state.recent.append(
            RecentJob(fp=fp, kind="report", at=_utc_text(self._journal._now()))
        )
        self._save()
        return True

    def _remember(self, item: OpenItem, *, charged: int | None) -> None:
        self._state.recent = [
            job
            for job in self._state.recent
            if not (item.is_call(job.fp) and job.kind == item.kind and job.ref == item.ref)
        ]
        self._state.recent.append(
            RecentJob(
                fp=item.fp,
                kind=item.kind,
                at=item.at,
                ref=item.ref,
                credits=item.credits,
                charged=charged,
            )
        )
        # The call's other names, so a repeat under one of them is recognised.
        # They carry no credits: the spend is on the record above.
        self._state.recent.extend(
            RecentJob(fp=name, kind=item.kind, at=item.at, ref=item.ref) for name in item.also
        )

    def _save(self) -> None:
        self._journal._write(self._state)

    def _record(self, event: str, item: OpenItem, **extra: int | None) -> None:
        self._journal._append_ledger([_ledger_row(self._journal._now(), event, item, **extra)])


@dataclass(frozen=True)
class Hold:
    """Credits that count against a cap without having been charged."""

    id: int
    pool: str
    credits: int
    kind: str
    #: ``pending`` (a call in flight), ``queued`` (a batch still running at
    #: Rentometer) or ``unknown`` (sent, outcome never learned).
    state: str
    #: When the item entered that state.
    since: str
    #: When the request left. Equal to ``since`` unless the state changed later.
    sent: str
    tool: str
    #: The batch id, for a batch.
    ref: str | None
    #: When an unknown outcome stops counting. ``None`` for the other states.
    until: str | None


def _holds(state: _State, pool: CreditType | None = None) -> list[Hold]:
    return [
        Hold(
            id=item.id,
            pool=item.pool,
            credits=item.credits,
            kind=item.kind,
            state=item.state,
            since=item.at,
            sent=item.sent or item.at,
            tool=item.tool,
            ref=item.ref if item.kind == "batch" else None,
            until=_utc_text(_parse_utc(item.at) + UNKNOWN_LAPSE)
            if item.state == "unknown"
            else None,
        )
        for item in state.open
        if pool is None or item.pool == pool.value
    ]


def _unknown_pause(
    state: _State, pool: CreditType, now: datetime, *, idle: bool = False
) -> UnknownLimit | None:
    """The pause on ``pool`` for unknown outcomes, when one applies.

    Under the lock every unsettled intent has already been called unknown.
    A read-only view may still hold one as pending. ``idle`` says the lock was
    free when the view was taken: then no call is in flight anywhere, the
    pending intent belongs to a call that died, and whoever takes the lock
    next will call it unknown. It is counted here as what it is about to
    become, so a quote and the call that follows it agree.
    """
    times = sorted(
        _parse_utc(item.at) if item.state == "unknown" else now
        for item in state.open
        if item.pool == pool.value
        and (item.state == "unknown" or (idle and item.state == "pending"))
    )
    if len(times) < UNKNOWN_PAUSE:
        return None
    # The pool opens again when fewer than the limit are still counted.
    opens = times[len(times) - UNKNOWN_PAUSE] + UNKNOWN_LAPSE
    return UnknownLimit(pool, len(times), _utc_text(opens))


def _ledger_row(
    moment: datetime, event: str, item: OpenItem, **extra: int | None
) -> dict[str, Any]:
    """One line of the ledger. Holds what the journal may hold and nothing more."""
    row: dict[str, Any] = {
        "at": _utc_text(moment),
        "event": event,
        "id": item.id,
        "tool": item.tool,
        "pool": item.pool,
        "kind": item.kind,
        "credits": item.credits,
        "call": item.fp,
    }
    if item.sent:
        # When the request left. ``at`` is when this line was written, which
        # for a call found unsettled after a crash can be days later.
        row["sent"] = item.sent
    if item.ref is not None and item.kind == "batch":
        row["batch_id"] = item.ref
    row.update({name: value for name, value in extra.items() if value is not None})
    return row


def _whole(value: Any) -> int | None:
    """``value`` when it is a whole number of credits, else ``None``."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


#: What each ledger event did to the credits it names.
LEDGER_EVENTS: Final = {
    "charged": "Rentometer answered with a result; the credits were spent.",
    "refused": "Rentometer refused the call; by its pricing page nothing was charged.",
    "turned_away": "Rentometer rate-limited the call before running it.",
    "unknown": "Sent, and no usable answer came back; counted as spent.",
    "found_unsettled": "A call was still open when the server next ran; counted as unknown.",
    "queued": "A batch was accepted; its credits are held until it finishes.",
    "settled": "A batch finished; 'charged' credits replaced its hold.",
    "confirmed": "Evidence showed an unknown call did happen; counted as spent.",
    "lapsed": "An unsettled item stopped counting; whether it was charged was never learned.",
}


class Journal:
    """Durable spend state for one machine. See the module docstring."""

    def __init__(
        self,
        directory: Path,
        caps: Mapping[CreditType, int],
        *,
        lookup_window_seconds: int,
        now: Callable[[], datetime] | None = None,
        lock_timeout_seconds: float = 20.0,
    ) -> None:
        self._directory = directory
        self._caps = dict(caps)
        self._lookup_window = timedelta(seconds=max(0, lookup_window_seconds))
        self._now = now or (lambda: datetime.now(UTC))
        self._lock_timeout = lock_timeout_seconds

    # ------------------------------------------------------------- internals

    def _today(self) -> str:
        return self._now().astimezone(UTC).date().isoformat()

    def _roll_day(self, state: _State) -> None:
        today = self._today()
        if today > state.day:
            state.day = today
            state.spent = _zeros()
            state.refused = _zeros()

    def _roll(
        self,
        state: _State,
        *,
        holder: bool,
        events: list[tuple[str, OpenItem]] | None = None,
    ) -> bool:
        return _roll(state, self._now(), self._today(), holder=holder, events=events)

    def _view(self, state: _State, pool: CreditType) -> PoolView:
        held = sum(
            item.credits
            for item in state.open
            if item.pool == pool.value and item.state in ("pending", "queued")
        )
        unknown = sum(
            item.credits
            for item in state.open
            if item.pool == pool.value and item.state == "unknown"
        )
        return PoolView(
            cap=self._caps.get(pool, 0),
            spent=state.spent[pool.value],
            held=held,
            unknown=unknown,
        )

    def _blocked(self, state: _State, fp: str, kind: Kind, *, allow_recent: bool) -> Blocked | None:
        for item in state.open:
            if not item.is_call(fp) or item.kind != kind:
                continue
            if item.state == "queued":
                return Blocked("queued", item.kind, item.at, item.ref)
            return Blocked("unknown", item.kind, item.at, item.ref)
        if kind == "lookup" and allow_recent:
            return None
        windows = {
            "lookup": self._lookup_window,
            "batch": BATCH_REPEAT_WINDOW,
            "report": JOB_RETENTION,
        }
        now = self._now()
        for job in state.recent:
            if job.fp == fp and job.kind == kind and now - _parse_utc(job.at) <= windows[kind]:
                return Blocked("recent", job.kind, job.at, job.ref)
        return None

    @staticmethod
    def _knows_batch(state: _State, ref: str) -> bool:
        return any(item.ref == ref and item.kind == "batch" for item in state.open) or any(
            job.ref == ref and job.kind == "batch" for job in state.recent
        )

    def _prepare_directory(self) -> None:
        try:
            self._directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = self._directory.lstat()
        except OSError:
            raise JournalError(
                "The spend journal's folder can't be created. Paid calls are off."
            ) from None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise JournalError(
                "The spend journal's folder is a link or a file, not a folder. Paid calls are off."
            )

    def _read(self) -> _State | None:
        path = self._directory / JOURNAL_FILE
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        except OSError:
            raise JournalError("The spend journal can't be opened. Paid calls are off.") from None
        try:
            with os.fdopen(fd, "rb") as handle:
                raw = handle.read(_MAX_JOURNAL_BYTES + 1)
        except OSError:
            raise JournalError("The spend journal can't be read. Paid calls are off.") from None
        if len(raw) > _MAX_JOURNAL_BYTES:
            raise JournalError("The spend journal is larger than it can be. Paid calls are off.")
        return _decode(raw)

    def _write(self, state: _State) -> None:
        path = self._directory / JOURNAL_FILE
        temporary = self._directory / f"{JOURNAL_FILE}.{os.getpid()}.tmp"
        try:
            with contextlib.suppress(FileNotFoundError):
                temporary.unlink()
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(_encode(state))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
            directory_fd = os.open(self._directory, os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except OSError:
            with contextlib.suppress(OSError):
                temporary.unlink()
            raise JournalError(
                "The spend journal can't be written. Paid calls are off until it can be."
            ) from None

    def _append_ledger(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Add lines to the ledger. Only the lock holder calls this.

        A failure is logged and goes no further. The journal has already been
        written, so the caps hold whatever happens here.
        """
        if not rows:
            return
        path = self._directory / LEDGER_FILE
        try:
            with contextlib.suppress(FileNotFoundError):
                info = path.lstat()
                if stat.S_ISREG(info.st_mode) and info.st_size >= MAX_LEDGER_BYTES:
                    os.replace(path, self._directory / LEDGER_OLD_FILE)
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab+") as handle:
                lines = b"".join(
                    (json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n").encode()
                    for row in rows
                )
                # A line cut short by a full disk or a power loss must not
                # swallow the next one: start on a line of its own.
                size = os.fstat(handle.fileno()).st_size
                if size and os.pread(handle.fileno(), 1, size - 1) != b"\n":
                    lines = b"\n" + lines
                handle.write(lines)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError:
            log.warning("the spend ledger could not be written; the journal was, and it governs")

    def _read_ledger(self, since: datetime) -> list[dict[str, Any]]:
        """The ledger's lines from ``since`` on, oldest first. Read-only.

        A line that can't be read is skipped: another process may be in the
        middle of writing the last one. No lock is taken, so the writer can
        move the file aside between the two reads here; the read is then
        done once more.
        """
        rows: list[dict[str, Any]] = []
        for _ in range(2):
            rows = []
            before = self._ledger_generation()
            for name in (LEDGER_OLD_FILE, LEDGER_FILE):
                try:
                    fd = os.open(self._directory / name, os.O_RDONLY | os.O_NOFOLLOW)
                except OSError:
                    continue
                try:
                    with os.fdopen(fd, "rb") as handle:
                        raw = handle.read(2 * MAX_LEDGER_BYTES)
                except OSError:
                    continue
                for line in raw.splitlines():
                    try:
                        row = json.loads(line)
                        if isinstance(row, dict) and _parse_utc(row["at"]) >= since:
                            rows.append(row)
                    except (ValueError, KeyError, TypeError, RecursionError):
                        continue
            if self._ledger_generation() == before:
                break
        return rows

    def _ledger_generation(self) -> int | None:
        """Which file is the older ledger now. It changes when the ledger is moved aside."""
        try:
            return (self._directory / LEDGER_OLD_FILE).lstat().st_ino
        except OSError:
            return None

    def _snapshot(self) -> _State:
        """The journal as it stands, rolled forward in memory. Read-only."""
        state = self._read()
        if state is None:
            return _fresh(self._today())
        self._roll(state, holder=False)
        return state

    # ------------------------------------------------------------ public API

    @property
    def exists(self) -> bool:
        """Whether a journal file is on disk yet."""
        return (self._directory / JOURNAL_FILE).is_file()

    def peek(self, pool: CreditType) -> PoolView:
        """Today's standing for ``pool``, without taking the lock or creating anything.

        For the cost tool, quotes and receipts on calls that sent nothing. A
        pending item is shown as held: only a lock holder may decide it is
        unknown.
        """
        return self._view(self._snapshot(), pool)

    def peek_refused(self, pool: CreditType) -> int:
        """Calls against ``pool`` that Rentometer refused today. Read-only."""
        return self._snapshot().refused[pool.value]

    def peek_blocked(self, fp: str, kind: Kind, *, allow_recent: bool = False) -> Blocked | None:
        """Whether ``fp`` would be refused now. Read-only, like :meth:`peek`."""
        return self._blocked(self._snapshot(), fp, kind, allow_recent=allow_recent)

    def peek_knows_batch(self, ref: str) -> bool:
        """Whether this install submitted the batch ``ref``. Read-only."""
        return self._knows_batch(self._snapshot(), ref)

    def peek_knows_report(self, fp: str) -> bool:
        """Whether a report for this search is already on record. Read-only."""
        return any(job.fp == fp and job.kind == "report" for job in self._snapshot().recent)

    def peek_has_unknown(self, fp: str, kind: Kind) -> bool:
        """Whether an unknown item for ``fp`` is on record. Read-only."""
        return any(
            item.state in ("unknown", "pending") and item.is_call(fp) and item.kind == kind
            for item in self._snapshot().open
        )

    def peek_queued_batch(self, ref: str) -> bool:
        """Whether the batch ``ref`` still holds unsettled credits. Read-only."""
        return any(
            item.state == "queued" and item.kind == "batch" and item.ref == ref
            for item in self._snapshot().open
        )

    def peek_holds(self, pool: CreditType | None = None) -> list[Hold]:
        """What counts against the caps without having been charged. Read-only."""
        return _holds(self._snapshot(), pool)

    def peek_unknown_pause(self, pool: CreditType) -> UnknownLimit | None:
        """The pause on ``pool`` for unknown outcomes, when one applies. Read-only."""
        idle = self._idle()
        return _unknown_pause(self._snapshot(), pool, self._now(), idle=idle)

    def _idle(self) -> bool:
        """Whether the lock is free right now, so no paid call is in flight.

        A paid call holds the lock exclusively from before its intent is
        written until it is settled. If a shared hold can be had this instant,
        nobody is in that stretch. The hold is dropped at once and nothing is
        created: with no lock file, no paid call has ever run here.
        """
        if fcntl is None:  # pragma: no cover
            return False
        try:
            fd = os.open(self._directory / LOCK_FILE, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return False
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return True
        finally:
            os.close(fd)

    def peek_history(self, days: int = 7) -> list[dict[str, Any]]:
        """What the ledger shows for the last ``days`` UTC days, newest first.

        One row per day that has a line: per credit type, the credits charged,
        the credits whose outcome was unknown, and the calls Rentometer refused.
        Read-only, and empty when there is no ledger.
        """
        today = self._now().astimezone(UTC).date()
        first = datetime.combine(today - timedelta(days=days - 1), datetime.min.time(), UTC)
        pools = {pool.value for pool in CreditType}
        by_day: dict[str, dict[str, dict[str, int]]] = {}
        #: Where each unknown outcome was counted, so one that is later
        #: confirmed is not shown both as unknown and as charged.
        counted_unknown: dict[int, dict[str, int]] = {}
        for row in self._read_ledger(first):
            pool, event, item = row.get("pool"), row.get("event"), row.get("id")
            # The file is this server's own, but a line may have been damaged
            # or edited: anything that isn't the expected kind is skipped.
            if not isinstance(pool, str) or not isinstance(event, str):
                continue
            if pool not in pools or event not in LEDGER_EVENTS:
                continue
            # A charge is counted on the day it settled, as the cap counts it.
            # An unknown outcome is counted on the day the request left, which
            # is the day to look for it in Rentometer's own records.
            day = row["at"][:10]
            sent = row.get("sent")
            if event in ("unknown", "found_unsettled") and isinstance(sent, str):
                with contextlib.suppress(ValueError):
                    day = _utc_text(_parse_utc(sent))[:10]
            counts = by_day.setdefault(day, {}).setdefault(
                pool, {"charged": 0, "unknown": 0, "refused": 0}
            )
            charged, credits = _whole(row.get("charged")), _whole(row.get("credits"))
            if event in ("charged", "settled", "confirmed") and charged is not None:
                counts["charged"] += charged
                earlier = counted_unknown.pop(item, None) if isinstance(item, int) else None
                if event == "confirmed" and earlier is not None and credits is not None:
                    earlier["unknown"] = max(0, earlier["unknown"] - credits)
            elif event in ("unknown", "found_unsettled") and credits is not None:
                counts["unknown"] += credits
                if isinstance(item, int) and not isinstance(item, bool):
                    counted_unknown[item] = counts
            elif event == "refused":
                counts["refused"] += 1
        return [{"day": day, **by_day[day]} for day in sorted(by_day, reverse=True)]

    @contextlib.asynccontextmanager
    async def locked(self) -> AsyncIterator[Transaction]:
        """Hold the machine-wide lock, with the journal loaded and rolled forward.

        The lock is held until the block exits, across the network call a paid
        tool makes inside it. That is the point: no other process can check the
        cap or send the same call in between. It is taken on a file that is
        never replaced, so swapping the journal file can't strand it.
        """
        if fcntl is None:  # pragma: no cover
            raise JournalError("The spend journal needs POSIX file locking. Paid calls are off.")
        self._prepare_directory()
        try:
            fd = os.open(self._directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        except OSError:
            raise JournalError("The spend journal can't be locked. Paid calls are off.") from None
        try:
            deadline = time.monotonic() + self._lock_timeout
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise JournalError(
                            "Another paid call on this machine is still running. "
                            "Nothing was sent; try again shortly."
                        ) from None
                    await anyio.sleep(_LOCK_POLL_SECONDS)
            state = self._read()
            if state is None:
                state = _fresh(self._today())
                self._write(state)
            else:
                events: list[tuple[str, OpenItem]] = []
                if self._roll(state, holder=True, events=events):
                    self._write(state)
                    moment = self._now()
                    self._append_ledger([_ledger_row(moment, name, item) for name, item in events])
                    for name, item in events:
                        if name == "found_unsettled":
                            log.warning(
                                "tool=%s pool=%s credits=%d sent=%s found unsettled, as after "
                                "a crash: counted as unknown",
                                item.tool,
                                item.pool,
                                item.credits,
                                item.sent or "unknown",
                            )
            yield Transaction(self, state)
        finally:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def describe(view: PoolView) -> dict[str, int]:
    """A pool's standing as a result block."""
    return {
        "cap": view.cap,
        "spent": view.spent,
        "held": view.held,
        "unknown": view.unknown,
        "left": view.left,
    }
