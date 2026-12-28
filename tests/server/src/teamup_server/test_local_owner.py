"""The local owner account and its sessions in Collaboration (personal-server.md, #574)."""

import os
import sqlite3
import sys
from contextlib import closing
from time import monotonic, sleep

import pytest
from teamup_core import collaboration as core
from teamup_server.collaboration import Collaboration, CollaborationError
from test_contract import credential, live_server


@pytest.fixture
def personal(tmp_path):
    store = Collaboration(tmp_path / "team.sqlite3", {})
    yield store
    store.close()


def code(call, *args, **options):
    with pytest.raises(CollaborationError) as refusal:
        call(*args, **options)
    return refusal.value.code


def test_the_owner_is_created_once(personal):
    assert personal.has_local_owner() is False
    owner = personal.ensure_local_owner()
    assert owner["username"] == "owner"
    assert personal.ensure_local_owner() == owner
    assert personal.has_local_owner() is True
    assert [row["owner_id"] for row in personal.list_accounts()] == [owner["owner_id"]]


@pytest.mark.parametrize("use", ["account", "disabled", "member"])
def test_a_used_database_never_becomes_personal(tmp_path, use):
    keys = {"alice": credential("alice")} if use == "member" else {}
    store = Collaboration(tmp_path / "team.sqlite3", keys)
    if use == "member":
        store.enroll(
            keys["alice"], harness_instance_id="h", session_key="s",
            member_token=credential("worker"), name="Worker", description="Works.",
        )
    else:
        store.create_account("alice", "a long password")
        if use == "disabled":
            store.disable_account("alice")
    assert code(store.ensure_local_owner) == "personal_database_required"
    assert store.has_local_owner() is False
    store.close()
    with closing(sqlite3.connect(tmp_path / "team.sqlite3")) as database:
        assert not database.execute("SELECT 1 FROM sqlite_master WHERE name = 'local_owner'").fetchall()


def test_the_owner_keeps_no_password_and_stays_enabled(personal):
    personal.ensure_local_owner()
    token = personal.open_local_owner_session()["access_token"]
    assert code(personal.change_password, token, "a long password", "another long password") == "conflict"
    assert code(personal.reset_account_password, "owner", "a long password") == "conflict"
    assert code(personal.disable_account, "owner") == "conflict"
    assert code(personal.login, "owner", "a long password") == "unauthorized"
    assert personal.account_capabilities(token)["admin"] is True


def test_a_lost_operator_right_comes_back_at_the_next_start(personal):
    personal.ensure_local_owner()
    personal.revoke_console_read("owner")
    personal.ensure_local_owner()
    token = personal.open_local_owner_session()["access_token"]
    assert personal.account_capabilities(token)["admin"] is True


def test_an_expired_token_keeps_its_value_and_gets_a_new_deadline(personal, monkeypatch):
    personal.ensure_local_owner()
    first = personal.open_local_owner_session()
    later = first["expires_at"] + 100_000
    monkeypatch.setattr(core, "_session_now", lambda: later)
    assert code(personal.account_capabilities, first["access_token"]) == "unauthorized"
    again = personal.open_local_owner_session(first["access_token"])
    assert again == {"access_token": first["access_token"], "expires_at": later + 8 * 3600}
    personal.account_capabilities(first["access_token"])


def test_a_revoked_token_does_not_come_back(personal, tmp_path):
    personal.ensure_local_owner()
    token = personal.open_local_owner_session()["access_token"]
    with closing(sqlite3.connect(tmp_path / "team.sqlite3")) as database:
        database.execute("UPDATE account_sessions SET expires_at = 0")  # How sessions are revoked.
        database.commit()
    issued = personal.open_local_owner_session(token)["access_token"]
    assert issued != token
    assert code(personal.account_capabilities, token) == "unauthorized"


@pytest.mark.parametrize("guarded, category", [
    (False, "database_busy"), (True, "private_path_database_busy"),
])
def test_a_busy_database_is_not_taken_for_a_shared_one(
    personal, tmp_path, monkeypatch, guarded, category
):
    personal.ensure_local_owner()
    path = tmp_path / "team.sqlite3"
    assert Collaboration.is_personal_database(path) is True
    personal.close()
    with closing(sqlite3.connect(path, isolation_level=None)) as holder:
        holder.execute("PRAGMA locking_mode = EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")
        with monkeypatch.context() as patched:
            connect = sqlite3.connect  # SQLite's own lock wait, cut from five seconds.
            patched.setattr(sqlite3, "connect", lambda *a, **k: connect(*a, **{**k, "timeout": 0.05}))
            assert code(Collaboration.is_personal_database, path, guarded=guarded) == category
        holder.execute("ROLLBACK")
    assert Collaboration.is_personal_database(path) is True


def test_a_shared_server_starts_while_a_backup_reads_its_database(tmp_path):
    path = tmp_path / "team.sqlite3"
    with live_server(path):
        pass
    with closing(sqlite3.connect(path, isolation_level=None)) as backup:
        backup.execute("BEGIN")
        backup.execute("SELECT count(*) FROM sqlite_master").fetchone()
        with live_server(path) as (http, _):
            assert http.get("/v1/version").status_code == 200
        backup.execute("COMMIT")


