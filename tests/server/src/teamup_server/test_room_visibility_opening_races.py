"""The opening of a hidden room against every other change of the same room.

Contract: the table of openings in docs/modules/room-visibility.md#concurrency-and-retries.
Two Servers work on one database; the first is held inside its transaction until the
second request was sent, and each pair is tried in both orders.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from teamup_server.collaboration import Collaboration

from tests.server.src.teamup_server.test_room_visibility_conversion_races import (
    _answer,
    _in_order,
)
from tests.server.src.teamup_server.test_room_visibility_conversion_restore import (
    Deployment,
    flags,
    inside,
    names,
    rows,
)

OPEN, HIDDEN = (0, "private"), (1, "private")
both_orders = pytest.mark.parametrize("opening_first", [True, False], ids=["opened-first", "opened-last"])

pytestmark = pytest.mark.usefixtures("quick_password_hash")


@pytest.fixture
def live(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


def _hidden(live: Deployment, *members: dict[str, str]) -> str:
    root = live.room()
    for member in members:
        live.join(member, root)
    live.convert(root)
    return root


def _race(live: Deployment, room_id: str, other, *, opening_first: bool) -> tuple[str, str]:
    """The answers of (the opening, the other request)."""
    revision = live.revision(room_id)

    def opening(svc: Collaboration):
        return svc.disable_room_visible_to(live.sessions["alice"], room_id, revision)

    if opening_first:
        return _in_order(live, opening, other)
    answered, opened = _in_order(live, other, opening)
    return opened, answered


def _assert_open(live: Deployment, *room_ids: str) -> None:
    """All of the opening is there, and nothing of the list is left."""
    assert flags(live.db, *room_ids) == [OPEN] * len(room_ids)
    for table in ("room_visible_to", "room_visible_to_fences"):
        assert rows(live.db, f"SELECT * FROM {table}") == []
    assert rows(live.db, "SELECT COUNT(*) FROM rooms WHERE frozen_visible_to IS NOT NULL") == [(0,)]


@both_orders
@pytest.mark.parametrize("by", ["agent", "human"])
def test_a_grant(live: Deployment, opening_first: bool, by: str) -> None:
    root = _hidden(live)

    def grant(svc: Collaboration):
        if by == "agent":
            return svc.grant_room_visibility(live.lead["token"], root, "erin")
        return svc.grant_room_visibility_as_account(live.sessions["alice"], root, "erin")

    answers = _race(live, root, grant, opening_first=opening_first)
    assert answers == (("ok", "conflict") if opening_first else ("ok", "ok"))
    _assert_open(live, root)


@both_orders
def test_a_revoke(live: Deployment, opening_first: bool) -> None:
    root = _hidden(live)
    live.svc.grant_room_visibility(live.lead["token"], root, "erin")
    answers = _race(
        live, root, lambda svc: svc.revoke_room_visibility(live.sessions["alice"], root, "erin"),
        opening_first=opening_first,
    )
    assert answers == (("ok", "conflict") if opening_first else ("ok", "ok"))
    assert ("visible_to_revoked" in {e["kind"] for e in live.entries()}) is not opening_first
    _assert_open(live, root)


@both_orders
def test_an_open_join_of_a_listed_account(live: Deployment, opening_first: bool) -> None:
    erin = live.enroll("erin", "Erin")
    root = _hidden(live)
    live.svc.grant_room_visibility(live.lead["token"], root, "erin")
    answers = _race(live, root, lambda svc: svc.join_room(erin["token"], root), opening_first=opening_first)
    assert answers == (("ok", "forbidden") if opening_first else ("ok", "ok"))
    assert (erin["member_id"] in inside(live.db, root)) is not opening_first
    _assert_open(live, root)


@both_orders
def test_a_forced_removal(live: Deployment, opening_first: bool) -> None:
    bob = live.enroll("bobby", "Bob")
    root = _hidden(live, bob)
    membership = live.membership(root, bob)
    answers = _race(
        live, root,
        lambda svc: svc.remove_room_member(live.lead["token"], root, bob["member_id"], membership),
        opening_first=opening_first,
    )
    assert answers == ("ok", "ok")
    # In either order the ledger holds it for a restore, and the open room has no fence.
    assert [e["kind"] for e in live.entries()].count("visible_to_fenced") == 1
    assert rows(live.db, "SELECT * FROM room_visible_to_fences") == []
    _assert_open(live, root)
    assert _answer(lambda: live.svc.join_room(bob["token"], root)) == "forbidden"
    live.invite(root, bob)
    live.join(bob, root)


@both_orders
@pytest.mark.parametrize("visible_to", [None, []], ids=["ordinary", "named-hidden"])
def test_a_new_child(live: Deployment, opening_first: bool, visible_to: list[str] | None) -> None:
    root = _hidden(live)
    answers = _race(
        live, root, lambda svc: svc.create_linked_room(
            live.lead["token"], root, "Side", "R", "P", "since_joining", "side-1", visible_to=visible_to
        ),
        opening_first=opening_first,
    )
    refused = opening_first and visible_to is not None
    assert answers == ("ok", "conflict" if refused else "ok")
    children = [row[0] for row in rows(live.db, "SELECT room_id FROM child_rooms")]
    assert len(children) == (0 if refused else 1)
    _assert_open(live, root, *children)


@both_orders
def test_an_archive(live: Deployment, opening_first: bool) -> None:
    root = _hidden(live)
    answers = _race(
        live, root, lambda svc: svc.archive_room(live.lead["token"], root), opening_first=opening_first
    )
    assert answers == (("ok", "ok") if opening_first else ("room_archived", "ok"))
    ((frozen,),) = rows(live.db, "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", root)
    closure = next(e for e in live.entries() if e["kind"] == "private_room_closed")["payload"]
    if opening_first:
        _assert_open(live, root)
        assert "frozen_visible_to" not in closure
    else:
        assert flags(live.db, root) == [HIDDEN]
        assert frozen == f'["{live.owners["alice"]}"]'
        assert closure["frozen_visible_to"] == [live.owners["alice"]]


@both_orders
def test_the_closure_at_the_grace_deadline(live: Deployment, opening_first: bool) -> None:
    """The deadline itself refuses the opening, so the order of the commits cannot matter."""
    root = _hidden(live)
    live.svc.record_leadership_heartbeat(live.lead["token"])
    live.clock.advance(minutes=2)
    live.svc.sweep_private_rooms()
    live.clock.advance(hours=24)
    answers = _race(live, root, lambda svc: svc.sweep_private_rooms(), opening_first=opening_first)
    assert answers == ("room_archived", "ok")
    assert flags(live.db, root) == [HIDDEN]
    assert rows(live.db, "SELECT archive_reason FROM rooms WHERE room_id = ?", root) == [
        ("trusted_leadership_lost",)
    ]


def test_two_people_open_at_once(live: Deployment) -> None:
    bob = live.enroll("bobby", "Bob")
    root = _hidden(live, bob)
    live.trust(root, add=("bobby",))
    live.deputy(root, bob)
    revision = live.revision(root)
    answers = _race(
        live, root, lambda svc: svc.disable_room_visible_to(live.sessions["bobby"], root, revision),
        opening_first=True,
    )
    assert answers == ("ok", "conflict")
    assert live.revision(root) == revision + 1
    assert rows(live.db, "SELECT COUNT(*) FROM room_log WHERE kind = 'visible_to_disabled'") == [(1,)]
    _assert_open(live, root)


@both_orders
def test_a_hiding(live: Deployment, opening_first: bool) -> None:
    root = _hidden(live)
    revision, entries = live.revision(root), len(live.entries())
    answers = _race(
        live, root, lambda svc: svc.enable_room_visible_to(live.sessions["alice"], root, revision),
        opening_first=opening_first,
    )
    assert answers == ("ok", "conflict")
    assert len(live.entries()) == entries
    _assert_open(live, root)


@both_orders
def test_the_public_switch(live: Deployment, opening_first: bool) -> None:
    root = _hidden(live)
    revision = live.revision(root)
    answers = _race(
        live, root, lambda svc: svc.update_room_visibility(live.sessions["alice"], root, revision, "public"),
        opening_first=opening_first,
    )
    assert answers == ("ok", "conflict")
    _assert_open(live, root)


@both_orders
def test_a_trusted_pool_change(live: Deployment, opening_first: bool) -> None:
    root = _hidden(live)
    revision = live.revision(root)
    answers = _race(
        live, root,
        lambda svc: svc.update_trusted_pool_directly(
            live.sessions["alice"], root, revision, [live.owners["dave"]], []
        ),
        opening_first=opening_first,
    )
    assert answers == (("ok", "conflict") if opening_first else ("conflict", "ok"))
    if opening_first:
        _assert_open(live, root)
        assert names(live.db, "room_trusted_pool", root) == {"alice"}
    else:
        assert flags(live.db, root) == [HIDDEN]
        assert names(live.db, "room_visible_to", root) == {"alice", "dave"}
