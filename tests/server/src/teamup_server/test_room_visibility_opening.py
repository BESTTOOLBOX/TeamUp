"""Opening a hidden room again.

Contract: docs/modules/room-visibility.md#opening-a-hidden-room-again. Everything goes
through the public HTTP API; the stored rows are read to see what a request left behind.
"""

from __future__ import annotations

import json
import sqlite3
import tempfile
from contextlib import closing
from functools import cache
from pathlib import Path
from uuid import uuid4

import pytest
from teamup_core import collaboration as core_module
from teamup_server.collaboration import Collaboration

from tests._private import private_data_dir
from tests.server.src.teamup_server.test_room_visibility_conversion import (
    CONFLICT,
    Family,
    _assert_invariants,
    _child,
    _convert,
    _create,
    _enter,
    _error,
    _family,
    _invite,
    _lose_child,
    _pending,
    _revision,
    _trust,
)
from tests.server.src.teamup_server.test_room_visibility_revival import (
    Family as LostChildFamily,
)
from tests.server.src.teamup_server.test_room_visibility_revival import (
    _family as _lose_the_child,
)
from tests.server.src.teamup_server.test_room_visibility_revival import (
    _revive,
    _revoke,
)
from tests.server.src.teamup_server.visibility_world import (
    Account,
    Kept,
    Member,
    World,
    table_digests,
)

FORBIDDEN = (403, "forbidden", None)
NOT_FOUND = (404, "not_found", None)
ARCHIVED = (409, "room_archived", None)

pytestmark = pytest.mark.usefixtures("quick_password_hash")


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def _open(world: World, who: Member | Account | str, room_id: str, revision: object = None):
    revision = _revision(world, room_id) if revision is None else revision
    return world.post(who, f"/v1/account/rooms/{room_id}/visible-to/disable", {"policy_revision": revision})


def _refused(world: World, who: Member | Account | str, room_id: str, revision: object = None):
    """The refusal, which must not have written anything."""
    if revision is None and not world.rows("SELECT 1 FROM rooms WHERE room_id = ?", room_id):
        revision = 1
    before = table_digests(world.db_path)
    response = _open(world, who, room_id, revision)
    assert table_digests(world.db_path) == before
    return _error(response)


def _hidden(world: World, *room_ids: str) -> list[tuple[int, str, str | None]]:
    return [
        world.rows("SELECT visible_to_enabled, visibility, frozen_visible_to FROM rooms WHERE room_id = ?", room)[0]
        for room in room_ids
    ]


OPEN = (0, "private", None)


def _stored(world: World, table: str) -> list[tuple]:
    return world.rows(f"SELECT room_id, owner_id FROM {table} ORDER BY room_id, owner_id")


@cache
def _kept(setup: str) -> Kept:
    """A setup that several tests start from, built once: a hidden family, or one whose child closed."""
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
        world = World(private_data_dir(Path(root)))
        if setup == "lost child":
            return world.keep(_lose_the_child(world))
        family = _family(world, setup)
        assert _convert(world, family.human, family.root).status_code == 200
        return world.keep(family)


def _hidden_family(world: World, visibility: str = "private") -> Family:
    return world.begin_from(_kept(visibility))


def _lost_child_family(world: World) -> LostChildFamily:
    return world.begin_from(_kept("lost child"))


def _reads(world: World, member: Member, room_id: str) -> int:
    return world.get(member, f"/v1/rooms/{room_id}/messages").status_code


# --- What opening does ----------------------------------------------------------------


