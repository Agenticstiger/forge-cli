# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt tests a Databricks dbt job runs for its contract's data-quality rules.

Each check of the rules on the exposes a build writes (:func:`fluid_build.util.dq_checks.
read_rules`) becomes one singular dbt test, ``<test path>/fluid_dq/<model>/<check>.sql``, in the
copy of the dbt project the job uploads (``databricks_jobs.py``). The user's own files upload
byte for byte: dbt describes a model in one properties entry only (a second entry fails the
parse), and that entry is the user's, so the tests are files of their own rather than entries
in it.

``dbt build`` runs each test right after the model it tests, so the job's run page lists every
one by its check name (the rule id), passed, warned or failed. A test of severity ``error`` that
fails skips the models below it and fails the task, the run and ``fluid apply``.

What runs:

* ``not_null``, ``unique``, ``accepted_values`` and ``reference``: dbt's own built-in test SQL,
  called as a ``unique:`` test in YAML calls it (``adapter.dispatch('test_unique', 'dbt')``). A
  reference is dbt's ``relationships`` against the source table the project declares for the
  consumed expose (the table the model reads), found by the expose's id.
* ``regex``, ``bounds``, ``freshness``, ``schema`` and every share: forge-cli's own SQL, after
  dbt_utils' ``recency`` and ``not_null_proportion`` and dbt_expectations'
  ``expect_column_values_to_match_regex`` and ``expect_table_columns_to_match_set`` (both
  Apache-2.0). No dbt package is installed: a serverless job's ``dbt deps`` may not reach
  hub.getdbt.com (Databricks Free Edition limits outbound traffic to trusted domains), and
  nothing is merged into the user's ``packages.yml``.

Each file sets ``config(severity=..., enabled=true)``, which wins over ``dbt_project.yml``, and
the tag ``fluid_dq``. A name or value from the contract or the project reaches the file only as
an escaped Jinja string (:func:`_jinja_str`) or a validated, backtick-quoted identifier, and an
SQL literal only through ``databricks_access.string_literal``.

After a run, :func:`report` reads dbt's own result line for each test (``N of M PASS <name>``)
from the task's output for ``fluid apply`` to print.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

from ...util.binding_paths import ENV_PLACEHOLDER_RE
from ...util.contract import builds_writing_expose
from ...util.dq_checks import DqCheck, describe, has_rules, read_rules
from ..base import UnsupportedBindingError

#: The folder, below the project's first test path, that holds the generated tests.
TEST_DIR = "fluid_dq"
#: The dbt tag every generated test carries (``dbt build --select tag:fluid_dq``).
TAG = "fluid_dq"

LOG = logging.getLogger(__name__)

_SQL_OPERATORS = {">=": ">=", ">": ">", "<=": "<=", "<": "<", "==": "=", "!=": "!="}
#: The file names dbt itself reads at the top of a project, never a properties file.
_PROJECT_YAML = frozenset(
    {"dbt_project.yml", "packages.yml", "dependencies.yml", "package-lock.yml", "selectors.yml"}
)
#: dbt's own line for a finished test: ``12 of 20 PASS name``, ``FAIL 3 name``, ``WARN 1``,
#: ``ERROR name``, ``SKIP test name`` (``LogTestResult`` and ``SkippingDetails``, dbt-core), padded
#: by ``format_fancy_output_line``: a space, dots up to the printer width, then ``[STATUS]``. The
#: name must be followed by that padding, so a line about another node, which carries more words
#: (``ERROR creating sql table model s.x``, ``SKIP relation s.x``, ``PASS freshness of s.x``), is
#: never read as a test's.
_RESULT_RE = re.compile(
    r"\b\d+ of \d+ (PASS|FAIL|WARN|ERROR|SKIP)(?: (\d+))?(?: test)? ([0-9A-Za-z_]+)(?= +[.\[])"
)
_ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")


@dataclass(frozen=True)
class DqTest:
    """One generated test: the check it runs and the file that runs it."""

    check: DqCheck
    model: str
    path: str

    @property
    def name(self) -> str:
        return self.check.name


@dataclass
class CompiledTests:
    """The test files for one build's job, its tests, and every refusal."""

    files: List[Tuple[str, bytes]] = field(default_factory=list)
    tests: List[DqTest] = field(default_factory=list)
    refusals: List[UnsupportedBindingError] = field(default_factory=list)


def _refusal(kind: str, message: str, fix: str) -> UnsupportedBindingError:
    # A name from the project's own YAML (a path, a source) can hold an unpaired surrogate,
    # which a YAML escape loads and no terminal prints: the refusal spells it as that escape.
    message, fix = (
        text.encode("utf-8", "backslashreplace").decode("utf-8") for text in (message, fix)
    )
    return UnsupportedBindingError(f"databricks-job-dq-{kind}", message, (fix,))


def written_tables(build: Mapping[str, Any], builds: Sequence[Any], tables: Sequence[Any]):
    """The Databricks tables (``databricks.py::_Table``) ``build`` writes, in contract order."""
    return [
        table
        for table in tables
        if any(b is build for b in builds_writing_expose(table.exposure.get("exposeId"), builds))
    ]


