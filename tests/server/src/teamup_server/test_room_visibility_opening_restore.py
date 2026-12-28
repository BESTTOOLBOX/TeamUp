"""Restores of a room that was opened and, maybe, hidden again.

Contract: docs/modules/room-visibility.md#a-room-that-was-opened-and-hidden-again. In the
names of the tests and helpers, H1 is the first hiding or the creation of a hidden room,
R and F a revoke and a forced removal in that period, U the opening, H2 the second hiding.
"""

from __future__ import annotations

import json
import tempfile
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration
from teamup_server.reconciliation_ledger import ReconciliationLedgerError

from tests._private import private_data_dir
from tests.fixtures.room_visibility import make_hidden_database as hidden_fixture
from tests.server.src.teamup_server.test_room_visibility_conversion_restore import (
    Deployment,
    _fail_after_the_entry,
    _goes_on_from,
    absent,
    code,
    fences,
    flags,
    inside,
    names,
    rows,
)
from tests.server.src.teamup_server.visibility_world import Kept

HIDDEN, OPEN = (1, "private"), (0, "private")

pytestmark = pytest.mark.usefixtures("quick_password_hash")


@pytest.fixture
def live(tmp_path: Path) -> Deployment:
    return Deployment(tmp_path)


def _open(live: Deployment, room_id: str, by: str = "alice") -> None:
    live.svc.disable_room_visible_to(live.sessions[by], room_id, live.revision(room_id))


def _enter(live: Deployment, room_id: str, member: dict[str, str], by: dict[str, str] | None = None) -> None:
    """Join with an invitation of its own; an earlier one may be spent."""
    live.svc.invite_to_room((by or live.lead)["token"], room_id, member["member_id"], str(uuid4()))
    live.join(member, room_id)


@dataclass
class Story:
    """One room with alice, bobby, carol and dave inside, and erin outside."""

    live: Deployment
    origin: str
    backups: dict[str, Path] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Everything up to the backup "before U" is the same in each test, so it is built once.
        assert rows(self.live.db, "SELECT member_id FROM member_bindings") == [(self.live.lead["member_id"],)]
        assert rows(self.live.db, "SELECT 1 FROM rooms") == [], "a story begins on a new Server"
        self.live.svc.close()
        self.live.lead, self.people, self.room, backups = _kept_story(self.origin).put(self.live)
        self.live.svc = self.live.serve(self.live.db)
        self.backups = {name: self.live.root / f"{name}.db" for name in backups}

    def build(self) -> None:
        live = self.live
        self.people = {
            name: live.enroll(name, name.title()) for name in ("bobby", "carol", "dave", "erin")
        }
        if self.origin == "converted":
            self.room = live.room("private")
            for name in ("bobby", "carol", "dave"):
                _enter(live, self.room, self.people[name])
            self.backup("before H1")
            live.convert(self.room)
        else:
            self.backup("before H1")
            self.room = live.svc.create_room(
                live.lead["token"], "Launch plan", "R", "P", visibility="private",
                visible_to=["bobby", "carol", "dave"],
            )["room_id"]
            live.ack(live.lead, self.room)
            for name in ("bobby", "carol", "dave"):
                live.join(self.people[name], self.room)
        self.backup("before U")

    def backup(self, name: str) -> None:
        self.backups[name] = self.live.backup(f"{name}.db")

    def revoke_carol(self) -> None:
        self.live.svc.leave_room(self.people["carol"]["token"], self.room)
        self.live.svc.revoke_room_visibility(self.live.sessions["alice"], self.room, "carol")

    def remove_dave(self) -> None:
        self.live.remove(self.room, self.people["dave"])

    def open(self) -> None:
        _open(self.live, self.room)

    def hide_again(self) -> None:
        """erin joins while the room is open, carol and dave are gone: alice, bobby and erin."""
        _enter(self.live, self.room, self.people["erin"])
        for name in ("carol", "dave"):
            if self.people[name]["member_id"] in inside(self.live.db, self.room):
                self.live.svc.leave_room(self.people[name]["token"], self.room)
        assert self.live.convert(self.room) == ["alice", "bobby", "erin"]

    def restore(self, name: str) -> tuple[Collaboration, Path, dict]:
        """Restore, and restore the result once more, which must change nothing."""
        svc, database, summary = self.live.restore(self.backups[name])
        before = self.state(database)
        _, again, second = self.live.restore(database, name="again.db")
        assert self.state(again) == before
        assert second["hidden_rooms_to_check"] == []
        return svc, database, summary

    def state(self, database: Path) -> tuple:
        return (
            flags(database, self.room), names(database, "room_visible_to", self.room),
            names(database, "room_trusted_pool", self.room), inside(database, self.room), fences(database),
        )

    def members(self, *people: str) -> set[str]:
        return {self.live.lead["member_id"], *(self.people[name]["member_id"] for name in people)}


@cache
def _kept_story(origin: str) -> Kept:
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
        live = Deployment(private_data_dir(Path(root)))
        story = Story.__new__(Story)
        story.live, story.origin, story.backups = live, origin, {}
        story.build()
        live.svc.close()
        return Kept.of(live, (live.lead, story.people, story.room, list(story.backups)))


both_origins = pytest.mark.parametrize("origin", ["converted", "created"])


# --- A forced removal while the room is open -------------------------------------------


