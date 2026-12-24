# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``scripts/ci/assert_lane_coverage.py``.

The script is a CI gate: it fails a lane that exited 0 while skipping the
tests it advertises. A gate that misreports is worse than no gate, and this
one did — pytest's JUnit writer omits ``@file`` in this repo's configuration,
so the first implementation matched a path needle against a dotted module
name, found nothing, and declared a passing area uncovered. ``test_area_is_
covered_when_only_classname_is_present`` is that bug.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "ci" / "assert_lane_coverage.py"
_spec = importlib.util.spec_from_file_location("assert_lane_coverage", _SCRIPT)
assert _spec and _spec.loader
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)

_BQ = "tests/providers/test_bigquery_emulated_happy_path.py"


def _report(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "report.xml"
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>')
    return path


def test_area_is_covered_when_only_classname_is_present(tmp_path: Path) -> None:
    """The regression: a dotted classname must satisfy a path-shaped needle."""
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path"'
        ' name="test_happy_path"/>',
    )
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 0


def test_area_is_covered_when_file_attribute_is_present(tmp_path: Path) -> None:
    """The other writer shape — an explicit @file — must work identically."""
    report = _report(tmp_path, f'<testcase file="{_BQ}" name="test_happy_path"/>')
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 0


def test_a_class_scoped_testcase_still_matches_its_file(tmp_path: Path) -> None:
    """``module.TestClass`` normalises to a path the file needle is a prefix of."""
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path.TestBQ"'
        ' name="test_happy_path"/>',
    )
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 0


def test_a_skipped_area_fails_the_lane(tmp_path: Path) -> None:
    """The disease: every test skipped, pytest exits 0, the lane proved nothing."""
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path"'
        ' name="test_happy_path"><skipped message="no emulator"/></testcase>',
    )
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 1


def test_a_failed_test_does_not_count_as_coverage(tmp_path: Path) -> None:
    """A failure is not a pass; the area is still unproven."""
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path"'
        ' name="test_happy_path"><failure message="boom"/></testcase>',
    )
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 1


def test_one_passing_area_does_not_excuse_another(tmp_path: Path) -> None:
    """Requirements are conjunctive — a green half must not carry a dead half."""
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path"'
        ' name="test_happy_path"/>',
    )
    assert (
        guard.main(
            [
                str(report),
                "--require",
                f"BigQuery={_BQ}",
                "--require",
                "AWS=tests/providers/test_aws_localstack_happy_path.py",
            ]
        )
        == 1
    )


def test_a_missing_report_fails_rather_than_passing_vacuously(tmp_path: Path) -> None:
    """No report means pytest never ran — the one case that must never be green."""
    assert guard.main([str(tmp_path / "absent.xml"), "--require", f"BigQuery={_BQ}"]) == 1


def test_no_requirements_is_a_pass(tmp_path: Path) -> None:
    """Callers that assert nothing get no opinion, not a spurious failure."""
    report = _report(tmp_path, '<testcase classname="tests.anything" name="t"/>')
    assert guard.main([str(report)]) == 0


def test_a_malformed_requirement_is_a_usage_error(tmp_path: Path) -> None:
    """A typo'd --require must not silently assert nothing."""
    report = _report(tmp_path, '<testcase classname="tests.anything" name="t"/>')
    assert guard.main([str(report), "--require", "no-equals-sign"]) == 2


def test_a_path_that_merely_extends_the_needle_does_not_count(tmp_path: Path) -> None:
    """Anchored, not substring: `..._happy_path_stub.py` must not cover `..._happy_path.py`.

    A substring test is satisfied by any path that extends the needle, so adding a
    trivially-passing stub beside a real emulator test would mark its area covered
    while the emulator sat dead — the exact silent-green this guard exists to stop.
    """
    report = _report(
        tmp_path,
        '<testcase classname="tests.providers.test_bigquery_emulated_happy_path_stub"'
        ' name="test_trivial"/>',
    )
    assert guard.main([str(report), "--require", f"BigQuery={_BQ}"]) == 1


def test_a_dotted_module_containing_py_is_not_mangled(tmp_path: Path) -> None:
    """`.py` is a suffix to strip, not a substring to delete.

    A global replace turned the classname `tests.pytest_helpers` into
    `teststest_helpers`, which matches nothing. It failed safe (a red lane rather
    than a green one), but it would have produced a baffling MISS one day.
    """
    assert guard.normalise("tests.pytest_helpers") == "tests/pytest_helpers"
    report = _report(tmp_path, '<testcase classname="tests.pytest_helpers" name="test_thing"/>')
    assert guard.main([str(report), "--require", "Helpers=tests/pytest_helpers.py"]) == 0


