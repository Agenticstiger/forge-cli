# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Contract loading + the lightweight ``CLIError`` (tier-0 shared leaf).

Holds the canonical contract loader (``load_contract_with_overlay`` and its
bundle / alias / env-template helpers) plus ``CLIError`` — the lightweight
exit-code-bearing CLI error that raise sites across ``cli`` and the build
runners both need.

This module is a **tier-0 shared leaf** with respect to ``fluid_build.cli``:
it is imported by ``fluid_build.build_runners`` (the runner base loads
contracts and raises ``CLIError``), so it must never import from
``fluid_build.cli`` — that would re-create the ``build_runners → cli`` edge the
``[tool.importlinter]`` contracts forbid.

Two rules keep that invariant true, and both are load-bearing:

* Every ``fluid_build.*`` dependency here is either (a) imported *inside* a
  function (lazy) and known not to reach ``cli`` — ``contract_refs`` /
  ``forge.core.bundle`` / ``forge.core.validators`` /
  ``observability.secret_redactor`` / ``providers.snowflake.util.config`` —
  or (b) resolved dynamically by name
  through :func:`_imp` so the static import graph carries no edge.
* ``fluid_build.loader`` is reached **only** through :func:`_imp` (never a
  literal ``import``), because ``loader`` itself lazily reaches
  ``cli.security`` / ``cli.core`` for its path-security gate. A literal import
  here would inherit that edge and land ``build_runners → … → cli`` under the
  linter's indirect-chain check. (Severing ``loader → cli`` is tracked
  separately; it is out of scope for the ``build_runners ↛ cli`` contract.)

The public home for these names used to be ``fluid_build.cli._common``; that
module now re-exports them so existing ``from ...cli._common import`` sites
stay stable.
"""

from __future__ import annotations

import contextlib
import contextvars
import copy
import logging
import os
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Mapping, Optional, Tuple, cast

#: The bundle the running ``fluid apply plan.json --bundle B`` verified its plan
#: against (the plan's bundle and packet digests matched it), or ``None``. A plan
#: whose recorded checkout paths are gone resolves its source contract through it
#: (:func:`_resolve_plan_source_contract`). Set by :func:`note_applied_bundle`, only
#: inside :func:`applied_bundle_scope`.
_APPLIED_BUNDLE: contextvars.ContextVar[Optional[Path]] = contextvars.ContextVar(
    "fluid_applied_bundle", default=None
)


@dataclass(frozen=True)
class AppliedRelease:
    """A sealed release ``fluid apply RELEASE_DIR`` unpacked, for the run that applies it."""

    #: The source contract of the run: a file in the workspace root, which need not exist. Its
    #: folder is where relative binding paths, builds and their state anchor, so what a release
    #: writes lands in the workspace, as it does for a contract applied from a checkout.
    anchor: Path
    #: The dbt project of each build the bundle packs, where the release was unpacked.
    projects: Mapping[str, Path]
    #: Reads the plan and bundle copies again against the bytes that were verified and returns
    #: the plan's bytes (it raises when a copy changed); ``fluid apply`` parses its plan from
    #: them, right before it reads the bundle. ``None``: the plan is read from its file.
    reread: Optional[Callable[[], bytes]] = None


#: The release the running ``fluid apply`` was given, or ``None``. Set by
#: :func:`note_applied_release`, only inside :func:`applied_bundle_scope`.
_APPLIED_RELEASE: contextvars.ContextVar[Optional[AppliedRelease]] = contextvars.ContextVar(
    "fluid_applied_release", default=None
)


@dataclass(frozen=True)
class AppliedPlan:
    """The ``plan.json`` the running ``fluid apply`` accepted."""

    #: Its path as given, made absolute. No link in it is followed.
    path: str
    #: The folder the file was in when it was accepted, links followed.
    folder: Path
    #: The plan as it was checked. Nothing changes it: a reader gets a copy.
    plan: Mapping[str, Any]


#: The plan the running ``fluid apply`` accepted, or ``None``. Set by :func:`note_applied_plan`,
#: only inside :func:`applied_bundle_scope`.
_APPLIED_PLAN: contextvars.ContextVar[Optional[AppliedPlan]] = contextvars.ContextVar(
    "fluid_applied_plan", default=None
)


@contextlib.contextmanager
def applied_bundle_scope() -> Iterator[None]:
    """One ``fluid apply`` run: no accepted plan, no verified bundle and no release at its start,
    none after it returns."""
    token = _APPLIED_BUNDLE.set(None)
    release_token = _APPLIED_RELEASE.set(None)
    plan_token = _APPLIED_PLAN.set(None)
    try:
        yield
    finally:
        _APPLIED_PLAN.reset(plan_token)
        _APPLIED_RELEASE.reset(release_token)
        _APPLIED_BUNDLE.reset(token)


def note_applied_plan(path: str | Path, folder: Path, plan: Mapping[str, Any]) -> None:
    """The plan this apply has just accepted, and the folder its file was in."""
    _APPLIED_PLAN.set(AppliedPlan(os.path.abspath(path), folder, copy.deepcopy(dict(plan))))


def applied_plan(path: Any) -> Optional[Dict[str, Any]]:
    """A copy of the plan the running ``fluid apply`` accepted when ``path`` names its file, else
    ``None``. A reader that needs the plan of the run asks here before it opens the file, so what
    is at that path by then does not matter."""
    applied = _applied_plan_at(path)
    return copy.deepcopy(dict(applied.plan)) if applied is not None else None


def applied_input_folder(path: Any) -> Path:
    """The folder of what ``fluid apply`` was given: for the plan it accepted, the folder that
    file was in then, else the folder ``path`` is in now."""
    applied = _applied_plan_at(path)
    return applied.folder if applied is not None else Path(path).resolve().parent


def _applied_plan_at(path: Any) -> Optional[AppliedPlan]:
    applied = _APPLIED_PLAN.get()
    if applied is None or not path or os.path.abspath(str(path)) != applied.path:
        return None
    return applied


def note_applied_bundle(bundle: Path) -> None:
    """The bundle this apply has just verified its plan against."""
    _APPLIED_BUNDLE.set(Path(bundle))


def note_applied_release(
    anchor: Path,
    projects: Mapping[str, Path],
    reread: Optional[Callable[[], bytes]] = None,
) -> None:
    """The release this apply unpacked: from here on every source contract is ``anchor``, and a
    build's dbt project is the one in ``projects``. The path a plan or bundle records (the CI
    job's checkout) is never read."""
    _APPLIED_RELEASE.set(AppliedRelease(Path(anchor), dict(projects), reread))


