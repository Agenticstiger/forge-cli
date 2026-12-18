# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify --strict`` accepts a ``scale``, ``shift`` or ``permute`` rule when the run record
of the landing, bound to the digest of the file it wrote, says the rule was applied to that file.

The data cannot show these rules, so a masked file and a copy of the source read alike. The
landing's run record is the evidence, and it counts only for the file whose digest and size it
holds: a record removed, a file changed after landing and an unmasked copy all fail as before.
It also counts only if this machine wrote it: a record without this machine's check (written by
another machine or an older release, copied in, edited) leaves the rule not checkable.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import logging
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from fluid_build.cli import verify as verify_cmd  # noqa: E402
from fluid_build.util import record_trust  # noqa: E402

pytestmark = pytest.mark.unit

LOG = logging.getLogger("test.verify_masking_evidence")
PRODUCT, BUILD = "library.loans", "ingest"
SECRET = "library-distortion-secret-0123456789abcdef-0123456789"  # pragma: allowlist secret
LOANS = [
    (1, Decimal("0.50"), "fiction", dt.date(2024, 1, 5)),
    (2, Decimal("1.25"), "garden", dt.date(2024, 2, 1)),
    (3, None, "travel", dt.date(2024, 3, 1)),
]
RULES = [
    {"column": "fee", "strategy": "scale"},
    {"column": "borrowed_on", "strategy": "shift"},
    {"column": "shelf", "strategy": "permute"},
]


NOTE = "this machine did not write"  # a record whose check does not hold
NO_CHECK = "carries no check"  # a record with no check at all


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)


@pytest.fixture(autouse=True)
def fluid_home(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The user's own state area, where the record key lives, is a scratch one."""
    home = tmp_path_factory.mktemp("fluid-home")
    monkeypatch.setenv("FLUID_USER_HOME", str(home))
    return home


def _source(root: Path) -> Path:
    path = root / "loans.parquet"
    con = duckdb.connect()
    con.execute(
        "CREATE TABLE loans (loan_id INTEGER, fee DECIMAL(10,2), shelf VARCHAR, borrowed_on DATE)"
    )
    for row in LOANS:
        con.execute("INSERT INTO loans VALUES (?, ?, ?, ?)", list(row))
    con.execute(f"COPY loans TO '{path}' (FORMAT parquet)")
    con.close()
    return path


def _contract(
    root: Path, *, mode: str = "full_refresh", extra_column: bool = False
) -> Dict[str, Any]:
    schema = [
        {"name": "loan_id", "type": "INTEGER"},
        {"name": "fee", "type": "DECIMAL(10,2)"},
        {
            "name": "shelf",
            "type": "VARCHAR",
            "validationRules": [{"type": "enum", "constraint": "fiction,garden,travel"}],
        },
        {"name": "borrowed_on", "type": "DATE"},
    ]
    if extra_column:
        schema.append({"name": "branch", "type": "VARCHAR"})
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": PRODUCT,
        "name": "Loans",
        "builds": [
            {
                "id": BUILD,
                "pattern": "acquisition",
                "engine": "duckdb",
                "properties": {
                    "source": {
                        "kind": "filesystem",
                        "mode": mode,
                        "connection": {"uri": str(_source(root))},
                        "reader": {"format": "parquet"},
                        "streams": ["loans"],
                    },
                    "sink": {"format": "parquet"},
                },
                "outputs": ["loans"],
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "./out/loans.parquet"},
                },
                "policy": {"privacy": {"masking": RULES}},
                "contract": {"schema": schema},
            }
        ],
    }


def _land(root: Path, **kwargs: Any) -> Path:
    contract = _contract(root, **kwargs)
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    assert execute_duckdb_build(contract["builds"][0], contract, root) == 0
    return path


def _record_path(root: Path) -> Path:
    (path,) = (root / ".fluid" / "runs" / PRODUCT / BUILD / "runs").glob("*.json")
    return path


def _edit_record(root: Path, edit: Any, *, sign: bool = True) -> None:
    """Edit the stored record and, by default, sign it again as this machine's apply would, so
    a test of one field tests that field and not the missing check."""
    path = _record_path(root)
    record = json.loads(path.read_text(encoding="utf-8"))
    edit(record)
    record = record_trust.sign(record) if sign else record
    path.write_text(json.dumps(record), encoding="utf-8")


def _unsigned(record: Dict[str, Any]) -> None:
    record.pop(record_trust.FIELD, None)


