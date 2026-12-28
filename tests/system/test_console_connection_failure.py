"""A real Client against real loopback Servers that fail (#572).

The Client is started the way the Windows hosts start it (`serve --console`) and
reached over its loopback listener, which every platform has.
"""

import asyncio
import json
import secrets
import sys
import threading
import time
from contextlib import asynccontextmanager, contextmanager, suppress

import httpx
from teamup_client import _console, _upstream
from teamup_client import main as client_main

from tests._env import isolated_client_config, short_socket_dir
from tests._private import private_data_dir
from tests._tls import Authority, closed_port, listener

CREDENTIALS = {"username": "alice", "password": "a password"}


@contextmanager
def private_root(tmp_path):
    if sys.platform == "win32":
        yield private_data_dir(tmp_path)
        return
    with short_socket_dir() as directory:
        yield directory


def write_profile(path, data):
    path.write_text(json.dumps(isolated_client_config({"bindings": [], **data})), encoding="utf-8")
    if sys.platform != "win32":
        path.chmod(0o600)


@asynccontextmanager
async def client(monkeypatch, profile):
    endpoints = asyncio.Queue()
    monkeypatch.setattr(client_main, "print", lambda value, **_: endpoints.put_nowait(value), raising=False)
    daemon = asyncio.create_task(client_main._serve(profile, console=True))
    try:
        async with asyncio.timeout(10):
            url = (await endpoints.get()).splitlines()[0]
        origin, launch = url.split("/#")
        async with httpx.AsyncClient(
            base_url=origin, headers={"Authorization": f"Bearer {launch}", "Origin": origin},
            trust_env=False, timeout=30,
        ) as console:
            yield console
    finally:
        daemon.cancel()
        with suppress(asyncio.CancelledError):
            await daemon


def causes(monkeypatch):
    """What each attempt met, for the message of a failed comparison: types only."""
    met = []
    classify = _upstream.transport_failure

    def recorded(error):
        chain, current = [], error
        while current is not None and len(chain) < 8:
            chain.append(type(current).__name__)
            current = current.__cause__ or current.__context__
        met.append(" < ".join(chain))
        return classify(error)

    monkeypatch.setattr(_upstream, "transport_failure", recorded)
    return met


def test_a_running_https_client_tells_the_three_failures_from_a_rejected_password(tmp_path, monkeypatch):
    met = causes(monkeypatch)

    async def scenario(root):
        trusted, unknown = Authority(root, "trusted"), Authority(root, "unknown")
        port = closed_port()
        origin = f"https://127.0.0.1:{port}"
        destination = {"transport": "https", "origin": origin}
        profile = root / "client.json"
        write_profile(profile, {
            "server_url": origin, "socket_path": str(root / "client.sock"), "ca_file": str(trusted.ca_file),
        })
        async with client(monkeypatch, profile) as console:
            async def shown():
                return (await console.get("/api/destination")).json()

            async def attempt():
                met.clear()
                began = time.monotonic()
                answer = await console.post("/api/login", json=CREDENTIALS)
                met.append(f"{time.monotonic() - began:.1f} s")
                return answer.status_code, answer.json(), await shown()

            def failed(failure):
                return 503, {"state": "unavailable", "failure": failure}, {
                    "destination": destination, "failure": failure,
                }

            assert await shown() == {"destination": destination}
            # 1. Nothing listens at the address.
            assert await attempt() == failed("connection_failed"), met
            # 2. A listener whose certificate the profile's CA did not sign: nothing is sent.
            with listener(tls=unknown.server_context(), port=port) as (_port, seen):
                assert await attempt() == failed("certificate_untrusted"), met
                assert seen == []
            # 3. A verified listener that is not a TeamUp Server.
            with listener(lambda _h: (502, b"<html>Bad gateway</html>"), tls=trusted.server_context(), port=port):
                assert await attempt() == failed("server_unavailable"), met
            # A Server that refuses the sign-in with a code about sessions has answered, so
            # the failure before it is over. That it ends no saved account is pinned in
            # test_console_failure.py: this Console offers a sign-in only without one.
            for code in ("session_revoked", "session_expired"):
                assert await attempt() == failed("connection_failed")
                with listener(
                    lambda _h, code=code: (401, {"error": {"code": code}}), tls=trusted.server_context(), port=port,
                ):
                    assert await attempt() == (503, {"state": "unavailable"}, {"destination": destination})
            # 4. The same address again as a TeamUp Server that refuses the password: a retry
            # needs no restart, and a rejection is not a connection problem.
            with listener(tls=trusted.server_context(), port=port) as (_port, seen):
                assert await attempt() == (401, {"state": "wrong_credentials"}, {"destination": destination})
                assert {(row["method"], row["path"]) for row in seen} == {("POST", "/v1/auth/login")}

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))


