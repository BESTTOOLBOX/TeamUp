"""Time without the Server closes no room and deletes no content (#936).

Contract: docs/modules/room-archive.md#time-without-the-server.
"""

import sqlite3
import sys
from contextlib import closing
from datetime import UTC, datetime, timedelta
from itertools import count
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from teamup_core import collaboration
from teamup_server import main as server_main
from test_access_decisions_restore import (
    World,
    child_of,
    kept,
    post,
    private_room,
    refused,
)
from test_restore_room_deadlines import closed, hide, maintain, rows

from tests._running_time import server_ran_until

HOUR, MINUTE, SECOND = timedelta(hours=1), timedelta(minutes=1), timedelta(seconds=1)
MICROS = 1_000_000
FULL = {"chat": 24 * 3600, "grace": 24 * 3600, "purge": 24 * 3600, "lease": 5 * 3600}
# How long an interruption of any length may count (room-archive.md).
COUNTED = 60


@pytest.fixture
def world(first_world, tmp_path, monkeypatch):
    # The cost of a real hash is not what is tested.
    monkeypatch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(1, 8, 1))
    world = first_world.copy(tmp_path)
    world.ledger.touch()
    serve(world)
    return world


def serve(world: World, *, crash: bool = False) -> None:
    """Start the Server on the database, after a stop or a crash of the one before."""
    if not crash:
        world.core.close()
    world.core = world.open(world.db)
    world.core.leave_out_time_off()


def run(world: World, duration: timedelta) -> None:
    """The Server runs for this long and then sweeps."""
    moment = world.now + duration
    with server_ran_until(world.db, moment):
        world.now = moment
    maintain(world.core)


def present(world: World) -> None:
    world.core.record_leadership_heartbeat(world.lead)


def left(world: World, at: datetime | None = None) -> dict:
    """The seconds that each room deadline is away from ``at``, by room and kind."""
    now = ((at or world.now) - datetime(1970, 1, 1, tzinfo=UTC)) / timedelta(microseconds=1)
    result = {}
    for room, chat, grace, purge, lease in rows(world.core, """
        SELECT room_id, CASE WHEN archived_at IS NULL THEN last_chat_at END,
            leadership_grace_deadline_us, production_expires_us, expires_us
        FROM rooms LEFT JOIN child_rooms USING (room_id)
    """):
        for kind, value in (("chat", chat), ("grace", grace), ("purge", purge), ("lease", lease)):
            if value is not None:
                result[room, kind] = (value - now) / MICROS + (FULL[kind] if kind == "chat" else 0)
    return result


def assert_only_moved(world: World, before: dict, interruptions: int = 1) -> None:
    after = left(world)
    assert after.keys() == before.keys()
    for key, seconds in after.items():
        assert -COUNTED * interruptions - 0.001 <= seconds - before[key] <= 0.001, (key, before[key], seconds)


def recorded(world: World) -> int:
    ((value,),) = rows(world.core, "SELECT recorded_us FROM server_running")
    return value


def rooms_of_every_kind(world: World) -> dict[str, str]:
    """All used one hour ago or less, by a leader who is there."""
    rooms = {
        "public": world.public_room(), "private": private_room(world, "Private"),
        "hidden": private_room(world, "Hidden"), "public parent": world.public_room("Parent"),
        "private parent": private_room(world, "Private parent"),
    }
    hide(world, rooms["hidden"])
    rooms["public child"] = child_of(world, rooms["public parent"], "public")
    rooms["private child"] = child_of(world, rooms["private parent"], "private")
    for room in rooms.values():
        post(world, world.lead, room)
    present(world)
    run(world, HOUR)
    present(world)
    maintain(world.core)
    assert {closed(world.core, room) for room in rooms.values()} == {None}
    return rooms


