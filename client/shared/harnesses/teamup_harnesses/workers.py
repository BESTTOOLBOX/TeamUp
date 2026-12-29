"""One native turn in a new or explicitly identified local worker conversation."""

import asyncio
import json
import os
import re
import shutil
import signal
from contextlib import suppress
from pathlib import Path

_OUTPUT_LIMIT = 8 * 1024 * 1024
_SETTINGS = {
    "codex": ("CODEX_HOME", ".codex", "CODEX_API_KEY", "OPENAI_BASE_URL"),
    "claude-code": ("CLAUDE_CONFIG_DIR", ".claude", "ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL"),
    "dsh": ("DSH_HOME", ".dsh", "DEEPSEEK_API_KEY", "DEEPSEEK_BASE_URL"),
}


def discover():
    """Report local executables without running them or reading account state."""
    return {kind: shutil.which("claude" if kind == "claude-code" else kind) for kind in _SETTINGS}


def _command(kind, executable, session):
    if session is not None and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", session):
        raise ValueError("Invalid worker session")
    if kind == "codex":
        return [executable, "exec", *(["resume"] if session else []), "--json",
                *([session] if session else []), "-"]
    if kind == "claude-code":
        return [executable, "-p", "--output-format", "json", "--strict-mcp-config",
                "--disable-slash-commands", "--setting-sources", "user",
                *(["--resume", session] if session else [])]
    if kind == "dsh":
        return [executable, "--profile", "headless", "--json",
                *(["--session-id", session] if session else []), "-"]
    raise ValueError("Unsupported worker harness")


def _environment(kind, executable, home):
    directory, subdir, *keys = _SETTINGS[kind]
    env = {
        "HOME": str(home),
        directory: str(home / subdir),
        "PATH": os.pathsep.join((str(executable.parent), os.defpath, "/usr/local/bin", "/opt/homebrew/bin")),
        "LANG": "en_US.UTF-8",
        "NO_PROXY": "127.0.0.1,localhost,::1",
        "no_proxy": "127.0.0.1,localhost,::1",
        **{key: os.environ[key] for key in keys if key in os.environ},
    }
    if kind == "claude-code":
        env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    return env


def _decode(kind, output, session):
    identity = answer = None
    complete = False
    for line in output.splitlines():
        if not line.strip():
            continue
        event = json.loads(line)
        tag = event["type"]
        if tag in ("error", "turn.failed") or event.get("is_error"):
            raise ValueError("Worker turn failed")
        if identity is not None and tag in {"session", "thread.started", "result"}:
            raise ValueError("Ambiguous worker identity")
        if kind == "claude-code" and tag == "result" and event["subtype"] == "success":
            identity, answer, complete = event["session_id"], event["result"], True
        elif kind == "dsh":
            if tag == "session":
                identity = event["sessionId"]
            elif tag == "final":
                answer, complete = event["text"], True
        elif kind == "codex":
            if tag == "thread.started":
                identity = event["thread_id"]
            elif tag == "item.completed" and event["item"]["type"] == "agent_message":
                answer = event["item"]["text"]
            elif tag == "turn.completed":
                complete = True
        if identity is not None and session and identity != session:
            raise ValueError("Worker session changed")
    if not (
        complete and isinstance(identity, str)
        and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", identity)
        and isinstance(answer, str) and answer.strip()
    ):
        raise ValueError("Missing worker identity or answer")
    return identity, answer.strip()


async def _exchange(process, prompt):
    process.stdin.write(prompt.encode())
    await process.stdin.drain()
    process.stdin.close()
    output = bytearray()
    while chunk := await process.stdout.read(65536):
        output.extend(chunk)
        if len(output) > _OUTPUT_LIMIT:
            raise ValueError("Worker output too large")
    if await process.wait():
        raise ValueError("Worker command failed")
    return output


async def run_turn(kind: str, executable: Path, home: Path, workspace: Path,
                   prompt: str, session: str | None = None) -> tuple[str, str]:
    """Never interpolate a room value into a shell, environment or command switch."""
    process = await asyncio.create_subprocess_exec(
        *_command(kind, executable, session),
        cwd=workspace, env=_environment(kind, executable, home), start_new_session=True,
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    exchange = asyncio.create_task(_exchange(process, prompt))
    try:
        async with asyncio.timeout(900):
            try:
                # wait() can depend on pipe EOF even after the CLI has exited.
                # Observe returncode independently while draining bounded output.
                while process.returncode is None and not exchange.done():
                    await asyncio.wait({exchange}, timeout=0.05)
            finally:
                # The new session's group may outlive its leader. Closing the
                # remaining writers lets the exchange drain the CLI's last bytes.
                with suppress(ProcessLookupError):
                    if os.name == "posix":
                        os.killpg(process.pid, signal.SIGKILL)
                    elif process.returncode is None:
                        process.kill()
            output = await exchange
    except BaseException:
        exchange.cancel()
        await asyncio.gather(exchange, return_exceptions=True)
        # Drain any paused pipe before waiting for the direct child.
        await process.communicate()
        raise
    return _decode(kind, output, session)
