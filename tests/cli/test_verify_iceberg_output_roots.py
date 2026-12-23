# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` asks where the landed file of a local Iceberg output lies before it reads it.

A local Iceberg output is checked by the Parquet file its publish sent. Whether that file is there,
and whether it is the one that was sent, is asked only for a file the contract may declare.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")
pytest.importorskip("pyiceberg")
pytest.importorskip("pyarrow")

from fluid_build.cli import main as cli_main  # noqa: E402
from fluid_build.cli.verify import _unpublished_table, _verify_local_file  # noqa: E402
from fluid_build.providers.local import iceberg_publish  # noqa: E402

pytestmark = pytest.mark.unit

ALLOWED = "FLUID_DUCKDB_ALLOWED_DIRS"
REFUSED = "resolves outside the directories it may read and write"
NO_RECORD = "no publish of iceberg.loans is recorded"
_LINKS = pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv(ALLOWED, raising=False)
    monkeypatch.setenv("COLUMNS", "300")
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    return folder / "loans.parquet"


def _contract(path: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"owner": {"team": "library"}},
        "builds": [
            {
                "id": "load",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS loan_id"},
            }
        ],
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "iceberg",
                    "location": {
                        "catalog": "rest",
                        "uri": "http://localhost:8181/catalog",
                        "warehouse": "demo",
                        "database": "iceberg",
                        "table": "loans",
                        "path": path,
                    },
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }


def _verify(project: Path, path: str, capsys: pytest.CaptureFixture[str]) -> Dict[str, Any]:
    """What the report says of the output."""
    (project / "c.yaml").write_text(yaml.safe_dump(_contract(path)))
    assert cli_main(["verify", "c.yaml", "--out", "report.json"]) == 1
    capsys.readouterr()
    report = json.loads((project / "report.json").read_text(encoding="utf-8"))
    said: Dict[str, Any] = report["results"]["loans"]
    return said


def _absolute(project: Path, file: Path) -> str:
    return str(file)


def _relative(project: Path, file: Path) -> str:
    return os.path.relpath(file, project)


def _variable(project: Path, file: Path) -> str:
    return "{{ env.LOANS_DIR }}/" + file.name


def _without_suffix(project: Path, file: Path) -> str:
    """The provider lands it with ``.parquet``."""
    return str(file.with_suffix(""))


def _linked_folder(project: Path, file: Path) -> str:
    (project / "data").symlink_to(file.parent, target_is_directory=True)
    return f"data/{file.name}"


WAYS = [
    pytest.param(_absolute, id="absolute"),
    pytest.param(_relative, id="relative"),
    pytest.param(_variable, id="variable"),
    pytest.param(_without_suffix, id="without-suffix"),
    pytest.param(_linked_folder, id="linked-folder", marks=_LINKS),
]


@pytest.mark.parametrize("way", WAYS)
def test_a_file_elsewhere_is_refused_the_same_with_and_without_it(
    project: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    way: Any,
) -> None:
    monkeypatch.setenv("LOANS_DIR", str(outside.parent))
    declared = way(project, outside)
    without = _verify(project, declared, capsys)
    outside.write_bytes(b"rows")
    with_a_file = _verify(project, declared, capsys)
    assert with_a_file == without
    assert without["status"] == "error" and REFUSED in without["error"]


def test_nothing_compares_a_file_elsewhere_with_the_publish(
    project: Path, outside: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    outside.write_bytes(b"rows")
    asked: List[str] = []
    monkeypatch.setattr(
        iceberg_publish, "publish_state", lambda _e, _r, source: asked.append(source)
    )
    expose = _contract(str(outside))["exposes"][0]
    refusal = _unpublished_table(expose, project)
    assert refusal is not None and REFUSED in refusal["error"]
    assert asked == []
    monkeypatch.setenv(ALLOWED, str(outside.parent))
    assert _unpublished_table(expose, project) is None
    assert asked == [str(outside)]


@pytest.mark.parametrize("allowed", [False, True], ids=["project", "operator"])
def test_a_file_the_contract_may_declare_is_compared_as_before(
    project: Path,
    outside: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    allowed: bool,
) -> None:
    file = outside if allowed else project / "loans.parquet"
    if allowed:
        monkeypatch.setenv(ALLOWED, str(outside.parent))
    file.write_bytes(b"rows")
    assert NO_RECORD in _verify(project, str(file), capsys)["error"]


@pytest.mark.parametrize("fmt", ["iceberg", "parquet"])
def test_a_way_through_another_folder_does_not_say_whether_it_is_there(
    project: Path, outside: Path, fmt: str
) -> None:
    """The path leads out of the project and back: only where it ends is looked at."""
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 1 AS loan_id) TO '{project / 'loans.parquet'}' (FORMAT parquet)")
    con.close()
    expose = _contract(f"{outside.parent}/members/../../project/loans.parquet")["exposes"][0]
    if fmt == "parquet":
        expose["binding"] = {**expose["binding"], "format": fmt}

    def said() -> Any:
        found = _unpublished_table(expose, project)
        return found or _verify_local_file("loans", expose, fmt, project)

    without = said()
    (outside.parent / "members").mkdir()
    assert said() == without
    assert (NO_RECORD in without["error"]) if fmt == "iceberg" else without["status"] == "match"


def test_a_refused_file_is_the_result_whatever_the_file_check_would_read(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The publish strips the space of a path, the file check does not."""
    declared = f" {outside}"
    spelled = project / declared
    spelled.parent.mkdir(parents=True)
    con = duckdb.connect()
    con.execute(f"COPY (SELECT 1 AS loan_id) TO '{spelled}' (FORMAT parquet)")
    con.close()
    said = _verify(project, declared, capsys)
    assert said["status"] == "error" and REFUSED in said["error"]
