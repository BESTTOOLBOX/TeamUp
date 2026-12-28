"""No restore closes a room that is open live without saying so, whatever happened before (#821, #936).

Random histories, from fixed seeds, with a backup at every point where one is due. A room that
is open live and trusts an enabled account is open after each of them is restored, or the
answer names it with its accounts.
"""

import random
import sqlite3
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from argon2 import PasswordHasher
from teamup_core import collaboration
from teamup_server.collaboration import Collaboration, CollaborationError
from test_access_decisions_restore import OLD, World
from test_restore_room_deadlines import maintain, rows

STEPS, BACKUPS = 60, 6
OPEN = """
    SELECT room_id, visibility FROM rooms AS r WHERE archived_at IS NULL AND EXISTS (
        SELECT 1 FROM room_trusted_pool AS p JOIN accounts AS a USING (owner_id)
        WHERE p.room_id = r.room_id AND a.disabled = 0
    )
"""


class History:
    """One random history of a Server; an operation that its rules refuse changes nothing."""

    def __init__(self, first_world, path, seed, *, recording):
        self.random = random.Random(seed)
        ids = random.Random(seed)  # so that every run sorts the same rooms and members alike
        self.world = world = first_world.copy(
            path, recording=recording, id_factory=lambda purpose: UUID(int=ids.getrandbits(128), version=4)
        )
        world.ledger.touch()
        self.core = world.core
        self.agents = {name: [token] for name, token in (("alice", world.lead), ("bobby", world.agent))}
        self.members = {world.lead: world.lead_id, world.agent: world.agent_id}
        self.rooms, self.away, self.done, self.confirmed, self.reader = [], set(), {}, set(), None
        self.read()
        self.account("carol")
        for visibility in ("public", "private", "private"):
            self.room(visibility)

    def read(self):
        """Keep one connection, as a running Server does: without it each call would open the database anew."""
        self.stop_reading()
        self.reader = sqlite3.connect(self.world.db)

    def stop_reading(self):
        if self.reader is not None:
            self.reader.close()

    def rows(self, sql, *values):
        return self.reader.execute(sql, values).fetchall()

    # What it knows

    def one(self, values):
        return self.random.choice(sorted(values) if isinstance(values, set) else list(values))

    def led(self):
        """A room that is open and has a leader, so that something can happen in it."""
        ready = {room for (room,) in self.rows(
            "SELECT room_id FROM rooms JOIN room_leadership USING (room_id) "
            "WHERE archived_at IS NULL AND leader_member_id IS NOT NULL",
        )}
        return self.one([room for room in self.rooms if room in ready] or self.rooms)

    def revision(self, room):
        return self.rows("SELECT policy_revision FROM rooms WHERE room_id = ?", room)[0][0]

    def trusted(self, room):
        return {name for (name,) in self.rows(
            "SELECT username FROM room_trusted_pool JOIN accounts USING (owner_id) WHERE room_id = ?",
            room,
        )}

    def leading(self, room):
        """The account and the token of the leader."""
        ((member,),) = self.rows("SELECT leader_member_id FROM room_leadership WHERE room_id = ?", room)
        for name, tokens in self.agents.items():
            for token in tokens:
                if self.members[token] == member:
                    return name, token
        raise CollaborationError("not_found")

    # What can happen

    def account(self, name=None):
        if name is None and len(self.agents) >= 5:
            return
        name = name or f"user{len(self.world.owner)}"
        self.core.create_account(name, OLD)
        self.world.owner[name] = next(
            row["owner_id"] for row in self.core.list_accounts() if row["username"] == name
        )
        self.world.session[name] = World.sign_in(self.core, name, OLD)
        self.agents[name] = []
        self.agent(name)

    def agent(self, name=None):
        name = name or self.one(self.agents)
        token, member = self.world.enroll(name, f"agent-{self.random.random()}")
        self.agents[name].append(token)
        self.members[token] = member

    def room(self, visibility=None):
        token = self.one(self.agents[self.one(self.agents)])
        self.rooms.append(self.core.create_room(
            token, f"Room {len(self.rooms)}", rules="R", protocol="P",
            visibility=visibility or self.one(["public", "private"]),
        )["room_id"])

    def child(self):
        room = self.led()
        self.rooms.append(self.core.create_linked_room(
            self.leading(room)[1], room, f"Child {len(self.rooms)}", "R", "P", "retained", str(uuid4()),
            visibility=self.one(["public", "private"]),
        )["room_id"])

    def join(self):
        room, token = self.led(), self.one(self.agents[self.one(self.agents)])
        try:
            self.core.join_room(token, room)
        except CollaborationError:
            link = self.core.create_room_share(self.leading(room)[1], room, str(uuid4()))
            self.core.redeem_room_share(token, room, link["share_token"])

    def trust(self):
        room = self.led()
        name, trusted = self.leading(room)[0], self.trusted(room)
        add = {self.one(self.agents)} - trusted
        remove = set() if add and self.random.random() < 0.6 else {self.one(trusted)}
        self.core.update_trusted_pool_directly(
            self.world.session[name], room, self.revision(room),
            [self.world.owner[each] for each in add], [self.world.owner[each] for each in remove],
        )

    def hand_over(self):
        room = self.led()
        token = self.leading(room)[1]
        found = self.core.room_leadership_candidates(token, room)
        to = self.random.choice(found["candidates"] or [None])
        if to is not None:
            self.core.handoff_room_leadership(
                token, room, found["leadership_epoch"], "choose",
                member_id=to["member_id"], membership_id=to["membership_id"],
            )

    def visibility(self):
        room = self.led()
        ((before,),) = self.rows("SELECT visibility FROM rooms WHERE room_id = ?", room)
        self.core.update_room_visibility(
            self.world.session[self.leading(room)[0]], room, self.revision(room),
            "private" if before == "public" else "public",
        )

    def hide(self):
        room = self.led()
        self.core.enable_room_visible_to(
            self.world.session[self.leading(room)[0]], room, self.revision(room)
        )

    def close(self):
        room = self.led()
        self.core.archive_room(self.leading(room)[1], room)

    def disable(self):
        if len(self.agents) > 2:
            name = self.one(self.agents)
            self.core.disable_account(name)
            del self.agents[name]

    def retire(self):
        name = self.one(self.agents)
        if len(self.agents[name]) > 1:
            token = self.one(self.agents[name])
            self.core.retire_self(token)
            self.agents[name].remove(token)

    def leave(self):
        self.core.leave_room(self.one(self.agents[self.one(self.agents)]), self.one(self.rooms))

    def absence(self):
        self.away = {name for name in self.agents if self.random.random() < 0.4}

    def pass_time(self):
        self.world.now += timedelta(hours=self.random.choice([0.2, 1, 3]))
        inside = set(self.rows(
            "SELECT member_id, room_id FROM room_members JOIN rooms USING (room_id) WHERE archived_at IS NULL"
        ))
        for name in self.agents:
            if name not in self.away:
                for token in self.agents[name]:
                    self.core.record_leadership_heartbeat(token)
                    for room in self.rooms:
                        if (self.members[token], room) in inside:
                            self.post(token, room)
        maintain(self.core)

    def post(self, token, room):
        if (token, room) in self.confirmed:
            try:
                self.core.send_message(token, room, str(uuid4()), "at work")
                return
            except CollaborationError:
                self.confirmed.remove((token, room))  # they may have left and joined again
        try:
            self.core.confirm_board(token, room, self.core.read_board(token, room)["version"])
            self.core.send_message(token, room, str(uuid4()), "at work")
            self.confirmed.add((token, room))
        except CollaborationError:
            pass  # closed

    def step(self):
        (operation,) = self.random.choices(list(WEIGHTS), WEIGHTS.values())
        try:
            getattr(self, operation)()
        except CollaborationError:
            return
        self.done[operation] = self.done.get(operation, 0) + 1


