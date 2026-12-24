# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract on two clouds without ``--provider``: plan, dry run and apply ask for it. Offline."""

from __future__ import annotations

import copy
import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.cli._apply_opentofu_engine import resolve_apply_engine
from fluid_build.cli._common import CLIError

pytestmark = [pytest.mark.unit]

LOG = logging.getLogger("test.two_clouds_without_provider")

_LOCATIONS: Dict[str, Dict[str, Any]] = {
    "gcp": {"project": "library-1", "dataset": "library", "table": "loans"},
    "aws": {"bucket": "library-loans", "path": "loans/", "database": "library", "table": "loans"},
    "snowflake": {
        "account": "library-main",
        "database": "SHELF_DB",
        "schema": "LENDING",
        "table": "LOANS",
    },
    "databricks": {"catalog": "library", "schema": "lending", "table": "loans"},
    "kafka": {"topic": "loans", "cluster": "library"},
    "local": {"path": "out/loans.csv"},
}
_REGIONS = {"gcp": "europe-west1", "aws": "eu-west-1"}
_FORMATS = {
    "gcp": "bigquery_table",
    "aws": "parquet",
    "snowflake": "snowflake_table",
    "databricks": "delta",
    "kafka": "avro",
    "local": "csv",
}


def _expose(cloud: str) -> Dict[str, Any]:
    location = dict(_LOCATIONS[cloud])
    if cloud in _REGIONS:
        location["region"] = _REGIONS[cloud]
    return {
        "exposeId": f"on_{cloud}",
        "kind": "table",
        "version": "1.0.0",
        "binding": {"platform": cloud, "format": _FORMATS[cloud], "location": location},
        "contract": {"schema": [{"name": "id", "type": "integer"}]},
    }


def _on(*clouds: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "domain": "library",
        "metadata": {
            "layer": "Silver",
            "owner": {"team": "desk", "email": "desk@library.example.org"},
        },
        "exposes": [_expose(cloud) for cloud in clouds],
    }


