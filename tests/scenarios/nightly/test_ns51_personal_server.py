"""NS-51: one person on one computer, from the first start to two agents talking (#574).

Contract: docs/modules/personal-server.md. A clean home, a real Client that starts its own
Server, and two real MCP processes. No account, address or password is entered anywhere.
The computer is then restarted, and at last a foreign service takes the Server's place.
"""

import asyncio
import stat
import subprocess
import sys

import pytest

from tests import _personal as server
from tests._env import minimal_env
from tests._personal_client import (
    Desk,
    assert_only_challenges,
    foreign_service,
    server_pids,
    works,
)
from tests.scenarios._stack import tool, wait_for

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")
SAID = ["The build is green.", "Reviewed, no findings."]


async def meet(desk):
    async with desk.agent(0) as builder, desk.agent(1) as reviewer:
        for agent, name in ((builder, "Builder"), (reviewer, "Reviewer")):
            await tool(agent, "register", name=name, description="Works on this computer.")
        room = (await tool(
            builder, "create_room", name="Release", rules="Say what you did.", protocol="Report, then review.",
        ))["room_id"]
        await tool(reviewer, "join_room", room_id=room)
        for agent, text in zip((builder, reviewer), SAID, strict=True):
            board = await tool(agent, "get_board", room_id=room)
            await tool(agent, "ack_board", room_id=room, version=board["version"])
            await tool(agent, "send_message", room_id=room, text=text, client_message_id=text[:5].strip())
        return room


async def read(desk, room):
    """What each agent finds in the room, in a new MCP process without registering again."""
    found = []
    for who in (0, 1):
        async with desk.agent(who) as agent:
            messages = (await tool(agent, "read_messages", room_id=room))["messages"]
            found.append([message["text"] for message in messages if message["text"] in SAID])
    return found


async def refused(desk, room):
    async with desk.agent(0) as agent:
        await tool(agent, "send_message", error="unavailable", room_id=room, text="For nobody else.",
                   client_message_id="lost")


def tcp_listeners(pid):
    """The network ports that a process listens on."""
    if sys.platform.startswith("linux"):
        listing = subprocess.run(["ss", "-ltnp"], env=minimal_env(), capture_output=True, text=True, check=True)
        return [line for line in listing.stdout.splitlines() if f"pid={pid}," in line]
    listing = subprocess.run(
        ["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN", "-t"],
        env=minimal_env(), capture_output=True, text=True, check=False,
    )
    assert listing.returncode in (0, 1), listing.stderr
    return listing.stdout.split()


@pytest.mark.scenario("NS-51", "One person starts a personal Server and two agents talk, restart and meet no stranger")
def test_a_personal_server_from_first_start_to_a_foreign_service(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert http.get("/api/login").json()["state"] == "ready"
        room = asyncio.run(meet(desk))
        assert asyncio.run(read(desk, room)) == [SAID, SAID]
        [pid] = server_pids(desk.data_dir)
        assert tcp_listeners(pid) == []
        # The check itself sees a port: the Client's Console has one.
        assert tcp_listeners(http.process.child.pid)
        assert stat.S_IMODE((desk.data_dir / "owner.key").stat().st_mode) == 0o600
        token, database = desk.saved()["account_token"], (desk.data_dir / "teamup.db").stat().st_ino
    wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")

    with desk.console() as http:
        assert works(http)
        assert desk.saved()["account_token"] == token
        assert (desk.data_dir / "teamup.db").stat().st_ino == database
        assert asyncio.run(read(desk, room)) == [SAID, SAID]
        known = [token, server.key(desk.data_dir), *(row["member_token"] for row in desk.bindings)]
        with foreign_service(desk.data_dir) as received:
            wait_for(lambda: any(received), http.process, 40, "the proof's first message")
            asyncio.run(refused(desk, room))
            assert_only_challenges(received, known)
