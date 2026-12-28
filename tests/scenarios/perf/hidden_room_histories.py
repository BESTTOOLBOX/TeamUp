"""NP-32: many seeded histories of a room that is hidden, opened and hidden again (#795).

Each history copies the Server's database after every step and restores every copy with the
final reconciliation ledger. ``tests/server/src/teamup_server/visibility_histories.py`` holds
the generator and what every restore has to keep. There is no model of the room. A few of
the same histories run on every pull request. Nothing here waits or measures a load, so
the only metric is the total time.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from tests._private import private_data_dir
from tests.scenarios import _results, _stack
from tests.scenarios.perf.benchmarks import BenchmarkFailure, metric, ms

BENCHMARK = "NP-32"
FIRST_SEED = 1000
STEPS = 40
HISTORIES = {"quick": 4, "weekly": 60}
WORKERS = 4
REQUIRED = (
    "enter", "leave", "remove", "trust", "revoke", "hand_over", "child", "close_child", "hide",
    "fail_to_hide", "open", "remove_from_the_open_room",
)


def play(root: str, seed: int) -> tuple[int, dict[str, int], str]:
    """One history in a worker process: its seed, the steps that succeeded, and what broke."""
    from tests.server.src.teamup_server.visibility_histories import run_history

    directory = Path(root) / f"seed-{seed}"
    directory.mkdir(mode=0o700)
    try:
        history = run_history(private_data_dir(directory), seed, STEPS)
    except AssertionError as error:  # accounts and rooms of the history are invented
        return seed, {}, str(error)
    _stack.remove_folder(directory)
    return seed, dict(history.done), ""


async def hidden_room_histories(ws, quick: bool, profile: str):
    first = int(os.environ.get("TEAMUP_HIDDEN_HISTORY_SEED", str(FIRST_SEED)))
    count = HISTORIES["quick" if quick else "weekly"]
    root = ws.path("histories")
    root.mkdir(mode=0o700)
    done: Counter[str] = Counter()
    broken: list[tuple[int, str]] = []
    started = time.perf_counter()

    def report():
        return [metric(
            BENCHMARK, "hidden_room_histories_total_time", "ms",
            {"profile": profile, "histories": count, "steps": STEPS},
            _results.single(ms(time.perf_counter() - started)),
            first_seed=first, steps_done=dict(done), broken_seeds=[seed for seed, _ in broken],
        )]

    loop = asyncio.get_running_loop()
    with ProcessPoolExecutor(min(WORKERS, os.cpu_count() or 1)) as pool:
        played = [loop.run_in_executor(pool, play, str(root), seed) for seed in range(first, first + count)]
        for finished in asyncio.as_completed(played):
            seed, steps, problem = await finished
            done.update(steps)
            if problem:
                broken.append((seed, problem))
    if broken:
        seed, problem = min(broken)
        raise BenchmarkFailure(
            f"NP-32: {len(broken)} of {count} histories broke; seed={seed} {problem}", report()
        )
    missing = [step for step in REQUIRED if not done[step]]
    if missing and not quick:  # four histories are too few to contain everything
        raise BenchmarkFailure(f"NP-32: no history contains {missing}", report())
    return report()


HISTORY_BENCHMARKS = {
    BENCHMARK: ("Histories of hiding and opening a room, restored from every step", hidden_room_histories),
}
