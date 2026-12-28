"""A ledger that lost entries is refused, and the loss can be accepted for good (#816).

Contract: docs/modules/server-backup.md#a-ledger-that-lost-entries-816 and the section after it.
"""

import hashlib
import io
import json
import sqlite3
import subprocess
import sys
from contextlib import closing, contextmanager, redirect_stderr, redirect_stdout
from datetime import timedelta
from secrets import token_urlsafe
from uuid import uuid4

import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient
from teamup_core import collaboration
from teamup_core.reconciliation_ledger import _ENDED_ACCESS, VALID_DECISION_KINDS
from teamup_server import ledger_repair
from teamup_server import main as server_main
from teamup_server.collaboration import Collaboration, CollaborationError
from teamup_server.main import create_app
from teamup_server.private_paths import PrivatePathError, create_private_directory
from teamup_server.reconciliation_ledger import (
    ReconciliationLedger,
    ReconciliationLedgerError,
)
from test_access_decisions_restore import (
    GRANTS,
    NEWER,
    OLD,
    World,
    child_of,
    granted,
    kept,
    post,
    private_room,
    refused,
    trust,
)
from test_contract import server_env
from test_restore_random_histories import WEIGHTS, History
from test_restore_room_deadlines import closed, hide, maintain, rows

from tests._env import PROCESS_START_TIMEOUT

INCOMPLETE = "is not complete"


@pytest.fixture(autouse=True)
def cheap_hashes(monkeypatch):
    monkeypatch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(1, 8, 1))


@pytest.fixture
def world(first_world, tmp_path):
    world = first_world.copy(tmp_path)
    world.ledger.touch()
    return world


def witness(world):
    return world.ledger.with_name("ledger.jsonl.head")


def witness_says(world):
    return json.loads(witness(world).read_bytes())["heads"]


def heads(database):
    with closing(sqlite3.connect(database)) as connection:
        return [entries for (entries,) in connection.execute(
            "SELECT entries FROM reconciliation_ledger_heads ORDER BY entries"
        )]


def lines(world):
    return world.ledger.read_bytes().splitlines(keepends=True)


def lose(world, count=1):
    """Cut the last entries off, at a line boundary; return the whole ledger."""
    whole = world.ledger.read_bytes()
    world.ledger.write_bytes(b"".join(lines(world)[:-count]))
    return whole


def accept(world, database, ledger=None):
    said = []
    core = Collaboration(database, {}, clock=lambda: world.now)
    result = core.reconcile_restored_database(
        ledger_path=ledger or world.ledger, require_ledger=True, accept_incomplete_ledger=said.append
    )
    return core, result, said


def access(database):
    """Everything that an account or a member may do, as the database holds it."""
    with closing(sqlite3.connect(database)) as connection:
        return {
            table: sorted(connection.execute(f"SELECT {columns} FROM {table}"), key=repr)
            for table, columns in {
                "accounts": "owner_id, password_digest, disabled", "account_sessions": "token_digest, expires_at",
                "operator_grants": "owner_id, scope, room_id", "account_admin_grants": "owner_id",
                "server_deploy_grants": "owner_id", "operator_maintenance_grants": "owner_id, scope",
                "members": "member_id, token_digest, retired", "member_bindings": "member_id, bound",
                "room_members": "room_id, member_id", "room_invitations": "invitation_id, status",
                "room_trusted_pool": "room_id, owner_id", "room_visible_to": "room_id, owner_id",
                "rooms": "room_id, visibility, visible_to_enabled, archive_reason",
            }.items()
        }


def assert_all_access_ended(core):
    assert granted(core) == set()
    assert rows(core, "SELECT username FROM accounts WHERE password_digest <> ''") == []
    assert rows(core, "SELECT owner_id FROM account_sessions WHERE expires_at > 0") == []
    assert rows(
        core, "SELECT member_id FROM member_bindings JOIN members USING (member_id) WHERE bound = 1 AND retired = 0"
    ) == []
    assert rows(core, "SELECT invitation_id FROM room_invitations WHERE status = 'pending'") == []
    assert rows(core, "SELECT 1 FROM room_shares WHERE claimed_by IS NULL AND revoked = 0") == []
    trusted = "SELECT 1 FROM room_trusted_pool AS p WHERE p.room_id = r.room_id AND p.owner_id"
    assert rows(
        core, "SELECT rm.member_id FROM room_members AS rm JOIN rooms AS r USING (room_id) JOIN members AS m "
        f"USING (member_id) WHERE visibility = 'private' AND archived_at IS NULL AND NOT EXISTS ({trusted} = m.owner_id)",
    ) == []
    assert rows(
        core, "SELECT owner_id FROM room_visible_to AS v JOIN rooms AS r USING (room_id) "
        f"WHERE archived_at IS NULL AND NOT EXISTS ({trusted} = v.owner_id)",
    ) == []


def as_before_this_release(world):
    """Leave the files as e2e6597b does: neither the tables nor a witness."""
    world.core.close()
    with closing(sqlite3.connect(world.db)) as connection, connection:
        connection.execute("DROP TABLE reconciliation_ledger_heads")
        connection.execute("DROP TABLE reconciliation_ledger_losses")
    witness(world).unlink(missing_ok=True)


def by_an_older_release(monkeypatch):
    """An older release appends and records no head."""
    monkeypatch.setattr(Collaboration, "_append_decision", lambda self, connection, *entry:
        self._reconciliation_ledger.append(*entry))


# --- The way to this release, and back ---------------------------------------------------------


def test_the_real_way_of_an_update(world, monkeypatch):
    """The production Server: a ledger, a hidden room, and nothing recorded about the ledger."""
    room = private_room(world, "Hidden")
    hide(world, room)
    as_before_this_release(world)
    first_backup = world.backup()

    world.core = world.open()  # the first start with this release
    assert (heads(world.db), len(lines(world))) == ([1], 1) and witness(world).exists()
    world.core = world.open()
    world.core.reset_account_password("bobby", NEWER)
    assert heads(world.db) == [1, 2]
    with monkeypatch.context() as patch:  # back, with a decision there
        by_an_older_release(patch)
        world.core.owner_release_member_binding(world.session["alice"], world.lead_id, 1)
    assert (heads(world.db), len(lines(world))) == ([1, 2], 3)
    world.core = world.open()  # and forward again
    assert heads(world.db) == [3]
    world.core.owner_release_member_binding(
        World.sign_in(world.core, "bobby", NEWER), world.agent_id, 1
    )
    core, _ = world.reconcile(first_backup)
    assert closed(core, room) is None

    lose(world)
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.open()
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.reconcile(world.backup(first_backup))


def test_a_first_start_without_the_file_warns_once(tmp_path, caplog):
    world = World(tmp_path)
    assert "does not exist" in caplog.text and str(world.ledger) in caplog.text
    caplog.clear()
    world.open()
    assert caplog.text == "" and not witness(world).exists()


# --- Refusals ------------------------------------------------------------------------------------


@pytest.mark.parametrize("damage", ["last line", "emptied", "gone", "older copy", "another history"])
def test_a_ledger_that_lost_entries_is_refused_everywhere(world, damage):
    world.core.reset_account_password("bobby", NEWER)
    older, backup = world.ledger.read_bytes(), world.backup()
    world.core.disable_account("bobby")
    whole = world.ledger.read_bytes()
    if damage == "another history":
        world.ledger.write_bytes(older)
        ((deployment,),) = rows(world.core, "SELECT deployment_id FROM deployment_identity")
        ReconciliationLedger(world.ledger, deployment).append("account_disabled", {"owner_id": "x"}, "now")
    elif damage == "gone":
        world.ledger.unlink()
    else:
        world.ledger.write_bytes(b"" if damage == "emptied" else older)
    before = world.ledger.read_bytes() if world.ledger.exists() else None

    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE) as start:
        world.open()
    assert "it begins with 2 entries" in str(start.value) and "Nothing was changed" in str(start.value)
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE if damage != "gone" else "missing"):
        world.reconcile(backup)
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):  # the running Server too
        world.core.disable_account("alice")
    assert (world.ledger.read_bytes() if world.ledger.exists() else None) == before
    assert [row["username"] for row in world.core.list_accounts() if not row["disabled"]] == ["alice"]

    world.ledger.write_bytes(whole)
    world.open()
    core, _ = world.reconcile(backup)
    refused(core.login, "bobby", NEWER)


def test_a_loss_of_access_decisions_alone_is_noticed_without_a_head(world):
    """A database of the release that only had --record-access-decisions."""
    world.core.reset_account_password("bobby", NEWER)
    as_before_this_release(world)
    world.ledger.write_bytes(b"")
    with pytest.raises(ReconciliationLedgerError, match="access decisions that the reconciliation ledger does not"):
        world.open()


