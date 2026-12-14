"""What the server can still say a day later, and what stops a bad run early.

The journal is state: today's counts and what is open now. These tests cover
the three things built on top of it after the hardening review:

- the ledger, one line per paid call that was sent, which outlives the day;
- holds that are named wherever a cap reads "0 left" with nothing spent;
- the pause on a credit type whose calls keep ending unknown.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from rentometer_local_mcp import journal as journal_module
from rentometer_local_mcp.costs import CreditType
from tests.conftest import ADDRESS, CANARY_KEY, Harness, error_body, summary_body

pytestmark = pytest.mark.anyio

SUMMARY = "/api/v1/summary"
BATCH = "/api/v1/batch_summary"


async def summary(h: Harness, address: str = ADDRESS, **extra: object) -> dict:
    return await h.call("rentometer_get_rent_summary", address=address, bedrooms=2, **extra)


def ledger_lines(h: Harness) -> list[str]:
    path = h.state_dir / "ledger.jsonl"
    return path.read_text().splitlines() if path.exists() else []


def ledger(h: Harness) -> list[dict[str, Any]]:
    return [json.loads(line) for line in ledger_lines(h)]


def time_out(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


def street(number: int) -> str:
    return f"{number} Sample Street, Springfield, IL"


# ------------------------------------------------------------------ the ledger


async def test_every_paid_outcome_leaves_a_line_that_outlives_the_day(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness, street(1)))["state"] == "ok"

    harness.json("GET", SUMMARY, error_body("No such place."), status=404)
    assert (await summary(harness, street(2)))["error"]["code"] == "not_found"

    harness.on("GET", SUMMARY, time_out)
    assert (await summary(harness, street(3)))["state"] == "unknown"

    # A day later the journal has forgotten all three: the counts reset at
    # 00:00 UTC and the unknown outcome stopped counting after 24 hours.
    harness.clock.advance(hours=25)
    harness.restart()
    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness, street(4)))["state"] == "ok"
    state = harness.journal()
    assert state["open"] == [] and state["spent"]["quickview"] == 1

    rows = ledger(harness)
    assert [row["event"] for row in rows] == ["charged", "refused", "unknown", "lapsed", "charged"]
    for row in rows:
        assert row["tool"] == "rentometer_get_rent_summary" and row["pool"] == "quickview"
        assert row["kind"] == "lookup" and row["credits"] == 1
        assert row["at"].endswith("Z") and len(row["call"]) == 32
    assert [row.get("status") for row in rows] == [200, 404, None, None, 200]
    assert [row.get("charged") for row in rows] == [1, 0, None, None, 1]
    # The balance Rentometer reported with a charge, for reconciling later.
    assert rows[0]["wallet"] == 499
    # The lapse names the same call as the unknown it ends.
    assert rows[3]["id"] == rows[2]["id"] and rows[3]["call"] == rows[2]["call"]


async def test_the_ledger_holds_no_key_address_token_or_result(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    harness.json(
        "POST",
        BATCH,
        {"batch_id": "BATCH-abc123", "status": "pending", "properties_count": 2},
        status=202,
    )
    await harness.call(
        "rentometer_submit_batch",
        properties=[{"address": street(n), "bedrooms": 2} for n in (1, 2)],
        expected_credits=2,
    )
    raw = (harness.state_dir / "ledger.jsonl").read_text()
    for private in (CANARY_KEY, "Example", "Sample Street", "Springfield", "TOKEN123", "1450"):
        assert private not in raw, private
    # A batch id is kept: it is what a later poll needs, and it is in the journal too.
    queued = ledger(harness)[-1]
    assert queued["event"] == "queued" and queued["batch_id"] == "BATCH-abc123"
    assert set(queued) == {
        "at", "sent", "event", "id", "tool", "pool", "kind", "credits", "call", "batch_id",
        "status",
    }  # fmt: skip


async def test_a_call_that_never_left_leaves_no_line(make_harness) -> None:
    h = make_harness(key=False)
    refused = await summary(h)
    assert refused["error"]["code"] == "no_api_key"
    assert ledger(h) == []

    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    h.json("GET", SUMMARY, summary_body())
    await summary(h, street(1))
    over = await summary(h, street(2))
    assert over["error"]["code"] == "daily_cap_reached"
    assert [row["event"] for row in ledger(h)] == ["charged"]


async def test_a_connection_that_never_opened_leaves_no_line(harness: Harness) -> None:
    """The intent was written and then handed back: nothing left the machine,
    so there is nothing to reconcile and nothing to record."""

    def no_route(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route to host", request=request)

    harness.on("GET", SUMMARY, no_route)
    result = await summary(harness)
    assert result["error"]["code"] == "not_connected" and result["state"] == "error"
    assert result["cost"]["today"] == {"cap": 5, "spent": 0, "held": 0, "unknown": 0, "left": 5}
    assert ledger(harness) == [] and harness.journal()["open"] == []


async def test_a_rate_limited_call_is_recorded_as_turned_away(harness: Harness) -> None:
    harness.on("GET", SUMMARY, httpx.Response(429, json=error_body("Slow down.")))
    limited = await summary(harness)
    assert limited["error"]["code"] == "rate_limited"
    (row,) = ledger(harness)
    assert (row["event"], row["status"], row["charged"]) == ("turned_away", 429, 0)


async def test_a_call_found_unsettled_after_a_crash_keeps_the_time_it_was_sent(
    make_harness, caplog: pytest.LogCaptureFixture
) -> None:
    """This is the call an owner most needs to match against Rentometer's own
    records, so the ledger, the cost tool and a refusal all name when it left."""
    harness = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    fp = harness.runtime.fingerprint("made-up call")
    assert harness.runtime.journal is not None
    async with harness.runtime.journal.locked() as txn:
        # The process dies here: the intent is on disk and nothing settles it.
        txn.reserve(CreditType.QUICKVIEW, 1, fp, "lookup", tool="some_tool")

    # Three days pass before the next paid call finds it.
    harness.clock.advance(days=3)
    harness.restart()
    harness.json("GET", SUMMARY, summary_body())
    with caplog.at_level(logging.WARNING, logger="rentometer_local_mcp"):
        refused = await summary(harness)

    (row,) = ledger(harness)
    assert (row["event"], row["tool"]) == ("found_unsettled", "some_tool")
    assert row["sent"] == "2026-03-10T15:00:00Z" and row["at"] == "2026-03-13T15:00:00Z"
    # It counts against the cap for 24 hours from when it was found ...
    assert refused["error"]["code"] == "daily_cap_reached"
    assert (
        "a call sent at 2026-03-10T15:00:00Z whose outcome is unknown"
        in (refused["error"]["message"])
    )
    assert "counted until 2026-03-14T15:00:00Z" in refused["error"]["message"]
    (hold,) = refused["data"]["holds"]
    assert hold["sent"] == "2026-03-10T15:00:00Z" and hold["since"] == "2026-03-13T15:00:00Z"
    # ... and the week's view shows it on the day it left.
    days = (await harness.call("rentometer_get_costs"))["data"]["history"]["days"]
    assert days == [{"day": "2026-03-10", "quickview": {"charged": 0, "unknown": 1, "refused": 0}}]
    assert any("found unsettled" in record.getMessage() for record in caplog.records)
    assert harness.sent(SUMMARY) == []


async def test_a_batch_whose_outcome_is_unknown_is_logged_like_any_other(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    """The batch tool reaches an unknown outcome by its own path. It is the
    largest one there is, so it must not be the one that goes unlogged."""
    harness.json(
        "POST",
        BATCH,
        {"batch_id": "BATCH-abc123", "status": "pending", "properties_count": 2},
        status=202,
    )
    with caplog.at_level(logging.WARNING, logger="rentometer_local_mcp"):
        result = await harness.call(
            "rentometer_submit_batch",
            properties=[{"address": street(n), "bedrooms": 2} for n in (1, 2, 3)],
            expected_credits=3,
        )
    assert result["cost"]["today"]["unknown"] == 3
    (logged,) = [r for r in caplog.records if "outcome unknown" in r.getMessage()]
    assert "tool=rentometer_submit_batch pool=quickview credits=3" in logged.getMessage()
    assert [row["event"] for row in ledger(harness)] == ["unknown"]


async def test_a_full_ledger_is_moved_aside_and_one_older_file_is_kept(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(journal_module, "MAX_LEDGER_BYTES", 300)
    harness.json("GET", SUMMARY, summary_body())
    for number in range(1, 5):
        await summary(harness, street(number))
    names = sorted(p.name for p in harness.state_dir.iterdir())
    assert names == ["journal.json", "journal.lock", "ledger.1.jsonl", "ledger.jsonl"]
    for name in names:
        assert (harness.state_dir / name).stat().st_mode & 0o777 == 0o600
    # Nothing is lost at the moment of the move, and the cost tool reads both.
    old = (harness.state_dir / "ledger.1.jsonl").read_text().splitlines()
    assert len(old) + len(ledger(harness)) == 4
    costs = await harness.call("rentometer_get_costs")
    assert costs["data"]["history"]["days"][0]["quickview"]["charged"] == 4


async def test_a_ledger_that_cannot_be_written_never_stops_or_changes_a_paid_call(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.state_dir.mkdir(mode=0o700)
    (harness.state_dir / "ledger.jsonl").mkdir()  # a folder where the file should be
    harness.json("GET", SUMMARY, summary_body())
    with caplog.at_level(logging.WARNING, logger="rentometer_local_mcp"):
        result = await summary(harness)
    assert result["state"] == "ok" and result["cost"]["charged_this_call"] == 1
    assert harness.journal()["spent"]["quickview"] == 1, "the journal is the authority"
    assert any("ledger could not be written" in record.message for record in caplog.records)


async def test_a_linked_ledger_is_never_followed(harness: Harness, tmp_path: Path) -> None:
    harness.state_dir.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("untouched")
    (harness.state_dir / "ledger.jsonl").symlink_to(elsewhere)
    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness))["state"] == "ok"
    assert elsewhere.read_text() == "untouched"


async def test_the_cost_tool_sums_the_ledger_by_day(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness, street(1))
    harness.json("GET", SUMMARY, error_body("No."), status=404)
    await summary(harness, street(2))
    harness.clock.advance(days=1)
    harness.restart()
    harness.on("GET", SUMMARY, time_out)
    await summary(harness, street(3))

    data = (await harness.call("rentometer_get_costs"))["data"]
    assert data["history"]["days"] == [
        {"day": "2026-03-11", "quickview": {"charged": 0, "unknown": 1, "refused": 0}},
        {"day": "2026-03-10", "quickview": {"charged": 1, "unknown": 0, "refused": 1}},
    ]
    assert "ledger.jsonl" in data["history"]["what_it_is"]
    (open_item,) = data["open_items"]
    assert open_item == {
        "pool": "quickview",
        "credits": 1,
        "state": "unknown",
        "since": "2026-03-11T15:00:00Z",
        "stops_counting_at": "2026-03-12T15:00:00Z",
        "kind": "lookup",
        "tool": "rentometer_get_rent_summary",
    }

    # Eight days on, the week's view is empty again. The file still has the lines.
    harness.clock.advance(days=8)
    harness.restart()
    later = (await harness.call("rentometer_get_costs"))["data"]
    assert later["history"]["days"] == [] and later["open_items"] == []
    assert len(ledger(harness)) == 3


async def test_a_damaged_ledger_line_is_skipped_not_fatal(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    now = "2026-03-10T15:00:00Z"
    damaged = [
        '{"at": "not a time", "event": "charged"}',
        # Valid JSON of the wrong kind in every field the summary reads.
        json.dumps({"at": now, "event": "charged", "pool": ["quickview"], "charged": 1}),
        json.dumps({"at": now, "event": {"x": 1}, "pool": "quickview", "charged": 1}),
        json.dumps({"at": now, "event": "charged", "pool": "quickview", "charged": "9"}),
        json.dumps({"at": now, "event": "charged", "pool": "quickview", "charged": True}),
        json.dumps({"at": now, "event": "charged", "pool": "quickview", "charged": -4}),
        json.dumps({"at": now, "event": "made_up", "pool": "quickview", "charged": 5}),
        json.dumps({"at": now, "event": "unknown", "pool": "quickview", "id": [], "credits": []}),
        json.dumps([now, "charged", "quickview", 1]),
        # Nested deeper than the parser will follow.
        "[" * 200_000,
        "{half a line",
    ]
    with (harness.state_dir / "ledger.jsonl").open("a") as handle:
        handle.write("\n".join(damaged))
    data = (await harness.call("rentometer_get_costs"))["data"]
    assert data["history"]["days"] == [
        {"day": "2026-03-10", "quickview": {"charged": 1, "unknown": 0, "refused": 0}}
    ]


async def test_an_unknown_outcome_that_is_later_confirmed_is_counted_once(harness: Harness) -> None:
    """A report request whose answer was lost, then seen to exist by a status
    poll: the week's view shows that credit as charged, not as both."""
    harness.on("GET", "/api/v1/request_pro_report", httpx.Response(504, text="gateway timeout"))
    lost = await harness.call("rentometer_request_pro_report", token="TOKEN123")
    assert lost["state"] == "unknown"
    before = (await harness.call("rentometer_get_costs"))["data"]["history"]["days"]
    assert before == [
        {"day": "2026-03-10", "pro_report": {"charged": 0, "unknown": 1, "refused": 0}}
    ]

    harness.clock.advance(seconds=10)
    harness.json("GET", "/api/v1/pro_report_status", {"status": "ready"}, status=303)
    await harness.call("rentometer_get_pro_report_status", token="TOKEN123")
    after = (await harness.call("rentometer_get_costs"))["data"]["history"]["days"]
    assert after == [
        {"day": "2026-03-10", "pro_report": {"charged": 1, "unknown": 0, "refused": 0}}
    ]
    assert [row["event"] for row in ledger(harness)] == ["unknown", "confirmed"]


