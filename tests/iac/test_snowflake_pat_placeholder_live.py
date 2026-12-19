# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Live: a ``{{ env.SNOWFLAKE_PAT }}`` placeholder in a contract stays as written, as a token's.

A contract's description is written into the table COMMENT, in ``main.tf.json`` and in
Snowflake. A placeholder whose variable reads as a secret's is never filled in there. With the
variable set, ``fluid generate iac`` writes the placeholder, not the value, into the module,
``fluid apply`` applies the table (signed in by key pair, as the live suite is) and the table's
COMMENT holds the placeholder; the value is in no line of the output. ``{{ env.SHELF_TOKEN }}``
is the control: a token's name, read as a secret's before.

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
#: A neutral value for the variables to hold.
_VALUE = "zq7kx9valueABC123"


def _contract(database: str, variable: str) -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.shelves.placeholder_live",
        "name": "Library shelves",
        "description": "Shelves of the reading room {{ env.%s }}" % variable,
        "metadata": {"owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "shelves",
                "kind": "table",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": database, "schema": _SCHEMA, "table": "SHELVES"},
                },
                "contract": {"schema": [{"name": "SHELF_ID", "type": "integer"}]},
            }
        ],
    }


def _fluid(workdir: Path, variable: str, *args: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8", variable: _VALUE}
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
    database = LIVE_NAMES.snowflake_database("PATS")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


@pytest.mark.parametrize("variable", ["SNOWFLAKE_PAT", "SHELF_TOKEN"])
def test_a_secret_named_placeholder_stays_as_written_in_the_module_and_the_table(
    shelf_db, sf_connection, variable: str
) -> None:
    database, workdir = shelf_db
    placeholder = "{{ env.%s }}" % variable
    (workdir / "contract.fluid.yaml").write_text(yaml.safe_dump(_contract(database, variable)))

    generated = _fluid(workdir, variable, "generate", "iac", "contract.fluid.yaml", "--out", "iac")
    output = generated.stdout + generated.stderr
    assert generated.returncode == 0, output[-3000:]
    module = (workdir / "iac" / "main.tf.json").read_text(encoding="utf-8")
    assert _VALUE not in module
    (comment,) = [
        body["comment"]
        for body in json.loads(module)["resource"]["snowflake_table"].values()
        if "comment" in body
    ]
    assert placeholder in comment

    applied = _fluid(workdir, variable, "apply", "contract.fluid.yaml", "--mode", "amend", "--yes")
    output += applied.stdout + applied.stderr
    assert applied.returncode == 0, output[-3000:]
    assert _VALUE not in output

    with contextlib.closing(sf_connection.cursor()) as cur:
        cur.execute(f'SHOW TABLES LIKE \'SHELVES\' IN SCHEMA "{database}"."{_SCHEMA}"')
        columns = [column[0].lower() for column in cur.description]
        (row,) = cur.fetchall()
    live_comment = str(dict(zip(columns, row, strict=True))["comment"])
    assert placeholder in live_comment
    assert _VALUE not in live_comment
