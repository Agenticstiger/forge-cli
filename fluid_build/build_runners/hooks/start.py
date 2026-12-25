# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Start the pre-land hooks a build names, or refuse the build.

A hook a contract names is a control the contract asks for. One this runner starts and that
cannot start is never skipped: the build fails before anything lands, and the error names the
hook and the reason.
A hook's own :class:`~fluid_build.api.hooks.HookStartError` is shown as the hook wrote it; any
other failure is shown by the class of the error only, as its text can carry a connection string.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List

from fluid_build._errors import FluidUserError, doc_url
from fluid_build.api.hooks import HookStartError, PreLandHook

LOG = logging.getLogger("fluid.acquire.hooks")


@dataclass
class PreLandHookError(FluidUserError):
    """A pre-land hook the build names cannot start, so nothing was landed."""

    code: str = "pre_land_hook_cannot_start"


def _dlp_scan() -> PreLandHook:
    from .dlp_scan import DlpScanHook

    return DlpScanHook()


def _tokenize_pii() -> PreLandHook:
    from .tokenize_pii import TokenizePiiHook

    hook = TokenizePiiHook()
    hook.start()  # the key is read now, not in the middle of a run
    return hook


#: The ids of ``properties.preLand`` this runner starts; ``tokenize`` is the old name of
#: ``tokenize_pii``.
_STARTERS: Dict[str, Callable[[], PreLandHook]] = {
    "dlp_scan": _dlp_scan,
    "tokenize_pii": _tokenize_pii,
    "tokenize": _tokenize_pii,
}
_CANONICAL = {"tokenize": "tokenize_pii"}
_SCAN, _TOKENIZER = "dlp_scan", "tokenize_pii"


def _plain(text: Any) -> str:
    """``text`` with a control character spelled out (``\\x1b``): it is the contract's own."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in str(text))


def _cannot_start(hook: str, build_id: Any, reason: str) -> PreLandHookError:
    return PreLandHookError(
        what=f"the pre-land hook {hook!r} cannot start, so the build did not run",
        where=(
            f"builds[id={_plain(build_id)}].properties.preLand"
            if build_id
            else "properties.preLand"
        ),
        why=reason,
        fix="Fix the cause named above, then run the build again.",
        doc=doc_url(),
        extras={"hook": hook},
    )


def start_pre_land_hooks(ids: Iterable[Any], *, build_id: Any = None) -> List[PreLandHook]:
    """The hooks ``properties.preLand`` names, started, in order.

    ``quality_gate`` is read per row where a build lands its rows, so it has no entry here.
    ``emit_lineage_input`` does nothing, which one warning says. An id this runner does not start is skipped, as a contract may name a hook of a later
    release. A hook that cannot start raises :class:`PreLandHookError`.

    ``tokenize_pii`` recognises no column by itself. Named without ``dlp_scan``, it brings that scan
    with it, in front: a run of it alone would find nothing whatever the rows hold.
    """
    started: List[PreLandHook] = []
    asked = [str(raw).strip().lower() for raw in ids]
    tokenizers = [
        n for n, hook_id in enumerate(asked) if _CANONICAL.get(hook_id, hook_id) == _TOKENIZER
    ]
    if tokenizers and _SCAN not in asked:
        asked.insert(tokenizers[0], _SCAN)
    for hook_id in asked:
        if hook_id == "quality_gate":
            continue
        if hook_id == "emit_lineage_input":
            LOG.warning(
                "preLand_hook_does_nothing hook=emit_lineage_input: no runner reads it, and the "
                "run's lineage does not depend on it. Remove it from properties.preLand"
            )
            continue
        starter = _STARTERS.get(hook_id)
        if starter is None:
            # The id is not put in the line: a contract's text is not for a log.
            LOG.debug("unknown_preLand_hook (skipped, see contract.preLand)")
            continue
        name = _CANONICAL.get(hook_id, hook_id)
        reason = ""
        try:
            started.append(starter())
        except HookStartError as exc:
            reason = str(exc)
        except Exception as exc:  # noqa: BLE001 - a hook may fail in any way
            reason = f"it raised {type(exc).__name__}"
        if reason:
            # Raised here, outside the block above: the error then has no chain, and the text
            # of the exception it replaces (a connection string, a key) goes with it.
            raise _cannot_start(name, build_id, reason)
    return started