@pytest.fixture(autouse=True)
def _accounts_in_the_environment(monkeypatch, tmp_path):
    for name, value in {
        "AWS_ACCOUNT_ID": "111122223333",
        "SNOWFLAKE_ACCOUNT": "library-main",
        "GOOGLE_CLOUD_PROJECT": "library-1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("FLUID_PROVIDER", raising=False)
    monkeypatch.chdir(tmp_path)


def _run(tmp_path: Path, capsys: Any, contract: Dict[str, Any], *argv: str) -> tuple:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    code = main([argv[0], str(path), *argv[1:]])
    out = capsys.readouterr()
    return code, " ".join((out.out + out.err).split())


def _engine(contract: Dict[str, Any], *, provider: Any = None, builds_only: bool = False) -> str:
    args = SimpleNamespace(provider=provider, contract="contract.fluid.yaml", env=None)
    return resolve_apply_engine(args, LOG, copy.deepcopy(contract), builds_only=builds_only)


class TestTwoClouds:
    @pytest.mark.parametrize("clouds", [("gcp", "aws"), ("aws", "gcp")], ids="-".join)
    @pytest.mark.parametrize(
        "argv",
        [("plan", "--out", "p.json"), ("apply", "--dry-run"), ("apply", "--yes")],
        ids=" ".join,
    )
    def test_each_command_asks_which_one(self, tmp_path, capsys, clouds, argv):
        code, shown = _run(tmp_path, capsys, _on(*clouds), *argv)
        assert code == 1 and "pass --provider" in shown, shown
        assert "retired" not in shown and not (tmp_path / "p.json").exists()

    @pytest.mark.parametrize("clouds", [("databricks", "aws"), ("aws", "databricks")], ids="-".join)
    def test_also_with_a_cloud_that_has_no_native_apply(self, clouds):
        with pytest.raises(CLIError) as stopped:
            _engine(_on(*clouds))
        assert stopped.value.event == "generate_iac_ambiguous_provider"

    @pytest.mark.parametrize("cloud", ["gcp", "aws"])
    def test_with_a_provider_each_one_applies(self, tmp_path, capsys, cloud):
        assert _engine(_on("gcp", "aws"), provider=cloud) == "opentofu"
        argv = ("plan", "--provider", cloud, "--out", "p.json")
        code, shown = _run(tmp_path, capsys, _on("gcp", "aws"), *argv)
        assert code == 0 and (tmp_path / "p.json").exists(), shown

    @pytest.mark.parametrize("argv", [("plan", "--out", "p.json"), ("apply", "--dry-run")])
    def test_also_where_local_comes_before_a_cloud(self, tmp_path, capsys, argv):
        """The last one is the one that would apply, and a cloud does so with a provider only."""
        code, shown = _run(tmp_path, capsys, _on("local", "aws"), *argv)
        assert code == 1 and "pass --provider" in shown, shown

    @pytest.mark.parametrize("argv", [("plan", "--out", "p.json"), ("apply", "--yes")])
    def test_an_error_in_the_contract_is_named_first(self, tmp_path, capsys, argv):
        contract = _on("gcp", "aws")
        contract["exposes"][0]["polcy"] = {"classification": "PII"}
        code, shown = _run(tmp_path, capsys, contract, *argv)
        assert code == 1 and "polcy" in shown and "pass --provider" not in shown, shown


class TestWhatStaysAsItWas:
    @pytest.mark.parametrize("mode", ["amend-and-build", "replace-and-build"])
    def test_apply_in_a_build_mode_does_not_ask(self, tmp_path, monkeypatch, capsys, mode):
        ran: list = []
        monkeypatch.setattr(
            "fluid_build.build_runners.run_builds_from_args",
            lambda *_a, **_k: ran.append(mode) or 0,
        )
        argv = ("apply", "--mode", mode, "--yes", "--allow-data-loss")
        code, shown = _run(tmp_path, capsys, _on("gcp", "aws"), *argv)
        assert (code, ran) == (0, [mode]), shown

    def test_a_build_mode_runs_the_builds(self, tmp_path, capsys):
        assert _engine(_on("gcp", "aws"), builds_only=True) == "native"
        argv = ("plan", "--mode", "amend-and-build", "--out", "p.json")
        code, shown = _run(tmp_path, capsys, _on("gcp", "aws"), *argv)
        assert code == 0, shown

    def test_a_contract_the_local_provider_applies(self, tmp_path, capsys):
        assert _engine(_on("aws", "local")) == "native"
        code, shown = _run(tmp_path, capsys, _on("aws", "local"), "plan", "--out", "p.json")
        assert code == 0, shown

    def test_kafka_beside_one_cloud_is_no_question(self):
        assert _engine(_on("kafka", "snowflake")) == "opentofu"

    def test_one_cloud(self):
        assert _engine(_on("gcp", "gcp")) == "opentofu"

    def test_a_provider_the_contract_does_not_name_is_refused_in_a_build_mode_too(self):
        with pytest.raises(CLIError) as stopped:
            _engine(_on("gcp"), provider="aws", builds_only=True)
        assert stopped.value.event == "generate_iac_provider_mismatch"


def test_the_note_on_kafka_topics_reads_the_cloud_the_engine_is_picked_for(capsys):
    """A managed job's table on aws, a table on snowflake and a topic nothing here creates."""
    from fluid_build.cli.apply import _note_unprovisioned_topics

    topic = _expose("kafka")
    topic["binding"].update(format="kafka_topic", properties={"topic": {"partitions": 3}})
    rest = {**_on("snowflake"), "exposes": [_expose("snowflake"), topic]}
    whole = {**rest, "exposes": [_expose("aws"), *rest["exposes"]]}
    args = SimpleNamespace(provider=None, contract="contract.fluid.yaml")
    _note_unprovisioned_topics(whole, args)
    assert capsys.readouterr().out == ""  # two clouds: the engine has asked for one already
    _note_unprovisioned_topics(whole, args, rest)
    assert "--provider kafka" in capsys.readouterr().out
