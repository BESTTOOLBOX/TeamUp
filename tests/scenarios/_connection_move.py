"""One Workspace whose connection is changed in place, with real processes (#577).

The Server, the Client, the agent's MCP process and the settings helper are the real
ones. The HTTPS side is a TLS listener in front of the Server that keeps every byte the
Client sent and can hold one request. The SSH side is either a small program that speaks
the desktop's forward protocol or the packaged one over a real OpenSSH server.
"""

import asyncio
import hashlib
import json
import os
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import asynccontextmanager, closing, contextmanager, suppress
from itertools import pairwise
from pathlib import Path
from uuid import uuid4

import httpx

from tests._env import minimal_env
from tests._tls import Authority
from tests.scenarios._binding_handoff import Installation
from tests.scenarios._scenario_browser import account_cli
from tests.scenarios._stack import (
    ROOT,
    Api,
    FakeHarness,
    Server,
    allow,
    clean_env,
    command,
    new_secret,
    wait_for,
    wake_prompts,
)

# Forwards its private socket to the port written in the file beside it, as the packaged
# OpenSSH program does: "ready", then until its input closes. A word in the file instead of
# a port is the error it reports.
FORWARD = """
import argparse, os, socket, sys, threading
from pathlib import Path
p = argparse.ArgumentParser()
p.add_argument("--socket", type=Path)
p.add_argument("--verify-stopped", action="store_true")
a, _ = p.parse_known_args()
if a.verify_stopped:
    sys.exit(a.socket.exists())
target = Path(__file__).with_suffix(".target").read_text().strip()
if not target.isdigit():
    print(target, flush=True)
    sys.exit(1)
a.socket.unlink(missing_ok=True)
s = socket.socket(socket.AF_UNIX)
os.umask(0o077)
s.bind(str(a.socket))
s.listen(128)
def copy(x, y):
    try:
        while data := x.recv(65536):
            y.sendall(data)
    except OSError:
        pass
    for z in (x, y):
        try:
            z.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
def serve():
    while True:
        c, _ = s.accept()
        try:
            t = socket.create_connection(("127.0.0.1", int(target)))
        except OSError:
            c.close()
            continue
        for pair in ((c, t), (t, c)):
            threading.Thread(target=copy, args=pair, daemon=True).start()
threading.Thread(target=serve, daemon=True).start()
print("ready", flush=True)
sys.stdin.read()
a.socket.unlink(missing_ok=True)
"""


_BODY = b'{"error": {"code": "not_found", "message": "The resource was not found."}}'
NOT_FOUND = (
    b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nContent-Length: "
    + str(len(_BODY)).encode() + b"\r\n\r\n" + _BODY
)


class Https:
    """The team's HTTPS address: TLS in front of a Server, with a record of what arrived."""

    def __init__(self, context, port):
        self.context, self.target = context, port
        self.sent = bytearray()
        self.down = False
        self.without_identity = False  # Answer like a Server from before #577.
        self._needle, self._skip = None, 0
        self.held, self.release = threading.Event(), threading.Event()
        self._lock = threading.Lock()
        self._open = set()
        self.listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.url = f"https://127.0.0.1:{self.listener.getsockname()[1]}"
        threading.Thread(target=self._accept, daemon=True).start()

    def hold(self, needle, *, skip=0):
        """Stop the request that starts with ``needle``, after ``skip`` others like it."""
        self.held, self.release = threading.Event(), threading.Event()
        self._skip, self._needle = skip, needle

    def let_go(self):
        self._needle = None
        self.release.set()

    def cut(self):
        """Refuse new connections and end the open ones."""
        self.down = True
        with self._lock:
            open_now = list(self._open)
        for one in open_now:
            with suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)

    def mend(self):
        self.down = False

    def _accept(self):
        with suppress(OSError):
            while True:
                raw, _ = self.listener.accept()
                threading.Thread(target=self._serve, args=(raw,), daemon=True).start()

    def _serve(self, raw):
        if self.down:
            raw.close()
            return
        with (
            suppress(OSError),
            self.context.wrap_socket(raw, server_side=True) as client,
            socket.create_connection(("127.0.0.1", self.target)) as server,
        ):
            with self._lock:
                self._open |= {client, server}
            back = threading.Thread(target=self._copy, args=(server, client), daemon=True)
            back.start()
            try:
                while data := client.recv(65536):
                    with self._lock:
                        self.sent += data
                        stop = self._needle is not None and data.startswith(self._needle)
                        if stop and self._skip:
                            self._skip, stop = self._skip - 1, False
                    if self.without_identity and data.startswith(b"GET /v1/server-identity"):
                        client.sendall(NOT_FOUND)
                        continue
                    if stop:
                        self.held.set()
                        self.release.wait(allow(60))
                    server.sendall(data)
            finally:
                with self._lock:
                    self._open -= {client, server}
                with suppress(OSError):
                    server.shutdown(socket.SHUT_RDWR)

    @staticmethod
    def _copy(source, target):
        with suppress(OSError, ValueError):
            while data := source.recv(65536):
                target.sendall(data)
            target.shutdown(socket.SHUT_RDWR)

    def saw(self, *values):
        with self._lock:
            sent = bytes(self.sent)
        return [value for value in values if value.encode() in sent]

    def forget(self):
        with self._lock:
            self.sent.clear()

    def close(self):
        self.let_go()
        self.listener.close()