def _replace_output_with_source_and_vouch(root: Path) -> None:
    """The file a committed record would claim: an unmasked copy of the source, listed by its
    digest and size in the record, which is then edited to say so."""
    written = root / "out" / "loans.parquet"
    shutil.copyfile(root / "loans.parquet", written)
    digest = hashlib.sha256(written.read_bytes()).hexdigest()

    def vouch(record: Dict[str, Any]) -> None:
        for entry in record["facets"]["landed"]["files"].values():
            entry["sha256"], entry["bytes"] = digest, written.stat().st_size

    _edit_record(root, vouch, sign=False)


def _verify(contract: Path, *flags: str) -> int:
    parser = argparse.ArgumentParser(prog="fluid")
    sub = parser.add_subparsers(dest="cmd")
    verify_cmd.register(sub)
    argv: List[str] = [
        "verify",
        str(contract),
        "--out",
        str(contract.parent / "report.json"),
        *flags,
    ]
    return verify_cmd.run(parser.parse_args(argv), LOG)


def _masking(root: Path) -> Dict[str, Any]:
    doc = json.loads((root / "report.json").read_text(encoding="utf-8"))
    return doc["results"]["loans"]["dimensions"]["masking"]


def _flat(text: str) -> str:
    """Rich wraps at the terminal width: one line of words."""
    return " ".join(text.split())


def test_the_landing_signs_the_record_it_stores(tmp_path: Path) -> None:
    _land(tmp_path)

    stored = json.loads(_record_path(tmp_path).read_text(encoding="utf-8"))
    assert record_trust.FIELD in stored
    assert record_trust.is_trusted(stored)


def test_the_landing_records_the_digest_of_the_file_it_wrote(tmp_path: Path) -> None:
    _land(tmp_path)

    record = json.loads(_record_path(tmp_path).read_text(encoding="utf-8"))
    (entry,) = record["facets"]["landed"]["files"].values()
    written = tmp_path / "out" / "loans.parquet"
    assert entry["bytes"] == written.stat().st_size
    assert len(entry["sha256"]) == 64


def test_strict_passes_a_masked_file_with_its_run_record(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)

    assert _verify(contract, "--strict") == 0
    out = _flat(capsys.readouterr().out)
    assert NOTE not in out and NO_CHECK not in out
    masking = _masking(tmp_path)
    assert masking["status"] == "match"
    assert {c["column"] for c in masking["columns"]} == {"fee", "borrowed_on", "shelf"}
    for column in masking["columns"]:
        assert column["status"] == "pass"
        assert column["evidence"]["source"] == "run record"
        assert "not checkable" not in masking["message"]


