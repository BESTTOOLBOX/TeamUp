"""The desktop's own programs on a clean home, from the first-run choice to a Console (#574).

The settings helper and the launchers run as the desktop hosts run them.
"""

import json
import stat
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._personal_client import server_pids
from tests._source import ROOT
from tests.scenarios._stack import wait_for

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")
MACOS, WSL = "client/macos/desktop", "client/windows-wsl/desktop"
BIN = Path(sys.executable).parent


class Home:
    def __init__(self, ws):
        self.path = ws.path("home")
        self.path.mkdir(0o700)
        self.env = minimal_env() | {"HOME": str(self.path)}
        self.profile = self.path / ".config/teamup/client.json"
        self.data_dir = self.path / ".teamup/personal"
        self.state = self.path / "state"

    def helper(self, op, **request):
        done = subprocess.run(
            [sys.executable, "-m", "teamup_client.settings", str(ROOT / "client/shared/desktop/ssh.py")],
            input=json.dumps({"op": op, **request}) + "\n", env=self.env, check=True,
            capture_output=True, text=True, timeout=2 * PROCESS_START_TIMEOUT,
        )
        return json.loads(done.stdout)

    def personal(self, op):
        return self.helper(op, provider="personal", values={}, config=str(self.profile))

    def launch(self, desktop, profile=None):
        return subprocess.run(
            [sys.executable, str(ROOT / desktop / "launch.py"), "--config", str(profile or self.profile),
             "--client", str(BIN / "teamup-client"), "--state-dir", str(self.state)],
            env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
            timeout=2 * PROCESS_START_TIMEOUT,
        )

    def stop_clients(self):
        """End the Clients that the launchers started, by the process IDs they wrote."""
        for pidfile in self.state.glob("*/client.pid"):
            pid = int(pidfile.read_text())
            subprocess.run(["kill", str(pid)], env=self.env, check=False, capture_output=True)
        wait_for(lambda: not server_pids(self.data_dir), timeout=40, what="the Server's end")


@pytest.fixture
def home(ws):
    home = Home(ws)
    yield home
    home.stop_clients()


def state(launched):
    """What the Console answers at the address that a launcher printed."""
    assert launched.returncode == 0, launched.stderr
    address, *private = launched.stdout.splitlines()
    origin, _, bearer = address.partition("/#")
    transport = httpx.HTTPTransport(uds=private[0]) if private else None
    with httpx.Client(base_url=origin, headers={"Authorization": f"Bearer {bearer}"},
                      trust_env=False, timeout=21, transport=transport) as http:
        return http.get("/api/login").json()["state"], http.get("/api/workspace").status_code


@pytest.mark.parametrize("desktop", [MACOS, WSL])
def test_the_choice_leads_to_a_signed_in_console(home, desktop):
    assert "personal" in [form["id"] for form in home.helper("describe")["providers"]]
    # A test starts the Server for real, publishes nothing and leaves nothing running.
    assert home.personal("test") == {"state": "ready"}
    assert not home.profile.exists() and server_pids(home.data_dir) == []
    assert home.personal("setup") == {"state": "ready"}
    assert server_pids(home.data_dir) == []
    saved = json.loads(home.profile.read_text())
    assert saved["personal_server"] == str(home.data_dir)
    assert set(saved) == {"personal_server", "socket_path", "bindings"}
    assert stat.S_IMODE(home.profile.stat().st_mode) == 0o600
    assert state(home.launch(desktop)) == ("ready", 200)
    # The desktop opens again and finds the same Client.
    assert state(home.launch(desktop)) == ("ready", 200)
    assert len(server_pids(home.data_dir)) == 1


@pytest.mark.parametrize("desktop", [MACOS, WSL])
def test_a_refused_folder_has_its_own_status_and_code(home, desktop):
    assert home.personal("setup") == {"state": "ready"}
    home.data_dir.chmod(0o755)
    assert home.personal("test") == {"error": "personal_server_refused"}
    launched = home.launch(desktop)
    assert launched.returncode == 84 and launched.stdout == ""
    home.data_dir.chmod(0o700)
    assert state(home.launch(desktop)) == ("ready", 200)


def test_a_group_writable_local_directory_does_not_stop_the_first_run(home):
    """With umask 002, which is common on Linux, the group can write to ~/.local."""
    (home.path / ".local/share").mkdir(parents=True)
    for directory in (".local", ".local/share"):
        (home.path / directory).chmod(0o775)
    assert home.personal("setup") == {"state": "ready"}
    assert state(home.launch(MACOS)) == ("ready", 200)
    assert home.data_dir.parent.stat().st_mode & 0o777 == 0o700


def test_two_launchers_at_once_start_one_client_and_one_server(home):
    assert home.personal("setup") == {"state": "ready"}
    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(home.launch, [MACOS, MACOS])
    assert state(first) == state(second) == ("ready", 200)
    assert first.stdout == second.stdout
    assert len(server_pids(home.data_dir)) == 1


def test_two_profiles_launched_at_once_share_one_server(home):
    """The original profile and a second connection of the same kind."""
    assert home.personal("setup") == {"state": "ready"}
    other = home.path / ".config/teamup/profiles/0123456789abcdef/client.json"
    assert home.helper("create", provider="personal", values={}, config=str(other)) == {"state": "ready"}
    with ThreadPoolExecutor(2) as pool:
        launched = list(pool.map(home.launch, [MACOS, MACOS], [home.profile, other]))
    assert [state(one) for one in launched] == [("ready", 200)] * 2
    assert launched[0].stdout != launched[1].stdout
    wait_for(lambda: len(server_pids(home.data_dir)) == 1, timeout=10, what="one Server")


def test_a_test_beside_a_running_server_leaves_it_alone(home):
    assert home.personal("setup") == {"state": "ready"}
    assert state(home.launch(MACOS)) == ("ready", 200)
    running = server_pids(home.data_dir)
    assert home.personal("test") == {"state": "ready"}
    assert server_pids(home.data_dir) == running
    assert state(home.launch(MACOS)) == ("ready", 200)
