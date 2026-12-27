"""NS-49: one desktop window moves between two real profiles while an agent works on each (#575).

Contract: docs/modules/profile-switching.md. Each profile has its own Server and Client
process. The app's own main.cjs, settings bridge, launcher and Console page run; only
Electron and the Keychain are replaced (tests/scenarios/_desktop_host.cjs).
"""

import re
import uuid
from contextlib import ExitStack

import pytest

from tests.scenarios._desktop_switch import (
    Desk,
    Profile,
    agent_of,
    alive,
    broken_record,
    choose,
    desk_window,
    page_until,
    sign_in,
)

HOME_ROOM, WORK_ROOM = "Harbour plans", "Orchard plans"
HOME_NEWS, WORK_NEWS = "The harbour is open", "The orchard is in bloom"


def working(agent, name, room):
    """An agent on this profile with a room of its own."""
    agent("register", name=name, description=f"Keeps {room} up to date.")
    room_id = agent("create_room", name=room)["room_id"]
    agent("ack_board", room_id=room_id, version=agent("get_board", room_id=room_id)["version"])
    return room_id


def open_room(page, name):
    page.locator("#rooms [data-room]", has_text=name).press("Enter")


def say(agent, room_id, text):
    agent("send_message", room_id=room_id, text=text, client_message_id=str(uuid.uuid4()))


@pytest.mark.parametrize(
    "platform",
    [
        pytest.param("macos", id="macos", marks=pytest.mark.scenario(
            "NS-49A", "The macOS window switches between two profiles while an agent works on each")),
        pytest.param("wsl", id="wsl", marks=pytest.mark.scenario(
            "NS-49B", "The WSL app's window switches between two profiles while an agent works on each")),
    ],
)
def test_the_window_moves_between_profiles_and_agents_stay(ws, workspace_venv, platform):
    home = Profile(ws, workspace_venv, "Home")
    work = Profile(ws, workspace_venv, "Work")
    broken = broken_record(ws)
    desk = Desk(ws, workspace_venv, [home, work], platform=platform, extra=[broken])
    try:
        with desk.running() as app, desk_window(app) as (page, expect), ExitStack() as agents:
            rooms, body = page.locator("#rooms"), page.locator("body")
            sign_in_form, status = page.locator("#sign-in-form"), page.locator("#profile-status")
            expect(sign_in_form).to_be_visible(timeout=30_000)
            sign_in(page, home)
            expect(page.locator("#connection")).to_have_text("Client ready", timeout=30_000)
            home_agent = agents.enter_context(agent_of(home))
            home_room = working(home_agent, "Home Agent", HOME_ROOM)
            open_room(page, HOME_ROOM)
            say(home_agent, home_room, HOME_NEWS)
            expect(page.locator("#messages")).to_contain_text(HOME_NEWS)
            home_client = app.client_pid(home)
            assert home_client
            app.tell("state")

            # A connection that cannot be opened is named; the Workspace behind it still works.
            choose(page, "Broken")
            expect(status).to_have_text(re.compile("^\u201cBroken\u201d could not be opened"), timeout=30_000)
            assert app.selected() == "default"
            page.locator("#settings-close").click()
            say(home_agent, home_room, "Still here")
            expect(page.locator("#messages")).to_contain_text("Still here")

            # A slow start shows what is being opened, and closing Settings withdraws it.
            with app.slow_launch(work):
                choose(page, "Work")
                expect(status).to_contain_text("Opening \u201cWork\u201d")
                expect(status).to_contain_text("This window stays on")
                page.locator("#settings-close").click()
                # The same for a connection that is saved first, whose form waits meanwhile.
                choose(page, "Work", "Save & connect")
                expect(status).to_contain_text("Checking and opening \u201cWork\u201d")
                page.locator("#settings-close").click()
                expect(page.locator("#app-settings")).to_be_hidden()
                # An answer for this profile is on its way when the window leaves it.
                app.tell("hold", path="/api/room", origin=app.origin(home))
                app.tell("hold", path="/api/workspace", origin=app.origin(home))
                page_until(page, lambda: any(app.tell("state")["held"]), "a pending read")
            page_until(page, lambda: app.client_pid(work), "the other Client")
            page.wait_for_timeout(500)
            assert app.selected() == "default"
            expect(page.locator("#messages")).to_contain_text(HOME_NEWS)

            # Now for real: the window asks for this profile's own sign-in.
            choose(page, "Work")
            expect(sign_in_form).to_be_visible(timeout=30_000)
            # Saving gave the record a new ID. The profile, and so its page, is the same.
            assert app.selected() != "default"
            assert app.tell("state")["page"] == app.origin(work) + "/"
            app.tell("release")
            page.wait_for_timeout(500)
            expect(body).not_to_contain_text(HOME_NEWS)
            expect(rooms).not_to_contain_text(HOME_ROOM)
            sign_in(page, work)
            expect(page.locator("#connection")).to_have_text("Client ready", timeout=30_000)
            work_agent = agents.enter_context(agent_of(work))
            work_room = working(work_agent, "Work Agent", WORK_ROOM)
            open_room(page, WORK_ROOM)
            say(work_agent, work_room, WORK_NEWS)
            expect(page.locator("#messages")).to_contain_text(WORK_NEWS)
            expect(body).not_to_contain_text(HOME_ROOM)
            # Since the switch, only the new profile's page reached the host with a request.
            assert {origin for origin, *_ in app.tell("state")["seen"]} == {app.origin(work)}

            # The first agent never noticed: same Client, same session, still at work.
            assert app.client_pid(home) == home_client
            say(home_agent, home_room, "While you were away")

            # And back: the same Client, signed in, with its room and what happened meanwhile.
            choose(page, "Original TeamUp profile")
            expect(rooms).to_contain_text(HOME_ROOM, timeout=30_000)
            expect(sign_in_form).to_be_hidden()
            open_room(page, HOME_ROOM)
            expect(page.locator("#messages")).to_contain_text("While you were away")
            expect(body).not_to_contain_text(WORK_ROOM)
            assert app.client_pid(home) == home_client
            say(work_agent, work_room, "Working on")

            # Once more: the sign-in of the other profile is still there too.
            work_client = app.client_pid(work)
            choose(page, "Work")
            expect(rooms).to_contain_text(WORK_ROOM, timeout=30_000)
            open_room(page, WORK_ROOM)
            expect(page.locator("#messages")).to_contain_text("Working on")
            assert app.client_pid(work) == work_client
            final = app.tell("state")
            assert not {"relaunch", "quit"} & set(final["dialogs"]), final["dialogs"]
        # Closing the app leaves both Clients to their agents.
        assert alive(home_client) and alive(work_client)
    finally:
        desk.stop_clients()
