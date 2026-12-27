"""A desktop app with several saved profiles, each with its own Server, Client and agent.

`Desk` runs the app's own main.cjs through `_desktop_host.cjs`. The profiles are written
with every discoverable harness driver disabled, like every test Client configuration, and
the app starts their Clients itself through launch.py.
"""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path

import httpx
from anyio.from_thread import start_blocking_portal

from tests.scenarios._scenario_browser import account_cli, browser_page
from tests.scenarios._stack import (
    ROOT,
    Developer,
    Server,
    allow,
    clean_env,
    new_secret,
    tool,
    wait_for,
)

HOST = ROOT / "tests/scenarios/_desktop_host.cjs"
MAINS = {
    "macos": ROOT / "client/macos/desktop/main.cjs",
    "wsl": ROOT / "client/windows-wsl/desktop/main.cjs",
}


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


class Profile:
    """One saved connection: a Server of its own, an account, and an agent's binding."""

    def __init__(self, ws, bin_dir, name):
        self.ws, self.name = ws, name
        self.account = name.lower()
        self.password = new_secret()
        self.server = Server(
            ws, {}, bin_dir=bin_dir, db=ws.path(f"{self.account}.db")
        )
        account_cli(self.server, "create", self.account, password=self.password)
        self.server.start()
        self.developer = Developer(
            ws, self.account, self.server, bin_dir=bin_dir, credentials=False, notify=False
        )
        self.config = self.developer.config_path
        self.id = str(uuid.uuid4())

    @property
    def record(self):
        return {
            "id": self.id, "name": self.name, "provider": "http", "mode": "native",
            "fields": {"url": self.server.url}, "config": str(self.config),
        }


class Desk:
    """The running app. The first profile is the original one."""

    def __init__(self, ws, bin_dir, profiles, *, platform="macos", extra=()):
        self.ws, self.bin_dir, self.profiles = ws, bin_dir, list(profiles)
        self.platform = platform
        self.state = ws.path(f"launcher-{platform}")
        self.user_data = ws.path(f"desktop-{platform}")
        self.key = new_secret()
        self.user_data.mkdir(mode=0o700)
        self.catalog.parent.mkdir(mode=0o700, exist_ok=True)
        self.catalog.write_text(json.dumps({
            "profiles": [*(profile.record for profile in self.profiles[1:]), *extra],
            "active": "default",
        }))

    @property
    def catalog(self):
        """The bridge's own file name: one catalog for each original profile."""
        namespace = "" if self.platform == "macos" else "default"
        base = json.dumps([str(self.profiles[0].config), namespace], separators=(",", ":"))
        key = hashlib.sha256(base.encode()).hexdigest()[:16]
        folder = self.state if self.platform == "macos" else self.user_data
        return folder / f"connections-{key}.json"

    @contextmanager
    def running(self):
        node = shutil.which("node")
        assert node is not None, "Node.js is required to run the desktop app's main process"
        self.proc = self.ws.spawn("desktop", [
            node, str(HOST), str(MAINS[self.platform]), str(self.user_data), self.key,
        ], clean_env() | {
            "TEAMUP_DESKTOP_RUNTIME": str(self.bin_dir),
            "TEAMUP_DESKTOP_CONFIG": str(self.profiles[0].config),
            "TEAMUP_DESKTOP_STATE_DIR": str(self.state),
        })
        try:
            started = wait_for(self._started, self.proc, allow(30), "desktop window")
            self.page_url = started["page"]
            with httpx.Client(
                base_url=f"http://127.0.0.1:{started['port']}", trust_env=False, timeout=allow(20),
                headers={"Authorization": f"Bearer {self.key}"},
            ) as self.control:
                yield self
        finally:
            self.proc.stop()

    def _started(self):
        for line in self.proc.text().splitlines():
            with suppress(json.JSONDecodeError):
                return json.loads(line)
        return None

    def tell(self, op, **values):
        response = self.control.post("/", json={"op": op, **values})
        assert response.status_code == 200, response.status_code
        return response.json()

    def origin(self, profile):
        """The page origin of a profile, as docs/modules/profile-switching.md defines it."""
        if profile is self.profiles[0]:
            return "teamup://console"
        digest = hashlib.sha256(str(profile.config).encode()).hexdigest()[:16]
        return f"teamup://console-{digest}"

    def selected(self):
        return json.loads(self.catalog.read_text())["active"]

    # Clients -----------------------------------------------------------------

    def launcher_folder(self, profile):
        socket = profile.developer.socket_path
        resolved = socket.parent.resolve() / socket.name
        return self.state / hashlib.sha256(os.fsencode(resolved)).hexdigest()[:24]

    def client_pid(self, profile):
        with suppress(FileNotFoundError, ValueError):
            pid = int((self.launcher_folder(profile) / "client.pid").read_text())
            return pid if alive(pid) else None
        return None

    @contextmanager
    def slow_launch(self, profile):
        """Hold the launcher's own lock, so that opening this profile does not end."""
        import fcntl  # Not on native Windows, whose app starts its Clients another way.

        folder = self.launcher_folder(profile)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        descriptor = os.open(folder / "launch.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            os.close(descriptor)

    def stop_clients(self):
        """End every Client the launcher started, and prove that each one is gone."""
        pids = set()
        for file in self.state.glob("*/client.pid"):
            with suppress(ValueError):
                pids.add(int(file.read_text()))
        for pid in pids:
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGTERM)
        deadline = time.monotonic() + allow(20)
        while any(map(alive, pids)) and time.monotonic() < deadline:
            time.sleep(0.05)
        left = {pid for pid in pids if alive(pid)}
        assert not left, f"Clients still running: {left}"


