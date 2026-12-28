"""Turning an existing room into a hidden room.

Contract: docs/modules/room-visibility.md#converting-an-existing-room. Everything goes
through the public HTTP API; the stored rows are read to see what a request left behind.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.reconciliation_ledger import ReconciliationLedger

from tests.server.src.teamup_server.test_room_visibility_migration import (
    _PASSWORD,
    _old_database,
)
from tests.server.src.teamup_server.visibility_sweep import (
    lists,
    own_room,
    sweep,
    sweep_commands,
    sweep_through_own_room,
)
from tests.server.src.teamup_server.visibility_world import (
    Account,
    Member,
    World,
    table_digests,
    unlisted_trusted_accounts,
)

CONFLICT = (409, "conflict", None)
LEGACY_KEY = token_urlsafe(32)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


@dataclass
class Family:
    """alice leads a root and its private child; who else is where is said per field."""

    world: World
    lead: Member  # alice: leads both
    bob: Member  # bobby: in the root, and has a pending invitation to the child
    carol: Member  # carol: in the child only
    dave: Account  # trusted in the child, and no member anywhere
    erin: Member  # erin: left the root again; one invitation to each room is pending
    erin_two: Member  # erin: was never told anything
    root: str
    child: str
    ids: dict[str, str]
    shares: dict[str, str]

    @property
    def human(self) -> Account:
        return self.lead.account


def _error(response) -> tuple[int, str, str | None]:
    error = response.json()["error"]
    return response.status_code, error["code"], error.get("reason")


def _revision(world: World, room_id: str) -> int:
    return world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)[0][0]


def _convert(world: World, who: Member | Account, room_id: str, revision: int | None = None):
    return world.post(
        who, f"/v1/account/rooms/{room_id}/visible-to/enable",
        {"policy_revision": _revision(world, room_id) if revision is None else revision},
    )


def _create(world: World, lead: Member, name: str = "Launch plan", visibility: str = "public") -> str:
    room_id = world.ok(lead, "POST", "/v1/rooms", {"name": name, "visibility": visibility})["room_id"]
    world.ack(lead, room_id)
    return room_id


def _child(world: World, creator: Member, parent_id: str, visibility: str = "private") -> str:
    room_id = world.ok(
        creator, "POST", f"/v1/rooms/{parent_id}/children",
        {"name": "Launch plan side", "client_request_id": str(uuid4()), "visibility": visibility},
    )["room_id"]
    world.ack(creator, room_id)
    return room_id


def _invite(world: World, inviter: Member, room_id: str, invitee: Member) -> str:
    return world.ok(
        inviter, "POST", f"/v1/rooms/{room_id}/invitations",
        {"member_id": invitee.member_id, "client_request_id": str(uuid4())},
    )["invitation_id"]


def _enter(world: World, lead: Member, room_id: str, member: Member) -> None:
    """Join, by invitation when the room is private."""
    if world.rows("SELECT visibility FROM rooms WHERE room_id = ?", room_id) == [("private",)]:
        _invite(world, lead, room_id, member)
    world.join(member, room_id)


def _trust(world: World, lead: Member, room_id: str, account: Account) -> None:
    world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/trusted-pool",
        {"policy_revision": _revision(world, room_id), "add_owner_ids": [account.owner_id]},
    )


def _share(world: World, lead: Member, room_id: str) -> str:
    return world.ok(
        lead, "POST", f"/v1/rooms/{room_id}/share-tokens", {"client_request_id": str(uuid4())}
    )["share_token"]


def _family(world: World, visibility: str) -> Family:
    lead = world.member(world.account("alice"), "Lead")
    bob, carol = world.member(world.account("bobby"), "Bob"), world.member(world.account("carol"), "Carol")
    dave = world.account("dave")
    erin = world.member(world.account("erin"), "Erin")
    erin_two = world.member(world.account("erin"), "Erin Two")
    root = _create(world, lead, visibility=visibility)
    child = _child(world, lead, root)
    _enter(world, lead, root, bob)
    _enter(world, lead, child, carol)
    _enter(world, lead, root, erin)
    message = world.ok(
        lead, "POST", f"/v1/rooms/{root}/messages",
        {"client_message_id": str(uuid4()), "text": "the launch date is secret",
         "mention_member_id": erin.member_id},
    )
    tasks = [
        world.ok(
            lead, "POST", f"/v1/rooms/{root}/tasks",
            {"client_task_id": str(uuid4()), "title": "Launch", **extra},
        )["task_id"]
        for extra in ({"addressed_member_ids": [erin.member_id]}, {})
    ]
    world.ok(erin, "POST", f"/v1/rooms/{root}/leave")
    _trust(world, lead, child, dave)
    proposal = world.ok(
        lead, "POST", f"/v1/rooms/{root}/trusted-pool/proposals",
        {"policy_revision": _revision(world, root), "add_owner_ids": [bob.account.owner_id]},
    )["proposal_id"]
    _invite(world, lead, child, bob)
    _invite(world, lead, child, erin)
    ids = {
        "task_id": tasks[0], "room_task_id": tasks[1], "member_id": bob.member_id,
        "invitation_id": _invite(world, lead, root, erin), "proposal_id": proposal,
        "message_id": str(message["message_id"]),
    }
    # A public room issues no share tokens, but its private child does.
    shares = {room: _share(world, lead, room) for room in ([root] if visibility == "private" else []) + [child]}
    return Family(world, lead, bob, carol, dave, erin, erin_two, root, child, ids, shares)


def _pending(world: World, room_id: str) -> set[str]:
    return {row[0] for row in world.rows(
        "SELECT invitee_member_id FROM room_invitations WHERE room_id = ? AND status = 'pending'", room_id
    )}


def _assert_invariants(world: World) -> None:
    """The four of room-visibility.md#invariants, over everything stored."""
    hidden = "r.visible_to_enabled = 1 AND r.archived_at IS NULL"
    assert world.rows(
        f"""
        SELECT r.room_id, m.member_id FROM rooms AS r JOIN room_members AS rm USING (room_id)
        JOIN members AS m USING (member_id) LEFT JOIN child_rooms AS c ON c.room_id = r.room_id
        WHERE {hidden} AND NOT EXISTS (
            SELECT 1 FROM room_visible_to AS v
            WHERE v.room_id = COALESCE(c.parent_room_id, r.room_id) AND v.owner_id = m.owner_id)
        """
    ) == []
    assert unlisted_trusted_accounts(world) == []
    assert world.rows(f"SELECT r.room_id FROM rooms AS r WHERE {hidden} AND r.visibility != 'private'") == []
    assert world.rows(
        """
        SELECT r.room_id FROM rooms AS r JOIN child_rooms AS c USING (room_id)
        JOIN rooms AS parent ON parent.room_id = c.parent_room_id
        WHERE r.archived_at IS NULL AND r.visible_to_enabled != parent.visible_to_enabled
        """
    ) == []


