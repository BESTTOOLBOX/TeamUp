"""NP-30. Long rapid switching between profiles, with slow and failed launches (#575).

Contract: docs/modules/profile-switching.md. Each round takes one random action in the
desktop window and then checks that it shows one profile and nothing of any other. The
seed is part of every failure. At the end no launcher or Client is left over.
"""

import asyncio
import os
import random
import signal
import sys
import time
from contextlib import ExitStack
from pathlib import Path

from tests.scenarios._desktop_switch import (
    Desk,
    Profile,
    agent_of,
    alive,
    broken_record,
    choose,
    desk_window,
    page_until,
    processes_below,
    sign_in,
)
from tests.scenarios._results import stats
from tests.scenarios._stack import allow
from tests.scenarios.perf.benchmarks import metric, ms

SEED = 575
SLOW_MS = 30_000


class Tour:
    """One window, three profiles and a random walk between them."""

    def __init__(self, desk, page, expect, chance):
        self.desk, self.page, self.expect, self.chance = desk, page, expect, chance
        self.shown = desk.profiles[0]
        self.rooms, self.agents, self.clients = {}, {}, {}
        self.switches, self.sent = [], 0

    def title(self, profile):
        return "Original TeamUp profile" if profile is self.desk.profiles[0] else profile.name

    def others(self):
        return [profile for profile in self.desk.profiles if profile is not self.shown]

    def set_up(self, agents, resident):
        """Sign in to every profile once and give it a room with its own name."""
        for profile in self.desk.profiles:
            if profile is not self.shown:
                choose(self.page, self.title(profile))
            self.expect(self.page.locator("#sign-in-form")).to_be_visible(timeout=allow(SLOW_MS))
            sign_in(self.page, profile)
            self.expect(self.page.locator("#stage")).to_be_visible(timeout=allow(SLOW_MS))
            self.shown = profile
            stack = agents if profile in resident else ExitStack()
            agent = stack.enter_context(agent_of(profile))
            agent("register", name=f"{profile.name} Agent", description=f"Works for {profile.name}.")
            room = agent("create_room", name=self.room_name(profile))["room_id"]
            agent("ack_board", room_id=room, version=agent("get_board", room_id=room)["version"])
            self.rooms[profile] = room
            if profile in resident:
                self.agents[profile] = agent
            else:
                stack.close()
            self.clients[profile] = self.desk.client_pid(profile)
        self.settled()

    @staticmethod
    def room_name(profile):
        return f"{profile.name} harbour"

    def settled(self):
        """The window shows the expected profile, and nothing of any other."""
        page, profile = self.page, self.shown
        origin = self.desk.origin(profile).removeprefix("teamup://")
        page_until(page, lambda: page.url.startswith(f"http://{origin}.localhost:"), f"the page of {profile.name}")
        # A Client that was started again asks for its sign-in, on its own page.
        page.locator("#sign-in-form:visible, #stage:visible").first.wait_for(timeout=allow(SLOW_MS))
        if page.locator("#sign-in-form").is_visible():
            assert profile not in self.agents, f"{profile.name} lost its sign-in"
            sign_in(page, profile)
        self.expect(page.locator("#rooms")).to_contain_text(self.room_name(profile), timeout=allow(SLOW_MS))
        assert self.desk.selected() == ("default" if profile is self.desk.profiles[0] else profile.id)
        self.clean()

    def clean(self):
        content = self.page.locator("#rooms").inner_text() + self.page.locator("#sessions").inner_text()
        for other in self.others():
            assert other.name not in content, f"{self.shown.name} shows something of {other.name}"

    def switch(self, target):
        started = time.perf_counter()
        choose(self.page, self.title(target))
        self.shown = target
        self.settled()
        self.switches.append(ms(time.perf_counter() - started))

    def close_settings(self):
        self.page.locator("#settings-close").click()

    # One round each ----------------------------------------------------------

    def plain(self):
        self.switch(self.chance.choice(self.others()))

    def broken(self):
        """A profile that cannot be opened leaves the shown one usable."""
        choose(self.page, "Broken")
        self.expect(self.page.locator("#profile-status")).to_contain_text("could not be opened", timeout=allow(SLOW_MS))
        self.close_settings()
        self.settled()

    def withdrawn(self):
        """A choice that was withdrawn does not move the window when it is ready."""
        target = self.chance.choice(self.others())
        with self.desk.slow_launch(target):
            choose(self.page, self.title(target))
            self.expect(self.page.locator("#profile-status")).to_contain_text("Opening")
            # Playwright passes the request on, so wait until the host has it. A withdrawal
            # that comes after the launch has ended is too late, and the window moves.
            self.desk.tell("state")
            self.close_settings()
            page_until(self.page, lambda: ["POST", "/api/settings"] in [
                seen[1:] for seen in self.desk.tell("state")["seen"]], "the withdrawal")
        self.page.wait_for_timeout(300)
        self.settled()

    def overtaken(self):
        """Of two choices the last one counts, though the first is ready later."""
        first, last = self.chance.sample(self.others(), 2)
        with self.desk.slow_launch(first):
            choose(self.page, self.title(first))
            self.expect(self.page.locator("#profile-status")).to_contain_text("Opening")
            self.switch(last)
        self.page.wait_for_timeout(300)
        self.settled()

    def late_answers(self):
        """Answers that a profile gives after the window left it are shown nowhere."""
        origin = self.desk.origin(self.shown)
        for path in ("/api/workspace", "/api/team"):
            self.desk.tell("hold", path=path, origin=origin)
        page_until(self.page, lambda: any(self.desk.tell("state")["held"]), "a pending read")
        self.switch(self.chance.choice(self.others()))
        self.desk.tell("state")
        self.desk.tell("release")
        self.page.wait_for_timeout(300)
        self.clean()
        asked = {origin for origin, *_ in self.desk.tell("state")["seen"]}
        assert asked <= {self.desk.origin(self.shown)}, asked

    def stopped_client(self):
        """A Client without agents that has stopped is started again when it is chosen."""
        target = next((profile for profile in self.others() if profile not in self.agents), None)
        if target is None:
            return self.plain()
        stopped = self.clients[target]
        os.kill(stopped, signal.SIGTERM)
        page_until(self.page, lambda: not alive(stopped), "the Client to stop")
        self.switch(target)
        started = self.desk.client_pid(target)
        assert started and started != self.clients[target]
        self.clients[target] = started

    def work(self):
        """Every agent goes on, whatever the window shows."""
        for profile, agent in self.agents.items():
            self.sent += 1
            agent("send_message", room_id=self.rooms[profile], text=f"Report {self.sent}",
                  client_message_id=f"report-{self.sent}")
            assert self.desk.client_pid(profile) == self.clients[profile], f"{profile.name} changed its Client"


