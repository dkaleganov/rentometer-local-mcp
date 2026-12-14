"""The tool definitions an agent reads, checked against a published rubric.

Glama's Tool Definition Quality Score (TDQS) grades exactly what ``tools/list``
returns: each tool's name, title, description, input schema, output schema and
hints. Its judgment calls need a model. Its structural rules don't, and those
are pinned here so a later edit can't quietly break one:

- a title that says more than the name,
- a description that isn't the name or the title again,
- a description on every argument,
- hints that never contradict the description,
- siblings named to mark a boundary, never to give an order,
- a result schema whose fields are described.

One rule is this server's own: a description never names a tool that the
owner's settings have switched off.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from rentometer_local_mcp.costs import TOOL_COSTS, cost_line, cost_of
from rentometer_local_mcp.descriptions import REFERENCE, TEXT, describe
from tests.conftest import Harness

QUICKVIEW = {"RENTOMETER_DAILY_QUICKVIEW_CREDITS": "5"}
PREMIUM = {"RENTOMETER_DAILY_PREMIUM_CREDITS": "3"}
PRO_REPORT = {"RENTOMETER_DAILY_PRO_REPORT_CREDITS": "2"}
BATCH = {"RENTOMETER_MAX_BATCH_SIZE": "4"}

#: Every way the owner's settings can switch groups of tools on, by name.
SETTINGS: dict[str, dict[str, str]] = {
    "nothing paid": {},
    "quickview": QUICKVIEW,
    "premium": PREMIUM,
    "pro report": PRO_REPORT,
    "quickview and premium": {**QUICKVIEW, **PREMIUM},
    "quickview and pro report": {**QUICKVIEW, **PRO_REPORT},
    "quickview with batches": {**QUICKVIEW, **BATCH},
    "batches without a cap": dict(BATCH),
    "everything": dict(Harness.ALL_ON),
}

pytestmark = pytest.mark.anyio

ALL_TOOLS = [entry.tool for entry in TOOL_COSTS]

#: The verbs tool names start with, after the server's prefix.
NAME = re.compile(r"^rentometer_(get|list|search|rank|screen|submit|request|save)_[a-z_]+$")

#: How a first sentence may begin: the action, as a plain verb.
OPENING_VERBS = {"Check", "Download", "Find", "Get", "List", "Order", "Queue", "Rank"} | {
    "Resolve",
    "Return",
}

#: Wording that tries to rank tools. A boundary can be described; a priority
#: is a tool-set problem that a description can't fix.
ORDERS = ("always call", "call this first", "first call", "must call", "before any other")


def described(schema: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    """Every property in a schema and in the models it refers to."""
    for name, prop in (schema.get("properties") or {}).items():
        yield name, prop
    for model, definition in (schema.get("$defs") or {}).items():
        for name, prop in (definition.get("properties") or {}).items():
            yield f"{model}.{name}", prop


async def served_tools(make_harness: Any, env: dict[str, str], tmp_path: Path) -> dict[str, Any]:
    harness = make_harness(env)
    return {tool.name: tool for tool in await harness.server.list_tools()}


@pytest.fixture
def everything(tmp_path: Path) -> dict[str, str]:
    folder = tmp_path / "reports"
    folder.mkdir()
    return {**Harness.ALL_ON, "RENTOMETER_DOWNLOAD_DIR": str(folder)}


# ---------------------------------------------------------------- the text


def test_every_tool_has_text_and_every_text_has_a_tool() -> None:
    assert set(TEXT) == set(ALL_TOOLS)


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_names_follow_one_pattern(tool: str) -> None:
    assert NAME.fullmatch(tool), tool


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_title_says_more_than_its_name(tool: str) -> None:
    title = TEXT[tool].title
    # TDQS calls a title meaningful when it differs from the name and is longer.
    assert title != tool and len(title) > len(tool), (tool, title)
    assert title.casefold() != describe(tool).casefold()


def test_titles_are_all_different() -> None:
    titles = [text.title for text in TEXT.values()]
    assert len(set(titles)) == len(titles)


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_a_description_is_never_its_name_or_title_again(tool: str) -> None:
    said = describe(tool).strip().casefold()
    assert said not in {tool.casefold(), TEXT[tool].title.casefold()}


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_the_first_sentence_is_the_action_and_names_no_other_tool(tool: str) -> None:
    purpose = TEXT[tool].purpose
    assert purpose.split()[0] in OPENING_VERBS, purpose
    assert purpose.endswith(".")
    # It reads the same whatever the owner switched on.
    assert not REFERENCE.findall(purpose)


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_the_cost_is_the_second_sentence(tool: str) -> None:
    text = TEXT[tool]
    assert describe(tool).startswith(f"{text.purpose} {cost_line(tool)} ")


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_every_part_is_a_whole_sentence(tool: str) -> None:
    for part in TEXT[tool].guidance:
        assert part == part.strip() and part.endswith("."), part
        assert "  " not in part


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_siblings_mark_a_boundary_and_never_give_an_order(tool: str) -> None:
    said = describe(tool)
    named = set(REFERENCE.findall(said))
    assert named, f"{tool} names no alternative"
    assert tool not in named, f"{tool} names itself"
    assert named <= set(ALL_TOOLS), named - set(ALL_TOOLS)
    assert not any(order in said.casefold() for order in ORDERS)


@pytest.mark.parametrize("tool", ALL_TOOLS)
def test_descriptions_stay_dense(tool: str) -> None:
    said = describe(tool, max_batch_rows=25)
    assert 300 <= len(said) <= 1900, (tool, len(said))
    assert "{" not in said
    # House style: plain punctuation.
    assert "\N{EM DASH}" not in said and "\N{EN DASH}" not in said


# ------------------------------------------------- what the server serves


async def test_everything_served_is_described_in_full(make_harness, everything, tmp_path) -> None:
    served = await served_tools(make_harness, everything, tmp_path)
    assert set(served) == set(ALL_TOOLS)
    for name, tool in served.items():
        # With every tool on, nothing is left out of a description.
        assert tool.description == describe(name, max_batch_rows=4), name
        assert tool.title == TEXT[name].title


async def test_every_argument_is_described(make_harness, everything, tmp_path) -> None:
    served = await served_tools(make_harness, everything, tmp_path)
    for name, tool in served.items():
        for argument, prop in described(tool.input_schema):
            said = prop.get("description", "")
            assert len(said) >= 15, f"{name}.{argument} is not described"
            assert "\N{EM DASH}" not in said


async def test_the_result_schema_describes_every_field(make_harness, everything, tmp_path) -> None:
    served = await served_tools(make_harness, everything, tmp_path)
    for name, tool in served.items():
        schema = tool.output_schema
        assert schema and schema.get("properties"), name
        for field, prop in described(schema):
            assert prop.get("description"), f"{name} result field {field} is not described"


async def test_hints_never_contradict_the_text(make_harness, everything, tmp_path) -> None:
    served = await served_tools(make_harness, everything, tmp_path)
    for name, tool in served.items():
        hints = tool.annotations
        assert hints is not None and hints.title == tool.title
        said = tool.description
        declared = (
            hints.read_only_hint,
            hints.destructive_hint,
            hints.idempotent_hint,
            hints.open_world_hint,
        )
        assert None not in declared, name
        # Nothing on this server deletes or overwrites.
        assert hints.destructive_hint is False
        if cost_of(name).is_paid:
            # Spending a credit changes the account, and a repeat can spend again.
            assert hints.read_only_hint is False and hints.idempotent_hint is False, name
            assert " Paid: spends " in said and "Free:" not in said
        else:
            assert " Free: uses no Rentometer credits. " in said and "Paid:" not in said
            writes = name == "rentometer_save_pro_report"
            assert hints.read_only_hint is (not writes), name
            assert hints.idempotent_hint is True, name
            assert ("Writes one new file" in said) is writes
        # Only the cost tool answers without contacting Rentometer.
        assert hints.open_world_hint is (name != "rentometer_get_costs")
        assert ("nothing is sent to Rentometer" in said) is (name == "rentometer_get_costs")


@pytest.mark.parametrize("label", list(SETTINGS))
async def test_a_description_never_names_a_tool_that_is_switched_off(
    make_harness, tmp_path, label: str
) -> None:
    served = await served_tools(make_harness, SETTINGS[label], tmp_path)
    assert served, label
    for name, tool in served.items():
        missing = set(REFERENCE.findall(tool.description)) - set(served)
        assert not missing, f"{label}: {name} names {sorted(missing)}"
        text = TEXT[name]
        assert tool.description.startswith(f"{text.purpose} {cost_line(name)} "), name
        # What is left still reads as sentences.
        assert "  " not in tool.description and tool.description.endswith(".")


async def test_the_report_folder_alone_adds_the_save_tool_and_its_mentions(
    make_harness, tmp_path
) -> None:
    folder = tmp_path / "reports"
    folder.mkdir()
    without = await served_tools(make_harness, PRO_REPORT, tmp_path)
    with_folder = await served_tools(
        make_harness, {**PRO_REPORT, "RENTOMETER_DOWNLOAD_DIR": str(folder)}, tmp_path
    )
    assert "rentometer_save_pro_report" not in without
    assert "rentometer_save_pro_report" in with_folder
    status = "rentometer_get_pro_report_status"
    assert "`rentometer_save_pro_report`" not in without[status].description
    assert "`rentometer_save_pro_report`" in with_folder[status].description
