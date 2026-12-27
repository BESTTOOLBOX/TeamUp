"""One-shot ``teamup-server`` commands, run by the real entry point in the test process.

A new process for every command mostly imports the Server again. Use these where a command
only prepares or checks something. The commands themselves are also tested as processes, in
``test_server_accounts``, ``test_ledger_repair`` and ``test_console_server``.
"""

import io
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from teamup_server import account_cli, main
from test_contract import server_env


class _Terminal(io.StringIO):
    def isatty(self):
        return True


def run_command(*args, env=None, answers=None):
    """What ``subprocess.run`` returns for the command; ``answers`` are typed at its prompts."""
    argv = ["teamup-server", *map(str, args)]
    stdout, stderr, prompts, typed = io.StringIO(), io.StringIO(), [], list(answers or ())

    def getpass(prompt):
        prompts.append(prompt)
        return typed.pop(0)

    with (
        patch.object(sys, "argv", argv),
        patch.object(sys, "stdin", io.StringIO() if answers is None else _Terminal()),
        patch.object(account_cli, "getpass", getpass),
        patch.object(main, "_run", side_effect=AssertionError("the command started a Server")),
        patch.dict("os.environ", server_env() if env is None else env, clear=True),
        redirect_stdout(stdout), redirect_stderr(stderr),
    ):
        try:
            main.main()
            status = 0
        except SystemExit as stop:
            status = stop.code or 0
    assert not typed, f"not asked for: {len(typed)} answers"
    done = subprocess.CompletedProcess(argv, status, stdout.getvalue(), stderr.getvalue())
    done.prompts = prompts
    return done


def admin(db_path, *args):
    done = run_command("accounts", "--db", db_path, *args)
    assert done.returncode == 0, done.stderr
    return done.stdout


def enter_password(db_path, action, username, password):
    done = run_command("accounts", "--db", db_path, action, username, answers=[password, password])
    assert done.returncode == 0, done.stderr
    assert done.prompts == [
        f"New TeamUp password for {username} (12-128 characters): ",
        f"Confirm the new password for {username}: ",
    ]
    assert password not in done.stdout + done.stderr
