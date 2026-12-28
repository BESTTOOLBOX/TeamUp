"""NS-55: the window says why the personal Server cannot be used, and never looks empty (#574).

Contract: "While the Server is unavailable" in docs/modules/personal-server.md. A person
who sees "0 rooms" may believe that everything is lost, and delete the folder.
"""

import os
import re
import sqlite3
import sys
from contextlib import ExitStack, closing, contextmanager

import pytest

from tests._personal_client import foreign_service, talk
from tests.scenarios._desktop_switch import Desk, desk_window
from tests.scenarios.nightly.test_ns54_switch_personal import Personal

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")


def _version(data_dir, version):
    with closing(sqlite3.connect(data_dir / "teamup.db")) as database:
        before = database.execute("PRAGMA user_version").fetchone()[0]
        database.execute(f"PRAGMA user_version = {version}")
    return before


@contextmanager
def newer(data_dir):
    before = _version(data_dir, 99)
    yield
    _version(data_dir, before)


@contextmanager
def _replaced(path, content):
    before = path.read_bytes()
    path.write_bytes(content)
    yield
    assert path.read_bytes() == content  # Nothing repaired or removed it.
    path.write_bytes(before)


def damaged(data_dir):
    return _replaced(data_dir / "teamup.db", b"not a database " * 300)


def bad_key(data_dir):
    return _replaced(data_dir / "owner.key", b"short")


@contextmanager
def foreign(data_dir):
    path = data_dir / "server.sock"
    path.unlink(missing_ok=True)
    path.write_text("someone's notes")
    yield
    assert path.read_text() == "someone's notes"
    path.unlink()


@contextmanager
def open_folder(data_dir):
    data_dir.chmod(0o755)
    yield
    data_dir.chmod(0o700)


CASES = {
    "A": (newer, "a newer version of TeamUp"),
    "B": (damaged, "It may be damaged"),
    "C": (foreign, "belongs to another program"),
    "D": (open_folder, "its permissions are wrong"),
    "E": (bad_key, "cannot start"),
    "F": (foreign_service, "Another program answered"),
}


@pytest.mark.parametrize("cause, reason", [
    pytest.param(*case, id=case[0].__name__, marks=pytest.mark.scenario(
        f"NS-55{letter}", "The window says why the personal Server cannot be used"))
    for letter, case in CASES.items()
])
def test_the_window_says_why_and_comes_back_after_the_repair(ws, workspace_venv, cause, reason):
    mine = Personal(ws)
    mine.client.python = str(workspace_venv / "python")  # Its Server is beside it.
    with mine.client.console():
        talk(mine.client)
    desk = Desk(ws, workspace_venv, [mine])
    try:
        with ExitStack() as broken, ExitStack() as opened:
            broken.enter_context(cause(mine.client.data_dir))
            app = opened.enter_context(desk.running())
            page, expect = opened.enter_context(desk_window(app))
            notice, status = page.locator("#connection-problem-text"), page.locator("#connection")
            rooms, sessions = page.locator("#rooms"), page.locator("#sessions-title")
            expect(notice).to_contain_text(reason, timeout=40_000)
            for part in (".teamup/personal", "Do not delete it."):
                expect(notice).to_contain_text(part)
            expect(status).to_have_text("Server unavailable")
            expect(rooms).to_have_text("Your rooms cannot be shown while the Server is unavailable.")
            expect(page.locator("#rooms-title")).to_have_text("Rooms")
            expect(sessions).to_have_text("My sessions")
            page.wait_for_timeout(6_000)  # It stays through the page's next readings.
            expect(status).to_have_text("Server unavailable")
            if folder := os.environ.get("TEAMUP_NS55_PICTURES"):
                page.screenshot(path=f"{folder}/{cause.__name__}.png")
            shown = page.locator("body").inner_text()
            assert not (wrong := re.search(r".*(\(0\)|Client ready|No team rooms).*", shown)), wrong[0]
            assert str(mine.client.data_dir) not in page.content()
            # The cause is repaired. The Client tries again by itself, and the same page follows.
            broken.close()
            expect(rooms).to_contain_text("Local", timeout=60_000)
            expect(page.locator("#rooms-title")).to_have_text("Rooms (1)")
            expect(page.locator("#connection-problem")).to_be_hidden()
            expect(status).not_to_have_text("Server unavailable")
            expect(sessions).to_have_text("My sessions (2)")
            expect(page.locator("#retired-summary")).to_have_text("Retired sessions (0)")
    finally:
        desk.stop_clients()


EMPTY = re.compile(r"\(0\)|Client ready|No team rooms|No rooms available|No registered sessions")
WATCH = """
window.seen = new Set();
addEventListener("DOMContentLoaded", () => {
  const read = () => { for (const line of document.body.innerText.split("\\n")) window.seen.add(line); };
  new MutationObserver(read).observe(document.body, {subtree: true, childList: true, characterData: true, attributes: true});
});
"""


@pytest.mark.scenario("NS-55G", "The window says that a slow personal Server is starting")
def test_the_window_says_that_a_slow_server_is_starting(ws, workspace_venv):
    import fcntl  # Not on native Windows.

    mine = Personal(ws)
    mine.client.python = str(workspace_venv / "python")
    with mine.client.console():
        talk(mine.client)
    desk = Desk(ws, workspace_venv, [mine])
    try:
        with ExitStack() as opened:
            # Somebody holds the directory's lock and has no socket yet, as a slow Server does.
            lock = opened.enter_context(open(mine.client.data_dir / "server.lock", "rb+"))
            fcntl.flock(lock, fcntl.LOCK_EX)
            app = opened.enter_context(desk.running())
            page, expect = opened.enter_context(desk_window(app))
            page.add_init_script(WATCH)
            page.reload()
            status, rooms = page.locator("#connection"), page.locator("#rooms")
            expect(status).to_have_text("Server starting…", timeout=15_000)
            expect(page.locator("#connection-problem-text")).to_contain_text("is starting")
            expect(rooms).to_have_text("Your rooms appear when the Server has started.")
            expect(page.locator("#sessions-title")).to_have_text("My sessions")
            if folder := os.environ.get("TEAMUP_NS55_PICTURES"):
                page.screenshot(path=f"{folder}/starting.png")
            fcntl.flock(lock, fcntl.LOCK_UN)
            expect(rooms).to_contain_text("Local", timeout=60_000)
            expect(page.locator("#rooms-title")).to_have_text("Rooms (1)")
            expect(page.locator("#connection-problem")).to_be_hidden()
            # At no moment did the page look empty. Its own list of retired sessions may be.
            seen = page.evaluate("[...window.seen]")
            assert "Server starting…" in seen
            assert not [line for line in seen if EMPTY.search(line) and "Retired" not in line]
    finally:
        desk.stop_clients()
