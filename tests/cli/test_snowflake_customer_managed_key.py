# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A customer-managed key on a Snowflake binding stops ``validate``, ``plan`` and ``apply``.

``binding.encryption`` names the KMS key of an S3 bucket or a BigQuery table. Snowflake has no
key per table: a key of the customer's own is Tri-Secret Secure, which is set up for the whole
account. Accepted on Snowflake, the field would promise a key that nothing applies, so each
stage refuses it, in every form the schema takes, and says what to do instead.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pytest
import yaml

from fluid_build.testing.cli import run_fluid

pytestmark = pytest.mark.unit

_KIND = "snowflake-customer-key-unmapped"

#: Every form of the block the schema accepts on a Snowflake binding. With no ``kms`` the
#: schema's default is ``product``: a key made for this product.
_KEYS = [
    pytest.param({}, id="no-kms"),
    pytest.param({"kms": "product"}, id="product"),
    pytest.param({"kms": "alias/library"}, id="aws-alias"),
    pytest.param({"kms": "arn:aws:kms:eu-west-1:111122223333:key/library"}, id="aws-arn"),
    pytest.param(
        {"kms": "projects/library/locations/eu/keyRings/library/cryptoKeys/loans"},
        id="gcp-key",
    ),
]

#: ``apply`` looks for ``tofu`` before it reads the bindings, and the one these tests put on
#: ``PATH`` is a shell script.
_NEEDS_SH = pytest.mark.skipif(os.name == "nt", reason="the stand-in tofu is a shell script")

#: Each stage as it is typed after the contract's name, and what it writes when it goes ahead.
_STAGES = [
    pytest.param(("validate", "--offline"), None, id="validate"),
    pytest.param(("plan", "--out", "plan.json"), "plan.json", id="plan"),
    pytest.param(("generate", "iac", "--out", "module"), "module", id="generate-iac"),
    pytest.param(("apply", "--yes"), None, id="apply", marks=_NEEDS_SH),
    pytest.param(("apply", "--yes", "--dry-run"), None, id="apply-dry-run", marks=_NEEDS_SH),
    pytest.param(
        ("apply", "--yes", "--mode", "amend-and-build"),
        None,
        id="apply-and-build",
        marks=_NEEDS_SH,
    ),
]


@dataclass
class _Seen:
    """What a command tried while it ran."""

    log: Path
    connections: List[Any]

    def tofu_commands(self) -> List[str]:
        """Each ``tofu`` command that ran, its version check left out."""
        return [c for c in self.log.read_text().splitlines() if not c.startswith("--version")]


@pytest.fixture
def seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _Seen:
    """An empty project with no cloud variable, no network, and a ``tofu`` that writes down each
    call, answers that it is a supported version, answers an ``import`` as for an object that
    does not exist, and does nothing else."""
    for name in list(os.environ):
        if name.startswith(("SNOWFLAKE_", "SF_", "FLUID_", "AWS_", "GOOGLE_")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("NO_COLOR", "1")
    connections: List[Any] = []

    def refuse(self: socket.socket, address: Any, *args: Any, **kwargs: Any) -> None:
        connections.append(address)
        raise OSError("network is off in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    tools = tmp_path / "tools"
    tools.mkdir()
    log = tools / "calls.log"
    log.touch()
    tofu = tools / "tofu"
    tofu.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "${0%/*}/calls.log"\n'
        'case " $* " in *" import "*)\n'
        '  echo "Error: Cannot import non-existent remote object" >&2; exit 1 ;;\n'
        "esac\n"
        'echo "OpenTofu v1.13.1"\n'
    )
    tofu.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return _Seen(log, connections)


def _contract(encryption: Dict[str, str]) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {
                        "database": "LIBRARY",
                        "schema": "LENDING",
                        "table": "LOANS",
                    },
                    "encryption": encryption,
                },
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }


def _run(capfd: Any, stage: Tuple[str, ...], encryption: Dict[str, str]) -> Tuple[int, str]:
    """``fluid <stage>`` on the contract: the exit code, and the output with its line wraps out."""
    Path("contract.fluid.yaml").write_text(
        yaml.safe_dump(_contract(encryption), sort_keys=False), encoding="utf-8"
    )
    words = 2 if stage[0] == "generate" else 1
    code, out, err = run_fluid(capfd, *stage[:words], "contract.fluid.yaml", *stage[words:])
    return code, " ".join((out + err).split())


@pytest.mark.parametrize("encryption", _KEYS)
@pytest.mark.parametrize(("stage", "writes"), _STAGES)
def test_a_customer_managed_key_stops_every_stage(
    capfd: Any,
    seen: _Seen,
    stage: Tuple[str, ...],
    writes: Optional[str],
    encryption: Dict[str, str],
) -> None:
    code, output = _run(capfd, stage, encryption)
    assert code == 1, output
    assert "exposes[loans] declares binding.encryption, a customer-managed key" in output
    assert "Tri-Secret Secure" in output and "Business Critical" in output
    assert "Remove binding.encryption from this Snowflake binding." in output
    if stage[0] != "validate":
        assert _KIND in output
    assert writes is None or not Path(writes).exists(), f"{writes} was written"
    assert seen.tofu_commands() == [], "tofu ran for a contract that is refused"
    assert seen.connections == [], "a refused contract opened a connection"


@pytest.mark.parametrize(("stage", "writes"), _STAGES)
def test_the_block_that_names_no_key_is_accepted(
    capfd: Any, seen: _Seen, stage: Tuple[str, ...], writes: Optional[str]
) -> None:
    """``kms: none`` asks for no key, so the same contract goes through, and ``apply`` gets as
    far as ``tofu``: nothing but the refusal stops the contracts above."""
    code, output = _run(capfd, stage, {"kms": "none"})
    assert code == 0, output
    assert "binding.encryption" not in output
    assert writes is None or Path(writes).exists(), f"{writes} was not written"
    assert bool(seen.tofu_commands()) == (stage[0] == "apply"), seen.tofu_commands()
