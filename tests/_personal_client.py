"""Real Clients on a personal Server, for the system tests and the scenarios (#574)."""

import asyncio
import json
import os
import re
import secrets
import signal
import subprocess
import sys
from contextlib import asynccontextmanager, contextmanager, suppress

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client.ipc import ClientError, call

from tests import _personal as server
from tests._env import PROCESS_START_TIMEOUT, isolated_client_config, minimal_env
from tests.scenarios._stack import wait_for

LAUNCH = re.compile(r"^(http://127\.0\.0\.1:\d+)/#(\S+)(?:\n(/tmp/teamup-console-\S+/login\.sock))?$", re.MULTILINE)


def binding(name):
    return {
        "binding_key": secrets.token_urlsafe(32), "member_token": secrets.token_urlsafe(32),
        "harness_instance_id": name, "session_key": name,
    }


class Desk:
    def __init__(self, ws, name="client", data_dir=None, python=sys.executable, **fields):
        self.ws, self.python = ws, str(python)
        self.home = ws.path(name)
        self.home.mkdir(0o700)
        self.data_dir = data_dir or ws.path("personal")
        self.socket = self.home / "client.sock"
        self.profile = self.home / "client.json"
        self.bindings = [binding(f"{name}-one"), binding(f"{name}-two")]
        self.profile.write_text(json.dumps(isolated_client_config({
            "socket_path": str(self.socket), "bindings": self.bindings,
            **({"personal_server": str(self.data_dir)} if not fields else fields),
        })))
        self.profile.chmod(0o600)

    def saved(self):
        return json.loads(self.profile.read_text())

    def spawn(self, flag="--desktop-console"):
        return self.ws.spawn(
            self.home.name,
            [self.python, "-m", "teamup_client.main", "serve", "--config", str(self.profile),
             *([flag] if flag else [])],
            minimal_env() | {"HOME": str(self.home)},
        )

    @contextmanager
    def console(self, flag="--desktop-console"):
        """The Client's Console. Without a flag it is attached to a Client that serves none."""
        process = self.spawn(flag)
        try:
            if flag:
                launch = wait_for(lambda: LAUNCH.search(process.text()), process, PROCESS_START_TIMEOUT, "the Console")
            else:
                wait_for(self.socket.exists, process, PROCESS_START_TIMEOUT, "the Client's socket")
                launch = LAUNCH.search(self.command("console-endpoint").stdout)
            origin, bearer, private = launch.groups()
            transport = httpx.HTTPTransport(uds=private) if private else None
            with httpx.Client(
                base_url=origin, headers={"Authorization": f"Bearer {bearer}", "Origin": origin},
                timeout=21, trust_env=False, transport=transport,
            ) as http:
                http.process = process
                yield http
        finally:
            process.stop()

    def ask(self, who, method, **params):
        return asyncio.run(call(self.socket, self.bindings[who]["binding_key"], method, params))

    @asynccontextmanager
    async def agent(self, who):
        """A real MCP process bound to one of this Client's sessions."""
        launch = StdioServerParameters(
            command=self.python, args=["-m", "teamup_mcp.main"],
            env=minimal_env(home=self.home) | {
                "TEAMUP_SOCKET": str(self.socket), "TEAMUP_BINDING_KEY": self.bindings[who]["binding_key"],
            },
        )
        async with stdio_client(launch) as streams, ClientSession(*streams) as session:
            await session.initialize()
            yield session

    def command(self, *arguments):
        return subprocess.run(
            [self.python, "-m", "teamup_client.main", *arguments[:1],
             "--config", str(self.profile), *arguments[1:]],
            env=minimal_env(home=self.home), stdin=subprocess.DEVNULL, capture_output=True, text=True,
            timeout=PROCESS_START_TIMEOUT, check=False,
        )


def server_pids(data_dir):
    """The processes that serve this directory."""
    listing = subprocess.run(["ps", "-axww", "-o", "pid=,command="], env=minimal_env(), capture_output=True, text=True, check=True)
    # The whole path: a directory beside this one can begin with the same name.
    # It is shown as it was given, which can lead through a link.
    names = "|".join(re.escape(str(path)) for path in {data_dir, data_dir.resolve()})
    serves = re.compile(rf"personal --data-dir (?:{names})(?= --|\s*$)")
    return [int(line.split()[0]) for line in listing.stdout.splitlines() if serves.search(line)]


def works(http):
    """Whether the Console opens and reaches its Server. It answers 200 without one too."""
    return (
        http.get("/api/workspace").status_code == 200
        # "unknown": it answered, but was installed without a version, as in CI.
        and http.get("/api/versions").json()["server_state"] in {"ready", "unknown"}
    )


def register(desk, who, name):
    return desk.ask(who, "register", name=name, description="Tests a personal Server.")["member_id"]


def talk(desk):
    """Two agents register, meet in a room and hear each other."""
    for who, name in enumerate(("Builder", "Reviewer")):
        register(desk, who, name)
    room = desk.ask(0, "create_room", name="Local", rules="Be kind.", protocol="Say hello.")["room_id"]
    desk.ask(1, "join_room", room_id=room)
    for who, text in enumerate(("Hello from one", "Hello from two")):
        version = desk.ask(who, "get_board", room_id=room)["version"]
        desk.ask(who, "ack_board", room_id=room, version=version)
        desk.ask(who, "send_message", room_id=room, text=text, client_message_id=f"m{who}")
    return room


def heard(desk, who, room):
    messages = desk.ask(who, "read_messages", room_id=room)["messages"]
    return [message["text"] for message in messages if message["text"].startswith("Hello")]


BOTH = ["Hello from one", "Hello from two"]


def eventually(process, ask, what):
    """The first answer after an outage, which an agent sees as a refusal to retry."""
    def answer():
        try:
            return ask()
        except ClientError as error:
            assert error.code == "unavailable", error.code
            return None

    return wait_for(answer, process, 40, what)


@contextmanager
def foreign_service(data_dir, answer=None):
    """Another program holds the directory's lock and listens at the Server's path."""
    import fcntl  # Windows collects this file, and it has no such module.

    with open(data_dir / "server.lock", "a+b") as lock:
        (data_dir / "server.lock").chmod(0o600)

        def locked():
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                for pid in server_pids(data_dir):
                    with suppress(ProcessLookupError):  # It ended by itself meanwhile.
                        os.kill(pid, signal.SIGKILL)
                return False
            return True

        wait_for(locked, timeout=20, what="the lock")
        (data_dir / "server.sock").unlink(missing_ok=True)
        with server.recording_listener(data_dir / "server.sock", answer) as received:
            yield received


def assert_only_challenges(received, known):
    got = b"".join(received)
    assert not any(secret.encode() in got for secret in known)
    assert set(re.findall(rb"^[A-Z]+ (\S+) HTTP", got, re.MULTILINE)) == {b"/v1/personal/challenge"}