def test_a_witness_that_proves_nothing_stops_nothing(world, caplog):
    world.core.disable_account("bobby")
    good, backup = witness(world).read_bytes(), world.backup()
    witness(world).write_bytes(b"damaged")
    world.reconcile(backup)
    assert "is damaged" in caplog.text and "left as it is" in caplog.text
    assert witness(world).read_bytes() == b"damaged"  # a restore writes nothing beside the ledger
    caplog.clear()
    world.open()
    aside = world.ledger.with_name("ledger.jsonl.head.unreadable-1")
    assert "checked only against the database" in caplog.text and str(aside) in caplog.text
    assert (aside.read_bytes(), witness(world).read_bytes()) == (b"damaged", good)
    caplog.clear()
    world.open()
    assert caplog.text == ""


def test_decisions_go_on_without_a_witness_and_say_so_once(world, caplog, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(collaboration, "write_witness", full_disk)
        world.core.reset_account_password("bobby", NEWER)
        world.core.disable_account("bobby")
    assert caplog.text.count("could not be written: No space left on device") == 1
    assert heads(world.db) == [0, 1, 2] and not witness(world).exists()
    world.open()
    assert witness(world).exists()


# --- Stopped at any step ---------------------------------------------------------------------------


@pytest.mark.parametrize("step", ["_write_witness", "_set_heads", "_note_access_decision"])
def test_a_stop_after_the_append_refuses_nothing(world, monkeypatch, step):
    """The ledger is ahead of the witness or of the database, or of both."""
    world.core.disable_account("bobby")
    backup = world.backup()
    if step == "_set_heads":  # only used when the ledger was ahead already
        with monkeypatch.context() as patch:
            by_an_older_release(patch)
            world.core.set_account_admin("alice", granted=True)
            world.core.set_account_admin("alice", granted=False)

    def stop(*_, **__):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(Collaboration, step, stop)
        world.core.reset_account_password("alice", NEWER)
    assert World.sign_in(world.core, "alice", OLD)  # rolled back
    core, _ = world.reconcile(backup)
    refused(core.login, "alice", OLD)  # the entry counts, as before this release
    world.core = world.open()
    world.core.reset_account_password("alice", NEWER)
    world.open()
    lose(world)
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.open()


def test_a_replay_records_the_head_and_leaves_the_files_alone(world):
    """Also in a core that keeps the ledger itself: a replay writes no entry (#821).

    Only an accepted loss is told to the witness.
    """
    backup = world.backup()
    world.core.reset_account_password("bobby", NEWER)
    world.core.disable_account("bobby")
    files = world.ledger.read_bytes(), witness(world).read_bytes()
    core = Collaboration(
        backup, {}, clock=lambda: world.now, record_access_decisions=True,
    )
    core._reconciliation_ledger_path = world.ledger  # as if it had been started before the loss
    core._live_ledger = ReconciliationLedger(world.ledger, core._deployment_id)
    for accept_loss in (False, True):
        if accept_loss:
            ((_, lost),) = witness_says(world)
            lose(world)
            files = world.ledger.read_bytes(), None
        core.reconcile_restored_database(
            ledger_path=world.ledger, require_ledger=True,
            accept_incomplete_ledger=(lambda _: None) if accept_loss else None,
        )
        assert world.ledger.read_bytes() == files[0]
        if accept_loss:
            assert [entries for entries, _ in witness_says(world)] == [1, 2] and witness_says(world)[1][1] == lost
        else:
            assert witness(world).read_bytes() == files[1]
        assert heads(backup)[-1] == len(lines(world))
    core.reset_account_password("alice", NEWER)  # and later decisions go on
    assert len(lines(world)) == 2 and heads(backup)[-1] == 2


def full_disk(*_):
    raise OSError(28, "No space left on device")


def test_an_older_backup_proves_nothing_after_a_loss_was_accepted(world, monkeypatch):
    """The witness was behind, and no Server has started since the acceptance."""
    for name in ("bobby", "alice"):
        world.core.reset_account_password(name, NEWER)
    older = world.backup()
    with monkeypatch.context() as patch:
        patch.setattr(collaboration, "write_witness", full_disk)
        world.core.disable_account("bobby")  # only this database knows of it
    world.reconcile(world.backup())  # an ordinary run leaves the witness as it is
    world.core.close()
    assert [entries for entries, _ in witness_says(world)] == [2]
    lose(world, 2)
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    core.close()
    core, result, _ = accept(world, older)
    assert not result["incomplete_ledger"]["applied_here"]
    assert_all_access_ended(core)
    refused(core.login, "bobby", NEWER)


@pytest.mark.parametrize("proven", [True, False])
def test_the_witness_is_told_only_when_the_acceptance_is_committed(world, monkeypatch, caplog, proven):
    """A stop before the commit changes nothing. A failing write is said, and the next start repairs it."""
    world.core.reset_account_password("bobby", NEWER)
    older = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    database, before = world.db if proven else older, witness(world).read_bytes()

    def stop(*_, **__):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(Collaboration, "_set_heads", stop)
        accept(world, database)
    assert witness(world).read_bytes() == before

    def full(*_):
        with closing(sqlite3.connect(database, timeout=0)) as connection:  # sees only what is committed
            assert connection.execute("SELECT 1 FROM reconciliation_ledger_losses").fetchone()
            with pytest.raises(sqlite3.OperationalError, match="locked"):  # and nobody can decide now
                connection.execute("BEGIN IMMEDIATE")
        full_disk()

    with monkeypatch.context() as patch:
        patch.setattr(collaboration, "write_witness", full)
        core, result, _ = accept(world, database)
    assert result["incomplete_ledger"]["applied_here"] is proven
    assert caplog.text.count("could not be written: No space left on device") == 1
    assert witness(world).read_bytes() == before
    core.close()
    world.open(database)
    assert witness_says(world)[0][0] == 1 and len(witness_says(world)) > 1


@pytest.mark.parametrize("proven", [True, False])
def test_a_decision_right_after_the_acceptance_stays_in_the_witness(world, monkeypatch, proven):
    """Another process records it after the commit and before the witness is written."""
    world.core.reset_account_password("bobby", NEWER)
    older = world.backup()
    other = world.core if proven else world.open(older)
    world.core.disable_account("bobby")
    lose(world)
    accepting, transaction, pending = [], Collaboration._transaction, []
    record = Collaboration._record_loss

    def recorded(*arguments):
        record(*arguments)
        pending.append(True)

    @contextmanager
    def followed(self, **options):
        with transaction(self, **options) as connection:
            yield connection
        if pending:
            pending.clear()
            accepting.append(other.disable_account("alice"))

    with monkeypatch.context() as patch:
        patch.setattr(Collaboration, "_record_loss", staticmethod(recorded))
        patch.setattr(Collaboration, "_transaction", followed)
        _, result, _ = accept(world, world.db if proven else older)
    assert result["incomplete_ledger"]["applied_here"] is proven and len(accepting) == 1
    present = [len(lines(world)), hashlib.sha256(world.ledger.read_bytes()).hexdigest()]
    assert present[0] == 2 and witness_says(world)[0] == present and len(witness_says(world)) > 1


def test_an_accepted_loss_is_reported_also_if_the_database_is_busy_then(world, monkeypatch, caplog):
    """The acceptance is committed, so its result must not be lost with the witness."""
    world.core.disable_account("bobby")
    before = witness(world).read_bytes()
    lose(world)
    transaction, record, committed = Collaboration._transaction, Collaboration._record_loss, []

    def recorded(*arguments):
        record(*arguments)
        committed.append(True)

    @contextmanager
    def busy(self, **options):
        if committed:
            raise sqlite3.OperationalError("database is locked")
        with transaction(self, **options) as connection:
            yield connection

    with monkeypatch.context() as patch:
        patch.setattr(Collaboration, "_record_loss", staticmethod(recorded))
        patch.setattr(Collaboration, "_transaction", busy)
        _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"]
    assert "could not be written: database is locked" in caplog.text
    assert witness(world).read_bytes() == before
    world.open()
    assert witness_says(world)[0][0] == 0


def test_a_trial_on_copies_changes_nothing_beside_the_original(world):
    world.core.reset_account_password("bobby", NEWER)
    older = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    before = witness(world).read_bytes()
    trial = create_private_directory(world.path / "trial") / "ledger.jsonl"
    for source, copy in ((world.ledger, trial), (witness(world), trial.with_name("ledger.jsonl.head"))):
        copy.write_bytes(source.read_bytes())
        copy.chmod(0o600)
    accept(world, older, trial)[0].close()
    assert witness(world).read_bytes() == before != trial.with_name("ledger.jsonl.head").read_bytes()
    assert accept_unchanged(world, world.db)  # what the live database proves is not touched


def test_a_run_on_the_original_ledger_counts_also_if_its_database_is_not_used(world):
    """The live database is refused as before, and accepts the loss only the strict way."""
    world.core.reset_account_password("bobby", NEWER)
    older = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    accept(world, older)[0].close()
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.open()
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    core.close()
    world.open()


def test_a_second_loss_needs_no_start_in_between(world):
    world.core.reset_account_password("bobby", NEWER)
    world.core.disable_account("bobby")
    for left in (1, 0):
        lose(world)
        assert accept_unchanged(world, world.db)
        assert sorted(entries for entries, _ in witness_says(world)) == [0, 1, 2][left:]


def test_repair_does_not_cut_below_a_recorded_head(world):
    """A recorded entry that lost its end is finished, never removed."""
    world.core.reset_account_password("bobby", NEWER)
    world.core.disable_account("bobby")
    whole = world.ledger.read_bytes()
    world.ledger.write_bytes(whole[:-1])
    repair = ("repair-ledger", "--db", world.db, "--ledger", world.ledger)
    digest = hashlib.sha256(lines(world)[-1]).hexdigest()
    code, _, error = command(*repair, "--remove", digest)
    assert code == 2 and world.ledger.read_bytes() == whole[:-1], error
    code, _, error = command(*repair, "--finish", digest)
    assert code == 0 and world.ledger.read_bytes() == whole, error


# --- Random histories --------------------------------------------------------------------------------


class Stopped(Exception):
    pass


def damaged_copies(random, whole, other):
    """The ledger without its last 1 to n lines, with none, and that of another deployment."""
    held = whole.splitlines(keepends=True)
    counts = {1, len(held), *(random.randint(1, len(held)) for _ in range(3))}
    yield from ((len(held) - count, b"".join(held[:len(held) - count])) for count in sorted(counts))
    yield -1, other


@pytest.fixture(scope="module")
def foreign_ledger(tmp_path_factory):
    foreign = World(tmp_path_factory.mktemp("other"))
    foreign.core.disable_account("bobby")
    return foreign.ledger.read_bytes()


@pytest.mark.parametrize("seed", range(8))
def test_no_loss_is_accepted_in_silence_and_no_whole_ledger_refused(
    first_world, foreign_ledger, tmp_path, monkeypatch, seed
):
    (tmp_path / "live").mkdir()
    history = History(first_world, tmp_path / "live", seed, recording=True)
    world, random = history.world, history.random
    append, backups, refusals, unrecorded = Collaboration._append_decision, [], 0, 0

    def stopping(self, connection, *entry):
        """Now and then the process is stopped after the append, before or after the witness."""
        where = random.random()
        if where < 0.08:
            self._reconciliation_ledger.append(*entry)
            raise Stopped
        found = append(self, connection, *entry)
        if where < 0.16:
            raise Stopped
        return found

    monkeypatch.setattr(Collaboration, "_append_decision", stopping)
    for step in range(60):
        if step % 10 == 0:
            backups.append(world.backup())
        try:
            history.step()
        except Stopped:
            history.core = world.core = world.open()
        if random.random() < 0.05:  # an older release decides something in between
            ((deployment,),) = rows(world.core, "SELECT deployment_id FROM deployment_identity")
            ReconciliationLedger(world.ledger, deployment).append("account_disabled", {
                "owner_id": f"gone-{step}", "username": f"gone-{step}", "disabled_at": "2026-12-27T12:00:00Z",
            }, "now")
    history.stop_reading()
    monkeypatch.setattr(Collaboration, "_append_decision", append)
    assert len(lines(world)) > 5 and set(history.done) <= set(WEIGHTS)

    whole, seen = world.ledger.read_bytes(), witness(world).read_bytes()
    known = max(max(heads(world.db)), max(entries for entries, _ in json.loads(seen)["heads"]))
    live = world.backup()  # everything below works on copies, so that each starts alike

    def start(database):
        Collaboration(
            world.backup(database), {}, clock=lambda: world.now, reconciliation_ledger_path=world.ledger
        ).close()

    def restore(database):
        world.reconcile(world.backup(database))

    for database, use in [(live, start), *((backup, restore) for backup in backups)]:
        world.ledger.write_bytes(whole)
        witness(world).write_bytes(seen)
        use(database)
        for held, content in damaged_copies(random, whole, foreign_ledger):
            world.ledger.write_bytes(content)
            witness(world).write_bytes(seen)
            if held >= known:  # only entries that were never recorded are gone
                unrecorded += 1
                use(database)
                continue
            refusals += 1
            with pytest.raises(ReconciliationLedgerError):
                use(database)
            assert (world.ledger.read_bytes(), witness(world).read_bytes()) == (content, seen)
            if held >= 0 and random.random() < 0.25:
                ended = world.backup(database)
                core, result, said = accept(world, ended)
                if result["incomplete_ledger"]["applied_here"]:
                    assert database == live and said == []
                else:
                    assert_all_access_ended(core)
                    assert len(said) == 1
                    healthy = {room for (room,) in rows(
                        core, "SELECT DISTINCT room_id FROM rooms JOIN room_trusted_pool USING (room_id) "
                        "JOIN accounts USING (owner_id) WHERE disabled = 0 AND archived_at IS NULL",
                    )}
                    named = {room["room_id"] for room in result["rooms_to_check"] if "closes_at" in room}
                    assert healthy <= named
                    maintain(core)  # the first sweeps of the Server close and purge none of them
                    assert all(closed(core, room) is None for room in healthy)
                Collaboration(ended, {}, clock=lambda: world.now, reconciliation_ledger_path=world.ledger).close()
    assert refusals > 20


# --- The loss is accepted: the database has applied it all ------------------------------------------


def test_a_healthy_live_database_loses_nothing(world):
    room = private_room(world, "Private")
    trust(world, room, add=["bobby"])
    for grant, _ in GRANTS.values():
        grant(world.core, room)
    world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1)
    world.core.reset_account_password("bobby", NEWER)
    old_backup = world.backup()
    world.core.revoke_console_read("bobby")
    before, copy = access(world.db), lines(world)[:1]
    assert len(lines(world)) == 3
    world.ledger.write_bytes(b"".join(copy))

    core, result, said = accept(world, world.db)
    assert result["incomplete_ledger"] == {
        "accepted": result["incomplete_ledger"]["accepted"], "applied_here": True,
    }
    assert (access(world.db), said, result["rooms_to_check"]) == (before, [], [])
    assert core.login("bobby", NEWER)

    world.core = world.open()
    # A later restore does not take the older entries for new ones: nothing is undone.
    core, checks = world.reconcile(world.backup())
    assert core.login("bobby", NEWER) and checks["accounts_to_check"] == checks["member_access_to_check"] == []
    world.core.disable_account("bobby")
    world.open()
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):  # it does not know of the acceptance
        world.reconcile(old_backup)


