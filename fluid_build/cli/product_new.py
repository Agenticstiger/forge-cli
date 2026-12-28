# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path

from ._common import CLIError
from ._errors import FluidUserError
from ._io import atomic_write
from ._logging import info

COMMAND = "product-new"
_DOC = "https://agenticstiger.github.io/forge_docs/cli/product-new.html"


def register(subparsers: argparse._SubParsersAction):
    p = subparsers.add_parser(COMMAND, help="Bootstrap a new product skeleton")
    p.add_argument("--id", required=True, help="Product id, e.g., gold.customer360_v1")
    p.add_argument("--out-dir", default="products", help="Where to create files")
    p.add_argument(
        "--force", action="store_true", help="Overwrite a contract file that holds something else"
    )
    p.set_defaults(cmd=COMMAND, func=run)


#: The skeleton ``run`` writes. Its ``fluidVersion`` is stamped there, from the
#: newest stable bundled schema: a literal goes stale every release.
SAMPLE = {
    "kind": "DataProduct",
    "id": "gold.customer360_v1",
    "name": "Customer 360",
    "domain": "Customer",
    "metadata": {
        "layer": "Gold",
        "productType": "CDP",
        "owner": {"team": "Data"},
    },
    "consumes": [],
    "builds": [
        {
            "id": "main_build",
            "pattern": "hybrid-reference",
            "engine": "dbt",
            "repository": "./models",
            "properties": {"model": "customer360_v1"},
            "execution": {"trigger": {"type": "schedule", "cron": "15 2 * * *"}},
        }
    ],
    # A schema refuses a product without an expose: one to replace, which validates.
    "exposes": [
        {
            "exposeId": "customer360",
            "kind": "table",
            "version": "1.0.0",
            "binding": {
                "platform": "local",
                "format": "csv",
                "location": {"path": "runtime/customer360.csv"},
            },
            "contract": {"schema": [{"name": "customer_id", "type": "string", "required": True}]},
        }
    ],
}


def run(args, logger: logging.Logger) -> int:
    try:
        pid = args.id
        base = os.path.join(args.out_dir, pid.replace(".", "_"))
        from fluid_build._schema_versions import latest_bundled_version

        contract = {
            "fluidVersion": latest_bundled_version(),
            **SAMPLE,
            "id": pid,
            "name": pid.split(".")[-1],
        }
        path = os.path.join(base, "contract.fluid.json")

        def make(text: str) -> None:
            os.makedirs(base, exist_ok=True)
            atomic_write(path, text)

        from ._existing_files import write_one

        write_one(
            Path(path),
            json.dumps(contract, indent=2),
            make,
            force=bool(getattr(args, "force", False)),
            out="--out-dir",
            doc=_DOC,
        )
        info(logger, "product_new_written", path=path)
        return 0
    except FluidUserError:
        raise
    except Exception as e:
        raise CLIError(1, "product_new_failed", {"error": str(e)})
