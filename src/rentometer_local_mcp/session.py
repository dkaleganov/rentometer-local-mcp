"""What one server process remembers, in memory only.

Nothing here touches disk, and all of it is gone when the process exits. The
durable part of the server's state, the spend journal, lives in ``journal.py``.

**Stored answers.** A paid lookup that succeeded is kept under its fingerprint.
The same lookup again gets the stored answer and spends nothing, until the
entry ages out or the caller asks for a refresh. This is what keeps a model
that repeats itself from paying twice. The answers hold addresses and rent
data, which is why they are kept here and not in the journal.

**Wallet balances.** The balance Rentometer last reported for each credit type,
and whether anything has been sent against that type since. A balance that
fell by exactly one call's cost confirms that call's charge on its receipt. It
is never used to hand a credit back, and never settles an unknown outcome:
other devices spend from the same wallet, and a charge can post late.

**Poll gates and the cooldown.** When a batch or a report was last polled, and
until when Rentometer asked not to be called. Both stop a loop from hammering
the API: a poll that comes too soon is answered from memory, and no request at
all is sent during a cooldown.

**Token origins.** Which kind of call produced a search token, and for which
search. That lets comps fetched by token and comps fetched by address count as
one call, and lets a report request be refused for a token that came from an
area lookup.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

from .costs import CreditType

#: Stored answers are bounded so a long-lived server can't grow without limit.
MAX_STORED_ANSWERS: Final = 256
MAX_TOKEN_ORIGINS: Final = 512
MAX_POLL_GATES: Final = 256

#: The floor between two polls of one batch or one report.
MIN_POLL_INTERVAL_SECONDS: Final = 5.0

#: How long the free metric catalog is kept, whatever the lookup memory is set to.
CATALOG_SECONDS: Final = 12 * 3600

#: A 429 with no usable ``Retry-After`` still earns a pause.
DEFAULT_COOLDOWN_SECONDS: Final = 30
MAX_COOLDOWN_SECONDS: Final = 15 * 60


@dataclass(frozen=True)
class StoredAnswer:
    """A result kept for a repeat of the same call."""

    payload: dict[str, Any]
    fetched_at: str


@dataclass(frozen=True)
class TokenOrigin:
    """Where a search token came from."""

    #: ``summary`` or ``area_facts``.
    source: str
    #: The identity of the search the token stands for, when known.
    search_identity: str | None


@dataclass
class _Balance:
    remaining: int
    as_of: str
    #: False once a paid request has gone out against this pool with no balance
    #: read back since. A balance that isn't clean proves nothing about one call.
    clean: bool = True


class Session:
    """In-memory state for one server process. Not shared, not persisted."""

    def __init__(self, *, ttl_seconds: int, clock: Callable[[], float] = time.monotonic) -> None:
        self._ttl = ttl_seconds
        self._clock = clock
        self._answers: OrderedDict[str, tuple[float, StoredAnswer]] = OrderedDict()
        self._balances: dict[CreditType, _Balance] = {}
        self._polls: OrderedDict[str, tuple[float, StoredAnswer]] = OrderedDict()
        self._origins: OrderedDict[str, TokenOrigin] = OrderedDict()
        self._cooldown_until = 0.0

    # -------------------------------------------------------- stored answers

    def recall(self, key: str) -> StoredAnswer | None:
        """The stored answer for ``key``, unless it has aged out."""
        entry = self._answers.get(key)
        if entry is None:
            return None
        expires_at, answer = entry
        if self._clock() > expires_at:
            del self._answers[key]
            return None
        self._answers.move_to_end(key)
        return answer

    def remember(
        self,
        key: str,
        answer: StoredAnswer,
        *,
        forever: bool = False,
        seconds: float | None = None,
    ) -> None:
        """Keep ``answer`` for the owner's memory window.

        Two kinds of answer don't follow that window, because they are not
        bought lookups. ``forever`` is for a finished batch, which must stay
        readable for paging even when the owner turned the lookup memory off.
        ``seconds`` is a fixed life, for a free list fetched once and paged
        locally.
        """
        if forever:
            expires_at = float("inf")
        elif seconds is not None:
            expires_at = self._clock() + seconds
        elif self._ttl > 0:
            expires_at = self._clock() + self._ttl
        else:
            return
        self._answers[key] = (expires_at, answer)
        self._answers.move_to_end(key)
        while len(self._answers) > MAX_STORED_ANSWERS:
            self._answers.popitem(last=False)

    def forget(self, key: str) -> None:
        self._answers.pop(key, None)

    # -------------------------------------------------------------- balances

    def note_balance(self, pool: CreditType, remaining: int, as_of: str) -> None:
        """Record a balance Rentometer just reported. It is clean by definition."""
        self._balances[pool] = _Balance(remaining=remaining, as_of=as_of)

    def taint_balance(self, pool: CreditType) -> None:
        """A request went out against ``pool`` and reported no balance."""
        balance = self._balances.get(pool)
        if balance is not None:
            balance.clean = False

    def balance(self, pool: CreditType) -> tuple[int, str] | None:
        """The last balance Rentometer reported, while it still holds.

        ``None`` once a paid request has gone out against the pool with no
        balance read back: a number that may be one call out of date is not
        shown as the balance.
        """
        balance = self._balances.get(pool)
        if balance is None or not balance.clean:
            return None
        return balance.remaining, balance.as_of

    def clean_balance(self, pool: CreditType) -> int | None:
        """The last balance, only when nothing unaccounted has been sent since."""
        balance = self._balances.get(pool)
        return balance.remaining if balance is not None and balance.clean else None

    # ----------------------------------------------------------- poll gates

    def recent_poll(self, key: str) -> tuple[StoredAnswer, float] | None:
        """The last poll of ``key`` and the seconds still to wait, when it is too soon."""
        entry = self._polls.get(key)
        if entry is None:
            return None
        polled_at, answer = entry
        wait = MIN_POLL_INTERVAL_SECONDS - (self._clock() - polled_at)
        return (answer, wait) if wait > 0 else None

    def note_poll(self, key: str, answer: StoredAnswer) -> None:
        self._polls[key] = (self._clock(), answer)
        self._polls.move_to_end(key)
        while len(self._polls) > MAX_POLL_GATES:
            self._polls.popitem(last=False)

    # -------------------------------------------------------------- cooldown

    def start_cooldown(self, retry_after_seconds: int | None) -> int:
        """Rentometer rate-limited a call. Returns the pause that now applies."""
        seconds = DEFAULT_COOLDOWN_SECONDS if retry_after_seconds is None else retry_after_seconds
        seconds = max(1, min(seconds, MAX_COOLDOWN_SECONDS))
        self._cooldown_until = max(self._cooldown_until, self._clock() + seconds)
        return seconds

    def cooldown_left(self) -> int:
        """Whole seconds until a request may be sent again; 0 when none are owed."""
        left = self._cooldown_until - self._clock()
        return int(left) + 1 if left > 0 else 0

    # --------------------------------------------------------- token origins

    def note_token(self, token: str, origin: TokenOrigin) -> None:
        self._origins[token] = origin
        self._origins.move_to_end(token)
        while len(self._origins) > MAX_TOKEN_ORIGINS:
            self._origins.popitem(last=False)

    def token_origin(self, token: str) -> TokenOrigin | None:
        return self._origins.get(token)

    def token_for(self, search_identity: str) -> str | None:
        """The newest token a rent summary returned for this search, if any."""
        for token, origin in reversed(self._origins.items()):
            if origin.source == "summary" and origin.search_identity == search_identity:
                return token
        return None