BOOKKEEPING = {
    "reconciliation_ledger_heads", "reconciliation_ledger_losses", "access_decisions", "room_visible_to_decisions",
    "reconciliation_attestations",
}


def everything(core):
    """Every row of every table, except what the database notes about its ledger.

    An open room gets new time, so its clocks do not count.
    """
    open_rooms = "SELECT room_id FROM rooms WHERE archived_at IS NULL"
    clocks = {"rooms": ("last_chat_at", "leadership_grace_deadline_us"),
              "child_rooms": ("expires_us", "offered_epoch", "offered_member_id")}
    with closing(sqlite3.connect(core._db_path)) as connection:
        def columns(table):
            """All of them, by name; the clocks of the open rooms are left out."""
            return ", ".join(
                f"CASE WHEN room_id IN ({open_rooms}) THEN 'new time' ELSE {name} END"
                if name in clocks.get(table, ()) else f'"{name}"'
                for (_, name, *_) in connection.execute(f'PRAGMA table_info("{table}")').fetchall()
            )

        return {
            table: sorted(
                (row for row in connection.execute(f'SELECT {columns(table)} FROM "{table}"')
                 if table != "sqlite_sequence" or row[0] not in BOOKKEEPING), key=repr,
            )
            for (table,) in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'").fetchall()
            if table not in BOOKKEEPING
        }


def accept_unchanged(world, database):
    """The loss is accepted, and nothing but the bookkeeping changes. False if it is not proven."""
    said = []
    core = Collaboration(database, {}, clock=lambda: world.now)
    before = everything(core)
    result = core.reconcile_restored_database(
        ledger_path=world.ledger, require_ledger=True, accept_incomplete_ledger=said.append
    )
    core.close()
    if not result["incomplete_ledger"]["applied_here"]:
        return False
    after = everything(core)
    # The feed tells Clients of the new lease of an open child room, and of nothing else.
    leased = {(room, "room", room) for (room,) in rows(
        core, "SELECT room_id FROM child_rooms JOIN rooms USING (room_id) WHERE archived_at IS NULL"
    )}
    told, known = set(after.pop("room_changes")), set(before.pop("room_changes"))
    assert known <= told and {(room, kind, about) for room, _, kind, about, _ in told - known} <= leased
    del after["room_change_heads"], before["room_change_heads"]
    assert [table for table in after if after[table] != before[table]] == said == result["rooms_to_check"] == []
    return True


