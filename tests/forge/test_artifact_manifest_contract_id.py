# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Stage 3's ``MANIFEST.json`` names the product its hashed files belong to.

``fluid generate artifacts`` wrote ``"contractId": ""`` for every contract, so a consumer of
its output (a release archive, a catalog publish, a downstream check) could not tell which
product the files were for, although ``fluid bundle`` records it. The manifest now carries
the id ``fluid bundle`` records, for a bundle and for a raw contract alike.
"""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest
import yaml

from fluid_build.forge.core.artifact_fanout import run_fanout

pytestmark = pytest.mark.unit

_CONTRACT = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "sample.loans_v1",
    "name": "Sample Loans",
    "description": "Loans of a sample library.",
    "domain": "Lending",
    "metadata": {"productType": "ADP", "owner": {"team": "library-team"}},
    "exposes": [
        {
            "exposeId": "loans",
            "version": "1.0.0",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "data/loans/loans.parquet"},
            },
            "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
        }
    ],
}


def _contract(tmp_path: Path) -> Path:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(_CONTRACT, sort_keys=False), encoding="utf-8")
    return path


def _bundle(tmp_path: Path) -> Path:
    from fluid_build.cli.bundle import run as bundle_run

    tgz = tmp_path / "loans.fluid.bundle.tgz"
    args = argparse.Namespace(
        contract=str(_contract(tmp_path)), out=str(tgz), env=None, format="tgz"
    )
    assert bundle_run(args, logging.getLogger("test.bundle")) == 0
    return tgz


def _manifest(source: Path, tmp_path: Path) -> dict:
    out = tmp_path / "out"
    returned = run_fanout(
        source,
        out,
        emit_raw="odcs",
        manifest_path=None,
        logger=logging.getLogger("test.manifest_contract_id"),
    )
    on_disk = json.loads((out / "MANIFEST.json").read_text(encoding="utf-8"))
    assert returned == on_disk
    return on_disk


def test_a_raw_contract_names_its_product(tmp_path: Path) -> None:
    assert _manifest(_contract(tmp_path), tmp_path)["contractId"] == "sample.loans_v1"


def test_a_bundle_names_the_product_its_own_manifest_names(tmp_path: Path) -> None:
    import tarfile

    tgz = _bundle(tmp_path)
    with tarfile.open(tgz) as tar:
        member = next(m for m in tar.getmembers() if m.name.endswith("MANIFEST.json"))
        recorded = json.load(tar.extractfile(member))["contractId"]
    assert recorded == "sample.loans_v1"
    assert _manifest(tgz, tmp_path)["contractId"] == recorded