@pytest.mark.parametrize("visibility", ["public", "private"])
def test_the_room_and_its_live_child_become_ordinary_private_rooms(world: World, visibility: str) -> None:
    family = _hidden_family(world, visibility)
    root, child = family.root, family.child
    world.remove(family.lead, root, family.bob)
    world.ok(family.lead, "POST", f"/v1/rooms/{root}/visible-to", {"username": "erin"})
    pending = _invite(world, family.lead, root, family.carol)
    decisions = world.rows("SELECT * FROM room_visible_to_decisions ORDER BY digest")
    kept = "SELECT room_id, member_id FROM room_members ORDER BY 1, 2", "SELECT * FROM room_trusted_pool ORDER BY 1, 2"
    before = [world.rows(sql) for sql in kept]
    ledger = (world.root / "reconciliation.jsonl").read_bytes()
    history, revision = world.rows("SELECT history_policy, policy_revision FROM rooms WHERE room_id = ?", root)[0]

    answer = _open(world, family.human, root)

    assert (answer.status_code, answer.json()) == (200, {
        "room_id": root, "visible_to_enabled": False, "visibility": "private",
        "history_policy": history, "policy_revision": revision + 1,
    })
    assert _hidden(world, root, child) == [OPEN, OPEN]
    assert _stored(world, "room_visible_to") == _stored(world, "room_visible_to_fences") == []
    # A restore still needs to know what this database has applied, and learns nothing new.
    assert world.rows("SELECT * FROM room_visible_to_decisions ORDER BY digest") == decisions != []
    assert (world.root / "reconciliation.jsonl").read_bytes() == ledger
    assert [world.rows(sql) for sql in kept] == before
    # Everybody finds it by name, and nobody without an invitation comes in, listed before or not.
    for outsider in (family.erin, family.erin_two, family.bob):
        assert {root, child} <= world.directory_ids(outsider)
        assert _error(world.post(outsider, f"/v1/rooms/{root}/join")) == FORBIDDEN
        assert _reads(world, outsider, root) in (403, 404)
    assert _pending(world, root) == {family.carol.member_id}
    world.ok(family.carol, "POST", f"/v1/rooms/{root}/join", {"invitation_id": pending})
    # Share tokens that hiding ended stay ended. A new one works, also for a removed account.
    for room_id, token in family.shares.items():
        redeemed = world.post(family.erin, f"/v1/rooms/{room_id}/share-tokens/redeem", {"share_token": token})
        assert _error(redeemed) == FORBIDDEN
    _enter(world, family.lead, root, family.bob)
    detail = world.ok(family.lead, "GET", f"/v1/rooms/{root}")
    assert not {"visible_to", "visible_to_enabled"} & set(detail) and detail["visibility"] == "private"
    _assert_invariants(world)

    # The public switch is a decision of its own, and then everybody joins.
    world.ok(family.human, "POST", f"/v1/account/rooms/{root}/visibility",
             {"policy_revision": _revision(world, root), "visibility": "public"})
    world.join(family.erin, root)


def test_the_change_is_logged_and_told_once_in_each_open_room(world: World) -> None:
    family = _hidden_family(world, "public")
    listed = sorted(world.account(name).owner_id for name in ("alice", "bobby", "carol", "dave"))
    heard: dict[str, list[int]] = {"bob": [], "carol": [], "erin": []}
    core = Collaboration(
        world.db_path, {}, clock=world.clock, reconciliation_ledger_path=world.root / "reconciliation.jsonl",
        allow_room_hiding=True,
    )
    with core.inbox_changes(family.bob.token)(lambda: heard["bob"].append(1)), \
            core.inbox_changes(family.carol.token)(lambda: heard["carol"].append(1)), \
            core.inbox_changes(family.erin.token)(lambda: heard["erin"].append(1)):
        core.disable_room_visible_to(family.human.session, family.root, _revision(world, family.root))
    core.close()

    assert heard["bob"] and heard["carol"] and heard["erin"] == []  # nobody outside is told
    assert [
        (room_id, actor, json.loads(detail)) for room_id, actor, detail in world.rows(
            "SELECT room_id, actor_member_id, detail FROM room_log WHERE kind = 'visible_to_disabled'"
        )
    ] == [(family.root, family.lead.member_id, {"accounts": listed})]
    for member, room_id in ((family.bob, family.root), (family.carol, family.child)):
        told = [
            message for message in world.ok(member, "GET", f"/v1/rooms/{room_id}/messages")["messages"]
            if (message.get("system") or {}).get("change") == "disabled"
        ]
        assert [message["system"] for message in told] == [{"kind": "visible_to_changed", "change": "disabled"}]
        assert told[0]["text"] == (
            "TeamUp: this room is no longer hidden. Everyone on this Server can find it by name, and new "
            "members need an invitation (changed by account alice). New members read messages from when "
            "they join, and the current Board and tasks."
        )


