"""Random histories of hiding, opening and hiding again, restored from every step.

Contract: docs/modules/room-visibility.md#a-room-that-was-opened-and-hidden-again.
``visibility_histories.py`` says what each restore has to keep. Many more seeds run every
week as NP-30.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.server.src.teamup_server.visibility_histories import run_history

#: Between them these reach a closed child whose trusted account is revoked and an owner who
#: was replaced and revoked, each before a second hiding, and a room hidden from its creation.
SEEDS = (1003, 1008, 1009)


@pytest.mark.parametrize("seed", SEEDS)
def test_every_restore_keeps_who_was_taken_off(tmp_path: Path, seed: int) -> None:
    history = run_history(tmp_path, seed, 40)
    assert len(history.copies) == len(history.steps) + 1 > 40
    # A change of the generator must not quietly empty a history of what it is here for.
    assert min(history.done[step] for step in ("hide", "open")) >= 2, history.steps
    assert history.done["revoke"], history.steps
