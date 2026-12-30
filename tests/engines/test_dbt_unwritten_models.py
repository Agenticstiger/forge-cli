# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A model that an earlier forge wrote and nobody has filled in stops ``fluid validate`` and
``fluid apply`` before dbt: dbt would replace its table with rows of NULLs, one row or none.

The files in ``tests/fixtures/dbt_unwritten_models`` were written by ``generate_models`` of
forge-cli 0.55.0. ``staging_view.sql`` among them reads its source, so it is not unwritten.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._common import CLIError
from fluid_build.engines.dbt._old_project import (
    DbtListError,
    UntiedModelError,
    _jinja_blocks,
    _without_comments,
    refuse_unwritten_models,
    surely_built,
    unwritten_models,
)
from fluid_build.engines.dbt.models import generate_models

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "dbt_unwritten_models"
UNWRITTEN = sorted(p.stem for p in FIXTURES.glob("*.sql") if p.stem != "staging_view")


def _project(root: Path, *fixtures: str, text: Optional[str] = None) -> Path:
    project = root / "dbt_project"
    (project / "models" / "marts").mkdir(parents=True, exist_ok=True)
    (project / "dbt_project.yml").write_text(
        "name: garden\nversion: '1.0'\nprofile: garden\nconfig-version: 2\n"
    )
    for name in fixtures:
        shutil.copy(FIXTURES / f"{name}.sql", project / "models" / "marts" / f"{name}.sql")
    if text is not None:
        (project / "models" / "marts" / "stock.sql").write_bytes(text.encode("utf-8"))
    return project


def _text(name: str) -> str:
    return (FIXTURES / f"{name}.sql").read_text(encoding="utf-8")


def _taken(root: Path, text: str) -> bool:
    return bool(unwritten_models(_project(root, text=text)))


class TestWhichFilesAreUnwritten:
    def test_the_fixtures_are_the_shapes_of_0_55(self) -> None:
        assert len(UNWRITTEN) == 6

    @pytest.mark.parametrize("name", UNWRITTEN)
    def test_every_shape_is_taken(self, tmp_path: Path, name: str) -> None:
        assert _taken(tmp_path, _text(name))
        assert _taken(tmp_path, _text(name).replace("\n", "\r\n"))

    def test_the_staging_view_is_not(self, tmp_path: Path) -> None:
        assert not _taken(tmp_path, _text("staging_view"))

    @pytest.mark.parametrize("name", UNWRITTEN)
    def test_a_file_with_any_change_is_the_authors(self, tmp_path: Path, name: str) -> None:
        lines = _text(name).split("\n")[:-1]
        changed: List[List[str]] = []
        for index, line in enumerate(lines):
            changed.append(lines[:index] + ["where 1 = 0"] + lines[index:])
            if line:
                changed.append(lines[:index] + [f"{line} -- mine"] + lines[index + 1 :])
        for todo in [i for i, line in enumerate(lines) if "-- TODO:" in line]:
            if "-- TODO: join" not in lines[todo]:  # one of several is optional
                changed.append(lines[:todo] + lines[todo + 1 :])
        for variant in changed:
            text = "\n".join(variant) + "\n"
            assert not _taken(tmp_path, text), text
        assert not _taken(tmp_path, _text(name) + "limit 0\n")

    @pytest.mark.parametrize(
        "expression",
        [
            "cast(null as int64) + coalesce(x, 0) as id",
            "coalesce(cast(null as int64), id) as id",
            "cast(null as int64) as id, o.amount as amount",
            "o.id as id",
        ],
    )
    def test_a_column_an_author_wrote_is_not_a_null(self, tmp_path: Path, expression: str) -> None:
        text = _text("mart_from_ref").replace("cast(null as int64) as id", expression)
        assert expression in text
        assert not _taken(tmp_path, text)

    @pytest.mark.parametrize("adapter", [None, "snowflake", "bigquery", "duckdb", "redshift"])
    @pytest.mark.parametrize("pattern", ["hybrid-reference", "multi-stage"])
    def test_nothing_this_version_writes_is(
        self, tmp_path: Path, pattern: str, adapter: Optional[str]
    ) -> None:
        stages = [{"name": "stg_plants"}, {"name": "stock", "dependsOn": ["stg_plants"]}]
        build = {"id": "b", "pattern": pattern, "engine": "dbt", "properties": {"stages": stages}}
        for consumes in ([], [{"exposeId": "plants"}]):
            for columns in ([], [{"name": "id", "type": "integer"}]):
                contract = {
                    "id": "a.b",
                    "consumes": consumes,
                    "builds": [build],
                    "exposes": [{"exposeId": "stock", "contract": {"schema": columns}}],
                }
                files = generate_models(contract, build, adapter=adapter)
                assert files
                for text in files.values():
                    assert not _taken(tmp_path, text), text

    def test_no_model_that_the_repository_ships_is(self) -> None:
        for folder in ("examples", "fluid_build"):
            for models in (REPO / folder).rglob("models"):
                assert not unwritten_models(models.parent), models


