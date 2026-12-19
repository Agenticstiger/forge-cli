# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Bitol ODPS bundle (the product file and the ODCS file of each output port) copies no
credential from a binding: its output ports name only the kind of the platform, and the
per-port ODCS is held to what every ODCS export is (``test_odcs_servers_publish_safely.py``)."""

from __future__ import annotations

import copy
from pathlib import Path

import pytest

from fluid_build.providers.odps_standard import BitolOdpsProvider

pytestmark = pytest.mark.unit

CONTRACT = {
    "fluidVersion": "0.7.6",
    "kind": "DataProduct",
    "id": "sample.loans_v1",
    "name": "Sample Loans",
    "description": "Loans of a sample library.",
    "domain": "Lending",
    "metadata": {"productType": "ADP", "owner": {"team": "library-team"}},
    "exposes": [
        {
            "exposeId": "archive",
            "version": "1.0.0",
            "kind": "table",
            "binding": {
                "platform": "aws",
                "format": "csv",
                "location": {
                    "bucket": "lib-archive",
                    "path": "{{ env.API_TOKEN }}",
                    "endpointUrl": "http://minio:lib-pw-0004@minio.example:9000",  # pragma: allowlist secret
                },
            },
            "contract": {"schema": [{"name": "loan_id", "type": "STRING", "required": True}]},
        }
    ],
}


def test_no_file_of_the_bundle_holds_a_credential_of_the_binding(tmp_path: Path) -> None:
    BitolOdpsProvider().render(copy.deepcopy(CONTRACT), out_dir=tmp_path, fmt="yaml")
    files = sorted(p for p in tmp_path.rglob("*") if p.is_file())
    assert len(files) >= 2
    for file in files:
        text = file.read_text(encoding="utf-8")
        assert "lib-pw-0004" not in text, file.name
        assert "API_TOKEN" not in text, file.name
