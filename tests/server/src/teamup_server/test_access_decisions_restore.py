"""A restore keeps the recorded decisions that ended access (#821).

Contract: docs/modules/server-backup.md#what-a-restore-undoes-821.
"""

import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from copy import copy
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from teamup_core import reconciliation_ledger
from teamup_server import account_cli
from teamup_server import main as server_main
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)
from test_contract import server_env

from tests._env import PROCESS_START_TIMEOUT

OLD, NEW, NEWER = "the first password", "the second password", "the third password"
CHECKS = ("accounts_to_check", "member_access_to_check", "private_rooms_to_check")
NOTHING = {name: [] for name in CHECKS}


class World:
    """A live Server's core, its ledger, and the backups restored from it."""

    def __init__(self, path, *, recording=True, **options):
        self.path, self.recording, self.options = path, recording, options
        self.now = datetime(2026, 12, 27, 12, tzinfo=UTC)
        self.ledger = path / "ledger.jsonl"
        self.db = path / "live.db"
        self.copies = 0
        self.core = self.open()
        self.member_token = {}
        for name in ("alice", "bobby"):
            self.core.create_account(name, OLD)
        self.owner = {row["username"]: row["owner_id"] for row in self.core.list_accounts()}
        self.session = {name: self.sign_in(self.core, name, OLD) for name in ("alice", "bobby")}
        self.lead, self.lead_id = self.enroll("alice", "lead")
        self.agent, self.agent_id = self.enroll("bobby", "agent")

    def copy(self, path, **options):
        """The same Server in another folder, before it recorded anything. Quicker than a new one."""
        assert not self.ledger.exists()
        other = copy(self)
        other.path, other.copies = path, 0
        other.recording = options.pop("recording", self.recording)
        other.options = self.options | options
        other.ledger, other.db = path / self.ledger.name, path / self.db.name
        # Made there, not moved: on Windows a moved file keeps the access rules of its old folder.
        with closing(sqlite3.connect(self.db)) as mine, closing(sqlite3.connect(other.db)) as theirs:
            mine.backup(theirs)
        other.member_token, other.owner, other.session = dict(self.member_token), dict(self.owner), dict(self.session)
        other.core = other.open()
        return other

    def open(self, db=None):
        return Collaboration(
            db or self.db, {}, clock=lambda: self.now, reconciliation_ledger_path=self.ledger,
            record_access_decisions=self.recording, allow_room_hiding=True, **self.options,
        )

    @staticmethod
    def sign_in(core, name, password, purpose="enrollment"):
        return core.login(name, password, purpose)["access_token"]

    def enroll(self, account, name):
        token = token_urlsafe(32)
        profile = self.core.enroll(
            self.session[account], harness_instance_id="h", session_key=name, member_token=token,
            name=name, description=name,
        )
        return token, profile["member_id"]

    def bind(self, core, session, *, force=False):
        token = token_urlsafe(32)
        self.now += timedelta(hours=1)
        core.bind_member(
            session, self.agent_id, harness_instance_id="h", session_key=f"s-{token}",
            member_token=token, force=force, owner_action=True, owner_override=True,
        )
        return token

    def backup(self, source=None):
        self.copies += 1
        target = self.path / f"backup-{self.copies}.db"
        with closing(sqlite3.connect(source or self.db)) as live, closing(sqlite3.connect(target)) as copy:
            live.backup(copy)
        return target

    def reconcile(self, backup):
        """Restore as the operator does: a core without a ledger replays the surviving one."""
        core = Collaboration(backup, {}, clock=lambda: self.now)
        result = core.reconcile_restored_database(ledger_path=self.ledger, require_ledger=True)
        return core, {name: result[name] for name in CHECKS}

    def entries(self):
        if not self.ledger.exists():
            return []
        return [json.loads(line) for line in self.ledger.read_text().splitlines()]

    def public_room(self, name="Open"):
        return self.core.create_room(self.lead, name, rules="R", protocol="P", visibility="public")["room_id"]

    def set_visibility(self, room, visibility, core=None, who="alice"):
        core = core or self.core
        with closing(sqlite3.connect(core._db_path)) as connection:
            ((revision,),) = connection.execute(
                "SELECT policy_revision FROM rooms WHERE room_id = ?", (room,)
            ).fetchall()
        core.update_room_visibility(self.session[who], room, revision, visibility)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def refused(call, *args, code="unauthorized", **kwargs):
    with pytest.raises(CollaborationError) as error:
        call(*args, **kwargs)
    assert error.value.code == code, error.value.code


GRANTS = {
    "console_read": (
        lambda core, room: core.grant_console_read("bobby"),
        lambda core, room: core.revoke_console_read("bobby"),
    ),
    "account_admin": (
        lambda core, room: core.set_account_admin("bobby", granted=True),
        lambda core, room: core.set_account_admin("bobby", granted=False),
    ),
    "server_deploy": (
        lambda core, room: core.set_server_deploy("bobby", granted=True),
        lambda core, room: core.set_server_deploy("bobby", granted=False),
    ),
    "maintenance_read": (
        lambda core, room: core.set_maintenance_grant("bobby", "maintenance_read", True),
        lambda core, room: core.set_maintenance_grant("bobby", "maintenance_read", False),
    ),
    "logs_read": (
        lambda core, room: core.set_maintenance_grant("bobby", "logs_read", True),
        lambda core, room: core.set_maintenance_grant("bobby", "logs_read", False),
    ),
    "transcript_read": (
        lambda core, room: core.grant_transcript_read("bobby", room),
        lambda core, room: core.revoke_transcript_read("bobby", room),
    ),
}


def granted(core):
    with closing(sqlite3.connect(core._db_path)) as connection:
        return {
            *(scope for (scope,) in connection.execute("SELECT scope FROM operator_grants")),
            *(scope for (scope,) in connection.execute("SELECT scope FROM operator_maintenance_grants")),
            *("account_admin" for _ in connection.execute("SELECT 1 FROM account_admin_grants")),
            *("server_deploy" for _ in connection.execute("SELECT 1 FROM server_deploy_grants")),
        }


