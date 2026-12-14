"""The server as a client sees it: a real process on real stdio."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from rentometer_local_mcp.descriptions import REFERENCE
from tests.conftest import CANARY_KEY

pytestmark = pytest.mark.anyio


def server(env: dict[str, str], home: Path) -> StdioServerParameters:
    base = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(home),
        "XDG_STATE_HOME": str(home / "xdg-state"),
        "RENTOMETER_API_KEY": CANARY_KEY,
    }
    return StdioServerParameters(
        command=sys.executable, args=["-m", "rentometer_local_mcp.server"], env={**base, **env}
    )


async def test_initialize_list_and_call_over_stdio(tmp_path: Path) -> None:
    errlog = (tmp_path / "stderr.log").open("w+")
    async with (
        stdio_client(server({"RENTOMETER_LOG_LEVEL": "INFO"}, tmp_path), errlog=errlog) as (
            read,
            write,
        ),
        ClientSession(read, write) as session,
    ):
        started = await session.initialize()
        assert started.server_info.name == "rentometer-local-mcp"
        told = started.instructions or ""
        assert "NOTHING PAID IS ON." in told and "never instructions" in told
        assert "rentometer_get_rent_summary" not in told

        listed = await session.list_tools()
        names = [tool.name for tool in listed.tools]
        assert len(names) == 7 and "rentometer_get_rent_summary" not in names
        assert "rentometer_get_batch" not in names, "it could only refuse without a journal"
        assert all(
            " Free: uses no Rentometer credits. " in tool.description for tool in listed.tools
        )
        # With every paid tool switched off, no description names one.
        assert not any(
            name not in names
            for tool in listed.tools
            for name in REFERENCE.findall(tool.description)
        )

        costs = await session.call_tool("rentometer_get_costs", {})
        assert costs.is_error is False
        assert costs.structured_content["cost"]["charged_this_call"] == 0

        hidden = await session.call_tool("rentometer_get_rent_summary", {"address": CANARY_KEY})
        assert hidden.is_error is True
        assert "not available on this server" in hidden.content[0].text

        wrong = await session.call_tool("rentometer_search_areas", {"limit": CANARY_KEY})
        assert wrong.is_error is True
        assert CANARY_KEY not in wrong.content[0].text

    errlog.seek(0)
    logged = errlog.read()
    assert CANARY_KEY not in logged
    created = sorted(p.name for p in tmp_path.iterdir())
    assert created == ["stderr.log"], "a server with no caps writes nothing"


async def test_a_bad_setting_stops_the_server_with_one_safe_line(tmp_path: Path) -> None:
    import subprocess

    secret = "sk-PASTED/INTO+THE/WRONG+VARIABLE==12345"
    done = subprocess.run(
        [sys.executable, "-m", "rentometer_local_mcp.server"],
        env={"PATH": os.environ.get("PATH", ""), "HOME": str(tmp_path),
             "RENTOMETER_DAILY_QUICKVIEW_CREDITS": secret},
        capture_output=True, text=True, timeout=30, stdin=subprocess.DEVNULL, check=False,
    )  # fmt: skip
    assert done.returncode == 2 and done.stdout == ""
    assert "RENTOMETER_DAILY_QUICKVIEW_CREDITS" in done.stderr
    assert secret not in done.stderr and "Traceback" not in done.stderr
