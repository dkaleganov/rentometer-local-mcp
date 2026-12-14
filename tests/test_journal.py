"""The spend journal on its own: caps, time, crashes and a second process."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import anyio
import pytest

from rentometer_local_mcp.costs import CreditType
from rentometer_local_mcp.journal import (
    Blocked,
    CapReached,
    Journal,
    JournalError,
    RefusalLimit,
    fingerprint,
    refusal_limit,
)

pytestmark = pytest.mark.anyio

QV = CreditType.QUICKVIEW
PREMIUM = CreditType.PREMIUM


class Now:
    def __init__(self) -> None:
        self.moment = datetime(2026, 3, 10, 18, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.moment


def journal(root: Path, now: Now, quickview: int = 3) -> Journal:
    return Journal(
        root / "state",
        {QV: quickview, PREMIUM: 2},
        lookup_window_seconds=3600,
        now=now,
        lock_timeout_seconds=0.3,
    )


async def test_reserve_commit_and_the_cap(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked() as txn:
        for name in ("a", "b", "c"):
            txn.commit(txn.reserve(QV, 1, name, "lookup"))
        with pytest.raises(CapReached) as error:
            txn.reserve(QV, 1, "d", "lookup")
        assert (error.value.cap, error.value.used) == (3, 3)
        assert txn.view(PREMIUM).left == 2
    assert j.peek(QV).spent == 3 and j.peek(QV).left == 0


async def test_a_second_process_sees_the_first_ones_spend(tmp_path: Path) -> None:
    now = Now()
    async with journal(tmp_path, now).locked() as txn:
        txn.commit(txn.reserve(QV, 2, "a", "batch"))
    other = journal(tmp_path, now)
    assert other.peek(QV).spent == 2
    async with other.locked() as txn:
        with pytest.raises(CapReached):
            txn.reserve(QV, 2, "b", "batch")


async def test_the_intent_is_on_disk_before_the_caller_sends(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked() as txn:
        txn.reserve(QV, 1, "a", "lookup")
        on_disk = json.loads((tmp_path / "state" / "journal.json").read_text())
        assert [item["state"] for item in on_disk["open"]] == ["pending"]


async def test_a_crash_between_send_and_settlement_becomes_an_unknown(tmp_path: Path) -> None:
    now = Now()
    async with journal(tmp_path, now).locked() as txn:
        txn.reserve(QV, 1, "a", "lookup")
        # The process dies here: nothing settles the item.
    after = journal(tmp_path, now)
    assert after.peek(QV).held == 1, "without the lock, a pending item is only held"
    async with after.locked() as txn:
        view = txn.view(QV)
        assert (view.held, view.unknown) == (0, 1)
        with pytest.raises(Blocked) as error:
            txn.reserve(QV, 1, "a", "lookup", allow_recent=True)
        assert error.value.reason == "unknown"


async def test_the_day_rolls_forward_and_never_back(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked() as txn:
        txn.commit(txn.reserve(QV, 3, "a", "batch"))
    now.moment -= timedelta(days=2)
    assert j.peek(QV).spent == 3, "a clock set back must not hand credits back"
    now.moment += timedelta(days=3)
    assert j.peek(QV).spent == 0
    async with j.locked() as txn:
        txn.commit(txn.reserve(QV, 1, "b", "lookup"))
    now.moment -= timedelta(days=1)
    assert j.peek(QV).spent == 1


async def test_unsettled_credits_carry_over_midnight(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now, quickview=1)
    async with j.locked() as txn:
        txn.queue(txn.reserve(QV, 1, "batch-fp", "batch"), "BATCH-1")
    now.moment += timedelta(hours=12)
    assert j.peek(QV).spent == 0 and j.peek(QV).held == 1
    async with j.locked() as txn:
        with pytest.raises(CapReached):
            txn.reserve(QV, 1, "new", "lookup")
        item = txn.queued_batch("BATCH-1")
        assert item is not None
        txn.settle_batch(item, 1)
    assert j.peek(QV).spent == 1, "the charge lands on the day it settles"


async def test_an_unknown_lapses_after_a_day_and_not_before(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked() as txn:
        txn.mark_unknown(txn.reserve(QV, 1, "a", "lookup"))
    now.moment += timedelta(hours=23)
    assert j.peek(QV).unknown == 1
    assert j.peek_blocked("a", "lookup") is not None
    now.moment += timedelta(hours=2)
    assert j.peek(QV).unknown == 0
    assert j.peek_blocked("a", "lookup") is None


async def test_repeat_windows_by_kind(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now, quickview=30)
    async with j.locked() as txn:
        txn.commit(txn.reserve(QV, 1, "look", "lookup"))
        txn.commit(txn.reserve(QV, 1, "rep", "report"))
        txn.queue(txn.reserve(QV, 1, "bat", "batch"), "BATCH-2")
    assert j.peek_blocked("look", "lookup").reason == "recent"  # type: ignore[union-attr]
    assert j.peek_blocked("look", "lookup", allow_recent=True) is None
    assert j.peek_blocked("rep", "report", allow_recent=True).reason == "recent"  # type: ignore[union-attr]
    assert j.peek_blocked("bat", "batch").reason == "queued"  # type: ignore[union-attr]
    assert j.peek_blocked("look", "report") is None, "kinds don't block each other"

    now.moment += timedelta(hours=2)
    assert j.peek_blocked("look", "lookup") is None, "the lookup window is the owner's setting"
    now.moment += timedelta(days=8)
    assert j.peek_blocked("bat", "batch").reason == "queued", "an unsettled batch keeps its hold"  # type: ignore[union-attr]
    assert j.peek(QV).held == 1
    assert j.peek_knows_batch("BATCH-2"), "a batch stays readable for 30 days"
    assert j.peek_blocked("rep", "report") is not None
    now.moment += timedelta(days=30)
    assert j.peek_blocked("rep", "report") is None and not j.peek_knows_batch("BATCH-2")
    assert j.peek_blocked("bat", "batch") is None and j.peek(QV).held == 0


async def test_refusals_are_counted_and_bounded(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now, quickview=1)
    limit = refusal_limit(1)
    assert limit == 5 and refusal_limit(10) == 20
    async with j.locked() as txn:
        for number in range(limit):
            txn.release(txn.reserve(QV, 1, f"r{number}", "lookup"), refused=True)
        with pytest.raises(RefusalLimit):
            txn.reserve(QV, 1, "next", "lookup")
        txn.release(txn.reserve(PREMIUM, 1, "p", "lookup"), refused=False)
    assert j.peek_refused(QV) == limit and j.peek_refused(PREMIUM) == 0
    now.moment += timedelta(days=1)
    assert j.peek_refused(QV) == 0


async def test_the_lock_keeps_a_second_holder_out(tmp_path: Path) -> None:
    now = Now()
    first, second = journal(tmp_path, now), journal(tmp_path, now)
    async with first.locked():
        with pytest.raises(JournalError) as error:
            async with second.locked():
                pass
        assert "still running" in str(error.value)
    async with second.locked() as txn:
        assert txn.view(QV).left == 3


async def test_a_waiting_holder_gets_in_when_the_first_leaves(tmp_path: Path) -> None:
    now = Now()
    first = journal(tmp_path, now)
    second = Journal(
        tmp_path / "state", {QV: 3}, lookup_window_seconds=0, now=now, lock_timeout_seconds=5
    )
    order: list[str] = []

    async def hold() -> None:
        async with first.locked() as txn:
            txn.commit(txn.reserve(QV, 3, "a", "batch"))
            await anyio.sleep(0.2)
            order.append("first done")

    async def wait() -> None:
        await anyio.sleep(0.05)
        async with second.locked() as txn:
            order.append("second in")
            with pytest.raises(CapReached):
                txn.reserve(QV, 1, "b", "lookup")

    async with anyio.create_task_group() as group:
        group.start_soon(hold)
        group.start_soon(wait)
    assert order == ["first done", "second in"]


@pytest.mark.parametrize(
    "content",
    [b"", b"not json", b"[]", b'{"version": 2}', b'{"version": 1, "day": "2026-03-10"}',
     b'{"version":1,"day":"x","spent":{},"refused":{},"next_id":1,"open":[],"recent":[]}'],
)  # fmt: skip
async def test_a_journal_that_cannot_be_read_stops_paid_calls(
    tmp_path: Path, content: bytes
) -> None:
    now = Now()
    state = tmp_path / "state"
    state.mkdir()
    (state / "journal.json").write_bytes(content)
    j = journal(tmp_path, now)
    with pytest.raises(JournalError) as error:
        j.peek(QV)
    assert "state" not in str(error.value) and str(tmp_path) not in str(error.value)
    with pytest.raises(JournalError):
        async with j.locked():
            pass


async def test_a_journal_that_cannot_be_written_refuses_the_reservation(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked():
        pass
    state = tmp_path / "state"
    os.chmod(state, 0o500)
    try:
        with pytest.raises(JournalError):
            async with j.locked() as txn:
                txn.reserve(QV, 1, "a", "lookup")
    finally:
        os.chmod(state, 0o700)
    assert j.peek(QV).used == 0


async def test_a_linked_folder_or_file_is_refused(tmp_path: Path) -> None:
    now = Now()
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "state").symlink_to(real)
    with pytest.raises(JournalError):
        async with journal(tmp_path, now).locked():
            pass


async def test_files_are_private_and_nothing_else_is_left_behind(tmp_path: Path) -> None:
    now = Now()
    j = journal(tmp_path, now)
    async with j.locked() as txn:
        txn.commit(txn.reserve(QV, 1, "a", "lookup"))
    state = tmp_path / "state"
    files = ["journal.json", "journal.lock", "ledger.jsonl"]
    assert sorted(p.name for p in state.iterdir()) == files
    assert state.stat().st_mode & 0o777 == 0o700
    for name in files:
        assert (state / name).stat().st_mode & 0o777 == 0o600


def test_fingerprints_are_keyed_and_reveal_nothing() -> None:
    one = fingerprint("key-one-0123456789", "summary:100 example avenue")
    assert one == fingerprint("key-one-0123456789", "summary:100 example avenue")
    assert one != fingerprint("key-two-0123456789", "summary:100 example avenue")
    assert one != fingerprint("key-one-0123456789", "summary:101 example avenue")
    assert len(one) == 32 and "example" not in one and "key" not in one
