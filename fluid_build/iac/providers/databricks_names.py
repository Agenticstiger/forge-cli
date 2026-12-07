# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The names forge-cli gives what it creates in a Databricks workspace, in one place.

A workspace is shared. An alert's name is a workspace object's name, unique in its folder; two
jobs or pipelines of one name cannot be told apart by ``fluid verify`` or by the person reading
the Jobs page; and an upload folder is overwritten by whoever uploads to it next. So each name
carries what the object serves, and one product deployed twice into one workspace, once per
schema, gets two of everything instead of two that meet. The pattern is Databricks Asset
Bundles': each target has its own workspace root path (``.bundle/<bundle>/<target>``) and its
own name prefix.

* **An owner alert**: ``fluid <catalog>.<schema>.<table> data quality``. The table is unique in
  the metastore and an expose binds one, so the name is unique without the product's.
* **A dbt job or a Lakeflow pipeline**: ``fluid <product> <build> (<target>)``. A job runs dbt in
  one catalog and one schema (a build that writes more than one is refused), so its target is
  that schema: it does not change when the contract's exposes are reordered. A pipeline owns one
  table, so its target is that table.
* **The upload folder**: ``/.fluid/<product>/<target>/<build>/<leaf>`` below the applying
  identity's home, each part with its digest (:func:`..naming.digest_ident`): one identity may
  apply many contracts into one home, and two ids that fold alike must not share a folder.
* **A name is cut at** :data:`MAX_NAME` **characters** with a digest of the whole
  (:func:`..naming.bounded_ident`), so a long id never fails the apply and two long names stay
  apart. Workspace objects take 500, Unity Catalog names 255.

Every site that names a Databricks object calls this module: the emitters, the build runners
that say which job they start, ``fluid test --results-alert`` and ``fluid verify`` (which reads
the names from what the emitters compiled). ``tests/iac/test_databricks_names.py`` fails on a
name built anywhere else.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional

from ..naming import bounded_ident, digest_ident

#: Every name forge-cli gives starts with this, so what it made can be told from what people did.
PREFIX = "fluid"
#: Names are cut here, with a digest of the whole.
MAX_NAME = 255


@dataclass(frozen=True)
class Target:
    """What a name stands for: a table, or, with no ``table``, the schema a dbt job builds in.

    Unity Catalog keeps identifiers in lower case and treats ``Main.Dq.Results`` and
    ``main.dq.results`` as one table, so a name built from a target folds them the same way: two
    spellings of one table never give two names."""

    catalog: str
    schema: str
    table: Optional[str] = None

    @property
    def full_name(self) -> str:
        parts = (self.catalog, self.schema, self.table)
        return ".".join(part.strip().lower() for part in parts if part)


def _bounded(text: str) -> str:
    return bounded_ident(text, MAX_NAME, " ")


def alert_name(target: Target) -> str:
    """The display name of the owner breach alert on ``target``'s table."""
    return _bounded(f"{PREFIX} {target.full_name} data quality")


def build_name(product: str, build_id: str, target: Optional[Target]) -> str:
    """The name of the job a dbt build runs as, or of a Lakeflow build's pipeline.

    ``target`` is ``None`` only for a build no table could be found for, which no apply
    provisions (the emitters refuse it): a runner then names the build alone.
    """
    where = f" ({target.full_name})" if target is not None else ""
    return _bounded(f"{PREFIX} {product} {build_id}{where}")


def results_alert_name(product: str, target: Target) -> str:
    """The display name of the alert ``fluid test --results-alert`` keeps over a product's
    results table (``target``). It is found by this name in the folder the flag names and kept
    in no state, so two products, or two results tables, never share one."""
    return _bounded(f"{PREFIX} {product}: failed checks ({target.full_name})")


def earlier_results_alert_name(product: str) -> str:
    """The name releases before the target was part of it gave that alert: the product alone.

    Only ``fluid test --results-alert`` uses it, to adopt such an alert (rename it in place and
    point it at the results table it is given) instead of leaving it emailing next to a new one;
    the alert is kept in no state, so nothing else would find it. It is the released name
    character for character, so it is not cut at :data:`MAX_NAME`."""
    return f"{PREFIX} {product}: failed checks"


def upload_root(product: str, build_id: str, target: Target, leaf: str) -> str:
    """The workspace folder (below the applying identity's home) a build's files go to: the dbt
    project in ``files``, a pipeline's source in ``pipeline``."""
    parts = (digest_ident(product), digest_ident(target.full_name), digest_ident(build_id), leaf)
    return f"/.{PREFIX}/" + "/".join(parts)


def build_target(
    contract: Mapping[str, Any], build: Mapping[str, Any], *, table: bool = False
) -> Optional[Target]:
    """The target of ``build``, read from the contract alone: the first expose bound to Databricks
    that it writes, as its schema, or, with ``table``, as its table (a Lakeflow pipeline's).

    The names are the ones the emitter resolves (``databricks.py::_ident``: trimmed and
    lower-cased, which Unity Catalog does too), so a runner that says which job it starts says the
    name the job was given. ``None`` when the build writes no Databricks expose.
    """
    from ...util.contract import builds_writing_expose
    from ..provider_match import is_cloud

    builds = [b for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") if isinstance(exposure, Mapping) else None
        if not isinstance(binding, Mapping) or not is_cloud(binding, "databricks"):
            continue
        if not any(b is build for b in builds_writing_expose(exposure.get("exposeId"), builds)):
            continue
        location = binding.get("location")
        location = location if isinstance(location, Mapping) else {}
        catalog, schema, name = (
            str(location.get(key) or "").strip().lower() for key in ("database", "schema", "table")
        )
        if catalog and schema and (name or not table):
            return Target(catalog, schema, name if table else None)
    return None


__all__ = [
    "MAX_NAME",
    "PREFIX",
    "Target",
    "alert_name",
    "build_name",
    "build_target",
    "earlier_results_alert_name",
    "results_alert_name",
    "upload_root",
]