@pytest.mark.parametrize("crash", [False, True])
@pytest.mark.parametrize("hours", [25, 72])
def test_rooms_go_on_after_time_off_and_still_close(world, hours, crash):
    """The normal personal case: the only trusted leader is away exactly as long as the Server is off."""
    rooms = rooms_of_every_kind(world)
    messages = rows(world.core, "SELECT message_id, created_at FROM messages ORDER BY message_id")
    before = {key: value for key, value in left(world).items() if key[1] != "grace"}
    world.now += hours * HOUR
    serve(world, crash=crash)
    assert_only_moved(world, before)
    maintain(world.core)  # before the leader is back
    present(world)
    maintain(world.core)
    for name, room in rooms.items():
        assert closed(world.core, room) is None, name
        world.core.send_message(world.lead, room, f"back-{room}", "back again")
    assert rows(world.core, "SELECT message_id, created_at FROM messages ORDER BY message_id LIMIT ?",
                len(messages)) == messages

    # The rest of the time is running time, and it counts.
    run(world, 4.5 * HOUR)
    assert {closed(world.core, rooms[name]) for name in ("public child", "private child")} == {"lease_expired"}
    assert closed(world.core, rooms["public"]) is None
    run(world, 20 * HOUR)
    assert closed(world.core, rooms["public"]) == "inactive"
    run(world, 5 * HOUR)
    assert closed(world.core, rooms["private"]) == closed(world.core, rooms["hidden"]) == "trusted_leadership_lost"


@pytest.mark.parametrize("hours", [25, 72])
def test_a_grace_period_goes_on_where_it_was(world, hours):
    rooms = [private_room(world, "Private"), private_room(world, "Hidden")]
    hide(world, rooms[1])
    maintain(world.core)  # nobody trusted is there
    run(world, 10 * HOUR)
    before = left(world)
    assert before[rooms[0], "grace"] == pytest.approx(14 * 3600)
    world.now += hours * HOUR
    serve(world)
    assert_only_moved(world, before)
    maintain(world.core)
    assert_only_moved(world, before)
    run(world, 13.9 * HOUR)
    assert [closed(world.core, room) for room in rooms] == [None, None]
    run(world, 0.1 * HOUR)
    assert {closed(world.core, room) for room in rooms} == {"trusted_leadership_lost"}


@pytest.mark.parametrize("hours", [25, 72])
def test_a_closed_room_keeps_the_rest_of_its_day(world, hours):
    rooms = [private_room(world, "Private"), private_room(world, "Hidden")]
    hide(world, rooms[1])
    for room in rooms:
        post(world, world.lead, room)
        world.core.archive_room(world.lead, room)
    archived = rows(world.core, "SELECT archived_at FROM rooms")
    run(world, 10 * HOUR)
    before = left(world)
    world.now += hours * HOUR
    serve(world)
    assert_only_moved(world, before)

    # What people are told is the moved deadline, and the time of the closure stays true.
    expected = world.now + before[rooms[0], "purge"] * SECOND - MINUTE
    notices = [n for n in world.core.room_notices(world.lead, 0, 50)["notices"] if n["kind"] == "private_room_closed"]
    listed = world.core.list_archived_rooms(world.lead, None, 50)["rooms"]
    told = [n["expires_at"] for n in notices] + [r["production_expires_at"] for r in (*notices, *listed)]
    assert len(told) == 6 and {datetime.fromisoformat(at) for at in told} == {expected}
    assert rows(world.core, "SELECT archived_at FROM rooms") == archived

    run(world, 13.9 * HOUR)
    assert all(kept(world.core, room) for room in rooms)
    run(world, 0.1 * HOUR)
    assert not any(kept(world.core, room) for room in rooms)
    after = rows(world.core, "SELECT * FROM rooms")
    world.now += hours * HOUR
    serve(world)
    assert rows(world.core, "SELECT * FROM rooms") == after  # a purged room is never touched


