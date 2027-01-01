# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``builds[].dependencies`` in a run of several builds: a plain local apply and the build runner."""

from __future__ import annotations

import json
import random
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.observability import apply_run
from fluid_build.providers.local.planner import plan_actions
from fluid_build.util.build_dependencies import build_graph

FAILS = "select * from nowhere"
PLAIN: List[str] = []
BUILD = ["--mode", "amend-and-build"]
WAYS = pytest.mark.parametrize("way", [PLAIN, BUILD], ids=["plain", "amend-and-build"])


def _build(name: str, sql: str, **waits: Optional[str]) -> Dict[str, Any]:
    """A build ``name`` writing the expose ``name``; ``waits`` is ``other=condition``."""
    build: Dict[str, Any] = {
        "id": name,
        "pattern": "embedded-logic",
        "engine": "sql",
        "properties": {"sql": sql},
        "outputs": [name],
    }
    if waits:
        build["dependencies"] = [
            {"buildId": other, **({"condition": condition} if condition else {})}
            for other, condition in waits.items()
        ]
    return build


def _contract(*builds: Dict[str, Any], version: str = "0.7.7") -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "garden.beds_v1",
        "name": "Garden beds",
        "metadata": {"layer": "Silver", "productType": "ADP", "owner": {"team": "garden"}},
        "builds": list(builds),
        "exposes": [
            {
                "exposeId": build["id"],
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": f"out/{build['id']}.csv"},
                },
                "contract": {"schema": [{"name": "id", "type": "integer"}]},
            }
            for build in builds
        ],
    }


