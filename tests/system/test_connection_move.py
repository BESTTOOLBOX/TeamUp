"""Change a Workspace's connection in place, through published entry points (#577).

The contract is docs/modules/client-console.md, "Changing a Workspace's connection".
"""

import asyncio
import json
import os
import shutil
import sqlite3
import sys
from contextlib import closing
from uuid import uuid4

import pytest

from tests.scenarios._connection_move import (
    Stand,
    answer,
    eventually,
    frozen,
    keys_of,
    kill,
    login,
    roster,
)
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._ssh_fixture import SSHFixture
from tests.scenarios._stack import (
    Api,
    Server,
    Workspace,
    allow,
    new_secret,
    wait_for,
    wake_prompts,
)

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the desktops that change a connection run the Client on POSIX"
)
REDEEM = b"POST /v1/auth/transport-ticket/redeem"
IDENTITY = b"GET /v1/server-identity"


@pytest.fixture
def stand(ws):
    stand = Stand(ws)
    yield stand
    stand.close()


@pytest.fixture
def elsewhere():
    workspace = Workspace()
    yield workspace
    workspace.close()


def run(scenario):
    asyncio.run(asyncio.wait_for(scenario(), allow(180)))


async def in_thread(call, *args, **values):
    return await asyncio.to_thread(call, *args, **values)


async def ready_room(agent):
    room = (await agent("create_room", name="Moving room"))["room_id"]
    board = await agent("get_board", room_id=room)
    await agent("ack_board", room_id=room, version=board["version"])
    return room


async def say(agent, room, text, **more):
    await agent("send_message", room_id=room, text=text, client_message_id=str(uuid4()), **more)


async def texts(agent, room):
    return [m["text"] for m in (await agent("read_messages", room_id=room))["messages"]]


async def registered(desk):
    """A signed-in Workspace with one member, whose agent has ended."""
    async with desk.harness.running() as harness, desk.session(claude=harness) as agent:
        await agent("register", name="Reviewer", description="Reviews")


def signed_in(stand):
    stand.desk.start().sign_in()
    asyncio.run(registered(stand.desk))
    return stand.desk, stand.desk.config_path.read_bytes()


@pytest.mark.parametrize("source", ["ssh", "openssh", "http"])
def test_a_move_and_the_way_back_keep_every_identity_and_a_running_agent(ws, source):
    if source == "openssh":  # The packaged program over a real OpenSSH server.
        source, stand = "ssh", Stand(ws, ssh=SSHFixture)
    else:
        stand = Stand(ws, source=source)
    desk, https = stand.desk, stand.https
    desk.start().sign_in()

    async def scenario():
        async with desk.harness.running() as harness, desk.session(claude=harness) as agent:
            member = (await agent("register", name="Reviewer", description="Reviews"))["member_id"]
            room = await ready_room(agent)
            await desk.owner("wake", desk.name, harness.session_id, f"--room={room}")
            with closing(Api(stand.server.url, trust_env=False)) as api:
                other = api.enroll(login(stand.server, "ada", stand.password), "Lead")
                api.join(other, room)
                api.read_and_ack_board(other, room)

                async def woken(text):
                    """The Client reaches the session through its long-lived attachment."""
                    api.send(other, room, text, mention=member)
                    await in_thread(
                        wait_for, lambda: wake_prompts(harness, text), None, 60, "the wake",
                    )

                await say(agent, room, "at first")
                await woken("mention at first")
                before, keys, original = await desk.report(), desk.ledger(), desk.profile
                assert before and keys
                held = roster(stand.server)
                # The agent, the peer and the Server's own system member.
                assert held["members"] == 3 and held["displaced"] == 0
                assert sorted(held["bindings"]) == sorted([(member, 1, 1), (other.member_id, 1, 1)])

                for way, expected in (("move", "https"), ("return", source)):
                    changed = await in_thread(stand.move if way == "move" else lambda: desk.change("return"))
                    assert (changed["state"], changed["provider"]) == ("changed", expected)
                    # Its lock is free already; the process itself ends a moment later.
                    await in_thread(desk.stopped)
                    await in_thread(desk.reopen)
                    assert await desk.report() == before
                    now = desk.ledger()
                    assert {name: now[name] for name in keys if keys[name]} == {
                        name: found for name, found in keys.items() if found
                    }
                    assert keys_of(now) <= keys_of(keys)  # An empty table may fill meanwhile.
                    await eventually(lambda text=f"after {way}": say(agent, room, text))
                    # No new registration, no approval, and the same attachment process.
                    await woken(f"mention after {way}")
                    assert roster(stand.server) == held
                    if way == "move":
                        assert https.saw(f"/v1/rooms/{room}")
                        assert desk.profile["expected_server"]["confirmed"] is True

                said = await texts(agent, room)
                assert [said.count(text) for text in ("at first", "after move", "after return")] == [1, 1, 1]
                now = desk.profile
                for profile in (now, original):
                    del profile["account_token"]
                assert now == original
                members = await agent("binding_status")
                assert member in json.dumps(members)

    try:
        run(scenario)
    finally:
        stand.close()


