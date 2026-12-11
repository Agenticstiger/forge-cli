# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which folder a command runs in for a given contract path.

One rule for ``fluid ship`` and ``fluid apply``. Stdlib only.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Optional, Tuple


def project_location(contract: str, cwd: Optional[str] = None) -> Tuple[str, str]:
    """``(directory to run in, contract path relative to it in POSIX form)``.

    A contract below the current directory keeps it as the project root, so a
    checkout-relative path such as ``products/a/contract.fluid.yaml`` is what
    ``generate artifacts --contract-path`` records. A contract anywhere else
    (``fluid ship /tmp/x/contract.fluid.yaml``, as a hosting service calls it) runs in
    its own directory.

    Directories are compared resolved (macOS's /tmp is /private/tmp); the
    contract file is not, so :func:`check_contract_path` sees a symlinked
    contract as the link it is, and refuses it instead of following it.
    """
    base = os.path.realpath(cwd or os.getcwd())
    given = os.path.join(base, contract)
    directory = os.path.realpath(os.path.dirname(given))
    name = os.path.basename(given)
    try:
        rel = os.path.relpath(os.path.join(directory, name), base)
    except ValueError:  # another drive (Windows): never below the current directory
        return directory, name
    if rel == ".." or rel.startswith(".." + os.sep) or os.path.isabs(rel):
        return directory, name
    return base, Path(rel).as_posix()


def project_directory(contract: str, cwd: Optional[str] = None) -> str:
    """The folder a command runs in for ``contract``, as ``fluid apply`` chooses it.

    :func:`project_location`'s directory, except that a working directory nothing can be written
    in (``/`` in a container) is never the project: the contract's own folder is.
    """
    directory, _name = project_location(contract, cwd)
    here = os.path.realpath(cwd or os.getcwd())
    if os.path.realpath(directory) == here and not os.access(here, os.W_OK):
        return os.path.realpath(os.path.dirname(os.path.join(here, contract)))
    return directory
