"""Defaults for every Server test."""

import pytest
from argon2 import PasswordHasher, Type
from teamup_core import collaboration


@pytest.fixture(autouse=True)
def password_cost(monkeypatch):
    """The product's Argon2id at its lowest cost, in the test process only.

    Every opened database and every account costs a password hash, and at the real cost
    that is a large part of a run. Servers that a test starts as a process keep the real
    cost, and so does a test file that replaces this fixture because it is about passwords.
    """
    monkeypatch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(
        time_cost=1, memory_cost=8, parallelism=1, type=Type.ID,
    ))
