# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The secret scan asks no outside service, in CI and in the pre-commit hook.

Without ``--no-verify`` detect-secrets sends a key it finds to the service it belongs to, to
ask whether it is real, and drops it when the service says no.
"""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


class TestTheScanAsksNoService:
    def test_the_ci_step_does_not_verify(self) -> None:
        jobs = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text("utf-8"))[
            "jobs"
        ]
        calls = [
            line.strip()
            for job in jobs.values()
            for step in job.get("steps", [])
            for line in str(step.get("run", "")).splitlines()
            if line.strip().startswith("detect-secrets-hook ")
        ]
        assert calls
        assert all(" --no-verify " in call for call in calls), calls

    def test_the_pre_commit_hook_does_not_verify(self) -> None:
        config = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text("utf-8"))
        hooks = [
            hook
            for repo in config["repos"]
            for hook in repo["hooks"]
            if hook["id"] == "detect-secrets"
        ]
        assert hooks
        assert all("--no-verify" in hook["args"] for hook in hooks)
