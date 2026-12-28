"""The Client's side of a personal Server (docs/modules/personal-server.md, #574)."""

import asyncio
import json
import os
import socket
import sys
import time
from contextlib import suppress
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _config, _connection_move, _login, _personal
from teamup_client._bindings import BindingManager, server_address, server_moved
from teamup_client._config import ConfigError, read_config
from teamup_client._notices import open_store
from teamup_client._personal import PersonalServer, PersonalServerError
from teamup_client._server_address import rooms_profile
from teamup_client._upstream import connect
from teamup_client.communication import ProviderError
from teamup_client.ipc import ClientError
from test_credential_servers import IDENTITY, MEMBER, REF, Server, not_retired

from tests import _personal as server
from tests._private import private_data_dir

needs_personal_server = pytest.mark.skipif(
    sys.platform == "win32", reason="Native Windows has no personal profile, Server or Unix socket"
)

TOKEN, INSTALLER = server.nonce(), server.nonce()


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
    if sys.platform == "win32":
        directory = private_data_dir(directory, "profile")  # Modes make nothing private there.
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


@needs_personal_server
def test_a_personal_profile_names_only_a_directory(socket_dir, data_dir):
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir)))
    assert config.personal_server == data_dir.resolve()
    assert config.destination == {"transport": "personal"}
    assert config.remember_scope is None
    assert config.destination_key == ("personal", str(data_dir.resolve()))


@pytest.mark.parametrize("fields", [
    {"server_url": "http://127.0.0.1:1"}, {"server_socket": "/tmp/s"}, {"ca_file": "ca.pem"},
    {"managed_ssh": {"host": "h", "remote_port": 1}}, {"enrollment_key": TOKEN},
    {"workspace_scope": {}}, {"expected_server": {}, "previous_transport": {}},
])
def test_a_personal_profile_refuses_fields_of_a_shared_one(socket_dir, data_dir, fields):
    with pytest.raises(ConfigError, match="Invalid Client configuration fields"):
        read_config(write_profile(socket_dir, personal_server=str(data_dir), **fields))


@needs_personal_server
def test_the_clients_socket_is_never_the_servers(socket_dir, data_dir):
    link = socket_dir / "link"
    link.symlink_to(data_dir)
    for directory, name in ((data_dir, "server.sock"), (link, "server.sock"), (data_dir, "Server.SOCK")):
        path = write_profile(
            socket_dir, personal_server=str(data_dir), socket_path=str(directory / name),
        )
        with pytest.raises(ConfigError, match="socket of the personal Server"):
            read_config(path)
    read_config(write_profile(
        socket_dir, personal_server=str(data_dir), socket_path=str(data_dir / "client.sock"),
    ))


@needs_personal_server
def test_a_personal_profile_offers_no_connection_change(socket_dir, data_dir):
    """Its Server has no HTTPS address that the Workspace could move to."""
    path = write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN)
    before = path.read_bytes()
    assert _connection_move.describe(path) == {
        "current": {"transport": "personal"}, "previous": None, "change": None,
    }
    with pytest.raises(ProviderError) as refusal:
        asyncio.run(_connection_move.move(path, {"url": "https://team.example.com"}, None))
    assert refusal.value.code == "invalid_request"
    assert path.read_bytes() == before


def shared_profiles(directory):
    """Every kind of shared profile, also one whose connection was changed (#577)."""
    ssh = {
        "server_url": "http://127.0.0.1:8765", "server_socket": str(directory / "forwarded.sock"),
        "managed_ssh": {"host": "ada@team-server", "remote_port": 8765},
    }
    path = write_profile(directory, account_token=TOKEN, **ssh)
    changed = _config.changed_profile(
        json.loads(path.read_text()), read_config(path), "https://team.example.com", None, "a" * 64, "owner",
    )
    return {
        "https": {"server_url": "https://team.example.com"},
        "loopback": {"server_url": "http://localhost"},
        "ssh": ssh,
        "changed": {name: changed[name] for name in ("server_url", *_config.CHANGE_FIELDS)},
        "restored": {
            **{name: value for name, value in _config.restored_profile(
                path, {**changed, "secure_private": False}).items()
               if name not in {"socket_path", "bindings", "account_token"}},
        },
    }