def serve(world, backup):
    world.core.close()
    world.db, world.core = backup, None
    world.core = world.open()


def restore_and_serve(world):
    backup = world.backup()
    core, _ = world.reconcile(backup)
    core.close()
    serve(world, backup)


def binding_of(world):
    ((epoch,),) = rows(
        world.core, "SELECT binding_epoch FROM member_bindings WHERE member_id = ?", world.agent_id
    )
    return epoch


def end(world, what, room):
    """One recorded decision about ``what``."""
    if what == "password":
        world.core.reset_account_password("bobby", f"the password {len(lines(world))}")
    elif what == "binding":
        world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, binding_of(world))
    elif what == "room":
        world.set_visibility(room, "private")
    else:
        GRANTS[what][1](world.core, room)


def give_again(world, what, room):
    if what == "binding":
        world.bind(world.core, world.session["bobby"])
    elif what == "room":
        world.set_visibility(room, "public")
    elif what in GRANTS:
        GRANTS[what][0](world.core, room)


@pytest.mark.parametrize("what", ["password", "binding", "room", *GRANTS])
def test_an_older_entry_undoes_nothing_when_the_latest_about_it_is_lost(world, what):
    """The database notes only the latest decision about a subject, and that one is lost."""
    room = world.public_room()
    post(world, world.lead, room)
    if what in GRANTS:
        give_again(world, what, room)
    end(world, what, room)
    restore_and_serve(world)
    assert heads(world.db) == [1]
    give_again(world, what, room)
    end(world, what, room)
    give_again(world, what, room)
    assert len(lines(world)) == 2
    before = access(world.db)
    lose(world)

    assert accept_unchanged(world, world.db)
    # The run that the message asks for if the database came from a backup.
    core, checks = world.reconcile(world.db)
    assert access(world.db) == before
    assert checks["accounts_to_check"] == checks["member_access_to_check"] == checks["private_rooms_to_check"] == []
    if what == "password":
        assert core.login("bobby", "the password 1")
    maintain(core)
    assert kept(core, room) and closed(core, room) is None
    world.core = world.open()
    world.core.disable_account("bobby")
    assert heads(world.db)[-1] == 2


def test_open_rooms_go_on_when_the_server_was_down_for_days(world):
    """Nobody could start it without the ledger. A closed room stays closed."""
    room, private, over = world.public_room(), private_room(world, "Private"), world.public_room("Over")
    hide(world, hidden := private_room(world, "Hidden"))
    child = child_of(world, private, "private")
    world.core.archive_room(world.lead, over)
    world.core.disable_account("bobby")
    lose(world)
    world.now += timedelta(days=2)
    assert accept_unchanged(world, world.db)
    world.core = world.open()
    maintain(world.core)
    for each in (room, private, hidden, child):
        assert closed(world.core, each) is None
        world.core.confirm_board(world.lead, each, world.core.read_board(world.lead, each)["version"])
        world.core.send_message(world.lead, each, f"back-{each}", "we are back")
    assert closed(world.core, over) is not None


def test_an_ordinary_run_afterwards_applies_what_the_database_lacks(world):
    """A backup that was served without reconcile-restore, and a decision that failed after its entry."""
    backup = world.backup()
    world.core.disable_account("bobby")
    serve(world, backup)
    append = Collaboration._append_decision

    def failing(self, *decision):
        append(self, *decision)
        raise RuntimeError

    with pytest.MonkeyPatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(Collaboration, "_append_decision", failing)
        world.core.owner_release_member_binding(world.session["alice"], world.lead_id, 1)
    world.core = world.open()
    assert heads(world.db) == [2]
    world.core.reset_account_password("alice", NEWER)
    lose(world)

    assert accept_unchanged(world, world.db)
    core = Collaboration(world.db, {}, clock=lambda: world.now)
    assert rows(core, "SELECT * FROM reconciliation_attestations") == []  # it lacks some
    assert core.get_member(world.lead) and core.get_member(world.agent)  # neither entry was carried out
    assert core.login("bobby", OLD)
    core, checks = world.reconcile(world.db)
    refused(core.login, "bobby", OLD)
    refused(core.get_member, world.lead)
    assert checks["member_access_to_check"] == [{"member_id": world.lead_id, "access": "binding"}]
    assert core.login("alice", NEWER)  # newer than everything that is left


class Everything(History):
    """A history with every recorded kind of decision, and with reconciled restores in between."""

    def __init__(self, first_world, path, seed):
        super().__init__(first_world, path, seed, recording=True)
        self.password = dict.fromkeys(self.agents, OLD)

    def member(self, name):
        token = self.one(self.agents[name])
        return token, self.core.get_member(token, include_binding=True)

    def change_password(self):
        name = self.one(self.agents)
        self.password[name] = f"password {self.random.random()}"
        self.core.reset_account_password(name, self.password[name])
        self.world.session[name] = World.sign_in(self.core, name, self.password[name])

    def grant(self):
        self.grants(0)

    def revoke(self):
        self.grants(1)

    def grants(self, which):
        change = GRANTS[self.one(GRANTS)][which]
        name, room = self.one(self.agents), self.one(self.rooms)

        class Named:  # the table is about bobby; here it is about anybody
            def __getattr__(_, method):
                return lambda username, *rest, **options: getattr(self.core, method)(name, *rest, **options)

        change(Named(), room)

    def private_for_a_while(self):
        room = self.one([room for (room,) in self.rows(
            "SELECT room_id FROM rooms JOIN room_leadership USING (room_id) WHERE visibility = 'public' "
            "AND archived_at IS NULL AND leader_member_id IS NOT NULL "
            "AND room_id NOT IN (SELECT room_id FROM child_rooms) ORDER BY name"
        )])
        account = self.leading(room)[0]
        self.world.set_visibility(room, "private", who=account)
        self.world.set_visibility(room, "public", who=account)

    def unhide(self):
        room = self.hidden()
        self.core.disable_room_visible_to(self.world.session[self.leading(room)[0]], room, self.revision(room))

    def hide_twice(self):
        """With one more trusted account the second time."""
        room = self.led()
        account = self.world.session[self.leading(room)[0]]
        self.core.enable_room_visible_to(account, room, self.revision(room))
        self.core.disable_room_visible_to(account, room, self.revision(room))
        other = self.one(sorted(set(self.agents) - self.trusted(room)))
        self.core.update_trusted_pool_directly(account, room, self.revision(room), [self.world.owner[other]], [])
        self.core.enable_room_visible_to(account, room, self.revision(room))

    def rebind(self):
        name = self.one(self.agents)
        token, member = self.member(name)
        self.core.owner_release_member_binding(
            self.world.session[name], member["member_id"], member["binding_epoch"]
        )
        self.agents[name].remove(token)
        if self.random.random() < 0.7:
            self.bind(name, member["member_id"])

    def bind(self, name, member_id):
        token = token_urlsafe(32)
        self.core.bind_member(
            self.world.session[name], member_id, harness_instance_id="h", session_key=token, member_token=token,
        )
        self.agents[name].append(token)
        self.members[token] = member_id

    def invite(self):
        room, name = self.led(), self.one(self.agents)
        leader = self.leading(room)[1]
        invited = self.core.invite_to_room(leader, room, self.member(name)[1]["member_id"], str(uuid4()))
        if self.random.random() < 0.7:
            self.core.revoke_room_invitation(leader, room, invited["invitation_id"])

    def hidden_room(self):
        token = self.one(self.agents[self.one(self.agents)])
        self.rooms.append(self.core.create_room(
            token, f"Hidden {len(self.rooms)}", rules="R", protocol="P", visibility="private", visible_to=[],
        )["room_id"])

    def hidden(self):
        return self.one([room for (room,) in self.rows(
            "SELECT room_id FROM rooms JOIN room_leadership USING (room_id) WHERE visible_to_enabled = 1 "
            "AND archived_at IS NULL AND leader_member_id IS NOT NULL ORDER BY name",
        )] or self.rooms)

    def list_change(self):
        room, name = self.hidden(), self.one(self.agents)
        session = self.world.session[self.leading(room)[0]]
        self.core.grant_room_visibility_as_account(session, room, name)
        if self.random.random() < 0.6:
            self.core.revoke_room_visibility(session, room, name)

    def fence(self):
        """Somebody is let into a hidden room and removed again."""
        room, name = self.hidden(), self.one(self.agents)
        leader, leading = self.leading(room)
        try:
            self.core.grant_room_visibility_as_account(self.world.session[leader], room, name)
        except CollaborationError:
            pass  # on the list already
        token, member = self.member(name)
        self.core.invite_to_room(leading, room, member["member_id"], str(uuid4()))
        self.core.join_room(token, room)  # accepts the invitation
        ((membership,),) = self.rows(
            "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
            room, member["member_id"],
        )
        self.core.remove_room_member(leading, room, member["member_id"], membership)

    def restored(self, backup):
        """The Server goes on with a reconciled backup, and its people find their way back."""
        core, _ = self.world.reconcile(backup)
        core.close()
        serve(self.world, backup)
        self.core = core = self.world.core
        self.confirmed.clear()
        self.read()
        self.rooms = [room for (room,) in rows(core, "SELECT room_id FROM rooms ORDER BY name")]
        there = {row["username"] for row in core.list_accounts() if not row["disabled"]}
        for name in sorted(self.agents.keys() | there):
            if name not in there:
                del self.agents[name]
                continue
            self.password[name] = f"password {self.random.random()}"
            core.reset_account_password(name, self.password[name])
            self.world.session[name] = World.sign_in(core, name, self.password[name])
            self.agents[name] = []
            for (member,) in rows(
                core, "SELECT member_id FROM members WHERE owner_id = ? AND retired = 0 ORDER BY member_id",
                self.world.owner[name],
            ):
                ((bound, epoch),) = rows(
                    core, "SELECT bound, binding_epoch FROM member_bindings WHERE member_id = ?", member
                )
                if bound:
                    core.owner_release_member_binding(self.world.session[name], member, epoch)
                self.bind(name, member)
            if not self.agents[name]:
                self.agent(name)

    def step(self):
        (operation,) = self.random.choices(list(ALL_WEIGHTS), ALL_WEIGHTS.values())
        try:
            getattr(self, operation)()
        except (CollaborationError, IndexError):
            return
        self.done[operation] = self.done.get(operation, 0) + 1