def _cases(*outcomes: str) -> str:
    name = "tests.integration.test_garden"
    bodies = {"pass": "", "skip": "<skipped/>"}
    return "".join(
        f'<testcase classname="{name}" name="test_{i}">{bodies[o]}</testcase>'
        for i, o in enumerate(outcomes)
    )


class TestNoSkips:
    PATH = "tests/integration/test_library_live.py"
    MODULE = "tests.integration.test_library_live"

    def _report(self, tmp_path: Path, *cases: str) -> Path:
        return _report(tmp_path, "".join(cases))

    def _case(self, name: str, outcome: str = "", module: str = MODULE) -> str:
        return f'<testcase classname="{module}" name="{name}">{outcome}</testcase>'

    def test_a_report_without_a_skip_passes(self, tmp_path: Path) -> None:
        report = self._report(tmp_path, self._case("test_a"), self._case("test_b"))
        assert guard.main([str(report), "--require", f"Garden={self.PATH}", "--no-skips"]) == 0

    def test_one_skipped_test_fails_although_another_passed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        report = self._report(
            tmp_path,
            self._case("test_a"),
            self._case("test_b", '<skipped type="pytest.skip" message="no server"/>'),
        )
        assert guard.main([str(report), "--require", f"Garden={self.PATH}"]) == 0
        assert guard.main([str(report), "--no-skips"]) == 1
        assert "test_b: no server" in capsys.readouterr().out

    def test_a_listed_skip_passes_and_prints_its_reason(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        skipped = '<skipped type="pytest.skip" message="no token"/>'
        report = self._report(tmp_path, self._case("test_a"), self._case("test_b[one]", skipped))
        for what in (self.PATH, f"{self.PATH}::test_b"):
            args = [str(report), "--no-skips", "--allow-skip", f"{what}=needs a token"]
            assert guard.main(args) == 0
            assert f"SKIP {what}: needs a token" in capsys.readouterr().out

    def test_a_list_entry_no_skip_uses_fails(self, tmp_path: Path) -> None:
        report = self._report(tmp_path, self._case("test_a"))
        args = [str(report), "--no-skips", "--allow-skip", f"{self.PATH}=needs a token"]
        assert guard.main(args) == 1

    def test_an_entry_for_one_test_does_not_cover_another(self, tmp_path: Path) -> None:
        skipped = '<skipped type="pytest.skip" message="no token"/>'
        report = self._report(
            tmp_path, self._case("test_b", skipped), self._case("test_bc", skipped)
        )
        args = [str(report), "--no-skips", "--allow-skip", f"{self.PATH}::test_b=needs a token"]
        assert guard.main(args) == 1

    def test_an_xfail_ran_and_is_no_skip(self, tmp_path: Path) -> None:
        report = self._report(
            tmp_path, self._case("test_a", '<skipped type="pytest.xfail" message="known"/>')
        )
        assert guard.main([str(report), "--no-skips"]) == 0

    def test_a_module_skipped_while_it_is_collected_is_seen(self, tmp_path: Path) -> None:
        report = self._report(
            tmp_path,
            self._case(self.MODULE, '<skipped message="collection skipped"/>', module=""),
        )
        assert guard.main([str(report), "--no-skips"]) == 1
        args = [str(report), "--no-skips", "--allow-skip", f"{self.PATH}=needs a library"]
        assert guard.main(args) == 0

    def test_a_registry_outage_fails_although_the_file_is_listed(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        outage = (
            '<skipped type="pytest.skip" '
            'message="tofu init could not reach the provider registry: 502"/>'
        )
        report = self._report(tmp_path, self._case("test_a", outage))
        args = [str(report), "--no-skips", "--allow-skip", f"{self.PATH}=needs a token"]
        assert guard.main(args) == 1
        assert "Run the job again" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "args",
        [["--allow-skip", "tests/x.py=why"], ["--no-skips", "--allow-skip", "tests/x.py="]],
    )
    def test_an_entry_needs_a_reason_and_the_rule(self, tmp_path: Path, args: list) -> None:
        report = self._report(tmp_path, self._case("test_a"))
        assert guard.main([str(report), *args]) == 2
