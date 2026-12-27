"""Local account administration through the public Collaboration operations."""

import argparse
import sys
from getpass import GetPassWarning, getpass
from pathlib import Path
from warnings import catch_warnings, simplefilter

from .collaboration import Collaboration, CollaborationError

_ACCOUNT_ADMIN_GRANTS = {"grant-account-admin": True, "revoke-account-admin": False}
_SERVER_DEPLOY_GRANTS = {"grant-server-deploy": True, "revoke-server-deploy": False}

_MAINTENANCE_GRANTS = {
    "grant-maintenance": ("maintenance_read", True),
    "revoke-maintenance": ("maintenance_read", False),
    "grant-logs": ("logs_read", True),
    "revoke-logs": ("logs_read", False),
}


def parser() -> argparse.ArgumentParser:
    accounts = argparse.ArgumentParser(
        prog="teamup-server accounts", description="Administer TeamUp accounts"
    )
    accounts.add_argument("--db", required=True, type=Path)
    accounts.add_argument(
        "--ledger", type=Path,
        help="The file the Server runs with as --reconciliation-ledger, so that a restore from an "
        "older backup keeps the decision. For 'disable', and for 'reset-password' and the 'revoke-' "
        "commands together with --record-access-decisions",
    )
    accounts.add_argument(
        "--record-access-decisions", action="store_true",
        help="With 'reset-password' and the 'revoke-' commands: record the decision in the ledger. "
        "Use it if the Server runs with this option, or if the command asks for it",
    )
    commands = accounts.add_subparsers(dest="command", required=True)
    for name in (
        "create",
        "reset-password",
        "disable",
        "grant-console",
        "revoke-console",
        *_MAINTENANCE_GRANTS,
        *_ACCOUNT_ADMIN_GRANTS,
        *_SERVER_DEPLOY_GRANTS,
    ):
        commands.add_parser(name).add_argument("username")
    for name in ("grant-transcript", "revoke-transcript"):
        room_command = commands.add_parser(name)
        room_command.add_argument("username")
        room_command.add_argument("room_id")
    commands.add_parser("list")
    return accounts


def _ends_access(command: str) -> bool:
    """Whether the Server records this command's decision with --record-access-decisions."""
    return command == "reset-password" or command.startswith("revoke-")


def check_ledger(args: argparse.Namespace) -> None:
    """Refuse options that would not record this command, before the database is opened."""
    if _ends_access(args.command):
        if args.ledger is not None and not args.record_access_decisions:
            raise ValueError(
                "--ledger applies only to disable, unless --record-access-decisions is given too. "
                f"Nothing was changed. Use both for {args.command} if the Server runs with "
                "--record-access-decisions, or if the command without them asks for both. Otherwise "
                "leave --ledger out; earlier releases refuse a ledger with such an entry."
            )
        if args.record_access_decisions and args.ledger is None:
            raise ValueError("--record-access-decisions needs --ledger. Nothing was changed.")
    elif args.record_access_decisions:
        raise ValueError(
            f"--record-access-decisions does not apply to {args.command}. Nothing was changed."
        )
    if args.ledger is None:
        return
    if args.command != "disable" and not _ends_access(args.command):
        raise ValueError(
            f"--ledger does not apply to {args.command}, which is not recorded in the ledger."
        )
    try:
        found = args.ledger.is_file()
    except OSError as exc:  # for example a directory that this user may not search
        raise ValueError(
            f"The ledger {args.ledger} could not be looked at ({exc.strerror}). Nothing was changed."
        ) from None
    if not found:
        # Creating it would hide a mistyped path: the Server would never read the entry.
        raise ValueError(
            f"The ledger {args.ledger} is not an existing file. Nothing was changed. Use the path "
            "that the Server runs with. If the ledger is new, create it empty first."
        )


def check_recording(args: argparse.Namespace, collaboration: Collaboration) -> None:
    """Refuse to leave a decision out of a ledger that the database shows is kept for it."""
    if (
        _ends_access(args.command) and args.ledger is None
        and collaboration.has_recorded_access_decisions()
    ):
        raise ValueError(_ACCESS_LEDGER_REQUIRED)


_LEDGER_REQUIRED = (
    "This deployment uses a reconciliation ledger. Nothing was changed. Run the command again with "
    "--ledger and the path that the Server runs with as --reconciliation-ledger. Without it, a "
    "restore from an older backup would enable the account again."
)
_NOT_RECORDED = (
    "Warning: this command wrote nothing to a reconciliation ledger. If the Server runs with "
    "--reconciliation-ledger, a restore from an older backup enables the account again. Run the "
    "command again with --ledger and that path to add the entry."
)
_ACCESS_LEDGER_REQUIRED = (
    "This deployment records access decisions in its reconciliation ledger. Nothing was changed. "
    "Run the command again with --record-access-decisions and --ledger and the path that the Server "
    "runs with as --reconciliation-ledger. Without them, a restore from an older backup would undo it."
)
_ACCESS_NOT_RECORDED = (
    "Warning: this command wrote nothing to a reconciliation ledger, so a restore from an older "
    "backup undoes it. If the Server runs with --record-access-decisions, run the command again "
    "with that option and --ledger to add the entry."
)