def walk(ws, rounds, platform, names):
    bin_dir = Path(sys.executable).parent
    profiles = [Profile(ws, bin_dir, name) for name in names]
    desk = Desk(ws, bin_dir, profiles, platform=platform, extra=[broken_record(ws, f"Broken {platform}")])
    chance = random.Random(f"{SEED}-{platform}")
    done = []
    try:
        with desk.running() as app, desk_window(app, required=True) as (page, expect), ExitStack() as agents:
            tour = Tour(app, page, expect, chance)
            tour.set_up(agents, profiles[:2])
            kinds = [tour.plain, tour.plain, tour.broken, tour.withdrawn, tour.overtaken,
                     tour.late_answers, tour.stopped_client]
            # Every kind once, then at random.
            actions = [*chance.sample(kinds, len(kinds)), *chance.choices(kinds, k=max(0, rounds - len(kinds)))]
            for action in actions:
                done.append(f"{action.__name__} from {tour.shown.name}")
                action()
                tour.work()
            # Nothing is still on its way, and nothing was started twice.
            page_until(page, lambda: not launchers(desk.state), "the launchers to end")
            running = clients_below(ws.root, desk.state)
            assert running == set(tour.clients.values()), (running, tour.clients)
            dialogs = app.tell("state")["dialogs"]
            assert not {"relaunch", "quit"} & set(dialogs), dialogs
        # The agents' Clients outlive the window.
        assert all(alive(pid) for pid in tour.clients.values())
    except Exception as error:
        error.add_note(f"NP-30 {platform} seed {SEED}, round {len(done)}: {', '.join(done[-4:])}")
        raise
    finally:
        desk.stop_clients()
    left = launchers(desk.state) | clients_below(ws.root, desk.state)
    assert not left, f"processes left over: {left}"
    return metric("NP-30", "profile switch until its rooms are shown", "ms",
                  {"platform": platform, "rounds": len(actions)}, stats(tour.switches))


def launchers(state):
    """Runs of launch.py for this app's launcher directory."""
    return {int(line.split()[0]) for line in processes_below(state) if "launch.py" in line}


def clients_below(root, state):
    return {int(line.split()[0]) for line in processes_below(root)
            if "teamup-client" in line and " serve " in line + " " and "launch.py" not in line}


async def profile_switching(ws, quick, profile):
    rounds = 7 if quick else 40
    return [
        await asyncio.to_thread(walk, ws, rounds, "macos", ("Home", "Work", "Lab")),
        await asyncio.to_thread(walk, ws, rounds, "wsl", ("Attic", "Barn", "Cellar")),
    ]
