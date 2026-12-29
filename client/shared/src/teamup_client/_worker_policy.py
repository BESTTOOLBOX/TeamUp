"""Owner-only local launch policy. The profile and the Server schema stay unchanged."""

import json
import os
import time
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from ._config import ConfigError, owner_key, read_config
from ._local import LocalError, private_file
from ._protocol import decode_json, is_integer, is_string, is_uuid
from .ipc import call

KINDS = {"codex", "claude-code", "dsh"}


def _read(path):
    with os.fdopen(private_file(path), "rb") as stream:
        data = stream.read(65537)
    if len(data) > 65536:
        raise ValueError
    return data


def _directory(value, *, private=False):
    path = Path(value)
    if not path.is_absolute() or not path.is_dir() or path.is_symlink():
        raise ValueError
    if private:
        info = path.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or path.samefile(Path.home()):
            raise ValueError
    return path.resolve(strict=True)


@dataclass(frozen=True)
class Harness:
    executable: Path
    home: Path


class Policy:
    def __init__(self, config, path):
        if os.name != "posix":
            raise ConfigError("Local worker policies require a POSIX host")
        try:
            self.path = path
            self.data = _read(path)
            self.digest = sha256(self.data).hexdigest()
            self._load(config, decode_json(self.data))
            self.check()
        except (OSError, LocalError, StopIteration, TypeError, KeyError, ValueError, RecursionError):
            raise ConfigError("Invalid, expired or inaccessible worker policy") from None

    def _load(self, config, spec):
        if not isinstance(spec, dict) or set(spec) != {
            "install", "room_id", "lead", "workspace", "expires_at", "quota", "invite", "harnesses"
        }:
            raise ValueError
        self.room = spec["room_id"]
        self.install = spec["install"]
        self.expires = spec["expires_at"]
        self.quota = spec["quota"]
        self.invite = spec["invite"]
        self.lead = lead = spec["lead"]
        if not (
            is_uuid(self.room) and is_integer(self.expires, 1)
            and is_integer(self.quota, 1, 32) and type(self.invite) is bool
            and isinstance(lead, dict) and set(lead) == {
                "harness_instance_id", "harness", "session_key", "member_id", "binding_epoch"
            }
            and all(is_string(lead[key], 256) for key in ("harness_instance_id", "session_key", "harness"))
            and is_uuid(lead["member_id"]) and is_integer(lead["binding_epoch"], 1)
            and self.install != lead["harness_instance_id"] and owner_key(config)
        ):
            raise ValueError
        self.worker_key = next(
            item.binding_key for item in config.installs
            if item.harness_instance_id == self.install and not item.auto_approve
        )
        self.lead_key, self.lead_ref = _lead_access(
            config, lead["harness_instance_id"], lead["session_key"], lead["harness"]
        )
        self.workspace = _directory(spec["workspace"])
        if any(p.resolve().is_relative_to(self.workspace) for p in (self.path, config.socket_path)):
            raise ValueError
        entries = spec["harnesses"]
        if not isinstance(entries, dict) or not entries or not entries.keys() <= KINDS:
            raise ValueError
        self.harnesses = {}
        directories = [self.workspace]
        for kind, item in entries.items():
            if not isinstance(item, dict) or set(item) != {"executable", "home"}:
                raise ValueError
            executable = Path(item["executable"])
            if not (executable.is_absolute() and executable.is_file() and os.access(executable, os.X_OK)):
                raise ValueError
            home = _directory(item["home"], private=True)
            if any(home.is_relative_to(p) or p.is_relative_to(home) for p in directories):
                raise ValueError
            directories.append(home)
            self.harnesses[kind] = Harness(executable, home)

    def check(self):
        if time.time() >= self.expires or _read(self.path) != self.data:
            raise ValueError("Worker policy revoked")


def _lead_access(config, instance, session, kind):
    for item in config.bindings:
        if (item.harness_instance_id, item.session_key, item.harness) == (instance, session, kind):
            return item.binding_key, None
    for install in config.installs:
        if install.harness_instance_id == instance:
            return install.binding_key, {"kind": kind, "id": session}
    raise ConfigError("Select an approved session with a known harness")


async def authorize_workers(args, discovered):
    """Issue one grant from a live binding. No secret goes in the output file."""
    if os.name != "posix" or not is_uuid(args.room) or not 1 <= args.hours <= 168:
        raise ConfigError("Use a POSIX host, a room UUID and a lifetime of 1 to 168 hours")
    if not 1 <= args.quota <= 32:
        raise ConfigError("The worker limit must be between 1 and 32")
    config = read_config(args.config, load_trust=False)
    if not any(i.harness_instance_id == args.install and not i.auto_approve for i in config.installs):
        raise ConfigError("Create a dedicated installation with init-install and keep auto-approval off")
    instance, session = args.lead
    sessions = await call(config.socket_path, owner_key(config), "sessions", {})
    row = next((s for s in sessions["sessions"]
                if (s["harness_instance_id"], s["session_key"]) == (instance, session)), None)
    if instance == args.install or not row or not row["harness"]:
        raise ConfigError("Choose a separate lead from teamup-client sessions")
    key, ref = _lead_access(config, instance, session, row["harness"])
    status = await call(config.socket_path, key, "binding_status", {}, ref)
    bound = status.get("bound_member")
    if status["state"] != "bound" or not bound:
        raise ConfigError("Register the lead and bind it before authorizing workers")
    await call(config.socket_path, key, "list_tasks", {"room_id": args.room, "limit": 1}, ref)
    entries = {}
    for kind in args.allow:
        executable = discovered.get(kind)
        if not executable or not Path(executable).is_absolute():
            raise ConfigError(f"Missing executable on the local PATH for {kind}")
        home = args.homes.absolute() / kind
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        entries[kind] = {"home": str(home), "executable": executable}
    spec = {
        "install": args.install, "room_id": args.room, "workspace": str(args.workspace.absolute()),
        "lead": {**status["session"], "member_id": bound["member_id"],
                 "binding_epoch": bound["binding_epoch"]},
        "expires_at": int(time.time()) + args.hours * 3600, "quota": args.quota,
        "invite": args.invite, "harnesses": entries,
    }
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(spec, stream, indent=2)
            stream.write("\n")
        Policy(config, args.output)
    except (ConfigError, OSError):
        args.output.unlink(missing_ok=True)
        raise
    return spec
