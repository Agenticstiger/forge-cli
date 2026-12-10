# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A column reference can name the expose, and a face the check cannot read no longer hides
the one it can: ``<product>.<column>`` reads the product's one readable expose with the column,
``<product>.<expose>.<column>`` names it, and a real ambiguity is still refused."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.providers.local_validation import LocalValidationProvider
from tests.providers.test_local_reference_rules import (
    RULE,
    UPSTREAM_ID,
    Workspace,
    _expose,
    _not_executed,
    _upstream_contract,
    _write_parquet,
    ws,  # noqa: F401 - the fixture
)

duckdb = pytest.importorskip("duckdb")
pytestmark = pytest.mark.unit

TOPIC = {
    "exposeId": "branch_events",
    "kind": "topic",
    "binding": {
        "platform": "kafka",
        "format": "avro",
        "location": {"properties": {"topic": "branches.v1"}},
    },
    "contract": {"schema": [{"name": "branch_id", "type": "integer"}]},
}


def _check(
    ws: Workspace, label: str, rules: Optional[List[Dict[str, Any]]] = None, *, loans=(1, 2, 9)
):
    ws.loans(list(loans))
    spec = {
        "exposeId": "loans",
        "binding": {
            "platform": "local",
            "format": "parquet",
            "location": {"path": "loans.parquet"},
        },
        "contract": {
            "schema": [
                {"name": "loan_id", "type": "integer"},
                {"name": "branch_id", "type": "integer", "labels": {"references": label}},
            ]
        },
    }
    return LocalValidationProvider({"base_dir": str(ws.downstream_dir)}).run_quality_checks(
        spec, rules or [dict(RULE)]
    )


def _branches(ws: Workspace, *exposes: Dict[str, Any], ids=(1, 2)) -> None:
    ws.upstream(_upstream_contract(list(exposes)))
    _write_parquet(ws.root / "branches" / "data" / "branches.parquet", list(ids))


TABLE = _expose("branches", "data/branches.parquet")


def test_a_topic_beside_the_table_no_longer_hides_the_table(ws: Workspace) -> None:  # noqa: F811
    _branches(ws, TABLE, TOPIC)
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branch_id")
    assert issue.actual == "1 value(s) missing"


def test_the_three_part_form_names_the_expose(ws: Workspace) -> None:  # noqa: F811
    _branches(ws, TABLE, TOPIC)
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branches.branch_id")
    assert issue.actual == "1 value(s) missing"
    assert _check(ws, f"{UPSTREAM_ID}.branches.branch_id", loans=(1, 2)) == []


def test_naming_the_topic_says_a_local_check_reads_files_only(ws: Workspace) -> None:  # noqa: F811
    _branches(ws, TABLE, TOPIC)
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.branch_events.branch_id"))
    assert "branch_events" in message and "a stream" in message


def test_two_readable_exposes_are_still_refused_and_the_fix_is_named(
    ws: Workspace,
) -> None:  # noqa: F811
    archive = _expose("branches_archive", "data/archive.parquet")
    _branches(ws, TABLE, archive)
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.branch_id"))
    assert "2 exposes with a column branch_id (branches, branches_archive)" in message
    assert "would be a guess" in message
    assert f"{UPSTREAM_ID}.branches.branch_id" in message
    # naming one is the fix
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branches.branch_id")
    assert issue.actual == "1 value(s) missing"


def test_readability_is_the_binding_not_the_kind(ws: Workspace) -> None:  # noqa: F811
    warehouse = _expose("branches_wh", "data/wh.parquet", platform="gcp")
    warehouse["kind"] = "table"  # a table kind, bound where this check cannot read it
    view = _expose("branches", "data/branches.parquet")
    view["kind"] = "view"  # a view kind, bound to a local file
    _branches(ws, warehouse, view)
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branch_id")
    assert issue.actual == "1 value(s) missing"


def test_every_candidate_unreadable_lists_each_with_its_reason(ws: Workspace) -> None:  # noqa: F811
    one = _expose("branches_a", "s3://store/a/", platform="aws")
    two = _expose("branches_b", "data/b.duckdb", fmt="duckdb")
    _branches(ws, one, two)
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.branch_id"))
    assert "branches_a" in message and "branches_b" in message
    assert "aws" in message and "database" in message


def test_an_unset_env_variable_is_the_tables_own_refusal_not_an_ambiguity(
    ws: Workspace,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("UNSET_BRANCH_DIR", raising=False)
    table = _expose("branches", "{{ env.UNSET_BRANCH_DIR }}/branches.parquet")
    _branches(ws, table, TOPIC)
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.branch_id"))
    assert "UNSET_BRANCH_DIR" in message
    assert "guess" not in message


def test_an_expose_the_product_does_not_have_lists_the_ones_it_has(
    ws: Workspace,
) -> None:  # noqa: F811
    _branches(ws, TABLE, TOPIC)
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.shelves.branch_id"))
    assert "has no expose 'shelves' (it exposes branch_events, branches)" in message
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.branches.nothing_here"))
    assert "expose branches of example.branches_v1 has no column nothing_here" in message


def test_a_column_is_matched_in_any_case_and_an_expose_id_exactly(
    ws: Workspace,
) -> None:  # noqa: F811
    _branches(ws, TABLE, TOPIC)
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branches.BRANCH_ID")
    assert issue.actual == "1 value(s) missing"
    message = _not_executed(_check(ws, f"{UPSTREAM_ID}.Branches.branch_id"))
    assert "has no expose 'Branches'" in message


def test_a_head_two_products_could_own_is_refused_naming_both(ws: Workspace) -> None:  # noqa: F811
    ws.upstream(_upstream_contract([_expose("leases", "data/leases.parquet")], "demo"), at="demo")
    _write_parquet(ws.root / "demo" / "data" / "leases.parquet", [1, 2])
    ws.upstream(
        _upstream_contract([_expose("leases_v2", "data/other.parquet")], "demo.leases"),
        at="demo_leases",
    )
    message = _not_executed(_check(ws, "demo.leases.branch_id"))
    assert "demo.leases" in message and "demo" in message
    assert "more than one product" in message


def test_the_short_form_of_a_dotted_product_id_still_reads(ws: Workspace) -> None:  # noqa: F811
    _branches(ws, TABLE)
    (issue,) = _check(ws, f"{UPSTREAM_ID}.branch_id")
    assert issue.actual == "1 value(s) missing"


def test_no_workspace_leaves_the_rule_not_executed_at_its_severity(tmp_path: Path) -> None:
    ws_plain = Workspace(tmp_path.resolve())
    (tmp_path / "fluid.workspace.yaml").unlink()
    issues = _check(ws_plain, f"{UPSTREAM_ID}.branches.branch_id")
    assert _not_executed(issues)
    assert issues[0].severity == "error"


def test_a_product_that_cannot_be_read_is_not_trusted_over_by_a_product_that_can(
    ws: Workspace,  # noqa: F811
) -> None:
    """``demo`` is declared twice (so unreadable) and might own ``demo.leases``: the label is
    refused, not resolved to the product that happens to load."""
    ws.upstream(_upstream_contract([_expose("leases", "data/a.parquet")], "demo"), at="demo_one")
    ws.upstream(_upstream_contract([_expose("leases", "data/b.parquet")], "demo"), at="demo_two")
    ws.upstream(
        _upstream_contract([_expose("leases_v2", "data/c.parquet")], "demo.leases"),
        at="demo_leases",
    )
    message = _not_executed(_check(ws, "demo.leases.branch_id"))
    assert "could also name an expose of demo" in message
