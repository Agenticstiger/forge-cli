# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dlt, Meltano or Airbyte build whose rows would stay on this machine, while its expose is
bound to another platform, fails before it reads a row. dlt and PyAirbyte are stand-ins."""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.build_runners._landing_place import is_on_this_machine, local_path
from fluid_build.build_runners.airbyte import runner as airbyte
from fluid_build.build_runners.dlt import runner as dlt
from fluid_build.build_runners.meltano import runner as meltano
from tests._dlt_stand_in import stand_in_for_dlt

pytestmark = [pytest.mark.unit]

ELSEWHERE = {
    "aws": "s3_file",
    "azure": "delta_table",
    "bigquery": "bigquery_table",
    "confluent": "kafka_topic",
    "databricks": "delta_table",
    "gcp": "bigquery_table",
    "gcs": "gcs_file",
    "kafka": "kafka_topic",
    "kubernetes": "other",
    "nobody-knows-it": "other",
    "other": "other",
    "pgvector": "pgvector_table",
    "postgres": "postgres_table",
    "redshift": "redshift_table",
    "snowflake": "snowflake_table",
}
HERE = [None, "", "local", "Local", "duckdb"]


def _binding(platform: Optional[str], fmt: str = "parquet", path: str = "") -> Dict[str, Any]:
    binding: Dict[str, Any] = {"format": fmt, "location": {"path": path} if path else {}}
    return binding if platform is None else {"platform": platform, **binding}


def _build(engine: str, build_id: str = "ingest", **settings: Any) -> Dict[str, Any]:
    source = {"kind": "faker", "connection": {}, "mode": "full_refresh", "streams": ["loans"]}
    return {
        "id": build_id,
        "pattern": "acquisition",
        "engine": engine,
        "capabilities": ["full_refresh"],
        "properties": {"source": source, "sink": {"format": "parquet"}, engine: settings},
        "outputs": ["loans"],
    }


def _contract(binding: Dict[str, Any], *builds: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.3",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": list(builds),
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": [], "schemaPolicy": "discover_and_freeze"},
            }
        ],
    }


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> List[str]:
    """What opened its source. Each stand-in stops there."""
    seen: List[str] = []

    def stop(name: str) -> Any:
        def source(*_args: Any, **_kwargs: Any) -> Any:
            seen.append(name)
            raise RuntimeError("the source is open")

        return source

    stand_in_for_dlt(monkeypatch)
    monkeypatch.setattr(
        "fluid_build.build_runners._acquisition_common.resolve_connection_secrets", stop("source")
    )
    monkeypatch.setattr(airbyte, "resolve_connection_secrets", stop("airbyte"))
    monkeypatch.setattr(meltano, "resolve_connection_secrets", stop("meltano"))
    monkeypatch.setattr(meltano, "_resolve_tap_binary", lambda *_a, **_k: "/tap")
    pyairbyte = ModuleType("airbyte")
    # The names PyAirbyte gives them: no other spelling of a platform finds one.
    pyairbyte.caches = SimpleNamespace(  # type: ignore[attr-defined]
        BigQueryCache=object, SnowflakeCache=object, PostgresCache=object
    )
    monkeypatch.setitem(sys.modules, "airbyte", pyairbyte)
    return seen


RUN = {
    "dlt": dlt.execute_dlt_build,
    "meltano": meltano.execute_meltano_build,
    "airbyte": airbyte.execute_airbyte_build,
}
SETTINGS: Dict[str, Dict[str, Any]] = {
    "dlt": {},
    "meltano": {},
    "airbyte": {"deployment": {"mode": "embedded"}},
}


def _run(engine: str, binding: Dict[str, Any], folder: Path, **settings: Any) -> int:
    build = _build(engine, **{**SETTINGS[engine], **settings})
    try:
        return RUN[engine](build, _contract(binding, build), folder, dry_run=False)
    except RuntimeError as exc:
        assert "the source is open" in str(exc)
        return 1


#: The platforms a Singer target or a cache is looked up for, so the build opens its source.
WRITES = {
    "dlt": set(),
    "meltano": {"bigquery", "gcp", "postgres", "redshift", "snowflake"},
    "airbyte": {"postgres", "snowflake"},
}


@pytest.mark.parametrize("engine", sorted(RUN))
@pytest.mark.parametrize("platform", sorted(ELSEWHERE))
def test_a_binding_nothing_writes_is_refused(tmp_path, capsys, caplog, opened, engine, platform):
    binding = _binding(platform, ELSEWHERE[platform])
    assert not is_on_this_machine(binding)
    assert _run(engine, binding, tmp_path) != 0
    said = capsys.readouterr().out + caplog.text
    if platform in WRITES[engine]:
        assert opened and "instead" not in said
    else:
        assert opened == []
        assert f"the expose 'loans' is bound to {platform} ({ELSEWHERE[platform]})" in said
        assert "a DuckDB file on this machine instead" in said


@pytest.mark.parametrize("engine", sorted(RUN))
@pytest.mark.parametrize("platform", HERE)
def test_a_binding_on_this_machine_runs(tmp_path, opened, engine, platform):
    assert _run(engine, _binding(platform, path="out/loans.parquet"), tmp_path) != 0
    assert len(opened) == 1


def test_a_file_address_is_on_this_machine():
    assert is_on_this_machine(_binding("local", path="file:///library/loans.parquet"))
    assert local_path("file:///library/the%20loans.parquet") == "/library/the loans.parquet"
    assert local_path("file://localhost/library/loans.parquet") == "/library/loans.parquet"
    assert local_path("file://out/loans.parquet") == "out/loans.parquet"
    assert local_path("out/loans.parquet") == "out/loans.parquet"
    assert local_path("s3://library/loans.parquet") is None and local_path(None) is None


@pytest.mark.parametrize("engine", sorted(RUN))
def test_a_local_platform_with_an_address_is_not_here(tmp_path, opened, engine):
    assert _run(engine, _binding("local", path="gs://library/loans/"), tmp_path) != 0
    assert opened == []


def _exposes(contract: Dict[str, Any], **bindings: Dict[str, Any]) -> Dict[str, Any]:
    """``contract`` with an expose of each name instead of its own."""
    (own,) = contract["exposes"]
    contract["exposes"] = [{**own, "exposeId": n, "binding": b} for n, b in bindings.items()]
    return contract


@pytest.mark.parametrize("engine", sorted(RUN))
class TestTheExposesOfThisBuildCount:
    LOCAL, AWAY = _binding("local", path="out/loans.parquet"), _binding("azure", "delta_table")

    def _run(self, engine: str, folder: Path, build: Dict[str, Any], *others: Any, **on: Any):
        contract = _exposes(_contract({}, *others, build), **on)
        try:
            return RUN[engine](build, contract, folder, dry_run=False)
        except RuntimeError as exc:
            assert "the source is open" in str(exc)
            return 1

    @pytest.mark.parametrize("output", ["here", "away"])
    def test_a_build_without_an_id(self, tmp_path, opened, engine, output):
        build = {**_build(engine, **SETTINGS[engine]), "outputs": [output]}
        del build["id"]
        first, second = ("away", "here") if output == "here" else ("here", "away")
        on = {"here": self.LOCAL, "away": self.AWAY}
        assert self._run(engine, tmp_path, build, **{first: on[first], second: on[second]}) != 0
        assert len(opened) == (1 if output == "here" else 0)

    def test_a_build_that_shares_its_id_with_another_engine(self, tmp_path, opened, engine):
        other = {**_build("dbt"), "outputs": ["here"]}
        build = {**_build(engine, **SETTINGS[engine]), "outputs": ["away"]}
        assert self._run(engine, tmp_path, build, other, here=self.LOCAL, away=self.AWAY) != 0
        assert opened == []

    def test_each_output_has_to_be_here(self, tmp_path, capsys, caplog, opened, engine):
        build = {**_build(engine, **SETTINGS[engine]), "outputs": ["here", "away"]}
        assert self._run(engine, tmp_path, build, here=self.LOCAL, away=self.AWAY) != 0
        assert opened == []
        assert "the expose 'away' is bound to azure" in capsys.readouterr().out + caplog.text

    @pytest.mark.parametrize("first", ["here", "wh"])
    def test_one_build_fills_one_place(self, tmp_path, capsys, caplog, opened, engine, first):
        """Snowflake has a target and a cache, and neither writes the other output."""
        on = {"here": self.LOCAL, "wh": _binding("snowflake", "snowflake_table")}
        second = "here" if first == "wh" else "wh"
        build = {**_build(engine, **SETTINGS[engine]), "outputs": [first, second]}
        assert self._run(engine, tmp_path, build, **on) != 0
        said = capsys.readouterr().out + caplog.text
        assert opened == []
        if engine != "dlt":  # it has no destination of its own here: refused for that
            assert f"the expose '{second}' is bound to" in said
            assert "Give each place a build of its own" in said

    def test_two_tables_of_one_warehouse_are_one_place(self, tmp_path, opened, engine):
        on = {n: _binding("snowflake", "snowflake_table") for n in ("loans", "fines")}
        settings = {**SETTINGS[engine], **({"destination": "snowflake"} if engine == "dlt" else {})}
        build = {**_build(engine, **settings), "outputs": ["loans", "fines"]}
        self._run(engine, tmp_path, build, **on)
        assert len(opened) == 1

    def test_two_that_cannot_be_told_apart_are_refused(self, tmp_path, opened, engine):
        build = _build(engine, **SETTINGS[engine])
        assert self._run(engine, tmp_path, build, dict(build), loans=self.LOCAL) != 0
        assert opened == []


@pytest.mark.parametrize("given", [None, "/operator/s/own"])
def test_each_dlt_build_has_a_working_folder_of_its_own(tmp_path, monkeypatch, given):
    """dlt loads what a failed run left there into the destination of the run after it."""
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    if given:
        monkeypatch.setenv("DLT_DATA_DIR", given)
    folders: List[Any] = []
    stand_in_for_dlt(monkeypatch)
    monkeypatch.setattr(dlt, "_make_custom_source", lambda *_a: object())

    def stop(*_args: Any, **_kwargs: Any) -> Any:
        folders.append(os.environ.get("DLT_DATA_DIR"))
        raise RuntimeError("stopped")

    monkeypatch.setattr(dlt, "local_path", stop)
    builds = [_build("dlt", name, source_module="loans.py") for name in ("first", "second")]
    contract = _contract(_binding("local", path="out/loans.duckdb"), *builds)
    for build in builds:
        with pytest.raises(RuntimeError, match="stopped"):
            dlt.execute_dlt_build(build, contract, tmp_path, dry_run=False)
    own = [
        str(tmp_path / ".fluid" / "dlt" / "library.loans" / name) for name in ("first", "second")
    ]
    assert folders == ([given, given] if given else own)


def test_the_real_dlt_works_in_that_folder(tmp_path, monkeypatch):
    pytest.importorskip("dlt")
    monkeypatch.delenv("DLT_DATA_DIR", raising=False)
    (tmp_path / "loans.csv").write_text("id,branch\n1,north\n2,south\n", encoding="utf-8")
    builds = [_build("dlt", name) for name in ("first", "second")]
    for build in builds:
        build["properties"]["source"] = {
            "kind": "filesystem",
            "connection": {"uri": str(tmp_path / "*.csv")},
            "mode": "full_refresh",
            "reader": {"format": "csv"},
        }
    contract = _contract(_binding("local", path="out/loans.duckdb"), *builds)
    for build in builds:
        assert dlt.execute_dlt_build(build, contract, tmp_path, dry_run=False) == 0
    root = tmp_path / ".fluid" / "dlt" / "library.loans"
    for name in ("first", "second"):
        assert (root / name / "pipelines" / "fluid_library_loans").is_dir()


def test_a_stand_in_leaves_the_real_dlt_usable():
    """In a process where a test with a stand-in is the first to use dlt."""
    pytest.importorskip("dlt")
    program = """