@needs_personal_server
def test_no_connection_change_reaches_a_personal_server(socket_dir, data_dir, monkeypatch):
    """Neither a ticket nor a session leaves the Client, whichever step is asked for (#577)."""
    opened = []
    monkeypatch.setattr(_connection_move, "_open", lambda config, _ssh: opened.append(config))
    path = write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN)
    before = path.read_bytes()
    for step in (
        _connection_move.move(path, {"url": "https://team.example.com"}, None),
        _connection_move.restore(path, None),
    ):
        with pytest.raises(ProviderError, match="invalid_request"):
            asyncio.run(step)
    # The desktop writes this into its catalog, so the entry must stay a personal one.
    assert asyncio.run(_connection_move.resume(path)) == {
        "state": "unchanged", "provider": "personal", "fields": {},
    }
    assert opened == [] and path.read_bytes() == before

    # No way back leads to a personal profile, and none is made from a changed one.
    changed = shared_profiles(socket_dir)["changed"]
    changed["previous_transport"] = {"personal_server": str(data_dir)}
    path = write_profile(socket_dir, account_token=TOKEN, **changed)
    for step in (_connection_move.restore(path, None), _connection_move.resume(path)):
        with pytest.raises(ConfigError, match="previous_transport"):
            asyncio.run(step)
    assert opened == [] and list(data_dir.iterdir()) == []


def manager(directory, store, fields, upstream):
    """The agent sessions of a Client with this profile."""
    async def show(*_args):
        pass

    config = read_config(write_profile(
        directory, account_token=TOKEN, **fields,
        installs=[{"binding_key": INSTALLER, "harness_instance_id": IDENTITY[0], "auto_approve": True}],
    ), load_trust=False)
    made = BindingManager(config, upstream, store, SimpleNamespace(show=show), {"codex": object()})
    made.set_lifecycle_callbacks(
        start_session=lambda s: None, stop_session=lambda s: None,
        invalidate_binding=lambda s: None, invalidate_rooms=lambda s, r: None,
        sync_retirement=not_retired,
    )
    return made, config


async def join(directory, store, fields):
    """Give a session a member; return its token and the address that it belongs to."""
    upstream = Server()
    made, config = manager(directory, store, fields, upstream)
    session = await made.resolve(IDENTITY, config.installs[0], REF)
    upstream.members[session.binding.member_token] = MEMBER
    await made.verify_member(session, not_retired)
    return session.binding.member_token, made.state_profile


async def uses(directory, store, fields, token):
    """Whether a Client with this profile sends ``token``."""
    upstream = Server(**{token: MEMBER})
    made, _ = manager(directory, store, fields, upstream)
    with suppress(ClientError):
        await made.verify_member(made.sessions[IDENTITY], not_retired)
    assert (token in upstream.seen) is not made.sessions[IDENTITY].withheld
    return token in upstream.seen


@needs_personal_server
def test_no_member_token_passes_between_a_personal_and_a_shared_server(socket_dir, data_dir):
    """Both profiles use one ``socket_path``, so one store, the worst case."""
    async def passes(store_path, first, second):
        with open_store(store_path) as store:
            token, source = await join(socket_dir, store, first)
        with open_store(store_path) as store:
            assert not await uses(socket_dir, store, second, token)
            _, config = manager(socket_dir, store, second, Server())
            with pytest.raises(ConfigError, match="never the same Server"):
                server_moved(store, config, source)
        with open_store(store_path) as store:
            assert not await uses(socket_dir, store, second, token)
        with open_store(store_path) as store:  # Nothing was lost where it belongs.
            assert await uses(socket_dir, store, first, token)

    personal = {"personal_server": str(data_dir)}
    for name, shared in shared_profiles(socket_dir).items():
        for way, order in (("to", (personal, shared)), ("from", (shared, personal))):
            store_path = socket_dir / f"{name}-{way}.sock"
            asyncio.run(asyncio.wait_for(passes(store_path, *order), 20))


@needs_personal_server
def test_a_personal_directory_that_was_moved_keeps_its_members(socket_dir, data_dir):
    async def body():
        store_path, new = socket_dir / "client.sock", {"personal_server": str(socket_dir / "new")}
        with open_store(store_path) as store:
            token, source = await join(socket_dir, store, {"personal_server": str(data_dir)})
        with open_store(store_path) as store:
            assert not await uses(socket_dir, store, new, token)
            server_moved(store, manager(socket_dir, store, new, Server())[1], source)
        with open_store(store_path) as store:
            assert await uses(socket_dir, store, new, token)

    asyncio.run(asyncio.wait_for(body(), 20))


def test_a_profile_without_a_server_is_refused(socket_dir):
    with pytest.raises(ConfigError, match="Invalid Client configuration fields"):
        read_config(write_profile(socket_dir))
    with pytest.raises(ConfigError, match="WSL" if sys.platform == "win32" else "absolute path"):
        read_config(write_profile(socket_dir, personal_server="relative/path"))


