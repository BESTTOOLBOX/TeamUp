"""Change how one Workspace reaches its Server, in place (client-console.md, #577).

The settings helper runs these operations. `move` and `restore` prove with a one-time
ticket that both connections lead to the same running Server before any login is sent to
the new one, and then replace the profile once. Nothing here changes a stored row.
"""

import asyncio
import os
import ssl
import sys
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from . import _config
from ._config import ConfigError
from ._connection import SSHProvider, TransportError
from ._local import EndpointInUse, lock_endpoint, request_stop, stop_request
from ._protocol import is_string
from ._server_address import frozen_scope
from ._server_settings import _file, _probe
from ._upstream import connect, console_account_owner, server_identity
from .communication import ProviderError
from .ipc import ClientError

# Both proofs together, then the wait for the Client, then the check. The desktop's own
# limit for a change is longer than the sum, so it gets an answer (settings.cjs).
PROOF_SECONDS = 45
STOP_SECONDS = 30
CHECK_SECONDS = 15
# Longer than what another change can still need, and with a stop and a check of its own
# still within the desktop's limit.
RESUME_WAIT_SECONDS = 95
_POLL = 0.1


class ChangeFailed(ProviderError):
    """A change that ended after the Client was asked to stop; the desktop starts it again."""

    stopped = True


@dataclass(frozen=True)
class _Profile:
    path: Path
    data: dict
    contents: bytes
    config: _config.ClientConfig


def _load(path) -> _Profile:
    path = _config.canonical_profile_path(path)
    data, contents = _config._read(path)
    return _Profile(path, data, contents, _config._parse(path, data))


def _change(config) -> str | None:
    """What this profile offers: a move to HTTPS, the way back, or nothing."""
    if config.expected_server is not None:
        return "return" if frozen_scope(config) is not None else None
    if config.enrollment_key is not None or config.server_url.startswith("https://"):
        return None
    if config.personal_server is not None:
        return None  # It has no HTTPS address, and its account no password to enter there.
    return "move"


def describe(path) -> dict:
    """Read-only: no lock, no network, no certificate file."""
    config = _config.read_config(path, load_trust=False)
    previous = config.previous
    return {
        "current": config.destination,
        "previous": None if previous is None else previous.destination,
        "change": _change(config),
    }


def _projection(config) -> dict:
    """The provider and form fields that the desktop's catalog shows for this profile."""
    if config.personal_server is not None:
        return {"provider": "personal", "fields": {}}
    if config.managed_ssh is not None:
        ssh = config.managed_ssh
        user, _, host = ssh.host.rpartition("@")
        return {"provider": "ssh", "fields": {
            "host": host, "user": user, "ssh_port": str(ssh.ssh_port or ""),
            "remote_port": str(ssh.remote_port), "identity_file": ssh.identity_file or "",
        }}
    if config.server_url.startswith("https://"):
        return {"provider": "https", "fields": {"url": config.server_url}}
    return {"provider": "http", "fields": {"url": config.server_url}}


def _answer(state, path, data) -> dict:
    projection = _projection(_config._parse(path, data, load_trust=False))
    if projection["provider"] == "https":
        ca_file = data.get("ca_file")
        projection["fields"]["ca_file"] = str(path.parent / ca_file) if ca_file else ""
    return {"state": state, **projection}


@contextmanager
def _one_change(config):
    try:
        with lock_endpoint(_change_lock(config), remove_stale_socket=False):
            yield
    except EndpointInUse:
        raise ProviderError("change_in_progress") from None


def _change_lock(config):
    return config.socket_path.with_name(f"{config.socket_path.name}.change")


@asynccontextmanager
async def _open(config, ssh_program):
    """The Server through ``config``'s transport, apart from any Client that uses it.

    It carries no identity check of its own: the caller asks before it sends anything.
    """
    config = replace(config, expected_server=None)
    if config.managed_ssh is None:
        async with connect(config) as upstream:
            yield upstream.request
        return
    # As for a connection test: a socket path has little room on macOS.
    root = None if sys.platform == "win32" else "/tmp"
    with TemporaryDirectory(prefix="tu-move-", dir=root) as folder:
        socket = Path(folder).resolve() / "server.sock"
        async with (
            SSHProvider(ssh_program, socket, config.managed_ssh).open(),
            connect(
                replace(config, server_socket=socket), transport_ready=lambda: True,
            ) as upstream,
        ):
            yield upstream.request


