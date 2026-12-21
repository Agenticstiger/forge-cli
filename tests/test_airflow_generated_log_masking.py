# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The runtime log line of a generated Airflow task names its parameters only.

A task the renderer cannot map to an operator becomes a ``PythonOperator`` whose callable
logs the action and its parameters. The line names the parameters; the values stay in the
generated file as a string constant and are never logged.
"""

from __future__ import annotations

import ast
from typing import Any, List

import pytest

from fluid_build.schedulers.airflow import render_dag

HELD = "held_value_k7Qx2m"  # pragma: allowlist secret
KEYED = "password=Hunter2value9"  # pragma: allowlist secret
URLED = "postgres://svc:Hunter2value9@db.example.net/app"  # pragma: allowlist secret

PARAMS = {"name": "s", "token": HELD, "dsn": URLED, "extra": KEYED}


def _render() -> str:
    contract = {
        "id": "example.log_masking",
        "name": "Log masking",
        "provider": "aws",
        "orchestration": {
            "schedule": "0 2 * * *",
            "engine": "airflow",
            "tasks": [
                {
                    "taskId": "unmapped",
                    "type": "provider_action",
                    "action": "aws.kinesis.create_stream",
                    "params": PARAMS,
                }
            ],
        },
    }
    return render_dag(
        contract,
        provider="aws",
        provider_config={"account_id": "123456789012", "region": "eu-west-1"},
        allow_unmapped=True,
    )


class _Logger:
    def __init__(self) -> None:
        self.lines: List[str] = []

    def warning(self, message: Any, *args: Any) -> None:
        self.lines.append(str(message) % args if args else str(message))


def _run_callable(source: str) -> List[str]:
    """Evaluate the generated ``python_callable`` of the task with a capturing logger."""
    tree = ast.parse(source)
    lambdas = [
        kw.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "PythonOperator"
        for kw in node.keywords
        if kw.arg == "python_callable" and isinstance(kw.value, ast.Lambda)
    ]
    assert len(lambdas) == 1
    logger = _Logger()
    expr = ast.Expression(lambdas[0])
    ast.fix_missing_locations(expr)
    ns = {"logger": logger}
    eval(compile(expr, "<generated>", "eval"), ns)()  # noqa: S307
    return logger.lines


def test_generated_log_line_does_not_print_parameter_values():
    lines = _run_callable(_render())
    assert len(lines) == 1
    line = lines[0]
    for value in (HELD, "Hunter2value9", "db.example.net"):
        assert value not in line
    assert "Action: aws.kinesis.create_stream" in line


def test_generated_log_line_names_the_parameters():
    (line,) = _run_callable(_render())
    assert line.endswith("Params: dsn, extra, name, token")


def test_generated_file_keeps_the_values_as_a_constant():
    source = _render()
    ast.parse(source)
    assert HELD in source


def test_log_line_without_parameters_is_valid():
    contract = {
        "id": "example.log_masking",
        "name": "Log masking",
        "provider": "aws",
        "orchestration": {
            "schedule": "0 2 * * *",
            "engine": "airflow",
            "tasks": [
                {
                    "taskId": "unmapped",
                    "type": "provider_action",
                    "action": "aws.kinesis.create_stream",
                }
            ],
        },
    }
    source = render_dag(
        contract,
        provider="aws",
        provider_config={"account_id": "123456789012", "region": "eu-west-1"},
        allow_unmapped=True,
    )
    (line,) = _run_callable(source)
    assert line.endswith("Params: ")
