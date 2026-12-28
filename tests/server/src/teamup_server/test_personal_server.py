"""The personal Server as a real process (docs/modules/personal-server.md, #574)."""

import base64
import json
import os
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, suppress
from pathlib import Path
from time import monotonic, sleep

import pytest

from tests import _personal as personal
from tests._env import PROCESS_START_TIMEOUT, minimal_env, short_socket_dir

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")

FOREIGN_PEER = """
import os
from teamup_server import main, personal
personal._peer_uid = lambda peer: {}
main.main()
"""


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


def mode(path):
    return stat.S_IMODE(path.lstat().st_mode)


def identity(path):
    entry = path.lstat()
    return entry.st_ino, entry.st_mode, entry.st_size, entry.st_mtime_ns


def error_code(response):
    return response.json()["error"]["code"]


@pytest.fixture
def data_dir(socket_dir):
    return socket_dir / "personal"


@pytest.fixture(scope="module")
def first_start(tmp_path_factory):
    """What a Server leaves after its first start and its end. To copy from."""
    kept = tmp_path_factory.mktemp("first-start") / "personal"
    with short_socket_dir() as directory:
        with personal.personal_server(directory / "personal"):
            pass
        shutil.copytree(directory / "personal", kept)
    return kept


@pytest.fixture
def used_dir(first_start, data_dir):
    """The directory of a personal Server that ran before."""
    shutil.copytree(first_start, data_dir)
    assert mode(data_dir) == 0o700 and mode(data_dir / "owner.key") == 0o600
    return data_dir


@pytest.fixture(scope="module")
def served():
    """One Server for the tests that only ask it something."""
    with short_socket_dir() as directory:
        data_dir = directory / "personal"
        with personal.personal_server(data_dir) as process, personal.client(data_dir) as http:
            yield data_dir, http, process


@pytest.fixture(scope="module")
def shared():
    """One Server for the requests that leave nothing behind but a session or a used nonce."""
    with short_socket_dir() as directory:
        data_dir = directory / "personal"
        with personal.personal_server(data_dir) as process, personal.client(data_dir) as http:
            yield data_dir, http, process


def enroll(http, token, name):
    response = http.post("/v1/members", headers=bearer(token), json={
        "harness_instance_id": "harness", "session_key": name, "name": name,
        "description": "Works.", "member_token": personal.nonce(),
    })
    assert response.status_code == 200, response.text
    return response.json()


def test_a_first_start_makes_private_files_and_no_tcp_listener(served):
    data_dir, _, process = served
    assert mode(data_dir) == 0o700
    files = {path.name: mode(path) for path in data_dir.iterdir()}
    assert {"teamup.db", "owner.key", "server.sock", "server.lock"} <= set(files)
    assert set(files.values()) == {0o600}, files
    assert set(sockets(process.pid)) == {str((data_dir / "server.sock").resolve())}


def test_missing_directories_above_are_private_too(socket_dir):
    previous = os.umask(0o002)
    try:
        with personal.personal_server(socket_dir / "a" / "b"):
            assert mode(socket_dir / "a") == mode(socket_dir / "a" / "b") == 0o700
    finally:
        os.umask(previous)


def sockets(pid):
    """The named Unix sockets and every IP socket of a process."""
    if sys.platform.startswith("linux"):
        held = set()
        for fd in os.listdir(f"/proc/{pid}/fd"):
            with suppress(FileNotFoundError):  # A connection that ended meanwhile.
                held.add(os.readlink(f"/proc/{pid}/fd/{fd}"))
        inodes = {name[8:-1] for name in held if name.startswith("socket:[")}
        for table in ("tcp", "tcp6", "udp", "udp6"):
            for line in Path(f"/proc/{pid}/net/{table}").read_text().splitlines()[1:]:
                if line.split()[9] in inodes:
                    yield f"{table} {line.split()[1]}"
        for line in Path(f"/proc/{pid}/net/unix").read_text().splitlines()[1:]:
            fields = line.split()
            if fields[6] in inodes and len(fields) > 7:
                yield fields[7]
        return
    listed = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-i", "-Fn"],
        check=False, capture_output=True, text=True,
    )
    yield from (line[1:] for line in listed.stdout.splitlines() if line.startswith("n"))
    listed = subprocess.run(
        ["/usr/sbin/lsof", "-nP", "-a", "-p", str(pid), "-U", "-Fn"],
        check=True, capture_output=True, text=True,
    )
    yield from (line[1:] for line in listed.stdout.splitlines() if line.startswith("n/"))