# The new address is not proven ---------------------------------------------------------


def restored_copy(stand, folder):
    copy = folder.path("server.db")
    with closing(sqlite3.connect(stand.server.db)) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    shutil.copymode(stand.server.db, copy)
    return Server(folder, {}, db=copy).start()


def same_username(stand, folder):
    other = Server(folder, {})
    account_cli(other, "create", "ada", password=stand.password)
    return other.start()


@pytest.mark.parametrize("impostor", [restored_copy, same_username])
def test_another_server_gets_no_credential_and_changes_nothing(stand, elsewhere, impostor):
    desk, before = signed_in(stand)
    wrong = stand.another_https(impostor(stand, elsewhere).port)
    assert stand.move(wrong) == {"error": "server_identity_mismatch"}
    assert wrong.sent and not wrong.saw(*desk.secrets())
    assert desk.config_path.read_bytes() == before
    assert desk.running() and desk.accepting()


def test_an_older_server_is_refused_before_anything_is_sent(stand):
    desk, before = signed_in(stand)
    stand.https.without_identity = True
    assert stand.move() == {"error": "migration_unsupported"}
    assert not stand.https.saw(*desk.secrets(), "transport-ticket")
    assert desk.config_path.read_bytes() == before and desk.running()


def test_a_source_that_cannot_prove_changes_nothing(stand):
    desk, before = signed_in(stand)
    desk.forward_to("authentication_failed")
    assert stand.move() == {"error": "source_unavailable"}
    desk.forward_to(stand.server.port)
    good = desk.token
    desk.edit(account_token=new_secret())
    assert stand.move() == {"error": "sign_in_required"}
    desk.edit(account_token=None)
    assert stand.move() == {"error": "sign_in_required"}
    desk.edit(account_token=good)
    assert json.loads(before) == desk.profile and desk.running()


# Interruptions --------------------------------------------------------------------------


@pytest.mark.parametrize("needle", [b"GET /v1/version", REDEEM])
def test_a_helper_killed_before_the_commit_changes_nothing(stand, needle):
    desk, before = signed_in(stand)
    stand.https.hold(needle)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(30))
    kill(helper)
    stand.https.let_go()
    assert desk.config_path.read_bytes() == before and desk.running()
    assert desk.change("resume")["state"] == "unchanged"
    assert stand.move()["state"] == "changed"  # Nothing is left that blocks another try.


def test_a_helper_killed_while_it_waits_for_the_client_leaves_the_old_connection(stand):
    desk, before = signed_in(stand)
    request = desk.socket_path.with_name("client.sock.stop")
    with frozen(desk.proc):
        helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
        wait_for(request.exists, None, 40, "the stop request")
        kill(helper)
    desk.stopped()
    assert desk.config_path.read_bytes() == before
    assert desk.change("resume")["state"] == "unchanged"
    desk.reopen()


def committed(desk):
    return "expected_server" in desk.profile


@pytest.mark.parametrize("reachable", [True, False])
def test_a_helper_killed_after_the_commit_is_settled_by_resume(stand, reachable):
    desk, before = signed_in(stand)
    # The first identity is read before the commit, the second is the check after it.
    stand.https.hold(IDENTITY, skip=1)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40))
    assert committed(desk) and desk.profile["expected_server"]["confirmed"] is False
    kill(helper)
    if not reachable:
        stand.https.cut()
    stand.https.let_go()
    settled = desk.change("resume")
    if reachable:
        assert (settled["state"], settled["provider"]) == ("changed", "https")
        assert desk.profile["expected_server"]["confirmed"] is True
    else:
        assert (settled["state"], settled["provider"]) == ("rolled_back", "ssh")
        assert desk.profile == json.loads(before)
    assert desk.change("resume")["state"] == "unchanged"  # Repeatable.
    desk.reopen()


