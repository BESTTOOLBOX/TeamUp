"""A conversion against every other change of the same room, on two connections.

Contract: docs/modules/room-visibility.md#concurrency-and-retries. Two Servers work on one
database. The first is stopped inside its write transaction, the second one's request is
sent, and only then may the first go on. Each pair is tried in both orders, so every
outcome is the one that the commit order dictates; nothing waits for a clock.
"""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError

from tests.server.src.teamup_server.test_room_visibility_conversion_restore import (
    Deployment,
    flags,
    inside,
    names,
    rows,
)

WAIT = 60  # a bound for a broken run; a correct one never waits for it


class HeldClock:
    """The first Server's clock. It stops the first call made inside a write transaction."""

    def __init__(self, deployment: Deployment) -> None:
        self.deployment = deployment
        self.armed = False
        self.entered, self.release = threading.Event(), threading.Event()

    def __call__(self) -> datetime:
        if self.armed and self._writing():
            self.armed = False
            self.entered.set()
            assert self.release.wait(WAIT)
        return self.deployment.clock()

    def _writing(self) -> bool:
        with closing(sqlite3.connect(self.deployment.db, timeout=0, isolation_level=None)) as probe:
            try:
                probe.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as error:
                if error.sqlite_errorcode & 0xFF not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                return True
            probe.execute("ROLLBACK")
            return False


def _answer(call: Callable[[], object]) -> str:
    try:
        call()
    except CollaborationError as refused:
        reason = getattr(refused, "reason", None)
        return refused.code + (f":{reason}" if reason else "")
    return "ok"


def _in_order(
    live: Deployment, first: Callable[[Collaboration], object], second: Callable[[Collaboration], object]
) -> tuple[str, str]:
    """Hold ``first`` inside its transaction until ``second`` was sent from another Server."""
    clock = HeldClock(live)
    one = Collaboration(
        live.db, {}, clock=clock, reconciliation_ledger_path=live.ledger, allow_room_hiding=True
    )
    two = live.serve(live.db)
    clock.armed = True
    with ThreadPoolExecutor(2) as pool:
        leading = pool.submit(_answer, lambda: first(one))
        try:
            assert clock.entered.wait(WAIT), "the first request never wrote"
            sent = threading.Event()
            trailing = pool.submit(lambda: (sent.set(), _answer(lambda: second(two)))[1])
            assert sent.wait(WAIT)
            assert not trailing.done()
        finally:
            clock.release.set()
        answers = leading.result(WAIT), trailing.result(WAIT)
    one.close()
    two.close()
    return answers