def test_the_line_says_what_new_members_can_read_in_a_room_that_keeps_its_history(world: World) -> None:
    family = _hidden_family(world)
    world.ok(
        family.lead, "POST", f"/v1/rooms/{family.root}/messages",
        {"client_message_id": str(uuid4()), "text": "written while hidden"},
    )
    # No route changes the history of a private room, so the setting is stored directly.
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute("UPDATE rooms SET history_policy = 'retained' WHERE room_id = ?", (family.root,))
    assert _open(world, family.human, family.root).json()["history_policy"] == "retained"

    _enter(world, family.lead, family.root, family.erin)
    texts = [m["text"] for m in world.ok(family.erin, "GET", f"/v1/rooms/{family.root}/messages")["messages"]]
    assert "written while hidden" in texts
    assert any(t.endswith("New members can read messages written while it was hidden.") for t in texts)


def test_the_grace_deadline_goes_on_after_the_opening(world: World) -> None:
    family = _hidden_family(world)
    world.core.record_leadership_heartbeat(family.lead.token)
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()
    deadline = "SELECT leadership_grace_deadline_us FROM rooms WHERE room_id = ?"
    ((before,),) = world.rows(deadline, family.root)
    assert before is not None
    assert _open(world, family.human, family.root).status_code == 200
    assert world.rows(deadline, family.root) == [(before,)]
    world.clock.advance(hours=24)
    world.core.sweep_private_rooms()
    assert world.rows("SELECT archive_reason FROM rooms WHERE room_id = ?", family.root) == [
        ("trusted_leadership_lost",)
    ]


# --- Who may, and what refuses it -----------------------------------------------------


def test_only_the_trusted_human_behind_the_leader_or_deputy_opens(world: World) -> None:
    family = _hidden_family(world, "public")
    root = family.root
    assert _refused(world, family.lead, root) == (401, "unauthorized", None)  # an agent's token
    console = world.core.login("alice", "a sufficiently long test password", purpose="console")
    assert _refused(world, console["access_token"], root) == (401, "unauthorized", None)
    assert _refused(world, family.bob.account, root) == FORBIDDEN  # inside, not trusted
    _trust(world, family.lead, root, family.dave)
    assert _refused(world, family.dave, root) == FORBIDDEN  # trusted, no leader or deputy

    # The human of a trusted deputy may, although alice made the room and hid it.
    _trust(world, family.lead, root, family.bob.account)
    ((epoch, membership),) = world.rows(
        "SELECT l.leadership_epoch, m.membership_id FROM room_leadership AS l JOIN room_members AS m "
        "USING (room_id) WHERE l.room_id = ? AND m.member_id = ?", root, family.bob.member_id,
    )
    world.ok(family.lead, "POST", f"/v1/rooms/{root}/leadership/deputy", {
        "leadership_epoch": epoch, "member_id": family.bob.member_id, "membership_id": membership,
    })
    assert _open(world, family.bob.account, root).status_code == 200


def test_an_unlisted_account_is_told_nothing(world: World) -> None:
    family = _hidden_family(world, "public")
    unused = str(uuid4())
    for revision in (1, _revision(world, family.root), 40):
        for room_id in (family.root, family.child, unused):
            before = table_digests(world.db_path)
            response = _open(world, family.erin.account, room_id, revision)
            assert response.content == _open(world, family.erin.account, unused, revision).content
            assert _error(response) == NOT_FOUND
            assert table_digests(world.db_path) == before


