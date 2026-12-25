# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which settings name the Google Cloud project, in one place.

The project that the credentials belong to is none of them. It is the project of whoever is
signed in, not the one the contract is for, and OpenTofu's provider does not read it either.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any, Optional

#: What ``terraform-provider-google`` reads, in its order: where ``tofu apply`` creates what the
#: contract gives no project.
TOFU_PROJECT_ENV = (
    "GOOGLE_PROJECT",
    "GOOGLE_CLOUD_PROJECT",
    "GCLOUD_PROJECT",
    "CLOUDSDK_CORE_PROJECT",
)
#: What forge's own planner and generators read. ``FLUID_PROJECT`` comes last, so that they name
#: the project that OpenTofu, which does not know it, creates things in.
PROJECT_ENV = (*TOFU_PROJECT_ENV, "FLUID_PROJECT")

#: The project of one dbt run. The ``profiles.yml`` of a generated project reads it before the
#: project it was written with, and ``fluid apply`` sets it from the contract that it applies.
DBT_PROJECT_ENV = "FLUID_DBT_PROJECT"


def project_from_env() -> Optional[str]:
    """The first of :data:`PROJECT_ENV` that is set and not empty."""
    return next((os.environ[name] for name in PROJECT_ENV if os.environ.get(name)), None)


def project_of_the_exposes(contract: Mapping[str, Any]) -> Optional[str]:
    """The project that the contract's exposes on Google Cloud name, if it is one and the same."""
    from fluid_build.iac.provider_match import is_cloud

    named = set()
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if isinstance(location, Mapping) and location.get("project") and is_cloud(binding, "gcp"):
            named.add(str(location["project"]))
    project = named.pop() if len(named) == 1 else None
    return None if project is None or "{{" in project else project
