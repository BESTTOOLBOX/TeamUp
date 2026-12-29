"""Policy and identity rejection tests for the optional local worker supervisor."""

import json
import os
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from teamup_client._config import Binding, ConfigError, Install
from teamup_client._worker_policy import Policy
from teamup_client._workers import _binding

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX worker policies")


@pytest.fixture
def grant(tmp_path):
    config = SimpleNamespace(
        socket_path=tmp_path / "client.sock", account_token="private",
        bindings=[Binding("lead-key", "member-token", "desktop", "main", harness="codex")],
        installs=[Install("install-key", "workers")],
    )
    home = tmp_path / "worker"
    workspace = tmp_path / "workspace"
    home.mkdir(mode=0o700)
    workspace.mkdir()
    cli = tmp_path / "program"
    cli.touch(mode=0o700)
    path = tmp_path / "policy.json"
    path.touch(mode=0o600)
    spec = {
        "lead": {"member_id": str(uuid4()), "session_key": "main", "harness": "codex",
                 "harness_instance_id": "desktop", "binding_epoch": 1},
        "install": "workers", "room_id": str(uuid4()), "workspace": str(workspace),
        "harnesses": {"codex": {"home": str(home), "executable": str(cli)}},
        "expires_at": int(time.time()) + 100, "quota": 1, "invite": False,
    }
    path.write_text(json.dumps(spec))
    return config, path, spec


def test_policy_is_private_and_revocable(grant):
    config, path, spec = grant
    policy = Policy(config, path)
    policy.check()
    path.write_text(json.dumps({**spec, "quota": 2}))
    with pytest.raises(ValueError):
        policy.check()
    path.chmod(0o644)
    with pytest.raises(ConfigError):
        Policy(config, path)
    path.chmod(0o600)
    alias = path.with_suffix(".link")
    alias.symlink_to(path)
    with pytest.raises(ConfigError):
        Policy(config, alias)
    config.installs = [Install("install-key", "workers", auto_approve=True)]
    with pytest.raises(ConfigError):
        Policy(config, path)


@pytest.mark.parametrize("field,value", [
    ("expires_at", 1), ("quota", True), ("quota", 0), ("invite", "false"),
    ("room_id", ""), ("install", "desktop"), ("extra", {}), ("harnesses", {}),
    ("workspace", "."), ("harnesses", {"shell": {}}),
])
def test_malformed_grants_are_rejected(grant, field, value):
    config, path, spec = grant
    path.write_text(json.dumps({**spec, field: value}))
    with pytest.raises(ConfigError):
        Policy(config, path)


def test_identity_needs_member_session_harness_and_current_epoch():
    status = {
        "state": "bound",
        "session": {"harness_instance_id": "workers", "session_key": "native", "harness": "dsh"},
        "bound_member": {"member_id": "child", "binding_epoch": 3, "bound_harness": "workers",
                         "bound_session_key": "native"},
    }
    expected = ["workers", "native", "dsh", "child", 3]
    assert _binding(status, *expected) == 3
    for index in range(len(expected)):
        changed = expected.copy()
        changed[index] = 4 if index == 4 else "sibling"
        with pytest.raises(ValueError):
            _binding(status, *changed)
    status["bound_member"]["binding_epoch"] = None
    with pytest.raises(ValueError):
        _binding(status, *expected)