ALL_WEIGHTS = WEIGHTS | {
    "visibility": 14, "change_password": 6, "grant": 10, "revoke": 10, "rebind": 8, "invite": 4,
    "hidden_room": 2, "list_change": 5, "fence": 4, "private_for_a_while": 12, "retire": 3,
    "hide_twice": 5, "unhide": 3, "room": 3,
}


def assert_a_newer_entry_counts(history, room, accepted, older):
    """The ledger went on after a loss, and an older backup is restored with what it says now.

    True if the leader could make ``room`` private once more, on the database that accepted the loss.
    """
    world = history.world
    core = world.open(accepted)
    left = len(lines(world))
    try:
        world.set_visibility(room, "private", core, history.leading(room)[0])
    except CollaborationError:
        return False  # it has no leader, or it is a child and follows its parent
    finally:
        core.close()
    new = {entry["payload"]["room_id"] for entry in world.entries()[left:]}
    assert room in new
    core, result, _ = accept(world, older)
    assert not result["incomplete_ledger"]["applied_here"]
    public = {room for (room,) in rows(core, "SELECT room_id FROM rooms WHERE visibility = 'public'")}
    assert not public & new
    return True


def assert_a_later_hiding_counts(history, room, accepted, older):
    """The same for a hidden room: it is opened, and hidden again without one of its trusted accounts."""
    world = history.world
    core = world.open(accepted)
    pool = "SELECT owner_id FROM room_trusted_pool WHERE room_id = ? ORDER BY owner_id"
    try:
        account = history.leading(room)[0]
        others = [owner for (owner,) in rows(core, pool, room) if owner != world.owner[account]]
        session = world.session[account]

        def step(change, *rest):
            change(session, room, rows(core, "SELECT policy_revision FROM rooms WHERE room_id = ?", room)[0][0], *rest)

        step(core.disable_room_visible_to)
        step(core.update_trusted_pool_directly, [], others[:1])
        step(core.enable_room_visible_to)
        trusted = rows(core, pool, room)
    except CollaborationError:
        return False  # it has no leader, or trusts nobody else
    finally:
        core.close()
    core, result, _ = accept(world, older)
    assert not result["incomplete_ledger"]["applied_here"]
    assert (hidden_rooms(core) >= {room}, rows(core, pool, room)) == (True, trusted)
    return True


def hidden_rooms(core):
    return {room for (room,) in rows(core, "SELECT room_id FROM rooms WHERE visible_to_enabled = 1")}


def assert_held_rooms_stay_public(world, database):
    """The strict way, without the witness. A lost note proves that the older entries were applied.

    Returns the rooms that an entry which is left would have made private again.
    """
    witness(world).unlink()
    left = {entry["digest"] for entry in world.entries()}
    core = Collaboration(database, {}, clock=lambda: world.now)
    public = {room for (room,) in rows(core, "SELECT room_id FROM rooms WHERE visibility = 'public'")}
    held = {room for room, digest in rows(
        core, "SELECT room_id, digest FROM access_decisions WHERE room_id IN (SELECT room_id FROM rooms) "
        "AND access = 'room'",
    ) if digest not in left}
    hidden = hidden_rooms(core)
    core.close()
    core, result, _ = accept(world, database)
    assert not result["incomplete_ledger"]["applied_here"]
    after = {room for (room,) in rows(core, "SELECT room_id FROM rooms WHERE visibility = 'public'")}
    assert public & held <= after and hidden <= hidden_rooms(core)
    return public & held & {
        entry["payload"]["room_id"] for entry in world.entries() if entry["kind"] == "room_made_private"
    }


def decided(entry):
    return entry["payload"].get("access", entry["kind"])


def public_again(history, entries):
    """How many entries to lose so that a public room keeps an older ``room_made_private``, and the room."""
    public = {room for (room,) in history.rows("SELECT room_id FROM rooms WHERE visibility = 'public'")}
    made = {}
    for at, entry in enumerate(entries):
        if entry["kind"] == "room_made_private" and entry["payload"]["room_id"] in public:
            made.setdefault(entry["payload"]["room_id"], []).append(at)
    return min(((len(entries) - places[-1], room) for room, places in made.items() if len(places) > 1), default=(0, None))


def hidden_again(history, entries):
    """How many entries to lose so that a hidden room keeps only an older hiding, and the room."""
    hidden = {room for (room,) in history.rows(
        "SELECT room_id FROM rooms WHERE visible_to_enabled = 1 AND archived_at IS NULL"
    )}
    hidings = {}
    for at, entry in enumerate(entries):
        if entry["kind"] in ("visible_to_trusted", "visible_to_enabled") and entry["payload"]["room_id"] in hidden:
            hidings.setdefault(entry["payload"]["room_id"], []).append(at)
    return min(((len(entries) - places[-1], room) for room, places in hidings.items() if len(places) > 1), default=(0, None))


def test_a_proven_loss_changes_nothing_whatever_was_decided(first_world, tmp_path):
    """And an ordinary run afterwards undoes nothing: this database lacks no decision."""
    lost_kinds, proven, after_a_restore, stayed_public, went_on, hid_again = set(), 0, 0, 0, 0, 0
    for seed in range(7):
        path = tmp_path / str(seed)
        path.mkdir()
        history = Everything(first_world, path, seed)
        world, random = history.world, history.random
        backup = world.backup()
        for step in range(1, 91):
            history.step()
            if step % 30 == 10:
                backup = world.backup()
            if step % 30 == 20:
                history.restored(backup)
            if step % 10 != 9:
                continue
            whole, seen, entries = world.ledger.read_bytes(), witness(world).read_bytes(), world.entries()
            first, last = heads(world.db)[0], heads(world.db)[-1]
            again, room = public_again(history, entries)
            twice, hidden = hidden_again(history, entries)
            for count in {1, again, twice, random.choice([last - first, random.randint(1, max(1, last - first))])} - {0}:
                if first > last - count:
                    continue
                copy, strict, older = (world.backup() for _ in range(3))
                for each in (copy, strict, older):
                    with closing(sqlite3.connect(each)) as connection, connection:
                        connection.execute("DELETE FROM room_log")  # as in a busy room
                lose(world, count)
                if count in (again, twice) or random.random() < 0.1:
                    stayed_public += len(assert_held_rooms_stay_public(world, strict))
                    witness(world).write_bytes(seen)
                assert accept_unchanged(world, copy), (seed, step, count)
                before = access(copy)
                world.reconcile(copy)[0].close()
                assert access(copy) == before, (seed, step, count)
                if count == again:
                    went_on += assert_a_newer_entry_counts(history, room, copy, older)
                elif count == twice:
                    hid_again += assert_a_later_hiding_counts(history, hidden, copy, older)
                proven += 1
                after_a_restore += first > 0
                lost_kinds |= {decided(entry) for entry in entries[-count:]}
                world.ledger.write_bytes(whole)
                witness(world).write_bytes(seen)
        history.stop_reading()
    assert proven > 100 and after_a_restore > 50, (proven, after_a_restore)
    assert min(stayed_public, went_on, hid_again) > 5, (stayed_public, went_on, hid_again)
    assert lost_kinds == set(DECISIONS), set(DECISIONS) - lost_kinds


