# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A stage returns what it wrote on stdout as it wrote it.

The text a command prints is masked by the command's own printing, so ``StageResult.stdout`` is
not changed again. The logged text, the artifact read error and the excerpt of an unparsable
report are masked where they are placed in a result.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED_VALUE = "Hunter2value9"  # pragma: allowlist secret

CONTRACT = """\
fluidVersion: "0.7.1"
kind: DataProduct
id: gold.sample.orders_v1
name: orders
metadata:
  layer: Gold
  owner:
    team: data
description: "Auth token: expires hourly"
exposes:
  - exposeId: orders
    kind: table
    binding:
      platform: local
      format: csv
      location:
        path: runtime/orders.csv
    contract:
      schema:
        - name: id
          type: string
x-connection:
  password: '{{ secret.db_password }}'
  url: postgres://app:${DB_PASS}@db.example.net/x
"""

REFERENCES = (
    "{{ secret.db_password }}",
    "postgres://app:${DB_PASS}@db.example.net/x",
    "Auth token: expires hourly",
)


@pytest.fixture(autouse=True)
def held(monkeypatch):
    from fluid_build.observability import secret_redactor as redactor

    monkeypatch.setattr(redactor, "_known_secret_set", set(redactor._known_secret_set))
    monkeypatch.setattr(redactor, "_known_secrets", tuple(redactor._known_secrets))
    assert redactor.register_secret(HELD)


def _stage(body):
    return SimpleNamespace(__name__="fluid_build.cli.fake_stage_for_masking", run=body)


@pytest.mark.asyncio
@pytest.mark.parametrize("fmt", ["yaml", "json"])
async def test_bundle_on_stdout_keeps_references(tmp_path, fmt):
    from fluid_build import engine

    contract = tmp_path / "contract.fluid.yaml"
    contract.write_text(CONTRACT)

    result = await engine.bundle(contract, output_format=fmt, out="-")

    assert result.exit_code == 0, result.stderr
    for reference in REFERENCES:
        assert reference in result.stdout, result.stdout
    assert "REDACTED" not in result.stdout
    if fmt == "json":
        assert json.loads(result.stdout)["x-connection"]["password"] == "{{ secret.db_password }}"


@pytest.mark.asyncio
async def test_stage_stdout_is_returned_as_written():
    from fluid_build import engine

    text = f"note: {HELD} password=Hunter2value9\n"  # pragma: allowlist secret

    def body(_ns, _log):
        sys.stdout.write(text)
        return 0

    result = await engine._run_sync_stage("fake", _stage(body), argparse.Namespace())

    assert result.stdout == text


@pytest.mark.asyncio
async def test_stage_logged_text_is_masked():
    from fluid_build import engine

    def body(_ns, _log):
        logging.getLogger("fluid_build.cli.fake_stage_for_masking").info("connected with %s", HELD)
        print(f"password={KEYED_VALUE}", file=sys.stderr)  # pragma: allowlist secret
        return 0

    result = await engine._run_sync_stage("fake", _stage(body), argparse.Namespace())

    assert HELD not in result.stderr
    assert KEYED_VALUE not in result.stderr
    assert "connected with" in result.stderr


@pytest.mark.asyncio
async def test_unparsable_report_text_is_masked(monkeypatch):
    from fluid_build import engine
    from fluid_build.cli import validate as stage

    def body(_ns, _log):
        print(f"not json {HELD} password={KEYED_VALUE}")  # pragma: allowlist secret
        return 0

    monkeypatch.setattr(stage, "run", body)

    result = await engine.validate("c.fluid.yaml")

    for key in ("report_parse_error", "report_raw_excerpt"):
        text = result.artifacts[key]
        assert HELD not in text and KEYED_VALUE not in text, text
    assert "not json" in result.artifacts["report_raw_excerpt"]