def test_the_owner_has_operator_rights_and_no_deployment_right(served):
    data_dir, http, _ = served
    token = personal.session(http, personal.key(data_dir)).json()["access_token"]
    capabilities = http.get("/v1/auth/capabilities", headers=bearer(token)).json()
    assert capabilities["admin"] is True
    console = http.post("/v1/auth/console-session", headers=bearer(token)).json()["access_token"]
    assert http.get("/v1/console/capabilities", headers=bearer(console)).json() == {
        "maintenance": True, "accounts": True, "server_updates": False,
    }
    accounts = http.get("/v1/console/accounts", headers=bearer(console)).json()["accounts"]
    assert accounts == [{
        "username": "owner", "disabled": False, "can_reset_password": False, "can_disable": False,
    }]


def test_a_restart_keeps_the_owner_members_history_and_session(data_dir):
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        key = personal.key(data_dir)
        first = personal.session(http, key).json()
        member = enroll(http, first["access_token"], "Worker")
        owner = http.get(
            "/v1/auth/capabilities", params={"include_owner": True}, headers=bearer(first["access_token"]),
        ).json()["owner_id"]
    assert not (data_dir / "server.sock").exists()
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        assert personal.key(data_dir) == key
        again = personal.session(http, key, first["access_token"]).json()
        assert again["access_token"] == first["access_token"]
        same = http.get(
            "/v1/auth/capabilities", params={"include_owner": True}, headers=bearer(again["access_token"]),
        ).json()["owner_id"]
        assert same == owner
        members = http.get("/v1/account/members", headers=bearer(again["access_token"]))
        assert member["member_id"] in members.text


def test_a_killed_server_leaves_a_socket_that_the_next_start_replaces(data_dir):
    process = personal.start(data_dir)
    try:
        personal.wait_ready(data_dir, process)
        process.kill()
        process.wait()
        assert (data_dir / "server.sock").exists()
        with personal.personal_server(data_dir):
            assert personal.answers(data_dir)
    finally:
        personal.end(process)


def test_two_starts_at_once_give_one_server(data_dir):
    with ThreadPoolExecutor(6) as pool:
        processes = list(pool.map(lambda _: personal.start(data_dir), range(6)))
    try:
        deadline = monotonic() + PROCESS_START_TIMEOUT
        while sum(p.poll() is None for p in processes) > 1 and monotonic() < deadline:
            sleep(0.02)
        running = [p for p in processes if p.poll() is None]
        assert [p.returncode for p in processes if p not in running] == [3] * 5
        [survivor] = running
        personal.wait_ready(data_dir, survivor)
        with closing(sqlite3.connect(data_dir / "teamup.db")) as database:
            assert database.execute("SELECT count(*) FROM accounts").fetchone() == (1,)
    finally:
        for process in processes:
            personal.end(process)


def test_the_server_stops_when_its_starter_goes_away(data_dir):
    process = personal.start(data_dir, "--stop-with-stdin", stdin=subprocess.PIPE)
    try:
        personal.wait_ready(data_dir, process)
        process.stdin.close()
        assert process.wait(PROCESS_START_TIMEOUT) in (0, -signal.SIGTERM, -signal.SIGINT)
        assert not (data_dir / "server.sock").exists()
    finally:
        personal.end(process)


def test_a_wrong_used_or_foreign_proof_opens_no_session(shared):
    data_dir, http, _ = shared
    key = personal.key(data_dir)
    refused = personal.session_with(http, key, wrong_key=personal.nonce())
    assert (refused.status_code, error_code(refused)) == (401, "unauthorized")
    assert refused.headers["cache-control"] == "no-store"

    client_nonce, answer = personal.challenge(http)
    body = {
        "client_nonce": client_nonce, "server_nonce": answer["server_nonce"],
        "client_proof": personal.proof(key, personal.CLIENT_LABEL, client_nonce, answer["server_nonce"]),
    }
    # The answer to the Client is not an answer from it.
    reflected = {**body, "client_proof": answer["server_proof"]}
    assert http.post("/v1/personal/session", json=reflected).status_code == 401
    # The failed attempt used the nonce up.
    assert http.post("/v1/personal/session", json=body).status_code == 401
    # Another connection's client nonce does not fit this server nonce.
    client_nonce, answer = personal.challenge(http)
    other = personal.nonce()
    crossed = {
        "client_nonce": other, "server_nonce": answer["server_nonce"],
        "client_proof": personal.proof(key, personal.CLIENT_LABEL, other, answer["server_nonce"]),
    }
    assert http.post("/v1/personal/session", json=crossed).status_code == 401


