# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid retention sweep``: periodic cleanup of the state root, with a summary."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from fluid_build.build_runners._retention import (
    ProductPolicies,
    RetentionConfig,
    load_product_policies,
    product_folders,
    sweep_all,
    with_case_conflicts,
    with_contracts,
)


@dataclass
class RetentionSummary:
    deleted_paths: List[str] = field(default_factory=list)
    bytes_freed: int = 0
    by_category: Dict[str, int] = field(default_factory=dict)
    #: product -> the horizons its ``policies/<product>/retention.json`` gave it (ISO-8601).
    policies: Dict[str, Dict[str, str]] = field(default_factory=dict)
    #: product -> where those horizons were declared: its contract, or its policy file.
    policy_sources: Dict[str, str] = field(default_factory=dict)
    #: product (or the contract or folder that cannot be read) -> why its policy was refused.
    #: Nothing of these products was swept.
    problems: Dict[str, str] = field(default_factory=dict)
    #: Products that have files here and no policy file: swept at the default horizons.
    #: A contract that declared a retention and never ran ``fluid policy-apply`` is one.
    swept_at_defaults: List[str] = field(default_factory=list)


def working_contracts(folder: Path) -> Tuple[List[Path], Dict[str, str]]:
    """The contract the bare command reads: ``contract.fluid.yaml`` in ``folder``, as validate,
    plan and apply find it. A link is never taken on its own (a path named as an argument is the
    way to name one), and what is not read cannot be declared, so it comes back as a refusal
    that stops the sweep: ``([], {name: why})``. No such file: ``([], {})``."""
    here = folder / "contract.fluid.yaml"
    if here.is_symlink():
        return [], {
            str(here): (
                f"{here} is a link, so it is not read unless it is named: pass it as an "
                "argument, or replace the link with the file"
            )
        }
    return ([here], {}) if here.is_file() else ([], {})


def sweep_with_summary(
    state_root: Path,
    *,
    config: Optional[RetentionConfig] = None,
    policies: Optional[ProductPolicies] = None,
    contracts: Sequence[Path] = (),
    refused: Optional[Dict[str, str]] = None,
) -> RetentionSummary:
    """Run the retention sweeper and return a structured summary.

    ``config`` holds the horizons of a product with no declaration (the schema's defaults when
    omitted). ``policies`` is what each product declared; it is read from
    ``<state_root>/policies/<product>/retention.json`` when omitted. ``contracts`` are contract
    files whose ``retention`` block is the declaration of their product (it must agree with its
    policy file). ``refused`` are contracts that were meant to be read and cannot be (name ->
    why): the declarations are then unknown, and nothing is swept.
    """
    config = config or RetentionConfig.from_dict(None)
    policies = load_product_policies(state_root) if policies is None else policies
    if contracts:
        policies = with_contracts(policies, contracts)
    if refused:
        policies = dataclasses.replace(
            policies, problems={**policies.problems, **refused}, blocked=True
        )
    folders = product_folders(state_root)
    policies = with_case_conflicts(policies, folders)
    results = sweep_all(state_root, config, policies)
    summary = RetentionSummary()
    for category, result in results.items():
        for path in result.deleted_paths:
            summary.deleted_paths.append(str(path))
        summary.bytes_freed += result.total_bytes
        summary.by_category[category] = len(result.deleted_paths)
    summary.problems = dict(policies.problems)
    if not policies.blocked:  # a blocked sweep applied no horizon: the report lists none
        summary.policies = {product: dict(held) for product, held in policies.declared.items()}
        summary.policy_sources = dict(policies.sources)
    if not policies.blocked:
        summary.swept_at_defaults = sorted(
            folders - set(policies.configs) - set(policies.problems) - set(policies.sources)
        )
    return summary