def test_a_purge_that_has_begun_goes_on(world, monkeypatch):
    room = private_room(world, "Private")
    post(world, world.lead, room)
    world.core.archive_room(world.lead, room)
    monkeypatch.setattr(collaboration, "_PURGE_BATCH_ROWS", 1)
    monkeypatch.setattr(collaboration, "_PURGE_PASS_BATCHES", 1)
    with server_ran_until(world.db, world.now + 24 * HOUR):
        world.now += 24 * HOUR
    world.core.sweep_private_rooms()
    begun = rows(world.core, "SELECT production_expires_us, purged_at FROM rooms")
    assert begun[0][0] < 0 and begun[0][1] is None
    world.now += 72 * HOUR
    serve(world)
    assert rows(world.core, "SELECT production_expires_us, purged_at FROM rooms") == begun
    maintain(world.core)
    assert rows(world.core, "SELECT purged_at FROM rooms") != [(None,)]


def test_what_had_passed_before_the_stop_stays_passed(world):
    rooms = [world.public_room(), private_room(world, "Private")]
    post(world, world.lead, rooms[0])
    run(world, 0 * HOUR)  # The private room's grace starts.
    moment = world.now + 24 * HOUR
    with server_ran_until(world.db, moment):
        world.now = moment  # No sweep has come yet.
    world.now += 72 * HOUR
    serve(world)
    refused(world.core.send_message, world.lead, rooms[0], "1", "late", code="room_archived")
    maintain(world.core)
    assert [closed(world.core, room) for room in rooms] == ["inactive", "trusted_leadership_lost"]


def test_the_move_happens_once(world, monkeypatch):
    rooms_of_every_kind(world)
    before = left(world)
    world.now += 72 * HOUR
    stopped = world.now

    # It fails after the move and before the record, or before the commit: nothing has changed.
    for step in ("_write_running_record", "end_room_change_group"):
        core = world.open(world.db)
        untouched = rows(core, "SELECT * FROM rooms"), rows(core, "SELECT * FROM child_rooms")
        with monkeypatch.context() as patch:
            patch.setattr(core if step == "_write_running_record" else collaboration, step, broken)
            with pytest.raises(RuntimeError):
                core.leave_out_time_off()
        assert (rows(core, "SELECT * FROM rooms"), rows(core, "SELECT * FROM child_rooms")) == untouched

    # Two processes and two starts in a row.
    first, second = world.open(world.db), world.open(world.db)
    first.leave_out_time_off()
    once = left(world)
    second.leave_out_time_off()
    serve(world)
    assert world.now == stopped and left(world) == once
    assert_only_moved(world, before)


def broken(*args, **kwargs):
    raise RuntimeError("the power went")


def test_several_short_outages(world):
    rooms_of_every_kind(world)
    before = left(world)
    off = [30 * SECOND, 59 * SECOND, 61 * SECOND, 5 * MINUTE, 3 * HOUR, 20 * HOUR]
    for duration in off:
        world.now += duration
        serve(world)
    assert_only_moved(world, before, len(off))


@pytest.mark.parametrize("pause", [20 * SECOND, 10 * MINUTE])
def test_a_server_that_starts_again_and_again_closes_its_rooms(world, pause):
    """At most 1,440 longer interruptions, or a day of short ones."""
    room = world.public_room()
    post(world, world.lead, room)
    counted = min(pause, MINUTE)
    left_after = 5  # Starts. The ones before are taken as given, to save time.
    run(world, 24 * HOUR - left_after * counted)
    for start in range(left_after):
        assert closed(world.core, room) is None, start
        world.now += pause
        serve(world, crash=True)
        maintain(world.core)
    assert closed(world.core, room) == "inactive"


