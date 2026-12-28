"""Say that a Server ran while a test moved its clock.

A jump of an injected clock looks to the Server exactly like time in which it was off or
asleep, and that time counts toward no room deadline
(docs/modules/room-archive.md#time-without-the-server). A test that means "the Server ran
until then" moves the Server's own record together with the clock. The rule stays on.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path


def has_running_record(database: str | Path) -> bool:
    """Whether this release has opened the database, which is what creates the record's table."""
    if not Path(database).exists():
        return False
    with closing(sqlite3.connect(database, timeout=30)) as connection:
        return connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'server_running'"
        ).fetchone() is not None


@contextmanager
def server_ran_until(database: str | Path, moment: datetime) -> Iterator[None]:
    """Move the clock inside the block. No write of a Server can run between the two."""
    with closing(sqlite3.connect(database, timeout=30, isolation_level=None)) as connection:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            "INSERT OR REPLACE INTO server_running VALUES (1, ?)",
            ((moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1),),
        )
        try:
            yield
        except BaseException:
            connection.execute("ROLLBACK")
            raise
        connection.execute("COMMIT")
