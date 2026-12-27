"""Every operation that ends access is in the reconciliation ledger, or is a stated exception (#821).

Nobody has to remember this test. It reads the schema of a new database and all SQL in the
core. A new table or column has to be classified here. A statement that can end access has to
be in a function that records a fitting ledger kind, or whose callers all do. Anything else
fails until it is recorded or listed under ``EXCEPTIONS`` with what a restore does to it
(docs/modules/server-backup.md#what-a-restore-undoes-821).
"""

import ast
import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
import teamup_core
from teamup_core.collaboration import Collaboration
from teamup_core.reconciliation_ledger import VALID_DECISION_KINDS

SOURCES = sorted(Path(teamup_core.__file__).parent.glob("**/*.py"))

DISABLED, ACCOUNT, MEMBER = "account_disabled", "account_access_ended", "member_access_ended"
HIDDEN = {"visible_to_enabled", "visible_to_revoked", "visible_to_fenced"}
CLOSED = "private_room_closed"

# For each table that decides about access: the ledger kinds that keep the end of it, by the
# column whose change can end it. "-" stands for removing a row, "+" for adding one.
ENDS = {
    "accounts": {"-": {DISABLED}, "disabled": {DISABLED}, "password_digest": {ACCOUNT}, "owner_id": {DISABLED}},
    "account_sessions": {"-": {DISABLED, ACCOUNT}, "expires_at": {DISABLED, ACCOUNT}, "owner_id": {DISABLED}},
    "account_session_renewals": {"-": {DISABLED, ACCOUNT}, "secret_digest": {ACCOUNT}},
    "account_admin_grants": {"-": {ACCOUNT}, "owner_id": {ACCOUNT}},
    "server_deploy_grants": {"-": {ACCOUNT}, "owner_id": {ACCOUNT}},
    "operator_grants": {"-": {ACCOUNT}, "owner_id": {ACCOUNT}, "scope": {ACCOUNT}, "room_id": {ACCOUNT}},
    "operator_maintenance_grants": {"-": {ACCOUNT}, "owner_id": {ACCOUNT}, "scope": {ACCOUNT}},
    "members": {"-": {MEMBER}, "token_digest": {MEMBER, DISABLED}, "retired": {MEMBER}, "owner_id": {MEMBER}},
    "member_bindings": {"-": {MEMBER, DISABLED}, "bound": {MEMBER}},
    "room_members": {
        "-": {"membership_revoked", MEMBER, DISABLED, *HIDDEN},
        "member_id": {"membership_revoked"}, "membership_id": {"membership_revoked"},
    },
    "retired_room_access": {"-": {CLOSED}, "through_message_id": {CLOSED}, "after_message_id": {CLOSED}},
    "rooms": {
        # The closure of a public room has no entry: a stated exception that SQL cannot show.
        "-": {CLOSED}, "visibility": {"room_made_private", "visible_to_enabled"}, "visible_to_enabled": {"visible_to_enabled"},
        "archived_at": {CLOSED}, "production_expires_us": {CLOSED}, "purged_at": {CLOSED},
    },
    "room_trusted_pool": {"-": {DISABLED}, "owner_id": {DISABLED}},
    "room_visible_to": {"-": {"visible_to_revoked", DISABLED}, "owner_id": {"visible_to_revoked"}},
    "room_visible_to_fences": {"+": {"visible_to_fenced", "visible_to_enabled"}},
    "room_invitations": {
        "-": {"invitation_finalized"},
        "status": {"invitation_finalized", CLOSED, MEMBER, DISABLED, *HIDDEN},
        "invitee_member_id": {"invitation_finalized"}, "expires_us": {"invitation_finalized"},
    },
    "revoked_accounts": {"+": {DISABLED}},
    "revoked_session_digests": {"+": {DISABLED}},
    "displaced_member_tokens": {"+": {MEMBER}},
}

