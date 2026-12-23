# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Two different tests of one dbt project never share a name.

dbt names a generic test after its model and arguments and writes every run of other characters
as one ``_``, so ``>= -90`` and ``<= 90`` on one column are both called ``..._latitude___90``.
With ``store_failures`` on the name is also a table, and ``dbt parse`` then refuses the whole
project. The exporter and the engine's schema writer name such a test themselves.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.engines.dbt._test_names import dbt_test_name, name_clashing_tests
from fluid_build.engines.dbt.schema_yml import generate_schema_yml
from fluid_build.exporters.dbt_tests import render_dbt_tests

pytestmark = pytest.mark.unit

LONG = "a_very_long_column_name_that_makes_dbt_cut_the_test_name_off"


def _bound(rule_id: str, operator: str, threshold: Any, column: str = "latitude") -> Dict[str, Any]:
    return {
        "id": rule_id,
        "type": "accuracy",
        "selector": column,
        "operator": operator,
        "threshold": threshold,
    }


def _values(rule_id: str, values: List[Any], column: str = "zone") -> Dict[str, Any]:
    return {"id": rule_id, "type": "valid_values", "selector": column, "values": values}


def _expose(
    expose_id: str, rules: List[Dict[str, Any]], columns: Optional[List[Dict[str, Any]]] = None
) -> Dict[str, Any]:
    schema = columns or [
        {"name": "latitude", "type": "double"},
        {"name": LONG, "type": "double"},
        {"name": "zone", "type": "string"},
    ]
    return {
        "exposeId": expose_id,
        "kind": "table",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": f"runtime/out/{expose_id}.parquet"},
        },
        "contract": {"schema": schema, "dq": {"rules": rules}},
    }


def _contract(*exposes: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "example.garden_readings_v1",
        "name": "Garden readings",
        "domain": "garden",
        "metadata": {"layer": "Bronze", "owner": {"team": "greenhouse-team"}},
        "exposes": list(exposes),
    }


def _exported(contract: Dict[str, Any]) -> str:
    return render_dbt_tests(contract, tests_key="data_tests")


def _engine(contract: Dict[str, Any]) -> str:
    return generate_schema_yml(contract, tests_key="data_tests")["models/marts/schema.yml"]


SURFACES = pytest.mark.parametrize("surface", [_exported, _engine], ids=["exporter", "engine"])


def _named(text: str) -> List[Tuple[Any, str]]:
    """``(entry, name dbt gives it)`` for every test of a rendered ``schema.yml``."""
    out = []
    for model in yaml.safe_load(text)["models"]:
        out += [(t, dbt_test_name(t, model["name"])) for t in model.get("data_tests") or []]
        for column in model.get("columns") or []:
            for test in column.get("data_tests") or []:
                out.append((test, dbt_test_name(test, model["name"], column["name"])))
    return out


def _own_name(entry: Any) -> Optional[str]:
    """The ``name:`` the entry carries, if any."""
    return next(iter(entry.values())).get("name") if isinstance(entry, dict) else None


#: Two rules that differ, whose tests dbt would call the same, or the same but for case, which is
#: one table on DuckDB and Snowflake.
CLASHES = {
    "sign": [_bound("lo", ">=", -90), _bound("hi", "<=", 90)],
    "operator": [_bound("lo", ">=", 5), _bound("hi", "<=", 5)],
    "strict_operator": [_bound("a", ">", 1), _bound("b", ">=", 1)],
    "sign_of_a_fraction": [_bound("lo", ">=", -1.5), _bound("hi", "<=", 1.5)],
    "long_name": [_bound("lo", ">=", -90, LONG), _bound("hi", "<=", 90, LONG)],
    "separator": [_values("a", ["in bed"]), _values("b", ["in-bed"])],
    "other_script": [_values("a", ["\u5317"]), _values("b", ["\u5357"])],
    "list_join": [_values("a", ["a", "b"]), _values("b", ["a__b"])],
    "case": [_values("a", ["Herb"]), _values("b", ["herb"])],
}


