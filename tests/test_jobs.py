"""Batches and reports: jobs Rentometer finishes after the call returns."""

from __future__ import annotations

import httpx
import pytest

from rentometer_local_mcp.downloads import report_file_name, save_report
from tests.conftest import Harness, error_body, summary_body

pytestmark = pytest.mark.anyio

BATCH = "/api/v1/batch_summary"
REQUEST = "/api/v1/request_pro_report"
STATUS = "/api/v1/pro_report_status"
DOWNLOAD = "/api/v1/download_pro_report"
PDF = b"%PDF-1.7\n" + b"0" * 200 + b"\n%%EOF\n"


def rows(count: int) -> list[dict]:
    return [{"address": f"{n} Sample Street, Springfield, IL", "bedrooms": 2} for n in range(count)]


def accept(h: Harness, batch_id: str = "BATCH-abc123", count: int = 3) -> None:
    h.json(
        "POST",
        BATCH,
        {
            "batch_id": batch_id,
            "status": "pending",
            "properties_count": count,
            "poll_url": f"https://www.rentometer.com/api/v1/batch_summary/{batch_id}?auth_key=SIGNED",
        },
        status=202,
    )


async def submit(h: Harness, count: int = 3, **extra: object) -> dict:
    return await h.call(
        "rentometer_submit_batch", properties=rows(count), expected_credits=count, **extra
    )


async def test_a_batch_holds_its_credits_until_it_settles(harness: Harness) -> None:
    accept(harness)
    queued = await submit(harness)

    assert queued["state"] == "queued"
    assert queued["cost"]["quoted_credits"] == 3 and queued["cost"]["charged_this_call"] is None
    assert queued["cost"]["basis"].startswith("pending")
    assert queued["cost"]["today"] == {"cap": 5, "spent": 0, "held": 3, "unknown": 0, "left": 2}
    assert queued["data"] == {
        "batch_id": "BATCH-abc123",
        "status": "pending",
        "properties_count": 3,
    }
    assert "SIGNED" not in queued["_text"] and "poll_url" not in queued["_text"]

    path = f"{BATCH}/BATCH-abc123"
    harness.json("GET", path, {"batch_id": "BATCH-abc123", "status": "processing"})
    running = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert running["state"] == "processing"
    assert harness.journal()["open"][0]["state"] == "queued"

    harness.clock.advance(seconds=6)
    harness.json(
        "GET",
        path,
        {
            "batch_id": "BATCH-abc123",
            "status": "completed",
            "total_requested": 3,
            "total_successful": 2,
            "total_failed": 1,
            "credits_charged": 2,
            "credits_remaining": 497,
            "results": [
                {"input": rows(3)[0], "status": "ok", "summary": summary_body()},
                {"input": rows(3)[1], "status": "ok", "summary": summary_body()},
                {
                    "input": rows(3)[2],
                    "status": "insufficient_data",
                    "summary": None,
                    "error": "Too few comps",
                },
            ],
        },
    )
    done = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123", limit=2)
    assert done["state"] == "completed"
    assert done["data"]["results_total"] == 3 and done["data"]["results_returned"] == 2
    assert "charged 2 QuickView credits" in " ".join(done["completeness"]["notes"])
    assert "links" not in done["_text"]

    record = harness.journal()
    assert record["open"] == [] and record["spent"]["quickview"] == 2

    polls = len(harness.sent(path))
    page_two = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123", offset=2)
    assert page_two["data"]["results"][0]["status"] == "insufficient_data"
    assert len(harness.sent(path)) == polls, "paging a finished batch sends nothing"
    assert harness.journal()["spent"]["quickview"] == 2, "settled exactly once"


async def test_expected_credits_must_equal_the_row_count(harness: Harness) -> None:
    accept(harness)
    wrong = await harness.call("rentometer_submit_batch", properties=rows(3), expected_credits=2)
    assert (
        wrong["error"]["code"] == "invalid_argument"
        and wrong["error"]["field"] == "expected_credits"
    )
    assert harness.requests == []


async def test_a_batch_over_the_owners_limit_is_refused(harness: Harness) -> None:
    accept(harness, count=5)
    too_many = await submit(harness, 5)
    assert too_many["error"]["field"] == "properties"
    assert "RENTOMETER_MAX_BATCH_SIZE" in too_many["error"]["message"]
    assert harness.requests == []


async def test_a_batch_over_the_daily_cap_is_refused(make_harness) -> None:
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "2", "RENTOMETER_MAX_BATCH_SIZE": "4"})
    accept(h)
    refused = await submit(h, 3)
    assert refused["error"]["code"] == "daily_cap_reached"
    assert h.requests == []