# Columns of the tables above that end nobody's access.
HARMLESS = {
    "accounts": {"username"},
    "account_sessions": {"token_digest", "purpose"},
    "account_session_renewals": {"token_digest"},
    "members": {"member_id", "harness_instance_id", "session_key", "role_description", "description"},
    "member_bindings": {
        "member_id", "binding_pinned", "binding_epoch", "wake_connected", "cooldown_until_us", "updated_at",
    },
    "room_members": {"room_id", "joined_after", "read_board_version", "acked_board_version", "responsibility"},
    "retired_room_access": {"member_id", "room_id"},
    "rooms": {
        "room_id", "name", "version", "rules", "protocol", "history_policy", "expired_through_message_id",
        "creator_member_id", "last_chat_at", "archive_reason", "archive_roster", "policy_revision",
        "leadership_grace_deadline_us", "frozen_trusted_pool", "revived_into_room_id", "retention_choice",
        "retention_approved_by_owner_id", "retention_policy_digest", "retention_destination",
        "frozen_visible_to",
    },
    "room_trusted_pool": {"room_id", "added_at", "added_by_owner_id"},
    "room_visible_to": {"room_id", "granted_at", "granted_by_owner_id", "granted_by_member_id", "source"},
    "room_visible_to_fences": {"room_id", "owner_id", "fenced_at_us"},
    "room_invitations": {
        "invitation_id", "room_id", "issuer_member_id", "client_request_id", "token_digest", "created_at",
        "resolved_at", "revoked_by_member_id",
    },
    "revoked_accounts": {"owner_id", "username_digest", "revoked_at"},
    "revoked_session_digests": {"token_digest", "purpose", "revoked_at"},
    "displaced_member_tokens": {
        "token_digest", "member_id", "binding_epoch", "kind", "previous_harness", "previous_session_key",
        "displaced_by_harness", "displaced_by_session_key", "at", "cooldown_until_us",
    },
}

# Tables that say nothing about who has access.
OTHER_TABLES = {
    "access_decisions", "child_rooms", "deployment_identity", "dms", "id_counters", "inbox_events",
    "leadership_heartbeats", "liveness_alert_deliveries", "liveness_alert_marks", "liveness_alerts",
    "liveness_idle", "liveness_memberships", "log_access_audit", "member_joined_events", "messages",
    "private_retention_approvals", "private_room_archives", "reconciliation_attestations", "room_activity",
    "room_change_heads", "room_change_transaction", "room_changes", "room_command_receipts",
    "room_command_secret", "room_control_notices", "room_departures", "room_invitation_requests",
    "room_leadership", "room_log", "room_membership_revisions", "room_message_additional_mentions",
    "room_pool_proposals", "room_system_lines", "room_task_schema", "room_visible_to_decisions",
    "server_sync_metadata", "sqlite_sequence", "task_addressees", "task_assignments", "task_events",
    "task_origins", "task_outcomes", "task_participants", "task_reminders", "task_retries", "tasks",
    "transcript_access_audit", "wake_batch_slots",
    # A restore ends every share that nobody has claimed, so no revoked one comes back.
    "room_shares", "room_share_fences", "room_share_owner_fences",
}

# (function, table, change): why no entry is needed, or what a restore undoes.
EXCEPTIONS = {
    ("update_room_visibility", "room_invitations", "status"):
        "A room made public: the restored room is private, its invitations are pending again.",
    ("confirm_trusted_pool_change", "room_trusted_pool", "-"):
        "Known gap: an account removed from the trusted accounts is trusted again.",
    ("update_trusted_pool_directly", "room_trusted_pool", "-"):
        "Known gap: an account removed from the trusted accounts is trusted again.",
    ("renew_account_session", "account_sessions", "expires_at"): "It only prolongs a live session.",
    ("module level", "room_members", "membership_id"): "A migration that gives every membership an ID.",
    ("_revive_private_room_tx", "room_visible_to_fences", "+"): "The successor room is new.",
    ("_revive_private_room_tx", "rooms", "visible_to_enabled"): "The successor room is new.",
    ("_purge_private_room_batch", "rooms", "production_expires_us"):
        "The closure is recorded with its deadline, so the restore purges the room again.",
    ("_purge_private_room_batch", "rooms", "purged_at"): "As above.",
    ("_purge_private_room_batch", "?", "-"): "As above.",
    ("_purge_account_record", "?", "-"): "It records account_disabled, which ends everything of the account.",
}
# What this ends comes from the ledger, or ends with every restore.
REPLAY = "reconcile_restored_database"