def runs_rules(contract: Mapping[str, Any], tables: Sequence[Any]) -> bool:
    """Whether the build that writes ``tables`` runs contract rules as dbt tests: then a Git
    source is refused for it (:func:`compile_tests`), since no file can be added to a
    checkout."""
    exposures = [table.exposure for table in tables]
    return bool(has_rules(exposures) or _invariant_rules(contract, exposures))


def compile_tests(
    contract: Mapping[str, Any],
    build: Mapping[str, Any],
    where: str,
    tables: Sequence[Any],
    files: Optional[Sequence[Tuple[str, bytes]]],
    *,
    git: bool = False,
) -> CompiledTests:
    """The test files for the rules on ``tables`` (the Databricks tables ``build`` writes).

    ``files`` is the project as it is uploaded, ``(path, bytes)``; ``None`` when no file can
    be read (``fluid validate`` without a contract location), when only the rules themselves
    are checked. ``git``: the job runs a Git checkout, which no file can be added to.
    """
    out = CompiledTests()
    exposures = [table.exposure for table in tables]
    invariants = _invariant_rules(contract, exposures)
    if not has_rules(exposures) and not invariants:  # as runs_rules
        return out
    rules = read_rules(contract, exposures)
    for left in rules.not_checked:
        LOG.warning(
            "databricks_dq_rule_not_checked: %s expose %r: %s. No dbt test is written for it.",
            where,
            left.expose_id,
            left.message,
        )
    out.refusals.extend(_invariant_refusals(invariants, tables, where))
    monitored = _monitored(exposures)
    for refused in rules.refusals:
        if refused.rule_type == "condition":
            continue  # a declared rule about valid data: written as its own test below
        if refused.rule_type == "anomaly_detection" and refused.needs_history:
            if refused.expose_id in monitored:
                continue  # Databricks data quality monitoring runs it (databricks_quality.py)
            out.refusals.append(
                _refusal(
                    "rule",
                    f"{where} expose {refused.expose_id!r}: {refused.message}, and the expose "
                    "turns Databricks data quality monitoring off (contract.dq.monitoring."
                    "enabled: false), which would learn its bounds.",
                    "Turn the monitoring back on, check the rule with fluid test, or remove it.",
                )
            )
            continue
        out.refusals.append(
            _refusal(
                "rule", f"{where} expose {refused.expose_id!r}: {refused.message}.", refused.fix
            )
        )
    if rules.not_checked and not (rules.checks or out.refusals or invariants):
        return out  # every rule of a 0.8.0 contract is left unchecked: nothing to add
    if git:
        out.refusals.append(
            _refusal(
                "git-source",
                f"{where} runs its dbt project from Git, and the contract rules on "
                f"{_exposes(tables)} run as dbt tests in the job: forge-cli adds them to the "
                "project it uploads, and a Git checkout runs as it was committed.",
                "Point repository at the local dbt project (fluid apply uploads it).",
            )
        )
    if git or files is None or out.refusals:
        return out
    project = _Project(files)
    checked = {check.expose_id for check in rules.checks}
    checked |= {expose for rule in invariants for expose in (rule.expose, *rule.reads)}
    single = len(tables) == 1
    models = {
        _expose_key(table): _model(build, table, project, where, out.refusals, single=single)
        for table in tables
        if _expose_key(table) in checked
    }
    if any(model == _DEFERRED for model in models.values()):
        # ``fluid validate`` reads the contract before ``{{ env.* }}`` is substituted: the
        # model is named only then, and the apply, which substitutes first, writes the tests.
        return out
    folder = _test_folder(project, where, out.refusals)
    if folder is None or out.refusals:
        return out
    for check in rules.checks:
        _add_test(out, check, str(models[check.expose_id]), folder, project, where)
    taken = {check.name.casefold() for check in rules.checks}
    _add_invariants(out, invariants, models, folder, project, where, taken)
    if out.refusals:
        out.files, out.tests = [], []
    return out


#: What :func:`_model` answers for a model name that is still an ``{{ env.* }}`` placeholder.
_DEFERRED = "\0deferred"


def _expose_key(table: Any) -> str:
    """The key :func:`read_rules` gives a table's checks (``DqCheck.expose_id``)."""
    return str(table.exposure.get("exposeId") or "")


class _Project:
    """The uploaded dbt project as the tests read it: its paths, and its declared sources."""

    def __init__(self, files: Sequence[Tuple[str, bytes]]) -> None:
        self.files = files
        self.present = {rel for rel, _ in files}
        paths = _project_paths(files)
        self.name = paths["name"][0]
        self.model_paths, self.test_paths = paths["model-paths"], paths["test-paths"]
        self._sources: Optional[Dict[str, List[Tuple[str, str]]]] = None

    def singular_tests(self) -> Dict[str, str]:
        """``{test name: path}`` of the project's own singular tests: dbt names a singular
        test after its file, and a test name once per project."""
        return {
            PurePosixPath(rel).stem: rel
            for rel in sorted(self.present)
            if rel.endswith(".sql") and any(rel.startswith(f"{path}/") for path in self.test_paths)
        }

    @property
    def sources(self) -> Dict[str, List[Tuple[str, str]]]:
        if self._sources is None:
            self._sources = _declared_sources(self.files)
        return self._sources


def _monitored(exposures: Sequence[Mapping[str, Any]]) -> set:
    """The exposeIds whose tables Databricks data quality monitoring watches: it runs their
    ``anomaly_detection`` rules (learning the bounds), which a dbt test cannot."""
    from .databricks_quality import monitoring_request

    return {str(e.get("exposeId") or "") for e in exposures if monitoring_request(e)}


