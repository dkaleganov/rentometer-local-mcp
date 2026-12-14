"""What must never leave: the key, signed links, identity, a caller's values in an error."""

from __future__ import annotations

import io
import logging

import httpx
import pytest

from rentometer_local_mcp import redaction
from rentometer_local_mcp.envelopes import provider_text
from rentometer_local_mcp.projection import SUMMARY, Generic, Stats, project
from tests.conftest import ADDRESS, CANARY_KEY, Harness, comps_body, error_body, summary_body

pytestmark = pytest.mark.anyio

MARKER = "ZZ-MARKER-VALUE-31337"

LEAKY_SUMMARY = summary_body(
    account_email="owner@example.test",
    user_id=424242,
    key_prefix=CANARY_KEY[:6],
    poll_url="https://www.rentometer.com/x?auth_key=SIGNED-KEY-2",
    brand_new_field={"anything": 1},
    quickview_url="https://www.rentometer.com/analysis/x/TOKEN123/quickview?auth_key=SIGNED-KEY-3&v=1",
    atlas=[
        {"slug": "springfield-il", "name": "Springfield, IL", "links": [{"href": "y?auth_key=S"}]}
    ],
)

FORBIDDEN = ("SIGNED-KEY", "auth_key", "owner@example.test", "424242", "poll_url", "key_prefix",
             "account_email", "user_id", "brand_new_field", '"links"')  # fmt: skip


async def test_links_identity_and_unknown_fields_are_dropped_and_counted(harness: Harness) -> None:
    harness.json("GET", "/api/v1/summary", LEAKY_SUMMARY)
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    for needle in FORBIDDEN:
        assert needle not in result["_text"], needle
    assert (
        result["data"]["quickview_url"]
        == "https://www.rentometer.com/analysis/x/TOKEN123/quickview?v=1"
    )
    assert result["completeness"]["omitted_fields"] == 7


async def test_the_account_tool_never_returns_identity(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/auth",
        {
            "authorized": True,
            "account_email": "owner@example.test",
            "user_id": 424242,
            "user_tier": "pro",
            "plan_name": "Pro Standard",
            "quickview_credits_remaining": 500,
            "premium_credits_remaining": 300,
            "pro_report_credits_remaining": 30,
        },
    )
    result = await harness.call("rentometer_get_account")
    assert "owner@example.test" not in result["_text"] and "424242" not in result["_text"]
    assert result["data"]["plan_name"] == "Pro Standard"
    assert result["data"]["premium_credits_remaining"] == 300


async def test_the_rate_limit_tool_never_returns_the_key_prefix(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/rate_limit",
        {
            "dimension": "api_key",
            "key_prefix": CANARY_KEY[:6],
            "tier": "pro",
            "windows": {"minute": {"limit": 60, "used": 1, "remaining": 59}},
        },
    )
    result = await harness.call("rentometer_get_rate_limit")
    assert CANARY_KEY[:6] not in result["_text"]
    assert result["data"]["windows"]["minute"]["remaining"] == 59


async def test_the_key_prefix_is_removed_even_under_an_allowed_name(harness: Harness) -> None:
    prefix = CANARY_KEY[:6]
    harness.json(
        "GET", "/api/v1/summary", summary_body(building_type=prefix, baths=f"see {prefix}.")
    )
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    assert prefix not in result["_text"]