def applied_release() -> Optional[AppliedRelease]:
    """The release the running ``fluid apply`` was given, or ``None``."""
    return _APPLIED_RELEASE.get()


class CLIError(Exception):
    """Lightweight CLI error with exit code, event key, and optional context.

    Caught by the production entry point in cli/__init__.py alongside
    FluidCLIError.  Kept intentionally simple so command modules don't
    need to depend on the heavier core.py stack.
    """

    def __init__(self, exit_code: int, event: str, context: Dict[str, Any] | None = None):
        super().__init__(event)
        self.exit_code = exit_code
        self.event = event
        self.message = event  # compat with FluidCLIError display path
        self.context = context or {}
        # Stable code + catalog-driven enrichment. ``event`` is the historical
        # stable identity; ``error_slug`` is its ``ERR_<EVENT>`` form for CI log
        # parsers / dashboards. Auto-enrichment from the central catalog means
        # every raise site across cli/ gets actionable ``suggestions`` + a
        # ``docs_url`` without per-site edits; subclasses (FluidCLIError /
        # CopilotGenerationError) may still override either. The catalog is a
        # stdlib-only leaf imported lazily here so this (early, hot) module's
        # load-time import graph is unchanged — construction is rare (only on
        # error).
        from fluid_build._error_catalog import enrich, slug_for

        self.error_slug: str = slug_for(event)
        self.suggestions: list[str]
        self.docs_url: str | None
        self.suggestions, self.docs_url = enrich(event, None, None)


class _UnknownContract(CLIError):
    """The refusal of a contract no command may act on. Several commands put a load error into
    their own message (``f"Failed to load contract: {exc}"``), so it prints as what it says."""

    def __str__(self) -> str:
        return str(self.context["message"])


def _imp(mod: str, attr: str | None = None):
    m = import_module(mod)
    return getattr(m, attr) if attr else m


def _is_bundle_path(path: str) -> bool:
    """True when *path* looks like a Phase-2 pipeline bundle (.tgz / .tar.gz).

    Mirrors ``forge.core.plan_digest.is_bundle_path`` — duplicated here as a
    tiny private helper so the bundle-detection branch in
    :func:`load_contract_with_overlay` doesn't pull the plan_digest /
    tarfile import graph for the (common) raw-contract case.
    """
    lowered = str(path).lower()
    return lowered.endswith(".tgz") or lowered.endswith(".tar.gz")


def _load_contract_from_bundle(path: str, logger: logging.Logger) -> Dict[str, Any]:
    """Load the resolved contract from inside a ``.tgz`` / ``.tar.gz`` bundle.

    :func:`_read_bundle_contract`'s contract.
    """
    return _read_bundle_contract(path, logger)[0]


