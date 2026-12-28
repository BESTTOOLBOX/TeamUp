"""NP-33: a personal Server under crashes, launches at once and an update (#574).

Contract: docs/modules/personal-server.md, "Client" and "Desktop". Real Clients start real
Servers. Nothing here measures speed: every load ends in facts that must hold.
"""

import asyncio
import json
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import sysconfig
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing

from teamup_client.ipc import ClientError

from tests._env import minimal_env
from tests._personal_client import (
    BOTH,
    Desk,
    eventually,
    heard,
    server_pids,
    talk,
    works,
)
from tests.fixtures.room_visibility import make_main_database
from tests.scenarios._stack import wait_for
from tests.scenarios.perf.benchmarks import metric

# What an agent may repeat with the same request key (docs/modules/room-sync.md).
RETRY = ("unavailable", "command_not_sent", "command_outcome_unknown", "command_result_unavailable")
MANY = 120  # More than one page of the history, so that every run reads several.
KEPT = ("accounts", "members", "rooms", "messages")


def owner(data_dir):
    with closing(sqlite3.connect(data_dir / "teamup.db")) as database:
        return database.execute("SELECT owner_id FROM accounts ORDER BY owner_id").fetchall()


def gone(data_dir):
    wait_for(lambda: not server_pids(data_dir), timeout=40, what="the Server's end")


class Writer:
    """An agent that writes without a pause and repeats what an outage left unanswered."""

    def __init__(self, pool, desk, room, prefix):
        self.desk, self.room, self.prefix = desk, room, prefix
        self.sent, self.refused, self.done = [], 0, threading.Event()
        self.work = pool.submit(self.run)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.done.set()

    def run(self):
        while not self.done.is_set():
            text = f"{self.prefix} {len(self.sent)}"
            try:
                self.desk.ask(0, "send_message", room_id=self.room, text=text, client_message_id=text)
                self.sent.append(text)
            except ClientError as error:
                assert error.code in RETRY, error.code
                self.refused += 1
                self.done.wait(0.05)

    def reach(self, count):
        wait_for(lambda: len(self.sent) >= count or self.work.done(), timeout=60, what=f"{count} messages")

    def stop(self):
        self.done.set()
        self.work.result(timeout=30)


def history(desk, room, prefix):
    """Every message of the writer as the other agent reads it, oldest first."""
    found, page = [], {}
    while messages := desk.ask(1, "read_messages", room_id=room, limit=100, **page)["messages"]:
        found += [message["text"] for message in messages]
        # Without a position the oldest messages come first.
        page = {"after": messages[-1]["message_id"]}
    return [text for text in found if text.startswith(prefix)]


def crashes(ws, pool, rounds):
    """The Server dies under a writer, and every third time the Client dies with it."""
    desk = Desk(ws, "crash", ws.path("crash-data"))
    room = token = accounts = None
    outages = 0
    for turn in range(rounds):
        with desk.console() as http:
            if room is None:
                room, token = talk(desk), desk.saved()["account_token"]
                accounts = owner(desk.data_dir)
            assert works(http)
            with Writer(pool, desk, room, f"round-{turn:02}") as writer:
                writer.reach(1 if turn else MANY)
                [pid] = server_pids(desk.data_dir)
                if turn % 3 == 2:
                    writer.stop()
                    os.kill(http.process.child.pid, signal.SIGKILL)
                else:
                    os.kill(pid, signal.SIGKILL)
                    wait_for(lambda old=pid: old not in server_pids(desk.data_dir), timeout=20, what="the crash")
                    writer.reach(len(writer.sent) + 3)
                    writer.stop()
                    assert len(server_pids(desk.data_dir)) == 1
                    outages += writer.refused > 0
        gone(desk.data_dir)
        with desk.console():
            read = eventually(None, lambda w=writer, r=room: history(desk, r, w.prefix), "the history")
            assert read == writer.sent, (
                f"lost {sorted(set(writer.sent) - set(read))[:5]}, read {len(read)} of {len(writer.sent)} acknowledged"
            )
            assert heard(desk, 1, room) == BOTH
            assert desk.saved()["account_token"] == token
            assert owner(desk.data_dir) == accounts
        gone(desk.data_dir)
    assert outages, "no crash interrupted a write"
    return rounds


