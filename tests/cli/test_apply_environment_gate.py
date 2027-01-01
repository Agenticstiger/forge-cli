# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the data-loss gate says of an environment that the contract's own block describes.

Up to 0.59.0 such an environment was applied with the base contract, so its state names the
tables of the base contract, and the first plan that applies the block removes them. The gate
stops it; the message says why, and names the way that keeps the tables. That way was tried on a
real Databricks workspace: the old rows stay, and a run without ``--env`` takes the tables over.
"""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.cli import _apply_environment, main
from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError

NEW = "0.8.0-preview.1"
PLACE = {"platform": "databricks", "format": "delta_table", "location": {"schema": "orders_prod"}}
LOCATION = "local: .fluid/iac/databricks/orders/prod/terraform.tfstate"
MOVED = {"exposes": [{"exposeId": "orders", "binding": PLACE}]}


def _contract(entry: Any, version: str = NEW) -> Dict[str, Any]:
    return {
        "fluidVersion": version,
        "kind": "DataProduct",
        "id": "orders",
        "name": "Orders",
        "domain": "sales",
        "metadata": {"layer": "Gold", "owner": {"team": "sales"}},
        "exposes": [
            {
                "exposeId": "orders",
                "kind": "table",
                "binding": {**PLACE, "location": {"schema": "orders", "table": "orders"}},
                "contract": {"schema": [{"name": "order_id", "type": "string"}]},
            }
        ],
        "environments": {"prod": entry},
    }


def _plan(*removed: str, action: str = "delete") -> Dict[str, Any]:
    """A plan that removes the table ``orders`` from each schema of ``removed``."""
    return {
        "resource_changes": [
            {
                "address": f"databricks_sql_table.t{i}",
                "change": {
                    "actions": [action],
                    "before": {
                        # As in the state of a real table.
                        "catalog_name": "main",
                        "schema_name": schema,
                        "name": "orders",
                        "id": f"main.{schema}.orders",
                        "table_id": "0b1d2c7e-5f6a-4c3b-9d8e-7f6a5b4c3d2e",
                        "table_type": "MANAGED",
                        "comment": "orders",
                        "properties": {"domain": "orders"},
                    },
                },
            }
            for i, schema in enumerate(removed)
        ]
    }


def _explained(
    folder: Path,
    contract: Dict[str, Any],
    given: str = "",
    env: Any = "prod",
    shown: Any = None,
) -> Any:
    file = folder / "contract.fluid.yaml"
    file.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    composed = {key: value for key, value in contract.items() if key != "environments"}
    if contract["environments"].get("prod") == MOVED:
        place = {**PLACE, "location": {"schema": "orders_prod", "table": "orders"}}
        composed["exposes"] = [{**contract["exposes"][0], "binding": place}]
    args = SimpleNamespace(contract=given or str(file))
    target = SimpleNamespace(env=env, location=LOCATION)
    shown = _plan("orders") if shown is None else shown
    return _apply_environment.explain(args, composed, target, shown)


def test_it_says_why_and_names_the_state_to_move_away(tmp_path):
    why, ways = _explained(tmp_path, _contract(MOVED))
    assert "environments.prod" in why and "0.59.0" in why and "base contract" in why
    assert LOCATION in ways[0] and "--allow-data-loss" not in ways[0]
    assert "--allow-data-loss" in ways[-1]


def test_the_gate_says_it(tmp_path):
    counts = {"add": 2, "change": 0, "remove": 2}
    with pytest.raises(CLIError) as stopped:
        engine._enforce_data_loss_gate(
            SimpleNamespace(allow_data_loss=False),
            logging.getLogger("test"),
            "databricks",
            counts,
            counts,
            [],
            replaced=_explained(tmp_path, _contract(MOVED)),
        )
    assert stopped.value.event == "opentofu_data_loss_gate"
    assert stopped.value.context["error"].startswith("plan destroys 2 resource(s); these are")
    assert LOCATION in stopped.value.context["remediation"][0]


@pytest.mark.parametrize(
    ("entry", "version", "env"),
    [
        pytest.param({"tags": ["live"]}, NEW, "prod", id="an entry that moves no output"),
        pytest.param({"exposes": [{"exposeId": "orders", "tags": ["a"]}]}, NEW, "prod"),
        pytest.param(MOVED, NEW, "stage", id="an environment that is not in the block"),
        pytest.param(MOVED, NEW, None, id="no environment"),
        pytest.param(MOVED, "0.7.7", "prod", id="a contract whose block is not applied"),
        pytest.param(None, NEW, "prod", id="no entry"),
    ],
)
def test_it_says_nothing_where_the_block_is_not_the_reason(
    tmp_path, entry: Any, version: str, env: Optional[str]
):
    assert _explained(tmp_path, _contract(entry, version), env=env) is None


@pytest.mark.parametrize(
    "shown",
    [
        pytest.param(_plan("orders_prod"), id="a table of the environment itself"),
        pytest.param(_plan("orders", action="update"), id="a change in place"),
        pytest.param(_plan(), id="nothing"),
        pytest.param({"resource_changes": None}, id="a plan that cannot be read"),
        pytest.param([], id="no plan"),
    ],
)
def test_it_says_nothing_of_a_later_loss(tmp_path, shown):
    """To move the state away then would leave the live tables of the environment without one."""
    assert _explained(tmp_path, _contract(MOVED), shown=shown) is None


def _table(**before: Any) -> Dict[str, Any]:
    return {"resource_changes": [{"change": {"actions": ["delete"], "before": before}}]}


@pytest.mark.parametrize(
    ("base", "now", "removed", "is_said"),
    [
        pytest.param(
            {"project": "acme-dev", "dataset": "sales", "table": "orders"},
            {"project": "acme-prod", "dataset": "sales", "table": "orders"},
            {"project": "acme-dev", "dataset_id": "sales", "table_id": "orders"},
            True,
            id="another project",
        ),
        pytest.param(
            {"project": "acme-dev", "dataset": "sales", "table": "orders"},
            {"project": "acme-prod", "dataset": "sales", "table": "orders"},
            {"project": "acme-prod", "dataset_id": "sales", "table_id": "orders"},
            False,
            id="the table of the environment in that project",
        ),
        pytest.param(
            {"database": "RAW", "schema": "PUBLIC", "table": "ORDERS"},
            {"database": "RAW", "schema": "LIVE", "table": "ORDERS_2"},
            {"database": "RAW", "schema": "LIVE", "name": "ORDERS"},
            False,
            id="a former table of the environment with the name of the base's",
        ),
        pytest.param(
            {"database": "sales", "table": "orders", "bucket": "lake"},
            {"database": "sales_prod", "table": "orders", "bucket": "lake"},
            {"catalog_id": "1", "database_name": "sales", "name": "orders"},
            True,
            id="a table of Glue",
        ),
        pytest.param(
            {"topic": "orders"}, {"topic": "orders-live"}, {"name": "orders"}, True, id="a topic"
        ),
        pytest.param(
            {"project": "acme", "dataset": "sales", "table": "orders"},
            {"project": "acme", "dataset": "sales_prod", "table": "orders"},
            {"project": "acme", "role": "reader"},
            False,
            id="what both have",
        ),
    ],
)
def test_it_is_said_of_what_is_at_a_place_of_the_base_only(tmp_path, base, now, removed, is_said):
    contract = _contract(MOVED)
    contract["exposes"][0]["binding"]["location"] = base
    file = tmp_path / "contract.fluid.yaml"
    file.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    composed = {"fluidVersion": NEW, "exposes": [{"binding": {"location": now}}]}
    target = SimpleNamespace(env="prod", location=LOCATION)
    args = SimpleNamespace(contract=str(file))
    said = _apply_environment.explain(args, composed, target, _table(**removed))
    assert (said is not None) == is_said


def test_a_name_that_the_platform_folds_is_the_same_name(tmp_path):
    assert _explained(tmp_path, _contract(MOVED), shown=_plan("ORDERS")) is not None


def test_it_reads_the_contract_behind_a_bundle(tmp_path, monkeypatch):
    """The contract in the bundle is composed for the environment and has no block left."""
    monkeypatch.chdir(tmp_path)
    _explained(tmp_path, _contract(MOVED))
    argv = ["bundle", "contract.fluid.yaml", "--env", "prod", "--format", "tgz", "--out", "b.tgz"]
    assert main([*argv]) == 0
    assert _explained(tmp_path, _contract(MOVED), given="b.tgz") is not None
    (tmp_path / "contract.fluid.yaml").unlink()
    args = SimpleNamespace(contract="b.tgz")
    target = SimpleNamespace(env="prod", location=LOCATION)
    shown = _plan("orders")
    assert _apply_environment.explain(args, {"fluidVersion": NEW}, target, shown) is None