def _test_folder(
    project: _Project, where: str, refusals: List[UnsupportedBindingError]
) -> Optional[PurePosixPath]:
    """``<first test path>/fluid_dq``, where the generated tests go."""
    if not project.test_paths:
        refusals.append(
            _refusal(
                "test-path",
                f"{where} dbt_project.yml sets test-paths to an empty list, so dbt reads no "
                "test file and the contract rules would not run.",
                "Leave test-paths out (dbt reads tests/), or name a directory.",
            )
        )
        return None
    first = project.test_paths[0]
    try:
        first.encode("utf-8")
    except UnicodeEncodeError:  # an unpaired surrogate (a YAML escape loads one)
        refusals.append(
            _refusal(
                "test-path",
                f"{where} dbt_project.yml's first test path {first!r} holds an unpaired "
                "surrogate, which no file path can hold, and the contract rules' tests are "
                "written under it.",
                "Write the test path in plain text.",
            )
        )
        return None
    return PurePosixPath(first) / TEST_DIR


def rules_folders(files: Sequence[Tuple[str, bytes]]) -> Tuple[str, ...]:
    """Every folder of an uploaded project where dbt would run a test an earlier apply wrote:
    :func:`_test_folder` of each of its test paths, since the first one may have been another
    then, and also when the contract has no rule left."""
    folders: List[str] = []
    for entry in _project_paths(files)["test-paths"]:
        path = PurePosixPath(entry)
        if path.is_absolute() or ".." in path.parts:
            continue
        folder = str(path / TEST_DIR)
        try:
            folder.encode("utf-8")
        except UnicodeEncodeError:  # an unpaired surrogate (a YAML escape loads one)
            continue
        folders.append(folder)
    return tuple(dict.fromkeys(folders))


def _add_test(
    out: CompiledTests,
    check: DqCheck,
    model: str,
    folder: PurePosixPath,
    project: _Project,
    where: str,
) -> None:
    """The file for ``check`` into ``out``, or its refusal."""
    source = None
    if check.reference is not None:
        source = _source_for(check, project.sources, where, out.refusals)
        if source is None:
            return
    try:
        text = render(check, model, source)
    except ValueError:
        out.refusals.append(
            _refusal(
                "column",
                f"{where} rule {check.rule_id!r} on expose {check.expose_id!r} reads a "
                "column whose name is not a plain identifier (letters, digits and _), and "
                "the tests name columns only that way.",
                "Rename the column in the contract and the model.",
            )
        )
        return
    path = str(folder / model / f"{check.name}.sql")
    taken = project.singular_tests().get(check.name)
    if taken is not None and taken != path:
        out.refusals.append(
            _refusal(
                "name",
                f"{where} the test of rule {check.rule_id!r} is named {check.name!r}, and the "
                f"dbt project's own test {taken} has that name: dbt names a test once per "
                "project, so the whole job would fail to parse.",
                "Rename the rule id, or the project's test.",
            )
        )
        return
    if path in project.present:
        out.refusals.append(
            _refusal(
                "path",
                f"{where} the dbt project already holds {path}, where forge-cli writes the "
                f"test for rule {check.rule_id!r}: {folder}/ is the generated tests' folder.",
                f"Move the file out of {folder}/.",
            )
        )
        return
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError:  # an unpaired surrogate from the project's own YAML
        out.refusals.append(
            _refusal(
                "text",
                f"{where} the test of rule {check.rule_id!r} names a value from the dbt project "
                "(a source or table name) holding an unpaired surrogate, which no file can hold.",
                "Write the name in plain text in the project's properties YAML.",
            )
        )
        return
    out.files.append((path, data))
    out.tests.append(DqTest(check=check, model=model, path=path))


@dataclass(frozen=True)
class InvariantCheck:
    """A declared invariant the job runs as a singular dbt test (``RFC-data-rules.md``): what
    :func:`report` names it by, and says of it."""

    name: str
    rule_id: str
    expose_id: str
    severity: str
    description: str


def _invariant_rules(contract: Mapping[str, Any], exposures: Sequence[Any]) -> List[Any]:
    """The declared rules (invariants, formats, bounded placeholders, shared attributes) on
    ``exposures``, compiled for Databricks; a rule with nothing to test is left out."""
    from ...data_rules._compile import compile_rules

    ids = {str(e.get("exposeId") or "") for e in exposures if isinstance(e, Mapping)}
    return [
        rule
        for rule in compile_rules(contract, dialect="databricks")
        if rule.expose in ids and rule.band is not None
    ]


def _invariant_refusals(
    invariants: Sequence[Any], tables: Sequence[Any], where: str
) -> List[UnsupportedBindingError]:
    """Why each of ``invariants`` cannot run in this build's job (none when all can)."""
    written = {_expose_key(table) for table in tables}
    found = (_invariant_refusal(rule, written, where) for rule in invariants)
    return [refusal for refusal in found if refusal is not None]


