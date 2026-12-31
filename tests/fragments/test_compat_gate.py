# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Compatibility gate (scenario catalog area M): a contract with no ``$ref`` is read as it was.

Spec (catalog section 1, item 13): a contract with no ``$ref`` composes and
exports byte-identically to v0.24.0.

The byte-for-byte scenarios (M-01, M-08, M-09, M-15, M-18) are differential:
the same files go through the CLI of the v0.24.0 release (``git archive
v0.24.0 fluid_build`` into a temp directory, nothing checked out) and through
this checkout, and the masked outputs are compared. They skip when the tag is
not in the checkout's history (a shallow clone), and fail instead when
``FLUID_COMPAT_GATE_REQUIRED=1`` is set, as in the CI leg that fetches the tag
for them. The corpus is every contract
under ``examples/`` and ``fluid_build/templates/`` that holds no ``$ref``. An
ODCS export may differ by the one line the 0.7.6 promotion (#752) moved, and
only as the default moved (see ``_ODCS_OUTPUTS``), and by its expose's version
replacing the 1.0.0 default (see ``_expose_version_promoted``), and by the
differences a merged PR made on purpose, each registered on its own (see
``_REGISTERED_DIFFERENCES``). The ODPS v4.1 export moved to the official schema's shapes: its document is compared without the parts that moved on purpose (see
``_ODPS41_MOVED``), and ``tests/test_odps_spec_export.py`` checks the whole of it against
the official schema and the ODPS SDK.

The baseline-harness scenarios (M-02 to M-07, M-13) are not here: they are run
by ``repro/baseline/run_baseline.sh`` outside pytest.

A test marked ``xfail(strict=True)`` pins the spec where the code disagrees;
it turns into a failure the day the code is fixed, so the marker gets removed.

The same run is made against the last release (``LAST_RELEASE_TAG``), for every
contract that names FLUID 0.7.1 to 0.7.6: the examples and templates and those of
``tests/fragments/release_contracts.py``, through validate, plan, bundle, the
exports and ``fluid generate iac``. Such a contract gives the same bytes. A
difference wanted on purpose stands in ``_WANTED_SINCE_LAST_RELEASE`` with its
reason and its pull request, and an entry that no longer differs fails. After
each release, raise ``LAST_RELEASE_TAG`` to it and empty the list.
"""

from __future__ import annotations

import ast
import builtins
import collections
import difflib
import inspect
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, Dict, Iterator, List, NamedTuple, Optional, Sequence, Tuple

import pytest
import yaml

from fluid_build import contract_refs, loader
from tests.fragments import release_contracts

REPO_ROOT = Path(__file__).resolve().parents[2]
RELEASE_TAG = "v0.24.0"
#: The newest release. ci.yml reads this line to fetch the tag, so keep its shape.
LAST_RELEASE_TAG = "v0.58.0"


# ── fixtures ────────────────────────────────────────────────────────────


@pytest.fixture(scope="session", autouse=True)
def _the_checkout_under_test_is_the_one_that_runs() -> None:
    loaded = Path(loader.__file__).resolve()
    assert loaded.is_relative_to(REPO_ROOT), f"{loaded} is not inside the checkout {REPO_ROOT}"


@pytest.fixture(autouse=True)
def _clean_process_state(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv("FLUID_REF_ROOT", raising=False)
    monkeypatch.delenv(loader.IGNORE_WORKSPACE_REF_ROOT_ENV, raising=False)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")  # ``main()`` sets it; restored on teardown
    _clear_registries()
    yield
    _clear_registries()


def _clear_registries() -> None:
    for name, value in list(vars(loader).items()):
        if name.startswith("_NOTED_") and isinstance(value, set):
            value.clear()
    contract_refs._NOTED_REF_WARNINGS.clear()  # the resolver's registry: not a loader attribute


def _release_package(tag: str, tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The ``fluid_build`` package of ``tag``, extracted from git into a temp directory."""
    git = shutil.which("git")
    if git is None:
        pytest.skip(f"git is not installed, so {tag} cannot be extracted")
    probe = subprocess.run(
        [git, "-C", str(REPO_ROOT), "rev-parse", "--verify", "--quiet", f"{tag}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if probe.returncode != 0:
        missing = f"{tag} is not in this checkout's history (a shallow clone?)"
        if os.environ.get("FLUID_COMPAT_GATE_REQUIRED") == "1":
            pytest.fail(f"{missing}; fetch the tag, the gate is required here", pytrace=False)
        pytest.skip(missing)
    archive = subprocess.run(
        [git, "-C", str(REPO_ROOT), "archive", "--format=tar", tag, "fluid_build"],
        capture_output=True,
        check=True,
    )
    dest = tmp_path_factory.mktemp(f"release_{tag.replace('.', '_')}")
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        try:
            tar.extractall(dest, filter="data")
        except TypeError:  # Python without extraction filters
            tar.extractall(dest)  # nosec B202 - a git archive of this repository
    assert (dest / "fluid_build" / "loader.py").is_file()
    return dest


@pytest.fixture(scope="session")
def release_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The ``fluid_build`` package of v0.24.0."""
    return _release_package(RELEASE_TAG, tmp_path_factory)


@pytest.fixture(scope="session")
def last_release_tree(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The ``fluid_build`` package of the last release."""
    return _release_package(LAST_RELEASE_TAG, tmp_path_factory)


# ── the differential run ────────────────────────────────────────────────

#: Runs CLI jobs in ONE process (a fresh interpreter per job would take ten minutes) and
#: records each job's exit code, stdout and stderr (captured at the file-descriptor level).
_DRIVER = r"""
import json, os, sys, tempfile, time, traceback


def run_job(argv, cwd):
    from fluid_build.cli import main

    os.chdir(cwd)
    out_f = tempfile.TemporaryFile(mode="w+b")
    err_f = tempfile.TemporaryFile(mode="w+b")
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    os.dup2(out_f.fileno(), 1)
    os.dup2(err_f.fileno(), 2)
    rc, exc = None, None
    try:
        try:
            rc = main(list(argv))
        except SystemExit as e:
            rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        except BaseException as e:  # noqa: BLE001
            exc = "".join(traceback.format_exception_only(type(e), e)).strip()
            rc = -1
    finally:
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.flush()
            except Exception:
                pass
        os.dup2(saved[0], 1)
        os.dup2(saved[1], 2)
        os.close(saved[0])
        os.close(saved[1])
    out_f.seek(0)
    err_f.seek(0)
    return {
        "rc": rc,
        "exc": exc,
        "stdout": out_f.read().decode("utf-8", "replace"),
        "stderr": err_f.read().decode("utf-8", "replace"),
    }


def drive(jobs_file, results_file, as_v0_24_0):
    import fluid_build

    # For the comparison with v0.24.0 only. Added after it on purpose, and pinned on their own by
    # tests/cli/test_validate_issues.py: the authoring lint's warnings and the
    # issues[] list of validate --format json. Off on this side, so everything
    # else must still read as v0.24.0's did. v0.24.0 has neither module.
    try:
        if not as_v0_24_0:
            raise ImportError
        import fluid_build._validation_issues as issues
        import fluid_build.cli._authoring_lint as lint
    except ImportError:
        pass
    else:
        lint.lint_contract = lambda *args, **kwargs: []
        issues.build_issues = lambda *args, **kwargs: []

    jobs = json.load(open(jobs_file))
    results = {"fluid_build_file": fluid_build.__file__, "jobs": {}}
    started = time.time()
    for job in jobs:
        results["jobs"][job["name"]] = run_job(job["argv"], job["cwd"])
    results["seconds"] = time.time() - started
    json.dump(results, open(results_file, "w"))


drive(sys.argv[1], sys.argv[2], sys.argv[3:] == ["--as-v0.24.0"])
"""

#: name -> (the file the command writes, argv with ``{c}`` the contract and ``{o}`` the out dir)
_COMMANDS: Dict[str, Tuple[Optional[str], List[str]]] = {
    "bundle": ("bundle.yaml", ["bundle", "{c}", "--out", "{o}/bundle.yaml"]),
    "odcs": (
        "odcs.yaml",
        ["generate", "standard", "{c}", "--format", "odcs", "--out", "{o}/odcs.yaml"],
    ),
    "odps": (
        "odps.yaml",
        ["generate", "standard", "{c}", "--format", "odps", "--out", "{o}/odps.yaml"],
    ),
    "odps41": (
        "odps-v4.1.json",
        ["generate", "standard", "{c}", "--format", "odps-v4.1", "--out", "{o}/odps-v4.1.json"],
    ),
    "validate": (None, ["validate", "{c}", "--offline", "--format", "json"]),
    "validate-text": (None, ["validate", "{c}", "--offline"]),
    "plan": ("plan.json", ["plan", "{c}", "--out", "{o}/plan.json"]),
    # the same, for the prod environment
    "bundle-prod": (
        "bundle-prod.yaml",
        ["bundle", "{c}", "--env", "prod", "--out", "{o}/bundle-prod.yaml"],
    ),
    "odcs-prod": (
        "odcs-prod.yaml",
        ["generate", "standard", "{c}", "--format", "odcs", "--env", "prod"]
        + ["--out", "{o}/odcs-prod.yaml"],
    ),
    "validate-prod": (None, ["validate", "{c}", "--offline", "--env", "prod", "--format", "json"]),
    "validate-text-prod": (None, ["validate", "{c}", "--offline", "--env", "prod"]),
    "plan-prod": (
        "plan-prod.json",
        ["plan", "{c}", "--env", "prod", "--out", "{o}/plan-prod.json"],
    ),
}
_CORPUS_COMMANDS = ("bundle", "odcs", "odps", "odps41", "validate", "plan")
_CUSTOM_COMMANDS = ("bundle", "odcs", "validate", "validate-text")
_OVERLAY_COMMANDS = (
    "bundle-prod",
    "odcs-prod",
    "validate-prod",
    "validate-text-prod",
    "plan-prod",
)
_OVERLAY_FIXTURES = ("overlay-076", "overlay-075")


def _min() -> Dict[str, Any]:
    """A valid 0.7.6 contract with no ``$ref`` (the catalog's MIN, with two columns)."""
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "compat.min",
        "name": "Compat min",
        "domain": "ops",
        "description": {"purpose": "p", "usage": "u"},
        "metadata": {"layer": "Silver", "owner": {"team": "t", "email": "t@example.com"}},
        "builds": [
            {
                "id": "transform",
                "pattern": "embedded-logic",
                "engine": "sql",
                "properties": {"sql": "SELECT 1 AS id"},
            }
        ],
        "exposes": [
            {
                "exposeId": "out",
                "kind": "table",
                "version": "1.0.0",
                "binding": {
                    "platform": "local",
                    "format": "csv",
                    "location": {"path": "runtime/out/out.csv"},
                },
                "contract": {
                    "schema": [{"name": "id", "type": "integer"}, {"name": "n", "type": "string"}]
                },
            }
        ],
    }


def _yaml(doc: Dict[str, Any]) -> str:
    return yaml.safe_dump(doc, sort_keys=False)


def _json(doc: Any) -> str:
    return json.dumps(doc, indent=2) + "\n"


_ANCHORS = """\
fluidVersion: "0.7.6"
kind: DataProduct
id: compat.anchors
name: Compat anchors
domain: ops
metadata:
  layer: Silver
  owner: &owner {team: t, email: t@example.com}
exposes:
  - exposeId: first
    kind: table
    binding: &binding {platform: local, format: csv, location: {path: runtime/out/a.csv}}
    contract: &contract
      schema: [{name: id, type: integer}]
  - exposeId: second
    kind: table
    binding: *binding
    contract: *contract
"""


def _overlaid(version: str) -> Dict[str, str]:
    """Two builds and two exposes, and an overlay that lists them in REVERSE order.

    From 0.7.6 an overlay entry patches the entry with its id; before that it
    patches the entry at its position, so the same overlay retargets (and warns).
    """
    doc = _min()
    doc["fluidVersion"] = version
    if version == "0.7.5":
        doc["description"] = "Compat min"
    doc["builds"].append(
        {
            "id": "rollup",
            "pattern": "embedded-logic",
            "engine": "sql",
            "properties": {"sql": "SELECT 1 AS id"},
        }
    )
    second = json.loads(json.dumps(doc["exposes"][0]))
    second["exposeId"] = "summary"
    second["binding"]["location"]["path"] = "runtime/out/summary.csv"
    doc["exposes"].append(second)
    overlay = {
        "exposes": [
            {
                "exposeId": "summary",
                "binding": {"location": {"path": "runtime/out/summary-prod.csv"}},
            },
            {"exposeId": "out", "binding": {"location": {"path": "runtime/out/out-prod.csv"}}},
        ],
        # Both builds, in reverse order, as for the exposes: before 0.7.6 each patch retargets
        # the build at its position, and naming only one would rename the first build into the
        # id of the second, a repeated id that validate refuses.
        "builds": [
            {"id": "rollup", "properties": {"sql": "SELECT 2 AS id"}},
            {"id": "transform"},
        ],
    }
    return {"contract.fluid.yaml": _yaml(doc), "overlays/prod.yaml": _yaml(overlay)}


def _custom_fixtures() -> Dict[str, Dict[str, str]]:
    """name -> {relative path: text}; the first path is the contract."""

    def bad(edit: Any) -> Dict[str, str]:
        doc = _min()
        edit(doc)
        return {"contract.fluid.yaml": _yaml(doc)}

    flat_json = _min()
    split_json = _min()
    split_json["metadata"]["owner"] = {"$ref": "./owner.json"}
    split_json["exposes"] = [{"$ref": "./fragments/expose.json"}]
    return {
        # M-09: schema errors in a contract with no ref and no overlay.
        "bad-type": bad(lambda d: d["exposes"][0]["contract"]["schema"][1].update(type=42)),
        "bad-root-key": bad(lambda d: d.update(bogus=1)),
        "missing-expose-id": bad(lambda d: d["exposes"][0].pop("exposeId")),
        "bad-kind": bad(lambda d: d["exposes"][0].update(kind="not_a_kind")),
        "bad-build-property": bad(
            lambda d: d["builds"][0].update(properties={"query": "SELECT 1 AS id"})
        ),
        # M-15: a .json root with .json fragments, none of the new features.
        "json-flat": {"contract.fluid.json": _json(flat_json)},
        "json-split": {
            "contract.fluid.json": _json(split_json),
            "owner.json": _json(_min()["metadata"]["owner"]),
            "fragments/expose.json": _json(_min()["exposes"][0]),
        },
        # M-18: a root written with YAML anchors and aliases.
        "anchors": {"contract.fluid.yaml": _ANCHORS},
        # No ref, but an overlay: keyed merge from 0.7.6, positional (with warnings) before.
        "overlay-076": _overlaid("0.7.6"),
        "overlay-075": _overlaid("0.7.5"),
    }


def _has_ref_key(node: Any) -> bool:
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if "$ref" in item:
                return True
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return False


def _contract_files(source_root: Path) -> Iterator[Tuple[Path, Dict[str, Any]]]:
    """Every contract under ``examples/`` and ``templates/``, sorted, with its document."""
    for top in ("examples", "templates"):
        for path in sorted((source_root / top).rglob("*")):
            if path.suffix not in (".yaml", ".yml", ".json") or not path.is_file():
                continue
            try:
                doc = yaml.safe_load(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001 - a template with placeholders is not a contract
                continue
            if isinstance(doc, dict) and "fluidVersion" in doc:
                yield path, doc


def _corpus(source_root: Path) -> List[Path]:
    """Every contract under ``examples/`` and ``templates/`` with no ``$ref``, sorted."""
    return [path for path, doc in _contract_files(source_root) if not _has_ref_key(doc)]


def _opened_after(release_tree: Path, contract: Path) -> bool:
    """Whether the contract's schema was opened after the release.

    Such a contract (on the 0.7.7 preview, say) has nothing there to match:
    v0.24.0 only answers "Schema not available". A schema neither tree
    bundles still compares: both sides refuse it, and must keep doing so.
    """
    version = yaml.safe_load(contract.read_text(encoding="utf-8"))["fluidVersion"]
    name = Path("fluid_build") / "schemas" / f"fluid-schema-{version}.json"
    return (REPO_ROOT / name).is_file() and not (release_tree / name).is_file()


class Side:
    """One tree's run: its jobs' results and the files they wrote."""

    def __init__(self, tag: str, base: Path, payload: Dict[str, Any]) -> None:
        self.tag = tag
        self.base = base
        self.jobs: Dict[str, Dict[str, Any]] = payload["jobs"]
        self.loaded_from = Path(payload["fluid_build_file"])

    def mask(self, text: str) -> str:
        for variant in {str(self.base), str(self.base.resolve())}:
            text = text.replace(variant, "<W>")
        text = re.sub(r'("(?:created|updated)": ")\d{4}-\d{2}-\d{2}(")', r"\1<DATE>\2", text)
        text = re.sub(r'("validation_time": )[0-9.eE+-]+', r"\1<SECONDS>", text)
        text = re.sub(r'("generated_at": )[0-9.eE+-]+', r"\1<TS>", text)
        text = re.sub(r'("time": ")\d{4}-\d{2}-\d{2}[T ][0-9:,.]+Z?(")', r"\1<TIME>\2", text)
        # the planners' events, printed as Python writes a dict
        text = re.sub(r"('timestamp': ')\d{4}-\d{2}-\d{2}T[0-9:.]+Z(')", r"\1<TIME>\2", text)
        return re.sub(r"completed in [0-9.]+s", "completed in <SECONDS>s", text)

    def job(self, name: str) -> Dict[str, Any]:
        raw = self.jobs[name]
        return {**raw, "stdout": self.mask(raw["stdout"]), "stderr": self.mask(raw["stderr"])}

    def out_file(self, directory: str, filename: str) -> Optional[str]:
        path = self.base / "out" / directory / filename
        return self.mask(path.read_text(encoding="utf-8")) if path.is_file() else None

    def raw_out_file(self, directory: str, filename: str) -> Optional[str]:
        path = self.base / "out" / directory / filename
        return path.read_text(encoding="utf-8") if path.is_file() else None


class Differential(NamedTuple):
    old: Side
    new: Side
    corpus: List[str]  # relative paths, index = the job prefix


def _diff(a: str, b: str, limit: int = 12, release: str = RELEASE_TAG) -> str:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), release, "checkout", n=1))
    return "\n".join(lines[:limit]) or "(whitespace only)"


