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
    linked_categories,
    linked_category_folders,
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
    #: State-root folders (``runs``, ``logs``, ``lineage``, ``dlq``) that are links, and where
    #: each points. The sweep goes through them: say so.
    followed_links: Dict[str, str] = field(default_factory=dict)
    #: What the sweep did not do that its operator may expect: the contract in the working
    #: folder, which a named state root does not read. Never an error: the exit code is unchanged.
    notes: List[str] = field(default_factory=list)


def checkout_root_refusal(folder: Path) -> Dict[str, str]:
    """The refusal for a bare command whose ``.fluid`` in ``folder`` is a link, or ``{}``.

    The state root of a bare command is that folder itself, which the checkout controls: a link
    there points the sweep wherever the checkout likes, so it is not followed unless the
    operator names the root (``--state-root .fluid``). Nothing is read or swept."""
    here = folder / ".fluid"
    try:
        # A folder that is not what it is called (a link, or on Windows a junction) resolves
        # elsewhere; one that is not there at all resolves to itself and is nothing to sweep.
        resolved: Optional[Path] = here.resolve()
        plain = not here.is_symlink() and resolved == folder.resolve() / ".fluid"
    except (OSError, RuntimeError):
        resolved, plain = None, False
    if plain:
        return {}
    target = str(resolved) if resolved is not None else "a place that cannot be resolved"
    return {
        ".fluid/": (
            f"{here} is a link to {target}: not swept, because a bare command sweeps the .fluid "
            "folder itself. Pass --state-root .fluid to sweep what it points to; the contract in "
            "the working folder is then not read, so name it as an argument"
        )
    }


def unread_working_contract(folder: Path) -> List[str]:
    """The note for a command given a state root and no contract, run in a ``folder`` that holds
    a ``contract.fluid.yaml``: with a named root that contract is not read, so a retention it
    declares does not apply, and the products it covers are swept at their policy files or the
    defaults. Nothing is read: the file is only looked for."""
    if not (folder / "contract.fluid.yaml").exists():
        return []
    return [
        "contract.fluid.yaml in the working folder is not read with --state-root, so its "
        "retention does not apply: name it as an argument to apply it"
    ]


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
    named_root: bool = True,
) -> RetentionSummary:
    """Run the retention sweeper and return a structured summary.

    ``config`` holds the horizons of a product with no declaration (the schema's defaults when
    omitted). ``policies`` is what each product declared; it is read from
    ``<state_root>/policies/<product>/retention.json`` when omitted. ``contracts`` are contract
    files whose ``retention`` block is the declaration of their product (it must agree with its
    policy file). ``refused`` are contracts that were meant to be read and cannot be (name ->
    why): the declarations are then unknown, and nothing is swept.

    ``named_root`` is False when the operator did not name ``state_root``: it is the ``.fluid``
    of the working folder, which a checkout controls. The sweep then stays inside it: a category
    folder that is a link is not entered (and is a problem), ``policies/`` that is a link is not
    read (and nothing is swept), and every deletion is held to a file whose folder resolves
    inside ``state_root``.
    """
    config = config or RetentionConfig.from_dict(None)
    # Decided before any folder is listed: a folder that is not entered is not read.
    linked = {} if named_root else linked_category_folders(state_root)
    left = frozenset(key.rstrip("/") for key in linked)
    if policies is None:
        policies = load_product_policies(state_root, skip_categories=left)
    elif "policies/" in linked:  # a caller's own declarations do not settle a folder not read
        policies = dataclasses.replace(policies, blocked=True)
    if contracts:
        policies = with_contracts(policies, contracts)
    if refused:
        policies = dataclasses.replace(
            policies, problems={**policies.problems, **refused}, blocked=True
        )
    folders = product_folders(state_root, left)
    policies = with_case_conflicts(policies, folders)
    results = sweep_all(state_root, config, policies, skip_categories=left, confine=not named_root)
    summary = RetentionSummary()
    for category, result in results.items():
        for path in result.deleted_paths:
            summary.deleted_paths.append(str(path))
        summary.bytes_freed += result.total_bytes
        summary.by_category[category] = len(result.deleted_paths)
    summary.problems = {**policies.problems, **linked}
    if not policies.blocked:  # a blocked sweep applied no horizon: the report lists none
        summary.policies = {product: dict(held) for product, held in policies.declared.items()}
        summary.policy_sources = dict(policies.sources)
    if not policies.blocked:
        summary.swept_at_defaults = sorted(
            folders - set(policies.configs) - set(policies.problems) - set(policies.sources)
        )
        # A bare command follows no link (they are problems above); a named root follows its own.
        summary.followed_links = linked_categories(state_root) if named_root else {}
    return summary
