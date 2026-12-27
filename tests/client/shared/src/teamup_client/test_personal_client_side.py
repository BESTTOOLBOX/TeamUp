"""The Client's side of a personal Server (docs/modules/personal-server.md, #574)."""

import asyncio
import json
import os
import socket
import sys
import time

import httpx
import pytest
from teamup_client import _login, _personal
from teamup_client._bindings import server_address
from teamup_client._config import ConfigError, read_config
from teamup_client._personal import PersonalServer, PersonalServerError
from teamup_client._upstream import connect
from teamup_client.ipc import ClientError

from tests import _personal as server

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")

TOKEN = server.nonce()


@pytest.fixture
def data_dir(socket_dir):
    path = socket_dir / "personal"
    path.mkdir(0o700)
    return path


def write_key(data_dir):
    key = server.nonce()
    (data_dir / "owner.key").write_text(key)
    (data_dir / "owner.key").chmod(0o600)
    return key


def write_profile(directory, **fields):
    path = directory / "client.json"
    path.write_text(json.dumps({"socket_path": str(directory / "client.sock"), "bindings": [], **fields}))
    path.chmod(0o600)
    return path


def answering(key, *, sessions=None, **changes):
    """A Server written from the contract, with ``changes`` to its challenge answer."""
    def answer(body):
        if "client_proof" in body:
            return sessions.pop(0)
        server_nonce = server.nonce()
        return {
            "server_nonce": server_nonce,
            "server_proof": server.proof(key, server.SERVER_LABEL, body["client_nonce"], server_nonce),
            **changes,
        }
    return answer


def in_an_hour(hours=8):
    return int(time.time()) + hours * 3600


# Profiles -------------------------------------------------------------------


def test_a_personal_profile_names_only_a_directory(socket_dir, data_dir):
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir)))
    assert config.personal_server == data_dir.resolve()
    assert config.destination == {"transport": "personal"}
    assert config.remember_scope is None
    assert config.destination_key == ("personal", str(data_dir.resolve()))


@pytest.mark.parametrize("fields", [
    {"server_url": "http://127.0.0.1:1"}, {"server_socket": "/tmp/s"}, {"ca_file": "ca.pem"},
    {"managed_ssh": {"host": "h", "remote_port": 1}}, {"enrollment_key": TOKEN},
])
def test_a_personal_profile_refuses_fields_of_a_shared_one(socket_dir, data_dir, fields):
    with pytest.raises(ConfigError):
        read_config(write_profile(socket_dir, personal_server=str(data_dir), **fields))


def test_a_profile_without_a_server_is_refused(socket_dir):
    with pytest.raises(ConfigError):
        read_config(write_profile(socket_dir))
    with pytest.raises(ConfigError):
        read_config(write_profile(socket_dir, personal_server="relative/path"))


def test_native_windows_refuses_the_profile(socket_dir, data_dir, monkeypatch):
    path = write_profile(socket_dir, personal_server=str(data_dir))
    data = json.loads(path.read_text())
    from teamup_client import _config

    monkeypatch.setattr(_config.sys, "platform", "win32")
    with pytest.raises(ConfigError, match="WSL"):
        _config._parse(path, data)


def test_each_directory_is_an_address_of_its_own(socket_dir, data_dir):
    first = server_address(read_config(write_profile(socket_dir, personal_server=str(data_dir))))
    link = socket_dir / "link"
    link.symlink_to(data_dir)
    same = server_address(read_config(write_profile(socket_dir, personal_server=str(link))))
    other = server_address(read_config(write_profile(socket_dir, personal_server=str(socket_dir / "other"))))
    shared = server_address(read_config(write_profile(
        socket_dir, server_url="http://localhost", server_socket=str(data_dir / "server.sock"),
    )))
    assert first.key == same.key
    assert len({first.key, other.key, shared.key}) == 3


def test_login_refuses_a_personal_profile_before_it_asks_for_a_password(socket_dir, data_dir, monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda _: pytest.fail("asked for a password"))
    with pytest.raises(ConfigError, match="no sign-in"):
        _login.login(write_profile(socket_dir, personal_server=str(data_dir)), "owner")