def _read_bundle_contract(
    path: str, logger: logging.Logger
) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
    """The resolved contract inside a ``.tgz`` / ``.tar.gz`` bundle, and the ``$ref``
    values it holds as written.

    ``fluid bundle`` (pipeline stage 1) emits a gzip tarball whose payload
    includes ``contract.resolved.{yaml,json}`` plus a tamper-evident
    ``MANIFEST.json``. ``fluid validate`` already understands this layout
    (see ``cli/validate.py::_run_bundle_validation`` → ``validate_bundle``);
    ``plan`` / ``apply`` did not — they handed the ``.tgz`` straight to the
    text loader, which tried to UTF-8-decode gzip bytes and crashed with
    ``'utf-8' codec can't decode byte 0x8b``.

    This helper makes the bundle path work by reusing the exact pieces
    ``validate`` uses:

      1. ``validate_manifest`` — the SHA-256 tamper gate. A bundle that
         fails here is rejected before any contract bytes are parsed.
      2. ``contract.resolved.yaml`` (preferred) or ``contract.resolved.json``
         is read with the bounded reader (decompression-bomb cap) and
         parsed via ``loader.parse_contract_text`` — same billion-laughs
         guard as the on-disk path.
      3. Its escaped keys are read (``contract_refs.unescape_ref_keys``):
         ``fluid bundle`` writes a payload's literal ``$ref`` key as
         ``$$ref`` so that the resolved contract stays contract input, and
         this reader, which composes nothing, reads it back as ``$ref``. A
         ``$ref`` the file holds as written is a reference nothing resolved
         (one ``fluid bundle`` never writes); it is kept, and listed.
      4. ``unwrap_source_pointers`` resolves any ``{"$source": "sources/…"}``
         sentinels (inline SQL / OpenAPI that ``fluid bundle`` extracts into
         ``sources/``) back into real values, so downstream planners see a
         fully-materialised contract — never a bare sentinel dict. A file in
         ``sources/`` is written as the contract held it, unescaped.

    The returned contract is exactly what the planner / apply path would
    have seen had the operator passed the original ``contract.fluid.yaml``,
    so ``plan`` / ``apply`` can treat ``.tgz`` and raw contracts uniformly.
    """
    import tarfile

    from fluid_build.contract_refs import ref_values, unescape_ref_keys
    from fluid_build.forge.core.bundle import read_tar_member_bounded, validate_manifest
    from fluid_build.forge.core.validators import unwrap_source_pointers

    bundle_path = Path(path)
    if not bundle_path.exists():
        raise CLIError(1, "bundle_not_found", {"path": str(bundle_path)})

    # 1. Tamper gate — identical to stage-2 validate. Any mismatch (missing
    #    MANIFEST, per-file SHA drift, merkle-root divergence) is surfaced
    #    as a typed CLIError rather than a raw ValueError so CLI callers
    #    classify it consistently.
    try:
        validate_manifest(bundle_path)
    except FileNotFoundError as exc:
        raise CLIError(1, "bundle_not_found", {"path": str(bundle_path), "error": str(exc)})
    except ValueError as exc:
        raise CLIError(1, "bundle_manifest_invalid", {"path": str(bundle_path), "error": str(exc)})

    loader = _imp("fluid_build.loader")

    try:
        with tarfile.open(bundle_path, "r:gz") as tar:
            names = set(tar.getnames())
            # Prefer the YAML twin (authoritative for validate); fall back to
            # the JSON twin for forward-compat with bundles that ship only one.
            if "contract.resolved.yaml" in names:
                member_name, suffix = "contract.resolved.yaml", ".yaml"
            elif "contract.resolved.json" in names:
                member_name, suffix = "contract.resolved.json", ".json"
            else:
                raise CLIError(
                    1,
                    "bundle_missing_contract",
                    {
                        "path": str(bundle_path),
                        "message": (
                            "bundle contains no contract.resolved.yaml or "
                            "contract.resolved.json — it is not a fluid contract bundle"
                        ),
                    },
                )
            raw_bytes = read_tar_member_bounded(tar, member_name)

            # Pre-cache + resolve $source members lazily. Inline SQL/OpenAPI
            # is extracted into sources/ by ``fluid bundle``; the resolved
            # contract carries {"$source": "sources/…"} pointers in their
            # place. Resolve them so the planner gets real values.
            source_cache: Dict[str, bytes] = {}

            def _resolve_source(src_path: str) -> bytes:
                if src_path not in source_cache:
                    try:
                        source_cache[src_path] = read_tar_member_bounded(tar, src_path)
                    except (KeyError, ValueError) as exc:
                        raise CLIError(
                            1,
                            "bundle_source_missing",
                            {
                                "path": str(bundle_path),
                                "source": src_path,
                                "error": str(exc),
                            },
                        )
                return source_cache[src_path]

            doc = loader.parse_contract_text(
                raw_bytes.decode("utf-8"), suffix=suffix, name=member_name
            )
            frozen = ref_values(doc)
            contract = unwrap_source_pointers(unescape_ref_keys(doc), _resolve_source)
    except CLIError:
        raise
    except (tarfile.TarError, OSError, ValueError, RuntimeError) as exc:
        raise CLIError(
            1,
            "bundle_load_failed",
            {"path": str(bundle_path), "error": str(exc)},
        )

    if not isinstance(contract, dict):
        raise CLIError(
            1,
            "bundle_load_failed",
            {
                "path": str(bundle_path),
                "error": "resolved contract root is not an object/dict",
            },
        )

    logger.debug("bundle_contract_loaded: %s (member=%s)", bundle_path, member_name)
    return contract, frozen


def _as_loaded(contract: Dict[str, Any]) -> Dict[str, Any]:
    """A bundle's contract with the rewrites :func:`load_contract_with_overlay` applies to a
    contract file, in its order: value aliases, the legacy ``build:``, then the map keys of
    0.8.0. Applied where a
    bundle is loaded (plan, apply, the API) and where ``fluid validate`` checks it;
    ``fluid bundle`` writes the contract as it was authored."""
    return _normalize_map_keys(_normalize_singular_build_key(_normalize_contract_aliases(contract)))


def _load_bundle(
    path: str, env: Optional[str], logger: logging.Logger
) -> Tuple[Dict[str, Any], Tuple[str, ...]]:
    """What :func:`load_contract_with_overlay` loads from the bundle at ``path``, and
    the ``$ref`` values it holds unresolved (:func:`_read_bundle_contract`)."""
    contract, frozen = _read_bundle_contract(path, logger)
    check_bundle_env(path, env, logger)
    return _as_loaded(contract), frozen


