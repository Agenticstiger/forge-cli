# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Container and Kubernetes task kinds for the generated Airflow ``fluid apply`` DAGs.

By default a task is a BashOperator that runs ``fluid apply`` on the Airflow worker, in a
checkout the worker holds. A task of kind ``container`` (DockerOperator) or ``kubernetes``
(KubernetesPodOperator) runs the same ``fluid apply`` in an image that holds the checkout
and ``fluid``, so the worker needs neither.

The kind and its settings are given when the DAG is generated, like ``--env`` and
``--contract-path``. Only the kind, the image and the release may also come from a build's
``execution.orchestration.airflow.taskRunner`` (or an overlay, for a per-environment digest);
the namespace, the secret, the service account, the user and the variable names are the
operator's deployment and stay flags. A flag beats the contract, which beats the default (bash),
and an image the contract names must be on the operator's ``FLUID_SCHEDULE_IMAGE_ALLOWLIST``
(:mod:`._image_policy`). The flags are shared by ``fluid generate schedule`` and ``fluid generate
artifacts``; :func:`add_task_flags` adds them, :func:`task_runner_from_args` reads them for one
build and :func:`task_plan_from_args` for the whole contract.

* With a release (``--task-release``, or ``taskRunner.release``: an absolute path inside the
  image) the apply task runs ``fluid apply <release> ...`` from that sealed release, not from a
  checkout, and the verify task of ``fluid runs verify-release <release>`` runs before it. A
  keepalive or maintenance task needs the checkout, so a release with one is refused.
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

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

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
#: The error code of an image a contract names that the operator's allowlist does not list.
IMAGE_NOT_ALLOWED = "generate_schedule_task_image_not_allowed"
#: The codes of a runner that no scheduled build can use: the schedule is not the Airflow fluid
#: apply DAGs, nothing is scheduled, or the emit set writes no schedule.
TASK_KIND_NOT_SUPPORTED = "generate_schedule_task_kind_not_supported"
TASK_KIND_NOTHING_TO_SCHEDULE = "generate_schedule_task_kind_nothing_to_schedule"
TASK_FLAGS_WITHOUT_SCHEDULE = "generate_artifacts_task_flags_without_schedule"
#: A DAG that runs a sealed release has a build that would run from the worker's checkout.
TASK_RELEASE_WITH_CHECKOUT_BUILD = "generate_schedule_task_release_with_checkout_build"
#: What a refusal shows of a contract's value, or of a build id: the start of it.
_SHOWN = 80
_SHOWN_NAMES = 5
_ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PATH_SEGMENT_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.\-]*")
_DNS_LABEL_RE = re.compile(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?")
_DNS_SUBDOMAIN_RE = re.compile(rf"{_DNS_LABEL_RE.pattern}(?:\.{_DNS_LABEL_RE.pattern})*")
_MAX_SUBDOMAIN = 253
_MAX_PATH = 512
_DOCKER_TEMPLATE_EXT = (".sh", ".bash", ".env")

_TASK_CONTRACT_LINE = 'TASK_CONTRACT = TASK_PROJECT_DIR + "/" + CONTRACT_PATH\n'

#: dest, flag, for each flag but ``--task-kind``.
_FLAGS: Tuple[Tuple[str, str], ...] = (
    ("task_image", "--task-image"),
    ("task_project_dir", "--task-project-dir"),
    ("task_env", "--task-env"),
    ("task_namespace", "--task-namespace"),
    ("task_secret", "--task-secret"),
    ("task_service_account", "--task-service-account"),
    ("task_verify_release", "--task-verify-release"),
    ("task_release", "--task-release"),
    ("task_run_as_user", "--task-run-as-user"),
)
_KUBERNETES_ONLY = ("--task-namespace", "--task-secret", "--task-service-account")


def _refuse(message: str) -> Any:
    # Function-local: fluid_apply imports this module.
    from fluid_build.schedulers.airflow.fluid_apply import ScheduleRenderError

    raise ScheduleRenderError(message)


def _refuse_code(code: str, message: str) -> Any:
    from fluid_build.schedulers.airflow.fluid_apply import ScheduleRenderError

    error = ScheduleRenderError(message)
    error.code = code
    raise error


def _refuse_image(message: str) -> Any:
    return _refuse_code(IMAGE_NOT_ALLOWED, message)


def _clip(text: str, limit: int = _SHOWN) -> str:
    """The first ``limit`` characters of ``text``, with ``...`` when it is longer."""
    return text if len(text) <= limit else text[:limit] + "..."


def _escaped(char: str) -> str:
    return repr(char)[1:-1].encode("ascii", "backslashreplace").decode("ascii")


def _shown(value: Any) -> str:
    """A contract's value as a refusal shows it: never more than :data:`_SHOWN` characters, so
    a message stays small whatever the contract holds. A container shows only what it is."""
    if isinstance(value, str):
        # Every character that is not printable ASCII is written as an escape, so a lookalike
        # (a Cyrillic letter, a fullwidth slash) or an invisible one (a bidi override, a
        # zero-width space) never reads as the plain character. The escaped text is what is
        # bounded, and it is never cut inside an escape.
        out, size = [], 0
        for char in value:
            piece = "\\'" if char == "'" else _escaped(char)
            if size + len(piece) > _SHOWN:
                return "'" + "".join(out) + "'..."
            out.append(piece)
            size += len(piece)
        return "'" + "".join(out) + "'"
    if value is None or isinstance(value, (bool, int, float)):
        try:
            return _clip(repr(value))
        except ValueError:  # an integer past the interpreter's digit limit
            return "a number"
    return f"a {type(value).__name__}"


def _names(names: Sequence[str]) -> str:
    """Build ids for a refusal: each cut, the first few listed."""
    shown = [_clip(str(n)) for n in names[:_SHOWN_NAMES]]
    more = len(names) - _SHOWN_NAMES
    return ", ".join(shown) + (f" and {more} more" if more > 0 else "")


def _path(raw: Any, flag: str) -> str:
    if not isinstance(raw, str) or not raw.startswith("/") or len(raw) > _MAX_PATH:
        _refuse(f"{flag} must be an absolute POSIX path inside the image, not {_shown(raw)}")
    parts = [p for p in str(raw).split("/") if p not in ("", ".")]
    if not parts or not all(_PATH_SEGMENT_RE.fullmatch(p) for p in parts):
        _refuse(
            f"{flag} {_shown(raw)} may only hold segments of [A-Za-z0-9_.-] that do not start "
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
    #: The sealed release the apply tasks run from (``fluid apply <release>``); it implies the
    #: verify task, so :attr:`verify_release` stays ``None`` beside it.
    release: Optional[str] = None
    #: Where :attr:`release` was set: ``--task-release`` or ``taskRunner.release``. A refusal
    #: names it so the reader drops the right one; it never changes what the runner is.
    release_source: Optional[str] = field(default=None, compare=False, repr=False)
    run_as_user: Optional[int] = None

    @property
    def verify_constant(self) -> Optional[str]:
        """The DAG constant the verify task reads, ``None`` when there is no verify task."""
        if self.release:
            return "TASK_RELEASE"
        return "TASK_VERIFY_RELEASE" if self.verify_release else None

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
        for value in [*values, self.verify_release or "", self.release or ""]:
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

        # A task that applies a release reads no project contract.
        contract_line = "" if self.release else _TASK_CONTRACT_LINE
        out = (
            f"TASK_IMAGE = {lit(self.image)}\n"
            f"TASK_PROJECT_DIR = {lit(self.project_dir)}\n"
            f"TASK_ENV_NAMES = {lit(' '.join(names))}\n"
            f"{contract_line}"
            'TASK_ENV_ARGS = ["--env", FLUID_ENV_NAME] if FLUID_ENV_NAME else []\n'
            "TASK_RUN_ENV = {\n"
            f"    {lit(SCHEDULER_JOB_ENV)}: {lit(_JINJA_DAG_ID)},\n"
            f"    {lit(SCHEDULER_RUN_ID_ENV)}: {lit(_JINJA_RUN_ID)},\n"
            "}\n"
        )
        if self.release:
            out += f"TASK_RELEASE = {lit(self.release)}\n"
        elif self.verify_release:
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
        ]
        if self.release:
            lines += [
                "- TASK_IMAGE (pinned by digest) holds the sealed release at TASK_RELEASE and",
                "  `fluid` as its entrypoint. The release is the one the pipeline sealed; how it",
                "  got into the image (baked in or mounted) is up to the operator. TASK_PROJECT_DIR",
                "  is the working folder, where run state is written.",
            ]
        else:
            lines += [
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


def task_runner_from_args(
    args: Any, declared: Optional[Mapping[str, Any]] = None, build_id: Optional[str] = None
) -> Optional[TaskRunner]:
    """The :class:`TaskRunner` the ``--task-*`` flags name, ``None`` for the default bash task.

    ``declared`` is a build's ``taskRunner`` block of the contract (``kind``, ``image``): a flag
    beats it field by field, ``--task-kind bash`` turns it off, and an image it names must pass
    the operator's allowlist (:mod:`._image_policy`) unless ``--task-image`` replaces it.

    Raises ``ScheduleRenderError`` for a setting that cannot be honoured: a setting without a
    kind that uses it, a kubernetes task without a namespace, a tag-only image, an image the
    operator has not listed.
    """
    preset = getattr(args, "task_runner", None)
    if preset is not None and declared is None:
        return preset  # type: ignore[no-any-return]
    flag_kind = getattr(args, "task_kind", None)
    given = [flag for dest, flag in _FLAGS if getattr(args, dest, None) not in (None, [], ())]
    where = f"builds[{_clip(str(build_id))}] taskRunner" if declared is not None else ""
    if declared is not None and flag_kind == "bash":
        return None  # the flag turns the contract's runner off
    kind = flag_kind or (declared or {}).get("kind") or "bash"
    from_flag = bool(flag_kind) or declared is None
    kind_label = "--task-kind" if from_flag else f"{where}.kind"
    if kind == "bash":
        if declared is not None:
            for field_name in ("image", "release"):
                if declared.get(field_name):
                    _refuse(
                        f"{where}.{field_name} only applies with kind container or kubernetes; "
                        "the default bash task runs fluid on the Airflow worker"
                    )
            return None
        if given:
            _refuse(
                f"{', '.join(given)} only apply with --task-kind container or kubernetes; "
                "the default bash task runs fluid on the Airflow worker"
            )
        return None
    if kind not in TASK_KINDS:
        _refuse(f"{kind_label} {_shown(kind)} is not one of {', '.join(TASK_KINDS)}")
    if kind == "container" and declared is None:
        wrong = [f for f in _KUBERNETES_ONLY if f in given]
        if wrong:
            _refuse(f"{', '.join(wrong)} only apply with --task-kind kubernetes")
    flag_image = getattr(args, "task_image", None)
    image = flag_image or (declared or {}).get("image")
    image_label = "--task-image" if flag_image or declared is None else f"{where}.image"
    if not image:
        if from_flag:
            _refuse(
                f"--task-kind {kind} needs --task-image <name>@sha256:<64 hex digest> "
                "(the image that holds the checkout and fluid)"
            )
        _refuse(
            f"{where}.kind {kind} needs an image: set {where}.image or pass --task-image "
            "<name>@sha256:<64 hex digest> (the image that holds the checkout and fluid)"
        )
    if not isinstance(image, str) or len(image) > _MAX_IMAGE or not _IMAGE_RE.fullmatch(image):
        _refuse(
            f"{image_label} {_shown(image)} must be pinned by digest: "
            "name@sha256:<64 lowercase hex>. "
            "A tag moves; resolve it with `docker buildx imagetools inspect <image:tag>`"
        )
    if not flag_image and declared is not None:
        from fluid_build.schedulers.airflow import _image_policy

        reason = _image_policy.check_image(str(image))
        if reason is not None:
            _refuse_image(f"{where}.image is refused: {reason}")
    namespace = secret = service_account = None
    if kind == "kubernetes":
        namespace = getattr(args, "task_namespace", None)
        if not namespace:
            _refuse(f"{kind_label} kubernetes needs --task-namespace <namespace>")
        namespace = _dns(namespace, "--task-namespace", label=True)
        if getattr(args, "task_secret", None):
            secret = _dns(args.task_secret, "--task-secret", label=False)
        if getattr(args, "task_service_account", None):
            service_account = _dns(args.task_service_account, "--task-service-account", label=False)
    verify = getattr(args, "task_verify_release", None)
    verify_path = _path(verify, "--task-verify-release") if verify else None
    flag_release = getattr(args, "task_release", None)
    release_raw = flag_release if flag_release is not None else (declared or {}).get("release")
    release_label = "--task-release" if flag_release is not None else f"{where}.release"
    release = _path(release_raw, release_label) if release_raw is not None else None
    if release and verify_path and release != verify_path:
        _refuse(
            f"{release_label} {release} and --task-verify-release {verify_path} name two "
            "different folders: a release is verified where it is applied from. Drop "
            "--task-verify-release, or name the release's folder"
        )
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
        verify_release=None if release else verify_path,
        release=release,
        release_source=(
            ("--task-release" if flag_release is not None else "taskRunner.release")
            if release
            else None
        ),
        run_as_user=run_as_user,
    )


#: The ``taskRunner`` fields a contract may carry. The rest of a runner (namespace, Secret,
#: service account, user, variable names) chooses which cluster object the task gets its
#: credentials from: the operator's, so they stay ``--task-*`` flags.
_CONTRACT_FIELDS = ("kind", "image", "release")


@dataclass(frozen=True)
class TaskPlan:
    """Which :class:`TaskRunner` each build's task gets: the flags', then each contract block's.

    ``default`` is what the flags alone name (``None``: the bash task), for a build that
    declares no block. ``by_build`` holds the runner of each build that declares one, ``None``
    where the merged result is bash.
    """

    default: Optional[TaskRunner] = None
    by_build: Mapping[str, Optional[TaskRunner]] = field(default_factory=dict)
    #: Builds whose block names a container or pod, for the refusal messages.
    declared: Tuple[str, ...] = ()

    def runner_for(self, build_id: str) -> Optional[TaskRunner]:
        return self.by_build[build_id] if build_id in self.by_build else self.default

    def runners(self) -> List[TaskRunner]:
        """Every distinct runner of the plan, in build order, the default first."""
        out: List[TaskRunner] = []
        for runner in (self.default, *self.by_build.values()):
            if runner is not None and runner not in out:
                out.append(runner)
        return out

    @property
    def active(self) -> bool:
        return bool(self.runners())

    def describe(self) -> str:
        """What names the runner, for a refusal: the flag, the contract field, or both."""
        parts = []
        if self.default is not None:
            parts.append(f"--task-kind {self.default.kind}")
        if self.declared:
            parts.append(
                "builds[].execution.orchestration.airflow.taskRunner (build "
                + _names(self.declared)
                + ")"
            )
        return " and ".join(parts) or "a task runner"


def declared_task_runners(contract: Any) -> Dict[str, Dict[str, Any]]:
    """The ``taskRunner`` block of each build that declares one: ``{build id: block}``.

    Raises ``ScheduleRenderError`` for a block that is not a mapping of ``kind`` and ``image``,
    and for one in the top-level ``orchestration.airflow``, where it has no build to belong to.
    """
    if not isinstance(contract, Mapping):
        return {}
    top = contract.get("orchestration")
    top_airflow = top.get("airflow") if isinstance(top, Mapping) else None
    if isinstance(top_airflow, Mapping) and "taskRunner" in top_airflow:
        from fluid_build.util.airflow_task_flags import MISPLACED_TASK_RUNNER

        _refuse(MISPLACED_TASK_RUNNER)
    out: Dict[str, Dict[str, Any]] = {}
    builds = contract.get("builds")
    for build in builds if isinstance(builds, list) else []:
        if not isinstance(build, Mapping):
            continue
        execution = build.get("execution")
        orchestration = execution.get("orchestration") if isinstance(execution, Mapping) else None
        airflow = orchestration.get("airflow") if isinstance(orchestration, Mapping) else None
        if not isinstance(airflow, Mapping) or "taskRunner" not in airflow:
            continue
        build_id = str(build.get("id"))
        where = f"builds[{_clip(build_id)}] taskRunner"
        block = airflow["taskRunner"]
        if not isinstance(block, Mapping):
            _refuse(f"{where} must be a mapping of kind, image and release")
        extra = sorted(str(k) for k in block if k not in _CONTRACT_FIELDS)
        if extra:
            _refuse(
                f"{where} holds {_names(extra)}: only kind, image and release "
                "come from the contract; the namespace, Secret, service account, user and "
                "variable names are --task-* flags"
            )
        # As the schema reads it: a kind present is one of the three, whatever its value
        # (``""`` or ``0`` is not the default bash), and an image is a string.
        if "kind" in block and not (isinstance(block["kind"], str) and block["kind"] in TASK_KINDS):
            _refuse(f"{where}.kind {_shown(block['kind'])} is not one of {', '.join(TASK_KINDS)}")
        if "image" in block and not isinstance(block["image"], str):
            _refuse(f"{where}.image must be a string, not {_shown(block['image'])}")
        if "release" in block and not isinstance(block["release"], str):
            _refuse(f"{where}.release must be a string, not {_shown(block['release'])}")
        out[build_id] = dict(block)
    return out


#: The flags only a container or a pod uses. The verify task, the variable names, the user and the
#: pod's objects belong to the runner's tasks: a build that stays a bash task on the worker runs
#: its checkout, so none of them may be given while one does.
_RUNNER_ONLY = (
    "--task-verify-release",
    "--task-release",
    "--task-env",
    "--task-run-as-user",
    "--task-namespace",
    "--task-secret",
    "--task-service-account",
)

_NEEDS_A_KIND = (
    "only apply with --task-kind container or kubernetes, or a build's taskRunner block; "
    "the default bash task runs fluid on the Airflow worker"
)


def task_plan_from_args(
    args: Any,
    contract: Any,
    *,
    engine: Optional[str] = None,
    env: Optional[str] = None,
    emits_schedule: bool = True,
) -> TaskPlan:
    """The plan for ``contract`` (the merged overlay) under the ``--task-*`` flags.

    The one place that refuses a setting, for ``fluid generate schedule`` and ``fluid generate
    artifacts`` alike, before either writes or clears anything. A flag beats the contract, which
    beats the default (bash); every refusal of :func:`task_runner_from_args` applies to the merged
    result of each build. Then, against the DAGs the contract makes (``engine`` is the scheduler,
    ``env`` the overlay env the DAGs are for; ``emits_schedule=False`` for an emit set with no
    schedule, where ``contract`` may be ``None``):

    * a ``--task-*`` flag that no runner of a scheduled build uses is refused;
    * so is a runner (a kind flag, or a contract block) that no schedule can run: another
      scheduler, hand-declared tasks, nothing scheduled, or no schedule in the emit set;
    * a block on a build that has no task is refused, and so are two runners in one DAG file;
    * a flag only a container or a pod uses is refused while a scheduled build would stay a bash
      task, which the refusal names.
    """
    flag_kind = getattr(args, "task_kind", None)
    if not hasattr(args, "task_kind") and getattr(args, "task_runner", None) is not None:
        return TaskPlan(default=args.task_runner)
    blocks = declared_task_runners(contract) if emits_schedule else {}
    # A build with no block of its own gets what the flags alone name; with no kind flag that is
    # the bash task, and the flags may complete a block's image or namespace instead.
    builds = contract.get("builds") if isinstance(contract, Mapping) else None
    ids = {str(b.get("id")) for b in builds or [] if isinstance(b, Mapping)}
    default = None
    if flag_kind and (not blocks or ids - set(blocks)):
        default = task_runner_from_args(args)
    by_build: Dict[str, Optional[TaskRunner]] = {}
    declared: List[str] = []
    for build_id, block in blocks.items():
        runner = task_runner_from_args(args, declared=block, build_id=build_id)
        by_build[build_id] = runner
        if runner is not None:
            declared.append(build_id)
    plan = TaskPlan(default=default, by_build=by_build, declared=tuple(declared))
    given = [flag for dest, flag in _FLAGS if getattr(args, dest, None) not in (None, [], ())]
    if not plan.active:
        if given:
            task_runner_from_args(args)  # the classic refusal, with its own wording
            _refuse(f"{', '.join(given)} {_NEEDS_A_KIND}")
        return plan
    if not emits_schedule:
        _refuse_code(
            TASK_FLAGS_WITHOUT_SCHEDULE,
            f"{plan.describe()} shapes the schedule DAGs, and --emit does not include "
            "schedule: add schedule to --emit, or drop the --task-* flags",
        )
    _check_against_dags(plan, contract, given, engine=engine, env=env)
    if not any(r.kind == "kubernetes" for r in plan.runners()):
        wrong = [f for f in given if f in _KUBERNETES_ONLY]
        if wrong:
            _refuse(f"{', '.join(wrong)} only apply with --task-kind kubernetes")
    return plan


def _check_against_dags(
    plan: TaskPlan,
    contract: Any,
    given: Sequence[str],
    *,
    engine: Optional[str],
    env: Optional[str],
) -> None:
    from fluid_build.schedulers.airflow import fluid_apply

    doc: Dict[str, Any] = dict(contract) if isinstance(contract, Mapping) else {}
    if not fluid_apply.uses_fluid_apply_dags(doc, engine=engine):
        _refuse_no_apply_dags(plan, doc, engine)
    try:
        dags = fluid_apply.scheduled_dags(doc, env=env or None)
    except fluid_apply.ScheduleRenderError:
        return  # the render that follows says what is wrong with the schedule itself
    scheduled = {t.build_id for dag in dags for t in dag.tasks}
    idle = [b for b in plan.declared if b not in scheduled]
    if idle:
        _refuse(
            f"builds[{_names(idle)}] declares a taskRunner, and no task of a DAG runs it "
            "(the build has no schedule trigger, or runs outside forge-cli): drop the block"
        )
    stays_bash: List[str] = []
    for dag in dags:
        runners: List[TaskRunner] = []
        for task in dag.tasks:
            runner = plan.runner_for(task.build_id)
            if runner is None:
                label = task.build_id or dag.key
                if label not in stays_bash:
                    stays_bash.append(label)
            elif runner not in runners:
                runners.append(runner)
        if len(runners) > 1:
            _refuse(
                f"builds {_names([t.build_id or dag.key for t in dag.tasks])} are tasks of one "
                "DAG and name different task runners: one DAG file holds one image, so give them "
                "one runner (or let a build with its own image have its own schedule)"
            )
    _refuse_a_release_for_a_checkout_task(plan, dags)
    _refuse_a_checkout_build_in_a_release_dag(plan, dags)
    only = [f for f in given if f in _RUNNER_ONLY]
    if only and stays_bash:
        _refuse(
            f"{', '.join(only)} {'applies' if len(only) == 1 else 'apply'} to the tasks that run "
            f"in the image, and {_names(stays_bash)} would stay "
            f"{'a bash task' if len(stays_bash) == 1 else 'bash tasks'} on the Airflow worker: "
            "give every scheduled build a runner (a taskRunner block, or --task-kind), or drop "
            "the flags"
        )


def release_needs_the_checkout(dag: Any, build_id: str) -> str:
    """The refusal of a release for a keepalive or maintenance task, which needs the checkout."""
    if dag.maintains is not None:
        what = f"the maintenance of table {_clip(str(dag.maintains))}"
        mode = "--mode maintain"
        if build_id:
            what += f" (build {_clip(build_id)})"
    else:
        what = f"the keepalive of build {_clip(build_id)}"
        mode = "--mode reconcile"
    return (
        f"{what} runs `fluid apply {mode}`, which needs the project checkout that a sealed "
        "release does not hold, and its task runner names a release (taskRunner.release or "
        "--task-release): drop the release, or run the build without it"
    )


def _refuse_a_release_for_a_checkout_task(plan: TaskPlan, dags: Sequence[Any]) -> None:
    for dag in dags:
        if not (dag.keepalive or dag.maintains is not None):
            continue
        for task in dag.tasks:
            runner = plan.runner_for(task.build_id)
            if runner is not None and runner.release:
                _refuse(release_needs_the_checkout(dag, task.build_id))


def _refuse_a_checkout_build_in_a_release_dag(plan: TaskPlan, dags: Sequence[Any]) -> None:
    """One DAG runs its builds from one place: when a build of it applies a sealed release, a
    build that runs in the worker's checkout would share the DAG with it, and the release's
    verify task would gate a build that is not from the release."""
    for dag in dags:
        runners = [plan.runner_for(t.build_id) for t in dag.tasks]
        if not any(r is not None and r.release for r in runners):
            continue
        outside = [
            t.build_id or dag.key
            for t, r in zip(dag.tasks, runners, strict=True)
            if r is None or not r.release
        ]
        if outside:
            _refuse_code(
                TASK_RELEASE_WITH_CHECKOUT_BUILD,
                f"a build of this DAG applies a sealed release (taskRunner.release or "
                f"--task-release), and build {_names(outside)} would run from the Airflow "
                "worker's checkout or from another image in the same DAG: every build of a DAG "
                "that applies a release must run in the same runner with the same release. "
                "Give those builds the same taskRunner block, or drop the release",
            )


def _refuse_no_apply_dags(plan: TaskPlan, contract: Dict[str, Any], engine: Optional[str]) -> Any:
    """A runner is named, and the schedule is not the Airflow ``fluid apply`` DAGs."""
    from fluid_build.schedulers.airflow import fluid_apply

    explicit = fluid_apply.has_explicit_tasks(contract)
    why = (
        "hand-declared in orchestration.tasks"
        if explicit
        else f"rendered for {engine or 'no scheduler'}"
    )
    if plan.declared:
        _refuse_code(
            TASK_KIND_NOT_SUPPORTED,
            f"{plan.describe()} sets how the Airflow fluid apply DAGs run their builds; this "
            f"contract's schedule is {why}. Drop the taskRunner block, pass --task-kind bash, or "
            "use --scheduler airflow with no orchestration.tasks",
        )
    from fluid_build.schedulers import has_scheduler

    keepalive = (engine or fluid_apply.DEFAULT_ENGINE) == fluid_apply.DEFAULT_ENGINE
    if (
        not explicit
        and fluid_apply.runs_only_outside_schedulers(contract, keepalive=keepalive)
        and (not engine or has_scheduler(engine))
    ):
        _refuse_code(
            TASK_KIND_NOTHING_TO_SCHEDULE,
            f"{plan.describe()} shapes the fluid apply DAGs, and no build here needs one "
            "(every build runs outside forge-cli, as a stream fluid apply keeps running, or "
            "continuously): drop the --task-* flags and the taskRunner blocks",
        )
    return _refuse_code(
        TASK_KIND_NOT_SUPPORTED,
        f"{plan.describe()} sets how the Airflow fluid apply DAGs run their builds; this "
        f"contract's schedule is {why}. Drop the --task-* flags, or use --scheduler airflow "
        "with no orchestration.tasks",
    )


def verify_command(constant: str = "TASK_VERIFY_RELEASE") -> str:
    """The source of the verify task's argument list; ``constant`` holds the release's path."""
    return f'["runs", "verify-release", {constant}]'


def apply_command(
    args: Sequence[str],
    build_expr: str,
    *,
    ensure_tofu: bool,
    expose_expr: Optional[str] = None,
    release: bool = False,
) -> str:
    """The source of a build task's argument list.

    ``args`` is the mode part (``--mode amend-and-build``, :data:`KEEPALIVE_APPLY_ARGS`, ...);
    ``build_expr`` is the Python expression of the ``--build-id`` value, or ``""`` for none;
    ``expose_expr`` that of ``--expose-id`` (a maintenance task). With ``release`` the task
    applies the sealed release at ``TASK_RELEASE`` instead of the contract in the checkout.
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
    source = "TASK_RELEASE" if release else "TASK_CONTRACT"
    return f'["apply", {source}, *TASK_ENV_ARGS, ' + ", ".join(words) + "]"


__all__ = [
    "DEFAULT_PROJECT_DIR",
    "TASK_KINDS",
    "IMAGE_NOT_ALLOWED",
    "TASK_FLAGS_WITHOUT_SCHEDULE",
    "TASK_KIND_NOTHING_TO_SCHEDULE",
    "TASK_KIND_NOT_SUPPORTED",
    "TaskPlan",
    "TaskRunner",
    "add_task_flags",
    "declared_task_runners",
    "apply_command",
    "pod_name_for",
    "task_plan_from_args",
    "task_runner_from_args",
    "verify_command",
]