# v0.24.0's ODCS export recorded the contract's ``fluidVersion`` in its ``fluidExtras`` blob
# only when it was not the exporting CLI's default, 0.7.5. Since #752 promoted 0.7.6 it is
# recorded always (a re-import takes a missing one from the READER's default), so a 0.7.5
# contract's export now carries the line. That is a deliberate change of the promotion, not of
# anything this gate guards. The ODCS comparisons take the line out of both sides, require
# that it appeared exactly where v0.24.0 left it out, and compare the rest byte for byte: any
# other difference, or the line moving any other way, still fails. Masking the line outright,
# or re-recording the outputs, would have accepted either.
_ODCS_OUTPUTS = frozenset({"odcs.yaml", "odcs-prod.yaml"})
_DEFAULT_THEN = "0.7.5"  # v0.24.0's latest_bundled_version()
_EXTRAS_ROOT = ["- property: fluidExtras\n", "  value:\n", "    root:\n"]


def _indent(lines: List[str], at: int) -> int:
    """The indentation of ``lines[at]``; -1 past the end, which closes every block."""
    return len(lines[at]) - len(lines[at].lstrip(" ")) if at < len(lines) else -1


def _without_recorded_version(document: str) -> Tuple[str, Optional[str]]:
    """One ODCS document without its fluidExtras ``root.fluidVersion``, and that version.

    The line goes with whatever it alone kept there: ``root:`` when the version was all
    ``root`` held, and the whole fluidExtras property when ``root`` was all it held.
    """
    lines = document.splitlines(keepends=True)
    for first in range(3, len(lines)):
        if lines[first - 3 : first] != _EXTRAS_ROOT:
            continue
        after = first  # one past root's block: its children sit at indentation 6 or more
        while _indent(lines, after) >= 6:
            after += 1
        at = next(
            (i for i in range(first, after) if lines[i].startswith("      fluidVersion: ")), None
        )
        if at is None:
            break
        start, end = at, at + 1
        if after - first == 1:  # root held nothing else
            start, end = first - 1, after
            if _indent(lines, end) <= 2:  # nor did the property's value
                start = first - 3
                while _indent(lines, end) > 0:
                    end += 1
        return "".join(lines[:start] + lines[end:]), lines[at].split(": ", 1)[1].strip()
    return document, None


def _recorded_version_moved_with_the_default(
    old: Optional[str], new: Optional[str]
) -> Tuple[Optional[str], Optional[str], List[str]]:
    """Both ODCS exports without the recorded version, and how it moved otherwise."""
    if old is None or new is None:
        return old, new, []
    sides = []
    for text in (old, new):
        documents = [_without_recorded_version(d) for d in re.split(r"(?m)^(?=---\n)", text)]
        sides.append(("".join(d for d, _ in documents), [v for _, v in documents]))
    (old_rest, old_versions), (new_rest, new_versions) = sides
    # Not strict: a different number of documents fails the byte comparison of the rest.
    pairs = zip(old_versions, new_versions, strict=False)
    moved = [
        f"fluidExtras root.fluidVersion {then} -> {now}: only one v0.24.0 left out "
        f"({_DEFAULT_THEN}) may appear"
        for then, now in pairs
        if then != now and (then, now) != (None, _DEFAULT_THEN)
    ]
    return old_rest, new_rest, moved


# A per-expose ODCS export carries its expose's ``version`` since the Data Mesh Manager
# contract-hygiene fix. v0.24.0 wrote ``version: 1.0.0`` (a product-level default FLUID's
# schema forbids setting) and parked the expose's version in fluidExtras
# ``exposes.<id>.version``. The old side is rewritten the way the checkout writes it: the
# expose's version on the first line, its fluidExtras line gone. Only a document that starts
# ``version: 1.0.0`` and parks exactly one expose version is rewritten, and everything else
# is still compared byte for byte.
_EXPOSE_VERSION_LINE = re.compile(r"(?m)^        version: (.+)\n")
_DEFAULT_ODCS_VERSION = "version: 1.0.0\n"


def _expose_version_promoted(document: str) -> str:
    """One v0.24.0 ODCS document as it reads with its expose's version promoted."""
    at = document.find("- property: fluidExtras\n")
    if not document.startswith(_DEFAULT_ODCS_VERSION) or at < 0:
        return document
    extras = document[at:]
    parked = list(_EXPOSE_VERSION_LINE.finditer(extras))
    if len(parked) != 1:
        return document
    line = parked[0]
    return (
        f"version: {line.group(1)}\n"
        + document[len(_DEFAULT_ODCS_VERSION) : at]
        + extras[: line.start()]
        + extras[line.end() :]
    )


def _expose_versions_promoted(text: Optional[str]) -> Optional[str]:
    if text is None:
        return None
    return "".join(_expose_version_promoted(d) for d in re.split(r"(?m)^(?=---\n)", text))


# Differences from v0.24.0 a merged PR made on purpose, registered one by one: the
# contract, the command, the output, and the exact text v0.24.0 wrote with what the
# checkout writes instead and how many times. Nothing is masked: the old side is rewritten
# by exactly these replacements and then compared byte for byte, so any other change
# still fails, and a registration that no longer matches what v0.24.0 wrote fails too.
# Each names its change in ``_INTENTIONAL_CHANGES``, where a test pins it.
class _Registered(NamedTuple):
    change: str  # a key of _INTENTIONAL_CHANGES
    old: str  # exactly what v0.24.0 wrote
    new: str  # what the checkout writes instead
    count: int = 1  # how many times v0.24.0 wrote it


_FULL_SHARE = "an ODCS dq rule with a full share exports mustBe: 0 (#910)"
_DEFAULT_OPERATOR = "an ODCS dq threshold without an operator reads as >= (#910)"
_PARTIAL_SHARE = "an ODCS partial completeness share is mirrored onto the null share (#910)"
_WARNING_NAMES_THE_FIX = "the ODCS no-quality-form warning names the fix first (#910)"


def _full_share(dimension: str, description: str) -> _Registered:
    """#910: a completeness / uniqueness rule at threshold 1.0 with >= was exported as the
    passing share (``mustBeGreaterOrEqualTo: 1.0``, "at least one bad row"); it is
    ``mustBe: 0`` bad rows."""
    head = f"      dimension: {dimension}\n"
    tail = f"      description: {description}\n"
    return _Registered(
        _FULL_SHARE,
        f"{head}      mustBeGreaterOrEqualTo: 1.0\n{tail}",
        f"{head}      mustBe: 0\n{tail}",
    )


def _warning_names_the_fix(lines: int) -> _Registered:
    """#910: the warning for a dq rule ODCS cannot express names the fix first, because a
    rule can now be refused for its threshold too. Each warning is two stderr lines (the
    JSON record and the plain one)."""
    return _Registered(
        _WARNING_NAMES_THE_FIX,
        "so nothing is lost. Restate it as a dq rule",
        "so nothing is lost. Fix what the reason names, restate it as a dq rule",
        lines,
    )


_MASKING_NOTED = "validate notes and plan prints masking that no build applies on a cloud expose"
_MASKING_NOTE = (
    "exposes[bitcoin_prices_enhanced]: gcp does not apply the declared policy.privacy.masking "
    "(ingestion_metadata, last_updated). The build that writes this expose must treat these "
    "columns; fluid verify checks the landed values. An acquisition build on DuckDB applies it "
    "at landing."
)
_PLAN_BANNER = "\n" + "=" * 60 + "\nFLUID Execution Plan\n"

_GOVERNANCE_NOTED = "validate notes and plan prints governance a target does not apply"
_WRITERS_NOTE = (
    "exposes[{expose}]: GCP grants no table access from policy.authz.writers. "
    "accessPolicy.grants give access."
)
_NOTE_B = _WRITERS_NOTE.format(expose="bitcoin_prices_table")
_NOTE_C = _WRITERS_NOTE.format(expose="bitcoin_prices_enhanced")


_DBT_PROJECT_BOUND = "fluid plan binds each dbt build's project files (planDigest covers them)"
_UNBOUND_WHY = (
    "no dbt_project.yml for repository '{repo}', or it resolves outside the contract's "
    "workspace. fluid plan binds the dbt project a build runs: check it out beside the "
    "contract, or point repository at it"
)