def test_native_windows_refuses_the_profile(socket_dir, data_dir, monkeypatch):
    path = write_profile(socket_dir, personal_server=str(data_dir))
    data = json.loads(path.read_text())
    monkeypatch.setattr(_config.sys, "platform", "win32")
    with pytest.raises(ConfigError, match="WSL"):
        _config._parse(path, data)


@needs_personal_server
def test_each_directory_is_an_address_of_its_own(socket_dir, data_dir):
    first = server_address(read_config(write_profile(socket_dir, personal_server=str(data_dir))))
    link = socket_dir / "link"
    link.symlink_to(data_dir)
    same = server_address(read_config(write_profile(socket_dir, personal_server=str(link))))
    other = server_address(read_config(write_profile(socket_dir, personal_server=str(socket_dir / "other"))))
    shared = read_config(write_profile(
        socket_dir, server_url="http://localhost", server_socket=str(data_dir.resolve() / "server.sock"),
    ))
    assert first.key == same.key
    assert len({first.key, other.key, server_address(shared).key}) == 3
    personal = read_config(write_profile(socket_dir, personal_server=str(data_dir)))
    assert rooms_profile(personal) != rooms_profile(shared)


@needs_personal_server
def test_login_refuses_a_personal_profile_before_it_asks_for_a_password(socket_dir, data_dir, monkeypatch):
    monkeypatch.setattr("getpass.getpass", lambda _: pytest.fail("asked for a password"))
    with pytest.raises(ConfigError, match="no sign-in"):
        _login.login(write_profile(socket_dir, personal_server=str(data_dir)), "owner")


# The proof ------------------------------------------------------------------


@needs_personal_server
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


@needs_personal_server
def test_a_server_with_another_key_gets_no_proof(data_dir):
    write_key(data_dir)
    with (
        server.recording_listener(data_dir / "server.sock", answering(server.nonce())) as received,
        pytest.raises(PersonalServerError),
    ):
        asyncio.run(PersonalServer(data_dir, TOKEN).prove())
    assert len(received) == 1 and TOKEN.encode() not in received[0]


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
def test_a_listener_of_another_user_gets_nothing_after_the_proof(socket_dir, data_dir, monkeypatch):
    """The file at the path is still the proven one. The user behind the connection is not."""
    key = write_key(data_dir)
    config = read_config(write_profile(socket_dir, personal_server=str(data_dir), account_token=TOKEN))

    async def scenario():
        session = {"access_token": TOKEN, "expires_at": in_an_hour()}
        with server.recording_listener(
            data_dir / "server.sock", answering(key, sessions=[session])
        ) as received:
            async with connect(config) as upstream:
                proven = len(received)
                monkeypatch.setattr(_personal, "same_user", lambda _: False)
                assert upstream._personal.available()
                with pytest.raises(ClientError):
                    await upstream.request("GET", "/auth/capabilities", TOKEN)
                await asyncio.sleep(0.05)
                assert b"".join(received[proven:]) == b""

    asyncio.run(scenario())


@needs_personal_server
def test_a_socket_with_the_same_inode_number_is_another_one(data_dir):
    """A file system may give the number of a removed file to the next one."""
    path = data_dir / "server.sock"
    with server.recording_listener(path):
        personal = PersonalServer(data_dir, TOKEN)
        before, inode = personal._identity(), path.stat().st_ino
        time.sleep(0.02)
        path.chmod(0o600)  # Nothing but the change time moves.
        assert path.stat().st_ino == inode
        assert personal._identity() != before


@needs_personal_server
def test_a_serving_client_takes_no_other_session_after_its_start(data_dir, monkeypatch):
    """The database was replaced while the Client runs."""
    monkeypatch.setattr(_personal, "server_command", lambda: None)
    key = write_key(data_dir)
    sessions = [
        {"access_token": TOKEN, "expires_at": in_an_hour()},
        {"access_token": server.nonce(), "expires_at": in_an_hour()},
        {"access_token": server.nonce(), "expires_at": in_an_hour()},
    ]

    async def scenario():
        personal = PersonalServer(data_dir, None, adopt=True)
        assert personal.problem == "personal_server_starting"
        await personal.prove()
        assert personal.problem is None
        assert await personal.signed_in(0) == TOKEN
        with pytest.raises(PersonalServerError) as refusal:
            await personal.prove()
        assert refusal.value.code == "personal_data_replaced"
        assert personal.token == TOKEN and not personal.available()
        # Another start would find the same database, and end the Server that others use.
        await asyncio.wait_for(personal._supervise(), 10)

    with server.recording_listener(data_dir / "server.sock", answering(key, sessions=sessions)):
        asyncio.run(scenario())


