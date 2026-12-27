"""A restore gives every open room new time, so that its people can come back (#936).

Contract: docs/modules/room-archive.md#after-a-restore.
"""

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta

import pytest
from argon2 import PasswordHasher
from teamup_core import collaboration
from test_access_decisions_restore import (
    child_of,
    kept,
    post,
    private_room,
    refused,
)

HOUR = timedelta(hours=1)


def rows(core, sql, *values):
    with closing(sqlite3.connect(core._db_path)) as connection:
        return connection.execute(sql, values).fetchall()


def closed(core, room):
    ((reason,),) = rows(core, "SELECT archive_reason FROM rooms WHERE room_id = ?", room)
    return reason


def hide(world, room):
    ((revision,),) = rows(world.core, "SELECT policy_revision FROM rooms WHERE room_id = ?", room)
    world.core.enable_room_visible_to(world.session["alice"], room, revision)


def maintain(core):
    while core.maintain_rooms():
        pass


@pytest.fixture
def world(first_world, tmp_path, monkeypatch):
    # The cost of a real hash is not what is tested.
    monkeypatch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(1, 8, 1))
    world = first_world.copy(tmp_path)
    world.ledger.touch()
    return world


@pytest.mark.parametrize("back", [0, 3, None])
@pytest.mark.parametrize("age", [2, 23, 25, 7 * 24])
def test_an_open_room_can_go_on_after_a_restore(world, age, back):
    """``age`` hours after the backup it is restored; ``back`` hours later its leader returns."""
    rooms = {
        "public": world.public_room(), "private": private_room(world, "Private"),
        "hidden": private_room(world, "Hidden"), "hidden by the replay": world.public_room("Later hidden"),
        "private by the replay": world.public_room("Later private"),
        "parent": private_room(world, "Parent"), "public parent": world.public_room("Public parent"),
    }
    hide(world, rooms["hidden"])
    for room in rooms.values():
        post(world, world.lead, room)
    children = {
        "private child": child_of(world, rooms["parent"], "private"),
        "public child": child_of(world, rooms["public parent"], "public"),
    }
    for room in children.values():
        post(world, world.lead, room)
    rooms |= children
    world.core.record_leadership_heartbeat(world.lead)
    maintain(world.core)
    backup = world.backup()

    world.now += age * HOUR
    hide(world, rooms["hidden by the replay"])
    world.set_visibility(rooms["private by the replay"], "private")
    core, checks = world.reconcile(backup)
    assert [item["room_id"] for item in checks["private_rooms_to_check"]] == [rooms["private by the replay"]]

    maintain(core)  # what the Server does at its start
    restored = world.now
    # Around each hour at which something changes: the return, the end of the lease, the last hour.
    for hour in (0, 0.25, 1, 2.75, 3, 3.25, 4, 4.75, 5, 5.25, 8, 12, 16, 20, 22, 22.75):
        world.now = restored + hour * HOUR
        if back is not None and hour >= back:
            core.record_leadership_heartbeat(world.lead)
            if hour == back:
                maintain(core)  # a sweep can come between the return and the first message
                for room in rooms.values():
                    core.send_message(world.lead, room, f"back-{room}", "back again")
        maintain(core)
        reasons = dict(rows(core, "SELECT room_id, archive_reason FROM rooms"))
        for name, room in rooms.items():
            expected = "lease_expired" if name in children and hour >= 5 else None
            assert reasons[room] == expected, (name, hour)
    world.now = restored + 23 * HOUR
    assert all(kept(core, room) for room in rooms.values())

    if back is None:  # nobody came: the ordinary deadlines hold
        world.now += 2 * HOUR
        maintain(core)
        assert closed(core, rooms["public"]) == "inactive"
        assert closed(core, rooms["private"]) == closed(core, rooms["hidden"]) == "trusted_leadership_lost"
        world.now += 25 * HOUR
        maintain(core)
        assert kept(core, rooms["public"]) and not kept(core, rooms["private"])


