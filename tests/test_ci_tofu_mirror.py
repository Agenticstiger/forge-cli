# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The tofu lanes of a pull request take the providers from a mirror, and a nightly run does
not.

``.github/actions/tofu-mirror`` makes a filesystem mirror of the pinned providers the only
place ``tofu init`` looks, so a slow registry fails no lane. What this file holds: each pull
request job that installs OpenTofu uses it, the cached mirror is renewed weekly and with the
pins, it holds every pinned provider, and one scheduled job still asks the registry.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

from fluid_build.cli._common import CLIError
from fluid_build.iac.versions import PROVIDER_PINS
from tests._infrastructure import tofu_report

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / ".github" / "workflows" / "iac-tests.yml"
ACTION = ROOT / ".github" / "actions" / "tofu-mirror" / "action.yml"
SCRIPT = ROOT / "scripts" / "ci" / "tofu_providers.py"

#: Jobs that install OpenTofu and do not take the mirror: the nightly and dispatched ones,
#: which run the way a user does.
FROM_THE_REGISTRY = {
    "providers-from-registry",
    "nightly-databricks-minilake",
    "stage3-aws",
    "stage3-gcp",
}


def _script() -> Any:
    spec = importlib.util.spec_from_file_location("_tofu_providers", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _jobs() -> Dict[str, Dict[str, Any]]:
    return yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]


def _uses(job: Dict[str, Any]) -> List[str]:
    return [str(step.get("uses", "")) for step in job["steps"]]


class TestTheLanesTakeTheMirror:
    def test_each_pull_request_job_that_installs_tofu_takes_it(self) -> None:
        taking = set()
        for name, job in _jobs().items():
            uses = _uses(job)
            installs = [
                i for i, ref in enumerate(uses) if ref.startswith("opentofu/setup-opentofu@")
            ]
            if not installs or name in FROM_THE_REGISTRY:
                # None of these is pointed at the mirror; the nightly job may fill it.
                assert all(
                    step.get("with", {}).get("fill-only") == "true"
                    for step in job["steps"]
                    if step.get("uses") == "./.github/actions/tofu-mirror"
                ), name
                continue
            assert uses[installs[0] + 1] == "./.github/actions/tofu-mirror", name
            taking.add(name)
        assert taking == {"stage1-unit", "stage1-lanes", "stage2-emulator"}

    def test_a_change_to_the_mirror_runs_the_lanes(self) -> None:
        workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
        # PyYAML reads the key ``on`` as True.
        paths = workflow[True]["pull_request"]["paths"]
        assert "scripts/ci/tofu_providers.py" in paths
        assert ".github/actions/tofu-mirror/**" in paths


class TestTheCachedMirrorIsRenewed:
    def test_the_key_holds_the_week_the_pins_and_the_locks(self) -> None:
        text = ACTION.read_text(encoding="utf-8")
        assert "$(date -u +%G-W%V)" in text
        hashed = re.search(r"hashFiles\(([^)]*)\)", text)
        assert hashed is not None
        for path in (
            "fluid_build/iac/versions.py",
            "fluid_build/iac/providers/locks/*",
            "scripts/ci/tofu_providers.py",
        ):
            assert f"'{path}'" in hashed[1]
        # A restore-keys prefix would bring back an older week's providers.
        assert "restore-keys" not in text

    def test_a_scheduled_run_is_pointed_at_nothing(self) -> None:
        steps = yaml.safe_load(ACTION.read_text(encoding="utf-8"))["runs"]["steps"]
        assert steps
        for step in steps:
            assert "github.event_name != 'schedule'" in step["if"], step
        assert "TF_CLI_CONFIG_FILE" in steps[-1]["run"]
        assert steps[-1]["if"] == "github.event_name != 'schedule' && inputs.fill-only != 'true'"

    def test_the_nightly_job_fills_the_cache_after_its_direct_check(self) -> None:
        steps = _jobs()["providers-from-registry"]["steps"]
        # The same action as the lanes, so the same key.
        assert steps[-1]["uses"] == "./.github/actions/tofu-mirror"
        assert steps[-1]["with"] == {"fill-only": "true"}
        assert steps[-2]["run"] == "python3 scripts/ci/tofu_providers.py direct"


class TestAGapInTheMirrorIsRed:
    def test_the_action_says_the_lane_is_on_the_mirror(self) -> None:
        assert f"{tofu_report.MIRROR_VARIABLE}=1" in ACTION.read_text(encoding="utf-8")

    def test_and_there_a_provider_failure_does_not_become_a_skip(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(tofu_report.MIRROR_VARIABLE, raising=False)
        assert tofu_report.registry_outage_may_skip()
        monkeypatch.setenv(tofu_report.MIRROR_VARIABLE, "1")
        assert not tofu_report.registry_outage_may_skip()

    def test_a_failed_init_shows_what_tofu_printed(self) -> None:
        failed = CLIError(1, "opentofu_init_failed", {"error": "Error: no such provider"})
        assert tofu_report.tofu_output(failed) == "Error: no such provider"
        assert tofu_report.tofu_output(CLIError(1, "other_event", {"error": "x"})) == ""
        assert tofu_report.tofu_output(ValueError("x")) == ""


class TestTheScript:
    def test_it_reads_every_pin(self) -> None:
        assert _script().pins() == PROVIDER_PINS

    def test_each_lock_is_asked_for_with_every_provider_it_records(self) -> None:
        script = _script()
        asked = {label: (providers, lock) for label, providers, lock in script.modules()}
        locks = sorted(script.LOCKS.glob("*.terraform.lock.hcl"))
        assert locks
        for path in locks:
            providers, lock = asked[path.name.split(".")[0]]
            assert lock == path
            recorded = re.findall(
                r'^provider "registry\.opentofu\.org/([^"]+)"', path.read_text(), re.M
            )
            assert [p["source"] for p in providers.values()] == recorded

    def test_every_pinned_provider_is_asked_for(self) -> None:
        asked = {
            provider["source"].lower()
            for _label, providers, _lock in _script().modules()
            for provider in providers.values()
        }
        assert asked == {pin["source"].lower() for pin in PROVIDER_PINS.values()}

    def test_a_module_holds_its_providers_and_its_lock(self, tmp_path: Path) -> None:
        script = _script()
        for label, providers, lock in script.modules():
            script.write_module(tmp_path / label, providers, lock)
            main = (tmp_path / label / "main.tf").read_text(encoding="utf-8")
            assert all(p["source"] in main and p["version"] in main for p in providers.values())
            assert (tmp_path / label / script.LOCK_NAME).is_file() == (lock is not None), label

    def test_the_configuration_leaves_no_way_to_the_registry(self, tmp_path: Path) -> None:
        text = _script().config_text(tmp_path)
        assert "filesystem_mirror" in text
        assert "direct" not in text

    def test_the_scheduled_job_runs_it_against_the_registry(self) -> None:
        job = _jobs()["providers-from-registry"]
        assert "github.event_name == 'schedule'" in job["if"]
        assert any(
            step.get("run") == "python3 scripts/ci/tofu_providers.py direct"
            for step in job["steps"]
        )