@pytest.mark.parametrize("how", ["change", "reset"])
def test_a_restore_does_not_bring_back_an_old_password(world, how):
    backup = world.backup()
    if how == "change":
        world.core.change_password(world.session["bobby"], OLD, NEW)
    else:
        world.core.reset_account_password("bobby", NEW)
    assert [(entry["kind"], entry["payload"]) for entry in world.entries()] == [
        ("account_access_ended", {"owner_id": world.owner["bobby"], "access": "password"})
    ]

    core, checks = world.reconcile(backup)
    assert checks == NOTHING | {"accounts_to_check": [{"username": "bobby", "access": "password"}]}
    for password in (OLD, NEW):
        refused(core.login, "bobby", password)
    refused(core.list_account_members, world.session["bobby"])
    assert core.get_member(world.agent)["member_id"] == world.agent_id  # as for a live reset
    assert core.list_account_members(world.session["alice"])["members"]  # nobody else is touched

    core.reset_account_password("bobby", NEWER)
    assert world.sign_in(core, "bobby", NEWER)
    core, checks = world.reconcile(backup)  # a second run changes nothing
    assert checks == NOTHING and world.sign_in(core, "bobby", NEWER)


def test_two_password_changes_name_the_account_once(world):
    backup = world.backup()
    for password in (NEW, NEWER):
        world.core.reset_account_password("bobby", password)
    _, checks = world.reconcile(backup)
    assert checks["accounts_to_check"] == [{"username": "bobby", "access": "password"}]


def test_a_password_that_the_backup_holds_stays(world):
    world.core.reset_account_password("bobby", NEW)
    core, checks = world.reconcile(world.backup())
    assert checks == NOTHING and world.sign_in(core, "bobby", NEW)


@pytest.mark.parametrize("access", GRANTS)
def test_a_restore_does_not_bring_back_a_revoked_grant(world, access):
    grant, revoke = GRANTS[access]
    room = world.public_room()
    for each, _ in GRANTS.values():
        each(world.core, room)
    console = world.sign_in(world.core, "bobby", OLD, "console")
    assert world.core.console_accounts(console)
    backup = world.backup()
    revoke(world.core, room)
    named = {"room_id": room} if access == "transcript_read" else {}
    assert [(entry["kind"], entry["payload"]) for entry in world.entries()] == [
        ("account_access_ended", {"owner_id": world.owner["bobby"], "access": access, **named})
    ]

    core, checks = world.reconcile(backup)
    assert checks == NOTHING | {"accounts_to_check": [{"username": "bobby", "access": access, **named}]}
    assert granted(core) == set(GRANTS) - {access}
    if access in ("console_read", "account_admin"):
        refused(core.console_accounts, console, code="forbidden")

    grant(core, room)
    core, checks = world.reconcile(backup)
    assert checks == NOTHING and granted(core) == set(GRANTS)


@pytest.mark.parametrize("access", GRANTS)
def test_a_grant_given_again_before_the_backup_stays(world, access):
    grant, revoke = GRANTS[access]
    room = world.public_room()
    grant(world.core, room)
    revoke(world.core, room)
    grant(world.core, room)
    core, checks = world.reconcile(world.backup())
    assert checks == NOTHING and granted(core) == {access}


def test_a_transcript_revoke_ends_only_the_grant_for_that_room(world):
    first, second = world.public_room("First"), world.public_room("Second")
    for room in (first, second):
        world.core.grant_transcript_read("bobby", room)
    backup = world.backup()
    world.core.revoke_transcript_read("bobby", first)
    core, _ = world.reconcile(backup)
    with closing(sqlite3.connect(core._db_path)) as connection:
        assert connection.execute("SELECT room_id FROM operator_grants").fetchall() == [(second,)]


@pytest.mark.parametrize("how", ["released", "owner_released", "taken_over"])
def test_a_restore_does_not_bring_back_an_ended_binding(world, how):
    backup = world.backup()
    if how == "released":
        with closing(sqlite3.connect(world.db)) as connection, connection:
            connection.execute("UPDATE member_bindings SET binding_pinned = 0")
        world.core.release_member_binding(world.session["bobby"], world.agent)
    elif how == "owner_released":
        world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    else:
        successor = world.bind(world.core, world.session["bobby"], force=True)
    assert [(entry["kind"], entry["payload"]) for entry in world.entries()] == [
        ("member_access_ended", {"member_id": world.agent_id, "access": "binding", "binding_epoch": 2})
    ]

    core, checks = world.reconcile(backup)
    assert checks == NOTHING | {
        "member_access_to_check": [{"member_id": world.agent_id, "access": "binding"}]
    }
    refused(core.get_member, world.agent)
    if how == "taken_over":
        refused(core.get_member, successor)  # the ledger does not know this token
    assert core.get_member(world.lead)["member_id"] == world.lead_id

    # The owner connects a session again, and a second run leaves it alone.
    again = world.bind(core, world.session["bobby"])
    core, checks = world.reconcile(backup)
    assert checks == NOTHING and core.get_member(again, include_binding=True)["binding_epoch"] == 3


def test_a_binding_made_before_the_backup_stays(world):
    world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    bound = world.bind(world.core, world.session["bobby"])
    core, checks = world.reconcile(world.backup())
    assert checks == NOTHING and core.get_member(bound)["member_id"] == world.agent_id


def test_a_binding_that_goes_on_is_not_recorded(world):
    world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    token = token_urlsafe(32)
    for wake in (True, True, False):  # a first bind of a free member, a repeat, a wake change
        world.core.bind_member(
            world.session["bobby"], world.agent_id, harness_instance_id="h", session_key="again",
            member_token=token, connect_wake=wake,
        )
    world.core.set_member_wake(token, True)
    assert len(world.entries()) == 1


@pytest.mark.parametrize("how", ["owner", "self"])
def test_a_restore_keeps_a_member_retired(world, how):
    room = world.public_room()
    world.core.join_room(world.agent, room)
    backup = world.backup()
    if how == "owner":
        world.core.retire_member(world.session["bobby"], world.agent_id)
    else:
        world.core.retire_self(world.agent)
    world.core.retire_member(world.session["bobby"], world.agent_id)  # a repeat writes nothing
    assert [(entry["kind"], entry["payload"]) for entry in world.entries()] == [
        ("member_access_ended", {"member_id": world.agent_id, "access": "member"})
    ]

    core, checks = world.reconcile(backup)
    assert checks == NOTHING | {
        "member_access_to_check": [{"member_id": world.agent_id, "access": "member"}]
    }
    refused(core.get_member, world.agent)
    refused(
        core.bind_member, world.session["bobby"], world.agent_id, harness_instance_id="h",
        session_key="x", member_token=token_urlsafe(32), code="member_retired",
    )
    with closing(sqlite3.connect(backup)) as connection:
        inside = connection.execute("SELECT member_id FROM room_members WHERE room_id = ?", (room,))
        assert inside.fetchall() == [(world.lead_id,)]
    assert world.reconcile(backup)[1] == NOTHING


