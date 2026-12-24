# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

# fluid_build/providers/gcp/util/config.py
"""
GCP configuration resolution utilities.

Resolves the project and region from what the caller gives and the environment, never from the
credentials (``fluid_build._gcp_project`` says why).
"""

import os
from typing import Optional, Tuple

from fluid_build._gcp_project import PROJECT_ENV, project_from_env
from fluid_build.providers._plan_validation import PlannerUnavailableError


class GcpProjectNotSetError(PlannerUnavailableError):
    """Nothing names the project to plan or generate in."""


def resolve_project_and_region(
    project: Optional[str] = None, region: Optional[str] = None
) -> Tuple[str, str]:
    """
    Resolve GCP project ID and region.

    Priority order:
    1. Explicit parameters
    2. Environment variables (``PROJECT_ENV``; FLUID_REGION, GOOGLE_CLOUD_REGION)
    3. Default region (us-central1); a project has no default

    Returns:
        Tuple of (project_id, region)

    Raises:
        ValueError: If nothing names a project
    """
    resolved_project = project or project_from_env()
    if not resolved_project:
        raise ValueError(
            f"GCP project not specified. Pass --project or set one of {', '.join(PROJECT_ENV)}. "
            "The project of your credentials is not used"
        )
    return resolved_project, resolve_region(region)


def resolve_region(region: Optional[str] = None) -> str:
    """The region given, else the environment's, else ``us-central1``."""
    return (
        region
        or os.environ.get("FLUID_REGION")
        or os.environ.get("GOOGLE_CLOUD_REGION")
        or "us-central1"
    )
