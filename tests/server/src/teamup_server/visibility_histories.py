"""Seeded random histories of one room that is hidden, opened and hidden again.

After every step the database is copied, and at the end each copy is restored with the final
ledger. There is no model of the room: a restored database is judged by what the ledger, the
copy and the live Server say (docs/modules/room-visibility.md#a-room-that-was-opened-and-hidden-again).
A few seeds run on every pull request and many every week (NP-32).
"""

from __future__ import annotations

import json
import random
import shutil
import sqlite3
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import dataclass, field
from functools import partial
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from teamup_server.collaboration import Collaboration, CollaborationError

from tests.server.src.teamup_server.test_room_visibility_conversion_restore import (
    Deployment,
    names,
    rows,
)

ACCOUNTS = ("alice", "bobby", "carol", "dave", "erin")


@dataclass
class Copy:
    """The database after one step, and how many ledger entries there were then."""

    path: Path
    ledger_length: int
    step: str


@dataclass
class History:
    live: Deployment
    rng: random.Random
    hidden_from_the_start: bool = False
    copies: list[Copy] = field(default_factory=list)
    steps: list[str] = field(default_factory=list)
    done: Counter[str] = field(default_factory=Counter)
    #: Ledger numbers of the hidings that committed. A failed one leaves an entry too.
    committed: list[int] = field(default_factory=list)
    #: (room, account) of each forced removal that nobody took back since.
    put_out: set[tuple[str, str]] = field(default_factory=set)
    removed: set[tuple[str, str]] = field(default_factory=set)  # also those let back in since
    stayed: set[tuple[str, str]] = field(default_factory=set)  # let back in, and inside at the last hiding
    restored: int = 0
    readers: dict[Path, sqlite3.Connection] = field(default_factory=dict)

    def __post_init__(self) -> None:
        live = self.live
        self.owner = "alice"  # the account that leads the root and is trusted there
        self.members = {"alice": live.lead}
        for name in ACCOUNTS[1:]:
            self.members[name] = live.enroll(name, name.title())
        options = {"visible_to": []} if self.hidden_from_the_start else {}
        self.root = live.svc.create_room(
            live.lead["token"], "Launch plan", "R", "P", visibility="private", **options
        )["room_id"]
        live.ack(live.lead, self.root)
        self.children: list[str] = []
        self.closed_at: dict[str, int] = {}
        self._copy("created")

    # --- State --------------------------------------------------------------------

    def _account_of(self, room_id: str) -> set[str]:
        return {name for (name,) in rows(
            self.live.db, "SELECT a.username FROM room_members AS rm JOIN members AS m USING (member_id) "
            "JOIN accounts AS a USING (owner_id) WHERE rm.room_id = ?", room_id
        )}

    @property
    def hidden(self) -> bool:
        return rows(self.live.db, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", self.root) == [(1,)]

    def _length(self) -> int:
        return len(self.live.entries()) if self.live.ledger.exists() else 0

    def _copy(self, step: str) -> None:
        self.copies.append(Copy(self.live.backup(f"copy-{len(self.copies)}.db"), self._length(), step))

    def _other(self) -> str:
        return self.rng.choice([name for name in ACCOUNTS if name != self.owner])

    @property
    def live_children(self) -> list[str]:
        return [child for child in self.children if child not in self.closed_at]

    def _somewhere(self) -> str:
        """The root, or a live child."""
        return self.rng.choice([self.root, *self.live_children])

    def _pick(self, candidates: set[str]) -> str:
        """One of these accounts, but never the one that leads the root."""
        others = sorted(candidates - {self.owner})
        if not others:
            raise CollaborationError("not_found")
        return self.rng.choice(others)

    # --- Steps. A refusal is an answer too; the history goes on. ----------------------

    def enter(self, name: str | None = None, room: str | None = None) -> str:
        listed = name is not None or self.rng.random() < 0.7
        name, room = name or self._other(), room or self._somewhere()
        member = self.members[name]
        granted = self.hidden and listed
        if granted:
            self.live.svc.grant_room_visibility_as_account(self.live.sessions[self.owner], self.root, name)
        else:
            self.live.svc.invite_to_room(
                self.members[self.owner]["token"], room, member["member_id"], str(uuid4())
            )
        self.live.join(member, room)
        # A trusted person's grant lifts the fences of the whole family, an invitation those of one room.
        self.put_out = {
            (where, who) for where, who in self.put_out if who != name or not (granted or where == room)
        }
        return name

    def leave(self) -> str:
        room = self._somewhere()
        name = self._pick(self._account_of(room))
        self.live.svc.leave_room(self.members[name]["token"], room)
        return name

    def remove(self, name: str | None = None, room: str | None = None) -> str:
        room = room or self._somewhere()
        name = self._pick(self._account_of(room) & ({name} if name else set(ACCOUNTS)))
        self.live.remove(room, self.members[name], by=self.members[self.owner])
        self.put_out.add((room, name))
        self.removed.add((room, name))
        self.stayed.discard((room, name))
        return name

    def remove_from_the_open_room(self, name: str, room: str) -> str:
        """The last step of a history: no later hiding says who was removed."""
        assert not self.hidden
        return self.remove(name, room)

    def trust(self, name: str | None = None, room: str | None = None) -> str:
        name, room = name or self._other(), room or self._somewhere()
        trusted = name in names(self.live.db, "room_trusted_pool", room)
        owners = [self.live.owners[name]]
        self.live.svc.update_trusted_pool_directly(
            self.live.sessions[self.owner], room, self.live.revision(room),
            [] if trusted else owners, owners if trusted else [],
        )
        return f"{name} {'no longer' if trusted else 'now'}"

    def revoke(self, name: str | None = None) -> str:
        """As a person does it: the trust ends and the members leave first."""
        if not self.hidden:
            raise CollaborationError("conflict")
        name = self._pick(
            names(self.live.db, "room_visible_to", self.root) & ({name} if name else set(ACCOUNTS))
        )
        for room in (self.root, *self.live_children):
            if name in names(self.live.db, "room_trusted_pool", room):
                self.live.svc.update_trusted_pool_directly(
                    self.live.sessions[self.owner], room, self.live.revision(room), [], [self.live.owners[name]]
                )
            if name in self._account_of(room):
                self.live.svc.leave_room(self.members[name]["token"], room)
        self.live.svc.revoke_room_visibility(self.live.sessions[self.owner], self.root, name)
        return name

    def hand_over(self, name: str | None = None) -> str:
        """Somebody inside becomes the only trusted account and the leader, everywhere."""
        rooms, before = [self.root, *self.live_children], self.owner
        name = self._pick(set.intersection(*map(self._account_of, rooms)) & ({name} if name else set(ACCOUNTS)))
        member, svc = self.members[name], self.live.svc
        for room in rooms:
            if name not in names(self.live.db, "room_trusted_pool", room):
                svc.update_trusted_pool_directly(
                    self.live.sessions[before], room, self.live.revision(room), [self.live.owners[name]], []
                )
            ((epoch,),) = rows(
                self.live.db, "SELECT leadership_epoch FROM room_leadership WHERE room_id = ?", room
            )
            svc.appoint_room_deputy(
                self.members[before]["token"], room, epoch, member["member_id"], self.live.membership(room, member)
            )
            others = names(self.live.db, "room_trusted_pool", room) - {name}
            svc.update_trusted_pool_directly(
                self.live.sessions[name], room, self.live.revision(room), [],
                [self.live.owners[other] for other in others],
            )
            svc.recover_room_leadership(self.live.sessions[name], room, member["member_id"])
        self.owner = name
        return f"{before} to {name}"

    def child(self) -> str:
        leader = self.members[self.owner]
        room = self.live.svc.create_linked_room(
            leader["token"], self.root, "Side room", "R", "P", "since_joining", str(uuid4()), visibility="private"
        )["room_id"]
        self.live.ack(leader, room)
        self.children.append(room)
        return str(len(self.children))

    def close_child(self, room: str | None = None) -> str:
        if not self.live_children:
            raise CollaborationError("not_found")
        room = room or self.rng.choice(self.live_children)
        if self.rng.random() < 0.3:
            self.live.svc.archive_room(self.members[self.owner]["token"], room)
        else:  # lost leadership, which keeps the trusted accounts for a revival
            with closing(sqlite3.connect(self.live.db)) as connection, connection:
                connection.execute("UPDATE rooms SET leadership_grace_deadline_us = 1 WHERE room_id = ?", (room,))
            self.live.svc.sweep_private_rooms()
            assert rows(self.live.db, "SELECT archive_reason FROM rooms WHERE room_id = ?", room) == [
                ("trusted_leadership_lost",)
            ]
        self.closed_at[room] = self._length()
        return str(self.children.index(room) + 1)

    def hide(self) -> str:
        self.live.svc.enable_room_visible_to(
            self.live.sessions[self.owner], self.root, self.live.revision(self.root)
        )
        self.committed.append(self._length())
        # Every earlier removal counts again. That ends no membership, so who came back stays inside.
        self.put_out = set(self.removed)
        self.stayed = {(room, name) for room, name in self.removed if name in self._account_of(room)}
        return ""

    def fail_to_hide(self) -> str:
        """The Server stops after the ledger entry and before the commit."""
        if self.hidden:
            raise CollaborationError("conflict")

        def stop(*_args) -> None:
            raise OSError("the Server stopped")

        self.live.svc._note_visibility_decision = stop
        try:
            self.live.svc.enable_room_visible_to(
                self.live.sessions[self.owner], self.root, self.live.revision(self.root)
            )
        except OSError:
            return ""
        finally:
            del self.live.svc._note_visibility_decision
        raise AssertionError("the hiding did not write an entry")

    def open(self) -> str:
        self.live.svc.disable_room_visible_to(
            self.live.sessions[self.owner], self.root, self.live.revision(self.root)
        )
        return ""

    def run(self, steps: int) -> None:
        weighted = (
            (self.enter, 11), (self.leave, 2), (self.remove, 3), (self.trust, 5), (self.revoke, 4),
            (self.hand_over, 4), (self.child, 3), (self.close_child, 3), (self.hide, 7),
            (self.fail_to_hide, 1), (self.open, 5),
        )
        calls: list[Callable[[], str]] = [call for call, _ in weighted]
        planned = self.rng.choice((self._closed_child_story, self._new_owner_story))
        begin = self.rng.randrange(steps // 2)
        for number in range(steps):
            if number == begin:
                for call in planned():
                    self._take(call)
            self._take(*self.rng.choices(calls, [weight for _, weight in weighted]))
        if self.rng.random() < 0.6:
            for call in self._open_at_the_end():
                self._take(call)

    def _take(self, call: Callable[[], str]) -> None:
        kind = getattr(call, "func", call).__name__
        try:
            step = f"{kind} {call()}".strip()
            self.done[kind] += 1
        except CollaborationError as refused:
            step = f"{kind}: {refused.code}"
        self.steps.append(step)
        self._copy(step)

    # Random steps reach these two too rarely. Each hides the room, decides about somebody,
    # opens it and hides it again, so that the second hiding replaces the decisions.

    def _closed_child_story(self) -> Iterator[Callable[[], str]]:
        """A child trusts somebody and loses somebody, closes, and the trusted account is revoked."""
        trusted, removed = self.rng.sample([name for name in ACCOUNTS if name != self.owner], 2)
        yield self.child
        for name in (trusted, removed):
            yield partial(self.enter, name, self.root)
            yield partial(self.enter, name, self.children[-1])
        yield partial(self.trust, trusted, self.children[-1])
        yield self.hide
        yield partial(self.remove, removed, self.children[-1])
        yield partial(self.close_child, self.children[-1])
        yield partial(self.revoke, trusted)
        yield self.open
        yield self.hide

    def _new_owner_story(self) -> Iterator[Callable[[], str]]:
        """Somebody new takes the room over, and the earlier owner is revoked."""
        for child in self.live_children:
            yield partial(self.close_child, child)
        yield self.hide
        first, second = self.rng.sample([name for name in ACCOUNTS if name not in (self.owner, "alice")], 2)
        for name in (first, second):
            yield partial(self.enter, name, self.root)
            yield partial(self.hand_over, name)
        yield partial(self.revoke, first)
        yield self.open
        yield self.hide

    def _open_at_the_end(self) -> Iterator[Callable[[], str]]:
        """Somebody without trust is inside a hidden room, which is opened and stays open. Then he is removed."""
        if not self.hidden:
            yield self.hide
        room = self._somewhere()
        trusted = names(self.live.db, "room_trusted_pool", self.root) | names(self.live.db, "room_trusted_pool", room)
        name = self.rng.choice(sorted(set(ACCOUNTS) - trusted - {self.owner}) or [self._other()])
        if name not in self._account_of(self.root):
            yield partial(self.enter, name, self.root)
        if name not in self._account_of(room):
            yield partial(self.enter, name, room)
        yield self.open
        if not self.hidden:
            yield partial(self.remove_from_the_open_room, name, room)

    # --- What every restore has to keep ------------------------------------------------

    def restore_all(self) -> int:
        """Restore every copy with the final ledger, and each result once more."""
        self.live.ledger.touch(mode=0o600)
        entries = self.live.entries()
        if not entries:
            return 0
        before = None
        for index, copy in enumerate(self.copies):
            # A refused step wrote nothing. The same database and ledger give the same restore.
            now = sha256(copy.path.read_bytes()).digest(), copy.ledger_length
            if now == before:
                continue
            before = now
            self.restored += 1
            try:
                self._check(copy, entries)
            except AssertionError as error:
                history = "\n".join(f"{n}: {step}" for n, step in enumerate(self.steps, 1))
                raise AssertionError(f"restored from after step {index}: {error}\n{history}") from error
            finally:
                self._done_with(*self.readers)
        return len(self.copies)

    def _restore(self, source: Path, name: str) -> tuple[Path, dict]:
        database = self.live.root / name
        self._done_with(database)
        shutil.copy2(source, database)
        core = Collaboration(database, {}, clock=self.live.clock)
        summary = core.reconcile_restored_database(ledger_path=self.live.ledger, require_ledger=True)
        core.close()
        return database, summary

    # One connection for all reads of a database: opening one takes longer than most of them.

    def _rows(self, database: Path, sql: str, *values: object) -> list[tuple]:
        if database not in self.readers:
            self.readers[database] = sqlite3.connect(database)
        return self.readers[database].execute(sql, values).fetchall()

    def _names(self, database: Path, table: str, room_id: str) -> set[str]:
        return {name for (name,) in self._rows(
            database, f"SELECT a.username FROM {table} AS t JOIN accounts AS a USING (owner_id) WHERE t.room_id = ?", room_id
        )}

    def _done_with(self, *databases: Path) -> None:
        for database in databases:
            if (reader := self.readers.pop(database, None)) is not None:
                reader.close()

    def _check(self, copy: Copy, entries: list[dict]) -> None:
        database, summary = self._restore(copy.path, "restored.db")
        root = self.root
        by_id = {owner: name for name, owner in self.live.owners.items()}
        ((was_hidden,),) = self._rows(copy.path, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", root)
        ((is_hidden,),) = self._rows(database, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", root)
        listed = self._names(database, "room_visible_to", root)
        later = list(enumerate(entries, 1))[copy.ledger_length:]
        hidings = [(n, e["payload"]) for n, e in later if e["kind"] == "visible_to_enabled"]
        revokes = [
            (n, by_id[e["payload"]["owner_id"]]) for n, e in later if e["kind"] == "visible_to_revoked"
        ]

        # No restore opens a room, and what is hidden now is hidden after it.
        assert is_hidden >= was_hidden, "the restore opened the room"
        assert is_hidden or not self.hidden, "a hidden room is open after the restore"
        if is_hidden and not was_hidden:
            assert root in summary["hidden_rooms_to_check"], "nobody is told that the room is hidden"
        assert is_hidden or not listed, "an open room has a list"
        assert self._rows(
            database, "SELECT f.room_id FROM room_visible_to_fences AS f JOIN rooms AS r USING (room_id) "
            "WHERE r.visible_to_enabled = 0"
        ) == [], "an open room has a fence"

        # A recorded revoke that no later hiding took back holds, whatever trust says.
        revoked = {
            name for n, name in revokes
            if not any(m > n and self.live.owners[name] in payload["owner_ids"] for m, payload in hidings)
        }
        assert not revoked & listed, f"revoked and listed: {revoked & listed}"

        # The last hiding decides who can be on the list. Only an owner that nobody replaced,
        # and whom the answer names, is kept beside it.
        named = {
            account for item in summary["trust_to_check"] if item["room_id"] == root
            for account in item["accounts"]
        }
        if self.committed and self.committed[-1] > copy.ledger_length:
            allowed = {by_id[owner] for owner in entries[self.committed[-1] - 1]["payload"]["owner_ids"]}
            assert listed <= allowed | named, f"listed without the last hiding: {listed - allowed - named}"

        # Nobody comes in whom the copy did not have in the family.
        family = self._family(copy.path)
        known = self._names(copy.path, "room_visible_to", root).union(
            *(self._names(copy.path, "room_trusted_pool", room) for room in family),
            *(self._inside(copy.path, room) for room in family),
        )
        assert listed <= known, f"listed out of nowhere: {listed - known}"

        if is_hidden:
            for room in self._family(database, live=True):
                pool = self._names(database, "room_trusted_pool", room)
                assert self._inside(database, room) <= listed, "a member is not listed"
                assert pool <= listed, "a trusted account is not listed"
        if root in summary["hidden_rooms_to_check"] and not self._names(database, "room_trusted_pool", root):
            assert {"room_id": root, "accounts": []} in summary["trust_to_check"], "nobody can manage the room"

        self._check_removals(database, later)
        self._check_put_out(database)
        self._check_closed_children(database, revokes)

        # Restoring the result changes nothing more.
        before = self._state(database)
        again, second = self._restore(database, "again.db")
        assert self._state(again) == before, "a second restore changed something"
        assert second["hidden_rooms_to_check"] == [], "a second restore reports a hiding"

    def _check_removals(self, database: Path, later: list[tuple[int, dict]]) -> None:
        """A forced removal after the copy leaves a fence, or its record in an open room."""
        for _, entry in later:
            if entry["kind"] != "visible_to_fenced":
                continue
            where = entry["payload"]["room_id"], entry["payload"]["owner_id"]
            if not self._rows(database, "SELECT 1 FROM rooms WHERE room_id = ?", where[0]):
                continue  # a child made after the copy
            ((hidden,),) = self._rows(database, "SELECT visible_to_enabled FROM rooms WHERE room_id = ?", where[0])
            table = "room_visible_to_fences" if hidden else "room_share_owner_fences"
            assert self._rows(
                database, f"SELECT 1 FROM {table} WHERE room_id = ? AND owner_id = ?", *where
            ), "a forced removal is forgotten"

    def _check_put_out(self, database: Path) -> None:
        """Judged by what happened and not by the ledger: who is put out does not get in by the list.

        Except where the restored room trusts the account: a fence does not bind it, and trust
        is not in the ledger. A room that was never hidden needs an invitation from everybody.
        """
        if not self.committed and not self.hidden_from_the_start:
            return
        listed = self._names(database, "room_visible_to", self.root)
        for room, name in self.put_out:
            if name not in listed or name in self._names(database, "room_trusted_pool", room) or self._rows(
                database, "SELECT 1 FROM rooms WHERE room_id = ? AND visible_to_enabled = 1 AND archived_at IS NULL", room
            ) == []:
                continue
            if (room, name) not in self.stayed:
                assert name not in self._inside(database, room), f"{name} was removed and is inside"
            assert self._rows(
                database, "SELECT 1 FROM room_visible_to_fences WHERE owner_id = ? AND room_id IN (?, ?)",
                self.live.owners[name], room, self.root,
            ), f"{name} was removed from the room and can join without an invitation"

    def _check_closed_children(self, database: Path, revokes: list[tuple[int, str]]) -> None:
        """A revoke ended the trust in each child that was closed by then, for good."""
        for room, closed_at in self.closed_at.items():
            stored = self._rows(database, "SELECT frozen_trusted_pool FROM rooms WHERE room_id = ?", room)
            if not stored or stored[0][0] is None:
                continue
            revoked = {self.live.owners[name] for n, name in revokes if n > closed_at}
            assert not revoked & set(json.loads(stored[0][0])), "a revoked account can revive a closed child"

    def _family(self, database: Path, *, live: bool = False) -> list[str]:
        return [row[0] for row in self._rows(
            database, "SELECT room_id FROM rooms WHERE (? = 0 OR archived_at IS NULL) ORDER BY room_id", int(live)
        )]

    def _inside(self, database: Path, room_id: str) -> set[str]:
        return {row[0] for row in self._rows(
            database, "SELECT a.username FROM room_members AS rm JOIN members AS m USING (member_id) "
            "JOIN accounts AS a USING (owner_id) WHERE rm.room_id = ?", room_id
        )}

    @staticmethod
    def _state(database: Path) -> dict[str, list]:
        tables = (
            "room_visible_to", "room_visible_to_fences", "room_share_owner_fences", "room_trusted_pool",
            "room_members", "room_visible_to_decisions",
        )
        with closing(sqlite3.connect(database)) as connection:
            state = {table: sorted(map(repr, connection.execute(f"SELECT * FROM {table}"))) for table in tables}
            state["rooms"] = sorted(map(repr, connection.execute(
                "SELECT room_id, visible_to_enabled, frozen_visible_to, frozen_trusted_pool, archived_at FROM rooms"
            )))
        return state


def run_history(directory: Path, seed: int, steps: int) -> History:
    """Play one history and restore it from every step; every fourth room is hidden from its creation."""
    history = History(Deployment(directory), random.Random(seed), hidden_from_the_start=seed % 4 == 0)
    history.run(steps)
    history.live.svc.close()
    history.restore_all()
    return history


