# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``policy.privacy.masking`` on a local output that a build other than DuckDB's loads.

A loader that lands the rows as the source has them is refused, on this target and on every other
one (``test_masking_nothing_applies.py``), and one whose job may treat the columns itself gets a
note.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.build_runners.base import _execute_acquisition_build
from fluid_build.cli import main
from fluid_build.iac import masking_gate
from fluid_build.iac.masking_gate import masking_errors, masking_notes

pytestmark = [pytest.mark.unit]

PLAIN = ["dlt", "meltano", "airbyte"]


def _build(engine: str, settings: Optional[Dict[str, Any]] = None, **connection: Any):
    source = {
        "kind": "filesystem",
        "connection": {"uri": "loans.csv", **connection},
        "mode": "full_refresh",
        "streams": ["loans"],
        "reader": {"format": "csv"},
    }
    properties = {"source": source, **({engine: settings} if settings else {})}
    return {
        "id": "load",
        "pattern": "acquisition",
        "engine": engine,
        "outputs": ["loans"],
        "properties": properties,
    }


def _contract(
    build: Dict[str, Any], *, platform: str = "local", form: str = "parquet", masked=True
):
    expose: Dict[str, Any] = {
        "exposeId": "loans",
        "kind": "table",
        "binding": {
            "platform": platform,
            "format": form,
            "location": {"path": "out/loans.parquet"},
        },
        "contract": {"schema": [{"name": "email", "type": "string"}]},
    }
    if masked:
        rule = {"column": "email", "strategy": "mask", "params": {"keepLast": 2}}
        expose["policy"] = {"privacy": {"masking": [rule]}}
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "desk"}},
        "builds": [build],
        "exposes": [expose],
    }