def _dbt_project_unbound(first_action: str, build: str, repo: str) -> Dict[str, _Registered]:
    """The corpus contracts with a dbt build whose project is not beside them: ``fluid plan``
    now says so on stdout and stderr and records ``dbtProjects`` (with the reason) in plan.json.
    The reason text is the one the plan carries, so each registration names the same words."""
    why = _UNBOUND_WHY.format(repo=repo)
    stdout_old = f"\n{first_action}"
    warning = (
        '{"time": "<TIME>", "level": "WARNING", "name": "fluid.cli", "message": '
        f"\"fluid plan could not bind the dbt project of build '{build}': {why}. "
        "fluid apply of this plan will refuse it until fluid plan runs where the project "
        'is.", "event": "plan_dbt_project_unbound", "build": "' + build + '"}\n'
    )
    block = '  },\n  "dependency_graph": {\n'
    return {
        "stdout": _Registered(
            _DBT_PROJECT_BOUND,
            stdout_old,
            f"\ndbt project NOT bound: {build} ({why})\n{stdout_old}",
        ),
        "stderr": _Registered(_DBT_PROJECT_BOUND, "", warning),
        "plan.json": _Registered(
            _DBT_PROJECT_BOUND,
            block,
            f'  }},\n  "dbtProjects": {{\n    "{build}": {{\n      "unbound": {json.dumps(why)}\n'
            f'    }}\n  }},\n  "dependency_graph": {{\n',
        ),
    }


#: contracts whose plan.json gains ``dbtProjects``; their planDigest may differ only by that key
_DBT_UNBOUND_PLANS: Dict[str, Dict[str, _Registered]] = {
    "examples/customer360/contract.fluid.yaml": _dbt_project_unbound(
        "1. provision_customer360_table (provisionDataset)",
        "customer360_build",
        "./examples/customer360/dbt_project",
    ),
    "examples/snowflake/billing_history/contract.fluid.yaml": _dbt_project_unbound(
        "1. provision_billing_history_table (provisionDataset)",
        "billing_history_aggregation",
        "./models/billing_history",
    ),
}

_QUALITY_NOT_RUN = (
    "validate notes the quality rules a cloud expose has that fluid test does not run"
)


def _quality_not_run(*rules: Tuple[int, int, str]) -> Tuple[_Registered, ...]:
    """``validate`` of a contract whose quality rules sit on a platform ``fluid test`` runs none of
    them on: one note per rule, in ``notes`` between ``warnings`` and ``validation_time``."""
    lines = [
        f"exposes[{expose}].contract.quality[{index}] ({name}): `fluid test` never runs this "
        "expression on aws; it reports the rule as not executed at its severity."
        for expose, index, name in rules
    ]
    body = ",\n".join(f"    {json.dumps(line)}" for line in lines)
    return (
        _Registered(
            _QUALITY_NOT_RUN,
            '  "warnings": [],\n  "validation_time"',
            f'  "warnings": [],\n  "notes": [\n{body}\n  ],\n  "validation_time"',
        ),
    )


_PROVIDER_ACTIONS_UNSCHEDULED = "validate warns about provider actions that no schedule holds"


def _provider_actions_unscheduled(*actions: Tuple[str, str]) -> Tuple[_Registered, ...]:
    """``validate`` of a contract whose only work is its ``providerActions``: one warning each."""
    body = ",\n".join(
        "    "
        + json.dumps(
            f"providerActions[{index}]: Provider action {action_id!r} has action {action!r}, and "
            "forge does not schedule provider actions. Write the work as orchestration.tasks. "
            "Until then `fluid generate schedule` refuses this contract."
        )
        for index, (action_id, action) in enumerate(actions)
    )
    return (
        _Registered(
            _PROVIDER_ACTIONS_UNSCHEDULED,
            '  "warnings": [],\n  "validation_time"',
            f'  "warnings": [\n{body}\n  ],\n  "validation_time"',
        ),
    )


_REGISTERED_DIFFERENCES: Dict[Tuple[str, str, str], Tuple[_Registered, ...]] = {
    # ── ODPS v4.1: a contract in ``lifecycle.state: active`` is production, not draft (3) ──
    **{
        (name, "odps41", "odps-v4.1.json"): (
            _Registered(
                "the ODPS export takes the status from lifecycle.state",
                '"status": "draft",',
                '"status": "production",',
            ),
        )
        for name in (
            "examples/policy-examples/customer-profiles-contract.yaml",
            "templates/customer-360/contract.fluid.yaml",
            "templates/first-dag/contract.fluid.yaml",
        )
    },
    # ── an example whose work stands in provider actions, which nothing schedules (1) ──
    (
        "examples/0.7.1/provider-actions-workflow.yaml",
        "validate",
        "stdout",
    ): _provider_actions_unscheduled(
        ("provision_sales_dataset", "provisionDataset"),
        ("provision_staging_table", "provisionDataset"),
        ("grant_engineering_access", "grantAccess"),
        ("schedule_daily_etl", "scheduleTask"),
        ("create_sales_summary_view", "createView"),
    ),
    # ── plan: a dbt build whose project is not beside the contract (2 contracts x 3 outputs) ──
    **{
        (name, "plan", output): (reg,)
        for name, regs in _DBT_UNBOUND_PLANS.items()
        for output, reg in regs.items()
    },
    # ── a GCP expose that declares masking its python build does not apply: noted (2) ──
    ("examples/bitcoin-price-api-declarative-part-c/contract.fluid.yaml", "validate", "stdout"): (
        _Registered(
            _MASKING_NOTED,
            '  "warnings": [],\n  "validation_time"',
            f'  "warnings": [],\n  "notes": [\n    {json.dumps(_MASKING_NOTE)}\n  ],\n'
            '  "validation_time"',
        ),
        # ... and the writers its accessPolicy gives no access to, the note after it
        _Registered(
            _GOVERNANCE_NOTED,
            f"{json.dumps(_MASKING_NOTE)}\n  ],\n",
            f"{json.dumps(_MASKING_NOTE)},\n    {json.dumps(_NOTE_C)}\n  ],\n",
        ),
    ),
    ("examples/bitcoin-price-api-declarative-part-c/contract.fluid.yaml", "plan", "stdout"): (
        _Registered(_MASKING_NOTED, _PLAN_BANNER, f"\nNote: {_MASKING_NOTE}\n" + _PLAN_BANNER),
        _Registered(
            _GOVERNANCE_NOTED,
            f"\nNote: {_MASKING_NOTE}\n",
            f"\nNote: {_MASKING_NOTE}\n\nNote: {_NOTE_C}\n",
        ),
    ),
    # ── a GCP expose whose writers no grant is written from: noted (2) ──
    ("examples/bitcoin-price-api-declarative-part-b/contract.fluid.yaml", "validate", "stdout"): (
        _Registered(
            _GOVERNANCE_NOTED,
            '  "warnings": [],\n  "validation_time"',
            f'  "warnings": [],\n  "notes": [\n    {json.dumps(_NOTE_B)}\n  ],\n'
            '  "validation_time"',
        ),
    ),
    ("examples/bitcoin-price-api-declarative-part-b/contract.fluid.yaml", "plan", "stdout"): (
        _Registered(_GOVERNANCE_NOTED, _PLAN_BANNER, f"\nNote: {_NOTE_B}\n" + _PLAN_BANNER),
    ),
    # ── the quality rules of an AWS example, which `fluid test` does not run there (5) ──
    (
        "examples/aws-glue-data-lake/contract-database.fluid.yaml",
        "validate",
        "stdout",
    ): _quality_not_run(
        (0, 0, "total_amount_positive"),
        (0, 1, "quantity_positive"),
        (0, 2, "order_date_not_future"),
    ),
    (
        "examples/aws-glue-data-lake/contract-iceberg.fluid.yaml",
        "validate",
        "stdout",
    ): _quality_not_run((0, 0, "total_amount_check"), (0, 1, "valid_currency")),
    ("examples/aws-iceberg-lakehouse/contract.fluid.yaml", "validate", "stdout"): _quality_not_run(
        (0, 0, "total_matches_lines"),
        (0, 1, "valid_currency"),
        (0, 2, "non_negative_quantity"),
    ),
    ("examples/aws-medallion-lake/contract.fluid.yaml", "validate", "stdout"): _quality_not_run(
        (1, 0, "value_is_finite"),
        (1, 1, "known_metric"),
        (1, 2, "reading_time_not_future"),
    ),
    ("examples/aws-s3-glue-athena/contract.fluid.yaml", "validate", "stdout"): _quality_not_run(
        (0, 0, "event_id_present"),
        (0, 1, "event_time_not_future"),
        (0, 2, "known_device_type"),
    ),
    # ── odcs.yaml (11) ──
    ("examples/customer360/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "completeness check on customer_id"),
    ),
    ("examples/policy-examples/customer-profiles-contract.yaml", "odcs", "odcs.yaml"): (
        # threshold 0.95 with no operator: v0.24.0 found no operator and wrote mustBe: 0
        # ("no nulls"); read as >= (as fluid test reads it) it is "at most 5% nulls".
        _Registered(
            _DEFAULT_OPERATOR,
            "      dimension: completeness\n      mustBe: 0\n"
            "      description: 95% of profiles must have email\n",
            "      dimension: completeness\n      mustBeLessOrEqualTo: 5\n      unit: percent\n"
            "      description: 95% of profiles must have email\n",
        ),
    ),
    ("examples/snowflake/billing_history/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "completeness check on billing_account_id"),
    ),
    ("examples/sovereignty-platform-swap/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "completeness check on event_id"),
    ),
    ("examples/sovereignty-platform-swap/contract.gcp.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "completeness check on event_id"),
    ),
    ("examples/sovereignty-platform-swap/contract.snowflake.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "completeness check on event_id"),
    ),
    ("templates/csv-basics/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "Ensure all customers have email addresses"),
    ),
    ("templates/customer-360/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("uniqueness", "Customer IDs must be unique"),
    ),
    ("templates/data-quality-validation/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "Product ID is required for all products"),
        _full_share("uniqueness", "Product IDs must be unique"),
        # threshold 0.95 with >=: v0.24.0 copied the passing share across ("at least
        # 0.95 nulls"); mirrored it is "at most 5% nulls".
        _Registered(
            _PARTIAL_SHARE,
            "      dimension: completeness\n      mustBeGreaterOrEqualTo: 0.95\n"
            "      description: Products should have names\n",
            "      dimension: completeness\n      mustBeLessOrEqualTo: 5\n      unit: percent\n"
            "      description: Products should have names\n",
        ),
    ),
    ("templates/incremental-processing/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("uniqueness", "Transaction IDs must be unique"),
    ),
    ("templates/testing-your-contract/contract.fluid.yaml", "odcs", "odcs.yaml"): (
        _full_share("completeness", "Revenue cannot be null"),
    ),
    # ── stderr of odcs (8) and of odps, which renders ODCS too (8) ──
    **{
        (name, command, "stderr"): (_warning_names_the_fix(lines),)
        for name, lines in (
            ("examples/policy-examples/customer-profiles-contract.yaml", 2),
            ("templates/csv-basics/contract.fluid.yaml", 2),
            ("templates/customer-360/contract.fluid.yaml", 4),
            ("templates/data-quality-validation/contract.fluid.yaml", 2),
            ("templates/external-sql-files/contract.fluid.yaml", 2),
            ("templates/first-dag/contract.fluid.yaml", 2),
            ("templates/multi-source/contract.fluid.yaml", 4),
            ("templates/testing-your-contract/contract.fluid.yaml", 2),
        )
        for command in ("odcs", "odps")
    },
}


def _apply_registered(
    text: Optional[str], key: Tuple[str, str, str]
) -> Tuple[Optional[str], List[str]]:
    """``text`` (what v0.24.0 wrote) with the registered differences for ``key`` applied,
    and a problem for each registration that does not match it exactly."""
    problems: List[str] = []
    for reg in _REGISTERED_DIFFERENCES.get(key, ()):
        # An empty ``old`` is "v0.24.0 wrote nothing" (an empty stderr), not "" everywhere.
        found = (1 if not text else 0) if reg.old == "" else (text or "").count(reg.old)
        if found != reg.count:
            problems.append(
                f"registered difference ({reg.change}) expects {reg.count} of {reg.old!r} in "
                f"v0.24.0's {key[2]}, found {found}: update or remove the registration"
            )
            continue
        text = reg.new if reg.old == "" else (text or "").replace(reg.old, reg.new)
    return text, problems


# A plan carries an ``attribution`` block since the cost-attribution keys, its actions' tags and
# labels carry the registry's keys, and the plan digest covers both. So a v0.24.0 plan differs
# by those, and by the digest they move. Both sides' plans are compared with the block taken
# out, the registry's keys and their old spellings taken out of every ``tags`` and ``labels``
# map, and the digest taken again over the rest: every other byte of the plan still has to match.
# ``contentDigest`` is taken out with them: it is new since v0.24.0, and ``planDigest`` covers it.
_ATTRIBUTION_BLOCK = "a plan carries an attribution block, and its digest covers it"


def _attribution_spellings() -> frozenset:
    from fluid_build.attribution import keys

    # Snowflake writes the upper-case names, so a Snowflake target's action labels carry those.
    return (
        frozenset(keys.CANONICAL_KEYS)
        | {keys.snowflake_tag_name(k) for k in keys.CANONICAL_KEYS}
        | {s.key for s in keys.LEGACY_SPELLINGS}
    )


def _strip_attribution_keys(node: Any, spellings: frozenset) -> Any:
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key in ("tags", "labels") and isinstance(value, dict):
                value = {k: v for k, v in value.items() if k not in spellings}
                if not value:
                    continue
            out[key] = _strip_attribution_keys(value, spellings)
        return out
    if isinstance(node, list):
        return [_strip_attribution_keys(item, spellings) for item in node]
    return node


