# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Filesystem helpers for the ODCS provider — read/write ODCS YAML/JSON.

When the file *looks* like an ODCS contract (``apiVersion`` and ``kind``
present) we route the load through ``OpenDataContractStandard.from_file()``
— the Bitol-vendor-listed Pydantic library — so structural errors surface
at parse time, not deep in the mappers. Falls back to plain YAML/JSON
parsing for files that don't conform to the ODCS shape (round-trip
fixtures that intentionally exercise pass-through buckets).

The mappers continue to operate on plain dicts to keep our
``odcs_passthrough`` round-trip fidelity contract intact; the lib is used
as the file-I/O boundary, not the canonical internal type.

Borrowed-not-built per /borrow-before-build (commit msg has receipts):
  - https://pypi.org/project/open-data-contract-standard/
  - https://github.com/datacontract/open-data-contract-standard-python
  - Listed on https://github.com/bitol-io/open-data-contract-standard/blob/main/vendors.md
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Union

LOG = logging.getLogger(__name__)

#: Fallback kinds already reported in this process (one WARNING per kind).
_FALLBACK_WARNED: set = set()


def _warn_fallback_once(kind: str, path: Any, exc: BaseException) -> None:
    """One WARNING per process when the typed ODCS library path is abandoned.

    ``open-data-contract-standard`` is a base dependency, not an extra, so an
    ``ImportError`` here means a broken install and the hint is a reinstall.
    Any other failure is the library rejecting this file: the raw YAML is used
    and the typed validation it would have done is skipped.
    """
    if kind in _FALLBACK_WARNED:
        return
    _FALLBACK_WARNED.add(kind)
    if isinstance(exc, ImportError):
        LOG.warning(
            "open-data-contract-standard could not be imported, so ODCS files are %s as plain "
            "YAML with no typed validation. Reinstall it with: "
            "pip install --force-reinstall 'open-data-contract-standard>=3.1.2'",
            "read" if kind == "read" else "written",
        )
        return
    LOG.warning(
        "open-data-contract-standard rejected %s (%s: %s); falling back to plain YAML %s "
        "without typed validation. Shown once per process.",
        path,
        type(exc).__name__,
        str(exc).splitlines()[0][:200] if str(exc) else "",
        "parsing" if kind == "read" else "output",
    )


def read_input(path: Union[str, Path]) -> Dict[str, Any]:
    """Load an ODCS YAML/JSON file.

    YAML is read with :func:`fluid_build.util.safe_yaml.load_yaml_safe`, so a
    file over its size, alias-count or alias-expansion caps raises
    ``UnsafeYamlError`` (a ``ValueError``). ODCS-shaped files are then routed
    through ``OpenDataContractStandard.from_file()`` so Pydantic catches
    structural issues at the boundary; the raw load is returned when the file
    doesn't have the ``apiVersion`` + ``kind`` markers (e.g. partial fixtures).
    """
    input_path = Path(path)
    raw = _raw_load(input_path)
    if not isinstance(raw, dict):
        return raw  # malformed; let the caller surface the type error

    if _looks_like_odcs(raw):
        try:
            from open_data_contract_standard.model import (
                OpenDataContractStandard,
            )

            dc = OpenDataContractStandard.from_file(str(input_path))
            # ``model_dump`` with by_alias=True preserves the wire-format key
            # names; ``exclude_none=True`` keeps the dict shape lean so the
            # mappers don't see a flood of explicit ``None`` keys that the
            # author never set.
            return dc.model_dump(by_alias=True, exclude_none=True)
        except Exception as exc:  # noqa: BLE001 — soft-fail to raw parse
            _warn_fallback_once("read", input_path, exc)

    return raw


def write_output(data: Dict[str, Any], path: Union[Path, str], fmt: str) -> None:
    """Serialise an ODCS dict to YAML or JSON.

    For YAML output on ODCS-shaped payloads we hand the dict to
    ``OpenDataContractStandard`` and call ``to_yaml()`` so the wire-format
    matches what the Bitol-tooling-ecosystem produces. Falls back to
    ``yaml.dump`` for non-ODCS shapes and for explicit JSON output.

    The file is written where ``path`` names it (``util/own_files``): a link at
    the name is replaced, and a folder link below the working folder that leads
    outside it raises ``OwnFileRefused``.
    """
    from fluid_build.util.own_files import write_text

    text: Optional[str] = None
    if fmt == "yaml" and isinstance(data, dict) and _looks_like_odcs(data):
        try:
            from open_data_contract_standard.model import (
                OpenDataContractStandard,
            )

            text = OpenDataContractStandard.model_validate(data).to_yaml()
        except Exception as exc:  # noqa: BLE001 — soft-fail to raw dump
            _warn_fallback_once("write", Path(path), exc)

    if text is None:
        if fmt == "yaml":
            import yaml

            text = yaml.dump(data, default_flow_style=False, sort_keys=False)
        else:
            text = json.dumps(data, indent=2)
    write_text(path, text)


def _raw_load(path: Path) -> Any:
    with open(path, encoding="utf-8") as f:
        if path.suffix.lower() in (".yaml", ".yml"):
            # ODCS / ODPS files come from other teams and catalogs, so they
            # get the anchor-expansion caps any untrusted YAML gets.
            from fluid_build.util.safe_yaml import load_yaml_safe

            return load_yaml_safe(f)
        return json.load(f)


def _looks_like_odcs(data: Dict[str, Any]) -> bool:
    """Quick sniff: ODCS docs carry ``apiVersion`` + ``kind: DataContract``."""
    return (
        isinstance(data, dict)
        and "apiVersion" in data
        and str(data.get("kind", "")).lower() in {"datacontract", "data_contract"}
    )