# --- What a conversion does -----------------------------------------------------------


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_a_conversion_hides_the_room_and_its_children_in_one_step(world: World, visibility: str) -> None:
    family = _family(world, visibility)
    root, child = family.root, family.child
    revision = _revision(world, root)
    assert root in world.directory_ids(family.erin)

    answer = world.ok(
        family.human, "POST", f"/v1/account/rooms/{root}/visible-to/enable", {"policy_revision": revision}
    )

    everyone = ["alice", "bobby", "carol", "dave"]
    assert answer == {
        "room_id": root, "visible_to_enabled": True, "policy_revision": revision + 1,
        "visible_to": everyone,
        "accounts": [
            {"owner_id": world.account(name).owner_id, "username": name, "source": "conversion",
             "granted_at": "2026-12-12T12:00:00Z", "fenced": False}
            for name in everyone
        ],
    }
    assert _revision(world, root) == revision + 1
    # The rows belong to the root, and name the human that hid the room.
    assert world.rows(
        "SELECT DISTINCT room_id, granted_by_owner_id, granted_by_member_id FROM room_visible_to"
    ) == [(root, family.human.owner_id, None)]
    for room_id in (root, child):
        detail = world.ok(family.lead, "GET", f"/v1/rooms/{room_id}")
        assert (detail["visibility"], detail["visible_to_enabled"], detail["visible_to"]) == (
            "private", True, everyone
        )
        # No pending share is left, and the only invitation is for a listed account.
        assert world.rows(
            "SELECT COUNT(*) FROM room_shares WHERE room_id = ? AND revoked = 0", room_id
        ) == [(0,)]
        assert _pending(world, room_id) == ({family.bob.member_id} if room_id == child else set())
    for room_id, token in family.shares.items():
        redeemed = world.post(
            family.erin, f"/v1/rooms/{room_id}/share-tokens/redeem", {"share_token": token}
        )
        assert _error(redeemed) == (403, "forbidden", None)
    _assert_invariants(world)

    # Nobody inside lost anything, and the listed accounts come and go as in any hidden room.
    assert world.ok(family.bob, "GET", f"/v1/rooms/{root}/messages")["messages"]
    assert world.ok(family.carol, "GET", f"/v1/rooms/{child}")["member_count"] == 2
    world.join(family.carol, root)
    world.join(family.bob, child)
    world.join(world.member(family.dave, "Dave"), root)
    assert world.ok(family.lead, "GET", f"/v1/rooms/{root}/visible-to")["can_grant"] is True