def _plan_without_attribution(text: Optional[str]) -> Optional[str]:
    """A ``plan.json`` as it reads without the attribution keys and ``contentDigest``, its digest
    taken again."""
    if text is None:
        return None
    from fluid_build.forge.core.plan_digest import compute_plan_digest

    plan = _strip_attribution_keys(json.loads(text), _attribution_spellings())
    plan.pop("attribution", None)
    plan.pop("contentDigest", None)
    if "planDigest" in plan:
        plan["planDigest"] = compute_plan_digest(plan)
    return json.dumps(plan, indent=2, sort_keys=True)


# The parts of the ODPS v4.1 document the move to the official schema changed on purpose: the official schema's shapes for
# data access, quality, SLA and data holder, and a description object written as its purpose.
# Then the export stopped stating what the contract does not: no ``_legacy`` copy of
# ``details``, the canonical schema URL, the product version and categories the contract
# names, and in ``x-fluid`` each build by allow-list with the owner and ``consumes`` beside
# it (tests/providers/test_opds_export_states_only_the_contract.py checks those parts).
_ODPS41_MOVED = ("dataAccess", "dataQuality", "SLA", "dataHolder", "_legacy")
# The contracts whose ODPS v4.1 export failed on v0.24.0 inside the ``_legacy`` block (their
# columns are names, which that block read as mappings) and export since the block is gone.
_ODPS41_NOW_EXPORTS = frozenset(
    {
        "examples/0.7.1/ai-restricted-data.yaml",
        "examples/0.7.1/backward-compatible.yaml",
        "examples/0.7.1/eu-customer-data-gdpr.yaml",
        "examples/0.7.1/provider-actions-workflow.yaml",
    }
)
_ODPS41_DETAILS_MOVED = ("description", "productVersion", "categories")
_ODPS41_X_FLUID_MOVED = ("description", "builds", "build", "owner", "consumes")
_ODPS41_WROTE = (
    "Wrote 1 ODPS v4.1 (LF/ODPI) doc",
    "Wrote 1 Open Data Product Specification v4.1 doc",
)


def _odps41_without_moved_parts(text: Optional[str]) -> Optional[str]:
    """An ``odps-v4.1.json`` read without the parts that moved, written canonically."""
    if text is None:
        return None
    doc = json.loads(text)
    doc.pop("schema", None)
    product = doc.get("product", {})
    for key in _ODPS41_MOVED:
        product.pop(key, None)
    for details in product.get("details", {}).values():
        for key in _ODPS41_DETAILS_MOVED:
            details.pop(key, None)
    for key in _ODPS41_X_FLUID_MOVED:
        product.get("x-fluid", {}).pop(key, None)
    return json.dumps(doc, indent=2, sort_keys=True)


# What the ODPS v4.1 export changed on purpose since the official-schema move, set aside one by
# one and nothing wider: it writes no ``created`` or ``updated`` date the contract does not state
# (v0.24.0 wrote the day of the export), it takes the status from ``lifecycle.state``
# (registered below), and it names on stderr what it left out of the document and each required
# value it wrote as a default. v0.24.0's output is rewritten by exactly these, then compared
# byte for byte.
_ODPS41_NAME = "Open Data Product Specification v4.1"
_ODPS41_DATE_LINES = tuple(f'        "{key}": "<DATE>",\n' for key in ("created", "updated"))
#: The contracts that state ``lifecycle.state: active``: ``production``, no default status.
_ODPS41_STATES_ITS_STATUS = frozenset(
    {
        "examples/policy-examples/customer-profiles-contract.yaml",
        "templates/customer-360/contract.fluid.yaml",
        "templates/first-dag/contract.fluid.yaml",
    }
)
_ODPS41_DEFAULTS = {"visibility": "private", "status": "draft", "type": "dataset"}
_SCHEDULE = "A schedule says when a build is planned. It is not a service level."
_NO_THRESHOLD = (
    "It states no threshold, and only completeness and uniqueness ask for all rows without one."
)
_A_LIMIT = (
    "Its threshold is a limit on values, not a share of rows, and accuracy in the specification "
    "compares data with its source."
)
_NO_DIMENSION = "No data quality dimension of the specification states a rule of this type."
_SQL_RULES = "SQL expression rules have no data quality dimension."
#: What the export names as left out, per contract. A contract not here names nothing.
_ODPS41_LEFT_OUT: Dict[str, Tuple[Tuple[str, str], ...]] = {
    "examples/aws-glue-data-lake/contract-database.fluid.yaml": (
        ("/exposes/0/contract/quality", _SQL_RULES),
    ),
    "examples/aws-glue-data-lake/contract-iceberg.fluid.yaml": (
        ("/exposes/0/contract/quality", _SQL_RULES),
    ),
    "examples/aws-iceberg-lakehouse/contract.fluid.yaml": (
        ("/exposes/0/contract/quality", _SQL_RULES),
    ),
    "examples/aws-medallion-lake/contract.fluid.yaml": (
        ("/exposes/1/contract/quality", _SQL_RULES),
    ),
    "examples/aws-s3-glue-athena/contract.fluid.yaml": (
        ("/exposes/0/contract/quality", _SQL_RULES),
    ),
    "examples/customer360/contract.fluid.yaml": (("/builds/0/execution/trigger", _SCHEDULE),),
    "examples/policy-examples/contract-with-violations.yaml": (
        ("/exposes/0/contract/dq/rules/0", _NO_DIMENSION),
    ),
    "examples/policy-examples/customer-profiles-contract.yaml": (
        ("/exposes/0/contract/dq/rules/0", _NO_DIMENSION),
        ("/exposes/0/contract/dq/rules/3", _NO_DIMENSION),
    ),
    "examples/snowflake/billing_history/contract.fluid.yaml": (
        ("/builds/0/execution/trigger", _SCHEDULE),
    ),
    "examples/source-aligned-postgres-duckdb/contract.fluid.yaml": (
        ("/builds/0/execution/trigger", _SCHEDULE),
    ),
    "templates/csv-basics/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/1", _NO_THRESHOLD),
        ("/exposes/0/contract/dq/rules/2", _A_LIMIT),
    ),
    "templates/customer-360/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/1", _NO_THRESHOLD),
        ("/exposes/0/contract/dq/rules/2", _NO_THRESHOLD),
        ("/exposes/0/contract/dq/rules/3", _A_LIMIT),
        ("/exposes/0/contract/dq/rules/4", _A_LIMIT),
    ),
    "templates/data-quality-validation/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/2", _NO_THRESHOLD),
        ("/exposes/0/contract/dq/rules/4", _A_LIMIT),
    ),
    "templates/external-sql-files/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/0", _A_LIMIT),
    ),
    "templates/first-dag/contract.fluid.yaml": (
        ("/builds/0/execution/trigger", _SCHEDULE),
        ("/exposes/2/contract/dq/rules/0", _A_LIMIT),
    ),
    "templates/incremental-processing/contract.fluid.yaml": (
        ("/builds/0/execution/trigger", _SCHEDULE),
    ),
    "templates/multi-source/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/0", _A_LIMIT),
        ("/exposes/0/contract/dq/rules/1", _NO_THRESHOLD),
        ("/exposes/0/contract/dq/rules/2", _A_LIMIT),
    ),
    "templates/pipeline-orchestration/contract.fluid.yaml": (
        ("/builds/0/execution/trigger", _SCHEDULE),
    ),
    "templates/testing-your-contract/contract.fluid.yaml": (
        ("/exposes/0/contract/dq/rules/0", _A_LIMIT),
    ),
}


def _odps41_said(name: str) -> str:
    """What the checkout's ODPS v4.1 export of ``name`` says on stderr after what v0.24.0 said."""
    lines: List[str] = []
    left_out = _ODPS41_LEFT_OUT.get(name, ())
    if left_out:
        lines.append(f"⚠ Left out of the {_ODPS41_NAME} document ({len(left_out)}):")
        lines += [f"  - {source}: {why}" for source, why in left_out]
    fields = [
        field
        for field in _ODPS41_DEFAULTS
        if field != "status" or name not in _ODPS41_STATES_ITS_STATUS
    ]
    lines.append(f"⚠ Written as a default in the {_ODPS41_NAME} document ({len(fields)}):")
    lines += [
        f"  - {field}: {_ODPS41_DEFAULTS[field]}. "
        "The specification requires it and the contract does not state it."
        for field in fields
    ]
    return "".join(f"{line}\n" for line in lines)