async def test_the_key_never_appears_in_results_errors_logs_or_the_journal(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(redaction.RedactingFormatter("%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    try:
        texts: list[str] = []
        echo = error_body(f"Bad key {CANARY_KEY} for Bearer {CANARY_KEY}")
        outcomes = [
            httpx.Response(200, json=summary_body(building_type=f"k={CANARY_KEY}")),
            httpx.Response(401, json=echo),
            httpx.Response(422, json=echo),
            httpx.Response(500, text=f"trace {CANARY_KEY}"),
            httpx.Response(200, text=f"not json {CANARY_KEY}"),
        ]
        for number, outcome in enumerate(outcomes):
            harness.on("GET", "/api/v1/summary", outcome)
            result = await harness.call(
                "rentometer_get_rent_summary",
                address=f"{number} Example Road, Springfield, IL",
                bedrooms=1,
            )
            texts.append(result.get("_text") or result["tool_error"])
        pasted = await harness.call("rentometer_get_rent_summary", address=CANARY_KEY, bedrooms=99)
        texts.append(pasted["tool_error"])
        try:
            raise RuntimeError(f"boom {CANARY_KEY}")
        except RuntimeError:
            logging.getLogger("rentometer_local_mcp").exception("failed with %s", CANARY_KEY)
    finally:
        root.removeHandler(handler)

    for text in texts:
        assert CANARY_KEY not in text
    assert CANARY_KEY not in stream.getvalue()
    assert "RuntimeError at" in stream.getvalue() and "boom" not in stream.getvalue()
    assert CANARY_KEY.encode() not in harness.journal_bytes()
    for request in harness.requests:
        assert CANARY_KEY not in str(request.url)


async def test_the_journal_holds_no_address_token_or_result(harness: Harness) -> None:
    harness.json("GET", "/api/v1/summary", summary_body())
    harness.json("GET", "/api/v1/nearby_comps", comps_body())
    await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    await harness.call("rentometer_list_nearby_comps", token="TOKEN123")
    raw = harness.journal_bytes().decode()
    for needle in ("Example", "Springfield", "TOKEN123", "1400", "Sample"):
        assert needle not in raw, needle
    assert (harness.state_dir / "journal.json").stat().st_mode & 0o777 == 0o600
    assert harness.state_dir.stat().st_mode & 0o777 == 0o700


async def test_validation_errors_never_repeat_a_value(harness: Harness) -> None:
    cases = [
        ("rentometer_get_rent_summary", {"address": ADDRESS, "bedrooms": MARKER}),
        ("rentometer_get_rent_summary", {"address": ADDRESS, "bedrooms": 2, "baths": MARKER}),
        ("rentometer_get_rent_summary", {"address": ADDRESS, "bedrooms": 2, "end_date": MARKER}),
        ("rentometer_get_rent_summary", {"address": ADDRESS, "bedrooms": 2, MARKER: 1}),
        ("rentometer_list_nearby_comps", {"token": f"bad token {MARKER}"}),
        ("rentometer_rank_areas", {"area_type": MARKER, "metric": "acs.x"}),
        ("rentometer_get_batch", {"batch_id": f"../{MARKER}"}),
        (
            "rentometer_submit_batch",
            {"properties": [{"address": ADDRESS, "bedrooms": MARKER}], "expected_credits": 1},
        ),
        (
            "rentometer_get_rent_summary",
            {"address": MARKER, "latitude": 10.0, "longitude": 10.0, "bedrooms": 1},
        ),
        ("rentometer_get_rent_summary", {"slug": MARKER, "radius_miles": 1.0}),
    ]
    for tool, arguments in cases:
        result = await harness.call(tool, **arguments)
        text = result.get("tool_error") or result["_text"]
        assert MARKER not in text, (tool, text)
        assert "Nothing was sent" in text
    assert harness.requests == []


async def test_relayed_error_text_is_scrubbed(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/summary",
        error_body(
            f"Could not geocode '{ADDRESS.upper()}'. See https://www.rentometer.com/help?auth_key=SIGNED "
            "or write owner@example.test\u202e\x07"
        ),
        status=404,
    )
    result = await harness.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2)
    said = " ".join(result["error"]["rentometer_says"])
    assert "[your input]" in said and "[link removed]" in said and "[email removed]" in said
    for needle in ("EXAMPLE", "SIGNED", "owner@example.test", "\u202e", "\x07"):
        assert needle not in result["_text"], needle


def test_provider_text_is_bounded() -> None:
    lines = provider_text(["x" * 5_000] * 50, [])
    assert len(lines) == 8 and all(len(line) <= 300 for line in lines)


def test_text_that_could_hide_or_reorder_is_made_visible() -> None:
    stats = Stats()
    body = {"address": "1 Main\u202e St\u200b\x00\ud800", "mean": 1.5}
    data = project(body, SUMMARY, stats)
    assert data["address"] == "1 Main\\u202e St\\u200b\\u0000\\ud800"
    assert data["mean"] == 1.5 and stats.escaped_text == 1


def test_the_generic_form_drops_link_and_identity_names() -> None:
    stats = Stats()
    body = {
        "results": [
            {
                "slug": "a",
                "values": {"acs.median_household_income": 91000},
                "links": [{"href": "https://x.test/?auth_key=S"}],
                "owner_email": "a@b.test",
                "api_key": "nope",
                "next_url": "https://www.rentometer.com/p?auth_key=S&page=2",
                "weird key!": 1,
            }
        ],
        "credits_remaining": 4,
        "user_id": 7,
    }
    data = project(body, Generic(depth=5, list_limit=100), stats)
    row = data["results"][0]
    assert row == {
        "slug": "a",
        "values": {"acs.median_household_income": 91000},
        "next_url": "https://www.rentometer.com/p?page=2",
    }
    assert "user_id" not in data and data["credits_remaining"] == 4
    assert stats.omitted_fields == 5


def test_redaction_catches_bearer_tokens_and_signed_parameters() -> None:
    text = redaction.redact(
        "Authorization: Bearer abcdefghijklmnopqrstuvwx and /x?auth_key=abc123&y=1"
    )
    assert "abcdefghijklmnop" not in text and "abc123" not in text and "y=1" in text
    assert redaction.redact("bearer authentication failed") == "bearer authentication failed"
