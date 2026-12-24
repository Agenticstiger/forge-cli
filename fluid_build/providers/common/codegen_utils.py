# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""
Shared utilities for code generation across all providers.

Common functions for DAG/pipeline generation to reduce code duplication
and ensure consistent behavior across AWS, GCP, and Snowflake providers.
"""

import json
import keyword
import logging
import re
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any, Callable, Dict, Iterable, List, Mapping, Set, Tuple


def sanitize_identifier(name: str) -> str:
    """
    Sanitize a name to be a valid Python identifier.

    Replaces non-alphanumeric characters with underscores and removes
    leading digits. Used for every place a (potentially untrusted)
    contract value becomes a *Python variable name* in generated source —
    a hyphen/quote/newline in a ``taskId`` would otherwise produce a
    ``SyntaxError`` at best and arbitrary code at worst. The mapping is
    deterministic so a task definition (``<id> = Operator(...)``) and the
    dependency wiring (``<id> >> <other>``) resolve to the same variable.

    Args:
        name: Original name

    Returns:
        Valid Python identifier
    """
    # Replace non-alphanumeric with underscores
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", str(name))

    # Remove leading digits
    sanitized = re.sub(r"^[0-9]+", "", sanitized)

    # Ensure not empty
    if not sanitized:
        sanitized = "unnamed"

    # A sanitised value can land on a Python keyword (a taskId of ``class``
    # / ``import`` would emit ``class = PythonOperator(...)`` → SyntaxError in
    # the generated DAG). Suffix an underscore so the result is always a
    # *non-keyword* legal identifier (``class`` → ``class_``).
    if keyword.iskeyword(sanitized):
        sanitized += "_"

    # NOTE: this mapping is NOT injective — two distinct raw ids (``a-b``
    # and ``a.b``) collapse to the same identifier. Callers must make it
    # unique themselves.
    #
    # Two ids that differ only in punctuation still emit two assignments to one
    # variable, and the second silently replaces the first. Callers that emit a
    # variable per task use ``unique_task_identifiers`` (sanitize, then suffix
    # on collision) instead of calling this per task.
    return sanitized


def task_identifier(name: Any) -> str:
    """Python identifier for a *contract-supplied* task / flow / op id.

    :func:`sanitize_identifier` strips a leading digit, so ``2024_run`` and
    ``9999_run`` both collapse to ``_run`` — two declared tasks landing on one
    generated ``def``, with the second silently overwriting the first. That is
    fine for generator-owned names, but contract ids are arbitrary, so prefix
    instead of stripping: distinct ids stay distinct.

    A name that comes out starting with two underscores gets the same prefix: a
    task called ``__name__`` or ``__file__`` (or ``..name..``, which cleans to
    the same) would otherwise rebind a module attribute that Python or the
    generated file itself reads.

    Everything else (keyword guard, empty guard, non-identifier characters) is
    still :func:`sanitize_identifier`'s job — this only changes the
    leading-digit and leading-double-underscore cases.
    """
    raw = str(name or "")
    if raw[:1].isdigit():
        raw = f"task_{raw}"
    cleaned = sanitize_identifier(raw)
    if cleaned.startswith("__"):
        cleaned = f"task_{cleaned}"
    return cleaned


def unique_task_identifiers(
    tasks: List[Dict[str, Any]],
    reserved: Iterable[str] = (),
    identifier: Callable[[Any], str] = sanitize_identifier,
    derived_suffixes: Iterable[str] = (),
    label: str = "airflow",
) -> Dict[str, str]:
    """Map each raw ``taskId`` to a Python variable name unique within one DAG.

    :func:`sanitize_identifier` is not injective (``a-b`` and ``a.b`` both
    become ``a_b``), so two tasks that differ only in punctuation used to emit
    two assignments to one variable: the second overwrote the first and a
    declared task vanished from the DAG with no error. Sanitise, then suffix on
    collision.

    ``reserved`` seeds the used set with the names the emitted module already
    binds (``dag``, ``default_args``, the imported operator classes, ...), so a
    ``taskId`` of ``dag`` cannot rebind one of them: the DAG would otherwise
    break at task run time, not at import. Two tasks with the same raw id get
    one identifier; a warning says so.

    ``identifier`` turns a raw id into the name a collision suffix is added to
    (:func:`task_identifier` keeps ids apart that differ only in leading
    digits). Each of ``derived_suffixes`` names a second variable the file binds
    for every task (``("_result",)`` for ``<name>_result``): it is held back
    alongside the name, so a task called ``x_result`` cannot meet the result of
    ``x``. ``label`` names the generator in the warning.
    """
    identifiers: Dict[str, str] = {}
    used = set(reserved)
    suffixes = tuple(derived_suffixes)
    log = logging.getLogger(__name__)
    for task in tasks:
        raw = task.get("taskId") or ""
        if raw in identifiers:
            log.warning(
                "%s: duplicate taskId %r, the repeats share one name; taskIds must be unique",
                label,
                raw,
            )
            continue
        base = identifier(raw)
        candidate, suffix = base, 2
        while candidate in used or any(f"{candidate}{s}" in used for s in suffixes):
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        used.update(f"{candidate}{s}" for s in suffixes)
        identifiers[raw] = candidate
    return identifiers


#: Builtins a generated file reads. A task called ``len`` is a function of the file, so a later
#: ``len(rows)`` in another task would call it.
BUILTINS_READ = frozenset(
    {
        "Exception",
        "NotImplementedError",
        "RuntimeError",
        "len",
        "map",
        "print",
        "repr",
        "set",
        "sorted",
        "str",
    }
)


def unique_job_name(contract_id: Any, reserved: Iterable[str]) -> str:
    """The name of the job a generated file defines for the contract itself: valid, and kept apart
    from ``reserved`` (what the file binds), as is ``<name>_schedule``. An id of
    ``ScheduleDefinition`` or ``bigquery`` rebound the import that a later line reads."""
    raw = str(contract_id)
    names = unique_task_identifiers(
        [{"taskId": raw}], reserved, task_identifier, ("_schedule",), "dagster"
    )
    return names[raw]


def py_str_literal(value: Any) -> str:
    """Return a safe Python **string-literal** for ``value`` for embedding
    into generated source code.

    Every value that originates from a (potentially untrusted)
    ``contract.fluid.yaml`` and gets interpolated into generated Python —
    DAG files, pipeline scripts, operator kwargs — MUST route through here
    instead of being wrapped in hand-written quotes (``'{value}'`` /
    ``\"\"\"{value}\"\"\"``).

    ``repr()`` of a ``str`` is a fully-escaped Python literal: it picks a
    safe quote style and escapes embedded quotes, triple-quotes, newlines
    and backslashes, so a contract value such as
    ``SELECT 1\"\"\"\\nimport os; os.system('…')\\nx=\"\"\"`` cannot break
    out of the literal and inject a top-level statement that Airflow would
    execute when it parses the generated DAG. ``None`` becomes an empty
    string; non-strings are coerced with ``str()`` so a malicious non-string
    value can't slip a raw object repr into the source.

    Borrowed-not-built (/borrow-before-build): ``repr()`` is the canonical
    stdlib primitive for emitting a Python literal (``ast.unparse`` is for
    whole-tree codegen, overkill here). This centralises the pattern already
    used by ``schedulers/airflow``'s generic-task path — the same way SQL
    string literals are centralised through ``providers/_sql_safety.py``.
    """
    return repr("" if value is None else str(value))


def first_set(task_id: Any, action: Any, what: str, *values: Any, where: str) -> Any:
    """The first of ``values`` that is set, or a refusal.
    ``where`` tells the user where to set ``what``."""
    for value in values:
        if value not in (None, "", [], {}):
            return value
    raise ValueError(
        f"task {task_id!r} ({action}): {what} is not set. Set it in {where}; "
        "the renderer does not invent one."
    )


#: What a GCP action creates, by service and operation: the param that names it.
_NAMED_BY = {
    ("bigquery", "create_dataset"): "dataset_id",
    ("gcs", "create_bucket"): "bucket",
    ("gcs", "ensure_bucket"): "bucket",
    ("storage", "create_bucket"): "bucket",
    ("storage", "ensure_bucket"): "bucket",
    ("pubsub", "create_topic"): "topic",
}


def require_gcp_name(task_id: Any, action: str, params: Dict[str, Any]) -> None:
    """Refuse a task that creates a dataset, a bucket or a topic without its name."""
    param = _NAMED_BY.get(tuple(action.split(".")[1:3]))
    if param:
        first_set(task_id, action, f"params.{param}", params.get(param), where="the task's params")


#: Every control character and Unicode line separator. Python ends a comment
#: (and a physical line) at LF, CR LF or a bare CR; the rest are kept out of
#: generated source too, since a NUL makes the file unparseable.
_CONTROL_OR_LINE_BREAK = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")


#: An encoding declaration (PEP 263): ``coding:`` or ``coding=`` in a comment on the first
#: or second line of a file names the codec the interpreter decodes the whole file with.
_CODING_COOKIE = re.compile(r"coding(?=[:=])")


def py_comment_text(value: Any) -> str:
    """Return ``value`` as one line of text for a ``#`` comment in generated source.

    A comment ends at a CR as well as at an LF, so a value holding either would
    end the comment and start a statement that runs when the file is imported.
    datamodel-code-generator's comment escaping handled LF but not CR
    (CVE-2026-54621). Every control character and line separator becomes a
    space here; anything else is kept as written, so ``orders`` stays ``orders``.

    A ``coding:`` or ``coding=`` is spelled ``coding :`` or ``coding =``: on line 1 or 2 of a
    file it declares the encoding the whole file is decoded with, and a value that chooses UTF-7
    can carry a quote or a newline past every other escape as plain ASCII. Generated files
    keep contract text off those two lines as well; this keeps a value harmless wherever it lands.
    """
    text = _CONTROL_OR_LINE_BREAK.sub(" ", "" if value is None else str(value))
    return _CODING_COOKIE.sub("coding ", text)


def unique_identifiers(names: Iterable[Any]) -> List[str]:
    """One distinct Python identifier per name, in order.

    Each name goes through :func:`sanitize_identifier`, which is not
    injective, and a collision takes a ``_2``, ``_3``... suffix, as
    :func:`unique_task_identifiers` does for task ids. Stages named ``a-b``
    and ``a.b`` become ``stage_a_b`` and ``stage_a_b_2``, so neither generated
    function replaces the other.
    """
    used: set = set()
    identifiers: List[str] = []
    for name in names:
        base = sanitize_identifier(name)
        candidate, suffix = base, 2
        while candidate in used:
            candidate = f"{base}_{suffix}"
            suffix += 1
        used.add(candidate)
        identifiers.append(candidate)
    return identifiers


def convert_schedule_to_cron(schedule: str) -> str:
    """
    Convert FLUID schedule notation to cron expression.

    Handles special keywords and passes through valid cron expressions.

    Args:
        schedule: FLUID schedule string (@hourly, @daily, cron expression)

    Returns:
        Cron expression (5 fields: minute hour day month weekday)
    """
    schedule_lower = schedule.lower().strip()

    # Handle special keywords. Both spellings are accepted: the ``@``-prefixed
    # cron nickname, and the bare word. Several provider emitters carried local
    # forks that only knew the bare form, so dropping it when they were
    # consolidated onto this helper would silently turn ``weekly`` into the
    # daily-at-02:00 default -- the exact failure the consolidation was meant
    # to remove.
    keyword_map = {
        "@hourly": "0 * * * *",
        "@daily": "0 0 * * *",
        "@weekly": "0 0 * * 0",
        "@monthly": "0 0 1 * *",
        "@yearly": "0 0 1 1 *",
        "@annually": "0 0 1 1 *",
    }
    keyword_map.update({k.lstrip("@"): v for k, v in list(keyword_map.items())})

    if schedule_lower in keyword_map:
        return keyword_map[schedule_lower]

    # Pass through cron expressions (5+ fields)
    if schedule.count(" ") >= 4:
        return schedule

    # Default to daily at 2 AM
    return "0 2 * * *"


def convert_schedule_to_airflow(schedule: str) -> str:
    """
    Convert FLUID schedule to an Airflow ``schedule`` value.

    Airflow accepts both cron and special keywords like @daily.

    Args:
        schedule: FLUID schedule string

    Returns:
        Airflow ``schedule`` value (``DAG(schedule=...)``)
    """
    schedule_lower = schedule.lower().strip()

    # Airflow native keywords, with or without the ``@`` (the AWS generator
    # accepted the bare words; they must not fall through to the daily default).
    bare = schedule_lower.lstrip("@")
    if bare == "annually":
        bare = "yearly"
    if bare in ("hourly", "daily", "weekly", "monthly", "yearly", "once"):
        return f"@{bare}"

    # Pass through cron expressions
    if schedule.count(" ") >= 4:
        return schedule

    # Default to daily
    return "@daily"


# ── Generated DAGs run on Airflow 2.7+ and 3.x ─────────────────────────────
#
# Airflow 3 removed ``DAG(schedule_interval=...)`` and ``airflow.utils.dates.days_ago``,
# moved the core operators and sensors to apache-airflow-providers-standard, and
# exports ``DAG`` from ``airflow.sdk``. A generated DAG therefore passes
# ``schedule=`` (Airflow 2.4+), a fixed timezone-aware ``start_date`` with
# ``catchup=False``, and imports each name from its Airflow 3 home first, falling
# back to the Airflow 2 core path: the same shape schedulers/airflow/fluid_apply.py
# already emits. The import paths are Airflow's own deprecation map
# (airflow-core/src/airflow/operators/__init__.py and sensors/__init__.py at 3.2.2).
_AIRFLOW_STANDARD_MODULES = {
    "BashOperator": "operators.bash",
    "PythonOperator": "operators.python",
    "ExternalTaskSensor": "sensors.external_task",
}


def airflow_dag_import(indent: str = "") -> str:
    """``DAG`` from ``airflow.sdk`` on Airflow 3, from ``airflow`` on Airflow 2."""
    return (
        f"{indent}try:  # Airflow 3\n"
        f"{indent}    from airflow.sdk import DAG\n"
        f"{indent}except ImportError:  # Airflow 2.x\n"
        f"{indent}    from airflow import DAG\n"
    )


def airflow_standard_import(name: str, indent: str = "") -> str:
    """``name`` from apache-airflow-providers-standard (Airflow 3, or Airflow 2 with the
    provider installed), else from Airflow 2's core module."""
    module = _AIRFLOW_STANDARD_MODULES[name]
    return (
        f"{indent}try:  # Airflow 3, or Airflow 2 with apache-airflow-providers-standard\n"
        f"{indent}    from airflow.providers.standard.{module} import {name}\n"
        f"{indent}except ImportError:  # Airflow 2.x core\n"
        f"{indent}    from airflow.{module} import {name}\n"
    )


def json_literal(value: Any) -> str:
    """Emit ``value`` as a Python *string literal* holding its JSON encoding.

    Generated code wraps this in ``json.loads(...)`` to rebuild the mapping at
    import time. Splicing ``json.dumps(value)`` straight into generated source
    is wrong twice over: JSON ``true``/``false``/``null`` are not Python names,
    so a boolean in the mapping makes the generated file raise ``NameError``;
    and the raw text is an *expression*, so a crafted string inside the mapping
    can inject code.

    ``default=str`` keeps a YAML-parsed date from raising ``TypeError`` at
    generation time. Keys are coerced before the dump because ``sort_keys=True``
    compares keys directly, and a contract whose ``params`` mixes integer and
    string keys (YAML permits both) would otherwise raise ``TypeError: '<' not
    supported between instances of 'int' and 'str'``.

    The coercion deliberately mirrors ``json.dumps``' own key handling rather
    than calling ``str()``: ``str(True)`` is ``"True"`` but JSON spells it
    ``"true"``. PyYAML implements YAML 1.1, where bare ``on:``/``off:``/
    ``yes:``/``no:``/``~:`` keys parse to ``bool``/``None`` — ordinary contract
    YAML, not a crafted input — so a naive ``str()`` would silently rename
    those keys in the generated output.
    """
    return py_str_literal(json.dumps(_stringify_keys(value), sort_keys=True, default=str))


def _json_key(key: Any) -> str:
    """Coerce one mapping key exactly as ``json.dumps`` would.

    Order matters: ``bool`` is a subclass of ``int``, so it has to be tested
    first or ``True`` renders as ``"1"``.
    """
    if isinstance(key, str):
        return key
    if isinstance(key, bool):
        return "true" if key else "false"
    if key is None:
        return "null"
    if isinstance(key, (int, float)):
        return json.dumps(key)
    return str(key)


def _stringify_keys(value: Any) -> Any:
    """Recursively coerce mapping keys to ``str`` so ``sort_keys`` cannot raise."""
    if isinstance(value, dict):
        return {_json_key(k): _stringify_keys(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_stringify_keys(v) for v in value]
    return value


def escape_for_docstring(value: Any) -> str:
    """Escape ``value`` for safe embedding inside a generated triple-quoted
    Python docstring (``\"\"\"...\"\"\"``).

    Escapes backslashes then double-quotes so the value can neither form a
    closing ``\"\"\"`` delimiter nor leave a trailing line-continuation
    backslash. Without this, a contract ``name`` containing ``\"\"\"`` followed
    by a newline and ``import os; …`` would close the generated file's header
    docstring and inject a top-level statement that Airflow runs at DAG-parse
    time. Newlines are left intact (legal inside a triple-quoted string).

    ``None`` becomes an empty string (a null contract field renders as
    blank rather than the literal text ``None``) — matching ``py_str_literal``'s
    ``None`` handling so the two codegen escapers behave consistently. This is
    the single source of truth shared by every provider's DAG-header builder
    (the snowflake provider's former local copy delegated here). A NUL becomes
    the escape ``\\x00``: Python refuses a source file that holds one.
    """
    text = "" if value is None else str(value)
    return text.replace("\\", "\\\\").replace('"', '\\"').replace("\x00", "\\x00")


def generate_file_header(contract_id: str, contract_name: str, provider: str, **kwargs: Any) -> str:
    """
    Generate standardized file header with metadata.

    Args:
        contract_id: Contract identifier
        contract_name: Human-readable contract name
        provider: Provider name (aws, gcp, snowflake)
        **kwargs: Additional metadata to include

    Returns:
        Multi-line docstring header
    """
    # Contract-derived values are escaped so they cannot terminate the
    # surrounding ``\"\"\"`` docstring and inject code (see escape_for_docstring).
    lines = [
        f"FLUID Generated Pipeline: {escape_for_docstring(contract_name)}",
        "",
        f"Contract ID: {escape_for_docstring(contract_id)}",
        f"Provider: {escape_for_docstring(provider.upper())}",
    ]

    # Add any additional metadata
    for key, value in sorted(kwargs.items()):
        if value:
            # Format key for display
            display_key = key.replace("_", " ").title()
            lines.append(f"{escape_for_docstring(display_key)}: {escape_for_docstring(value)}")

    lines.extend(
        [
            "",
            "Auto-generated by FLUID Forge - DO NOT EDIT MANUALLY",
            f"Generated: {datetime.now(dt_timezone.utc).replace(tzinfo=None).isoformat()}Z",
        ]
    )

    # Wrap in docstring
    return '"""\n' + "\n".join(lines) + '\n"""'


def escape_sql_for_python(sql: str) -> str:
    """
    Escape SQL string for safe inclusion in Python code.

    Handles quotes, backslashes, and other special characters.

    Args:
        sql: Raw SQL string

    Returns:
        Escaped SQL safe for Python string literals
    """
    # Escape backslashes first
    escaped = sql.replace("\\", "\\\\")
    # Escape double quotes
    escaped = escaped.replace('"', '\\"')
    # Escape triple quotes if present
    escaped = escaped.replace('"""', '\\"\\"\\""')
    # A CR would reach the generated value as LF (Python reads a bare CR as a
    # line end), and Python refuses a source file that holds a NUL.
    escaped = escaped.replace("\r", "\\r").replace("\x00", "\\x00")

    return escaped


#: The keys of an orchestration task that name the tasks it runs after. ``dependsOn`` is the one
#: every renderer read; ``dependencies`` is the one the schema declares
#: (``$defs.airflowTask.dependencies``), so an edge written in the schema's own spelling was dropped
#: and the DAG said "No dependencies defined".
TASK_EDGE_KEYS = ("dependsOn", "dependencies")


def _ids_under(raw: Any) -> List[str]:
    """The task ids a ``dependsOn`` or ``dependencies`` value holds: a list or tuple of them, or one
    id written without a list (ordinary YAML). Anything else holds none."""
    if isinstance(raw, str):
        return [raw] if raw else []
    if not isinstance(raw, (list, tuple)):
        return []
    return [str(dep) for dep in raw if dep is not None and str(dep) != ""]


def task_edges(task: Any) -> List[Tuple[str, str]]:
    """``(upstream task id, the key it was written under)`` for each task ``task`` runs after.

    Both :data:`TASK_EDGE_KEYS` are read, ``dependsOn`` first, in the order written, and an
    upstream named twice (in one key or both) is one edge. A task that is not a mapping, and a
    value that is not a list of ids, have none: the renderers never raised on those and still
    do not. Every renderer, planner and check that needs a task's edges reads them here, so the
    two spellings mean the same thing everywhere."""
    if not isinstance(task, Mapping):
        return []
    seen: Set[str] = set()
    edges: List[Tuple[str, str]] = []
    for key in TASK_EDGE_KEYS:
        for upstream in _ids_under(task.get(key)):
            if upstream not in seen:
                seen.add(upstream)
                edges.append((upstream, key))
    return edges


def task_upstream_ids(task: Any) -> List[str]:
    """The ids of the tasks ``task`` runs after (:func:`task_edges` without the key)."""
    return [upstream for upstream, _key in task_edges(task)]


def generate_task_dependencies_code(tasks: List[Dict[str, Any]], syntax: str = "airflow") -> str:
    """
    Generate task dependency declarations.

    Args:
        tasks: List of task specifications with 'taskId' and their edges ('dependsOn' or
            'dependencies', see :func:`task_edges`)
        syntax: Dependency syntax style ('airflow', 'dagster', 'prefect')

    Returns:
        Code declaring task dependencies
    """
    if not tasks:
        return "# No task dependencies"

    dep_code = "# Task dependencies\n"

    for task in tasks:
        task_id = task.get("taskId")
        depends_on = task_upstream_ids(task)

        if not depends_on:
            continue

        if syntax == "airflow":
            # Airflow: upstream >> downstream. These are Python *variable
            # names*, so they must be sanitised to match the identifiers the
            # task generators emit (``sanitize_identifier(taskId) = Operator``)
            # — otherwise an untrusted taskId / dependsOn entry could inject
            # code as a bare identifier, and a non-identifier id would dangle.
            safe_task = sanitize_identifier(task_id)
            safe_deps = [sanitize_identifier(dep) for dep in depends_on]
            if len(safe_deps) == 1:
                dep_code += f"{safe_deps[0]} >> {safe_task}\n"
            else:
                dep_code += f"[{', '.join(safe_deps)}] >> {safe_task}\n"

        elif syntax == "dagster":
            # Dagster: handled via op() ins parameter
            pass

        elif syntax == "prefect":
            # Prefect: implicit via execution order
            pass

    return dep_code.rstrip()


def validate_contract_for_export(contract: Dict[str, Any]) -> None:
    """
    Validate contract has required fields for code generation.

    Args:
        contract: FLUID contract

    Raises:
        ValueError: If contract is invalid
    """
    if not contract.get("orchestration"):
        raise ValueError("Contract missing 'orchestration' section")

    orchestration = contract["orchestration"]

    if not orchestration.get("tasks"):
        raise ValueError("Orchestration has no tasks")

    tasks = orchestration["tasks"]
    if not isinstance(tasks, list) or len(tasks) == 0:
        raise ValueError("Orchestration tasks must be a non-empty list")

    # Validate task IDs are unique
    task_ids = [t.get("taskId") for t in tasks]
    if len(task_ids) != len(set(task_ids)):
        raise ValueError("Duplicate task IDs found in orchestration")

    # Validate dependencies reference existing tasks
    task_id_set = set(task_ids)
    for task in tasks:
        for dep in task_upstream_ids(task):
            if dep not in task_id_set:
                raise ValueError(
                    f"Task '{task.get('taskId')}' depends on non-existent task '{dep}'"
                )


def detect_circular_dependencies(tasks: List[Dict[str, Any]]) -> List[str]:
    """
    Detect circular dependencies in task graph.

    Args:
        tasks: List of task specifications

    Returns:
        List of task IDs involved in circular dependencies (empty if none)
    """
    # Build dependency graph
    graph = {}
    for task in tasks:
        task_id = task.get("taskId")
        graph[task_id] = task_upstream_ids(task)

    # DFS to detect cycles
    visited = set()
    rec_stack = set()
    cycles = []

    def visit(node):
        if node in rec_stack:
            cycles.append(node)
            return True
        if node in visited:
            return False

        visited.add(node)
        rec_stack.add(node)

        for neighbor in graph.get(node, []):
            if visit(neighbor):
                cycles.append(node)
                return True

        rec_stack.remove(node)
        return False

    for task_id in graph:
        if task_id not in visited:
            visit(task_id)

    return list(set(cycles))


def calculate_code_metrics(code: str) -> Dict[str, Any]:
    """
    Calculate basic metrics for generated code.

    Args:
        code: Generated Python code

    Returns:
        Dictionary with metrics (lines, size, complexity estimate)
    """
    lines = code.split("\n")

    return {
        "line_count": len(lines),
        "non_empty_lines": sum(1 for line in lines if line.strip()),
        "comment_lines": sum(1 for line in lines if line.strip().startswith("#")),
        "docstring_lines": sum(1 for line in lines if '"""' in line or "'''" in line),
        "byte_size": len(code.encode("utf-8")),
        "function_count": code.count("def "),
        "class_count": code.count("class "),
    }
