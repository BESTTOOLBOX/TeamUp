import json
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.ops import check_windows_migration


def test_archive_check_blocks_only_when_a_path_is_recorded(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    database = tmp_path / "teamup.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
        connection.execute(
            "CREATE TABLE private_room_archives(room_id TEXT, artifact_path TEXT)"
        )
        connection.execute(
            "INSERT INTO private_room_archives VALUES('one', NULL)"
        )
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0
    assert '"recorded_archive_paths": 0' in result.stdout

    with sqlite3.connect(database) as connection:
        connection.execute(
            "INSERT INTO private_room_archives VALUES('two', 'C:/private/archive')"
        )
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    assert '"status": "migration_blocked"' in result.stdout
    assert "C:/private/archive" not in result.stdout


def test_unknown_schema_is_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    database = tmp_path / "unknown.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE other(x)")
    result = subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert '"status": "unknown_schema"' in result.stdout


def _run(script, database):
    return subprocess.run(
        [sys.executable, str(script), "--db", str(database)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_zero_length_and_journal_and_wal_are_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    empty = tmp_path / "empty.sqlite3"
    empty.touch()
    result = _run(script, empty)
    assert result.returncode == 2
    assert '"status": "database_uninitialized"' in result.stdout

    with_journal = tmp_path / "journal.sqlite3"
    with sqlite3.connect(with_journal) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    Path(str(with_journal) + "-journal").write_bytes(b"journal")
    result = _run(script, with_journal)
    assert result.returncode == 2
    assert '"status": "inconclusive_journal"' in result.stdout

    with_wal = tmp_path / "wal.sqlite3"
    with sqlite3.connect(with_wal) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    Path(str(with_wal) + "-wal").write_bytes(b"wal")
    result = _run(script, with_wal)
    assert result.returncode == 2
    assert '"status": "inconclusive_wal"' in result.stdout


def test_symlinked_database_wal_is_still_inconclusive(tmp_path):
    script = Path(__file__).parents[3] / "scripts" / "ops" / "check_windows_migration.py"
    target = tmp_path / "real.sqlite3"
    with sqlite3.connect(target) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    link = tmp_path / "link.sqlite3"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("symlink unavailable")
    Path(str(target) + "-wal").write_bytes(b"wal")
    result = _run(script, link)
    assert result.returncode == 2
    assert '"status": "inconclusive_wal"' in result.stdout


def _database(tmp_path):
    database = tmp_path.resolve() / "teamup.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute("CREATE TABLE rooms(room_id TEXT)")
        connection.execute("CREATE TABLE members(member_id TEXT)")
    connection.close()
    assert check_windows_migration.check(database)["status"] == "ok"
    return database


def test_an_empty_journal_stops_the_check_and_an_empty_wal_does_not(tmp_path):
    database = _database(tmp_path)
    Path(f"{database}-wal").touch()
    assert check_windows_migration.check(database)["status"] == "ok"
    Path(f"{database}-journal").touch()
    assert check_windows_migration.check(database) == {"status": "inconclusive_journal"}


@pytest.mark.parametrize("name", ["journal", "wal"])
def test_a_link_without_a_target_is_inconclusive(tmp_path, name):
    database = _database(tmp_path)
    Path(f"{database}-{name}").symlink_to(tmp_path / "missing")
    assert check_windows_migration.check(database) == {"status": f"inconclusive_{name}"}


@pytest.mark.parametrize("error", ["EACCES", "EIO", 5, 1450, 53, 21])
@pytest.mark.parametrize("name", ["journal", "wal"])
def test_a_file_that_cannot_be_looked_at_is_inconclusive(
    tmp_path, failed_look, name, error
):
    database = _database(tmp_path)
    sidecar = Path(f"{database}-{name}")
    sidecar.write_bytes(b"left over")
    failed_look(sidecar, error)
    assert check_windows_migration.check(database) == {"status": f"inconclusive_{name}"}
    assert sidecar.read_bytes() == b"left over"


def _is_file(monkeypatch, shape):
    """``Path.is_file`` as the two Pythons answer a look that failed (#844).

    Python 3.12 and 3.13 let a failure through, which ends the check with a
    traceback, unless ``is_file`` ignores that error; Python 3.14 answers False
    for every failure, which refuses the path as one that is not there. Both
    answer False for a name that is not there. The answer must come from the
    check's own look.
    """
    if shape == "raises":

        def is_file(self):
            try:
                return stat.S_ISREG(self.stat().st_mode)
            except FileNotFoundError:
                # A name that is not there is answered False by every Python.
                return False

    else:

        def is_file(self):
            try:
                return stat.S_ISREG(self.stat().st_mode)
            except (OSError, ValueError):
                return False

    monkeypatch.setattr(Path, "is_file", is_file)


def _main(monkeypatch, database):
    monkeypatch.setattr(
        sys, "argv", ["check_windows_migration.py", "--db", str(database)]
    )
    return check_windows_migration.main()


@pytest.mark.parametrize("error", ["EACCES", 5, 1450])
@pytest.mark.parametrize("shape", ["raises", "answers no"])
def test_a_database_that_cannot_be_looked_at_is_unavailable(
    tmp_path, failed_look, monkeypatch, capsys, error, shape
):
    database = _database(tmp_path)
    failed_look(database, error)
    _is_file(monkeypatch, shape)
    assert _main(monkeypatch, database) == 2
    out, err = capsys.readouterr()
    assert json.loads(out) == {"status": "unavailable"}
    assert err == ""
    assert str(database) not in out


def test_a_database_that_is_not_there_is_still_refused(tmp_path, monkeypatch, capsys):
    database = tmp_path / "missing.sqlite3"
    for shape in ("raises", "answers no"):
        _is_file(monkeypatch, shape)
        with pytest.raises(SystemExit) as refusal:
            _main(monkeypatch, database)
        assert refusal.value.code == 2
        out, err = capsys.readouterr()
        assert out == ""
        assert "--db must point to an existing TeamUp database" in err


def test_a_look_that_fails_inside_the_check_is_unavailable(
    tmp_path, failed_look, monkeypatch, capsys
):
    database = _database(tmp_path)
    detour = database.parent / "detour"
    detour.mkdir()
    # main looks at the name it is given and check() at the name it resolves
    # to, so the first look answers and the one that reads the size fails.
    given = detour / ".." / database.name
    failed_look(given.resolve(), "EACCES")
    assert check_windows_migration._regular(given) is True
    assert _main(monkeypatch, given) == 2
    out, err = capsys.readouterr()
    assert json.loads(out) == {"status": "unavailable"}
    assert err == ""
    assert str(database) not in out