def _listed(*names: str, materialized: str = "table") -> Any:
    return lambda: [
        {
            "resource_type": "model",
            "name": name,
            "original_file_path": f"models/marts/{name}.sql",
            "config": {"materialized": materialized},
        }
        for name in names
    ]


class TestTheRunStops:
    def test_when_dbt_would_build_it(self, tmp_path: Path) -> None:
        project = _project(tmp_path, "mart_from_dual")
        with pytest.raises(UntiedModelError, match="models/marts/mart_from_dual.sql"):
            refuse_unwritten_models(project, [], _listed("mart_from_dual"))

    def test_not_when_the_run_does_not_select_it(self, tmp_path: Path) -> None:
        project = _project(tmp_path, "mart_from_dual")
        refuse_unwritten_models(project, ["+other+"], _listed("other"))
        refuse_unwritten_models(project, [], _listed("mart_from_dual", materialized="ephemeral"))

    def test_when_dbt_cannot_say(self, tmp_path: Path) -> None:
        def fails() -> Any:
            raise DbtListError("dbt ls failed")

        with pytest.raises(UntiedModelError, match="dbt ls failed"):
            refuse_unwritten_models(_project(tmp_path, "mart_from_dual"), [], fails)

    def test_never_asked_without_such_a_file(self, tmp_path: Path) -> None:
        def fails() -> Any:
            raise AssertionError("dbt was asked")

        refuse_unwritten_models(_project(tmp_path, "staging_view"), [], fails)

    def test_without_dbt_by_the_selection(self, tmp_path: Path) -> None:
        project = _project(tmp_path, "mart_from_dual")
        for selectors in ([], ["+mart_from_dual+"], ["mart_from_dual"]):
            with pytest.raises(UntiedModelError):
                refuse_unwritten_models(project, selectors, None)
        refuse_unwritten_models(project, ["+other+"], None)
        (project / "models" / "schema.yml").write_text(
            "models:\n- name: mart_from_dual\n  config: {enabled: false}\n"
        )
        refuse_unwritten_models(project, [], None)