def released(path, aside):
    """Move ``path`` away as soon as the killed Server no longer uses it.

    On Windows the killed process is Python's launcher. The Server behind it ends a
    moment later, and until then the system refuses to move a file that it has open.
    """
    deadline = monotonic() + 10
    while True:
        try:
            path.rename(aside)
            return
        except PermissionError:
            if monotonic() >= deadline:
                raise
            sleep(0.05)


@pytest.mark.parametrize("keep_shm", [True, False])
def test_a_shared_server_starts_again_after_a_kill(tmp_path, keep_shm):
    path = tmp_path / "team.sqlite3"
    wal, shm = (tmp_path / f"team.sqlite3{end}" for end in ("-wal", "-shm"))
    with live_server(path) as (_, process):
        with closing(sqlite3.connect(path)) as writer:
            writer.execute("CREATE TABLE kept (x)")
            writer.execute("INSERT INTO kept VALUES ('committed')")
            writer.commit()
        process.kill()
        process.wait()
    assert wal.stat().st_size  # What was committed is still in there.
    aside = shm.with_name("aside")
    released(shm, aside)
    if keep_shm:
        aside.rename(shm)
    with live_server(path) as (http, _):
        assert http.get("/v1/version").status_code == 200
    with closing(sqlite3.connect(path)) as database:
        assert database.execute("SELECT x FROM kept").fetchall() == [("committed",)]


OURS = ["deployment_identity", "members", "rooms"]


def test_a_room_alone_keeps_a_database_shared(tmp_path):
    with closing(sqlite3.connect(tmp_path / "team.sqlite3")) as database:
        database.row_factory = sqlite3.Row
        for table in OURS:
            database.execute(f"CREATE TABLE {table} (member_id TEXT)")
        assert core._unused_database(database) is True
        database.execute("INSERT INTO rooms VALUES ('r')")
        assert core._unused_database(database) is False


@pytest.mark.parametrize("statements, unused", [
    ([], True),
    (["PRAGMA journal_mode = WAL"], True),  # A first start that was cut off.
    ([f"CREATE TABLE {name} (member_id TEXT)" for name in OURS], True),
    ([f"CREATE TABLE {name} (member_id TEXT)" for name in OURS[1:]], False),
    (["PRAGMA user_version = 7"], False),
    (["PRAGMA application_id = 7"], False),
    ([f"CREATE TABLE {name} (member_id TEXT, owner_id TEXT, username TEXT)"
      for name in [*OURS, "accounts", "local_owner"]], False),
])
def test_another_programs_or_a_damaged_database_is_not_unused(tmp_path, statements, unused):
    path = tmp_path / "team.sqlite3"
    with closing(sqlite3.connect(path)) as database:
        for statement in statements:
            database.execute(statement)
        database.commit()
    if unused:
        Collaboration.require_personal_database(path)
    else:
        # With a table for its owner it is a personal database, but a damaged one.
        expected = "database_unreadable" if any("local_owner" in one for one in statements) else "personal_database_required"
        assert code(Collaboration.require_personal_database, path) == expected


def test_a_token_that_is_not_a_live_owner_session_is_replaced(personal):
    personal.ensure_local_owner()
    personal.create_account("alice", "a long password")
    alice = personal.login("alice", "a long password")["access_token"]
    owner = personal.open_local_owner_session()["access_token"]
    console = personal.issue_console_session(owner)["access_token"]
    for token in (alice, console, credential("unknown"), "malformed"):
        issued = personal.open_local_owner_session(token)["access_token"]
        assert issued not in (token, owner)
    # Alice's own session did not move to the owner.
    assert personal.account_capabilities(alice)["admin"] is False


def test_a_shared_database_opens_no_owner_session(personal):
    assert code(personal.open_local_owner_session) == "personal_database_required"


def test_another_server_has_no_proof_routes(tmp_path):
    with live_server(tmp_path / "team.sqlite3") as (http, _):
        for route in ("challenge", "session"):
            assert http.post(f"/v1/personal/{route}", json={}).status_code == 404


def test_a_system_without_a_peer_check_is_refused(monkeypatch, capsys, tmp_path):
    from teamup_server import personal as mode_module

    monkeypatch.setattr(sys, "platform", "freebsd14")
    with pytest.raises(SystemExit) as stop:
        mode_module.arguments(["--data-dir", os.fspath(tmp_path / "data")])
    assert stop.value.code == 2 and "which user" in capsys.readouterr().err


def test_native_windows_is_refused(monkeypatch, capsys, tmp_path):
    from teamup_server import personal as mode_module

    monkeypatch.setattr(sys, "platform", "win32")
    with pytest.raises(SystemExit) as stop:
        mode_module.arguments(["--data-dir", os.fspath(tmp_path / "data")])
    assert stop.value.code == 2
    assert "Windows" in capsys.readouterr().err
    assert not (tmp_path / "data").exists()
