# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a value under a mode key is masked in the table COMMENT unless it is a mode word.

A contract's open parts (``extensions``) take any key name. A key that names a mode (``authn``,
``authenticator``, ``auth_type``) keeps a known mode word readable, and any other value under it
is a secret to the redactor, as under ``password``. ``fluid generate iac`` writes the contract
into ``main.tf.json`` and ``fluid apply`` writes it into the table's COMMENT: the value is in
neither, the mode ``custom`` stays readable beside the word ``customer``, and the value is in no
line of the output.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). The database is named with ``LIVE_NAMES``
and dropped afterwards.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Tuple

import pytest
import yaml

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "SHELVES"
#: A neutral value that is no mode word, built from parts so no file holds a whole one.
_VALUE = "Zq8vN2mK" + "4pL7wR1t"
_KEYS = [
    "authn",
    "authz",
    "authenticator",
    "auth_type",
    "authMode",
    "oauth_flow",
    "auth_provider",
    "author",
    "authority",
    "authorizer",
    "authorise",
    "api_authn",
    "github_authz",
    "x_auth_method",
]


def _contract(database: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.shelves.auth_mode_live",
        "name": "Library shelves",
        "description": "Shelves of the reading room, kept for each customer.",
        "metadata": {"owner": {"team": "library"}},
        "extensions": {"partner": {key: _VALUE for key in _KEYS}},
        "exposes": [
            {
                "exposeId": "shelves",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": "SHELVES"},
                },
                "policy": {"authn": "custom"},
                "contract": {"schema": [{"name": "SHELF_ID", "type": "integer"}]},
            }
        ],
    }


def _fluid(workdir: Path, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    return subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", *args],
        cwd=str(workdir),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )


@pytest.fixture()
def shelf_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    database = LIVE_NAMES.snowflake_database("AUTHN")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def test_a_value_under_a_mode_key_is_masked_in_the_module_and_the_table(
    shelf_db, sf_connection
) -> None:
    database, workdir = shelf_db
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(database)))

    generated = _fluid(workdir, "generate", "iac", "contract.fluid.yaml", "--out", "iac")
    output = generated.stdout + generated.stderr
    assert generated.returncode == 0, output[-3000:]
    module = (workdir / "iac" / "main.tf.json").read_text(encoding="utf-8")
    assert _VALUE not in module
    (comment,) = [
        body["comment"]
        for body in json.loads(module)["resource"]["snowflake_table"].values()
        if "comment" in body
    ]
    assert comment.count("***REDACTED***") >= len(_KEYS)
    assert "customer" in comment and "***REDACTED***er" not in comment
    assert "authn: custom" in comment

    applied = _fluid(workdir, "apply", "contract.fluid.yaml", "--mode", "amend", "--yes")
    output += applied.stdout + applied.stderr
    assert applied.returncode == 0, output[-3000:]
    assert _VALUE not in output

    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(f'SHOW TABLES LIKE \'SHELVES\' IN SCHEMA "{database}"."{_SCHEMA}"')
        columns = [column[0].lower() for column in cur.description]
        (row,) = cur.fetchall()
    live_comment = str(dict(zip(columns, row, strict=True))["comment"])
    assert _VALUE not in live_comment
    assert live_comment.count("***REDACTED***") >= len(_KEYS)
    assert "customer" in live_comment and "***REDACTED***er" not in live_comment
    assert "authn: custom" in live_comment
