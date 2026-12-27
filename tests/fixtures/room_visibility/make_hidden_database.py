"""Write the "room hidden by the first release that hides rooms" fixture with that release's code.

That release writes no ``replaces`` and cannot open a room. Run it against a checkout of the
commit named in ``hidden_database.json`` (``built_from``), never against the current tree:

    git archive <commit> client/shared/core/src server/src | tar -x -C /tmp/old
    PYTHONPATH=/tmp/old/client/shared/core/src:/tmp/old/server/src:. \\
        python tests/fixtures/room_visibility/make_hidden_database.py <commit> <output dir>

The credentials exist only inside this fixture database.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from teamup_server.collaboration import Collaboration

from tests.fixtures.room_visibility.make_main_database import (
    PASSWORD,
    Clock,
    member_token,
)

USERS = ("alice", "bobby", "carol", "dave")


def dump(db_path: Path) -> str:
    with closing(sqlite3.connect(db_path)) as connection:
        return "\n".join(connection.iterdump()) + "\n"


def main(commit: str, out: Path) -> None:
    db_path, ledger = out / "hidden.sqlite3", out / "hidden.jsonl"
    svc = Collaboration(db_path, {}, clock=Clock(), reconciliation_ledger_path=ledger, allow_room_hiding=True)
    members, sessions = {}, {}
    for user in USERS:
        svc.create_account(user, PASSWORD)
        sessions[user] = svc.login(user, PASSWORD, purpose="enrollment")["access_token"]
        members[user] = svc.enroll(
            sessions[user], harness_instance_id=f"h-{user}", session_key=f"s-{user}",
            member_token=member_token(user), name=user.title(), description=f"{user} role",
        )["member_id"]
    room = svc.create_room(member_token("alice"), "Launch plan", "R", "P")["room_id"]
    for user in ("alice", "bobby", "carol"):
        if user != "alice":
            svc.join_room(member_token(user), room)
        svc.confirm_board(member_token(user), room, svc.read_board(member_token(user), room)["version"])
    svc.enable_room_visible_to(sessions["alice"], room, 1)
    # One decision of each kind follows, as on a Server that has been in use.
    svc.leave_room(member_token("carol"), room)
    svc.revoke_room_visibility(sessions["alice"], room, "carol")
    svc.close()
    with closing(sqlite3.connect(db_path)) as connection:
        connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    (out / "hidden_database.sql").write_text(dump(db_path), encoding="utf-8")
    (out / "hidden_database.json").write_text(
        json.dumps(
            {
                "built_from": commit, "user_version": version, "room_id": room, "members": members,
                "ledger": ledger.read_text(encoding="utf-8").splitlines(),
            },
            indent=1, sort_keys=True,
        ) + "\n",
        encoding="utf-8",
    )
    for leftover in out.glob("hidden.*"):
        leftover.unlink()


def load(db_path: Path, ledger_path: Path) -> dict:
    """Recreate the fixture database and its ledger; return what was recorded with them."""
    here = Path(__file__).parent
    recorded = json.loads((here / "hidden_database.json").read_text(encoding="utf-8"))
    with closing(sqlite3.connect(db_path)) as connection:
        connection.executescript((here / "hidden_database.sql").read_text(encoding="utf-8"))
        connection.execute(f"PRAGMA user_version = {int(recorded['user_version'])}")
        connection.commit()
    # Private from the start, and with the same line ends on every platform.
    descriptor = os.open(ledger_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0), 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        stream.write("".join(line + "\n" for line in recorded["ledger"]).encode())
    return recorded


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]))
