# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Load one generated file with the real Dagster and print what Dagster built, as JSON.

``test_dagster_operations.py`` runs this with the Python that ``FLUID_DAGSTER_PYTHON`` names, an
environment that holds Dagster and nothing of forge. The cloud libraries are empty stand-ins: the
file only has to import them, and nothing here runs an op or reaches a cloud.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types


def main(path: str) -> None:
    names = [
        "boto3",
        "botocore",
        "botocore.config",
        "google",
        "google.cloud",
        "google.api_core",
        "google.api_core.exceptions",
    ]
    clients = ["bigquery", "storage", "pubsub_v1"]
    for name in names + [f"google.cloud.{client}" for client in clients]:
        sys.modules[name] = types.ModuleType(name)
    for client in clients:
        setattr(sys.modules["google.cloud"], client, sys.modules[f"google.cloud.{client}"])
    sys.modules["botocore.config"].Config = dict  # type: ignore[attr-defined]
    api_core = sys.modules["google.api_core"]
    api_core.exceptions = sys.modules["google.api_core.exceptions"]  # type: ignore[attr-defined]

    import dagster

    spec = importlib.util.spec_from_file_location("generated_job", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    found = list(vars(module).values())
    (job,) = [v for v in found if isinstance(v, dagster.JobDefinition)]
    (schedule,) = [v for v in found if isinstance(v, dagster.ScheduleDefinition)]
    # What `dagster dev` does with the file: every resource key an op asks for has to be there.
    dagster.Definitions.validate_loadable(dagster.Definitions(jobs=[job], schedules=[schedule]))
    structure = job.graph.dependency_structure
    edges = {
        node.name: sorted(
            {
                output.node_name
                for outputs in structure.input_to_upstream_outputs_for_node(node.name).values()
                for output in outputs
            }
        )
        for node in job.nodes
    }
    built = {
        "dagster": dagster.__version__,
        "job": job.name,
        "edges": edges,
        "schedule": {
            "job": schedule.job.name,
            "cron": schedule.cron_schedule,
            "timezone": schedule.execution_timezone,
        },
    }
    print(json.dumps(built))


if __name__ == "__main__":
    main(sys.argv[1])