def test_a_conversion_is_logged_and_told_to_the_members_once(world: World) -> None:
    family = _family(world, "public")
    listed = sorted(world.account(name).owner_id for name in ("alice", "bobby", "carol", "dave"))
    heard: dict[str, list[int]] = {name: [] for name in ("bob", "erin")}
    core = Collaboration(
        world.db_path, {}, clock=world.clock, allow_room_hiding=True,
        reconciliation_ledger_path=world.root / "reconciliation.jsonl",
    )
    with core.inbox_changes(family.bob.token)(lambda: heard["bob"].append(1)), \
            core.inbox_changes(family.erin.token)(lambda: heard["erin"].append(1)):
        core.enable_room_visible_to(family.human.session, family.root, _revision(world, family.root))
    core.close()

    # erin's invitations ended without a hint, and she can no longer list them.
    assert heard["bob"] and heard["erin"] == []
    assert world.ok(family.erin, "GET", "/v1/invitations")["invitations"] == []
    assert [
        (row[0], row[1], row[2]) for row in world.rows(
            "SELECT kind, actor_member_id, detail FROM room_log "
            "WHERE kind IN ('visible_to_enabled', 'visibility_changed') ORDER BY log_id"
        )
    ] == [
        ("visibility_changed", family.lead.member_id,
         ('{"visibility":"private","history_policy":"since_joining","policy_revision":'
          f'{_revision(world, family.root)},"revoked_invitations":0}}')),
        ("visible_to_enabled", family.lead.member_id, '{"accounts":[' + ",".join(f'"{o}"' for o in listed) + "]}"),
    ]
    # One line in the room, and one in the child for a member who is only there.
    for member, room_id in ((family.bob, family.root), (family.carol, family.child)):
        lines = [
            message for message in world.ok(member, "GET", f"/v1/rooms/{room_id}/messages")["messages"]
            if message["text"].startswith("TeamUp: this room is now hidden")
        ]
        assert len(lines) == 1 and "account alice" in lines[0]["text"]
        assert lines[0]["system"] == {"kind": "visible_to_changed", "change": "enabled"}


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_an_unlisted_account_cannot_tell_a_converted_room_from_a_missing_one(
    world: World, visibility: str
) -> None:
    family = _family(world, visibility)
    mine = own_room(world, family.erin)
    assert _convert(world, family.human, family.root).status_code == 200
    world.ok(
        family.lead, "POST", f"/v1/rooms/{family.root}/messages",
        {"client_message_id": str(uuid4()), "text": "after the conversion"},
    )

    events = {row[0] for row in world.rows(
        "SELECT e.event_id FROM inbox_events AS e JOIN messages AS m USING (message_id) "
        "JOIN rooms AS r ON r.room_id = m.room_id WHERE r.visible_to_enabled = 1"
    )}
    for caller in (family.erin, family.erin_two):
        for room_id in (family.root, family.child):
            assert sweep(world, caller, room_id, family.ids) > 50
            assert sweep_commands(world, caller, room_id, family.ids) > 10
        for path, (status, content) in lists(world, caller).items():
            assert status == 200 or path.endswith("/archive"), (path, content)
            for value in (family.root, family.child, "Launch plan", "after the conversion"):
                assert value.encode() not in content, (path, value)
    sweep_through_own_room(world, family.erin, mine, family.ids, events)


def test_the_converted_room_is_managed_like_any_hidden_room(world: World) -> None:
    family = _family(world, "public")
    assert _convert(world, family.human, family.root).status_code == 200
    url = f"/v1/account/rooms/{family.root}"

    assert world.ok(family.lead, "POST", f"/v1/rooms/{family.root}/visible-to", {"username": "erin"})[
        "visible_to"] == ["alice", "bobby", "carol", "dave", "erin"]
    world.join(family.erin, family.root)
    world.ok(family.erin, "POST", f"/v1/rooms/{family.root}/leave")
    world.ok(family.human, "POST", f"{url}/visible-to/revoke", {"username": "erin"})
    sweep(world, family.erin, family.root, family.ids)
    for username, reason in (("alice", "creator"), ("bobby", "has_members"), ("carol", "has_members"),
                             ("dave", "trusted")):
        refused = world.post(family.human, f"{url}/visible-to/revoke", {"username": username})
        assert _error(refused) == (409, "conflict", reason)
    # Hiding is never turned off.
    opened = world.post(
        family.human, f"{url}/visibility",
        {"policy_revision": _revision(world, family.root), "visibility": "public"},
    )
    assert _error(opened) == CONFLICT
    child = world.ok(
        family.bob, "POST", f"/v1/rooms/{family.root}/children",
        {"name": "Second side", "client_request_id": str(uuid4())},
    )
    assert child["visible_to_enabled"] is True
    _assert_invariants(world)


