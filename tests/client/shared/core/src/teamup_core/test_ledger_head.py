"""The recorded head of a ledger and its witness file (#816)."""

import hashlib
import json
import os

import pytest
from teamup_core import reconciliation_ledger
from teamup_core._ledger_head import (
    EMPTY_HEAD,
    HeadCheck,
    LedgerHead,
    WitnessError,
    applied_all_that_is_missing,
    read_witness,
    witness_path,
    write_witness,
)
from teamup_core.reconciliation_ledger import (
    VALID_DECISION_KINDS,
    ReconciliationLedger,
    ReconciliationLedgerError,
    load_and_verify_ledger,
)

LINES = [b'{"seq":1}\n', b'{"seq":2}\n', b'{"seq":3}\n']


def head_of(lines):
    return LedgerHead(len(lines), hashlib.sha256(b"".join(lines)).hexdigest())


def missing(lines, *recorded):
    check = HeadCheck(recorded)
    for line in lines:
        check.add(line)
    assert check.head == head_of(lines)
    return check.missing


@pytest.mark.parametrize("held", range(4))
def test_a_ledger_that_is_whole_or_ahead_holds_the_recorded_head(held):
    assert missing(LINES, head_of(LINES[:held])) == []


@pytest.mark.parametrize("lines", [
    [], LINES[:1], LINES[:2], LINES[1:], [*LINES[:2], b'{"seq":4}\n'],
    [LINES[0], LINES[2], LINES[1]], [LINES[0], b'{"seq":2} \n', LINES[2]],
], ids=["emptied", "cut", "cut by one", "first gone", "replaced", "reordered", "one byte more"])
def test_any_other_ledger_lacks_it(lines):
    assert missing(lines, head_of(LINES)) == [head_of(LINES)]


def test_each_recorded_head_is_judged_by_itself():
    assert missing(LINES[:2], EMPTY_HEAD, head_of(LINES[:1]), head_of(LINES)) == [head_of(LINES)]
    other = LedgerHead(2, "0" * 64)  # two histories of the same length
    assert missing(LINES, head_of(LINES[:2]), other) == [other]


def test_the_head_covers_the_bytes_that_the_ledger_writes(tmp_path):
    path = tmp_path / "ledger"
    ledger = ReconciliationLedger(path, "pilot")
    for kind in sorted(VALID_DECISION_KINDS):
        access = "member" if kind == "member_access_ended" else "password"
        ledger.append(kind, {"before": [], "access": access, "later": {"field": 1}}, "2026-12-27T00:00:00Z")
    lines = path.read_bytes().splitlines(keepends=True)
    assert len(lines) == len(VALID_DECISION_KINDS)
    assert missing(lines, head_of(lines)) == []
    # A field that this release ignores is protected too.
    changed = json.dumps({**json.loads(lines[0]), "replaces": 1}).encode() + b"\n"
    assert missing([changed, *lines[1:]], head_of(lines)) == [head_of(lines)]


def test_a_kind_of_a_later_release_changes_nothing_about_the_head(tmp_path, monkeypatch):
    path = tmp_path / "ledger"
    ledger = ReconciliationLedger(path, "pilot")
    monkeypatch.setattr(reconciliation_ledger, "VALID_DECISION_KINDS", VALID_DECISION_KINDS | {"of_later"})
    for kind in ("account_disabled", "of_later", "account_disabled"):
        ledger.append(kind, {"owner_id": "x"}, "2026-12-27T00:00:00Z")
    lines = path.read_bytes().splitlines(keepends=True)
    assert missing(lines, head_of(lines[:2]), head_of(lines)) == []
    assert missing(lines[:1], head_of(lines[:2])) == [head_of(lines[:2])]
    # A release that does not know the kind says that, and nothing about a loss.
    monkeypatch.undo()
    with pytest.raises(ReconciliationLedgerError) as error:
        load_and_verify_ledger(path, expected_deployment_id="pilot", check=HeadCheck([head_of(lines)]))
    assert "not complete" not in str(error.value)


def test_the_witness_keeps_every_head_and_no_file_is_no_head(tmp_path):
    ledger = tmp_path / "ledger"
    assert read_witness(ledger, "pilot") == []
    write_witness(ledger, "pilot", [head_of(LINES[:1])])
    write_witness(ledger, "pilot", [head_of(LINES), head_of(LINES[:2]), head_of(LINES)])
    assert read_witness(ledger, "pilot") == [head_of(LINES), head_of(LINES[:2])]
    assert not ledger.exists()
    assert [path.name for path in tmp_path.iterdir()] == ["ledger.head"]


