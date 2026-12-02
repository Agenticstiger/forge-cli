# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every ``examples/databricks-*`` contract, through the commands its README gives.

Each example is copied into a scratch workspace and run with the real ``fluid``
entry point, ``tofu`` and the databricks/databricks provider against the
in-process stand-in workspace (``_fake_databricks.FakeDatabricks``), with no
Databricks account or credential: ``validate --strict``, ``generate iac
--validate``, ``doctor --live``, ``apply``, a second plan that is empty, ``diff``
and ``verify``. A new ``examples/databricks-*`` directory is covered without an
edit here; the floor keeps the discovery honest.

The stand-in has every catalog the example names, as a workspace must: the
catalog is the workspace's, and ``fluid apply`` creates only the schema and the
tables in it.

Skipped unless ``tofu`` is on PATH; ``tofu init`` needs the registry, a provider
cache or a filesystem mirror for ``databricks/databricks``.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import pytest
import yaml

from fluid_build.iac import runner
from fluid_build.testing.cli import run_fluid as run_fluid_in_process

from ._databricks_cli import (  # noqa: F401 (plugin_cache is a fixture)
    apply_contract,
    isolate_workspace,
    plugin_cache,
    run_fluid,
)
from ._fake_databricks import FakeDatabricks

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.databricks,
    pytest.mark.skipif(runner.tofu_path() is None, reason="tofu binary not installed"),
]

EXAMPLES_DIR = Path(__file__).resolve().parents[2] / "examples"
EXAMPLES = sorted(p.parent.name for p in EXAMPLES_DIR.glob("databricks-*/contract.fluid.yaml"))
MIN_EXAMPLES = 1


def _tables(document: Dict[str, Any]) -> List[Tuple[str, Dict[str, Any]]]:
    """Each Databricks expose's ``catalog.schema.table`` and the expose itself."""
    found = []
    for expose in document.get("exposes") or []:
        binding = expose.get("binding") or {}
        if binding.get("platform") != "databricks":
            continue
        loc = binding.get("location") or {}
        found.append((f"{loc['database']}.{loc['schema']}.{loc['table']}", expose))
    return found


def _reader_groups(expose: Dict[str, Any]) -> List[str]:
    readers = ((expose.get("policy") or {}).get("authz") or {}).get("readers") or []
    return sorted(r.split(":", 1)[1] for r in readers if r.startswith("group:"))


def test_the_databricks_examples_are_found() -> None:
    assert len(EXAMPLES) >= MIN_EXAMPLES, EXAMPLES
    for name in EXAMPLES:
        assert (EXAMPLES_DIR / name / "README.md").is_file(), f"{name}: no README.md"


@pytest.fixture(params=EXAMPLES)
def example(request) -> Dict[str, Any]:
    path = EXAMPLES_DIR / request.param / "contract.fluid.yaml"
    return {"name": request.param, "path": path, "document": yaml.safe_load(path.read_text())}


@pytest.fixture
def fake(example) -> Iterator[FakeDatabricks]:
    catalogs = tuple(sorted({name.split(".")[0] for name, _ in _tables(example["document"])}))
    server = FakeDatabricks(catalogs=catalogs).start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def workspace(monkeypatch, tmp_path: Path, fake: FakeDatabricks, plugin_cache: str) -> Path:
    """The stand-in as the only workspace reachable: no profile, no real host or token."""
    isolate_workspace(
        monkeypatch,
        tmp_path,
        host=fake.endpoint,
        warehouse_id=fake.warehouse_id,
        plugin_cache=plugin_cache,
    )
    return tmp_path


def test_the_example_runs_from_validate_to_verify(example, workspace, fake, capfd) -> None:
    contract = str(shutil.copy(example["path"], workspace / "contract.fluid.yaml"))
    tables = _tables(example["document"])
    assert tables, f"{example['name']}: no Databricks expose"

    rc, out = run_fluid(capfd, "validate", contract, "--strict")
    assert rc == 0, out

    rc, out = run_fluid(capfd, "generate", "iac", contract, "--out", "iac", "--validate")
    assert rc == 0, out
    assert "OpenTofu validation passed" in out
    module = (workspace / "iac" / "main.tf.json").read_text(encoding="utf-8")
    # The emitted module names the workspace and its credential nowhere: both come from
    # the environment when the module runs.
    assert "dapi-fake-token" not in module and fake.endpoint not in module
    for name, _ in tables:
        assert json.dumps(name.split(".")[-1]) in module, name

    rc, out, err = run_fluid_in_process(
        capfd, "doctor", "--contract", contract, "--operation", "apply", "--live", "--json"
    )
    assert rc == 0, out + err
    identity = [r for r in json.loads(out)["live_checks"] if r["check"] == "databricks-identity"]
    assert [r["status"] for r in identity] == ["ok"], identity
    assert "dapi-fake-token" not in out + err

    # The README's one step outside fluid: the catalog is the workspace's, so an admin of
    # the catalog gives each reader group USE CATALOG on it.
    for name, expose in tables:
        for group in _reader_groups(expose):
            fake.grant_catalog(name.split(".")[0], group, "USE_CATALOG")

    rc, out = apply_contract(capfd, contract)
    assert rc == 0, out
    for name, expose in tables:
        declared = [c["name"] for c in expose["contract"]["schema"]]
        assert [c["name"] for c in fake.tables[name]["columns"]] == declared, name
        granted = fake.grants.get(("table", name), {})
        assert {g: granted.get(g) for g in _reader_groups(expose)} == {
            g: ["SELECT"] for g in _reader_groups(expose)
        }, granted

    rc, out = apply_contract(capfd, contract, "--mode", "dry-run")
    assert rc == 0, out
    assert "tofu plan: +0 ~0 -0" in out

    rc, out = run_fluid(capfd, "diff", contract, "--out", "diff.json", "--exit-on-drift")
    assert rc == 0, out
    report = json.loads((workspace / "diff.json").read_text(encoding="utf-8"))
    statuses = {e.get("target"): e.get("status") for e in report["live"]["exposes"]}
    assert statuses == {f"databricks:{name}": "match" for name, _ in tables}, statuses

    rc, out = run_fluid(
        capfd, "verify", contract, "--strict", "--require-every-port", "--out", "verify.json"
    )
    assert rc == 0, out
    results = json.loads((workspace / "verify.json").read_text(encoding="utf-8"))["results"]
    assert {r["table_id"]: r["status"] for r in results.values()} == {
        name: "match" for name, _ in tables
    }, results
    assert fake.unknown == [], fake.unknown


def test_verify_names_the_catalog_grant_a_reader_still_lacks(example, workspace, fake, capfd):
    """What the README says before its admin step: apply names the grant, verify fails on it."""
    contract = str(shutil.copy(example["path"], workspace / "contract.fluid.yaml"))
    tables = _tables(example["document"])
    readers = sorted({g for _, expose in tables for g in _reader_groups(expose)})
    if not readers:
        pytest.skip(f"{example['name']}: no reader group")
    catalog = tables[0][0].split(".")[0]

    rc, out = apply_contract(capfd, contract)
    assert rc == 0, out
    assert "USE CATALOG" in out, out

    rc, out = run_fluid(capfd, "verify", contract, "--strict")
    assert rc != 0, out
    for group in readers:
        assert f"GRANT USE CATALOG ON CATALOG `{catalog}` TO `{group}`" in out, out