_PASSWORD_LENGTH = range(12, 129)


def _read_password(username: str) -> str:
    """Read the account's new sign-in password, checking its length before confirming."""
    if not sys.stdin.isatty():
        raise ValueError("Enter the password in a terminal with echo disabled.")
    account = f" for {username}" if username and username.isascii() and username.isprintable() else ""
    with catch_warnings():
        simplefilter("error", GetPassWarning)
        try:
            password = getpass(
                f"New TeamUp password{account} (12-128 characters): "
            )
            if len(password) not in _PASSWORD_LENGTH:
                raise ValueError(
                    f"The password has {len(password)} characters. "
                    "Use 12–128 characters."
                )
            confirmation = getpass(f"Confirm the new password{account}: ")
        except (EOFError, GetPassWarning, KeyboardInterrupt):
            raise ValueError("Password entry was cancelled or unavailable.") from None
    if password != confirmation:
        raise ValueError("Passwords do not match.")
    return password


_LOCAL_OWNER = (
    "This is the local owner of a personal Server. It has no password and stays enabled, "
    "because nobody could sign in afterwards."
)


def run(args: argparse.Namespace, collaboration: Collaboration) -> None:
    try:
        if args.command == "list":
            for account in collaboration.list_accounts():
                status = "disabled" if account["disabled"] else "active"
                print(f"{account['username']}\t{status}\t{account['owner_id']}")
            return

        if args.command == "create":
            collaboration.create_account(args.username, _read_password(args.username))
        elif args.command == "reset-password":
            collaboration.reset_account_password(args.username, _read_password(args.username))
        elif args.command == "grant-console":
            collaboration.grant_console_read(args.username)
        elif args.command == "revoke-console":
            collaboration.revoke_console_read(args.username)
        elif args.command in _ACCOUNT_ADMIN_GRANTS:
            collaboration.set_account_admin(
                args.username, granted=_ACCOUNT_ADMIN_GRANTS[args.command]
            )
        elif args.command in _SERVER_DEPLOY_GRANTS:
            collaboration.set_server_deploy(
                args.username, granted=_SERVER_DEPLOY_GRANTS[args.command]
            )
        elif args.command in _MAINTENANCE_GRANTS:
            scope, granted = _MAINTENANCE_GRANTS[args.command]
            collaboration.set_maintenance_grant(args.username, scope, granted)
        elif args.command == "grant-transcript":
            collaboration.grant_transcript_read(args.username, args.room_id)
        elif args.command == "revoke-transcript":
            collaboration.revoke_transcript_read(args.username, args.room_id)
        else:
            if args.ledger is None and collaboration.has_used_ledger():
                raise ValueError(_LEDGER_REQUIRED)
            collaboration.disable_account(
                args.username, record_missing=args.ledger is not None
            )
    except CollaborationError as exc:
        if exc.reason == "local_owner":
            raise ValueError(_LOCAL_OWNER) from None
        raise ValueError(_failure_message(args.command, exc.code)) from None
    except OSError as exc:
        if args.ledger is None:
            raise
        # The ledger is written before the database commits.
        raise ValueError(
            f"The ledger could not be written ({exc.strerror}). The command changed nothing."
        ) from None
    print(f"{args.command} succeeded for {args.username}")
    if args.command == "disable" and args.ledger is None:
        print(_NOT_RECORDED, file=sys.stderr)
    elif _ends_access(args.command) and args.ledger is None:
        print(_ACCESS_NOT_RECORDED, file=sys.stderr)


def _failure_message(command: str, code: str) -> str:
    if code == "not_found":
        if command in ("grant-transcript", "revoke-transcript"):
            return "Account or room does not exist."
        return "Account does not exist."
    if code == "conflict":
        return (
            "Account already exists." if command == "create" else "Account is disabled."
        )
    if command in _MAINTENANCE_GRANTS | _ACCOUNT_ADMIN_GRANTS | _SERVER_DEPLOY_GRANTS:
        return (
            "Use a username of 3–64 lowercase ASCII characters starting with a letter "
            "(letters, digits, _ and -)."
        )
    if command in ("grant-transcript", "revoke-transcript"):
        return (
            "Use a username of 3–64 lowercase ASCII characters starting with a letter "
            "(letters, digits, _ and -), and a standard UUID room ID."
        )
    return (
        "Use a username of 3–64 lowercase ASCII characters starting with a letter "
        "(letters, digits, _ and -), and a password of 12–128 characters."
    )