def test_a_released_and_then_retired_member_is_named_once(world):
    backup = world.backup()
    world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    world.core.retire_member(world.session["bobby"], world.agent_id)
    assert world.reconcile(backup)[1]["member_access_to_check"] == [
        {"member_id": world.agent_id, "access": "member"}
    ]


def test_a_restore_keeps_a_room_private(world):
    room = world.public_room()
    backup = world.backup()
    world.set_visibility(room, "private")
    assert [(entry["kind"], entry["payload"]) for entry in world.entries()] == [
        ("room_made_private", {
            "room_id": room, "policy_revision": 2, "trusted": [world.owner["alice"]],
        })
    ]

    core, checks = world.reconcile(backup)
    assert checks == NOTHING | {"private_rooms_to_check": [found(room, "alice")]}
    refused(core.join_room, world.agent, room, code="forbidden")
    core.sweep_private_rooms()  # what the Server does next: the trusted lead keeps the room open
    with closing(sqlite3.connect(backup)) as connection:
        assert connection.execute(
            "SELECT visibility, archived_at, policy_revision FROM rooms WHERE room_id = ?", (room,)
        ).fetchall() == [("private", None, 2)]

    world.set_visibility(room, "public", core)
    core, checks = world.reconcile(backup)
    assert checks == NOTHING
    core.join_room(world.agent, room)


def test_a_room_made_public_again_before_the_backup_stays_public(world):
    room = world.public_room()
    world.set_visibility(room, "private")
    world.set_visibility(room, "public")
    core, checks = world.reconcile(world.backup())
    assert checks == NOTHING
    core.join_room(world.agent, room)


@pytest.mark.parametrize("private_first", [False, True])
def test_hiding_a_room_writes_only_its_own_entry(world, private_first):
    room = world.public_room()
    backup = world.backup()
    if private_first:
        world.set_visibility(room, "private")
    world.core.enable_room_visible_to(world.session["alice"], room, 1 + private_first)
    assert [entry["kind"] for entry in world.entries()] == [
        *(["room_made_private"] if private_first else []), "visible_to_enabled"
    ]
    core, checks = world.reconcile(backup)
    assert checks == NOTHING  # hidden_rooms_to_check names it
    refused(core.join_room, world.agent, room, code="not_found")


def test_an_open_public_child_becomes_private_with_its_room(world):
    room = world.public_room()
    world.core.read_board(world.lead, room)
    world.core.confirm_board(world.lead, room, 1)
    child = world.core.create_linked_room(
        world.lead, room, "Child", "R", "P", "since_joining", "child", visibility="public",
    )["room_id"]
    backup = world.backup()
    world.core.archive_room(world.lead, child)  # a public closure is not recorded
    world.set_visibility(room, "private")
    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == sorted([
        found(room, "alice"), found(child, "alice", from_backup=True, parent=room),
    ], key=lambda item: item["room_id"])
    for each in (room, child):
        refused(core.join_room, world.agent, each, code="forbidden")


def private_room(world, name):
    return world.core.create_room(
        world.lead, name, rules="R", protocol="P", visibility="private",
    )["room_id"]


def child_of(world, room, visibility):
    return world.core.create_linked_room(
        world.lead, room, "Child", "R", "P", "retained", f"child-{room}", visibility=visibility,
    )["room_id"]


def share(world, room):
    return world.core.create_room_share(world.lead, room, str(uuid4()))["share_token"]


def found(room, *accounts, needs_leader=False, from_backup=False, parent=None):
    """What the answer says about one private room."""
    return {
        "room_id": room, **({"parent_room_id": parent} if parent else {}), "accounts": list(accounts),
        "needs_leader": needs_leader, "trust_from_backup": from_backup,
    }


def trust(world, room, *, add=(), remove=()):
    """A trusted leader changes who is trusted; the ledger holds only the later room entry."""
    pool = world.core.room_trusted_pool(world.lead, room)
    world.core.update_trusted_pool_directly(
        world.session["alice"], room, pool["policy_revision"],
        [world.owner[name] for name in add], [world.owner[name] for name in remove],
    )


def hand_over(world, room):
    world.core.record_leadership_heartbeat(world.agent)
    candidates = world.core.room_leadership_candidates(world.lead, room)
    world.core.handoff_room_leadership(
        world.lead, room, candidates["leadership_epoch"], "choose", member_id=world.agent_id,
        membership_id=candidates["candidates"][0]["membership_id"],
    )


def state(core, room):
    """The visibility of a room, whether it is closed, its leader and its trusted owners."""
    with closing(sqlite3.connect(core._db_path)) as connection:
        row = connection.execute(
            "SELECT visibility, archive_reason, leader_member_id FROM rooms "
            "LEFT JOIN room_leadership USING (room_id) WHERE room_id = ?", (room,),
        ).fetchone()
        pool = connection.execute("SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", (room,))
        return (*row, {owner for (owner,) in pool})


def post(world, token, room):
    world.core.confirm_board(token, room, world.core.read_board(token, room)["version"])
    world.core.send_message(token, room, f"keep-{room}", "keep this")


def kept(core, room):
    with closing(sqlite3.connect(core._db_path)) as connection:
        return connection.execute(
            "SELECT 1 FROM messages WHERE room_id = ? AND text = 'keep this'", (room,)
        ).fetchone()


def let_time_pass(world, core, room=None, token=None):
    """What the restored Server does in its first days, if ``token`` returns and posts, or nobody does."""
    for hours in range(60):
        if token is not None:
            core.record_leadership_heartbeat(token)
            if hours % 12 == 0:
                core.read_board(token, room)
                core.confirm_board(token, room, 1)
                core.send_message(token, room, f"after-{hours}", "back again")
        while core.maintain_rooms():
            pass
        world.now += timedelta(hours=1)


