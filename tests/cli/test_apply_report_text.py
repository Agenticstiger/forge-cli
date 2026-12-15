# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply``'s HTML report shows the contract's name and the run id as text."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path

import pytest

from fluid_build.cli.apply import _write_apply_report

pytestmark = pytest.mark.unit

_MARKUP = "<img src=x onerror=alert(document.domain)>"


def _write(tmp_path: Path, fmt: str, name: str, run_id: str) -> str:
    report = tmp_path / f"apply_report.{fmt}"
    _write_apply_report(
        args=argparse.Namespace(report=str(report), report_format=fmt),
        contract={"id": "library.loans", "name": name},
        result={"applied": 1, "failed": 0},
        success=True,
        execution_id=run_id,
        total_time=1.0,
        logger=logging.getLogger(__name__),
    )
    return report.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("name", "run_id", "shown"),
    [
        (
            _MARKUP,
            'run-7"><b>',
            (
                "<p>Contract: &lt;img src=x onerror=alert(document.domain)&gt;</p>",
                "<p>Execution ID: run-7&quot;&gt;&lt;b&gt;</p>",
            ),
        ),
        (
            "Library loans",
            "run-7",
            ("<p>Contract: Library loans</p>", "<p>Execution ID: run-7</p>"),
        ),
    ],
    ids=["markup", "plain"],
)
def test_the_html_report_shows_the_name_and_the_run_id_as_text(
    tmp_path: Path, name: str, run_id: str, shown: tuple
) -> None:
    page = _write(tmp_path, "html", name, run_id)
    assert "<img" not in page and "<b>" not in page
    for line in shown:
        assert line in page
    assert json.loads(_write(tmp_path, "json", name, run_id))["contract"] == name