def _statements(sql):
    """The (table, change) pairs of one SQL text; a table or column named at run time is "?"."""
    word = r"(\w+|\?)"
    for table in re.findall(rf"\bDELETE\s+FROM\s+{word}", sql):
        yield table, "-"
    for replace, table in re.findall(rf"\b(REPLACE\s+|INSERT\s+(?:OR\s+\w+\s+)?)INTO\s+{word}", sql):
        yield table, "+"
        if "REPLACE" in replace:
            yield table, "-"
    flat, before = sql, None
    while flat != before:  # A subquery has a WHERE of its own.
        flat, before = re.sub(r"\([^()]*\)", " ", flat), flat
    updates = re.findall(
        rf"\bUPDATE\s+(?:OR\s+\w+\s+)?{word}(?:\s+AS\s+\w+)?\s+SET\b(.*?)(?=\bWHERE\b|\bRETURNING\b|;|\Z)",
        flat, re.DOTALL,
    ) + re.findall(
        rf"\bINTO\s+{word}\b(?:(?!\bINTO\b).)*?\bDO\s+UPDATE\s+SET\b(.*?)(?=\bWHERE\b|\bRETURNING\b|;|\Z)",
        flat, re.DOTALL,
    )
    for table, assignments in updates:
        for column in re.findall(rf"(?:^|,)\s*{word}\s*=", assignments):
            yield table, column


def _text(node):
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "?" for part in node.values)
    return node.value


class Code:
    """Which function changes what, records which ledger kinds, and is used by whom."""

    def __init__(self, texts):
        self.changes, self.kinds, self.uses = {}, {}, {}
        for text in texts:
            self._read(ast.parse(text), "module level")
        self.kinds_of = {name: self._recorded(name, set()) for name in self.uses}

    def _read(self, node, owner):
        for child in ast.iter_child_nodes(node):
            name = owner
            if owner == "module level" and isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name  # A function inside a function belongs to the outer one.
            changes = self.changes.setdefault(name, set())
            kinds, uses = self.kinds.setdefault(name, set()), self.uses.setdefault(name, set())
            if isinstance(child, ast.JoinedStr) or (
                isinstance(child, ast.Constant) and isinstance(child.value, str)
            ):
                changes.update(_statements(_text(child)))
                if isinstance(child, ast.JoinedStr):
                    for part in child.values:
                        if isinstance(part, ast.FormattedValue):
                            self._read(part, name)
                continue
            if isinstance(child, ast.Attribute):
                uses.add(child.attr)
            elif isinstance(child, ast.Name):
                uses.add(child.id)
            elif isinstance(child, ast.Call):
                called = getattr(child.func, "attr", getattr(child.func, "id", ""))
                if called.startswith("_record"):
                    kinds.update(
                        each.value for each in child.args
                        if isinstance(each, ast.Constant) and each.value in VALID_DECISION_KINDS
                    )
            self._read(child, name)

    def _recorded(self, name, seen):
        """The kinds a function writes itself or through helpers named ``_record…``."""
        if name in seen:
            return set()
        seen.add(name)
        return self.kinds[name].union(*(
            self._recorded(used, seen) for used in self.uses[name]
            if used.startswith("_record") and used in self.uses
        ))

    def unrecorded(self, exceptions):
        """Where a change ends that no function on the way recorded, as (function, table, change)."""
        found, used = set(), set()
        for function, changes in self.changes.items():
            for table, change in changes:
                if table == "?" or change == "?" and table in ENDS:
                    kinds = set()
                elif change in ENDS.get(table, ()):
                    kinds = ENDS[table][change]
                else:
                    continue
                self._follow(function, (table, change), kinds, exceptions, found, used, set())
        return found, set(exceptions) - used

    def _follow(self, function, what, kinds, exceptions, found, used, seen):
        if function in seen or function == REPLAY or self.kinds_of[function] & kinds:
            return
        seen.add(function)
        if (function, *what) in exceptions:
            used.add((function, *what))
            return
        callers = [name for name, uses in self.uses.items() if function in uses and name != function]
        if not callers:
            found.add((function, *what))
        for caller in callers:
            self._follow(caller, what, kinds, exceptions, found, used, seen)