def _run(command: str, contract: Dict[str, Any], capsys: Any, caplog: Any) -> "tuple[int, str]":
    Path("contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    name, *flags = command.split(" ", 1)
    try:
        code = main(["--no-color", name, "contract.fluid.yaml", *" ".join(flags).split()])
    except SystemExit as stop:
        code = int(stop.code or 0)
    return code, " ".join(("".join(capsys.readouterr()) + caplog.text).split())


@pytest.mark.parametrize("engine", PLAIN)
class TestALoaderThatTreatsNothing:
    @pytest.mark.parametrize("command", ["validate", "plan", "apply --yes --mode amend-and-build"])
    def test_every_command_refuses(self, engine, command, tmp_path, monkeypatch, capsys, caplog):
        monkeypatch.chdir(tmp_path)
        code, said = _run(command, _contract(_build(engine)), capsys, caplog)
        assert code != 0
        assert "nothing would apply policy.privacy.masking of loans (email)" in said
        assert "an acquisition build on DuckDB" in said
        assert not Path("out").exists()

    def test_the_dispatcher_refuses_before_the_loader_is_looked_up(self, engine, tmp_path, capsys):
        contract = _contract(_build(engine))
        code = _execute_acquisition_build(contract["builds"][0], contract, tmp_path, dry_run=False)
        assert code == 1
        assert "nothing would apply" in " ".join(capsys.readouterr().out.split())

    def test_without_masking_nothing_is_said(self, engine):
        contract = _contract(_build(engine), masked=False)
        assert masking_errors(contract) == [] and masking_notes(contract) == []

    def test_on_a_cloud_it_is_refused_too(self, engine):
        contract = _contract(_build(engine), platform="aws")
        (error,) = masking_errors(contract)
        assert "of loans (email)" in error
        assert masking_notes(contract) == []

    def test_the_refusal_is_one_switch(self, engine, monkeypatch):
        monkeypatch.setattr(masking_gate, "REFUSE_PLAIN_LOADERS", False)
        contract = _contract(_build(engine))
        assert masking_errors(contract) == []
        assert "the local target does not apply" in masking_notes(contract)[0]


@pytest.mark.parametrize(
    "build",
    [
        _build("dlt", {"source_module": "sources/loans.py"}),
        _build("meltano", stream_maps={"loans": {"email": "md5(email)"}}),
        _build("kafka-connect", {"sink_connector_config": {"transforms": "mask"}}),
        {"id": "load", "pattern": "hybrid-reference", "engine": "dbt", "outputs": ["loans"]},
    ],
    ids=["dlt source module", "Singer stream maps", "a sink", "dbt"],
)
def test_a_build_that_may_treat_the_column_gets_a_note(build):
    contract = _contract(build)
    assert masking_errors(contract) == []
    (note,) = masking_notes(contract)
    assert "the local target does not apply the declared policy.privacy.masking (email)" in note
    assert "The build that writes this expose must treat these columns" in note


OTHER_TARGETS = ["kafka", "confluent", "pgvector", "postgres", "azure", "kubernetes", "other"]


@pytest.mark.parametrize("platform", OTHER_TARGETS)
class TestATargetForgeNeverMasksFor:
    def test_a_port_that_another_stage_delivers_gets_a_note(self, platform):
        """A DuckDB build lands the file and names the port, whose rule nothing would apply."""
        contract = _contract(_build("duckdb"), masked=False)
        port = {**_contract(_build("duckdb"), platform=platform)["exposes"][0], "exposeId": "port"}
        contract["exposes"].append(port)
        contract["builds"][0]["outputs"] = ["loans", "port"]
        (note,) = masking_notes(contract)
        assert f"applies the declared policy.privacy.masking (email) on {platform}." in note
        assert "exposes[port]" in note and "whatever delivers its rows" in note

    def test_one_that_a_loader_writes_is_refused(self, platform):
        contract = _contract(_build("dlt"), platform=platform)
        (error,) = masking_errors(contract)
        assert "of loans (email)" in error
        assert masking_notes(contract) == []

    def test_one_that_a_loader_may_treat_gets_a_note(self, platform):
        contract = _contract(_build("dlt", {"source_module": "loans.py"}), platform=platform)
        assert masking_errors(contract) == []
        (note,) = masking_notes(contract)
        assert "Treat these columns in the build that writes this expose" in note

    def test_without_masking_there_is_none(self, platform):
        assert masking_notes(_contract(_build("dlt"), platform=platform, masked=False)) == []


def test_a_duckdb_acquisition_build_is_left_alone():
    contract = _contract(_build("duckdb"))
    assert masking_errors(contract) == [] and masking_notes(contract) == []


@pytest.mark.parametrize(("masked", "code"), [(True, 1), (False, 0)], ids=["masked", "plain"])
def test_verify_says_that_it_could_not_check_a_mask(
    masked, code, tmp_path, monkeypatch, capsys, caplog
):
    monkeypatch.chdir(tmp_path)
    contract = _contract(_build("duckdb"), form="other", masked=masked)
    other = {**contract["exposes"][0], "exposeId": "fines"}
    other = {k: v for k, v in other.items() if k != "policy"}
    other["binding"] = {
        "platform": "local",
        "format": "csv",
        "location": {"path": "fines.csv"},
    }
    contract["exposes"].append(other)
    Path("fines.csv").write_text("email\nx\n", encoding="utf-8")
    got, said = _run("verify --strict", contract, capsys, caplog)
    assert ("Masking was not checked: loans.email" in said) is masked
    assert got == code, said[-600:]


@pytest.mark.parametrize("command", ["validate", "plan"])
def test_the_tokenize_hook_is_said_to_change_no_value(
    command, tmp_path, monkeypatch, capsys, caplog
):
    monkeypatch.chdir(tmp_path)
    build = _build("duckdb")
    build["properties"]["preLand"] = ["tokenize_pii"]
    code, said = _run(command, _contract(build, masked=False), capsys, caplog)
    assert code == 0
    assert "tokenize_pii names the columns that look like personal data" in said
    assert "It changes no value. Declare policy.privacy.masking" in said


def test_other_hooks_get_no_note():
    build = _build("duckdb")
    build["properties"]["preLand"] = ["dlp_scan", "quality_gate"]
    assert masking_notes(_contract(build, masked=False)) == []


def _two_exposes(contract: Dict[str, Any]) -> Dict[str, Any]:
    second = {**contract["exposes"][0], "exposeId": "fines"}
    second.pop("policy", None)
    contract["exposes"].append(second)
    return contract


class TestTheOutputTheRunnerWrites:
    """The refusal reads which expose a build lands as its runner does."""

    @pytest.mark.parametrize("engine", PLAIN)
    @pytest.mark.parametrize("outputs", [[], None], ids=["an empty list", "none"])
    def test_a_build_that_names_no_output_writes_the_only_expose(self, engine, outputs, tmp_path):
        build = {**_build(engine), "outputs": outputs}
        if outputs is None:
            del build["outputs"]
        contract = _contract(build)
        assert "of loans (email)" in " ".join(masking_errors(contract))
        assert _execute_acquisition_build(build, contract, tmp_path, dry_run=False) == 1

    def test_beside_a_build_that_masks_and_names_it(self):
        raw = _build("dlt")
        del raw["outputs"]
        contract = _contract({**raw, "id": "raw"})
        contract["builds"].append({**_build("duckdb"), "id": "clean"})
        (error,) = masking_errors(contract)
        assert "build 'raw'" in error and "of loans (email)" in error

    def test_the_only_build_without_an_id_writes_the_first_expose(self):
        build = _build("dlt")
        del build["outputs"], build["id"]
        assert "of loans (email)" in " ".join(masking_errors(_two_exposes(_contract(build))))

    def test_a_note_reads_it_the_same_way(self):
        build = {"id": "load", "pattern": "hybrid-reference", "engine": "dbt", "outputs": []}
        assert "the local target does not apply" in " ".join(masking_notes(_contract(build)))

    @pytest.mark.parametrize("outputs", [[["loans"]], "loans", [{"loans": 1}]])
    def test_outputs_that_are_no_names_raise_nothing(self, outputs):
        for engine in ("dlt", "duckdb"):
            contract = _two_exposes(_contract({**_build(engine), "outputs": outputs}))
            assert isinstance(masking_errors(contract), list)
            assert isinstance(masking_notes(contract), list)