def test_a_proof_works_once(shared):
    data_dir, http, _ = shared
    key = personal.key(data_dir)
    client_nonce, answer = personal.challenge(http)
    body = {
        "client_nonce": client_nonce, "server_nonce": answer["server_nonce"],
        "client_proof": personal.proof(key, personal.CLIENT_LABEL, client_nonce, answer["server_nonce"]),
    }
    assert http.post("/v1/personal/session", json=body).status_code == 200
    assert http.post("/v1/personal/session", json=body).status_code == 401


@pytest.mark.parametrize("body", [
    {}, {"client_nonce": "short"}, {"client_nonce": 7}, {"client_nonce": "=" * 43},
])
def test_a_malformed_challenge_is_invalid(shared, body):
    response = shared[1].post("/v1/personal/challenge", json=body)
    assert (response.status_code, error_code(response)) == (422, "invalid_request")
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("headers", [
    {"Origin": "http://localhost"}, {"Origin": "null"}, {"Origin": ""},
    {"Host": "localhost:80"}, {"Host": "127.0.0.1"}, {"Host": "evil.example"}, {"Host": ""},
])
def test_browser_headers_are_refused_before_a_credential_is_read(shared, headers):
    data_dir, http, _ = shared
    token = personal.session(http, personal.key(data_dir)).json()["access_token"]
    for method, path in (("GET", "/v1/auth/capabilities"), ("GET", "/none"), ("POST", "/v1/personal/challenge")):
        response = http.request(method, path, headers={**bearer(token), **headers})
        assert (response.status_code, error_code(response)) == (403, "forbidden"), path


def test_a_second_host_header_is_refused(shared):
    data_dir, _, _ = shared
    with socket.socket(socket.AF_UNIX) as raw:
        raw.settimeout(10)
        raw.connect(str(data_dir / "server.sock"))
        raw.sendall(b"GET /v1/version HTTP/1.1\r\nHost: localhost\r\nHost: evil.example\r\nConnection: close\r\n\r\n")
        assert raw.recv(65536).split(b" ")[1] in (b"400", b"403")


def test_a_websocket_upgrade_meets_the_same_rules(data_dir):
    process = personal.start(data_dir)
    try:
        personal.wait_ready(data_dir, process)
        upgrade = {
            "Connection": "Upgrade", "Upgrade": "websocket", "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": base64.b64encode(os.urandom(16)).decode(),
        }
        with personal.client(data_dir) as http:
            assert http.get("/v1/version", headers=upgrade).status_code == 200
            assert http.get("/v1/version", headers={**upgrade, "Origin": "http://localhost"}).status_code == 403
            assert http.get("/v1/version", headers={**upgrade, "Host": "evil.example"}).status_code == 403
        process.terminate()
        _, log = process.communicate(timeout=PROCESS_START_TIMEOUT)
        assert "Traceback" not in log
    finally:
        personal.end(process)


@pytest.mark.parametrize("reported", ["os.geteuid() + 1", "None"])
def test_a_peer_of_another_or_an_unknown_user_is_closed_unread(data_dir, reported):
    process = personal.start(data_dir, program=FOREIGN_PEER.format(reported))
    try:
        def connected():
            peer = socket.socket(socket.AF_UNIX)
            peer.settimeout(10)
            peer.connect(str(data_dir / "server.sock"))
            return peer

        deadline = monotonic() + PROCESS_START_TIMEOUT
        while monotonic() < deadline:
            with suppress(FileNotFoundError, ConnectionRefusedError), connected():
                break
            sleep(0.02)
        for _ in range(3):  # The listener itself goes on.
            with connected() as peer:
                assert peer.recv(1) == b""  # Closed, although it has sent nothing.
        assert process.poll() is None
    finally:
        personal.end(process)


def test_no_password_signs_in_and_none_can_be_set(shared):
    data_dir, http, _ = shared
    login = http.post("/v1/auth/login", json={"username": "owner", "password": "a long password"})
    assert (login.status_code, error_code(login)) == (401, "unauthorized")
    token = personal.session(http, personal.key(data_dir)).json()["access_token"]
    change = http.post("/v1/auth/password", headers=bearer(token), json={
        "current_password": "a long password", "new_password": "another long password",
    })
    assert (change.status_code, error_code(change)) == (409, "conflict")


