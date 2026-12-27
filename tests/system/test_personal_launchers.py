"""Both desktop launchers with a personal profile whose Server does not work (#574).

Contract: docs/modules/personal-server.md, "Sign-in". With a saved session the window opens
and shows the Server as unavailable, whatever is wrong with the Server.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext, suppress

import httpx
import pytest

from tests import _personal as server
from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._personal_client import Desk, server_pids, works
from tests._source import ROOT
from tests.scenarios._stack import wait_for

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")
LAUNCHERS = ["client/macos/desktop", "client/windows-wsl/desktop"]
CLIENT = """
import sys
from pathlib import Path
from teamup_client import _personal, main
_personal.server_command = lambda: {program}
main.main()
"""


def executable(path, code):
    """A program that runs this code. Its Python can have a space in its path."""
    source = path.with_suffix(".py")
    source.write_text(code)
    path.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{source}" "$@"\n')
    path.chmod(0o700)
    return path


def client_with(desk, program_code):
    """The real Client, with another program in the place of ``teamup-server``."""
    program = None
    if program_code is not None:
        program = f"Path({str(executable(desk.home / 'server', program_code))!r})"
    return executable(desk.home / "client", CLIENT.format(program=program))


@contextmanager
def silent_listener(path):
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        path.chmod(0o600)
        listener.listen()
        try:
            yield
        finally:
            path.unlink(missing_ok=True)


# The Server ends with its pipe, like the real one, but never serves.
HANGS = "import sys; sys.stdin.read()"
SERVERS = {
    "no command": (None, lambda path: nullcontext()),
    "a start that hangs": (HANGS, lambda path: nullcontext()),
    "a listener without a proof": (None, lambda path: server.recording_listener(path)),
    "a silent listener": (None, silent_listener),
}


@pytest.fixture
def desk(ws):
    desk = Desk(ws)
    yield desk
    for pidfile in desk.home.glob("state*/*/client.pid"):
        pid = pidfile.read_text().strip()
        # A Client that ended leaves its file, and its number may be another program's by now.
        shown = subprocess.run(["ps", "-ww", "-o", "command=", "-p", pid], check=False, capture_output=True, text=True)
        if str(desk.profile) in shown.stdout:
            with suppress(ProcessLookupError):
                os.kill(int(pid), signal.SIGKILL)


def launch(desk, launcher, client):
    return subprocess.run(
        [sys.executable, str(ROOT / launcher / "launch.py"), "--config", str(desk.profile),
         "--client", str(client), "--state-dir", str(desk.home / "state")],
        env=minimal_env(home=desk.home), stdin=subprocess.DEVNULL, capture_output=True, text=True,
        check=False, timeout=2 * PROCESS_START_TIMEOUT,
    )


@pytest.mark.parametrize("launcher", LAUNCHERS, ids=["macos", "wsl"])
@pytest.mark.parametrize("broken", SERVERS)
def test_a_saved_session_opens_the_window_without_a_working_server(desk, launcher, broken):
    with desk.console() as http:
        assert works(http)
    wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")
    token = desk.saved()["account_token"]
    program, listener = SERVERS[broken]
    with listener(desk.data_dir / "server.sock"):
        asked = time.monotonic()
        launched = launch(desk, launcher, client_with(desk, program))
        assert launched.returncode == 0, launched.stderr
        assert time.monotonic() - asked < 20  # As long as a first start waits.
        address, *private = launched.stdout.splitlines()
        origin, _, bearer = address.partition("/#")
        transport = httpx.HTTPTransport(uds=private[0]) if private else None
        with httpx.Client(base_url=origin, headers={"Authorization": f"Bearer {bearer}"},
                          trust_env=False, timeout=21, transport=transport) as http:
            assert http.get("/api/login").json()["state"] == "ready"
            shown = http.get("/api/workspace").json()
            assert {agent["state"] for agent in shown["sessions"]} == {"unavailable"}
            assert http.get("/api/versions").json()["server_state"] == "unavailable"
    assert desk.saved()["account_token"] == token


@pytest.mark.parametrize("launcher", LAUNCHERS, ids=["macos", "wsl"])
def test_a_first_start_without_a_server_ends_before_the_launcher_gives_up(desk, launcher):
    """The Client's own answer arrives: it is gone, and its log names the reason."""
    launched = launch(desk, launcher, client_with(desk, None))
    assert launched.returncode != 0
    [log] = desk.home.glob("state/*/client.log")
    assert "The personal Server did not start" in log.read_text()
    [pidfile] = desk.home.glob("state/*/client.pid")
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)


@pytest.mark.parametrize("saved", [False, True], ids=["first start", "saved session"])
def test_a_client_that_is_stopped_while_it_waits_ends_at_once(desk, saved):
    if saved:
        with desk.console() as http:
            assert works(http)
        wait_for(lambda: not server_pids(desk.data_dir), timeout=20, what="the Server's end")
    marker = desk.home / "started"
    client = client_with(desk, f"open({str(marker)!r}, 'w').close()\n{HANGS}")
    process = subprocess.Popen(
        [str(client), "serve", "--config", str(desk.profile), "--desktop-console"],
        env=minimal_env(home=desk.home), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True,
    )
    try:
        deadline = time.monotonic() + PROCESS_START_TIMEOUT
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert marker.exists()
        process.terminate()
        asked = time.monotonic()
        printed, _ = process.communicate(timeout=PROCESS_START_TIMEOUT)
        assert time.monotonic() - asked < 4  # Below both waits, of 5 and of 20 seconds.
        assert process.returncode == 0 and printed == ""
    finally:
        process.kill()
        process.wait()
