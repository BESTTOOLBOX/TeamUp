"""Slow write commits time the caller out, the join still applies, and the retry adds nothing (#737).

This is the fault the issue reported: not a locked database, but writes that
take time. Waiting for a lock ends after SQLite's 5 s busy timeout, so it can
never show what several slow flushes inside one call do. Here the commit of
every transaction that changed rows in the Server and in both Clients takes a
controlled time while the control files exist (see
``_slow_flush/sitecustomize.py``). The test holds no lock, and no busy timeout
cuts a delayed commit short: while one is delayed its transaction stays open,
so other writers wait for it, in the Server behind ``_write_lock`` too. A
commit that changed no row is not delayed; the shim's own test checks that for
each way of committing.

What this pins:

* the call ends at the agent's 15 s limit with ``did not answer in time``,
  not earlier with ``command_outcome_unknown``;
* the join's own commits were among the delayed ones: the Server's commit of
  the join, a commit of the joiner's room store and its room-name commit in
  the notices store are each in the trace;
* the join still takes effect, because the Client finishes the request the
  caller gave up on, which is what the error already says;
* the retry leaves the join recorded once.

Where the 15 s goes. One ``join_room`` makes the joiner's Client commit four
times before it answers, with the Server committing the join after the first:

* ``stage_command`` in the room store, ``CLIENT_SECONDS``;
* ``POST /v1/room-commands``, the Server's commit: ``SERVER_SECONDS``;
* ``save_command_receipt`` in the room store, ``CLIENT_SECONDS``;
* ``release_command_result`` in the room store, ``CLIENT_SECONDS``;
* ``remember_room`` in the notices store, ``CLIENT_SECONDS``.

With 4 s and 1 s the answer cannot come before 17 s. Traced on Windows
10.0.26300, it was not due before 17.2 s in sixteen runs; the latest, about
18.9 s, had Server commits between the joiner's own. The joiner's periodic
work can add a commit too: a contact refresh (``binding_contacts``, notices
store) did in the runs with 2 s, and in none of these. The caller gives up
at 15 s.

Choosing the delays. Each side has to keep its margin. The joiner's own four
commits have no limit of their own, so they take 4 s each: 16 s, over the
caller's fixed 15 s, which ``allow()`` does not scale. The Server's commit is
waited for by an HTTP request with a 10 s read timeout (``httpx.Timeout(10)``
in ``_upstream.py``), and Server writes from the Clients' periodic work can
queue ahead of the join, each taking its delay too. Measured with 11 s: the
agent got ``command_outcome_unknown`` at 14.17 s, the wrong failure. So the
Server's commit takes 1 s. Where Server writes queued behind one another in
the traces, each began 0.02 s to 0.07 s after the last ended, so nine in a
row, the join's among them, take under 9.7 s: inside the request's 10 s,
where ten are not. In sixteen traced runs no Server write was ahead of the
join, and the request waited 1.0 s to 1.1 s.
"""

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from test_loop import (
    Developer,
    available_port,
    client_is_ready,
    private_data_dir,
    process,
    tcp_is_ready,
    tool,
    wait_for_start,
)

from tests._env import isolated_home, minimal_env
from tests.integration._join_records import joins, memberships, rows
from tests.scenarios._stack import allow

INJECT = Path(__file__).parent / "_slow_flush"
# Per write commit, while a control file exists. See the module docstring.
CLIENT_SECONDS = 4.0
SERVER_SECONDS = 1.0


def delayed(trace):
    """Every delayed commit of the run, oldest first."""
    commits = [
        json.loads(line)
        for path in trace.parent.glob(f"{trace.name}.*")
        for line in path.read_text(encoding="ascii").splitlines()
    ]
    return sorted(commits, key=lambda commit: commit["at"])


def wrote(commits, role, *tables):
    """The delayed commits of ``role`` whose top-level statements wrote each table named."""
    return [
        commit for commit in commits
        if commit["role"] == role and set(tables) <= set(commit["wrote"])
    ]


def notices_store(developer):
    return developer.socket_path.with_name(f"{developer.socket_path.name}.notices.sqlite3")