def test_nonces_proofs_and_tokens_are_not_logged(data_dir):
    process = personal.start(data_dir)
    try:
        personal.wait_ready(data_dir, process)
        with personal.client(data_dir) as http:
            key = personal.key(data_dir)
            token = personal.session(http, key).json()["access_token"]
            assert http.get("/v1/auth/capabilities", headers=bearer(token)).status_code == 200
            client_nonce, answer = personal.challenge(http)
            secrets = [key, token, client_nonce, *answer.values()]
            for signer, status in ((personal.nonce(), 401), (key, 200)):
                if status == 200:
                    client_nonce, answer = personal.challenge(http)
                    secrets += [client_nonce, *answer.values()]
                proof = personal.proof(signer, personal.CLIENT_LABEL, client_nonce, answer["server_nonce"])
                response = http.post("/v1/personal/session", json={
                    "client_nonce": client_nonce, "server_nonce": answer["server_nonce"], "client_proof": proof,
                })
                assert response.status_code == status
                secrets.append(proof)
        process.terminate()
        _, log = process.communicate(timeout=PROCESS_START_TIMEOUT)
        assert len(secrets) == 10 and not [secret for secret in secrets if secret in log]
        assert "Traceback" not in log
    finally:
        personal.end(process)


def test_a_missing_key_is_created_and_the_members_stay(data_dir):
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        old = personal.key(data_dir)
        token = personal.session(http, old).json()["access_token"]
        enroll(http, token, "Worker")
    (data_dir / "owner.key").unlink()
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        new = personal.key(data_dir)
        assert new != old and mode(data_dir / "owner.key") == 0o600
        assert personal.session_with(http, new, wrong_key=old).status_code == 401
        token = personal.session(http, new, token).json()["access_token"]
        assert "Worker" in http.get("/v1/account/members", headers=bearer(token)).text


def test_a_key_that_a_killed_start_did_not_publish_is_replaced(data_dir):
    data_dir.mkdir(0o700)
    (data_dir / "owner.key.new").write_text("half a k")
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        assert personal.session(http, personal.key(data_dir)).status_code == 200
    assert not (data_dir / "owner.key.new").exists()


def test_a_socket_that_cannot_be_created_is_refused_in_plain_words(data_dir):
    process = personal.start(data_dir, program=(
        "from teamup_server import main, personal\n"
        "def bind(self, path): raise PermissionError(13, 'Permission denied')\n"
        "personal._OwnerListener.bind = bind\nmain.main()"
    ))
    try:
        message = process.communicate(timeout=PROCESS_START_TIMEOUT)[1]
        assert process.returncode == 13 and "server.sock cannot be created (Permission denied)" in message
        assert "Traceback" not in message
    finally:
        personal.end(process)


def test_a_plain_file_in_the_place_of_the_socket_is_refused_and_kept(data_dir):
    data_dir.mkdir(0o700)
    (data_dir / "server.sock").write_text("someone's notes")
    status, message = personal.refused(data_dir)
    assert status == 12 and "server.sock" in message
    assert (data_dir / "server.sock").read_text() == "someone's notes"


def _open_key(data_dir):
    (data_dir / "owner.key").chmod(0o640)


def _short_key(data_dir):
    (data_dir / "owner.key").write_text("content-of-the-key")


def _linked_key(data_dir):
    (data_dir / "owner.key").rename(data_dir / "elsewhere")
    (data_dir / "owner.key").symlink_to(data_dir / "elsewhere")


@pytest.mark.parametrize("damage, expected", [(_open_key, 13), (_short_key, 2), (_linked_key, 2)])
def test_a_key_file_that_is_not_private_is_refused_and_kept(used_dir, damage, expected):
    damage(used_dir)
    before = identity(used_dir / "owner.key"), personal.key(used_dir)
    status, message = personal.refused(used_dir)
    assert status == expected and "owner.key" in message and before[1] not in message
    assert (identity(used_dir / "owner.key"), personal.key(used_dir)) == before


def test_a_directory_that_others_can_use_is_refused(socket_dir):
    data_dir = socket_dir / "personal"
    data_dir.mkdir(0o700)
    data_dir.chmod(0o750)
    assert personal.refused(data_dir)[0] == 13
    assert list(data_dir.iterdir()) == []
    data_dir.chmod(0o700)
    socket_dir.chmod(0o777)
    try:
        status, message = personal.refused(data_dir)
        assert status == 13 and f"chmod go-w {socket_dir.resolve()}" in message
        assert list(data_dir.iterdir()) == []
    finally:
        socket_dir.chmod(0o700)


