"""NS-52: the packaged macOS app runs its own Server, without an account or an address (#574).

Contract: docs/modules/personal-server.md, "Desktop". It needs a disposable macOS account,
because the packaged app always uses the home of the account that runs it.
"""

import asyncio
import os
import pwd
import shutil
from pathlib import Path

import pytest

from tests._personal_client import server_pids
from tests.scenarios._packaged_personal import drive
from tests.scenarios.nightly_macos.test_ns31_packaged_client import (
    checked,
    packaged_zip,  # noqa: F401 - a fixture
    stop_test_client,
)


@pytest.mark.scenario("NS-52", "The packaged macOS app starts its own Server and keeps it across an update")
def test_the_packaged_app_runs_a_personal_server(ws, packaged_zip):  # noqa: F811
    home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    profile, data = home / ".config/teamup", home / ".local/share/teamup/personal"
    for path in (profile, data):
        assert not os.path.lexists(path), "the disposable macOS account already has TeamUp data"
    app = ws.path("installed") / "TeamUp.app"

    def install():
        shutil.rmtree(app, ignore_errors=True)
        app.parent.mkdir(exist_ok=True)
        checked(["/usr/bin/ditto", "-x", "-k", str(packaged_zip), str(app.parent)], ws.root)

    install()
    try:
        asyncio.run(drive(ws, app, home, replace=install))
    finally:
        stop_test_client(profile / "client.json", app / "Contents/Resources/runtime/bin")
        assert server_pids(data) == []
        for path in (profile, data):
            shutil.rmtree(path, ignore_errors=True)
