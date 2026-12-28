"""NS-50 changes a Workspace from OpenSSH to HTTPS and back while its agent works (#577)."""

import asyncio

import pytest

from tests.scenarios._connection_move import Stand, Traffic, keys_of, roster
from tests.scenarios._ssh_fixture import SSHFixture
from tests.scenarios._stack import allow


@pytest.mark.scenario("NS-50", "Change connection from SSH to HTTPS and back under a working agent")
def test_a_working_agent_keeps_its_place_through_a_move_and_the_way_back(ws):
    stand = Stand(ws, ssh=SSHFixture)
    desk = stand.desk

    async def run():
        async with desk.harness.running() as harness, desk.session(claude=harness) as agent:
            traffic = await Traffic(stand, harness, agent).open()
            try:
                sessions, keys, original = await desk.report(), keys_of(desk.ledger()), desk.profile
                held = roster(stand.server)
                assert sessions and keys
                async with traffic.flowing():
                    await traffic.progress()
                    for change, provider in ((stand.move, "https"), (lambda: desk.change("return"), "ssh")):
                        changed = await asyncio.to_thread(change)
                        assert (changed.get("state"), changed.get("provider")) == ("changed", provider)
                        stand.https.forget()
                        await asyncio.to_thread(desk.reopen)
                        await traffic.progress()
                        # The same members, sessions and approvals, on the connection just chosen.
                        assert await desk.report() == sessions
                        assert keys_of(desk.ledger()) <= keys
                        assert roster(stand.server) == held
                        assert bool(stand.https.saw(f"/v1/rooms/{traffic.room}")) == (provider == "https")
                await traffic.check(stops=2)
                now = desk.profile
                assert now.pop("account_token") != original.pop("account_token")
                assert now == original
            finally:
                traffic.close()

    try:
        desk.start().sign_in()
        asyncio.run(asyncio.wait_for(run(), allow(300)))
    finally:
        stand.close()
