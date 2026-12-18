# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Every 0.7.7 contract the repository ships validates and plans byte for byte as it did
before the data_profile kind: each is run twice, once as it is, and once with the kind
taken out of the schema and the profile checks switched off."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List

import pytest

import fluid_build.data_profile as data_profile
from fluid_build.schema_manager import FluidSchemaManager

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
_PREVIEW = re.compile(r'^fluidVersion:\s*["\']?0\.7\.7["\']?\s*$', re.MULTILINE)
_NEW_DEFS = (
    "exposeProfile",
    "exposeProfileWindow",
    "exposeProfileColumn",
    "exposeProfileDisclosure",
)


def _contracts() -> List[Path]:
    found = []
    for pattern in ("examples/**/*.yaml", "tests/fixtures/**/*.yaml", "tests/profiler/**/*.yaml"):
        for path in ROOT.glob(pattern):
            text = path.read_text(encoding="utf-8", errors="replace")
            if _PREVIEW.search(text) and "data_profile" not in text:
                found.append(path)
    return sorted(set(found))


CONTRACTS = _contracts()


def _without_profiles(schema: Dict[str, Any]) -> Dict[str, Any]:
    """The 0.7.7 schema as it was before the kind: no enum value, no block, no if/then."""
    out = copy.deepcopy(schema)
    defs = out["$defs"]
    expose = defs["expose"]
    expose["properties"]["kind"]["enum"].remove("data_profile")
    del expose["properties"]["profile"]
    del expose["allOf"]
    expose["required"] = ["exposeId", "kind", "binding", "contract"]
    for name in _NEW_DEFS:
        del defs[name]
    return out


def _run(argv: List[str]) -> str:
    from fluid_build.cli import main

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer), contextlib.redirect_stderr(buffer):
        try:
            code = main(argv)
        except SystemExit as exc:
            code = exc.code
    return f"rc={code}\n{buffer.getvalue()}"


def _outcome(path: Path, work: Path) -> Dict[str, Any]:
    text = _run(["validate", str(path), "--offline", "--format", "json"])
    body = text[text.index("{") :] if "{" in text else text
    try:
        report = json.loads(body)
        validated: Any = {k: report.get(k) for k in ("valid", "errors", "warnings", "issues")}
    except ValueError:
        validated = text
    plan = work / "plan.json"
    if plan.exists():
        plan.unlink()
    planned = _run(["plan", str(path), "--out", str(plan)]).splitlines()[0]
    document = None
    if plan.exists():
        document = json.loads(plan.read_text(encoding="utf-8"))
        document.pop("generated_at", None)
    return {"validate": validated, "plan_rc": planned, "plan": document}


@pytest.fixture()
def before(monkeypatch: pytest.MonkeyPatch):
    """Switch the kind off: the schema without it, and no profile check or gate."""
    original = FluidSchemaManager._load_bundled_schemas

    def load(self: FluidSchemaManager) -> None:
        original(self)
        if "0.7.7" in self._bundled_schemas:
            self._bundled_schemas["0.7.7"] = _without_profiles(self._bundled_schemas["0.7.7"])

    def switch() -> None:
        monkeypatch.setattr(FluidSchemaManager, "_load_bundled_schemas", load)
        monkeypatch.setattr(data_profile, "lint_contract", lambda contract: [])
        monkeypatch.setattr(data_profile, "provider_refusals", lambda contract: [])

    return switch


def test_the_switch_takes_the_kind_out():
    schema = FluidSchemaManager()._bundled_schemas["0.7.7"]
    reduced = _without_profiles(schema)
    assert "data_profile" not in json.dumps(reduced)
    assert "exposeProfile" not in json.dumps(reduced)


def test_there_are_preview_contracts_to_compare():
    assert len(CONTRACTS) >= 10


@pytest.mark.parametrize("path", CONTRACTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_an_existing_preview_contract_is_unchanged(path, tmp_path, monkeypatch, before):
    monkeypatch.chdir(tmp_path)
    after = _outcome(path, tmp_path)
    before()
    earlier = _outcome(path, tmp_path)
    assert after == earlier


def test_the_switch_is_seen_by_validate(tmp_path, monkeypatch, before):
    monkeypatch.chdir(tmp_path)
    fixture = ROOT / "tests" / "fixtures" / "contracts" / "data_profile" / "library_loans_077.yaml"
    assert _outcome(fixture, tmp_path)["validate"]["valid"] is True
    before()
    assert _outcome(fixture, tmp_path)["validate"]["valid"] is False
