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
from typing import Any, Dict, Iterator, List, Sequence, Tuple

import pytest
import yaml

from fluid_build.cli import build_parser

pytestmark = pytest.mark.unit

PLAIN = "Zq7wvNk3pLm9"  # pragma: allowlist secret
ENCODED = "p%40ss/w4Tq9xR2"  # pragma: allowlist secret
#: What a leak is found by: the plain password, and the part of the other after its "/".
MARKERS = (PLAIN, "w4Tq9xR2")  # pragma: allowlist secret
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
    """A ``$ref`` outside the ref root, under a key that is itself the URL."""
    doc = _contract()
    doc["metadata"][_url("members")] = {"$ref": "../../elsewhere.yaml"}
    return doc


VARIANTS = {
    "contract": _contract,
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
    _case("verify", "ids", "verify", C),
    _case("status", "contract", "status"),
    _case("status-ids", "ids", "status"),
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
]

#: Output that still carries the password, each with where it comes from. Strict: a case
#: that is fixed fails here until it moves to the list above. None is open.
_OPEN: List[Tuple[Case, str]] = []

CASES = _REPORTS + _YAML_ERRORS + _REFUSED_REFS


def _run(tmp_path: Path, argv: Sequence[str], text: str) -> Tuple[str, Dict[str, str]]:
    """``(stdout and stderr, files written)`` of ``fluid argv`` in a directory holding ``text``."""
    work, home = tmp_path / "work", tmp_path / "home"
    work.mkdir()
    home.mkdir()
    (work / C).write_text(text, encoding="utf-8")
    (work / "suggestion.json").write_text('{"contract_id": "x", "fields": []}', encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("FLUID_", "AWS_", "DMM_"))}
    env.update(HOME=str(home), COLUMNS="400", TERM="dumb", NO_COLOR="1")
    done = subprocess.run(
        [sys.executable, "-c", "import sys; from fluid_build.cli import main; sys.exit(main())"]
        + list(argv),
        cwd=work,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    written = {}
    for root in (work, home):
        for path in root.rglob("*"):
            if path.is_file() and path not in (work / C, work / "suggestion.json"):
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
    printed, written = _run(tmp_path, argv, text)

    assert not _holds_password(printed), f"standard output or error of {argv}:\n{printed}"
    leaked = [
        name
        for name, content in written.items()
        if _holds_password(content) and not any(fnmatch.fnmatch(name, g) for g in copies)
    ]
    assert not leaked, f"{argv} wrote the password into {leaked}"


def test_the_marker_finds_a_password_a_table_folded() -> None:
    """The check itself: a value folded over table rows, or colored, is still found."""
    assert _holds_password("│ postgresql://gym:Zq7w │\n│ vNk3pLm9@db.gym │")
    assert _holds_password("\x1b[31m" + _url("x") + "\x1b[0m")
    assert not _holds_password(_url("x", "***REDACTED***"))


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
    working_directory = sorted(
        name for name, parser in _leaves(build_parser(), ()) if _reads_the_working_contract(parser)
    )
    unlisted = sorted(
        name
        for name, parser in _leaves(build_parser(), ())
        if (_reads_a_contract(parser) or _reads_the_working_contract(parser))
        and name not in driven
        and name not in _NOT_DRIVEN
    )
    print("commands that read the contract in the working directory:", working_directory)
    assert not unlisted, f"add a case, or a reason in _NOT_DRIVEN, for: {unlisted}"
    names = {name for name, _ in _leaves(build_parser(), ())}
    assert sorted(set(_NOT_DRIVEN) - names) == [], "_NOT_DRIVEN names no such command"