async def run(root, port):
    owner, joiner = Developer(root, "owner", port), Developer(root, "joiner", port)
    database = private_data_dir(root) / "server.db"
    keys = json.dumps({"owner": owner.enrollment_key, "joiner": joiner.enrollment_key})
    trace = root / "slow.trace"
    client = root / "slow.client"
    server = root / "slow.server"

    def slow(control):
        """The environment of a process whose write commits wait on ``control``."""
        return {
            "TEAMUP_TEST_SLOW_FLUSH_FILE": str(control), "TEAMUP_TEST_SLOW_FLUSH_TRACE": str(trace),
        }

    with (
        process(
            "teamup_server.main", "server/src",
            ["--db", database, "--port", port], root / "server.log",
            {"TEAMUP_ENROLLMENT_KEYS": keys, **slow(server)}, home=isolated_home(),
            prepend=[INJECT],
        ) as server_process,
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", str(owner.config_path)], owner.log,
            slow(client), home=owner.config_path.parent, prepend=[INJECT],
        ) as owner_daemon,
        process(
            "teamup_client.main", "client/shared/src",
            ["serve", "--config", str(joiner.config_path)], joiner.log,
            slow(client), home=joiner.config_path.parent, prepend=[INJECT],
        ) as joiner_daemon,
    ):
        wait_for_start(lambda: tcp_is_ready(port), server_process)
        wait_for_start(lambda: client_is_ready(owner.socket_path, owner_daemon), owner_daemon)
        wait_for_start(lambda: client_is_ready(joiner.socket_path, joiner_daemon), joiner_daemon)
        async with owner.agent() as creator, joiner.agent() as member:
            await tool(creator, "register", name="Owner", description="Creates the room.")
            joined = await tool(member, "register", name="Joiner", description="Joins the room.")
            joiner_id = joined["member_id"]
            room = (await tool(creator, "create_room", name="Slow flush"))["room_id"]
            assert memberships(database, room) == 1

            client.write_text(str(CLIENT_SECONDS), encoding="ascii")
            server.write_text(str(SERVER_SECONDS), encoding="ascii")
            started = time.monotonic()
            answer = await member.call_tool("teamup_join_room", {"room_id": room})
            waited = time.monotonic() - started

            # 1. the caller is told the Client did not answer, at its own limit.
            # 14.9, not 15.0: the measured wait was 15.00 s to 15.02 s and the Windows
            # clock of Python 3.12 steps by about 15.6 ms, so 15.0 had no margin.
            assert answer.isError, answer.content
            assert "did not answer in time" in answer.content[0].text
            assert waited >= 14.9, f"the call ended after {waited:.2f}s, before the limit"

            # 2. the join still takes effect: the Client finishes the request it was
            # left with. The disk stays slow until the joiner has recorded the room,
            # the last commit before its answer.
            recorded = notices_store(joiner)
            deadline = time.monotonic() + allow(30.0)
            while time.monotonic() < deadline and (
                memberships(database, room) == 1
                or not rows(recorded, "SELECT 1 FROM room_names WHERE room_id = ?", room)
            ):
                await asyncio.sleep(0.2)
            for control in (client, server):
                control.unlink(missing_ok=True)
            assert memberships(database, room) == 2, "the join never took effect"
            assert rows(recorded, "SELECT 1 FROM room_names WHERE room_id = ?", room), (
                "the Client did not finish the join"
            )
            assert joins(database, room, joiner_id) == (1, 1, 1), "the join is not recorded exactly once"

            # 3. the join's own commits were among the delayed ones: its row in the
            # joiner's room store, its room name in the notices store, the Server's commit.
            commits = delayed(trace)
            assert wrote(commits, "client joiner", "room_commands"), commits
            assert wrote(commits, "client joiner", "room_names"), commits
            assert wrote(commits, "server", "room_members", "room_command_receipts"), commits

            # 4. a retry adds nothing.
            await tool(member, "join_room", room_id=room)
            assert memberships(database, room) == 2, "the retry changed the member count"
            assert joins(database, room, joiner_id) == (1, 1, 1), "the retry recorded the join again"