def _odps41_without_made_up_dates(text: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """v0.24.0's ``odps-v4.1.json`` without the two dates of the day it ran."""
    problems: List[str] = []
    for line in _ODPS41_DATE_LINES:
        if (text or "").count(line) != 1:
            problems.append(f"expected one {line.strip()!r} in v0.24.0's odps-v4.1.json")
        else:
            text = (text or "").replace(line, "")
    return text, problems


# The parts of an ODCS export the change to native fields moved on purpose. In
# ``fluidExtras`` each build keeps only the keys ``providers/_export_safety.py`` allow-lists
# (no connection, SQL or credentials), and a column's ``sensitivity`` and ``labels``, an
# expose's ``policy``, ``semantics`` and ``labels`` and the owner moved to their ODCS fields:
# ``classification``, ``examples``, ``relationships``, ``synonyms``,
# ``logicalTypeOptions.pattern``, ``roles``, ``support`` and ``context``; the ``nativeFromFluid``
# list in ``fluidExtras`` names which of ``roles`` and ``context`` are the contract's own. Both sides are
# read without those parts and written canonically; everything else still has to match.
# tests/providers/odcs/test_odcs_native_slots.py and tests/forge/test_exports_carry_no_secrets.py
# check the parts themselves.
_ODCS_MOVED_OUTPUTS = frozenset({"odcs.yaml", "odcs-prod.yaml", "odps.yaml"})
_ODCS_MOVED_ROOT = ("roles", "support")
_ODCS_MOVED_PROPERTY = ("classification", "examples", "relationships", "synonyms")
_EXTRAS_MOVED = {
    "root": ("builds", "build"),
    "metadata": ("owner",),
}
_EXTRAS_EXPOSE_MOVED = ("policy", "semantics", "labels")
_EXTRAS_FIELD_MOVED = ("sensitivity", "labels")


def _pruned(node: Any) -> Any:
    """``node`` without the mappings and lists that dropping parts left empty."""
    if isinstance(node, dict):
        out = {k: _pruned(v) for k, v in node.items()}
        return {k: v for k, v in out.items() if v not in ({}, [])}
    if isinstance(node, list):
        return [_pruned(item) for item in node]
    return node


def _drop_moved_extras(value: Any) -> None:
    if not isinstance(value, dict):
        return
    value.pop("nativeFromFluid", None)
    for section, keys in _EXTRAS_MOVED.items():
        for key in keys:
            (value.get(section) or {}).pop(key, None)
    for entry in (value.get("exposes") or {}).values():
        if not isinstance(entry, dict):
            continue
        for key in _EXTRAS_EXPOSE_MOVED:
            entry.pop(key, None)
        for field in (entry.get("fields") or {}).values():
            for key in _EXTRAS_FIELD_MOVED:
                if isinstance(field, dict):
                    field.pop(key, None)


def _drop_moved_property(prop: Any) -> None:
    if not isinstance(prop, dict):
        return
    for key in _ODCS_MOVED_PROPERTY:
        prop.pop(key, None)
    options = prop.get("logicalTypeOptions")
    if isinstance(options, dict):
        options.pop("pattern", None)
    for child in prop.get("properties") or []:
        _drop_moved_property(child)
    _drop_moved_property(prop.get("items"))


def _drop_moved_odcs(node: Any) -> None:
    if isinstance(node, list):
        for item in node:
            _drop_moved_odcs(item)
        return
    if not isinstance(node, dict):
        return
    if node.get("property") == "fluidExtras":
        _drop_moved_extras(node.get("value"))
    if node.get("kind") == "DataContract":
        for key in _ODCS_MOVED_ROOT:
            node.pop(key, None)
        for schema_object in node.get("schema") or []:
            if isinstance(schema_object, dict):
                schema_object.pop("context", None)
                for prop in schema_object.get("properties") or []:
                    _drop_moved_property(prop)
    for value in node.values():
        _drop_moved_odcs(value)


def _odcs_without_moved_parts(text: Optional[str]) -> Optional[str]:
    """ODCS (or a Bitol ODPS bundle holding ODCS) read without the parts that moved."""
    if text is None:
        return None
    documents = list(yaml.safe_load_all(text))
    for document in documents:
        _drop_moved_odcs(document)
    return yaml.safe_dump_all([_pruned(d) for d in documents], sort_keys=True)


def _masked(side: Any, normalise: Any, directory: str, filename: str) -> Optional[str]:
    raw = side.raw_out_file(directory, filename)
    return None if raw is None else side.mask(normalise(raw))


def _plan_digest_moved_only_by_dbt_projects(old: str, new: str) -> bool:
    """Whether the checkout's plan digests, without its ``dbtProjects`` key, to v0.24.0's.

    ``dbtProjects`` sits under ``planDigest``, so recording it moves the digest. Everything
    else in the plan must still hash to what v0.24.0 wrote: both plans are read without the
    attribution keys (:func:`_plan_without_attribution`), and the checkout's with the key
    taken out is digested the way ``fluid apply`` digests it.
    """
    from fluid_build.forge.core.plan_digest import compute_plan_digest

    old_plan, new_plan = json.loads(_plan_without_attribution(old) or old), json.loads(
        _plan_without_attribution(new) or new
    )
    without = {k: v for k, v in new_plan.items() if k != "dbtProjects"}
    return "dbtProjects" in new_plan and compute_plan_digest(without) == old_plan.get("planDigest")


def _plan_digest_of(text: str) -> str:
    """The ``planDigest`` of a plan read without the attribution keys, as the gate compares it."""
    return str(json.loads(_plan_without_attribution(text) or text).get("planDigest"))


def _with_the_checkouts_plan_digest(
    diff: Differential, directory: str, filename: str, name: str, old_file: Optional[str]
) -> Optional[str]:
    """v0.24.0's masked plan.json with the checkout's ``planDigest``, when recording
    ``dbtProjects`` is the only thing that moved it; ``old_file`` unchanged otherwise."""
    if name not in _DBT_UNBOUND_PLANS or filename != "plan.json":
        return old_file
    raw_old = diff.old.raw_out_file(directory, filename)
    raw_new = diff.new.raw_out_file(directory, filename)
    if raw_old is None or raw_new is None:
        return old_file
    if not _plan_digest_moved_only_by_dbt_projects(raw_old, raw_new):
        return old_file
    return (old_file or "").replace(_plan_digest_of(raw_old), _plan_digest_of(raw_new))


def mismatches(
    diff: Differential,
    job: str,
    directory: str,
    filename: Optional[str],
    *,
    stderr_in_any_order: bool = False,
    name: Optional[str] = None,
) -> List[str]:
    """How the v0.24.0 and the checkout's results for one job differ, masked.

    ``stderr_in_any_order`` compares the log lines as a set: the INFO line
    ``overlay_applied`` now comes from inside the one composition, so it moved
    from after ``compile_done`` to before it. Nothing else may differ. An ODCS
    export may also differ by the one line #752 moved (``_ODCS_OUTPUTS``).
    """
    found: List[str] = []
    old, new = diff.old.job(job), diff.new.job(job)
    command = job.split(".", 1)[-1]
    for key in ("rc", "exc", "stdout", "stderr"):
        a, b = old[key], new[key]
        if key == "stdout" and command == "odps41":
            a = a.replace(*_ODPS41_WROTE)
        if key in ("stdout", "stderr") and name:
            a, problems = _apply_registered(a, (name, command, key))
            found += [f"{job}: {p}" for p in problems]
        if key == "stderr" and command == "odps41" and name:
            a += _odps41_said(name)
        if key == "stderr" and stderr_in_any_order:
            a, b = "\n".join(sorted(a.splitlines())), "\n".join(sorted(b.splitlines()))
        if a != b:
            found.append(f"{job}: {key} differs\n{_diff(str(a), str(b))}")
    if filename:
        old_file, new_file = diff.old.out_file(directory, filename), diff.new.out_file(
            directory, filename
        )
        if filename.startswith("plan") and filename.endswith(".json"):
            old_file = _masked(diff.old, _plan_without_attribution, directory, filename)
            new_file = _masked(diff.new, _plan_without_attribution, directory, filename)
        if filename == "odps-v4.1.json":
            old_file = _masked(diff.old, _odps41_without_moved_parts, directory, filename)
            new_file = _masked(diff.new, _odps41_without_moved_parts, directory, filename)
        if filename == "odps-v4.1.json":
            old_file, problems = _odps41_without_made_up_dates(old_file)
            found += [f"{job}: {p}" for p in problems]
        if name:
            old_file, problems = _apply_registered(old_file, (name, command, filename))
            found += [f"{job}: {p}" for p in problems]
            old_file = _with_the_checkouts_plan_digest(diff, directory, filename, name, old_file)
        if filename in _ODCS_OUTPUTS:
            old_file = _expose_versions_promoted(old_file)
            old_file, new_file, moved = _recorded_version_moved_with_the_default(old_file, new_file)
            found += [f"{job}: {m}" for m in moved]
        if filename in _ODCS_MOVED_OUTPUTS:
            old_file = _odcs_without_moved_parts(old_file)
            new_file = _odcs_without_moved_parts(new_file)
        if old_file != new_file:
            found.append(
                f"{job}: {filename} differs\n{_diff(old_file or '<missing>', new_file or '<missing>')}"
            )
    return found


def _job_list(base: Path, corpus: Sequence[Path], custom: Dict[str, Path]) -> List[Dict[str, Any]]:
    jobs: List[Dict[str, Any]] = []

    def add(prefix: str, contract: Path, commands: Sequence[str]) -> None:
        out_dir = base / "out" / prefix
        out_dir.mkdir(parents=True, exist_ok=True)
        for command in commands:
            argv = [part.format(c=str(contract), o=str(out_dir)) for part in _COMMANDS[command][1]]
            jobs.append({"name": f"{prefix}.{command}", "cwd": str(base), "argv": argv})

    for index, contract in enumerate(corpus):
        add(f"{index:03d}", contract, _CORPUS_COMMANDS)
    for name, contract in custom.items():
        extra = _OVERLAY_COMMANDS if name in _OVERLAY_FIXTURES else ()
        add(f"c-{name}", contract, (*_CUSTOM_COMMANDS, *extra))
    return jobs


_PLACEHOLDER = re.compile(r"\{\{\s*env\.([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


def _placeholder_values(root: Path) -> Dict[str, str]:
    """A value for every ``{{ env.NAME }}`` the corpus names, for both sides alike.

    ``fluid validate`` now warns about a variable nobody set, which v0.24.0 never did, so a
    corpus run without them differs by those warnings for a reason this gate is not about.
    With the variables set, both sides render the same values and the comparison stays one of
    how a contract with no ``$ref`` is read.
    """
    names = set()
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.suffix in {".yaml", ".yml", ".json", ".sql", ".md"}:
            names.update(_PLACEHOLDER.findall(path.read_text(encoding="utf-8", errors="replace")))
    return {name: "compat-value" for name in names}


def _run_side(
    tree: Path,
    base: Path,
    jobs: List[Dict[str, Any]],
    variables: Dict[str, str],
    *,
    as_v0_24_0: bool,
    without: Tuple[str, ...] = (),
) -> "subprocess.Popen[str]":
    (base / "home").mkdir(exist_ok=True)
    (base / "driver.py").write_text(_DRIVER, encoding="utf-8")
    (base / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLUID_", *without))}
    env.pop("PYTHON_DOTENV_DISABLED", None)
    env.update(variables)
    env.update(
        PYTHONPATH=str(tree),
        PYTHONDONTWRITEBYTECODE="1",
        HOME=str(base / "home"),
        NO_COLOR="1",
        COLUMNS="400",
        TERM="dumb",
        LC_ALL="en_US.UTF-8",
        PYTHONIOENCODING="utf-8",
    )
    return subprocess.Popen(
        [
            sys.executable,
            str(base / "driver.py"),
            str(base / "jobs.json"),
            str(base / "results.json"),
            *(["--as-v0.24.0"] if as_v0_24_0 else []),
        ],
        cwd=str(base),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


@pytest.fixture(scope="module")
def differential(release_tree: Path, tmp_path_factory: pytest.TempPathFactory) -> Differential:
    """The corpus and the custom fixtures, run through v0.24.0 and through this checkout.

    Both runs read the SAME files, at the same absolute paths: a plan carries
    the contract's directory and its digest covers it, so two copies would
    differ for a reason that has nothing to do with the code. Each run writes
    only into its own directory (``--out``, and its cwd).
    """
    work = tmp_path_factory.mktemp("compat")
    corpus_root = work / "corpus"
    shutil.copytree(REPO_ROOT / "examples", corpus_root / "examples")
    shutil.copytree(REPO_ROOT / "fluid_build" / "templates", corpus_root / "templates")
    custom: Dict[str, Path] = {}
    for name, files in _custom_fixtures().items():
        for relative, text in files.items():
            target = corpus_root / "custom" / name / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        custom[name] = corpus_root / "custom" / name / next(iter(files))
    corpus = [path for path in _corpus(corpus_root) if not _opened_after(release_tree, path)]
    assert len(corpus) >= 30, f"the corpus shrank to {len(corpus)} contracts"
    before = _tree_state(corpus_root)
    variables = _placeholder_values(corpus_root)

    processes: Dict[str, "subprocess.Popen[str]"] = {}
    bases: Dict[str, Path] = {}
    for tag, tree in (("old", release_tree), ("new", REPO_ROOT)):
        bases[tag] = work / tag
        bases[tag].mkdir()
        jobs = _job_list(bases[tag], corpus, custom)
        processes[tag] = _run_side(tree, bases[tag], jobs, variables, as_v0_24_0=True)
    sides = _sides(processes, bases)
    assert sides["old"].loaded_from.is_relative_to(release_tree), sides["old"].loaded_from
    assert sides["new"].loaded_from.is_relative_to(REPO_ROOT), sides["new"].loaded_from
    assert _tree_state(corpus_root) == before, "a command wrote into the shared corpus"
    return Differential(
        sides["old"], sides["new"], [str(p.relative_to(corpus_root)) for p in corpus]
    )


def _sides(
    processes: Dict[str, "subprocess.Popen[str]"], bases: Dict[str, Path]
) -> Dict[str, Side]:
    """The results of the drivers, once each has finished."""
    sides: Dict[str, Side] = {}
    for tag, process in processes.items():
        try:
            _, stderr = process.communicate(timeout=1500)
        except subprocess.TimeoutExpired:
            process.kill()
            pytest.fail(f"the {tag} run did not finish in 25 minutes")
        base = bases[tag]
        if process.returncode != 0 or not (base / "results.json").is_file():
            pytest.fail(f"the {tag} driver failed ({process.returncode}):\n{stderr[-3000:]}")
        sides[tag] = Side(tag, base, json.loads((base / "results.json").read_text("utf-8")))
    return sides


def _tree_state(root: Path) -> Dict[str, Tuple[int, int]]:
    return {
        str(p.relative_to(root)): (p.stat().st_size, p.stat().st_mtime_ns)
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


# ── M-01 ────────────────────────────────────────────────────────────────

_OUTPUT_OF = {name: spec[0] for name, spec in _COMMANDS.items()}


@pytest.mark.slow
@pytest.mark.parametrize("command", _CORPUS_COMMANDS)
def test_m01_a_contract_without_refs_exports_as_v0_24_0_did(
    differential: Differential, command: str
) -> None:
    """bundle, ODCS, Bitol ODPS, ODPS v4.1 (without the parts that moved), validate --format json and plan."""
    found: List[str] = []
    succeeded = 0
    for index, name in enumerate(differential.corpus):
        prefix = f"{index:03d}"
        job = f"{prefix}.{command}"
        if command == "odps41" and name in _ODPS41_NOW_EXPORTS:
            rcs = (differential.old.jobs[job]["rc"], differential.new.jobs[job]["rc"])
            if rcs != (1, 0):
                found.append(f"[{name}] {job}: v0.24.0 failed and the checkout exports, not {rcs}")
            succeeded += rcs[1] == 0
            continue
        found += [
            f"[{name}] {m}"
            for m in mismatches(differential, job, prefix, _OUTPUT_OF[command], name=name)
        ]
        succeeded += differential.new.jobs[job]["rc"] == 0

    assert not found, f"{len(found)} difference(s) from v0.24.0:\n" + "\n\n".join(found[:6])
    assert succeeded >= 25, f"only {succeeded} contracts ran `{command}`: the comparison is hollow"


@pytest.mark.slow
@pytest.mark.parametrize("fixture", _OVERLAY_FIXTURES)
def test_m01_a_contract_without_refs_and_an_overlay_exports_as_v0_24_0_did(
    differential: Differential, fixture: str
) -> None:
    """The overlay path was re-plumbed (one composition); for a contract with no ref it must not move."""
    prefix = f"c-{fixture}"
    found: List[str] = []
    for command in _OVERLAY_COMMANDS:
        found += mismatches(
            differential,
            f"{prefix}.{command}",
            prefix,
            _OUTPUT_OF[command],
            stderr_in_any_order=True,
        )

    assert not found, "\n\n".join(found)
    bundled = differential.new.raw_out_file(prefix, "bundle-prod.yaml")
    assert bundled is not None and "summary-prod.csv" in bundled, "the overlay was not applied"


# ── M-08 ────────────────────────────────────────────────────────────────


def test_the_dbt_projects_digest_check_reads_past_the_attribution_keys_only() -> None:
    """The checkout's plan carries the attribution keys and ``dbtProjects``: the check that
    lets its ``planDigest`` differ from v0.24.0's sets the keys aside and nothing else, so
    the record and every other difference still count."""
    from fluid_build.forge.core.plan_digest import compute_plan_digest

    def signed(plan: Dict[str, Any]) -> str:
        return json.dumps({**plan, "planDigest": compute_plan_digest(plan)})

    def action(team: str, **keys: str) -> List[Dict[str, Any]]:
        return [{"op": "provisionDataset", "labels": {"team": team, **keys}}]

    old = {"actions": action("garden"), "mode": "amend"}
    new = {
        "actions": action("garden", fluid_product_id="garden.beds"),
        "mode": "amend",
        "attribution": {"keys": ["fluid_product_id"]},
        "dbtProjects": {"transform": {"digest": "sha256:" + "0" * 64, "files": {}}},
    }
    assert _plan_digest_moved_only_by_dbt_projects(signed(old), signed(new))
    without_record = {k: v for k, v in new.items() if k != "dbtProjects"}
    assert not _plan_digest_moved_only_by_dbt_projects(signed(old), signed(without_record))
    assert not _plan_digest_moved_only_by_dbt_projects(
        signed(old), signed({**new, "mode": "replace"})
    )
    relabelled = {**new, "actions": action("orchard", fluid_product_id="garden.beds")}
    assert not _plan_digest_moved_only_by_dbt_projects(signed(old), signed(relabelled))


@pytest.mark.slow
def test_m08_the_plan_digests_of_contracts_without_refs_are_unchanged(
    differential: Differential,
) -> None:
    compared = 0
    changed: List[str] = []
    for index, name in enumerate(differential.corpus):
        prefix = f"{index:03d}"
        old = differential.old.raw_out_file(prefix, "plan.json")
        new = differential.new.raw_out_file(prefix, "plan.json")
        assert (old is None) == (new is None), f"{name}: a plan exists on one side only"
        if old is None or new is None:
            continue
        old_plan = json.loads(_plan_without_attribution(old) or old)
        new_plan = json.loads(_plan_without_attribution(new) or new)
        compared += 1
        for key in ("planDigest", "bundleDigest"):
            if old_plan.get(key) != new_plan.get(key):
                if (
                    key == "planDigest"
                    and name in _DBT_UNBOUND_PLANS
                    and _plan_digest_moved_only_by_dbt_projects(old, new)
                ):
                    continue
                changed.append(f"{name}: {key} {old_plan.get(key)} -> {new_plan.get(key)}")

    assert not changed, "\n".join(changed)
    assert compared >= 25, f"only {compared} plans were comparable"


# ── M-09 ────────────────────────────────────────────────────────────────

_BAD = ["bad-type", "bad-root-key", "missing-expose-id", "bad-kind", "bad-build-property"]


def _json_of(stdout: str) -> Dict[str, Any]:
    return json.loads(stdout[stdout.index("{") :])


@pytest.mark.slow
@pytest.mark.parametrize("fixture", _BAD)
def test_m09_a_schema_error_in_a_contract_without_refs_reads_as_it_did(
    differential: Differential, fixture: str
) -> None:
    prefix = f"c-{fixture}"
    found: List[str] = []
    for command in ("validate", "validate-text"):
        found += mismatches(differential, f"{prefix}.{command}", prefix, None)
    assert not found, "\n\n".join(found)

    new = differential.new.jobs[f"{prefix}.validate"]
    assert new["rc"] == 1, "the fixture must be invalid, or the comparison proves nothing"
    errors = _json_of(new["stdout"])["errors"]
    assert errors, "no errors to compare"
    assert not any(
        re.match(r"[^\s:]+\.ya?ml:\d+ \(", e) for e in errors
    ), "a root-file error carries no file:line prefix: " + repr(errors)


@pytest.mark.slow
def test_m09_the_h02_message_is_exactly_the_0_24_0_one(differential: Differential) -> None:
    errors = _json_of(differential.new.jobs["c-bad-type.validate"]["stdout"])["errors"]

    assert errors == [
        "exposes[0].contract.schema[1].type: 42 is not valid under any of the given schemas"
    ]
    text = differential.new.job("c-bad-type.validate-text")["stdout"]
    assert (
        "exposes[0].contract.schema[1].type: 42 is not valid under any of the given schemas" in text
    )


# ── M-15 ────────────────────────────────────────────────────────────────


@pytest.mark.slow
def test_m15_a_json_root_with_json_fragments_exports_as_it_did(differential: Differential) -> None:
    found = mismatches(differential, "c-json-split.bundle", "c-json-split", "bundle.yaml")
    found += mismatches(differential, "c-json-split.odcs", "c-json-split", "odcs.yaml")

    assert not found, "\n\n".join(found)
    assert differential.new.jobs["c-json-split.bundle"]["rc"] == 0
    assert differential.new.jobs["c-json-split.odcs"]["rc"] == 0


@pytest.mark.slow
def test_m15_the_json_fragments_export_what_the_flat_json_contract_does(
    differential: Differential,
) -> None:
    for filename in ("bundle.yaml", "odcs.yaml"):
        split = differential.new.out_file("c-json-split", filename)
        flat = differential.new.out_file("c-json-flat", filename)
        assert split is not None and flat is not None, filename
        assert split.replace("c-json-split", "c-json-flat") == flat, _diff(flat, split)


# ── M-18 ────────────────────────────────────────────────────────────────


def _anchors_in(text: str) -> List[str]:
    return [
        f"{type(event).__name__}:{getattr(event, 'anchor', None)}"
        for event in yaml.parse(text)
        if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None)
    ]


@pytest.mark.slow
def test_m18_a_root_written_with_yaml_anchors_bundles_without_them(
    differential: Differential,
) -> None:
    found = mismatches(differential, "c-anchors.bundle", "c-anchors", "bundle.yaml")

    assert not found, "\n\n".join(found)
    bundled = differential.new.raw_out_file("c-anchors", "bundle.yaml")
    assert bundled is not None
    assert _anchors_in(bundled) == [], "the bundle wrote &anchors / *aliases"
    doc = yaml.safe_load(bundled)
    assert doc["exposes"][0]["binding"] == doc["exposes"][1]["binding"], "an alias lost its value"
    assert doc["metadata"]["owner"] == {"team": "t", "email": "t@example.com"}


# ── M-10 ────────────────────────────────────────────────────────────────

#: change -> (a regex a CHANGELOG [Unreleased] line states it with,
#:            the test file, a regex for the name of a test that pins it)
_INTENTIONAL_CHANGES: Dict[str, Tuple[str, str, str]] = {
    "keys beside $ref are merged over the target, not dropped (B-23)": (
        r"sibling",
        "tests/test_contract_refs.py",
        r"^test_sibling_keys_are_merged",
    ),
    "same-document #/ pointers are resolved (C-01)": (
        r"same-document|pointer",
        "tests/test_contract_refs.py",
        r"^test_a_pointer_names_a_place_in_the_contract",
    ),
    "a .sql / .md / ... ref is its text, never parsed (A-13)": (
        r"\.sql|text file|text target|\.md\b",
        "tests/test_contract_refs.py",
        r"^test_a_sql_target_is_its_text",
    ),
    "a YAML fragment may be a list or a scalar (A-02)": (
        r"(list|scalar)[^.\n]{0,60}(root|fragment)|(fragment|root)[^.\n]{0,60}(list|scalar)",
        "tests/test_contract_refs.py",
        r"^test_a_yaml_fragment_may_be_a_list_or_a_scalar",
    ),
    "no $ref is left in a loaded contract (a leftover is an error)": (
        r"left[- ]?over|no `?\$ref`? (is |remains|survives)|unresolved `?\$ref",
        "tests/test_contract_refs.py",
        r"^test_no_ref_survives",
    ),
    "an overlay is never dropped (F-10)": (
        r"overlay[^.\n]{0,100}(dropp|ignor|never|always)",
        "tests/test_contract_refs.py",
        r"^test_a_ref_in_the_base_no_longer_drops_the_overlay",
    ),
    "generate artifacts without --env composes fragments (F-35)": (
        r"generate artifacts",
        "tests/test_contract_refs.py",
        r"^test_generate_artifacts_reads_a_split_contract_whole",
    ),
    "an error from a fragment or an overlay names its file and line (H-03)": (
        r"file and line|names? (the|its) (fragment|file|overlay)|provenance",
        "tests/test_contract_refs.py",
        r"^test_an_error_the_overlay_brought_in_names_the_overlay",
    ),
    "fluid split keeps every comment of the root": (
        r"split[^.\n]{0,100}comment|comment[^.\n]{0,100}split",
        "tests/test_split_parts.py",
        r"^test_every_comment_of_the_root_is_kept",
    ),
    "a per-expose ODCS export carries its expose's version": (
        r"expose's `version`|expose version",
        "tests/providers/test_datamesh_manager_contract_hygiene.py",
        r"^test_(the_contract_carries_its_expose_version|odcs_version_defaults)",
    ),
    _FULL_SHARE: (
        r"mustBe: 0",
        "tests/providers/odcs/test_odcs_dq_threshold_mirroring.py",
        r"^test_full_share_means_zero_bad_rows",
    ),
    _DEFAULT_OPERATOR: (
        r"without an operator reads as `>=`",
        "tests/providers/odcs/test_odcs_dq_threshold_mirroring.py",
        r"^test_a_threshold_without_an_operator_reads_as_at_least",
    ),
    _PARTIAL_SHARE: (
        r"mirrored onto the null share",
        "tests/providers/odcs/test_odcs_dq_threshold_mirroring.py",
        r"^test_completeness_95_percent_is_at_most_5_percent_nulls",
    ),
    _WARNING_NAMES_THE_FIX: (
        r"not exported, with a warning",
        "tests/providers/test_odcs_quality_export.py",
        r"^test_the_no_quality_form_warning_names_the_fix_first",
    ),
    _ATTRIBUTION_BLOCK: (
        r"carry a versioned `attribution` block",
        "tests/attribution/test_describe_and_plan.py",
        r"^test_plan_json_carries_the_attribution_block_under_the_plan_digest",
    ),
    _DBT_PROJECT_BOUND: (
        r"binds each dbt build's project files",
        "tests/cli/test_plan_dbt_project_binding.py",
        r"^test_the_plan_says_what_it_bound",
    ),
    _QUALITY_NOT_RUN: (
        r"`fluid validate` adds one note per `contract\.quality\[\]` rule",
        "tests/cli/test_fluid_test_declared_rules_text.py",
        r"^test_validate_notes_where_a_quality_rule_runs",
    ),
    _MASKING_NOTED: (
        r"`fluid validate` notes, and `fluid plan` prints",
        "tests/iac/test_cloud_masking_warning.py",
        r"^test_validate_json_reports_it_under_notes",
    ),
    _GOVERNANCE_NOTED: (
        r"`fluid validate` adds a note",
        "tests/iac/test_governance_unenforced.py",
        r"^test_validate_json_reports_it_under_notes",
    ),
    _PROVIDER_ACTIONS_UNSCHEDULED: (
        r"names the `providerActions` it does not schedule",
        "tests/schedulers/test_schedules_lose_no_task.py",
        r"^test_provider_actions_nothing_schedules_are_refused_by_name",
    ),
    "the ODPS export writes no date the contract does not state": (
        r"no `created` or `updated` date|`details.created` and `details.updated`",
        "tests/providers/test_opds_export_honest_values.py",
        r"^test_a_date_the_contract_does_not_state_is_not_written",
    ),
    "the ODPS export names on stderr what it left out and what it wrote as a default": (
        r"names on stderr",
        "tests/providers/test_opds_export_honest_values.py",
        r"^test_the_export_names_the_defaults_on_stderr",
    ),
    "the ODPS export takes the status from lifecycle.state": (
        r"`lifecycle\.state`",
        "tests/providers/test_opds_export_honest_values.py",
        r"^test_the_status_comes_from_the_lifecycle_state",
    ),
    "fluid docs reads a contract whole, and the output changes": (
        r"fluid docs|`docs`",
        "tests/test_docs_multi_contract.py",
        r"^test_docs_reads_a_076_contract_whole",
    ),
}


def _test_names(path: Path) -> List[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return [n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)]


@pytest.mark.parametrize("change", sorted(_INTENTIONAL_CHANGES))
def test_m10_every_intentional_change_has_a_test_that_pins_it(change: str) -> None:
    _, relative, pattern = _INTENTIONAL_CHANGES[change]
    path = REPO_ROOT / relative

    assert path.is_file(), f"{relative} is gone"
    assert any(
        re.search(pattern, name) for name in _test_names(path)
    ), f"no test in {relative} matches /{pattern}/: {change} is unpinned"


def _unreleased(changelog: str) -> str:
    match = re.search(r"^## \[Unreleased\][^\n]*\n(.*?)(?=^## \[)", changelog, re.S | re.M)
    assert match, "CHANGELOG.md has no [Unreleased] section"
    return match.group(1)


def _repo_text(relative: str) -> str:
    return (REPO_ROOT / relative).read_text(encoding="utf-8")


def test_m11_the_overlay_that_the_engine_dropped_is_gone_from_code_docs_and_tests() -> None:
    """The reviewer list: what 0.24.0 pinned about an overlay next to a ``$ref`` was deliberately removed."""
    event = "contract_overlay" + "_not_applied"
    scanned = [
        p
        for root in ("fluid_build", "docs")
        for p in (REPO_ROOT / root).rglob("*")
        if p.is_file() and p.suffix in {".py", ".md", ".yaml", ".json"}
    ]
    scanned += [
        REPO_ROOT / "tests" / name
        for name in (
            "api/test_contract_load.py",
            "test_loader_refs.py",
            "test_loader_ref_confinement.py",
            "test_docs_multi_contract.py",
        )
    ]

    leftovers = [
        str(p.relative_to(REPO_ROOT))
        for p in scanned
        if event in p.read_text(encoding="utf-8", errors="replace")
    ]

    assert leftovers == []
    assert "_OVERLAY_DROPPED" not in _repo_text("tests/api/test_contract_load.py")
    assert "Known engine behaviour" not in _repo_text("docs/CONTRACT_LOADING_API.md")


def test_m11_the_docs_no_longer_say_a_ref_node_has_no_siblings() -> None:
    refs = _repo_text("docs/contract-refs.md")

    assert "whose only key is `$ref`" not in refs
    assert "left in place as written" not in refs
    assert "Keys written beside `$ref` are merged" in refs, "the doc states the new rule"
    assert "composed contract" in refs, "the doc states that pointers resolve last"


def test_m11_the_pinned_tests_state_the_new_behaviour() -> None:
    refs = _repo_text("tests/test_loader_refs.py")
    confinement = _repo_text("tests/test_loader_ref_confinement.py")

    assert "def test_ref_with_extra_keys_is_not_ref" not in refs
    assert "def test_ref_with_sibling_keys_is_a_ref" in refs
    assert "def test_same_document_refs_are_left_in_place" not in confinement
    assert "test_same_document_refs_resolve_without_confinement" in confinement
    docs_tests = _repo_text("tests/test_docs_multi_contract.py")
    assert "test_docs_reads_a_076_contract_whole" in docs_tests


# ── M-12 ────────────────────────────────────────────────────────────────

_HEAVY = ("httpx", "jsonschema", "litellm", "mcp", "requests", "google.protobuf", "pydantic")


def _clean_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("FLUID_")}
    env.pop("PYTHON_DOTENV_DISABLED", None)
    env["PYTHONPATH"] = str(REPO_ROOT)
    return env


def test_m12_the_ref_resolver_imports_nothing_heavy_at_module_scope() -> None:
    probe = (
        "import sys, json;"
        "import fluid_build.contract_refs, fluid_build.loader, fluid_build.util.ref_confinement;"
        f"print(json.dumps(sorted(m for m in {_HEAVY!r} if m in sys.modules)))"
    )

    out = subprocess.run(
        [sys.executable, "-c", probe],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=120,
    )

    assert out.returncode == 0, out.stderr
    assert json.loads(out.stdout.strip().splitlines()[-1]) == []


@pytest.mark.slow
def test_m12_sub_the_startup_budget_tests_pass() -> None:
    budget = REPO_ROOT / "tests" / "perf" / "test_startup_budget.py"
    if not budget.is_file():
        pytest.skip("tests/perf/test_startup_budget.py is not in this checkout")

    out = subprocess.run(
        # The wall-clock backstop is left out: it is meaningless beside other work (CI runs
        # tests/perf serially for that reason), while the module counts are deterministic.
        [
            sys.executable,
            "-m",
            "pytest",
            str(budget),
            "-p",
            "no:cacheprovider",
            "-q",
            "-k",
            "not wall_time",
        ],
        cwd=str(REPO_ROOT),
        env=_clean_env(),
        capture_output=True,
        text=True,
        timeout=600,
    )

    assert out.returncode == 0, (out.stdout + out.stderr)[-3000:]


# ── M-14 ────────────────────────────────────────────────────────────────


def test_m14_the_api_version_moved_with_the_provenance_field_and_overlay_dir() -> None:
    """SG-28 (characterised): the governed API gained members since 0.24.0 shipped 1.1, so it is 1.2."""
    import fluid_build.api as api

    major, minor = (int(part) for part in api.__api_version__.split("."))

    assert (major, minor) > (1, 1)
    assert hasattr(api.LoadedContract, "origin_of")
    assert "overlay_dir" in inspect.signature(api.load_contract_from_text).parameters
    assert "overlay_dir" in inspect.signature(api.load_contract_from_dict).parameters
    assert "added in 1.2" in _repo_text("docs/CONTRACT_LOADING_API.md")


def test_m14_the_provenance_field_names_the_file_and_line_of_a_value(tmp_path: Path) -> None:
    from fluid_build.api.contract import load_contract as api_load_contract

    (tmp_path / "owner.yaml").write_text("# the owner\nteam: t\nemail: t@example.com\n")
    doc = _min()
    doc["metadata"]["owner"] = {"$ref": "./owner.yaml"}
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(_yaml(doc), encoding="utf-8")
    lines = path.read_text().splitlines()
    id_line = next(i for i, line in enumerate(lines, 1) if line.startswith("id:"))

    loaded = api_load_contract(path)

    assert loaded.origin_of(["id"]) == (path.resolve(), id_line)
    assert loaded.origin_of(["metadata", "owner", "team"]) == (
        (tmp_path / "owner.yaml").resolve(),
        2,
    )


def test_m14_unresolved_refs_lists_refs_only_for_an_in_memory_form_that_cannot_read_files(
    tmp_path: Path,
) -> None:
    from fluid_build.api.contract import load_contract as api_load_contract
    from fluid_build.api.contract import load_contract_from_dict

    (tmp_path / "owner.yaml").write_text("team: t\nemail: t@example.com\n", encoding="utf-8")
    doc = _min()
    doc["metadata"]["owner"] = {"$ref": "./owner.yaml"}
    doc["description"] = {"purpose": {"$ref": "#/name"}, "usage": "u"}
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(_yaml(doc), encoding="utf-8")

    from_file = api_load_contract(path)
    unreadable = load_contract_from_dict(doc)  # no base_dir: nothing can be read
    pointers_only = _min()
    pointers_only["description"] = {"purpose": {"$ref": "#/name"}, "usage": "u"}
    from_pointers = load_contract_from_dict(pointers_only)

    assert from_file.unresolved_refs == ()
    assert from_file.contract["description"]["purpose"] == "Compat min"
    assert set(unreadable.unresolved_refs) == {"./owner.yaml", "#/name"}, "every ref stays, listed"
    assert from_pointers.unresolved_refs == ()
    assert from_pointers.contract["description"]["purpose"] == "Compat min"


def test_m14_files_list_the_source_its_fragments_then_the_overlay_and_its_fragments(
    tmp_path: Path,
) -> None:
    from fluid_build.api.contract import load_contract as api_load_contract

    (tmp_path / "fragments").mkdir()
    (tmp_path / "overlays").mkdir()
    (tmp_path / "fragments" / "owner.yaml").write_text("team: t\nemail: t@example.com\n")
    (tmp_path / "fragments" / "prod-owner.yaml").write_text("team: prod\n")
    doc = _min()
    doc["metadata"]["owner"] = {"$ref": "./fragments/owner.yaml"}
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(_yaml(doc), encoding="utf-8")
    overlay = tmp_path / "overlays" / "prod.yaml"
    overlay.write_text(
        yaml.safe_dump({"metadata": {"owner": {"$ref": "../fragments/prod-owner.yaml"}}})
    )

    loaded = api_load_contract(path, env="prod")

    assert loaded.files == (
        path.resolve(),
        (tmp_path / "fragments" / "owner.yaml").resolve(),
        overlay.resolve(),
        (tmp_path / "fragments" / "prod-owner.yaml").resolve(),
    )
    assert loaded.overlay == overlay.resolve()
    assert loaded.contract["metadata"]["owner"]["team"] == "prod"


# ── M-16 ────────────────────────────────────────────────────────────────


class Spies(NamedTuple):
    opened: List[str]
    parsed: List[str]
    finder_calls: List[Any]


@pytest.fixture
def spies(monkeypatch: pytest.MonkeyPatch) -> Spies:
    import fluid_build.util.workspace_root as workspace_root

    opened: List[str] = []
    parsed: List[str] = []
    finder_calls: List[Any] = []
    real_open, real_parse, real_find = (
        io.open,
        loader._parse_file,
        workspace_root.find_workspace_root,
    )

    def open_spy(file: Any, *args: Any, **kwargs: Any) -> Any:
        opened.append(str(file))
        return real_open(file, *args, **kwargs)

    def parse_spy(path: Path) -> Any:
        parsed.append(str(path))
        return real_parse(path)

    def find_spy(start: Optional[Path] = None) -> Any:
        finder_calls.append(start)
        return real_find(start)

    monkeypatch.setattr(io, "open", open_spy)
    monkeypatch.setattr(builtins, "open", open_spy)
    monkeypatch.setattr(loader, "_parse_file", parse_spy)
    monkeypatch.setattr(workspace_root, "find_workspace_root", find_spy)
    return Spies(opened, parsed, finder_calls)


def _no_ref_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    (root / "overlays").mkdir(parents=True)
    (root / "contract.fluid.yaml").write_text(_yaml(_min()), encoding="utf-8")
    (root / "overlays" / "prod.yaml").write_text("metadata: {owner: {team: prod}}\n")
    (tmp_path / "fluid.workspace.yaml").write_text("refRoot: .\n", encoding="utf-8")
    return (root / "contract.fluid.yaml").resolve()


@pytest.mark.parametrize("entry", ["load_contract", "load_with_overlay", "api.load_contract"])
@pytest.mark.parametrize("env", [None, "prod"])
def test_m16_a_contract_without_refs_reads_and_parses_only_its_own_files_once(
    tmp_path: Path, spies: Spies, entry: str, env: Optional[str]
) -> None:
    from fluid_build.api.contract import load_contract as api_load_contract

    path = _no_ref_project(tmp_path)

    def call() -> Any:
        if entry == "load_contract":
            return loader.load_contract(path)
        if entry == "load_with_overlay":
            return loader.load_with_overlay(path, env)
        return api_load_contract(path, env=env)

    call()  # warm the lazy imports
    spies.opened.clear()
    spies.parsed.clear()
    spies.finder_calls.clear()

    call()

    expected = ["contract.fluid.yaml"]
    if env and entry != "load_contract":
        expected.append("prod.yaml")
    assert sorted(Path(p).name for p in spies.parsed) == sorted(
        expected
    ), "each file is parsed once, and none is the workspace's"
    assert spies.finder_calls == [], "the workspace file was looked for"
    read = [Path(p).name for p in spies.opened if str(p).startswith(str(path.parent.parent))]
    assert sorted(read) == sorted(expected), "only the contract (and its overlay) is read"
    assert "fluid.workspace.yaml" not in read


def test_m16_compile_contract_parses_a_contract_without_refs_once(
    tmp_path: Path, spies: Spies
) -> None:
    path = _no_ref_project(tmp_path)
    loader.compile_contract(path)
    spies.parsed.clear()

    loader.compile_contract(path)

    assert [Path(p).name for p in spies.parsed] == ["contract.fluid.yaml"]


# ── M-17 ────────────────────────────────────────────────────────────────


def test_m17_the_loader_helpers_third_parties_import_are_still_there(tmp_path: Path) -> None:
    from fluid_build.loader import (
        _MAX_REF_DEPTH,
        REF_ROOT_ENV,
        RefConfinementError,
        RefResolutionError,
        _is_ref_node,
        _parse_ref,
        _resolve_pointer,
        _resolve_refs,
    )

    assert _MAX_REF_DEPTH == 20
    assert REF_ROOT_ENV == "FLUID_REF_ROOT"
    assert issubclass(RefConfinementError, RefResolutionError)
    assert _is_ref_node({"$ref": "./x.yaml"}) is True
    assert _is_ref_node({"x": 1}) is False
    assert _parse_ref("./a.yaml#/b/c") == ("./a.yaml", "/b/c")
    assert _parse_ref("./a.yaml") == ("./a.yaml", None)
    assert _parse_ref("#/definitions/x") == ("", "/definitions/x")
    assert _resolve_pointer({"a": [{"b": 7}]}, "/a/0/b") == 7
    with pytest.raises(RefResolutionError):
        _resolve_pointer({"a": 1}, "/missing")

    (tmp_path / "part.yaml").write_text("k: v\n", encoding="utf-8")
    tree = {"x": {"$ref": "./part.yaml"}, "list": [{"$ref": "./part.yaml"}], "keep": 1}
    assert _resolve_refs(tree, tmp_path) == {"x": {"k": "v"}, "list": [{"k": "v"}], "keep": 1}
    assert _resolve_refs(tree, tmp_path, ref_root=tmp_path) == _resolve_refs(tree, tmp_path)
    with pytest.raises(RefConfinementError):
        _resolve_refs({"x": {"$ref": "../escape.yaml"}}, tmp_path)


def test_m10_a_registered_difference_must_match_what_v0_24_0_wrote_exactly() -> None:
    key = ("templates/customer-360/contract.fluid.yaml", "odcs", "stderr")
    (reg,) = _REGISTERED_DIFFERENCES[key]
    line = f"x {reg.old} y\n"
    applied, problems = _apply_registered(line * reg.count, key)
    assert not problems and applied == f"x {reg.new} y\n" * reg.count
    # One occurrence fewer (or more) than registered is a stale registration, not a pass.
    for wrong in (reg.count - 1, reg.count + 1):
        _, problems = _apply_registered(line * wrong, key)
        assert problems and "update or remove the registration" in problems[0]
    # A contract nothing is registered for is left exactly as v0.24.0 wrote it.
    assert _apply_registered("anything", ("other.yaml", "odcs", "stderr")) == ("anything", [])


def test_m10_every_registered_difference_names_a_pinned_intentional_change() -> None:
    for regs in _REGISTERED_DIFFERENCES.values():
        for reg in regs:
            assert reg.change in _INTENTIONAL_CHANGES, reg.change


# ── since the last release ──────────────────────────────────────────────


class _Wanted(NamedTuple):
    pr: int  # the pull request that made the change
    reason: str
    contract: str  # as the comparison lists it: a path, or made/<cloud>-<form>-<version>
    command: str  # a key of _RELEASE_COMMANDS
    output: str  # "rc", "exc", "stdout", "stderr", or a file the command wrote
    old: str  # exactly what the last release wrote there; "" when it wrote nothing
    new: str  # what this tree writes instead
    count: int = 1  # how many times the last release wrote ``old``


#: The pull request that makes 0.7.7 the default. Its number is set when it is opened.
_DEFAULT_077_PR = 1

#: Every difference from LAST_RELEASE_TAG that was wanted. Nothing is masked: what the last
#: release wrote is rewritten by exactly these replacements and then compared byte for byte.
_WANTED_SINCE_LAST_RELEASE: Tuple[_Wanted, ...] = tuple(
    _Wanted(
        _DEFAULT_077_PR,
        "0.7.7 is the default version, and the example in the error names the default",
        f"examples/0.7.1/{name}.yaml",
        "validate",
        "stdout",
        old='"example": "fluidVersion: 0.7.6\\n',
        new='"example": "fluidVersion: 0.7.7\\n',
    )
    for name in (
        "ai-restricted-data",
        "backward-compatible",
        "eu-customer-data-gdpr",
        "provider-actions-workflow",
    )
)

#: name -> argv, with ``{c}`` the contract and ``{o}`` the job's own output folder.
_RELEASE_COMMANDS: Dict[str, List[str]] = {
    "validate": ["validate", "{c}", "--offline", "--format", "json"],
    "validate-text": ["validate", "{c}", "--offline"],
    "plan": ["plan", "{c}", "--out", "{o}/plan.json"],
    "bundle": ["bundle", "{c}", "--out", "{o}/bundle.yaml"],
    "odcs": ["generate", "standard", "{c}", "--format", "odcs", "--out", "{o}/odcs.yaml"],
    "odcs32": ["generate", "standard", "{c}", "--format", "odcs", "--odcs-version", "3.2.0"]
    + ["--out", "{o}/odcs.yaml"],
    "odps": ["generate", "standard", "{c}", "--format", "odps", "--out", "{o}/odps.yaml"],
    "odps41": ["generate", "standard", "{c}", "--format", "odps-v4.1"]
    + ["--out", "{o}/odps-v4.1.json"],
    "odps43": ["odps", "export", "{c}", "--spec", "odps-4.3-draft", "--out", "{o}/odps-4.3.yaml"],
    "iac": ["generate", "iac", "{c}", "--out", "{o}"],
}
#: The commands run again with ``--env prod`` for a contract that has that overlay.
_RELEASE_ENV_COMMANDS = ("validate", "plan", "bundle", "odcs", "iac")

#: Variables that would let the two trees reach, or read, an account of whoever runs this.
_CLOUD_ENV_PREFIXES = (
    "ARM_",
    "AWS_",
    "AZURE_",
    "CLOUDSDK_",
    "CONFLUENT_",
    "DATABRICKS_",
    "GCLOUD_",
    "GOOGLE_",
    "KAFKA_",
    "SCHEMA_REGISTRY_",
    "SNOWFLAKE_",
    "TF_",
)
#: What ``generate iac`` needs from the environment, the same for both trees; the addresses
#: lead nowhere (port 9 of this machine).
_CLOUD_ENV = {
    "AWS_CONFIG_FILE": os.devnull,
    "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_SHARED_CREDENTIALS_FILE": os.devnull,
    "DATABRICKS_HOST": "https://127.0.0.1:9",
    "DATABRICKS_WAREHOUSE_ID": "compat-warehouse",
    "KAFKA_BOOTSTRAP_SERVERS": "127.0.0.1:9",
}

#: One output of one command on one contract.
_Output = Tuple[str, str, str]  # (contract, command, output)


def _as_wanted(before: Optional[str], entries: Sequence[_Wanted]) -> Tuple[Optional[str], str]:
    """What the last release wrote with the listed replacements made, and what is wrong with
    the first entry that does not fit it."""
    for entry in entries:
        found = (1 if not before else 0) if entry.old == "" else (before or "").count(entry.old)
        if found != entry.count:
            return before, (
                f"#{entry.pr} ({entry.reason}) expects {entry.count} of {entry.old!r} in what "
                f"{LAST_RELEASE_TAG} wrote, found {found}: update or remove the entry"
            )
        before = entry.new if entry.old == "" else (before or "").replace(entry.old, entry.new)
    return before, ""


def _release_difference(
    before: Optional[str], after: Optional[str], entries: Sequence[_Wanted]
) -> str:
    """What is wrong about one output; "" when it is as the list says it should be. An
    output one side lacks, such as a file it did not write, is a difference."""
    what = ", ".join(f"#{e.pr} ({e.reason})" for e in entries)
    if entries and before == after:
        return f"{what} is on the list, but no longer differs: remove the entry"
    wanted, problem = _as_wanted(before, entries)
    if problem or wanted == after:
        return problem
    a = "<not written>" if wanted is None else wanted
    b = "<not written>" if after is None else after
    asked = f" after {what}" if entries else ""
    return f"differs{asked}\n{_diff(a, b, release=LAST_RELEASE_TAG)}"


def _release_differences(
    old: Dict[_Output, str], new: Dict[_Output, str], wanted: Sequence[_Wanted]
) -> Dict[_Output, str]:
    """The outputs with something wrong: a difference nothing on the list asks for, or an
    entry of the list that does not (or no longer does) describe one."""
    entries: Dict[_Output, List[_Wanted]] = {}
    for entry in wanted:
        entries.setdefault((entry.contract, entry.command, entry.output), []).append(entry)
    found = {
        key: _release_difference(old.get(key), new.get(key), entries.get(key, []))
        for key in sorted(set(old) | set(new) | set(entries))
    }
    return {key: why for key, why in found.items() if why}


def _contracts_naming_a_release(root: Path) -> List[Path]:
    """Every contract under ``examples/`` and ``templates/`` that names 0.7.1 to 0.7.6."""
    return [
        path
        for path, doc in _contract_files(root)
        if doc["fluidVersion"] in release_contracts.VERSIONS
    ]


class SinceRelease(NamedTuple):
    old: Dict[_Output, str]
    new: Dict[_Output, str]
    contracts: List[str]


def _outputs(side: Side, jobs: Dict[str, Tuple[str, str, Path]]) -> Dict[_Output, str]:
    """Exit code, streams and every file each job wrote, masked."""
    found: Dict[_Output, str] = {}
    for job, (contract, command, out_dir) in jobs.items():
        result = side.job(job)
        for name in ("rc", "exc", "stdout", "stderr"):
            found[contract, command, name] = str(result[name])
        for path in sorted(out_dir.rglob("*")):
            if path.is_file():
                text = path.read_bytes().decode("utf-8", "surrogateescape")
                found[contract, command, path.relative_to(out_dir).as_posix()] = side.mask(text)
    return found


@pytest.fixture(scope="module")
def since_release(
    last_release_tree: Path, tmp_path_factory: pytest.TempPathFactory
) -> SinceRelease:
    """Every contract that names a released 0.7, through the last release and this checkout,
    both reading the same files."""
    work = tmp_path_factory.mktemp("since_release")
    corpus_root = work / "corpus"
    shutil.copytree(REPO_ROOT / "examples", corpus_root / "examples")
    shutil.copytree(REPO_ROOT / "fluid_build" / "templates", corpus_root / "templates")
    contracts = {
        path.relative_to(corpus_root).as_posix(): path
        for path in _contracts_naming_a_release(corpus_root)
    }
    assert len(contracts) >= 40, f"the corpus shrank to {len(contracts)} contracts"
    for name, files in release_contracts.made_contracts().items():
        for relative, text in files.items():
            target = corpus_root / name / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        contracts[name] = corpus_root / name / next(iter(files))
    before = _tree_state(corpus_root)
    variables = {**_placeholder_values(corpus_root), **_CLOUD_ENV}

    processes: Dict[str, "subprocess.Popen[str]"] = {}
    bases: Dict[str, Path] = {}
    listed: Dict[str, Dict[str, Tuple[str, str, Path]]] = {}
    for tag, tree in (("old", last_release_tree), ("new", REPO_ROOT)):
        bases[tag] = work / tag
        jobs: List[Dict[str, Any]] = []
        listed[tag] = {}
        for index, (name, contract) in enumerate(contracts.items()):
            runs = [(command, argv) for command, argv in _RELEASE_COMMANDS.items()]
            if (contract.parent / "overlays" / "prod.yaml").is_file():
                runs += [
                    (f"{command}-prod", [*_RELEASE_COMMANDS[command], "--env", "prod"])
                    for command in _RELEASE_ENV_COMMANDS
                ]
            for command, argv in runs:
                job = f"{index:03d}.{command}"
                out_dir = bases[tag] / "out" / job
                out_dir.mkdir(parents=True, exist_ok=True)
                jobs.append(
                    {
                        "name": job,
                        "cwd": str(bases[tag]),
                        "argv": [a.format(c=str(contract), o=str(out_dir)) for a in argv],
                    }
                )
                listed[tag][job] = (name, command, out_dir)
        processes[tag] = _run_side(
            tree, bases[tag], jobs, variables, as_v0_24_0=False, without=_CLOUD_ENV_PREFIXES
        )
    sides = _sides(processes, bases)
    assert sides["old"].loaded_from.is_relative_to(last_release_tree), sides["old"].loaded_from
    assert sides["new"].loaded_from.is_relative_to(REPO_ROOT), sides["new"].loaded_from
    assert _tree_state(corpus_root) == before, "a command wrote into the shared corpus"
    return SinceRelease(
        _outputs(sides["old"], listed["old"]),
        _outputs(sides["new"], listed["new"]),
        list(contracts),
    )


_ALL_RELEASE_COMMANDS = (
    *_RELEASE_COMMANDS,
    *(f"{command}-prod" for command in _RELEASE_ENV_COMMANDS),
)


class TestSinceTheLastRelease:
    """A contract that names FLUID 0.7.1 to 0.7.6 gives the bytes the last release gave."""

    @pytest.mark.slow
    @pytest.mark.parametrize("command", _ALL_RELEASE_COMMANDS)
    def test_the_bytes_are_those_of_the_last_release(
        self, since_release: SinceRelease, command: str
    ) -> None:
        old = {k: v for k, v in since_release.old.items() if k[1] == command}
        new = {k: v for k, v in since_release.new.items() if k[1] == command}
        assert old and new, f"`{command}` ran on no contract"
        wanted = [e for e in _WANTED_SINCE_LAST_RELEASE if e.command == command]

        problems = _release_differences(old, new, wanted)

        shown = [f"[{c}] {command} {o}: {why}" for (c, _, o), why in problems.items()]
        assert not shown, (
            f"{len(shown)} difference(s) from {LAST_RELEASE_TAG}. A contract that names FLUID "
            "0.7.1 to 0.7.6 gives the same bytes; a change wanted on purpose is listed in "
            "_WANTED_SINCE_LAST_RELEASE.\n" + "\n\n".join(shown[:6])
        )

    @pytest.mark.slow
    @pytest.mark.parametrize("cloud", sorted(release_contracts.CLOUDS))
    def test_every_cloud_wrote_its_files_for_every_version(
        self, since_release: SinceRelease, cloud: str
    ) -> None:
        """Else two refusals of the same words would pass as two equal outputs."""
        versions = [v for v in release_contracts.VERSIONS if v >= release_contracts.CLOUDS[cloud]]
        for version in versions:
            for form in ("plain", "governed"):
                name = release_contracts.name_of(cloud, form, version)
                for side in (since_release.old, since_release.new):
                    assert side[name, "iac", "rc"] == "0", side[name, "iac", "stderr"]
                    assert '"resource"' in side[name, "iac", "main.tf.json"], name

    @pytest.mark.slow
    def test_most_contracts_ran_each_command(self, since_release: SinceRelease) -> None:
        succeeded = collections.Counter(
            command
            for (_, command, output), rc in since_release.new.items()
            if output == "rc" and rc == "0"
        )
        for command in _ALL_RELEASE_COMMANDS:
            assert succeeded[command] >= 30, f"`{command}` succeeded on {succeeded[command]} only"

    @pytest.mark.slow
    def test_every_entry_of_the_list_is_about_a_compared_contract(
        self, since_release: SinceRelease
    ) -> None:
        for entry in _WANTED_SINCE_LAST_RELEASE:
            assert entry.contract in since_release.contracts, entry
            assert entry.command in _ALL_RELEASE_COMMANDS, entry

    def test_the_list_holds_a_reason_and_a_pull_request_for_each_entry(self) -> None:
        for entry in _WANTED_SINCE_LAST_RELEASE:
            assert entry.pr > 0 and entry.reason.strip() and entry.count > 0, entry

    def test_an_unlisted_difference_fails(self) -> None:
        key = ("a.yaml", "plan", "plan.json")
        assert _release_differences({key: "x"}, {key: "x"}, []) == {}
        assert "differs" in _release_differences({key: "x"}, {key: "y"}, [])[key]
        for old, new in (({key: ""}, {}), ({}, {key: ""})):
            assert "<not written>" in _release_differences(old, new, [])[key]

    def test_a_listed_difference_passes_only_exactly_as_listed(self) -> None:
        key = ("a.yaml", "plan", "stdout")
        entry = _Wanted(1, "the banner names the shop", *key, old="Plan", new="Shop plan")
        assert _release_differences({key: "a Plan\n"}, {key: "a Shop plan\n"}, [entry]) == {}
        # Another change in the same output is not covered by the entry.
        assert (
            "after #1"
            in _release_differences({key: "a Plan\n"}, {key: "a Shop plan!\n"}, [entry])[key]
        )
        # The last release wrote it twice, not once.
        assert (
            "found 2"
            in _release_differences({key: "Plan Plan"}, {key: "Shop plan Shop plan"}, [entry])[key]
        )
        # A file only this tree writes.
        added = _Wanted(2, "a lock file is written", *key, old="", new="lock")
        assert _release_differences({}, {key: "lock"}, [added]) == {}

    def test_an_entry_that_no_longer_differs_fails(self) -> None:
        key = ("a.yaml", "plan", "stdout")
        entry = _Wanted(1, "the banner names the shop", *key, old="Plan", new="Shop plan")
        for old, new in (({key: "Plan"}, {key: "Plan"}), ({}, {})):
            assert "no longer differs" in _release_differences(old, new, [entry])[key]
