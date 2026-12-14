"""Regressions for what a second independent review demonstrated.

Each test here failed against the code before the fix it names. They are kept
apart, like ``test_hardening.py``, so what was found and that it stays fixed
is easy to read.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from rentometer_local_mcp import redaction, server
from rentometer_local_mcp.client import ApiResponse
from rentometer_local_mcp.costs import PRICES, TOOL_COSTS, CreditType, cost_of
from rentometer_local_mcp.envelopes import Cost, Envelope, Source, provider_text, to_result
from rentometer_local_mcp.journal import Journal, JournalError
from rentometer_local_mcp.netpolicy import OPERATIONS
from rentometer_local_mcp.projection import (
    ATLAS_FACTS,
    BATCH_STATUS,
    SUMMARY,
    Stats,
    denied_name,
    project,
)
from rentometer_local_mcp.settlement import Verdict, classify
from tests.conftest import ADDRESS, CANARY_KEY, Harness, comps_body, error_body, summary_body

pytestmark = pytest.mark.anyio

ROOT = Path(__file__).parent.parent
PREFIX = CANARY_KEY[:6]

SUMMARY_PATH = "/api/v1/summary"
COMPS = "/api/v1/nearby_comps"
RENTS = "/api/v1/property_rents"
BATCH = "/api/v1/batch_summary"
REPORT = "/api/v1/request_pro_report"
STATUS = "/api/v1/pro_report_status"
FACTS = "/api/v1/atlas/facts"
RANKINGS = "/api/v1/atlas/rankings"
SCREENER = "/api/v1/atlas/screener"

RULES = [{"metric": "acs.median_household_income", "min": 50_000}]


def answer(status: int, body: object) -> ApiResponse:
    return ApiResponse(status, json.dumps(body).encode(), "application/json", None, None, None)


def full_row(n: int) -> dict[str, Any]:
    """One batch result as Rentometer documents it, with every optional block."""
    return {
        "input": {"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2},
        "status": "ok",
        "summary": summary_body(
            area={"slug": "springfield-il", "name": "Springfield", "area_type": "place"},
            atlas=[{"slug": f"area-{i}", "name": f"Area {i}"} for i in range(8)],
            facts={f"fact_{i}": {"value": i, "label": f"Fact {i}"} for i in range(12)},
        ),
    }


# -------------------------------------------------- the screener's refusals


@pytest.mark.parametrize("status", [400, 401, 402, 403, 404, 422])
def test_a_screen_rentometer_refuses_is_a_refusal(status: int) -> None:
    # Rentometer's error body holds lists (errors, links). They are not rows.
    body = {**error_body("Unknown metric."), "links": [{"rel": "docs", "href": "/developers"}]}
    assert classify(OPERATIONS["atlas_screener"], answer(status, body)).verdict is Verdict.REFUSED


def test_a_rate_limited_screen_is_rate_limited() -> None:
    limited = classify(OPERATIONS["atlas_screener"], answer(429, error_body("Slow down.")))
    assert limited.verdict is Verdict.RATE_LIMITED


async def test_refused_screens_cost_nothing_and_a_rate_limit_starts_the_pause(
    harness: Harness,
) -> None:
    harness.json("POST", SCREENER, error_body("Unknown metric."), status=422)
    refused = await harness.call("rentometer_screen_areas", area_type="city", filters=RULES)
    assert refused["error"]["code"] == "unprocessable"
    assert refused["cost"]["charged_this_call"] == 0
    assert refused["cost"]["today"]["unknown"] == 0 and refused["cost"]["today"]["left"] == 5

    harness.on(
        "POST",
        SCREENER,
        httpx.Response(429, json=error_body("Slow."), headers={"Retry-After": "40"}),
    )
    limited = await harness.call("rentometer_screen_areas", area_type="county", filters=RULES)
    assert limited["error"]["code"] == "rate_limited"
    sent = len(harness.sent(SCREENER))
    again = await harness.call("rentometer_screen_areas", area_type="state", filters=RULES)
    assert again["error"]["code"] == "rate_limited"
    assert len(harness.sent(SCREENER)) == sent, "nothing goes out during the pause"


# ------------------------------------------- two copies of one lookup at once


async def test_two_copies_of_one_lookup_cost_one_credit_and_neither_is_refused(
    harness: Harness,
) -> None:
    sent: list[httpx.Request] = []

    async def slow(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        await anyio.sleep(0.2)
        return httpx.Response(200, json=summary_body())

    harness.runtime.client._transport = httpx.MockTransport(slow)
    results: dict[str, dict[str, Any]] = {}

    async def call(name: str) -> None:
        results[name] = await harness.call(
            "rentometer_get_rent_summary", address=ADDRESS, bedrooms=2
        )

    async with anyio.create_task_group() as group:
        group.start_soon(call, "first")
        await anyio.sleep(0.05)
        group.start_soon(call, "second")

    assert len(sent) == 1
    assert results["first"]["cost"]["charged_this_call"] == 1
    # The second copy gets the first one's answer. It is not told to buy again.
    assert results["second"]["state"] == "ok" and "error" not in results["second"]
    assert results["second"]["cost"]["charged_this_call"] == 0
    assert results["second"]["data"]["median"] == 1400


# ----------------------------------------------------- the key and its prefix


async def test_the_keys_prefix_is_removed_from_relayed_error_text(harness: Harness) -> None:
    harness.json(
        "GET", SUMMARY_PATH, error_body(f"API key {PREFIX} is not authorized."), status=401
    )
    paid = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert paid["error"]["code"] == "not_authorized"
    assert PREFIX not in paid["_text"]

    harness.json("GET", "/api/v1/auth", error_body(f"Key {PREFIX}... is disabled."), status=401)
    free = await harness.call("rentometer_get_account")
    assert PREFIX not in free["_text"]


async def test_a_rate_limit_header_is_passed_on_only_in_its_documented_shape(
    harness: Harness,
) -> None:
    body = {"authorized": True, "user_tier": "pro"}
    harness.on(
        "GET",
        "/api/v1/auth",
        httpx.Response(
            200,
            json=body,
            headers={"X-RateLimit-Usage": f"key={PREFIX} minute=1/60", "X-RateLimit-Tier": "pro"},
        ),
    )
    odd = await harness.call("rentometer_get_account")
    assert "rate_limit_usage" not in odd["source"] and PREFIX not in odd["_text"]
    assert odd["source"]["rate_limit_tier"] == "pro"

    usage = "minute=4/60;hour=87/1000;day=412/10000"
    harness.on(
        "GET",
        "/api/v1/auth",
        httpx.Response(200, json=body, headers={"X-RateLimit-Usage": usage}),
    )
    plain = await harness.call("rentometer_get_account")
    assert plain["source"]["rate_limit_usage"] == usage


async def test_a_field_named_after_the_key_is_dropped(harness: Harness) -> None:
    harness.json(
        "GET",
        FACTS,
        {
            "area": {"slug": "a-city"},
            "facts": {"acs": {CANARY_KEY: 1, PREFIX: 2, "median_household_income": 61000}},
        },
    )
    facts = await harness.call("rentometer_get_area_facts", slug="a-city")
    assert facts["data"]["facts"] == {"acs": {"median_household_income": 61000}}
    assert CANARY_KEY not in facts["_text"] and PREFIX not in facts["_text"]
    assert facts["completeness"]["omitted_fields"] >= 2

    harness.json("GET", SUMMARY_PATH, summary_body(facts={CANARY_KEY: {"value": 1}}))
    summary = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert CANARY_KEY not in summary["_text"]


def test_the_last_pass_over_a_result_redacts_names_as_well_as_values() -> None:
    redaction.register_secret(CANARY_KEY)
    envelope = Envelope(
        state="ok",
        summary=f"the key is {CANARY_KEY}",
        cost=Cost(quoted_credits=0, charged_this_call=0, basis="free"),
        data={CANARY_KEY: "as a name", "plain": CANARY_KEY},
        source=Source(),
    )
    result = to_result(envelope)
    assert CANARY_KEY not in result.content[0].text
    assert CANARY_KEY not in json.dumps(result.structured_content)


async def test_a_batch_id_that_holds_the_key_never_reaches_the_journal(harness: Harness) -> None:
    # The row count is wrong as well, which used to record the id before checking it.
    harness.json("POST", BATCH, {"batch_id": CANARY_KEY, "properties_count": 7}, status=202)
    queued = await harness.call(
        "rentometer_submit_batch",
        properties=[
            {"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2} for n in (1, 2)
        ],
        expected_credits=2,
    )
    assert queued["cost"]["today"]["unknown"] == 2
    assert CANARY_KEY.encode() not in harness.journal_bytes()
    assert CANARY_KEY not in queued["_text"]


# ----------------------------------------------- numbers that are not finite


@pytest.mark.parametrize("bound", [float("inf"), float("-inf"), float("nan")])
async def test_a_bound_that_is_not_finite_is_refused_and_reserves_nothing(
    harness: Harness, bound: float
) -> None:
    result = await harness.call(
        "rentometer_screen_areas",
        area_type="city",
        filters=[{"metric": "acs.median_household_income", "min": bound}],
    )
    assert "tool_error" in result and "inf" not in result["tool_error"].lower()
    assert harness.sent() == []
    assert harness.journal_bytes() == b"" or harness.journal()["open"] == []

    costs = await harness.call("rentometer_get_costs")
    assert costs["data"]["pools"]["quickview"]["today"]["unknown"] == 0


async def test_a_request_that_cant_be_built_is_never_reserved(harness: Harness) -> None:
    from rentometer_local_mcp.projection import ATLAS_SCREENER
    from rentometer_local_mcp.runtime import Call, Reply, Shaped

    call = Call(
        "rentometer_screen_areas",
        OPERATIONS["atlas_screener"],
        ATLAS_SCREENER,
        lambda data: Shaped(data=data),
        body={"area_type": "city", "filters": [{"metric": "acs.x", "min": float("inf")}]},
    )
    with pytest.raises(Reply) as refused:
        await harness.runtime.spend(
            call, pool=CreditType.QUICKVIEW, credits=1, fp="built-wrong", kind="lookup"
        )
    assert refused.value.envelope.error.code == "invalid_argument"
    assert harness.sent() == []
    # Nothing was sent, so nothing is held, unknown or blocked.
    assert harness.journal_bytes() == b"" or harness.journal()["open"] == []
    assert harness.runtime.journal.peek(CreditType.QUICKVIEW).left == 5


async def test_a_number_in_an_answer_that_is_not_finite_is_dropped_and_counted(
    harness: Harness,
) -> None:
    raw = json.dumps(summary_body()).replace('"median": 1400', '"median": 1e999')
    assert "1e999" in raw
    harness.on(
        "GET",
        SUMMARY_PATH,
        httpx.Response(200, content=raw.encode(), headers={"content-type": "application/json"}),
    )
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert result["state"] == "ok" and result["data"]["mean"] == 1450.25
    assert "median" not in result["data"], "left out, not turned into null"
    assert result["completeness"]["omitted_fields"] >= 1


def test_projection_drops_a_number_that_is_not_finite() -> None:
    stats = Stats()
    kept = project({"mean": float("inf"), "median": float("nan"), "samples": 3}, SUMMARY, stats)
    assert kept == {"samples": 3} and stats.omitted_fields == 2


# ------------------------------------------------------- a large paid batch


def test_every_row_of_a_full_size_batch_survives_projection() -> None:
    body = {"batch_id": "B1", "status": "completed", "results": [full_row(n) for n in range(1000)]}
    stats = Stats()
    kept = project(body, BATCH_STATUS, stats)
    assert len(kept["results"]) == 1000
    assert kept["results"][999]["summary"]["median"] == 1400
    assert len(kept["results"][999]["summary"]["facts"]) == 12


def test_one_oversized_row_cant_take_the_rows_after_it() -> None:
    huge = full_row(0)
    huge["summary"]["facts"] = {f"fact_{i}": {"value": i} for i in range(40)}
    huge["summary"]["atlas"] = [{"slug": f"a{i}", "name": "x" * 10} for i in range(20)]
    body = {"batch_id": "B1", "status": "completed", "results": [huge, full_row(1), full_row(2)]}
    kept = project(body, BATCH_STATUS, Stats())
    assert [row["input"]["address"][:1] for row in kept["results"]] == ["0", "1", "2"]


async def test_every_row_of_a_large_batch_can_be_read(make_harness) -> None:
    h = make_harness(
        {"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1000", "RENTOMETER_MAX_BATCH_SIZE": "1000"}
    )
    count = 800
    h.json(
        "POST",
        BATCH,
        {"batch_id": "BIG-1", "status": "pending", "properties_count": count},
        status=202,
    )
    queued = await h.call(
        "rentometer_submit_batch",
        properties=[
            {"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2} for n in range(count)
        ],
        expected_credits=count,
    )
    assert queued["state"] == "queued"
    h.json(
        "GET",
        f"{BATCH}/BIG-1",
        {
            "batch_id": "BIG-1",
            "status": "completed",
            "total_requested": count,
            "total_successful": count,
            "total_failed": 0,
            "credits_charged": count,
            "results": [full_row(n) for n in range(count)],
        },
    )
    first = await h.call("rentometer_get_batch", batch_id="BIG-1")
    assert first["data"]["results_total"] == count
    last = await h.call("rentometer_get_batch", batch_id="BIG-1", offset=790, limit=50)
    assert last["data"]["results_returned"] == 10
    assert last["data"]["results"][-1]["input"]["address"].startswith("799 ")
    assert last["data"]["results"][-1]["summary"]["median"] == 1400


async def test_a_batch_that_lists_fewer_rows_than_it_charged_says_so(harness: Harness) -> None:
    harness.json(
        "POST", BATCH, {"batch_id": "B2", "status": "pending", "properties_count": 3}, status=202
    )
    await harness.call(
        "rentometer_submit_batch",
        properties=[
            {"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2} for n in range(3)
        ],
        expected_credits=3,
    )
    harness.json(
        "GET",
        f"{BATCH}/B2",
        {
            "batch_id": "B2",
            "status": "completed",
            "total_requested": 3,
            "credits_charged": 3,
            "results": [full_row(0)],
        },
    )
    polled = await harness.call("rentometer_get_batch", batch_id="B2")
    assert any("1 result rows for 3" in note for note in polled["completeness"]["notes"])


# --------------------------------------- names in maps that have no fixed list


@pytest.mark.parametrize(
    "name", ["account", "Account-ID", "owner", "uid", "login", "ip", "ip_address", "user", "phone"]
)
def test_identity_like_names_are_denied(name: str) -> None:
    assert denied_name(name)


@pytest.mark.parametrize(
    "name", ["median_household_income", "liquidity", "owner_occupied_pct", "zip", "name", "units"]
)
def test_ordinary_names_are_not(name: str) -> None:
    assert not denied_name(name)


def test_identity_like_names_are_dropped_from_an_areas_facts() -> None:
    stats = Stats()
    kept = project(
        {
            "facts": {
                "acs": {
                    "median_household_income": 61000,
                    "account": {"id": 424242, "name": "Pat Example"},
                    "owner": "Pat Example",
                    "uid": 424242,
                    "login": "pat",
                    "ip": "203.0.113.9",
                }
            }
        },
        ATLAS_FACTS,
        stats,
    )
    assert kept == {"facts": {"acs": {"median_household_income": 61000}}}
    assert stats.omitted_fields == 5


# ------------------------------------------------------ relayed error text


def test_a_relative_link_is_removed_from_relayed_error_text() -> None:
    says = provider_text(
        [
            "See /api/v1/nearby_comps?token=TOKEN123&page=2 for more",
            "Or /developers/api_docs.",
            "Try /pricing?plan=pro today",
        ],
        [],
    )
    assert says == ["See [link removed] for more", "Or [link removed]", "Try [link removed] today"]


def test_ordinary_slashes_in_error_text_are_left_alone() -> None:
    line = "Use a 1/2 bath and/or N/A, at $1,400/month."
    assert provider_text([line], []) == [line]


# ------------------------------------------------------------------- quotes


async def test_a_quote_during_a_pause_says_the_call_would_be_refused(harness: Harness) -> None:
    harness.on(
        "GET",
        SUMMARY_PATH,
        httpx.Response(429, json=error_body("Slow."), headers={"Retry-After": "40"}),
    )
    await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    quote = await harness.call(
        "rentometer_get_rent_summary", address=ADDRESS, bedrooms=3, quote_only=True
    )
    assert quote["state"] == "quote"
    assert "would be refused" in quote["summary"] and "pause" in quote["summary"]


PAID_CALLS: dict[str, dict[str, Any]] = {
    "rentometer_get_rent_summary": {"address": ADDRESS, "bedrooms": 2},
    "rentometer_get_area_facts": {"slug": "a-city"},
    "rentometer_rank_areas": {"area_type": "county", "metric": "acs.median_household_income"},
    "rentometer_screen_areas": {"area_type": "city", "filters": RULES},
    "rentometer_list_nearby_comps": {"address": ADDRESS, "bedrooms": 2},
    "rentometer_get_property_rents": {"address": ADDRESS},
    "rentometer_submit_batch": {
        "properties": [{"address": ADDRESS, "bedrooms": 2}],
        "expected_credits": 1,
    },
    "rentometer_request_pro_report": {"token": "TOKEN123"},
}


def test_the_quote_test_covers_every_paid_tool() -> None:
    assert set(PAID_CALLS) == {entry.tool for entry in TOOL_COSTS if entry.is_paid}


@pytest.mark.parametrize("tool", list(PAID_CALLS))
async def test_quote_only_never_sends_on_any_paid_tool(harness: Harness, tool: str) -> None:
    quote = await harness.call(tool, **PAID_CALLS[tool], quote_only=True)
    assert quote["state"] == "quote", quote
    assert quote["cost"]["charged_this_call"] == 0
    assert quote["cost"]["quoted_credits"] == cost_of(tool).credits
    assert harness.sent() == [], f"{tool} sent a request for a quote"
    assert harness.journal_bytes() == b"" or harness.journal()["open"] == []


# ------------------------------------------------ one request, one identity


async def test_two_names_for_one_kind_of_area_are_one_ranking(harness: Harness) -> None:
    harness.json("GET", RANKINGS, {"rankings": [{"rank": 1, "slug": "a-city", "value": 5}]})
    metric = "acs.median_household_income"
    first = await harness.call("rentometer_rank_areas", area_type="city", metric=metric)
    second = await harness.call("rentometer_rank_areas", area_type="place", metric=metric)
    assert first["cost"]["charged_this_call"] == 1
    assert second["cost"]["charged_this_call"] == 0
    assert len(harness.sent(RANKINGS)) == 1


async def test_the_same_rules_in_another_order_are_one_screen(harness: Harness) -> None:
    harness.json("POST", SCREENER, {"results": [{"slug": "a-city"}], "credits_remaining": 9})
    one = {"metric": "acs.median_household_income", "min": 50_000}
    two = {"metric": "acs.median_age", "max": 40}
    first = await harness.call("rentometer_screen_areas", area_type="city", filters=[one, two])
    second = await harness.call("rentometer_screen_areas", area_type="place", filters=[two, one])
    assert first["cost"]["charged_this_call"] == 1
    assert second["cost"]["charged_this_call"] == 0
    assert len(harness.sent(SCREENER)) == 1


# ------------------------------------- comps by token, across a restart


async def summary_then_comps(h: Harness) -> dict[str, Any]:
    h.json("GET", SUMMARY_PATH, summary_body())
    h.json("GET", COMPS, comps_body())
    await h.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    return await h.call("rentometer_list_nearby_comps", token="TOKEN123")


async def test_comps_by_token_are_the_same_call_after_a_restart(harness: Harness) -> None:
    bought = await summary_then_comps(harness)
    assert bought["cost"]["charged_this_call"] == 1

    harness.restart()
    again = await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert again["error"]["code"] == "blocked_recent"
    assert len(harness.sent(COMPS)) == 1

    refreshed = await harness.call("rentometer_list_nearby_comps", token="TOKEN123", refresh=True)
    assert refreshed["cost"]["charged_this_call"] == 1 and len(harness.sent(COMPS)) == 2


async def test_comps_by_token_are_the_same_call_in_a_second_process(
    harness: Harness, tmp_path: Path
) -> None:
    await summary_then_comps(harness)
    other = Harness(tmp_path)  # the same state folder, as a second AI client would have
    other.json("GET", COMPS, comps_body())
    again = await other.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert again["error"]["code"] == "blocked_recent"
    assert other.sent(COMPS) == []


async def test_an_unknown_comps_call_stays_blocked_after_a_restart(harness: Harness) -> None:
    harness.json("GET", SUMMARY_PATH, summary_body())
    harness.on("GET", COMPS, httpx.Response(200, content=b"<html>edge</html>"))
    await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    lost = await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert lost["state"] == "unknown"

    harness.restart()
    harness.json("GET", COMPS, comps_body())
    again = await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert again["error"]["code"] == "blocked_unknown"
    assert len(harness.sent(COMPS)) == 1, "the blocked call must not go out a second time"


async def test_comps_by_token_and_by_address_are_one_purchase(harness: Harness) -> None:
    await summary_then_comps(harness)
    by_address = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    assert by_address["cost"]["charged_this_call"] == 0
    assert len(harness.sent(COMPS)) == 1


async def test_comps_for_a_refreshed_summarys_new_token_are_bought_fresh(
    harness: Harness,
) -> None:
    # A token is one run of a search. Comps bought for an older run must not
    # be handed back as the answer for a newer one.
    harness.json("GET", SUMMARY_PATH, summary_body(token="TOKENOLD", samples=37))
    harness.json("GET", COMPS, comps_body(count=37))
    first = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    await harness.call("rentometer_list_nearby_comps", token=first["data"]["token"])

    harness.json("GET", SUMMARY_PATH, summary_body(token="TOKENNEW", samples=55))
    harness.json("GET", COMPS, comps_body(count=55))
    second = await harness.call(
        "rentometer_get_rent_summary", address=ADDRESS, bedrooms=2, refresh=True
    )
    comps = await harness.call("rentometer_list_nearby_comps", token=second["data"]["token"])

    assert comps["data"]["count"] == 55 and comps["cost"]["charged_this_call"] == 1
    assert [r.url.params.get("token") for r in harness.sent(COMPS)] == ["TOKENOLD", "TOKENNEW"]
    # The old token's comps are still their own answer.
    old = await harness.call("rentometer_list_nearby_comps", token="TOKENOLD")
    assert old["data"]["count"] == 37 and old["cost"]["charged_this_call"] == 0


async def test_an_unknown_comps_call_blocks_the_same_run_asked_by_address(
    harness: Harness,
) -> None:
    harness.json("GET", SUMMARY_PATH, summary_body())
    harness.on("GET", COMPS, httpx.Response(200, content=b"<html>edge</html>"))
    await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert (await harness.call("rentometer_list_nearby_comps", token="TOKEN123"))[
        "state"
    ] == "unknown"
    harness.json("GET", COMPS, comps_body())
    by_address = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    assert by_address["error"]["code"] == "blocked_unknown"
    assert len(harness.sent(COMPS)) == 1


async def test_comps_by_address_then_by_token_are_one_purchase(harness: Harness) -> None:
    harness.json("GET", SUMMARY_PATH, summary_body())
    harness.json("GET", COMPS, comps_body())
    await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    first = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    second = await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert first["cost"]["charged_this_call"] == 1 and second["cost"]["charged_this_call"] == 0
    assert len(harness.sent(COMPS)) == 1


async def test_a_journal_written_before_calls_had_other_names_still_loads(tmp_path: Path) -> None:
    j = Journal(tmp_path / "state", {CreditType.QUICKVIEW: 2}, lookup_window_seconds=43_200)
    async with j.locked() as txn:
        txn.reserve(CreditType.QUICKVIEW, 1, "plain", "lookup")
    path = tmp_path / "state" / "journal.json"
    data = json.loads(path.read_text())
    for item in data["open"]:
        del item["also"]
    path.write_text(json.dumps(data))
    assert j.peek(CreditType.QUICKVIEW).cap == 2
    assert j.peek_has_unknown("plain", "lookup")


# ------------------------------------------- controls no test used to prove


def test_main_installs_the_redacting_log_the_exception_hook_and_the_env_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Quiet:
        def run(self, transport: str) -> None:
            assert transport == "stdio"

    root = logging.getLogger()
    before = (sys.excepthook, list(root.handlers), root.level)
    monkeypatch.setenv("RENTOMETER_API_KEY", CANARY_KEY)
    monkeypatch.setattr(server, "build_server", lambda settings: (Quiet(), None, []))
    try:
        assert server.main() == 0
        assert sys.excepthook is redaction._redacting_excepthook
        formatters = [handler.formatter for handler in root.handlers]
        assert len(formatters) == 1
        assert isinstance(formatters[0], redaction.RedactingFormatter)
        assert redaction.redact(f"key {CANARY_KEY}") == f"key {redaction.PLACEHOLDER}"
    finally:
        sys.excepthook = before[0]
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in before[1]:
            root.addHandler(handler)
        root.setLevel(before[2])


@pytest.mark.parametrize("name", ["httpx", "httpcore"])
def test_the_http_librarys_own_logging_is_off(name: str) -> None:
    # At INFO httpx logs each request line, and a query string holds an address.
    import rentometer_local_mcp.client  # noqa: F401 - importing it is what silences them

    quiet = logging.getLogger(name)
    assert quiet.disabled is True and quiet.propagate is False


def test_setting_up_logging_silences_the_http_library_again() -> None:
    root = logging.getLogger()
    before = (list(root.handlers), root.level)
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).disabled = False
        logging.getLogger(name).propagate = True
    try:
        redaction.install_logging("INFO")
        for name in ("httpx", "httpcore"):
            assert logging.getLogger(name).disabled is True
            assert logging.getLogger(name).propagate is False
    finally:
        for handler in list(root.handlers):
            root.removeHandler(handler)
        for handler in before[0]:
            root.addHandler(handler)
        root.setLevel(before[1])


@pytest.mark.parametrize("name", ["journal.json", "journal.lock"])
async def test_a_journal_file_that_is_a_link_is_refused(tmp_path: Path, name: str) -> None:
    j = Journal(tmp_path / "state", {CreditType.QUICKVIEW: 2}, lookup_window_seconds=43_200)
    async with j.locked() as txn:
        txn.reserve(CreditType.QUICKVIEW, 1, "first", "lookup")
    real = tmp_path / "state" / name
    elsewhere = tmp_path / f"elsewhere-{name}"
    real.rename(elsewhere)
    real.symlink_to(elsewhere)
    with pytest.raises(JournalError):
        async with j.locked() as txn:
            txn.reserve(CreditType.QUICKVIEW, 1, "second", "lookup")


async def test_nothing_is_written_when_no_cap_is_set(make_harness) -> None:
    h = make_harness({})
    assert h.runtime.journal is None
    h.on("GET", STATUS, httpx.Response(202, json={"status": "queued"}))
    polled = await h.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert polled["state"] == "queued"
    await h.call("rentometer_get_costs")
    assert not h.state_dir.exists(), "no cap, so no state folder and no journal"


# ----------------------------------------------------------- what the docs say


def readme_rows(heading: str) -> list[list[str]]:
    text = (ROOT / "README.md").read_text()
    section = text.split(f"## {heading}", 1)[1].split("\n## ", 1)[0]
    rows = [line for line in section.splitlines() if line.startswith("| ")]
    # The first row is the header. The rule under it starts with "|-" and is not kept.
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows[1:]]


def test_the_readme_tool_table_states_the_costs_the_code_charges() -> None:
    table = {row[0].strip("`"): row[2] for row in readme_rows("Tools and what they cost")[:17]}
    assert set(table) == {entry.tool for entry in TOOL_COSTS}
    for entry in TOOL_COSTS:
        cell = table[entry.tool]
        if entry.credit_type is None:
            assert cell == "Free", entry.tool
            continue
        price = PRICES[entry.credit_type]
        assert cell.startswith(f"{entry.credits} {price.label}"), (entry.tool, cell)
        if entry.unit != "call":
            assert f"per {entry.unit}" in cell
        about = re.search(r"about \$([\d.]+) to \$([\d.]+)", cell)
        if about:
            assert float(about.group(1)) == pytest.approx(price.usd_low, abs=0.006)
            assert float(about.group(2)) == pytest.approx(price.usd_high, abs=0.006)


def test_the_readme_price_table_states_the_prices_the_code_uses() -> None:
    rows = {row[0]: row for row in readme_rows("Prices")}
    assert set(rows) == {price.label for price in PRICES.values()}
    for price in PRICES.values():
        low, high = re.fullmatch(r"\$([\d.]+) to \$([\d.]+)", rows[price.label][4]).groups()
        assert float(low) == pytest.approx(price.usd_low, abs=0.0001)
        assert float(high) == pytest.approx(price.usd_high, abs=0.0001)
        assert f"{price.included_per_year} a year" in rows[price.label][2]


async def test_caps_belong_to_the_state_folder_and_the_docs_say_so(
    harness: Harness, tmp_path: Path
) -> None:
    harness.json("GET", SUMMARY_PATH, summary_body())
    env = {"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1", "RENTOMETER_STATE_DIR": str(tmp_path / "s")}
    one = Harness(tmp_path, env)
    one.json("GET", SUMMARY_PATH, summary_body())
    assert (await one.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2))[
        "state"
    ] == "ok"

    two = Harness(tmp_path, env)
    two.env["RENTOMETER_API_KEY"] = "rk_another_made_up_key_0123456789abcdef"
    two.restart()
    two.json("GET", SUMMARY_PATH, summary_body())
    other = await two.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=3)
    assert other["error"]["code"] == "daily_cap_reached" and two.sent() == []

    readme = (ROOT / "README.md").read_text()
    assert "per state folder" in readme and "per API key" not in readme
    costs = await harness.call("rentometer_get_costs")
    assert "per state folder" in costs["data"]["caps"]


# ------------------------------------------------------ the rest of the list


async def test_an_unexpected_failure_is_logged_by_type_and_place(
    harness: Harness, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def explode(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError(f"boom {CANARY_KEY} at {ADDRESS}")

    monkeypatch.setattr(harness.runtime, "budget", explode)
    with caplog.at_level(logging.ERROR, logger="rentometer_local_mcp"):
        result = await harness.call("rentometer_get_costs")
    assert "failed unexpectedly" in result["tool_error"]
    (record,) = [r for r in caplog.records if r.name == "rentometer_local_mcp"]
    line = redaction.RedactingFormatter("%(message)s").format(record)
    # The promise in the message is kept: the log names the failure.
    assert "tool=rentometer_get_costs failed unexpectedly" in line
    assert "RuntimeError at " in line
    assert "boom" not in line and CANARY_KEY not in line and ADDRESS not in line


def test_a_source_rentometer_does_not_document_is_dropped_and_counted() -> None:
    stats = Stats()
    kept = project(
        {
            "facts": {"acs": {"median_age": 38}, "brand_new_source": {"anything": 1}},
            "sources": {"acs": {"name": "ACS"}, "brand_new_source": {"name": "?"}},
        },
        ATLAS_FACTS,
        stats,
    )
    assert kept == {"facts": {"acs": {"median_age": 38}}, "sources": {"acs": {"name": "ACS"}}}
    assert stats.omitted_fields == 2


async def test_a_bare_202_is_shown_as_queued_and_blocks_nothing(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "2"})
    for body in (b"", b"{}", b'{"message": "Accepted"}'):
        h.clock.advance(seconds=10)
        h.on("GET", STATUS, httpx.Response(202, content=body))
        polled = await h.call("rentometer_get_pro_report_status", token="TOKEN123")
        assert polled["state"] == "queued"
    quote = await h.call("rentometer_request_pro_report", token="TOKEN123", quote_only=True)
    assert "would spend 1 Pro Report credit" in quote["summary"]


async def test_a_202_that_says_queued_puts_the_report_on_record(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "2"})
    h.on("GET", STATUS, httpx.Response(202, json={"status": "queued", "token": "TOKEN123"}))
    assert (await h.call("rentometer_get_pro_report_status", token="TOKEN123"))["state"] == "queued"
    blocked = await h.call("rentometer_request_pro_report", token="TOKEN123")
    assert blocked["error"]["code"] == "blocked_recent" and h.sent(REPORT) == []


@pytest.mark.parametrize(
    "code", [0xFE0F, 0xE0100, 0x115F, 0x1160, 0x3164, 0xFFA0, 0x2800, 0x034F, 0x2065, 0x180B]
)
def test_characters_that_print_as_nothing_are_shown_as_escapes(code: int) -> None:
    from rentometer_local_mcp.projection import clean_text

    stats = Stats()
    shown = clean_text(f"ignore{chr(code)}this", stats)
    assert chr(code) not in shown and "\\u" in shown.lower()
    assert stats.escaped_text == 1


async def test_relayed_errors_never_repeat_a_metric_or_a_coordinate(harness: Harness) -> None:
    harness.json(
        "POST", SCREENER, error_body("Unknown metric acs.median_household_income."), status=422
    )
    screen = await harness.call("rentometer_screen_areas", area_type="city", filters=RULES)
    assert screen["error"]["rentometer_says"] == ["Unknown metric [your input]."]

    harness.json(
        "POST", BATCH, error_body("Property 0: latitude 39.8125 has no coverage."), status=422
    )
    batch = await harness.call(
        "rentometer_submit_batch",
        properties=[{"latitude": 39.8125, "longitude": -89.6525, "bedrooms": 2}],
        expected_credits=1,
    )
    assert "39.8125" not in batch["_text"]


async def test_a_wallet_that_falls_by_more_than_the_call_cost_says_so(harness: Harness) -> None:
    harness.json("GET", SUMMARY_PATH, summary_body(credits_remaining=499))
    first = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert "completeness" not in first or not any(
        "balance fell" in note for note in first["completeness"]["notes"]
    )
    harness.json("GET", SUMMARY_PATH, summary_body(credits_remaining=495))
    second = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=3)
    notes = second["completeness"]["notes"]
    assert any("balance fell by 4" in note and "costs 1" in note for note in notes)

    harness.json("GET", SUMMARY_PATH, summary_body(credits_remaining=494))
    third = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=4)
    assert "fell by the same amount" in third["cost"]["basis"]


async def test_the_time_limit_covers_the_whole_exchange() -> None:
    from rentometer_local_mcp.client import OutcomeUnknown, RentometerClient

    async def never(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(30)
        return httpx.Response(200, json={})

    async def trickle() -> Any:
        for _ in range(200):
            await anyio.sleep(0.05)  # each read is quick; the body never ends in time
            yield b" "

    async def slow_body(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=trickle())

    request = httpx.Request("GET", "https://www.rentometer.com/api/v1/rate_limit")
    for handler in (never, slow_body):
        client = RentometerClient(
            timeout_seconds=0.3,
            key_reader=lambda: CANARY_KEY,
            transport=httpx.MockTransport(handler),
        )
        started = anyio.current_time()
        with pytest.raises(OutcomeUnknown):
            await client.send(httpx.Request(request.method, request.url), OPERATIONS["rate_limit"])
        assert anyio.current_time() - started < 3


async def test_the_save_tool_is_off_where_the_platform_cant_save_safely(
    make_harness, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rentometer_local_mcp import downloads

    folder = tmp_path / "reports"
    folder.mkdir()
    env = {"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "1", "RENTOMETER_DOWNLOAD_DIR": str(folder)}
    assert "rentometer_save_pro_report" in make_harness(env).tools
    monkeypatch.setattr(downloads, "SUPPORTED", False)
    off = make_harness(env)
    assert "rentometer_save_pro_report" not in off.tools
    status = {tool.name: tool for tool in await off.server.list_tools()}[
        "rentometer_get_pro_report_status"
    ]
    assert "rentometer_save_pro_report" not in status.description


async def test_batch_and_report_records_are_bounded_and_a_held_batch_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rentometer_local_mcp import journal as journal_module

    monkeypatch.setattr(journal_module, "MAX_JOB_RECORDS", 5)
    j = Journal(tmp_path / "state", {CreditType.QUICKVIEW: 50}, lookup_window_seconds=43_200)
    async with j.locked() as txn:
        held = txn.reserve(CreditType.QUICKVIEW, 2, "batch-held", "batch")
        txn.queue(held, "HELD-1")
        for n in range(12):
            txn.note_report(f"report-{n}")
    async with j.locked() as txn:
        txn.note_report("report-last")
    assert j.peek_knows_batch("HELD-1"), "a batch that holds credits can still be polled"
    assert j.peek_queued_batch("HELD-1")
    assert not j.peek_knows_report("report-0"), "the oldest records went first"
    assert j.peek_knows_report("report-last")
    assert len(json.loads((tmp_path / "state" / "journal.json").read_text())["recent"]) <= 6


async def test_a_redirect_is_called_a_redirect(make_harness, tmp_path: Path) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    h = make_harness({"RENTOMETER_DOWNLOAD_DIR": str(folder)})
    h.on(
        "GET",
        "/api/v1/download_pro_report",
        httpx.Response(302, headers={"Location": "https://files.example.test/report.pdf"}),
    )
    refused = await h.call("rentometer_save_pro_report", token="TOKEN123")
    assert (
        "redirect" in refused["error"]["message"] and "never follows" in refused["error"]["message"]
    )
    assert "files.example.test" not in refused["_text"]
    assert list(folder.iterdir()) == []


async def test_a_description_states_the_owners_memory_window(make_harness) -> None:
    from rentometer_local_mcp.descriptions import describe, window_text

    assert [window_text(s) for s in (43_200, 3_600, 1_800, 90, 86_400, 1)] == [
        "12 hours", "1 hour", "30 minutes", "90 seconds", "1 day", "1 second",
    ]  # fmt: skip
    env = {"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "5", "RENTOMETER_CACHE_TTL_SECONDS": "1800"}
    served = {tool.name: tool for tool in await make_harness(env).server.list_tools()}
    assert (
        "repeated within 30 minutes is not charged"
        in served["rentometer_get_rent_summary"].description
    )
    off = {**env, "RENTOMETER_CACHE_TTL_SECONDS": "0"}
    served = {tool.name: tool for tool in await make_harness(off).server.list_tools()}
    said = served["rentometer_get_rent_summary"].description
    assert "A repeated lookup is bought again" in said and "{" not in said
    assert "within 12 hours" in describe("rentometer_get_area_facts")


# A refusal must free the credit on every paid operation, not only the rent summary.
PAID_OPERATIONS = [key for key, operation in OPERATIONS.items() if operation.credit_type]


@pytest.mark.parametrize("key", PAID_OPERATIONS)
def test_every_paid_operation_reads_its_refusals_as_refusals(key: str) -> None:
    operation = OPERATIONS[key]
    assert operation.refusals, key
    body = {**error_body("No."), "links": [{"rel": "docs", "href": "/developers"}]}
    for status in operation.refusals:
        assert classify(operation, answer(status, body)).verdict is Verdict.REFUSED, (key, status)
    assert classify(operation, answer(429, body)).verdict is Verdict.RATE_LIMITED


REFUSAL_ROUTES: dict[str, tuple[str, str]] = {
    "rentometer_get_rent_summary": ("GET", SUMMARY_PATH),
    "rentometer_get_area_facts": ("GET", FACTS),
    "rentometer_rank_areas": ("GET", RANKINGS),
    "rentometer_screen_areas": ("POST", SCREENER),
    "rentometer_list_nearby_comps": ("GET", COMPS),
    "rentometer_get_property_rents": ("GET", RENTS),
    "rentometer_submit_batch": ("POST", BATCH),
    "rentometer_request_pro_report": ("GET", REPORT),
}


@pytest.mark.parametrize("tool", list(PAID_CALLS))
async def test_a_refused_call_frees_its_credit_on_every_paid_tool(
    harness: Harness, tool: str
) -> None:
    method, path = REFUSAL_ROUTES[tool]
    harness.json(method, path, error_body("Not this time."), status=402)
    refused = await harness.call(tool, **PAID_CALLS[tool])
    assert refused["state"] == "refused", refused
    assert refused["error"]["code"] == "insufficient_credits"
    assert refused["cost"]["charged_this_call"] == 0
    today = refused["cost"]["today"]
    assert (today["spent"], today["held"], today["unknown"]) == (0, 0, 0)
    assert refused["error"]["rentometer_says"] == ["Not this time."]


# ------------------------------------------------- the reviewer's last pass


@pytest.mark.parametrize(
    "name",
    [
        "accountants_and_auditors",
        "accounting_jobs",
        "households_with_smartphone_pct",
        "no_telephone_service",
        "secretaries_median_wage",
        "credentialed_teachers",
        "signature_loans",
        "owner_occupied_pct",
        "tokenized_share",
        "place_of_birth_foreign_pct",
    ],
)
def test_ordinary_data_names_that_hold_a_denied_word_inside_another_pass(name: str) -> None:
    assert not denied_name(name)


@pytest.mark.parametrize(
    "name",
    [
        "customer_number",
        "contact",
        "member",
        "billing",
        "userId",
        "USER-ID",
        "accountEmail",
        "x_auth_token_v2",
        "apiKey",
        "api_key",
        "pollUrl",
        "links",
        "url_signature",
        "X-Amz-Signature",
        "key_prefix",
        "first_name",
        "phone_number",
        "ssn",
    ],
)
def test_identity_credential_and_link_names_are_denied_in_any_spelling(name: str) -> None:
    assert denied_name(name)


class NeverConnects(httpx.AsyncBaseTransport):
    """What a black-holed connection does: wait out the connect limit, then fail."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await anyio.sleep(request.extensions["timeout"]["connect"])
        raise httpx.ConnectTimeout("no route", request=request)