def test_a_sign_in_whose_answer_trickles_in_until_the_time_limit_is_a_connection_failure(tmp_path, monkeypatch):
    # Every byte restarts the limit for one read, so only the limit of the whole sign-in ends it.
    # That limit is reached when the listener says so, while its answer trickles in: a slow
    # machine cannot reach it earlier.
    monkeypatch.setattr(_console, "CONSOLE_LOGIN_SECONDS", 3600)
    finished = threading.Event()
    limits = []
    timeout = asyncio.timeout

    def recorded(delay):
        limit = timeout(delay)
        if delay == 3600:
            limits.append((asyncio.get_running_loop(), limit))
        return limit

    monkeypatch.setattr(asyncio, "timeout", recorded)

    def trickle(handler):
        [(loop, limit)] = limits
        with suppress(OSError):
            handler.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 400\r\n\r\n")
            handler.wfile.write(b" ")
            loop.call_soon_threadsafe(lambda: limit.reschedule(loop.time()))
            while not finished.wait(0.1):
                handler.wfile.write(b" ")
        return 503, b""

    async def scenario(root):
        authority = Authority(root)
        with listener(trickle, tls=authority.server_context()) as (port, seen):
            origin = f"https://127.0.0.1:{port}"
            write_profile(root / "client.json", {
                "server_url": origin, "socket_path": str(root / "client.sock"), "ca_file": str(authority.ca_file),
            })
            try:
                async with client(monkeypatch, root / "client.json") as console:
                    answer = await console.post("/api/login", json=CREDENTIALS)
                    assert (answer.status_code, answer.json()) == (
                        503, {"state": "unavailable", "failure": "connection_failed"},
                    )
                    assert (await console.get("/api/destination")).json() == {
                        "destination": {"transport": "https", "origin": origin}, "failure": "connection_failed",
                    }
            finally:
                finished.set()
            assert [row["path"] for row in seen] == ["/v1/auth/login"]

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))


def test_a_refused_certificate_stays_the_reason_when_the_time_limit_ends_the_closing(tmp_path, monkeypatch):
    """The Client knows the reason by then, and "connection_failed" would send people to their network."""
    monkeypatch.setattr(_console, "CONSOLE_LOGIN_SECONDS", 3600)
    limits = []
    timeout = asyncio.timeout

    def recorded(delay):
        limit = timeout(delay)
        if delay == 3600:
            limits.append(limit)
        return limit

    async def never_closed(_upstream):
        [limit] = limits
        limit.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "timeout", recorded)
    monkeypatch.setattr(_upstream.Upstream, "end_requests", never_closed)

    async def scenario(root):
        trusted, unknown = Authority(root, "trusted"), Authority(root, "unknown")
        with listener(tls=unknown.server_context()) as (port, seen):
            origin = f"https://127.0.0.1:{port}"
            write_profile(root / "client.json", {
                "server_url": origin, "socket_path": str(root / "client.sock"), "ca_file": str(trusted.ca_file),
            })
            async with client(monkeypatch, root / "client.json") as console:
                answer = await console.post("/api/login", json=CREDENTIALS)
                assert (answer.status_code, answer.json()) == (
                    503, {"state": "unavailable", "failure": "certificate_untrusted"},
                )
                assert (await console.get("/api/destination")).json() == {
                    "destination": {"transport": "https", "origin": origin}, "failure": "certificate_untrusted",
                }
            assert seen == []

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))


def test_signing_in_on_another_profile_sends_nothing_to_or_from_the_first_profile(tmp_path, monkeypatch):
    """Request log: the profile a window switches to authorizes itself.

    The second profile stands in for the saved SSH connection: its Client reaches
    its own Server (over a loopback origin here, where a real one uses the SSH
    forward). The first profile holds a saved account token and is not running.
    """
    first_token = secrets.token_urlsafe(32)

    async def scenario(root):
        authority = Authority(root)
        with (
            listener(tls=authority.server_context()) as (first_port, first_seen),
            listener() as (second_port, second_seen),
        ):
            first, second = root / "https.json", root / "ssh.json"
            write_profile(first, {
                "server_url": f"https://127.0.0.1:{first_port}", "socket_path": str(root / "https.sock"),
                "ca_file": str(authority.ca_file), "account_token": first_token,
            })
            write_profile(second, {
                "server_url": f"http://127.0.0.1:{second_port}", "socket_path": str(root / "ssh.sock"),
            })
            before = first.read_bytes()
            password = "the second profile's own password"
            async with client(monkeypatch, second) as console:
                assert (await console.get("/api/login")).json()["state"] == "sign_in_required"
                answer = await console.post("/api/login", json={"username": "bob", "password": password})
                assert answer.json() == {"state": "wrong_credentials"}
            assert first_seen == []
            assert {(row["method"], row["path"]) for row in second_seen} == {("POST", "/v1/auth/login")}
            for row in second_seen:
                assert json.loads(row["body"]) == {"username": "bob", "password": password}
                assert row["authorization"] is None
            assert first_token not in json.dumps(second_seen)
            assert first.read_bytes() == before
            assert [path.name for path in root.iterdir() if path.name.startswith("https")] == ["https.json"]

    with private_root(tmp_path) as root:
        asyncio.run(scenario(root))