@pytest.mark.parametrize("private_in_backup", [False, True])
def test_a_room_stays_open_for_those_who_were_trusted_when_it_became_private(world, private_in_backup):
    """In the backup only alice is trusted, and she is disabled since."""
    room = world.public_room()
    world.core.join_room(world.agent, room)
    post(world, world.lead, room)
    if private_in_backup:
        world.set_visibility(room, "private")
    backup = world.backup()
    if private_in_backup:
        world.set_visibility(room, "public")
    trust(world, room, add=["bobby"])
    hand_over(world, room)
    world.set_visibility(room, "private", who="bobby")
    world.core.disable_account("alice")

    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "bobby")]
    let_time_pass(world, core, room, world.agent)
    assert state(core, room) == ("private", None, world.agent_id, {world.owner["bobby"]})
    assert kept(core, room)


def test_an_unavailable_leader_can_be_replaced_within_a_day(world):
    """Nobody of the trusted accounts is inside: the guide says to recover the leadership."""
    room = world.public_room()
    post(world, world.lead, room)
    backup = world.backup()
    trust(world, room, add=["bobby"])
    world.set_visibility(room, "private")
    world.core.disable_account("alice")

    followed = world.backup(backup)
    core, checks = world.reconcile(followed)
    assert checks["private_rooms_to_check"] == [found(room, "bobby", needs_leader=True)]
    while core.maintain_rooms():
        pass
    world.now += timedelta(hours=23)
    app = server_main.create_app(followed, clock=lambda: world.now, reconciliation_ledger_path=world.ledger)
    with TestClient(app) as client:  # the three requests of the guide
        answer = client.post("/v1/auth/login", json={"username": "bobby", "password": OLD})
        headers = {"Authorization": f"Bearer {answer.json()['access_token']}"}
        (agent,) = client.get("/v1/account/members", headers=headers).json()["members"]
        answer = client.post(
            f"/v1/account/rooms/{room}/recover-leadership", headers=headers,
            json={"member_id": agent["member_id"]},
        )
    assert answer.status_code == 200 and answer.json()["joined"], answer.text
    let_time_pass(world, core, room, world.agent)
    assert state(core, room)[:3] == ("private", None, world.agent_id)
    assert kept(core, room)

    core, _ = world.reconcile(backup)  # and if nobody does it
    let_time_pass(world, core)
    assert state(core, room)[1] == "trusted_leadership_lost" and not kept(core, room)


def test_a_room_is_not_judged_before_the_last_entry(world):
    """bobby is trusted only by the last entry; the one before it takes alice away."""
    room = private_room(world, "Private")
    world.core.redeem_room_share(world.agent, room, share(world, room))
    post(world, world.lead, room)
    backup = world.backup()
    world.set_visibility(room, "public")
    trust(world, room, add=["bobby"])
    hand_over(world, room)
    world.core.disable_account("alice")
    world.set_visibility(room, "private", who="bobby")

    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "bobby")]
    let_time_pass(world, core, room, world.agent)
    assert state(core, room) == ("private", None, world.agent_id, {world.owner["bobby"]}) and kept(core, room)


def test_an_old_deadline_does_not_close_a_room_during_the_replay(world):
    """The backup is made while the leader is away; afterwards a plain member is disabled."""
    room = private_room(world, "Private")
    world.core.redeem_room_share(world.agent, room, share(world, room))
    post(world, world.lead, room)
    world.now += timedelta(hours=1)
    world.core.maintain_rooms()  # the grace period starts
    backup = world.backup()
    world.core.record_leadership_heartbeat(world.lead)
    world.core.maintain_rooms()
    world.core.disable_account("bobby")
    world.now += timedelta(hours=25)

    core, checks = world.reconcile(backup)
    assert checks == NOTHING
    let_time_pass(world, core, room, world.lead)
    assert state(core, room)[:3] == ("private", None, world.lead_id) and kept(core, room)


def test_a_child_that_closes_with_its_parent_is_named(world):
    """The restore closes the parent, which trusts nobody any more, and so its child."""
    room = private_room(world, "Private")
    child = child_of(world, room, "private")
    backup = world.backup()
    trust(world, room, add=["bobby"])
    trust(world, child, add=["bobby"])
    world.core.disable_account("alice")
    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == sorted([
        found(room, needs_leader=True, from_backup=True),
        found(child, needs_leader=True, from_backup=True, parent=room),
    ], key=lambda item: item["room_id"])
    assert state(core, room)[1] == state(core, child)[1] == "trusted_pool_lost"


def test_a_room_that_nobody_can_keep_open_is_named(world):
    """bobby is trusted only since the room became private, and that is not recorded."""
    room = world.public_room()
    backup = world.backup()
    world.set_visibility(room, "private")
    trust(world, room, add=["bobby"])
    world.core.disable_account("alice")
    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, needs_leader=True, from_backup=True)]
    let_time_pass(world, core)
    assert state(core, room)[1] == "trusted_pool_lost"


def test_a_restore_trusts_nobody_who_was_removed(world):
    """The entry's accounts replace those of the backup, not only add to them."""
    room = world.public_room()
    trust(world, room, add=["bobby"])
    backup = world.backup()
    trust(world, room, remove=["bobby"])
    world.set_visibility(room, "private")
    core, _ = world.reconcile(backup)
    assert state(core, room)[3] == {world.owner["alice"]}


@pytest.mark.parametrize("hidden", [False, True])
def test_an_older_entry_gives_no_trust_back(world, monkeypatch, hidden):
    """The entry's own transaction failed, or a later entry took the account off the list."""
    room = world.public_room()
    trust(world, room, add=["bobby"])
    if hidden:
        backup = world.backup()
        world.set_visibility(room, "private")
        world.core.enable_room_visible_to(world.session["alice"], room, 3)
        trust(world, room, remove=["bobby"])
        world.core.revoke_room_visibility(world.session["alice"], room, "bobby")
    else:
        with monkeypatch.context() as patch:
            patch.setattr(Collaboration, "_note_access_decision", lambda *args: 1 / 0)
            with pytest.raises(ZeroDivisionError):
                world.set_visibility(room, "private")
        trust(world, room, remove=["bobby"])
        backup = world.backup()
    core, _ = world.reconcile(backup)
    assert state(core, room)[0] == "private" and state(core, room)[3] == {world.owner["alice"]}


