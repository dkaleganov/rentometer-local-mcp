"""Regressions for weaknesses an independent review demonstrated.

Each test here failed against the code as first written. They are kept apart
so the list of what was found, and that it stays fixed, is easy to read.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from rentometer_local_mcp import redaction
from rentometer_local_mcp.client import ApiResponse
from rentometer_local_mcp.costs import CreditType
from rentometer_local_mcp.downloads import SaveError, save_report
from rentometer_local_mcp.envelopes import provider_text
from rentometer_local_mcp.journal import MAX_LOOKUP_RECORDS, Journal
from rentometer_local_mcp.netpolicy import OPERATIONS
from rentometer_local_mcp.projection import ATLAS_FACTS, Stats, clean_text, clean_url, project
from rentometer_local_mcp.session import Session, StoredAnswer
from rentometer_local_mcp.settlement import Verdict, classify
from rentometer_local_mcp.validation import InputError, check_end_date, identity
from tests.conftest import ADDRESS, CANARY_KEY, Harness, summary_body

pytestmark = pytest.mark.anyio

QV = CreditType.QUICKVIEW
PDF = b"%PDF-1.7\n" + b"0" * 64 + b"\n%%EOF\n"


class Now:
    def __init__(self, moment: datetime) -> None:
        self.moment = moment

    def __call__(self) -> datetime:
        return self.moment


def ledger(root: Path, now: Now, *, cap: int = 1, window: int = 43_200) -> Journal:
    return Journal(root / "state", {QV: cap}, lookup_window_seconds=window, now=now)


# ------------------------------------------------------------------- journal


async def test_an_unknown_counts_for_the_whole_day_it_may_have_been_charged(tmp_path: Path) -> None:
    now = Now(datetime(2026, 1, 1, 23, 59, 58, tzinfo=UTC))
    j = ledger(tmp_path, now)
    async with j.locked() as txn:
        item = txn.reserve(QV, 1, "first", "lookup")
        now.moment += timedelta(seconds=6)  # the call straddles midnight
        txn.mark_unknown(item)
    now.moment = datetime(2026, 1, 2, 23, 59, 59, tzinfo=UTC)
    assert j.peek(QV).left == 0, "still counted at the end of the day it may have posted"
    now.moment += timedelta(seconds=10)
    assert j.peek(QV).left == 1


async def test_a_crashed_call_is_unknown_for_a_day_from_when_it_was_found(tmp_path: Path) -> None:
    now = Now(datetime(2026, 1, 1, 10, 0, tzinfo=UTC))
    j = ledger(tmp_path, now)
    async with j.locked() as txn:
        txn.reserve(QV, 1, "crashed", "lookup")
    now.moment += timedelta(hours=30)
    async with j.locked() as txn:
        assert txn.view(QV).unknown == 1, "found late, and still counted"
    now.moment += timedelta(hours=23)
    assert j.peek(QV).unknown == 1
    now.moment += timedelta(hours=2)
    assert j.peek(QV).unknown == 0


async def test_the_day_is_utc_whatever_zone_a_process_runs_in(tmp_path: Path) -> None:
    instant = datetime(2026, 1, 3, 0, 10, tzinfo=UTC)
    west = Now(instant.astimezone(timezone(timedelta(hours=-8))))
    east = Now(instant.astimezone(timezone(timedelta(hours=9))))
    async with ledger(tmp_path, west).locked() as txn:
        txn.commit(txn.reserve(QV, 1, "one", "lookup"))
    other = ledger(tmp_path, east)
    assert other.peek(QV).left == 0, "two processes in two zones share one day"
    record = json.loads((tmp_path / "state" / "journal.json").read_text())
    assert record["day"] == "2026-01-03"


async def test_a_queued_batch_keeps_its_hold_until_it_settles(tmp_path: Path) -> None:
    now = Now(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    j = ledger(tmp_path, now)
    async with j.locked() as txn:
        txn.queue(txn.reserve(QV, 1, "old", "batch"), "Job1")
    now.moment += timedelta(days=8)
    assert j.peek_queued_batch("Job1") and j.peek(QV).left == 0
    async with j.locked() as txn:
        item = txn.queued_batch("Job1")
        assert item is not None
        txn.settle_batch(item, 1)
    assert j.peek(QV).spent == 1


async def test_an_earlier_batch_stays_readable_after_the_same_rows_are_sent_again(
    tmp_path: Path,
) -> None:
    now = Now(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    j = ledger(tmp_path, now, cap=5)
    async with j.locked() as txn:
        first = txn.reserve(QV, 1, "same", "batch")
        txn.queue(first, "First")
        txn.settle_batch(first, 1)
    now.moment += timedelta(hours=25)
    async with j.locked() as txn:
        txn.queue(txn.reserve(QV, 1, "same", "batch"), "Second")
    assert j.peek_knows_batch("First") and j.peek_knows_batch("Second")


async def test_lookup_records_are_bounded_so_the_journal_stays_readable(tmp_path: Path) -> None:
    now = Now(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    j = ledger(tmp_path, now, cap=100_000)
    async with j.locked() as txn:
        from rentometer_local_mcp.journal import RecentJob, _utc_text

        txn._state.recent = [
            RecentJob(fp=f"{n:032x}", kind="lookup", at=_utc_text(now.moment), credits=1, charged=1)
            for n in range(MAX_LOOKUP_RECORDS + 2_000)
        ]
        txn._save()
    async with j.locked() as txn:
        assert len(txn._state.recent) == MAX_LOOKUP_RECORDS
    assert j.peek(QV).cap == 100_000, "and the reader accepts what the writer wrote"


async def test_one_process_with_memory_off_does_not_erase_anothers_protection(
    tmp_path: Path,
) -> None:
    now = Now(datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    keeps = ledger(tmp_path, now, cap=3)
    async with keeps.locked() as txn:
        txn.commit(txn.reserve(QV, 1, "recent", "lookup"))
    async with ledger(tmp_path, now, cap=3, window=0).locked():
        pass
    assert keeps.peek_blocked("recent", "lookup") is not None


def test_a_finished_batch_stays_in_memory_even_with_lookup_memory_off() -> None:
    session = Session(ttl_seconds=0)
    session.remember("batch:done", StoredAnswer({"status": "completed"}, "then"), forever=True)
    assert session.recall("batch:done") is not None
    session.remember("lookup", StoredAnswer({}, "then"))
    assert session.recall("lookup") is None


# ------------------------------------------------------------------ identity


def test_identifiers_are_compared_exactly_and_bounds_are_not_rounded() -> None:
    assert identity("pro_report", "AbCdEf") != identity("pro_report", "aBcDeF")
    assert identity("atlas_screener", {"min": 0.0123451}) != identity(
        "atlas_screener", {"min": 0.0123452}
    )
    assert identity("summary", {"address": "1 Main St", "slug": "A"}) != identity(
        "summary", {"address": "1 Main St", "slug": "a"}
    )
    assert identity("summary", {"address": " 1  MAIN st "}) == identity(
        "summary", {"address": "1 main st"}
    )
    assert identity("summary", {"bedrooms": 3.0}) == identity("summary", {"bedrooms": 3})


def test_a_historical_date_must_be_within_five_years() -> None:
    today = date(2026, 1, 1)
    assert check_end_date("2021-06-30", today=today) == "2021-06-30"
    with pytest.raises(InputError):
        check_end_date("2000-01-01", today=today)


async def test_a_different_view_of_one_answer_is_not_a_new_purchase(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/atlas/facts",
        {
            "area": {"slug": "springfield-il"},
            "facts": {"acs": {"median_household_income": 61000}},
            "sources": {
                "acs": {
                    "name": "Census ACS",
                    "vintage": "2019-2023",
                    "metrics": [{"key": "median_household_income", "label": "Income"}],
                }
            },
            "credits_remaining": 498,
        },
    )
    brief = {"acs": {"name": "Census ACS", "vintage": "2019-2023"}}
    plain = await harness.call("rentometer_get_area_facts", slug="springfield-il")
    detailed = await harness.call(
        "rentometer_get_area_facts", slug="springfield-il", include_sources=True
    )
    assert plain["data"]["sources"] == brief
    assert detailed["data"]["sources"]["acs"]["metrics"][0]["label"] == "Income"
    assert detailed["cost"]["charged_this_call"] == 0
    assert len(harness.sent("/api/v1/atlas/facts")) == 1
    again = await harness.call("rentometer_get_area_facts", slug="springfield-il")
    assert again["data"]["sources"] == brief, "the stored answer was altered by the earlier view"


async def test_tokens_that_differ_only_in_case_are_different_searches(harness: Harness) -> None:
    harness.json(
        "GET", "/api/v1/nearby_comps", {"nearby_properties": [], "count": 0, "credits_remaining": 9}
    )
    await harness.call("rentometer_list_nearby_comps", token="TokenAbc")
    await harness.call("rentometer_list_nearby_comps", token="tokenABC")
    assert len(harness.sent("/api/v1/nearby_comps")) == 2


# -------------------------------------------------------------------- reports


async def test_a_report_seen_to_exist_cannot_be_requested_again(harness: Harness) -> None:
    harness.on("GET", "/api/v1/pro_report_status", httpx.Response(303))
    ready = await harness.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert ready["state"] == "ready"
    refused = await harness.call("rentometer_request_pro_report", token="TOKEN123")
    assert refused["error"]["code"] == "blocked_recent"
    assert harness.sent("/api/v1/request_pro_report") == []


# ----------------------------------------------------------------- settlement


def answer(status: int, body: object) -> ApiResponse:
    return ApiResponse(status, json.dumps(body).encode(), "application/json", None, None, None)


@pytest.mark.parametrize(
    ("operation", "status", "body"),
    [
        ("summary", 422, {"errors": [], "mean": 12}),
        ("summary", 422, {"errors": ["no"], "median": 1400}),
        ("batch_submit", 422, {"error_type": "", "batch_id": "JobA"}),
        ("batch_submit", 422, {"errors": ["bad row"], "batch_id": "JobA"}),
        ("summary", 429, {"median": 42}),
        ("summary", 200, {"median": {}}),
        ("summary", 200, {"mean": 1, "errors": ["but also this"]}),
        ("atlas_screener", 200, {"error": "failed"}),
        ("atlas_screener", 200, {"message": "hello"}),
        ("auth", 200, {"authorized": False}),
        ("pro_report_request", 202, {"status": "failed"}),
        ("pro_report_status", 202, {"errors": ["failed"]}),
        ("pro_report_status", 303, {"errors": ["failed"]}),
        ("pro_report_status", 400, {"errors": ["bad token"], "status": "x"}),
    ],
)
def test_a_reply_that_contradicts_itself_settles_nothing(
    operation: str, status: int, body: dict
) -> None:
    assert classify(OPERATIONS[operation], answer(status, body)).verdict is Verdict.UNKNOWN


def test_plain_replies_still_settle() -> None:
    assert (
        classify(OPERATIONS["summary"], answer(422, {"errors": ["no comps"]})).verdict
        is Verdict.REFUSED
    )
    assert (
        classify(OPERATIONS["summary"], answer(429, {"errors": ["slow down"]})).verdict
        is Verdict.RATE_LIMITED
    )
    assert (
        classify(OPERATIONS["summary"], answer(200, {"median": 1400, "errors": []})).verdict
        is Verdict.SUCCESS
    )
    assert (
        classify(
            OPERATIONS["pro_report_request"], answer(202, {"status": "added to queue"})
        ).verdict
        is Verdict.SUCCESS
    )
    assert (
        classify(OPERATIONS["pro_report_pdf"], answer(404, {"errors": ["not ready"]})).verdict
        is Verdict.REFUSED
    )


# --------------------------------------------------------------------- quotes


async def test_a_quote_says_so_when_the_pool_is_paused(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    h.json("GET", "/api/v1/summary", {"errors": ["Address not found."]}, status=404)
    for number in range(5):
        await h.call(
            "rentometer_get_rent_summary",
            address=f"{number} Nowhere Road, Springfield, IL",
            bedrooms=1,
        )
    quote = await h.call(
        "rentometer_get_rent_summary",
        address="9 Nowhere Road, Springfield, IL",
        bedrooms=1,
        quote_only=True,
    )
    assert quote["state"] == "quote" and "would be refused" in quote["summary"]
    assert "paused" in quote["summary"]


# ---------------------------------------------------------------- the key


async def test_a_key_pasted_into_an_argument_is_never_sent(harness: Harness) -> None:
    harness.json("GET", "/api/v1/atlas/search", {"results": []})
    harness.json("GET", "/api/v1/summary", summary_body())
    for tool, arguments in (
        ("rentometer_search_areas", {"query": f"near {CANARY_KEY}"}),
        (
            "rentometer_get_rent_summary",
            {"address": f"{CANARY_KEY}, Springfield, IL", "bedrooms": 2},
        ),
    ):
        result = await harness.call(tool, **arguments)
        assert result["error"]["code"] == "refused_by_policy"
        assert CANARY_KEY not in result["_text"]
    assert harness.requests == []
    view = (await harness.call("rentometer_get_costs"))["data"]["pools"]["quickview"]["today"]
    assert view["spent"] == 0 and view["held"] == 0 and view["unknown"] == 0


async def test_a_key_in_a_batch_row_is_never_sent(harness: Harness) -> None:
    harness.json(
        "POST", "/api/v1/batch_summary", {"batch_id": "B1", "properties_count": 1}, status=202
    )
    result = await harness.call(
        "rentometer_submit_batch",
        properties=[{"address": f"{CANARY_KEY} Road, Springfield, IL", "bedrooms": 1}],
        expected_credits=1,
    )
    assert result["error"]["code"] == "refused_by_policy" and harness.requests == []


async def test_a_batch_id_that_carries_the_key_is_never_written(harness: Harness) -> None:
    harness.json(
        "POST", "/api/v1/batch_summary", {"batch_id": CANARY_KEY, "properties_count": 1}, status=202
    )
    await harness.call(
        "rentometer_submit_batch",
        properties=[{"address": ADDRESS, "bedrooms": 1}],
        expected_credits=1,
    )
    assert CANARY_KEY.encode() not in harness.journal_bytes()
    assert harness.journal()["open"][0]["state"] == "unknown"


# ---------------------------------------------------------------- projection


def test_identity_and_credential_names_are_caught_in_any_spelling() -> None:
    raw = {
        "facts": {
            "acs": {
                "median_household_income": 61000,
                "userId": 12,
                "accountEmail": "fake@example.invalid",
                "keyPrefix": "abcdef",
                "API-Key": "x",
                "authToken": "y",
                "relatedLinks": ["z"],
                "inherited_from": {"geoid": "17167"},
            }
        }
    }
    stats = Stats()
    projected = project(raw, ATLAS_FACTS, stats)
    assert projected == {
        "facts": {"acs": {"median_household_income": 61000, "inherited_from": {"geoid": "17167"}}}
    }
    assert stats.omitted_fields == 6


def test_signed_urls_lose_their_signing_parameters() -> None:
    stats = Stats()
    assert clean_url(
        "https://files.example/r.pdf?Signature=abc&Expires=9&X-Amz-Credential=k&page=2", stats
    ) == ("https://files.example/r.pdf?page=2")
    assert clean_url(
        "https://data.census.gov/table?g=050XX00US17167&tid=ACSDT5Y2023.B25090", stats
    ) == ("https://data.census.gov/table?g=050XX00US17167&tid=ACSDT5Y2023.B25090")


def test_more_invisible_characters_are_escaped() -> None:
    assert (
        clean_text("a\u061cb\u00adc\u180ed\ufff9e", Stats()) == "a\\u061cb\\u00adc\\u180ed\\ufff9e"
    )


async def test_the_key_prefix_is_removed_wherever_it_stands_alone(harness: Harness) -> None:
    prefix = CANARY_KEY[:6]
    harness.json(
        "GET", "/api/v1/summary", summary_body(baths=f"id={prefix}", building_type=f"({prefix})")
    )
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert prefix not in result["_text"]
    assert result["data"]["baths"] == "id=[redacted]"


def test_relayed_errors_lose_short_and_numeric_inputs_too() -> None:
    assert provider_text(["bad XY here"], ["XY"]) == ["bad [your input] here"]
    assert provider_text(["latitude 12.3456 is out of range"], ["12.3456"]) == [
        "latitude [your input] is out of range"
    ]
    assert provider_text(["HTTP 422: value 2 rejected"], ["2"]) == ["HTTP 422: value 2 rejected"], (
        "a one-character value is not scrubbed out of every number"
    )


def test_a_signed_parameter_is_caught_when_its_underscore_is_encoded() -> None:
    text = redaction.redact("see https://example.invalid/?auth%5Fkey=abc123&x=1 and api%5fkey=zzz")
    assert "abc123" not in text and "zzz" not in text and "x=1" in text


async def test_redaction_never_breaks_a_result(harness: Harness) -> None:
    harness.json(
        "GET", "/api/v1/summary", summary_body(building_type='auth_key=sample" and \\ more')
    )
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert result["state"] == "ok", "the result parsed, so the redactor left valid JSON"
    assert "sample" not in result["data"]["building_type"]


# ------------------------------------------------------------------ the PDF


def test_a_report_folder_whose_parent_was_swapped_is_refused(tmp_path: Path) -> None:
    parent, elsewhere = tmp_path / "parent", tmp_path / "elsewhere"
    for base in (parent, elsewhere):
        (base / "reports").mkdir(parents=True)
    folder = (parent / "reports").resolve(strict=True)
    parent.rename(tmp_path / "original")
    parent.symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(SaveError):
        save_report(folder, "TOKEN123", PDF)
    assert list((elsewhere / "reports").iterdir()) == []