def test_a_connection_lost_right_after_the_commit_is_rolled_back(stand):
    desk, before = signed_in(stand)
    stand.https.hold(IDENTITY, skip=1)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40)) and committed(desk)
    stand.https.cut()
    stand.https.let_go()
    assert answer(helper) == {"error": "migration_rolled_back", "stopped": True}
    assert desk.config_path.read_bytes() == before
    desk.reopen()


def test_a_client_killed_at_any_step_does_not_stop_a_move(stand):
    desk, _ = signed_in(stand)
    stand.https.hold(REDEEM)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40))
    desk.power_off()
    stand.https.let_go()
    assert answer(helper)["state"] == "changed"
    desk.start().sign_in()
    desk.power_off()
    assert desk.change("return")["state"] == "changed"
    desk.start().sign_in()


# Two things at once ------------------------------------------------------------------------


def test_a_second_change_is_refused_while_one_runs(stand):
    desk, _ = signed_in(stand)
    stand.https.hold(REDEEM)
    first = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40))
    assert stand.move() == {"error": "change_in_progress"}
    waiting = desk.helper("resume")  # It waits for the final state instead.
    stand.https.let_go()
    assert answer(first)["state"] == "changed"
    assert answer(waiting) | {"fields": None} == {
        "state": "unchanged", "provider": "https", "fields": None,
    }


def test_a_sign_in_that_finishes_during_a_move_is_kept(stand):
    desk, _ = signed_in(stand)
    desk.stop()
    desk.start()  # It waits for the password, with a saved login that still works.
    old = desk.token
    stand.https.hold(REDEEM)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40))
    assert desk.try_sign_in().status_code == 200
    new = desk.token
    assert new != old
    stand.https.let_go()
    assert answer(helper) == {"error": "profile_changed", "stopped": True}
    assert not committed(desk) and desk.token == new
    desk.reopen()


def test_the_stop_request_is_repeated_until_the_client_is_gone(stand):
    """A Client that something starts while the helper waits removes the request it finds."""
    desk, _ = signed_in(stand)
    request = desk.socket_path.with_name("client.sock.stop")
    with frozen(desk.proc):
        helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
        for _ in range(2):
            wait_for(request.exists, None, 40, "the stop request")
            request.unlink()
        wait_for(request.exists, None, 40, "the repeated stop request")
    assert answer(helper)["state"] == "changed"
    desk.stopped()
    assert not request.exists()


def test_a_stop_request_left_behind_does_not_stop_the_next_client(stand):
    request = stand.desk.socket_path.with_name("client.sock.stop")
    request.touch(mode=0o600)
    stand.desk.start().sign_in()
    # A running Client looks for a request every half second.
    asyncio.run(asyncio.sleep(2))
    assert stand.desk.running() and not request.exists()


@pytest.mark.skipif(getattr(os, "geteuid", int)() == 0, reason="root writes to any folder")
def test_a_confirmation_that_cannot_be_written_is_finished_by_resume(stand):
    desk, _ = signed_in(stand)
    stand.https.hold(IDENTITY, skip=1)
    helper = desk.helper("move", url=stand.https.url, ca_file=str(stand.ca_file))
    assert stand.https.held.wait(allow(40)) and committed(desk)
    desk.directory.chmod(0o500)
    try:
        stand.https.let_go()
        assert answer(helper) == {"error": "unavailable", "stopped": True}
    finally:
        desk.directory.chmod(0o700)
    settled = desk.change("resume")
    assert (settled["state"], settled["provider"]) == ("changed", "https")
    assert desk.profile["expected_server"]["confirmed"] is True


# The way back ----------------------------------------------------------------------------------


def test_going_back_when_https_is_down_drops_the_saved_login(stand):
    desk, before = signed_in(stand)
    assert stand.move()["state"] == "changed"
    stand.https.cut()
    assert desk.change("return")["state"] == "changed"
    expected = json.loads(before)
    del expected["account_token"]
    assert desk.profile == expected
    desk.start().sign_in()