@needs_personal_server
def test_data_replaced_under_a_running_client_is_named_to_the_console(data_dir, monkeypatch):
    """A request that moves the session's deadline can be the first to notice it."""
    monkeypatch.setattr(_personal, "server_command", lambda: None)
    sessions = [
        {"access_token": TOKEN, "expires_at": int(time.time())},
        {"access_token": server.nonce(), "expires_at": in_an_hour()},
    ]

    async def scenario():
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            assert await personal.signed_in(10) == TOKEN
            with pytest.raises(ClientError):
                await personal.refresh(TOKEN)
            await asyncio.wait_for(asyncio.shield(personal._runner), 10)  # It gives up,
            assert personal.problem == "personal_data_replaced"  # and the page can say why.

    with server.recording_listener(data_dir / "server.sock", answering(write_key(data_dir), sessions=sessions)):
        asyncio.run(scenario())


@needs_personal_server
@pytest.mark.parametrize("failure", ["wrong proof", "connection closed", "silence", "endless answer"])
def test_a_later_proof_that_fails_ends_the_trust_in_the_same_socket(data_dir, monkeypatch, failure):
    monkeypatch.setattr(_personal, "_PROOF_SECONDS", 0.5)
    key = write_key(data_dir)
    good = answering(key, sessions=[{"access_token": TOKEN, "expires_at": in_an_hour()}])
    answered = []

    def answer(body):
        if len(answered) < 2:
            answered.append(1)
            return good(body)
        if failure == "connection closed":
            raise OSError
        if failure == "silence":
            time.sleep(1)
        return {"server_nonce": "x" * (1 << 20 if failure == "endless answer" else 1)}

    async def scenario():
        personal = PersonalServer(data_dir, TOKEN)
        await personal.prove()
        assert personal.available()
        with pytest.raises(PersonalServerError):
            await personal.prove()
        assert not personal.available()

    with server.recording_listener(data_dir / "server.sock", answer):
        asyncio.run(scenario())


