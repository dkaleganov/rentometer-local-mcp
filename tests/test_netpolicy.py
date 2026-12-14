"""The wire check, shown refusing requests the builder would never produce."""

from __future__ import annotations

import httpx
import pytest

from rentometer_local_mcp.client import NotSent, OutcomeUnknown, RentometerClient
from rentometer_local_mcp.config import ConfigurationError
from rentometer_local_mcp.netpolicy import (
    BASE_URL,
    OPERATIONS,
    PolicyError,
    build_request,
    check_request,
)
from tests.conftest import CANARY_KEY

SUMMARY = OPERATIONS["summary"]
STATUS = OPERATIONS["pro_report_status"]
REQUEST = OPERATIONS["pro_report_request"]
BATCH_STATUS = OPERATIONS["batch_status"]
BATCH_SUBMIT = OPERATIONS["batch_submit"]


def get(url: str, **kwargs: object) -> httpx.Request:
    return httpx.Request("GET", url, **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("request_", "operation"),
    [
        (get("http://www.rentometer.com/api/v1/summary"), SUMMARY),
        (get("https://rentometer.com/api/v1/summary"), SUMMARY),
        (get("https://www.rentometer.com.evil.test/api/v1/summary"), SUMMARY),
        (get("https://www.rentometer.com:8443/api/v1/summary"), SUMMARY),
        (get("https://user:pw@www.rentometer.com/api/v1/summary"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary#frag"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary/"), SUMMARY),
        (get(f"{BASE_URL}/api/v2/summary"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary/../auth"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary?api_key=x"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary?auth_key=x"), SUMMARY),
        (get(f"{BASE_URL}/api/v1/summary?address=a&undocumented=1"), SUMMARY),
        (httpx.Request("POST", f"{BASE_URL}/api/v1/summary"), SUMMARY),
        (httpx.Request("GET", f"{BASE_URL}/api/v1/summary", json={"a": 1}), SUMMARY),
        (httpx.Request("POST", f"{BASE_URL}/api/v1/batch_summary"), BATCH_SUBMIT),
        (get(f"{BASE_URL}/api/v1/summary", headers={"Authorization": "Bearer x"}), SUMMARY),
    ],
)
def test_the_wire_check_refuses(request_: httpx.Request, operation: object) -> None:
    with pytest.raises(PolicyError):
        check_request(request_, operation)  # type: ignore[arg-type]


def test_a_valid_call_to_another_operation_is_refused() -> None:
    """The free status poll and the paid report request are both GETs with a token."""
    paid = build_request(REQUEST, query={"token": "TOKEN123"})
    check_request(paid, REQUEST)
    with pytest.raises(PolicyError):
        check_request(paid, STATUS)
    with pytest.raises(PolicyError):
        check_request(build_request(STATUS, query={"token": "TOKEN123"}), REQUEST)


@pytest.mark.parametrize(
    "segment", ["../auth", "a/b", "a%2Fb", "a%2fb", "..", ".", "a?b", "a#b", "a b", "", "x" * 129]
)
def test_a_path_segment_must_be_a_plain_identifier(segment: str) -> None:
    with pytest.raises(PolicyError) as error:
        build_request(BATCH_STATUS, segment=segment)
    assert len(segment) < 3 or segment not in str(error.value)


@pytest.mark.parametrize("raw", ["/api/v1/batch_summary/a%2Fb", "/api/v1/batch_summary/a/b"])
def test_the_wire_check_reads_the_raw_path(raw: str) -> None:
    with pytest.raises(PolicyError):
        check_request(get(f"{BASE_URL}{raw}"), BATCH_STATUS)


def test_the_builder_refuses_what_an_operation_does_not_take() -> None:
    with pytest.raises(PolicyError):
        build_request(SUMMARY, query={"api_key": "x"})
    with pytest.raises(PolicyError):
        build_request(SUMMARY, query={"address": "a"}, body={"x": 1})
    with pytest.raises(PolicyError):
        build_request(BATCH_SUBMIT)
    with pytest.raises(PolicyError):
        build_request(SUMMARY, segment="x")


def test_the_tool_label_goes_only_where_it_is_documented() -> None:
    assert (
        build_request(SUMMARY, query={"address": "a"}, tool_tag="my-label").url.params["tool"]
        == "my-label"
    )
    assert "tool" not in build_request(OPERATIONS["auth"], tool_tag="my-label").url.params
    assert "tool" not in build_request(SUMMARY, query={"address": "a"}).url.params


def test_no_operation_is_reachable_twice_and_none_is_the_get_screener() -> None:
    pairs = [(op.method, op.path) for op in OPERATIONS.values()]
    assert len(pairs) == len(set(pairs)) == 16
    assert ("GET", "/api/v1/atlas/screener") not in pairs


# ------------------------------------------------------------------- client


def client(handler: object, key: str = CANARY_KEY) -> RentometerClient:
    return RentometerClient(
        timeout_seconds=5,
        key_reader=lambda: key,
        transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
    )


pytest_anyio = pytest.mark.anyio


@pytest_anyio
async def test_the_client_never_follows_a_redirect() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(302, headers={"Location": "https://elsewhere.test/steal"})

    response = await client(handler).send(build_request(SUMMARY, query={"address": "a"}), SUMMARY)
    assert response.status == 302 and len(seen) == 1


@pytest_anyio
async def test_the_client_sends_once_whatever_fails() -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(OutcomeUnknown):
        await client(handler).send(build_request(SUMMARY, query={"address": "a"}), SUMMARY)
    assert count == 1


@pytest_anyio
async def test_a_failed_connection_is_reported_as_not_sent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(NotSent):
        await client(handler).send(build_request(SUMMARY, query={"address": "a"}), SUMMARY)


@pytest_anyio
async def test_a_body_over_the_limit_is_abandoned() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * (SUMMARY.max_bytes + 1))

    with pytest.raises(OutcomeUnknown) as error:
        await client(handler).send(build_request(SUMMARY, query={"address": "a"}), SUMMARY)
    assert error.value.status == 200


@pytest_anyio
async def test_a_request_that_fails_the_check_never_carries_the_key() -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    stray = httpx.Request("GET", "https://elsewhere.test/api/v1/summary")
    with pytest.raises(PolicyError):
        await client(handler).send(stray, SUMMARY)
    assert sent == [] and "authorization" not in stray.headers


@pytest_anyio
async def test_proxy_settings_in_the_environment_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    captured: dict[str, object] = {}
    real = httpx.AsyncClient

    class Spy(real):  # type: ignore[misc, valid-type]
        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)
            super().__init__(**kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(httpx, "AsyncClient", Spy)
    await client(lambda request: httpx.Response(200, json={})).send(
        build_request(SUMMARY, query={"address": "a"}), SUMMARY
    )
    assert captured["trust_env"] is False and captured["follow_redirects"] is False


@pytest_anyio
async def test_an_unusable_key_is_refused_before_sending() -> None:
    def no_key() -> str:
        raise ConfigurationError("no key")

    broken = RentometerClient(
        timeout_seconds=5,
        key_reader=no_key,
        transport=httpx.MockTransport(lambda request: httpx.Response(200)),
    )
    with pytest.raises(ConfigurationError):
        await broken.send(build_request(SUMMARY, query={"address": "a"}), SUMMARY)