def test_bad_options_are_refused(socket_dir):
    data_dir = socket_dir / "personal"
    answers = personal.refusals(socket_dir, [
        "relative", socket_dir / ("x" * 120),
        (data_dir, ["--host", "127.0.0.1"], {}), (data_dir, ["--port", "0"], {}),
        (data_dir, ["--db", str(socket_dir / "x.db")], {}),
        (data_dir, [], {"TEAMUP_ENROLLMENT_KEYS": json.dumps({"alice": personal.nonce()})}),
    ])
    assert [status for status, _ in answers] == [2] * 6, answers
    assert not data_dir.exists()


def run_server(*args):
    return subprocess.run(
        [sys.executable, "-m", "teamup_server.main", *map(str, args)], check=False, env=minimal_env(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=PROCESS_START_TIMEOUT,
    )


def older(database):
    """Mark the database as an earlier release left it, and return its content."""
    with closing(sqlite3.connect(database)) as connection:
        current = connection.execute("PRAGMA user_version").fetchone()[0]
        connection.execute(f"PRAGMA user_version = {current - 1}")
    return database.read_bytes()


def test_a_shared_server_refuses_a_personal_database_and_leaves_it_unchanged(used_dir):
    before = older(used_dir / "teamup.db")
    done = run_server("--db", used_dir / "teamup.db", "--port", 0)
    assert done.returncode == 2 and "personal" in done.stderr
    assert (used_dir / "teamup.db").read_bytes() == before
    with personal.personal_server(used_dir):  # The refusal left it usable.
        pass


def test_the_personal_mode_refuses_a_shared_database(data_dir):
    from teamup_server.collaboration import Collaboration

    data_dir.mkdir(0o700)
    core = Collaboration(data_dir / "teamup.db", {})
    core.create_account("alice", "a long password")
    core.close()
    before = older(data_dir / "teamup.db")
    status, message = personal.refused(data_dir)
    assert status == 12 and "personal" in message
    assert (data_dir / "teamup.db").read_bytes() == before
    assert not {"owner.key", "server.lock", "server.sock"} & {path.name for path in data_dir.iterdir()}


def test_the_personal_mode_leaves_the_file_of_another_program_unchanged(socket_dir):
    before = {}
    for name, statements in {
        "rows": ["CREATE TABLE notes (text)", "INSERT INTO notes VALUES ('mine')", "PRAGMA user_version = 3"],
        "names like ours": ["CREATE TABLE members (id)", "CREATE TABLE rooms (id)", "CREATE TABLE accounts (id)"],
        "WAL": ["PRAGMA journal_mode = WAL", "CREATE TABLE notes (text)"],
        "a mark only": ["PRAGMA user_version = 99"],
        "a dropped table": ["CREATE TABLE notes (text)", "DROP TABLE notes"],
    }.items():
        database = socket_dir / name / "teamup.db"
        database.parent.mkdir(0o700)
        with closing(sqlite3.connect(database)) as other:
            for statement in statements:
                other.execute(statement)
            other.commit()
        database.chmod(0o600)
        before[database] = database.read_bytes()
        assert before[database]
    answers = personal.refusals(socket_dir, [database.parent for database in before])
    for (database, content), (status, message) in zip(before.items(), answers, strict=True):
        name = database.parent.name
        assert status == 12 and "another program" in message and "Traceback" not in message, (name, message)
        assert database.read_bytes() == content, name
        assert not {"owner.key", "server.lock", "server.sock"} & {path.name for path in database.parent.iterdir()}, name


def test_a_database_without_its_owner_is_refused_unchanged(used_dir):
    database = used_dir / "teamup.db"
    with closing(sqlite3.connect(database)) as damage:
        damage.execute("DELETE FROM accounts")
        damage.execute("DELETE FROM local_owner")
        damage.commit()
    before = older(database)
    status, message = personal.refused(used_dir)
    assert status == 11 and "Traceback" not in message
    assert database.read_bytes() == before


def test_the_command_line_cannot_disable_the_local_owner(used_dir):
    done = run_server("accounts", "--db", used_dir / "teamup.db", "disable", "owner")
    assert done.returncode == 2 and "local owner" in done.stderr
    with personal.personal_server(used_dir), personal.client(used_dir) as http:
        assert personal.session(http, personal.key(used_dir)).status_code == 200


def test_the_socket_path_of_another_file_survives_the_stop(data_dir):
    """A stop removes its own socket only."""
    process = personal.start(data_dir)
    try:
        personal.wait_ready(data_dir, process)
        (data_dir / "server.sock").unlink()
        (data_dir / "server.sock").write_text("not yours")
        personal.end(process)
        assert (data_dir / "server.sock").read_text() == "not yours"
    finally:
        personal.end(process)


def test_the_update_runner_is_ignored(data_dir, socket_dir):
    runner = socket_dir / "runner.sock"
    env = minimal_env({"TEAMUP_SERVER_UPDATE_SOCKET": str(runner)})
    with (
        personal.recording_listener(runner) as asked,
        personal.personal_server(data_dir, env=env), personal.client(data_dir) as http,
    ):
        token = personal.session(http, personal.key(data_dir)).json()["access_token"]
        console = http.post("/v1/auth/console-session", headers=bearer(token)).json()["access_token"]
        status = http.get("/v1/console/server-updates", headers=bearer(console)).json()
        assert (status["availability"], status["can_deploy"]) == ("unavailable", False)
        assert asked == []


def _garbage(database):
    database.write_bytes(b"not a database " * 300)
    database.chmod(0o600)


def _directory(database):
    database.unlink()
    database.mkdir(0o700)


def _truncated(database):
    database.write_bytes(database.read_bytes()[:5000])


def _missing_table(database):
    with closing(sqlite3.connect(database)) as connection:
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute("DROP TABLE accounts")
        connection.commit()


@pytest.mark.parametrize("damage", [_garbage, _directory, _truncated, _missing_table])
def test_a_damaged_database_is_refused_in_plain_words(used_dir, damage):
    damage(used_dir / "teamup.db")
    status, message = personal.refused(used_dir)
    assert status == 11 and "teamup.db cannot be" in message and "Traceback" not in message


def test_a_database_of_a_newer_version_is_refused_unchanged(used_dir):
    database = used_dir / "teamup.db"
    with closing(sqlite3.connect(database)) as newer:
        newer.execute("PRAGMA user_version = 99")
        newer.execute("ALTER TABLE accounts RENAME COLUMN username TO handle")  # As a newer build may.
        newer.commit()
    before = database.read_bytes()
    status, message = personal.refused(used_dir)
    assert status == 10 and "newer version of TeamUp" in message and "Traceback" not in message
    assert database.read_bytes() == before


@pytest.mark.skipif(os.name == "posix" and os.geteuid() == 0, reason="root opens every file")
@pytest.mark.parametrize("mode", [0, 0o400])
def test_a_database_that_this_user_cannot_open_is_not_called_damaged(used_dir, mode):
    (used_dir / "teamup.db").chmod(mode)
    status, message = personal.refused(used_dir)
    assert status == 13 and "Permission denied" in message and "Traceback" not in message


# What a full disk of macOS and what SQLite itself give. The space is that of the full disk.
FULL = {
    "a new directory": "def full(*_a, **_k): raise OSError(28, 'No space left on device')\npersonal._take_lock = full",
    "the first look": (
        "def full(*_a, **_k): raise CollaborationError('database_unreadable')\n"
        "main.Collaboration.require_personal_database = full\n"
        "class Disk: f_bavail, f_frsize = 0, 4096\npersonal.os.statvfs = lambda _path: Disk"
    ),
    "SQLite's own answer": (
        "import sqlite3\nfrom teamup_core import collaboration as core\n"
        "def full(*_a, **_k):\n"
        "    error = sqlite3.OperationalError('database or disk is full')\n"
        "    error.sqlite_errorcode = sqlite3.SQLITE_FULL\n    raise error\n"
        "core.Collaboration._connect = full"
    ),
}


@pytest.mark.parametrize("change", FULL.values(), ids=FULL)
def test_a_full_disk_is_not_called_damage(used_dir, change):
    before = (used_dir / "teamup.db").read_bytes()
    process = personal.start(used_dir, program=(
        "from teamup_server import main, personal\nfrom teamup_server.collaboration import CollaborationError\n"
        f"{change}\nmain.main()"
    ))
    try:
        message = process.communicate(timeout=PROCESS_START_TIMEOUT)[1]
        assert process.returncode == 14 and "Traceback" not in message, message
    finally:
        personal.end(process)
    assert (used_dir / "teamup.db").read_bytes() == before