async def _identity(request) -> str:
    identity = await server_identity(request)
    if identity is None:
        raise ProviderError("migration_unsupported")
    return identity


async def _issue(request, token) -> dict:
    if token is None:
        raise ProviderError("sign_in_required")
    try:
        ticket = await request("POST", "/auth/transport-ticket", token, member_auth=False)
    except ClientError as error:
        if error.code in {"unauthorized", "session_expired", "session_revoked"}:
            raise ProviderError("sign_in_required") from None
        if error.code == "not_found":
            raise ProviderError("migration_unsupported") from None
        if error.code == "rate_limited":
            raise ProviderError("rate_limited") from None
        raise
    if not (
        is_string(ticket.get("ticket"), 512) and is_string(ticket.get("server_id"), 64)
        and is_string(ticket.get("owner_id"), 256)
    ):
        raise ProviderError("server_unavailable")
    return ticket


async def _redeem(request, ticket) -> None:
    """Show that this address leads to the Server that issued ``ticket``."""
    try:
        proof = await request(
            "POST", "/auth/transport-ticket/redeem", body={"ticket": ticket["ticket"]},
            member_auth=False,
        )
    except ClientError as error:
        if error.code == "unavailable":
            raise
        # The Server that issued a ticket always accepts it.
        raise ProviderError("server_identity_mismatch") from None
    if any(proof.get(name) != ticket[name] for name in ("server_id", "owner_id")):
        raise ProviderError("server_identity_mismatch")


def _unusable(error: ClientError) -> ProviderError:
    return ProviderError(getattr(error, "failure", None) or "server_unavailable")


@contextmanager
def _proving():
    """The errors of steps 1 and 2, which change nothing."""
    try:
        yield
    except TimeoutError:
        raise ProviderError("connection_failed") from None
    except ClientError as error:
        raise _unusable(error) from None


@asynccontextmanager
async def _locked(profile):
    """Stop the Client and hold its lock with the profile as it was read before."""
    config = profile.config
    deadline, asked = monotonic() + STOP_SECONDS, False
    try:
        while True:
            try:
                lock = _config.locked_config(profile.path)
                _, _, contents = lock.__enter__()
                break
            except EndpointInUse:
                if monotonic() >= deadline:
                    raise ChangeFailed("client_not_stopped") from None
                asked = True
                # Again each time: a Client that something started meanwhile has removed it.
                request_stop(config.socket_path)
            except ConfigError:
                raise ChangeFailed("profile_changed") from None
            await asyncio.sleep(_POLL)
    finally:
        if asked:
            with suppress(OSError):
                stop_request(config.socket_path).unlink()
    try:
        if contents != profile.contents:
            raise ChangeFailed("profile_changed")
        yield
    except ConfigError:
        # The profile could not be written. `resume` settles what is there.
        raise ChangeFailed("unavailable") from None
    finally:
        lock.__exit__(None, None, None)


async def _still_there(config) -> bool:
    """Whether the new connection leads to the proven Server and account."""
    expected = config.expected_server
    deadline = monotonic() + CHECK_SECONDS
    while True:
        with suppress(ClientError, TimeoutError):
            async with asyncio.timeout_at(
                asyncio.get_running_loop().time() + max(0.0, deadline - monotonic())
            ), _open(config, None) as request:
                if await server_identity(request) != expected.server_id:
                    return False
                try:
                    owner = await console_account_owner(request, config.account_token)
                except ClientError as error:
                    # The login ended since the ticket, which already named the account.
                    if error.code not in {"unauthorized", "session_expired", "session_revoked"}:
                        raise
                    return True
                return owner == expected.owner_id
        if monotonic() >= deadline:
            return False
        await asyncio.sleep(0.5)


def _require_parent(parent):
    if sys.platform != "win32" and os.getppid() != parent:
        # The desktop that asked has gone; its next start finds an unchanged profile.
        raise ProviderError("unavailable")