class TestWhatTheFilesSayIsBuilt:
    """Without dbt: which of the unwritten models a selection certainly builds."""

    def _built(self, root: Path, *selectors: str, **files: str) -> List[str]:
        """``stg`` <- ``orders`` <- ``report``, ``orders`` and the ends as ``files`` say."""
        project = _project(root)
        models = {
            "stg": "select 1 as id\n",
            "orders": "select * from {{ ref('stg') }}\n",
            "report": "select * from {{ ref('pkg', 'orders') }}\n",
            **files,
        }
        for name, text in models.items():
            (project / "models" / "marts" / f"{name}.sql").write_text(text)
        return [p.stem for p in surely_built(project, unwritten_models(project), list(selectors))]

    @pytest.mark.parametrize(
        "selector,built",
        [
            ("+orders+", True),
            ("+orders", True),
            ("+report", True),
            ("@orders", True),
            ("orders+", False),
            ("orders", False),
            ("+other+", False),
            ("tag:nightly", False),
        ],
    )
    def test_an_upstream_model(self, tmp_path: Path, selector: str, built: bool) -> None:
        found = self._built(tmp_path, selector, stg=_text("mart_from_dual"))
        assert found == (["stg"] if built else [])

    @pytest.mark.parametrize(
        "selector,built", [("stg+", True), ("orders+", True), ("+orders", False), ("stg", False)]
    )
    def test_a_downstream_model(self, tmp_path: Path, selector: str, built: bool) -> None:
        unwritten = _text("stage_from_ref").replace("stg_plants", "orders")
        found = self._built(tmp_path, selector, report=unwritten)
        assert found == (["report"] if built else [])

    @pytest.mark.parametrize(
        "comment,built",
        [
            ("-- depends on: {{ ref('stg') }}", True),
            ("-- join { ref('stg') }", False),
            ("{# {{ ref('stg') }} #}", False),
        ],
    )
    def test_a_ref_in_a_comment(self, tmp_path: Path, comment: str, built: bool) -> None:
        found = self._built(
            tmp_path, "+orders", stg=_text("mart_from_dual"), orders=f"{comment}\nselect 1\n"
        )
        assert bool(found) is built

    @pytest.mark.parametrize(
        "path,text",
        [
            ("dbt_project.yml", "name: garden\nmodels:\n  +enabled: false\n"),
            ("models/schema.yml", "models:\n- name: a\n  config: {enabled: false}\n"),
            ("models/marts/a.sql", "{{ config(tags=var('t'), enabled=false) }}\nselect 1\n"),
            ("models/marts/a.sql", "{{ config({'enabled': var('on')}) }}\nselect 1\n"),
            ("models/schema.yml", "models: [\n"),
        ],
    )
    def test_nothing_is_certain_where_a_model_can_be_left_out(
        self, tmp_path: Path, path: str, text: str
    ) -> None:
        project = _project(tmp_path, "mart_from_dual")
        (project / path).write_text(text)
        assert surely_built(project, unwritten_models(project), []) == []

    @pytest.mark.parametrize(
        "text",
        [
            "models:\n- name: a\n  columns:\n  - name: is_enabled\n    description: enabled\n",
            "models:\n- name: a\n  description: whether the account is enabled\n",
        ],
    )
    def test_the_word_alone_is_no_setting(self, tmp_path: Path, text: str) -> None:
        project = _project(tmp_path, "mart_from_dual")
        (project / "models" / "schema.yml").write_text(text)
        (project / "models" / "marts" / "a.sql").write_text(
            "{{ config(materialized='table') }}\nselect true as is_enabled\n"
        )
        assert surely_built(project, unwritten_models(project), [])


# ── validate and apply ───────────────────────────────────────────────────


def _contract(
    root: Path,
    engine: str = "dbt-duckdb",
    *,
    platform: Optional[str] = None,
    properties: Optional[Dict[str, Any]] = None,
) -> Path:
    build: Dict[str, Any] = {
        "id": "stock",
        "pattern": "hybrid-reference",
        "engine": engine,
        "repository": "./dbt_project",
        "execution": {"trigger": {"type": "manual"}},
        "outputs": ["stock"],
    }
    if platform:
        build["execution"]["runtime"] = {"platform": platform}
    if properties:
        build["properties"] = properties
    contract = {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "silver.garden_stock",
        "name": "Garden stock",
        "domain": "garden",
        "metadata": {"layer": "Silver", "owner": {"team": "garden"}},
        "builds": [build],
        "exposes": [
            {
                "exposeId": "stock",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"database": "warehouse", "schema": "main", "table": "stock"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
        ],
    }
    path = root / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False))
    return path


def _findings(path: Path, capsys: pytest.CaptureFixture) -> List[Dict[str, Any]]:
    capsys.readouterr()
    main(["validate", str(path), "--offline", "--format", "json"])
    document = json.loads(capsys.readouterr().out)
    return [
        i for i in document.get("issues", []) if i["code"] == "ERR_CONTRACT_DBT_UNWRITTEN_MODEL"
    ]


