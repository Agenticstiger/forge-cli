# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Static gate: an xfail mark must be strict, so a test that starts passing fails the run.

A non-strict ``@pytest.mark.xfail`` reports an unexpected pass as XPASS and the
run stays green, so a mark can outlive the bug it describes. With
``xfail_strict = true`` in ``pyproject.toml`` every mark is strict by default;
this test keeps that default on and rejects any mark that opts out with
``strict=False`` (or any ``strict`` value that is not the constant ``True``).
The imperative ``pytest.xfail(...)`` call is not a mark and is ignored.
"""

from __future__ import annotations

import ast
import functools
from pathlib import Path

_TESTS_ROOT = Path(__file__).resolve().parent


def _is_xfail_mark(call: ast.Call) -> bool:
    fn = call.func
    if not (isinstance(fn, ast.Attribute) and fn.attr == "xfail"):
        return False
    owner = fn.value
    # pytest.mark.xfail(...) or, after ``from pytest import mark``, mark.xfail(...)
    return (isinstance(owner, ast.Attribute) and owner.attr == "mark") or (
        isinstance(owner, ast.Name) and owner.id == "mark"
    )


def _non_strict_lines(source: str) -> list[int]:
    """Line numbers of xfail marks whose ``strict`` keyword is not the constant True."""
    out: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or not _is_xfail_mark(node):
            continue
        for kw in node.keywords:
            if kw.arg != "strict":
                continue
            is_true = isinstance(kw.value, ast.Constant) and kw.value.value is True
            if not is_true:
                out.append(node.lineno)
    return out


@functools.lru_cache(maxsize=1)
def _scan() -> tuple[tuple[str, ...], int]:
    """The offending ``path:line`` sites, and how many files the walk read."""
    offenders: list[str] = []
    read = 0
    for f in sorted(_TESTS_ROOT.rglob("*.py")):
        src = f.read_text(encoding="utf-8")
        read += 1
        # Only a file that names xfail can hold an xfail mark, so the rest
        # are not parsed.
        if "xfail" not in src:
            continue
        try:
            lines = _non_strict_lines(src)
        except SyntaxError:
            continue
        rel = f.relative_to(_TESTS_ROOT.parent)
        offenders.extend(f"{rel}:{lineno}" for lineno in lines)
    return tuple(offenders), read


def test_no_non_strict_xfail():
    offenders, _ = _scan()
    assert not offenders, (
        "xfail marks with strict set to anything but True were found. A known "
        "failure must be strict, so remove strict=False (the default is strict) "
        "or fix the test:\n  " + "\n  ".join(offenders)
    )


def test_xfail_strict_default_is_on(pytestconfig):
    # pytest 9 names the option strict_xfail with xfail_strict as an alias;
    # pytest 7.4 and 8 only know xfail_strict.
    assert (
        pytestconfig.getini("xfail_strict") is True
    ), "set xfail_strict = true under [tool.pytest.ini_options] in pyproject.toml"


def test_detector_flags_only_non_strict_marks():
    flagged = '@pytest.mark.xfail(strict=False, reason="x")\ndef test_a(): ...\n'
    assert _non_strict_lines(flagged) == [1]
    assert _non_strict_lines('@pytest.mark.xfail(strict=True, reason="x")\ndef t(): ...\n') == []
    assert _non_strict_lines('@pytest.mark.xfail(reason="x")\ndef t(): ...\n') == []
    assert _non_strict_lines('def t():\n    pytest.xfail("x")\n') == []
    assert _non_strict_lines("@mark.xfail(strict=False)\ndef t(): ...\n") == [1]
    _, read = _scan()
    assert read > 1000, f"the walk read only {read} files, so it is broken"
