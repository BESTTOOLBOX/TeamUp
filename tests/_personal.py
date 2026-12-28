"""A real personal Server for tests, and its local proof written from the contract.

``docs/modules/personal-server.md`` is the source. The proof is computed here on
its own, so that a mistake shared by the Server and the Client cannot pass.
"""

import base64
import hashlib
import hmac
import json
import secrets
import socket
import subprocess
import sys
from contextlib import contextmanager
from time import monotonic, sleep

import httpx

from tests._env import PROCESS_START_TIMEOUT, minimal_env

SERVER_LABEL = b"teamup-personal-server-v1"
CLIENT_LABEL = b"teamup-personal-client-v1"


def encoded(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def nonce():
    return encoded(secrets.token_bytes(32))


def proof(key, label, client_nonce, server_nonce):
    message = b"\0".join((label, client_nonce.encode(), server_nonce.encode()))
    raw = base64.urlsafe_b64decode(key + "=")
    return encoded(hmac.new(raw, message, hashlib.sha256).digest())


def command(data_dir, *extra, program=None):
    start = ["-m", "teamup_server.main"] if program is None else ["-c", program]
    return [sys.executable, *start, "personal", "--data-dir", str(data_dir), *extra]


def client(data_dir, **options):
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=str(data_dir / "server.sock")),
        base_url="http://localhost", trust_env=False, timeout=10, **options,
    )


def start(data_dir, *extra, program=None, env=None, **options):
    return subprocess.Popen(
        command(data_dir, *extra, program=program), env=env or minimal_env(),
        stdin=options.pop("stdin", subprocess.DEVNULL),
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, **options,
    )


def answers(data_dir):
    try:
        with client(data_dir) as http:
            return http.get("/v1/version").status_code == 200
    except httpx.TransportError:
        return False


def wait_ready(data_dir, process, timeout=PROCESS_START_TIMEOUT):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError(f"exited {process.returncode}: {process.stderr.read()}")
        if answers(data_dir):
            return
        sleep(0.02)
    raise AssertionError("the personal Server did not start in time")


def end(process, timeout=PROCESS_START_TIMEOUT):
    if process.poll() is None:
        process.terminate()
    try:
        return process.wait(timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise
    finally:
        for stream in (process.stdin, process.stderr):
            if stream is not None:
                stream.close()


@contextmanager
def personal_server(data_dir, *extra, **options):
    process = start(data_dir, *extra, **options)
    try:
        wait_ready(data_dir, process)
        yield process
    finally:
        end(process)


def refused(data_dir, *extra, **options):
    """The exit status and standard error of a start that must not succeed."""
    done = subprocess.run(
        command(data_dir, *extra), check=False, env=options.pop("env", None) or minimal_env(),
        stdin=subprocess.DEVNULL, capture_output=True, text=True,
        timeout=PROCESS_START_TIMEOUT, **options,
    )
    return done.returncode, done.stderr


_REFUSALS = """
import json, os, signal, sys
from teamup_server import main
cases, seconds = json.loads(sys.argv[1]), int(sys.argv[2])
started = []
for output, directory, options, variables in cases:
    pid = os.fork()
    if pid == 0:
        signal.alarm(seconds)  # Ends a case that is served instead of refused.
        os.dup2(os.open(output, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600), 2)
        os.environ.update(variables)
        sys.argv = ["teamup-server", "personal", "--data-dir", directory, *options]
        main.main()
        sys.exit(0)
    started.append(pid)
print(json.dumps([os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) for pid in started]))
"""


def refusals(folder, cases):
    """``refused`` for several starts, each in its own process. Python is loaded only once.

    A case is a directory, or a directory with its options and environment variables.
    """
    outputs = [folder / f"refusal-{number}" for number in range(len(cases))]
    cases = [case if isinstance(case, tuple) else (case, [], {}) for case in cases]
    done = subprocess.run(
        [sys.executable, "-c", _REFUSALS, json.dumps([
            (str(output), str(directory), options, variables)
            for output, (directory, options, variables) in zip(outputs, cases, strict=True)
        ]), str(int(PROCESS_START_TIMEOUT))],
        check=True, env=minimal_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
        cwd=folder, timeout=2 * PROCESS_START_TIMEOUT,
    )
    return [
        (status, output.read_text())
        for status, output in zip(json.loads(done.stdout), outputs, strict=True)
    ]


def challenge(http, client_nonce=None):
    client_nonce = client_nonce or nonce()
    response = http.post("/v1/personal/challenge", json={"client_nonce": client_nonce})
    assert response.status_code == 200, response.text
    return client_nonce, response.json()


def session(http, key, token=None):
    return session_with(http, key, token=token)


def session_with(http, key, *, token=None, wrong_key=None):
    """Open a session. With ``wrong_key`` the Client's half of the proof uses that key."""
    client_nonce, answer = challenge(http)
    assert answer["server_proof"] == proof(key, SERVER_LABEL, client_nonce, answer["server_nonce"])
    body = {
        "client_nonce": client_nonce, "server_nonce": answer["server_nonce"],
        "client_proof": proof(wrong_key or key, CLIENT_LABEL, client_nonce, answer["server_nonce"]),
    }
    if token is not None:
        body["access_token"] = token
    return http.post("/v1/personal/session", json=body)


def key(data_dir):
    return (data_dir / "owner.key").read_text()


@contextmanager
def recording_listener(path, answer=None):
    """A foreign listener at ``path``. It yields every byte that it received.

    ``answer`` turns the JSON body of a request into the JSON of a 200 answer.
    """
    from threading import Thread

    received = []
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    path.chmod(0o600)
    listener.listen(8)

    def serve():
        while True:
            try:
                peer, _ = listener.accept()
            except OSError:
                return
            with peer:
                peer.settimeout(5)
                data = b""
                try:
                    try:
                        while b"\r\n\r\n" not in data:
                            part = peer.recv(65536)
                            if not part:
                                raise OSError("closed before a whole request")
                            data += part
                        head, _, body = data.partition(b"\r\n\r\n")
                        size = next((int(line.split(b":")[1]) for line in head.lower().split(b"\r\n")
                                     if line.startswith(b"content-length:")), 0)
                        while len(body) < size:
                            part = peer.recv(65536)
                            if not part:
                                break
                            body += part
                            data += part
                    finally:
                        received.append(data)  # Once, and before the answer.
                    reply = json.dumps(answer(json.loads(body)) if answer and body else {}).encode()
                    peer.sendall(
                        b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\nconnection: close\r\n"
                        b"content-length: " + str(len(reply)).encode() + b"\r\n\r\n" + reply
                    )
                except (OSError, ValueError):
                    pass

    thread = Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield received
    finally:
        listener.close()
        path.unlink(missing_ok=True)