def launches(ws, rounds, width):
    """Clients start at the same moment on one directory, the first time an empty one."""
    data_dir = ws.path("shared-data")
    desks = [Desk(ws, f"desk-{number}", data_dir) for number in range(width)]
    accounts = None
    for _ in range(rounds):
        with ExitStack() as stack:
            processes = []
            for desk in desks:
                processes.append(desk.spawn())
                stack.callback(processes[-1].stop)
            for desk, process in zip(desks, processes, strict=True):
                eventually(process, lambda d=desk: d.ask(0, "register", name="Launcher", description="Launches."), "a Client")
            assert len(server_pids(data_dir)) == 1, "more than one Server serves the directory"
            accounts = accounts or owner(data_dir)
            assert len(accounts) == 1 and owner(data_dir) == accounts
        gone(data_dir)
    return rounds * width


def installation(ws, name):
    """A second installation: its own Python and Server command over the same packages."""
    directory = ws.path(name)
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", directory], env=minimal_env(), check=True)
    python = directory / "bin/python"
    [site] = directory.glob("lib/python*/site-packages")
    (site / "teamup.pth").write_text(f"import site; site.addsitedir({sysconfig.get_path('purelib')!r})\n")
    server = directory / "bin/teamup-server"
    server.write_text(f'#!/bin/sh\nexec {shlex.quote(str(python))} -m teamup_server.main "$@"\n')
    server.chmod(0o755)
    return python


def counts(data_dir):
    with closing(sqlite3.connect(data_dir / "teamup.db")) as database:
        [version] = database.execute("PRAGMA user_version").fetchone()
        return version, {table: database.execute(f"SELECT count(*) FROM {table}").fetchone()[0] for table in KEPT}


def serving(data_dir):
    [pid] = server_pids(data_dir)
    return subprocess.run(
        ["ps", "-ww", "-o", "command=", "-p", str(pid)], env=minimal_env(), capture_output=True, text=True, check=True,
    ).stdout


def last_release(data_dir, reference):
    """Give the directory's database the schema of the last release, with everything in it. Returns its version."""
    def columns(database):
        return [row[1] for row in database.execute("PRAGMA table_info(rooms)")]

    recorded = make_main_database.load(reference)
    with closing(sqlite3.connect(reference)) as old, closing(sqlite3.connect(data_dir / "teamup.db")) as database:
        for table in ("room_visible_to", "room_visible_to_fences"):
            database.execute(f"DROP TABLE {table}")
        for column in set(columns(database)) - set(columns(old)):
            database.execute(f"ALTER TABLE rooms DROP COLUMN {column}")
        assert columns(database) == columns(old)
        database.execute(f"PRAGMA user_version = {(version := int(recorded['user_version']))}")
        database.commit()
    return version


def updates(ws, rounds):
    """Each new build takes over the directory, with the schema of the last release in it."""
    data_dir = ws.path("updated-data")
    desk = Desk(ws, "updated", data_dir)
    room = token = accounts = kept = None
    released = 0
    for build in range(rounds + 1):
        python = installation(ws, f"build-{build}")
        desk.python = str(python)
        if build:
            released = last_release(data_dir, ws.path(f"last-release-{build}.db"))
            assert counts(data_dir) == (released, kept)
        with desk.console() as http:
            assert works(http)
            assert str(python.parent.parent) in serving(data_dir), "the old build still serves"
            if room is None:
                room, token, accounts = talk(desk), desk.saved()["account_token"], owner(data_dir)
            assert heard(desk, 0, room) == heard(desk, 1, room) == BOTH
            assert desk.saved()["account_token"] == token and owner(data_dir) == accounts
        gone(data_dir)
        version, now = counts(data_dir)
        assert version >= released and now == (kept or now), (version, now, kept)
        kept = now
    return rounds


async def personal_server(ws, quick, _profile):
    crash_rounds, launch_rounds, width, builds = (3, 1, 3, 1) if quick else (18, 6, 6, 4)
    pool = ThreadPoolExecutor(1, "np33-writer")
    loads = {
        "crashes": lambda: crashes(ws, pool, crash_rounds),
        "launches": lambda: launches(ws, launch_rounds, width),
        "updates": lambda: updates(ws, builds),
    }
    only = json.loads(os.environ.get("TEAMUP_NP33_LOADS", "null")) or list(loads)
    with pool:
        results = await asyncio.gather(*(asyncio.to_thread(loads[name]) for name in only))
    return [
        metric("NP-33", "personal_server_rounds", "count", {"load": name},
               {"n": 1, "p50": count, "p95": count, "p99": count, "max": count})
        for name, count in zip(only, results, strict=True)
    ]


PERSONAL_BENCHMARKS = {
    "NP-33": ("Personal Server through crashes, launches at once and updates", personal_server)
}
