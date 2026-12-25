# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid mcp output-port doctor`` reads files only where ``serve`` may read them: by default in
the contract's directory, else under ``--readable-paths``."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.cli import main as cli_main  # noqa: E402

pytestmark = pytest.mark.unit

REFUSED = "is outside --readable-paths"


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    return folder


@pytest.fixture
def outside(tmp_path: Path) -> Path:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    return folder


def _file(path: Path) -> Path:
    path.write_text("loan_id\n1\n")
    return path


def _database(path: Path) -> Path:
    con = duckdb.connect(str(path))
    con.execute("CREATE TABLE loans AS SELECT 1 AS loan_id")
    con.close()
    return path


def _doctor(
    project: Path, location: Dict[str, Any], capsys: pytest.CaptureFixture[str], *flags: str
) -> Dict[str, Any]:
    """The report, whose exit code is checked against its status. A file key that no schema has
    in ``location`` is written under ``properties``."""
    properties = {key: location[key] for key in ("dbFile", "attach") if key in location}
    location = {key: value for key, value in location.items() if key not in properties}
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"table": "loans", **location},
                    "properties": properties,
                },
                "contract": {"schema": [{"name": "loan_id", "type": "integer"}]},
            }
        ],
    }
    (project / "c.yaml").write_text(yaml.safe_dump(contract))
    capsys.readouterr()
    code = cli_main(["mcp", "output-port", "doctor", "c.yaml", "--json", *flags])
    out = capsys.readouterr().out
    report: Dict[str, Any] = json.loads(out[out.index("{") : out.rindex("}") + 1])
    assert code == (0 if report["status"] == "ok" else 1)
    return report


def _driver_load(report: Dict[str, Any]) -> Dict[str, Any]:
    (check,) = (check for check in report["checks"] if check["name"] == "driver_load")
    return check


@pytest.mark.parametrize("key", ["path", "dbFile", "attach"])
def test_a_file_elsewhere_is_refused_the_same_with_and_without_it(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    file = outside / "loans.csv"
    location = {key: [str(file)] if key == "attach" else str(file)}
    without = _doctor(project, location, capsys)
    _database(file) if key != "path" else _file(file)
    assert _doctor(project, location, capsys) == without
    check = _driver_load(without)
    assert without["checks"][-1] == check and check["status"] == "fail"
    assert REFUSED in check["detail"]


def test_a_relative_path_out_of_the_project_is_refused(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _file(outside / "loans.csv")
    report = _doctor(project, {"path": "../elsewhere/loans.csv"}, capsys)
    assert REFUSED in report["checks"][-1]["detail"]


@pytest.mark.skipif(os.name == "nt", reason="a link needs a right most accounts lack")
@pytest.mark.parametrize("key", ["path", "dbFile", "attach"])
def test_a_refused_link_is_named_and_not_where_it_leads(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str], key: str
) -> None:
    (project / "loans.csv").symlink_to(_file(outside / "members.csv"))
    declared = "loans.csv" if key == "path" else str(project / "loans.csv")
    report = _doctor(project, {key: [declared] if key == "attach" else declared}, capsys)
    detail = report["checks"][-1]["detail"]
    assert REFUSED in detail and "loans.csv" in detail
    assert "members" not in detail and "elsewhere" not in detail


def test_a_refused_path_is_named_as_it_is_spelled(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = _doctor(project, {"path": "../project/../elsewhere/loans.csv"}, capsys)
    assert "/project/../project/../elsewhere/loans.csv is outside" in report["checks"][-1]["detail"]


def test_a_file_of_the_project_is_read(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _file(project / "loans.csv")
    for path in ("loans.csv", str(project / "loans.csv")):
        assert _doctor(project, {"path": path}, capsys)["status"] == "ok"
    _database(project / "loans.duckdb")
    database = {"dbFile": str(project / "loans.duckdb")}
    assert _doctor(project, database, capsys)["status"] == "ok"


def test_readable_paths_names_other_directories(
    project: Path, outside: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    location = {"path": str(_file(outside / "loans.csv"))}
    flags = ("--readable-paths", f"{project},{outside}")
    assert _doctor(project, location, capsys, *flags)["status"] == "ok"
    _file(project / "loans.csv")
    only = _doctor(project, {"path": "loans.csv"}, capsys, "--readable-paths", str(outside))
    assert REFUSED in only["checks"][-1]["detail"], "it replaces the default"
