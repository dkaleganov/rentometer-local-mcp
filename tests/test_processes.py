"""The cap across real, separate processes on one state folder.

The other journal tests put two journal objects in one process. Here every
"AI client" is its own operating-system process, with real time and a real
file lock, because that is the claim the README makes: several clients on one
machine share one cap.

No network and no fake transport are involved: this is the journal alone.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from rentometer_local_mcp.costs import CreditType
from rentometer_local_mcp.journal import Journal

CAP = 3

WORKER = r"""
import os, sys, time
from pathlib import Path

import anyio

from rentometer_local_mcp.costs import CreditType
from rentometer_local_mcp.journal import CapReached, Journal, JournalError

state, name, start, mode = sys.argv[1:5]
pool = CreditType.QUICKVIEW
journal = Journal(Path(state), {pool: 3}, lookup_window_seconds=0, lock_timeout_seconds=30)


async def run() -> str:
    deadline = time.monotonic() + 30
    while not os.path.exists(start) and time.monotonic() < deadline:
        await anyio.sleep(0.005)
    try:
        async with journal.locked() as txn:
            try:
                item = txn.reserve(pool, 1, name, "lookup", tool="worker")
            except CapReached:
                return "cap"
            await anyio.sleep(0.05)  # the request in flight, with the lock held
            if mode == "die":
                os._exit(9)  # killed after the intent is on disk, before it settles
            txn.commit(item)
            return "spent"
    except JournalError:
        return "lock-timeout"


print(anyio.run(run))
"""


def launch(state: Path, name: str, start: Path, mode: str = "live") -> subprocess.Popen[str]:
    return subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", WORKER, str(state), name, str(start), mode],
        stdout=subprocess.PIPE,
        text=True,
        env={"PATH": os.environ.get("PATH", "")},
    )


def race(state: Path, start: Path, names: list[str]) -> list[str]:
    """Start every worker, let them all go at once, and collect what each did."""
    workers = [launch(state, name, start) for name in names]
    time.sleep(0.3)  # all of them are up and waiting on the start file
    start.touch()
    outcomes = sorted(worker.communicate(timeout=60)[0].strip() for worker in workers)
    assert all(worker.returncode == 0 for worker in workers)
    return outcomes


def standing(state: Path) -> dict[str, int]:
    seen = Journal(state, {CreditType.QUICKVIEW: CAP}, lookup_window_seconds=0).peek(
        CreditType.QUICKVIEW
    )
    return {"spent": seen.spent, "held": seen.held, "unknown": seen.unknown}


def events(state: Path) -> list[str]:
    return [json.loads(line)["event"] for line in (state / "ledger.jsonl").read_text().splitlines()]


def test_six_processes_on_one_folder_spend_exactly_the_cap(tmp_path: Path) -> None:
    state = tmp_path / "state"
    outcomes = race(state, tmp_path / "go", [f"client-{n}" for n in range(6)])
    assert outcomes == ["cap", "cap", "cap", "spent", "spent", "spent"]
    assert standing(state) == {"spent": CAP, "held": 0, "unknown": 0}
    assert events(state) == ["charged"] * CAP


def test_a_killed_process_leaves_its_credit_counted_and_the_rest_stop_at_the_cap(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    start = tmp_path / "go"
    start.touch()
    doomed = launch(state, "doomed", start, "die")
    doomed.communicate(timeout=60)
    assert doomed.returncode == 9
    # Read without the lock, the intent is still there: nobody may call it unknown yet.
    assert standing(state) == {"spent": 0, "held": 1, "unknown": 0}

    start.unlink()
    outcomes = race(state, start, [f"client-{n}" for n in range(4)])
    assert outcomes == ["cap", "cap", "spent", "spent"]
    assert standing(state) == {"spent": 2, "held": 0, "unknown": 1}
    # The first process to hold the lock found the dead one's intent and said so.
    assert events(state) == ["found_unsettled", "charged", "charged"]