# The proof ------------------------------------------------------------------


@pytest.mark.parametrize("changes", [
    {"server_proof": server.nonce()}, {"server_proof": "x"}, {"server_nonce": 7}, {"extra": 1},
])
def test_a_listener_that_does_not_prove_itself_gets_one_nonce(data_dir, changes):
    key = write_key(data_dir)
    with (
        server.recording_listener(data_dir / "server.sock", answering(key, **changes)) as received,
        pytest.raises(PersonalServerError) as refusal,
    ):
        asyncio.run(PersonalServer(data_dir, TOKEN).prove())
    assert refusal.value.code == "personal_server_unproven"
    [request] = received
    body = json.loads(request.partition(b"\r\n\r\n")[2])
    assert set(body) == {"client_nonce"}
    assert TOKEN.encode() not in request and key.encode() not in request


def test_a_server_with_another_key_gets_no_proof(data_dir):
    write_key(data_dir)
    with (
        server.recording_listener(data_dir / "server.sock", answering(server.nonce())) as received,
        pytest.raises(PersonalServerError),
    ):
        asyncio.run(PersonalServer(data_dir, TOKEN).prove())
    assert len(received) == 1 and TOKEN.encode() not in received[0]


def test_a_repeated_answer_of_the_real_server_does_not_fit(data_dir):
    """What the Server once answered to this Client is of no use to another listener."""
    key = write_key(data_dir)
    recorded = []

    def answer(body):
        if "client_proof" in body:
            return {"access_token": TOKEN, "expires_at": in_an_hour()}
        if not recorded:
            recorded.append(answering(key)(body))
        return recorded[0]

    with server.recording_listener(data_dir / "server.sock", answer) as received:
        asyncio.run(PersonalServer(data_dir, TOKEN).prove())
        assert len(received) == 2
        with pytest.raises(PersonalServerError):
            asyncio.run(PersonalServer(data_dir, TOKEN).prove())
    assert len(received) == 3


def test_an_open_socket_or_key_sends_nothing(data_dir):
    key = write_key(data_dir)
    with server.recording_listener(data_dir / "server.sock", answering(key)) as received:
        (data_dir / "server.sock").chmod(0o666)
        with pytest.raises(PersonalServerError):
            asyncio.run(PersonalServer(data_dir, TOKEN).prove())
        (data_dir / "server.sock").chmod(0o600)
        (data_dir / "owner.key").chmod(0o644)
        with pytest.raises(PersonalServerError):
            asyncio.run(PersonalServer(data_dir, TOKEN).prove())
        (data_dir / "owner.key").chmod(0o600)
        data_dir.chmod(0o755)
        with pytest.raises(PersonalServerError):
            asyncio.run(PersonalServer(data_dir, TOKEN).prove())
        data_dir.chmod(0o700)
        assert received == []


def test_a_listener_of_another_user_gets_nothing(data_dir, monkeypatch):
    """The reported user ID is replaced: this machine has one OS user to test with."""
    key = write_key(data_dir)
    monkeypatch.setattr(_personal, "same_user", lambda _: False)
    with (
        server.recording_listener(data_dir / "server.sock", answering(key)) as received,
        pytest.raises(PersonalServerError),
    ):
        asyncio.run(PersonalServer(data_dir, TOKEN).prove())
    assert b"".join(received) == b""


def test_a_replaced_listener_gets_no_token(socket_dir, data_dir):
    """After the proof, another listener at the same path is a stranger again."""
    key = write_key(data_dir)
    path = data_dir / "server.sock"
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))

    async def scenario():
        session = {"access_token": TOKEN, "expires_at": in_an_hour()}
        with server.recording_listener(path, answering(key, sessions=[session])):
            async with connect(config) as upstream:
                await upstream.request("GET", "/auth/capabilities", TOKEN)
                os.rename(path, data_dir / "proven.sock")
                with server.recording_listener(path) as received:
                    with pytest.raises(ClientError) as refusal:
                        await upstream.request("GET", "/auth/capabilities", TOKEN)
                    assert refusal.value.code == "unavailable"
                    assert received == []
                os.rename(data_dir / "proven.sock", path)

    asyncio.run(scenario())