def broken_record(ws, name="Broken"):
    """A saved connection whose profile file cannot be read by a Client."""
    folder = ws.path(name.lower().replace(" ", "-"))
    folder.mkdir(mode=0o700)
    config = folder / "client.json"
    config.touch(mode=0o600)
    config.write_text("{}")
    return {
        "id": str(uuid.uuid4()), "name": name, "provider": "http", "mode": "native",
        "fields": {"url": "http://127.0.0.1:9"}, "config": str(config),
    }


def processes_below(root: Path):
    """Command lines of this user's processes that name the scenario's own folder."""
    listed = subprocess.run(
        ["ps", "-A", "-o", "pid=,command="], capture_output=True, text=True, check=True,
        env=clean_env(), timeout=allow(10),
    ).stdout
    return [line.strip() for line in listed.splitlines() if str(root) in line and "ps -A" not in line]


# A page opened by the host moves when the host says so, as Electron's window does.
FOLLOW = """
if (window === window.top) (async () => {
  for (;;) {
    try { location.replace(await (await fetch("/__navigate")).text()); return; } catch { await new Promise(r => setTimeout(r, 200)); }
  }
})();
"""


@contextmanager
def desk_window(desk, *, required=False):
    """The app's window: a real page that follows the host from profile to profile."""
    port = desk.control.base_url.port
    origins = [
        f"http://{desk.origin(profile).removeprefix('teamup://')}.localhost:{port}"
        for profile in desk.profiles
    ]
    with browser_page(*origins, redact=[p.password for p in desk.profiles], required=required) as (page, expect):
        page.add_init_script(FOLLOW)
        page.goto(desk.page_url)
        yield page, expect


def page_until(page, check, what, seconds=30):
    """Wait for something outside the page while the page goes on.

    Its requests pass through Playwright in this thread, so a plain sleep would stop them.
    """
    deadline = time.monotonic() + allow(seconds)
    while not (answer := check()):
        assert time.monotonic() < deadline, f"Timed out waiting for {what}"
        page.wait_for_timeout(50)
    return answer


def choose(page, name, action="Connect"):
    """Settings, the connection's row, and its button."""
    if not page.locator("#app-settings").evaluate("dialog => dialog.open"):
        page.locator("#open-settings").click()
    page.locator("#profile-list button", has_text=name).click()
    page.locator("#profile-actions").get_by_role("button", name=action, exact=True).click()


def sign_in(page, profile):
    page.locator("#sign-in-username").fill(profile.account)
    page.locator("#sign-in-password").fill(profile.password)
    page.locator("#sign-in-submit").click()


@contextmanager
def agent_of(profile):
    """An agent's MCP session on this profile's Client, usable beside the browser.

    Playwright's synchronous page and an event loop cannot share a thread. The session's
    task group would wrap a failure of the scenario, so it leaves by itself.
    """
    failure = None
    with (
        start_blocking_portal() as portal,
        portal.wrap_async_context_manager(profile.developer.agent()) as session,
    ):
        try:
            yield lambda operation, **arguments: portal.call(lambda: tool(session, operation, **arguments))
        except Exception as error:  # noqa: BLE001 - raised again below
            failure = error
    if failure:
        raise failure