async def test_a_line_cut_short_does_not_swallow_the_next_one(harness: Harness) -> None:
    """A full disk or a power loss can leave half a line. The next call's
    line must still start on a line of its own."""
    harness.json("GET", SUMMARY, summary_body())
    for number in (1, 2):
        await summary(harness, street(number))
    path = harness.state_dir / "ledger.jsonl"
    whole = path.read_bytes()
    path.write_bytes(whole[: len(whole) - 40])  # the second line loses its end
    await summary(harness, street(3))

    assert harness.journal()["spent"]["quickview"] == 3
    rows = ledger_lines(harness)
    assert len(rows) == 3 and rows[2].startswith("{") and rows[2].endswith("}")
    history = (await harness.call("rentometer_get_costs"))["data"]["history"]["days"]
    # The torn line is lost, as it must be. The one after it is not.
    assert history == [
        {"day": "2026-03-10", "quickview": {"charged": 2, "unknown": 0, "refused": 0}}
    ]


async def test_a_ledger_moved_aside_during_a_read_is_read_again(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cost tool reads the two ledger files without the lock. If a paid
    call moves the newer one aside between the two reads, every line in it
    would be in neither. The read is then done once more."""
    harness.json("GET", SUMMARY, summary_body())
    for number in (1, 2):
        await summary(harness, street(number))
    current = harness.state_dir / "ledger.jsonl"
    older = harness.state_dir / "ledger.1.jsonl"
    real_open = os.open
    moved = False

    def open_with_a_move_in_between(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        nonlocal moved
        if not moved and Path(path) == current and not flags & os.O_APPEND:
            # The reader has just looked for the older file and found none.
            moved = True
            os.replace(current, older)
            row = json.loads(older.read_text().splitlines()[0])
            current.write_text(json.dumps({**row, "id": 99}) + "\n")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(journal_module.os, "open", open_with_a_move_in_between)
    days = (await harness.call("rentometer_get_costs"))["data"]["history"]["days"]
    assert moved
    assert days == [{"day": "2026-03-10", "quickview": {"charged": 3, "unknown": 0, "refused": 0}}]


async def test_with_no_cap_the_cost_tool_has_no_ledger_to_read(make_harness) -> None:
    h = make_harness({})
    data = (await h.call("rentometer_get_costs"))["data"]
    assert "history" not in data and "open_items" not in data
    assert not h.state_dir.exists()


# ----------------------------------------------------- the unknown-outcome pause


async def test_three_unknown_outcomes_pause_the_credit_type(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.on("GET", SUMMARY, httpx.Response(503, text="<html>unavailable</html>"))
    with caplog.at_level(logging.WARNING, logger="rentometer_local_mcp"):
        for number in (1, 2, 3):
            assert (await summary(harness, street(number)))["state"] == "unknown"
        fourth = await summary(harness, street(4))
        fifth = await summary(harness, street(5))

    assert len(harness.sent(SUMMARY)) == 3, "the cap is 5; without the pause all 5 would go out"
    for refused in (fourth, fifth):
        assert refused["error"]["code"] == "paused_after_unknown_outcomes"
        assert refused["state"] == "refused" and refused["cost"]["charged_this_call"] == 0
        assert "2026-03-11T15:00:00Z" in refused["error"]["message"]
        assert [hold["state"] for hold in refused["data"]["holds"]] == ["unknown"] * 3
    quote = await summary(harness, street(6), quote_only=True)
    assert "paused until 2026-03-11T15:00:00Z" in quote["summary"]

    # Each unknown outcome is logged; the tripped pause once, not once per call.
    unknown = [r for r in caplog.records if "outcome unknown" in r.message]
    tripped = [r for r in caplog.records if "refused: unknown outcomes" in r.message]
    assert len(unknown) == 3 and len(tripped) == 1
    assert all(CANARY_KEY not in r.getMessage() for r in caplog.records)

    # Another credit type is not paused by this one.
    harness.json("GET", "/api/v1/nearby_comps", {"nearby_properties": [], "count": 0})
    comps = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    assert comps["cost"]["charged_this_call"] == 1

    # The cost tool says so too: "left" alone would read as open for business.
    pool = (await harness.call("rentometer_get_costs"))["data"]["pools"]["quickview"]
    assert pool["today"]["left"] == 2
    assert pool["paused"] == {
        "until": "2026-03-11T15:00:00Z",
        "why": "3 calls have unknown outcomes",
    }
    premium = (await harness.call("rentometer_get_costs"))["data"]["pools"]["premium"]
    assert "paused" not in premium

    # One second before the time the message names, still paused. At it, open.
    harness.clock.advance(hours=23, minutes=59, seconds=59)
    harness.restart()
    harness.json("GET", SUMMARY, summary_body())
    early = await summary(harness, street(4))
    assert early["error"]["code"] == "paused_after_unknown_outcomes"
    harness.clock.advance(seconds=1)
    harness.restart()
    assert (await summary(harness, street(4)))["state"] == "ok"


async def test_a_quote_and_the_call_after_it_agree_about_the_pause(harness: Harness) -> None:
    """Two unknown outcomes, and a third call that died mid-flight. The next
    paid call will count the dead one as unknown and refuse. A quote reads
    without the lock, where that call still looks pending: it must not
    promise what the call will not deliver."""
    harness.on("GET", SUMMARY, time_out)
    for number in (1, 2):
        await summary(harness, street(number))
    fp = harness.runtime.fingerprint("a call that died")
    assert harness.runtime.journal is not None
    async with harness.runtime.journal.locked() as txn:
        txn.reserve(CreditType.QUICKVIEW, 1, fp, "lookup", tool="some_tool")
        # While a call really is in flight (the lock is held), its intent is
        # not an unknown outcome, and a quote doesn't count it as one.
        during = await summary(harness, street(3), quote_only=True)
        assert "A fresh call would spend 1 QuickView credit" in during["summary"]
        pool = (await harness.call("rentometer_get_costs"))["data"]["pools"]["quickview"]
        assert "paused" not in pool

    # The process died there: the intent is on disk, and nobody holds the lock.
    harness.restart()
    quote = await summary(harness, street(3), quote_only=True)
    assert "would be refused" in quote["summary"] and "paused until" in quote["summary"]
    pool = (await harness.call("rentometer_get_costs"))["data"]["pools"]["quickview"]
    assert pool["paused"]["why"] == "3 calls have unknown outcomes"
    harness.json("GET", SUMMARY, summary_body())
    called = await summary(harness, street(3))
    assert called["error"]["code"] == "paused_after_unknown_outcomes"
    assert len(harness.sent(SUMMARY)) == 2, "only the two that timed out ever left"
    # The quote took no lock that outlived it, and created nothing.
    assert sorted(p.name for p in harness.state_dir.iterdir()) == [
        "journal.json", "journal.lock", "ledger.jsonl",
    ]  # fmt: skip


async def test_two_unknown_outcomes_do_not_pause(harness: Harness) -> None:
    harness.on("GET", SUMMARY, time_out)
    for number in (1, 2):
        await summary(harness, street(number))
    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness, street(3)))["state"] == "ok"


# ------------------------------------------------------- holds that are named


async def test_a_cap_held_by_a_batch_says_so_and_names_the_batch(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "3", "RENTOMETER_MAX_BATCH_SIZE": "3"})
    h.json(
        "POST",
        BATCH,
        {"batch_id": "BATCH-abc123", "status": "pending", "properties_count": 3},
        status=202,
    )
    await h.call(
        "rentometer_submit_batch",
        properties=[{"address": street(n), "bedrooms": 2} for n in (1, 2, 3)],
        expected_credits=3,
    )
    # Two days later, in a new process, nothing was spent and the cap is full.
    h.clock.advance(days=2)
    h.restart()
    refused = await summary(h)
    assert refused["error"]["code"] == "daily_cap_reached"
    message = refused["error"]["message"]
    assert "has 0 left" in message
    assert "3 credits held by batch BATCH-abc123 since 2026-03-10T15:00:00Z" in message
    assert "rentometer_get_batch" in message
    assert refused["data"]["holds"] == [
        {
            "credits": 3,
            "state": "queued",
            "since": "2026-03-10T15:00:00Z",
            "kind": "batch",
            "tool": "rentometer_submit_batch",
            "batch_id": "BATCH-abc123",
        }
    ]
    assert refused["cost"]["today"] == {"cap": 3, "spent": 0, "held": 3, "unknown": 0, "left": 0}
    (open_item,) = (await h.call("rentometer_get_costs"))["data"]["open_items"]
    assert open_item["batch_id"] == "BATCH-abc123" and open_item["pool"] == "quickview"
    assert h.sent(SUMMARY) == []


async def test_a_cap_reached_by_spending_alone_names_no_hold(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    h.json("GET", SUMMARY, summary_body())
    await summary(h, street(1))
    refused = await summary(h, street(2))
    assert refused["error"]["code"] == "daily_cap_reached"
    assert "without a charge" not in refused["error"]["message"]
    assert "data" not in refused


async def test_closing_the_state_folder_stops_every_paid_call_and_reopening_resumes(
    harness: Harness,
) -> None:
    """The stop switch the README names. Nothing is lost while it is on."""
    if os.geteuid() == 0:
        pytest.skip("root ignores folder permissions")
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness, street(1))
    harness.state_dir.chmod(0o000)
    try:
        stopped = await summary(harness, street(2))
        assert stopped["error"]["code"] == "journal_unavailable"
        assert stopped["cost"]["charged_this_call"] == 0 and len(harness.sent(SUMMARY)) == 1
        # Free tools go on working, and say nothing they can't read.
        costs = await harness.call("rentometer_get_costs")
        assert costs["state"] == "ok" and "today" not in costs["data"]["pools"]["quickview"]
    finally:
        harness.state_dir.chmod(0o700)
    resumed = await summary(harness, street(2))
    assert resumed["cost"]["today"]["spent"] == 2, "the count from before the stop is intact"