def test_strict_fails_when_the_run_record_is_removed(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    shutil.rmtree(tmp_path / ".fluid")

    assert _verify(contract, "--strict") == 1


def test_strict_fails_a_file_changed_after_landing(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    written = tmp_path / "out" / "loans.parquet"
    con = duckdb.connect()
    con.execute(
        f"COPY (SELECT * FROM read_parquet('{written.as_posix()}') ORDER BY loan_id DESC) "
        f"TO '{(tmp_path / 'changed.parquet').as_posix()}' (FORMAT parquet)"
    )
    con.close()
    shutil.copyfile(tmp_path / "changed.parquet", written)

    assert _verify(contract, "--strict") == 1


def test_strict_fails_an_unmasked_copy_of_the_source(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    shutil.copyfile(tmp_path / "loans.parquet", tmp_path / "out" / "loans.parquet")

    assert _verify(contract, "--strict") == 1


def test_a_record_that_lists_another_strategy_is_not_evidence(tmp_path: Path) -> None:
    contract = _land(tmp_path)

    def swap(record: Dict[str, Any]) -> None:
        record["facets"]["masking"]["columns"]["fee"]["strategy"] = "shift"

    _edit_record(tmp_path, swap)

    assert _verify(contract, "--strict") == 1


def test_a_record_of_a_failed_run_is_not_evidence(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    _edit_record(tmp_path, lambda record: record.update(state="failed"))

    assert _verify(contract, "--strict") == 1


def test_a_record_of_an_append_run_is_not_evidence(tmp_path: Path) -> None:
    contract = _land(tmp_path)

    def append(record: Dict[str, Any]) -> None:
        record["facets"]["landed"]["mode"] = "incremental_append"

    _edit_record(tmp_path, append)

    assert _verify(contract, "--strict") == 1


def test_a_record_for_another_expose_is_not_evidence(tmp_path: Path) -> None:
    contract = _land(tmp_path)

    def other(record: Dict[str, Any]) -> None:
        record["facets"]["masking"]["expose"] = "returns"

    _edit_record(tmp_path, other)

    assert _verify(contract, "--strict") == 1


def test_evidence_does_not_hide_drift_under_strict(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    doc = yaml.safe_load(contract.read_text(encoding="utf-8"))
    doc["exposes"][0]["contract"]["schema"].append({"name": "branch", "type": "VARCHAR"})
    contract.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")

    assert _verify(contract, "--strict") == 1


def test_without_strict_a_missing_record_still_reads_not_checkable(tmp_path: Path) -> None:
    contract = _land(tmp_path)
    shutil.rmtree(tmp_path / ".fluid")

    _verify(contract)  # exit code: the missing record also fails the acquisition probe
    entries = {c["column"]: c for c in _masking(tmp_path)["columns"]}
    assert entries["fee"]["status"] == "info" and "evidence" not in entries["fee"]
    assert "evidence" not in entries["shelf"]


def test_a_masked_file_with_its_record_passes_from_another_working_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _land(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    assert _verify(contract, "--strict") == 0


def test_the_record_holds_no_secret(tmp_path: Path) -> None:
    _land(tmp_path)

    assert SECRET not in _record_path(tmp_path).read_text(encoding="utf-8")


def test_an_unusable_product_id_or_an_oversized_record_is_not_read(tmp_path: Path) -> None:
    """The contract's id names a folder under ``.fluid/runs``: a separator or a NUL byte reads
    nothing, and a record far larger than any forge writes is skipped, not parsed."""
    from fluid_build.cli import _verify_masking as vm

    now = {"sha256": "0" * 64, "bytes": 1}
    for product in ("a/b", "..", "a\x00b", ""):
        landed = vm.LandedFile(product, "loans", tmp_path / "f", tmp_path)
        assert vm._find_record(landed, now) is None

    runs = tmp_path / ".fluid" / "runs" / PRODUCT / BUILD / "runs"
    runs.mkdir(parents=True)
    (runs / "big.json").write_text(" " * (vm._MAX_RECORD_BYTES + 1) + "{}", encoding="utf-8")
    assert vm._find_record(vm.LandedFile(PRODUCT, "loans", tmp_path / "f", tmp_path), now) is None


# ── the record counts only if this machine wrote it ─────────────────────────────────────────


def _masking_statuses(root: Path) -> Dict[str, str]:
    return {c["column"]: c["status"] for c in _masking(root)["columns"]}


def test_a_committed_record_with_no_check_is_not_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unmasked file and a record written by hand to list it: nothing to trust."""
    contract = _land(tmp_path)
    _replace_output_with_source_and_vouch(tmp_path)
    _edit_record(tmp_path, _unsigned, sign=False)
    copy = _record_path(tmp_path)
    shutil.copyfile(copy, copy.with_name("zz-copy.json"))  # a second one: still one note
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1

    out = _flat(capsys.readouterr().out)
    assert out.count(NO_CHECK) == 1
    statuses = _masking_statuses(tmp_path)
    assert statuses["fee"] == statuses["borrowed_on"] == "info"
    assert not any("evidence" in c for c in _masking(tmp_path)["columns"])
    digest = hashlib.sha256((tmp_path / "out" / "loans.parquet").read_bytes()).hexdigest()
    assert digest not in out


def test_the_note_comes_once_for_a_run_that_checks_several_exposes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    _edit_record(tmp_path, _unsigned, sign=False)
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    assert _flat(capsys.readouterr().out).count(NO_CHECK) == 1
    assert _verify(contract, "--strict") == 1  # a new run says it again
    assert _flat(capsys.readouterr().out).count(NO_CHECK) == 1


def test_a_record_signed_under_another_key_is_not_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    other = tmp_path / "other-home"
    other.mkdir()
    monkeypatch.setenv("FLUID_USER_HOME", str(other))
    record_trust.sign({})  # this machine, as another account, has a key of its own
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    assert _flat(capsys.readouterr().out).count(NOTE) == 1


def test_a_record_is_not_evidence_where_this_machine_has_no_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    contract = _land(tmp_path)
    monkeypatch.setenv("FLUID_USER_HOME", str(tmp_path / "no-key-here"))

    assert _verify(contract, "--strict") == 1
    assert not (tmp_path / "no-key-here").exists()  # verify never makes the key


@pytest.mark.parametrize("what", ["digest", "path"])
def test_a_signed_record_that_was_edited_is_not_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], what: str
) -> None:
    """The edit leaves the record vouching for the file on disk; only the check breaks."""
    contract = _land(tmp_path)
    if what == "digest":
        _replace_output_with_source_and_vouch(tmp_path)
    else:

        def respell(record: Dict[str, Any]) -> None:
            for entry in record["facets"]["landed"]["files"].values():
                head, _, name = entry["path"].rpartition("/")
                entry["path"] = f"{head}/./{name}"  # the same file, another spelling

        _edit_record(tmp_path, respell, sign=False)
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    assert _flat(capsys.readouterr().out).count(NOTE) == 1


def test_a_record_that_vouches_for_the_file_passes_once_it_is_signed(tmp_path: Path) -> None:
    """The two edits above, signed by this machine's key, are evidence again: the check is the
    only thing that separates them."""
    contract = _land(tmp_path)
    _replace_output_with_source_and_vouch(tmp_path)
    _edit_record(tmp_path, lambda record: None)  # signs the edited record

    assert _verify(contract, "--strict") == 0


def test_a_record_from_before_records_carried_a_check_is_not_evidence(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    _edit_record(tmp_path, _unsigned, sign=False)
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    assert _flat(capsys.readouterr().out).count(NO_CHECK) == 1


def test_an_untrusted_record_leaves_what_no_record_leaves(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The outcome is the one a rule with no record at all gets: same exit code, same report."""
    none, untrusted = tmp_path / "none", tmp_path / "untrusted"
    none.mkdir()
    untrusted.mkdir()
    without = _land(none)
    shutil.rmtree(none / ".fluid")
    with_record = _land(untrusted)
    _edit_record(untrusted, _unsigned, sign=False)
    capsys.readouterr()

    assert _verify(without, "--strict") == _verify(with_record, "--strict") == 1

    assert _masking(untrusted) == _masking(none)
    entries = {c["column"]: c for c in _masking(none)["columns"]}
    assert entries["fee"]["status"] == "info" and "evidence" not in entries["fee"]
    flat = _flat(capsys.readouterr().out)
    assert flat.count(NO_CHECK) == 1  # said for the second run only; none for the missing record


def test_no_note_when_there_is_no_record_at_all(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    shutil.rmtree(tmp_path / ".fluid")
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    out = _flat(capsys.readouterr().out)
    assert NOTE not in out and NO_CHECK not in out


def test_a_trusted_record_wins_over_an_untrusted_one_beside_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Both records vouch for the file; the newest one has no check. The evidence the report
    names is the older, trusted one, so an untrusted newest record winning would show here."""
    contract = _land(tmp_path)
    real = _record_path(tmp_path)
    trusted_run = json.loads(real.read_text(encoding="utf-8"))["run_id"]
    forged = json.loads(real.read_text(encoding="utf-8"))
    forged.pop(record_trust.FIELD)
    forged["run_id"] = "9999-newest"
    real.with_name("9999-newest.json").write_text(json.dumps(forged), encoding="utf-8")
    capsys.readouterr()

    assert _verify(contract, "--strict") == 0

    out = _flat(capsys.readouterr().out)
    assert NOTE not in out and NO_CHECK not in out
    for column in _masking(tmp_path)["columns"]:
        assert column["evidence"]["run_id"] == trusted_run != "9999-newest"


def test_a_signed_record_whose_check_fails_says_this_machine_did_not_write_it(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    _replace_output_with_source_and_vouch(tmp_path)  # edited, the old check left in place
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1

    out = _flat(capsys.readouterr().out)
    assert out.count(NOTE) == 1 and NO_CHECK not in out


def _two_exposes(root: Path) -> Path:
    """The contract of ``_land`` with a second build and expose of the same shape."""
    contract = _contract(root)
    second_build = json.loads(json.dumps(contract["builds"][0]))
    second_build.update(id="ingest-returns", outputs=["returns"])
    second_expose = json.loads(json.dumps(contract["exposes"][0]))
    second_expose["exposeId"] = "returns"
    second_expose["binding"]["location"]["path"] = "./out/returns.parquet"
    contract["builds"].append(second_build)
    contract["exposes"].append(second_expose)
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    for build in contract["builds"]:
        assert execute_duckdb_build(build, contract, root) == 0
    return path


def test_two_exposes_with_an_untrusted_record_each_get_one_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _two_exposes(tmp_path)
    for record_file in (tmp_path / ".fluid" / "runs" / PRODUCT).glob("*/runs/*.json"):
        record = json.loads(record_file.read_text(encoding="utf-8"))
        record.pop(record_trust.FIELD)
        record_file.write_text(json.dumps(record), encoding="utf-8")
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1

    doc = json.loads((tmp_path / "report.json").read_text(encoding="utf-8"))
    for expose in ("loans", "returns"):  # both were read, each found its untrusted record
        entries = doc["results"][expose]["dimensions"]["masking"]["columns"]
        assert all("evidence" not in c for c in entries)
    assert _flat(capsys.readouterr().out).count(NO_CHECK) == 1


def test_two_verify_runs_in_one_process_each_give_the_note(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    contract = _land(tmp_path)
    _replace_output_with_source_and_vouch(tmp_path)  # edited, the old check left in place
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1
    first = _flat(capsys.readouterr().out)
    assert _verify(contract, "--strict") == 1
    second = _flat(capsys.readouterr().out)

    assert first.count(NOTE) == 1 and second.count(NOTE) == 1


def test_a_note_made_outside_a_run_is_said_once_and_each_run_starts_afresh(
    capsys: pytest.CaptureFixture[str],
) -> None:
    said = [("loans.json", True)]
    verify_cmd._note_untrusted_run_record(said)
    verify_cmd._note_untrusted_run_record(said)
    assert _flat(capsys.readouterr().out).count(NOTE) == 1

    token = verify_cmd._UNTRUSTED_RECORD_NOTED.set([])  # what ``run`` does at its start
    try:
        verify_cmd._note_untrusted_run_record(said)
        assert _flat(capsys.readouterr().out).count(NOTE) == 1
    finally:
        verify_cmd._UNTRUSTED_RECORD_NOTED.reset(token)


def test_a_record_that_lists_no_landed_files_is_stored_signed_and_bound(tmp_path: Path) -> None:
    """The state store signs and binds every record it keeps, a landing under no masking rule
    included: the record lists no files and still names its product and build."""
    contract = _contract(tmp_path)
    del contract["exposes"][0]["policy"]
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    assert execute_duckdb_build(contract["builds"][0], contract, tmp_path) == 0

    record = json.loads(_record_path(tmp_path).read_text(encoding="utf-8"))
    assert "files" not in record["facets"]["landed"]
    assert record_trust.is_trusted_for(record, PRODUCT, BUILD)


def test_a_record_that_lists_landed_files_is_signed_and_one_that_lists_none_is_not(
    tmp_path: Path,
) -> None:
    from fluid_build.build_runners.duckdb.runner import _signed_if_it_lists_landed_files

    none = {"run_id": "r", "facets": {"landed": {"mode": "full_refresh"}}}
    empty = {"run_id": "r", "facets": {"landed": {"files": {}}}}
    some = {"run_id": "r", "facets": {"landed": {"files": {"s": {"path": "p"}}}}}

    assert _signed_if_it_lists_landed_files(none) is none
    assert _signed_if_it_lists_landed_files(empty) is empty
    signed = _signed_if_it_lists_landed_files(some)
    assert record_trust.is_trusted(signed)


def test_a_machine_that_can_keep_no_key_says_how_to_fix_it_and_verify_says_no_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A home that cannot be written: the run still lands, its record is stored unsigned, the
    warning names FLUID_USER_HOME, and ``verify`` calls the record one with no check."""
    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the home should be", encoding="utf-8")
    monkeypatch.setenv("FLUID_USER_HOME", str(blocked))
    with caplog.at_level(logging.WARNING):
        contract = _land(tmp_path)

    warned = [r.getMessage() for r in caplog.records if "FLUID_USER_HOME" in r.getMessage()]
    assert warned
    assert record_trust.FIELD not in json.loads(_record_path(tmp_path).read_text("utf-8"))
    capsys.readouterr()

    assert _verify(contract, "--strict") == 1

    out = _flat(capsys.readouterr().out)
    assert out.count(NO_CHECK) == 1 and NOTE not in out


def test_the_untrusted_records_are_listed_for_the_caller_and_never_trusted(
    tmp_path: Path,
) -> None:
    from fluid_build.build_runners._landed_files import file_digest
    from fluid_build.cli import _verify_masking as vm

    _land(tmp_path)
    _edit_record(tmp_path, _unsigned, sign=False)
    landed = vm.LandedFile(PRODUCT, "loans", tmp_path / "out" / "loans.parquet", tmp_path)
    now = file_digest(landed.path)

    untrusted: List[Tuple[str, bool]] = []
    assert vm._find_record(landed, now, untrusted=untrusted) is None
    assert untrusted == [(_record_path(tmp_path).name, False)]


def test_strict_help_says_the_evidence_is_a_record_this_machine_wrote() -> None:
    parser = argparse.ArgumentParser(prog="fluid")
    sub = parser.add_subparsers(dest="cmd")
    verify_cmd.register(sub)
    text = _flat(sub.choices["verify"].format_help())

    assert "this machine's own apply wrote it" in text
    assert "from another machine or an older release is not used" in text