def _join_code(svc: Collaboration, member: dict[str, str], room_id: str) -> str:
    return code(lambda: svc.join_room(member["token"], room_id))


@pytest.mark.parametrize("again", [False, True], ids=["open", "hidden-again"])
@pytest.mark.parametrize(
    ("origin", "backup"), [("converted", "before H1"), ("converted", "before U"), ("created", "before U")]
)
def test_somebody_removed_while_the_room_was_open_stays_out(
    live: Deployment, origin: str, backup: str, again: bool
) -> None:
    story = Story(live, origin)
    dave = story.people["dave"]
    story.open()
    story.remove_dave()
    assert _join_code(live.svc, dave, story.room) == "forbidden"
    if again:
        story.hide_again()

    svc, database, _ = story.restore(backup)
    assert flags(database, story.room) == [HIDDEN]
    assert dave["member_id"] not in inside(database, story.room)
    assert fences(database) == {(story.room, "dave")}
    # Still listed, he needs an invitation; not listed by the second hiding, he finds nothing.
    assert _join_code(svc, dave, story.room) == ("not_found" if again else "forbidden")
    if not again:
        svc.grant_room_visibility_as_account(live.sessions["alice"], story.room, "dave")  # a person lets him back in
        svc.join_room(dave["token"], story.room)


@pytest.mark.parametrize("known", [False, True], ids=["enrolled-later", "known"])
@pytest.mark.parametrize("public", [False, True], ids=["private", "made-public"])
def test_somebody_who_was_listed_but_not_inside_at_the_backup_stays_out(
    live: Deployment, known: bool, public: bool
) -> None:
    story = Story(live, "created")
    live.svc.grant_room_visibility_as_account(live.sessions["alice"], story.room, "erin")
    backup = live.backup()  # erin is listed and has nobody inside
    story.open()
    if public:
        live.svc.update_room_visibility(live.sessions["alice"], story.room, live.revision(story.room), "public")
    member = story.people["erin"] if known else live.enroll("erin", "Second")
    if public:
        live.join(member, story.room)
    else:
        _enter(live, story.room, member)
    live.remove(story.room, member)

    svc, database, _ = live.restore(backup)
    assert flags(database, story.room) == [HIDDEN]
    assert fences(database) == {(story.room, "erin")}
    assert _join_code(svc, story.people["erin"], story.room) == "forbidden"


def test_a_removal_from_an_open_child_binds_only_there(live: Deployment) -> None:
    story = Story(live, "created")
    child = live.child(story.room, "private")
    _enter(live, child, story.people["dave"])
    backup = live.backup()
    story.open()
    live.remove(child, story.people["dave"])

    svc, database, _ = live.restore(backup)
    assert fences(database) == {(child, "dave")}
    assert story.people["dave"]["member_id"] in inside(database, story.room)
    assert _join_code(svc, story.people["dave"], child) == "forbidden"


def test_a_removed_account_that_the_backup_trusts_can_return(live: Deployment) -> None:
    """The stated limit: a fence does not bind a trusted account, and trust is not in the ledger."""
    story = Story(live, "created")
    live.trust(story.room, add=("dave",))
    backup = live.backup()
    story.open()
    live.trust(story.room, remove=("dave",))
    story.remove_dave()

    svc, database, _ = live.restore(backup)
    svc.join_room(story.people["dave"]["token"], story.room)
    # The fence is there: taken out of the trusted accounts, he is held out like everybody else.
    svc.leave_room(story.people["dave"]["token"], story.room)
    ((revision,),) = rows(database, "SELECT policy_revision FROM rooms WHERE room_id = ?", story.room)
    svc.update_trusted_pool_directly(live.sessions["alice"], story.room, revision, [], [live.owners["dave"]])
    assert _join_code(svc, story.people["dave"], story.room) == "forbidden"


def _fence_entries(live: Deployment) -> list[tuple[str, str]]:
    return [
        (entry["payload"]["room_id"], entry["payload"]["owner_id"])
        for entry in live.entries() if entry["kind"] == "visible_to_fenced"
    ]


@pytest.mark.parametrize("public", [False, True], ids=["private", "made-public"])
def test_the_entry_changes_nothing_in_the_open_room(live: Deployment, public: bool) -> None:
    """The same removal in a room that was never hidden: who can join, and with what, is the same."""
    story, ordinary = Story(live, "converted"), live.room("private")
    dave = story.people["dave"]
    _enter(live, ordinary, dave)
    story.open()
    answers = []
    for room_id in (story.room, ordinary):
        if public:
            live.svc.update_room_visibility(live.sessions["alice"], room_id, live.revision(room_id), "public")
        before = len(_fence_entries(live))
        live.remove(room_id, dave)
        written = len(_fence_entries(live)) - before
        assert fences(live.db) == set() and flags(live.db, room_id)[0][0] == 0
        first = _join_code(live.svc, dave, room_id) if not public else live.join(dave, room_id)
        if not public:
            _enter(live, room_id, dave)
        logged = rows(live.db, "SELECT kind FROM room_log WHERE room_id = ? ORDER BY log_id DESC LIMIT 2", room_id)
        answers.append((first, dave["member_id"] in inside(live.db, room_id), logged))
        assert written == (1 if room_id == story.room else 0)
    assert answers[0] == answers[1]


