# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The shapes a generated Jenkinsfile takes, shared by the test that reads its text and the one
that has Jenkins compile it (``tests/integration/test_jenkins_declarative_linter_live.py``), so a
shape one checks is a shape the other checks too.
"""

from __future__ import annotations

from typing import Dict

from fluid_build.forge.core.pipeline_systems import _thin

_EVERY_ADD_ON = {
    "add_ons": ("security", "compliance", "sbom", "import-drift"),
    "import_drift": _thin.ImportDrift("airflow", "dags"),
}

#: ``PipelineConfig`` options by name: both install modes, each with the copyartifact baseline,
#: with every add-on stage, and with every cloud login and a working directory.
SHAPES: Dict[str, Dict[str, object]] = {
    "pypi": {},
    "dev-source": {"install_mode": "dev-source"},
    "pypi, last applied": {"diff_last_applied": True},
    "pypi, every add-on": dict(_EVERY_ADD_ON),
    "dev-source, every add-on and last applied": {
        "install_mode": "dev-source",
        "diff_last_applied": True,
        **_EVERY_ADD_ON,
    },
    "pypi, every cloud login in a working directory": {
        "cloud_auth": ("aws", "gcp", "snowflake", "databricks", "openbao"),
        "workdir": "contracts/sales",
    },
}