@pytest.fixture
def live(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


def _race(live: Deployment, room_id: str, other, *, conversion_first: bool) -> tuple[str, str]:
    """The answers of (the conversion, the other request)."""
    revision = live.revision(room_id)

    def convert(svc: Collaboration):
        return svc.enable_room_visible_to(live.sessions["alice"], room_id, revision)

    if conversion_first:
        return _in_order(live, convert, other)
    answered, converted = _in_order(live, other, convert)
    return converted, answered


def _assert_whole(live: Deployment, *hidden: str) -> None:
    """All of the conversion is there: members and trust are on the list, nothing else is open."""
    marks = ",".join("?" for _ in hidden)
    assert flags(live.db, *hidden) == [(1, "private")] * len(hidden)
    for table, owner in (("room_members", "m.owner_id"), ("room_trusted_pool", "t.owner_id")):
        join = "JOIN members AS m USING (member_id)" if table == "room_members" else ""
        assert rows(
            live.db,
            f"SELECT t.room_id FROM {table} AS t {join} WHERE t.room_id IN ({marks}) "
            f"AND {owner} NOT IN (SELECT owner_id FROM room_visible_to WHERE room_id = ?)",
            *hidden, hidden[0],
        ) == []
    assert rows(live.db, "SELECT kind, COUNT(*) FROM room_visible_to_decisions GROUP BY kind") == [
        ("visible_to_enabled", 1)
    ]


both_orders = pytest.mark.parametrize("conversion_first", [True, False], ids=["converted-first", "converted-last"])


def test_two_people_convert_at_once(live: Deployment) -> None:
    root = live.room()
    bob = live.enroll("bobby", "Bob")
    live.join(bob, root)
    live.trust(root, add=("bobby",))
    ((epoch, membership),) = rows(
        live.db, "SELECT l.leadership_epoch, m.membership_id FROM room_leadership AS l JOIN room_members AS m "
        "USING (room_id) WHERE l.room_id = ? AND m.member_id = ?", root, bob["member_id"],
    )
    live.svc.appoint_room_deputy(live.lead["token"], root, epoch, bob["member_id"], membership)
    revision = live.revision(root)

    answers = _race(
        live, root, lambda svc: svc.enable_room_visible_to(live.sessions["bobby"], root, revision),
        conversion_first=True,
    )

    assert answers == ("ok", "conflict")
    assert live.revision(root) == revision + 1
    assert [e["kind"] for e in live.entries()].count("visible_to_enabled") == 1
    _assert_whole(live, root)


@both_orders
def test_a_join(live: Deployment, conversion_first: bool) -> None:
    root, erin = live.room(), live.enroll("erin", "Erin")
    answers = _race(live, root, lambda svc: svc.join_room(erin["token"], root), conversion_first=conversion_first)
    # Whoever got in before the commit is inside and listed; whoever did not finds nothing.
    assert answers == (("ok", "not_found") if conversion_first else ("ok", "ok"))
    assert names(live.db, "room_visible_to", root) == ({"alice"} if conversion_first else {"alice", "erin"})
    assert (erin["member_id"] in inside(live.db, root)) is not conversion_first
    _assert_whole(live, root)


@both_orders
def test_a_share_token(live: Deployment, conversion_first: bool) -> None:
    root, erin = live.room("private"), live.enroll("erin", "Erin")
    token = live.svc.create_room_share(live.lead["token"], root, str(uuid4()))["share_token"]
    answers = _race(
        live, root, lambda svc: svc.redeem_room_share(erin["token"], root, token),
        conversion_first=conversion_first,
    )
    assert answers == (("ok", "forbidden") if conversion_first else ("ok", "ok"))
    assert (erin["member_id"] in inside(live.db, root)) is not conversion_first
    _assert_whole(live, root)


@both_orders
def test_an_invitation(live: Deployment, conversion_first: bool) -> None:
    root, erin = live.room(), live.enroll("erin", "Erin")
    answers = _race(
        live, root, lambda svc: svc.invite_to_room(live.lead["token"], root, erin["member_id"], "inv-1"),
        conversion_first=conversion_first,
    )
    assert answers == (("ok", "conflict:account_not_visible") if conversion_first else ("ok", "ok"))
    assert rows(live.db, "SELECT status FROM room_invitations") == ([] if conversion_first else [("revoked",)])
    _assert_whole(live, root)


@both_orders
def test_a_grant(live: Deployment, conversion_first: bool) -> None:
    root = live.room()
    answers = _race(
        live, root, lambda svc: svc.grant_room_visibility(live.lead["token"], root, "erin"),
        conversion_first=conversion_first,
    )
    # Before the conversion there is no list to add to.
    assert answers == (("ok", "ok") if conversion_first else ("ok", "conflict"))
    assert names(live.db, "room_visible_to", root) == ({"alice", "erin"} if conversion_first else {"alice"})
    _assert_whole(live, root)


@both_orders
def test_a_trusted_pool_change(live: Deployment, conversion_first: bool) -> None:
    root = live.room()
    answers = _race(
        live, root,
        lambda svc: svc.update_trusted_pool_directly(live.sessions["alice"], root, 1, [live.owners["dave"]], []),
        conversion_first=conversion_first,
    )
    # Both name the policy revision, so whoever comes second has to look again.
    assert answers == (("ok", "conflict") if conversion_first else ("conflict", "ok"))
    if conversion_first:
        _assert_whole(live, root)
    else:
        assert flags(live.db, root) == [(0, "public")]


@both_orders
@pytest.mark.parametrize("visibility", ["public", "private", None])
def test_a_new_child(live: Deployment, conversion_first: bool, visibility: str | None) -> None:
    root = live.room()
    answers = _race(
        live, root, lambda svc: svc.create_linked_room(
            live.lead["token"], root, "Side", "R", "P", "since_joining", "side-1", visibility=visibility
        ),
        conversion_first=conversion_first,
    )
    children = [row[0] for row in rows(live.db, "SELECT room_id FROM child_rooms")]
    if not conversion_first and visibility != "private":
        # The child is public by request or by default, and stops the conversion.
        assert answers == ("conflict", "ok")
        assert flags(live.db, root, *children) == [(0, "public")] * 2
        return
    assert answers == (("ok", "conflict") if visibility == "public" else ("ok", "ok"))
    assert len(children) == (0 if visibility == "public" else 1)
    _assert_whole(live, root, *children)


@both_orders
def test_an_archive(live: Deployment, conversion_first: bool) -> None:
    root, erin = live.room(), live.enroll("erin", "Erin")
    answers = _race(
        live, root, lambda svc: svc.archive_room(live.lead["token"], root), conversion_first=conversion_first
    )
    assert answers == (("ok", "ok") if conversion_first else ("room_archived", "ok"))
    ((frozen,),) = rows(live.db, "SELECT frozen_visible_to FROM rooms WHERE room_id = ?", root)
    if conversion_first:
        assert frozen == f'["{live.owners["alice"]}"]'
        _assert_whole(live, root)
        assert _answer(lambda: live.svc.join_room(erin["token"], root)) == "not_found"
    else:
        assert frozen is None and flags(live.db, root) == [(0, "public")]


def _with_lost_child(live: Deployment) -> tuple[str, str, dict[str, str]]:
    """A root that stays open, and bobby's private child that closed for lost leadership."""
    root, bob = live.room(), live.enroll("bobby", "Bob")
    live.join(bob, root)
    child = live.svc.create_linked_room(
        bob["token"], root, "Side", "R", "P", "since_joining", "side-1", visibility="private"
    )["room_id"]
    live.ack(bob, child)
    for member in (live.lead, bob):
        live.svc.record_leadership_heartbeat(member["token"])
    for _ in range(50):
        live.clock.advance(minutes=30)
        live.svc.record_leadership_heartbeat(live.lead["token"])
        live.svc.sweep_private_rooms()
    assert rows(live.db, "SELECT archive_reason FROM rooms WHERE room_id = ?", child) == [
        ("trusted_leadership_lost",)
    ]
    return root, child, bob


@both_orders
def test_the_revival_of_a_closed_child(live: Deployment, conversion_first: bool) -> None:
    root, child, bob = _with_lost_child(live)
    answers = _race(
        live, root, lambda svc: svc.revive_private_room(live.sessions["bobby"], child, bob["member_id"]),
        conversion_first=conversion_first,
    )
    assert answers == ("ok", "ok")
    ((successor,),) = rows(live.db, "SELECT revived_into_room_id FROM rooms WHERE room_id = ?", child)
    assert rows(live.db, "SELECT parent_room_id FROM child_rooms WHERE room_id = ?", successor) == [(root,)]
    _assert_whole(live, root, successor)


@both_orders
def test_the_purge_of_a_closed_child(live: Deployment, conversion_first: bool) -> None:
    root, child, _ = _with_lost_child(live)
    for _ in range(50):  # the child's last day passes; the root's leader stays
        live.clock.advance(minutes=30)
        live.svc.record_leadership_heartbeat(live.lead["token"])
    answers = _race(live, root, lambda svc: svc.sweep_private_rooms(), conversion_first=conversion_first)
    assert answers == ("ok", "ok")
    assert rows(
        live.db, "SELECT purged_at IS NOT NULL, visible_to_enabled FROM rooms WHERE room_id = ?", child
    ) == [(1, 0)]
    _assert_whole(live, root)


@both_orders
def test_the_purge_of_the_room_itself(live: Deployment, conversion_first: bool) -> None:
    """Nothing hides a room whose last day has passed, and the purge takes all of it."""
    root = live.room("private")
    live.svc.archive_room(live.lead["token"], root)
    live.clock.advance(hours=25)
    answers = _race(live, root, lambda svc: svc.sweep_private_rooms(), conversion_first=conversion_first)
    assert answers == ("room_archived", "ok")
    assert rows(
        live.db, "SELECT purged_at IS NOT NULL, visible_to_enabled FROM rooms WHERE room_id = ?", root
    ) == [(1, 0)]
    for table in ("room_visible_to", "room_visible_to_fences", "room_visible_to_decisions", "room_members"):
        assert rows(live.db, f"SELECT COUNT(*) FROM {table}") == [(0,)]
    assert "visible_to_enabled" not in {entry["kind"] for entry in live.entries()}
