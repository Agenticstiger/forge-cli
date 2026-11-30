# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No provider spells an attribution key: the registry names them.

A string literal equal to a key (or to a deprecated spelling) outside ``fluid_build/attribution``
fails here unless it is listed below with the reason it is not a tag the registry should write.
"""

from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, Iterator, Set, Tuple

import pytest

from fluid_build.attribution import keys

pytestmark = [pytest.mark.unit]

PACKAGE = Path(__file__).resolve().parents[2] / "fluid_build"

#: Lower-case spellings, checked everywhere. The upper-case ones (``FLUID_PRODUCT_ID``...) are
#: Snowflake tag names, checked in the Snowflake modules: elsewhere ``FLUID_ENV`` and
#: ``FLUID_CONTRACT_ID`` are environment variable names.
LOWER = {k for k in (*keys.CANONICAL_KEYS, *keys.LEGACY_KEY_NAMES) if k == k.lower()}
UPPER = {k.upper() for k in keys.CANONICAL_KEYS} | {
    k for k in keys.LEGACY_KEY_NAMES if k == k.upper()
}

#: file (relative to ``fluid_build``) -> the literals it may spell, each for a stated reason.
ALLOWED: Dict[str, Set[str]] = {
    # Catalog custom properties and Command Center record fields: not cloud tags.
    "build_runners/catalog_registrars/datahub.py": {"fluid_domain", "fluid_contract"},
    "build_runners/catalog_registrars/openmetadata.py": {"fluid_domain", "fluid_contract"},
    "providers/catalogs/fluid_cc/provider.py": {"fluid_contract_id", "fluid_env"},
    # The Glue table parameter that holds the contract document, and the generic label of a
    # non-GCP target in the action parser.
    "iac/providers/aws.py": {"fluid_contract"},
    "forge/core/provider_actions.py": {"fluid_contract_id"},
    # The deprecated Databricks tag the build runners read to find a job or a pipeline.
    "iac/providers/databricks_jobs.py": {"fluid_product"},
    "spark/names.py": {"fluid_product"},
    # A default DAG id, not a tag.
    "cli/scaffold_composer.py": {"fluid_product"},
}


def _literals(path: Path) -> Iterator[Tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and node.body
        and isinstance(node.body[0], ast.Expr)
        and isinstance(node.body[0].value, ast.Constant)
    }
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            yield node.lineno, node.value


def test_no_module_outside_the_registry_spells_a_key():
    offenders = []
    for path in sorted(PACKAGE.rglob("*.py")):
        rel = path.relative_to(PACKAGE).as_posix()
        if rel.startswith("attribution/"):
            continue
        watched = set(LOWER)
        if "snowflake" in rel:
            watched |= UPPER
        allowed = ALLOWED.get(rel, set())
        for line, value in _literals(path):
            if value in watched and value not in allowed:
                offenders.append(f"{rel}:{line}: {value!r}")
    assert not offenders, (
        "spell keys through fluid_build.attribution.keys, or list the file in ALLOWED with the "
        "reason:\n" + "\n".join(offenders)
    )


def test_every_allowed_literal_is_still_there():
    stale = []
    for rel, wanted in ALLOWED.items():
        found = {value for _, value in _literals(PACKAGE / rel)}
        for value in wanted - found:
            stale.append(f"{rel}: {value!r}")
    assert not stale, "drop these from ALLOWED:\n" + "\n".join(stale)
