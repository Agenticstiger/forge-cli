# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every test that needs ``fluid-provider-sdk`` runs in the CI job that installs it.

Such a test skips where the package is missing, and the test matrix does not install it: 171 tests
stood like that, in no job, and three of them no longer held.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Set

import pytest
import yaml

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[1]
MARK = "tests/providers/_provider_sdk.py"
LOCK = "requirements/ci-provider-sdk.txt"

#: A test file that takes the mark, imports the package, or looks for it itself.
_NEEDS_IT = re.compile(
    r"^\s*(?:from|import) fluid_provider_sdk\b"
    r"|\bneeds_provider_sdk\b"
    r"|\b(?:importorskip|import_module|find_spec)\(\s*[\"']fluid_provider_sdk\b",
    re.M,
)


def _job() -> Dict[str, Any]:
    text = (REPO / ".github" / "workflows" / "ci.yml").read_text("utf-8")
    job: Dict[str, Any] = yaml.safe_load(text)["jobs"]["provider-sdk"]
    return job


def _files_that_need_the_package() -> Set[str]:
    return {
        path.relative_to(REPO).as_posix()
        for path in (REPO / "tests").rglob("test_*.py")
        if path != Path(__file__).resolve() and _NEEDS_IT.search(path.read_text("utf-8"))
    }


@pytest.mark.parametrize(
    "line",
    [
        "    from fluid_provider_sdk.testing import ProviderTestHarness",
        "import fluid_provider_sdk",
        "@needs_provider_sdk",
        'sdk = pytest.importorskip("fluid_provider_sdk")',
        "testing = pytest.importorskip(\n    'fluid_provider_sdk.testing'\n)",
        'HAS = importlib.util.find_spec("fluid_provider_sdk") is not None',
    ],
)
def test_each_way_to_need_the_package_is_seen(line: str) -> None:
    assert _NEEDS_IT.search(f"import pytest\n{line}\n")


def test_a_file_that_only_names_the_package_does_not_need_it() -> None:
    assert not _NEEDS_IT.search('assert "fluid_provider_sdk" not in text  # fluid_provider_sdk')


def test_the_job_names_every_file_that_needs_the_package() -> None:
    runs = [step for step in _job()["steps"] if "pytest" in step.get("run", "")]
    assert len(runs) == 1
    named = set(re.findall(r"tests/[\w/]+\.py", runs[0]["run"]))
    assert named == _files_that_need_the_package()
    assert runs[0]["env"] == {"FLUID_REQUIRE_PROVIDER_SDK": "1"}
    assert "FLUID_REQUIRE_PROVIDER_SDK" in (REPO / MARK).read_text("utf-8")


def test_the_job_installs_the_package_from_its_lock() -> None:
    script = "\n".join(step.get("run", "") for step in _job()["steps"])
    assert f"pip install --require-hashes -r {LOCK}" in script
    assert re.search(r"^fluid-provider-sdk==0\.1\.0 ", (REPO / LOCK).read_text("utf-8"), re.M)
