"""The recorded head of the reconciliation ledger, and its witness file (#816).

A head is the number of the first entries of a ledger and the SHA-256 of their bytes, newlines
included. Whoever recorded one can later tell whether a ledger still begins with those
entries. A ledger that holds more is fine; one that was emptied, cut back or replaced is not.

The witness is a small file beside the ledger. It says which entries the ledger has held when
the database that knew them is gone, so it may be behind the ledger and never ahead of it.
"""

import hashlib
import json
import os
import sys
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class LedgerHead:
    entries: int
    sha256: str


EMPTY_HEAD = LedgerHead(0, hashlib.sha256().hexdigest())


class WitnessError(ValueError):
    """The witness file exists but proves nothing: unreadable, damaged or of another deployment."""


class HeadCheck:
    """Takes the lines of a ledger in order, and compares them with recorded heads."""

    def __init__(self, recorded: Iterable[LedgerHead] = ()) -> None:
        self._sha256 = hashlib.sha256()
        self._head = EMPTY_HEAD
        self._missing = [head for head in dict.fromkeys(recorded) if head != EMPTY_HEAD]
        self._places = {head.entries for head in self._missing}

    def add(self, line: bytes) -> None:
        """Take the next whole line, with its newline."""
        self._sha256.update(line)
        self._head = LedgerHead(self._head.entries + 1, self._sha256.hexdigest())
        if self._head.entries in self._places:
            self._missing = [head for head in self._missing if head != self._head]

    @property
    def head(self) -> LedgerHead:
        return self._head

    @property
    def missing(self) -> list[LedgerHead]:
        """The recorded heads that the lines so far do not begin with."""
        return list(self._missing)


def witness_path(ledger: Path) -> Path:
    # Resolved, so that a link and its target have one witness.
    ledger = Path(ledger).resolve()
    return ledger.with_name(f"{ledger.name}.head")


def _digest(deployment_id: str, heads: list[list[object]]) -> str:
    text = json.dumps([deployment_id, heads], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def read_witness(ledger: Path, deployment_id: str) -> list[LedgerHead]:
    """Every head that the witness records; none without the file."""
    path = witness_path(ledger)
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return []
    except OSError as error:
        raise WitnessError(f"{path} could not be read ({error.strerror})") from None
    try:
        found = json.loads(data)
        owner, heads = found["deployment_id"], found["heads"]
        if found["digest"] != _digest(owner, heads):
            raise ValueError
        recorded = [LedgerHead(entries, sha256) for entries, sha256 in heads]
    except (KeyError, RecursionError, TypeError, ValueError):
        raise WitnessError(f"{path} is damaged") from None
    if owner != deployment_id:
        raise WitnessError(f"{path} belongs to another deployment")
    return recorded


def write_witness(ledger: Path, deployment_id: str, heads: Iterable[LedgerHead]) -> None:
    """Replace the witness as a whole. The caller has synced the ledger entries it names."""
    path = witness_path(ledger)
    recorded: list[list[object]] = [[head.entries, head.sha256] for head in dict.fromkeys(heads)]
    data = json.dumps({
        "deployment_id": deployment_id, "heads": recorded, "digest": _digest(deployment_id, recorded),
    }).encode("ascii") + b"\n"
    staged = path.with_name(f"{path.name}.new")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    if sys.platform == "win32":
        flags |= os.O_BINARY
    try:
        with open(os.open(staged, flags, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(staged, path)
    except BaseException:
        with suppress(OSError):
            staged.unlink()
        raise