class TestNamesOfOneProject:
    @SURFACES
    @pytest.mark.parametrize("rules", CLASHES.values(), ids=CLASHES.keys())
    def test_two_different_rules_never_share_a_name(self, surface: Any, rules: Any) -> None:
        named = _named(surface(_contract(_expose("readings", rules))))

        assert len(named) == 2
        assert len({name.casefold() for _, name in named}) == 2

    @SURFACES
    @pytest.mark.parametrize("rules", CLASHES.values(), ids=CLASHES.keys())
    def test_the_first_keeps_the_name_dbt_gives_it(self, surface: Any, rules: Any) -> None:
        first, second = _named(surface(_contract(_expose("readings", rules))))

        assert _own_name(first[0]) is None
        assert re.fullmatch(r"[0-9A-Za-z_]{1,63}", _own_name(second[0]) or "")

    @SURFACES
    @pytest.mark.parametrize(
        "rules",
        [
            [_bound("a", ">=", 1.5), _bound("b", ">=", 15)],
            [_bound("lo", ">=", 0), _bound("hi", "<=", 100)],
            [_bound("lo", ">=", 0, LONG), _bound("hi", "<=", 100, LONG)],
            [_values("a", ["a", "b"]), _values("b", ["b", "c"])],
        ],
        ids=["1.5_and_15", "0_and_100", "long", "values"],
    )
    def test_names_that_differ_today_stay_as_they_are(self, surface: Any, rules: Any) -> None:
        named = _named(surface(_contract(_expose("readings", rules))))

        assert [_own_name(entry) for entry, _ in named] == [None, None]
        assert len({name for _, name in named}) == 2

    @SURFACES
    def test_tests_of_two_models_never_share_a_name(self, surface: Any) -> None:
        contract = _contract(
            _expose("orders", [], [{"name": "items_id", "type": "string", "required": True}]),
            _expose("orders_items", [], [{"name": "id", "type": "string", "required": True}]),
        )

        named = _named(surface(contract))

        assert named[0] == ("not_null", "not_null_orders_items_id")
        assert named[1][0] == {"not_null": {"name": named[1][1]}}
        assert named[1][1] != named[0][1]

    @SURFACES
    def test_the_name_of_a_test_does_not_depend_on_its_other_rules(self, surface: Any) -> None:
        lo, hi, far = _bound("lo", ">=", -90), _bound("hi", "<=", 90), _bound("x", "!=", 90)
        three = _named(surface(_contract(_expose("readings", [lo, hi, far]))))
        two = _named(surface(_contract(_expose("readings", [lo, far]))))

        assert len({name for _, name in three}) == 3
        assert two[1] == three[2]


class TestNameClashingTests:
    def _model(self, *tests: Any, name: str = "m") -> Dict[str, Any]:
        return {"name": name, "columns": [{"name": "c", "tests": list(tests)}]}

    def test_a_nested_test_takes_its_name_beside_arguments(self) -> None:
        flat = [{"t": {"expression": ">= -9"}}, {"t": {"expression": "<= 9"}}]
        nested = [{"t": {"arguments": body}} for entry in flat for body in entry.values()]

        (of_flat,) = name_clashing_tests([self._model(*flat)], "tests")
        (of_nested,) = name_clashing_tests([self._model(*nested)], "tests")

        body = of_nested["columns"][0]["tests"][1]["t"]
        assert body == {
            "name": of_flat["columns"][0]["tests"][1]["t"]["name"],
            "arguments": {"expression": "<= 9"},
        }

    def test_a_name_an_entry_carries_is_kept_and_not_given_twice(self) -> None:
        own = {"fluid_rule": {"name": "not_null_m_c", "sql": "x"}}
        (model,) = name_clashing_tests([self._model("not_null", own)], "tests")
        tests = model["columns"][0]["tests"]

        assert tests[1] == own
        assert tests[0]["not_null"]["name"] != "not_null_m_c"

    def test_tests_that_differ_in_config_only_get_two_names(self) -> None:
        tests = [{"t": {"x": 1, "config": {"where": w}}} for w in ("a", "b", "c")]
        (model,) = name_clashing_tests([self._model(*tests)], "tests")

        assert len({dbt_test_name(t, "m", "c") for t in model["columns"][0]["tests"]}) == 3

    def test_a_version_is_part_of_the_name(self) -> None:
        versioned = {**self._model("unique"), "versions": [{"v": 2}]}
        other = self._model("unique", name="m_v2")

        first, second = name_clashing_tests([versioned, other], "tests")

        assert first == versioned
        assert second["columns"][0]["tests"] != ["unique"]

    def test_the_input_is_left_as_it_was(self) -> None:
        model = self._model({"t": {"x": ">= -9"}}, {"t": {"x": "<= 9"}})
        before = json.dumps(model)

        name_clashing_tests([model], "tests")

        assert json.dumps(model) == before