def _invariant_refusal(rule: Any, written: set, where: str) -> Optional[UnsupportedBindingError]:
    """Why ``rule`` cannot run as a test in this build's job, or ``None``."""
    if rule.status != "executable" or rule.counts is None:
        return _refusal(
            "rule",
            f"{where} expose {rule.expose!r}: the declared rule {rule.id!r} has no exact "
            f"Databricks SQL ({rule.reason}), so the job cannot test it.",
            "Restate it in FLUID SQL/1 that Databricks runs, or remove it.",
        )
    outside = [e for e in rule.reads if e not in written]
    if outside:
        return _refusal(
            "rule",
            f"{where} expose {rule.expose!r}: the declared rule {rule.id!r} reads "
            f"{', '.join(repr(e) for e in outside)}, which this build does not write, so its "
            "dbt project has no model for it.",
            "Write those exposes in the same build, or test the rule with "
            "`fluid generate dbt-tests` in a project that holds every model it reads.",
        )
    return None


_INVARIANT_SEVERITY = {
    "error": "error",
    "critical": "error",
    "warning": "warn",
    "warn": "warn",
    "info": "warn",
}


def _job_test_name(rule_id: str, taken: set) -> str:
    """``fluid_dq_<id>``, lower case: distinct from ``fluid generate dbt-tests``' generic
    ``fluid_<id>`` tests, which may sit in the same project (dbt names a test once)."""
    from ...data_rules._dbt import test_name

    return "fluid_dq_" + test_name(rule_id, taken).lower()[len("fluid_") :]


def _invariant_check(rule: Any, name: str) -> InvariantCheck:
    return InvariantCheck(
        name=name,
        rule_id=rule.id,
        expose_id=rule.expose,
        severity=_INVARIANT_SEVERITY.get(rule.severity, "error"),
        description=rule.description,
    )


def _add_invariants(out: CompiledTests, invariants: Sequence[Any], *where_to: Any) -> None:
    """The test file of each declared rule into ``out`` (:func:`_add_invariant`)."""
    for rule in invariants:
        _add_invariant(out, rule, *where_to)


def _add_invariant(
    out: CompiledTests,
    rule: Any,
    models: Mapping[str, Any],
    folder: PurePosixPath,
    project: _Project,
    where: str,
    taken: set,
) -> None:
    """The singular test file for one declared rule, or its refusal."""
    from ...data_rules._compile import _Refused
    from ...data_rules._dbt import _rendered

    model = models.get(rule.expose)
    if not model or model == _DEFERRED:
        return
    name = _job_test_name(rule.id, taken)
    try:
        counts, holds = _rendered(rule, "databricks", lambda e: str(models.get(e) or "") or None)
    except (_Refused, ValueError) as why:
        out.refusals.append(
            _refusal(
                "rule",
                f"{where} expose {rule.expose!r}: the declared rule {rule.id!r} has no "
                f"Databricks SQL ({why}).",
                "Restate it in FLUID SQL/1 that Databricks runs, or remove it.",
            )
        )
        return
    check = _invariant_check(rule, name)
    config = (
        f"{{{{ config(severity={_jinja_str(check.severity)}, enabled=true, "
        f"tags=[{_jinja_str(TAG)}], meta={{'fluid_rule_id': {_jinja_str(rule.id)}, "
        f"'fluid_expose_id': {_jinja_str(rule.expose)}}}) }}}}"
    )
    text = (
        f"-- Declared rule {name}: written by fluid apply from the contract. Change the "
        "contract, not this file.\n"
        + config
        + f"\nselect fluid_counts.*\nfrom ({counts}) as fluid_counts\nwhere not ({holds})\n"
    )
    path = str(folder / str(model) / f"{name}.sql")
    owned = project.singular_tests().get(name)
    if (owned is not None and owned != path) or path in project.present:
        out.refusals.append(
            _refusal(
                "name",
                f"{where} the test of the declared rule {rule.id!r} is {path}, and the dbt "
                "project already has a test of that name or a file at that path.",
                "Rename the rule id, or the project's test.",
            )
        )
        return
    out.files.append((path, text.encode("utf-8", "backslashreplace")))
    out.tests.append(DqTest(check=check, model=str(model), path=path))  # type: ignore[arg-type]


def expected_tests(contract: Mapping[str, Any], build: Mapping[str, Any]) -> List[DqCheck]:
    """The checks a build's job tests, from the contract alone: what :func:`report` looks for
    in a run's output. The rules on each Databricks expose the build writes."""
    builds = [b for b in contract.get("builds") or [] if isinstance(b, Mapping)]
    exposures = []
    for exposure in contract.get("exposes") or []:
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        platform = binding.get("platform") if isinstance(binding, Mapping) else None
        if str(platform or "").strip().lower() != "databricks":
            continue
        if any(b is build for b in builds_writing_expose(exposure.get("exposeId"), builds)):
            exposures.append(exposure)
    checks: List[Any] = list(read_rules(contract, exposures).checks)
    return checks + _invariant_checks(contract, exposures, checks)


def _invariant_checks(
    contract: Mapping[str, Any], exposures: Sequence[Any], checks: Sequence[Any]
) -> List[InvariantCheck]:
    """The declared rules the job tests, named as :func:`_add_invariant` names their files."""
    taken = {check.name.casefold() for check in checks}
    return [
        _invariant_check(rule, _job_test_name(rule.id, taken))
        for rule in _invariant_rules(contract, exposures)
        if rule.status == "executable" and rule.counts is not None
    ]