def refuse_unknown_contract(contract: Any, *, names: bool = True) -> None:
    """Raise for a contract no command may act on (``_schema_versions.why_not_act``, and
    ``_open_names.why_not_act`` unless ``names`` is False: a command that only writes down
    what the contract says guesses about none of them).

    :func:`load_contract_with_overlay` does this for its callers. A command that reads a
    contract another way calls it before its first action.

    Raises:
        CLIError: ``contract_version_unknown``, ``contract_preview_replaced``,
            ``contract_required_extension_unknown``, ``contract_tool_part_not_read``,
            ``contract_column_type_not_read``, ``contract_name_unknown`` or
            ``contract_packaging``.
    """
    from fluid_build import _open_names, _schema_versions

    found = _schema_versions.why_not_act(contract)
    if found is not None:
        event, reason = found
        unknown = event in ("contract_version_unknown", "contract_required_extension_unknown")
        upgrade = " Upgrade data-product-forge." if unknown else ""
        raise _UnknownContract(1, event, {"message": f"{reason} Nothing was built.{upgrade}"})
    unread = _open_names.why_not_act(contract) if names else None
    if unread is not None:
        raise _UnknownContract(
            1,
            "contract_name_unknown",
            {"message": f"{unread} Nothing was built."},
        )
    if names:
        refuse_containers(contract)
    from fluid_build._spec_results import warn_of_unreferenced_secrets

    # Every command that acts comes this way; ``fluid validate`` shows all the advice itself,
    # and the extensions that are not read.
    warn_of_unreferenced_secrets(contract)
    _warn_of_unread_extensions(contract)


def refuse_containers(contract: Any) -> None:
    """Refuse a 0.8 contract for one of its containers, and warn, once, of each whose kind
    forge does nothing with (``iac.packaging``). For every command that builds, or packs,
    what the packaging says.

    Raises:
        CLIError: ``contract_packaging``.
    """
    from fluid_build.iac.packaging import container_notes, container_refusal
    from fluid_build.loader import _log_warning_once

    refused = container_refusal(contract)
    if refused is not None:
        raise _UnknownContract(
            1, "contract_packaging", {"message": f"{refused} Nothing was built."}
        )
    for note in container_notes(contract):
        _log_warning_once(note, {"event": "contract_packaging"})


def _warn_of_unread_extensions(contract: Any) -> None:
    """A warning, once, for each extension that is named as one of Forge and that it does not
    read (:func:`_forge_extensions.unread`)."""
    from fluid_build._forge_extensions import shown_pointer, unread
    from fluid_build.loader import _log_warning_once
    from fluid_build.util.masked_values import mask_pointer

    for path, said in unread(contract):
        _log_warning_once(
            f"{mask_pointer(shown_pointer(path))}: {said}", {"event": "contract_extension_unread"}
        )


def contract_for_engines(contract: Any, *, names: bool = True) -> Dict[str, Any]:
    """A contract as it is stored (a file, a bundle, a plan or a release), checked, in the form
    for the engines: each part that an extension of Forge holds stands at its place of 0.7.7
    too. For a caller that takes a contract past :func:`load_contract_with_overlay` and acts on
    it.

    Raises:
        CLIError: as :func:`refuse_unknown_contract`, or ``contract_extension_not_read``.
    """
    from fluid_build import _forge_extensions

    try:
        refuse_unknown_contract(contract, names=names)
    except _forge_extensions.ExtensionNotRead as exc:
        raise _extension_refusal(exc) from None
    return read_extensions(contract)


def read_extensions(contract: Any) -> Dict[str, Any]:
    """The form for the engines of a contract that is checked already, or that has this form:
    :func:`_forge_extensions.for_engines`, with its refusal as the commands say it. What is no
    contract comes back as it is."""
    from fluid_build import _forge_extensions, _written_places

    try:
        read = cast(Dict[str, Any], _forge_extensions.for_engines(contract))
    except _forge_extensions.ExtensionNotRead as exc:
        raise _extension_refusal(exc) from None
    _written_places.remember(read)  # what a command says of it names the places of the file
    return read


def _extension_refusal(exc: Any) -> _UnknownContract:
    """The refusal of a contract whose extension of Forge cannot be read, from
    ``_forge_extensions.ExtensionNotRead``."""
    from fluid_build._forge_extensions import shown_pointer
    from fluid_build.util.masked_values import mask_pointer, mask_printed

    place = mask_pointer(shown_pointer(exc.path))
    why = mask_printed(exc.why)  # it may name an extension of somebody else
    said = f"{place}: {why}" if place else why
    return _UnknownContract(
        1,
        "contract_extension_not_read",
        {"message": f"{said} Nothing was built.", "pointer": place},
    )


def read_upstream_contract(path: str, env: Optional[str], logger: logging.Logger) -> Dict[str, Any]:
    """Another product's contract, read for what a build here takes from one of its exposes.

    A version or a required extension this Forge does not know is one warning and no refusal:
    one team's upgrade must not stop the builds of the teams behind it.
    """
    contract = load_contract_with_overlay(path, env, logger, acts=False)
    from fluid_build import _schema_versions

    found = _schema_versions.why_not_act(contract)
    # A tool part or a column type is refused where it would be acted on, not for an upstream.
    if found is not None and found[0] not in (
        "contract_tool_part_not_read",
        "contract_column_type_not_read",
    ):
        said = f"fluidVersion {str(contract.get('fluidVersion'))[:64]!r}"
        if contract.get("requiredExtensions"):
            said += f" and requiredExtensions {repr(contract.get('requiredExtensions'))[:200]}"
        _imp("fluid_build.loader", "_log_warning_once")(
            f"{path}, an upstream contract, says {said}, which this data-product-forge does not "
            "know; it is read only for the expose this build names",
            {"event": "upstream_contract_unknown"},
        )
    return contract


