# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Forge's extensions of a 0.8 contract, for a program that uses Forge as a library.

FLUID 0.8.0 took the parts that belong to one tool out of the contract, and Forge keeps its own in
extensions named ``io.github.agenticstiger.forge.<topic>``. The **written** contract is what its
author has, and what :func:`fluid_build.api.load_contract` gives. :func:`expand_extensions` gives
the form that Forge's engines read, with each part at its place of FLUID 0.7.7, and
:func:`written_contract` goes back.

Every function here only reads: nothing is filled in from the environment, nothing comes from the
network, no file is read but the table of the package itself (once), and the input is not changed.
The time grows with the size of the contract and no faster.

Part of the governed ``fluid_build.api`` surface: SemVer applies through
``fluid_build.api.__api_version__``.
"""

from __future__ import annotations

from typing import Any, Mapping

from .._forge_extensions import (
    SINCE,
    ExtensionNotRead,
    ForgeExtension,
    as_written,
    for_engines,
    forge_extensions,
    refuse_read,
    written_path,
)
from .._schema_versions import at_least

__all__ = [
    "ExtensionNotRead",
    "ForgeExtension",
    "expand_extensions",
    "forge_extensions",
    "written_contract",
    "written_path",
]


def expand_extensions(contract: Any) -> Any:
    """``contract``, a written one, as Forge's engines read it: each part that an extension of
    Forge holds stands at its place of FLUID 0.7.7 as well.

    The result is for reading only. Do not write it to a file, a database or another program:
    give that :func:`written_contract` of it. For every ``contract`` this function takes,
    ``written_contract(expand_extensions(contract)) == contract``, exactly: the order of each
    list, and each empty object and ``null`` of the author (the comments of a YAML file are gone
    once it is parsed).

    A part that stands at its old place and in the extension is refused, also when both are
    equal: Forge never chooses one. A contract before 0.8 comes back as the same object, and so
    does one without anything of Forge's extensions. It takes the written form alone: what it
    gave is not taken again.

    Raises:
        ExtensionNotRead: an extension of Forge holds something that cannot be read, stands
            where nothing reads it, or has to stand in ``requiredExtensions`` and does not; or
            the contract is nested too deeply (``path`` is ``()``). An extension of Forge is
            never passed over.
    """
    refuse_read(contract)
    return for_engines(contract)


def written_contract(contract: Any) -> Any:
    """``contract``, one of :func:`expand_extensions` or any other, as its author wrote it.
    ``contract`` itself when there is nothing to take out, as for every contract before 0.8; it
    is never changed.

    Raises:
        ExtensionNotRead: the contract is nested too deeply to be read (``path`` is ``()``).
    """
    if isinstance(contract, Mapping) and not at_least(contract.get("fluidVersion"), SINCE):
        return contract
    return as_written(contract)
