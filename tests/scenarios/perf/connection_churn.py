"""NP-31. A Workspace changes its connection again and again, and most changes are interrupted.

Every round starts one change in the direction that is open, interrupts it at one step,
settles it as the next start of the desktop does and opens the Client again. An agent posts
and is mentioned all the time. The benchmark checks that every round ends with one of the
two whole profiles, that the Client keeps its records, and that no message is lost or
stored twice. The seed chooses the order of the interruptions.
"""

import asyncio
import os
import random
import time
from collections import Counter

from tests.scenarios import _results, _stack
from tests.scenarios._connection_move import Stand, Traffic, keys_of, kill, roster
from tests.scenarios.perf.benchmarks import metric

BENCHMARK = "NP-31"
SEED = 20260577
# What happens to a change. The helper dies at three steps, the Client dies while the new
# connection is being proven, or the connection just written goes away.
STEPS = ("none", "proving", "stopping", "written", "client", "lost")
CHANGE_FIELDS = ("workspace_scope", "expected_server", "previous_transport")
TRANSPORT_FIELDS = ("server_url", "server_socket", "managed_ssh", "ca_file")


def schedule(rng):
    """Every step once in a random order, then again."""
    while True:
        yield from rng.sample(STEPS, len(STEPS))


def whole(profile, original):
    """Which connection the profile uses. Anything between the two fails."""
    kept = {k: v for k, v in original.items() if k not in (*TRANSPORT_FIELDS, "account_token")}
    changes = [name for name in CHANGE_FIELDS if name in profile]
    if not changes:
        assert {k: v for k, v in profile.items() if k != "account_token"} == {
            k: v for k, v in original.items() if k != "account_token"
        }
        return "ssh"
    assert changes == list(CHANGE_FIELDS)
    assert profile["expected_server"]["confirmed"] is True
    assert profile["previous_transport"] == {
        k: v for k, v in original.items() if k in TRANSPORT_FIELDS
    }
    assert profile["server_url"].startswith("https://") and "managed_ssh" not in profile
    assert kept.items() <= profile.items()
    return "https"


def change(stand, op, step):
    """One change with its interruption, settled. Returns its duration when nothing stopped it."""
    desk, https = stand.desk, stand.https
    changed = "expected_server" in desk.profile
    request = desk.socket_path.with_name("client.sock.stop")
    if step in ("proving", "client"):
        https.hold(b"POST /v1/auth/transport-ticket")
    started = time.perf_counter()
    values = {"url": https.url, "ca_file": str(stand.ca_file)} if op == "move" else {}
    helper = desk.helper(op, **values)

    def until(ready):
        limit = time.monotonic() + _stack.allow(60)
        while helper.poll() is None and not ready():
            assert time.monotonic() < limit, "the change did not reach its step"
            time.sleep(0.005)

    if step in ("proving", "client"):
        until(https.held.is_set)
        assert https.held.is_set()
        if step == "client":
            desk.power_off()
        else:
            kill(helper)
        https.let_go()
    elif step == "stopping":
        until(request.exists)
        kill(helper)
    elif step in ("written", "lost"):
        until(lambda: ("expected_server" in desk.profile) != changed)
        if step == "written":
            kill(helper)
        elif op == "move":
            https.cut()
        else:
            desk.forward_to("ssh_unavailable")
    if helper.stdout and not helper.stdout.closed:
        helper.communicate(timeout=_stack.allow(120))
    took = time.perf_counter() - started
    # The desktop asks this before it starts a Client.
    settled = desk.change("resume")
    assert settled.get("state") in ("changed", "unchanged", "rolled_back"), settled
    https.mend()
    desk.forward_to(stand.server.port)
    return took if step == "none" else None


async def exercise(stand, rounds, rng):
    desk = stand.desk
    outcomes, durations = Counter(), []
    steps = {"move": schedule(rng), "return": schedule(rng)}
    async with desk.harness.running() as harness, desk.session(claude=harness) as agent:
        traffic = await Traffic(stand, harness, agent).open()
        try:
            sessions, keys, original = await desk.report(), keys_of(desk.ledger()), desk.profile
            held = roster(stand.server)
            async with traffic.flowing():
                await traffic.progress()
                for _ in range(rounds):
                    before = whole(desk.profile, original)
                    op = "move" if before == "ssh" else "return"
                    step = next(steps[op])
                    took = await asyncio.to_thread(change, stand, op, step)
                    after = whole(desk.profile, original)
                    if took is not None:
                        assert after != before
                        durations.append(took)
                    outcomes[op, step, after != before] += 1
                    await asyncio.to_thread(desk.reopen)
                    await traffic.progress()
                    assert await desk.report() == sessions
                    assert keys_of(desk.ledger()) <= keys
                    assert roster(stand.server) == held
            silent = await traffic.check(stops=rounds)
        finally:
            traffic.close()
    return outcomes, durations, len(traffic.posts) + len(traffic.mentions), silent


async def connection_churn(ws, quick, profile):
    seed = int(os.environ.get("TEAMUP_CONNECTION_CHURN_SEED", SEED))
    rounds = 6 if quick else 30
    stand = await asyncio.to_thread(Stand, ws)
    try:
        await asyncio.to_thread(lambda: stand.desk.start().sign_in())
        async with asyncio.timeout(_stack.allow(200 if quick else 840)):
            outcomes, durations, messages, silent = await exercise(stand, rounds, random.Random(seed))
    finally:
        stand.close()
    labels = {"profile": profile, "rounds": rounds}
    trace = {f"{op}/{step}/{'done' if done else 'undone'}": n for (op, step, done), n in sorted(outcomes.items())}
    return [
        metric(BENCHMARK, "changes_checked", "count", labels, _results.single(rounds), seed=seed, outcomes=trace),
        metric(BENCHMARK, "messages_checked", "count", labels, _results.single(messages), interrupted_wakes=silent),
        *([metric(BENCHMARK, "uninterrupted_change", "s", labels, _results.stats(durations))] if durations else []),
    ]
