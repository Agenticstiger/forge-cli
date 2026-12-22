# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid`` on real Snowflake: a binding that declares a customer-managed key is refused by
``validate``, ``plan`` and ``apply`` before any object is made, and the contract applies once
the block is removed, as the refusal says.

Gated like the rest of the live suite (``tofu``, Snowflake credentials and
``FLUID_IAC_LIVE_SNOWFLAKE=1``; see ``conftest.py``). The test names its database with
``LIVE_NAMES`` and drops it afterwards.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, Optional, Tuple

import pytest
import yaml

from .conftest import LIVE_NAMES, LIVE_SKIP_REASON, LIVE_SNOWFLAKE_ENABLED, sf_exists

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.snowflake,
    pytest.mark.slow,
    pytest.mark.skipif(not LIVE_SNOWFLAKE_ENABLED, reason=LIVE_SKIP_REASON),
]

_SCHEMA = "LENDING"


@pytest.fixture()
def loans_db(sf_connection: Any, tmp_path: Path) -> Iterator[Tuple[str, Path]]:
    """A database name that is not made yet and the project that declares it."""
    database = LIVE_NAMES.snowflake_database("KEY")
    try:
        yield database, tmp_path
    finally:
        with contextlib.closing(sf_connection.cursor()) as cur, contextlib.suppress(Exception):
            cur.execute(f'DROP DATABASE IF EXISTS "{database}" CASCADE')


def _write(workdir: Path, database: str, encryption: Optional[Dict[str, str]]) -> None:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": database, "schema": _SCHEMA, "table": "LOANS"},
    }
    if encryption is not None:
        binding["encryption"] = encryption
    contract = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Loans",
        "metadata": {"layer": "Silver", "owner": {"team": "library"}},
        "exposes": [
            {
                "exposeId": "loans",
                "kind": "table",
                "binding": binding,
                "contract": {"schema": [{"name": "LOAN_ID", "type": "integer"}]},
            }
        ],
    }
    (workdir / "contract.fluid.yaml").write_text(
        yaml.safe_dump(contract, sort_keys=False), encoding="utf-8"
    )


def _fluid(workdir: Path, stage: str, *flags: str) -> Tuple[int, str]:
    """``fluid <stage>`` on the contract: the exit code, and the output with its line wraps out."""
    done = subprocess.run(
        [sys.executable, "-m", "fluid_build.cli", stage, "contract.fluid.yaml", *flags],
        cwd=str(workdir),
        env={**os.environ, "NO_COLOR": "1", "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"},
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=600,
    )
    return done.returncode, " ".join((done.stdout + done.stderr).split())


def test_a_customer_managed_key_is_refused_and_nothing_is_made(loans_db, sf_connection) -> None:
    database, workdir = loans_db
    _write(workdir, database, {"kms": "product"})
    for stage in (("validate",), ("plan", "--out", "plan.json"), ("apply", "--yes")):
        code, output = _fluid(workdir, *stage)
        assert code == 1, (stage, output[-3000:])
        assert "exposes[loans] declares binding.encryption, a customer-managed key" in output, stage
        assert "Tri-Secret Secure" in output, stage
        assert "Remove binding.encryption from this Snowflake binding." in output, stage
        assert not sf_exists(sf_connection, "DATABASES", database), f"{stage[0]} made the database"
    assert not (workdir / "plan.json").exists()

    _write(workdir, database, None)
    code, output = _fluid(workdir, "apply", "--yes")
    assert code == 0, output[-3000:]
    assert sf_exists(
        sf_connection, "TABLES", "LOANS", in_clause=f'IN SCHEMA "{database}"."{_SCHEMA}"'
    )
