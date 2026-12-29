# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The masking rules of every output of a DuckDB acquisition build are applied, or it is refused."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

duckdb = pytest.importorskip("duckdb")

from fluid_build.build_runners._masking import rules_not_applied
from fluid_build.build_runners.duckdb.runner import execute_duckdb_build
from fluid_build.cli import main
from fluid_build.iac.masking_gate import masking_unapplied_reason
from tests.output_ports._serve_harness import serve_runner

pytestmark = [pytest.mark.unit]

NAMES = ["loans", "fines"]
ADDRESS = "reader@library.example"
LAST_TWO = [{"column": "email", "strategy": "mask", "params": {"keepLast": 2}}]
LAST_FOUR = [{"column": "email", "strategy": "mask", "params": {"keepLast": 4}}]


@pytest.fixture
def run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: Any, caplog: Any):
    """One command on a build that reads two streams into two outputs with these rules."""
    monkeypatch.chdir(tmp_path)

    def run(command: str, *rules: List[Dict[str, Any]], **properties: Any) -> "tuple[int, str]":
        for name in NAMES:  # without a uri, a stream names its file
            Path(name).write_text(f"id,email\n1,{ADDRESS}\n,{ADDRESS}\n", encoding="utf-8")
        columns = [{"name": "id", "type": "integer"}, {"name": "email", "type": "string"}]
        source = {
            "kind": "filesystem",
            "connection": {},
            "mode": "full_refresh",
            "streams": NAMES,
            "reader": {"format": "csv"},
        }
        contract = {
            "fluidVersion": "0.7.7",
            "kind": "DataProduct",
            "id": "library.loans",
            "name": "Loans",
            "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
            "builds": [
                {
                    "id": "load",
                    "pattern": "acquisition",
                    "engine": "duckdb",
                    "outputs": NAMES,
                    "properties": {"source": source, **properties},
                }
            ],
            "exposes": [
                {
                    "exposeId": name,
                    "kind": "table",
                    "binding": {
                        "platform": "local",
                        "format": "parquet",
                        "location": {"path": f"out/{name}.parquet", "table": name},
                    },
                    "contract": {"schema": columns},
                    **({"policy": {"privacy": {"masking": masking}}} if masking else {}),
                }
                for name, masking in zip(NAMES, rules, strict=True)
            ],
        }
        Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
        extra = ["--yes", "--mode", "amend-and-build"] if command == "apply" else []
        try:
            code = main(["--no-color", *command.split(), "contract.fluid.yaml", *extra])
        except SystemExit as stop:
            code = int(stop.code or 0)
        return code, " ".join(("".join(capsys.readouterr()) + caplog.text).split())

    return run


def _files_with_the_address() -> List[str]:
    """Every file but the sources that holds the value in clear, the dead-letter file included."""
    found = [p for p in Path().rglob("*") if p.is_file() and str(p) not in NAMES]
    assert found
    return [str(p) for p in found if ADDRESS.encode() in p.read_bytes()]


def _landed() -> Dict[str, str]:
    return {
        p.stem: duckdb.sql(f"SELECT email FROM read_parquet('{p}')").fetchall()[0][0]
        for p in Path().rglob("*.parquet")
    }


@pytest.mark.parametrize("command", ["validate", "plan", "apply", "generate iac"])
@pytest.mark.parametrize("first", [[], LAST_FOUR], ids=["no rules", "other rules"])
def test_a_rule_the_first_output_does_not_have_is_refused(run, first, command):
    code, said = run(command, first, LAST_TWO)
    assert code != 0
    assert "would not apply policy.privacy.masking of fines (email)" in said
    assert "a build of its own" in said
    assert ADDRESS not in said
    assert _landed() == {}


@pytest.mark.parametrize("first", [[], LAST_FOUR], ids=["no rules", "other rules"])
def test_a_port_on_such_an_output_shows_nothing_of_the_column(
    run, first, tmp_path, monkeypatch, capsys
):
    """An MCP output port builds nothing, so it starts on a contract that a plan refuses. The rows
    behind it can be raw then: it leaves the column out whatever the build did."""
    pytest.importorskip("mcp")
    from fluid_build.output_ports.mcp._handlers import tool_query_sql, tool_sample
    from fluid_build.output_ports.mcp.query_compiler import QueryValidationError
    from fluid_build.output_ports.mcp.server import SessionState

    code, said = run("plan", first, LAST_TWO)
    assert code != 0 and "would not apply policy.privacy.masking of fines (email)" in said
    Path("out").mkdir(exist_ok=True)
    duckdb.sql(f"SELECT 1 AS id, '{ADDRESS}' AS email").write_parquet("out/fines.parquet")
    contract = tmp_path / "contract.fluid.yaml"
    serve = serve_runner(tmp_path, monkeypatch, capsys, contract, expose_id="fines")
    code, said, started = serve(allow_sql=True)
    assert code == 0 and len(started) == 1, said
    state = SessionState(**{k: started[0][k] for k in ("contract", "expose", "policy", "logger")})

    sample = tool_sample(state, {"limit": 5})
    assert sample["columns"] == ["id"] and len(sample["rows"]) == 1
    table = state.get_driver().descriptor().table_reference
    every = tool_query_sql(state, {"sql": f"SELECT * FROM {table}"})
    assert every["columns"] == ["id"] and len(every["rows"]) == 1
    assert ADDRESS not in f"{sample}{every}"
    for sql in (
        f"SELECT email FROM {table}",
        f"SELECT upper(email) AS id FROM {table}",
        f"SELECT id FROM {table} WHERE email > 'reader'",
    ):
        with pytest.raises(QueryValidationError, match="email"):
            tool_query_sql(state, {"sql": sql})


