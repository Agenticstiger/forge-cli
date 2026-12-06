# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The CLI timing gate: a command slower than its base fails, noise and gains do not."""

from __future__ import annotations

import importlib.util
import json
import random
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "cli_timing_gate.py"
_spec = importlib.util.spec_from_file_location("cli_timing_gate", SCRIPT)
gate_module = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gate_module)

pytestmark = pytest.mark.unit


def _samples(center, spread, n=20, seed=1):
    rng = random.Random(seed)
    return [center * (1 + rng.uniform(-spread, spread)) for _ in range(n)]


def _suite(path, cases):
    """A pyperf suite file: one benchmark per name, its values split over two-value runs."""
    benchmarks = []
    for name, values in cases.items():
        runs = [{"metadata": {}, "warmups": [[1, 0.1]]}]
        for i in range(0, len(values), 2):
            runs.append({"metadata": {}, "values": values[i : i + 2], "warmups": [[1, 0.1]]})
        benchmarks.append({"metadata": {"name": name}, "runs": runs})
    path.write_text(json.dumps({"version": "1.0", "metadata": {}, "benchmarks": benchmarks}))
    return str(path)


def _rounds(folder, tree, rows):
    for i, (wall, kib) in enumerate(rows, 1):
        (folder / f"time-{tree}-{i}.txt").write_text(f"{wall} {kib}\n")


@pytest.fixture
def files(tmp_path):
    return lambda base, head: (
        _suite(tmp_path / "base.json", base),
        _suite(tmp_path / "head.json", head),
    )


def test_a_command_as_fast_as_its_base_passes(files):
    base, head = files(
        {"validate": _samples(0.30, 0.02, seed=1)}, {"validate": _samples(0.30, 0.02, seed=2)}
    )
    ok, lines = gate_module.gate(base, head, None)
    assert ok and "ok" in lines[-1]


def test_a_command_faster_than_its_base_passes(files):
    base, head = files(
        {"plan": _samples(0.60, 0.02, seed=1)}, {"plan": _samples(0.45, 0.02, seed=2)}
    )
    ok, lines = gate_module.gate(base, head, None)
    assert ok and "-" in lines[-1].split("|")[4]


def test_a_command_slower_by_more_than_ten_percent_fails(files):
    base, head = files(
        {"validate": _samples(0.30, 0.02, seed=1)}, {"validate": _samples(0.36, 0.02, seed=2)}
    )
    ok, lines = gate_module.gate(base, head, None)
    assert not ok and "FAIL" in lines[-1] and "+20." in lines[-1]


def test_a_command_slower_by_less_than_ten_percent_passes(files):
    base, head = files(
        {"help": _samples(0.20, 0.01, seed=1)}, {"help": _samples(0.213, 0.01, seed=2)}
    )
    assert gate_module.gate(base, head, None)[0]


def test_a_noisy_case_is_allowed_as_much_as_its_own_spread(files):
    base, head = files({"aim": _samples(10.0, 0.30, seed=1)}, {"aim": _samples(11.0, 0.30, seed=2)})
    assert gate_module.gate(base, head, None)[0]


def test_one_slow_outlier_does_not_fail_a_stable_case(files):
    head_values = _samples(0.30, 0.01, seed=2)
    head_values[3] = 0.90
    base, head = files({"validate": _samples(0.30, 0.01, seed=1)}, {"validate": head_values})
    assert gate_module.gate(base, head, None)[0]


def test_a_case_missing_on_the_head_fails(files):
    base, head = files(
        {"validate": _samples(0.3, 0.02), "plan": _samples(0.5, 0.02)},
        {"validate": _samples(0.3, 0.02, seed=3)},
    )
    ok, lines = gate_module.gate(base, head, None)
    assert not ok and any("not measured on the head" in line for line in lines)


def test_too_few_samples_fail_rather_than_pass(files):
    base, head = files({"validate": [0.3, 0.3]}, {"validate": [0.3, 0.3]})
    ok, lines = gate_module.gate(base, head, None)
    assert not ok and "too few samples" in lines[-1]