# ── project ──────────────────────────────────────────────────────────────────


def _project_paths(files: Sequence[Tuple[str, bytes]]) -> Dict[str, List[str]]:
    """``name``, ``model-paths`` and ``test-paths`` of the uploaded ``dbt_project.yml``, with
    dbt's defaults; the upload has already read it, so it parses."""
    import yaml

    config: Any = {}
    for rel, data in files:
        if rel == "dbt_project.yml":
            try:
                config = yaml.safe_load(data.decode("utf-8")) or {}
            except (UnicodeDecodeError, RecursionError, yaml.YAMLError):
                config = {}
    config = config if isinstance(config, Mapping) else {}
    out: Dict[str, List[str]] = {"name": [str(config.get("name") or "")]}
    for key, default in (("model-paths", ["models"]), ("test-paths", ["tests"])):
        raw = config.get(key, default)
        entries = [raw] if isinstance(raw, str) else list(raw or [])
        out[key] = [str(PurePosixPath(str(e))) for e in entries if str(e).strip()]
    return out


def _model(
    build: Mapping[str, Any],
    table: Any,
    project: _Project,
    where: str,
    refusals: List[UnsupportedBindingError],
    *,
    single: bool = True,
) -> Optional[str]:
    """The dbt model that writes ``table``: the build's ``properties.model`` when it writes one
    output (as ``build_selectors`` selects it), else the model named after the table. Refused
    when the project does not hold it, or when the build's selection provably leaves it out
    (its tests would never run); a selection by tag, config or state cannot be told here,
    and the run's report says which tests did not run."""
    props = build.get("properties") if isinstance(build.get("properties"), Mapping) else {}
    outputs = build.get("outputs") if isinstance(build.get("outputs"), list) else []
    named = props.get("model")
    # ``properties.model`` names the model of the one table a build writes; a build that
    # writes several (no ``outputs`` writes every expose) writes each through its own model.
    model = str(named) if named and len(outputs) <= 1 and single else str(table.name)
    if ENV_PLACEHOLDER_RE.search(model):
        return _DEFERRED
    files = sorted(
        rel
        for rel in project.present
        if PurePosixPath(rel).stem == model
        and PurePosixPath(rel).suffix in (".sql", ".py")
        and any(rel.startswith(f"{path}/") for path in project.model_paths)
    )
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", model) or not files:
        refusals.append(
            _refusal(
                "model",
                f"{where} writes expose {table.expose_id!r}, whose contract rules run as dbt "
                f"tests on the model that builds it: model {model!r}, which the dbt project's "
                f"model-paths ({', '.join(project.model_paths) or 'none'}) do not hold.",
                "Name the model in builds[].properties.model (one output per build), or name it "
                "after the expose's binding.location.table.",
            )
        )
        return None
    from ...build_runners.dbt.runner import build_selectors
    from .databricks_retention import DbtModel, selects_model

    path = PurePosixPath(files[0])
    below = [p for p in project.model_paths if files[0].startswith(f"{p}/")][0]
    folders = path.parent.relative_to(below).parts
    node = DbtModel(name=model, materialized="", fqn=(project.name, *folders, model), path=files[0])
    selectors = build_selectors(dict(build))
    unresolved = any(ENV_PLACEHOLDER_RE.search(str(item)) for item in selectors)
    if not unresolved and selects_model(selectors, node) is False:
        refusals.append(
            _refusal(
                "not-selected",
                f"{where} writes expose {table.expose_id!r} with model {model!r}, but the "
                f"build's selection ({' '.join(selectors)!r}) leaves the model out, so dbt "
                "would never run the tests of its contract rules.",
                (
                    f"Add {model!r} to properties.select, or drop properties.select."
                    if named
                    else f"Set properties.model to {model!r} (a hybrid-reference build "
                    f"requires it), and add {model!r} to properties.select or drop "
                    "properties.select."
                ),
            )
        )
        return None
    return model


def _declared_sources(files: Sequence[Tuple[str, bytes]]) -> Dict[str, List[Tuple[str, str]]]:
    """``{source table name: [(source name, table name)]}`` from every properties file the
    upload carries."""
    found: Dict[str, List[Tuple[str, str]]] = {}
    for doc in _properties_docs(files):
        for source_name, table_name in _source_tables(doc):
            found.setdefault(table_name.lower(), []).append((source_name, table_name))
    return found


def _properties_docs(files: Sequence[Tuple[str, bytes]]) -> Iterator[Mapping[str, Any]]:
    """Each YAML document of the upload but dbt's top-level project files. One that does not
    parse is passed over: dbt reports it itself."""
    import yaml

    for rel, data in files:
        if PurePosixPath(rel).suffix not in (".yml", ".yaml") or rel in _PROJECT_YAML:
            continue
        try:
            doc = yaml.safe_load(data.decode("utf-8"))
        except (UnicodeDecodeError, RecursionError, yaml.YAMLError):
            continue
        if isinstance(doc, Mapping):
            yield doc


def _source_tables(doc: Mapping[str, Any]) -> Iterator[Tuple[str, str]]:
    """``(source name, table name)`` for each table a properties document declares."""
    sources = doc.get("sources")
    for source in sources if isinstance(sources, list) else []:
        if not isinstance(source, Mapping) or not isinstance(source.get("name"), str):
            continue
        tables = source.get("tables")
        for table in tables if isinstance(tables, list) else []:
            if isinstance(table, Mapping) and isinstance(table.get("name"), str):
                yield source["name"], table["name"]