def test_trust_given_after_a_failed_attempt_stays(world, monkeypatch):
    """The backup is not older than the entry, so it knows better who is trusted."""
    room = world.public_room()
    with monkeypatch.context() as patch:
        patch.setattr(Collaboration, "_note_access_decision", lambda *args: 1 / 0)
        with pytest.raises(ZeroDivisionError):
            world.set_visibility(room, "private")
    trust(world, room, add=["bobby"])
    core, _ = world.reconcile(world.backup())
    assert state(core, room)[0] == "private" and state(core, room)[3] == set(world.owner.values())


def test_the_backup_decides_if_nobody_of_the_entry_is_left(world):
    """Otherwise the room would close at once; the answer names who is trusted instead."""
    world.core.create_account("carol", OLD)
    world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
    room = world.public_room()
    trust(world, room, add=["bobby"])
    backup = world.backup()
    trust(world, room, remove=["bobby"])
    world.set_visibility(room, "private")
    trust(world, room, add=["carol"])
    world.core.disable_account("alice")
    _, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "bobby", needs_leader=True, from_backup=True)]


def test_an_entry_is_newer_than_a_removal_in_the_backup(world):
    """The backup knows that bobby was removed; the entry, that only he is trusted since."""
    world.core.create_account("carol", OLD)
    world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
    room = world.public_room()
    world.core.join_room(world.agent, room)
    trust(world, room, add=["bobby", "carol"])
    trust(world, room, remove=["bobby"])
    backup = world.backup()
    trust(world, room, add=["bobby"])
    hand_over(world, room)
    pool = world.core.room_trusted_pool(world.agent, room)
    world.core.update_trusted_pool_directly(
        world.session["bobby"], room, pool["policy_revision"], [], [world.owner["alice"], world.owner["carol"]],
    )
    world.set_visibility(room, "private", who="bobby")
    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "bobby")]
    assert state(core, room)[3] == {world.owner["bobby"]}


def test_accounts_that_the_backup_does_not_have_trust_nobody(world):
    """carol is newer than the backup: its own trusted accounts keep the room, and it says so."""
    room = world.public_room()
    backup = world.backup()
    world.core.create_account("carol", OLD)
    world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
    world.session["carol"] = world.sign_in(world.core, "carol", OLD)
    carol, _ = world.enroll("carol", "carol")
    world.core.join_room(carol, room)
    trust(world, room, add=["carol"])
    world.agent, world.agent_id = carol, world.core.get_member(carol)["member_id"]
    hand_over(world, room)
    pool = world.core.room_trusted_pool(carol, room)
    world.core.update_trusted_pool_directly(
        world.session["carol"], room, pool["policy_revision"], [], [world.owner["alice"]],
    )
    world.set_visibility(room, "private", who="carol")
    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "alice", from_backup=True)]
    assert state(core, room)[:2] == ("private", None)


@pytest.mark.parametrize("gone", ["missing", "disabled", "all disabled"])
def test_only_the_last_entry_of_a_room_says_who_is_trusted(world, gone):
    """The first entry trusts alice and bobby, the last one only carol, who is gone after the restore."""

    def add_carol():
        world.core.create_account("carol", OLD)
        world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
        world.session["carol"] = world.sign_in(world.core, "carol", OLD)

    if gone != "missing":
        add_carol()
    room = world.public_room()
    backup = world.backup()
    trust(world, room, add=["bobby"])
    world.set_visibility(room, "private")
    world.set_visibility(room, "public")
    if gone == "missing":
        add_carol()
    world.agent, world.agent_id = world.enroll("carol", "carol")
    world.core.join_room(world.agent, room)
    trust(world, room, add=["carol"])
    hand_over(world, room)
    pool = world.core.room_trusted_pool(world.agent, room)
    world.core.update_trusted_pool_directly(
        world.session["carol"], room, pool["policy_revision"], [], [world.owner["alice"], world.owner["bobby"]],
    )
    world.set_visibility(room, "private", who="carol")
    if gone != "missing":
        # dave is trusted last. Nothing records that, so the room is open live.
        world.core.create_account("dave", OLD)
        world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
        pool = world.core.room_trusted_pool(world.agent, room)
        world.core.update_trusted_pool_directly(
            world.session["carol"], room, pool["policy_revision"], [world.owner["dave"]], [],
        )
        world.core.disable_account("carol")
    if gone == "all disabled":
        world.core.disable_account("alice")

    core, checks = world.reconcile(backup)
    if gone == "all disabled":  # bobby was removed since, so he does not get the room
        assert checks["private_rooms_to_check"] == [found(room, needs_leader=True, from_backup=True)]
        assert state(core, room)[1] == "trusted_pool_lost"
    else:
        assert checks["private_rooms_to_check"] == [found(room, "alice", from_backup=True)]
        assert state(core, room) == ("private", None, world.lead_id, {world.owner["alice"]})
    before = state(core, room)
    core, checks = world.reconcile(backup)  # a second run decides nothing again
    assert checks == NOTHING and state(core, room) == before


def test_a_later_hiding_decides_instead_of_an_earlier_entry(world):
    """carol alone was trusted when the room was hidden, and is disabled since; alice was trusted again."""
    world.core.create_account("carol", OLD)
    world.owner = {row["username"]: row["owner_id"] for row in world.core.list_accounts()}
    world.session["carol"] = world.sign_in(world.core, "carol", OLD)
    world.agent, world.agent_id = world.enroll("carol", "carol")
    room = world.public_room()
    world.core.join_room(world.agent, room)
    backup = world.backup()
    world.set_visibility(room, "private")  # trusts alice
    trust(world, room, add=["carol"])
    hand_over(world, room)
    world.core.update_trusted_pool_directly(world.session["carol"], room, 3, [], [world.owner["alice"]])
    world.core.enable_room_visible_to(world.session["carol"], room, 4)
    revision = world.core.room_trusted_pool(world.agent, room)["policy_revision"]
    world.core.update_trusted_pool_directly(world.session["carol"], room, revision, [world.owner["alice"]], [])
    world.core.disable_account("carol")
    world.core.retire_member(world.session["alice"], world.lead_id)
    _, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "alice", needs_leader=True, from_backup=True)]


