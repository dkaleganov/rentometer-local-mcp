"""The paid path: one credit, one request, one honest receipt."""

from __future__ import annotations

import anyio
import httpx
import pytest

from tests.conftest import ADDRESS, CANARY_KEY, Harness, comps_body, error_body, summary_body

pytestmark = pytest.mark.anyio

SUMMARY = "/api/v1/summary"
COMPS = "/api/v1/nearby_comps"


async def summary(h: Harness, **extra: object) -> dict:
    return await h.call("rentometer_get_rent_summary", address=ADDRESS, bedrooms=2, **extra)


async def test_success_spends_one_credit_and_says_so(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    result = await summary(harness)

    assert result["state"] == "ok" and result["_is_error"] is False
    assert result["attribution"].startswith("Data from Rentometer")
    cost = result["cost"]
    assert cost["pool"] == "quickview"
    assert cost["quoted_credits"] == 1 and cost["charged_this_call"] == 1
    assert cost["today"] == {"cap": 5, "spent": 1, "held": 0, "unknown": 0, "left": 4}
    assert cost["wallet_remaining"] == 499
    assert cost["estimated_usd"]["low"] == pytest.approx(0.0499)
    assert cost["estimated_usd"]["high"] == pytest.approx(0.099)
    assert "2026-12-14" in cost["estimated_usd"]["basis"]
    assert len(harness.sent(SUMMARY)) == 1


async def test_numbers_pass_through_unchanged(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    data = (await summary(harness))["data"]
    assert data["mean"] == 1450.25
    assert data["median"] == 1400
    assert data["percentile_75"] == 1650.5
    assert data["std_dev"] == 310.123456
    assert data["latitude"] == "39.800000"


async def test_the_key_travels_only_in_the_authorization_header(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    request = harness.sent(SUMMARY)[0]
    assert request.headers["authorization"] == f"Bearer {CANARY_KEY}"
    assert CANARY_KEY not in str(request.url)
    assert "api_key" not in request.url.params
    assert request.url.host == "www.rentometer.com" and request.url.scheme == "https"


async def test_a_repeat_is_answered_from_memory_at_no_charge(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    again = await summary(harness)

    assert len(harness.sent(SUMMARY)) == 1
    assert again["cost"]["charged_this_call"] == 0
    assert "memory" in again["cost"]["basis"]
    assert again["source"]["from_session_memory"] is True
    assert again["cost"]["today"]["spent"] == 1
    assert again["data"]["median"] == 1400


@pytest.mark.parametrize(
    "variant",
    [
        {"address": "  100   EXAMPLE avenue, springfield, il "},
        {"look_back_days": 365},
    ],
)
async def test_spelling_out_a_default_or_changing_case_is_the_same_call(
    harness: Harness, variant: dict
) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    arguments = {"address": ADDRESS, "bedrooms": 2, **variant}
    again = await harness.call("rentometer_get_rent_summary", **arguments)
    assert again["cost"]["charged_this_call"] == 0
    assert len(harness.sent(SUMMARY)) == 1


async def test_refresh_buys_the_lookup_again(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    again = await summary(harness, refresh=True)
    assert len(harness.sent(SUMMARY)) == 2
    assert again["cost"]["charged_this_call"] == 1
    assert again["cost"]["today"]["spent"] == 2


async def test_quote_only_prices_the_call_and_sends_nothing(harness: Harness) -> None:
    quote = await summary(harness, quote_only=True)
    assert quote["state"] == "quote" and quote["_is_error"] is False
    assert quote["cost"]["quoted_credits"] == 1 and quote["cost"]["charged_this_call"] == 0
    assert "would spend 1 QuickView credit" in quote["summary"]
    assert harness.requests == []
    assert not harness.state_dir.exists(), "a quote must not create the journal"


async def test_the_cap_refuses_before_anything_is_sent(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    h.json("GET", SUMMARY, summary_body())
    await summary(h)
    refused = await h.call(
        "rentometer_get_rent_summary", address="7 Other Road, Springfield, IL", bedrooms=1
    )

    assert refused["state"] == "refused" and refused["_is_error"] is True
    assert refused["error"]["code"] == "daily_cap_reached"
    assert "RENTOMETER_DAILY_QUICKVIEW_CREDITS" in refused["error"]["message"]
    assert refused["cost"]["charged_this_call"] == 0
    assert len(h.sent(SUMMARY)) == 1


async def test_spend_survives_a_restart(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "2"})
    h.json("GET", SUMMARY, summary_body())
    await summary(h)
    h.restart()

    costs = await h.call("rentometer_get_costs")
    assert costs["data"]["pools"]["quickview"]["today"]["spent"] == 1

    await h.call("rentometer_get_rent_summary", address="7 Other Road, Springfield, IL", bedrooms=1)
    third = await h.call(
        "rentometer_get_rent_summary", address="8 Third Lane, Springfield, IL", bedrooms=1
    )
    assert third["error"]["code"] == "daily_cap_reached"
    assert len(h.sent(SUMMARY)) == 2


async def test_after_a_restart_the_same_lookup_is_not_bought_again_silently(
    harness: Harness,
) -> None:
    harness.json("GET", SUMMARY, summary_body())
    await summary(harness)
    harness.restart()

    again = await summary(harness)
    assert again["error"]["code"] == "blocked_recent"
    assert "refresh=true" in again["error"]["message"]
    assert len(harness.sent(SUMMARY)) == 1

    bought = await summary(harness, refresh=True)
    assert bought["state"] == "ok" and len(harness.sent(SUMMARY)) == 2


async def test_no_answer_is_unknown_counted_and_blocked(harness: Harness) -> None:
    def time_out(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    harness.on("GET", SUMMARY, time_out)
    lost = await summary(harness)

    assert lost["state"] == "unknown" and lost["_is_error"] is True
    assert lost["cost"]["charged_this_call"] is None
    assert lost["cost"]["today"] == {"cap": 5, "spent": 0, "held": 0, "unknown": 1, "left": 4}
    assert len(harness.sent(SUMMARY)) == 1, "no retry"

    harness.json("GET", SUMMARY, summary_body())
    for extra in ({}, {"refresh": True}):
        blocked = await summary(harness, **extra)
        assert blocked["error"]["code"] == "blocked_unknown"
    assert len(harness.sent(SUMMARY)) == 1, "refresh must not override an unknown"


async def test_an_unknown_still_blocks_after_a_restart_and_lapses_after_a_day(
    harness: Harness,
) -> None:
    harness.on("GET", SUMMARY, httpx.Response(502, text="<html>bad gateway</html>"))
    assert (await summary(harness))["state"] == "unknown"

    harness.restart()
    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness))["error"]["code"] == "blocked_unknown"

    harness.clock.advance(hours=25)
    harness.restart()
    assert (await summary(harness))["state"] == "ok"
    assert len(harness.sent(SUMMARY)) == 2


async def test_a_balance_read_never_releases_an_unknown(harness: Harness) -> None:
    harness.on("GET", SUMMARY, httpx.Response(500, text="oops"))
    await summary(harness)
    harness.json(
        "GET",
        "/api/v1/auth",
        {"authorized": True, "quickview_credits_remaining": 500, "premium_credits_remaining": 300},
    )
    await harness.call("rentometer_get_account")
    costs = await harness.call("rentometer_get_costs")
    assert costs["data"]["pools"]["quickview"]["today"]["unknown"] == 1


@pytest.mark.parametrize("status", [401, 402, 403, 404, 422])
async def test_a_documented_refusal_releases_the_credit(harness: Harness, status: int) -> None:
    harness.json("GET", SUMMARY, error_body("The request could not be processed."), status=status)
    refused = await summary(harness)

    assert refused["state"] == "refused"
    assert refused["cost"]["charged_this_call"] == 0
    assert "only successful calls use a credit" in refused["cost"]["basis"]
    assert refused["cost"]["today"]["spent"] == 0 and refused["cost"]["today"]["unknown"] == 0
    assert harness.journal()["refused"]["quickview"] == 1


async def test_a_refusal_status_without_rentometers_error_body_is_unknown(harness: Harness) -> None:
    harness.on("GET", SUMMARY, httpx.Response(403, text="<html>Access denied</html>"))
    result = await summary(harness)
    assert result["state"] == "unknown"
    assert result["cost"]["today"]["unknown"] == 1


async def test_a_success_status_with_the_wrong_body_is_unknown(harness: Harness) -> None:
    harness.json("GET", SUMMARY, {"hello": "world"})
    result = await summary(harness)
    assert result["state"] == "unknown"
    assert result["cost"]["today"]["unknown"] == 1


async def test_too_many_refusals_pause_the_pool(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "1"})
    h.json("GET", SUMMARY, error_body("Address not found."), status=404)
    for number in range(5):
        result = await h.call(
            "rentometer_get_rent_summary",
            address=f"{number} Nowhere Road, Springfield, IL",
            bedrooms=1,
        )
        assert result["error"]["code"] == "not_found"
    paused = await h.call(
        "rentometer_get_rent_summary", address="99 Nowhere Road, Springfield, IL", bedrooms=1
    )
    assert paused["error"]["code"] == "too_many_refusals"
    assert len(h.sent(SUMMARY)) == 5


async def test_a_rate_limit_starts_a_cooldown_that_sends_nothing(harness: Harness) -> None:
    harness.on("GET", SUMMARY, httpx.Response(429, headers={"Retry-After": "40"}))
    limited = await summary(harness)
    assert limited["error"]["code"] == "rate_limited"
    assert limited["error"]["retry_after_seconds"] == 40
    assert limited["cost"]["today"]["spent"] == 0 and limited["cost"]["today"]["unknown"] == 0

    harness.json("GET", "/api/v1/auth", {"authorized": True})
    assert (await summary(harness))["error"]["code"] == "rate_limited"
    assert (await harness.call("rentometer_get_account"))["error"]["code"] == "rate_limited"
    assert len(harness.requests) == 1

    harness.clock.advance(seconds=41)
    assert (await harness.call("rentometer_get_account"))["state"] == "ok"


async def test_a_connection_failure_charges_nothing_and_blocks_nothing(harness: Harness) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    harness.on("GET", SUMMARY, refuse)
    failed = await summary(harness)
    assert failed["error"]["code"] == "not_connected"
    assert failed["cost"]["today"] == {"cap": 5, "spent": 0, "held": 0, "unknown": 0, "left": 5}

    harness.json("GET", SUMMARY, summary_body())
    assert (await summary(harness))["state"] == "ok"


async def test_a_cancelled_call_leaves_an_unknown_on_disk(harness: Harness) -> None:
    async def hang(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(30)
        return httpx.Response(200, json=summary_body())

    harness.runtime.client._transport = httpx.MockTransport(hang)
    with anyio.move_on_after(0.2):
        await summary(harness)

    record = harness.journal()
    assert [item["state"] for item in record["open"]] == ["unknown"]
    assert record["spent"]["quickview"] == 0


async def test_without_a_key_nothing_is_sent(make_harness) -> None:
    h = make_harness(key=False)
    result = await summary(h)
    assert result["error"]["code"] == "no_api_key"
    assert "RENTOMETER_API_KEY" in result["error"]["message"]
    assert h.requests == []


async def test_comps_by_token_and_by_address_are_one_call(harness: Harness) -> None:
    harness.json("GET", SUMMARY, summary_body())
    harness.json("GET", COMPS, comps_body())
    first = await summary(harness)
    token = first["data"]["token"]
    assert next(step["tool"] for step in first["next_steps"]) == "rentometer_list_nearby_comps"

    by_token = await harness.call("rentometer_list_nearby_comps", token=token)
    assert by_token["cost"]["pool"] == "premium" and by_token["cost"]["charged_this_call"] == 1
    assert harness.sent(COMPS)[0].url.params["token"] == token

    by_address = await harness.call("rentometer_list_nearby_comps", address=ADDRESS, bedrooms=2)
    assert by_address["cost"]["charged_this_call"] == 0
    assert len(harness.sent(COMPS)) == 1
    notes = " ".join(by_token["completeness"]["notes"])
    assert "sampled 37 listings" in notes and "outliers" in notes


async def test_the_balance_confirms_the_charge_when_it_can(harness: Harness) -> None:
    harness.json("GET", "/api/v1/auth", {"authorized": True, "quickview_credits_remaining": 500})
    await harness.call("rentometer_get_account")
    harness.json("GET", SUMMARY, summary_body(credits_remaining=499))
    result = await summary(harness)
    assert "wallet balance fell by the same amount" in result["cost"]["basis"]


async def test_a_journal_that_fails_after_the_send_is_never_reported_as_nothing_sent(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rentometer_local_mcp.journal import Journal, JournalError

    harness.json("GET", SUMMARY, error_body("Address not found."), status=404)
    real_write = Journal._write
    writes = {"count": 0}

    def flaky(self: Journal, state: object) -> None:
        writes["count"] += 1
        if writes["count"] > 2:  # the fresh journal and the intent succeed; the release fails
            raise JournalError("The spend journal can't be written.")
        real_write(self, state)  # type: ignore[arg-type]

    monkeypatch.setattr(Journal, "_write", flaky)
    refused = await summary(harness)
    assert refused["error"]["code"] == "not_found"
    assert "Nothing was sent" not in refused["error"]["message"]

    monkeypatch.setattr(Journal, "_write", real_write)
    harness.restart()
    costs = await harness.call("rentometer_get_costs")
    assert costs["data"]["pools"]["quickview"]["today"]["unknown"] == 0
    assert costs["data"]["pools"]["quickview"]["today"]["held"] == 1, "the intent survived on disk"


async def test_a_journal_that_cannot_record_the_intent_sends_nothing(
    harness: Harness, monkeypatch: pytest.MonkeyPatch
) -> None:
    from rentometer_local_mcp.journal import Journal, JournalError

    def broken(self: Journal, state: object) -> None:
        raise JournalError("The spend journal can't be written.")

    monkeypatch.setattr(Journal, "_write", broken)
    harness.json("GET", SUMMARY, summary_body())
    refused = await summary(harness)
    assert refused["error"]["code"] == "journal_unavailable"
    assert "Nothing was sent" in refused["error"]["message"]
    assert harness.requests == []