@pytest.mark.parametrize("while_off", [False, True])
@pytest.mark.parametrize("jump", [72 * HOUR, -72 * HOUR, 60 * 365 * 24 * HOUR, -50 * 365 * 24 * HOUR])
def test_a_wrong_clock_costs_no_room_and_gives_no_time(world, jump, while_off):
    rooms = rooms_of_every_kind(world)
    archived = private_room(world, "Closed")
    post(world, world.lead, archived)
    world.core.archive_room(world.lead, archived)
    before = {key: value for key, value in left(world).items() if key[1] != "grace"}
    for number, step in enumerate((jump, -jump), 1):
        world.now += step
        if while_off:
            serve(world)
        present(world)
        maintain(world.core)
        assert_only_moved(world, before, number)
    assert {closed(world.core, room) for room in rooms.values()} == {None} and kept(world.core, archived)


def test_what_a_clock_ahead_left_behind_does_not_shorten_an_outage(world):
    """Only the record tells when the Server last ran, not a heartbeat or message with a later time."""
    rooms = rooms_of_every_kind(world)
    world.now += 72 * HOUR
    present(world)
    world.core.send_message(world.lead, rooms["public"], str(uuid4()), "from the future")
    world.now -= 72 * HOUR
    maintain(world.core)
    before = left(world)
    world.now += 80 * HOUR
    serve(world)
    maintain(world.core)
    assert {closed(world.core, room) for room in rooms.values()} == {None}
    after = left(world)
    for key, seconds in before.items():
        assert -COUNTED - 0.001 <= after[key] - seconds <= 0.001, key


def test_a_message_right_after_a_step_of_the_clock_keeps_its_own_time(world):
    room = world.public_room()
    post(world, world.lead, room)
    run(world, 10 * HOUR)
    for jump in (72 * HOUR, -72 * HOUR):
        world.now += jump
        world.core.send_message(world.lead, room, str(uuid4()), "hello")
        assert left(world)[room, "chat"] == pytest.approx(24 * 3600)
        maintain(world.core)
        assert left(world)[room, "chat"] == pytest.approx(24 * 3600)


def test_a_small_step_back_does_nothing(world):
    rooms_of_every_kind(world)
    before, at = left(world), world.now
    for seconds in (1, 20, 59):
        world.now = at - seconds * SECOND
        maintain(world.core)
        assert left(world, at) == before


def test_a_computer_that_slept(world):
    """The process lives on. The first thing that it hears can be a heartbeat, a sweep or a message."""
    rooms = rooms_of_every_kind(world)
    waiting = private_room(world, "Waiting")
    world.core.sweep_private_rooms()
    with closing(sqlite3.connect(world.db)) as connection, connection:
        connection.execute(  # Its leader is away for two hours.
            "UPDATE rooms SET leadership_grace_deadline_us = ? WHERE room_id = ?",
            (recorded(world) + 22 * 3600 * MICROS, waiting),
        )
    before = left(world)
    for first in (
        lambda: maintain(world.core),
        lambda: world.core.send_message(world.lead, rooms["public"], "awake", "good morning"),
        lambda: present(world),  # judges the grace of every private room of the member
    ):
        world.now += 60 * HOUR
        first()
        assert {closed(world.core, room) for room in (*rooms.values(), waiting)} == {None}
    after = left(world)
    assert after[rooms["private"], "chat"] >= before[rooms["private"], "chat"] - 3 * COUNTED - 1


def test_what_happened_after_the_last_record_is_not_in_the_future(world):
    """A room, a message and a closure shortly before the stop get their full time, and no more."""
    run(world, HOUR)
    world.now += 14 * SECOND
    before = recorded(world)
    public, private = world.public_room(), private_room(world, "Private")
    post(world, world.lead, public)
    world.core.archive_room(world.lead, private)
    assert recorded(world) == before  # Still the record from before.
    world.now += 25 * HOUR
    serve(world, crash=True)
    after = left(world)
    for key in ((public, "chat"), (private, "purge")):
        assert 24 * 3600 - COUNTED <= after[key] <= 24 * 3600, key


