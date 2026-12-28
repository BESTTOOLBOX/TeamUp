"""The personal mode's own checks, where a real process cannot show them (personal-server.md, #574).

One OS user runs these tests, so another owner is simulated by the user ID that this process reports.
"""

import os

import pytest
from teamup_server import personal
from teamup_server.collaboration import CollaborationError

from tests import _personal as client

KEY = b"k" * 32


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(personal, "monotonic", lambda: now[0])
    return now


@pytest.fixture
def another_user(monkeypatch):
    real = os.geteuid()
    monkeypatch.setattr(os, "geteuid", lambda: real + 1)


def passes(proof, client_nonce, server_nonce):
    signed = client.proof(client.encoded(KEY), client.CLIENT_LABEL, client_nonce, server_nonce)
    try:
        proof.verify(client_nonce, server_nonce, signed)
    except CollaborationError as error:
        assert error.code == "unauthorized"
        return False
    return True


@pytest.mark.parametrize("seconds, accepted", [(29.9, True), (30, False)])
def test_a_server_nonce_lasts_thirty_seconds(clock, seconds, accepted):
    proof, mine = personal._LocalProof(KEY), client.nonce()
    issued = proof.challenge(mine)["server_nonce"]
    clock[0] += seconds
    assert passes(proof, mine, issued) is accepted


def test_the_oldest_of_more_than_64_nonces_is_dropped(clock):
    proof, mine = personal._LocalProof(KEY), client.nonce()
    issued = [proof.challenge(mine)["server_nonce"] for _ in range(65)]
    assert [passes(proof, mine, server_nonce) for server_nonce in issued] == [False] + [True] * 64


def test_a_data_directory_of_another_user_is_refused(socket_dir, monkeypatch, another_user):
    monkeypatch.setattr(personal, "_check_ancestors", lambda parents: None)  # They have the same owner.
    (socket_dir / "p").mkdir(0o700)
    with pytest.raises(personal._Refused, match="data directory must belong to this user"):
        personal._private_directory(socket_dir / "p")


def test_a_directory_above_of_another_user_is_refused_by_name(tmp_path, request):
    tmp_path.chmod(0o700)
    if os.geteuid() == 0:
        os.chown(tmp_path, 2, -1)  # A directory of root itself is accepted.
        with pytest.raises(personal._Refused):
            personal._check_ancestors([tmp_path])
        return
    personal._check_ancestors([tmp_path])
    request.getfixturevalue("another_user")
    with pytest.raises(personal._Refused, match="must belong to this user or root") as refusal:
        personal._check_ancestors([tmp_path])
    assert str(tmp_path) in str(refusal.value)


@pytest.mark.parametrize("name", ["owner.key", "server.lock"])
def test_a_key_or_lock_file_of_another_user_is_refused(tmp_path, another_user, name):
    (tmp_path / name).touch(0o600)
    with pytest.raises(personal._Refused, match=f"{name} must be a file of this user"):
        personal._private_file(tmp_path / name, os.O_RDWR)
