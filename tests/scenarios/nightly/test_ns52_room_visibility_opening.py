"""NS-52: a hidden room is opened, hidden again and restored, on a real Server and Client.

Contract: docs/modules/room-visibility.md (Opening a hidden room again; A room that was
opened and hidden again). A backup is taken while the room is hidden. The room is then
opened, one account is removed from it, and it is hidden again. The Server is killed, and
``teamup-server reconcile-restore`` brings the backup up to the ledger. The removed
account, which was inside when the backup was taken and works through a real Client and its
MCP tools, stays out. So do its other members and an account that was revoked earlier.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from tests.scenarios._stack import Api, Developer, Server, allow, tool
from tests.scenarios._wake import wake_harnesses
from tests.scenarios.nightly.test_ns46_room_visibility_restore import (
    _assert_unused,
    _Cast,
    _Deployment,
)

NAME = "Secret plan"  # the name that ``_assert_unused`` looks for in every list


class _SameAddress(_Deployment):
    """Every Server process of this deployment has the address that the Client knows."""

    port: int | None = None

    def start(self) -> None:
        self.server = Server(
            self.ws, {}, db=self.db, port=self.port,
            server_args=("--reconciliation-ledger", str(self.ledger), "--allow-room-hiding"),
        ).start()
        self.port = self.server.port
        self.api = Api(self.server.url)

    def kill(self) -> None:
        self.api.close()
        self.server.proc.child.kill()
        self.server.proc.child.wait(allow(30))
        self.server.stop()

    def switch(self, room_id: str, action: str) -> dict:
        """alice's human hides (``enable``) or opens (``disable``) the room."""
        ((revision,),) = self.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room_id)
        answer = self.human("alice", room_id, f"visible-to/{action}", {"policy_revision": revision})
        assert answer.status_code == 200, answer.text
        assert answer.json()["policy_revision"] == revision + 1
        return answer.json()


async def _until_answered(agent, room_id: str) -> None:
    """Wait until the Client has found the Server again; then the room is gone for its account."""
    async with asyncio.timeout(allow(90)):
        while True:
            response = await agent.call_tool("teamup_join_room", {"room_id": room_id})
            assert response.isError, response.content
            if "not_found" in response.content[0].text:
                return
            await asyncio.sleep(0.5)


@pytest.mark.scenario(
    "NS-52",
    "A room that was opened and hidden again is restored without the account removed in between",
)
def test_a_removed_account_stays_out_after_the_room_was_hidden_again(ws):
    world = _SameAddress(ws)
    cast = _Cast(world)
    api, lead = world.api, cast.lead
    stand_in = SimpleNamespace(url=world.server.url, tls=None)
    desk = Developer(ws, "carol-desk", stand_in, notify=False)

    async def scenario() -> None:
        async with wake_harnesses(desk, 0):
            config = json.loads(desk.config_path.read_text())
            config.pop("enrollment_key", None)  # the Client takes one credential
            config["account_token"] = world.sessions["carol"]
            desk.config_path.write_text(json.dumps(config))
            await asyncio.to_thread(desk.start)
            try:
                async with desk.agent() as agent:
                    await play(agent)
            finally:
                await asyncio.to_thread(desk.stop)

    async def play(agent) -> None:
        me = (await tool(agent, "register", name="Carol Desk", description="Works through a real Client."))["member_id"]

        # 1. A hidden room with a child; carol is inside through her Client, dave and erin too.
        root = api.create_room(lead, NAME, visible_to=["carol", "dave", "erin"])
        api.read_and_ack_board(lead, root)
        side = api.call(
            "POST", f"/v1/rooms/{root}/children", lead.token,
            json={"name": f"{NAME} side", "client_request_id": str(uuid4())},
        )["room_id"]
        api.read_and_ack_board(lead, side)
        await tool(agent, "join_room", room_id=root)
        for member in (cast.carol_two, cast.dave, cast.erin):
            api.join(member, root)
        api.join(cast.carol_two, side)
        backup = world.snapshot("backup.db")

        # 2. erin is revoked while the room is still hidden, and then the room is opened.
        api.call("POST", f"/v1/rooms/{root}/leave", cast.erin.token)
        world.decide(root, "visible-to/revoke", "erin")
        _assert_unused(world, cast.erin, "erin", (root, side))
        assert world.switch(root, "disable")["visible_to_enabled"] is False
        directory = {room["room_id"] for room in api.call("GET", "/v1/room-directory", cast.erin.token)["rooms"]}
        assert {root, side} <= directory
        refused = api.raw("POST", f"/v1/rooms/{root}/join", cast.erin.token)
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "forbidden"), refused.text
        await tool(agent, "get_board", room_id=root)  # carol's Client works on in the open room

        # 3. carol's account is removed from the open room, and the room is hidden again.
        for member in (SimpleNamespace(member_id=me), cast.carol_two):
            world.remove(lead, root, member)
        world.remove(lead, side, cast.carol_two)
        assert world.switch(root, "enable")["visible_to"] == ["alice", "dave"]
        outside = ((cast.carol, "carol"), (cast.carol_two, "carol"), (cast.erin, "erin"))
        for member, account in outside:
            _assert_unused(world, member, account, (root, side))
        await tool(agent, "join_room", error="not_found", room_id=root)
        assert root not in json.dumps(await tool(agent, "list_joinable_rooms"))

        # 4. The Server dies, and the backup from the first hidden period is brought up to date.
        world.kill()
        summary = world.reconcile(backup, "restored.db", world.ledger)
        assert summary["hidden_rooms_to_check"] == [root], summary
        for restart in (False, True):
            world.start()
            for member, account in outside:
                _assert_unused(world, member, account, (root, side))
            listing = world.api.call("GET", f"/v1/rooms/{root}/visible-to", lead.token)
            assert listing["visible_to"] == ["alice", "dave"]
            assert {row[0] for row in world.rows(
                "SELECT member_id FROM room_members WHERE room_id IN (?, ?)", root, side
            )} == {lead.member_id, cast.dave.member_id}
            await _until_answered(agent, root)
            await tool(agent, "get_board", error="not_found", room_id=root)
            assert root not in json.dumps(await tool(agent, "list_joinable_rooms"))
            assert root not in json.dumps(await tool(agent, "list_rooms"))
            if not restart:
                world.stop()

        # 5. A person opens the restored room again, and carol still needs an invitation.
        world.switch(root, "disable")
        refused = world.api.raw("POST", f"/v1/rooms/{root}/join", cast.carol.token)
        assert (refused.status_code, refused.json()["error"]["code"]) == (403, "forbidden"), refused.text

    try:
        asyncio.run(asyncio.wait_for(scenario(), allow(240)))
    finally:
        world.stop()
