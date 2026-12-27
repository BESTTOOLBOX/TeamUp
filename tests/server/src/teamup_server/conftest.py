import sys

import pytest
from argon2 import PasswordHasher
from teamup_core import collaboration
from teamup_server.private_paths import create_private_directory


def private_root(tmp_path_factory, name):
    root = tmp_path_factory.mktemp(name)
    if sys.platform == "win32":
        private = create_private_directory(root / "data")
        (private / ".teamup-first-setup").touch()
        return private
    return root


@pytest.fixture
def tmp_path(tmp_path_factory):
    return private_root(tmp_path_factory, "private-root")


@pytest.fixture(scope="session")
def first_world(tmp_path_factory):
    """To copy from. The cost of a real password hash is not what those tests are about."""
    # Not at the top: pytest prepares the assertions of a test file when it collects it.
    from test_access_decisions_restore import World

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(collaboration, "_PASSWORD_HASHER", PasswordHasher(1, 8, 1))
        return World(private_root(tmp_path_factory, "first-world"))