def test_a_listener_replaced_during_the_connect_gets_no_token(socket_dir, data_dir, monkeypatch):
    key = write_key(data_dir)
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))

    async def scenario():
        session = {"access_token": TOKEN, "expires_at": in_an_hour()}
        with server.recording_listener(
            data_dir / "server.sock", answering(key, sessions=[session])
        ) as received:
            async with connect(config) as upstream:
                proven = len(received)
                # The request's own check passes. The one on the new connection does not.
                monkeypatch.setattr(upstream, "_transport_ready", lambda: True)
                monkeypatch.setattr(upstream._personal, "available", lambda: False)
                with pytest.raises(ClientError):
                    await upstream.request("GET", "/auth/capabilities", TOKEN)
                await asyncio.sleep(0.05)
                assert b"".join(received[proven:]) == b""

    asyncio.run(scenario())


def test_the_session_deadline_moves_before_the_request_after_a_sleep(socket_dir, data_dir, monkeypatch):
    key = write_key(data_dir)
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))
    now = time.time()

    async def scenario():
        sessions = [
            {"access_token": TOKEN, "expires_at": int(now) + 8 * 3600},
            {"access_token": TOKEN, "expires_at": int(now) + 17 * 3600},
        ]
        with server.recording_listener(data_dir / "server.sock", answering(key, sessions=sessions)) as received:
            async with connect(config) as upstream:
                await upstream.request("GET", "/auth/capabilities", TOKEN)
                assert len(received) == 3  # Two for the proof.
                monkeypatch.setattr(_personal.time, "time", lambda: now + 9 * 3600)
                await asyncio.gather(*(
                    upstream.request("GET", "/auth/capabilities", TOKEN) for _ in range(5)
                ))
        lines = [request.split(b" HTTP")[0] for request in received[3:]]
        assert lines == [
            b"POST /v1/personal/challenge", b"POST /v1/personal/session",
            *[b"GET /v1/auth/capabilities"] * 5,
        ]

    asyncio.run(scenario())


def test_a_command_never_takes_another_session(socket_dir, data_dir):
    """Another database answers with another token. What the profile holds is not for it."""
    key = write_key(data_dir)
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))

    async def scenario():
        session = {"access_token": server.nonce(), "expires_at": in_an_hour()}
        with server.recording_listener(data_dir / "server.sock", answering(key, sessions=[session])):
            with pytest.raises(ClientError) as refusal:
                async with connect(config):
                    pass
            assert refusal.value.code == "unauthorized"

    asyncio.run(scenario())


def test_a_command_without_a_server_is_unavailable(socket_dir, data_dir):
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))

    async def scenario():
        with pytest.raises(ClientError) as refusal:
            async with connect(config):
                pass
        assert refusal.value.code == "unavailable"

    asyncio.run(scenario())


def test_a_shared_loopback_profile_never_reaches_the_personal_code(socket_dir, data_dir, monkeypatch):
    """Its Server gets the ordinary request, and the key file is not opened."""
    write_key(data_dir)
    monkeypatch.setattr(
        _personal.PersonalServer, "__init__", lambda *_, **__: pytest.fail("used the personal proof"),
    )
    config = read_config(write_profile(socket_dir, server_url="http://127.0.0.1:9", account_token=TOKEN))
    assert config.destination["transport"] == "http"

    async def scenario():
        async with connect(config) as upstream:
            with pytest.raises(ClientError):
                await upstream.request("GET", "/version")

    asyncio.run(scenario())
    assert httpx.URL(config.server_url).host == "127.0.0.1"


# The lease ------------------------------------------------------------------


