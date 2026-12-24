# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Whether the rows of a dlt, Meltano or Airbyte build go where its expose is bound.

Each of the three has a store on this machine that it writes when nothing else is chosen. For an
expose on another platform such a build ended with success and nothing in the bound table.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

from fluid_build.util.binding_paths import is_remote_uri


def is_on_this_machine(binding: Any) -> bool:
    """Whether ``binding`` names a place on this machine: the platform ``local`` or none, by the
    table the IaC reads a platform with, and no path with a URI scheme but ``file``. A platform
    nobody knows is somewhere else."""
    from fluid_build.iac.provider_match import canonical_cloud

    if not isinstance(binding, Mapping):
        return True
    platform, location = binding.get("platform"), binding.get("location")
    path = location.get("path") if isinstance(location, Mapping) else None
    here = not str(platform or "").strip() or canonical_cloud(platform) == "local"
    return here and not _is_an_address(path)


def _is_an_address(path: Any) -> bool:
    text = str(path or "").strip().lower()
    return is_remote_uri(text) and not text.startswith("file://")


def local_path(path: Any) -> Optional[str]:
    """The path on this machine that ``location.path`` names, ``None`` for any other address."""
    text = str(path or "").strip()
    if not is_remote_uri(text):
        return text or None
    if _is_an_address(text):
        return None
    named = urlsplit(text)
    start = "" if named.netloc.lower() in ("", "localhost") else named.netloc  # file://out/x
    return unquote(start + named.path) or None


def in_two_places(
    exposes: Sequence[Mapping[str, Any]], *, engine: str, place: Callable[[Any], str]
) -> str:
    """Why a build is refused whose outputs are not all where the first one is, or ``""``: these
    engines write every row there, and the others would stay as they are."""
    if not exposes:
        return ""
    first = exposes[0]
    for other in exposes[1:]:
        if place(other.get("binding")) != place(first.get("binding")):
            return (
                f"the expose {other.get('exposeId') or other.get('id')!r} is bound to "
                f"{bound_to(other.get('binding') or {})}, and {engine} writes all rows of a build "
                f"where its first output is bound: {first.get('exposeId') or first.get('id')!r}, "
                f"{bound_to(first.get('binding') or {})}. Give each place a build of its own."
            )
    return ""


def first_elsewhere(exposes: Iterable[Mapping[str, Any]]) -> Optional[Mapping[str, Any]]:
    """The first of a build's exposes that is not on this machine: a local store fills none."""
    return next((e for e in exposes if not is_on_this_machine(e.get("binding"))), None)


def lands_elsewhere(expose: Mapping[str, Any], *, engine: str, place: str, fix: str) -> str:
    """Why this build is refused: its rows would go to ``place``."""
    binding = expose.get("binding") or {}
    return (
        f"the expose {expose.get('exposeId') or expose.get('id') or 'of this build'!r} is bound to "
        f"{bound_to(binding)}, and {engine} would write its rows to {place} instead. "
        f"{fix}"
    )


def bound_to(binding: Mapping[str, Any]) -> str:
    """The binding in words: its platform and its format, or the path that is not here."""
    platform, fmt = binding.get("platform") or "no platform", binding.get("format")
    location = binding.get("location")
    path = location.get("path") if isinstance(location, Mapping) else None
    where = f" at {str(path).split('://', 1)[0]}://" if _is_an_address(path) else ""
    return f"{platform}{f' ({fmt})' if fmt else ''}{where}"


def landing_note(expose: Mapping[str, Any], place: str) -> str:
    """Said when a build was told to write here: the bound table stays as it is."""
    return (
        f"the rows go to {place}, as the build says; what the expose is bound to, "
        f"{bound_to(expose.get('binding') or {})}, is not filled"
    )
