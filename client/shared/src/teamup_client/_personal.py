"""The Client's side of a personal Server: its process, the local proof and the session.

``docs/modules/personal-server.md`` is the contract. Nothing here looks at an
address. A profile names a data directory, and only a listener in that
directory that proves the directory's key is ever used.
"""

import asyncio
import hmac
import json
import logging
import os
import re
import secrets
import socket
import sys
import time
from base64 import urlsafe_b64decode, urlsafe_b64encode
from contextlib import suppress
from hashlib import sha256
from pathlib import Path

import httpcore

from ._local import (
    LocalError,
    private_file,
    private_forward_socket,
    private_socket,
    same_user,
)
from ._protocol import decode_json, is_integer, is_secret
from .ipc import ClientError

REFUSED = "personal_server_refused"
UNAVAILABLE = "personal_server_unavailable"
STARTING = "personal_server_starting"  # For the Console only: nothing has failed yet.
UNPROVEN = "personal_server_unproven"
REPLACED = "personal_data_replaced"
# What the Server's own exit status says about its refusal.
_REFUSALS = {
    2: REFUSED,
    10: "personal_data_newer",
    11: "personal_data_damaged",
    12: "personal_data_foreign",
    13: "personal_data_not_private",
    14: "personal_data_no_space",
}
# The Client's exit status when its first start finds no personal Server to sign in to.
# client-console.md lists them, and startup.cjs reads them.
EXIT_STATUS = {
    code: status for status, code in enumerate((UNAVAILABLE, REFUSED, UNPROVEN, *list(_REFUSALS.values())[1:]), 84)
}
START_SECONDS = 20
_SAVED_SECONDS = 5  # The start of a Client that already has a session does not wait longer.
_STOP_SECONDS = 45  # Longer than a Server's own limits for its last requests and storage.
_PROOF_SECONDS = 10
_ANSWER_BYTES = 16 * 1024
_LONGEST_WAIT = 30
_STEADY_SECONDS = 5  # A Server that ends sooner after its proof counts as one that did not start.
_RENEW_SECONDS = 3600
_ORIGIN = "http://localhost"
_SERVER_LABEL = b"teamup-personal-server-v1"
_CLIENT_LABEL = b"teamup-personal-client-v1"
_ENCODED = re.compile(r"[A-Za-z0-9_-]{43}")
_LOGGER = logging.getLogger(__name__)


class PersonalServerError(Exception):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


def server_command():
    """The Server of the same installation as this Client, or None."""
    program = Path(sys.executable).with_name("teamup-server")
    return program if sys.platform != "win32" and os.access(program, os.X_OK) else None


def _encoded(value):
    return urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _proof(key, label, client_nonce, server_nonce):
    message = b"\0".join((label, client_nonce.encode(), server_nonce.encode()))
    return _encoded(hmac.new(key, message, sha256).digest())


class _CheckedNetwork(httpcore.AnyIOBackend):
    """Asks ``check`` about a new connection before a byte is written to it."""

    def __init__(self, check):
        self._check = check
        super().__init__()

    async def connect_unix_socket(self, *args, **options):
        stream = await super().connect_unix_socket(*args, **options)
        if not self._check(stream.get_extra_info("socket")):
            await stream.aclose()
            raise httpcore.ConnectError("The personal Server changed")
        return stream


