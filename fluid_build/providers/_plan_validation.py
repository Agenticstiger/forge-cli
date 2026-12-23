# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The typed errors that say how a provider's planner ended without a plan.

Kept apart from any one provider so ``cli/generate_iac.py`` can recognise them by
type without importing a provider package (which would register every provider
on a path that may be about another cloud).
"""

from __future__ import annotations

from fluid_build.providers.base import ProviderError


class PlanValidationError(ProviderError):
    """A provider planned actions its own validator rejected.

    A planner that ran and refused, unlike one that could not run (no SDK, no
    credentials): ``generate iac`` and ``apply`` treat the first as fatal and
    only the second as best-effort. Typed so callers match on the class, never
    on the message.
    """


class PlannerUnavailableError(ProviderError):
    """A planner that could not start, for a reason outside the contract (no AWS account).

    The one planner error ``generate iac`` and ``apply`` go on without for an AWS
    contract: its resources come from its exposes, which the emitter reads itself.
    """


class PlannerFailedError(ProviderError):
    """A contract that could not be planned: its planner stopped on an error of its own, or
    the contract was too malformed to start one.

    No plan is not an empty plan: what the planner would have refused was never
    checked, so ``generate iac`` and ``apply`` stop.
    """
