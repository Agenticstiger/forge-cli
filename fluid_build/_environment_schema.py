# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What the schema of a contract says of one entry in its ``environments`` block.

``--env`` merges an entry into the contract and takes the block out, so the schema never sees the
entry itself. An entry may change few members: who owns the product, and where its outputs are. One
that held another member, such as a masking rule or the allowed regions, would change what the
contract promises, in a contract that ``fluid validate`` refuses. So the entry is checked where it
is applied (:func:`fluid_build.loader._compose`), by the same schema.
"""

from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, List


@functools.lru_cache(maxsize=None)
def _validator(version: str) -> Any:
    from fluid_build.schema_manager import schema_validator

    file = Path(__file__).parent / "schemas" / f"fluid-schema-{version}.json"
    schema = json.loads(file.read_text(encoding="utf-8"))
    return schema_validator(
        {
            "$schema": schema["$schema"],
            "$defs": schema["$defs"],
            "$ref": "#/$defs/environmentConfig",
        }
    )


def entry_problems(version: str, name: str, entry: Any) -> List[str]:
    """What is wrong with ``entry``, the environment ``name`` of a contract of the bundled FLUID
    ``version``, in words that hold no value of it. Empty when it is as the schema asks."""
    from fluid_build.schema_manager import describe_schema_errors

    errors = list(_validator(version).iter_errors(entry))
    return describe_schema_errors(errors, prefix=f"environments.{name}")


def extension_problems(name: str, entry: Any) -> List[str]:
    """What the schemas of Forge's own extensions refuse in ``entry``, the environment ``name``:
    a sentence for each, with no value of it. The merge would put the extension where it belongs
    in the contract, so nothing that reads the result can see that it came from here."""
    from fluid_build.schema_manager import (
        describe_schema_error,
        extension_errors,
        schema_error_pointer,
    )

    return [
        f"{schema_error_pointer(error)}: {misplaced or describe_schema_error(error) + '.'}"
        for error, misplaced in extension_errors({"environments": {name: entry}})
    ]