def test_only_a_forced_removal_writes_the_entry(live: Deployment) -> None:
    story = Story(live, "converted")
    story.open()
    live.svc.leave_room(story.people["carol"]["token"], story.room)
    assert _fence_entries(live) == []
    live.remove(story.room, story.people["bobby"])
    assert _fence_entries(live) == [(story.room, live.owners["bobby"])]


def test_without_a_ledger_a_removal_is_not_refused(live: Deployment) -> None:
    story = Story(live, "converted")
    story.open()
    entries = live.entries()
    silent = Collaboration(live.db, {}, clock=live.clock)
    dave = story.people["dave"]
    silent.remove_room_member(
        live.lead["token"], story.room, dave["member_id"], live.membership(story.room, dave)
    )
    assert dave["member_id"] not in inside(live.db, story.room)
    assert live.entries() == entries


def test_a_removal_whose_entry_cannot_be_written_fails(live: Deployment, monkeypatch) -> None:
    story = Story(live, "converted")
    story.open()

    def broken(*_: object, **__: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(live.svc._reconciliation_ledger, "append", broken)
    with pytest.raises(OSError, match="disk full"):
        story.remove_dave()
    assert story.people["dave"]["member_id"] in inside(live.db, story.room)


def test_a_removal_that_the_backup_holds_does_not_undo_what_came_after(live: Deployment) -> None:
    story = Story(live, "created")
    story.open()
    story.remove_dave()
    _enter(live, story.room, story.people["dave"])  # invited again
    assert live.convert(story.room) == ["alice", "bobby", "carol", "dave"]
    live.svc.grant_room_visibility_as_account(live.sessions["alice"], story.room, "dave")
    assert fences(live.db) == set()
    _, database, _ = live.restore(live.backup())
    assert fences(database) == set()
    assert story.people["dave"]["member_id"] in inside(database, story.room)


@pytest.mark.parametrize("backup", ["before H1", "before U"])
def test_no_room_is_judged_between_two_entries(live: Deployment, backup: str) -> None:
    """After alice's account is gone nobody whom the backup trusts is left; the second hiding names bobby."""
    story = Story(live, "converted")
    story.open()
    live.trust(story.room, add=("bobby",))
    live.svc.record_leadership_heartbeat(story.people["bobby"]["token"])
    live.svc.recover_room_leadership(live.sessions["bobby"], story.room, story.people["bobby"]["member_id"])
    live.svc.disable_account("alice")
    live.svc.enable_room_visible_to(live.sessions["bobby"], story.room, live.revision(story.room))
    assert names(live.db, "room_trusted_pool", story.room) == {"bobby"}

    _, database, _ = live.restore(story.backups[backup])
    assert rows(database, "SELECT archived_at FROM rooms WHERE room_id = ?", story.room) == [(None,)]
    assert flags(database, story.room) == [HIDDEN]
    assert names(database, "room_trusted_pool", story.room) == {"bobby"}


def test_a_room_that_trusts_nobody_after_the_last_entry_closes(live: Deployment) -> None:
    """Live, bobby keeps the room open. Neither the backup nor the ledger knows that he is trusted."""
    story = Story(live, "converted")
    live.trust(story.room, add=("bobby",))
    live.svc.disable_account("alice")
    assert rows(live.db, "SELECT archived_at FROM rooms WHERE room_id = ?", story.room) == [(None,)]
    _, database, _ = live.restore(story.backups["before U"])
    assert rows(database, "SELECT archive_reason FROM rooms WHERE room_id = ?", story.room) == [("trusted_pool_lost",)]


# --- The rows of the table ------------------------------------------------------------


def test_before_h1_then_h1_r_f_and_u(live: Deployment) -> None:
    story = Story(live, "converted")
    story.revoke_carol()
    story.remove_dave()
    story.open()
    svc, database, summary = story.restore("before H1")
    assert summary["hidden_rooms_to_check"] == [story.room]
    assert story.state(database) == (
        [HIDDEN], {"alice", "bobby", "dave"}, {"alice"}, story.members("bobby"), {(story.room, "dave")},
    )
    absent(svc, story.people["carol"], story.room)
    assert code(lambda: svc.join_room(story.people["dave"]["token"], story.room)) == "forbidden"
    # A person opens the restored room again.
    revision = rows(database, "SELECT policy_revision FROM rooms WHERE room_id = ?", story.room)[0][0]
    svc.disable_room_visible_to(live.sessions["alice"], story.room, revision)
    assert flags(database, story.room) == [OPEN]


def test_before_h1_then_h1_r_f_u_and_h2(live: Deployment) -> None:
    story = Story(live, "converted")
    story.revoke_carol()
    story.remove_dave()
    story.open()
    story.hide_again()
    svc, database, summary = story.restore("before H1")
    assert summary["hidden_rooms_to_check"] == [story.room]
    assert (summary["applied_visibility_revocations"], summary["trust_to_check"]) == (0, [])
    assert story.state(database) == (
        [HIDDEN], {"alice", "bobby"}, {"alice"}, story.members("bobby"), {(story.room, "dave")},
    )
    for name in ("carol", "dave", "erin"):
        absent(svc, story.people[name], story.room)


@pytest.mark.parametrize("backup", ["before H1", "before U"])
def test_a_replaced_revoke_does_not_reach_the_second_list(live: Deployment, backup: str) -> None:
    root = live.room("private")
    live.trust(root, add=("erin",))
    backups = {"before H1": live.backup("before H1.db")}
    live.convert(root)
    backups["before U"] = live.backup("before U.db")
    live.trust(root, remove=("erin",))
    live.svc.revoke_room_visibility(live.sessions["alice"], root, "erin")
    _open(live, root)
    live.trust(root, add=("erin",))
    assert live.convert(root) == ["alice", "erin"]
    _, database, summary = live.restore(backups[backup])
    assert names(database, "room_visible_to", root) == names(database, "room_trusted_pool", root) == {"alice", "erin"}
    assert summary["applied_visibility_revocations"] == 0


def test_the_first_list_does_not_limit_the_second(live: Deployment) -> None:
    """erin is trusted in the backup and at the second hiding, and was not at the first."""
    root = live.room("private")
    live.trust(root, add=("erin",))
    backup = live.backup()
    live.trust(root, remove=("erin",))  # not in the ledger
    assert live.convert(root) == ["alice"]
    _open(live, root)
    live.trust(root, add=("erin",))
    assert live.convert(root) == ["alice", "erin"]
    _, database, _ = live.restore(backup)
    assert names(database, "room_visible_to", root) == {"alice", "erin"}


@pytest.mark.parametrize("child_too", [False, True])
def test_a_second_hiding_does_not_leave_a_removed_leader_named(live: Deployment, child_too: bool) -> None:
    """bobby leads the hidden room in the backup, and the second hiding does not list him (#836)."""
    root = live.room("private")
    rooms = [root, live.child(root, "private")] if child_too else [root]
    bob = live.enroll("bobby", "Bob")
    live.tokens = {"alice": live.lead["token"]}
    for room_id in rooms:
        _enter(live, room_id, bob)
        _hand_over(live, room_id, "alice", "bobby", bob)
        live.svc.update_trusted_pool_directly(
            live.sessions["bobby"], room_id, live.revision(room_id), [live.owners["alice"]], []
        )
    live.svc.enable_room_visible_to(live.sessions["bobby"], root, live.revision(root))
    backup = live.backup()

    _open(live, root, by="bobby")
    # No ledger entry tells of his departure: the second hiding alone ends his membership.
    silent = Collaboration(live.db, {}, clock=live.clock, allow_room_hiding=True)
    live.svc.record_leadership_heartbeat(live.lead["token"])
    for room_id in reversed(rooms):
        silent.leave_room(bob["token"], room_id)
        live.trust(room_id, remove=("bobby",))
    assert live.convert(root) == ["alice"]

    _, database, _ = live.restore(backup)
    for room_id in rooms:
        assert bob["member_id"] not in inside(database, room_id)
        ((leader,),) = rows(database, "SELECT leader_member_id FROM room_leadership WHERE room_id = ?", room_id)
        assert leader is None or leader in inside(database, room_id)


@pytest.mark.parametrize("alice", ["inside", "only trusted"])
@pytest.mark.parametrize("visited", ["first", "last"])
def test_the_successor_is_never_somebody_whom_the_same_replay_removes(
    live: Deployment, visited: str, alice: str
) -> None:
    """The leader, the deputy and two more trusted members miss from the second list.

    In either order of the replay, the leader is then alice, whom the list has, or nobody
    if the backup does not have her inside.
    """
    root = live.room("private")
    people = {name: live.enroll(name, name.title()) for name in ("bobby", "carol", "dave", "erin")}
    # The replay visits the members of a room in the order of their IDs.
    leader, deputy, *others = sorted(
        people, key=lambda name: people[name]["member_id"], reverse=visited == "last"
    )
    live.tokens = {"alice": live.lead["token"]}
    for person in people.values():
        _enter(live, root, person)
    live.trust(root, add=(deputy, *others))
    _hand_over(live, root, "alice", leader, people[leader])
    live.svc.update_trusted_pool_directly(
        live.sessions[leader], root, live.revision(root), [live.owners["alice"]], []
    )
    if alice == "only trusted":
        live.svc.leave_room(live.lead["token"], root)
    ((epoch,),) = rows(live.db, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", root)
    live.svc.appoint_room_deputy(
        people[leader]["token"], root, epoch, people[deputy]["member_id"], live.membership(root, people[deputy])
    )
    live.svc.enable_room_visible_to(live.sessions[leader], root, live.revision(root))
    for person in (live.lead, *people.values()):
        live.svc.record_leadership_heartbeat(person["token"])
    backup = live.backup()
    assert names(backup, "room_trusted_pool", root) == {"alice", *people}

    _open(live, root, by=leader)
    silent = Collaboration(live.db, {}, clock=live.clock, allow_room_hiding=True)
    live.svc.record_leadership_heartbeat(live.lead["token"])
    if alice == "only trusted":
        _enter(live, root, live.lead, by=people[leader])
    for name in (*others, deputy, leader):
        silent.leave_room(people[name]["token"], root)
    live.trust(root, remove=tuple(people))
    assert live.convert(root) == ["alice"]

    _, database, _ = live.restore(backup)
    here = inside(database, root)
    assert here == ({live.lead["member_id"]} if alice == "inside" else set())
    ((named, second),) = rows(
        database, "SELECT leader_member_id, deputy_member_id FROM room_leadership WHERE room_id = ?", root
    )
    assert named == (live.lead["member_id"] if alice == "inside" else None) and second is None
    assert names(database, "room_trusted_pool", root) == {"alice"}


def test_before_a_hidden_room_was_created(live: Deployment) -> None:
    story = Story(live, "created")
    story.revoke_carol()
    story.open()
    story.hide_again()
    _, database, summary = live.restore(story.backups["before H1"])
    assert rows(database, "SELECT * FROM rooms") == rows(database, "SELECT * FROM room_visible_to") == []
    assert (summary["hidden_rooms_to_check"], summary["trust_to_check"]) == ([], [])


@both_origins
@pytest.mark.parametrize("opened", [False, True], ids=["nothing", "opened"])
def test_between_h1_and_u_then_nothing_or_u(live: Deployment, origin: str, opened: bool) -> None:
    story = Story(live, origin)
    if opened:
        story.open()
        _enter(live, story.room, story.people["erin"])
    svc, database, summary = story.restore("before U")
    assert summary["hidden_rooms_to_check"] == []
    assert story.state(database) == (
        [HIDDEN], {"alice", "bobby", "carol", "dave"}, {"alice"}, story.members("bobby", "carol", "dave"), set(),
    )
    absent(svc, story.people["erin"], story.room)


@both_origins
def test_between_h1_and_u_then_r_f_and_u(live: Deployment, origin: str) -> None:
    story = Story(live, origin)
    story.revoke_carol()
    story.remove_dave()
    story.open()
    svc, database, _ = story.restore("before U")
    assert story.state(database) == (
        [HIDDEN], {"alice", "bobby", "dave"}, {"alice"}, story.members("bobby"), {(story.room, "dave")},
    )
    absent(svc, story.people["carol"], story.room)


@both_origins
def test_between_h1_and_u_then_u_and_h2(live: Deployment, origin: str) -> None:
    story = Story(live, origin)
    story.open()
    story.hide_again()
    svc, database, summary = story.restore("before U")
    assert summary["hidden_rooms_to_check"] == [story.room]
    # erin was not there in the backup; carol and dave are not on the second list.
    assert story.state(database) == (
        [HIDDEN], {"alice", "bobby"}, {"alice"}, story.members("bobby"), set(),
    )
    for name in ("carol", "dave", "erin"):
        absent(svc, story.people[name], story.room)


@both_origins
def test_somebody_removed_before_h2_does_not_come_back(live: Deployment, origin: str) -> None:
    """The history that made the release before let a removed account in again (review, B1)."""
    story = Story(live, origin)
    story.open()
    live.remove(story.room, story.people["bobby"])
    for name in ("carol", "dave"):
        live.svc.leave_room(story.people[name]["token"], story.room)
    assert live.convert(story.room) == ["alice"]
    svc, database, summary = story.restore("before U")
    assert summary["hidden_rooms_to_check"] == [story.room]
    assert names(database, "room_visible_to", story.room) == {"alice"}
    assert inside(database, story.room) == story.members()
    absent(svc, story.people["bobby"], story.room)


@pytest.mark.parametrize(("origin", "backup"), [
    ("converted", "before H1"), ("converted", "before U"), ("created", "before U"),
])
def test_a_room_that_was_opened_and_then_closed_is_named(live: Deployment, origin: str, backup: str) -> None:
    story = Story(live, origin)
    story.open()
    live.trust(story.room, add=("bobby",))
    live.svc.archive_room(live.lead["token"], story.room)
    svc, database, summary = live.restore(story.backups[backup])
    assert summary["hidden_rooms_to_check"] == [story.room]
    ((flag, archived, frozen),) = rows(
        database, "SELECT visible_to_enabled, archived_at, frozen_visible_to FROM rooms WHERE room_id = ?", story.room
    )
    assert flag == 1 and archived is not None
    assert set(json.loads(frozen)) == {live.owners[n] for n in ("alice", "bobby", "carol", "dave")}
    absent(svc, story.people["erin"], story.room)
    # The way to keep such a room: a backup from after the opening.
    later = live.backup("later.db")
    _, database, summary = live.restore(later, name="later-restored.db")
    assert flags(database, story.room) == [OPEN] and summary["hidden_rooms_to_check"] == []


def test_a_child_that_closed_after_the_opening_is_named(live: Deployment) -> None:
    root = live.room("private")
    child = live.child(root, "private")
    live.convert(root)
    backup = live.backup()
    _open(live, root)
    live.svc.archive_room(live.lead["token"], child)
    _, database, summary = live.restore(backup)
    assert summary["hidden_rooms_to_check"] == [child]
    assert flags(database, root, child) == [HIDDEN, HIDDEN]


@both_origins
def test_after_u_then_nothing(live: Deployment, origin: str) -> None:
    story = Story(live, origin)
    story.revoke_carol()
    story.remove_dave()
    story.open()
    for name in ("carol", "dave"):
        _enter(live, story.room, story.people[name])
    story.backup("after U")
    svc, database, summary = story.restore("after U")
    assert (summary["hidden_rooms_to_check"], summary["applied_visibility_revocations"]) == ([], 0)
    assert story.state(database) == (
        [OPEN], set(), {"alice"}, story.members("bobby", "carol", "dave"), set(),
    )
    assert code(lambda: svc.join_room(story.people["erin"]["token"], story.room)) == "forbidden"


@both_origins
def test_after_u_then_h2(live: Deployment, origin: str) -> None:
    story = Story(live, origin)
    story.revoke_carol()
    story.open()
    story.backup("after U")
    story.hide_again()
    svc, database, summary = story.restore("after U")
    assert summary["hidden_rooms_to_check"] == [story.room]
    assert story.state(database) == ([HIDDEN], {"alice", "bobby"}, {"alice"}, story.members("bobby"), set())
    absent(svc, story.people["carol"], story.room)


@both_origins
@pytest.mark.parametrize("decided", [False, True], ids=["nothing", "R2-F2"])
def test_after_h2_then_nothing_or_r2_and_f2(live: Deployment, origin: str, decided: bool) -> None:
    story = Story(live, origin)
    story.open()
    story.hide_again()
    live.svc.grant_room_visibility(live.lead["token"], story.room, "dave")
    story.backup("after H2")
    if decided:
        live.svc.revoke_room_visibility(live.sessions["alice"], story.room, "dave")
        live.remove(story.room, story.people["erin"])
    _, database, summary = story.restore("after H2")
    assert summary["hidden_rooms_to_check"] == []
    assert story.state(database) == (
        [HIDDEN],
        {"alice", "bobby", "erin"} if decided else {"alice", "bobby", "dave", "erin"},
        {"alice"},
        story.members("bobby") if decided else story.members("bobby", "erin"),
        {(story.room, "erin")} if decided else set(),
    )


def test_a_third_hiding_replaces_the_second_too(live: Deployment) -> None:
    story = Story(live, "converted")
    story.open()
    story.hide_again()
    story.backup("after H2")
    story.open()
    live.svc.leave_room(story.people["bobby"]["token"], story.room)
    assert live.convert(story.room) == ["alice", "erin"]
    for backup, listed in (("before H1", {"alice"}), ("before U", {"alice"}), ("after H2", {"alice", "erin"})):
        _, database, summary = live.restore(story.backups[backup], name=f"from {backup}")
        assert names(database, "room_visible_to", story.room) == listed, backup
        assert summary["hidden_rooms_to_check"] == [story.room]


# --- Closed children: what a replaced decision still does -----------------------------


@dataclass
class ClosedChild:
    """bobby leads a child that trusts carol and erin, and from which dave was removed."""

    root: str
    child: str
    people: dict[str, dict[str, str]]
    backups: dict[str, Path]


def _closed_child(live: Deployment) -> ClosedChild:
    people = {name: live.enroll(name, name.title()) for name in ("bobby", "carol", "dave", "erin")}
    bob = people["bobby"]
    root = live.room("private")
    for member in people.values():
        _enter(live, root, member)
    child = live.svc.create_linked_room(
        bob["token"], root, "Side room", "R", "P", "since_joining", "side-1", visibility="private"
    )["room_id"]
    live.ack(bob, child)
    for name in ("carol", "dave", "erin"):
        _enter(live, child, people[name], bob)
    live.svc.update_trusted_pool_directly(
        live.sessions["bobby"], child, live.revision(child), [live.owners["carol"], live.owners["erin"]], []
    )
    backups = {"before H1": live.backup("before H1.db")}
    live.convert(root)
    backups["before U"] = live.backup("before U.db")
    live.remove(child, people["dave"], by=bob)
    # The child's leader and its trusted people go away; alice keeps the root open.
    for member in (live.lead, *people.values()):
        live.svc.record_leadership_heartbeat(member["token"])
    for _ in range(50):
        live.clock.advance(minutes=30)
        live.svc.record_leadership_heartbeat(live.lead["token"])
        live.svc.sweep_private_rooms()
    assert rows(live.db, "SELECT archive_reason FROM rooms WHERE room_id = ?", child) == [
        ("trusted_leadership_lost",)
    ]
    live.svc.leave_room(people["erin"]["token"], root)
    live.svc.revoke_room_visibility(live.sessions["alice"], root, "erin")
    _open(live, root)
    live.convert(root)
    return ClosedChild(root, child, people, backups)


@pytest.mark.parametrize("backup", ["before H1", "before U"])
def test_a_replaced_revoke_and_fence_still_count_in_a_closed_child(live: Deployment, backup: str) -> None:
    closed = _closed_child(live)
    erin, carol, dave = (closed.people[name] for name in ("erin", "carol", "dave"))
    svc, database, _ = live.restore(closed.backups[backup])
    answer = {"before H1": "forbidden", "before U": "not_found"}[backup]
    for core, db, refusal in ((live.svc, live.db, "forbidden"), (svc, database, answer)):
        ((frozen,),) = rows(db, "SELECT frozen_trusted_pool FROM rooms WHERE room_id = ?", closed.child)
        assert set(json.loads(frozen)) == {live.owners["bobby"], live.owners["carol"]}
        assert code(lambda core=core: core.revive_private_room(
            live.sessions["erin"], closed.child, erin["member_id"]
        )) == refusal
        successor = core.revive_private_room(
            live.sessions["carol"], closed.child, carol["member_id"]
        )["successor_room_id"]
        assert code(lambda core=core, s=successor: core.join_room(dave["token"], s)) == "forbidden"
        assert (successor, "dave") in fences(db)


def test_a_child_that_closed_while_the_room_was_open_is_not_hidden(live: Deployment) -> None:
    """The second hiding is applied where it stands, not where the first one stands."""
    root = live.room("private")
    child = live.child(root, "private")
    backup = live.backup()
    live.convert(root)
    _open(live, root)
    live.svc.archive_room(live.lead["token"], child)
    live.convert(root)

    _, database, summary = live.restore(backup)
    assert flags(database, root, child) == flags(live.db, root, child) == [HIDDEN, OPEN]
    assert summary["hidden_rooms_to_check"] == [root]


# --- Trust ----------------------------------------------------------------------------


def _hand_over(live: Deployment, room_id: str, by: str, to: str, member: dict[str, str]) -> None:
    """``to`` becomes the only trusted account and its member the leader."""
    ((epoch,),) = rows(live.db, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", room_id)
    live.svc.update_trusted_pool_directly(
        live.sessions[by], room_id, live.revision(room_id), [live.owners[to]], []
    )
    live.svc.appoint_room_deputy(
        live.tokens[by], room_id, epoch, member["member_id"], live.membership(room_id, member)
    )
    live.svc.update_trusted_pool_directly(
        live.sessions[to], room_id, live.revision(room_id), [], [live.owners[by]]
    )
    live.svc.recover_room_leadership(live.sessions[to], room_id, member["member_id"])
    live.tokens[to] = member["token"]


@pytest.mark.parametrize(
    ("came_back", "stayed"), [(False, False), (True, True), (True, False)],
    ids=["revoked", "revoked-and-back", "back-for-a-failed-attempt"],
)
def test_a_revoked_account_does_not_own_the_room_again(
    live: Deployment, monkeypatch: pytest.MonkeyPatch, came_back: bool, stayed: bool
) -> None:
    """The backup and the second hiding have no trusted account in common (review, B3)."""
    live.tokens = {"alice": live.lead["token"]}
    bob, carol = live.enroll("bobby", "Bob"), live.enroll("carol", "Carol")
    root = live.svc.create_room(
        live.lead["token"], "Launch plan", "R", "P", visibility="private", visible_to=["bobby"]
    )["room_id"]
    live.ack(live.lead, root)
    live.join(bob, root)
    _hand_over(live, root, "alice", "bobby", bob)
    backup = live.backup()
    live.svc.grant_room_visibility(bob["token"], root, "carol")
    live.join(carol, root)
    _hand_over(live, root, "bobby", "carol", carol)
    live.svc.leave_room(bob["token"], root)
    live.svc.revoke_room_visibility(live.sessions["carol"], root, "bobby")
    _open(live, root, "carol")
    if came_back:
        _enter(live, root, bob, carol)
    if came_back and not stayed:
        # This entry lists bobby and counts too, because the next one does not replace it.
        live.sessions["alice"], alice = live.sessions["carol"], live.sessions["alice"]
        _fail_after_the_entry(live, root, monkeypatch)
        live.sessions["alice"] = alice
        assert live.owners["bobby"] in live.entries()[-1]["payload"]["owner_ids"]
        live.svc.leave_room(bob["token"], root)
    live.svc.enable_room_visible_to(live.sessions["carol"], root, live.revision(root))

    svc, database, summary = live.restore(backup)

    kept = {"bobby"} if stayed else set()
    assert names(database, "room_trusted_pool", root) == kept
    assert names(database, "room_visible_to", root) == {"alice"} | kept
    assert summary["trust_to_check"] == [{"room_id": root, "accounts": sorted(kept)}]
    if not stayed:
        absent(svc, bob, root)


# --- Entries that do not say what they replace, failed attempts, trials ---------------


def _without_replaces(live: Deployment, monkeypatch: pytest.MonkeyPatch, call) -> None:
    """Write the entry as the first release that hides rooms does."""
    record = live.svc._record_visibility_decision

    def old(connection, room_id, kind, payload, at):
        return record(connection, room_id, kind, {k: v for k, v in payload.items() if k != "replaces"}, at)

    with monkeypatch.context() as patch:
        patch.setattr(live.svc, "_record_visibility_decision", old)
        call()
    assert "replaces" not in live.entries()[-1]["payload"]


@pytest.mark.parametrize(("origin", "backup"), [
    ("converted", "before H1"), ("converted", "before U"), ("created", "before U"),
])
def test_a_second_hiding_by_the_first_release_counts(
    live: Deployment, monkeypatch: pytest.MonkeyPatch, origin: str, backup: str
) -> None:
    story = Story(live, origin)
    story.open()
    _without_replaces(live, monkeypatch, story.hide_again)
    svc, database, summary = story.restore(backup)
    assert summary["hidden_rooms_to_check"] == [story.room]
    assert names(database, "room_visible_to", story.room) == {"alice", "bobby"}
    for name in ("carol", "dave", "erin"):
        absent(svc, story.people[name], story.room)


def test_a_first_attempt_that_failed_does_not_change_the_list_of_the_backup(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, bob = live.room("private"), live.enroll("bobby", "Bob")
    _fail_after_the_entry(live, root, monkeypatch)  # its entry lists alice alone
    _enter(live, root, bob)
    assert live.convert(root) == ["alice", "bobby"]
    backup = live.backup()
    _open(live, root)
    _, database, summary = live.restore(backup)
    assert names(database, "room_visible_to", root) == {"alice", "bobby"}
    assert summary["hidden_rooms_to_check"] == []


def test_a_second_attempt_that_failed_hides_the_open_room(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    story = Story(live, "converted")
    story.open()
    story.backup("after U")
    _fail_after_the_entry(live, story.room, monkeypatch)
    assert flags(live.db, story.room) == [OPEN]
    for backup in ("before H1", "before U", "after U"):
        _, database, summary = live.restore(story.backups[backup], name=f"from {backup}")
        assert flags(database, story.room) == [HIDDEN]
        assert names(database, "room_visible_to", story.room) == {"alice", "bobby", "carol", "dave"}
        assert summary["hidden_rooms_to_check"] == [story.room]
    # Repeated, both entries count, and only whom both list is let in.
    live.svc.leave_room(story.people["carol"]["token"], story.room)
    live.convert(story.room)
    _, database, _ = live.restore(story.backups["before U"], name="repeated.db")
    assert names(database, "room_visible_to", story.room) == {"alice", "bobby", "dave"}


def test_a_failed_second_attempt_does_not_change_the_list_of_a_later_backup(
    live: Deployment, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its entry replaces the first hiding, and not the one that the backup holds."""
    story = Story(live, "converted")
    story.open()
    _fail_after_the_entry(live, story.room, monkeypatch)  # its entry does not list erin
    story.hide_again()
    story.backup("after H2")
    _, database, summary = story.restore("after H2")
    assert names(database, "room_visible_to", story.room) == {"alice", "bobby", "erin"}
    assert summary["hidden_rooms_to_check"] == []


def test_a_trial_that_opened_and_hid_the_room_adds_nobody(live: Deployment) -> None:
    story = Story(live, "converted")
    story.revoke_carol()  # in the live room, after the backup
    _goes_on_from(live, story.backups["before U"], "trial.db")
    story.open()
    story.hide_again()  # with erin, whom only the trial let in
    svc, database, summary = live.restore(story.backups["before U"])
    assert names(database, "room_visible_to", story.room) == {"alice", "bobby"}
    assert summary["hidden_rooms_to_check"] == [story.room]
    for name in ("carol", "erin"):
        absent(svc, story.people[name], story.room)


# --- The ledger is needed as before ---------------------------------------------------


@pytest.mark.parametrize("ledger", ["none", "empty"])
def test_an_opened_room_still_needs_the_ledger(live: Deployment, ledger: str) -> None:
    """It may have been hidden again since the backup, and only the ledger knows."""
    story = Story(live, "converted")
    story.open()
    story.backup("after U")
    story.hide_again()
    database = story.backups["after U"]
    path = None
    if ledger == "empty":
        path = live.root / "empty.jsonl"
        path.touch(mode=0o600)
    core = Collaboration(database, {}, clock=live.clock)
    with pytest.raises(ReconciliationLedgerError):
        core.reconcile_restored_database(ledger_path=path)
    core.close()
    assert flags(database, story.room) == [OPEN]


def test_a_server_with_another_ledger_does_not_start_on_an_opened_room(live: Deployment) -> None:
    story = Story(live, "converted")
    story.open()
    live.svc.close()
    with pytest.raises(ReconciliationLedgerError):
        live.serve(live.db, live.ledger_of())
    live.svc = live.serve(live.db)


def test_a_restored_fence_is_found_when_the_room_is_hidden_again(live: Deployment) -> None:
    """The restored database never saw the removal, only the ledger's entry about it."""
    story = Story(live, "converted")
    story.remove_dave()
    story.open()
    live.svc.close()
    live.svc, live.db, _ = live.restore(story.backups["before U"])
    assert fences(live.db) == {(story.room, "dave")}
    story.open()
    assert fences(live.db) == set()
    live.trust(story.room, add=("dave",))  # so that the second hiding lists the account
    live.convert(story.room)
    assert fences(live.db) == {(story.room, "dave")}


# --- What the first release that hides rooms has stored -------------------------------


def test_a_room_that_the_first_release_hid_is_opened_hidden_again_and_restored(live: Deployment) -> None:
    """A database and a ledger that release e2e6597b wrote with its own code."""
    live.svc.close()
    live.db.unlink()
    recorded = hidden_fixture.load(live.db, live.ledger)
    room, token = recorded["room_id"], hidden_fixture.member_token
    live.svc = live.serve(live.db)
    for name in hidden_fixture.USERS:
        session = live.svc.login(name, hidden_fixture.PASSWORD, purpose="enrollment")
        live.sessions[name] = session["access_token"]
    live.owners = {row["username"]: row["owner_id"] for row in live.svc.list_accounts()}
    people = {name: {"token": token(name), "member_id": recorded["members"][name]} for name in hidden_fixture.USERS}
    live.lead = people["alice"]
    assert names(live.db, "room_visible_to", room) == {"alice", "bobby"}
    absent(live.svc, people["carol"], room)
    backup = live.backup()

    _, unchanged, summary = live.restore(backup, name="unchanged.db")
    assert names(unchanged, "room_visible_to", room) == {"alice", "bobby"}
    assert summary["hidden_rooms_to_check"] == []

    _open(live, room)
    live.remove(room, people["bobby"])
    _enter(live, room, people["dave"])
    assert live.convert(room) == ["alice", "dave"]
    # Both decisions of the first release, and the removal of bobby.
    assert len(live.entries()[-1]["payload"]["replaces"]) == 3

    svc, database, summary = live.restore(backup)
    assert summary["hidden_rooms_to_check"] == [room]
    assert names(database, "room_visible_to", room) == {"alice"}
    for name in ("bobby", "carol", "dave"):
        absent(svc, people[name], room)