class PersonalServer:
    """One personal Server as this Client may use it: only while it is the proven one.

    ``token`` is the profile's saved account token. ``adopt`` allows the Server
    to replace it, which only the start of a serving Client does. With
    ``open_session=False`` the Server proves itself and nothing else happens.
    """

    def __init__(self, directory, token, *, adopt=False, log=None, open_session=True):
        self._directory = Path(directory)
        self._socket = self._directory / "server.sock"
        self._log = log
        self._open_session = open_session
        self._token = token
        self._adopt = adopt
        self._expires_at = 0
        self._proven = None
        self._replaced = self._answered = False
        self._proof_lock = asyncio.Lock()
        self._settled = asyncio.Event()
        self._runner = None
        self.error = None

    # What the Client's requests ask -----------------------------------------

    @property
    def token(self):
        return self._token

    @property
    def problem(self):
        """Why the Console cannot show the Workspace now, or None."""
        return self.error or (None if self._answered else STARTING)

    def available(self):
        return self._proven is not None and self._identity() == self._proven

    def check_connection(self, peer):
        """Whether a new connection leads to the proven listener of this OS user."""
        return self.available() and same_user(peer)

    async def refresh(self, token):
        """Move the session's deadline before a request that carries its token.

        Wall-clock time decides: a monotonic clock stands still while the
        computer sleeps, and the session's deadline does not.
        """
        if token is None or token != self._token or not self._due() or not self.available():
            return
        try:
            await self.prove(only_due=True)
        except PersonalServerError:
            raise ClientError("unavailable", "TeamUp Server is unavailable") from None

    def _due(self):
        return self._expires_at - time.time() < _RENEW_SECONDS

    # The proof --------------------------------------------------------------

    def _identity(self):
        try:
            entry = private_socket(private_forward_socket(self._socket))
        except (OSError, LocalError, RuntimeError):
            return None
        return entry.st_dev, entry.st_ino, entry.st_ctime_ns

    def _key(self):
        try:
            with os.fdopen(private_file(self._directory / "owner.key"), "rb") as source:
                text = source.read(64).decode("ascii", "replace")
        except (OSError, LocalError):
            raise PersonalServerError(UNPROVEN) from None
        if _ENCODED.fullmatch(text):
            key = urlsafe_b64decode(text + "=")
            if _encoded(key) == text:
                return key
        raise PersonalServerError(UNPROVEN)

    async def prove(self, *, only_due=False):
        """Prove both sides to each other and open the owner's session."""
        async with self._proof_lock:
            if only_due and not self._due():
                return
            listener = self._identity()
            if listener is None:
                raise PersonalServerError(UNAVAILABLE)
            try:
                async with asyncio.timeout(_PROOF_SECONDS):
                    token, expires_at = await self._exchange(listener, self._key())
            except (httpcore.ConnectError, httpcore.ConnectTimeout, OSError):
                # OSError includes the time limit.
                self._proven = None
                raise PersonalServerError(UNAVAILABLE) from None
            except (httpcore.NetworkError, httpcore.ProtocolError, httpcore.TimeoutException):
                self._proven = None
                raise PersonalServerError(UNPROVEN) from None
            except PersonalServerError:
                self._proven = None
                raise
            if token != self._token and not self._adopt:
                # Another database: what this Client holds belongs to the earlier one.
                self._proven = None
                self._replaced = True
                raise PersonalServerError(REPLACED)
            self._token, self._expires_at, self._proven = token, expires_at, listener
            self.error, self._answered = None, True

    async def _exchange(self, listener, key):
        def check(peer):
            return self._identity() == listener and same_user(peer)

        async with httpcore.AsyncConnectionPool(
            uds=str(self._socket), network_backend=_CheckedNetwork(check),
            max_keepalive_connections=0,
        ) as pool:

            async def post(route, body):
                content = b""
                async with pool.stream(
                    "POST", f"{_ORIGIN}/v1/personal/{route}",
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    content=json.dumps(body).encode(),
                ) as response:
                    async for part in response.aiter_stream():
                        if len(content) + len(part) > _ANSWER_BYTES:
                            raise PersonalServerError(UNPROVEN)
                        content += part
                try:
                    answer = decode_json(content)
                except (ValueError, RecursionError):
                    answer = None
                if response.status != 200 or not isinstance(answer, dict):
                    raise PersonalServerError(UNPROVEN)
                return answer

            client_nonce = _encoded(secrets.token_bytes(32))
            answer = await post("challenge", {"client_nonce": client_nonce})
            server_nonce, server_proof = answer.get("server_nonce"), answer.get("server_proof")
            if not (
                set(answer) == {"server_nonce", "server_proof"}
                and isinstance(server_nonce, str) and _ENCODED.fullmatch(server_nonce)
                and isinstance(server_proof, str) and _ENCODED.fullmatch(server_proof)
                and hmac.compare_digest(
                    server_proof, _proof(key, _SERVER_LABEL, client_nonce, server_nonce)
                )
            ):
                raise PersonalServerError(UNPROVEN)
            if not self._open_session:
                return self._token, self._expires_at
            session = await post("session", {
                "client_nonce": client_nonce, "server_nonce": server_nonce,
                "client_proof": _proof(key, _CLIENT_LABEL, client_nonce, server_nonce),
                **({"access_token": self._token} if self._token is not None else {}),
            })
            if (
                set(session) != {"access_token", "expires_at"}
                or not is_secret(session["access_token"])
                or not is_integer(session["expires_at"], 1)
            ):
                raise PersonalServerError(UNPROVEN)
            return session["access_token"], session["expires_at"]

    # The lease --------------------------------------------------------------

    async def __aenter__(self):
        self._runner = asyncio.create_task(self._supervise())
        return self

    async def __aexit__(self, *_error):
        self._runner.cancel()
        with suppress(asyncio.CancelledError):
            await self._runner

    async def _first_result(self, seconds, stop=None):
        events = [asyncio.create_task(event.wait()) for event in (self._settled, stop) if event is not None]
        try:
            await asyncio.wait(events, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for event in events:
                event.cancel()

    async def signed_in(self, seconds=None, *, stop=None):
        """The session token after the first proof, else the saved one.

        From here on the Client holds this token, so the Server may not change it.
        ``stop`` is an event that ends the wait early.
        """
        if seconds is None:
            seconds = START_SECONDS if self._token is None else _SAVED_SECONDS
        await self._first_result(seconds, stop)
        self._adopt = False
        return self._token

    @classmethod
    async def check(cls, directory):
        """Start the Server, let it prove itself, and stop it again. Opens no session."""
        async with cls(directory, None, open_session=False) as personal:
            await personal._first_result(START_SECONDS)
            if not personal.available():
                raise PersonalServerError(personal.error or UNAVAILABLE)

    async def _supervise(self):
        delay = 0.5
        while True:
            process = proven_at = None
            try:
                process = await self._start()
                await self._reach(process)
                proven_at = time.monotonic()
                self._settled.set()
                await self._watch(process)
            except PersonalServerError as error:
                if error.code != self.error:
                    _LOGGER.warning("The personal Server cannot be used: %s", error.code)
                self.error = error.code
            finally:
                self._proven = None
                if process is not None:
                    await self._stop(process)
            if process is not None and process.returncode in _REFUSALS:
                # Also when another listener failed the proof first.
                self.error = _REFUSALS[process.returncode]
            if self._replaced:
                self.error = REPLACED
                self._settled.set()
                return
            if self.error in _REFUSALS.values():
                self._settled.set()
                delay = _LONGEST_WAIT  # A full disk or the folder's mode can be repaired meanwhile.
            if proven_at is not None and time.monotonic() - proven_at >= _STEADY_SECONDS:
                delay = 0.5
            await asyncio.sleep(delay)
            delay = min(_LONGEST_WAIT, delay * 2)

    async def _start(self):
        program = server_command()
        if program is None:
            return None
        environment = {
            name: value for name, value in os.environ.items()
            if name not in ("TEAMUP_ENROLLMENT_KEYS", "TEAMUP_SERVER_UPDATE_SOCKET")
        }
        output = asyncio.subprocess.DEVNULL
        try:
            if self._log is not None:
                output = private_file(self._log, create=True)
                os.ftruncate(output, 0)
            return await asyncio.create_subprocess_exec(
                str(program), "personal", "--data-dir", str(self._directory), "--stop-with-stdin",
                stdin=asyncio.subprocess.PIPE, stdout=output, stderr=output,
                env=environment, start_new_session=True,
            )
        except (OSError, LocalError):
            raise PersonalServerError(UNAVAILABLE) from None
        finally:
            if output != asyncio.subprocess.DEVNULL:
                os.close(output)

    @staticmethod
    def _require_running(process):
        """Whether this Client's own Server runs. Status 3 means that another one does."""
        if process is None or process.returncode == 3:
            return False
        if process.returncode is not None:
            raise PersonalServerError(_REFUSALS.get(process.returncode, UNAVAILABLE))
        return True

    async def _reach(self, process):
        deadline = asyncio.get_running_loop().time() + START_SECONDS
        while True:
            self._require_running(process)
            try:
                await self.prove()
                return
            except PersonalServerError as error:
                # A Server that is still starting has no socket, or does not accept yet.
                if error.code != UNAVAILABLE or asyncio.get_running_loop().time() >= deadline:
                    raise
            await asyncio.sleep(0.05)

    async def _watch(self, process):
        checked = 0.0
        while self.available():
            if not self._require_running(process) and time.monotonic() - checked >= 2:
                checked = time.monotonic()
                # A killed Server leaves its socket file, but nobody accepts there.
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
                    probe.setblocking(False)  # The event loop serves the agents meanwhile.
                    try:
                        probe.connect(str(self._socket))
                    except BlockingIOError:
                        pass  # Busy, but there.
                    except OSError:
                        break
            await asyncio.sleep(0.25)
        raise PersonalServerError(UNAVAILABLE)

    @classmethod
    async def _stop(cls, process):
        """End the Server, also when this Client stops meanwhile: nobody else would."""
        ending, cancelled = asyncio.create_task(cls._end(process)), None
        while not ending.done():
            try:
                await asyncio.shield(ending)
            except asyncio.CancelledError as error:
                cancelled = error
        if cancelled is not None:
            raise cancelled
        ending.result()

    @staticmethod
    async def _end(process):
        assert process.stdin is not None
        process.stdin.close()
        try:
            async with asyncio.timeout(_STOP_SECONDS):
                await process.wait()
        except TimeoutError:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
