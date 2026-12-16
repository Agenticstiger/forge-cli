# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json


def atomic_write(path: str, data: str, encoding: str = "utf-8") -> None:
    """Write ``data`` as the whole file at ``path``, atomically, making its folders, never
    through a link (``util/own_files``). A new file is owner-only, as this writer's files always
    were; a file it replaces keeps its mode."""
    from fluid_build.util.own_files import write_bytes

    write_bytes(path, data.encode(encoding), private=True, atomic=True)


def dump_json(path: str, obj):
    atomic_write(path, json.dumps(obj, indent=2))
