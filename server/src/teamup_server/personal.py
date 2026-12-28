"""The personal Server's data directory, key, listener and local proof (#574).

``docs/modules/personal-server.md`` is the contract. The composition root wires
these parts to the ordinary Gateway and Collaboration.
"""

import argparse
import errno
import hmac
import os
import re
import secrets
import shlex
import socket
import stat
import struct
import sys
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from threading import Lock, Thread
from time import monotonic
from typing import Annotated, Any, NoReturn

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, StringConstraints
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .collaboration import CollaborationError

if sys.platform != "win32":
    import fcntl

SHARED_REFUSAL = (
    "This is the database of a personal Server. Only 'teamup-server personal' serves it. "
    "To work with other people, start a shared Server with a database of its own"
)
_ALREADY_RUNNING = 3
_ROUTES = "/v1/personal/"
_SERVER_LABEL = b"teamup-personal-server-v1"
_CLIENT_LABEL = b"teamup-personal-client-v1"
_NONCE_SECONDS = 30.0
_LEAST_SPACE = 1024 * 1024  # SQLite needs less than this to open a database.
_NONCE_LIMIT = 64
_SECRET = re.compile(r"[A-Za-z0-9_-]{43}")


# Refusals about which a person must do something of their own (personal-server.md).
OTHER, NEWER, UNREADABLE, FOREIGN, NOT_PRIVATE, NO_SPACE = 2, 10, 11, 12, 13, 14


def refuse(message: str, status: int = OTHER) -> NoReturn:
    print(f"teamup-server personal: {message}", file=sys.stderr, flush=True)
    raise SystemExit(status)


def arguments(argv: list[str]) -> argparse.Namespace:
    needs = "A personal Server needs macOS, Linux or WSL."
    if sys.platform == "win32":
        refuse(
            f"{needs} Native Windows is not supported yet, "
            "because its rules for private Server storage are still open."
        )
    if sys.platform not in ("darwin", "linux"):
        refuse(f"{needs} On this system it cannot tell which user opens a connection.")
    parser = argparse.ArgumentParser(
        prog="teamup-server personal", allow_abbrev=False,
        description="Run a Server for this user on this computer, on a private Unix socket only",
    )
    parser.add_argument(
        "--data-dir", required=True, type=Path,
        help="Absolute path of the private directory with this Server's data",
    )
    parser.add_argument(
        "--stop-with-stdin", action="store_true",
        help="Stop when standard input ends, which happens when the starting process goes away",
    )
    options = parser.parse_args(argv)
    if not options.data_dir.is_absolute():
        parser.error("--data-dir must be an absolute path")
    return options


def _full(directory: Path) -> bool:
    """Whether the disk is full. SQLite then reports a database that it cannot read."""
    try:
        disk = os.statvfs(directory)
    except OSError:
        return False
    return disk.f_bavail * disk.f_frsize < _LEAST_SPACE


def _os_status(error: BaseException) -> int:
    number = getattr(error, "errno", None)
    if number in (errno.ENOSPC, errno.EDQUOT):
        return NO_SPACE
    return NOT_PRIVATE if number in (errno.EACCES, errno.EPERM) else OTHER


def database_refusal(error: Exception, directory: Path) -> tuple[str, int]:
    """What standard error says about ``teamup.db``, and the exit status."""
    code = error.code if isinstance(error, CollaborationError) else ""
    if code == "personal_database_required":
        message = (
            "teamup.db is not the database of a personal Server. It may hold the data of a "
            "shared Server or of another program, so it was left unchanged."
        )
        return message, FOREIGN
    if code == "database_newer":
        return "teamup.db was updated by a newer version of TeamUp. This version cannot open it.", NEWER
    if code == "database_full" or code == "database_unreadable" and _full(directory):
        return "teamup.db cannot be opened, because the disk is full.", NO_SPACE
    if code:
        # A busy database is neither damaged nor changed.
        return f"teamup.db cannot be opened ({code}).", OTHER if code == "database_busy" else UNREADABLE
    if isinstance(error, OSError):
        return f"teamup.db cannot be opened ({error.strerror}).", _os_status(error)
    return str(error), OTHER


def socket_refusal(error: OSError) -> tuple[str, int]:
    return f"server.sock cannot be created ({error.strerror}).", _os_status(error)


class _Refused(Exception):
    def __init__(self, message: str, status: int = OTHER) -> None:
        super().__init__(message)
        self.status = status