@pytest.mark.parametrize("second", [LAST_TWO, []], ids=["the same rules", "no rules"])
def test_the_rules_of_the_first_output_are_applied_to_every_stream(run, second):
    """More may be masked than the second output asks for, never less."""
    code, said = run("apply", LAST_TWO, second)
    assert code == 0, said
    masked = "*" * (len(ADDRESS) - 2) + "le"
    assert _landed() == {"loans": masked, "fines": masked}
    assert _files_with_the_address() == []


def test_the_dead_letter_file_is_masked_too(run):
    gate = {"rule": "not_null", "columns": ["id"], "severity": "error"}
    quality = {"gates": [gate], "onError": "route_to_dlq"}
    code, said = run("apply", LAST_TWO, LAST_TWO, quality=quality)
    assert code == 0, said
    assert len(list(Path(".fluid", "dlq").rglob("*.ndjson"))) == len(NAMES)
    assert _files_with_the_address() == []


def test_without_rules_nothing_is_refused(run):
    code, said = run("apply", [], [])
    assert code == 0, said
    assert _landed() == {"loans": ADDRESS, "fines": ADDRESS}


def test_the_reason_names_every_output_and_column():
    def output(name: str, *rules: Dict[str, Any]) -> Dict[str, Any]:
        return {"exposeId": name, "policy": {"privacy": {"masking": list(rules)}}}

    phone = {"column": "phone", "strategy": "hash"}
    three = [output("loans"), output("fines", *LAST_TWO, phone), output("readers", phone)]
    assert "fines (email, phone), readers (phone)" in rules_not_applied(three)
    assert rules_not_applied([output("loans", *LAST_TWO, phone), output("fines", phone)]) == ""
    build = {"id": "l", "pattern": "acquisition", "engine": "duckdb"}
    contract = {"builds": [{**build, "outputs": ["loans", "fines"]}], "exposes": three[:2]}
    reason = masking_unapplied_reason(three[1], contract["builds"], contract)
    assert "fines (email, phone)" in str(reason)
    contract["builds"] = [{**build, "outputs": ["fines"]}]
    assert masking_unapplied_reason(three[1], contract["builds"], contract) is None


@pytest.mark.parametrize("strategy", ["scale", "shift", "permute"])
def test_a_distortion_of_a_later_output_is_not_applied(strategy):
    """Its plan reads the schema, the invariants and the contributor key of the first output."""
    rule = {"column": "amount", "strategy": strategy}
    alike = [{"exposeId": n, "policy": {"privacy": {"masking": [rule]}}} for n in NAMES]
    assert "fines (amount)" in rules_not_applied(alike)
    assert rules_not_applied([alike[0], {"exposeId": "fines"}]) == ""


def test_the_case_of_a_column_name_is_no_difference():
    upper = [{**LAST_TWO[0], "column": "Email"}]
    first, second = (
        {"exposeId": n, "policy": {"privacy": {"masking": rules}}}
        for n, rules in zip(NAMES, (LAST_TWO, upper), strict=True)
    )
    assert rules_not_applied([first, second]) == ""


def test_an_output_that_another_stage_delivers_is_not_this_build_s():
    masked = {"privacy": {"masking": LAST_TWO}}
    vectors = {"exposeId": "vectors", "binding": {"platform": "pgvector"}, "policy": masked}
    assert rules_not_applied([{"exposeId": "loans"}, vectors]) == ""


def test_the_runner_refuses_without_the_commands_in_front_of_it(run, tmp_path, capsys):
    """A contract can reach it another way, and it is the runner that would write the rows."""
    run("validate", [], LAST_TWO)
    contract = yaml.safe_load(Path("contract.fluid.yaml").read_text(encoding="utf-8"))
    code = execute_duckdb_build(contract["builds"][0], contract, tmp_path, dry_run=False)
    assert code != 0
    assert "would not apply policy.privacy.masking of fines (email)" in " ".join(
        "".join(capsys.readouterr()).split()
    )
    assert _landed() == {}
