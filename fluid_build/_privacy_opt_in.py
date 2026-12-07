# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether a contract opts in to cell perturbation: a plain read, with nothing looked up.

``policy.privacy.sensitiveSums: perturb`` on an expose is the opt in. This is the one place
that reads it without the profiler, so that ``fluid validate`` can tell that no expose opts in
before it imports anything heavy.

Standard library only (and the defensive accessor of the governance passes): this is imported
on paths that must stay light.
"""

from __future__ import annotations

from typing import Any, Mapping

from fluid_build.policy._common import iter_exposes, mapping_at

__all__ = ["OPT_IN", "any_opt_in", "privacy"]

#: The value of ``sensitiveSums`` that asks for perturbation.
OPT_IN = "perturb"


def privacy(expose: Mapping[str, Any]) -> Mapping[str, Any]:
    """The ``policy.privacy`` block of an expose, or an empty one if it is not a mapping."""
    return mapping_at(expose, "policy", "privacy")


def any_opt_in(contract: Mapping[str, Any]) -> bool:
    """Whether any expose of the contract opts in (a plain read: nothing is looked up)."""
    return any(
        privacy(each).get("sensitiveSums") == OPT_IN for each in iter_exposes(dict(contract))
    )
