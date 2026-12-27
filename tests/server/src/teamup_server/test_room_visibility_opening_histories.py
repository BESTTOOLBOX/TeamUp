"""Random histories of hiding, opening and hiding again, restored from every step.

Contract: docs/modules/room-visibility.md#a-room-that-was-opened-and-hidden-again.
``visibility_histories.py`` says what each restore has to keep. Many more seeds run every
week as NP-30.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.server.src.teamup_server.visibility_histories import run_history

#: Three histories of 40 steps, and what each has to contain so that a change of the
#: generator does not quietly empty them.
SEEDS = (1, 2, 4)


@pytest.mark.parametrize("seed", SEEDS)
def test_every_restore_keeps_who_was_taken_off(tmp_path: Path, seed: int) -> None:
    history = run_history(tmp_path, seed, 40)
    assert len(history.copies) == 41
    assert history.done["hide"] >= 2 and history.done["open"] >= 2, history.steps