@pytest.mark.parametrize("restored", [False, True])
def test_a_member_who_came_back_stays_when_a_later_entry_is_lost(world, restored):
    """The entries that are left were applied too: a second replay would remove the member again."""
    room = world.public_room()
    if restored:  # its first own entry is not the first one of the ledger
        world.core.reset_account_password("bobby", NEWER)
        restore_and_serve(world)
        assert heads(world.db) == [1]
    for _ in range(2):
        world.core.join_room(world.agent, room)
        world.core.leave_room(world.agent, room)
    world.core.join_room(world.agent, room)
    with closing(sqlite3.connect(world.db)) as connection, connection:
        connection.execute("DELETE FROM room_log")  # a busy room has forgotten when they left
    world.core.owner_release_member_binding(world.session["alice"], world.lead_id, 1)
    before = access(world.db)
    lose(world)
    _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"] and access(world.db) == before
    world.reconcile(world.db)  # nor does an ordinary restore afterwards
    assert access(world.db) == before


@pytest.mark.parametrize("doubt", ["witness gone", "older database", "foreign entry"])
def test_without_the_proof_the_strict_way_is_taken(world, doubt):
    world.core.reset_account_password("bobby", NEWER)
    database = world.backup() if doubt == "older database" else world.db
    world.core.disable_account("bobby")
    kept_lines = lines(world)[:1]
    if doubt == "witness gone":
        witness(world).unlink()
    world.ledger.write_bytes(b"".join(kept_lines))
    if doubt == "foreign entry":
        ((deployment,),) = rows(world.core, "SELECT deployment_id FROM deployment_identity")
        ReconciliationLedger(world.ledger, deployment).append("account_disabled", {
            "owner_id": "x", "username": "x", "disabled_at": "2026-12-27T12:00:00Z",
        }, "now")
    core, result, said = accept(world, database)
    assert not result["incomplete_ledger"]["applied_here"] and len(said) == 1
    assert_all_access_ended(core)


# --- The loss is accepted: all access ends -----------------------------------------------------------


def retire(world, _):
    world.core.retire_member(world.session["bobby"], world.agent_id)


def disable(world, _):
    world.core.disable_account("bobby")


def leave(world, room):
    world.core.leave_room(world.agent, room["private"])


def revoke_list(world, room):
    world.core.revoke_room_visibility(world.session["alice"], room["hidden"], "carol")


def fence(world, room):
    ((membership,),) = rows(
        world.core, "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?",
        room["hidden"], world.agent_id,
    )
    world.core.remove_room_member(world.lead, room["hidden"], world.agent_id, membership)


# For every kind of entry, and every access that one can end: how it comes about.
DECISIONS = {
    "private_room_closed": lambda world, room: world.core.archive_room(world.lead, room["private"]),
    "account_disabled": disable,
    "membership_revoked": leave,
    "invitation_finalized": lambda world, room: world.core.revoke_room_invitation(
        world.lead, room["private"], room["invitation"]
    ),
    "visible_to_revoked": revoke_list,
    "visible_to_fenced": fence,
    "visible_to_enabled": lambda world, room: hide(world, room["public"]),
    "visible_to_trusted": lambda world, _: world.core.create_room(
        world.lead, "New", rules="R", protocol="P", visibility="private", visible_to=[]
    ),
    "room_made_private": lambda world, room: world.set_visibility(room["public"], "private"),
    "password": lambda world, _: world.core.reset_account_password("bobby", NEWER),
    "binding": lambda world, _: world.core.owner_release_member_binding(world.session["bobby"], world.agent_id, 1),
    "member": retire,
    **{name: lambda world, room, revoke=revoke: revoke(world.core, room["public"])
       for name, (_, revoke) in GRANTS.items()},
}


def test_every_kind_of_entry_has_a_case():
    assert set(DECISIONS) == {
        *(VALID_DECISION_KINDS - _ENDED_ACCESS.keys()), *(value for ends in _ENDED_ACCESS.values() for value in ends),
    }


