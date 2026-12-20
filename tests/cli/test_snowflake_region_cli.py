# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Snowflake region check through the ``fluid`` commands.

``examples/snowflake/smoke`` with a Snowflake region the region tables used to lack passes
``fluid validate --strict``, as it did before the region check: such a region was a warning,
and a strict validate (``fluid ship`` validates strictly) failed on it. The tables now know
those regions, and a region they do not know is a note at the plan, not a warning.

``fluid generate iac`` reads the contract filled in from the environment and never shows a
region value it cannot vouch for, in its output or in the module's region check (the table
COMMENT carries the rendered contract, as it does every field).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

import fluid_build.cli as cli_mod

pytestmark = pytest.mark.unit

_SMOKE = Path(__file__).resolve().parents[2] / "examples" / "snowflake" / "smoke"


def _smoke(region: Any) -> Dict[str, Any]:
    contract = yaml.safe_load((_SMOKE / "contract.fluid.yaml").read_text(encoding="utf-8"))
    for expose in contract["exposes"]:
        if expose["binding"]["platform"] == "snowflake":
            expose["binding"]["location"]["region"] = region
    return contract


def _write(tmp_path: Path, contract: Dict[str, Any]) -> str:
    path = tmp_path / "contract.fluid.yaml"
    path.write_text(yaml.safe_dump(contract, sort_keys=False), encoding="utf-8")
    return str(path)


@pytest.fixture()
def smoke_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """The variables the smoke example names, set to neutral values; the run in ``tmp_path``."""
    text = (_SMOKE / "contract.fluid.yaml").read_text(encoding="utf-8")
    for name in set(re.findall(r"\{\{\s*env\.([A-Z0-9_]+)\s*\}\}", text)):
        monkeypatch.setenv(name, f"SHELF_{name}"[:60])
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "shelforg-shelfacct")
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "region",
    [
        "AZURE_USGOVVIRGINIA",
        "AZURE_USGOVARIZONA",
        "AZURE_QATARCENTRAL",
        "AZURE_ITALYNORTH",
        "AZURE_POLANDCENTRAL",
        "AZURE_SPAINCENTRAL",
        "qatarcentral",
        # One no table knows yet: a note at the plan, not a warning.
        "AZURE_SHELFREGION",
    ],
)
def test_the_smoke_example_passes_strict_validate(
    region: str, smoke_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(smoke_env, _smoke(region))
    rc = cli_mod.main(["validate", path, "--strict", "--offline"])
    captured = capsys.readouterr()
    assert rc == 0, captured.out[-3000:] + captured.err[-3000:]


def test_strict_validate_still_refuses_a_region_no_account_can_be_in(
    smoke_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _write(smoke_env, _smoke("EU"))
    rc = cli_mod.main(["validate", path, "--strict", "--offline"])
    captured = capsys.readouterr()
    assert rc == 1
    assert "multi-region" in captured.out + captured.err


#: No region name, and no shape the output redactor knows: only the region check can keep it out.
_NOT_A_REGION = "shelf 0123456789abcdef value"
#: Reads as a region name, but no table knows it.
_LOOKS_LIKE_ONE = "shelfregionnine"


def test_generate_iac_refuses_a_filled_in_region_without_showing_it(
    smoke_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SHELF_REGION", _NOT_A_REGION)
    path = _write(smoke_env, _smoke("{{ env.SHELF_REGION }}"))
    out = smoke_env / "iac"
    rc = cli_mod.main(["generate", "iac", path, "--provider", "snowflake", "--out", str(out)])
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert rc != 0
    assert "binding.location.region" in text
    assert _NOT_A_REGION not in text
    assert not (out / "main.tf.json").exists()


def test_generate_iac_writes_no_unknown_region_into_the_check(
    smoke_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SHELF_REGION", _LOOKS_LIKE_ONE)
    path = _write(smoke_env, _smoke("{{ env.SHELF_REGION }}"))
    out = smoke_env / "iac"
    rc = cli_mod.main(["generate", "iac", path, "--provider", "snowflake", "--out", str(out)])
    captured = capsys.readouterr()
    assert rc == 0, captured.out[-3000:] + captured.err[-3000:]
    module = json.loads((out / "main.tf.json").read_text(encoding="utf-8"))
    data = json.dumps(module["data"])
    assert _LOOKS_LIKE_ONE not in data and _LOOKS_LIKE_ONE.upper() not in data
    assert "sha256(" in data
    assert _LOOKS_LIKE_ONE not in captured.out + captured.err


def test_generate_iac_refuses_a_region_whose_variable_reads_as_a_secret(
    smoke_env: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SHELF_REGION_TOKEN", _LOOKS_LIKE_ONE)
    path = _write(smoke_env, _smoke("{{ env.SHELF_REGION_TOKEN }}"))
    rc = cli_mod.main(["generate", "iac", path, "--provider", "snowflake"])
    captured = capsys.readouterr()
    text = captured.out + captured.err
    assert rc != 0
    assert "SHELF_REGION_TOKEN" in text
    assert _LOOKS_LIKE_ONE not in text
