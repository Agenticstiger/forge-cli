# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a command writes, prints or logs about a 0.8.0 contract holds no mark of the form for the
engines, and no part of an extension twice.

Each command that writes a file or JSON runs on a product in each cloud, with the extensions that
protect data in it. Nothing connects anywhere, and nothing is applied to a cloud.
"""

from __future__ import annotations

import copy
import json
import logging
import socket
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build import _forge_extensions as ext
from fluid_build.cli import main
from tests.protected_product import SECRET, into_08, old_product, write

pytestmark = [pytest.mark.unit, pytest.mark.own_version]

BINDINGS: Dict[str, Dict[str, Any]] = {
    "local": {
        "platform": "local",
        "format": "csv",
        "location": {"path": "data/trips.csv", "table": "trips"},
    },
    "gcp": {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "bike-data", "dataset": "bikes", "table": "trips"},
    },
    "aws": {
        "platform": "aws",
        "format": "parquet",
        "location": {
            "bucket": "bike-data",
            "path": "trips/",
            "database": "bikes",
            "table": "trips",
            "region": "eu-west-1",
        },
    },
    "snowflake": {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "BIKES", "schema": "PUBLIC", "table": "TRIPS"},
    },
    "databricks": {
        "platform": "databricks",
        "format": "delta_table",
        "location": {"database": "bikes", "schema": "public", "table": "trips"},
    },
}
COMMANDS = [
    "validate contract.fluid.yaml --report out/report.json",
    "validate contract.fluid.yaml --format json",
    "plan contract.fluid.yaml --out out/plan.json --html out/plan.html",
    "diff contract.fluid.yaml --no-live --out out/diff.json",
    "diff contract.fluid.yaml --baseline contract.fluid.yaml --format json",
    "generate iac contract.fluid.yaml --out out/tofu",
    "generate artifacts contract.fluid.yaml --out out/artifacts",
    "generate transformation contract.fluid.yaml --out out/dbt",
    "generate dbt-tests contract.fluid.yaml --out out/schema.yml",
    "generate schedule contract.fluid.yaml --scheduler airflow --out out/dags",
    "generate ci contract.fluid.yaml --system github --out out/ci.yml",
    "generate standard contract.fluid.yaml --format odcs --out out/odcs",
    "generate standard contract.fluid.yaml --format odps-bitol --out out/odps.yaml",
    "generate standard contract.fluid.yaml --format odps-v4.1 --out out/opds.json",
    "odcs export contract.fluid.yaml --out out/one.odcs.yaml",
    "export contract.fluid.yaml --engine airflow -o out/dag",
    "bundle contract.fluid.yaml --out out/b.yaml --format yaml",
    "bundle contract.fluid.yaml --out out/b.json --format json",
    "split contract.fluid.yaml --out out/split",
    "docs --src . --out out/docs",
    "contract digest contract.fluid.yaml --json",
    "policy-check contract.fluid.yaml --format json --output out/policy.json",
    "policy-compile contract.fluid.yaml --out out/bindings.json",
    "verify contract.fluid.yaml --out out/verify.json",
    "test contract.fluid.yaml --output json",
    "contract-validation contract.fluid.yaml --output-format json --output-file out/cv.json",
    "viz-graph contract.fluid.yaml --out out/graph.dot",
    "viz-graph contract.fluid.yaml --format json --out out/graph.json",
    "viz-graph contract.fluid.yaml --provider-actions --format json --out out/actions.json",
    "mcp output-port list contract.fluid.yaml --json",
    "mcp output-port doctor contract.fluid.yaml --expose-id trips --json",
    "datamesh-manager publish contract.fluid.yaml --dry-run --with-contract",
    "publish contract.fluid.yaml --dry-run --target fluid-command-center --format json",
    "secrets check contract.fluid.yaml --json",
    "compute classes contract.fluid.yaml --json",
]


#: Where the states of a profile of an output in each cloud are kept.
STATES: Dict[str, Dict[str, Any]] = {
    "aws": {"platform": "aws", "location": {"bucket": "bike-data", "path": "profile/"}},
    "gcp": {"platform": "gcp", "location": {"bucket": "bike-data", "path": "profile/"}},
}
WITH = ["masks", "rules", "profile"]


def product(platform: str, held: str) -> Dict[str, Any]:
    """The bike hire in ``platform``: with ``masks``, a landing build and a topic; with the
    ``rules``, consumers, keys and placeholders alone, which every cloud can hold; or with a
    ``profile`` beside them."""
    old = old_product()
    trips = old["exposes"][0]
    trips["binding"] = copy.deepcopy(BINDINGS[platform])
    profile = old["exposes"][1]
    profile["binding"] = {**profile["binding"], **STATES.get(platform, {})}
    if held != "masks":
        del trips["policy"]["privacy"]["masking"]
        old["exposes"] = [trips, profile] if held == "profile" else [trips]
        del old["builds"]
    return into_08(old)


def _twice(node: Any, path: str = "") -> Iterator[str]:
    """The place of each object that has a part of Forge's table in an extension and at its
    place of 0.7.7 as well."""
    if isinstance(node, list):
        for index, item in enumerate(node):
            yield from _twice(item, f"{path}/{index}")
    if not isinstance(node, dict):
        return
    held = node.get("extensions")
    for name, content in held.items() if isinstance(held, dict) else ():
        rows = ext._entries()[name]["moves"] if name in ext.names() else []
        for row in rows:
            if row["new"].split("/")[0] not in (content or {}) or "core" in row or "where" in row:
                continue
            at: Any = node
            for step in row["old"].split("/"):
                at = at.get(step) if isinstance(at, dict) else None
            if at is not None:
                yield f"{path}: {row['old']}"
    for key, value in node.items():
        yield from _twice(value, f"{path}/{key}")


def _documents(text: str, suffix: str) -> Iterator[Any]:
    try:
        if suffix == ".json":
            yield json.loads(text)
        elif suffix in (".yaml", ".yml"):
            yield from yaml.safe_load_all(text)
    except (ValueError, yaml.YAMLError):
        return


@pytest.fixture
def work(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    for name in ("home", "work", "work/out"):
        (tmp_path / name).mkdir()
    for variable, value in {
        "HOME": str(tmp_path / "home"),
        "COLUMNS": "200",
        "DMM_API_KEY": "example-key-not-real",  # pragma: allowlist secret - made up
        "FLUID_DISTORTION_MARKERENV": SECRET,
        "FLUID_DISTORTION_SECRET": SECRET,
        "AWS_EC2_METADATA_DISABLED": "true",
        "AWS_CONFIG_FILE": "/dev/null",
        "AWS_SHARED_CREDENTIALS_FILE": "/dev/null",
        "AWS_REGION": "eu-west-1",
        "AWS_ACCOUNT_ID": "000000000001",
        "DATABRICKS_WAREHOUSE_ID": "0123456789abcdef",  # pragma: allowlist secret - made up
        "NO_GCE_CHECK": "true",
    }.items():
        monkeypatch.setenv(variable, value)
    for variable in ("FLUID_PROVIDER", "AWS_PROFILE", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(variable, raising=False)

    def refused(*_args: Any, **_more: Any) -> None:
        raise OSError("no test of the output connects anywhere")

    monkeypatch.setattr(socket.socket, "connect", refused)
    monkeypatch.setattr(socket, "getaddrinfo", refused)
    monkeypatch.chdir(tmp_path / "work")
    return tmp_path / "work"


def _said(
    work: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> List[Tuple[str, str]]:
    """``(where, the text)`` of everything that a command wrote, printed or logged."""
    out = capsys.readouterr()
    found = [("stdout.json", out.out), ("stderr", out.err)]
    found += [(f"log {r.name}", repr(vars(r))) for r in caplog.records]
    for folder in (work, work.parent / "home"):
        for path in sorted(folder.rglob("*")):
            if path.is_file() and path != work / "contract.fluid.yaml":
                text = path.read_bytes().decode("utf-8", errors="replace")
                found.append((str(path.relative_to(work.parent)), text))
    return found


@pytest.mark.parametrize("held", WITH)
@pytest.mark.parametrize("platform", BINDINGS)
@pytest.mark.parametrize("command", COMMANDS)
def test_no_output_holds_the_form_for_the_engines(
    work: Path,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    command: str,
    platform: str,
    held: str,
) -> None:
    write(work, product(platform, held))
    caplog.set_level(logging.DEBUG)

    try:
        main(command.split())
    except SystemExit as stopped:
        assert stopped.code != 2, "the command line is not one: " + capsys.readouterr().err[-300:]

    for where, text in _said(work, capsys, caplog):
        assert ext.READ_MARK not in text, where
        assert SECRET not in text, where
        for document in _documents(text, Path(where).suffix):
            assert list(_twice(document)) == [], where


def test_a_landing_and_what_follows_it_write_no_mark(
    work: Path, capsys: pytest.CaptureFixture[str], caplog: pytest.LogCaptureFixture
) -> None:
    """The records of a run on this machine: a landing with masks, its check, records masked by
    hand and a released profile."""
    made = product("local", "masks")
    made["exposes"] = made["exposes"][:1]
    made["requiredExtensions"] = [ext.PLACEHOLDERS, ext.PRIVACY]
    masks = made["exposes"][0]["extensions"][ext.PRIVACY]["masking"]
    del masks[1]["params"]["secretKeyring"]
    write(work, made)
    caplog.set_level(logging.DEBUG)

    for command in (
        "apply contract.fluid.yaml --yes --mode amend-and-build",
        "verify contract.fluid.yaml --out out/verify.json",
        "mask contract.fluid.yaml --in in --out out/masked",
        "test contract.fluid.yaml --output json",
    ):
        main(command.split())
    found = _said(work, capsys, caplog)

    assert any("runs" in where and where.endswith(".json") for where, _text in found)
    for where, text in found:
        assert ext.READ_MARK not in text and SECRET not in text, where
        for document in _documents(text, Path(where).suffix):
            assert list(_twice(document)) == [], where


@pytest.mark.parametrize(
    "platform, held",
    [*((each, "rules") for each in BINDINGS if each != "local"), *((e, "profile") for e in STATES)],
)
def test_the_commands_write_what_is_looked_at(work: Path, platform: str, held: str) -> None:
    """A plan and a drift report of each cloud are there, with steps in them."""
    write(work, product(platform, held))

    assert main("diff contract.fluid.yaml --no-live --out out/diff.json".split()) == 0
    assert main("plan contract.fluid.yaml --out out/plan.json".split()) == 0

    drift = json.loads(Path("out/diff.json").read_text(encoding="utf-8"))
    assert drift["desired_actions"]
    plan = json.loads(Path("out/plan.json").read_text(encoding="utf-8"))
    assert plan["actions"] and plan["contract"] == product(platform, held)


def test_a_part_that_stands_twice_is_found() -> None:
    read = ext.for_engines(product("gcp", "masks"))

    found = list(_twice(json.loads(json.dumps(read))))

    assert any(each.endswith(": privacy") for each in found), found
    assert any(each.endswith(": placeholders") for each in found), found
    assert list(_twice(ext.as_written(read))) == []