@pytest.mark.parametrize("backup_at, ends, from_backup", [
    ("open", "hidden", False),
    ("open", "private", True),
    ("hidden", "hidden", True),
    ("hidden", "private", True),
])
def test_a_room_that_was_opened_again_never_passes_for_recorded_trust(world, backup_at, ends, from_backup):
    """Made private, hidden, opened, then hidden or made private once more, trusting bobby too.

    The last entry decides who is trusted only if the replay applied it. An entry that makes a
    room private does not in a room that the restore has hidden. With ``hidden`` twice
    the restore trusts whom both the backup and the second hiding trust, and a person looks.
    """
    alice, room = world.session["alice"], world.public_room()

    def step(change, *rest):
        change(alice, room, world.core.room_trusted_pool(world.lead, room)["policy_revision"], *rest)

    early = world.backup()
    world.set_visibility(room, "private")
    step(world.core.enable_room_visible_to)
    late = world.backup()
    step(world.core.disable_room_visible_to)
    if ends == "private":
        world.set_visibility(room, "public")
    trust(world, room, add=["bobby"])
    if ends == "private":
        world.set_visibility(room, "private")
    else:
        step(world.core.enable_room_visible_to)
    assert world.entries()[-1]["kind"] == {"private": "room_made_private", "hidden": "visible_to_enabled"}[ends]
    world.core.retire_member(alice, world.lead_id)

    _, checks = world.reconcile(early if backup_at == "open" else late)
    assert checks["private_rooms_to_check"] == [
        found(room, "alice", needs_leader=True, from_backup=from_backup)
    ]


def test_a_closed_public_child_comes_back_private_with_its_own_lease(world):
    """No entry says that it was closed. It opens private, and its content goes with its lease."""
    room = world.public_room()
    child = child_of(world, room, "public")
    post(world, world.lead, child)
    backup = world.backup()
    world.core.archive_room(world.lead, child)
    world.set_visibility(room, "private")
    core, checks = world.reconcile(backup)
    assert found(child, "alice", from_backup=True, parent=room) in checks["private_rooms_to_check"]
    refused(core.join_room, world.agent, child, code="forbidden")
    let_time_pass(world, core, room, world.lead)
    assert state(core, child)[1] == "lease_expired" and not kept(core, child)


@pytest.mark.parametrize("access", ["member", "binding"])
def test_a_private_room_that_loses_its_last_member_is_named(world, access):
    """M leads, a second agent of its owner joins after the backup, and M goes."""
    room = world.core.create_room(world.agent, "Closed", rules="R", protocol="P", visibility="private")["room_id"]
    post(world, world.agent, room)
    with closing(sqlite3.connect(world.db)) as connection, connection:
        # The deadline ran when the backup was made, and is over when it is restored.
        connection.execute("UPDATE rooms SET leadership_grace_deadline_us = 1 WHERE room_id = ?", (room,))
    backup = world.backup()
    second, second_id = world.enroll("bobby", "second")
    if access == "member":
        world.core.retire_member(world.session["bobby"], world.agent_id)
    else:
        world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)

    core, checks = world.reconcile(backup)
    assert checks["private_rooms_to_check"] == [found(room, "bobby", needs_leader=True, from_backup=True)]
    while core.sweep_private_rooms():
        pass
    # The second agent registered after the backup, so its owner registers it again.
    core.enroll(
        world.session["bobby"], harness_instance_id="h", session_key="second", member_token=second,
        name="second", description="second",
    )
    second_id = core.get_member(second)["member_id"]
    refused(core.join_room, second, room, code="forbidden")
    core.recover_room_leadership(world.session["bobby"], room, second_id)
    let_time_pass(world, core, room, second)
    assert state(core, room)[:3] == ("private", None, second_id) and kept(core, room)


def test_a_private_room_that_keeps_its_leader_is_not_named(world):
    room = world.core.create_room(world.lead, "Closed", rules="R", protocol="P", visibility="private")["room_id"]
    with closing(sqlite3.connect(world.db)) as connection, connection:
        connection.execute(
            "INSERT INTO room_members (room_id, member_id, joined_after, membership_id) VALUES (?, ?, 0, 'x')",
            (room, world.agent_id),
        )
    backup = world.backup()
    world.core.retire_member(world.session["bobby"], world.agent_id)
    assert world.reconcile(backup)[1]["private_rooms_to_check"] == []


def test_what_is_gone_is_neither_named_nor_noted(world):
    """A transcript of a purged room, and an account that the backup does not have."""
    room = world.core.create_room(world.lead, "Closed", rules="R", protocol="P", visibility="private")["room_id"]
    world.core.grant_transcript_read("bobby", room)
    backup = world.backup()
    world.core.revoke_transcript_read("bobby", room)
    world.core.archive_room(world.lead, room)
    world.core.create_account("carol", OLD)
    world.core.reset_account_password("carol", NEW)
    world.now += timedelta(hours=25)
    core, checks = world.reconcile(backup)
    assert checks == NOTHING
    with closing(sqlite3.connect(core._db_path)) as connection:
        assert connection.execute("SELECT * FROM access_decisions").fetchall() == []


def test_a_later_attempt_shows_that_a_failed_one_is_older(world, monkeypatch):
    """The ledger is written first, so a decision whose commit failed has an entry."""
    world.core.grant_console_read("bobby")
    note = Collaboration._note_access_decision

    def fail(self, connection, entry):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Collaboration, "_note_access_decision", fail)
    with pytest.raises(sqlite3.OperationalError):
        world.core.revoke_console_read("bobby")
    monkeypatch.setattr(Collaboration, "_note_access_decision", note)
    assert granted(world.core) == {"console_read"} and len(world.entries()) == 1

    # Nothing shows that the grant is wanted: the restore ends it and says so.
    core, checks = world.reconcile(world.backup())
    assert granted(core) == set()
    assert checks["accounts_to_check"] == [{"username": "bobby", "access": "console_read"}]

    # The second attempt succeeded, so a grant that a later backup holds is newer than both.
    world.core.revoke_console_read("bobby")
    world.core.grant_console_read("bobby")
    core, checks = world.reconcile(world.backup())
    assert granted(core) == {"console_read"} and checks == NOTHING


