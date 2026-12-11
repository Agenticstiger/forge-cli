# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a user sees of a refused action in a local apply carries its remedy.

A typed user error holds a ``what``, a ``why``, a ``fix`` and a ``code``, and ``str()`` of it is
the ``what`` alone. The local apply reports each failed action's error text in its result and in
its log, so that text has to carry the rest: the sandbox's refusals (a statement that writes a file,
a link that leads nowhere, a folder with too many entries to check) name the way out only in
``fix``, and the operator's setting that raises the cap only there.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List

import pytest

pytest.importorskip("duckdb")

from fluid_build._errors import FluidUserError  # noqa: E402
from fluid_build.providers._duckdb_sandbox import LINK_WALK_MAX_ENTRIES_ENV  # noqa: E402
from fluid_build.providers.local.local import LocalProvider  # noqa: E402

SECRET = "tok-1234-secret"  # pragma: allowlist secret


@pytest.fixture
def product(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    contract_dir = tmp_path / "product"
    data = contract_dir / "data"
    data.mkdir(parents=True)
    (data / "orders.csv").write_text("id,amount\n1,10\n2,20\n", encoding="utf-8")
    (tmp_path / "outside").mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "outside"))
    monkeypatch.chdir(contract_dir)
    monkeypatch.delenv("FLUID_UPSTREAM_CONTRACTS", raising=False)
    return contract_dir


def _apply(product: Path, sql: str, monkeypatch: pytest.MonkeyPatch) -> Dict[str, Any]:
    """The one failed action's result, and the typed error it raised."""
    raised: List[BaseException] = []
    original = LocalProvider._execute_action

    def spy(self: Any, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return original(self, idx, action)
        except BaseException as exc:
            raised.append(exc)
            raise

    monkeypatch.setattr(LocalProvider, "_execute_action", spy)
    provider = LocalProvider(project="local", region="local", anchor_dir=product)
    results = provider.apply(
        actions=[{"op": "sql", "sql": sql, "outputs": [str(product / "out" / "r.csv")]}]
    )["results"]
    assert [r["status"] for r in results] == ["error"], results
    assert len(raised) == 1, raised
    return {"text": results[0]["error"], "error": _typed(raised[0])}


def _typed(exc: BaseException) -> FluidUserError:
    """The typed user error an action raised, or the one it was wrapped around."""
    seen: List[BaseException] = []
    while exc is not None and exc not in seen:
        if isinstance(exc, FluidUserError):
            return exc
        seen.append(exc)
        exc = exc.__cause__ or exc.__context__
    raise AssertionError(f"no typed user error in {seen!r}")


def _shows_the_remedy(found: Dict[str, Any]) -> None:
    error, text = found["error"], found["text"]
    assert error.what in text
    assert error.why in text
    assert error.fix in text
    assert error.code in text


def test_a_statement_that_writes_a_file_is_refused_with_its_fix(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    found = _apply(
        product, f"COPY (SELECT 1 AS a) TO '{product / 'out' / 'x.csv'}' (FORMAT csv)", monkeypatch
    )
    _shows_the_remedy(found)
    assert "Keep to SELECT" in found["text"]


def test_a_link_that_leads_nowhere_is_refused_with_its_fix(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    os.symlink(product.parent / "outside" / "new.csv", product / "data" / "pending.csv")
    found = _apply(product, "SELECT * FROM read_csv('data/orders.csv')", monkeypatch)
    _shows_the_remedy(found)
    assert "pending.csv" in found["text"]


def test_a_folder_with_too_many_entries_names_the_setting_that_raises_the_cap(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(12):
        (product / "data" / f"f{n}.csv").write_text("n\n1\n", encoding="utf-8")
    monkeypatch.setenv(LINK_WALK_MAX_ENTRIES_ENV, "5")
    found = _apply(product, "SELECT * FROM read_csv('data/orders.csv')", monkeypatch)
    _shows_the_remedy(found)
    assert LINK_WALK_MAX_ENTRIES_ENV in found["text"]


def test_the_remedy_text_is_redacted_like_the_rest_of_the_output(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: Any, idx: int, action: Dict[str, Any]) -> Dict[str, Any]:
        raise FluidUserError(
            what="A refusal",
            why="A reason",
            fix=f"Set it, as in password={SECRET}",
            doc="https://example.invalid/doc",
            code="Example",
        )

    monkeypatch.setattr(LocalProvider, "_execute_action", refuse)
    provider = LocalProvider(project="local", region="local", anchor_dir=product)
    text = provider.apply(actions=[{"op": "sql", "sql": "SELECT 1"}])["results"][0]["error"]
    assert "Set it" in text and "Example" in text
    assert SECRET not in text


def test_an_error_that_is_not_a_typed_user_error_is_reported_as_before(
    product: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = LocalProvider(project="local", region="local", anchor_dir=product)
    results = provider.apply(
        actions=[
            {"op": "sql", "sql": "SELECT * FROM no_such_table", "outputs": [str(product / "r.csv")]}
        ]
    )["results"]
    assert results[0]["status"] == "error" and "no_such_table" in results[0]["error"]
    assert "Fix" not in results[0]["error"] and "fix" not in results[0]["error"].split("\n")[0]
