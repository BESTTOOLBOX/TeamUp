"""NS-54: the desktop window moves to a personal profile and away from it (#574, #575).

Contract: docs/modules/profile-switching.md and personal-server.md. The personal profile's
Client and Server start because the window moves there, and they end together, whatever the
window shows and whatever the other profile's Client does.
"""

import json
import os
import signal
import sys
from contextlib import ExitStack
from functools import partial

import pytest

from tests import _personal as server
from tests._personal_client import Desk as PersonalClient
from tests._personal_client import server_pids
from tests.scenarios._desktop_switch import (
    Desk,
    Profile,
    agent_of,
    alive,
    choose,
    desk_window,
    page_until,
    sign_in,
)
from tests.scenarios._stack import wait_for
from tests.scenarios.nightly.test_ns49_switch_profiles import open_room, say, working

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="Native Windows is refused")
MY_ROOM, WORK_ROOM = "Garden plans", "Orchard plans"
MY_NEWS, WORK_NEWS = "The garden is watered", "The orchard is in bloom"


class Personal:
    """The original profile, on this computer's own Server."""

    def __init__(self, ws):
        self.client = PersonalClient(ws, "mine")
        self.config, self.password = self.client.profile, server.nonce()
        self.developer = self  # What `Desk` and `agent_of` ask a profile for.
        self.socket_path, self.agent = self.client.socket, partial(self.client.agent, 0)

    @property
    def servers(self):
        return server_pids(self.client.data_dir)


@pytest.mark.parametrize("platform", [
    pytest.param("macos", id="macos", marks=pytest.mark.scenario(
        "NS-54A", "The macOS window switches to a personal Server and away from it")),
    pytest.param("wsl", id="wsl", marks=pytest.mark.scenario(
        "NS-54B", "The WSL app's window switches to a personal Server and away from it")),
])
def test_the_window_moves_to_a_personal_profile_and_away(ws, workspace_venv, platform):
    mine, work = Personal(ws), Profile(ws, workspace_venv, "Work")
    desk = Desk(ws, workspace_venv, [mine, work], platform=platform)
    catalog = json.loads(desk.catalog.read_text())
    desk.catalog.write_text(json.dumps(catalog | {"active": work.id}))  # Where the app was left.
    try:
        with desk.running() as app, desk_window(app) as (page, expect), ExitStack() as agents:
            rooms, body = page.locator("#rooms"), page.locator("body")
            form, ready = page.locator("#sign-in-form"), page.locator("#connection")
            expect(form).to_be_visible(timeout=30_000)
            sign_in(page, work)
            expect(ready).to_have_text("Client ready", timeout=30_000)
            work_agent = agents.enter_context(agent_of(work))
            work_room = working(work_agent, "Work Agent", WORK_ROOM)
            expect(rooms).to_contain_text(WORK_ROOM)
            assert not mine.servers and not mine.client.data_dir.exists()

            # The move starts the Client and its Server, and asks for no account.
            choose(page, "Original TeamUp profile")
            page_until(page, lambda: app.selected() == "default", "the move")
            expect(ready).to_have_text("Client ready", timeout=30_000)
            expect(form).to_be_hidden()
            expect(body).not_to_contain_text(WORK_ROOM)
            [my_server], my_client = mine.servers, app.client_pid(mine)
            my_agent = agents.enter_context(agent_of(mine))
            my_room = working(my_agent, "My Agent", MY_ROOM)
            open_room(page, MY_ROOM)
            say(my_agent, my_room, MY_NEWS)
            expect(page.locator("#messages")).to_contain_text(MY_NEWS)

            # Away: neither its Client nor its Server notices.
            choose(page, "Work")
            expect(rooms).to_contain_text(WORK_ROOM, timeout=30_000)
            expect(body).not_to_contain_text(MY_ROOM)
            app.tell("state")  # Forgets the requests so far.
            say(my_agent, my_room, "While you were away")
            say(work_agent, work_room, WORK_NEWS)
            open_room(page, WORK_ROOM)
            expect(page.locator("#messages")).to_contain_text(WORK_NEWS)
            assert {origin for origin, *_ in app.tell("state")["seen"]} == {app.origin(work)}
            assert (mine.servers, app.client_pid(mine)) == ([my_server], my_client)

            # The end of the shown profile's Client is not the end of the personal Server.
            work_client = app.client_pid(work)
            os.kill(work_client, signal.SIGTERM)
            page_until(page, lambda: not alive(work_client), "the end of the other Client")
            say(my_agent, my_room, "Still here")
            assert mine.servers == [my_server]

            # And back, still signed in.
            choose(page, "Original TeamUp profile")
            expect(rooms).to_contain_text(MY_ROOM, timeout=30_000)
            expect(form).to_be_hidden()
            open_room(page, MY_ROOM)
            expect(page.locator("#messages")).to_contain_text("Still here")
            assert (mine.servers, app.client_pid(mine)) == ([my_server], my_client)
            assert not {"relaunch", "quit"} & set(app.tell("state")["dialogs"])
        # Closing the app leaves both. The Server ends with its own Client.
        assert alive(my_client) and mine.servers == [my_server]
        os.kill(my_client, signal.SIGTERM)
        wait_for(lambda: not mine.servers, timeout=20, what="the personal Server's end")
        assert work.server.proc.alive()
    finally:
        desk.stop_clients()
