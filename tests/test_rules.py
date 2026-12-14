"""Settings, input rules, the settlement table and the free tools."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from rentometer_local_mcp.client import ApiResponse
from rentometer_local_mcp.config import (
    ConfigurationError,
    default_state_dir,
    load_settings,
    read_api_key,
)
from rentometer_local_mcp.costs import CreditType
from rentometer_local_mcp.netpolicy import OPERATIONS
from rentometer_local_mcp.settlement import Verdict, classify
from rentometer_local_mcp.validation import InputError, identity, normal_search, search_query
from tests.conftest import ADDRESS, Harness, error_body

SECRET = "sk-PASTED/INTO+THE/WRONG+VARIABLE==12345"
TODAY = date(2026, 3, 10)


# ------------------------------------------------------------------ settings


def test_everything_that_spends_or_writes_is_off_by_default() -> None:
    settings = load_settings({})
    assert [settings.cap(pool) for pool in CreditType] == [0, 0, 0]
    assert settings.max_batch_size == 0
    assert settings.download_dir is None and settings.tool_tag is None
    assert settings.any_paid is False and settings.log_level == "WARNING"


@pytest.mark.parametrize(
    "name",
    [
        "RENTOMETER_DAILY_QUICKVIEW_CREDITS",
        "RENTOMETER_DAILY_PREMIUM_CREDITS",
        "RENTOMETER_DAILY_PRO_REPORT_CREDITS",
        "RENTOMETER_MAX_BATCH_SIZE",
        "RENTOMETER_CACHE_TTL_SECONDS",
        "RENTOMETER_USD_PER_QUICKVIEW_CREDIT",
        "RENTOMETER_DOWNLOAD_DIR",
        "RENTOMETER_STATE_DIR",
        "RENTOMETER_TOOL_TAG",
        "RENTOMETER_TIMEOUT_SECONDS",
        "RENTOMETER_LOG_LEVEL",
    ],
)
def test_a_bad_setting_stops_startup_without_repeating_its_value(name: str) -> None:
    with pytest.raises(ConfigurationError) as error:
        load_settings({name: SECRET})
    assert name in str(error.value) and SECRET not in str(error.value)


@pytest.mark.parametrize("value", ["-1", "1.5", "1e3", "100001", " 5 credits", "\u0665"])
def test_a_cap_must_be_a_plain_whole_number(value: str) -> None:
    with pytest.raises(ConfigurationError):
        load_settings({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": value})


def test_the_batch_size_cannot_pass_rentometers_own_limit() -> None:
    assert load_settings({"RENTOMETER_MAX_BATCH_SIZE": "1000"}).max_batch_size == 1000
    with pytest.raises(ConfigurationError):
        load_settings({"RENTOMETER_MAX_BATCH_SIZE": "1001"})


def test_the_key_cannot_be_sent_as_the_analytics_label() -> None:
    key = "abcdefghij0123456789"
    with pytest.raises(ConfigurationError) as error:
        load_settings({"RENTOMETER_API_KEY": key, "RENTOMETER_TOOL_TAG": key.upper()})
    assert key not in str(error.value).lower()
    assert load_settings({"RENTOMETER_TOOL_TAG": "My-Label"}).tool_tag == "my-label"


def test_debug_logging_cannot_be_switched_on() -> None:
    with pytest.raises(ConfigurationError):
        load_settings({"RENTOMETER_LOG_LEVEL": "DEBUG"})


def test_the_report_folder_must_be_a_real_existing_folder(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    a_file = tmp_path / "file"
    a_file.write_text("x")
    assert load_settings({"RENTOMETER_DOWNLOAD_DIR": str(real)}).download_dir == real.resolve()
    for bad in (str(link), str(a_file), str(tmp_path / "missing"), "relative/path"):
        with pytest.raises(ConfigurationError):
            load_settings({"RENTOMETER_DOWNLOAD_DIR": bad})


def test_the_state_folder_default(tmp_path: Path) -> None:
    assert default_state_dir({"XDG_STATE_HOME": str(tmp_path)}) == tmp_path / "rentometer-local-mcp"
    assert default_state_dir({}).parts[-3:] == (".local", "state", "rentometer-local-mcp")


@pytest.mark.parametrize(
    "key", ["", "   ", "has space", "line\nbreak", "tab\there", "x" * 513, "nön-ascii"]
)
def test_a_key_that_cannot_be_a_header_is_refused_without_being_repeated(key: str) -> None:
    with pytest.raises(ConfigurationError) as error:
        read_api_key({"RENTOMETER_API_KEY": key})
    assert key.strip() == "" or key not in str(error.value)


# --------------------------------------------------------------- input rules


def query(**arguments: object) -> dict:
    base: dict = {
        "address": None, "latitude": None, "longitude": None, "slug": None, "bedrooms": None,
        "filters": {}, "radius_miles": None, "allow_slug": True, "today": TODAY,
    }  # fmt: skip
    base.update(arguments)
    return search_query(**base)


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({}, "address"),
        ({"address": ADDRESS, "slug": "springfield-il", "bedrooms": 2}, "address"),
        ({"address": ADDRESS, "latitude": 1.0, "longitude": 2.0, "bedrooms": 2}, "address"),
        ({"latitude": 1.0, "bedrooms": 2}, "latitude"),
        ({"address": ADDRESS}, "bedrooms"),
        ({"address": "ab", "bedrooms": 2}, "address"),
        ({"address": "1 Main St\nX", "bedrooms": 2}, "address"),
        ({"slug": "springfield-il", "radius_miles": 1.0}, "radius_miles"),
        ({"slug": "springfield-il", "filters": {"baths": "1"}}, "bedrooms"),
        ({"slug": "springfield-il", "allow_slug": False}, "slug"),
        (
            {"address": ADDRESS, "bedrooms": 2, "filters": {"min_price": 2000, "max_price": 1000}},
            "min_price",
        ),
        (
            {"address": ADDRESS, "bedrooms": 2, "filters": {"min_sqft": 900, "max_sqft": 800}},
            "min_sqft",
        ),
        ({"address": ADDRESS, "bedrooms": 2, "filters": {"end_date": "2026-02-30"}}, "end_date"),
        ({"address": ADDRESS, "bedrooms": 2, "filters": {"end_date": "2027-01-01"}}, "end_date"),
        ({"address": ADDRESS, "bedrooms": 2, "filters": {"end_date": "03/01/2026"}}, "end_date"),
        ({"latitude": float("nan"), "longitude": 2.0, "bedrooms": 2}, "latitude"),
    ],
)
def test_cross_argument_rules(arguments: dict, field: str) -> None:
    with pytest.raises(InputError) as error:
        query(**arguments)
    assert error.value.field == field


def test_what_a_valid_search_sends() -> None:
    assert query(address=f"  {ADDRESS} ", bedrooms=0) == {"address": ADDRESS, "bedrooms": 0}
    assert query(slug="springfield-il") == {"slug": "springfield-il"}
    assert query(latitude=39.8, longitude=-89.65, bedrooms=3, radius_miles=0.5) == {
        "latitude": 39.8, "longitude": -89.65, "bedrooms": 3, "radius_miles": 0.5,
    }  # fmt: skip
    sent = query(address=ADDRESS, bedrooms=2, filters={"baths": "1.5+", "end_date": "2025-06-30"})
    assert sent["baths"] == "1.5+" and sent["end_date"] == "2025-06-30"


def test_identity_ignores_case_spacing_and_stated_defaults() -> None:
    one = identity("summary", normal_search({"address": ADDRESS, "bedrooms": 2}))
    two = identity(
        "summary",
        normal_search(
            {"address": f"  {ADDRESS.upper()}  ", "bedrooms": 2.0, "look_back_days": 365}
        ),
    )
    other = identity("summary", normal_search({"address": ADDRESS, "bedrooms": 3}))
    unit = identity("summary", normal_search({"address": ADDRESS + " Unit 2", "bedrooms": 2}))
    assert one == two and one != other and one != unit
    assert one != identity("nearby_comps", normal_search({"address": ADDRESS, "bedrooms": 2}))


# ----------------------------------------------------------------- settlement


def response(status: int, body: bytes = b"", content_type: str = "application/json") -> ApiResponse:
    return ApiResponse(status, body, content_type, None, None, None)


GOOD = b'{"mean": 1, "median": 1, "samples": 3}'
ERROR = b'{"errors": ["no"], "error_type": null}'


@pytest.mark.parametrize(
    ("operation", "status", "body", "verdict"),
    [
        ("summary", 200, GOOD, Verdict.SUCCESS),
        ("summary", 200, b'{"unexpected": true}', Verdict.UNKNOWN),
        ("summary", 200, ERROR, Verdict.UNKNOWN),
        ("summary", 200, b"<html>", Verdict.UNKNOWN),
        ("summary", 200, b"[1, 2]", Verdict.UNKNOWN),
        ("summary", 200, b'{"mean": NaN}', Verdict.UNKNOWN),
        ("summary", 204, b"", Verdict.UNKNOWN),
        ("summary", 201, GOOD, Verdict.UNKNOWN),
        ("summary", 302, b"", Verdict.UNKNOWN),
        ("summary", 422, ERROR, Verdict.REFUSED),
        ("summary", 422, b"<html>proxy error</html>", Verdict.UNKNOWN),
        ("summary", 422, b'{"message": "not the documented shape"}', Verdict.UNKNOWN),
        ("summary", 400, ERROR, Verdict.UNKNOWN),
        ("summary", 500, ERROR, Verdict.UNKNOWN),
        ("summary", 429, b"", Verdict.RATE_LIMITED),
        ("atlas_facts", 400, ERROR, Verdict.REFUSED),
        ("batch_submit", 202, b'{"batch_id": "B-1", "properties_count": 2}', Verdict.SUCCESS),
        ("batch_submit", 202, b'{"batch_id": "../x"}', Verdict.UNKNOWN),
        ("batch_submit", 200, b'{"batch_id": "B-1"}', Verdict.UNKNOWN),
        ("pro_report_request", 202, b'{"status": "added to queue"}', Verdict.SUCCESS),
        ("pro_report_request", 200, b'{"status": "added to queue"}', Verdict.UNKNOWN),
        ("pro_report_status", 303, b"", Verdict.SUCCESS),
        ("pro_report_status", 400, ERROR, Verdict.UNKNOWN),
        # A token Rentometer doesn't know: 404 with its error body (observed live).
        ("pro_report_status", 404, ERROR, Verdict.REFUSED),
        ("auth", 401, ERROR, Verdict.REFUSED),
        ("auth", 403, ERROR, Verdict.UNKNOWN),
    ],
)
def test_the_settlement_table(operation: str, status: int, body: bytes, verdict: Verdict) -> None:
    assert classify(OPERATIONS[operation], response(status, body)).verdict is verdict


# ------------------------------------------------------------------ free tools

anyio_test = pytest.mark.anyio


@anyio_test
async def test_free_tools_touch_no_journal_and_spend_nothing(make_harness) -> None:
    h = make_harness({})
    h.json(
        "GET",
        "/api/v1/atlas/search",
        {"results": [{"slug": "springfield-il", "name": "Springfield, IL"}]},
    )
    h.json("GET", "/api/v1/whats_new", {"release_notes": [], "categories": {"api": "API"}})
    found = await h.call("rentometer_search_areas", query="Springfield IL")
    assert found["state"] == "ok" and found["cost"]["charged_this_call"] == 0
    assert found.get("next_steps") is None, "a paid follow-up is not offered when its tool is off"
    assert (await h.call("rentometer_list_release_notes"))["state"] == "empty"
    assert h.sent("/api/v1/atlas/search")[0].url.params["q"] == "Springfield IL"
    assert not h.state_dir.exists()


@anyio_test
async def test_search_needs_exactly_one_of_query_or_geoid(harness: Harness) -> None:
    for arguments in ({}, {"query": "Springfield", "geoid": "17167"}):
        result = await harness.call("rentometer_search_areas", **arguments)
        assert result["error"]["code"] == "invalid_argument"
    assert harness.requests == []


@anyio_test
async def test_the_metric_list_is_fetched_once_and_sliced_locally(harness: Harness) -> None:
    metrics = [
        {"key": f"acs.metric_{n}", "label": f"Metric {n}", "unit": "usd", "family": "acs",
         "area_types": ["place", "county"], "entitled": n % 2 == 0, "source_url": "https://www.census.gov/x"}
        for n in range(10)
    ]  # fmt: skip
    harness.json("GET", "/api/v1/atlas/metrics", {"metrics": metrics})
    first = await harness.call("rentometer_list_area_metrics", limit=2)
    assert first["data"]["matched"] == 5 and first["data"]["returned"] == 2
    assert "source_url" not in first["data"]["metrics"][0]
    second = await harness.call(
        "rentometer_list_area_metrics",
        offset=2,
        limit=2,
        area_type="city",
        detail="full",
        entitled_only=False,
    )
    assert second["data"]["matched"] == 10 and second["source"]["from_session_memory"] is True
    assert second["data"]["metrics"][0]["source_url"] == "https://www.census.gov/x"
    assert len(harness.sent("/api/v1/atlas/metrics")) == 1


@anyio_test
async def test_an_ambiguous_geoid_returns_the_candidates_and_costs_nothing(
    harness: Harness,
) -> None:
    harness.json(
        "GET",
        "/api/v1/atlas/facts",
        error_body(
            "Ambiguous geoid.",
            candidates=[
                {"slug": "a-county", "area_type": "county"},
                {"slug": "a-zip", "area_type": "zcta"},
            ],
        ),
        status=422,
    )
    result = await harness.call("rentometer_get_area_facts", geoid="17167")
    assert result["error"]["code"] == "ambiguous_geoid"
    assert result["data"]["candidates"][1] == {"slug": "a-zip", "area_type": "zcta"}
    assert result["cost"]["charged_this_call"] == 0 and result["cost"]["today"]["spent"] == 0


@anyio_test
async def test_area_facts_name_their_sources_and_leave_provenance_out_by_default(
    harness: Harness,
) -> None:
    harness.json(
        "GET",
        "/api/v1/atlas/facts",
        {
            "area": {"slug": "springfield-il", "name": "Springfield, IL"},
            "rent_breakdown": {"median": 1100, "bedroom_stats": {"2": {"mean": 1150, "count": 40}}},
            "facts": {"acs": {"median_household_income": 61000}, "hud_fmr": {"two_br": 1010}},
            "sources": {
                "acs": {
                    "name": "Census ACS",
                    "vintage": "2019-2023",
                    "summary_level": "place",
                    "metrics": [{"key": "x", "deep_link": "https://data.census.gov/t"}],
                }
            },
            "credits_remaining": 498,
            "token": "AREA-TOKEN-1",
        },
    )
    result = await harness.call("rentometer_get_area_facts", slug="springfield-il")
    # A figure can be quoted with its vintage either way; the long part is opt-in.
    assert result["data"]["sources"] == {
        "acs": {"name": "Census ACS", "vintage": "2019-2023", "summary_level": "place"}
    }
    # No tool takes an area lookup's token, so it isn't handed over.
    assert "token" not in result["data"] and "AREA-TOKEN-1" not in result["_text"]
    notes = " ".join(result["completeness"]["notes"])
    assert "Sources present: acs, hud_fmr" in notes and "not zero" in notes
    assert "include_sources=true" in notes
    assert result["data"]["facts"]["acs"]["median_household_income"] == 61000


@anyio_test
async def test_empty_listing_history_says_the_credit_was_still_spent(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/property_rents",
        {
            "formatted_address": ADDRESS,
            "count": 0,
            "property_listings": [],
            "premium_credits_remaining": 299,
        },
    )
    result = await harness.call("rentometer_get_property_rents", address=ADDRESS)
    assert result["state"] == "no_listings_in_window"
    assert "still spent" in result["summary"] and result["cost"]["charged_this_call"] == 1
    # A listing-history answer's balance did not include its own charge when
    # observed live, so it is not shown as the balance.
    assert "wallet_remaining" not in result["cost"]
    assert harness.sent("/api/v1/property_rents")[0].url.params["max_age"] == "30"


@anyio_test
async def test_the_screener_posts_its_filters_in_the_body(harness: Harness) -> None:
    harness.json(
        "POST", "/api/v1/atlas/screener", {"results": [{"slug": "a"}], "credits_remaining": 497}
    )
    result = await harness.call(
        "rentometer_screen_areas",
        area_type="city",
        filters=[{"metric": "acs.median_household_income", "min": 75000, "max": 125000}],
    )
    sent = harness.sent("/api/v1/atlas/screener")[0]
    assert sent.method == "POST" and b'"min":75000' in sent.content.replace(b" ", b"")
    assert result["cost"]["pool"] == "quickview" and result["cost"]["charged_this_call"] == 1
    bad = await harness.call(
        "rentometer_screen_areas", area_type="city", filters=[{"metric": "acs.x"}]
    )
    assert bad["error"]["field"] == "filters"


@anyio_test
async def test_a_server_error_on_a_free_call_charges_nothing(harness: Harness) -> None:
    harness.on("GET", "/api/v1/auth", httpx.Response(503, text="down"))
    result = await harness.call("rentometer_get_account")
    assert result["state"] == "error" and result["error"]["code"] == "unexpected_answer"
    assert result["cost"]["charged_this_call"] == 0


@anyio_test
async def test_rankings_send_their_filters_and_say_what_a_further_page_costs(
    harness: Harness,
) -> None:
    harness.json(
        "GET",
        "/api/v1/atlas/rankings",
        {
            "metric": {"key": "acs.median_household_income", "unit": "usd"},
            "area_type": "place",
            "total_candidates": 300,
            "rankings": [
                {"rank": 1, "slug": "a-city", "display_name": "A City", "value": 150000,
                 "links": [{"rel": "facts", "href": "/api/v1/atlas/facts?slug=a-city&auth_key=SIGNED-KEY-4"}]},
            ],
            "credits_remaining": 496,
        },
    )  # fmt: skip
    result = await harness.call(
        "rentometer_rank_areas", area_type="city", metric="acs.median_household_income", limit=1
    )
    sent = harness.sent("/api/v1/atlas/rankings")[0]
    assert dict(sent.url.params) == {
        "area_type": "city", "metric": "acs.median_household_income", "limit": "1", "offset": "0",
    }  # fmt: skip
    assert result["cost"]["pool"] == "quickview" and result["cost"]["charged_this_call"] == 1
    assert result["data"]["rankings"] == [
        {"rank": 1, "slug": "a-city", "display_name": "A City", "value": 150000}
    ]
    assert "SIGNED" not in result["_text"]
    assert "new credit" in " ".join(result["completeness"]["notes"])

    page_two = await harness.call(
        "rentometer_rank_areas",
        area_type="city",
        metric="acs.median_household_income",
        limit=1,
        offset=1,
    )
    assert page_two["cost"]["charged_this_call"] == 1, "another page is another paid request"
    assert len(harness.sent("/api/v1/atlas/rankings")) == 2