async def move(path, values, ssh_program) -> dict:
    parent = os.getppid()
    profile = _load(path)
    with _one_change(profile.config):
        profile = _load(path)
        config = profile.config
        if config.expected_server is not None and frozen_scope(config) is None:
            raise ProviderError("connection_edited")
        if _change(config) != "move":
            raise ProviderError("invalid_request")
        origin = _config.server_origin(values["url"])
        if not origin.startswith("https://"):
            raise ProviderError("invalid_configuration")
        ca_file = _file(values["ca_file"]) if values.get("ca_file") else None
        try:
            tls = ssl.create_default_context(cafile=ca_file)
        except (OSError, ValueError):
            raise ProviderError("invalid_configuration") from None
        target = replace(
            config, server_url=origin, server_socket=None, managed_ssh=None, tls=tls,
        )
        with _proving():
            async with asyncio.timeout(PROOF_SECONDS):
                await _probe(origin, ca_file)
                async with _open(target, None) as over_https:
                    server_id = await _identity(over_https)
                    ticket = await _ticket_from_source(config, ssh_program, server_id)
                    await _redeem(over_https, ticket)
        _require_parent(parent)
        async with _locked(profile):
            data = _config.changed_profile(
                profile.data, config, origin, ca_file, server_id, ticket["owner_id"],
            )
            changed = _config._parse(profile.path, data)
            _config._write_config(profile.path, data, previous=profile.contents)
            if not await _still_there(changed):
                _, written = _config._read(profile.path)
                _config._write_contents(profile.path, profile.contents, previous=written)
                raise ChangeFailed("migration_rolled_back")
            data = _confirm(profile.path)
        return _answer("changed", profile.path, data)


async def _ticket_from_source(config, ssh_program, server_id):
    try:
        async with _open(config, ssh_program) as request:
            if await _identity(request) != server_id:
                raise ProviderError("server_identity_mismatch")
            ticket = await _issue(request, config.account_token)
    except (TransportError, ClientError):
        raise ProviderError("source_unavailable") from None
    if ticket["server_id"] != server_id:
        raise ProviderError("server_identity_mismatch")
    return ticket


def _confirm(path) -> dict:
    data, written = _config._read(path)
    data = _config.confirmed_profile(data)
    _config._write_config(path, data, previous=written)
    return data


async def restore(path, ssh_program) -> dict:
    """Go back to the former connection."""
    parent = os.getppid()
    profile = _load(path)
    with _one_change(profile.config):
        profile = _load(path)
        config = profile.config
        former_config = config.previous
        if config.expected_server is None or former_config is None:
            raise ProviderError("invalid_request")
        if frozen_scope(config) is None:
            raise ProviderError("connection_edited")
        with _proving():
            async with asyncio.timeout(PROOF_SECONDS):
                async with _open(former_config, ssh_program) as former:
                    if await _identity(former) != config.expected_server.server_id:
                        raise ProviderError("server_identity_mismatch")
                    ticket = await _ticket_from_https(config)
                    if ticket is not None:
                        await _redeem(former, ticket)
                    elif former_config.managed_ssh is None:
                        raise ProviderError("proof_unavailable")
        _require_parent(parent)
        async with _locked(profile):
            data = _config.restored_profile(
                profile.path, profile.data, keep_token=ticket is not None,
            )
            _config._write_config(profile.path, data, previous=profile.contents)
        return _answer("changed", profile.path, data)


async def _ticket_from_https(config) -> dict | None:
    """A ticket of the expected Server, or None if HTTPS does not lead to it now."""
    expected = config.expected_server
    try:
        async with _open(config, None) as request:
            if await server_identity(request) != expected.server_id:
                return None
            ticket = await _issue(request, config.account_token)
    except ClientError:
        return None
    if ticket["server_id"] != expected.server_id:
        raise ProviderError("server_identity_mismatch")
    if ticket["owner_id"] != expected.owner_id:
        raise ProviderError("account_mismatch")
    return ticket


async def resume(path) -> dict:
    """Finish or undo a change whose helper gave no answer. The profile is final afterwards."""
    profile = _load(path)
    deadline = monotonic() + RESUME_WAIT_SECONDS
    while True:
        try:
            with _one_change(profile.config):
                return await _settle(_load(path))
        except ProviderError as error:
            if error.code != "change_in_progress" or monotonic() >= deadline:
                raise
        await asyncio.sleep(_POLL)


async def _settle(profile) -> dict:
    config = profile.config
    if (
        config.expected_server is None or config.expected_server.confirmed
        or frozen_scope(config) is None
    ):
        return _answer("unchanged", profile.path, profile.data)
    async with _locked(profile):
        if await _still_there(config):
            return _answer("changed", profile.path, _confirm(profile.path))
        data = _config.restored_profile(profile.path, profile.data)
        _config._write_config(profile.path, data, previous=profile.contents)
        return _answer("rolled_back", profile.path, data)