@pytest.mark.parametrize("decision", DECISIONS)
def test_whatever_was_lost_nobody_keeps_access(world, decision):
    room = {
        "public": world.public_room(), "private": private_room(world, "Private"),
        "hidden": private_room(world, "Hidden"),
    }
    guest = world.enroll("bobby", "guest")[1]
    link = world.core.create_room_share(world.lead, room["private"], str(uuid4()))
    world.core.redeem_room_share(world.agent, room["private"], link["share_token"])
    world.core.join_room(world.agent, room["public"])
    link = world.core.create_room_share(world.lead, room["hidden"], str(uuid4()))
    world.core.redeem_room_share(world.agent, room["hidden"], link["share_token"])
    hide(world, room["hidden"])
    world.core.create_account("carol", OLD)  # on the list, but not inside
    world.core.grant_room_visibility_as_account(world.session["alice"], room["hidden"], "carol")
    room["invitation"] = world.core.invite_to_room(world.lead, room["private"], guest, "invite")["invitation_id"]
    for grant, _ in GRANTS.values():
        grant(world.core, room["public"])
    for each in ("public", "private", "hidden"):
        post(world, world.lead, room[each])
    backup, count = world.backup(), len(lines(world))
    DECISIONS[decision](world, room)
    written = [json.loads(line) for line in lines(world)[count:]]
    assert decision in {written[0]["kind"], written[0]["payload"].get("access")}
    lose(world, len(written))

    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.reconcile(backup)
    core, result, said = accept(world, backup)
    assert not result["incomplete_ledger"]["applied_here"] and "DEADLINE" in said[0]
    assert_all_access_ended(core)
    named = {item["name"]: item for item in result["rooms_to_check"]}
    assert named.keys() == {"Open", "Private", "Hidden"}
    assert {name: item["visibility"] for name, item in named.items()} == {
        "Open": "public", "Private": "private", "Hidden": "private",
    }
    for name, item in named.items():  # the visibility alone does not tell a hidden room from a private one
        assert item["visible_to_enabled"] is (name == "Hidden")
        assert item["accounts"] == ["alice"] and item["needs_leader"] and item["closes_at"]
    assert all(kept(core, room[each]) for each in ("public", "private", "hidden"))
    for each in ("private", "hidden"):  # who is trusted stays inside, everybody else is out
        assert rows(core, "SELECT member_id FROM room_members WHERE room_id = ?", room[each]) == [(world.lead_id,)]
    assert rows(core, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", room["hidden"]) == [(1,)]

    core.close()
    world.db = backup  # it is used, and later decisions work
    world.core = world.open()
    world.core.reset_account_password("alice", NEWER)
    world.session["alice"] = World.sign_in(world.core, "alice", NEWER)
    hide(world, room["public"])
    world.open()


@pytest.mark.parametrize("back", [0, 22, None])
def test_a_private_room_keeps_its_content_if_somebody_comes_back_in_time(world, back):
    """Two days after the backup; the clocks of the backup would close the rooms at once."""
    rooms = {"private": private_room(world, "Private"), "hidden": private_room(world, "Hidden")}
    hide(world, rooms["hidden"])
    for room in rooms.values():
        post(world, world.lead, room)
    maintain(world.core)
    world.now += timedelta(minutes=5)
    maintain(world.core)  # the leader was away: the backup holds an old deadline
    backup = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    world.now += timedelta(days=2)
    core, _, _ = accept(world, backup)
    core.close()
    world.db, world.core = backup, None
    world.core = core = world.open()
    token = None
    for hour in range(0, 77, 11):
        if hour == back:
            core.reset_account_password("alice", NEWER)
            session = World.sign_in(core, "alice", NEWER)
            token = token_urlsafe(32)
            core.bind_member(
                session, world.lead_id, harness_instance_id="h", session_key="again", member_token=token
            )
            for room in rooms.values():
                core.recover_room_leadership(session, room, world.lead_id)
        if token is not None:
            core.record_leadership_heartbeat(token)
            for room in rooms.values():
                core.read_board(token, room)
                core.confirm_board(token, room, 1)
                core.send_message(token, room, f"{room}-{hour}", "at work")
        maintain(core)
        world.now += timedelta(hours=11)
    for room in rooms.values():
        assert bool(kept(core, room)) == (back is not None)
        assert closed(core, room) == (None if back is not None else "trusted_leadership_lost")


def test_a_linked_room_gets_its_five_hours(world):
    parent = private_room(world, "Parent")
    child = child_of(world, parent, "private")
    backup = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    world.now += timedelta(days=2)
    core, result, _ = accept(world, backup)
    maintain(core)
    assert closed(core, child) is None
    (item,) = (item for item in result["rooms_to_check"] if item["room_id"] == child)
    assert item["parent_room_id"] == parent
    assert item["closes_at"].startswith((world.now + timedelta(hours=5)).strftime("%Y-%m-%dT%H:%M"))


@pytest.mark.parametrize("proven", [True, False])
def test_a_lost_entry_that_hid_a_room_leaves_it_hidden(world, proven):
    room = private_room(world, "Hidden")
    world.core.reset_account_password("bobby", NEWER)
    hide(world, room)
    if not proven:
        witness(world).unlink()
    lose(world)
    _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"] is proven
    world.core = world.open()
    assert rows(world.core, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", room) == [(1,)]
    world.core.reset_account_password("alice", NEWER)
    session = World.sign_in(world.core, "alice", NEWER)
    world.core.grant_room_visibility_as_account(session, room, "bobby")
    world.core.revoke_room_visibility(session, room, "bobby")
    core, _ = world.reconcile(world.backup())
    assert rows(core, "SELECT owner_id FROM room_visible_to WHERE room_id = ?", room) == [(world.owner["alice"],)]


def test_a_lost_ledger_with_no_copy_goes_on_from_an_empty_one(world):
    hide(world, private_room(world, "Hidden"))
    world.ledger.write_bytes(b"")
    accept(world, world.db)
    world.core = world.open()
    backup = world.backup()
    world.reconcile(backup)  # a hidden room and an empty ledger, but the loss was accepted
    world.core.disable_account("bobby")
    world.reconcile(backup)
    lose(world)
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.open()


@pytest.mark.parametrize("disabled", [True, False])
def test_a_room_that_was_public_again_keeps_its_history(world, disabled):
    """The latest entry about the room is lost, and an older one that this database applied is left."""
    room = world.public_room()
    world.core.join_room(world.agent, room)
    post(world, world.lead, room)
    for _ in range(2):
        world.set_visibility(room, "private")
        world.set_visibility(room, "public")
    child = child_of(world, room, "public")
    post(world, world.lead, child)
    if disabled:
        world.core.disable_account("alice")
    entries = [entry["payload"].get("room_id") for entry in world.entries()]
    lose(world, len(entries) - 1)
    witness(world).unlink()
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    public = {item["room_id"] for item in result["rooms_to_check"] if item["visibility"] == "public"}
    assert public == {room, child}
    for _ in range(80):
        maintain(core)
        world.now += timedelta(hours=1)
    assert kept(core, room) and kept(core, child)


def test_a_room_made_private_after_an_accepted_loss_is_private(world):
    """The lost entry about it that a backup noted is not the latest one: the ledger went on."""
    world.core.reset_account_password("bobby", NEWER)
    room = world.public_room()
    world.set_visibility(room, "private")
    world.set_visibility(room, "public")
    backup = world.backup()
    lose(world)
    _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"]
    world.core = world.open()
    world.set_visibility(room, "private")
    visibility = "SELECT visibility FROM rooms WHERE room_id = ?"

    core, result, _ = accept(world, backup)
    assert not result["incomplete_ledger"]["applied_here"]
    assert rows(core, visibility, room) == [("private",)]
    core, _ = world.reconcile(backup)  # nor does an ordinary run afterwards open it
    assert rows(core, visibility, room) == [("private",)]


def test_without_a_common_head_the_older_entries_are_applied(world):
    """Nothing shows whether the entry that is left is older than the one that was lost."""
    room = world.public_room()
    for _ in range(2):
        world.set_visibility(room, "private")
        world.set_visibility(room, "public")
    restore_and_serve(world)
    assert heads(world.db) == [2]
    lose(world)
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    assert rows(core, "SELECT visibility FROM rooms WHERE room_id = ?", room) == [("private",)]


def step(world, change, room, *rest, who="alice"):
    """A change of the visibility or of the trusted accounts, by the account of the leader."""
    ((revision,),) = rows(world.core, "SELECT policy_revision FROM rooms WHERE room_id = ?", room)
    change(world.session[who], room, revision, *rest)


def hidden_twice(world):
    """Hidden, opened, and hidden again when bobby is trusted too."""
    room = private_room(world, "Twice")
    hide(world, room)
    step(world, world.core.disable_room_visible_to, room)
    trust(world, room, add=["bobby"])
    hide(world, room)
    return room


@pytest.mark.parametrize("proven", [True, False])
def test_a_room_that_was_hidden_twice_stays_hidden_when_the_second_time_is_lost(world, proven):
    """Its earlier entry is no later hiding, neither in this run nor in an ordinary one afterwards."""
    room = hidden_twice(world)
    lose(world)
    before = access(world.db)
    if proven:
        assert accept_unchanged(world, world.db)
        world.reconcile(world.db)
        assert access(world.db) == before
        return
    witness(world).unlink()
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    assert hidden_rooms(core) == {room} and room in {item["room_id"] for item in result["rooms_to_check"]}
    accounts = {world.owner["alice"], world.owner["bobby"]}
    assert {row[0] for row in rows(core, "SELECT owner_id FROM room_visible_to WHERE room_id = ?", room)} == accounts
    core, _ = world.reconcile(world.db)
    assert {row[0] for row in rows(core, "SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", room)} == accounts


@pytest.mark.parametrize("times", [1, 2])
def test_a_hiding_after_an_accepted_loss_replaces_the_lost_one(world, times):
    """It cannot name the lost one, because the deployment has forgotten it.

    If that was the only hiding, the new entry has no ``replaces``, and the number of the lost one.
    """
    if times == 2:
        room = hidden_twice(world)
    else:
        room = private_room(world, "Once")
        trust(world, room, add=["bobby"])
        hide(world, room)
    backup = world.backup()
    lose(world)
    accept(world, world.db)
    world.core = world.open()
    step(world, world.core.disable_room_visible_to, room)
    trust(world, room, remove=["bobby"])
    hide(world, room)
    assert ("replaces" in world.entries()[-1]["payload"]) is (times == 2)
    core, result, _ = accept(world, backup)
    assert not result["incomplete_ledger"]["applied_here"]
    assert hidden_rooms(core) == {room}
    for table in ("room_visible_to", "room_trusted_pool"):
        assert rows(core, f"SELECT owner_id FROM {table} WHERE room_id = ?", room) == [(world.owner["alice"],)]


def test_a_room_that_was_open_again_stays_open_when_a_later_hiding_is_lost(world):
    """Nothing shows it, so the answer names the room."""
    room = private_room(world, "Open again")
    hide(world, room)
    step(world, world.core.disable_room_visible_to, room)
    backup = world.backup()
    hide(world, room)
    lose(world)
    core, result, _ = accept(world, backup)
    assert not result["incomplete_ledger"]["applied_here"]
    assert hidden_rooms(core) == set() and [item["room_id"] for item in result["rooms_to_check"]] == [room]


@pytest.mark.parametrize("proven", [True, False])
def test_a_hiding_that_failed_never_counts_for_the_lost_one(world, monkeypatch, proven):
    """It is older than the lost one, and names a trusted account less."""
    room = private_room(world, "Failed")
    hide(world, room)
    step(world, world.core.disable_room_visible_to, room)
    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        def stop(*_):
            raise RuntimeError
        patch.setattr(Collaboration, "_note_visibility_decision", stop)
        hide(world, room)
    trust(world, room, add=["bobby"])
    hide(world, room)
    assert [entry["kind"] for entry in world.entries()] == ["visible_to_enabled"] * 3
    lose(world)
    if not proven:
        witness(world).unlink()
    _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"] is proven
    core, _ = world.reconcile(world.db)
    pool = rows(core, "SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", room)
    assert {owner for (owner,) in pool} == {world.owner["alice"], world.owner["bobby"]}


@pytest.mark.parametrize("opened", [True, False])
def test_a_hiding_that_this_database_lacks_counts_as_without_the_loss(world, opened):
    """The backup was served without reconcile-restore, and hid the room itself afterwards."""
    room = private_room(world, "Lacks one")
    trust(world, room, add=["bobby"])
    backup = world.backup()
    trust(world, room, remove=["bobby"])
    hide(world, room)
    serve(world, backup)
    hide(world, room)
    if opened:
        step(world, world.core.disable_room_visible_to, room)

    def restored(database):
        core = Collaboration(database, {}, clock=lambda: world.now)
        checks = core.reconcile_restored_database(ledger_path=world.ledger, require_ledger=True)
        return hidden_rooms(core), {
            owner for (owner,) in rows(core, "SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", room)
        }, checks["hidden_rooms_to_check"]

    without_the_loss = restored(world.backup())
    lose(world)
    assert accept_unchanged(world, world.db)
    alice, bobby = world.owner["alice"], world.owner["bobby"]
    # Over the open room it is applied. Over the hidden one it is older than what that room holds.
    assert restored(world.db) == without_the_loss == (
        ({room}, {alice}, [room]) if opened else ({room}, {alice, bobby}, [])
    )


def test_a_later_hiding_counts_when_the_loss_is_not_about_that_room(world):
    """The room is hidden in the backup too, but its own hiding is still in the ledger."""
    room = private_room(world, "Not lost")
    trust(world, room, add=["bobby"])
    hide(world, room)
    backup = world.backup()
    step(world, world.core.disable_room_visible_to, room)
    trust(world, room, remove=["bobby"])
    hide(world, room)
    serve(world, backup)
    hide(world, other := private_room(world, "Lost"))
    lose(world)
    assert accept_unchanged(world, world.db)
    core, _ = world.reconcile(world.db)
    assert hidden_rooms(core) == {room, other}
    assert rows(core, "SELECT owner_id FROM room_trusted_pool WHERE room_id = ?", room) == [(world.owner["alice"],)]


def test_only_a_hidden_room_needs_a_ledger_for_a_restore_without_one(world):
    """The refusal speaks of a hidden room, so it is not for a database that notes other decisions."""
    world.core.reset_account_password("bobby", NEWER)
    core = Collaboration(world.backup(), {}, clock=lambda: world.now)
    assert core.has_recorded_access_decisions()
    assert core.reconcile_restored_database()["ledger_entries_applied"] == 0
    room = private_room(world, "Open again")
    hide(world, room)
    step(world, world.core.disable_room_visible_to, room)
    core = Collaboration(world.backup(), {}, clock=lambda: world.now)
    with pytest.raises(ReconciliationLedgerError, match="hidden before"):
        core.reconcile_restored_database()


def test_a_removal_after_an_accepted_loss_holds_in_a_room_whose_hiding_is_lost(world):
    """The note that the room was hidden is gone. A backup from the hidden time lists the account."""
    room = private_room(world, "Hidden once")
    world.core.invite_to_room(world.lead, room, world.agent_id, str(uuid4()))
    world.core.join_room(world.agent, room)
    hide(world, room)
    lose(world)
    accept(world, world.db)
    world.core = world.open()
    assert rows(world.core, "SELECT COUNT(*) FROM room_visible_to WHERE room_id = ?", room) == [(2,)]
    backup = world.backup()
    step(world, world.core.disable_room_visible_to, room)
    ((membership,),) = rows(
        world.core, "SELECT membership_id FROM room_members WHERE room_id = ? AND member_id = ?", room, world.agent_id
    )
    world.core.remove_room_member(world.lead, room, world.agent_id, membership)
    core, _ = world.reconcile(backup)
    assert hidden_rooms(core) == {room}
    with pytest.raises(CollaborationError):
        core.join_room(world.agent, room)


def test_a_backup_from_before_an_accepted_loss_is_told_of_it(world):
    """Its own head is still there; only the witness remembers the entry that was lost."""
    world.core.reset_account_password("bobby", NEWER)
    backup = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    accept(world, world.db)
    world.open()
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.reconcile(backup)


@pytest.mark.parametrize("what", ["binding", *GRANTS])
def test_what_was_given_again_ends_the_strict_way(world, what):
    """No older entry is replayed for it, and it ends all the same."""
    room = world.public_room()
    for _ in range(2):
        if what in GRANTS:
            give_again(world, what, room)
        end(world, what, room)
        give_again(world, what, room)
    lose(world)
    witness(world).unlink()
    core, result, _ = accept(world, world.db)
    assert not result["incomplete_ledger"]["applied_here"]
    assert_all_access_ended(core)


# --- The commands --------------------------------------------------------------------------------------


def command(*args):
    """The command in this process; one test starts a real one."""
    out, error = io.StringIO(), io.StringIO()
    with pytest.MonkeyPatch.context() as patch, redirect_stdout(out), redirect_stderr(error):
        patch.setattr(sys, "argv", ["teamup-server", *map(str, args)])
        try:
            server_main.main()
            code = 0
        except SystemExit as stop:
            code = stop.code or 0
    return code, out.getvalue(), error.getvalue()


def command_process(*args):
    result = subprocess.run(
        [sys.executable, "-m", "teamup_server.main", *map(str, args)],
        env=server_env(), capture_output=True, check=False, text=True, timeout=PROCESS_START_TIMEOUT,
    )
    return result.returncode, result.stdout, result.stderr


def test_the_command_accepts_a_loss_once_and_says_what_it_does(world):
    world.core.reset_account_password("bobby", NEWER)
    backup = world.backup()
    world.core.disable_account("bobby")
    world.core.close()
    run = ("reconcile-restore", "--db", backup, "--ledger", world.ledger)
    code, _, error = command(*run, "--accept-incomplete-ledger")
    assert code == 2 and "the ledger is complete" in error, error

    whole = lose(world)
    torn = whole[world.ledger.stat().st_size:][:40]
    world.ledger.write_bytes(world.ledger.read_bytes() + torn)
    repair = ("repair-ledger", "--db", world.db, "--ledger", world.ledger)
    code, _, error = command(*repair)
    assert code == 2 and "A ledger that is lost for good" in error, error
    code, _, error = command_process(*run, "--accept-incomplete-ledger")
    assert code == 0, error
    assert error.index("This command now ends all passwords") < error.index("All access was ended")
    assert "TEAMUP_ENROLLMENT_KEYS" in error and "unfinished last line" in error
    assert world.ledger.read_bytes() == lines(world)[0]
    (saved,) = world.path.glob("ledger.jsonl.removed-*")
    assert saved.read_bytes() == torn

    code, out, error = command(*run)  # from now on it is an ordinary ledger
    assert code == 0, error
    assert "incomplete_ledger" not in json.loads(out)


def test_a_later_restore_knows_that_an_empty_ledger_was_accepted(world):
    """The ordinary warning asks to restore the backup again, which would undo the acceptance."""
    world.core.disable_account("bobby")
    world.core.close()
    run = ("reconcile-restore", "--db", world.db, "--ledger", world.ledger)
    lose(world)
    code, _, error = command(*run, "--accept-incomplete-ledger")
    assert code == 0, error
    code, out, error = command(*run)
    assert code == 0, error
    assert json.loads(out)["empty_ledger_accepted"] is True
    assert "Do not restore the backup again" in error and "find it and restore" not in error
    assert "the ledger has been lost again" in error
    untouched = World(create_private_directory(world.path / "other"))
    untouched.ledger.touch()
    untouched.core.close()
    code, out, error = command("reconcile-restore", "--db", untouched.db, "--ledger", untouched.ledger)
    assert code == 0, error
    assert "empty_ledger_accepted" not in json.loads(out) and "find it and restore" in error


def test_the_server_says_once_what_it_recorded(world, caplog):
    world.core.disable_account("bobby")
    as_before_this_release(world)
    said = f"Recorded the reconciliation ledger {world.ledger}: 1 entry"
    for expected in (True, False):
        caplog.clear()
        with (
            caplog.at_level("INFO", "uvicorn.error"),  # as uvicorn sets it, in a real Server
            TestClient(create_app(world.db, {}, reconciliation_ledger_path=world.ledger)),
        ):
            pass
        assert (said in caplog.text) is expected


def test_a_folder_that_is_not_private_names_the_witness_too(world, monkeypatch):
    def refuse(_):
        raise PrivatePathError("acl_not_private")

    monkeypatch.setattr(ledger_repair, "require_windows_private", refuse)
    link = world.path / "link"
    try:
        link.symlink_to(world.ledger)
    except OSError:  # Windows allows links only to some accounts
        link = world.ledger
    for named in (world.ledger, link):  # a link has no witness beside it
        with pytest.raises(ValueError) as refused:
            ledger_repair.require_private_folder(named)
        assert f"Move the ledger {world.ledger.resolve()} and its witness ledger.jsonl.head together" in str(
            refused.value
        )


def test_a_torn_line_alone_is_no_loss(world):
    world.core.disable_account("bobby")
    world.ledger.write_bytes(world.ledger.read_bytes() + b'{"part')
    before = world.ledger.read_bytes()
    with pytest.raises(ReconciliationLedgerError, match="repair-ledger"):
        accept(world, world.db)
    assert world.ledger.read_bytes() == before


def test_a_last_record_without_its_newline_counts(world):
    world.core.reset_account_password("bobby", NEWER)
    world.core.disable_account("bobby")
    world.core.reset_account_password("alice", NEWER)
    lose(world)
    world.ledger.write_bytes(world.ledger.read_bytes()[:-1])
    _, result, _ = accept(world, world.db)
    assert result["incomplete_ledger"]["applied_here"] and len(lines(world)) == 2
    world.open()


def test_a_refused_run_changes_nothing(world, monkeypatch):
    """Stopped before the commit: the refusal stays as it was."""
    backup = world.backup()
    world.core.disable_account("bobby")
    lose(world)
    before = access(backup)

    def stop(*_, **__):
        raise RuntimeError

    with monkeypatch.context() as patch, pytest.raises(RuntimeError):
        patch.setattr(Collaboration, "_record_loss", stop)
        accept(world, backup)
    assert access(backup) == before
    with pytest.raises(ReconciliationLedgerError, match=INCOMPLETE):
        world.reconcile(backup)