def test_an_account_disabled_after_all_has_nothing_to_reset(world):
    backup = world.backup()
    world.core.reset_account_password("bobby", NEW)
    world.core.owner_release_member_binding(
        world.sign_in(world.core, "bobby", NEW), world.agent_id, 1
    )
    world.core.disable_account("bobby")
    core, checks = world.reconcile(backup)
    assert checks == NOTHING and [row["username"] for row in core.list_accounts()] == ["alice"]


def test_without_the_option_nothing_is_recorded(tmp_path):
    world = World(tmp_path, recording=False)
    room = world.public_room()
    for grant, _ in GRANTS.values():
        grant(world.core, room)
    backup = world.backup()
    for _, revoke in GRANTS.values():
        revoke(world.core, room)
    world.set_visibility(room, "private")
    world.bind(world.core, world.session["bobby"], force=True)
    world.core.retire_member(world.session["bobby"], world.agent_id)
    world.core.change_password(world.session["bobby"], OLD, NEW)
    assert world.entries() == [] and not world.core.has_recorded_access_decisions()
    world.ledger.touch()
    core, checks = world.reconcile(backup)  # as in earlier releases, the restore undoes them all
    assert checks == NOTHING and granted(core) == set(GRANTS)
    assert world.sign_in(core, "bobby", OLD) and core.join_room(world.agent, room)


def test_every_decision_works_without_a_ledger(tmp_path):
    """The option alone does nothing in the core; the command line refuses it."""
    world = World(tmp_path)
    world.core = Collaboration(world.db, {}, clock=lambda: world.now, record_access_decisions=True)
    world.core.grant_console_read("bobby")
    world.core.revoke_console_read("bobby")
    world.set_visibility(world.public_room(), "private")
    world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    world.core.retire_member(world.session["bobby"], world.agent_id)
    world.core.change_password(world.session["bobby"], OLD, NEW)
    assert world.entries() == []


def test_a_decision_is_refused_if_the_ledger_cannot_be_written(world, monkeypatch):
    room = world.public_room()

    def full(fd, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(reconciliation_ledger, "_write_all", full)
    for decision in (
        lambda: world.core.change_password(world.session["bobby"], OLD, NEW),
        lambda: world.core.retire_member(world.session["bobby"], world.agent_id),
        lambda: world.bind(world.core, world.session["bobby"], force=True),
        lambda: world.set_visibility(room, "private"),
    ):
        with pytest.raises(OSError, match="No space left"):
            decision()
    assert world.sign_in(world.core, "bobby", OLD)
    assert world.core.get_member(world.agent)["member_id"] == world.agent_id
    world.core.join_room(world.agent, room)


def test_an_entry_holds_no_secret(world):
    room = world.public_room()
    secrets = {OLD, NEW, world.lead, world.agent, *world.session.values()}
    world.core.reset_account_password("alice", NEW)
    world.session["alice"] = world.sign_in(world.core, "alice", NEW)
    world.core.revoke_transcript_read("bobby", room)
    world.set_visibility(room, "private")
    secrets |= {world.session["alice"], world.bind(world.core, world.session["bobby"], force=True)}
    world.core.retire_member(world.session["bobby"], world.agent_id)
    fields = {"owner_id", "member_id", "room_id", "access", "binding_epoch", "policy_revision", "trusted"}
    assert len(world.entries()) == 5
    for entry in world.entries():
        assert set(entry["payload"]) <= fields
        values = json.dumps(list(entry["payload"].values()))
        assert not [secret for secret in secrets if secret in values]


def record_every_kind(world):
    """One decision of every kind, all made after the backup that is returned."""
    core, alice = world.core, world.session["alice"]
    opened, closing_room = world.public_room(), private_room(world, "Closing")
    hidden = core.create_room(
        world.lead, "Hidden", "R", "P", visibility="private", visible_to=["bobby"],
    )["room_id"]
    for room in (closing_room, hidden):
        core.confirm_board(world.lead, room, core.read_board(world.lead, room)["version"])
    core.join_room(world.agent, hidden)
    core.create_account("carol", OLD)
    invitation = core.invite_to_room(world.lead, closing_room, world.agent_id, "invite")["invitation_id"]
    core.grant_console_read("bobby")
    before = len(world.entries())
    backup = world.backup()

    core.create_room(world.lead, "Later", "R", "P", visibility="private", visible_to=["bobby"])
    core.enable_room_visible_to(alice, world.public_room("Listed"), 1)
    with closing(sqlite3.connect(world.db)) as connection:
        ((membership,),) = connection.execute(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            (hidden, world.agent_id),
        ).fetchall()
    core.remove_room_member(world.lead, hidden, world.agent_id, membership)
    core.revoke_room_visibility(alice, hidden, "bobby")
    core.revoke_room_invitation(world.lead, closing_room, invitation)
    core.archive_room(world.lead, closing_room)
    world.set_visibility(opened, "private")
    core.revoke_console_read("bobby")
    core.retire_member(world.session["bobby"], world.agent_id)
    core.disable_account("carol")
    recorded = {entry["kind"] for entry in world.entries()[before:]}
    assert recorded == reconciliation_ledger.VALID_DECISION_KINDS
    return backup


@pytest.mark.parametrize("fails", [False, True])
def test_a_replay_never_writes_to_the_ledger(world, monkeypatch, fails):
    """Also not in a core that keeps the ledger and records, and that records again afterwards."""
    backup = record_every_kind(world)
    before = world.ledger.read_bytes()
    core = world.open(backup)
    if fails:
        def fail(*_):
            raise RuntimeError("the replay fails at its end")

        monkeypatch.setattr("teamup_core.collaboration.rotate_generation", fail)
        with pytest.raises(RuntimeError):
            core.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
    else:
        core.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
    assert world.ledger.read_bytes() == before

    core.reset_account_password("alice", NEW)
    assert world.ledger.read_bytes().startswith(before)
    assert world.entries()[-1]["payload"] == {"owner_id": world.owner["alice"], "access": "password"}


def test_an_unknown_access_is_refused_and_an_unknown_field_is_not(world, tmp_path):
    ledger = ReconciliationLedger(world.ledger, world.core._deployment_id)
    with pytest.raises(ReconciliationLedgerError, match="ends an access that this release does not know"):
        ledger.append("account_access_ended", {"owner_id": "x", "access": "later"}, "2026-12-27T00:00:00Z")
    backup = world.backup()
    ledger.append(
        "account_access_ended",
        {"owner_id": world.owner["bobby"], "access": "password", "later": 1}, "2026-12-27T00:00:00Z",
    )
    core, _ = world.reconcile(backup)
    refused(core.login, "bobby", OLD)


def test_closing_and_purging_a_room_removes_its_record(world):
    room = world.public_room()
    world.core.revoke_transcript_read("bobby", room)
    world.set_visibility(room, "private")

    def noted():
        with closing(sqlite3.connect(world.db)) as connection:
            return connection.execute("SELECT count(*) FROM access_decisions").fetchone()[0]

    assert noted() == 2
    world.core.archive_room(world.lead, room)
    world.now += timedelta(hours=25)
    while world.core.sweep_private_rooms():
        pass
    assert noted() == 0
    assert world.reconcile(world.backup())[1] == NOTHING


# The offline commands


def accounts(db, *args):
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", "accounts", "--db", str(db), *map(str, args)],
        env=server_env(), capture_output=True, check=False, text=True, timeout=PROCESS_START_TIMEOUT,
    )
    return result.returncode, " ".join(result.stderr.split())


