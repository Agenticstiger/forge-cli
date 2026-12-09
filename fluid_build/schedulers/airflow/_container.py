# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Container and Kubernetes task kinds for the generated Airflow ``fluid apply`` DAGs.

By default a task is a BashOperator that runs ``fluid apply`` on the Airflow worker, in a
checkout the worker holds. A task of kind ``container`` (DockerOperator) or ``kubernetes``
(KubernetesPodOperator) runs the same ``fluid apply`` in an image that holds the checkout
and ``fluid``, so the worker needs neither.

The kind and its settings are given when the DAG is generated, like ``--env`` and
``--contract-path``, not in the contract: the image digest, the namespace and the secret differ
per environment and per cluster, and they are the operator's deployment, not the product's
definition. The flags are shared by ``fluid generate schedule`` and ``fluid generate
artifacts``; :func:`add_task_flags` adds them and :func:`task_runner_from_args` reads them.

* The image is named by digest (``name@sha256:<64 hex>``): a tag moves. A tag alone is refused,
  with no way around it.
* Only NAMES are written into the DAG file. A Docker task gets the values from the worker's
  environment when it runs (:class:`FluidDockerOperator`'s ``execute``), for the variables the
  contract reads, the ``--task-env`` names and the names in ``FLUID_DAG_ENV_PASSTHROUGH``,
  never one that starts ``AIRFLOW``. A Kubernetes task reads each from a Secret by name
  (``--task-secret``), so a value never reaches Airflow at all.
* The pod's service-account token is off unless ``--task-service-account`` names one.
* The published image has no ``tofu``: an apply task adds ``--ensure-opentofu``, which downloads
  the pinned, checksum-verified build when ``tofu`` is not on ``PATH``. An image that bakes a
  pinned ``tofu`` in needs no download.

The provider packages (``apache-airflow-providers-docker``, ``apache-airflow-providers-cncf-
kubernetes``) are imported in a guarded block that names the package when it is missing, as
astronomer-cosmos does for its container execution modes (Apache-2.0): the scheduler and the
dag-processor import the DAG file too, not only the worker. Every contract-derived value in the
generated source goes through ``py_str_literal`` and a grammar with no ``{``, ``%``, ``#`` or
``$`` (the Docker ``image``, ``command`` and ``environment`` and the pod's ``image``, ``cmds``,
``arguments``, ``env_vars``, ``name`` and ``namespace`` are Jinja-rendered). The two Jinja
values, the DAG id and the run id, are fixed constants of this module.

This module is stdlib only at import: ``fluid generate --help`` reads it.
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple

from fluid_build.util.airflow_task_flags import DEFAULT_PROJECT_DIR, TASK_KINDS, add_task_flags

#: The two Jinja values a container task is given: Airflow's DAG id and run id, handed to fluid
#: under its own names (``observability.run_id.scheduler_run``), as the bash task does through
#: ``AIRFLOW_CTX_*``.
_JINJA_DAG_ID = "{{ dag.dag_id }}"
_JINJA_RUN_ID = "{{ run_id }}"

#: ``name[:tag]@sha256:<digest>``, the digest mandatory. The grammar is
#: ``forge/core/pipeline_systems/_base.py``'s ``_IMAGE_REF_RE`` with ``@sha256`` required, as
#: ``streaming/compiler.py`` requires it. Copied, not imported, to keep this module light.
_IMAGE_RE = re.compile(
    r"(?:[a-z0-9]+(?:[._-][a-z0-9]+)*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9]+(?:[._-][a-z0-9]+)*(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)*"
    r"(?::[A-Za-z0-9_][A-Za-z0-9_.-]{0,127})?"
    r"@sha256:[0-9a-f]{64}"
)
_MAX_IMAGE = 255
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_DNS_SUBDOMAIN_RE = re.compile(rf"{_DNS_LABEL_RE.pattern}(?:\.{_DNS_LABEL_RE.pattern})*")
_MAX_SUBDOMAIN = 253
_MAX_PATH = 512
_DOCKER_TEMPLATE_EXT = (".sh", ".bash", ".env")

#: dest, flag, for each flag but ``--task-kind``.
_FLAGS: Tuple[Tuple[str, str], ...] = (
    ("task_image", "--task-image"),
    ("task_project_dir", "--task-project-dir"),
    ("task_env", "--task-env"),
    ("task_namespace", "--task-namespace"),
    ("task_secret", "--task-secret"),
    ("task_service_account", "--task-service-account"),
    ("task_verify_release", "--task-verify-release"),
    ("task_run_as_user", "--task-run-as-user"),
)
_KUBERNETES_ONLY = ("--task-namespace", "--task-secret", "--task-service-account")


def _refuse(message: str) -> Any:
    # Function-local: fluid_apply imports this module.
    from fluid_build.schedulers.airflow.fluid_apply import ScheduleRenderError

    raise ScheduleRenderError(message)


def _path(raw: Any, flag: str) -> str:
    if not isinstance(raw, str) or not raw.startswith("/") or len(raw) > _MAX_PATH:
        _refuse(f"{flag} must be an absolute POSIX path inside the image, not {raw!r}")
    parts = [p for p in str(raw).split("/") if p not in ("", ".")]
    if not parts or not all(_PATH_SEGMENT_RE.fullmatch(p) for p in parts):
        _refuse(
            f"{flag} {raw!r} may only hold segments of [A-Za-z0-9_.-] that do not start "
            "with '.' or '-'"
        )
    return "/" + "/".join(parts)


def _env_name(raw: Any) -> str:
    from fluid_build.observability.run_id import SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV

    if not isinstance(raw, str) or not _ENV_NAME_RE.fullmatch(raw):
        _refuse(f"--task-env {raw!r} is not a variable name ([A-Za-z_][A-Za-z0-9_]*)")
    if raw.upper().startswith("AIRFLOW"):
        _refuse(
            f"--task-env {raw!r} starts with AIRFLOW: the worker's own settings never reach "
            "the task"
        )
    if raw in (SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV):
        _refuse(f"--task-env {raw!r} is set by the task itself from Airflow's run")
    return str(raw)


def _uid(raw: Any) -> Optional[int]:
    if raw is None:
        return None
    text = str(raw)
    if not re.fullmatch(r"[1-9][0-9]{0,9}", text) or int(text) > 2_147_483_647:
        _refuse(f"--task-run-as-user {raw!r} must be a numeric user id above 0 (not root)")
    return int(text)


def _dns(raw: Any, flag: str, *, label: bool) -> str:
    pattern = _DNS_LABEL_RE if label else _DNS_SUBDOMAIN_RE
    kind = "DNS label" if label else "DNS subdomain"
    if (
        not isinstance(raw, str)
        or not pattern.fullmatch(raw)
        or len(raw) > (63 if label else _MAX_SUBDOMAIN)
    ):
        _refuse(f"{flag} {raw!r} is not a Kubernetes {kind} (lowercase letters, digits, '-')")
    return str(raw)


@dataclass(frozen=True)
class TaskRunner:
    """Where a DAG's build tasks run: a container (DockerOperator) or a pod (KubernetesPodOperator)."""

    kind: str
    image: str
    project_dir: str = DEFAULT_PROJECT_DIR
    env_names: Tuple[str, ...] = ()
    namespace: Optional[str] = None
    secret: Optional[str] = field(default=None, repr=False)  # a Secret's name, never a value
    service_account: Optional[str] = None
    verify_release: Optional[str] = None
    run_as_user: Optional[int] = None

    # -- the names -----------------------------------------------------------------------------

    def names_for(self, contract_env_names: Sequence[str]) -> Tuple[str, ...]:
        """The variable names a task is given: the contract's, then ``--task-env``'s, sorted.

        A name that starts ``AIRFLOW`` is dropped, as the bash task drops it. A Kubernetes task
        reads each from the Secret, so it needs one.
        """
        names = sorted(
            {n for n in contract_env_names if _ENV_NAME_RE.fullmatch(n)}
            - _airflow(contract_env_names)
            | set(self.env_names)
        )
        if self.kind == "kubernetes" and names and not self.secret:
            _refuse(
                "a kubernetes task reads each variable from a Secret, and this contract needs "
                f"{', '.join(names)}: pass --task-secret <name of the Secret that holds them>"
            )
        return tuple(names)

    def check_template_free(self, values: Sequence[str]) -> None:
        """Refuse a value Airflow would read as a template file.

        ``DockerOperator`` renders each ``command`` element and treats one that ends in
        ``.sh``, ``.bash`` or ``.env`` as the name of a template file in the DAG folder.
        """
        if self.kind != "container":
            return
        for value in [*values, self.verify_release or ""]:
            if value.endswith(_DOCKER_TEMPLATE_EXT):
                _refuse(
                    f"{value!r} ends in {value[value.rindex('.'):]}: a Docker task would read "
                    "it as a template file name. Rename the build, env or contract file"
                )

    # -- the generated source ------------------------------------------------------------------

    def imports(self) -> str:
        if self.kind == "container":
            return (
                "import os\n"
                "\n"
                "try:\n"
                "    from airflow.providers.docker.operators.docker import DockerOperator\n"
                "except ImportError as exc:\n"
                "    raise ImportError(\n"
                '        "fluid container tasks need the apache-airflow-providers-docker '
                'package on the "\n'
                '        "scheduler, the dag-processor and the workers: pip install '
                'apache-airflow-providers-docker"\n'
                "    ) from exc\n"
                "\n"
            )
        return (
            "try:\n"
            "    from airflow.providers.cncf.kubernetes.operators.pod import "
            "KubernetesPodOperator\n"
            "    from kubernetes.client import models as k8s\n"
            "except ImportError as exc:\n"
            "    raise ImportError(\n"
            '        "fluid kubernetes tasks need the apache-airflow-providers-cncf-kubernetes '
            'package on the "\n'
            '        "scheduler, the dag-processor and the workers: pip install '
            'apache-airflow-providers-cncf-kubernetes"\n'
            "    ) from exc\n"
            "\n"
        )

    def constants(self, names: Sequence[str]) -> str:
        from fluid_build.observability.run_id import SCHEDULER_JOB_ENV, SCHEDULER_RUN_ID_ENV
        from fluid_build.providers.common.codegen_utils import py_str_literal as lit

        out = (
            f"TASK_IMAGE = {lit(self.image)}\n"
            f"TASK_PROJECT_DIR = {lit(self.project_dir)}\n"
            f"TASK_ENV_NAMES = {lit(' '.join(names))}\n"
            'TASK_CONTRACT = TASK_PROJECT_DIR + "/" + CONTRACT_PATH\n'
            'TASK_ENV_ARGS = ["--env", FLUID_ENV_NAME] if FLUID_ENV_NAME else []\n'
            "TASK_RUN_ENV = {\n"
            f"    {lit(SCHEDULER_JOB_ENV)}: {lit(_JINJA_DAG_ID)},\n"
            f"    {lit(SCHEDULER_RUN_ID_ENV)}: {lit(_JINJA_RUN_ID)},\n"
            "}\n"
        )
        if self.verify_release:
            out += f"TASK_VERIFY_RELEASE = {lit(self.verify_release)}\n"
        if self.run_as_user:
            out += f"TASK_RUN_AS_USER = {int(self.run_as_user)}\n"
        if self.kind == "kubernetes":
            out += f"TASK_NAMESPACE = {lit(self.namespace)}\n"
            if self.secret:
                out += f"TASK_ENV_FROM = {lit(self.secret)}\n"
            if self.service_account:
                out += f"TASK_SERVICE_ACCOUNT = {lit(self.service_account)}\n"
        return out

    def definitions(self) -> str:
        """The operator subclass, and for a pod the env and security helpers."""
        if self.kind == "container":
            return (
                "\n"
                "class FluidDockerOperator(DockerOperator):\n"
                '    """Hands the container the declared variables\' values from the worker at run\n'
                "    time, after Airflow rendered the task: the DAG file holds names only. A name\n"
                "    that starts AIRFLOW never passes, and the task's own run values win.\n"
                '    """\n'
                "\n"
                "    def execute(self, context):\n"
                '        names = TASK_ENV_NAMES.split() + os.environ.get("FLUID_DAG_ENV_PASSTHROUGH", "").split()\n'
                "        values = {\n"
                "            name: os.environ[name]\n"
                "            for name in names\n"
                "            if name.isascii()\n"
                "            and name.isidentifier()\n"
                '            and not name.upper().startswith("AIRFLOW")\n'
                "            and name in os.environ\n"
                "        }\n"
                "        self.environment = {**values, **(self.environment or {})}\n"
                "        return super().execute(context)\n"
                "\n"
            )
        sa = bool(self.service_account)
        non_root = (
            '    "runAsNonRoot": True,\n    "runAsUser": TASK_RUN_AS_USER,\n'
            if self.run_as_user
            else ""
        )
        body = (
            "    pass\n"
            if sa
            else (
                "    def build_pod_request_obj(self, context=None):\n"
                "        pod = super().build_pod_request_obj(context)\n"
                "        pod.spec.automount_service_account_token = False\n"
                "        return pod\n"
            )
        )
        doc = (
            "the pod uses the service account TASK_SERVICE_ACCOUNT names"
            if sa
            else "no service-account token is mounted into the pod"
        )
        secret_env = (
            "    secret = [\n"
            "        k8s.V1EnvVar(\n"
            "            name=name,\n"
            "            value_from=k8s.V1EnvVarSource(\n"
            "                secret_key_ref=k8s.V1SecretKeySelector(\n"
            "                    name=TASK_ENV_FROM, key=name, optional=True\n"
            "                )\n"
            "            ),\n"
            "        )\n"
            "        for name in TASK_ENV_NAMES.split()\n"
            "    ]\n"
            if self.secret
            else "    secret = []\n"
        )
        return (
            "\n"
            "class FluidPodOperator(KubernetesPodOperator):\n"
            f'    """The pod runs fluid; {doc}."""\n'
            "\n"
            f"{body}"
            "\n"
            "\n"
            "def task_env_vars():\n"
            '    """A fresh list per task: Airflow renders the values in place."""\n'
            f"{secret_env}"
            "    run = [k8s.V1EnvVar(name=name, value=value) for name, value in TASK_RUN_ENV.items()]\n"
            "    return secret + run\n"
            "\n"
            "\n"
            "TASK_SECURITY_CONTEXT = {\n"
            '    "allowPrivilegeEscalation": False,\n'
            '    "capabilities": {"drop": ["ALL"]},\n'
            '    "seccompProfile": {"type": "RuntimeDefault"},\n'
            f"{non_root}"
            "}\n"
            "\n"
        )

    def task(
        self,
        *,
        head: str,
        task_id: str,
        command: str,
        extra: str,
        timeout_s: int,
        pod_name: str,
        verify: bool = False,
    ) -> str:
        """The source of one task. ``head`` opens it (``"    "`` or ``"    tasks[x] = "``)."""
        if self.kind == "container":
            operator = "DockerOperator" if verify else "FluidDockerOperator"
            user = "        user=TASK_RUN_AS_USER,\n" if self.run_as_user else ""
            return (
                f"{head}{operator}(\n"
                f"        task_id={task_id},\n"
                "        image=TASK_IMAGE,\n"
                '        entrypoint=["fluid"],\n'
                f"        command={command},\n"
                "        environment=TASK_RUN_ENV,\n"
                "        working_dir=TASK_PROJECT_DIR,\n"
                f"{user}"
                '        auto_remove="success",\n'
                "        mount_tmp_dir=False,\n"
                "        force_pull=False,\n"
                f"        timeout={int(timeout_s)},\n"
                "        skip_on_exit_code=None,\n"
                f"{extra}"
                "    )\n"
            )
        from fluid_build.providers.common.codegen_utils import py_str_literal as lit

        env_vars = "[]" if verify else "task_env_vars()"
        account = (
            "        service_account_name=TASK_SERVICE_ACCOUNT,\n" if self.service_account else ""
        )
        return (
            f"{head}FluidPodOperator(\n"
            f"        task_id={task_id},\n"
            f"        name={lit(pod_name)},\n"
            "        random_name_suffix=True,\n"
            "        namespace=TASK_NAMESPACE,\n"
            "        image=TASK_IMAGE,\n"
            '        image_pull_policy="IfNotPresent",\n'
            '        cmds=["fluid"],\n'
            f"        arguments={command},\n"
            f"        env_vars={env_vars},\n"
            f"{account}"
            "        get_logs=True,\n"
            '        on_finish_action="delete_pod",\n'
            "        startup_timeout_seconds=600,\n"
            f"        active_deadline_seconds={int(timeout_s)},\n"
            "        container_security_context=TASK_SECURITY_CONTEXT,\n"
            f"{extra}"
            "    )\n"
        )

    def requirements_doc(self) -> str:
        """The docstring's account of what the DAG needs (replaces the bash worker text)."""
        kind = "DockerOperator" if self.kind == "container" else "KubernetesPodOperator"
        package = (
            "apache-airflow-providers-docker"
            if self.kind == "container"
            else "apache-airflow-providers-cncf-kubernetes"
        )
        lines = [
            "Requirements:",
            "",
            f"- {package} is installed where Airflow parses this file and where it runs",
            f"  the tasks (each task is a {kind}), on Airflow 2.9 or later (tested with the",
            "  providers' releases for 2.10 and 3.4).",
            "- TASK_IMAGE (pinned by digest) holds the product checkout at TASK_PROJECT_DIR and",
            "  `fluid` as its entrypoint. The checkout is the one the pipeline ran from.",
        ]
        if self.kind == "container":
            lines += [
                "- The Docker daemon is reachable from the worker (it is root-equivalent there).",
                "- The credentials the apply needs are in the worker environment under the names",
                "  in TASK_ENV_NAMES (the variables the contract reads and --task-env), and any",
                "  names listed, space separated, in FLUID_DAG_ENV_PASSTHROUGH. Only those names",
                "  reach the container, and never one that starts AIRFLOW.",
            ]
        else:
            lines += [
                "- The pod starts in the image's WORKDIR, which should be TASK_PROJECT_DIR (a pod",
                "  has no working-directory setting).",
                "- Each variable in TASK_ENV_NAMES is a key of the Secret TASK_ENV_FROM in the",
                "  namespace TASK_NAMESPACE; its value never reaches Airflow.",
                "- The pod mounts no service-account token"
                + (
                    " unless TASK_SERVICE_ACCOUNT names one."
                    if not self.service_account
                    else "; it runs as TASK_SERVICE_ACCOUNT."
                ),
            ]
        lines += [
            "- The image carries `tofu` or lets an apply task fetch it: apply tasks pass",
            "  --ensure-opentofu.",
        ]
        return "\n".join(lines) + "\n"


def _airflow(names: Sequence[str]) -> set:
    return {n for n in names if n.upper().startswith("AIRFLOW")}


def pod_name_for(product_id: str, build_key: str) -> str:
    """A DNS-1123 pod name from the product and build ids, short enough for Airflow's suffix."""
    raw = f"fluid-{product_id}-{build_key}".lower()
    slug = re.sub(r"[^a-z0-9]+", "-", raw).strip("-")[:40].rstrip("-")
    return slug or "fluid-task"


def task_runner_from_args(args: Any) -> Optional[TaskRunner]:
    """The :class:`TaskRunner` the ``--task-*`` flags name, ``None`` for the default bash task.

    Raises ``ScheduleRenderError`` for a flag that cannot be honoured: a setting without a kind
    that uses it, a kubernetes task without a namespace, a tag-only image.
    """
    preset = getattr(args, "task_runner", None)
    if preset is not None:
        return preset  # type: ignore[no-any-return]
    kind = getattr(args, "task_kind", None) or "bash"
    given = [flag for dest, flag in _FLAGS if getattr(args, dest, None) not in (None, [], ())]
    if kind == "bash":
        if given:
            _refuse(
                f"{', '.join(given)} only apply with --task-kind container or kubernetes; "
                "the default bash task runs fluid on the Airflow worker"
            )
        return None
    if kind not in TASK_KINDS:
        _refuse(f"--task-kind {kind!r} is not one of {', '.join(TASK_KINDS)}")
    if kind == "container":
        wrong = [f for f in _KUBERNETES_ONLY if f in given]
        if wrong:
            _refuse(f"{', '.join(wrong)} only apply with --task-kind kubernetes")
    image = getattr(args, "task_image", None)
    if not image:
        _refuse(
            f"--task-kind {kind} needs --task-image <name>@sha256:<64 hex digest> "
            "(the image that holds the checkout and fluid)"
        )
    if not isinstance(image, str) or len(image) > _MAX_IMAGE or not _IMAGE_RE.fullmatch(image):
        _refuse(
            f"--task-image {image!r} must be pinned by digest: name@sha256:<64 lowercase hex>. "
            "A tag moves; resolve it with `docker buildx imagetools inspect <image:tag>`"
        )
    namespace = secret = service_account = None
    if kind == "kubernetes":
        namespace = getattr(args, "task_namespace", None)
        if not namespace:
            _refuse("--task-kind kubernetes needs --task-namespace <namespace>")
        namespace = _dns(namespace, "--task-namespace", label=True)
        if getattr(args, "task_secret", None):
            secret = _dns(args.task_secret, "--task-secret", label=False)
        if getattr(args, "task_service_account", None):
            service_account = _dns(args.task_service_account, "--task-service-account", label=False)
    verify = getattr(args, "task_verify_release", None)
    run_as_user = _uid(getattr(args, "task_run_as_user", None))
    project_dir = getattr(args, "task_project_dir", None) or DEFAULT_PROJECT_DIR
    return TaskRunner(
        kind=kind,
        image=str(image),
        project_dir=_path(project_dir, "--task-project-dir"),
        env_names=tuple(sorted({_env_name(n) for n in (getattr(args, "task_env", None) or [])})),
        namespace=namespace,
        secret=secret,
        service_account=service_account,
        verify_release=_path(verify, "--task-verify-release") if verify else None,
        run_as_user=run_as_user,
    )


def verify_command() -> str:
    """The source of the verify task's argument list."""
    return '["runs", "verify-release", TASK_VERIFY_RELEASE]'


def apply_command(
    args: Sequence[str],
    build_expr: str,
    *,
    ensure_tofu: bool,
    expose_expr: Optional[str] = None,
) -> str:
    """The source of a build task's argument list.

    ``args`` is the mode part (``--mode amend-and-build``, :data:`KEEPALIVE_APPLY_ARGS`, ...);
    ``build_expr`` is the Python expression of the ``--build-id`` value, or ``""`` for none;
    ``expose_expr`` that of ``--expose-id`` (a maintenance task).
    """
    from fluid_build.providers.common.codegen_utils import py_str_literal as lit

    words: List[str] = [lit(a) for a in args]
    if expose_expr:
        words += [lit("--expose-id"), expose_expr]
    if build_expr:
        words += [lit("--build-id"), build_expr]
    words.append(lit("--yes"))
    if ensure_tofu:
        words.append(lit("--ensure-opentofu"))
    return '["apply", TASK_CONTRACT, *TASK_ENV_ARGS, ' + ", ".join(words) + "]"


__all__ = [
    "DEFAULT_PROJECT_DIR",
    "TASK_KINDS",
    "TaskRunner",
    "add_task_flags",
    "apply_command",
    "pod_name_for",
    "task_runner_from_args",
    "verify_command",
]
