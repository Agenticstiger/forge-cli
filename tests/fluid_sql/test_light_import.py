# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The FLUID SQL/1 and rules API loads the standard library and a few named forge modules.

A program that renders, checks or judges data rules imports ``fluid_build.fluid_sql`` and
nothing heavier: no third-party module (PyYAML included), no command line, no provider SDK.
The probe runs in a fresh interpreter, so modules an earlier test loaded do not hide an edge.
The static half of the same rule is the import-linter contract in ``.importlinter-external``.
"""

from __future__ import annotations

import json
import subprocess
import sys

#: The forge modules the rules path may load: the language, its two leaves, the versions (which
#: say whether a contract has rules), the extension that holds the rules from 0.8 on, and the rules.
ALLOWED = (
    "fluid_build",
    "fluid_build._forge_extensions",
    "fluid_build._schema_versions",
    "fluid_build.fluid_sql",
    "fluid_build.providers",
    "fluid_build.providers._sql_safety",
    "fluid_build.util",
    "fluid_build.util.column_type",
    "fluid_build.util.dq_rule_kind",
    "fluid_build.util.ref_confinement",
    "fluid_build.forge_datamodel",
    "fluid_build.forge_datamodel.semantics_builder",
    "fluid_build.forge_datamodel.time_grains",
    "fluid_build.data_rules",
)

#: What names the place of a rule in the extension, beside those.
IN_THE_EXTENSION = (*ALLOWED, "fluid_build._written_places", "fluid_build.util.named_items")

_PROBE = """
import json, sys
before = set(sys.modules)
import fluid_build.fluid_sql as fs
steps = {"import": set(sys.modules) - before}
fs.compile_rules({"fluidVersion": "0.7.7", "exposes": [{"exposeId": "e",
    "binding": {"platform": "local"}, "contract": {"schema": [{"name": "a", "type": "integer"}],
    "invariants": [{"id": "r", "check": "a > 0"}]}}]})

class _Cursor:
    def execute(self, sql):
        pass
    def fetchall(self):
        return [(1, 0, 1)]
verdict = fs.judge_rules(_Cursor(), {"fluidVersion": "0.7.7", "exposes": [{"exposeId": "e",
    "binding": {"platform": "local"}, "contract": {"schema": [{"name": "a", "type": "integer"}],
    "invariants": [{"id": "r", "check": "a > 0"}]}}]}, dialect="duckdb")
assert verdict == {"r": {"covered": 1, "violating": 0, "holds": True}}, verdict
assert "fluid_build.data_rules._judge" in sys.modules
steps["rules"] = set(sys.modules) - before
name = "io.github.agenticstiger.forge.data-rules"
found = fs.compile_rules({"fluidVersion": "0.8.0-preview.1", "exposes": [{"exposeId": "e",
    "binding": {"platform": "local"}, "contract": {"schema": [{"name": "a", "type": "integer"}]},
    "extensions": {name: {"invariants": [{"id": "r", "check": "a > 0"}]}}}]})
assert [rule.path for rule in found] == [("exposes", 0, "extensions", name, "invariants", 0)], found
steps["extension"] = set(sys.modules) - before
out = {}
for step, added in steps.items():
    foreign = sorted({m.split(".")[0] for m in added} - {"fluid_build"}
                     - set(sys.stdlib_module_names))
    out[step] = {"foreign": foreign, "forge": sorted(m for m in added
                                                     if m.split(".")[0] == "fluid_build")}
print(json.dumps(out))
"""


def _probe() -> dict:
    run = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE], capture_output=True, text=True, check=True
    )
    return json.loads(run.stdout.strip().splitlines()[-1])


def _outside(modules: list, named: tuple = ALLOWED) -> list:
    def allowed(name: str) -> bool:
        return any(
            name == a
            or (
                a in ("fluid_build.fluid_sql", "fluid_build.data_rules")
                and name.startswith(a + ".")
            )
            for a in named
        )

    return [m for m in modules if not allowed(m)]


def test_importing_the_language_loads_no_third_party_module() -> None:
    assert _probe()["import"]["foreign"] == []


def test_compiling_and_judging_rules_loads_no_third_party_module() -> None:
    assert _probe()["rules"]["foreign"] == []
    assert _probe()["extension"]["foreign"] == []


def test_the_rules_path_loads_only_the_named_forge_modules() -> None:
    probe = _probe()
    assert _outside(probe["import"]["forge"]) == []
    assert _outside(probe["rules"]["forge"]) == []
    assert _outside(probe["extension"]["forge"], IN_THE_EXTENSION) == []
    # The dbt writer is not on the path: judging rules needs no Jinja.
    assert "fluid_build.data_rules._dbt" not in probe["rules"]["forge"]


def test_the_rules_api_is_reached_from_the_language_package(monkeypatch) -> None:
    from fluid_build import fluid_sql
    from fluid_build.data_rules import _compile, _judge

    calls = []

    def compile_rules(contract, dialect=None):
        calls.append(("compile", contract, dialect))
        return ["rule"]

    def judge_rules(connection, contract, *, dialect):
        calls.append(("judge", connection, contract, dialect))
        return {"rule": {"covered": 1, "violating": 0, "holds": True}}

    monkeypatch.setattr(_compile, "compile_rules", compile_rules)
    monkeypatch.setattr(_judge, "judge_rules", judge_rules)
    contract = {"fluidVersion": "0.7.7"}

    assert fluid_sql.compile_rules(contract, "duckdb") == ["rule"]
    assert fluid_sql.judge_rules("connection", contract, dialect="duckdb") == {
        "rule": {"covered": 1, "violating": 0, "holds": True}
    }
    assert calls == [
        ("compile", contract, "duckdb"),
        ("judge", "connection", contract, "duckdb"),
    ]
    assert {"compile_rules", "judge_rules"} <= set(fluid_sql.__all__)


def test_dir_lists_the_rules_api_before_first_use() -> None:
    run = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            (
                "import fluid_build.fluid_sql as fs; print('judge_rules' in dir(fs), "
                "'compile_rules' in dir(fs))"
            ),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert run.stdout.split() == ["True", "True"]
