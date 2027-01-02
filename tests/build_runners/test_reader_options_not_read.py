# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``source.reader.options`` that no reader gets. DuckDB was given those of a CSV source, and nobody
said that the options of a JSON or a Parquet source, and every one of a dlt build, did nothing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

import fluid_build.cli as cli_mod  # noqa: E402
from fluid_build.api.source import SourceSpec  # noqa: E402
from fluid_build.build_runners._source_format import options_not_read  # noqa: E402
from fluid_build.build_runners.dlt.runner import execute_dlt_build  # noqa: E402
from fluid_build.cli.validate import run as validate_run  # noqa: E402

from .test_duckdb_csv_declared_types import PREVIEW, contract, load, put  # noqa: E402
from .test_source_file_format import stand_in_for_dlt_files  # noqa: E402

VERSIONS = ["0.7.7", PREVIEW]
OPTIONS = {"sample_size": -1, "records": "true"}
FILES = {"json": '{"id": 1}\n', "ndjson": '{"id": 1}\n', "csv": "id\n1\n"}


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    (tmp_path / "pyproject.toml").touch()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    return tmp_path


def _document(
    version: str, streams: List[str], options: Dict[str, Any], fmt: Optional[str] = None
) -> Dict[str, Any]:
    document = contract(version, columns={"id": "bigint"}, streams=streams)
    reader = {"options": options, **({"format": fmt} if fmt else {})}
    document["builds"][0]["properties"]["source"]["reader"] = reader
    return document


def _file(kind: str) -> str:
    if kind == "parquet":
        duckdb.connect().execute("COPY (SELECT 1::BIGINT AS id) TO 'a.parquet' (FORMAT parquet)")
    else:
        put(f"a.{kind}", FILES[kind])
    return f"./a.{kind}"


def _told(caplog: pytest.LogCaptureFixture) -> List[str]:
    return [m for m in caplog.messages if "reader.option_not_read" in m]


def _validated(document: Dict[str, Any], capsys: pytest.CaptureFixture) -> List[Dict[str, Any]]:
    path = Path("contract.fluid.yaml")
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    command = ["validate", str(path), "--offline", "--format", "json"]
    validate_run(cli_mod.build_parser().parse_args(command), logging.getLogger("test"))
    issues = json.loads(capsys.readouterr().out).get("issues", [])
    return [issue for issue in issues if "source.reader.options" in issue["message"]]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["json", "ndjson", "parquet"])
def test_a_run_names_them(
    work: Path, caplog: pytest.LogCaptureFixture, kind: str, version: str
) -> None:
    assert load(_document(version, [_file(kind)], OPTIONS), work) == 0
    assert _told(caplog) == [
        "duckdb.reader.option_not_read option=sample_size,records: DuckDB is given the options of "
        "a CSV source only. Take them away. Declare the types of the columns in the expose's "
        "contract.schema."
    ]


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("kind", ["json", "ndjson", "parquet"])
def test_validate_names_them(
    work: Path, capsys: pytest.CaptureFixture, kind: str, version: str
) -> None:
    (issue,) = _validated(_document(version, [_file(kind)], OPTIONS), capsys)
    assert issue["severity"] == "warning"
    assert "builds[0] (load): source.reader.options sample_size, records: not read." in (
        issue["message"]
    )


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize(
    ("streams", "options", "fmt"),
    [
        (["./a.csv"], {"delim": ";"}, None),
        (["./a.dat"], {"delim": ";"}, "csv"),
        (["./a.csv", "./b.json"], {"delim": ";"}, None),
        (["./a.json"], {}, None),
    ],
)
def test_nothing_is_said_of_options_that_are_read(
    work: Path,
    capsys: pytest.CaptureFixture,
    streams: List[str],
    options: Dict[str, Any],
    fmt: Optional[str],
    version: str,
) -> None:
    assert _validated(_document(version, streams, options, fmt), capsys) == []


@pytest.mark.own_version  # it says what a contract before FLUID 0.8 does
@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("given", [{"id": "BIGINT"}, ["BIGINT"], None])
def test_a_list_a_mapping_or_null_for_a_csv_source(
    work: Path,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture,
    given: Any,
    version: str,
) -> None:
    """A contract before FLUID 0.8 is not read as it declares, so there is no advice for it."""
    document = _document(version, [_file("csv")], {"header": True, "types": given})
    assert load(document, work) == 0
    found = _validated(document, capsys)
    if version == PREVIEW:
        (line,) = _told(caplog)
        assert "option=types: The CSV reader is given no list, mapping or null." in line
        assert len(found) == 1 and "source.reader.options types: not read." in found[0]["message"]
    else:
        assert _told(caplog) == [] and found == []


@pytest.mark.parametrize("version", VERSIONS)
@pytest.mark.parametrize("module", [None, "sources.mine:rows"])
def test_validate_names_every_option_of_a_dlt_build(
    work: Path, capsys: pytest.CaptureFixture, module: Optional[str], version: str
) -> None:
    """A source module of the project reads what it likes."""
    document = _document(version, ["a"], {"delim": ";"}, "csv")
    build = document["builds"][0]
    build["engine"] = "dlt"
    build["properties"]["source"]["connection"] = {"uri": "./a.csv"}
    if module:
        build["properties"]["dlt"] = {"source_module": module}
    found = [issue["message"] for issue in _validated(document, capsys)]
    assert len(found) == (0 if module else 1)
    assert module or "source.reader.options delim: not read. dlt is given none of them." in found[0]


@pytest.mark.parametrize("version", VERSIONS)
def test_a_dlt_run_names_every_option(
    work: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    """It is said before the load, which ends at the stand-in."""
    stand_in_for_dlt_files(monkeypatch)
    document = _document(version, ["a"], {"delim": ";"}, "csv")
    build = document["builds"][0]
    build["engine"] = "dlt"
    build["properties"]["source"]["connection"] = {"uri": "./a.csv"}
    document["exposes"][0]["binding"]["location"]["path"] = str(work / "out" / "a.duckdb")
    with pytest.raises(AttributeError, match="destinations"):
        execute_dlt_build(build, document, work)
    (line,) = _told(caplog)
    assert line.startswith("dlt.reader.option_not_read option=delim: dlt is given none of them.")


def test_a_database_has_no_reader(work: Path) -> None:
    source = SourceSpec.from_dict(
        {
            "kind": "postgres",
            "mode": "full_refresh",
            "connection": {},
            "streams": ["public.loans"],
            "reader": {"options": {"header": True}},
        }
    )
    assert options_not_read(source, "duckdb", True)[0] == ["header"]


@pytest.mark.parametrize("source", [None, [], {"kind": "filesystem"}, {"kind": 5, "mode": "x"}])
def test_validate_goes_on_with_a_source_that_is_none(
    work: Path, capsys: pytest.CaptureFixture, source: Any
) -> None:
    document = _document(PREVIEW, ["./a.json"], OPTIONS)
    document["builds"][0]["properties"]["source"] = source
    assert _validated(document, capsys) == []