@pytest.mark.parametrize("access", GRANTS)
def test_an_offline_revoke_is_recorded(world, access):
    room = world.public_room()
    GRANTS[access][0](world.core, room)
    backup = world.backup()
    command = {
        "console_read": ("revoke-console", "bobby"), "account_admin": ("revoke-account-admin", "bobby"),
        "server_deploy": ("revoke-server-deploy", "bobby"), "maintenance_read": ("revoke-maintenance", "bobby"),
        "logs_read": ("revoke-logs", "bobby"), "transcript_read": ("revoke-transcript", "bobby", room),
    }[access]
    world.ledger.touch()
    options = ("--ledger", world.ledger, "--record-access-decisions")
    assert accounts(world.db, *options, *command) == (0, "")
    core, checks = world.reconcile(backup)
    assert granted(core) == set() and [item["access"] for item in checks["accounts_to_check"]] == [access]

    # The database now shows that these decisions are recorded.
    GRANTS[access][0](world.core, room)
    code, message = accounts(world.db, *command)
    assert code == 2 and "records access decisions" in message and "Nothing was changed" in message
    assert granted(world.core) == {access}


def run_accounts(monkeypatch, world, *args, password=NEW):
    monkeypatch.setattr(account_cli, "_read_password", lambda username: password)
    monkeypatch.setattr(
        sys, "argv", ["teamup-server", "accounts", "--db", str(world.db), *map(str, args)]
    )
    server_main.main()


def test_an_offline_reset_is_recorded_and_repairs_a_restored_account(world, monkeypatch):
    options = ("--ledger", world.ledger, "--record-access-decisions")
    backup = world.backup()
    world.core.create_account("carol", OLD)
    world.ledger.touch()
    run_accounts(monkeypatch, world, *options, "reset-password", "alice")
    core, checks = world.reconcile(backup)
    assert checks["accounts_to_check"] == [{"username": "alice", "access": "password"}]
    refused(core.login, "alice", OLD)

    world.db = backup
    run_accounts(monkeypatch, world, *options, "reset-password", "alice", password=NEWER)
    assert world.sign_in(core, "alice", NEWER)
    assert world.reconcile(backup)[1] == NOTHING and world.sign_in(core, "alice", NEWER)


def test_the_two_options_go_together(world, monkeypatch, capsys):
    world.ledger.touch()
    for args, message in (
        (("--ledger", world.ledger, "reset-password", "bobby"), "unless --record-access-decisions"),
        (("--record-access-decisions", "revoke-console", "bobby"), "needs --ledger"),
        (("--ledger", world.ledger, "--record-access-decisions", "grant-console", "bobby"), "does not apply"),
        (("--ledger", world.ledger, "grant-console", "bobby"), "--ledger does not apply"),
        (("--record-access-decisions", "--ledger", world.ledger, "disable", "bobby"), "does not apply"),
    ):
        with pytest.raises(SystemExit) as stop:
            run_accounts(monkeypatch, world, *args)
        assert stop.value.code == 2 and message in " ".join(capsys.readouterr().err.split())
    assert world.entries() == [] and world.sign_in(world.core, "bobby", OLD)

    run_accounts(monkeypatch, world, "reset-password", "bobby")
    assert "a restore from an older backup undoes it" in capsys.readouterr().err
    assert world.entries() == [] and world.sign_in(world.core, "bobby", NEW)


def test_the_server_passes_the_option_on(world, monkeypatch, capsys):
    app = server_main.create_app(
        world.db, clock=lambda: world.now, reconciliation_ledger_path=world.ledger,
        record_access_decisions=True,
    )
    with TestClient(app) as client:
        answer = client.post(
            "/v1/auth/password", headers={"Authorization": f"Bearer {world.session['bobby']}"},
            json={"current_password": OLD, "new_password": NEW},
        )
    assert answer.status_code in (200, 204), answer.text
    assert [entry["kind"] for entry in world.entries()] == ["account_access_ended"]

    given = {}

    def compose(*args, **kwargs):
        given.update(kwargs)
        raise ValueError("far enough")

    monkeypatch.setattr(server_main, "_compose", compose)
    for options, recorded in (((), False), (("--record-access-decisions",), True)):
        monkeypatch.setattr(sys, "argv", [
            "teamup-server", "--db", str(world.db), "--reconciliation-ledger", str(world.ledger), *options,
        ])
        with pytest.raises(SystemExit):
            server_main.main()
        assert "far enough" in capsys.readouterr().err and given["record_access_decisions"] is recorded


def test_the_server_refuses_the_option_without_a_ledger(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", [
        "teamup-server", "--db", str(tmp_path / "teamup.db"), "--record-access-decisions",
    ])
    with pytest.raises(SystemExit) as stop:
        server_main.main()
    assert stop.value.code == 2
    assert "--record-access-decisions needs --reconciliation-ledger" in capsys.readouterr().err
    assert not (tmp_path / "teamup.db").exists()