def _source_for(
    check: DqCheck,
    sources: Mapping[str, List[Tuple[str, str]]],
    where: str,
    refusals: List[UnsupportedBindingError],
) -> Optional[Tuple[str, str]]:
    reference = check.reference
    assert reference is not None
    if reference.expose_id is None:
        refusals.append(
            _refusal(
                "reference",
                f"{where} rule {check.rule_id!r} on expose {check.expose_id!r} checks that every "
                f"{check.column} exists in {reference.product_id!r}.{reference.column!r}, and "
                f"consumes[] does not list {reference.product_id!r}: a dbt test reads the other "
                "product from the dbt source the project declares for the expose it consumes.",
                f"List {reference.product_id!r} in consumes[] with the exposeId of its table, and "
                "declare that table as a dbt source the model reads.",
            )
        )
        return None
    candidates = sorted(set(sources.get(reference.expose_id.lower(), [])))
    if len(candidates) == 1:
        return candidates[0]
    listed = ", ".join(f"{s}.{t}" for s, t in candidates)
    refusals.append(
        _refusal(
            "reference",
            f"{where} rule {check.rule_id!r} on expose {check.expose_id!r} checks that every "
            f"{check.column} exists in {reference.product_id!r}.{reference.column!r}, read from the "
            f"dbt source table named {reference.expose_id!r} (the expose this product consumes "
            "it by), and the project declares "
            + (f"{len(candidates)} ({listed})." if candidates else "none."),
            f"Declare exactly one dbt source table named {reference.expose_id!r} for "
            f"{reference.product_id!r}, as the model reads it.",
        )
    )
    return None


def _exposes(tables: Sequence[Any]) -> str:
    return ", ".join(repr(t.expose_id) for t in tables)


# ── rendering ────────────────────────────────────────────────────────────────


def _jinja_str(text: str) -> str:
    """``text`` as a Jinja string literal holding no ``{``, ``}``, ``%`` or ``#``: JSON, whose
    escapes Jinja's string literals decode, with those four escaped too, so no value can open
    or close a Jinja block or comment. Other characters stay as they are: ``ensure_ascii``
    would write an emoji as a surrogate pair, which Jinja decodes into two lone surrogates
    that dbt cannot encode (the whole project's parse fails on one in a rule id)."""
    encoded = json.dumps(text, ensure_ascii=False)
    for char, escape in (("{", "\\u007b"), ("}", "\\u007d"), ("%", "\\u0025"), ("#", "\\u0023")):
        encoded = encoded.replace(char, escape)
    return encoded


def _text(sql: str) -> str:
    """Literal SQL text, emitted through a Jinja expression so the template never reads it."""
    return "{{ " + _jinja_str(sql) + " }}"


