"""A changed connection asks which Server it leads to before it sends a secret (#577)."""

import asyncio
from types import SimpleNamespace

import httpx
import pytest
from teamup_client import _upstream
from teamup_client.ipc import ClientError

EXPECTED, OTHER = "a" * 64, "b" * 64
IDENTITY = "/v1/server-identity"


class Address:
    """What answers at the address: a Server's identity, None for one that cannot say."""

    def __init__(self, identity=EXPECTED):
        self.identity, self.seen, self.problem = identity, [], None

    async def __call__(self, request):
        self.seen.append((request.url.path, "authorization" in request.headers))
        if self.problem is not None:
            raise self.problem("down", request=request)
        if request.url.path == IDENTITY:
            if self.identity is None:
                return httpx.Response(404, json={"error": {"code": "not_found", "message": "x"}})
            return httpx.Response(200, json={"server_id": self.identity})
        if request.url.path == "/v1/events":
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, text="")
        return httpx.Response(200, json={"ok": True})

    def secrets(self):
        return [path for path, bearer in self.seen if bearer]

    def asked(self):
        return [path for path, _ in self.seen].count(IDENTITY)


def check(*, confirmed=True):
    # No frozen keys are needed: silence is accepted only with them, as set below.
    return _upstream._IdentityCheck(SimpleNamespace(
        expected_server=SimpleNamespace(server_id=EXPECTED, owner_id="ada", confirmed=confirmed),
        workspace_scope=None,
    ))


def scenario(address, steps, identity=None):
    async def run():
        async with httpx.AsyncClient(
            base_url="https://team.example.com", transport=httpx.MockTransport(address)
        ) as http:
            await steps(_upstream.Upstream([http], http, identity=identity or check()))

    asyncio.run(run())


async def read(upstream):
    return await upstream.request("GET", "/rooms", "secret")


async def listen(upstream):
    async with upstream.events("secret"):
        pass


@pytest.mark.parametrize("use", [read, listen])
def test_nothing_secret_goes_to_another_server(use):
    address = Address(OTHER)

    async def steps(upstream):
        with pytest.raises(ClientError, match="another TeamUp Server"):
            await use(upstream)

    scenario(address, steps)
    assert address.asked() == 1 and address.secrets() == []


@pytest.mark.parametrize("use", [read, listen])
@pytest.mark.parametrize("problem", [httpx.ConnectError, httpx.ConnectTimeout])
def test_the_address_is_asked_again_after_a_failed_connection(use, problem):
    address = Address()

    async def steps(upstream):
        await use(upstream)
        await use(upstream)
        assert address.asked() == 1
        address.problem = problem
        with pytest.raises(ClientError):
            await use(upstream)
        address.problem, address.identity = None, OTHER
        address.seen.clear()
        with pytest.raises(ClientError, match="another TeamUp Server"):
            await use(upstream)

    scenario(address, steps)
    assert address.secrets() == []


def test_a_refusal_stands_for_thirty_seconds(monkeypatch):
    now, address = [1000.0], Address(OTHER)
    monkeypatch.setattr(_upstream, "monotonic", lambda: now[0])

    async def steps(upstream):
        async def refused():
            with pytest.raises(ClientError, match="another TeamUp Server"):
                await read(upstream)

        await refused()
        address.identity = EXPECTED
        now[0] += _upstream.IDENTITY_REFUSAL_SECONDS - 1
        await refused()
        assert address.asked() == 1
        now[0] += 1
        assert await read(upstream) == {"ok": True}
        assert address.asked() == 2

    assert _upstream.IDENTITY_REFUSAL_SECONDS == 30
    scenario(address, steps)


@pytest.mark.parametrize(("confirmed", "covered", "trusted"), [
    (True, True, True), (False, True, False), (True, False, False),
])
def test_silence_is_trusted_only_when_confirmed_at_the_proven_address(
    monkeypatch, confirmed, covered, trusted
):
    monkeypatch.setattr(_upstream, "frozen_scope", lambda _config: object() if covered else None)
    address = Address(None)

    async def steps(upstream):
        if trusted:
            assert await read(upstream) == {"ok": True}
        else:
            with pytest.raises(ClientError, match="another TeamUp Server"):
                await read(upstream)

    scenario(address, steps, check(confirmed=confirmed))
    assert address.secrets() == (["/v1/rooms"] if trusted else [])