def test_a_leader_who_returns_without_a_message_loses_the_room(world):
    """The guide says that both are needed within 24 hours."""
    room = private_room(world, "Private")
    core, _ = world.reconcile(world.backup())
    for hours in range(24):
        core.record_leadership_heartbeat(world.lead)
        maintain(core)
        assert closed(core, room) is None, hours
        world.now += HOUR
    core.record_leadership_heartbeat(world.lead)
    maintain(core)
    assert closed(core, room) == "inactive"


@pytest.mark.parametrize("age", [2, 25])
def test_a_running_grace_period_starts_again(world, age):
    room = private_room(world, "Private")
    world.now += HOUR
    maintain(world.core)  # nobody trusted is available
    ((deadline,),) = rows(world.core, "SELECT leadership_grace_deadline_us FROM rooms WHERE room_id = ?", room)
    assert deadline is not None
    backup = world.backup()
    world.now += age * HOUR
    core, _ = world.reconcile(backup)
    maintain(core)
    world.now += 23 * HOUR
    maintain(core)
    assert closed(core, room) is None
    world.now += HOUR
    maintain(core)
    assert closed(core, room) == "trusted_leadership_lost"


def test_a_closed_room_keeps_its_deadline_exactly(world):
    before, after = private_room(world, "Before"), private_room(world, "After")
    columns = (
        "SELECT archived_at, archive_reason, last_chat_at, leadership_grace_deadline_us, "
        "production_expires_us, purged_at FROM rooms WHERE room_id = ?"
    )
    world.core.archive_room(world.lead, before)
    backup = world.backup()
    world.now += 2 * HOUR
    world.core.archive_room(world.lead, after)
    live = {room: rows(world.core, columns, room) for room in (before, after)}
    world.now += 21 * HOUR
    core, _ = world.reconcile(backup)
    assert {room: rows(core, columns, room) for room in live} == live
    refused(core.send_message, world.lead, after, "1", "late", code="room_archived")

    world.now += 1.5 * HOUR  # the first one was closed 24.5 hours ago
    maintain(core)
    purged = {room: rows(core, "SELECT purged_at IS NOT NULL FROM rooms WHERE room_id = ?", room) for room in live}
    assert purged == {before: [(1,)], after: [(0,)]}


def test_only_the_deadlines_change_and_only_by_a_restore(world):
    room = private_room(world, "Private")
    child = child_of(world, room, "private")
    clocks = "SELECT room_id, last_chat_at, leadership_grace_deadline_us FROM rooms ORDER BY room_id"
    leases = "SELECT * FROM child_rooms"
    others = (
        "SELECT * FROM room_trusted_pool ORDER BY room_id", "SELECT * FROM room_members ORDER BY room_id",
        "SELECT room_id, visibility, policy_revision, archived_at FROM rooms ORDER BY room_id",
    )
    backup = world.backup()
    before = {sql: rows(world.core, sql) for sql in (clocks, leases, *others)}
    world.now += 2 * HOUR
    started = world.open(backup)  # an ordinary start
    assert {sql: rows(started, sql) for sql in before} == before
    started.close()

    core, _ = world.reconcile(backup)
    assert {sql: rows(core, sql) for sql in others} == {sql: before[sql] for sql in others}
    once = {sql: rows(core, sql) for sql in (clocks, leases)}
    assert once[clocks] != before[clocks] and once[leases] != before[leases]
    core, _ = world.reconcile(backup)  # again, before the start
    assert {sql: rows(core, sql) for sql in once} == once
    refused(core.join_room, world.agent, child, code="forbidden")


def test_the_leader_is_told_of_the_new_lease_of_a_child(world):
    child = child_of(world, world.public_room(), "public")
    world.now += 4.9 * HOUR
    world.core.record_leadership_heartbeat(world.lead)
    maintain(world.core)
    offers = "SELECT expires_at FROM room_control_notices WHERE kind = 'child_lease_due' ORDER BY expires_at"
    assert len(rows(world.core, offers)) == 1
    core, _ = world.reconcile(world.backup())
    world.now += 4.9 * HOUR
    core.record_leadership_heartbeat(world.lead)
    maintain(core)
    ((_,), (deadline,)) = rows(core, offers)
    assert datetime.fromisoformat(deadline) == world.now + 0.1 * HOUR
    core.extend_room_lease(world.lead, child, 3600, deadline)
    world.now += HOUR
    maintain(core)
    assert closed(core, child) is None
