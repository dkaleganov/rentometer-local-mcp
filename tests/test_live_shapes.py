"""What Rentometer actually sent, and what the server does with it.

``tests/fixtures/observed_shapes.json`` holds the shape of one live answer per
operation, recorded on 2026-12-14: field names and value types, plus the few
values that are fixed vocabulary (a status, a unit, a kind of area). It holds
no address, figure, token or account detail.

The tests rebuild an answer of that shape from made-up values and check that
the server reads it as a success, keeps every field it was seen to carry, and
drops only what it drops on purpose. The live run found three places where the
documentation and the API differ; each has a test here that fails on the code
as it was before the run.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from rentometer_local_mcp.client import ApiResponse
from rentometer_local_mcp.descriptions import describe
from rentometer_local_mcp.netpolicy import OPERATIONS
from rentometer_local_mcp.projection import (
    ATLAS_FACTS,
    ATLAS_METRICS,
    ATLAS_RANKINGS,
    ATLAS_SCREENER,
    ATLAS_SEARCH,
    BATCH_ACCEPTED,
    BATCH_STATUS,
    NEARBY_COMPS,
    PRO_REPORT,
    PROPERTY_RENTS,
    SUMMARY,
    Spec,
    Stats,
    project,
)
from rentometer_local_mcp.settlement import Verdict, classify
from tests.conftest import ADDRESS, Harness, error_body

pytestmark = pytest.mark.anyio

OBSERVED: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "observed_shapes.json").read_text()
)

#: Each recorded answer, the operation it answers, and the allowlist it passes through.
SPECS: dict[str, tuple[str, Spec]] = {
    "summary": ("summary", SUMMARY),
    "nearby_comps": ("nearby_comps", NEARBY_COMPS),
    "property_rents": ("property_rents", PROPERTY_RENTS),
    "atlas_facts": ("atlas_facts", ATLAS_FACTS),
    "atlas_rankings": ("atlas_rankings", ATLAS_RANKINGS),
    "atlas_screener": ("atlas_screener", ATLAS_SCREENER),
    "batch_submit": ("batch_submit", BATCH_ACCEPTED),
    "batch_status": ("batch_status", BATCH_STATUS),
    "pro_report_request": ("pro_report_request", PRO_REPORT),
    "pro_report_status_queued": ("pro_report_status", PRO_REPORT),
    "pro_report_status_ready": ("pro_report_status", PRO_REPORT),
    "atlas_search": ("atlas_search", ATLAS_SEARCH),
    "atlas_metrics": ("atlas_metrics", ATLAS_METRICS),
}

LINKS = {"links", "links[].href", "links[].rel"}

#: What the allowlist leaves out of each live answer, on purpose. Links can
#: carry a signed key that works without the API key. Nothing else is dropped.
DROPPED_ON_PURPOSE: dict[str, set[str]] = {
    "summary": LINKS,
    "nearby_comps": set(),
    "property_rents": set(),
    "atlas_facts": set(),
    "atlas_rankings": {f"rankings[].{name}" for name in LINKS},
    "atlas_screener": {f"results[].{name}" for name in LINKS},
    "batch_submit": {"poll_url"},
    "batch_status": set(),
    "pro_report_request": LINKS,
    "pro_report_status_queued": LINKS,
    "pro_report_status_ready": LINKS,
    "atlas_search": set(),
    "atlas_metrics": set(),
}

MADE_UP = {"str": "x", "int": 3, "float": 1.5, "bool": True, "NoneType": None}


def build(shape: Any, name: str = "") -> Any:
    """An answer of the recorded shape, filled with made-up values."""
    if isinstance(shape, dict):
        return {key: build(item, key) for key, item in shape.items()}
    if isinstance(shape, list):
        return [] if shape == ["empty"] else [build(shape[0], name), build(shape[0], name)]
    kinds = [kind for kind in shape.split("|") if kind != "NoneType"] or ["NoneType"]
    if kinds[0].startswith("str="):
        return kinds[0][4:]
    if kinds[0] == "str" and (name.endswith("url") or name == "deep_link"):
        # A field that holds a link is kept only as plain HTTPS.
        return "https://www.example.test/page"
    return MADE_UP[kinds[0]]


def paths(value: Any, prefix: str = "") -> set[str]:
    found: set[str] = set()
    if isinstance(value, dict):
        for name, item in value.items():
            path = f"{prefix}.{name}" if prefix else name
            found.add(path)
            found |= paths(item, path)
    elif isinstance(value, list) and value and isinstance(value[0], dict | list):
        found |= paths(value[0], f"{prefix}[]")
    return found


def live(name: str, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = build(OBSERVED[name]["shape"])
    body.update(changes)
    return body


def test_the_fixture_covers_every_paid_operation_and_holds_no_values() -> None:
    answered = {operation for operation, _ in SPECS.values()}
    paid = {key for key, operation in OPERATIONS.items() if operation.credit_type}
    assert paid <= answered
    assert set(OBSERVED) == set(SPECS) == set(DROPPED_ON_PURPOSE)
    text = json.dumps(OBSERVED)
    # Types and fixed vocabulary only: no digit run long enough to be a figure, an id or a date.
    assert not any(part.isdigit() and len(part) > 3 for part in text.replace('"', " ").split())


@pytest.mark.parametrize("name", list(SPECS))
def test_a_live_shaped_answer_is_read_as_a_success(name: str) -> None:
    operation, _ = SPECS[name]
    body = json.dumps(live(name)).encode()
    response = ApiResponse(OBSERVED[name]["status"], body, "application/json", None, None, None)
    assert classify(OPERATIONS[operation], response).verdict is Verdict.SUCCESS


@pytest.mark.parametrize("name", list(SPECS))
def test_every_field_seen_live_is_kept_unless_dropped_on_purpose(name: str) -> None:
    _, spec = SPECS[name]
    body = live(name)
    stats = Stats()
    kept = project(body, spec, stats)
    assert paths(body) - paths(kept) == DROPPED_ON_PURPOSE[name]


def test_a_field_rentometer_adds_later_is_dropped_and_counted() -> None:
    for name, (_, spec) in SPECS.items():
        stats = Stats()
        kept = project({**live(name), "brand_new_field": 1}, spec, stats)
        assert "brand_new_field" not in kept, name
        assert stats.omitted_fields >= 1, name


# --------------------------------------------- where the docs and the API differ


async def test_a_batch_rows_numbers_arrive_under_data_and_are_passed_on(harness: Harness) -> None:
    # The documentation names the field "summary". Live rows carry "data" and
    # "index", and say "success". Before this was known, a paid batch's
    # numbers were dropped.
    harness.json(
        "POST",
        "/api/v1/batch_summary",
        live("batch_submit", batch_id="LIVE-1", properties_count=2),
        status=202,
    )
    queued = await harness.call(
        "rentometer_submit_batch",
        properties=[
            {"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2} for n in (1, 2)
        ],
        expected_credits=2,
    )
    assert queued["state"] == "queued" and queued["data"]["status"] == "pending"

    finished = live("batch_status", batch_id="LIVE-1", credits_charged=2, total_requested=2)
    for position, row in enumerate(finished["results"]):
        row["index"] = position
    harness.json("GET", "/api/v1/batch_summary/LIVE-1", finished)

    compact = await harness.call("rentometer_get_batch", batch_id="LIVE-1")
    assert compact["state"] == "completed" and compact["data"]["credits_charged"] == 2
    rows = compact["data"]["results"]
    assert [row["index"] for row in rows] == [0, 1], "the first row's index is 0, and it is kept"
    assert all(row["status"] == "success" for row in rows)
    assert rows[0]["data"]["median"] == 3 and rows[0]["data"]["samples"] == 3
    assert "percentile_95" not in rows[0]["data"], "the compact view trims the statistics"
    assert rows[0]["input"]["bedrooms"] == 3

    full = await harness.call("rentometer_get_batch", batch_id="LIVE-1", detail="full")
    assert full["data"]["results"][1]["data"]["percentile_95"] == 3
    assert harness.sent("/api/v1/batch_summary/LIVE-1").__len__() == 1


def test_the_batch_description_names_the_fields_rows_really_have() -> None:
    said = describe("rentometer_get_batch")
    assert "index" in said and "counted from 0" in said and "success" in said and "data" in said


async def test_a_comps_answer_does_not_set_the_premium_balance(harness: Harness) -> None:
    # Live, the balance in a comps answer was not the Premium balance.
    harness.json("GET", "/api/v1/summary", live("summary", token="TOKEN123", credits_remaining=40))
    harness.json("GET", "/api/v1/nearby_comps", live("nearby_comps", credits_remaining=297))
    summary = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert summary["cost"]["wallet_remaining"] == 40
    comps = await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    assert comps["state"] == "ok" and comps["cost"]["charged_this_call"] == 1
    assert "wallet_remaining" not in comps["cost"]
    assert comps["cost"]["basis"] == "Rentometer's documented price for a successful call"
    costs = await harness.call("rentometer_get_costs")
    assert "wallet_remaining" not in costs["data"]["pools"]["premium"]
    assert costs["data"]["pools"]["quickview"]["wallet_remaining"] == 40


async def test_an_account_read_makes_the_balance_known_again(harness: Harness) -> None:
    harness.json("GET", "/api/v1/nearby_comps", live("nearby_comps", credits_remaining=297))
    harness.json(
        "GET",
        "/api/v1/auth",
        {
            "authorized": True,
            "quickview_credits_remaining": 40,
            "premium_credits_remaining": 12,
            "pro_report_credits_remaining": 7,
        },
    )
    await harness.call("rentometer_get_account")
    comps = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    assert "wallet_remaining" not in comps["cost"], "unknown again once a comps call has gone out"
    await harness.call("rentometer_get_account")
    costs = await harness.call("rentometer_get_costs")
    assert costs["data"]["pools"]["premium"]["wallet_remaining"] == 12


async def test_the_screener_answer_is_shaped_by_its_own_list(harness: Harness) -> None:
    body = live("atlas_screener", total_matches=40)
    body["results"][0]["owner_email"] = "a@b.test"
    harness.json("POST", "/api/v1/atlas/screener", body)
    rules = [{"metric": "acs.median_household_income", "min": 50_000}]
    screened = await harness.call("rentometer_screen_areas", area_type="county", filters=rules)
    assert screened["state"] == "ok"
    row = screened["data"]["results"][0]
    assert set(row) == {"area_type", "context", "display_name", "rank", "slug", "type", "values"}
    assert row["values"] == {"acs.median_household_income": 1.5}
    assert screened["data"]["filters"][0]["unit"] == "usd"
    assert screened["data"]["sort"] == {"metric": "x", "order": "desc"}
    assert "a@b.test" not in screened["_text"]
    assert any("40 areas match" in note for note in screened["completeness"]["notes"])


async def test_the_screener_needs_only_the_quickview_cap(make_harness) -> None:
    served = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"}).tools
    assert "rentometer_screen_areas" in served and "rentometer_rank_areas" in served


async def test_a_report_status_poll_passes_on_the_wait_rentometer_asks_for(
    make_harness,
) -> None:
    h = make_harness({"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "1"})
    h.on(
        "GET",
        "/api/v1/pro_report_status",
        httpx.Response(202, json=live("pro_report_status_queued"), headers={"Retry-After": "5"}),
    )
    queued = await h.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert queued["state"] == "queued"
    assert queued["data"] == {"status": "in queue, retry later", "retry_after": 3}

    h.clock.advance(seconds=6)
    h.on(
        "GET",
        "/api/v1/pro_report_status",
        httpx.Response(
            303,
            json=live("pro_report_status_ready"),
            headers={
                "Location": "https://www.rentometer.com/api/v1/download_pro_report?auth_key=S"
            },
        ),
    )
    ready = await h.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert ready["state"] == "ready" and ready["data"] == {"status": "ready"}
    assert "auth_key" not in ready["_text"] and "download_pro_report" not in ready["_text"]


async def test_a_token_rentometer_does_not_know_is_not_found(harness: Harness) -> None:
    # Live: 404 with Rentometer's error body. It used to come back as "unexpected".
    harness.json("GET", "/api/v1/pro_report_status", error_body("Not found."), status=404)
    unknown = await harness.call("rentometer_get_pro_report_status", token="NOSUCHTOKEN0000")
    assert unknown["error"]["code"] == "not_found"
    assert unknown["error"]["rentometer_says"] == ["Not found."]
    assert unknown["cost"]["charged_this_call"] == 0


async def test_area_search_rows_keep_both_names_for_the_kind_of_area(harness: Harness) -> None:
    harness.json("GET", "/api/v1/atlas/search", live("atlas_search"))
    found = await harness.call("rentometer_search_areas", query="Springfield IL")
    row = found["data"]["results"][0]
    assert row["type"] == "City" and row["area_type"] == "PlaceGeometry"
    said = describe("rentometer_search_areas")
    assert "PlaceGeometry" in said and "not a value the area_type arguments take" in said


async def test_area_facts_keep_the_median_per_bedroom_count(harness: Harness) -> None:
    harness.json("GET", "/api/v1/atlas/facts", live("atlas_facts"))
    facts = await harness.call("rentometer_get_area_facts", slug="a-city")
    stats = facts["data"]["rent_breakdown"]["bedroom_stats"]
    assert stats["2"] == {"count": 3, "max": 3, "mean": 1.5, "median": 1.5, "min": 3}
    assert set(facts["data"]["facts"]) == {"acs", "bls_laus", "bls_qcew", "census_bps", "hud_chas"}
    assert facts["data"]["rent_breakdown"]["building_types"]["yoy_basis"] == "live"


#: Every tool whose result holds Rentometer's data, with a call that reaches it.
DATA_TOOLS: list[tuple[str, str, str, str, dict[str, Any]]] = [
    ("rentometer_get_rent_summary", "GET", "/api/v1/summary", "summary",
     {"address": ADDRESS, "bedrooms": 2}),
    ("rentometer_list_nearby_comps", "GET", "/api/v1/nearby_comps", "nearby_comps",
     {"address": ADDRESS, "bedrooms": 2}),
    ("rentometer_get_property_rents", "GET", "/api/v1/property_rents", "property_rents",
     {"address": ADDRESS}),
    ("rentometer_get_area_facts", "GET", "/api/v1/atlas/facts", "atlas_facts",
     {"slug": "springfield-il"}),
    ("rentometer_rank_areas", "GET", "/api/v1/atlas/rankings", "atlas_rankings",
     {"area_type": "county", "metric": "acs.median_household_income"}),
    ("rentometer_screen_areas", "POST", "/api/v1/atlas/screener", "atlas_screener",
     {"area_type": "county", "filters": [{"metric": "acs.median_household_income", "min": 1}]}),
    ("rentometer_search_areas", "GET", "/api/v1/atlas/search", "atlas_search",
     {"query": "Springfield"}),
    ("rentometer_list_area_metrics", "GET", "/api/v1/atlas/metrics", "atlas_metrics", {}),
]  # fmt: skip


@pytest.mark.parametrize(("tool", "method", "path", "name", "arguments"), DATA_TOOLS)
async def test_every_result_with_rentometer_data_carries_the_credit_line(
    harness: Harness, tool: str, method: str, path: str, name: str, arguments: dict[str, Any]
) -> None:
    harness.json(method, path, live(name))
    result = await harness.call(tool, **arguments)
    assert result["_is_error"] is False and result["data"], tool
    assert result["attribution"] == "Data from Rentometer (rentometer.com)."
    # The credit line comes first, ahead of the numbers it belongs to.
    assert result["_text"].index('"attribution"') < result["_text"].index('"data"')


async def test_a_result_with_no_rentometer_data_carries_no_credit_line(harness: Harness) -> None:
    costs = await harness.call("rentometer_get_costs")
    assert costs["data"] and "attribution" not in costs
    refused = await harness.call("rentometer_get_rent_summary", bedrooms=2)
    assert refused["_is_error"] is True and "attribution" not in refused