async def test_the_same_property_twice_is_refused(harness: Harness) -> None:
    accept(harness, count=2)
    twice = [
        {"address": "5 Sample Street, Springfield, IL", "bedrooms": 2},
        {"address": "5 sample street,  SPRINGFIELD, il", "bedrooms": 2, "look_back_days": 365},
    ]
    result = await harness.call("rentometer_submit_batch", properties=twice, expected_credits=2)
    assert "twice" in result["error"]["message"]
    assert harness.requests == []


async def test_a_batch_is_not_submitted_twice_even_reordered_or_after_a_restart(
    harness: Harness,
) -> None:
    accept(harness)
    await submit(harness)
    harness.restart()
    again = await harness.call(
        "rentometer_submit_batch", properties=list(reversed(rows(3))), expected_credits=3
    )
    assert again["error"]["code"] == "blocked_queued"
    assert again["data"] == {"batch_id": "BATCH-abc123"}
    assert len(harness.sent(BATCH)) == 1


async def test_a_lost_reply_to_a_batch_is_unknown_and_blocked(harness: Harness) -> None:
    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=request)

    harness.on("POST", BATCH, drop)
    lost = await submit(harness)
    assert lost["state"] == "unknown"
    assert lost["cost"]["today"]["unknown"] == 3

    accept(harness)
    harness.restart()
    assert (await submit(harness))["error"]["code"] == "blocked_unknown"
    assert len(harness.sent(BATCH)) == 1


async def test_a_row_count_that_does_not_match_is_not_trusted(harness: Harness) -> None:
    accept(harness, count=2)
    result = await submit(harness, 3)
    assert result["state"] == "queued"
    record = harness.journal()["open"][0]
    assert record["state"] == "unknown" and record["ref"] == "BATCH-abc123"
    harness.json("GET", f"{BATCH}/BATCH-abc123", {"batch_id": "BATCH-abc123", "status": "pending"})
    assert (await harness.call("rentometer_get_batch", batch_id="BATCH-abc123"))[
        "state"
    ] == "pending"


