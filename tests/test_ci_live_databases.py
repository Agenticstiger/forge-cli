# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The DuckDB runner's Postgres and MySQL round trips run in CI, and cannot be skipped green.

What this file holds: the ``live-databases`` job of ``ci.yml`` starts both servers from images
pinned by digest, makes a missing server or extension a failure, asks that both test classes
ran, and is carried by the required check ``Test (Python 3.12)``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from tests._infrastructure import live_needs

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / ".github" / "workflows" / "ci.yml"


def _jobs() -> Dict[str, Dict[str, Any]]:
    return yaml.safe_load(CI.read_text(encoding="utf-8"))["jobs"]


def _step(job: Dict[str, Any], name: str) -> Dict[str, Any]:
    return next(step for step in job["steps"] if step.get("name") == name)


class TestTheLiveJobProvesWhatItIsFor:
    def test_both_servers_are_pinned_by_digest(self) -> None:
        services = _jobs()["live-databases"]["services"]
        assert set(services) == {"postgres", "mysql"}
        for service in services.values():
            assert "@sha256:" in service["image"]

    def test_a_missing_server_or_extension_fails_it(self) -> None:
        step = _step(_jobs()["live-databases"], "Round trips through both servers")
        assert step["env"][live_needs.DATABASES_VARIABLE] == "1"
        assert step["env"][live_needs.EXTENSIONS_VARIABLE] == "1"
        for name in ("TestDuckdbPostgresLive", "TestDuckdbMysqlLive"):
            assert f"test_duckdb_runner.py::{name}" in step["run"]
            assert f"test_duckdb_runner/{name}" in step["run"]
        assert "assert_lane_coverage.py live-databases.xml" in step["run"]

    def test_the_duckdb_floor_legs_cannot_skip_an_extension(self) -> None:
        job = _jobs()["duckdb-floor"]
        step = _step(job, "Run the DuckDB-version-sensitive tests on this version")
        assert step["env"][live_needs.EXTENSIONS_VARIABLE] == "1"


STEP = "The jobs that count for Python 3.12 besides the shards succeeded"


class TestARequiredCheckCarriesIt:
    def test_the_3_12_result_counts_it(self) -> None:
        result = _jobs()["test-result"]
        assert result["if"] == "always()"
        step = _step(result, STEP)
        assert step["if"] == "always() && matrix.python-version == '3.12'"
        assert step["env"]["NEEDS"] == "${{ toJSON(needs) }}"
        counted = step["env"]["JOBS"].split()
        assert "live-databases" in counted
        # A job named here and not needed, or needed and not named, would not count.
        assert sorted(counted) == sorted(set(result["needs"]) - {"test"})

    @pytest.mark.skipif(not (shutil.which("bash") and shutil.which("jq")), reason="bash and jq")
    @pytest.mark.parametrize(
        "outcome, code",
        [("success", 0), ("failure", 1), ("skipped", 1), ("cancelled", 1), (None, 1)],
    )
    def test_the_step_is_red_unless_the_job_succeeded(
        self, outcome: Optional[str], code: int
    ) -> None:
        step = _step(_jobs()["test-result"], STEP)
        # Every other job the step counts passed; a None outcome leaves this one out.
        needs = {job: {"result": "success"} for job in step["env"]["JOBS"].split()}
        if outcome is None:
            del needs["live-databases"]
        else:
            needs["live-databases"] = {"result": outcome}
        env = dict(os.environ, NEEDS=json.dumps(needs), JOBS=step["env"]["JOBS"])
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", step["run"]],
            env=env,
            capture_output=True,
            text=True,
        )
        assert done.returncode == code, done.stdout + done.stderr


class TestTheSwitch:
    def test_an_extension_that_is_missing_skips_on_a_laptop(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(live_needs.EXTENSIONS_VARIABLE, raising=False)
        with pytest.raises(pytest.skip.Exception):
            raise live_needs.extension_missing("httpfs is not installable here")

    def test_and_fails_where_the_job_requires_it(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(live_needs.EXTENSIONS_VARIABLE, "1")
        with pytest.raises(pytest.fail.Exception, match="httpfs is not installable"):
            raise live_needs.extension_missing("httpfs is not installable here")
