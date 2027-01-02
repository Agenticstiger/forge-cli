# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""No command prints, writes or sends the password of a URL that a contract holds.

Each case runs the real command on a contract with a password in a URL, in rejected fields,
in ids and paths, or on a YAML line that fails to parse, and reads back standard output,
standard error and every file the run wrote. The contract's own copies (a bundle, an export,
generated code) are the contract, so they are named as such here and nowhere else.

A command that reads a contract is driven here or listed with the reason it is not: see
:func:`test_every_command_that_reads_a_contract_is_driven_or_listed`.
"""

from __future__ import annotations

import argparse
import fnmatch
import inspect
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

import pytest
import yaml

from fluid_build.cli import build_parser

pytestmark = pytest.mark.unit

PLAIN = "Zq7wvNk3pLm9"  # pragma: allowlist secret
ENCODED = "p%40ss/w4Tq9xR2"  # pragma: allowlist secret
#: What the check looks for in the output: the plain password, and both halves of the other
#: (before and after its "/"), as written and as the URL decodes it.
MARKERS = (PLAIN, "w4Tq9xR2", "p%40ss", "p@ss")  # pragma: allowlist secret
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
#: Spaces and box drawing, so a value that a table folded over lines is still found.
_LAYOUT = re.compile("[\\s─-╿|]")


def _url(tag: str, password: str = PLAIN) -> str:
    return "postgresql://gym:" + password + "@db.gym.example/" + tag


def _contract() -> Dict[str, Any]:
    return {
        "fluidVersion": "0.7.6",
        "kind": "DataProduct",
        "id": "gym.members_v1",
        "name": "Gym members " + _url("name"),
        "description": "Members. " + _url("desc", ENCODED),
        "domain": "gym",
        "metadata": {"layer": "Bronze", "owner": {"team": "front-desk"}},
        "exposes": [
            {
                "exposeId": "members",
                "kind": "table",
                "binding": {
                    "platform": "local",
                    "format": "parquet",
                    "location": {"path": "output/members.parquet"},
                },
                "contract": {
                    "schema": [{"name": "member", "type": "VARCHAR"}],
                    "dq": {
                        "rules": [
                            {
                                "id": "known_member",
                                "type": "valid_values",
                                "selector": "member",
                                "severity": "error",
                                "values": [_url("dqvalue")],
                            }
                        ]
                    },
                },
            }
        ],
    }


def _rejected() -> Dict[str, Any]:
    """Fields the schema rejects, so each refusal quotes the value."""
    doc = _contract()
    expose = doc["exposes"][0]
    expose["kind"] = _url("kind")
    expose["version"] = _url("version", ENCODED)
    expose["contract"]["dq"]["rules"][0]["type"] = _url("ruletype", ENCODED)
    doc["metadata"]["tags"] = [_url("tag")]
    return doc


def _ids() -> Dict[str, Any]:
    """A password in what reports are keyed by: ids, the declared path and a column name."""
    doc = _contract()
    expose = doc["exposes"][0]
    doc["id"] = _url("id")
    expose["exposeId"] = _url("expose", ENCODED)
    expose["binding"]["location"]["path"] = _url("path")
    expose["contract"]["schema"][0]["name"] = _url("column")
    # A sensitive column with nothing protecting it: the policy check names it.
    expose["contract"]["schema"][0]["sensitivity"] = "pii"
    expose["contract"]["dq"]["rules"][0]["selector"] = _url("column")
    return doc


def _unparsable_meta() -> str:
    """Unparsable, with a key that makes ``fluid ide validate`` read it as a contract."""
    return "meta: x\n" + _unparsable()


def _unparsable() -> str:
    """The password on the line that fails to parse, long enough for the snippet to cut it."""
    return (
        "fluidVersion: 0.7.6\nkind: DataProduct\nid: gym.members_v1\n"
        f"name: Gym members\ndescription: {_url('yaml')}: [unclosed\n"
    )


def _unknown_keys() -> Dict[str, Any]:
    """A key the schema does not know, which is itself the URL, and a platform that is one."""
    doc = _contract()
    doc[_url("unknownkey")] = "x"
    doc["exposes"][0]["binding"]["platform"] = _url("platform")
    return doc


def _refused_ref() -> Dict[str, Any]:
    """A ``$ref`` beyond the ref root, under a key that is itself the URL."""
    doc = _contract()
    doc["metadata"][_url("members")] = {"$ref": "../../elsewhere.yaml"}
    return doc


def _valid() -> Dict[str, Any]:
    """A contract the schema accepts, with a password in its name and in a declared path."""
    doc = _contract()
    del doc["exposes"][0]["contract"]["dq"]["rules"][0]["values"]
    doc["exposes"][0]["binding"]["location"]["path"] = _url("path")
    return doc


def _snowflake_build(**resources: Any) -> Dict[str, Any]:
    """A contract with one Snowflake build, whose id holds a password."""
    doc = _contract()
    doc["fluidVersion"] = "0.7.7"
    doc["builds"] = [
        {
            "id": "load " + _url("build"),
            "execution": {"runtime": {"platform": "snowflake", "resources": resources}},
        }
    ]
    return doc


def _unknown_class() -> Dict[str, Any]:
    """A build that names a compute class no policy defines, which is itself the URL."""
    return _snowflake_build(computeClass=_url("class", ENCODED))


def _compute_policy(warehouse: str) -> str:
    """The compute policy ``fluid compute`` reads, with a password in its free text."""
    small = {
        "description": "Front desk loads. " + _url("policy"),
        "warehouses": {"dev": warehouse, "prod": "FRONT_DESK_WH"},
    }
    policy = {
        "fluidComputePolicy": 1,
        "environments": ["dev", "prod"],
        "defaultEnvironment": "dev",
        "snowflake": {"defaultClass": "small", "classes": {"small": small}},
    }
    return yaml.safe_dump(policy, sort_keys=False)


VARIANTS = {
    "contract": _contract,
    "snowflake-build": _snowflake_build,
    "unknown-class": _unknown_class,
    "valid": _valid,
    "rejected": _rejected,
    "ids": _ids,
    "unknown-keys": _unknown_keys,
    "refused-ref": _refused_ref,
    "unparsable": _unparsable,
    "unparsable-meta": _unparsable_meta,
}

C = "contract.fluid.yaml"

#: ``(case, variant, argv, copies)``: ``copies`` are the files the command writes as the
#: contract itself (globs against the path under the working directory).
Case = Tuple[str, str, Tuple[str, ...], Tuple[str, ...]]


def _case(name: str, variant: str, *argv: str, copies: Sequence[str] = ()) -> Case:
    return name, variant, argv, tuple(copies)


_REPORTS: List[Case] = [
    _case("test-table", "rejected", "test", C),
    _case("test-table-ids", "ids", "test", C),
    _case("test-json", "rejected", "test", C, "--output", "json"),
    _case("test-junit", "rejected", "test", C, "--output", "junit"),
    _case("test-text-file", "rejected", "test", C, "--output-file", "report.txt"),
    _case("test-json-file", "ids", "test", C, "--output", "json", "--output-file", "r.json"),
    _case("test-junit-file", "rejected", "test", C, "--output", "junit", "--output-file", "r.xml"),
    _case("test-strict-no-data", "rejected", "test", C, "--no-data", "--strict"),
    _case("validation-table", "rejected", "contract-validation", C),
    _case("validation-table-ids", "ids", "contract-validation", C),
    _case("validation-json", "ids", "contract-validation", C, "--output-format", "json"),
    _case("validation-text-file", "rejected", "contract-validation", C, "--output-file", "cv.txt"),
    _case(
        "validation-json-file",
        "rejected",
        "contract-validation",
        C,
        "--output-format",
        "json",
        "--output-file",
        "cv.json",
    ),
    _case("diff", "ids", "diff", C),
    _case("diff-json", "ids", "diff", C, "--format", "json"),
    _case("policy-check", "ids", "policy", "check", C, "-o", "policy.json"),
    _case("policy-check-alias", "ids", "policy-check", C, "--format", "text"),
    _case(
        "datamesh-dry-run",
        "contract",
        "datamesh-manager",
        "publish",
        C,
        "--dry-run",
        "--api-key",
        "unused",
    ),
    _case("docs", "ids", "docs", "--src", ".", "--out", "site"),
    _case(
        "odps-export", "rejected", "odps", "export", C, "--out", "odps.json", copies=["odps.json"]
    ),
    _case(
        "odps-draft-report",
        "rejected",
        "odps",
        "export",
        C,
        "--spec",
        "odps-4.3-draft",
        "--out",
        "odps.json",
        "--report",
        "mapping.yaml",
        copies=["odps.json"],
    ),
    _case(
        "odps-draft-report-ids",
        "ids",
        "odps",
        "export",
        C,
        "--spec",
        "odps-4.3-draft",
        "--out",
        "odps.json",
        "--report",
        "mapping.json",
        copies=["odps.json"],
    ),
    _case("verify", "ids", "verify", C),
    _case("verify-out", "ids", "verify", C, "--out", "v.json"),
    _case("status", "contract", "status"),
    _case("status-ids", "ids", "status"),
    _case(
        "validate-report",
        "rejected",
        "validate",
        "b.tgz",
        "--report",
        "vr.json",
        copies=["b.tgz"],
    ),
    _case(
        "apply-report", "rejected", "apply", C, "--mode", "dry-run", "--yes", "--report", "a.html"
    ),
    _case("plan-out", "valid", "plan", C, "--out", "plan.json", copies=["plan.json"]),
    _case("diff-out", "ids", "diff", C, "--out", "diff.json"),
    _case("policy-check-alias-out", "ids", "policy-check", C, "-o", "pc.json"),
    _case("odcs-validate-report", "ids", "odcs", "validate", C, "--report", "ov.json"),
    _case(
        "dbt-tests-coverage",
        "ids",
        "generate",
        "dbt-tests",
        C,
        "--coverage-out",
        "cov.json",
        copies=["schema.yml"],
    ),
    _case("market", "ids", "market"),
    _case("workspace-info", "ids", "workspace", "info"),
    _case("mcp-list", "unknown-keys", "mcp", "output-port", "list", C),
    _case("mcp-list-json", "unknown-keys", "mcp", "output-port", "list", C, "--json"),
    _case("mcp-doctor", "unknown-keys", "mcp", "output-port", "doctor", C),
    _case("mcp-doctor-json", "unknown-keys", "mcp", "output-port", "doctor", C, "--json"),
    _case("mcp-serve", "ids", "mcp", "output-port", "serve", C),
    _case("doctor", "unknown-keys", "doctor", "--contract", C),
    _case("validate-json", "unknown-keys", "validate", C, "--format", "json"),
    _case("validate-sarif", "unknown-keys", "validate", C, "--format", "sarif"),
    _case("ship-report", "rejected", "ship", C, "--yes", "--until", "validate"),
]

_YAML_ERRORS: List[Case] = [
    _case(f"yaml-{'-'.join(argv[:2]).rstrip('-')}", "unparsable", *argv)
    for argv in (
        ("validate", C),
        ("plan", C),
        ("apply", C, "--mode", "dry-run", "--yes"),
        ("test", C),
        ("contract-validation", C),
        ("verify", C),
        ("diff", C),
        ("bundle", C),
        ("contract", "digest", C),
        ("contract", "upgrade", C),
        ("secrets", "check", C),
        ("policy", "check", C),
        ("generate", "iac", C),
        ("docs", "--src", ".", "--out", "site"),
        ("contract", "migrate-product-type", "--root", ".", "--check"),
        ("contract", "apply-suggestion", "suggestion.json", "--target", C),
        ("forge", "data-model", "validate", C),
        ("odcs", "validate", C),
        ("odcs", "import", C),
        ("odps", "validate", C),
        ("odps", "import", C),
        ("odps-bitol", "validate", C),
        ("compute", "resolve", C),
        ("preview", "create", C, "--pr", "7"),
        ("preview", "destroy", C, "--pr", "7"),
        ("preview", "sweep", C, "--expired", "--dry-run"),
        ("preview", "list", C, "--live"),
    )
] + [
    _case("yaml-ide-validate", "unparsable-meta", "ide", "validate", C),
    _case(
        "yaml-viz-mesh",
        "unparsable",
        "viz-graph",
        "--mesh",
        "--mesh-root",
        ".",
        "--format",
        "dot",
        "--force",
        "--output",
        "mesh.dot",
    ),
]

#: The commands that load a contract, on one whose ``$ref`` is refused: the refusal names the
#: JSON pointer of the ``$ref``, and a key of the contract is part of it.
_REFUSED_REFS: List[Case] = [
    _case("ref-validate", "refused-ref", "validate", C),
    _case("ref-validate-json", "refused-ref", "validate", C, "--format", "json"),
    _case("ref-validate-sarif", "refused-ref", "validate", C, "--format", "sarif"),
    _case("ref-plan", "refused-ref", "plan", C),
    _case("ref-apply", "refused-ref", "apply", C, "--mode", "dry-run", "--yes"),
    _case("ref-bundle", "refused-ref", "bundle", C),
    _case("ref-test", "refused-ref", "test", C),
    _case("ref-policy-check", "refused-ref", "policy", "check", C),
    _case("ref-verify", "refused-ref", "verify", C),
    _case("ref-diff", "refused-ref", "diff", C),
    _case("ref-doctor", "refused-ref", "doctor", "--contract", C),
    _case("ref-ship", "refused-ref", "ship", C, "--yes", "--until", "validate"),
    _case("ref-generate-iac", "refused-ref", "generate", "iac", C),
    _case("ref-compute-resolve", "refused-ref", "compute", "resolve", C),
    _case("ref-contract-upgrade", "refused-ref", "contract", "upgrade", C),
]

#: Output that still carries the password, each with where it comes from. Strict: a case
#: that is fixed fails here until it moves to the list above. None is open.
_OPEN: List[Tuple[Case, str]] = []

#: ``retention sweep`` reads the contract's id and ``retention`` block and reports them (the
#: product it declares for, a refused key, where the declaration came from).
_RETENTION: List[Case] = [
    _case("retention-sweep-ids", "ids", "retention", "sweep"),
    _case("retention-sweep-ids-json", "ids", "retention", "sweep", "--json"),
    _case("retention-sweep-named", "ids", "retention", "sweep", C),
    _case("retention-sweep-named-json", "ids", "retention", "sweep", C, "--json"),
    _case("retention-sweep-keys", "unknown-keys", "retention", "sweep", C),
    _case("retention-sweep-keys-json", "unknown-keys", "retention", "sweep", C, "--json"),
]

#: ``compute`` reads the policy beside the contract and prints its free text, a value it
#: refuses, and the build ids and class names of the contract.
_COMPUTE: List[Case] = [
    _case("compute-classes", "ids", "compute", "classes"),
    _case("compute-classes-json", "ids", "compute", "classes", C, "--json"),
    _case("compute-classes-refused", "ids", "compute", "classes"),
    _case("compute-resolve", "snowflake-build", "compute", "resolve", C),
    _case("compute-resolve-json", "snowflake-build", "compute", "resolve", C, "--json"),
    _case("compute-resolve-unknown-class", "unknown-class", "compute", "resolve", C),
]

#: ``preview`` quotes the platform of a binding it cannot copy, and a refused ``$ref``. Every
#: case stops at the contract, before a connection is opened. ``list`` alone reads only the
#: records of earlier previews; ``--live`` makes it load the contract.
_PREVIEW: List[Case] = [
    _case("preview-create", "unknown-keys", "preview", "create", C, "--pr", "7"),
    _case("preview-destroy", "unknown-keys", "preview", "destroy", C, "--pr", "7"),
    _case("preview-sweep", "unknown-keys", "preview", "sweep", C, "--expired", "--dry-run"),
    _case("preview-list", "unknown-keys", "preview", "list", C, "--live"),
    _case("preview-create-ref", "refused-ref", "preview", "create", C, "--pr", "7"),
    _case("preview-destroy-ref", "refused-ref", "preview", "destroy", C, "--pr", "7"),
    _case("preview-sweep-ref", "refused-ref", "preview", "sweep", C, "--expired", "--dry-run"),
    _case("preview-list-ref", "refused-ref", "preview", "list", C, "--live"),
]

CASES = _REPORTS + _YAML_ERRORS + _REFUSED_REFS + _RETENTION + _COMPUTE + _PREVIEW

#: What a case must print: it would otherwise pass by failing before it reads the policy, or
#: before it reads the binding.
_PRINTS = {
    "compute-classes": "snowflake classes (default: small)",
    "compute-classes-json": '"description": "Front desk loads. ',
    "compute-classes-refused": "warehouses.dev",
    "compute-resolve": "small (policy default) -> FRONT_DESK_WH in dev",
    "compute-resolve-json": '"warehouse": "FRONT_DESK_WH"',
    "compute-resolve-unknown-class": "computeClass",
    "preview-create": "a preview copies Snowflake schemas only",
    "preview-destroy": "a preview copies Snowflake schemas only",
    "preview-sweep": "a preview copies Snowflake schemas only",
    "preview-list": "a preview copies Snowflake schemas only",
}


def _beside(name: str, argv: Sequence[str]) -> Dict[str, str]:
    """The files a case reads beside the contract: ``compute`` reads the policy at the root."""
    if argv[0] != "compute":
        return {}
    refused = name == "compute-classes-refused"
    return {"fluid.compute.yaml": _compute_policy(_url("wh") if refused else "FRONT_DESK_WH")}


#: Cases that must write the report file their option names: the case would otherwise pass
#: by failing before the file is written. The plan is built from the contract and applied
#: from, so its own values are the contract's.
_WRITES = {
    "odps-draft-report": "mapping.yaml",
    "odps-draft-report-ids": "mapping.json",
    "validate-report": "vr.json",
    "plan-out": "plan.json",
    "verify-out": "v.json",
    "diff-out": "diff.json",
    "odcs-validate-report": "ov.json",
    "dbt-tests-coverage": "cov.json",
    "policy-check": "policy.json",
    "test-json-file": "r.json",
}


#: Commands a case runs first, in the same directory: ``validate --report`` reads a bundle.
#: What they write is the contract's own copy (a bundle), named in the case's ``copies``.
_BEFORE: Dict[str, Tuple[Tuple[str, ...], ...]] = {
    "validate-report": (("bundle", C, "--format", "tgz", "--out", "b.tgz"),),
}


def _run(
    tmp_path: Path,
    argv: Sequence[str],
    text: str,
    before: Sequence[Sequence[str]] = (),
    beside: Optional[Dict[str, str]] = None,
) -> Tuple[str, Dict[str, str]]:
    """``(stdout and stderr, files written)`` of ``fluid argv`` in a directory holding ``text``
    and the files ``beside`` it, after the ``before`` commands have run there."""
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    (work / C).write_text(text, encoding="utf-8")
    (work / "suggestion.json").write_text('{"contract_id": "x", "fields": []}', encoding="utf-8")
    given = [work / C, work / "suggestion.json"]
    for name, content in (beside or {}).items():
        (work / name).write_text(content, encoding="utf-8")
        given.append(work / name)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLUID_", "AWS_", "DMM_"))}
    env.update(HOME=str(home), COLUMNS="400", TERM="dumb", NO_COLOR="1")

    def fluid(args: Sequence[str]) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            [sys.executable, "-c", "import sys; from fluid_build.cli import main; sys.exit(main())"]
            + list(args),
            cwd=work,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )

    for first in before:
        fluid(first)
    done = fluid(argv)
    written = {}
    for root in (work, home):
        for path in root.rglob("*"):
            if path.is_file() and path not in given:
                written[path.relative_to(root).as_posix()] = path.read_bytes().decode(
                    "utf-8", "replace"
                )
    return done.stdout + done.stderr, written


def _holds_password(text: str) -> bool:
    squeezed = _LAYOUT.sub("", _ANSI.sub("", text))
    return any(marker in squeezed for marker in MARKERS)


@pytest.mark.parametrize(
    "case",
    [pytest.param(c, id=c[0]) for c in CASES]
    + [
        pytest.param(c, id=c[0], marks=pytest.mark.xfail(strict=True, reason=why))
        for c, why in _OPEN
    ],
)
def test_no_output_holds_the_password(tmp_path: Path, case: Case) -> None:
    _name, variant, argv, copies = case
    made = VARIANTS[variant]()
    text = made if isinstance(made, str) else yaml.safe_dump(made, sort_keys=False)
    printed, written = _run(tmp_path, argv, text, _BEFORE.get(_name, ()), _beside(_name, argv))

    assert not _holds_password(printed), f"standard output or error of {argv}:\n{printed}"
    holding = [
        name
        for name, content in written.items()
        if _holds_password(content) and not any(fnmatch.fnmatch(name, g) for g in copies)
    ]
    assert not holding, f"{argv} wrote the password into {holding}"
    if _name in _WRITES:
        assert _WRITES[_name] in written, f"{argv} wrote {sorted(written)}"
    if _name in _PRINTS:
        assert _PRINTS[_name] in _ANSI.sub("", printed), f"{argv} printed:\n{printed}"


def test_the_marker_finds_a_password_a_table_folded() -> None:
    """The check itself: a value folded over table rows, or colored, is still found."""
    assert _holds_password("│ postgresql://gym:Zq7w │\n│ vNk3pLm9@db.gym │")
    assert _holds_password("\x1b[31m" + _url("x") + "\x1b[0m")
    assert not _holds_password(_url("x", "***REDACTED***"))
    # Either half of the other password, as written or decoded, is found alone.
    for half in ("p%40ss", "p@ss", "w4Tq9xR2"):
        assert _holds_password(f"value {half} here")


# ── every command that reads a contract ─────────────────────────────────────

#: Commands that read a contract and are not driven above, each with the reason.
_NOT_DRIVEN = {
    # The output is the contract, or code and documents made from it.
    "bundle": "the bundle is the contract (its parse errors are driven)",
    "split": "writes the contract's own fragments",
    "product-add": "edits the contract itself",
    "export": "writes orchestrator code from the contract",
    "export-opds": "writes the contract as OPDS",
    "odps export": "writes the contract as ODPS (driven for its log lines)",
    "odps-bitol export": "writes the contract as ODPS",
    "odcs export": "writes the contract as ODCS",
    "generate iac": "writes infrastructure code (its parse errors are driven)",
    "generate transformation": "writes transformation code from the contract",
    "generate schedule": "writes schedule code from the contract",
    "generate ci": "writes CI files",
    "generate standard": "writes the contract as a standard",
    "generate dbt-tests": "writes dbt tests from the contract",
    "generate vector": "writes vector store code from the contract",
    "generate flink": "writes Flink SQL from the contract",
    "generate pyspark-schema": "writes PySpark schema code from the contract",
    "generate artifacts": "writes the contract's artifacts",
    "scaffold-composer": "writes DAG code from the contract",
    "generate-airflow": "writes DAG code from the contract",
    "viz-graph": "writes a diagram of the contract",
    # Reads a contract only to act on a service, which these tests do not run.
    "publish": "sends the contract to a catalog, which is what it is for",
    "genie apply": "needs a Databricks workspace",
    "datamesh-manager publish": "driven with --dry-run; a real publish sends the contract",
    "datamesh-manager promote": "needs a Data Mesh Manager",
    "datamesh-manager status": "needs a Data Mesh Manager",
    "policy apply": "reads compiled bindings, not a contract",
    "policy-apply": "reads compiled bindings, not a contract",
    # Read a contract and print little of it; their parse errors are the loader's.
    "contract-tests": "prints schema signatures; its parse errors are the loader's",
    "mask": "needs data; its parse errors are the loader's",
    "profile": "needs data; its parse errors are the loader's",
    "privacy-audit": "needs data; its parse errors are the loader's",
    "ide lsp completions": "an editor protocol over the loader",
    "policy compile": "writes bindings from the contract",
    "policy-compile": "writes bindings from the contract",
    "workspace version create": "stores a copy of the contract",
    "workspace version list": "lists the stored copies by version",
    "workspace changes create": "stores a copy of the contract",
    "verify-signature": "checks a bundle's signature and prints digests",
    "agents list": "reads forge's own run records, not a contract",
    "agents prune": "deletes forge's own run records",
    "agents show": "reads forge's own run records, not a contract",
    "runs receipt record": "takes a release and a verification report, not a contract",
    "scaffold-ide": "writes editor files",
    "stats": "reads forge's own run records; a contract it cannot parse is skipped",
    # Name ./contract.fluid.yaml in their module and print nothing of it.
    "init": "writes a new project; names the file only as the one it creates",
    "demo": "writes a demo project; names the file only as the one it creates",
    "provider-init": "writes provider files; names the file only in its next steps",
    "odps info": "prints the ODPS standard's own facts",
    "datamesh-manager list": "lists what the service holds",
    "datamesh-manager get": "reads one product from the service",
    "datamesh-manager delete": "acts on the service",
    "datamesh-manager teams": "lists the service's teams",
    "datamesh-manager wipe": "acts on the service",
    "datamesh-manager list-contracts": "lists what the service holds",
    "datamesh-manager get-contract": "reads one contract from the service",
    "datamesh-manager delete-contract": "acts on the service",
    "secrets login": "stores a credential for a store; reads no contract",
    "secrets verify": "checks a store's credential; reads no contract",
    "secrets rotate": "rotates a stored credential; reads no contract",
}

#: Argument names under which a command takes a contract, or a directory or file that may be one.
_CONTRACT_DESTS = (
    "contract",
    "contracts",
    "contract_files",
    "target",
    "root",
    "mesh_root",
    "path",
    "file",
    "src",
    "odcs_file",
    "odps_file",
)


def _leaves(parser: argparse.ArgumentParser, path: Tuple[str, ...]) -> Iterator[Tuple[str, Any]]:
    subs = [a for a in parser._actions if isinstance(a, argparse._SubParsersAction)]
    if not subs:
        yield " ".join(path), parser
        return
    for action in subs:
        seen = set()
        for name, child in action.choices.items():
            if id(child) not in seen:
                seen.add(id(child))
                yield from _leaves(child, path + (name,))


def _reads_a_contract(parser: argparse.ArgumentParser) -> bool:
    return any(
        action.dest in _CONTRACT_DESTS
        or "--contract" in action.option_strings
        or (not action.option_strings and action.dest == "bundle")
        for action in parser._actions
    )


def _reads_the_working_contract(parser: argparse.ArgumentParser) -> bool:
    """A command with no contract argument whose module names ``contract.fluid.yaml``.

    Such a command reads the contract in the working directory without being given it, which
    :func:`_reads_a_contract` cannot see from the arguments.
    """
    func = parser.get_default("func")
    module = inspect.getmodule(func) if func is not None else None
    if module is None or _reads_a_contract(parser):
        return False
    try:
        return C in inspect.getsource(module)
    except (OSError, TypeError):
        return False


def _driven() -> Iterator[str]:
    names = [name for name, _ in _leaves(build_parser(), ())]
    for _case_name, _variant, argv, _copies in CASES + [c for c, _why in _OPEN]:
        words = " ".join(a for a in argv if not a.startswith("-"))
        for name in names:
            if words == name or words.startswith(name + " "):
                yield name


def test_every_command_that_reads_a_contract_is_driven_or_listed() -> None:
    """A new command that reads a contract fails here until it is driven above or listed."""
    driven = set(_driven())
    unlisted = sorted(
        name
        for name, parser in _leaves(build_parser(), ())
        if (_reads_a_contract(parser) or _reads_the_working_contract(parser))
        and name not in driven
        and name not in _NOT_DRIVEN
    )
    assert not unlisted, f"add a case, or a reason in _NOT_DRIVEN, for: {unlisted}"
    names = {name for name, _ in _leaves(build_parser(), ())}
    assert sorted(set(_NOT_DRIVEN) - names) == [], "_NOT_DRIVEN names no such command"


# ── every report file a command can be told to write ────────────────────────

#: Report-file options that no case sets, each with the reason.
_REPORT_OPTIONS_NOT_DRIVEN = {
    "import --out-report": "an importer: it reads a source system, not a contract",
    "market --output": "needs a configured catalog; without one it prints setup help and writes nothing",
    "ship --report-dir": "a directory; the default one is read back by ship-report",
    "viz-plan --out": "renders a plan file, not a contract",
    "profile --out": "needs data; the profile holds statistics",
    "privacy-audit --out": "needs data; the audit holds statistics",
    "generate ci --out": "writes CI files, which are not a report of the contract",
    "generate standard --out": "writes the contract as a standard",
    "odps import --out": "writes the FLUID contract an ODPS document converts to",
    "odps-bitol export --output": "writes the contract as ODPS",
    "odcs export --output": "writes the contract as ODCS",
    "odcs import --output": "writes the FLUID contract an ODCS document converts to",
    "datamesh-manager promote --verify-report": "reads reports; it writes none",
    "forge data-model dump-ddl --output": "writes DDL from a model, not a report",
    "runs receipt record --report": "reads a report; it writes none",
    "policy compile --out": "writes bindings from the contract",
    "policy-compile --out": "writes bindings from the contract",
    "marketplace instantiate --output": "writes a contract from a template",
    "validate-artifacts --report": "reads emitted artifacts, not a contract",
    "contract upgrade --out": "writes the upgraded contract, which is the contract",
    "schedule-sync --report": "needs a scheduler",
}

_REPORT_WORDS = re.compile(r"report|junit|log-file|output-file|sarif|coverage-out")
_OUTPUT_NAMES = {"--out", "--output", "-o", "-O"}
_NOT_A_FILE = re.compile(r"director|folder|\bdir\b|format|workspace root|parent", re.I)
_REPORT_KIND = re.compile(
    r"report|diff|plan|verif|audit|profile|summary|result|policy|bindings|json|html|svg|file",
    re.I,
)


def _report_options() -> Iterator[Tuple[str, Tuple[str, ...]]]:
    """``(command, spellings)`` for each option of a command that names a file to write.

    Decided by name and help text: an option is one when its name says report, junit, log
    file, output file, sarif or coverage, or it is ``--out``/``--output``/``-o`` and its
    help names a file of a report's kind; a directory, a format and an overlay are not.
    """
    for name, parser in _leaves(build_parser(), ()):
        for action in parser._actions:
            options = action.option_strings
            if not options or action.nargs == 0 or "--overlay" in options:
                continue
            if any("format" in o for o in options):
                continue
            help_text = action.help or ""
            named = any(_REPORT_WORDS.search(o) for o in options)
            generic = bool(_OUTPUT_NAMES & set(options)) and bool(_REPORT_KIND.search(help_text))
            a_directory = any("dir" in o for o in options) or (
                _NOT_A_FILE.search(help_text) and "file" not in help_text
            )
            if named or (generic and not a_directory):
                yield name, tuple(sorted(options, key=len, reverse=True))


def _set_in_a_case(command: str, spellings: Sequence[str]) -> bool:
    words = command.split()
    return any(
        list(argv[: len(words)]) == words
        and any(a.split("=")[0] in spellings for a in argv[len(words) :])
        for _case_name, _variant, argv, _copies in CASES
    )


def test_every_report_file_option_is_driven_or_listed() -> None:
    """An option that writes a report is set in a case, where the file is read back, or listed."""
    found = sorted(set(_report_options()))
    assert len(found) > 20, "the walk found no report options"
    unlisted = sorted(
        f"{c} {o[0]}"
        for c, o in found
        if not _set_in_a_case(c, o) and f"{c} {o[0]}" not in _REPORT_OPTIONS_NOT_DRIVEN
    )
    assert not unlisted, f"set it in a case, or list a reason, for: {unlisted}"
    names = {f"{c} {o[0]}" for c, o in found}
    assert sorted(set(_REPORT_OPTIONS_NOT_DRIVEN) - names) == [], "a listed option is not found"
