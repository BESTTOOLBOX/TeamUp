"""Prove that two addresses lead to this running Server (client-server-v1.md, #577)."""

import re
from collections import deque
from collections.abc import Callable, Coroutine
from hashlib import sha256
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Annotated

from fastapi import Depends, FastAPI, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .collaboration import CollaborationError

IDENTITY_PATH = "/v1/server-identity"
TICKET_PATH = "/v1/auth/transport-ticket"
REDEEM_PATH = TICKET_PATH + "/redeem"
PATHS = frozenset({IDENTITY_PATH, TICKET_PATH, REDEEM_PATH})

TICKET_SECONDS = 120
TICKETS_PER_OWNER = 5
FAILURES_PER_WINDOW = 30
FAILURE_WINDOW_SECONDS = 60
_TICKET = re.compile(r"[A-Za-z0-9_-]{43}")


class ServerIdentity(BaseModel):
    server_id: str


class TransportTicket(BaseModel):
    ticket: str
    server_id: str
    owner_id: str
    expires_in: int


class TicketRedemption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ticket: Annotated[str, Field(strict=True, max_length=512)]


class RedeemedTicket(BaseModel):
    server_id: str
    owner_id: str


class TransportTickets:
    """One-time tickets of this process. Only their digests are kept, and only in memory.

    Memory is the point: a restored copy of the database, or this Server after a
    restart, cannot redeem a ticket that this process issued.
    """

    def __init__(self, *, clock: Callable[[], float] = monotonic) -> None:
        self._clock = clock
        self._lock = Lock()
        self._tickets: dict[bytes, tuple[str, float]] = {}
        self._failures: deque[float] = deque()

    def issue(self, owner_id: str) -> str:
        ticket = token_urlsafe(32)
        with self._lock:
            now = self._clock()
            self._tickets = {
                digest: held for digest, held in self._tickets.items() if held[1] > now
            }
            if sum(owner == owner_id for owner, _ in self._tickets.values()) >= TICKETS_PER_OWNER:
                raise CollaborationError("rate_limited")
            self._tickets[sha256(ticket.encode()).digest()] = (owner_id, now + TICKET_SECONDS)
        return ticket

    def redeem(self, ticket: str) -> str:
        """Use up ``ticket`` and return its account. Every failure looks the same."""
        with self._lock:
            now = self._clock()
            if _TICKET.fullmatch(ticket):
                held = self._tickets.pop(sha256(ticket.encode()).digest(), None)
                if held is not None and held[1] > now:
                    return held[0]
            while self._failures and now - self._failures[0] >= FAILURE_WINDOW_SECONDS:
                self._failures.popleft()
            if len(self._failures) >= FAILURES_PER_WINDOW:
                raise CollaborationError("rate_limited")
            self._failures.append(now)
        raise CollaborationError("unauthorized")


def register(
    app: FastAPI,
    *,
    server_id: Callable[[], str],
    bearer: Callable[..., str],
    account_owner: Callable[[str], str],
    reject_body: Callable[[Request], Coroutine],
    require_utf8: Callable[[Request], Coroutine],
) -> None:
    tickets = TransportTickets()

    @app.get(IDENTITY_PATH, dependencies=[Depends(reject_body)])
    def server_identity(response: Response) -> ServerIdentity:
        response.headers["Cache-Control"] = "no-store"
        return ServerIdentity(server_id=server_id())

    @app.post(TICKET_PATH, dependencies=[Depends(reject_body)])
    def issue_transport_ticket(
        token: Annotated[str, Depends(bearer)], response: Response
    ) -> TransportTicket:
        response.headers["Cache-Control"] = "no-store"
        owner_id = account_owner(token)
        return TransportTicket(
            ticket=tickets.issue(owner_id), server_id=server_id(), owner_id=owner_id,
            expires_in=TICKET_SECONDS,
        )

    @app.post(REDEEM_PATH, dependencies=[Depends(require_utf8)])
    def redeem_transport_ticket(body: TicketRedemption, response: Response) -> RedeemedTicket:
        response.headers["Cache-Control"] = "no-store"
        return RedeemedTicket(server_id=server_id(), owner_id=tickets.redeem(body.ticket))