import dlt
import pytest
from fluid_build.build_runners.dlt.runner import _dlt_destination
from tests._dlt_stand_in import stand_in_for_dlt

with pytest.MonkeyPatch.context() as patch:
    stand_in_for_dlt(patch)
    _dlt_destination("duckdb")
assert dlt.config.config_providers
"""
    here = Path(__file__).resolve().parents[2]
    subprocess.run([sys.executable, "-c", program], cwd=here, check=True, timeout=120)


class TestDltWithADestination:
    def test_duckdb_on_purpose_runs_and_says_it(self, tmp_path, caplog, opened):
        with caplog.at_level(logging.WARNING):
            _run("dlt", _binding("gcp", "bigquery_table"), tmp_path, destination="duckdb")
        assert len(opened) == 1
        assert "bound to, gcp (bigquery_table), is not filled" in caplog.text

    def test_filesystem_only_writes_here(self, tmp_path, capsys, caplog, opened):
        binding = _binding("aws", "s3_file", "s3://library/loans/")
        assert _run("dlt", binding, tmp_path, destination="filesystem") != 0
        said = capsys.readouterr().out + caplog.text
        assert opened == [] and "a folder on this machine instead" in said

    def test_any_other_runs(self, tmp_path, monkeypatch, opened):
        monkeypatch.setenv("GOOGLE_PROJECT", "library-prod")
        _run("dlt", _binding("gcp", "bigquery_table"), tmp_path, destination="bigquery")
        assert len(opened) == 1


class TestAnAirbyteServer:
    SERVER = {"mode": "bring-your-own", "server_url": "http://127.0.0.1:9"}

    @pytest.mark.parametrize("given", [None, "7f0c-a-definition"])
    def test_needs_to_know_where(self, tmp_path, capsys, caplog, opened, given):
        settings = {"destination_definition_id": given} if given else {}
        binding = _binding("azure", "delta_table")
        assert _run("airbyte", binding, tmp_path, deployment=self.SERVER, **settings) != 0
        said = capsys.readouterr().out + caplog.text
        assert ("a JSON file on its server instead" in said) is (given is None)
        assert len(opened) == (1 if given else 0)

    def test_writes_every_output_with_one_connector(self, tmp_path, capsys, caplog, opened):
        build = {**_build("airbyte", deployment=self.SERVER), "outputs": ["loans", "fines"]}
        contract = _exposes(
            _contract({}, build),
            loans=_binding("snowflake", "snowflake_table"),
            fines=_binding("gcp", "bigquery_table"),
        )
        assert airbyte.execute_airbyte_build(build, contract, tmp_path, dry_run=False) != 0
        said = capsys.readouterr().out + caplog.text
        assert opened == [] and "the expose 'fines' is bound to gcp (bigquery_table)" in said

    @pytest.mark.parametrize(
        ("platform", "fmt", "runs"),
        [
            ("gcp", "bigquery_table", True),
            ("snowflake", "snowflake_table", True),
            ("postgres", "postgres_table", True),
            ("aws", "redshift_table", False),
            ("postgres", "csv", False),
            ("local", "parquet", True),
            ("gcp", None, True),
        ],
    )
    def test_knows_these_without_one(self, tmp_path, opened, platform, fmt, runs):
        binding = {"platform": platform, "format": fmt, "location": {}}
        assert _run("airbyte", binding, tmp_path, deployment=self.SERVER) != 0
        assert len(opened) == (1 if runs else 0)


@pytest.mark.parametrize("engine", sorted(RUN))
def test_a_later_build_runs_with_its_own_settings(tmp_path, monkeypatch, opened, engine):
    """The first build's were read: here they name another place, tap or server."""
    others = {
        "dlt": {"destination": "bigquery"},
        "meltano": {"tap": "tap-of-the-first"},
        "airbyte": {"deployment": {"mode": "bring-your-own"}},
    }
    taps: List[str] = []
    monkeypatch.setattr(
        meltano, "_resolve_tap_binary", lambda tap, **_k: taps.append(tap) or "/tap"
    )
    binding = _binding("gcp" if engine == "dlt" else "local", "parquet")
    second = _build(engine, "second", **SETTINGS[engine])
    contract = _contract(binding, _build(engine, "first", **others[engine]), second)
    try:
        code = RUN[engine](second, contract, tmp_path, dry_run=False)
    except RuntimeError:
        code = 1
    assert code != 0
    assert len(opened) == (0 if engine == "dlt" else 1)
    assert taps in ([], ["tap-faker"])