async def test_a_finished_batch_with_no_usable_charge_settles_at_its_whole_hold(
    make_harness,
) -> None:
    """A finished batch can charge at most every row. Counting that, today,
    is as careful as holding the credits and doesn't block next month's caps."""
    h = make_harness({"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "3", "RENTOMETER_MAX_BATCH_SIZE": "3"})
    accept(h)
    await submit(h)
    h.json("GET", f"{BATCH}/BATCH-abc123", {"batch_id": "BATCH-abc123", "status": "failed"})
    done = await h.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert done["state"] == "failed"
    assert "all 3 held credits are counted as spent today" in " ".join(
        done["completeness"]["notes"]
    )
    state = h.journal()
    assert state["open"] == [] and state["spent"]["quickview"] == 3
    assert (await h.call("rentometer_get_costs"))["data"]["pools"]["quickview"]["today"] == {
        "cap": 3, "spent": 3, "held": 0, "unknown": 0, "left": 0,
    }  # fmt: skip

    # The next UTC day the cap is whole again and a lookup goes out.
    h.clock.advance(days=1)
    h.restart()
    h.json("GET", "/api/v1/summary", {"mean": 1, "median": 1, "samples": 12, "token": "T-NEXT-1"})
    result = await h.call(
        "rentometer_get_rent_summary", address="5 Sample Street, Springfield, IL", bedrooms=2
    )
    assert result["cost"]["charged_this_call"] == 1
    assert result["cost"]["today"] == {"cap": 3, "spent": 1, "held": 0, "unknown": 0, "left": 2}


@pytest.mark.parametrize("charged", [-1, "3", 2.5, None, True])
async def test_a_charge_that_is_not_a_whole_number_counts_the_whole_hold(
    harness: Harness, charged: object
) -> None:
    accept(harness)
    await submit(harness)
    harness.json(
        "GET",
        f"{BATCH}/BATCH-abc123",
        {"batch_id": "BATCH-abc123", "status": "completed", "credits_charged": charged},
    )
    await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    state = harness.journal()
    assert state["open"] == [] and state["spent"]["quickview"] == 3


async def test_a_charge_above_the_hold_is_counted_as_reported(harness: Harness) -> None:
    accept(harness)
    await submit(harness)
    harness.json(
        "GET",
        f"{BATCH}/BATCH-abc123",
        {"batch_id": "BATCH-abc123", "status": "completed", "credits_charged": 9, "results": []},
    )
    done = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert "more than the 3 held. All 9 are counted as spent today" in " ".join(
        done["completeness"]["notes"]
    )
    state = harness.journal()
    assert state["open"] == [] and state["spent"]["quickview"] == 9
    # Over the cap of 5: nothing more goes out today.
    refused = await harness.call(
        "rentometer_get_rent_summary", address="5 Sample Street, Springfield, IL", bedrooms=2
    )
    assert refused["error"]["code"] == "daily_cap_reached"
    assert refused["cost"]["today"]["left"] == 0


async def test_a_batch_that_is_still_running_keeps_its_hold(harness: Harness) -> None:
    accept(harness)
    await submit(harness)
    harness.json(
        "GET",
        f"{BATCH}/BATCH-abc123",
        {"batch_id": "BATCH-abc123", "status": "processing", "credits_charged": 0},
    )
    await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert harness.journal()["open"][0]["credits"] == 3


def test_the_publish_step_never_writes_over_a_file(tmp_path) -> None:
    """The tool looks for a saved report before it downloads, so its tests
    never reach the publish step's own refusal. This one does: a file with
    other content is already under the report's name."""
    folder = (tmp_path / "reports").resolve()
    folder.mkdir()
    name = report_file_name("TOKEN123")
    theirs = b"%PDF-1.7\nsomething the owner already had\n%%EOF\n"
    (folder / name).write_bytes(theirs)
    saved = save_report(folder, "TOKEN123", PDF)
    assert saved.written is False and saved.size_bytes == len(theirs)
    assert (folder / name).read_bytes() == theirs, "the file under that name was replaced"
    assert [p.name for p in folder.iterdir()] == [name], "no staging file is left"


async def test_only_batches_this_server_submitted_can_be_read(harness: Harness) -> None:
    result = await harness.call("rentometer_get_batch", batch_id="SOMEONE-ELSES")
    assert result["error"]["code"] == "unknown_batch"
    assert harness.requests == []


@pytest.mark.parametrize("batch_id", ["../auth", "a/b", "a%2Fb", "a?x=1", "a b", ""])
async def test_a_batch_id_that_is_not_a_plain_segment_never_reaches_a_url(
    harness: Harness, batch_id: str
) -> None:
    result = await harness.call("rentometer_get_batch", batch_id=batch_id)
    assert ("tool_error" in result and batch_id not in result["tool_error"]) or batch_id == ""
    assert harness.requests == []


async def test_polling_too_soon_sends_nothing(harness: Harness) -> None:
    accept(harness)
    await submit(harness)
    path = f"{BATCH}/BATCH-abc123"
    harness.json("GET", path, {"batch_id": "BATCH-abc123", "status": "pending"})
    await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    soon = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert "too soon" in " ".join(soon["completeness"]["notes"])
    assert len(harness.sent(path)) == 1


async def test_a_report_is_charged_once_and_not_requested_twice(harness: Harness) -> None:
    harness.json(
        "GET",
        REQUEST,
        {
            "status": "added to queue",
            "token": "TOKEN123",
            "pro_report_credits_remaining": 29,
            "links": [
                {
                    "rel": "check status",
                    "href": "/api/v1/pro_report_status?token=TOKEN123&auth_key=SIGNED",
                }
            ],
        },
        status=202,
    )
    queued = await harness.call("rentometer_request_pro_report", token="TOKEN123")
    assert queued["state"] == "queued"
    assert queued["cost"]["pool"] == "pro_report" and queued["cost"]["charged_this_call"] == 1
    assert queued["cost"]["estimated_usd"]["high"] == pytest.approx(2.90)
    assert queued["cost"]["wallet_remaining"] == 29
    assert "SIGNED" not in queued["_text"]

    harness.restart()
    again = await harness.call("rentometer_request_pro_report", token="TOKEN123")
    assert again["error"]["code"] == "blocked_recent"
    assert len(harness.sent(REQUEST)) == 1


async def test_a_token_from_an_area_lookup_cannot_buy_a_report(harness: Harness) -> None:
    harness.json(
        "GET",
        "/api/v1/atlas/facts",
        {
            "area": {"slug": "springfield-il"},
            "facts": {},
            "token": "AREATOKEN",
            "credits_remaining": 498,
        },
    )
    await harness.call("rentometer_get_area_facts", slug="springfield-il")
    refused = await harness.call("rentometer_request_pro_report", token="AREATOKEN")
    assert refused["error"]["field"] == "token"
    assert harness.sent(REQUEST) == []


@pytest.mark.parametrize(
    ("response", "state"),
    [
        (httpx.Response(202, json={"status": "in queue, retry later", "retry_after": 5}), "queued"),
        (
            httpx.Response(
                303, headers={"Location": "https://files.example/r.pdf?auth_key=SIGNED"}
            ),
            "ready",
        ),
        (
            httpx.Response(
                303,
                json={
                    "status": "ready",
                    "links": [{"rel": "download", "href": "x?auth_key=SIGNED"}],
                },
            ),
            "ready",
        ),
        (
            httpx.Response(400, json={"status": "not requested", "token": "TOKEN123"}),
            "not_requested",
        ),
    ],
)
async def test_report_status_states(harness: Harness, response: httpx.Response, state: str) -> None:
    harness.on("GET", STATUS, response)
    result = await harness.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert result["state"] == state
    assert "SIGNED" not in result["_text"] and "files.example" not in result["_text"]
    assert len(harness.requests) == 1, "a redirect is read, never followed"


async def test_an_unexpected_400_is_not_read_as_not_requested(harness: Harness) -> None:
    harness.json("GET", STATUS, error_body("Bad request."), status=400)
    result = await harness.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert result["state"] == "error" and result["error"]["code"] == "unexpected_answer"


async def test_a_report_that_exists_settles_an_unknown_request(harness: Harness) -> None:
    harness.on("GET", REQUEST, httpx.Response(504, text="gateway timeout"))
    lost = await harness.call("rentometer_request_pro_report", token="TOKEN123")
    assert lost["state"] == "unknown"

    harness.on("GET", STATUS, httpx.Response(202, json={"status": "in queue, retry later"}))
    status = await harness.call("rentometer_get_pro_report_status", token="TOKEN123")
    assert "now counted as spent" in " ".join(status["completeness"]["notes"])
    record = harness.journal()
    assert record["open"] == [] and record["spent"]["pro_report"] == 1
    assert (await harness.call("rentometer_request_pro_report", token="TOKEN123"))["error"][
        "code"
    ] == "blocked_recent"


async def test_saving_a_report(make_harness, tmp_path) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    h = make_harness({**Harness.ALL_ON, "RENTOMETER_DOWNLOAD_DIR": str(folder)})
    h.on(
        "GET",
        DOWNLOAD,
        httpx.Response(200, content=PDF, headers={"Content-Type": "application/pdf"}),
    )

    saved = await h.call("rentometer_save_pro_report", token="TOKEN123")
    name = report_file_name("TOKEN123")
    assert saved["state"] == "saved"
    assert saved["data"]["file_name"] == name and saved["data"]["size_bytes"] == len(PDF)
    assert str(folder) not in saved["_text"], "the folder path stays out of the transcript"
    assert h.sent(DOWNLOAD)[0].url.params["download"] == "true"
    assert (folder / name).read_bytes() == PDF
    assert sorted(p.name for p in folder.iterdir()) == [name], "no partial file is left"
    assert (folder / name).stat().st_mode & 0o777 == 0o600

    again = await h.call("rentometer_save_pro_report", token="TOKEN123")
    assert again["state"] == "already_saved"
    assert len(h.sent(DOWNLOAD)) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(
            200, content=b"<html>not a pdf</html>", headers={"Content-Type": "application/pdf"}
        ),
        httpx.Response(200, content=PDF, headers={"Content-Type": "text/html"}),
        httpx.Response(
            200, content=b"%PDF-1.7 truncated", headers={"Content-Type": "application/pdf"}
        ),
        httpx.Response(302, headers={"Location": "https://storage.example/report.pdf"}),
        httpx.Response(404, json=error_body("Report not ready.")),
    ],
)
async def test_a_bad_download_saves_nothing(
    make_harness, tmp_path, response: httpx.Response
) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    h = make_harness({**Harness.ALL_ON, "RENTOMETER_DOWNLOAD_DIR": str(folder)})
    h.on("GET", DOWNLOAD, response)
    result = await h.call("rentometer_save_pro_report", token="TOKEN123")
    assert result["_is_error"] is True
    assert list(folder.iterdir()) == []
    assert len(h.requests) == 1, "a redirect to another host is not followed"


async def test_an_answer_about_another_batch_settles_nothing(harness: Harness) -> None:
    accept(harness)
    await submit(harness)
    harness.json(
        "GET",
        f"{BATCH}/BATCH-abc123",
        {
            "batch_id": "SOME-OTHER-BATCH",
            "status": "completed",
            "credits_charged": 0,
            "results": [],
        },
    )
    result = await harness.call("rentometer_get_batch", batch_id="BATCH-abc123")
    assert result["state"] == "error" and result["error"]["code"] == "unexpected_answer"
    record = harness.journal()
    assert record["open"][0]["state"] == "queued" and record["open"][0]["credits"] == 3
    assert record["spent"]["quickview"] == 0
