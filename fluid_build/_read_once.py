# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A contract as a walk over every value of it reads it, so that a finding is said once.

In the form for the engines a part of an extension of Forge stands twice: at its place of 0.7.7
and in the extension (:mod:`fluid_build._forge_extensions`). A walk that met both would say the
same thing twice, both times at the place in the file. Standard library only, and light.
"""

from __future__ import annotations

from typing import Any


def read_once(contract: Any) -> Any:
    """``contract``, in the form for the engines, with each part at its place of 0.7.7 alone.
    ``contract`` itself when no extension was read into it, such as a written one, so that no
    value is passed over."""
    from fluid_build._forge_extensions import ExtensionNotRead, at_old_places_only, refuse_read

    try:
        refuse_read(contract)
    except ExtensionNotRead:  # it has the form for the engines
        return at_old_places_only(contract)
    return contract
