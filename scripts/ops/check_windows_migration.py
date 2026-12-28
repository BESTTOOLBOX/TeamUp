"""Read-only pre-install check for recorded private archive paths (#492).

Run with the current release before installing a Windows build that enforces
owner-only storage. It never prints a path and never writes the database.
"""

import argparse
import json
import sqlite3
import stat
from pathlib import Path


def _not_found(failure: FileNotFoundError) -> bool:
    """Whether Windows says nothing has this name: only errors 2 and 3 (#844).

    ``private_paths.name_is_absent`` holds the rule; the release that runs this
    check may not have it. Windows raises ``FileNotFoundError`` for further
    errors too, so there the number decides.
    """
    return getattr(failure, "winerror", 2) in (2, 3)


def _size(path: Path) -> int | None:
    """The size of a file, or None only when Windows says it is not found (#844).

    A link is there even if its target is not; then the size is an error.
    """
    try:
        path.lstat()
    except FileNotFoundError as failure:
        if _not_found(failure):
            return None
        raise
    return path.stat().st_size


def _regular(path: Path) -> bool | None:
    """Whether a regular file has this name, following links; None if the look failed.

    False is what ``main`` refuses as a database that is not there: nothing
    has the name, something that is not a regular file has it, or a link has
    it and the file it points to is not found, which ``_not_found`` decides
    as in ``_size``. Any other failure to look is None, which is no answer
    about the database (#844) and answers ``unavailable``. ``Path.is_file``
    let such a failure through on Python 3.12 and 3.13 unless it ignored the
    error, and answered False for it otherwise and on 3.14, which refused a
    database that cannot be looked at as one that is not there.
    """
    try:
        path.lstat()
        return stat.S_ISREG(path.stat().st_mode)
    except FileNotFoundError as failure:
        if _not_found(failure):
            return False
    except (OSError, ValueError):
        pass
    return None


def check(database: Path) -> dict:
    database = database.resolve()
    if database.stat().st_size == 0:
        return {"status": "database_uninitialized"}
    journal = Path(str(database) + "-journal")
    try:
        if _size(journal) is not None:
            return {"status": "inconclusive_journal"}
    except OSError:
        return {"status": "inconclusive_journal"}
    wal = Path(str(database) + "-wal")
    try:
        if _size(wal):
            return {"status": "inconclusive_wal"}
    except OSError:
        return {"status": "inconclusive_wal"}
    uri = database.as_uri() + "?mode=ro"
    with sqlite3.connect(uri, uri=True) as connection:
        names = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if not {"rooms", "members"} <= names:
            return {"status": "unknown_schema"}
        if "private_room_archives" not in names:
            return {"status": "ok", "recorded_archive_paths": 0}
        count = connection.execute(
            "SELECT COUNT(*) FROM private_room_archives WHERE artifact_path IS NOT NULL"
        ).fetchone()[0]
    if count:
        return {"status": "migration_blocked", "recorded_archive_paths": count}
    return {"status": "ok", "recorded_archive_paths": 0}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path)
    args = parser.parse_args()
    regular = _regular(args.db)
    if regular is None:
        # A database that cannot be looked at is not one that is not there.
        print(json.dumps({"status": "unavailable"}))
        return 2
    if not regular:
        parser.error("--db must point to an existing TeamUp database")
    try:
        result = check(args.db)
    except (sqlite3.Error, OSError):
        print(json.dumps({"status": "unavailable"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    if result["status"] == "migration_blocked":
        return 3
    if result["status"] not in ("ok", "migration_blocked"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