def test_a_room_changes_in_the_transaction_that_moves_the_deadlines(world):
    grace, closing_room, lost = (private_room(world, name) for name in ("Grace", "Closing", "Lost"))
    maintain(world.core)
    run(world, 24 * HOUR)
    assert closed(world.core, lost) == "trusted_leadership_lost"
    present(world)
    room = world.public_room("Late")

    world.now += 5 * HOUR
    world.core.archive_room(world.lead, room)  # closes
    world.now += 5 * HOUR
    answer = world.core.revive_private_room(world.session["alice"], lost, world.lead_id)
    successor = answer["successor_room_id"]
    fresh = private_room(world, "Fresh")
    world.now += 5 * HOUR
    world.core.sweep_private_rooms()  # enters grace
    after = left(world)
    assert after[successor, "chat"] == pytest.approx(24 * 3600 - COUNTED)
    assert after[fresh, "grace"] == after[successor, "grace"] == 24 * 3600
    assert closed(world.core, grace) == closed(world.core, closing_room) == "trusted_leadership_lost"


def test_no_deadline_gets_shorter_and_none_longer_than_full(world):
    """Also those that this release did not write: a longer lease, or one from under an older release."""
    parent = world.public_room()
    child, closed_room = child_of(world, parent, "public"), private_room(world, "Private")
    world.core.archive_room(world.lead, closed_room)
    base = recorded(world)
    for ahead in (3 * 3600, 30 * 3600, 200 * 3600):  # seconds from the record
        with closing(sqlite3.connect(world.db)) as connection, connection:
            connection.execute("UPDATE server_running SET recorded_us = ?", (base,))
            connection.execute("UPDATE child_rooms SET expires_us = ?", (base + ahead * MICROS,))
            connection.execute("UPDATE rooms SET last_chat_at = ?", (base + ahead * MICROS,))
            connection.execute(
                "UPDATE rooms SET production_expires_us = ? WHERE room_id = ?",
                (base + ahead * MICROS, closed_room),
            )
        world.now = datetime.fromtimestamp(base / MICROS, UTC) + 100 * HOUR
        before = left(world)
        serve(world)
        after = left(world)
        for key in ((child, "lease"), (closed_room, "purge"), (parent, "chat")):
            assert after[key] >= before[key], key
            assert after[key] <= max(FULL[key[1]], before[key]), key
        assert after[child, "lease"] == {3 * 3600: 3 * 3600 - COUNTED, 30 * 3600: 5 * 3600}.get(ahead, 100 * 3600)


@pytest.mark.parametrize("trace", ["heartbeat", "message", "room log", None])
def test_the_first_start_after_an_older_release(world, trace):
    """It kept no record. The newest trace of its work tells when it last ran."""
    room = world.public_room()
    post(world, world.lead, room)
    run(world, 10 * HOUR)
    if trace == "message":
        world.core.join_room(world.agent, room)
        post(world, world.agent, room)
    elif trace == "room log":
        world.core.create_room(world.lead, "Other", "R", "P", visibility="public")
    else:
        present(world)
    before = left(world)[room, "chat"]
    world.core.close()
    with closing(sqlite3.connect(world.db)) as connection, connection:
        connection.execute("DROP TABLE server_running")
        silent = {"heartbeat": ("room_log", "messages"), "message": ("room_log", "leadership_heartbeats"),
                  "room log": ("messages", "leadership_heartbeats"),
                  None: ("room_log", "messages", "leadership_heartbeats")}[trace]
        for table in silent:
            connection.execute(f"DELETE FROM {table}")
        # A time ahead of the clock is none that it can have seen.
        connection.execute(
            "INSERT INTO leadership_heartbeats (member_id, observed_at) VALUES (?, ?)",
            (world.agent_id, 5_000_000_000 * MICROS),
        )
    world.now += 72 * HOUR
    serve(world)
    after = left(world)[room, "chat"]
    if trace is None:
        assert after == before - 72 * 3600
    else:
        assert after == pytest.approx(before - COUNTED)


