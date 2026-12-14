"""Shared test harness.

Nothing in this suite touches the network or a real Rentometer account. Every
test runs with sockets blocked, a fake HTTP transport, a throwaway state folder
and made-up data: the addresses, tokens, batch ids and the API key are all
invented, and the key is a canary whose only job is to be searched for.
"""

from __future__ import annotations

import json
import socket
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from rentometer_local_mcp import redaction
from rentometer_local_mcp.config import load_settings
from rentometer_local_mcp.server import build_server

#: A made-up key. If it ever shows up anywhere but an Authorization header, a test fails.
CANARY_KEY = "rk_canary_7Qm2Zx9LpV4tB8nW3cY6hJ1dF5sK0aRe"

#: A made-up address used throughout.
ADDRESS = "100 Example Avenue, Springfield, IL"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any attempt to open a socket fails the test."""

    def refuse(*args: Any, **kwargs: Any) -> None:
        raise AssertionError("a test tried to open a network connection")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)


@pytest.fixture(autouse=True)
def clean_secrets() -> Iterator[None]:
    redaction.forget_secrets()
    yield
    redaction.forget_secrets()


class Clock:
    """Wall time and monotonic time that tests can move."""

    def __init__(self) -> None:
        self.moment = datetime(2026, 3, 10, 15, 0, 0, tzinfo=UTC)
        self.ticks = 1_000.0

    def now(self) -> datetime:
        return self.moment

    def monotonic(self) -> float:
        return self.ticks

    def advance(self, **delta: float) -> None:
        step = timedelta(**delta)
        self.moment += step
        self.ticks += step.total_seconds()


class Harness:
    """A server on a fake transport, with everything it sent on record."""

    ALL_ON: ClassVar[dict[str, str]] = {
        "RENTOMETER_DAILY_QUICKVIEW_CREDITS": "5",
        "RENTOMETER_DAILY_PREMIUM_CREDITS": "3",
        "RENTOMETER_DAILY_PRO_REPORT_CREDITS": "2",
        "RENTOMETER_MAX_BATCH_SIZE": "4",
    }

    def __init__(self, root: Path, env: dict[str, str] | None = None, *, key: bool = True) -> None:
        self.root = root
        self.state_dir = root / "state"
        self.env: dict[str, str] = {"RENTOMETER_STATE_DIR": str(self.state_dir)}
        if key:
            self.env["RENTOMETER_API_KEY"] = CANARY_KEY
        self.env.update(self.ALL_ON if env is None else env)
        self.clock = Clock()
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Handler | httpx.Response] = {}
        self.start()

    def start(self) -> None:
        """Build a fresh server process on the same state folder."""
        self.server, self.runtime, self.tools = build_server(
            load_settings(self.env),
            transport=httpx.MockTransport(self._handle),
            env=self.env,
            now=self.clock.now,
            clock=self.clock.monotonic,
        )

    restart = start

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        route = self.routes.get((request.method, request.url.path))
        if route is None:
            raise AssertionError(f"no fake response for {request.method} {request.url.path}")
        return route(request) if callable(route) else route

    def on(self, method: str, path: str, response: Handler | httpx.Response) -> None:
        self.routes[(method, path)] = response

    def json(self, method: str, path: str, body: Any, status: int = 200, **headers: str) -> None:
        self.on(method, path, httpx.Response(status, json=body, headers=headers))

    def sent(self, path: str | None = None) -> list[httpx.Request]:
        return [r for r in self.requests if path is None or r.url.path == path]

    async def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        """Call a tool and return its envelope. A protocol-level refusal comes
        back as ``{"tool_error": text}``."""
        try:
            result = await self.server.call_tool(tool, arguments)
        except ToolError as error:
            return {"tool_error": str(error)}
        envelope = result.structured_content
        assert isinstance(envelope, dict)
        assert json.loads(result.content[0].text) == envelope, "text and structure disagree"
        envelope["_is_error"] = result.is_error
        envelope["_text"] = result.content[0].text
        return envelope

    def journal_bytes(self) -> bytes:
        path = self.state_dir / "journal.json"
        return path.read_bytes() if path.exists() else b""

    def journal(self) -> dict[str, Any]:
        return json.loads(self.journal_bytes())


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


@pytest.fixture
def make_harness(tmp_path: Path) -> Callable[..., Harness]:
    def make(env: dict[str, str] | None = None, *, key: bool = True) -> Harness:
        return Harness(tmp_path, env, key=key)

    return make


# ---------------------------------------------------------------- fake bodies


def summary_body(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "address": "100 Example Ave, Springfield, IL 62701",
        "latitude": "39.800000",
        "longitude": "-89.650000",
        "bedrooms": 2,
        "baths": "1.5+",
        "building_type": "house",
        "look_back_days": 365,
        "mean": 1450.25,
        "median": 1400,
        "min": 900,
        "max": 2400,
        "percentile_25": 1200,
        "percentile_75": 1650.5,
        "std_dev": 310.123456,
        "samples": 42,
        "radius_miles": 1.25,
        "quickview_url": "https://www.rentometer.com/analysis/2-bed/example/TOKEN123/quickview",
        "credits_remaining": 499,
        "token": "TOKEN123",
        "links": [
            {
                "rel": "nearby comps",
                "href": "/api/v1/nearby_comps?token=TOKEN123&auth_key=SIGNED-KEY-1",
            }
        ],
    }
    body.update(extra)
    return body


def comps_body(**extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "search_address": "100 Example Ave, Springfield, IL 62701",
        "count": 37,
        "nearby_properties": [
            {
                "address": "102 Example Ave",
                "distance": 0.1,
                "price": 1500,
                "sqft": 1100,
                "bedrooms": "2",
                "baths": "1",
                "last_seen": "2026-02-01",
                "outlier": False,
            },
            {"address": "9 Sample Ct", "distance": 0.4, "price": 4100, "outlier": True},
        ],
        "credits_remaining": 299,
    }
    body.update(extra)
    return body


def error_body(*lines: str, error_type: str | None = None, **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"errors": list(lines) or ["Something was wrong."]}
    if error_type is not None:
        body["error_type"] = error_type
    body.update(extra)
    return body