def test_a_stale_revision_a_child_an_open_room_and_a_repetition_are_conflicts(world: World) -> None:
    family = _hidden_family(world)
    revision = _revision(world, family.root)
    for wrong in (revision - 1, revision + 1):
        assert _refused(world, family.human, family.root, wrong) == CONFLICT
    for malformed in (0, "1", 1.0, True):
        assert _refused(world, family.human, family.root, malformed) == (422, "invalid_request", None)
    assert _refused(world, family.human, family.child) == CONFLICT
    assert _refused(world, family.human, _create(world, family.lead, "Other")) == CONFLICT
    assert _open(world, family.human, family.root, revision).status_code == 200
    # The answer was lost: the repetition is refused, with the old revision and with the current one.
    assert _refused(world, family.human, family.root, revision) == CONFLICT
    assert _refused(world, family.human, family.root) == CONFLICT


def test_a_closed_room_is_not_opened(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    archived = world.hidden_room(lead, "Archived", ["bobby"])
    world.ok(lead, "POST", f"/v1/rooms/{archived}/archive")
    assert _refused(world, lead.account, archived) == ARCHIVED
    # At the grace deadline itself, before any sweep has run.
    root = world.hidden_room(lead, "Root")
    world.core.record_leadership_heartbeat(lead.token)
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()
    world.clock.advance(hours=24)
    assert _refused(world, lead.account, root) == ARCHIVED
    assert _refused(world, bob.account, root) == NOT_FOUND
    # Its successor can be opened.
    world.core.sweep_private_rooms()
    successor = world.ok(
        lead.account, "POST", f"/v1/account/rooms/{root}/revive", {"member_id": lead.member_id}
    )["successor_room_id"]
    assert _open(world, lead.account, successor).status_code == 200
    assert _hidden(world, successor, root) == [OPEN, OPEN]


@pytest.mark.parametrize("missing", ["ledger", "hiding"])
def test_a_server_without_the_ledger_or_the_option_opens_nothing(world: World, missing: str) -> None:
    """The option is off while an update can be rolled back: the release before restores this wrongly."""
    family = _hidden_family(world)
    setattr(world, missing, False)
    world.start()
    for path, who in (("/v1/sync/capabilities", family.lead), ("/v1/auth/capabilities", family.human)):
        assert "room_unhiding" not in world.ok(who, "GET", path)
    # Before any look at the room, so it says the same to everybody and about any room.
    for account in (family.human, family.bob.account, family.erin.account):
        assert _refused(world, account, family.root) == (422, "invalid_request", None)
    assert _hidden(world, family.root) == [(1, "private", None)]


def test_the_repeated_creation_of_a_child_answers_as_it_did(world: World) -> None:
    lead = world.member(world.account("alice"), "Lead")
    root = world.hidden_room(lead)
    body = {"name": "Side", "client_request_id": str(uuid4()), "visible_to": []}
    first = world.ok(lead, "POST", f"/v1/rooms/{root}/children", body)
    # Nobody is named in vain, also not in a request that is known already.
    named = {**body, "visible_to": ["bobby"]}
    assert _error(world.post(lead, f"/v1/rooms/{root}/children", named)) == CONFLICT
    assert _open(world, lead.account, root).status_code == 200
    again = world.ok(lead, "POST", f"/v1/rooms/{root}/children", body)
    assert again["room_id"] == first["room_id"] and "visible_to" not in again
    assert _error(world.post(lead, f"/v1/rooms/{root}/children", named)) == CONFLICT
    # A new request must not be answered with a room that everybody can find.
    fresh = {**body, "client_request_id": str(uuid4())}
    assert _error(world.post(lead, f"/v1/rooms/{root}/children", fresh)) == CONFLICT


# --- Closed rooms of the family -------------------------------------------------------


def test_closed_children_and_predecessors_open_too(world: World) -> None:
    lost = _lost_child_family(world)
    lead, root = lost.lead, lost.root
    by_hand = _child(world, lead, root)
    world.join(lost.dave, by_hand)
    world.ok(lead, "POST", f"/v1/rooms/{by_hand}/archive")
    _revoke(world, lost, lost.dave)
    assert _reads(world, lost.dave, by_hand) == _reads(world, lost.dave, lost.child) == 404
    # The root closes too and is revived, so its own children belong to a predecessor.
    world.clock.advance(minutes=2)
    world.core.sweep_private_rooms()
    world.clock.advance(hours=23)
    for _ in range(3):
        world.clock.advance(minutes=30)
        world.core.sweep_private_rooms()
    successor = world.ok(
        lead.account, "POST", f"/v1/account/rooms/{root}/revive", {"member_id": lead.member_id}
    )["successor_room_id"]
    live = world.rows("SELECT room_id FROM rooms WHERE purged_at IS NULL AND visible_to_enabled = 1")
    assert {(successor,), (root,)} <= set(live)

    assert _open(world, lead.account, successor).status_code == 200

    assert world.rows("SELECT room_id FROM rooms WHERE purged_at IS NULL AND visible_to_enabled = 1") == []
    assert _hidden(world, successor, root) == [OPEN, OPEN]


def test_a_closed_child_can_be_read_and_revived_after_the_opening(world: World) -> None:
    lost = _lost_child_family(world)
    _revoke(world, lost, lost.dave)
    assert _reads(world, lost.dave, lost.child) == 404
    assert _open(world, lost.lead.account, lost.root).status_code == 200
    assert _hidden(world, lost.root, lost.child) == [OPEN, OPEN]
    # A stated consequence: dave was inside when it closed, and reads it until its purge.
    assert _reads(world, lost.dave, lost.child) == 200
    revived = _revive(world, lost, lost.bob)
    assert revived["parent_room_id"] == lost.root
    assert _hidden(world, revived["successor_room_id"]) == [OPEN]
    # Hiding the room again does not hide the child that closed before.
    assert _convert(world, lost.lead.account, lost.root).status_code == 200
    assert _reads(world, lost.dave, lost.child) == 200


def test_a_closed_child_of_another_hidden_room_stays_hidden(world: World) -> None:
    """The child was revived as a room of its own; its first parent still decides about it."""
    lost = _lost_child_family(world)
    _revoke(world, lost, lost.dave)
    separate = _revive(world, lost, lost.bob_two)["successor_room_id"]
    world.ack(lost.bob_two, separate)
    archived = {room["room_id"] for room in world.ok(lost.dave, "GET", "/v1/rooms/archive")["rooms"]}

    assert _open(world, lost.bob.account, separate).status_code == 200

    assert _hidden(world, separate) == [OPEN]
    assert _hidden(world, lost.root)[0][0] == _hidden(world, lost.child)[0][0] == 1
    assert _reads(world, lost.dave, lost.child) == 404
    assert {r["room_id"] for r in world.ok(lost.dave, "GET", "/v1/rooms/archive")["rooms"]} == archived
    # Opening the first parent opens the child, and leaves a separate room alone.
    assert _convert(world, lost.bob.account, separate).status_code == 200
    assert _open(world, lost.lead.account, lost.root).status_code == 200
    assert _hidden(world, lost.root, lost.child) == [OPEN, OPEN]
    assert _hidden(world, separate)[0][0] == 1


@pytest.mark.parametrize("parent", ["visible_to_enabled = 0", "purged_at = '2026-12-02T00:00:00Z'"], ids=["open", "purged"])
def test_a_closed_child_is_opened_with_its_successor_when_no_hidden_parent_is_left(
    world: World, parent: str
) -> None:
    """The purge can reach the parent first. An open parent beside a hidden child is only a safeguard."""
    lost = _lost_child_family(world)
    separate = _revive(world, lost, lost.bob_two)["successor_room_id"]
    with closing(sqlite3.connect(world.db_path)) as connection, connection:
        connection.execute(
            f"UPDATE rooms SET archived_at = '2026-12-01T00:00:00Z', {parent} WHERE room_id = ?", (lost.root,)
        )
    assert _hidden(world, lost.child)[0][0] == 1
    assert _open(world, lost.bob.account, separate).status_code == 200
    assert _hidden(world, separate, lost.child) == [OPEN, OPEN]


@pytest.mark.parametrize("begun", [False, True], ids=["expired", "half-purged"])
def test_an_expired_child_is_opened_so_that_its_closing_notices_survive(
    world: World, monkeypatch: pytest.MonkeyPatch, begun: bool
) -> None:
    family = _hidden_family(world)
    world.ok(family.lead, "POST", f"/v1/rooms/{family.child}/archive")
    for _ in range(49):  # the child's last day passes; the root's leader stays
        world.clock.advance(minutes=30)
        world.core.record_leadership_heartbeat(family.lead.token)
    if begun:
        with monkeypatch.context() as patch:
            patch.setattr(core_module, "_PURGE_BATCH_ROWS", 1)
            patch.setattr(core_module, "_PURGE_PASS_BATCHES", 1)
            world.core.sweep_private_rooms()
        assert world.rows(
            "SELECT production_expires_us < 0, purged_at FROM rooms WHERE room_id = ?", family.child
        ) == [(1, None)]
    notices = "SELECT COUNT(*) FROM room_control_notices WHERE room_id = ? AND kind = 'private_room_closed'"
    ((before,),) = world.rows(notices, family.child)
    assert before

    assert _open(world, family.human, family.root).status_code == 200
    assert _hidden(world, family.child) == [OPEN]
    for _ in range(200):
        if not world.core.sweep_private_rooms():
            break
    assert world.rows("SELECT purged_at IS NOT NULL FROM rooms WHERE room_id = ?", family.child) == [(1,)]
    assert world.rows(notices, family.child) == [(before,)]


def test_the_tombstone_of_a_purged_child_keeps_its_flag(world: World) -> None:
    family = _hidden_family(world)
    world.ok(family.lead, "POST", f"/v1/rooms/{family.child}/archive")
    for _ in range(50):
        world.clock.advance(minutes=30)
        world.core.record_leadership_heartbeat(family.lead.token)
        world.core.sweep_private_rooms()
    tombstone = world.rows("SELECT * FROM rooms WHERE room_id = ? AND purged_at IS NOT NULL", family.child)
    assert tombstone
    assert _open(world, family.human, family.root).status_code == 200
    assert world.rows("SELECT * FROM rooms WHERE room_id = ?", family.child) == tombstone


# --- Hiding it again ------------------------------------------------------------------


def test_hiding_again_lists_who_is_there_and_names_what_it_replaces(world: World) -> None:
    family = _hidden_family(world, "public")
    root = family.root
    first = json.loads((world.root / "reconciliation.jsonl").read_text("utf-8").splitlines()[-1])
    assert "replaces" not in first["payload"]
    world.ok(family.lead, "POST", f"/v1/rooms/{root}/visible-to", {"username": "erin"})
    world.remove(family.lead, root, family.bob)
    world.remove(family.lead, family.child, family.carol)
    # The first hiding, and a removal from the room and from its child.
    noted = world.rows("SELECT digest, room_id FROM room_visible_to_decisions ORDER BY digest")
    assert sorted(room_id for _, room_id in noted) == sorted([root, root, family.child])
    assert _open(world, family.human, root).status_code == 200
    assert _convert(world, family.human, root).json()["visible_to"] == ["alice", "dave"]

    entries = [json.loads(line) for line in (world.root / "reconciliation.jsonl").read_text("utf-8").splitlines()]
    last = entries[-1]["payload"]
    assert entries[-1]["kind"] == "visible_to_enabled"
    assert last["replaces"] == [digest for digest, _ in noted]
    for outsider in (family.bob, family.erin):
        assert root not in world.directory_ids(outsider)
        assert _error(world.post(outsider, f"/v1/rooms/{root}/join")) == NOT_FOUND
    _assert_invariants(world)


def test_every_forced_removal_counts_again(world: World) -> None:
    family = _family(world, "private")
    root, lead = family.root, family.lead
    dave, erin = world.member(family.dave, "Dave"), family.erin
    _enter(world, lead, root, dave)
    _enter(world, lead, root, erin)
    world.remove(lead, root, family.bob)  # before the first hiding
    for account in (family.bob.account, family.dave, erin.account):
        _trust(world, lead, root, account)  # so that all are listed, and stay it
    assert _convert(world, family.human, root).status_code == 200
    world.remove(lead, root, dave)  # while it was hidden
    # A trusted human lets both back in, which lifts the fences.
    for member in (family.bob, dave):
        world.ok(family.human, "POST", f"/v1/account/rooms/{root}/visible-to",
                 {"username": member.account.username})
        world.join(member, root)
    assert _stored(world, "room_visible_to_fences") == []
    assert _open(world, family.human, root).status_code == 200
    world.remove(lead, root, erin)  # an ordinary removal
    assert _stored(world, "room_visible_to_fences") == []

    answer = _convert(world, family.human, root).json()

    assert {a["username"] for a in answer["accounts"] if a["fenced"]} == {"bobby", "dave", "erin"}


def test_a_fence_that_only_a_revival_set_counts_again(world: World) -> None:
    """The successor never saw the removal, so its fence is the only record."""
    lost = _lose_the_child(world, before_closure=lambda f: world.remove(f.bob, f.child, f.dave))
    separate = _revive(world, lost, lost.bob_two)["successor_room_id"]
    world.ack(lost.bob_two, separate)
    dave = world.account("dave").owner_id
    assert _stored(world, "room_visible_to_fences").count((separate, dave)) == 1
    assert (separate, dave) not in _stored(world, "room_share_owner_fences")
    human = lost.bob.account
    assert _open(world, human, separate).status_code == 200
    _trust(world, lost.bob_two, separate, world.account("dave"))  # listed when it is hidden again
    answer = _convert(world, human, separate).json()
    assert [a["username"] for a in answer["accounts"] if a["fenced"]] == ["dave"]


def test_many_openings_and_hidings_in_a_row(world: World) -> None:
    family = _family(world, "private")
    for round_ in range(1, 5):
        assert _convert(world, family.human, family.root).json()["visible_to"] == [
            "alice", "bobby", "carol", "dave"
        ]
        _assert_invariants(world)
        assert _error(world.post(family.erin, f"/v1/rooms/{family.root}/join")) == NOT_FOUND
        assert _open(world, family.human, family.root).status_code == 200
        _assert_invariants(world)
        assert world.rows("SELECT COUNT(*) FROM room_visible_to_decisions") == [(round_,)]
    world.start()  # the ledger holds all of it, so a restart is accepted
    assert _hidden(world, family.root, family.child) == [OPEN, OPEN]


def test_the_trust_that_a_revoke_ended_in_a_closed_child_stays_ended(world: World) -> None:
    lead, bob = world.member(world.account("alice"), "Lead"), world.member(world.account("bobby"), "Bob")
    erin = world.member(world.account("erin"), "Erin")
    root = _create(world, lead, visibility="private")
    _enter(world, lead, root, bob)
    child = _child(world, bob, root)
    _enter(world, bob, child, erin)
    _trust(world, bob, child, erin.account)
    assert _convert(world, lead.account, root).status_code == 200
    _lose_child(world, lead, bob)
    world.ok(lead.account, "POST", f"/v1/account/rooms/{root}/visible-to/revoke", {"username": "erin"})
    assert _open(world, lead.account, root).status_code == 200
    revive = world.post(erin.account, f"/v1/account/rooms/{child}/revive", {"member_id": erin.member_id})
    assert _error(revive) == FORBIDDEN
