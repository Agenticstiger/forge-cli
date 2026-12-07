# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate`` must not print a password held in a field it rejects.

A schema error quotes the value that failed, and that value comes from a document the
command was handed. A connection string in a rejected field (here the product ``id``, which
only an identifier may fill) carries its password into the terminal and into CI logs unless
the output is masked. The password may hold a raw ``@`` or ``/``: those are the passwords a
pattern that stops at the first one leaves half or wholly in the clear.

The URL is assembled at run time, so no source line holds a literal a secret scanner would
take for a credential.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fluid_build.cli import main

pytestmark = pytest.mark.unit

#: What a password may hold: nothing special, a raw at sign (twice), a raw slash. Each part
#: of one is distinctive, so a part left in the output is found.
PHRASES = ["Qw8-Zx9plain", "Qw8x@Zx9yat", "Qw8x@Zx9yat@Pw3z", "Zx9s/Qw+k7="]
HOST = "catalog.library.example:5432/loans"

#: The rest of a contract, after its ``id``.
BODY = """
fluidVersion: "0.7.5"
kind: DataProduct
name: loans
metadata: {owner: {team: circulation}}
exposes:
  - exposeId: loans
    kind: table
    binding: {platform: local, format: parquet, location: {path: ./loans}}
    contract: {schema: [{name: id, type: string}]}
"""


@pytest.mark.parametrize("flags", [(), ("--format", "json")], ids=["text", "json"])
@pytest.mark.parametrize("phrase", PHRASES)
def test_validate_does_not_print_the_password_of_a_rejected_id(tmp_path, capsys, phrase, flags):
    dsn = f"postgresql://librarian:{phrase}@{HOST}"  # pragma: allowlist secret
    path = Path(tmp_path) / "contract.fluid.yaml"
    path.write_text("id: " + json.dumps(dsn) + BODY, encoding="utf-8")
    code = main(["validate", str(path), "--offline", *flags])
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert code != 0, output  # the id is rejected, and the error quotes it
    assert "librarian" in output and "catalog.library.example" in output, output
    assert phrase not in output, output
    for piece in phrase.replace("@", "/").split("/"):
        assert piece not in output, (piece, output)