@pytest.fixture(scope="module")
def sources():
    return [path.read_text(encoding="utf-8") for path in SOURCES]


def test_every_table_and_column_is_classified(tmp_path):
    database = tmp_path / "teamup.db"
    Collaboration(database, {}).close()
    with closing(sqlite3.connect(database)) as connection:
        schema = {
            table: {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            for (table,) in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
    assert set(schema) == set(ENDS) | OTHER_TABLES, "classify the new table: can a change of it end access?"
    assert not set(ENDS) & OTHER_TABLES
    for table, ends in ENDS.items():
        assert schema[table] == (set(ends) - {"-", "+"}) | HARMLESS.get(table, set()), table
        assert set().union(*ends.values()) <= VALID_DECISION_KINDS


def test_every_operation_that_ends_access_is_recorded_or_an_exception(sources):
    found, unused = Code(sources).unrecorded(EXCEPTIONS)
    assert not found, (
        "These end access, but no ledger entry keeps that after a restore. Record them, or list them "
        f"here and in server-backup.md: {sorted(found)}"
    )
    assert not unused, f"These exceptions are no longer needed: {sorted(unused)}"


@pytest.mark.parametrize("record", [
    'self._record_account_access(connection, owner, "password")',
    'self._record_account_access(connection, account["owner_id"], "password")',
    "self._record_account_access(connection, owner_id, access, room_id)",
    "self._record_binding_ended(connection, member_id, epoch)",
    "self._record_binding_ended(connection, member_id, new_epoch)",
    '''self._record_access_ended(
            connection, "member_access_ended", {"member_id": member_id, "access": "member"}
        )''',
    '''self._record_access_ended(
                    connection, "room_made_private",
                    {"room_id": room_id, "policy_revision": new_revision},
                )''',
])
def test_a_record_that_is_taken_out_is_noticed(sources, record):
    assert sum(text.count(record) for text in sources) == 1
    found, _ = Code([text.replace(record, "pass") for text in sources]).unrecorded(EXCEPTIONS)
    assert found


@pytest.mark.parametrize("body, noticed", [
    ('connection.execute("DELETE FROM operator_grants WHERE owner_id = ?", (owner,))', True),
    ('connection.execute(f"DELETE FROM {name} WHERE owner_id = ?", (owner,))', True),
    ('connection.execute("UPDATE rooms SET name = (SELECT 1 WHERE 1), visibility = ?", (new,))', True),
    ('self._end_grant(connection, owner, "console_read")', True),
    ('self._end_grant(connection, owner, "logs_read")\n    self._record_ledger("private_room_closed", {}, now)', True),
    ('self._revoke_grant(connection, owner, "console_read")', False),
    ('connection.execute("UPDATE rooms SET name = ?", (new,))', False),
    ('connection.execute("INSERT INTO operator_grants (owner_id) VALUES (?)", (owner,))', False),
])
def test_a_new_operation_that_ends_access_is_noticed(sources, body, noticed):
    operation = f"def brand_new_operation(self, connection, owner, name, new, now):\n    {body}\n"
    found, _ = Code([*sources, operation]).unrecorded(EXCEPTIONS)
    assert {function for function, *_ in found} == ({"brand_new_operation"} if noticed else set())