def _number(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else repr(float(value))


def _databricks_type(fluid_type: str) -> str:
    """The type Databricks reports for a column the contract declares as ``fluid_type``,
    lower case, no spaces: the type table the table and the model share
    (``util/type_table.py``) in the table emitter's spelling (``decimal(12)`` is
    ``decimal(12,0)``), ``decimal`` at Databricks' default ``decimal(10,0)``."""
    from ...util.type_table import sql_type
    from .databricks import _canonical_type

    resolved = _canonical_type(sql_type(fluid_type, "databricks").lower().replace(" ", ""))
    return "decimal(10,0)" if resolved == "decimal" else resolved


def render(check: DqCheck, model: str, source: Optional[Tuple[str, str]] = None) -> str:
    """The singular test file for ``check`` on ``model``. ``source`` is the ``(source,
    table)`` a reference reads. Raises ``ValueError`` for a column that is no plain
    identifier."""
    from .databricks_access import quote

    config = (
        f"{{{{ config(severity={_jinja_str(check.severity)}, enabled=true, "
        f"tags=[{_jinja_str(TAG)}], meta={{'fluid_rule_id': {_jinja_str(check.rule_id)}, "
        f"'fluid_expose_id': {_jinja_str(check.expose_id)}}}) }}}}"
    )
    header = (
        f"-- Contract rule {check.name} ({check.rule_type}): written by fluid apply from the "
        "contract. Change the contract, not this file.\n" + config + "\n"
    )
    ref = f"ref({_jinja_str(model)})"
    if check.kind == "schema":
        return header + _schema_sql(check, ref)
    if check.kind == "unique" and check.key:
        keys = [quote(str(name)) for name in check.key]
        if check.share is not None:
            return header + _key_share_sql(check, ref, keys)
        return header + _key_row_sql(ref, keys)
    column = quote(str(check.column))
    parent = None
    if check.kind == "reference":
        assert source is not None and check.reference is not None
        parent = (
            f"source({_jinja_str(source[0])}, {_jinja_str(source[1])})",
            quote(check.reference.column),
        )
    if check.share is not None:
        return header + _share_sql(check, ref, column, parent)
    return header + _row_sql(check, ref, column, parent)


def _builtin(test: str, *args: str) -> str:
    return f"{{{{ adapter.dispatch('{test}', 'dbt')({', '.join(args)}) }}}}\n"


def _literals(check: DqCheck) -> List[str]:
    from .databricks_access import string_literal

    return [string_literal(value) for value in check.values]


def _predicate(check: DqCheck, column: str) -> str:
    """The SQL text of the row condition an allowed value meets (regex, bounds, values)."""
    from .databricks_access import string_literal

    if check.kind == "regex":
        return f"cast({column} as string) rlike {_text(string_literal(str(check.pattern)))}"
    if check.kind == "bounds":
        return " and ".join(
            f"{column} {_SQL_OPERATORS[op]} {_number(value)}" for op, value in check.bounds
        )
    if check.kind == "accepted_values":
        return f"{column} in ({', '.join(_text(lit) for lit in _literals(check))})"
    raise AssertionError(check.kind)


def _key_row_sql(ref: str, keys: List[str]) -> str:
    """A composite key, every row: one failing row per combination that repeats. A row with a
    NULL in any key column is left out, as ``fluid test`` leaves it out."""
    cols = ", ".join(keys)
    present = " and ".join(f"{k} is not null" for k in keys)
    return (
        f"select {cols}, count(*) as n\n"
        f"from {{{{ {ref} }}}}\n"
        f"where {present}\n"
        f"group by {cols}\n"
        "having count(*) > 1\n"
    )


def _key_share_sql(check: DqCheck, ref: str, keys: List[str]) -> str:
    """A composite key, as a share: key combinations over the rows that have none of the key
    columns NULL, in the shape of the other shares."""
    operator, threshold = check.share or (">=", 1.0)
    cols = ", ".join(keys)
    present = " and ".join(f"{k} is not null" for k in keys)
    limit = _number(threshold)
    return (
        f"select passing_share, {limit} as required_share\n"
        "from (\n"
        "  select try_divide(count(*), sum(n)) as passing_share\n"
        f"  from (select count(*) as n from {{{{ {ref} }}}} where {present} group by {cols}) "
        "as grouped\n"
        ") as measured\n"
        f"where passing_share is not null and not (passing_share {_SQL_OPERATORS[operator]} "
        f"{limit})\n"
    )


def _row_sql(check: DqCheck, ref: str, column: str, parent: Optional[Tuple[str, str]]) -> str:
    """Every row: a failing row is one the check rejects."""
    col = _jinja_str(column)
    if check.kind == "not_null":
        return _builtin("test_not_null", ref, col)
    if check.kind == "unique":
        return _builtin("test_unique", ref, col)
    if check.kind == "accepted_values":
        values = ", ".join(_jinja_str(lit) for lit in _literals(check))
        return _builtin("test_accepted_values", ref, col, f"[{values}]", "false")
    if check.kind == "reference":
        assert parent is not None
        return _builtin("test_relationships", ref, col, parent[0], _jinja_str(parent[1]))
    if check.kind in ("regex", "bounds"):
        return (
            f"select {column} as failing_value\n"
            f"from {{{{ {ref} }}}}\n"
            f"where {column} is not null and not ({_predicate(check, column)})\n"
        )
    if check.kind == "freshness" and check.age_operator is not None:
        # The age stands to the limit as the newest value stands, turned round, to the time
        # that long ago. A column without any value returns no row: nothing to measure.
        turned = {"<=": ">=", "<": ">", ">=": "<=", ">": "<", "==": "=", "!=": "<>"}
        return (
            "select newest_value\n"
            f"from (select max({column}) as newest_value from {{{{ {ref} }}}}) as newest\n"
            f"where not (newest_value {turned[check.age_operator]} "
            f"timestampadd(SECOND, -{int(check.max_age_seconds or 0)}, current_timestamp()))\n"
        )
    if check.kind == "freshness":
        older = "<=" if check.strict else "<"
        return (
            "select newest_value\n"
            f"from (select max({column}) as newest_value from {{{{ {ref} }}}}) as newest\n"
            "where newest_value is null\n"
            f"   or newest_value {older} timestampadd(SECOND, -{int(check.max_age_seconds or 0)}, "
            "current_timestamp())\n"
        )
    raise AssertionError(check.kind)


def _share_sql(check: DqCheck, ref: str, column: str, parent: Optional[Tuple[str, str]]) -> str:
    """A share: one failing row, holding the share measured, when it misses the threshold.
    An empty table (no share to measure) passes, as every per-row test does."""
    operator, threshold = check.share or (">=", 1.0)
    source = f"{{{{ {ref} }}}}"
    if check.kind == "not_null":
        passing, total = f"count({column})", "count(*)"
    elif check.kind == "unique":
        passing, total = f"count(distinct {column})", f"count({column})"
    elif check.kind in ("accepted_values", "regex", "bounds"):
        passing, total = f"count_if({_predicate(check, column)})", f"count({column})"
    elif check.kind == "reference":
        assert parent is not None
        passing, total = "count(parent.reference_value)", f"count(child.{column})"
        source = (
            f"{{{{ {ref} }}}} as child\n"
            f"  left join (select distinct {parent[1]} as reference_value "
            f"from {{{{ {parent[0]} }}}}) as parent\n"
            f"    on child.{column} = parent.reference_value"
        )
    else:
        raise AssertionError(check.kind)
    limit = _number(threshold)
    return (
        f"select passing_share, {limit} as required_share\n"
        f"from (\n  select try_divide({passing}, {total}) as passing_share\n  from {source}\n"
        ") as measured\n"
        f"where passing_share is not null and not (passing_share {_SQL_OPERATORS[operator]} "
        f"{limit})\n"
    )


def _schema_sql(check: DqCheck, ref: str) -> str:
    """One failing row per contract column the table lacks or types otherwise, read from the
    built table (``adapter.get_columns_in_relation``, as dbt_expectations reads it).

    ``ref`` is called outside the ``execute`` guard: dbt records a test's parents while it
    parses (``execute`` false then), and selects a test by them, so a ``ref`` only inside the
    guard leaves the test without a parent and ``dbt build --select +model+`` never runs it
    (seen live: 11 tests found, 10 run)."""
    from .databricks_access import quote

    for name, _kind in check.columns:
        quote(name)  # a plain identifier, or ValueError
    expected = ", ".join(
        f"{_jinja_str(name.lower())}: {_jinja_str(_databricks_type(kind))}"
        for name, kind in check.columns
    )
    return (
        f"{{%- set relation = {ref} -%}}\n"
        f"{{%- set expected = {{{expected}}} -%}}\n"
        "{%- set problems = [] -%}\n"
        "{%- if execute -%}\n"
        "  {%- set actual = {} -%}\n"
        "  {%- for column in adapter.get_columns_in_relation(relation) -%}\n"
        "    {%- do actual.update({column.name | lower: column.dtype | lower"
        " | replace(' ', '')}) -%}\n"
        "  {%- endfor -%}\n"
        "  {%- for name, kind in expected.items() -%}\n"
        "    {%- if name not in actual -%}\n"
        "      {%- do problems.append([name, 'missing', kind, '']) -%}\n"
        "    {%- elif actual[name] != kind -%}\n"
        "      {%- do problems.append([name, 'type', kind, actual[name]]) -%}\n"
        "    {%- endif -%}\n"
        "  {%- endfor -%}\n"
        "{%- endif -%}\n"
        "{%- for problem in problems %}\n"
        "select '{{ problem[0] }}' as column_name, '{{ problem[1] }}' as problem,"
        ' \'{{ problem[2] | replace("\\\\", "\\\\\\\\") | replace("\'", "\\\\\'") }}\''
        " as expected_type,"
        ' \'{{ problem[3] | replace("\\\\", "\\\\\\\\") | replace("\'", "\\\\\'") }}\''
        " as actual_type\n"
        "{%- if not loop.last %}\nunion all{% endif %}\n"
        "{%- else %}\n"
        "select cast(null as string) as column_name, cast(null as string) as problem,"
        " cast(null as string) as expected_type, cast(null as string) as actual_type\n"
        "where 1 = 0\n"
        "{%- endfor %}\n"
    )


# ── results ──────────────────────────────────────────────────────────────────


def results(logs: str) -> Dict[str, Tuple[str, Optional[int]]]:
    """``{test name: (status, failures)}`` from dbt's output; the last line wins (a retried
    task prints its tests again)."""
    found: Dict[str, Tuple[str, Optional[int]]] = {}
    for match in _RESULT_RE.finditer(_ANSI_RE.sub("", logs or "")):
        status, count, name = match.group(1), match.group(2), match.group(3)
        found[name] = (status, int(count) if count else None)
    return found


def _outcome(status: Optional[str], failures: Optional[int], truncated: bool) -> str:
    """What dbt said of one test, in words."""
    if status is None:
        return "not in the task's output" + (" (Databricks kept only its end)" if truncated else "")
    if failures is not None:
        return f"{status} {failures} {'row' if failures == 1 else 'rows'}"
    return status


def report(logs: str, checks: Sequence[DqCheck], *, truncated: bool = False) -> List[str]:
    """Lines for ``fluid apply``: a summary, then one line per contract rule's test with what
    dbt printed for it. Empty when the build tests no rule."""
    if not checks:
        return []
    found = results(logs)
    if not any(check.name in found for check in checks):
        kept = " (Databricks kept only its end)" if truncated else ""
        return [
            f"   contract rules as dbt tests: none of the {len(checks)} reported in the task's "
            f"output{kept}; dbt stopped before running them, or the run page has the rest"
        ]
    lines: List[str] = []
    tally: Dict[str, int] = {}
    marks = {"PASS": "✓", "WARN": "!", "FAIL": "✗", "ERROR": "✗", "SKIP": "-"}
    for check in checks:
        status, failures = found.get(check.name, (None, None))
        key = status or "MISSING"
        tally[key] = tally.get(key, 0) + 1
        outcome = _outcome(status, failures, truncated)
        what = check.description if isinstance(check, InvariantCheck) else describe(check)
        lines.append(
            f"     {marks.get(key, '?')} {check.name}: {outcome} - {what}, "
            f"severity {check.severity}"
        )
    order = ("PASS", "WARN", "FAIL", "ERROR", "SKIP", "MISSING")
    words = {"MISSING": "not reported"}
    summary = ", ".join(f"{tally[k]} {words.get(k, k.lower())}" for k in order if tally.get(k))
    return [f"   contract rules as dbt tests: {summary}"] + lines


__all__ = [
    "CompiledTests",
    "InvariantCheck",
    "DqTest",
    "TAG",
    "TEST_DIR",
    "compile_tests",
    "expected_tests",
    "render",
    "report",
    "results",
    "written_tables",
]