WEIGHTS = {
    "account": 1, "agent": 2, "room": 1, "child": 2, "join": 6, "trust": 8, "hand_over": 4, "visibility": 8,
    "hide": 1, "close": 1, "disable": 2, "retire": 1, "leave": 2, "absence": 2, "pass_time": 6,
}


def last_trusted(world, room):
    """The accounts in the room's last ledger entry that says who is trusted."""
    trusted = set()
    for entry in world.entries():
        payload = entry["payload"]
        if entry["kind"] == "room_made_private" and payload["room_id"] == room:
            trusted = set(payload["trusted"])
        elif entry["kind"] == "visible_to_enabled":
            for hidden in payload["rooms"]:
                if hidden["room_id"] == room:
                    trusted = set(hidden["trusted"])
    return trusted


@pytest.mark.parametrize("recording", [True, False])
def test_no_room_is_lost_in_silence(first_world, tmp_path, monkeypatch, recording):
    # Dozens of accounts sign in; the cost of a real hash is not what is tested.
    monkeypatch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(1, 8, 1))
    done, restored = {}, 0
    for seed in range(13 if recording else 3):
        path = tmp_path / str(seed)
        path.mkdir()
        history = History(first_world, path, seed, recording=recording)
        backups = []
        due = set(history.random.sample(range(STEPS), BACKUPS))
        for step in range(STEPS):
            if step in due:
                backups.append((step, history.world.backup()))
            history.step()
        for name, count in history.done.items():
            done[name] = done.get(name, 0) + count
        live = dict(history.rows(OPEN))
        history.stop_reading()
        history.world.now += timedelta(hours=history.random.choice([0, 3, 30]))
        for step, backup in backups:
            core = Collaboration(backup, {}, clock=lambda now=history.world.now: now)
            existing = {room for (room,) in rows(core, "SELECT room_id FROM rooms")}
            result = core.reconcile_restored_database(ledger_path=history.world.ledger, require_ledger=True)
            named = {item["room_id"] for item in result["private_rooms_to_check"] + result["trust_to_check"]}
            for item in result["private_rooms_to_check"]:
                if not item["trust_from_backup"]:
                    accounts = {history.world.owner[name] for name in item["accounts"]}
                    assert accounts <= last_trusted(history.world, item["room_id"]), (seed, step, item)
            maintain(core)  # the first sweeps of the restored Server
            after = dict(rows(core, "SELECT room_id, visibility FROM rooms WHERE archived_at IS NULL"))
            lost = live.keys() & existing - after.keys() - named
            assert not lost, f"seed {seed}, backup before step {step}: {lost}"
            if recording:
                private = {room for room in live.keys() & after.keys() if live[room] == "private"}
                assert all(after[room] == "private" for room in private), (seed, step)
            restored += len(live.keys() & existing)
    if recording:  # enough happened for this to mean something
        assert set(done) == set(WEIGHTS), done
        assert restored > 100