def test_an_older_release_in_between(world):
    """It ignores the record, and closes by the wall clock. What it leaves gets no more than the full time."""
    old, left_open = world.public_room(), private_room(world, "Private")
    post(world, world.lead, old)
    world.now += 100 * HOUR
    world.core.close()
    with closing(sqlite3.connect(world.db)) as connection, connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (20,)
    core = world.core = world.open(world.db)  # It never calls leave_out_time_off, as before.
    maintain(core)
    assert closed(core, old) == "inactive"
    new = world.public_room("New")
    post(world, world.lead, new)
    world.now += 100 * HOUR
    serve(world)
    after = left(world)
    assert 0 < after[new, "chat"] <= 24 * 3600 and after.get((left_open, "purge"), 0) <= 24 * 3600


@pytest.mark.parametrize("start_after", [0, 30])
def test_a_restore_adds_nothing_twice(world, start_after):
    rooms = rooms_of_every_kind(world)
    archived = private_room(world, "Closed")
    post(world, world.lead, archived)
    world.core.archive_room(world.lead, archived)
    recorded_deadline = left(world)[archived, "purge"]
    backup = world.backup()
    world.now += 20 * HOUR
    core, _ = world.reconcile(backup)
    core.close()
    world.db = backup
    world.core = world.open(backup)
    restored = left(world)
    assert restored[archived, "purge"] == recorded_deadline - 20 * 3600  # as #935 left it
    assert restored[rooms["public"], "chat"] == 24 * 3600
    world.now += start_after * HOUR
    serve(world)
    assert_only_moved(world, restored)
    present(world)
    maintain(world.core)
    assert {closed(world.core, room) for room in rooms.values()} == {None} and kept(world.core, archived)


@pytest.mark.parametrize("start_after", [0, 1, 30])
def test_an_accepted_loss_of_the_ledger_adds_nothing_on_top(world, start_after):
    """The live database goes on: open rooms get the full time, a closed one keeps what it had left."""
    rooms = rooms_of_every_kind(world)
    archived = private_room(world, "Closed")
    post(world, world.lead, archived)
    world.core.archive_room(world.lead, archived)
    world.core.reset_account_password("bobby", "a newer password")
    before = left(world)
    world.core.close()
    entries = world.ledger.read_bytes().splitlines(keepends=True)
    world.ledger.write_bytes(b"".join(entries[:-1]))

    world.now += 30 * HOUR
    core = collaboration.Collaboration(world.db, {}, clock=lambda: world.now)
    result = core.reconcile_restored_database(
        ledger_path=world.ledger, require_ledger=True, accept_incomplete_ledger=lambda _: None
    )
    core.close()
    assert result["incomplete_ledger"]["applied_here"]
    world.now += start_after * HOUR
    serve(world)
    assert_only_moved(world, {
        (room, kind): before[room, kind] if room == archived else FULL[kind]
        for room, kind in before if kind != "grace"
    })
    present(world)
    maintain(world.core)
    assert {closed(world.core, room) for room in rooms.values()} == {None} and kept(world.core, archived)


@pytest.mark.parametrize("snapshot", ["the same closure", "another closure", "still open"])
def test_a_restore_keeps_a_moved_deadline_only_with_its_own_closure(world, snapshot):
    """The rollback of an update after a long outage must not delete what nobody restored on purpose."""
    room = private_room(world, "Closed")
    post(world, world.lead, room)
    backup = world.backup()
    world.core.archive_room(world.lead, room)
    recorded_deadline = left(world)[room, "purge"]
    world.now += 72 * HOUR
    serve(world)
    moved = left(world)[room, "purge"]
    assert recorded_deadline - COUNTED <= moved <= recorded_deadline
    if snapshot != "still open":
        backup = world.backup()
    if snapshot == "another closure":
        with closing(sqlite3.connect(backup)) as database, database:
            database.execute("UPDATE rooms SET archived_at = ?", ("2020-01-01T00:00:00.000001Z",))

    world.now += HOUR
    core, _ = world.reconcile(backup)
    core.close()
    world.db = backup
    serve(world)
    maintain(world.core)
    if snapshot == "the same closure":  # the hour since the snapshot is not added
        assert left(world)[room, "purge"] == moved - 3600
        assert kept(world.core, room)
    else:
        assert rows(world.core, "SELECT purged_at FROM rooms") != [(None,)] and not kept(world.core, room)