def test_a_link_and_its_target_have_one_witness(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (real / "ledger").touch()
    try:
        (tmp_path / "link").symlink_to(real / "ledger")
    except OSError:
        pytest.skip("this account may not create links")
    write_witness(tmp_path / "link", "pilot", [head_of(LINES)])
    assert read_witness(real / "ledger", "pilot") == [head_of(LINES)]


def test_a_witness_that_proves_nothing_is_named(tmp_path):
    ledger = tmp_path / "ledger"
    write_witness(ledger, "pilot", [head_of(LINES)])
    path = witness_path(ledger)
    whole = path.read_bytes()
    with pytest.raises(WitnessError, match="another deployment"):
        read_witness(ledger, "other")
    changed = whole.replace(b"[[3,", b"[[4,")
    assert changed != whole
    for data in (b"", b"\xff", b"[]", b"{}", b"null", whole[:-5], changed):
        path.write_bytes(data)
        with pytest.raises(WitnessError, match="damaged"):
            read_witness(ledger, "pilot")
    path.unlink()
    assert write_witness(ledger, "pilot", [head_of(LINES)]) is None
    path.unlink()
    path.mkdir()
    with pytest.raises(WitnessError, match="could not be read"):
        read_witness(ledger, "pilot")


@pytest.mark.parametrize("step", ["open", "fsync", "replace"])
def test_a_failed_write_keeps_the_witness_before_it(tmp_path, monkeypatch, step):
    ledger = tmp_path / "ledger"
    write_witness(ledger, "pilot", [head_of(LINES[:1])])

    def fail(*_args, **_options):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, step, fail)
        with pytest.raises(OSError, match="No space"):
            write_witness(ledger, "pilot", [head_of(LINES)])
    assert read_witness(ledger, "pilot") == [head_of(LINES[:1])]
    assert [path.name for path in tmp_path.iterdir()] == ["ledger.head"]
    write_witness(ledger, "pilot", [head_of(LINES)])
    assert read_witness(ledger, "pilot") == [head_of(LINES)]


def test_a_witness_that_proves_nothing_is_kept_beside_the_new_one(tmp_path):
    ledger = tmp_path / "ledger"
    path = witness_path(ledger)
    for number, data in enumerate((b"", b"damaged"), start=1):
        path.write_bytes(data)
        aside = write_witness(ledger, "pilot", [head_of(LINES)])
        assert aside == tmp_path / f"ledger.head.unreadable-{number}"
        assert aside.read_bytes() == data
        assert read_witness(ledger, "pilot") == [head_of(LINES)]
    write_witness(ledger, "other", [head_of(LINES[:1])])
    assert read_witness(tmp_path / "ledger", "other") == [head_of(LINES[:1])]
    path.unlink()
    (tmp_path / "ledger.head.unreadable-3").rename(path)  # that of the first deployment
    assert read_witness(ledger, "pilot") == [head_of(LINES)]


def test_what_a_stopped_process_left_does_not_stop_the_witness(tmp_path):
    ledger = tmp_path / "ledger"
    left = tmp_path / "ledger.head.new"
    left.write_bytes(b"part")
    if os.name != "nt":  # there a file that is read-only cannot be deleted either
        left.chmod(0o400)
    write_witness(ledger, "pilot", [head_of(LINES)])
    assert read_witness(ledger, "pilot") == [head_of(LINES)]
    assert not left.exists()


OWN = [head_of(LINES[:1]), head_of(LINES[:2]), head_of(LINES)]


def test_a_database_that_applied_every_missing_entry_proves_it():
    for found in OWN[:2]:
        assert applied_all_that_is_missing(OWN, OWN[-1:], OWN[-1:], found)


OTHER = LedgerHead(4, "0" * 64)


@pytest.mark.parametrize(("own", "witness", "missing", "found"), [
    ([], OWN[-1:], OWN[-1:], OWN[0]),
    (OWN, [], OWN[-1:], OWN[0]),
    (OWN, [OTHER], OWN[-1:], OWN[0]),
    (OWN, [OWN[-1], OTHER], [OWN[-1], OTHER], OWN[0]),
    (OWN, [OWN[1], OTHER], [OTHER], OWN[1]),
    (OWN, OWN[-1:], OWN[-1:], LedgerHead(2, "0" * 64)),
    (OWN[1:], OWN[-1:], OWN[-1:], OWN[0]),
], ids=[
    "no head", "no witness", "the witness knows a later entry", "another loss as well",
    "only another loss", "the ledger has another entry", "from before the first head",
])
def test_in_every_other_case_nothing_is_proven(own, witness, missing, found):
    assert not applied_all_that_is_missing(own, witness, missing, found)
