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
from collections.abc import Callable, Iterable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from time import sleep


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
        self._entries = 0
        self._missing = [head for head in dict.fromkeys(recorded) if head != EMPTY_HEAD]
        self._places = {head.entries for head in self._missing}
        # For an append: the head of what the ledger held before the new line.
        self.before = EMPTY_HEAD

    def add(self, line: bytes) -> None:
        """Take the next whole line, with its newline."""
        self._sha256.update(line)
        self._entries += 1
        if self._entries in self._places:
            self._missing = [head for head in self._missing if head != self.head]

    @property
    def head(self) -> LedgerHead:
        return LedgerHead(self._entries, self._sha256.hexdigest())

    @property
    def missing(self) -> list[LedgerHead]:
        """The recorded heads that the lines so far do not begin with."""
        return list(self._missing)


@dataclass(frozen=True)
class RecordedLedger:
    """What a database and the witness beside a ledger record about it.

    ``own`` is the database's head after each of its last consecutive decisions, the present
    one at the end. ``losses`` are the heads that it has accepted as lost for good.
    """

    own: tuple[LedgerHead, ...]
    losses: tuple[LedgerHead, ...]
    accepted_empty: bool  # one of these losses left the ledger empty
    witness: tuple[LedgerHead, ...] = ()
    witness_problem: str | None = None

    @property
    def required(self) -> tuple[LedgerHead, ...]:
        """What the ledger has to begin with. The database's own head is never left out."""
        return (*self.own[-1:], *(head for head in self.witness if head not in self.losses))


def witness_heads(present: LedgerHead, losses: Iterable[LedgerHead]) -> list[LedgerHead]:
    """What the witness has to say; nothing as long as there was never an entry.

    Accepted losses stay in it: a backup from before the acceptance does not know them.
    """
    heads = list(dict.fromkeys((present, *losses)))
    return [] if heads == [EMPTY_HEAD] else heads


def applied_all_that_is_missing(
    own: Sequence[LedgerHead], witness: Sequence[LedgerHead], missing: Sequence[LedgerHead],
    found: LedgerHead,
) -> bool:
    """Whether a database proves that it has applied every entry that its ledger has lost.

    ``own`` is the database's head after each of its last consecutive decisions, the present
    one at the end. The ledger must be an earlier state of exactly these, nothing else may be
    missing, and the witness must know of nothing later.
    """
    if not own:
        return False
    return list(missing) == [own[-1]] == list(witness[:1]) and found in own


def _retried[T](step: Callable[[], T]) -> T:
    """On Windows a file that another program has open for a moment cannot be read or moved."""
    for _ in range(4 if sys.platform == "win32" else 0):
        try:
            return step()
        except PermissionError:
            sleep(0.05)
    return step()


def witness_path(ledger: Path) -> Path:
    # Resolved, so that a link and its target have one witness.
    ledger = Path(ledger).resolve()
    return ledger.with_name(f"{ledger.name}.head")


def _digest(deployment_id: str, heads: list[list[object]]) -> str:
    text = json.dumps([deployment_id, heads], separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode("ascii")).hexdigest()


def read_witness(ledger: Path, deployment_id: str) -> list[LedgerHead]:
    """Every head that the witness records, the present one first; none without the file."""
    path = witness_path(ledger)
    try:
        data = _retried(path.read_bytes)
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


def _set_aside(path: Path) -> Path:
    for number in count(1):
        aside = path.with_name(f"{path.name}.unreadable-{number}")
        if not os.path.lexists(aside):
            break
    _retried(lambda: os.rename(path, aside))
    return aside


def write_witness(ledger: Path, deployment_id: str, heads: Iterable[LedgerHead]) -> Path | None:
    """Replace the witness as a whole. The caller has synced the ledger entries it names.

    A witness that proves nothing is never overwritten. It is renamed, and its new path returned.
    """
    path = witness_path(ledger)
    recorded: list[list[object]] = [[head.entries, head.sha256] for head in dict.fromkeys(heads)]
    data = json.dumps({
        "deployment_id": deployment_id, "heads": recorded, "digest": _digest(deployment_id, recorded),
    }).encode("ascii") + b"\n"
    staged = path.with_name(f"{path.name}.new")
    # One that a stopped process left may belong to another user, so it is not opened again.
    staged.unlink(missing_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if sys.platform == "win32":
        flags |= os.O_BINARY
    aside = None
    try:
        with open(os.open(staged, flags, 0o600), "wb") as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        try:
            read_witness(ledger, deployment_id)
        except WitnessError:
            aside = _set_aside(path)
        _retried(lambda: os.replace(staged, path))
    except BaseException:
        with suppress(OSError):
            staged.unlink()
        raise
    return aside