@pytest.mark.parametrize("seconds", [0.4, 5.0, 30.0, 120.0])
def test_the_connect_limit_is_always_shorter_than_the_whole_exchange(seconds: float) -> None:
    from rentometer_local_mcp.client import RentometerClient

    client = RentometerClient(timeout_seconds=seconds, key_reader=lambda: CANARY_KEY)
    assert client._timeout.connect is not None
    assert client._timeout.connect <= seconds / 2 and client._timeout.connect <= 10


async def test_a_connection_that_never_opens_is_not_sent_and_costs_nothing(
    harness: Harness,
) -> None:
    from rentometer_local_mcp.client import NotSent, RentometerClient

    client = RentometerClient(
        timeout_seconds=0.4, key_reader=lambda: CANARY_KEY, transport=NeverConnects()
    )
    request = httpx.Request("GET", "https://www.rentometer.com/api/v1/rate_limit")
    with pytest.raises(NotSent):
        await client.send(request, OPERATIONS["rate_limit"])

    # Through a paid tool: nothing is counted and nothing is blocked.
    harness.runtime.client._timeout = client._timeout
    harness.runtime.client._total_seconds = 0.4
    harness.runtime.client._transport = NeverConnects()
    lost = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert lost["error"]["code"] == "not_connected"
    assert lost["cost"]["today"] == {"cap": 5, "spent": 0, "held": 0, "unknown": 0, "left": 5}
    harness.runtime.client._transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json=summary_body())
    )
    again = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert again["state"] == "ok" and again["cost"]["charged_this_call"] == 1


