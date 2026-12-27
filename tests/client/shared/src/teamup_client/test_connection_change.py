"""The profile side of a connection change (client-console.md, #577)."""

import asyncio
import json
import os
from contextlib import asynccontextmanager

import pytest
from teamup_client import _config, _connection_move
from teamup_client._config import ConfigError, read_config
from teamup_client._local import lock_endpoint, stop_request
from teamup_client._server_address import frozen_scope, rooms_profile, server_address
from teamup_client.communication import ProviderError

HTTPS = "https://team.example.com"
SERVER = "a" * 64
TOKEN = "t" * 42 + "A"  # Not a real credential, only the shape of one.


@pytest.fixture
def folder(tmp_path):
    tmp_path.chmod(0o700)
    return tmp_path


def write(folder, **fields):
    path = folder / "client.json"
    data = {
        "server_url": "http://127.0.0.1:8765", "socket_path": str(folder / "client.sock"),
        "bindings": [], "account_token": TOKEN, **fields,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    return path, data


def ssh(folder):
    return {
        "server_socket": str(folder.resolve() / "server.sock"),
        "managed_ssh": {"host": "ada@team-server", "remote_port": 8765, "ssh_port": 22},
    }


def moved(folder, **fields):
    path, data = write(folder, **fields)
    before = read_config(path, load_trust=False)
    changed = _config.changed_profile(data, before, HTTPS + "/", None, SERVER, "owner")
    path.write_text(json.dumps(changed), encoding="utf-8")
    return path, data, before, changed


@pytest.mark.parametrize("source", ["ssh", "http"])
def test_a_changed_profile_keeps_its_keys_only_at_the_proven_address(folder, source):
    path, data, before, changed = moved(folder, **(ssh(folder) if source == "ssh" else {}))
    after = read_config(path, load_trust=False)
    was, now = server_address(before), server_address(after)
    assert (now.key, now.server, now.spellings) == (was.key, was.server, was.spellings)
    assert was.label in now.label and now.label != was.label
    assert rooms_profile(after) == rooms_profile(before)
    # The offline view and the saved password follow the transport.
    assert after.remember_scope != before.remember_scope
    assert after.destination == {"transport": "https", "origin": HTTPS}
    assert _config.restored_profile(path, changed) == data

    path.write_text(json.dumps({**changed, "server_url": "https://other.example.com"}), encoding="utf-8")
    edited = read_config(path, load_trust=False)
    assert frozen_scope(edited) is None
    assert server_address(edited).key == "https://other.example.com"
    assert rooms_profile(edited) != rooms_profile(before)


def test_a_setting_edited_meanwhile_does_not_lose_the_keys_on_the_way_back(folder):
    path, _, before, changed = moved(folder, **ssh(folder))
    restored = _config.restored_profile(path, {**changed, "secure_private": False}, keep_token=False)
    assert "account_token" not in restored
    path.write_text(json.dumps(restored), encoding="utf-8")
    config = read_config(path, load_trust=False)
    assert config.remember_scope != before.remember_scope
    assert server_address(config).key == server_address(before).key
    assert rooms_profile(config) == rooms_profile(before)


@pytest.mark.parametrize("change", [
    {"expected_server": None}, {"previous_transport": None}, {"workspace_scope": None},
    {"expected_server": {"server_id": "A" * 64, "owner_id": "o", "confirmed": True}},
    {"expected_server": {"server_id": SERVER, "owner_id": "o", "confirmed": 1}},
    {"previous_transport": {"server_url": HTTPS}},
    {"previous_transport": {"server_url": "http://127.0.0.1:1", "account_token": TOKEN}},
    {"workspace_scope": {"address": HTTPS}},
])
def test_a_damaged_change_is_refused(folder, change):
    path, _, _, changed = moved(folder)
    data = {name: value for name, value in {**changed, **change}.items() if value is not None}
    path.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ConfigError):
        read_config(path, load_trust=False)


def test_a_profile_without_an_account_offers_no_change(folder):
    path, _ = write(folder)
    assert _connection_move.describe(path)["change"] == "move"
    path, data = write(folder)
    del data["account_token"]
    path.write_text(json.dumps({**data, "enrollment_key": "k" * 42 + "A"}), encoding="utf-8")
    assert _connection_move.describe(path)["change"] is None
    path, _ = write(folder, server_url=HTTPS)
    assert _connection_move.describe(path)["change"] is None


def test_a_client_that_does_not_stop_leaves_the_profile_and_no_request(folder, monkeypatch):
    path, _ = write(folder)
    before = path.read_bytes()
    monkeypatch.setattr(_connection_move, "STOP_SECONDS", 0.3)

    async def attempt():
        async with _connection_move._locked(_connection_move._load(path)):
            raise AssertionError("the Client still holds the lock")

    socket = folder / "client.sock"
    with (
        lock_endpoint(socket, remove_stale_socket=False),
        pytest.raises(ProviderError, match="client_not_stopped") as refused,
    ):
        asyncio.run(attempt())
    assert refused.value.stopped
    assert path.read_bytes() == before and not stop_request(socket).exists()


@pytest.mark.skipif(os.name == "nt", reason="Windows reports no parent that has gone")
def test_a_helper_whose_desktop_has_gone_does_not_go_on():
    _connection_move._require_parent(os.getppid())
    with pytest.raises(ProviderError, match="unavailable"):
        _connection_move._require_parent(os.getppid() + 1)


@pytest.mark.parametrize(("server", "owner", "accepted"), [
    (SERVER, "owner", True), (SERVER, "grace", False), ("b" * 64, "owner", False),
])
def test_the_check_compares_the_server_and_the_account(folder, monkeypatch, server, owner, accepted):
    path, _, _, _ = moved(folder)

    @asynccontextmanager
    async def opened(_config, _ssh_program):
        yield None

    async def identity(_request):
        return server

    async def account(_request, token):
        assert token == TOKEN
        return owner

    monkeypatch.setattr(_connection_move, "_open", opened)
    monkeypatch.setattr(_connection_move, "server_identity", identity)
    monkeypatch.setattr(_connection_move, "console_account_owner", account)
    config = read_config(path, load_trust=False)
    assert asyncio.run(_connection_move._still_there(config)) is accepted


def test_the_limits_of_a_change_fit_into_each_other():
    """`resume` outlasts what another change still needs and ends before the desktop gives up."""
    later_steps = _connection_move.STOP_SECONDS + _connection_move.CHECK_SECONDS
    assert _connection_move.PROOF_SECONDS + later_steps < _connection_move.RESUME_WAIT_SECONDS
    assert _connection_move.RESUME_WAIT_SECONDS + later_steps < 150  # settings.cjs
