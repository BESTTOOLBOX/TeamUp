"""Server identity and transport tickets (client-server-v1.md, #577)."""

import secrets
import shutil
import sqlite3
from contextlib import closing

import pytest
from fastapi.testclient import TestClient
from teamup_server import transport_tickets
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app
from teamup_server.transport_tickets import TransportTickets

from tests._private import private_data_dir

PASSWORD = "transport-ticket-password"
IDENTITY = "/v1/server-identity"
ISSUE = "/v1/auth/transport-ticket"
REDEEM = ISSUE + "/redeem"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def server(tmp_path):
    database, keys = tmp_path / "server.db", {"legacy": secrets.token_urlsafe(32)}
    core = Collaboration(database, keys)
    for name in ("ada", "grace"):
        core.create_account(name, PASSWORD)
    core.grant_console_read("ada")
    with TestClient(create_app(database, keys)) as client:
        yield client, core, database, keys


def account(core, name="ada", purpose="enrollment"):
    return core.login(name, PASSWORD, purpose)["access_token"]


def refused(response, status, code):
    assert (response.status_code, response.json()["error"]["code"]) == (status, code)
    assert response.headers["cache-control"] == "no-store"


def test_a_ticket_names_the_server_and_the_account_once(server):
    client, core, _, _ = server
    identity = client.get(IDENTITY)
    assert identity.headers["cache-control"] == "no-store"
    assert set(identity.json()) == {"server_id"}
    server_id = identity.json()["server_id"]
    assert len(server_id) == 64 and int(server_id, 16) >= 0

    token = account(core)
    owner = client.get(
        "/v1/auth/capabilities", params={"include_owner": True}, headers=bearer(token)
    ).json()["owner_id"]
    issued = client.post(ISSUE, headers=bearer(token))
    assert issued.headers["cache-control"] == "no-store"
    answer = issued.json()
    ticket = answer.pop("ticket")
    assert answer == {"server_id": server_id, "owner_id": owner, "expires_in": 120}
    redeemed = client.post(REDEEM, json={"ticket": ticket})
    assert redeemed.headers["cache-control"] == "no-store"
    assert redeemed.json() == {"server_id": server_id, "owner_id": owner}
    refused(client.post(REDEEM, json={"ticket": ticket}), 401, "unauthorized")
    # The ticket is no credential.
    refused(client.post(ISSUE, headers=bearer(ticket)), 401, "unauthorized")


def test_the_identity_does_not_show_the_ledger_id(server):
    client, _, database, _ = server
    with closing(sqlite3.connect(database)) as connection:
        (deployment,) = connection.execute("SELECT deployment_id FROM deployment_identity").fetchone()
    assert deployment not in client.get(IDENTITY).text


def test_only_a_live_enrollment_session_gets_a_ticket(server):
    client, core, _, keys = server
    member = secrets.token_urlsafe(32)
    assert client.post("/v1/members", headers=bearer(keys["legacy"]), json={
        "harness_instance_id": "harness", "session_key": "session", "name": "member",
        "description": "Member", "member_token": member,
    }).status_code == 200
    for headers in ({}, *map(bearer, (
        keys["legacy"], member, account(core, purpose="console"), "invalid",
    ))):
        refused(client.post(ISSUE, headers=headers), 401, "unauthorized")
    token = account(core)
    refused(client.post(ISSUE, headers=bearer(token), json={}), 422, "invalid_request")
    core.disable_account("ada")
    refused(client.post(ISSUE, headers=bearer(token)), 401, "unauthorized")


def test_a_malformed_redemption_is_refused(server):
    client = server[0]
    for body in ({}, {"ticket": 1}, {"ticket": "x" * 513}, {"ticket": "x", "more": 1}, []):
        refused(client.post(REDEEM, json=body), 422, "invalid_request")
    for ticket in ("", "x", "é" * 43, "x" * 43):
        refused(client.post(REDEEM, json={"ticket": ticket}), 401, "unauthorized")
    assert client.get(REDEEM).headers["cache-control"] == "no-store"


def test_a_restored_copy_states_the_same_identity_and_cannot_redeem(server, tmp_path):
    client, core, database, keys = server
    copy = private_data_dir(tmp_path, "copy") / "copy.db"
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(copy)) as target:
        source.backup(target)
    shutil.copymode(database, copy)
    ticket = client.post(ISSUE, headers=bearer(account(core))).json()["ticket"]
    with TestClient(create_app(copy, keys)) as other:
        assert other.get(IDENTITY).json() == client.get(IDENTITY).json()
        refused(other.post(REDEEM, json={"ticket": ticket}), 401, "unauthorized")
    # The attempt elsewhere did not use the ticket up.
    assert client.post(REDEEM, json={"ticket": ticket}).status_code == 200


def test_another_server_has_another_identity(server, tmp_path):
    other_database = private_data_dir(tmp_path, "other") / "other.db"
    with TestClient(create_app(other_database, {})) as other:
        assert other.get(IDENTITY).json() != server[0].get(IDENTITY).json()


def test_a_ticket_expires_and_an_account_holds_five():
    now = [0.0]
    tickets = TransportTickets(clock=lambda: now[0])
    held = [tickets.issue("ada") for _ in range(transport_tickets.TICKETS_PER_OWNER)]
    with pytest.raises(CollaborationError, match="rate_limited"):
        tickets.issue("ada")
    assert tickets.redeem(tickets.issue("grace")) == "grace"
    assert tickets.redeem(held[0]) == "ada"
    tickets.issue("ada")
    now[0] = transport_tickets.TICKET_SECONDS
    with pytest.raises(CollaborationError, match="unauthorized"):
        tickets.redeem(held[1])
    assert tickets.redeem(tickets.issue("ada")) == "ada"


def test_guessing_is_limited_and_never_blocks_a_valid_ticket():
    now = [0.0]
    tickets = TransportTickets(clock=lambda: now[0])
    for _ in range(transport_tickets.FAILURES_PER_WINDOW):
        with pytest.raises(CollaborationError, match="unauthorized"):
            tickets.redeem("x" * 43)
    with pytest.raises(CollaborationError, match="rate_limited"):
        tickets.redeem("x" * 43)
    assert tickets.redeem(tickets.issue("ada")) == "ada"
    now[0] = transport_tickets.FAILURE_WINDOW_SECONDS
    with pytest.raises(CollaborationError, match="unauthorized"):
        tickets.redeem("x" * 43)