def test_a_connection_without_host_verification_needs_a_ticket_to_go_back(ws):
    stand = Stand(ws, source="http")
    try:
        desk = stand.desk.start().sign_in()
        assert stand.move()["state"] == "changed"
        moved = desk.config_path.read_bytes()
        stand.https.cut()
        assert desk.change("return") == {"error": "proof_unavailable"}
        assert desk.config_path.read_bytes() == moved
    finally:
        stand.close()


def test_going_back_without_a_ticket_still_refuses_another_server(stand, elsewhere):
    desk, _ = signed_in(stand)
    assert stand.move()["state"] == "changed"
    desk.reopen()
    moved = desk.config_path.read_bytes()
    stand.https.cut()  # No ticket, so the identity is the only protection.
    desk.forward_to(same_username(stand, elsewhere).port)
    assert desk.change("return") == {"error": "server_identity_mismatch"}
    assert desk.config_path.read_bytes() == moved and desk.running()


def test_going_back_refuses_another_server_and_another_account(stand, elsewhere):
    desk, _ = signed_in(stand)
    assert stand.move()["state"] == "changed"
    desk.reopen()
    moved = desk.config_path.read_bytes()
    desk.forward_to(same_username(stand, elsewhere).port)
    assert desk.change("return") == {"error": "server_identity_mismatch"}
    desk.forward_to(stand.server.port)
    account_cli(stand.server, "create", "grace", password=stand.password)
    desk.edit(account_token=login(stand.server, "grace", stand.password))
    assert desk.change("return") == {"error": "account_mismatch"}
    assert json.loads(moved)["expected_server"] == desk.profile["expected_server"]
    assert desk.running()


# While HTTPS is in use ----------------------------------------------------------------------------


def test_a_changed_profile_sends_nothing_to_another_server(stand, elsewhere):
    desk, _ = signed_in(stand)
    assert stand.move()["state"] == "changed"
    stand.https.target = same_username(stand, elsewhere).port
    stand.https.forget()
    desk.stop()
    desk.start()
    refused = desk.try_sign_in()
    assert refused.status_code >= 400
    desk.stop()
    assert stand.https.saw("/v1/server-identity") and not stand.https.saw(*desk.secrets())


def test_a_rolled_back_server_is_trusted_only_at_the_proven_address(stand):
    desk, _ = signed_in(stand)
    assert stand.move()["state"] == "changed"
    stand.https.without_identity = True
    desk.reopen()  # Its agents work on.
    desk.stop()
    other = stand.another_https(stand.server.port)
    other.without_identity = True
    desk.edit(server_url=other.url)
    desk.start()
    assert desk.try_sign_in().status_code >= 400
    desk.stop()
    assert other.sent and not other.saw(*desk.secrets())


# By hand (`server-moved`, #854) ------------------------------------------------------------------------


def test_server_moved_and_a_change_never_split_the_records(stand):
    desk, _ = signed_in(stand)
    label = json.loads(asyncio.run(desk.owner_after_stop("server-moved")))["server"]
    before = asyncio.run(sessions_after(desk))
    assert stand.move()["state"] == "changed"
    keys = desk.ledger()
    # The former address has no other records: refused, and nothing is copied.
    assert "no records of that Server address" in asyncio.run(desk.owner_refused("server-moved", "--from", label))
    assert desk.ledger() == keys
    assert asyncio.run(sessions_after(desk)) == before

    # A later edit by hand leaves the procedure and withholds the agents until the owner speaks.
    desk.stop()
    other = stand.another_https(stand.server.port)
    desk.edit(server_url=other.url)
    assert desk.change("return") == {"error": "connection_edited"}
    assert desk.change("connection")["change"] is None
    assert asyncio.run(sessions_after(desk)) != before
    member = next(iter(desk.secrets() - {desk.password, desk.install_key, desk.token}))
    desk.stop()
    assert not other.saw(member)
    listed = json.loads(asyncio.run(desk.owner_after_stop("server-moved")))["other_addresses"]
    (combined,) = [row["label"] for row in listed if "moved from" in (row["label"] or "")]
    asyncio.run(desk.owner_after_stop("server-moved", "--from", combined))
    assert asyncio.run(sessions_after(desk)) == before


async def sessions_after(desk):
    if not desk.running():
        await in_thread(lambda: desk.start().sign_in())
    return await desk.report()