def test_a_restored_file_without_the_command_goes_on_too(world):
    """The restore of a personal Server, which keeps no ledger."""
    rooms = rooms_of_every_kind(world)
    before, backup = left(world), world.backup()
    world.now += 200 * HOUR
    world.db = backup
    serve(world)
    assert_only_moved(world, before)
    present(world)
    maintain(world.core)
    assert {closed(world.core, room) for room in rooms.values()} == {None}


def test_a_freeze_in_the_middle_of_any_write_closes_no_room(world):
    """Whichever reading of the clock comes after it. The next transactions find a late record."""
    rooms = rooms_of_every_kind(world)
    archived = private_room(world, "Closed")
    post(world, world.lead, archived)
    world.core.archive_room(world.lead, archived)
    run(world, HOUR)  # The leader is away, so the grace of the private rooms runs.
    before = left(world)
    assert (rooms["private"], "grace") in before
    for frozen_after in count():
        world.core.close()
        world.db = world.backup()
        serve(world)
        start, readings = world.now, 0

        def clock(frozen_after=frozen_after, start=start):
            nonlocal readings
            readings += 1
            return start + (72 * HOUR if readings > frozen_after else 0 * HOUR)

        world.core._clock = clock
        maintain(world.core)
        world.now = start + 72 * HOUR
        world.core._clock = lambda: world.now
        if readings <= frozen_after:
            break
        maintain(world.core)
        assert {closed(world.core, room) for room in rooms.values()} == {None}, frozen_after
        assert kept(world.core, archived), frozen_after
        assert_only_moved(world, before, interruptions=frozen_after + 1)
    assert frozen_after > 5


def test_a_moved_lease_reaches_the_leader_and_the_clients(world):
    parent = world.public_room()
    child = child_of(world, parent, "public")
    present(world)
    run(world, 4.8 * HOUR)
    present(world)
    maintain(world.core)

    def offers():
        return [n["expires_at"] for n in world.core.room_notices(world.lead, 0, 50)["notices"]
                if n["kind"] == "child_lease_due"]

    (old,) = offers()
    change = "SELECT MAX(position) FROM room_changes WHERE room_id = ? AND collection = 'room'"
    ((position,),) = rows(world.core, change, child)
    world.now += 40 * HOUR
    serve(world)
    assert rows(world.core, change, child) == [(position + 1,)]
    assert offers() == []  # The old one no longer names the lease.
    refused(world.core.extend_room_lease, world.lead, child, 3600, old, code="conflict")
    present(world)
    maintain(world.core)
    (new,) = offers()
    assert datetime.fromisoformat(new) == datetime.fromisoformat(old) + 40 * HOUR - MINUTE
    lease = world.core.extend_room_lease(world.lead, child, 3600, new)
    assert world.core.extend_room_lease(world.lead, child, 3600, new) == lease  # an ordinary retry

    # The answer got lost and the computer slept: the retry extends nothing twice.
    world.now += 40 * HOUR
    refused(world.core.extend_room_lease, world.lead, child, 3600, new, code="conflict")
    maintain(world.core)
    assert left(world)[child, "lease"] == pytest.approx(
        (datetime.fromisoformat(lease["expires_at"]) - world.now + 40 * HOUR).total_seconds() - COUNTED)