def load_contract_with_overlay(
    path: str,
    env: Optional[str],
    logger: logging.Logger,
    *,
    acts: bool = True,
    names: bool = True,
) -> Dict[str, Any]:
    """The contract at ``path`` (a file or a bundle), with its ``env`` overlay.

    A contract this Forge does not know is refused (:func:`refuse_unknown_contract`), so a new
    command is covered without asking, and what comes back is the form for the engines
    (:func:`contract_for_engines`). A command that only reads and reports passes
    ``acts=False`` and gets the contract as written; one that builds, publishes, serves, gives
    access, deletes or gives a verdict does not. ``names=False`` lets a contract through that
    names something unknown, for a command that writes a document about it for somebody else
    (and leaves the content of its extensions out, ``_extension_content.py``).
    """
    # Bundle (.tgz / .tar.gz) input — extract the resolved contract from
    # inside the archive instead of handing gzip bytes to the text loader.
    # ``fluid bundle`` already resolved every $ref and applied the
    # environment overlay at stage 1, so the in-bundle contract is final:
    # ``env`` is intentionally not re-applied here (a bundle is a frozen,
    # content-addressed artifact — re-overlaying it would break its digest
    # binding). This unblocks ``fluid plan <bundle>.tgz`` and
    # ``fluid apply <bundle>.tgz``, and makes plan.py's bundleDigest
    # injection reachable via the real CLI.
    #
    # Because ``env`` is not re-applied, an ``env`` that disagrees with the
    # one the bundle was built for is refused (``check_bundle_env``): it used
    # to be ignored, so ``fluid plan base.tgz --env aws`` planned the base
    # contract while the operator believed they were planning AWS.
    if _is_bundle_path(path):
        bundled = _load_bundle(path, env, logger)[0]
        return contract_for_engines(bundled, names=names) if acts else bundled

    try:
        loader = _imp("fluid_build.loader")
    except Exception as e:
        raise CLIError(1, "loader_import_failed", {"error": str(e)})
    # Every $ref resolved, in the base and in the overlay, before the merge;
    # one that cannot be resolved is an error, never a fallback to the base.
    if hasattr(loader, "load_with_overlay"):
        contract = loader.load_with_overlay(path, env)
    elif hasattr(loader, "load_contract"):
        contract = loader.load_contract(path)
    else:
        raise CLIError(2, "loader_missing_functions", {})

    # Normalize common alias values to their canonical form before any
    # downstream code (validator, planner, runner) reads them. Without
    # this, contracts using human-friendly aliases like ``sink.format=kafka``
    # or ``source.mode=incremental`` were rejected by the strict
    # JSON-schema enum check, forcing trial-and-error to discover the
    # canonical names.
    contract = _normalize_contract_aliases(contract)
    # Structural alias: the schema declares BOTH ``build:`` (singular
    # legacy) and ``builds:`` (plural, current) as valid top-level keys.
    # Every downstream consumer (build_runners, planners, validators)
    # only reads ``builds`` — without this normalization a contract
    # authored with the legacy ``build:`` form has its build silently
    # dropped on the way into ``fluid apply --mode amend-and-build``
    # (the runner logs "No builds defined in contract" and returns 0).
    # Coerce here so both schema forms behave identically end-to-end.
    contract = _normalize_singular_build_key(contract)
    contract = _normalize_map_keys(contract)
    if acts:
        contract = contract_for_engines(contract, names=names)
    return contract


