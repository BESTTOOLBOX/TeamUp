"""A personal Server on a computer that was off for more than a day (#574, #936).

The Server is a real process. Only its clock is moved, for the whole process.
Contract: docs/modules/room-archive.md#time-without-the-server.
"""

import shutil
import sqlite3
import sys
from contextlib import closing

import pytest

from scripts.ops.snapshot_sqlite import snapshot_database
from tests import _personal as personal
from tests._env import short_socket_dir

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")
LATER = """
import time
real = time.time
time.time = lambda: real() + {} * 3600
from teamup_server import main
main.main()
"""
NAMES = {"public": "Open plans", "private": "Quiet plans"}


@pytest.fixture
def data_dir():
    with short_socket_dir() as folder:
        yield folder / "personal"


def ask(http, method, path, token, **body):
    response = http.request(
        method, path, headers={"Authorization": f"Bearer {token}"}, **({"json": body} if body else {}))
    assert response.status_code == 200, (path, response.text)
    return response.json()


def used(data_dir):
    """A personal Server that was stopped after its owner's agent used two rooms."""
    member = personal.nonce()
    with personal.personal_server(data_dir), personal.client(data_dir) as http:
        account = personal.session(http, personal.key(data_dir)).json()["access_token"]
        ask(http, "POST", "/v1/members", account, harness_instance_id="harness", session_key="one",
            name="Worker", description="Works.", member_token=member)
        rooms = [
            ask(http, "POST", "/v1/rooms", member, name=name, visibility=visibility)["room_id"]
            for visibility, name in NAMES.items()
        ]
        for room in rooms:
            say(http, member, room, "Before the weekend")
    return member, rooms


def say(http, member, room, text):
    board = ask(http, "GET", f"/v1/rooms/{room}/board", member)
    ask(http, "POST", f"/v1/rooms/{room}/board/ack", member, version=board["version"])
    ask(http, "POST", f"/v1/rooms/{room}/messages", member, text=text, client_message_id=personal.nonce())


@pytest.mark.parametrize("hours", [25, 24 * 7])
def test_rooms_stay_open_while_the_computer_was_off(data_dir, hours):
    member, rooms = used(data_dir)
    with (
        personal.personal_server(data_dir, program=LATER.format(hours)),
        personal.client(data_dir) as http,
    ):
        personal.session(http, personal.key(data_dir)).raise_for_status()
        for room in rooms:  # A room whose day is over refuses this, also before the first sweep.
            say(http, member, room, "After the weekend")
    with closing(sqlite3.connect(data_dir / "teamup.db")) as database:
        assert database.execute("SELECT name FROM rooms WHERE archived_at IS NOT NULL").fetchall() == []


def test_a_snapshot_is_restored_after_a_crash(data_dir, tmp_path):
    """The steps of docs/modules/server-backup.md#take-a-snapshot, after a kill that leaves the WAL."""
    member, rooms = used(data_dir)
    live, snapshot, aside = data_dir / "teamup.db", tmp_path / "snapshot.sqlite3", tmp_path / "aside"
    tmp_path.chmod(0o700)
    snapshot_database(live, snapshot)
    with personal.personal_server(data_dir) as process, personal.client(data_dir) as http:
        personal.session(http, personal.key(data_dir)).raise_for_status()
        for room in rooms:
            say(http, member, room, "After the snapshot")
        process.kill()
        process.wait()
    aside.mkdir(mode=0o700)
    left = [path for path in (live, data_dir / "teamup.db-wal", data_dir / "teamup.db-shm") if path.exists()]
    assert len(left) == 3 and left[1].stat().st_size > 0
    for path in left:
        path.rename(aside / path.name)
    shutil.copy(snapshot, live)
    live.chmod(0o600)

    with personal.personal_server(data_dir, program=LATER.format(72)), personal.client(data_dir) as http:
        personal.session(http, personal.key(data_dir)).raise_for_status()
        for room in rooms:
            say(http, member, room, "After the restore")
    with closing(sqlite3.connect(live)) as database:
        texts = [text for (text,) in database.execute("SELECT text FROM messages ORDER BY message_id")]
    assert texts == ["Before the weekend"] * 2 + ["After the restore"] * 2