@needs_personal_server
def test_an_unproven_listener_cannot_fill_the_memory(data_dir):
    """The Client stops reading soon after the limit."""
    write_key(data_dir)
    path, sent = data_dir / "server.sock", []

    def serve(listener):
        peer, _ = listener.accept()
        with peer:
            peer.recv(65536)
            with suppress(OSError):
                peer.sendall(b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n\r\n")
                while sum(sent) < 64 << 20:
                    sent.append(peer.send(b" " * 1024))  # Small, so that each one is counted.

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen()
        listener.settimeout(10)  # A proof that fails earlier never connects.
        thread = Thread(target=serve, args=(listener,), daemon=True)
        thread.start()
        with pytest.raises(PersonalServerError) as refusal:
            asyncio.run(PersonalServer(data_dir, TOKEN).prove())
        thread.join(12)
        assert not thread.is_alive()
    assert refusal.value.code == "personal_server_unproven"
    assert 0 < sum(sent) < 4 << 20  # The proof did reach the listener.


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


@needs_personal_server
def test_a_refused_start_is_repeated_only_at_the_longest_interval(socket_dir, data_dir, monkeypatch):
    program = fake_server(socket_dir, f"open({str(socket_dir / 'starts')!r}, 'a').write('x'); sys.exit(2)")
    monkeypatch.setattr(_personal, "server_command", lambda: program)

    async def scenario():
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            assert await personal.signed_in(10) is None
            assert personal.error == "personal_server_refused"
            await asyncio.sleep(1.2)
            assert (socket_dir / "starts").read_text() == "x"

    asyncio.run(scenario())


@needs_personal_server
def test_each_refusal_of_the_server_keeps_its_own_reason(socket_dir, monkeypatch):
    """The exit statuses of personal-server.md, up to the status with which a Client ends."""
    async def reason(status):
        directory = socket_dir / str(status)
        directory.mkdir(0o700)
        program = fake_server(directory, f"sys.exit({status})")
        monkeypatch.setattr(_personal, "server_command", lambda: program)
        async with PersonalServer(directory / "data", None, adopt=True) as personal:
            await personal.signed_in(10)
            return personal.error, _personal.EXIT_STATUS[personal.error]

    async def scenario():
        return [await reason(status) for status in (2, 10, 11, 12, 13, 14)]

    assert asyncio.run(scenario()) == [
        ("personal_server_refused", 85), ("personal_data_newer", 87), ("personal_data_damaged", 88),
        ("personal_data_foreign", 89), ("personal_data_not_private", 90), ("personal_data_no_space", 91),
    ]


@needs_personal_server
def test_a_refusal_ends_once_its_cause_is_repaired(socket_dir, data_dir, monkeypatch):
    monkeypatch.setattr(_personal, "_LONGEST_WAIT", 0.2)
    write_key(data_dir)
    program = fake_server(socket_dir, f"""
import time
if not os.path.exists({str(socket_dir / 'repaired')!r}): sys.exit(2)
time.sleep(60)""")
    monkeypatch.setattr(_personal, "server_command", lambda: program)

    async def scenario():
        async with PersonalServer(data_dir, TOKEN) as personal:
            assert await personal.signed_in() == TOKEN
            assert personal.error == "personal_server_refused" and not personal.available()
            (socket_dir / "repaired").touch()
            sessions = [{"access_token": TOKEN, "expires_at": in_an_hour()}]
            key = (data_dir / "owner.key").read_text()
            with server.recording_listener(data_dir / "server.sock", answering(key, sessions=sessions)):
                async with asyncio.timeout(10):
                    while not personal.available():
                        await asyncio.sleep(0.02)
                assert personal.error is None

    monkeypatch.setattr(_personal, "_STOP_SECONDS", 0.2)
    asyncio.run(scenario())


@needs_personal_server
@pytest.mark.parametrize("stopping", ["while it is used", "while it is restarted"])
def test_the_server_is_gone_when_its_client_has_stopped(socket_dir, data_dir, monkeypatch, stopping):
    """A Server that hangs is killed, also if the Client was already ending it to start it again."""
    monkeypatch.setattr(_personal, "_STOP_SECONDS", 1)
    program = fake_server(socket_dir, "import time; time.sleep(60)")
    monkeypatch.setattr(_personal, "server_command", lambda: program)
    processes = []

    class Hanging(PersonalServer):
        async def _start(self):
            processes.append(await super()._start())
            return processes[-1]

        async def _reach(self, process):
            pass

        async def _watch(self, process):
            if stopping == "while it is used":
                await asyncio.sleep(60)
            raise PersonalServerError(_personal.UNAVAILABLE)

    async def scenario():
        async with Hanging(data_dir, None) as personal:
            await personal.signed_in(10)
            await asyncio.sleep(0.3)
        [process] = processes
        assert process.returncode is not None

    asyncio.run(scenario())


def test_a_stop_ends_the_wait_for_the_first_proof(data_dir, monkeypatch):
    monkeypatch.setattr(_personal, "server_command", lambda: None)

    async def scenario():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.2, stop.set)
        async with PersonalServer(data_dir, None, adopt=True) as personal:
            async with asyncio.timeout(5):
                assert await personal.signed_in(stop=stop) is None

    asyncio.run(scenario())


@needs_personal_server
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


@needs_personal_server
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


@needs_personal_server
def test_the_end_of_another_clients_server_is_noticed(data_dir, monkeypatch):
    """A killed Server leaves its socket file, and this Client has no process to look at."""
    path = data_dir / "server.sock"
    personal = PersonalServer(data_dir, None)
    monkeypatch.setattr(personal, "available", lambda: True)
    monkeypatch.setattr(_personal.time, "monotonic", lambda clock=time.monotonic: clock() + 100)
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()

        async def scenario():
            watch = asyncio.create_task(personal._watch(None))
            await asyncio.sleep(0.5)
            assert not watch.done()
            listener.close()
            with pytest.raises(PersonalServerError) as ended:
                await asyncio.wait_for(watch, 5)
            assert ended.value.code == "personal_server_unavailable"

        asyncio.run(scenario())


@needs_personal_server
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


@needs_personal_server
def test_a_listener_records_a_request_once_although_its_peer_leaves(data_dir):
    """What the tests of this file count and compare."""
    with server.recording_listener(data_dir / "server.sock", lambda body: {"long": "x" * (4 << 20)}) as received:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.connect(str(data_dir / "server.sock"))
            peer.sendall(b"POST / HTTP/1.1\r\ncontent-length: 2\r\n\r\n{}")
            peer.recv(1)  # The answer has begun, and is not read to its end.
        with socket.socket(socket.AF_UNIX) as peer:  # Served only after the first one.
            peer.connect(str(data_dir / "server.sock"))
            peer.sendall(b"POST / HTTP/1.1\r\ncontent-length: 2\r\n\r\n{}")
            peer.recv(1)
        assert len(received) == 2