def fake_server(directory, body):
    """An executable in place of ``teamup-server``."""
    script = directory / "fake_server.py"
    script.write_text(f"import os, sys\n{body}\n")
    path = directory / "teamup-server"
    # Not a direct shebang: the path of this Python may hold a space.
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n')
    path.chmod(0o700)
    return path


def test_a_refused_start_is_not_repeated(socket_dir, data_dir, monkeypatch):
    program = fake_server(socket_dir, f"open({str(socket_dir / 'starts')!r}, 'a').write('x'); sys.exit(2)")
    monkeypatch.setattr(_personal, "server_command", lambda: program)

    async def scenario():
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            assert await personal.signed_in(10) is None
            assert personal.error == "personal_server_refused"
            await asyncio.sleep(1.2)
            assert (socket_dir / "starts").read_text() == "x"

    asyncio.run(scenario())


def test_a_refusal_counts_although_a_stranger_failed_the_proof_first(socket_dir, data_dir, monkeypatch):
    write_key(data_dir)
    starts = socket_dir / "starts"
    program = fake_server(socket_dir, f"import time; open({str(starts)!r}, 'a').write('x'); time.sleep(1); sys.exit(2)")
    monkeypatch.setattr(_personal, "server_command", lambda: program)

    async def scenario():
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            await personal.signed_in(10)
            assert personal.error == "personal_server_refused"
            await asyncio.sleep(1.2)
            assert starts.read_text() == "x"

    with server.recording_listener(data_dir / "server.sock", lambda body: {"server_nonce": "wrong"}):
        asyncio.run(scenario())


@pytest.mark.parametrize("steady_seconds, repeats", [(5, False), (0, True)])
def test_a_server_that_ends_right_after_its_proof_is_started_ever_less_often(
    data_dir, monkeypatch, steady_seconds, repeats
):
    monkeypatch.setattr(_personal, "_STEADY_SECONDS", steady_seconds)
    starts = []

    class Crashing(PersonalServer):
        async def _start(self):
            starts.append(time.monotonic())

        async def _reach(self, process):
            pass

        async def _watch(self, process):
            raise PersonalServerError(_personal.UNAVAILABLE)

    async def scenario():
        async with Crashing(data_dir, None):
            await asyncio.sleep(3.2)

    asyncio.run(scenario())
    # Half a second, one, two, four; or half a second each time.
    assert (len(starts) > 4) is repeats, len(starts)


def test_a_busy_listener_does_not_stop_the_client(socket_dir, data_dir, monkeypatch):
    """The probe of a shared Server returns at once, also while its queue is full."""
    personal = PersonalServer(data_dir, None)
    longest = []

    class Busy(socket.socket):
        def connect(self, path):
            if self.gettimeout() != 0:
                time.sleep(self.gettimeout())
                raise TimeoutError
            longest.append(path)
            raise BlockingIOError

    monkeypatch.setattr(_personal.socket, "socket", Busy)
    monkeypatch.setattr(personal, "available", lambda: not longest)

    async def scenario():
        with pytest.raises(PersonalServerError) as ended:
            await asyncio.wait_for(personal._watch(None), 5)
        assert ended.value.code == "personal_server_unavailable"

    asyncio.run(scenario())
    assert longest == [str(data_dir / "server.sock")]


def test_the_server_gets_no_enrollment_keys_and_no_update_runner(socket_dir, data_dir, monkeypatch):
    seen = socket_dir / "seen"
    program = fake_server(socket_dir, (
        f"open({str(seen)!r}, 'w').write(repr(sorted(n for n in os.environ if n.startswith('TEAMUP_'))))\nsys.exit(2)"
    ))
    monkeypatch.setattr(_personal, "server_command", lambda: program)
    monkeypatch.setenv("TEAMUP_ENROLLMENT_KEYS", "{}")
    monkeypatch.setenv("TEAMUP_SERVER_UPDATE_SOCKET", "/nowhere")

    async def scenario():
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            await personal.signed_in(10)

    asyncio.run(scenario())
    assert "ENROLLMENT_KEYS" not in seen.read_text() and "UPDATE_SOCKET" not in seen.read_text()