class TestValidate:
    @pytest.mark.parametrize(
        "engine", ["dbt", "dbt-duckdb", "dbt-snowflake", "dbt-bigquery", "dbt-redshift"]
    )
    def test_is_an_error_on_every_warehouse(self, tmp_path: Path, engine: str, capsys) -> None:
        _project(tmp_path, "mart_from_dual")
        found = _findings(_contract(tmp_path, engine), capsys)
        assert [i["severity"] for i in found] == ["error"]
        assert "models/marts/mart_from_dual.sql is a placeholder" in found[0]["message"]

    def test_is_a_note_when_only_dbt_knows_the_selection(self, tmp_path: Path, capsys) -> None:
        _project(tmp_path, "mart_from_dual")
        path = _contract(tmp_path, properties={"model": "other"})
        assert [i["severity"] for i in _findings(path, capsys)] == ["note"]

    def test_says_nothing_of_a_filled_model(self, tmp_path: Path, capsys) -> None:
        _project(tmp_path, "staging_view", text="select 1 as id\n")
        assert _findings(_contract(tmp_path), capsys) == []


class TestApplyOfADatabricksJob:
    """The workspace runs dbt for such a build, so apply stops before it provisions the job."""

    def test_stops(self, tmp_path: Path) -> None:
        from fluid_build.cli.apply import _gate_unwritten_job_models_for_apply

        _project(tmp_path, "mart_from_dual")
        path = _contract(tmp_path, "dbt-databricks", platform="databricks")
        contract = yaml.safe_load(path.read_text())
        with pytest.raises(CLIError) as refused:
            _gate_unwritten_job_models_for_apply(contract, str(path), None)
        assert refused.value.event == "apply_dbt_unwritten_model"
        _gate_unwritten_job_models_for_apply(contract, str(path), "another_build")

    def _gate(self, root: Path, caplog, select: str, **files: str) -> Tuple[bool, List[str]]:
        """Whether the gate refuses a job build that selects ``select``, and its warnings."""
        from fluid_build.cli.apply import _gate_unwritten_job_models_for_apply

        project = _project(root)
        for name, text in files.items():
            (project / "models" / "marts" / f"{name}.sql").write_text(text)
        path = _contract(
            root, "dbt-databricks", platform="databricks", properties={"select": select}
        )
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            try:
                _gate_unwritten_job_models_for_apply(
                    yaml.safe_load(path.read_text()), str(path), None
                )
                refused = False
            except CLIError:
                refused = True
        said = [r.getMessage() for r in caplog.records if "dbt_unwritten_models" in r.getMessage()]
        return refused, said

    @pytest.mark.parametrize(
        "select",
        [
            "1+orders",
            "2+orders+1",
            "tag:nightly",
            "marts",
            "+marts",
            "garden.orders",
            "orders other",
            "orders,tag:nightly",
        ],
    )
    def test_warns_where_the_files_cannot_tell(self, tmp_path: Path, select: str, caplog) -> None:
        refused, said = self._gate(tmp_path, caplog, select, orders=_text("mart_from_dual"))
        assert not refused
        assert len(said) == 1 and "models/marts/orders.sql" in said[0]
        assert "forge cannot see from here whether the job builds it" in said[0]

    def test_warns_for_an_enabled_setting(self, tmp_path: Path, caplog) -> None:
        other = "{{ config(enabled=false) }}\nselect 1\n"
        refused, said = self._gate(
            tmp_path, caplog, "orders", orders=_text("mart_from_dual"), other=other
        )
        assert not refused and len(said) == 1

    def test_warns_for_a_ref_the_text_does_not_name(self, tmp_path: Path, caplog) -> None:
        refused, said = self._gate(
            tmp_path,
            caplog,
            "+orders",
            orders="select * from {{ ref(var('source')) }}\n",
            stg=_text("mart_from_dual"),
        )
        assert not refused and len(said) == 1

    @pytest.mark.parametrize("select", ["orders", "+orders+", "orders+"])
    def test_warns_too_where_another_model_is_selected(
        self, tmp_path: Path, select: str, caplog
    ) -> None:
        # A macro, a snapshot or a Python model can bring it in, and forge follows none of them.
        refused, said = self._gate(
            tmp_path, caplog, select, orders="select 1 as id\n", other=_text("mart_from_dual")
        )
        assert not refused and len(said) == 1

    def test_leaves_a_build_that_dbt_runs_here_to_the_runner(self, tmp_path: Path) -> None:
        from fluid_build.cli.apply import _gate_unwritten_job_models_for_apply

        _project(tmp_path, "mart_from_dual")
        path = _contract(tmp_path)
        _gate_unwritten_job_models_for_apply(yaml.safe_load(path.read_text()), str(path), None)


