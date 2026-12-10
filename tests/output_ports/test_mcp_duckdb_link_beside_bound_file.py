# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A link beside the file an expose is bound to opens nothing through the free-form query tool.

The DuckDB driver grants the bound file alone (``with_paths``) and runs a caller's SQL through
``compile_free_form_sql``, not through the contract SQL check. These rows pin that a query that
names a file or a table function (``read_csv``, ``read_parquet``, ``glob``, ``read_text``) is
refused before DuckDB sees it, with a link beside the bound file that leads to a folder holding
a file of the same name.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.output_ports.mcp import _handlers  # noqa: E402
from fluid_build.output_ports.mcp.policy import OutputPortPolicy  # noqa: E402
from fluid_build.output_ports.mcp.query_compiler import QueryValidationError  # noqa: E402
from fluid_build.output_ports.mcp.server import SessionState  # noqa: E402

from ._fixtures import make_expose, write_customer_csv  # noqa: E402

pytestmark = pytest.mark.skipif(
    not hasattr(os, "symlink") or os.name == "nt", reason="needs POSIX symbolic links"
)

BORROWED = "BORROWED-ROW-4711"  # pragma: allowlist secret


@pytest.fixture
def state(tmp_path: Path) -> SessionState:
    shelf = tmp_path / "shelf"
    shelf.mkdir()
    csv_path = write_customer_csv(shelf / "customers.csv")
    vault = tmp_path / "vault"
    (vault / "sub").mkdir(parents=True)
    (vault / "customers.csv").write_text(f"customer_id\n{BORROWED}\n", encoding="utf-8")
    os.symlink(vault / "sub", shelf / "L")
    expose = make_expose(
        semantics={"name": "customer_profiles", "measures": [], "dimensions": []},
        binding={
            "platform": "local",
            "format": "csv",
            "location": {"path": str(csv_path), "table": "customer_profiles"},
        },
    )
    return SessionState(
        contract={"exposes": [expose]},
        expose=expose,
        policy=OutputPortPolicy.from_contract_and_flags(
            expose=expose, readable_paths=(tmp_path.resolve(),)
        ),
        logger=logging.getLogger("test.output_port.link_beside"),
    )


def _path(state: SessionState) -> str:
    return str(Path(state.expose["binding"]["location"]["path"]).parent)


@pytest.mark.parametrize(
    "function",
    [
        "read_csv",
        "read_csv_auto",
        "read_parquet",
        "read_json",
        "read_text",
        "read_blob",
        "glob",
        '"read_csv"',
        "READ_CSV",
        "main.read_csv",
        "system.main.read_csv",
    ],
)
def test_a_query_that_names_a_file_through_a_link_beside_the_bound_file_is_refused(state, function):
    folder = _path(state)
    sql = f"SELECT * FROM {function}('{folder}/L/../customers.csv')"
    with pytest.raises(QueryValidationError) as refused:
        _handlers.tool_query_sql(state, {"sql": sql})
    assert BORROWED not in str(refused.value)


def test_the_bound_table_still_answers(state):
    payload = _handlers.tool_query_sql(state, {"sql": "SELECT customer_id FROM customer_profiles"})
    assert payload["rowCount"] == 3
    assert BORROWED not in str(payload)