def test_an_empty_base_fails(files):
    base, head = files({}, {})
    assert not gate_module.gate(base, head, None)[0]


def test_profile_wall_and_memory_are_held_to_the_base(tmp_path):
    _rounds(tmp_path, "base", [(10.0, 500_000), (10.2, 501_000), (9.9, 500_500)])
    _rounds(tmp_path, "head", [(10.1, 502_000), (10.3, 501_000), (10.0, 503_000)])
    ok, lines = gate_module.gate(None, None, str(tmp_path))
    assert ok and len(lines) == 4


def test_a_profile_that_got_slower_fails(tmp_path):
    _rounds(tmp_path, "base", [(10.0, 500_000), (10.2, 501_000), (9.9, 500_500)])
    _rounds(tmp_path, "head", [(12.5, 502_000), (12.8, 501_000), (12.4, 503_000)])
    ok, lines = gate_module.gate(None, None, str(tmp_path))
    assert not ok and "FAIL" in lines[2] and "ok" in lines[3]


def test_a_profile_that_needs_more_memory_fails(tmp_path):
    _rounds(tmp_path, "base", [(10.0, 500_000), (10.2, 501_000), (9.9, 500_500)])
    _rounds(tmp_path, "head", [(10.0, 600_000), (10.2, 601_000), (9.9, 600_500)])
    ok, lines = gate_module.gate(None, None, str(tmp_path))
    assert not ok and "ok" in lines[2] and "FAIL" in lines[3]


def test_no_profile_rounds_fail(tmp_path):
    ok, lines = gate_module.gate(None, None, str(tmp_path))
    assert not ok and "too few samples" in lines[2]


def test_the_command_line_exits_one_and_writes_the_summary(files, tmp_path, capsys):
    base, head = files(
        {"validate": _samples(0.30, 0.02, seed=1)}, {"validate": _samples(0.40, 0.02, seed=2)}
    )
    summary = tmp_path / "summary.md"
    code = gate_module.main(["--base", base, "--head", head, "--summary", str(summary)])
    assert code == 1
    assert "slower than its allowance" in capsys.readouterr().out
    assert "| validate |" in summary.read_text()
    ok_base, ok_head = files(
        {"validate": _samples(0.30, 0.02, seed=1)}, {"validate": _samples(0.30, 0.02, seed=2)}
    )
    assert gate_module.main(["--base", ok_base, "--head", ok_head]) == 0


def test_the_allowance_can_be_tightened(files):
    base, head = files(
        {"help": _samples(0.20, 0.005, seed=1)}, {"help": _samples(0.213, 0.005, seed=2)}
    )
    assert gate_module.gate(base, head, None)[0]
    assert not gate_module.gate(base, head, None, max_slowdown=0.03)[0]


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -1.0, 0.0])
def test_a_sample_that_is_not_a_positive_number_fails(files, bad):
    head = _samples(0.30, 0.02, seed=2)
    head[4] = bad
    base, head_file = files({"validate": _samples(0.30, 0.02, seed=1)}, {"validate": head})
    assert not gate_module.gate(base, head_file, None)[0]


def test_one_slow_round_cannot_excuse_a_large_slowdown(tmp_path):
    _rounds(tmp_path, "base", [(10.0, 500_000), (10.0, 500_000), (20.0, 500_000)])
    _rounds(tmp_path, "head", [(17.5, 500_000)] * 3)
    ok, lines = gate_module.gate(None, None, str(tmp_path))
    assert not ok and "FAIL" in lines[2]


def test_a_missing_or_partial_input_is_an_error_not_a_pass(files):
    base, head = files({"v": _samples(0.3, 0.02)}, {"v": _samples(0.3, 0.02, seed=3)})
    for argv in ([], ["--base", base], ["--head", head]):
        with pytest.raises(SystemExit) as raised:
            gate_module.main(argv)
        assert raised.value.code == 2