@pytest.fixture(autouse=True)
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("FLUID_ENV", "FLUID_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _run(contract: Dict[str, Any], *args: str) -> int:
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")
    return main(["apply", "contract.fluid.yaml", *args, "--yes"])


def _written() -> List[str]:
    return sorted(p.stem for p in Path("out").glob("*.csv"))


class _Report:
    """Keeps what the build runner records on the apply's run report."""

    def __init__(self) -> None:
        self.builds: List[Dict[str, Any]] = []

    def record_build(self, *, build_id, status, run=None, reason=None):
        self.builds.append({"build_id": build_id, "status": status, "reason": reason})

    def build_failed(self, event):
        pass


@WAYS
@pytest.mark.parametrize(
    "condition,b_runs",
    [("success", False), (None, False), ("completion", True), ("always", True)],
)
def test_after_a_failed_build(way, condition, b_runs) -> None:
    contract = _contract(_build("a", FAILS), _build("b", "select 1 as id", a=condition))

    assert _run(contract, *way) == 1
    assert _written() == (["b"] if b_runs else [])


@WAYS
@pytest.mark.parametrize("condition", ["success", None, "completion", "always"])
def test_after_a_build_that_succeeds(way, condition) -> None:
    contract = _contract(_build("a", "select 1 as id"), _build("b", "select 2 as id", a=condition))

    assert _run(contract, *way) == 0
    assert _written() == ["a", "b"]


@WAYS
@pytest.mark.parametrize(
    "c_waits,written", [("success", []), ("completion", ["c"]), ("always", ["c"])]
)
def test_three_in_a_row_listed_backwards(way, c_waits, written, capsys) -> None:
    contract = _contract(
        _build("c", "select 3 as id", b=c_waits),
        _build("b", "select 2 as id", a="success"),
        _build("a", FAILS),
    )

    assert _run(contract, *way) == 1
    assert _written() == written
    assert "Build 'b' skipped: it waits for build 'a', which did not succeed." in (
        capsys.readouterr().out
    )


@WAYS
@pytest.mark.parametrize("condition", ["success", None, "completion"])
def test_a_build_reads_the_file_that_the_build_it_waits_for_wrote_now(way, condition) -> None:
    Path("out").mkdir()
    Path("out/a.csv").write_text("id\n1\n")  # of an earlier run
    contract = _contract(
        _build("c", "select id + 1 as id from read_csv('out/b.csv')", b=condition),
        _build("b", "select id + 1 as id from read_csv('out/a.csv')", a=condition),
        _build("a", "select 100 as id"),
    )

    assert _run(contract, *way) == 0
    assert Path("out/b.csv").read_text().split() == ["id", "101"]
    assert Path("out/c.csv").read_text().split() == ["id", "102"]


def test_a_saved_plan_does_so_too() -> None:
    Path("out").mkdir()
    Path("out/a.csv").write_text("id\n1\n")
    contract = _contract(
        _build("b", "select id + 1 as id from read_csv('out/a.csv')", a="success"),
        _build("a", "select 100 as id"),
    )
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")

    assert main(["plan", "contract.fluid.yaml", "--out", "plan.json"]) == 0
    assert main(["apply", "plan.json", "--yes"]) == 0
    assert Path("out/b.csv").read_text().split() == ["id", "101"]


@WAYS
def test_a_file_that_cannot_be_written_is_a_failure_of_its_build(way) -> None:
    Path("out/a.csv").mkdir(parents=True)  # a folder where the file belongs
    contract = _contract(_build("a", "select 1 as id"), _build("b", "select 2 as id", a="success"))

    assert _run(contract, *way) == 1
    assert not Path("out/b.csv").exists()


@WAYS
def test_a_build_without_an_id_waits_too(way) -> None:
    second = _build("b", "select 2 as id", a="success")
    del second["id"]
    contract = _contract(_build("a", FAILS), _build("b", "select 2 as id"))
    contract["builds"][1] = second

    assert _run(contract, *way) == 1
    assert _written() == []


@WAYS
def test_an_entry_that_cannot_be_read_leaves_the_others(way, capsys) -> None:
    second = _build("b", "select 2 as id", a="success")
    second["dependencies"].insert(0, {"condition": "success"})
    contract = _contract(_build("a", FAILS), second)

    assert _run(contract, *way) == 1
    assert _written() == []
    assert "dependencies[0] names no buildId" in capsys.readouterr().out


def test_a_plain_apply_says_which_build_it_does_not_run(capfd) -> None:
    script = {"id": "a", "pattern": "hybrid-reference", "engine": "python", "outputs": []}
    contract = _contract(_build("b", "select 2 as id", a="success"))
    contract["builds"].insert(0, script)

    assert _run(contract) == 0
    assert _written() == ["b"]
    said = capfd.readouterr()
    assert "Build b waits for a, which this apply does not run" in said.out + said.err


@WAYS
def test_the_older_table_of_a_skipped_build_stays(way) -> None:
    Path("out").mkdir()
    Path("out/b.csv").write_text("id\n99\n")
    contract = _contract(_build("a", FAILS), _build("b", "select 1 as id", a="success"))

    assert _run(contract, *way) == 1
    assert Path("out/b.csv").read_text() == "id\n99\n"


def test_the_report_of_a_plain_apply_says_skipped_and_why() -> None:
    contract = _contract(_build("a", FAILS), _build("b", "select 1 as id", a="success"))

    assert _run(contract) == 1
    lines = Path("runtime/out/local_apply_log.jsonl").read_text().splitlines()
    skipped = [r for r in map(json.loads, lines) if r.get("skipped")]
    assert [r["status"] for r in skipped] == ["skipped", "skipped"]  # its SQL and its file
    assert skipped[0]["build"] == "b"
    assert skipped[0]["waits_for"] == "a"
    assert skipped[0]["reason"] == "dependency_not_successful"


def test_the_report_of_the_build_runner_says_skipped_and_why(monkeypatch, capsys) -> None:
    contract = _contract(_build("a", FAILS), _build("b", "select 1 as id", a="success"))
    report = _Report()
    monkeypatch.setattr(apply_run, "current_apply_run", lambda: report)
    assert _run(contract, *BUILD) == 1

    assert report.builds[-1] == {
        "build_id": "b",
        "status": "skipped",
        "reason": "dependency_not_successful:a",
    }
    out = capsys.readouterr().out
    assert "Skipped: 1" in out and "Failed: 1" in out


def test_a_build_that_was_not_run_for_a_missing_script_has_not_succeeded() -> None:
    script = {"id": "a", "pattern": "hybrid-reference", "engine": "python", "outputs": ["a"]}
    contract = _contract(script, _build("b", "select 1 as id", a="success"))

    assert _run(contract, *BUILD) == 1
    assert _written() == []


def _after_a_missing_script(sql: str, **waits: Optional[str]) -> Dict[str, Any]:
    """``first`` runs ``sql``, then come ``a``, whose script is missing, and ``b``, which waits."""
    script = {"id": "a", "pattern": "hybrid-reference", "engine": "python", "outputs": ["a"]}
    return _contract(_build("first", sql), script, _build("b", "select 1 as id", **waits))


@pytest.mark.parametrize("condition", ["success", None])
def test_a_run_that_leaves_a_waiting_build_out_is_no_success(condition, monkeypatch, capfd) -> None:
    events: List[str] = []
    report = _Report()
    report.build_failed = events.append  # type: ignore[method-assign]
    monkeypatch.setattr(apply_run, "current_apply_run", lambda: report)

    assert _run(_after_a_missing_script("select 7 as id", a=condition), *BUILD) == 1
    assert _written() == ["first"]
    assert events == ["builds_waiting_not_run"]
    said = capfd.readouterr()
    assert "1 build(s) were not run, because a build they wait for was not run" in (
        said.out + said.err
    )


@pytest.mark.parametrize("condition", ["completion", "always"])
def test_one_that_need_not_succeed_holds_nothing_up(condition) -> None:
    assert _run(_after_a_missing_script("select 7 as id", a=condition), *BUILD) == 0
    assert _written() == ["b", "first"]


def test_a_skip_that_is_expected_holds_nothing_up_and_is_named(capsys) -> None:
    contract = _after_a_missing_script("select 7 as id", a="success")

    assert _run(contract, *BUILD, "--allow-skipped-builds") == 0
    assert _written() == ["b", "first"]
    assert "Build 'b' waits for build 'a', which was not run here" in capsys.readouterr().out


def test_a_failure_does_so_with_expected_skips_too() -> None:
    contract = _after_a_missing_script(FAILS, first="success")

    assert _run(contract, *BUILD, "--allow-skipped-builds") == 1
    assert _written() == []


def test_build_id_runs_that_build_and_asks_nothing() -> None:
    contract = _contract(_build("a", FAILS), _build("b", "select 1 as id", a="success"))

    assert _run(contract, *BUILD, "--build-id", "b") == 0
    assert _written() == ["b"]


@WAYS
@pytest.mark.parametrize(
    "a_waits,names",
    [({"b": "success"}, "'a', 'b' form a cycle"), ({"nope": "success"}, "names 'nope'")],
    ids=["cycle", "unknown"],
)
def test_entries_that_cannot_hold_are_passed_over(way, a_waits, names, capsys) -> None:
    second = {"a": "success"} if "b" in a_waits else {}
    contract = _contract(
        _build("a", "select 1 as id", **a_waits), _build("b", "select 2 as id", **second)
    )

    assert _run(contract, *way) == 0
    assert _written() == ["a", "b"]
    out = capsys.readouterr().out
    assert out.count("builds[].dependencies:") == 1
    assert names in out


@pytest.mark.parametrize("version", ["0.7.7", "0.8.0-preview.1"])
@pytest.mark.parametrize("named", ["nope", "b"], ids=["unknown", "cycle"])
def test_validate_notes_it_and_keeps_its_exit_code(version, named, capsys) -> None:
    contract = _contract(
        _build("a", "select 2 as id", **{named: "success"}),
        _build("b", "select 2 as id", a="success"),
        version=version,
    )
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")

    assert main(["validate", "contract.fluid.yaml", "--strict", "--format", "json"]) == 0
    notes = json.loads(capsys.readouterr().out)["notes"]
    assert sum("builds[].dependencies" in note for note in notes) == 1


def test_the_graph_drops_the_cycle_only() -> None:
    graph = build_graph(
        [
            {"id": "c", "dependencies": [{"buildId": "a"}]},
            {"id": "a", "dependencies": [{"buildId": "b"}]},
            {"id": "b", "dependencies": [{"buildId": "a"}, {"buildId": "b"}]},
        ]
    )

    assert graph.order == (1, 0, 2)  # a and b in the order given, c after a
    assert graph.needs == {0: ("a",)}
    assert "'a', 'b' form a cycle" in graph.warning


def test_thirty_contracts_without_dependencies_keep_their_order() -> None:
    rng = random.Random(20261231)
    for number in range(30):
        names = rng.sample("abcdefgh", rng.randint(1, 5))
        values = {name: rng.randint(0, 999) for name in names}
        contract = _contract(*[_build(n, f"select {values[n]} as id") for n in names])
        folder = Path(f"c{number}")
        folder.mkdir()

        actions = plan_actions(contract)
        assert [a["resource_id"] for a in actions if a["op"] == "execute_sql"] == [
            f"{n}__build" if n in values else n for n in names
        ]
        assert build_graph(contract["builds"]).order == tuple(range(len(names)))
        path = folder / "contract.fluid.yaml"
        path.write_text(yaml.safe_dump(contract, sort_keys=False), "utf-8")
        assert main(["apply", str(path), "--yes"]) == 0
        assert {p.stem: p.read_text().split() for p in (folder / "out").glob("*.csv")} == {
            n: ["id", str(v)] for n, v in values.items()
        }