def check_bundle_env(path: str, env: Optional[str], logger: logging.Logger) -> None:
    """Refuse an ``--env`` that disagrees with the environment a bundle was built for.

    A bundle is frozen: :func:`load_contract_with_overlay` never re-applies an
    overlay to one. So ``fluid plan bundle.tgz --env aws`` on a bundle built
    WITHOUT ``--env aws`` used to plan the base contract while the operator
    believed they were planning AWS. ``fluid bundle`` now records the env in
    the MANIFEST ``source`` block; this compares the two and raises
    ``CLIError(1, "bundle_env_mismatch")`` when they differ.

    * No ``env`` requested, or ``path`` is not a bundle: nothing to check.
    * Its contract still has an entry ``env`` in its ``environments`` block:
      refused, whatever the MANIFEST says. What is built for an environment
      has no such block left.
    * Bundle records no env at all (built before the block existed): WARNING,
      proceed — there is nothing to compare against.
    * Bundle built with no env and ``env`` is ``dev``: accepted, because dev
      is the base by convention — unless a dev overlay exists next to the
      recorded source contract, in which case the bundle skipped it.
    """
    if not env or not _is_bundle_path(path):
        return
    import tarfile

    from fluid_build.forge.core.bundle import bundle_source_contract, read_bundle_source

    try:
        source = read_bundle_source(Path(path))
    except (tarfile.TarError, OSError, ValueError):
        # Unreadable bundle: the loader's MANIFEST tamper gate reports that
        # with a precise event; do not pre-empt it with a vaguer one here.
        return
    loader = _imp("fluid_build.loader")
    # Whatever the MANIFEST says: a contract that still has the entry was not composed for it.
    left_out = loader.has_environment(_read_bundle_contract(path, logger)[0], env)
    if not left_out and (source is None or "env" not in source):
        logger.warning(
            "bundle_env_unrecorded: %s does not record the environment it was built for, "
            "and --env %r is never re-applied to a bundle. Rebuild it with "
            "`fluid bundle <contract> --env <env> --format tgz` to have this checked.",
            path,
            env,
        )
        return
    source = source or {}
    built = source.get("env")
    if built == env and not left_out:
        return
    base = built is None and source.get("overlay") is None and not left_out
    if base and env == loader.BASE_ENV_BY_CONVENTION:
        src_contract = bundle_source_contract(Path(path), source)
        if src_contract is None or loader.load_overlay_document(src_contract, env) is None:
            logger.info(
                "bundle_env_base: %s was built without --env; --env %r is the base "
                "contract by convention",
                path,
                env,
            )
            return
    if left_out:
        reason = (
            f"the contract in the bundle still has the entry environments.{env}, so the bundle was "
            f"built without applying it, and nothing is applied to a bundle. Build it again with "
            f"`fluid bundle <contract> --env {env} --format tgz`."
        )
    else:
        built_for = f"env {built!r}" if built else "no --env (the base contract)"
        reason = (
            f"the bundle was built for {built_for} but this stage was asked for "
            f"env {env!r}. A bundle is never re-overlaid; rebuild it with "
            f"`fluid bundle <contract> --env {env} --format tgz`, or pass the env "
            "it was built for."
        )
    raise CLIError(
        1,
        "bundle_env_mismatch",
        {
            "bundle": str(path),
            "bundle_env": built,
            "requested_env": env,
            "hint": reason,
        },
    )


def source_contract_path(
    path: str | Path,
    *,
    plan_data: Optional[Dict[str, Any]] = None,
) -> Optional[Path]:
    """The source contract file relative binding paths in ``path`` are anchored to.

    One answer for every input shape, so the stage that writes a local file
    and the stage that reads it back agree on where a relative
    ``binding.location.path`` lives (see ``fluid_build.util.binding_paths``):

    * a contract file: itself, resolved;
    * a bundle (``.tgz``): the source contract recorded in its MANIFEST, when
      that file still exists and declares the bundled contract's id;
    * a plan (``plan_data`` given): ``contract_metadata.source_contract`` when
      ``fluid plan`` recorded one (plans made from a bundle), else
      ``contract_metadata.source_path``, itself followed through the bundle
      when the plan was made from one.

    Returns ``None`` when a bundle or plan records no usable source contract;
    the caller picks its fallback and says why, with
    :func:`resolve_source_contract`'s reason.
    """
    return resolve_source_contract(path, plan_data=plan_data)[0]


def resolve_source_contract(
    path: str | Path,
    *,
    plan_data: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[Path], str]:
    """:func:`source_contract_path`, plus why it is ``None``: ``(path, "")`` or ``(None, why)``.

    ``why`` completes a sentence whose subject is ``path`` (e.g. "records
    source contract X, which no longer exists"), so a fallback warning can
    say which check failed instead of claiming nothing was recorded.
    """
    released = _APPLIED_RELEASE.get()
    if released is not None:
        return released.anchor, ""
    p = Path(path)
    if plan_data is not None:
        return _resolve_plan_source_contract(plan_data)
    if _is_bundle_path(str(p)):
        import tarfile

        from fluid_build.forge.core.bundle import resolve_bundle_source_contract

        try:
            return resolve_bundle_source_contract(p)
        except (tarfile.TarError, OSError, ValueError) as exc:
            return None, f"could not be read ({exc})"
    return p.resolve(), ""


def _resolve_plan_source_contract(plan_data: Dict[str, Any]) -> Tuple[Optional[Path], str]:
    """:func:`resolve_source_contract` for a plan: ``contract_metadata.source_contract``
    (recorded for plans made from a bundle), else ``source_path``, followed
    through the bundle when it names one, else the bundle this apply verified the
    plan against (:data:`_APPLIED_BUNDLE`).

    The recorded paths are the plan job's checkout, under ``planDigest``, so they
    win whenever they still exist. They are gone when the apply job checked the
    repository out at another path, as one CI job after another may. Then the
    verified bundle names its source contract relative to itself, through its
    provenance file. That file is outside every digest, so it gets the checks
    :func:`resolve_source_contract` gives a bundle (a relative path to a file that
    declares the bundled contract's id), and a dbt build's files there are still
    compared with the copy the bundle packs."""
    meta = plan_data.get("contract_metadata") if isinstance(plan_data, dict) else None
    if not isinstance(meta, dict):
        return None, "records no contract_metadata"
    reasons: List[str] = []
    for key in ("source_contract", "source_path"):
        recorded = meta.get(key)
        if not isinstance(recorded, str) or not recorded:
            continue
        if not Path(recorded).is_file():
            reasons.append(f"records {key} {recorded}, which no longer exists")
            continue
        if not _is_bundle_path(recorded):
            return Path(recorded).resolve(), ""
        resolved, why = resolve_source_contract(recorded)
        if resolved is not None:
            return resolved, ""
        reasons.append(f"records {key} {recorded}, a bundle that {why}")
    through_bundle = _applied_bundle_source(reasons)
    if through_bundle is not None:
        return through_bundle, ""
    return None, "; ".join(reasons) or "does not record a source contract"