async def test_a_null_row_in_a_list_is_dropped_and_counted(harness: Harness) -> None:
    harness.json("GET", "/api/v1/atlas/search", {"results": [None, {"slug": "springfield-il"}]})
    found = await harness.call("rentometer_search_areas", query="Springfield IL")
    assert found["state"] == "ok"
    assert found["data"]["results"] == [{"slug": "springfield-il"}]
    assert found["completeness"]["omitted_fields"] == 1

    harness.json("GET", "/api/v1/atlas/search", {"results": [None, None]})
    harness.clock.advance(seconds=1)
    empty = await harness.call("rentometer_search_areas", query="Nowhere at all")
    assert empty["state"] == "empty" and empty["data"]["results"] == []


def test_a_report_folder_that_cant_take_a_link_says_what_it_needs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from rentometer_local_mcp.downloads import SaveError, save_report

    def no_links(*args: Any, **kwargs: Any) -> None:
        raise PermissionError("links are not supported here")

    monkeypatch.setattr(os, "link", no_links)
    pdf = b"%PDF-1.7\n" + b"0" * 64 + b"\n%%EOF\n"
    with pytest.raises(SaveError, match="hard links"):
        save_report(tmp_path, "TOKEN123", pdf)
    assert list(tmp_path.iterdir()) == [], "nothing is left behind, not even the staged file"