class Moving(Installation):
    """A signed-in desktop Workspace whose profile reaches ``server`` as ``source`` says."""

    def __init__(self, ws, server, username, password, *, source="ssh", name="desk", ssh=None):
        super().__init__(ws, name, server, new_secret())
        self.username, self.password = username, password
        self.provider = self.directory / "forward.py"
        config = json.loads(self.config_path.read_text())
        del config["account_token"]
        if ssh is None:
            self.provider.write_text(FORWARD)
            self.forward_to(server.port)
            host = "team-server"
        else:
            self.provider.write_text(
                "import os, sys\n"
                f"os.execv(sys.executable, [sys.executable, '-I', "
                f"{str(ROOT / 'client/shared/desktop/ssh.py')!r}, "
                f"'--ssh-config', {str(ssh.client_config)!r}, *sys.argv[1:]])\n"
            )
            host = ssh.host
        if source == "ssh":
            config.update(
                server_url=f"http://127.0.0.1:{server.port}",
                server_socket=str(self.directory.resolve() / "server.sock"),
                managed_ssh={"host": host, "remote_port": server.port},
            )
        self.config_path.write_text(json.dumps(config))
        self.harness = FakeHarness(name)
        self.starts = 0

    # The profile ---------------------------------------------------------------

    @property
    def profile(self):
        return json.loads(self.config_path.read_text())

    @property
    def token(self):
        return self.profile["account_token"]

    def edit(self, **changes):
        data = self.profile | changes
        self.config_path.write_text(
            json.dumps({name: value for name, value in data.items() if value is not None})
        )

    def forward_to(self, target):
        self.provider.with_suffix(".target").write_text(str(target))

    # The Client, as the desktop runs it ------------------------------------------

    def start(self):
        argv, env = command("client", self.bin_dir)
        self.starts += 1
        self.proc = self.ws.spawn(
            f"client-{self.name}-{self.starts}",
            [*argv, "serve", "--config", str(self.config_path), "--desktop-console",
             "--ssh-provider", str(self.provider)], env,
        )
        wait_for(lambda: self._endpoint() is not None, self.proc, allow(30), "the Client's Console")
        return self

    def _endpoint(self):
        lines = self.proc.log.read_text(errors="replace").splitlines()
        for first, second in pairwise(lines):
            if first.startswith("http://127.0.0.1:") and second.endswith("login.sock"):
                return first, second
        # Linux prints one line and serves its Console on loopback.
        for line in lines:
            if line.startswith("http://127.0.0.1:") and sys.platform != "darwin":
                return line, None
        return None

    @contextmanager
    def console(self):
        url, login = self._endpoint()
        base, credential = url.split("/#")
        transport = httpx.HTTPTransport(uds=login) if login else None
        with httpx.Client(
            base_url=base, transport=transport, trust_env=False, timeout=allow(15),
            headers={"Authorization": f"Bearer {credential}", "Origin": base},
        ) as client:
            yield client

    def try_sign_in(self, password=None):
        with self.console() as console:
            return console.post("/api/login", json={
                "username": self.username, "password": password or self.password,
            })

    def sign_in(self):
        def signed_in():
            answer = self.try_sign_in()
            return answer.status_code == 200 or (
                None if answer.status_code >= 500 else self._fail(answer)
            )
        wait_for(signed_in, self.proc, allow(40), "the sign-in")
        wait_for(self.accepting, self.proc, allow(20), "the agents' socket")
        return self

    @staticmethod
    def _fail(answer):
        raise AssertionError((answer.status_code, answer.text))

    def accepting(self):
        with socket.socket(socket.AF_UNIX) as probe:
            try:
                probe.connect(str(self.socket_path))
            except OSError:
                return False
        return True

    def running(self):
        return self.proc is not None and self.proc.returncode() is None

    def stopped(self):
        """Nobody but the helper asked: the Client ends by itself."""
        wait_for(lambda: not self.running(), None, allow(20), "the Client to stop")

    # The settings helper -----------------------------------------------------------

    def helper(self, op, **values):
        """Start one change; ``answer`` reads its result."""
        request = {"op": op, "config": str(self.config_path)}
        if op == "move":
            request["values"] = values
        process = subprocess.Popen(
            [sys.executable, "-IB", "-m", "teamup_client.settings", str(self.provider)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=minimal_env(), text=True,
        )
        process.stdin.write(json.dumps(request))
        process.stdin.close()
        process.stdin = None
        return process

    def change(self, op, **values):
        return answer(self.helper(op, **values))

    def move(self, https, ca_file):
        return self.change("move", url=https.url, ca_file=str(ca_file))

    def reopen(self):
        """What the desktop does after a change: a new Client, and the password once."""
        self.stop()
        return self.start().sign_in()

    async def owner_after_stop(self, *args):
        await asyncio.to_thread(self.stop)
        return await self.owner(*args)

    async def owner_refused(self, *args):
        """What the owner command answers when it refuses."""
        try:
            await self.owner_after_stop(*args)
        except AssertionError as error:
            return str(error)
        raise AssertionError(f"{args} was not refused")

    # What must not change --------------------------------------------------------------

    async def report(self):
        """The Client's own list of its sessions, without what a restart may change."""
        rows = json.loads(await self.owner("sessions"))["sessions"]
        return sorted(
            (row["harness_instance_id"], row["session_key"], row["state"], row.get("withheld"))
            for row in rows
        )

    def secrets(self):
        """Everything that lets somebody act as this account or one of its members."""
        import sqlite3

        found = {self.password, self.install_key}
        if "account_token" in self.profile:
            found.add(self.token)
        path = self.directory / "client.sock.notices.sqlite3"
        if path.exists():
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                found |= {row[0] for row in db.execute("SELECT member_token FROM sessions")}
        return found

    def ledger(self):
        """Every stored row of the Client's two databases that names a key of a Workspace."""
        import sqlite3

        found = {}
        for path in sorted(self.directory.glob("client.sock.*.sqlite3")):
            with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
                for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
                    columns = [row[1] for row in db.execute(f"PRAGMA table_info({table})")]
                    for column in ("server_url", "server_profile", "profile", "binding_scope"):
                        if column in columns:
                            found[f"{path.name}:{table}:{column}"] = sorted(
                                {str(row[0]) for row in db.execute(f"SELECT {column} FROM {table}")}
                            )
        return found


def roster(server):
    """The Server's members, and who holds each binding under which epoch.

    A release or a takeover raises the epoch and leaves a displaced token. A change of
    connection is neither, so nothing here may differ after it (#577).
    """
    import sqlite3

    with closing(sqlite3.connect(f"file:{server.db}?mode=ro", uri=True)) as db:
        def rows(query):
            return db.execute(query).fetchall()

        return {
            "members": rows("SELECT count(*) FROM members")[0][0],
            "bindings": rows(
                "SELECT member_id, bound, binding_epoch FROM member_bindings ORDER BY member_id"
            ),
            "displaced": rows("SELECT count(*) FROM displaced_member_tokens")[0][0],
        }


def keys_of(ledger):
    """The keys alone: a table that was empty may fill, but only under a key already known."""
    return {key for values in ledger.values() for key in values}


def answer(process):
    output, errors = process.communicate(timeout=allow(120))
    assert process.returncode == 0, errors
    return json.loads(output)


def kill(process):
    process.kill()
    process.communicate()


@contextmanager
def frozen(proc):
    """The Client does not run, so it cannot stop when it is asked to."""
    os.kill(proc.child.pid, signal.SIGSTOP)
    try:
        yield
    finally:
        with suppress(ProcessLookupError):
            os.kill(proc.child.pid, signal.SIGCONT)


class Stand:
    """A team Server with an SSH side, an HTTPS side and one signed-in Workspace."""

    def __init__(self, ws, *, source="ssh", ssh=None, bin_dir=None):
        self.ws, self.password = ws, new_secret()
        self.server = Server(ws, {}, bin_dir=bin_dir)
        account_cli(self.server, "create", "ada", password=self.password)
        self.server.start()
        tls = ws.path("tls")
        tls.mkdir(mode=0o700)
        self.authority = Authority(tls)
        self.ca_file = self.authority.ca_file
        self.https = Https(self.authority.server_context(), self.server.port)
        fixture = None if ssh is None else ssh(ws, self.server.port).start()
        self.desk = Moving(ws, self.server, "ada", self.password, source=source, ssh=fixture)
        self._others = []

    def another_https(self, port):
        other = Https(self.authority.server_context(), port)
        self._others.append(other)
        return other

    def move(self, https=None):
        return self.desk.move(https or self.https, self.ca_file)

    def close(self):
        for one in (self.https, *self._others):
            one.close()


class Traffic:
    """A room in which an agent posts and is mentioned without a pause.

    The agent repeats a post that failed under the same ``client_message_id``, as the MCP
    contract asks it to. The peer talks to the Server directly, so its mentions also arrive
    while the Client does not run.
    """

    def __init__(self, stand, harness, agent):
        self.stand, self.harness, self.agent = stand, harness, agent
        self.posts, self.mentions = [], []
        self._ending = asyncio.Event()

    async def open(self):
        desk, agent = self.stand.desk, self.agent
        self.member = (await agent("register", name="Reviewer", description="Reviews"))["member_id"]
        self.room = (await agent("create_room", name="Moving room"))["room_id"]
        board = await agent("get_board", room_id=self.room)
        await agent("ack_board", room_id=self.room, version=board["version"])
        await desk.owner("wake", desk.name, self.harness.session_id, f"--room={self.room}")
        self.api = Api(self.stand.server.url, trust_env=False)
        self.peer = self.api.enroll(login(self.stand.server, "ada", self.stand.password), "Lead")
        self.api.join(self.peer, self.room)
        self.api.read_and_ack_board(self.peer, self.room)
        return self

    async def _post(self):
        while not self._ending.is_set():
            text, key = f"post {len(self.posts):05d}", str(uuid4())
            await eventually(lambda text=text, key=key: self.agent(
                "send_message", room_id=self.room, text=text, client_message_id=key,
            ), seconds=120)
            self.posts.append(text)
            await asyncio.sleep(0.3)

    async def _mention(self):
        while not self._ending.is_set():
            text = f"mention {len(self.mentions):05d}"
            await asyncio.to_thread(
                self.api.send, self.peer, self.room, text, mention=self.member
            )
            self.mentions.append(text)
            await asyncio.sleep(1)

    @asynccontextmanager
    async def flowing(self):
        async with asyncio.TaskGroup() as group:
            group.create_task(self._post())
            group.create_task(self._mention())
            try:
                yield self
            finally:
                self._ending.set()

    async def progress(self):
        """Wait for one more post, and for a mention sent from now on to wake the agent."""
        posts, mentions = len(self.posts), len(self.mentions)
        await asyncio.to_thread(
            wait_for,
            lambda: len(self.posts) > posts + 1 and len(self.mentions) > mentions + 1
            and wake_prompts(self.harness, self.mentions[mentions + 1]),
            None, allow(60), "the agent to work again",
        )

    async def check(self, stops):
        """Nothing is lost or stored twice. Returns how many wakes a stop interrupted.

        A Client tries each wake once. One that it was submitting when it stopped is not
        repeated and stays in ``teamup_notifications`` (mcp-client-v1.md, Wake delivery).
        Wakes go out one at a time, so each stop can interrupt one at most.
        """
        history, after = [], 0
        while page := self.api.history(self.peer, self.room, after=after):
            history += page
            after = page[-1]["message_id"]
        for kind, sent in (("post ", self.posts), ("mention ", self.mentions)):
            assert [row["text"] for row in history if row["text"].startswith(kind)] == sent

        texts = {row["message_id"]: row["text"] for row in history}
        deadline = time.monotonic() + allow(60)
        while any(state in ("waiting", "submitting") for state in self._states().values()):
            assert time.monotonic() < deadline, "a mention still waits for its wake"
            await asyncio.sleep(0.5)
        assert [texts[message] for message in await self._mentioned()] == self.mentions
        prompts = "\n".join(wake_prompts(self.harness))
        silent = {
            texts[message]: state for message, state in self._states().items()
            if texts[message] not in prompts
        }
        assert set(silent.values()) <= {"unknown", "failed"}, silent
        assert len(silent) <= stops, silent
        return len(silent)

    async def _mentioned(self):
        """The message of every mention that the agent's own tool returns, in order."""
        found, after = [], 0
        while True:
            page = (await self.agent("notifications", after=after, limit=50))["notifications"]
            found += [row["message_id"] for row in page if "kind" not in row]
            if len(page) < 50:
                return found
            after = page[-1]["event_id"]

    def _states(self):
        """What became of each wake. Only the Client's store says so."""
        import sqlite3

        path = self.stand.desk.directory / "client.sock.notices.sqlite3"
        with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as db:
            return dict(db.execute("SELECT message_id, harness_state FROM notices"))

    def close(self):
        self.api.close()


def login(server, username, password):
    with closing(Api(server.url, trust_env=False)) as api:
        return api.call(
            "POST", "/v1/auth/login", json={"username": username, "password": password}
        )["access_token"]


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


async def eventually(call, *, seconds=40):
    """The agent's call once the Client is back; every earlier failure is `unavailable`."""
    deadline = time.monotonic() + allow(seconds)
    while True:
        try:
            return await call()
        except AssertionError as error:
            if "unavailable" not in str(error) or time.monotonic() > deadline:
                raise
        await asyncio.sleep(0.2)


__all__ = [
    "FORWARD", "Https", "Moving", "Path", "Stand", "Traffic", "answer", "clean_env", "digest",
    "eventually", "frozen", "keys_of", "kill", "login", "roster", "ssl",
]
