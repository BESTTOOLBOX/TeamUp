"""Real Clients on their personal Server (docs/modules/personal-server.md, #574)."""

import asyncio
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import closing

import httpx
import pytest
from teamup_client import settings
from teamup_client.ipc import ClientError

from tests import _personal as server
from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._personal_client import (
    BOTH,
    LAUNCH,
    Desk,
    assert_only_challenges,
    eventually,
    foreign_service,
    heard,
    register,
    server_pids,
    talk,
    works,
)
from tests.scenarios._stack import wait_for

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")


def test_a_first_start_signs_in_and_a_restart_keeps_everything(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert http.get("/api/login").json()["state"] == "ready"
        assert works(http)
        assert http.get("/api/destination").json()["destination"] == {"transport": "personal"}
        access = http.get("/api/access").json()
        assert access["server_socket"] == str(desk.data_dir.resolve() / "server.sock")
        token = desk.saved()["account_token"]
        room = talk(desk)
        assert heard(desk, 0, room) == heard(desk, 1, room) == BOTH
        assert [stat.S_IMODE(path.stat().st_mode) for path in (
            desk.data_dir, desk.data_dir / "owner.key", desk.data_dir / "server.sock",
            desk.profile, desk.home / "client.sock.personal-server.log",
        )] == [0o700, 0o600, 0o600, 0o600, 0o600]
        # Nothing of it listens on the network, and no secret is in a log.
        [pid] = server_pids(desk.data_dir)
        secrets_ = [token, server.key(desk.data_dir)]
        logs = http.process.text() + (desk.home / "client.sock.personal-server.log").read_text()
        assert not any(secret in logs for secret in secrets_)
    # The Server ends with its Client.
    wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")
    assert not (desk.data_dir / "server.sock").exists()
    with desk.console() as http:
        assert works(http)
        assert desk.saved()["account_token"] == token
        assert server_pids(desk.data_dir) != [pid]
        assert heard(desk, 1, room) == BOTH


def test_a_browser_console_offers_no_admin(ws):
    desk = Desk(ws)
    with desk.console("--console") as http:
        assert works(http)
        assert http.get("/api/access").json() == {}


def test_a_session_that_the_server_ended_asks_for_no_sign_in(ws):
    """No Console of a personal Server can sign in again, so none may ask for it."""
    desk = Desk(ws)
    with desk.console(None) as http:
        assert works(http)
        with closing(sqlite3.connect(desk.data_dir / "teamup.db")) as database:
            database.execute("UPDATE account_sessions SET expires_at = 0")
            database.commit()
        ended = time.monotonic() + 10  # A Console that checks its account does so every 4 seconds.
        while time.monotonic() < ended:
            http.get("/api/workspace")
            assert http.get("/api/login").json()["state"] == "ready"
            time.sleep(0.5)


def test_a_killed_server_comes_back_with_the_same_session(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert works(http)
        room, token = talk(desk), desk.saved()["account_token"]
        for _ in range(2):
            [pid] = server_pids(desk.data_dir)
            os.kill(pid, signal.SIGKILL)
            wait_for(lambda old=pid: server_pids(desk.data_dir) not in ([], [old]), http.process, 30, "a new Server")
            assert eventually(http.process, lambda: heard(desk, 0, room), "the messages") == BOTH
            assert works(http)
        assert desk.saved()["account_token"] == token


def test_a_killed_client_leaves_no_server(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert len(server_pids(desk.data_dir)) == 1
        http.process.kill()
        wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")


def test_two_clients_at_once_share_one_server_and_the_last_one_keeps_it(ws):
    first, second = Desk(ws, "first"), Desk(ws, "second")
    processes = [first.spawn(), second.spawn()]
    for process in processes:
        wait_for(lambda p=process: LAUNCH.search(p.text()), process, PROCESS_START_TIMEOUT, "the Console")
    wait_for(lambda: len(server_pids(first.data_dir)) == 1, timeout=10, what="one Server")
    room = talk(first)
    register(second, 0, "Third")
    second.ask(0, "join_room", room_id=room)
    # Either Client may lose its Server below, so both agents must be allowed to read.
    second.ask(0, "ack_board", room_id=room, version=second.ask(0, "get_board", room_id=room)["version"])
    second.ask(0, "send_message", room_id=room, text="Hello from three", client_message_id="m3")
    # The Server ends with the Client that started it, and the other one starts the next.
    [pid] = server_pids(first.data_dir)
    parent = subprocess.run(["ps", "-o", "ppid=", "-p", str(pid)], env=minimal_env(), capture_output=True, text=True, check=True)
    starter, other = processes if int(parent.stdout) == processes[0].child.pid else processes[::-1]
    starter.stop()
    # History starts when a member joins, so the third agent reads its own message only.
    desk, expected = (first, [*BOTH, "Hello from three"]) if other is processes[0] else (second, ["Hello from three"])
    assert eventually(other, lambda: heard(desk, 0, room), "the messages") == expected
    assert len(server_pids(first.data_dir)) == 1


def test_prepare_for_update_waits_for_a_server_that_outlives_the_console(ws):
    """The Client's Console closes first. The package may be replaced only after the Server has ended too."""
    desk, stopped = Desk(ws), []
    with desk.console() as http:
        [pid] = server_pids(desk.data_dir)
        os.kill(pid, signal.SIGSTOP)  # It cannot end yet.
        try:
            waiting = threading.Thread(
                target=lambda: stopped.append(asyncio.run(settings._stop_personal(str(desk.profile)))), daemon=True,
            )
            waiting.start()

            def closed():
                try:
                    http.get("/api/destination")
                except httpx.TransportError:
                    return True
                return False

            wait_for(closed, timeout=20, what="the Console's end")
            time.sleep(1)  # Ten more looks at the endpoint.
            assert (stopped, server_pids(desk.data_dir)) == ([], [pid])
        finally:
            os.kill(pid, signal.SIGCONT)
        waiting.join(40)
        assert (stopped, server_pids(desk.data_dir)) == ([True], [])


def ended(process):
    wait_for(lambda: process.returncode() is not None, timeout=40, what="the Client's end")
    return process.returncode()


def test_a_first_start_with_a_refused_folder_ends_with_its_own_status(ws):
    desk = Desk(ws)
    desk.data_dir.mkdir(0o755)
    desk.data_dir.chmod(0o755)
    assert ended(desk.spawn()) == 90
    assert "account_token" not in desk.saved()
    assert list(desk.data_dir.iterdir()) == []


def test_a_running_client_reports_why_its_server_cannot_be_used(ws):
    """The Console reads it while the outage lasts, also after a saved session."""
    desk = Desk(ws)
    with desk.console():
        pass
    desk.data_dir.chmod(0o755)
    with desk.console() as http:
        def answer():
            return http.get("/api/destination").json()

        broken = {"destination": {"transport": "personal"}, "failure": "personal_data_not_private"}
        wait_for(lambda: answer() == broken, http.process, 20, "the reason")
        desk.data_dir.chmod(0o700)
        wait_for(lambda: answer() == {"destination": {"transport": "personal"}}, http.process, 60, "its end")


def test_a_copy_of_the_folder_is_restored_as_the_quickstart_says(ws):
    """No `reconcile-restore` and no new sign-in: the agents go on in the rooms of the copy."""
    desk = Desk(ws)
    copy, old = ws.path("copy"), ws.path("personal-old")
    with desk.console():
        room = talk(desk)
    shutil.copytree(desk.data_dir, copy, ignore=shutil.ignore_patterns("owner.key"))
    with desk.console() as http:
        desk.ask(0, "send_message", room_id=room, text="Hello after the copy", client_message_id="later")
        # The Client ends without a chance to close the database, so its sidecars stay.
        for pid in (*server_pids(desk.data_dir), http.process.child.pid):
            os.kill(pid, signal.SIGKILL)
    assert (desk.data_dir / "teamup.db-wal").stat().st_size > 0
    desk.data_dir.rename(old)
    shutil.copytree(copy, desk.data_dir)
    subprocess.run(["chmod", "-R", "go=", str(desk.data_dir)], check=True, env=minimal_env())
    with desk.console() as http:
        assert works(http)
        assert heard(desk, 1, room) == BOTH
        desk.ask(0, "send_message", room_id=room, text="Hello again", client_message_id="again")
        assert heard(desk, 1, room) == [*BOTH, "Hello again"]
    assert (desk.data_dir / "owner.key").read_text() != (old / "owner.key").read_text()


@pytest.mark.parametrize("answer", ["nothing", "wrong key"])
def test_a_first_start_at_a_foreign_service_gives_it_nothing(ws, answer):
    desk = Desk(ws)
    desk.data_dir.mkdir(0o700)
    (desk.data_dir / "owner.key").write_text(key := server.nonce())
    (desk.data_dir / "owner.key").chmod(0o600)

    def wrong(body):
        nonce = server.nonce()
        return {"server_nonce": nonce, "server_proof": server.proof(
            server.nonce(), server.SERVER_LABEL, body["client_nonce"], nonce,
        )}

    with foreign_service(desk.data_dir, wrong if answer == "wrong key" else None) as received:
        assert ended(desk.spawn()) == 86
        assert_only_challenges(received, [key, *(row["member_token"] for row in desk.bindings)])
    assert "account_token" not in desk.saved()


def test_a_foreign_service_after_the_proof_gets_no_secret(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert works(http)
        room = talk(desk)
        known = [desk.saved()["account_token"], server.key(desk.data_dir)]
        known += [row["member_token"] for row in desk.bindings]
        with foreign_service(desk.data_dir) as received:
            wait_for(lambda: any(received), http.process, 40, "the proof's first message")
            with pytest.raises(ClientError):
                desk.ask(0, "send_message", room_id=room, text="Hello stranger", client_message_id="x")
            http.get("/api/workspace")
            assert_only_challenges(received, known)
        # The real Server returns as soon as the stranger is gone.
        assert eventually(http.process, lambda: heard(desk, 0, room), "the messages") == BOTH


def test_a_shared_profile_shows_the_password_form_and_leaves_the_personal_folder_alone(ws):
    personal = Desk(ws)
    with personal.console() as http:
        assert works(http)
    assert server_pids(personal.data_dir) == []  # A Client ends after its Server.
    key = personal.data_dir / "owner.key"
    # A file that cannot be opened: a read of it would fail the start.
    key.chmod(0)
    before = sorted((entry.name, entry.stat().st_mtime_ns) for entry in personal.data_dir.iterdir())
    received = []
    with socket.create_server(("127.0.0.1", 0)) as loopback:
        loopback.settimeout(0.5)
        shared = Desk(ws, "shared", server_url=f"http://127.0.0.1:{loopback.getsockname()[1]}")
        with shared.console() as http:
            assert http.get("/api/login").json()["state"] == "sign_in_required"
            assert http.get("/api/workspace").status_code != 200
            try:
                peer, _ = loopback.accept()
                with peer:
                    peer.settimeout(1)
                    received.append(peer.recv(65536))
            except TimeoutError:
                pass
    assert b"personal" not in b"".join(received) and b"Bearer" not in b"".join(received)
    assert server_pids(personal.data_dir) == []
    assert before == sorted((entry.name, entry.stat().st_mtime_ns) for entry in personal.data_dir.iterdir())


def test_one_shot_commands_use_a_running_server_and_start_none(ws):
    desk = Desk(ws)
    with desk.console() as http:
        assert works(http)
        member = register(desk, 0, "Builder")
        contents = desk.profile.read_bytes()
        done = desk.command("members", "rename", member, "Builds things")
        assert done.returncode == 0, done.stderr
        found = desk.ask(0, "find_members", q="Builds things")
        assert member in json.dumps(found)
        assert desk.profile.read_bytes() == contents
    wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")
    assert desk.command("members", "rename", member, "Again").returncode != 0
    assert server_pids(desk.data_dir) == []
