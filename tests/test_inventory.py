"""Which tools exist under which settings, what each says it costs, and what it can reach."""

from __future__ import annotations

from pathlib import Path

import pytest

from rentometer_local_mcp.costs import (
    PRICES,
    TOOL_COSTS,
    CreditType,
    cost_line,
    cost_of,
    estimate_usd,
)
from rentometer_local_mcp.descriptions import TEXT
from rentometer_local_mcp.netpolicy import OPERATIONS
from rentometer_local_mcp.tools import META_COST_KEY
from tests.conftest import Harness

pytestmark = pytest.mark.anyio

FREE = [
    "rentometer_get_costs",
    "rentometer_get_account",
    "rentometer_get_rate_limit",
    "rentometer_list_release_notes",
    "rentometer_search_areas",
    "rentometer_list_area_metrics",
    "rentometer_get_pro_report_status",
]
#: Free, but served only once a cap is set: the spend journal is its record
#: of which batches this install submitted.
READER = ["rentometer_get_batch"]
QUICKVIEW = [
    "rentometer_get_rent_summary",
    "rentometer_get_area_facts",
    "rentometer_rank_areas",
    "rentometer_screen_areas",
]
PREMIUM = ["rentometer_list_nearby_comps", "rentometer_get_property_rents"]

#: Written by hand, not derived from the code under test: the 17 operations
#: Rentometer documents, and the tool that reaches each. The screener's GET
#: form is left out on purpose; its POST twin does the same job.
DOCUMENTED = {
    ("GET", "/api/v1/summary"): "rentometer_get_rent_summary",
    ("GET", "/api/v1/nearby_comps"): "rentometer_list_nearby_comps",
    ("GET", "/api/v1/property_rents"): "rentometer_get_property_rents",
    ("POST", "/api/v1/batch_summary"): "rentometer_submit_batch",
    ("GET", "/api/v1/batch_summary/{batch_id}"): "rentometer_get_batch",
    ("GET", "/api/v1/request_pro_report"): "rentometer_request_pro_report",
    ("GET", "/api/v1/pro_report_status"): "rentometer_get_pro_report_status",
    ("GET", "/api/v1/download_pro_report"): "rentometer_save_pro_report",
    ("GET", "/api/v1/atlas/search"): "rentometer_search_areas",
    ("GET", "/api/v1/atlas/facts"): "rentometer_get_area_facts",
    ("GET", "/api/v1/atlas/rankings"): "rentometer_rank_areas",
    ("GET", "/api/v1/atlas/screener"): None,
    ("POST", "/api/v1/atlas/screener"): "rentometer_screen_areas",
    ("GET", "/api/v1/atlas/metrics"): "rentometer_list_area_metrics",
    ("GET", "/api/v1/rate_limit"): "rentometer_get_rate_limit",
    ("GET", "/api/v1/auth"): "rentometer_get_account",
    ("GET", "/api/v1/whats_new"): "rentometer_list_release_notes",
}

