# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify --strict`` accepts a ``scale``, ``shift`` or ``permute`` rule when the run record of
the landing, bound to the digest of the file it wrote, says the rule was applied to that file.

The data cannot show these rules, so a masked file and a copy of the source read alike. The
landing's run record is the evidence, and it counts only for the file whose digest and size it
holds: a record removed, a file changed after landing and an unmasked copy all fail as before.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import logging
import shutil
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners.duckdb.runner import execute_duckdb_build  # noqa: E402
from fluid_build.cli import verify as verify_cmd  # noqa: E402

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


@pytest.fixture(autouse=True)
def _secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", SECRET)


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


def _edit_record(root: Path, edit: Any) -> None:
    path = _record_path(root)
    record = json.loads(path.read_text(encoding="utf-8"))
    edit(record)
    path.write_text(json.dumps(record), encoding="utf-8")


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


def test_the_landing_records_the_digest_of_the_file_it_wrote(tmp_path: Path) -> None:
    _land(tmp_path)

    record = json.loads(_record_path(tmp_path).read_text(encoding="utf-8"))
    (entry,) = record["facets"]["landed"]["files"].values()
    written = tmp_path / "out" / "loans.parquet"
    assert entry["bytes"] == written.stat().st_size
    assert len(entry["sha256"]) == 64


def test_strict_passes_a_masked_file_with_its_run_record(tmp_path: Path) -> None:
    contract = _land(tmp_path)

    assert _verify(contract, "--strict") == 0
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