def test_slow_write_commits_time_the_caller_out_and_the_join_still_applies_once():
    with tempfile.TemporaryDirectory(prefix="tu-737-flush-") as directory:
        root = Path(directory)
        asyncio.run(run(root, available_port()))


# Every way a store commits, each with a row inserted, with a statement that changes
# no row, and with a read only. One child, which loads the shim, commits each case in
# a database of its own, so the database a trace line names says which case it was,
# and prints the cases it ran as JSON.
COMMITS = """
import json, sqlite3, sys
from pathlib import Path

WAYS = (
    ("legacy", "with"), ("legacy", "notices"), ("legacy", "commit"), ("legacy", "sql"),
    ("legacy", "script"), ("none", "commit"), ("none", "sql"),
)
CHANGES = (
    ("insert", "INSERT INTO t VALUES (1)"),
    ("nothing", "UPDATE t SET x = 2 WHERE x = -1"),
    ("read", "SELECT count(*) FROM t"),
)
directory = Path(sys.argv[1])
ran = []
for change, statement in CHANGES:
    for isolation, way in WAYS:
        if (isolation, way, change) == ("legacy", "sql", "read"):
            continue  # no transaction is open, so COMMIT would fail
        name = f"{isolation}-{way}-{change}"
        db = sqlite3.connect(str(directory / f"{name}.db"), **({"isolation_level": None} if isolation == "none" else {}))
        db.execute("CREATE TABLE IF NOT EXISTS t (x)")
        if way == "with":
            with db:
                db.execute(statement).fetchall()
        elif way == "notices":
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(statement).fetchall()
                db.commit()
        elif way == "script":
            db.executescript(f"BEGIN; {statement}; COMMIT;")
        else:
            if isolation == "none":
                db.execute("BEGIN IMMEDIATE")
            db.execute(statement).fetchall()
            if way == "sql":
                db.execute("COMMIT")
            else:
                db.commit()
        ran.append(name)
        db.close()
print(json.dumps(ran))
"""

# What the control file holds for the whole child: long enough to be a real sleep,
# short enough that the twenty cases are over in about a second and a half.
SHIM_SECONDS = 0.2


def test_the_shim_delays_each_way_of_committing_only_when_it_wrote(tmp_path):
    """The trace file decides: a line for every commit the shim delayed, none for the rest.

    ``with db:`` and ``executescript`` commit in C, so nothing in the child can be
    asked whether the shim saw them; the trace the shim writes can. No assertion
    here looks at how long a commit took, so a pause of the runner cannot fail it.
    """
    control = tmp_path / "control"
    control.write_text(str(SHIM_SECONDS), encoding="ascii")
    trace = tmp_path / "trace"
    ran = subprocess.run(
        [sys.executable, "-c", COMMITS, str(tmp_path)],
        env=minimal_env({
            "PYTHONPATH": str(INJECT),
            "TEAMUP_TEST_SLOW_FLUSH_FILE": str(control),
            "TEAMUP_TEST_SLOW_FLUSH_TRACE": str(trace),
        }),
        capture_output=True, text=True, timeout=60, check=False,
    )
    assert ran.returncode == 0, ran.stderr
    cases = json.loads(ran.stdout)
    assert len(cases) == 20, cases

    # One line per delayed commit, whatever process wrote it.
    by_database = {}
    for commit in delayed(trace):
        by_database.setdefault(commit["db"], []).append(commit)
    for name in cases:
        commits = by_database.pop(f"{name}.db", [])
        if name.endswith("insert"):
            assert len(commits) == 1, f"{name} was delayed {len(commits)} times, not once"
            (commit,) = commits
            assert commit["wrote"] == ["t"], f"{name} is not the commit that wrote t: {commit}"
            assert commit["changes"] == 1, f"{name} did not change a row: {commit}"
            assert commit["delay"] == SHIM_SECONDS, f"{name} took another delay: {commit}"
        else:
            assert not commits, f"{name} changed no row and was delayed anyway: {commits}"
    assert not by_database, f"a commit of another database was delayed: {by_database}"