def test_the_human_of_a_trusted_deputy_converts_too(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    room_id = _create(world, lead)
    world.join(bob, room_id)
    _trust(world, lead, room_id, bob.account)
    assert _error(_convert(world, bob.account, room_id)) == (403, "forbidden", None)  # trusted, no role
    ((epoch, membership),) = world.rows(
        "SELECT l.leadership_epoch, rm.membership_id FROM room_leadership AS l JOIN room_members AS rm "
        "USING (room_id) WHERE l.room_id = ? AND rm.member_id = ?", room_id, bob.member_id,
    )
    world.ok(lead, "POST", f"/v1/rooms/{room_id}/leadership/deputy",
             {"leadership_epoch": epoch, "member_id": bob.member_id, "membership_id": membership})

    assert _convert(world, bob.account, room_id).json()["visible_to"] == ["alice", "bobby"]


# --- Earlier removals, and what one conversion writes ----------------------------------


def _fences(world: World) -> set[tuple[str, str]]:
    return {(room_id, username) for room_id, username in world.rows(
        "SELECT f.room_id, a.username FROM room_visible_to_fences AS f JOIN accounts AS a USING (owner_id)"
    )}


def _fenced_in_answer(answer: dict) -> set[str]:
    return {account["username"] for account in answer["accounts"] if account["fenced"]}


def test_a_removal_from_the_room_holds_after_the_conversion(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    bob, bob_two = world.member(world.account("bobby"), "Bob"), world.member(world.account("bobby"), "Bob Two")
    carol, dave = world.member(world.account("carol"), "Carol"), world.member(world.account("dave"), "Dave")
    erin = world.member(world.account("erin"), "Erin")
    root = _create(world, lead, visibility="private")
    child = _child(world, lead, root)
    for member in (bob, bob_two, carol, dave, erin):
        _enter(world, lead, root, member)
    for member in (bob, carol, dave):
        world.remove(lead, root, member)
    world.ok(erin, "POST", f"/v1/rooms/{root}/leave")
    _enter(world, lead, child, erin)
    # carol is trusted, which a fence does not bind. dave will not be listed at all.
    _trust(world, lead, root, carol.account)
    for room_id in (root, child):
        _invite(world, lead, room_id, bob)

    answer = _convert(world, lead.account, root).json()

    assert answer["visible_to"] == ["alice", "bobby", "carol", "erin"]
    assert _fenced_in_answer(answer) == {"bobby", "carol"}
    assert _fences(world) == {(root, "bobby"), (root, "carol"), (root, "dave")}
    # As when a fence is set in a hidden room: the account's invitations end, those inside stay.
    assert _pending(world, root) == _pending(world, child) == set()
    assert world.ok(bob_two, "GET", f"/v1/rooms/{root}")["visible_to_enabled"] is True
    for room_id in (root, child):
        assert _error(world.post(bob, f"/v1/rooms/{room_id}/join")) == (403, "forbidden", None)
    world.join(carol, root)
    world.join(erin, root)  # she left by herself
    # An agent's grant lists dave and leaves him held out. A trusted human's grant lifts a fence.
    world.ok(lead, "POST", f"/v1/rooms/{root}/visible-to", {"username": "dave"})
    assert _error(world.post(dave, f"/v1/rooms/{root}/join")) == (403, "forbidden", None)
    for member in (bob, dave):
        world.ok(lead.account, "POST", f"/v1/account/rooms/{root}/visible-to",
                 {"username": member.account.username})
        world.join(member, root)
    _assert_invariants(world)


def test_a_removal_from_a_child_holds_for_that_child(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    root = _create(world, lead)
    child, other = _child(world, lead, root), _child(world, lead, root)
    world.join(bob, root)
    _enter(world, lead, child, bob)
    world.remove(lead, child, bob)
    for room_id in (child, other):
        _invite(world, lead, room_id, bob)

    assert _convert(world, lead.account, root).status_code == 200

    assert _fences(world) == {(child, "bobby")}
    assert (_pending(world, child), _pending(world, other)) == (set(), {bob.member_id})
    assert _error(world.post(bob, f"/v1/rooms/{child}/join")) == (403, "forbidden", None)
    world.join(bob, other)
    listing = world.ok(lead, "GET", f"/v1/rooms/{child}/visible-to")
    assert _fenced_in_answer(listing) == {"bobby"}


def test_ending_many_invitations_takes_one_ledger_entry(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each append reads the whole ledger while the database is locked for writing."""
    lead = world.member(world.account("alice"), "Lead")
    root = _create(world, lead, visibility="private")
    child = _child(world, lead, root)
    for name in ("bobby", "carol", "dave", "erin"):
        for number in range(3):
            invitee = world.member(world.account(name), f"{name} {number}")
            for room_id in (root, child):
                _invite(world, lead, room_id, invitee)
    appended = []
    append = ReconciliationLedger.append
    monkeypatch.setattr(
        ReconciliationLedger, "append",
        lambda self, kind, *rest, **options: (
            appended.append(kind), append(self, kind, *rest, **options)
        )[1],
    )

    assert _convert(world, lead.account, root).json()["visible_to"] == ["alice"]

    assert _pending(world, root) == _pending(world, child) == set()
    assert world.rows("SELECT status, COUNT(*) FROM room_invitations GROUP BY status") == [("revoked", 24)]
    assert appended == ["visible_to_enabled"]


# --- Refusals -------------------------------------------------------------------------


def _refused(world: World, who, room_id: str, revision: int | None = None) -> tuple[int, str, str | None]:
    """The refusal, after checking that it wrote nothing at all."""
    ledger = world.root / "reconciliation.jsonl"
    before = table_digests(world.db_path), ledger.read_bytes() if ledger.exists() else b""
    answer = _error(_convert(world, who, room_id, revision))
    assert (table_digests(world.db_path), ledger.read_bytes() if ledger.exists() else b"") == before
    return answer


def test_only_the_trusted_human_behind_the_leader_or_deputy_converts(world: World) -> None:
    family = _family(world, "public")
    root = family.root

    assert _refused(world, family.lead, root) == (401, "unauthorized", None)  # an agent's token
    console = world.core.login("alice", "a sufficiently long test password", purpose="console")
    assert _refused(world, console["access_token"], root) == (401, "unauthorized", None)
    assert _refused(world, family.bob.account, root) == (403, "forbidden", None)  # inside, not trusted
    assert _refused(world, family.erin.account, root) == (403, "forbidden", None)
    _trust(world, family.lead, root, family.dave)
    assert _refused(world, family.dave, root) == (403, "forbidden", None)  # trusted, no leader or deputy
    assert _refused(world, family.human, str(uuid4()), 1) == (404, "not_found", None)


def test_a_stale_revision_and_a_second_conversion_are_conflicts(world: World) -> None:
    family = _family(world, "private")
    revision = _revision(world, family.root)
    for wrong in (revision + 1, revision + 40):
        assert _refused(world, family.human, family.root, wrong) == CONFLICT
    for malformed in (0, "1", 1.0, True, None):
        body = {} if malformed is None else {"policy_revision": malformed}
        path = f"/v1/account/rooms/{family.root}/visible-to/enable"
        assert _error(world.post(family.human, path, body)) == (422, "invalid_request", None)
    assert _convert(world, family.human, family.root, revision).status_code == 200

    # The answer was lost and the request is repeated, and also with the current revision.
    assert _refused(world, family.human, family.root, revision) == CONFLICT
    assert _refused(world, family.human, family.root) == CONFLICT
    assert _refused(world, family.human, family.child) == CONFLICT
    # The state of a hidden room is told to the accounts on its list only.
    assert _refused(world, family.bob.account, family.root) == (403, "forbidden", None)
    assert _refused(world, family.erin.account, family.root) == (404, "not_found", None)


def test_a_child_is_converted_through_its_parent(world: World) -> None:
    family = _family(world, "public")
    assert _refused(world, family.human, family.child) == CONFLICT


def test_a_live_public_child_stops_a_conversion_and_a_closed_one_does_not(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    root = _create(world, lead)
    child = _child(world, lead, root, "public")
    assert _refused(world, lead.account, root) == CONFLICT
    world.ok(lead, "POST", f"/v1/rooms/{child}/archive")
    assert _convert(world, lead.account, root).status_code == 200


def test_a_public_child_stored_under_a_private_room_stops_a_conversion_too(world: World) -> None:
    """No route makes one. Hiding it would leave a hidden room that is public."""
    lead = world.member(world.account("alice"), "Lead")
    root = _create(world, lead, visibility="private")
    child = _child(world, lead, root)
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute("UPDATE rooms SET visibility = 'public' WHERE room_id = ?", (child,))
    assert _refused(world, lead.account, root) == CONFLICT


@pytest.mark.parametrize("inside", ["root", "child"])
def test_a_member_without_an_account_stops_a_conversion(tmp_path: Path, inside: str) -> None:
    world = World(tmp_path, legacy_keys={"legacy-owner": LEGACY_KEY})
    lead = world.member(world.account("alice"), "Lead")
    old = world.member(Account("", "", LEGACY_KEY), "Old Agent")
    root = _create(world, lead)
    child = _child(world, lead, root)
    room_id = {"root": root, "child": child}[inside]
    _enter(world, lead, room_id, old)

    assert _refused(world, lead.account, root) == CONFLICT
    world.ok(old, "POST", f"/v1/rooms/{room_id}/leave")
    # An invitation is no membership: it is revoked with the conversion.
    _invite(world, lead, child, old)
    assert _convert(world, lead.account, root).json()["visible_to"] == ["alice"]
    assert _pending(world, child) == set()
    assert world.post(old, f"/v1/rooms/{root}/join").status_code == 404


def test_a_closed_room_is_not_converted(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    archived = _create(world, lead, "Archived")
    world.ok(lead, "POST", f"/v1/rooms/{archived}/archive")
    assert _refused(world, lead.account, archived) == (409, "room_archived", None)

    # At the grace deadline itself the room counts as closed, before any sweep has run.
    private = _create(world, lead, "Private", "private")
    root = _create(world, lead, "Root")
    child = _child(world, lead, root)
    world.core.record_leadership_heartbeat(lead.token)
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()
    world.clock.advance(hours=24)
    assert _refused(world, lead.account, private) == (409, "room_archived", None)
    assert _refused(world, lead.account, child) == (409, "room_archived", None)
    # And a purged one is gone.
    world.core.sweep_private_rooms()
    world.clock.advance(hours=25)
    world.core.sweep_private_rooms()
    assert world.rows("SELECT purged_at IS NOT NULL FROM rooms WHERE room_id = ?", private) == [(1,)]
    assert _refused(world, lead.account, private) == (409, "room_archived", None)


def test_a_server_without_the_ledger_answers_as_for_a_hidden_create(tmp_path: Path) -> None:
    world = World(tmp_path, ledger=False)
    lead = world.member(world.account("alice"), "Lead")
    outsider = world.member(world.account("erin"), "Erin")
    room_id = _create(world, lead)
    unsupported = (422, "invalid_request", None)
    # The same for every room and every human, so it says nothing about a room.
    for who, target in ((lead, room_id), (outsider, room_id), (outsider, str(uuid4()))):
        assert _refused(world, who.account, target, 1) == unsupported
    assert _refused(world, lead, room_id) == (401, "unauthorized", None)
    # A room that was hidden while the Server had its ledger gets that answer too.
    world.ledger = True
    world.start()
    assert _convert(world, lead.account, room_id).status_code == 200
    world.ledger = False
    world.start()
    for who in (lead, outsider):
        assert _refused(world, who.account, room_id, 1) == unsupported


def test_the_operator_turns_hiding_on(tmp_path: Path) -> None:
    """The release before cannot read the entry, so the ledger alone is not enough."""
    world = World(tmp_path)
    lead = world.member(world.account("alice"), "Lead")
    room_id = _create(world, lead)
    capabilities = [(lead, "/v1/sync/capabilities"), (lead.account, "/v1/auth/capabilities")]
    assert all(world.ok(who, "GET", path)["room_hiding"] is True for who, path in capabilities)
    before = (tmp_path / "reconciliation.jsonl").exists()

    world.hiding = False
    world.start()
    for who, path in capabilities:
        answer = world.ok(who, "GET", path)
        assert answer["room_visibility"] is True and "room_hiding" not in answer
    assert _refused(world, lead.account, room_id) == (422, "invalid_request", None)
    assert world.rows("SELECT visible_to_enabled FROM rooms WHERE room_id = ?", room_id) == [(0,)]
    assert (tmp_path / "reconciliation.jsonl").exists() == before


def test_a_public_room_needs_the_private_room_setting_and_a_private_one_does_not(tmp_path: Path) -> None:
    world = World(tmp_path)
    lead = world.member(world.account("alice"), "Lead")
    public, private = _create(world, lead), _create(world, lead, "Private", "private")
    world.allow_private = False
    world.start()
    assert _refused(world, lead.account, public) == CONFLICT
    assert _convert(world, lead.account, private).status_code == 200


# --- Before, after and around it ------------------------------------------------------


def test_a_conversion_survives_a_restart_and_leaves_other_rooms_alone(world: World) -> None:
    family = _family(world, "public")
    other = _create(world, family.lead, "Town square")
    untouched = world.rows("SELECT * FROM rooms WHERE room_id = ?", other)
    detail = world.ok(family.lead, "GET", f"/v1/rooms/{other}")
    answer = _convert(world, family.human, family.root).json()
    world.start()

    listing = world.ok(family.lead, "GET", f"/v1/rooms/{family.root}/visible-to")
    assert listing["accounts"] == answer["accounts"]
    assert family.root not in world.directory_ids(family.erin)
    assert world.rows("SELECT * FROM rooms WHERE room_id = ?", other) == untouched
    assert world.ok(family.lead, "GET", f"/v1/rooms/{other}") == detail
    assert other in world.directory_ids(family.erin)


def test_a_converted_public_room_starts_the_private_lifecycle(world: World) -> None:
    """Its leader is already away: the grace period starts with the conversion."""
    lead = world.member(world.account("alice"), "Lead")
    erin = world.member(world.account("erin"), "Erin")
    room_id = _create(world, lead)
    world.core.record_leadership_heartbeat(lead.token)
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()
    grace = "SELECT leadership_grace_deadline_us IS NOT NULL FROM rooms WHERE room_id = ?"
    assert world.rows(grace, room_id) == [(0,)]
    assert _convert(world, lead.account, room_id).status_code == 200
    assert world.rows(grace, room_id) == [(1,)]

    world.clock.advance(hours=24)
    world.core.sweep_private_rooms()
    assert world.rows(
        "SELECT archive_reason, frozen_visible_to FROM rooms WHERE room_id = ?", room_id
    ) == [("trusted_leadership_lost", f'["{lead.account.owner_id}"]')]
    revived = world.ok(
        lead.account, "POST", f"/v1/account/rooms/{room_id}/revive", {"member_id": lead.member_id}
    )["successor_room_id"]
    world.ack(lead, revived)
    assert world.ok(lead, "GET", f"/v1/rooms/{revived}/visible-to")["visible_to"] == ["alice"]
    for hidden in (room_id, revived):
        assert world.post(erin, f"/v1/rooms/{hidden}/join").status_code == 404
    world.clock.advance(hours=25)
    world.core.sweep_private_rooms()
    for table in ("room_visible_to", "room_visible_to_decisions"):
        assert world.rows(f"SELECT COUNT(*) FROM {table} WHERE room_id = ?", room_id) == [(0,)]


def test_a_child_that_closed_before_keeps_its_readers_and_does_not_name_the_hidden_parent(
    world: World,
) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    erin = world.member(world.account("erin"), "Erin")
    root = _create(world, lead)
    child = _child(world, lead, root, "public")
    world.join(bob, root)
    for member in (bob, erin):
        world.join(member, child)
    world.ok(lead, "POST", f"/v1/rooms/{child}/archive")

    def reads(member: Member) -> list[dict]:
        entry = next(
            r for r in world.ok(member, "GET", "/v1/rooms/archive")["rooms"] if r["room_id"] == child
        )
        return [entry, world.ok(member, "GET", f"/v1/rooms/{child}")]

    before = {member.name: reads(member) for member in (bob, erin)}
    assert all(answer["parent_room_id"] == root for answer in (*before["Bob"], *before["Erin"]))
    assert _convert(world, lead.account, root).json()["visible_to"] == ["alice", "bobby"]

    relation = {"parent_room_id", "created_at", "expires_at"}
    assert reads(bob) == before["Bob"]
    assert reads(erin) == [
        {key: value for key, value in answer.items() if key not in relation} for answer in before["Erin"]
    ]
    assert world.rows("SELECT visible_to_enabled FROM rooms WHERE room_id = ?", child) == [(0,)]


def _lose_child(world: World, stays: Member, leaves: Member) -> None:
    """``leaves`` goes offline for good, so the child it leads closes; ``stays`` keeps the root open."""
    for member in (stays, leaves):
        world.core.record_leadership_heartbeat(member.token)
    for _ in range(50):
        world.clock.advance(minutes=30)
        world.core.record_leadership_heartbeat(stays.token)
        world.core.sweep_private_rooms()


def test_a_child_that_closed_before_is_hidden_when_it_is_revived_under_the_parent(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    erin = world.member(world.account("erin"), "Erin")
    root = _create(world, lead)
    world.join(bob, root)
    child = _child(world, bob, root)
    _enter(world, bob, child, erin)
    _trust(world, bob, child, erin.account)
    _lose_child(world, lead, bob)
    assert world.rows("SELECT archive_reason FROM rooms WHERE room_id = ?", child) == [
        ("trusted_leadership_lost",)
    ]
    assert _convert(world, lead.account, root).json()["visible_to"] == ["alice", "bobby"]

    revived = world.ok(
        bob.account, "POST", f"/v1/account/rooms/{child}/revive", {"member_id": bob.member_id}
    )

    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] == root and revived["invited_member_ids"] == []
    world.ack(bob, successor)
    assert world.ok(bob, "GET", f"/v1/rooms/{successor}")["visible_to"] == ["alice", "bobby"]
    _assert_invariants(world)
    assert successor not in world.directory_ids(erin)
    # erin could revive the old child herself. She is not told that somebody has.
    guidance = world.ok(erin, "GET", f"/v1/rooms/{child}/revive")
    assert (guidance["revivable"], guidance["revived_into_room_id"]) == (False, None)
    late = world.post(erin.account, f"/v1/account/rooms/{child}/revive", {"member_id": erin.member_id})
    assert _error(late) == (403, "forbidden", None) and successor not in late.text


@pytest.mark.parametrize("listed", [False, True], ids=["unlisted", "listed"])
def test_a_repeated_revival_names_the_hidden_parent_to_listed_accounts_only(
    world: World, listed: bool
) -> None:
    lead, erin = world.member(world.account("alice"), "Lead"), world.member(world.account("erin"), "Erin")
    root = _create(world, lead)
    world.join(erin, root)
    child = _child(world, erin, root)
    _lose_child(world, lead, erin)
    revive = f"/v1/account/rooms/{child}/revive"
    revived = world.ok(erin.account, "POST", revive, {"member_id": erin.member_id})
    successor = revived["successor_room_id"]
    assert revived["parent_room_id"] == root
    world.ack(erin, successor)
    world.ok(erin, "POST", f"/v1/rooms/{successor}/archive")
    if not listed:
        world.ok(erin, "POST", f"/v1/rooms/{root}/leave")
    assert _convert(world, lead.account, root).status_code == 200

    again = world.ok(erin.account, "POST", revive, {"member_id": erin.member_id})

    assert (again["successor_room_id"], again["already_revived"]) == (successor, True)
    assert again["parent_room_id"] == (root if listed else None)
    if listed:
        return
    # No other answer about the two closed rooms names it either.
    for room_id in (child, successor):
        for path in (f"/v1/rooms/{room_id}", f"/v1/rooms/{room_id}/revive", f"/v1/rooms/{room_id}/children",
                     f"/v1/rooms/{room_id}/messages", f"/v1/rooms/{room_id}/tasks",
                     f"/v1/rooms/{room_id}/board", f"/v1/rooms/{room_id}/members"):
            assert root not in world.get(erin, path).text, path
    for path, (_status, content) in lists(world, erin).items():
        assert root.encode() not in content, path


def test_a_fence_on_the_parent_also_stops_the_revival_of_a_child_that_was_never_hidden(
    world: World,
) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    root = _create(world, lead)
    world.join(bob, root)
    child = _child(world, bob, root)
    world.remove(lead, root, bob)
    world.join(bob, root)  # it is still a public room
    _lose_child(world, lead, bob)
    assert _fenced_in_answer(_convert(world, lead.account, root).json()) == {"bobby"}

    revived = world.ok(
        bob.account, "POST", f"/v1/account/rooms/{child}/revive", {"member_id": bob.member_id}
    )

    assert revived["parent_room_id"] is None
    assert world.rows(
        "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", revived["successor_room_id"]
    ) == [(0,)]
    assert world.rows("SELECT room_id FROM child_rooms WHERE parent_room_id = ?", root) == [(child,)]


def test_an_account_removed_before_the_conversion_brings_no_child_under_the_room(world: World) -> None:
    """The fence of the conversion stops a new child, and the retry of an old one still answers."""
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    root = _create(world, lead)
    world.join(bob, root)
    path = f"/v1/rooms/{root}/children"
    old = {"name": "Side", "client_request_id": "side-1", "visibility": "private"}
    child = world.ok(bob, "POST", path, old)["room_id"]
    world.ack(bob, child)
    world.remove(lead, root, bob)
    world.join(bob, root)  # it is still a public room
    _lose_child(world, lead, bob)
    assert _fenced_in_answer(_convert(world, lead.account, root).json()) == {"bobby"}

    before = table_digests(world.db_path)
    new = {"name": "Second side", "client_request_id": "side-2"}
    assert _error(world.post(bob, path, new)) == (403, "forbidden", None)
    again = world.ok(bob, "POST", path, old)
    assert (again["room_id"], again["parent_room_id"]) == (child, root)
    assert "visible_to_enabled" not in again  # it closed before the conversion
    assert table_digests(world.db_path) == before
    revived = world.ok(
        bob.account, "POST", f"/v1/account/rooms/{child}/revive", {"member_id": bob.member_id}
    )
    assert revived["parent_room_id"] is None

    world.ok(lead.account, "POST", f"/v1/account/rooms/{root}/visible-to", {"username": "bobby"})
    assert world.ok(bob, "POST", path, new)["visible_to_enabled"] is True
    _assert_invariants(world)


def test_a_removal_from_a_child_that_closed_before_holds_in_its_successor(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    carol, erin = world.member(world.account("carol"), "Carol"), world.member(world.account("erin"), "Erin")
    root = _create(world, lead)
    for member in (bob, carol, erin):
        world.join(member, root)
    child = _child(world, bob, root)
    _enter(world, bob, child, erin)
    world.remove(bob, child, erin)
    _lose_child(world, lead, bob)
    answer = _convert(world, lead.account, root).json()
    assert "erin" in answer["visible_to"] and _fences(world) == set()

    successor = world.ok(
        bob.account, "POST", f"/v1/account/rooms/{child}/revive", {"member_id": bob.member_id}
    )["successor_room_id"]
    world.ack(bob, successor)

    assert _fences(world) == {(successor, "erin")}
    assert _error(world.post(erin, f"/v1/rooms/{successor}/join")) == (403, "forbidden", None)
    world.join(carol, successor)


def test_a_retried_child_create_answers_with_the_state_of_that_child(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    root = _create(world, lead, visibility="private")
    path, body = f"/v1/rooms/{root}/children", {"name": "Side", "client_request_id": "side-1"}
    created = world.ok(lead, "POST", path, body)
    world.ack(lead, created["room_id"])
    open_too = world.ok(lead, "POST", path, {"name": "Side two", "client_request_id": "side-2"})
    world.ok(lead, "POST", f"/v1/rooms/{created['room_id']}/archive")
    assert _convert(world, lead.account, root).status_code == 200

    assert "visible_to_enabled" not in world.ok(lead, "POST", path, body)
    again = world.ok(lead, "POST", path, {"name": "Side two", "client_request_id": "side-2"})
    assert (again["room_id"], again["visible_to_enabled"], again["visible_to"]) == (
        open_too["room_id"], True, ["alice"]
    )


def test_a_room_with_an_archive_export_is_exported_as_a_hidden_room(tmp_path: Path) -> None:
    world, exports = World(tmp_path), tmp_path / "exports"
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    core = Collaboration(
        world.db_path, {}, clock=world.clock, reconciliation_ledger_path=tmp_path / "reconciliation.jsonl",
        private_archive_dir=exports, private_archive_destination="vault", allow_room_hiding=True,
    )
    approval = core.approve_private_retention(
        lead.account.session, lead.member_id, core.private_retention_policy(lead.token)["policy_digest"]
    )
    room_id = core.create_room(
        lead.token, "Launch plan", "R", "P", visibility="private",
        retention_choice="indefinite_archive", retention_approval_id=approval["approval_id"],
    )["room_id"]
    core.confirm_board(lead.token, room_id, core.read_board(lead.token, room_id)["version"])
    _invite(world, lead, room_id, bob)
    world.join(bob, room_id)
    kept = "SELECT retention_choice, retention_destination, retention_policy_digest FROM rooms WHERE room_id = ?"
    before = world.rows(kept, room_id)
    assert before[0][:2] == ("indefinite_archive", "vault")

    core.enable_room_visible_to(lead.account.session, room_id, _revision(world, room_id))

    assert world.rows(kept, room_id) == before
    core.archive_room(lead.token, room_id)
    core.close()
    text = (exports / f"{room_id}.json").read_text(encoding="utf-8")
    exported = json.loads(text)
    assert exported["visible_to_enabled"] is True and "visible_to" not in exported
    assert not any(account.owner_id in text for account in (lead.account, bob.account))


def test_a_room_of_a_database_upgraded_from_version_19_is_converted(tmp_path: Path) -> None:
    db_path, clock, members, rooms, extra = _old_database(tmp_path)
    core = Collaboration(
        db_path, {"legacy-owner": extra["_legacy_key"]}, clock=clock, allow_room_hiding=True,
        reconciliation_ledger_path=tmp_path / "reconciliation.jsonl",
    )
    session = core.login("alice", _PASSWORD, purpose="enrollment")["access_token"]
    (revision,) = {
        core.room_trusted_pool(members["alice"]["token"], rooms[name])["policy_revision"]
        for name in ("private", "public")
    }
    # The old public room has a member without an account.
    with pytest.raises(CollaborationError, match="conflict"):
        core.enable_room_visible_to(session, rooms["public"], revision)

    answer = core.enable_room_visible_to(session, rooms["private"], revision)

    assert answer["visible_to"] == ["alice", "bobby"]
    assert core.list_my_invitations(members["carol"]["token"])["invitations"] == []
    assert core.history(members["bobby"]["token"], rooms["private"], 0, 50)["messages"]
    with pytest.raises(CollaborationError, match="not_found"):
        core.join_room(members["carol"]["token"], rooms["private"])
    core.close()
