"""NS-48: an open room is turned into a hidden room, on a real Server process.

Contract: docs/modules/room-visibility.md (Converting an existing room; Backup restore).
``teamup-server`` runs with its reconciliation ledger. Two requests convert the same room
at the same moment and one of them wins. From its answer on, an account that is not on the
list gets the answers for an unused ID, also after the Server was killed and started again.
A member that was forcibly removed before the conversion is held out after it. A snapshot
from before the conversion is then brought up to the ledger, and the Server that runs on
it keeps the room hidden with the same accounts and the same fence, and the operator is
told to look at it. A second room, whose
trusted accounts were all replaced after the snapshot, stays open and is recovered. In a
third one an account was trusted at the conversion and then lost its trust and its member:
it is held out after the restore, and its human decides nothing there.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest

from tests.scenarios._stack import allow, wait_for
from tests.scenarios.nightly.test_ns46_room_visibility_restore import (
    _assert_unused,
    _Cast,
    _Deployment,
)

NAME = "Secret plan"  # the name that ``_assert_unused`` looks for in every list


def _convert(world: _Deployment, room_id: str, revision: int):
    return world.human("alice", room_id, "visible-to/enable", {"policy_revision": revision})


def _listed(world: _Deployment, cast: _Cast, room_id: str) -> list[str]:
    return world.api.call("GET", f"/v1/rooms/{room_id}/visible-to", cast.lead.token)["visible_to"]


def _refused(world: _Deployment, member, *room_ids: str) -> None:
    """The account is listed, so it learns that a fence holds it out."""
    for room_id in room_ids:
        answer = world.api.raw("POST", f"/v1/rooms/{room_id}/join", member.token)
        assert (answer.status_code, answer.json()["error"]["code"]) == (403, "forbidden"), answer.text


def _hand_over(world: _Deployment, cast: _Cast, room_id: str) -> None:
    """Every trusted account of the room is replaced: alice's trust and member go, carol's come."""
    def pool(name: str, change: dict) -> None:
        ((revision,),) = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)
        answer = world.human(name, room_id, "trusted-pool", {"policy_revision": revision, **change})
        assert answer.status_code == 200, answer.text

    pool("alice", {"add_owner_ids": [world.owners["carol"]]})
    ((epoch,),) = world.rows("SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", room_id)
    world.api.call("POST", f"/v1/rooms/{room_id}/leadership/deputy", cast.lead.token, json={
        "leadership_epoch": epoch, "member_id": cast.carol.member_id,
        "membership_id": world.membership(room_id, cast.carol),
    })
    pool("carol", {"remove_owner_ids": [world.owners["alice"]]})
    ((revision,),) = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)
    converted = world.human("carol", room_id, "visible-to/enable", {"policy_revision": revision})
    assert converted.status_code == 200, converted.text


def _take_trust_back(world: _Deployment, cast: _Cast, room_id: str) -> None:
    """dave is trusted, the room is converted, and then dave loses his trust and his member."""
    def revision() -> int:
        return world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)[0][0]

    def pool(change: str) -> None:
        answer = world.human(
            "alice", room_id, "trusted-pool", {"policy_revision": revision(), change: [world.owners["dave"]]}
        )
        assert answer.status_code == 200, answer.text

    pool("add_owner_ids")
    converted = _convert(world, room_id, revision())
    assert converted.status_code == 200, converted.text
    pool("remove_owner_ids")
    world.remove(cast.lead, room_id, cast.dave_two)


def _assert_no_trust(world: _Deployment, cast: _Cast, room_id: str) -> None:
    _refused(world, cast.dave_two, room_id)
    pool = world.api.call("GET", f"/v1/rooms/{room_id}/trusted-pool", cast.lead.token)
    assert [account["username"] for account in pool["accounts"]] == ["alice"]
    grant = world.human("dave", room_id, "visible-to", {"username": "erin"})
    assert (grant.status_code, grant.json()["error"]["code"]) == (403, "forbidden"), grant.text


@pytest.mark.scenario(
    "NS-48",
    "An open room converted on a real Server is hidden at once, after a crash and after a restore",
)
def test_an_open_room_becomes_hidden_and_stays_hidden(ws):
    world = _Deployment(ws)
    cast = _Cast(world)
    api, lead = world.api, cast.lead
    root = api.create_room(lead, NAME)
    api.read_and_ack_board(lead, root)

    def child(name: str, visibility: str) -> str:
        room_id = api.call(
            "POST", f"/v1/rooms/{root}/children", lead.token,
            json={"name": name, "client_request_id": str(uuid4()), "visibility": visibility},
        )["room_id"]
        api.read_and_ack_board(lead, room_id)
        return room_id

    side, closed = child(f"{NAME} side", "private"), child("Old side", "public")
    for member in (cast.carol, cast.dave):
        api.join(member, root)
    api.join(cast.erin, closed)
    api.call("POST", f"/v1/rooms/{side}/invitations", lead.token,
             json={"member_id": cast.erin.member_id, "client_request_id": str(uuid4())})
    share = api.call("POST", f"/v1/rooms/{side}/share-tokens", lead.token,
                     json={"client_request_id": str(uuid4())})["share_token"]

    api.join(cast.carol_two, root)
    handed = api.call("POST", "/v1/rooms", lead.token, json={"name": "Handed over", "visibility": "private"})["room_id"]
    api.read_and_ack_board(lead, handed)
    api.call("POST", f"/v1/rooms/{handed}/invitations", lead.token,
             json={"member_id": cast.carol.member_id, "client_request_id": str(uuid4())})
    api.join(cast.carol, handed)
    api.read_and_ack_board(cast.carol, handed)

    taken = api.create_room(lead, "Trust taken back")
    api.read_and_ack_board(lead, taken)
    api.join(cast.dave_two, taken)

    # 1. A public child stops it. Then the child is closed, and a snapshot is taken.
    revision = world.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", root)[0][0]
    refused = _convert(world, root, revision)
    assert (refused.status_code, refused.json()["error"]["code"]) == (409, "conflict"), refused.text
    snapshot = world.snapshot("snapshot.db")
    api.call("POST", f"/v1/rooms/{closed}/archive", lead.token)
    # dave's only member in the room retires, which the ledger does not record.
    api.call("POST", "/v1/members/me/retire", cast.dave.token)
    assert root in {r["room_id"] for r in api.call("GET", "/v1/room-directory", cast.erin.token)["rooms"]}

    # The snapshot knows neither this removal nor who runs the other room now.
    world.remove(lead, root, cast.carol_two)
    _hand_over(world, cast, handed)
    _take_trust_back(world, cast, taken)
    _assert_no_trust(world, cast, taken)

    # 2. Two people press the button at once.
    together = Barrier(2)

    def press(_: int):
        together.wait(allow(30))
        return _convert(world, root, revision)

    with ThreadPoolExecutor(2) as pool:
        answers = sorted(pool.map(press, range(2)), key=lambda answer: answer.status_code)
    assert [answer.status_code for answer in answers] == [200, 409], [answer.text for answer in answers]
    won = answers[0].json()
    assert (won["visible_to"], won["policy_revision"]) == (["alice", "carol"], revision + 1)
    assert {account["source"] for account in won["accounts"]} == {"conversion"}
    assert {account["username"] for account in won["accounts"] if account["fenced"]} == {"carol"}

    def assert_hidden() -> None:
        for member, account in ((cast.erin, "erin"), (cast.dave_two, "dave")):
            _assert_unused(world, member, account, (root, side))
        assert _listed(world, cast, root) == _listed(world, cast, side) == ["alice", "carol"]
        assert world.api.call("GET", f"/v1/rooms/{root}", cast.carol.token)["visible_to_enabled"] is True

    assert_hidden()
    redeemed = api.raw("POST", f"/v1/rooms/{side}/share-tokens/redeem", cast.erin.token, json={"share_token": share})
    assert redeemed.status_code == 403, redeemed.text
    # erin still reads the child that closed while the room was open. It does not name the root.
    old = api.call("GET", f"/v1/rooms/{closed}", cast.erin.token)
    assert old["name"] == "Old side" and "parent_room_id" not in old

    # 3. The Server is killed, as if the answer had been lost, and the request is repeated.
    world.api.close()
    world.server.proc.child.kill()
    world.server.proc.child.wait(allow(30))
    world.server.stop()
    world.start()
    again = _convert(world, root, revision)
    assert (again.status_code, again.json()["error"]["code"]) == (409, "conflict"), again.text
    assert_hidden()
    _refused(world, cast.carol_two, root, side)
    _refused(world, cast.carol, side)  # she stays in the room, and enters no other of the family
    world.decide(root, "visible-to", "carol")  # a trusted human lifts the fence
    world.api.join(cast.carol, side)  # listed, so no invitation is needed
    world.api.join(cast.carol_two, root)

    # 4. The snapshot from before the conversion, brought up to the ledger.
    world.api.call("POST", f"/v1/rooms/{root}/visible-to", lead.token, json={"username": "erin"})
    world.api.join(cast.erin, root)
    world.stop()
    summary = world.reconcile(snapshot, "restored.db", world.ledger)
    assert set(summary["hidden_rooms_to_check"]) == {root, handed, taken}, summary
    # Only the Server that runs next can start this room's grace period.
    world.change("UPDATE rooms SET leadership_grace_deadline_us = NULL WHERE room_id = ?", handed)
    state = "SELECT leadership_grace_deadline_us, archived_at FROM rooms WHERE room_id = ?"
    for restart in (False, True):
        world.start()
        # erin's later grant is lost, and dave, back from the snapshot, is not let in again.
        assert_hidden()
        assert world.api.raw("GET", f"/v1/rooms/{root}/messages", cast.dave.token).status_code == 404
        # The closed child was open in the snapshot. It is hidden with its family.
        _assert_unused(world, cast.erin, "erin", (closed,))
        _assert_no_trust(world, cast, taken)
        # The lift was made after the snapshot and is lost too, so the fence is back.
        _refused(world, cast.carol_two, root, side)
        if not restart:
            # The sweep has looked at the room that alice no longer runs, and it is open.
            wait_for(lambda: world.rows(state, handed)[0] != (None, None), world.server.proc, 60, "the sweep")
            assert world.rows(state, handed)[0][1] is None
            pool = world.api.call("GET", f"/v1/rooms/{handed}/trusted-pool", cast.carol.token)
            assert [account["username"] for account in pool["accounts"]] == ["carol"]
            recovered = world.human("carol", handed, "recover-leadership", {"member_id": cast.carol.member_id})
            assert recovered.status_code == 200, recovered.text
            world.stop()
        else:
            assert world.rows(
                "SELECT leader_member_id FROM room_leadership WHERE room_id = ?", handed
            ) == [(cast.carol.member_id,)]
    world.stop()