def _applied_bundle_source(reasons: List[str]) -> Optional[Path]:
    """The source contract the bundle this apply verified names, or ``None``, with why
    appended to ``reasons`` when there is such a bundle."""
    applied = _APPLIED_BUNDLE.get()
    if applied is None:
        return None
    resolved, why = resolve_source_contract(applied)
    if resolved is None:
        reasons.append(f"is applied with the bundle {applied}, which {why}")
    return resolved


def source_contract_dir(
    path: str | Path,
    logger: Optional[logging.Logger] = None,
    *,
    plan_data: Optional[Dict[str, Any]] = None,
) -> Path:
    """Directory relative ``binding.location.path`` values in ``path`` resolve against.

    :func:`source_contract_path`'s parent. When a bundle or plan records no
    usable source contract, the input file's own directory, with a WARNING
    naming the check that failed, because a relative local path will then
    not land where the contract's author meant.
    """
    resolved, why = resolve_source_contract(path, plan_data=plan_data)
    if resolved is not None:
        return resolved.parent
    fallback = applied_input_folder(path)
    (logger or logging.getLogger("fluid.loader")).warning(
        "source_contract_unresolved: %s %s; relative binding paths are anchored at %s "
        "instead. Re-create it with the current `fluid bundle` / `fluid plan` from its "
        "workspace.",
        path,
        why,
        fallback,
    )
    return fallback


# Alias → canonical mapping table, applied at contract-load time.
# Add entries here whenever a human-friendly synonym diverges from the
# schema-enforced enum value. Keep the canonical name as the schema's
# enum entry; treat the alias as a soft-rewrite at load time.
_FIELD_ALIASES = {
    # source.mode
    ("builds", "properties", "source", "mode"): {
        "incremental": "incremental_append",
        "append": "incremental_append",
        "dedup": "incremental_dedup",
        "merge": "incremental_merge",
    },
    # source.kind
    ("builds", "properties", "source", "kind"): {
        "postgresql": "postgres",
        "mariadb": "mariadb",  # canonical for v0.7.3 multi-engine support
        "pg": "postgres",
    },
    # builds[].properties.sink.format
    ("builds", "properties", "sink", "format"): {
        "kafka": "iceberg",  # streaming sink → iceberg surrogate; the
        # canonical streaming-sink shape is ``binding.format=kafka_topic``
        # on the expose, not the build's sink.format
    },
    # exposes[].binding.format
    ("exposes", "binding", "format"): {
        "kafka": "kafka_topic",
        "kafka-topic": "kafka_topic",
        "snowflake-table": "snowflake_table",
        "bigquery-table": "bigquery_table",
        "redshift-table": "redshift_table",
        # Iceberg streaming-sink target: human-friendly aliases normalize to the
        # canonical ``iceberg`` enum at load time, so the schema validator only
        # ever sees ``iceberg`` (RFC-streaming-extension §6.4).
        "iceberg_table": "iceberg",
        "iceberg-table": "iceberg",
    },
}


def _normalize_singular_build_key(contract: Dict[str, Any]) -> Dict[str, Any]:
    """Coerce legacy singular ``build:`` into ``builds: [build]``.

    The 0.7.3 schema declares both top-level keys: ``build`` (singular,
    flagged "legacy" in the description) and ``builds`` (array, current).
    Downstream consumers — ``build_runners.base.run_builds_from_args``,
    the planner, the policy gate — only read ``builds`` (plural). A
    contract authored with the singular form therefore had its build
    silently dropped, and ``fluid apply --mode amend-and-build`` logged
    "No builds defined in contract" and returned 0 with nothing run.

    This normalization closes the loop: after it runs, both schema
    forms behave identically. If both keys are present the plural form
    wins (it's the canonical one and may already contain the singular
    entry plus siblings); if only ``build`` is present we promote it.
    """
    if not isinstance(contract, dict):
        return contract
    if "builds" in contract:
        # Plural already present — drop the legacy singular to avoid
        # downstream confusion. If the user set both, plural wins.
        if "build" in contract:
            from fluid_build._spec_results import build_breaks_a_rule

            # Kept when a rule of FLUID 0.8 is about it, so that the contract is refused.
            if not build_breaks_a_rule(contract):
                contract = dict(contract)
                del contract["build"]
        return contract
    build = contract.get("build")
    if isinstance(build, dict):
        contract = dict(contract)
        contract["builds"] = [build]
        del contract["build"]
    return contract