@dataclass
class DataDirectory:
    """A checked directory while this process holds its lock."""

    path: Path
    key: bytes
    bound: tuple[int, int] | None = None

    @property
    def database(self) -> Path:
        return self.path / "teamup.db"

    @property
    def socket_path(self) -> Path:
        return self.path / "server.sock"

    def listen(self) -> socket.socket:
        """Bind the only listener. The lock proves that an older socket has no Server."""
        path = self.socket_path
        try:
            if stat.S_ISSOCK(path.lstat().st_mode):
                path.unlink()
            else:
                refuse("server.sock in the data directory is not a socket.", FOREIGN)
        except FileNotFoundError:
            pass
        listener = _OwnerListener(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(str(path))
            path.chmod(0o600)  # Before anyone can connect.
            entry = path.lstat()
            self.bound = entry.st_dev, entry.st_ino
        except BaseException:
            listener.close()
            raise
        return listener

    def remove_socket(self) -> None:
        with suppress(OSError):
            entry = self.socket_path.lstat()
            if (entry.st_dev, entry.st_ino) == self.bound:
                self.socket_path.unlink()


@contextmanager
def data_directory(
    options: argparse.Namespace, enrollment_keys: Callable[[], Mapping[str, str]],
    require_personal: Callable[[Path], None],
) -> Iterator[DataDirectory]:
    """Prepare and lock the directory, or end the process with the documented status."""
    try:
        if enrollment_keys():
            raise _Refused("TEAMUP_ENROLLMENT_KEYS must be empty: a personal Server has one owner.")
    except ValueError as error:
        refuse(str(error))
    except _Refused as error:
        refuse(str(error))
    # The database, its sidecars and everything else here are for this user only.
    os.umask(0o077)
    lock = -1
    try:
        try:
            path = _private_directory(options.data_dir)
            _check_access(path / "teamup.db")
            _leave_shared_database(path / "teamup.db", require_personal)
            lock = _take_lock(path / "server.lock")
            data = DataDirectory(path, _owner_key(path))
        except _Refused as error:
            refuse(str(error), error.status)
        except (OSError, RuntimeError) as error:
            refuse(
                f"The data directory cannot be used ({getattr(error, 'strerror', None) or 'invalid path'}).",
                _os_status(error),
            )
        yield data
    finally:
        if lock >= 0:
            os.close(lock)


def _leave_shared_database(database: Path, require_personal: Callable[[Path], None]) -> None:
    """Refuse before this start creates a file. Anything else is reported under the lock."""
    try:
        require_personal(database)
    except CollaborationError as error:
        if error.code == "personal_database_required":
            raise _Refused(*database_refusal(error, database.parent)) from None
    except OSError:
        pass


def _check_access(database: Path) -> None:
    """A file that this user cannot open would otherwise look damaged."""
    if database.is_file() and not os.access(database, os.R_OK | os.W_OK):
        raise _Refused("teamup.db cannot be opened (Permission denied).", NOT_PRIVATE)


def _private_directory(path: Path) -> Path:
    path = path.resolve()
    # sockaddr_un.sun_path holds the encoded path and a final NUL.
    limit = (108 if sys.platform.startswith("linux") else 104) - 1
    size = len(os.fsencode(path / "server.sock"))
    if size > limit:
        raise _Refused(
            f"Use a shorter --data-dir: its socket path takes {size} bytes and this system "
            f"allows at most {limit}."
        )
    # What exists is checked before anything is created below it.
    _check_ancestors([parent for parent in path.parents if parent.exists()])
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.resolve(strict=True) != path:
        raise _Refused("The data directory changed while it was checked.")
    _check_ancestors(path.parents)
    entry = path.lstat()
    if not stat.S_ISDIR(entry.st_mode) or entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
        raise _Refused("The data directory must belong to this user, with no access for anyone else.", NOT_PRIVATE)
    return path


def _check_ancestors(parents) -> None:
    for parent in parents:
        entry = parent.lstat()
        if not stat.S_ISDIR(entry.st_mode) or entry.st_uid not in (0, os.geteuid()):
            raise _Refused(f"{parent}, which is above the data directory, must belong to this user or root.", NOT_PRIVATE)
        if entry.st_mode & 0o022 and not entry.st_mode & stat.S_ISVTX:
            raise _Refused(
                f"Other users can change {parent}, which is above the data directory. "
                f"To close it, run: chmod go-w {shlex.quote(str(parent))}", NOT_PRIVATE
            )


def _private_file(path: Path, flags: int) -> int:
    try:
        fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _Refused(f"{path.name} in the data directory must not be a link.") from None
        raise
    entry = os.fstat(fd)
    if not stat.S_ISREG(entry.st_mode) or entry.st_uid != os.geteuid() or entry.st_mode & 0o077:
        os.close(fd)
        raise _Refused(f"{path.name} must be a file of this user, with no access for anyone else.", NOT_PRIVATE)
    return fd


def _take_lock(path: Path) -> int:
    fd = _private_file(path, os.O_RDWR | os.O_CREAT)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        print(
            "teamup-server personal: another personal Server uses this data directory.",
            file=sys.stderr, flush=True,
        )
        raise SystemExit(_ALREADY_RUNNING) from None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _owner_key(directory: Path) -> bytes:
    """Read the key, or create it. The caller holds the lock."""
    path, unpublished = directory / "owner.key", directory / "owner.key.new"
    unpublished.unlink(missing_ok=True)  # From a start that was killed.
    try:
        fd = _private_file(path, os.O_RDONLY)
    except FileNotFoundError:
        fd = os.open(unpublished, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            with os.fdopen(fd, "wb") as target:
                target.write(_encoded(secrets.token_bytes(32)).encode())
                target.flush()
                os.fsync(target.fileno())
            os.link(unpublished, path)  # Never replaces a file.
        finally:
            unpublished.unlink(missing_ok=True)
        fd = _private_file(path, os.O_RDONLY)
    with os.fdopen(fd, "rb") as source:
        text = source.read(64).decode("ascii", "replace")
    key = urlsafe_b64decode(text + "=") if _SECRET.fullmatch(text) else b""
    if len(key) != 32 or _encoded(key) != text:
        raise _Refused(
            "owner.key has another form than expected. To get a new key, delete the file and start again."
        )
    return key


def _peer_uid(peer: socket.socket) -> int | None:
    """The kernel's answer to who opened the connection."""
    try:
        if sys.platform.startswith("linux"):
            return struct.unpack("=iII", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]
        if sys.platform == "darwin":
            return struct.unpack_from("=II", peer.getsockopt(0, socket.LOCAL_PEERCRED, 256))[1]
    except (OSError, struct.error):
        pass
    return None


class _OwnerListener(socket.socket):
    """Closes a connection of another OS user before a byte of it is read."""

    def accept(self):
        peer, address = super().accept()
        if _peer_uid(peer) != os.geteuid():
            peer.close()
            # The event loop takes this as a connection that ended early, and goes on.
            raise ConnectionAbortedError
        return peer, address


def stop_with_stdin(server: Any) -> None:
    def watch() -> None:
        with suppress(OSError):
            while os.read(0, 4096):
                pass
        server.should_exit = True

    Thread(target=watch, name="teamup-stop-with-stdin", daemon=True).start()


class LocalRequests:
    """Refuses what only a browser or a relay sends, before routing and credentials."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._app(scope, receive, send)
            return
        headers = scope["headers"]
        hosts = [value for name, value in headers if name.lower() == b"host"]
        if scope["type"] != "http" or hosts != [b"localhost"] or any(
            name.lower() == b"origin" for name, _ in headers
        ):
            await JSONResponse(
                {"error": {"code": "forbidden", "message": "A personal Server accepts local TeamUp Clients only."}},
                403, {"Cache-Control": "no-store"},
            )(scope, receive, send)
            return

        async def private(message: Message) -> None:
            if message["type"] == "http.response.start" and scope["path"].startswith(_ROUTES):
                others = [item for item in message["headers"] if item[0].lower() != b"cache-control"]
                message = {**message, "headers": [*others, (b"cache-control", b"no-store")]}
            await send(message)

        await self._app(scope, receive, private)


_Encoded = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{43}$", max_length=43)]


class _Challenge(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_nonce: _Encoded


class _Proof(BaseModel):
    model_config = ConfigDict(extra="forbid")

    client_nonce: _Encoded
    server_nonce: _Encoded
    client_proof: _Encoded
    access_token: _Encoded | None = None


def _encoded(value: bytes) -> str:
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _proof(key: bytes, label: bytes, client_nonce: str, server_nonce: str) -> str:
    message = b"\0".join((label, client_nonce.encode(), server_nonce.encode()))
    return _encoded(hmac.new(key, message, sha256).digest())


class _LocalProof:
    """The Server's side of the proof. Each nonce serves one attempt of one Client."""

    def __init__(self, key: bytes) -> None:
        self._key = key
        self._lock = Lock()
        self._nonces: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def challenge(self, client_nonce: str) -> dict:
        server_nonce = _encoded(secrets.token_bytes(32))
        with self._lock:
            while len(self._nonces) >= _NONCE_LIMIT:
                self._nonces.popitem(last=False)
            self._nonces[server_nonce] = client_nonce, monotonic() + _NONCE_SECONDS
        return {
            "server_nonce": server_nonce,
            "server_proof": _proof(self._key, _SERVER_LABEL, client_nonce, server_nonce),
        }

    def verify(self, client_nonce: str, server_nonce: str, client_proof: str) -> None:
        with self._lock:
            issued = self._nonces.pop(server_nonce, None)
        expected = _proof(self._key, _CLIENT_LABEL, client_nonce, server_nonce)
        if (
            not hmac.compare_digest(expected, client_proof)
            or issued is None
            or issued[0] != client_nonce
            or monotonic() >= issued[1]
        ):
            raise CollaborationError("unauthorized")


def add_local_proof(app: FastAPI, key: bytes, open_session: Callable[[str | None], dict]) -> None:
    proof = _LocalProof(key)

    @app.post(_ROUTES + "challenge")
    def challenge(body: _Challenge) -> dict:
        return proof.challenge(body.client_nonce)

    @app.post(_ROUTES + "session")
    def session(body: _Proof) -> dict:
        proof.verify(body.client_nonce, body.server_nonce, body.client_proof)
        return open_session(body.access_token)