# ── real dbt ─────────────────────────────────────────────────────────────────────────────

#: ``dbt_utils.expression_is_true`` as this project calls it, so no package is downloaded.
_EXPRESSION_MACRO = """
{% test expression_is_true(model, expression, column_name=None) %}
select * from {{ model }} where not({{ column_name }} {{ expression }})
{% endtest %}
"""


def _dbt() -> str:
    beside = Path(sys.executable).parent / "dbt"
    binary = str(beside) if beside.exists() else shutil.which("dbt")
    if binary is None:
        if os.environ.get("FLUID_REQUIRE_DBT") == "1":
            pytest.fail("FLUID_REQUIRE_DBT=1 and no dbt binary was found")
        pytest.skip("dbt not installed")
    pytest.importorskip("dbt.adapters.duckdb")
    return binary


def _project(root: Path, schema_yml: str) -> Path:
    """A dbt project that stores its failures, as the analytics template's does."""
    utils = root / "dbt_packages" / "dbt_utils"
    for folder in (root / "models", utils / "macros"):
        folder.mkdir(parents=True)
    (root / "dbt_project.yml").write_text(
        'name: garden\nversion: "1.0"\nprofile: garden\nconfig-version: 2\n'
        "data_tests:\n  +store_failures: true\n"
    )
    (root / "profiles.yml").write_text(
        "garden:\n  target: dev\n  outputs:\n    dev:\n      type: duckdb\n"
        f"      path: {root / 'g.duckdb'}\n"
    )
    # dbt refuses an installed package that no file lists.
    (root / "packages.yml").write_text("packages:\n  - local: dbt_packages/dbt_utils\n")
    (utils / "dbt_project.yml").write_text(
        'name: dbt_utils\nversion: "1.0"\nconfig-version: 2\nmacro-paths: [macros]\n'
    )
    (utils / "macros" / "expression_is_true.sql").write_text(_EXPRESSION_MACRO)
    # One row breaks each bound of ``latitude``, and ``Herb`` breaks the list that holds ``herb``.
    (root / "models" / "readings.sql").write_text(
        f"select * from (values (-91.0, 1.0, 'Herb'), (95.0, 2.0, 'Herb'), (99.0, 3.0, 'Herb')) "
        f"as t(latitude, {LONG}, zone)"
    )
    (root / "models" / "schema.yml").write_text(schema_yml, encoding="utf-8")
    return root


def _run_dbt(root: Path, *argv: str) -> "subprocess.CompletedProcess[str]":
    env = {**os.environ, "DBT_PROFILES_DIR": str(root), "DBT_SEND_ANONYMOUS_USAGE_STATS": "false"}
    return subprocess.run(
        [_dbt(), *argv, "--no-use-colors", "--project-dir", str(root)],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
    )


ALL_RULES = [dict(rule, id=f"{kind}_{rule['id']}") for kind, two in CLASHES.items() for rule in two]


class TestWithRealDbt:
    @SURFACES
    def test_dbt_parses_a_project_that_stores_failures(self, surface: Any, tmp_path: Path) -> None:
        text = surface(_contract(_expose("readings", ALL_RULES)))
        done = _run_dbt(_project(tmp_path, text), "parse")

        assert done.returncode == 0, done.stdout + done.stderr
        nodes = json.loads((tmp_path / "target" / "manifest.json").read_text())["nodes"].values()
        tests = [node for node in nodes if node["resource_type"] == "test"]
        assert len(tests) == len(ALL_RULES)
        # The names this module predicts are the ones dbt gives, cut-off ones included.
        predicted = sorted(name for _, name in _named(text))
        assert sorted(node["unique_id"].split(".")[2] for node in tests) == predicted
        assert len({node["alias"].casefold() for node in tests}) == len(tests)

    def test_each_bound_stores_its_own_failures(self, tmp_path: Path) -> None:
        duckdb = pytest.importorskip("duckdb")
        text = _exported(_contract(_expose("readings", CLASHES["sign"])))
        _run_dbt(_project(tmp_path, text), "build")

        with duckdb.connect(str(tmp_path / "g.duckdb"), read_only=True) as con:
            tables = con.execute(
                "select table_name from information_schema.tables where table_schema like '%audit'"
            ).fetchall()
            stored = {
                name: con.execute(f'select count(*) from main_dbt_test__audit."{name}"').fetchone()
                for (name,) in tables
            }
        assert sorted(stored.values()) == [(1,), (2,)]