# ── With a real dbt ──────────────────────────────────────────────────────


@pytest.fixture
def dbt_duckdb(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A project with a DuckDB profile and a filled table ``main.stock``; its database."""
    beside = Path(sys.executable).parent / "dbt"
    binary = str(beside) if beside.exists() else shutil.which("dbt")
    if binary is None:
        if os.environ.get("FLUID_REQUIRE_DBT") == "1":
            pytest.fail("FLUID_REQUIRE_DBT=1 and no dbt binary was found")
        pytest.skip("dbt not installed")
    pytest.importorskip("dbt.adapters.duckdb")
    import duckdb

    monkeypatch.setenv("DBT_EXECUTABLE", binary)
    monkeypatch.setenv("DBT_SEND_ANONYMOUS_USAGE_STATS", "false")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    project = _project(tmp_path)
    database = project / "dev.duckdb"
    (project / "profiles.yml").write_text(
        "garden:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: '{database.as_posix()}'\n"
    )
    con = duckdb.connect(str(database))
    con.execute("CREATE TABLE main.stock AS SELECT range::INTEGER AS id FROM range(100)")
    # DuckDB has no ``dual``; a warehouse that has one builds the old placeholder.
    con.execute("CREATE TABLE main.dual AS SELECT 'X' AS dummy")
    con.close()
    return database


def _rows(database: Path) -> tuple:
    import duckdb

    con = duckdb.connect(str(database), read_only=True)
    try:
        return con.execute("SELECT count(*), count(id) FROM main.stock").fetchone()
    finally:
        con.close()


def _apply(path: Path) -> int:
    return main(["apply", str(path), "--mode", "amend-and-build", "--yes"])


class TestApplyWithDbt:
    def test_the_table_keeps_its_rows(self, tmp_path: Path, dbt_duckdb: Path, capsys) -> None:
        models = tmp_path / "dbt_project" / "models" / "marts"
        (models / "stock.sql").write_text(_text("mart_from_dual"))

        assert _apply(_contract(tmp_path)) != 0

        assert _rows(dbt_duckdb) == (100, 100)
        shown = capsys.readouterr()
        said = " ".join((shown.out + shown.err).split())
        assert "is a placeholder that an earlier forge-cli wrote" in said

    def test_a_filled_model_runs(self, tmp_path: Path, dbt_duckdb: Path) -> None:
        models = tmp_path / "dbt_project" / "models" / "marts"
        (models / "stock.sql").write_text("{{ config(materialized='table') }}\nselect 7 as id\n")

        assert _apply(_contract(tmp_path)) == 0

        assert _rows(dbt_duckdb) == (1, 1)

    def test_an_unwritten_model_the_run_does_not_select_stops_nothing(
        self, tmp_path: Path, dbt_duckdb: Path
    ) -> None:
        models = tmp_path / "dbt_project" / "models" / "marts"
        (models / "stock.sql").write_text("{{ config(materialized='table') }}\nselect 7 as id\n")
        (models / "other.sql").write_text(_text("mart_from_dual"))

        assert _apply(_contract(tmp_path, properties={"model": "stock"})) == 0

        assert _rows(dbt_duckdb) == (1, 1)


class TestJinjaBlocks:
    """The blocks a model's SQL holds, found in one pass over it."""

    def test_as_the_lazy_patterns_read_them(self) -> None:
        rng = random.Random(7)
        comments = re.compile(r"\{#.*?#\}", re.DOTALL)
        blocks = re.compile(r"\{\{.*?\}\}|\{%.*?%\}", re.DOTALL)
        for _ in range(5000):
            text = "".join(rng.choice("{{}}%%##a \n") for _ in range(rng.randint(0, 40)))
            without = _without_comments(text)

            assert without == comments.sub("", text), repr(text)
            assert list(_jinja_blocks(without)) == blocks.findall(without), repr(text)

    @pytest.mark.parametrize("opener", ["{{", "{%", "{#"])
    def test_many_openers_without_an_end(self, opener: str) -> None:
        text = opener * 32 * 1024
        started = time.perf_counter()

        assert list(_jinja_blocks(_without_comments(text))) == []
        assert time.perf_counter() - started < 2.0
