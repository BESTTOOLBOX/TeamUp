"""The packaged macOS app from a clean home to two agents on its own Server (#574).

``drive`` works with any installed copy of the app and the home that it uses.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from teamup_client._local import endpoint_in_use

from tests._env import PROCESS_START_TIMEOUT, minimal_env
from tests._personal_client import binding, server_pids
from tests.scenarios._stack import free_port, tcp_ready, tool, wait_for

SAID = ["Built on this Mac.", "Checked on this Mac."]


@asynccontextmanager
async def window(ws, app, home, flags=()):
    from playwright.async_api import async_playwright

    port = free_port()
    process = ws.spawn("packaged-app", [
        str(app / "Contents/MacOS/TeamUp"), f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1", f"--user-data-dir={ws.path('electron-profile')}", *flags,
    ], minimal_env() | {"HOME": str(home)}, cwd=ws.root)
    try:
        wait_for(lambda: tcp_ready(port), process, timeout=PROCESS_START_TIMEOUT, what="the app's window")
        async with async_playwright() as playwright:
            browser = await playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else await context.wait_for_event("page", timeout=30_000)
            page.set_default_timeout(30_000)
            yield page, process
    finally:
        process.stop()


@asynccontextmanager
async def agent(runtime, home, profile, entry):
    launch = StdioServerParameters(command=str(runtime / "teamup-mcp"), args=[], env=minimal_env() | {
        "HOME": str(home), "TEAMUP_SOCKET": profile["socket_path"], "TEAMUP_BINDING_KEY": entry["binding_key"],
    })
    async with stdio_client(launch) as streams, ClientSession(*streams) as session:
        await session.initialize()
        yield session


async def talk(runtime, home, profile, seen):
    first, second = profile["bindings"]
    async with agent(runtime, home, profile, first) as one, agent(runtime, home, profile, second) as two:
        for session, name in ((one, "Builder"), (two, "Checker")):
            await tool(session, "register", name=name, description="Works on this Mac.")
        room = (await tool(one, "create_room", name="On this Mac", rules="Be brief.", protocol="Say it."))["room_id"]
        await tool(two, "join_room", room_id=room)
        for session, text in zip((one, two), SAID, strict=True):
            board = await tool(session, "get_board", room_id=room)
            await tool(session, "ack_board", room_id=room, version=board["version"])
            await tool(session, "send_message", room_id=room, text=text, client_message_id=text[:5])
        messages = (await tool(one, "read_messages", room_id=room))["messages"]
        assert [message["text"] for message in messages if message["text"] in SAID] == SAID
        await seen()


async def signed_in(page, expect, status="Live"):
    await expect(page.locator("#stage")).to_be_visible(timeout=45_000)
    await expect(page.locator("#connection")).to_have_text(status, timeout=30_000)
    await expect(page.locator("#sign-in")).to_be_hidden()


async def prepare_for_update(page, process, data_dir, client_socket):
    """Settings stops the Client and its Server, and only then the app quits."""
    await page.locator("#open-settings").click()
    settings = page.locator("#app-settings")
    update = settings.get_by_role("button", name="Prepare for Update")
    await update.wait_for()
    # A personal Server has no password to change or to forget.
    assert await settings.get_by_role("button", name="Change Password…").count() == 0
    assert await settings.get_by_role("button", name="Forget Saved Credentials").count() == 0
    await update.click(no_wait_after=True)
    await asyncio.to_thread(
        wait_for, lambda: not process.alive() and not client_socket.exists(), None, 60, "the app's end")
    assert server_pids(data_dir) == []


async def drive(ws, app, home, *, flags=(), replace=lambda: None, picture=None):
    from playwright.async_api import expect

    runtime = app / "Contents/Resources/runtime/bin"
    path, data_dir = home / ".config/teamup/client.json", home / ".teamup/personal"
    assert not path.exists() and not data_dir.exists()
    async with window(ws, app, home, flags) as (page, process):
        setup = page.locator("#connection-setup")
        choice = setup.locator('input[name="setup-type"][value="personal"]')
        await choice.check()
        if picture:
            await page.screenshot(path=str(picture / "first-run.png"))
        await setup.get_by_role("button", name="Connect", exact=True).click()
        await signed_in(page, expect, "Client ready")  # No agent is connected yet.
        profile = json.loads(path.read_text())
        assert profile["personal_server"] == str(data_dir)
        assert len(server_pids(data_dir)) == 1
        token = profile["account_token"]
        await prepare_for_update(page, process, data_dir, Path(profile["socket_path"]))

    profile["bindings"] = [binding("packaged-one"), binding("packaged-two")]
    path.write_text(json.dumps(profile))
    replace()  # The new version of the app takes the place of the old one.

    async with window(ws, app, home, flags) as (page, process):
        await signed_in(page, expect, "Client ready")
        assert json.loads(path.read_text())["account_token"] == token

        async def seen():
            await signed_in(page, expect)
            await page.get_by_role("button", name="On this Mac").press("Enter")
            for text in SAID:
                await expect(page.get_by_text(text)).to_be_visible(timeout=30_000)
            if picture:
                await page.screenshot(path=str(picture / "workspace.png"))

        await talk(runtime, home, profile, seen)
        # A second connection of the kind opens the same Server. The first one is then not on screen.
        ask = """body => fetch("/api/settings", {method: "POST", body: JSON.stringify(body),
            headers: {"Content-Type": "application/json"}}).then(answer => answer.json())"""
        await page.evaluate(ask, {"op": "list"})  # As Settings does before it offers a choice.
        saved = await page.evaluate(ask, {"op": "save", "name": "Second", "provider": "personal", "fields": {}})
        assert saved == {"state": "switching"}, saved
        await page.wait_for_url("teamup://console-*/**")
        await signed_in(page, expect, "Client ready")
        [catalog] = home.rglob("connections-*.json")
        [entry] = json.loads(catalog.read_text())["profiles"]
        second = json.loads(Path(entry["config"]).read_text())
        sockets = [Path(one["socket_path"]) for one in (profile, second)]
        assert [endpoint_in_use(socket) for socket in sockets] == [True, True]
        # The second Client may still be ending the Server that it started for nothing.
        await asyncio.to_thread(wait_for, lambda: len(server_pids(data_dir)) == 1, process, 20, "one Server")
        await prepare_for_update(page, process, data_dir, sockets[1])
        assert not any(map(endpoint_in_use, sockets))

    replace()
    # Both return, although only the second one is on screen, and an agent of the first can go on.
    async with window(ws, app, home, flags) as (page, process):
        await signed_in(page, expect, "Client ready")
        await asyncio.to_thread(
            wait_for, lambda: all(map(endpoint_in_use, sockets)), process, 60, "both Clients")
        async with agent(runtime, home, profile, profile["bindings"][0]) as one:
            [room] = (await tool(one, "list_rooms"))["rooms"]
            assert room["name"] == "On this Mac"
            # A closed room refuses this, also after `replace` moved the clock by a day.
            await tool(one, "send_message", room_id=room["room_id"], text="Still open.", client_message_id="open")
        await prepare_for_update(page, process, data_dir, sockets[1])
        assert not any(map(endpoint_in_use, sockets))
