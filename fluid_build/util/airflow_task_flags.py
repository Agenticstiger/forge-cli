# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``--task-*`` flags of ``fluid generate schedule`` and ``fluid generate artifacts``.

Kept apart from ``fluid_build.schedulers.airflow._container``, which reads them: importing
that module imports the scheduler package and its engines, and the parser must not. Standard
library only.
"""

from __future__ import annotations

import argparse

TASK_KINDS = ("bash", "container", "kubernetes")
DEFAULT_PROJECT_DIR = "/workspace"


def add_task_flags(parser: argparse.ArgumentParser) -> None:
    """The ``--task-*`` flags of ``fluid generate schedule`` and ``fluid generate artifacts``."""
    g = parser.add_argument_group(
        "task kind (Airflow fluid apply DAGs)",
        "Run each scheduled build in a container or a pod instead of on the Airflow worker. "
        "Given when the DAG is generated, like --env; names only, values are read at run time. "
        "A build's execution.orchestration.airflow.taskRunner may name the kind, image and release; "
        "these flags win, and an image from the contract must be on FLUID_SCHEDULE_IMAGE_ALLOWLIST.",
    )
    g.add_argument(
        "--task-kind",
        choices=TASK_KINDS,
        default=None,
        help=(
            "bash (default): a BashOperator on the worker. container: a DockerOperator. "
            "kubernetes: a KubernetesPodOperator. The image holds the checkout and fluid."
        ),
    )
    g.add_argument(
        "--task-image",
        default=None,
        help="The image, by digest: name@sha256:<64 hex>. A tag alone is refused.",
    )
    g.add_argument(
        "--task-project-dir",
        default=None,
        help=(
            f"Where the image holds the checkout (default {DEFAULT_PROJECT_DIR}). A pod starts in "
            "the image's WORKDIR, which should be this directory."
        ),
    )
    g.add_argument(
        "--task-env",
        action="append",
        default=None,
        metavar="NAME",
        help=(
            "A variable NAME to pass to the task, besides the ones the contract reads "
            "(repeatable). Never a name that starts AIRFLOW. A task receives only the names "
            "given here, so pass FLUID_OBJECT_STORE_ALLOWLIST to keep an allow list in force."
        ),
    )
    g.add_argument("--task-namespace", default=None, help="kubernetes: the pod's namespace.")
    g.add_argument(
        "--task-secret",
        default=None,
        help="kubernetes: the Secret that holds each passed variable under its own name.",
    )
    g.add_argument(
        "--task-service-account",
        default=None,
        help=(
            "kubernetes: the pod's service account. Without it the pod mounts no "
            "service-account token."
        ),
    )
    g.add_argument(
        "--task-run-as-user",
        default=None,
        metavar="UID",
        help=(
            "Run the container as this numeric user (not 0). On kubernetes it also sets "
            "runAsNonRoot, which the kubelet refuses for an image whose USER is a name; the "
            "published image's is `fluid`, so a pod needs this or an image with a numeric USER."
        ),
    )
    g.add_argument(
        "--task-verify-release",
        default=None,
        metavar="DIR",
        help="Verify release DIR (a path in the image) before the build tasks.",
    )
    g.add_argument(
        "--task-release",
        default=None,
        metavar="DIR",
        help="Apply sealed release DIR (needs --task-kind container or kubernetes).",
    )


#: What validate and the generator both say about a taskRunner outside a build.
MISPLACED_TASK_RUNNER = (
    "orchestration.airflow.taskRunner is not read: a task runner is a field of a build, "
    "builds[].execution.orchestration.airflow.taskRunner"
)