def test_nothing_else_moves(world):
    """Above all no expiry that limits access."""
    room = private_room(world, "Private")
    post(world, world.lead, room)
    world.core.invite_to_room(world.lead, room, world.agent_id, str(uuid4()))
    world.core.create_room_share(world.lead, room, str(uuid4()))
    world.core.create_task(world.lead, room, "task", "Title", "", [])
    present(world)
    maintain(world.core)
    moved = {"rooms", "child_rooms", "server_running", "room_control_notices"}
    with closing(sqlite3.connect(world.db)) as connection:
        tables = [name for (name,) in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'") if name not in moved]
    assert {"account_sessions", "room_invitations", "room_shares", "member_bindings"} <= set(tables)
    before = {name: rows(world.core, f"SELECT * FROM {name}") for name in tables}
    sessions = rows(world.core, "SELECT * FROM account_sessions")
    assert sessions and before["room_invitations"] and before["room_shares"]
    world.now += 72 * HOUR
    serve(world)
    assert {name: rows(world.core, f"SELECT * FROM {name}") for name in tables} == before


def test_disabling_an_account_on_a_stopped_server_keeps_the_rooms_time(world, monkeypatch):
    room = private_room(world, "Private")
    post(world, world.lead, room)
    world.core.invite_to_room(world.lead, room, world.agent_id, str(uuid4()))
    world.core.join_room(world.agent, room)
    maintain(world.core)  # nobody trusted is there
    run(world, 10 * HOUR)
    before = left(world)
    world.core.close()
    world.now += 72 * HOUR
    monkeypatch.setattr(collaboration, "_system_clock", lambda: world.now)
    for command in ("list", "disable"):
        record = recorded(world)
        monkeypatch.setattr(sys, "argv", [
            "teamup-server", "accounts", "--db", str(world.db),
            *(["--ledger", str(world.ledger), command, "bobby"] if command == "disable" else [command]),
        ])
        server_main.main()
        assert (recorded(world) != record) is (command == "disable")
    assert closed(world.core, room) is None
    assert_only_moved(world, before)


def test_the_record_costs_an_idle_server_almost_nothing(world):
    world.public_room()
    maintain(world.core)
    writes = []
    record = world.core._write_running_record
    world.core._write_running_record = lambda *args: writes.append(world.now) or record(*args)
    counts = []
    for recording in (True, False):
        world.core._records_running = recording
        before = world.core._transactions_total
        for _ in range(8):  # two minutes
            world.now += 15 * SECOND
            world.core.maintain_rooms()
            world.core.maintain_rooms()  # Nothing is written for more passes or other writes.
        counts.append(world.core._transactions_total - before)
    assert counts[0] == counts[1] and len(writes) == 8


@pytest.mark.parametrize("cadence", [None, server_main.MAINTENANCE_CADENCE])
def test_every_server_applies_the_rule_before_it_serves(world, cadence):
    """Without an option for it. The personal Server is in tests/system/test_personal_outage.py."""
    room = world.public_room()
    post(world, world.lead, room)
    world.core.close()
    world.now += 72 * HOUR
    app = server_main.create_app(
        world.db, clock=lambda: world.now, maintenance_cadence=cadence, reconciliation_ledger_path=world.ledger)
    with TestClient(app) as client:
        answer = client.post(
            f"/v1/rooms/{room}/messages", headers={"Authorization": f"Bearer {world.lead}"},
            json={"client_message_id": "back", "text": "back again"},
        )
        assert answer.status_code == 200, answer.text


def test_the_command_line_applies_the_rule(world, monkeypatch):
    room = world.public_room()
    post(world, world.lead, room)
    before = left(world)
    world.core.close()
    world.now += 72 * HOUR
    monkeypatch.setattr(collaboration, "_system_clock", lambda: world.now)
    monkeypatch.setattr(sys, "argv", [
        "teamup-server", "--db", str(world.db), "--reconciliation-ledger", str(world.ledger)])
    served = []

    def serve_app(server, **options):
        with TestClient(server._gateway.app):
            served.append(True)

    monkeypatch.setattr(server_main, "_run", serve_app)
    server_main.main()
    assert served
    assert_only_moved(world, before)
