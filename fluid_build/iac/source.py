# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which contract file a module is compiled from, for plugins that ship local files.

A plugin compiles a contract mapping, which does not say where it was read
from. The Databricks plugin uploads a build's local dbt project, resolved
against the contract's directory as the dbt runner resolves it, so the
commands that compile a module (``fluid apply``, ``fluid generate iac``,
``fluid diff``, ``fluid validate``, ``fluid plan``) name the source contract in
a :func:`contract_source` block. A context variable, as the loader's sinks are
(``loader.py::collect_overlay_warnings``), so a compile in another thread does
not see this one's file.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
from pathlib import Path
from typing import Any, Iterator, List, Optional, Union

from fluid_build._net import without_lookups

_SOURCE: contextvars.ContextVar[Optional[Path]] = contextvars.ContextVar(
    "iac_contract_source", default=None
)


@contextlib.contextmanager
def contract_source(path: Optional[Union[str, Path]]) -> Iterator[None]:
    """Compile inside this block from the contract file ``path`` (``None``: unknown)."""
    token = _SOURCE.set(Path(path) if path else None)
    try:
        yield
    finally:
        _SOURCE.reset(token)


#: Whether the contract is checked without the files around it (:func:`contract_alone`).
_ALONE: contextvars.ContextVar[bool] = contextvars.ContextVar("contract_alone", default=False)


@contextlib.contextmanager
def contract_alone() -> Iterator[List[str]]:
    """Check a contract whose file is not known: no rule in this block looks for its workspace,
    or looks up a host name. The list it gives holds the names that were not looked up.

    A rule that did would look from the process's directory, which is another project's, or a
    server's whose caller may not read it, and would send that caller's names to the server's
    DNS."""
    token = _ALONE.set(True)
    try:
        with contract_source(None), without_lookups() as names:
            yield names
    finally:
        _ALONE.reset(token)


def checked_alone() -> bool:
    """Whether the contract is checked in a :func:`contract_alone` block."""
    return _ALONE.get()


def current_contract_source() -> Optional[Path]:
    """The contract file the module being compiled comes from, or ``None``."""
    return _SOURCE.get()


def source_contract_file(path: Any) -> Optional[Path]:
    """The contract file a command was given: ``path`` itself, or the source contract
    a bundle or a ``plan.json`` records (``_contract_loader.resolve_source_contract``),
    so a relative ``repository`` resolves as the dbt runner resolves it. ``None``
    when ``path`` is empty or its recorded source no longer resolves. For the plan a
    running ``fluid apply`` accepted, what that plan records."""
    if not path:
        return None
    from fluid_build._contract_loader import applied_plan, resolve_source_contract

    file = Path(str(path))
    plan_data = None
    if file.suffix.lower() == ".json":
        loaded: Any = applied_plan(file)
        if loaded is None:
            try:
                loaded = json.loads(file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                loaded = None
        if isinstance(loaded, dict) and "contract_metadata" in loaded:
            plan_data = loaded
    resolved, _why = resolve_source_contract(file, plan_data=plan_data)
    return resolved


__all__ = [
    "checked_alone",
    "contract_alone",
    "contract_source",
    "current_contract_source",
    "source_contract_file",
]
