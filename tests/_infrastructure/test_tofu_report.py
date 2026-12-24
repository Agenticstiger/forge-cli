# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A failed test below ``tests/iac`` is a skip only when forge's own ``tofu init`` met an outage of
the provider registry (``tests/_infrastructure/tofu_report.py``, the hook in
``tests/iac/conftest.py``).

The hook used to look for words such as ``504`` anywhere in the text of any failure, so a test that
failed beside a hash, a path or a line number with these digits was reported as skipped.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from fluid_build.cli._common import CLIError
from tests._infrastructure import tofu_report as report

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]

# As OpenTofu 1.13.1 prints them.
BEHIND_A_DEAD_GATEWAY = """
Error: Failed to resolve provider packages

Could not resolve provider hashicorp/null: could not connect to
registry.opentofu.org: failed to request discovery document: Get
"https://registry.opentofu.org/.well-known/terraform.json": Gateway Timeout
"""
REFUSED = """
Error: Failed to resolve provider packages

Could not resolve provider hashicorp/null: could not connect to
registry.opentofu.org: failed to request discovery document: Get
"https://registry.opentofu.org/.well-known/terraform.json": proxyconnect tcp:
dial tcp 127.0.0.1:9: connect: connection refused
"""
IN_A_BOX = """
╷
│ Error: Failed to install provider
│
│ Error while installing hashicorp/aws v6.75.0: github.com: 504 Gateway
│ Timeout
╵
"""
NO_SUCH_VERSION = """
Error: Failed to resolve provider packages

Could not resolve provider hashicorp/null: no available releases match the
given constraints ~> 99.0
"""
NOT_IN_THE_MIRROR = """
Error: Failed to query available provider packages

Could not retrieve the list of available versions for provider
hashicorp/random: provider registry.opentofu.org/hashicorp/random was not
found in any of the search locations
"""
OTHER_CHECKSUM = """
Error: Failed to install provider

Error while installing hashicorp/aws v6.75.0: the current package for
registry.opentofu.org/hashicorp/aws 6.75.0 doesn't match any of the checksums
previously recorded in the dependency lock file: h1:504c0ffee504
"""
BACKEND = """
Error: Failed to get existing workspaces: S3 bucket does not exist.

dial tcp: lookup garden-state.s3.amazonaws.com: no such host
"""


@pytest.fixture(autouse=True)
def _off_the_mirror(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(report.MIRROR_VARIABLE, raising=False)


@pytest.mark.parametrize("printed", [BEHIND_A_DEAD_GATEWAY, REFUSED, IN_A_BOX, REFUSED + IN_A_BOX])
def test_an_outage_is_read_from_what_tofu_prints(printed: str) -> None:
    assert report.is_registry_outage(printed)


@pytest.mark.parametrize(
    "printed",
    [
        NO_SUCH_VERSION,
        NOT_IN_THE_MIRROR,
        OTHER_CHECKSUM,
        BACKEND,
        REFUSED + NO_SUCH_VERSION,
        "",
        "connection refused",
        "504 Gateway Timeout",
    ],
)
def test_another_reason_is_no_outage_even_beside_one(printed: str) -> None:
    assert not report.is_registry_outage(printed)


@pytest.mark.parametrize(
    "error, skips",
    [
        (CLIError(1, "opentofu_init_failed", {"error": REFUSED}), True),
        (CLIError(1, "opentofu_init_failed", {"error": NO_SUCH_VERSION}), False),
        (CLIError(1, "opentofu_apply_failed", {"error": REFUSED}), False),
        (AssertionError(REFUSED), False),
        (ConnectionRefusedError("connection refused"), False),
    ],
)
def test_only_forges_own_failed_init_counts(error: BaseException, skips: bool) -> None:
    assert report.failed_for_an_outage(error) is skips


def test_on_the_mirror_nothing_skips(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(report.MIRROR_VARIABLE, "1")
    assert not report.failed_for_an_outage(CLIError(1, "opentofu_init_failed", {"error": REFUSED}))
    report.skip_on_registry_outage(REFUSED)  # returns, so the test goes on to its own assert


def test_the_helper_skips_for_an_outage_and_for_nothing_else() -> None:
    report.skip_on_registry_outage(NO_SUCH_VERSION)
    with pytest.raises(pytest.skip.Exception, match="could not reach the provider registry"):
        report.skip_on_registry_outage(REFUSED)


_FAILING = f'''
from fluid_build.cli._common import CLIError

def test_a_hash():
    assert "3f504a91" == "x"

def test_a_refused_connection():
    raise ConnectionRefusedError("dial tcp: connection refused, no such host, context deadline exceeded")

def test_an_assert_about_an_init():
    assert False, """{REFUSED}"""

def test_forges_init_with_a_wrong_version():
    raise CLIError(1, "opentofu_init_failed", {{"error": """{NO_SUCH_VERSION}"""}})

def test_forges_init_in_an_outage():
    raise CLIError(1, "opentofu_init_failed", {{"error": """{REFUSED}"""}})
'''


def test_the_hook_of_tests_iac_keeps_every_other_failure(tmp_path: Path) -> None:
    probe = tmp_path / "test_probe.py"
    probe.write_text(_FAILING, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    done = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-rfs", "-o", "addopts=", "-p", "no:cacheprovider"]
        + ["-p", "no:randomly", "-p", "tests.iac.conftest", "--rootdir", str(tmp_path), str(probe)],
        cwd=REPO,
        env={**env, "PYTHONPATH": str(REPO)},
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert "4 failed, 1 skipped" in done.stdout, done.stdout + done.stderr
    assert "no available releases match" in done.stdout, "the report shows what tofu printed"
