# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A cloud expose beside a local one: plan, dry run and apply refuse the mix. Offline.

The last expose chose the provider of all of them, so with a local one last, or with
``--provider local``, a BigQuery table was written as a local CSV file and the run ended with
exit 0.
"""

from __future__ import annotations

import json

import pytest

from fluid_build.cli._common import CLIError
from tests.cli.test_two_clouds_without_provider import (  # noqa: F401 - the fixture is used by name
    _accounts_in_the_environment,
    _engine,
    _on,
    _run,
)

pytestmark = [pytest.mark.unit]


def _with_build(*clouds: str):
    """The contract of ``_on``, with a SQL build the local provider would run."""
    contract = _on(*clouds)
    contract["builds"] = [
        {
            "id": "loans",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS id"},
            "outputs": [f"on_{cloud}" for cloud in clouds],
        }
    ]
    return contract


COMMANDS = [("plan", "--out", "p.json"), ("apply", "--yes", "--dry-run"), ("apply", "--yes")]


@pytest.mark.parametrize("argv", COMMANDS, ids=" ".join)
@pytest.mark.parametrize("cloud", ["gcp", "aws", "snowflake"])
@pytest.mark.parametrize("local_last", [True, False], ids=["local-last", "local-first"])
def test_each_command_refuses_the_mix_in_either_order(tmp_path, capsys, argv, cloud, local_last):
    clouds = (cloud, "local") if local_last else ("local", cloud)
    code, shown = _run(tmp_path, capsys, _with_build(*clouds), *argv)
    assert code == 1, shown
    assert f"'on_{cloud}' on {cloud}" in shown and "'on_local' on local" in shown, shown
    assert f"pass --provider {cloud}" in shown, shown
    assert sorted(p.name for p in tmp_path.iterdir() if p.suffix == ".json") == []
    assert not (tmp_path / "out").exists() and not (tmp_path / "runtime" / "out").exists()


@pytest.mark.parametrize("argv", COMMANDS, ids=" ".join)
def test_naming_the_local_provider_does_not_hand_it_the_cloud(tmp_path, capsys, argv):
    contract = _with_build("gcp", "local")
    code, shown = _run(tmp_path, capsys, contract, *argv, "--provider", "local")
    assert code == 1 and "'on_gcp' on gcp" in shown, shown
    assert not (tmp_path / "out").exists() and not (tmp_path / "runtime" / "out").exists()


def test_naming_the_cloud_plans_its_part(tmp_path, capsys):
    contract = _on("gcp", "local")
    assert _engine(contract, provider="gcp") == "opentofu"
    argv = ("plan", "--provider", "gcp", "--out", "p.json")
    code, shown = _run(tmp_path, capsys, contract, *argv)
    assert code == 0 and (tmp_path / "p.json").exists(), shown


def test_two_clouds_and_local_name_both():
    with pytest.raises(CLIError) as refused:
        _engine(_on("gcp", "local", "aws"))
    assert refused.value.event == "apply_mixed_providers"
    assert "--provider gcp and once more with --provider aws" in refused.value.context["hint"]


def test_azure_beside_local_is_not_handed_to_the_local_provider():
    contract = _on("local", "local")
    contract["exposes"][0].update(exposeId="on_azure")
    contract["exposes"][0]["binding"]["platform"] = "azure"
    with pytest.raises(CLIError) as refused:
        _engine(contract, provider="local")
    assert refused.value.event == "apply_mixed_providers"
    assert "no provider applies azure" in refused.value.context["hint"]
    assert "--provider azure" not in refused.value.context["hint"]


def test_a_saved_plan_is_refused_too(tmp_path, capsys):
    """A plan made in a build mode is accepted, and an apply in that mode runs its builds."""
    plan = ("plan", "--mode", "amend-and-build", "--out", "p.json")
    code, shown = _run(tmp_path, capsys, _with_build("gcp", "local"), *plan)
    assert code == 0, shown
    recorded = json.loads((tmp_path / "p.json").read_text(encoding="utf-8"))["contract"]
    with pytest.raises(CLIError) as refused:
        _engine(recorded)
    assert refused.value.event == "apply_mixed_providers"


class TestAProfile:
    """``kind: data_profile``: a profile run writes it, no apply does."""

    @staticmethod
    def _profile(contract, index):
        contract["exposes"][index]["kind"] = "data_profile"
        return contract

    def test_a_local_one_beside_a_cloud_table_needs_the_provider_and_can_stay(self):
        with pytest.raises(CLIError) as refused:
            _engine(self._profile(_on("gcp", "local"), 1))
        hint = refused.value.context["hint"]
        assert "--provider gcp" in hint and "a profile run writes it" in hint
        assert "contract of its own" not in hint

    def test_one_on_a_cloud_beside_a_local_table_is_no_mix(self):
        assert _engine(self._profile(_on("gcp", "local"), 0), provider="local") == "native"


class TestWhatStaysAsItWas:
    def test_a_build_mode_runs_the_builds(self):
        assert _engine(_on("gcp", "local"), builds_only=True) == "native"
        assert _engine(_on("gcp", "local"), provider="local", builds_only=True) == "native"

    def test_a_cloud_table_that_a_job_outside_forge_writes_is_no_mix(self):
        """The local provider lands the local expose and nothing for the other one."""
        contract = _with_build("gcp", "local")
        contract["builds"][0]["outputs"] = ["on_local"]
        contract["builds"].append(
            {
                "id": "stream",
                "pattern": "embedded-logic",
                "engine": "flink",
                "properties": {"sql": "INSERT INTO on_gcp SELECT 1", "language": "flink_sql"},
                "outputs": ["on_gcp"],
            }
        )
        assert _engine(contract) == "native"
        assert _engine(contract, provider="local") == "native"

    def test_one_side_alone(self):
        assert _engine(_on("local", "local")) == "native"
        assert _engine(_on("gcp")) == "opentofu"

    def test_a_topic_beside_a_local_expose(self):
        assert _engine(_on("kafka", "local")) == "native"