MANIFEST = [
    ({}, FREE),
    ({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "3"}, FREE + READER + QUICKVIEW),
    (
        {"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "3", "RENTOMETER_MAX_BATCH_SIZE": "2"},
        [*FREE, *READER, *QUICKVIEW, "rentometer_submit_batch"],
    ),
    ({"RENTOMETER_MAX_BATCH_SIZE": "2"}, FREE),
    ({"RENTOMETER_DAILY_PREMIUM_CREDITS": "1"}, FREE + READER + PREMIUM),
    (
        {"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "1"},
        [*FREE, *READER, "rentometer_request_pro_report"],
    ),
]


@pytest.mark.parametrize(("env", "expected"), MANIFEST)
def test_the_tools_served_match_the_manifest(make_harness, env: dict, expected: list) -> None:
    assert sorted(make_harness(env).tools) == sorted(expected)


def test_no_caps_means_seven_tools_and_all_settings_mean_seventeen(make_harness, tmp_path) -> None:
    assert len(make_harness({}).tools) == 7
    folder = tmp_path / "reports"
    folder.mkdir()
    everything = make_harness({**Harness.ALL_ON, "RENTOMETER_DOWNLOAD_DIR": str(folder)})
    assert sorted(everything.tools) == sorted(entry.tool for entry in TOOL_COSTS)
    assert len(everything.tools) == 17


async def test_a_tool_that_is_switched_off_cannot_be_called(make_harness) -> None:
    h = make_harness({})
    off = (*QUICKVIEW, *PREMIUM, *READER, "rentometer_submit_batch", "rentometer_save_pro_report")
    for name in off:
        result = await h.call(name, address="1 Example Road, Springfield, IL", bedrooms=1)
        assert "not available on this server" in result["tool_error"]
    assert h.requests == [] and not h.state_dir.exists()


def test_every_documented_operation_is_reachable_or_left_out_on_purpose() -> None:
    reachable = {(op.method, op.path) for op in OPERATIONS.values()}
    assert reachable == {pair for pair, tool in DOCUMENTED.items() if tool is not None}
    assert len(DOCUMENTED) == 17 and len(reachable) == 16
    assert {tool for tool in DOCUMENTED.values() if tool} | {"rentometer_get_costs"} == {
        entry.tool for entry in TOOL_COSTS
    }


def test_an_operations_credit_matches_its_tools() -> None:
    for (method, path), tool in DOCUMENTED.items():
        if tool is None:
            continue
        operation = next(op for op in OPERATIONS.values() if (op.method, op.path) == (method, path))
        assert operation.credit_type == cost_of(tool).credit_type, tool


async def test_every_description_states_its_cost_second(make_harness, tmp_path) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    h = make_harness({**Harness.ALL_ON, "RENTOMETER_DOWNLOAD_DIR": str(folder)})
    served = {tool.name: tool for tool in await h.server.list_tools()}
    assert set(served) == {entry.tool for entry in TOOL_COSTS}
    for entry in TOOL_COSTS:
        tool = served[entry.tool]
        text = TEXT[entry.tool]
        # What it does comes first, what it costs second, word for word.
        assert tool.description.startswith(f"{text.purpose} {cost_line(entry.tool)} "), entry.tool
        assert tool.title and tool.annotations is not None
        meta = tool.meta[META_COST_KEY]
        assert meta["credits"] == entry.credits
        if entry.credit_type is None:
            assert " Free: uses no Rentometer credits. " in tool.description
            assert "Paid:" not in tool.description
            assert "pool" not in meta
        else:
            assert " Paid: spends 1 " in tool.description
            assert "Free:" not in tool.description
            assert "$" in tool.description and "2026-12-14" in tool.description
            assert meta["pool"] == entry.credit_type.value
            assert tool.annotations.read_only_hint is False
            assert tool.annotations.idempotent_hint is False
        for name, schema in tool.input_schema.get("properties", {}).items():
            assert schema.get("description"), f"{entry.tool}.{name} has no description"


def test_prices_are_computed_before_rounding() -> None:
    assert PRICES[CreditType.QUICKVIEW].usd_low == pytest.approx(499 / 10_000)
    assert PRICES[CreditType.QUICKVIEW].usd_high == pytest.approx(99 / 1_000)
    assert PRICES[CreditType.PREMIUM].usd_low == pytest.approx(1_499 / 12_500)
    assert PRICES[CreditType.PREMIUM].usd_high == pytest.approx(99 / 250)
    assert PRICES[CreditType.PRO_REPORT].usd_low == pytest.approx(1_499 / 3_000)
    assert PRICES[CreditType.PRO_REPORT].usd_high == pytest.approx(29 / 10)
    low, high = estimate_usd(CreditType.QUICKVIEW, 25)
    assert (round(low, 4), round(high, 4)) == (1.2475, 2.475)


async def test_the_cost_tool_lists_everything_and_sends_nothing(harness: Harness) -> None:
    result = await harness.call("rentometer_get_costs")
    data = result["data"]
    assert [row["tool"] for row in data["tools"]] == [entry.tool for entry in TOOL_COSTS]
    assert {row["tool"] for row in data["tools"] if row["enabled"]} == set(harness.tools)
    assert data["pools"]["quickview"]["daily_cap"] == 5
    assert data["pools"]["premium"]["today"]["left"] == 3
    assert data["prices"]["as_of"] == "2026-12-14"
    assert result["cost"]["charged_this_call"] == 0
    assert harness.requests == [] and not harness.state_dir.exists()


async def test_the_instructions_carry_costs_and_caps(harness: Harness) -> None:
    text = harness.server.instructions
    for needle in ("QuickView", "Premium", "Pro Report", "$0.05 to $0.10", "$0.50 to $2.90",
                   "2026-12-14", "quote_only", "name Rentometer as the source",
                   "Not affiliated with Rentometer"):  # fmt: skip
        assert needle in text, needle
    assert "QuickView 5, Premium 3, Pro Report 2" in text


def test_the_readme_cost_table_matches_the_code() -> None:
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    for entry in TOOL_COSTS:
        assert f"`{entry.tool}`" in readme, entry.tool
    for price in PRICES.values():
        for usd, credits in price.packs:
            assert f"${usd:,} for {credits:,}" in readme, (price.label, usd, credits)
