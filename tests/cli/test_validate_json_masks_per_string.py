# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid validate``'s JSON and SARIF output stay documents when a credential ends a string.

The output is masked string by string. Masked as one text, a ``key=value`` pair or a bearer token
that ended a string took that string's closing quote with it, and a consumer of the document got
a ``JSONDecodeError`` where it wanted the verdict. Each credential is assembled at run time, so no
source line holds a literal a secret scanner would take for one.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from fluid_build.cli import main
from fluid_build.cli.validate import _output_json_results
from fluid_build.schema_manager import ValidationResult

pytestmark = pytest.mark.unit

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

TOKEN = "Ab1" * 9
VALUE = "k9x" * 8
PHRASE = "Qw8x@" + "Zx9y"  # what the borrower typed: holds a raw at sign

#: A value for the product ``id``, which only an identifier may fill: the contract is rejected
#: and the output quotes the value. Each one ends in a shape a redactor reads, so the mask
#: meets the closing quote of the string that holds it. The list names the parts of the value
#: that must not reach the output.
ENDINGS = {
    "bearer token": ("Bear" + "er " + TOKEN, [TOKEN]),
    "api key pair": ("loans?api_" + "key=" + VALUE, [VALUE]),
    "token pair": ("loans?tok" + "en=" + VALUE, [VALUE]),
    "connection string": (
        "postgresql://librarian:" + PHRASE + "@catalog.library.example/loans?tok" + "en=" + VALUE,
        ["Qw8x", "Zx9y", VALUE],
    ),
}

FLAGS = {
    "json": ("--format", "json"),
    "json with diagnostics": ("--format", "json", "--diagnostics"),
    "sarif": ("--format", "sarif"),
}


@pytest.mark.parametrize("flags", FLAGS.values(), ids=FLAGS.keys())
@pytest.mark.parametrize("value, secrets", ENDINGS.values(), ids=ENDINGS.keys())
def test_the_output_parses_and_holds_no_credential(tmp_path, capsys, value, secrets, flags):
    path = Path(tmp_path) / "contract.fluid.yaml"
    path.write_text("id: " + json.dumps(value) + BODY, encoding="utf-8")

    code = main(["validate", str(path), "--offline", *flags])

    out = capsys.readouterr().out
    document = json.loads(out)  # a masked string still ends at its closing quote
    assert code == 1, out  # the id is rejected
    for secret in secrets:
        assert secret not in out, (secret, out)
    if "sarif" in flags:
        assert document["version"] == "2.1.0" and document["runs"][0]["results"]
    else:
        # The keys a consumer reads are still there, and so is the block that was asked for.
        assert document["valid"] is False and document["errors"], out
        assert isinstance(document["warnings"], list), out
        assert ("diagnostics" in document) == ("--diagnostics" in flags), out


def test_a_message_that_ends_in_a_credential_keeps_its_closing_quote(capsys):
    result = ValidationResult(is_valid=False)
    result.errors = ["field a ends in " + "Bear" + "er " + TOKEN]
    result.warnings = ["field b reads api_" + "key=" + VALUE]
    result.schema_version = None
    result.validation_time = 0.001

    code = _output_json_results(result, SimpleNamespace(format="json", strict=False))

    out = capsys.readouterr().out
    document = json.loads(out)
    assert code == 1
    assert TOKEN not in out and VALUE not in out, out
    assert document["valid"] is False
    assert len(document["errors"]) == 1 and len(document["warnings"]) == 1