def _normalize_contract_aliases(contract: Dict[str, Any]) -> Dict[str, Any]:
    """Rewrite common alias values to their canonical form.

    The ``_FIELD_ALIASES`` table maps tuple-of-keys → {alias: canonical}.
    Walks the contract and rewrites any matching value found at the
    described path. Safe-by-default: unknown values pass through
    unchanged so the schema-validator still catches typos that aren't
    in the alias map.
    """
    if not isinstance(contract, dict):
        return contract

    def _rewrite_in_list(items, key_path: tuple, mapping: dict) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, dict):
                continue
            _rewrite_at_path(item, key_path, mapping)

    def _rewrite_at_path(node: Dict[str, Any], path: tuple, mapping: dict) -> None:
        if not path:
            return
        head, *rest = path
        if head not in node:
            return
        if not rest:
            current = node.get(head)
            if isinstance(current, str) and current in mapping:
                node[head] = mapping[current]
            return
        sub = node[head]
        if isinstance(sub, list):
            _rewrite_in_list(sub, tuple(rest), mapping)
        elif isinstance(sub, dict):
            _rewrite_at_path(sub, tuple(rest), mapping)

    from fluid_build._open_names import reads_open_names

    taken_as_written = reads_open_names(contract)
    for path_tuple, mapping in _FIELD_ALIASES.items():
        if taken_as_written and path_tuple[-1] == "format":
            continue  # 0.8 takes a name exactly as written: ``kafka`` is not ``kafka_topic``
        head = path_tuple[0]
        rest = path_tuple[1:]
        if head not in contract:
            continue
        sub = contract.get(head)
        if isinstance(sub, list):
            _rewrite_in_list(sub, rest, mapping)
        elif isinstance(sub, dict):
            _rewrite_at_path(sub, rest, mapping)

    return contract


def _normalize_map_keys(contract: Dict[str, Any]) -> Dict[str, Any]:
    """In a contract of 0.8.0, write ``required: true`` on each map key that does not say, so
    every reader of the types takes it as the version means it. An older one is untouched."""
    from fluid_build._schema_versions import at_least
    from fluid_build._tool_parts import SINCE

    if not isinstance(contract, dict) or not at_least(contract.get("fluidVersion"), SINCE):
        return contract
    from fluid_build.streaming.types import with_required_map_keys

    exposes = contract.get("exposes")
    for expose in exposes if isinstance(exposes, list) else []:
        declared = expose.get("contract") if isinstance(expose, dict) else None
        columns = declared.get("schema") if isinstance(declared, dict) else None
        if isinstance(columns, list):
            declared["schema"] = [with_required_map_keys(column) for column in columns]
    from fluid_build._forge_extensions import STREAMS

    builds = contract.get("builds")
    for build in builds if isinstance(builds, list) else []:
        held = build.get("extensions") if isinstance(build, dict) else None
        if not isinstance(held, dict):
            continue
        streams = held.get(STREAMS)
        if not isinstance(streams, dict):
            continue
        stream = streams.get("stream")
        if not isinstance(stream, dict):
            continue
        filled = _with_map_keys(stream)
        key = filled.get("key")
        if isinstance(key, dict):
            filled = {**filled, "key": _with_map_keys(key)}
        build["extensions"] = {**held, STREAMS: {**streams, "stream": filled}}
    return contract


def _with_map_keys(holder: Dict[str, Any]) -> Dict[str, Any]:
    """``holder`` with ``required`` on each map key of the columns of its ``schema``."""
    from fluid_build.streaming.types import with_required_map_keys

    columns = holder.get("schema")
    if not isinstance(columns, list):
        return holder
    return {**holder, "schema": [with_required_map_keys(column) for column in columns]}


def resolve_contract_env_templates(value: Any) -> Any:
    """Recursively resolve ``{{ env.VAR }}`` placeholders in every string leaf, deferring
    the ones whose variable is unset.

    ``plan``/``apply``/``verify`` render a contract strictly
    (:func:`fluid_build.cli._common.resolve_env_templates_in_contract`), but
    ``publish`` forwards the raw contract dict to the catalog adapter, and a
    catalog shows the template of a variable this machine does not hold. So
    without this pass raw placeholders like ``{{ env.SNOWFLAKE_DATABASE }}``
    land in the DMM server block and render in the UI as-is, and with it an
    unset variable's placeholder is left as written: the named
    ``UNSET_DEFER`` of :mod:`fluid_build.util.env_templates`, which is the one
    resolver. Also the preload of a contract a plan embeds, whose builds render
    it strictly when they run, and the validation report.

    Defense-in-depth: placeholders whose *name* looks like a credential
    (``{{ env.SNOWFLAKE_PASSWORD }}``, ``{{ env.DMM_API_KEY }}``, etc.) are
    left literal — the resolved contract is serialized back to YAML and
    shipped to the remote catalog, so resolving a secret-shaped placeholder
    here would silently exfiltrate the credential. A WARNING is emitted once
    per-variable-per-call so operators notice the unresolved placeholder
    rather than assume resolution succeeded.
    """
    # Lazy import keeps the CLI startup graph lean — this helper is only
    # called from publish/apply/verify paths, not from `fluid --help`.
    from fluid_build.util.env_templates import UNSET_DEFER, remember_filled, render_contract

    rendered = render_contract(
        value,
        unset=UNSET_DEFER,
        # The line is part of what publish and the exports print: byte for byte as it was.
        refusal=(
            "Refusing to resolve sensitive-looking env placeholder "
            "'{{ env.%s }}' in contract body; leaving literal. "
            "Catalog adapters forward contract YAML downstream \u2014 "
            "secrets must not ride along. If this value is not a "
            "secret, rename the env variable to something outside "
            "the password/secret/token/key family."
        ),
        logger=logging.getLogger("fluid.cli.publish"),
    )
    remember_filled(value, rendered)
    return rendered
