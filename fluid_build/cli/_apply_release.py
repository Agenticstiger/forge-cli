# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid apply RELEASE_DIR``: apply from a sealed release.

A directory that holds ``release.json`` (``fluid ship --release-dir``) is a fourth input of
``fluid apply``, beside a contract, a plan and a bundle. The release carries the plan CI
approved and the bundle it is bound to, so the run needs no checkout: the plan is the one
reviewed, not one re-planned from a contract, and the release is verified on every run.

:func:`prepare` runs these stages in this order. Each can refuse, and each refuses before the
next one writes anything, so a refusal never leaves a run half applied:

1. the combinations that make no sense (``--bundle``, ``--no-verify-plan-binding``), a mode
   that is no mode and a Python whose ``tarfile`` has no extraction filter;
2. with ``--require-signed``, the signature of ``release.json``; then the release is intact, by the
   check ``fluid runs verify-release`` makes, and nothing else is read from it before that says so;
   then it is the release ``--expect-release-digest`` names, when one is named;
3. the environment sealed in the release is ``--env`` (another Forge version is a warning);
4. ``release.json``, ``plan.json`` and ``bundle.tgz`` are each read once, are the bytes the
   verification hashed, the index's identity is the identity digest it states, and the plan and
   the bundle are the bytes that identity pins. Nothing reads the release folder again: the run
   uses these bytes;
5. every build is of a kind that may run from a release (``build_runners/_release_kinds.py``),
   and the plan was made for the mode asked for;
6. every member of the bundle passes the member check (``_apply_release_archive.scan``), and a
   dbt build has its project in it;
7. the plan's digests are checked against the bundle (``verify_plan_binding``) and so is the
   environment the bundle was built for, on the bytes read in stage 4;
8. the bundle is unpacked below ``<workspace>/.fluid/release/<manifest digest>/`` and checked
   against its MANIFEST (``_apply_release_tree.place``); each dbt project is checked against the
   packed files in the working folder, before it is settled under its final name.

A dry run (``--dry-run``, ``--mode dry-run``) stops after stage 7: it unpacks nothing and writes
nothing. A refusal at any stage leaves no ``.fluid/release/<manifest digest>`` folder behind.

``fluid apply`` then runs on the verified copies of ``plan.json`` and ``bundle.tgz`` it found
there, read again against the bytes that were verified just before it reads them
(:func:`note`), and its own plan binding runs as for any plan. The state folders
(``runtime/``, ``.fluid/``) and what the builds write stay in the workspace, the folder
``fluid apply`` is started in: a container must mount it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import sys
import tarfile
import tempfile
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Set, Tuple

from fluid_build._contract_loader import (
    CLIError,
    check_bundle_env,
    contract_for_engines,
    note_applied_release,
)
from fluid_build.cli import _apply_release_archive as arc
from fluid_build.cli import _apply_release_tree as tree

# Standard library and small; the cosign wrapper behind it is loaded only to check a signature.
from fluid_build.cli import _release_signature as signature

#: Bytes of ``release.json`` and of ``plan.json`` read (the limits ``verify_release`` reads with).
_MAX_INDEX_BYTES = 1_048_576
_MAX_PLAN_BYTES = 64 * 1_048_576
#: Problems a refusal lists.
_SHOWN_PROBLEMS = 5

#: What a build that keeps its dbt DuckDB file in the unpacked project is warned about.
DUCKDB_WARNING = (
    "this release's dbt DuckDB file lives in the release folder; name a path in the contract "
    "to keep it across releases"
)


@dataclass(frozen=True)
class _Sealed:
    """The three files of a release as they were read, once, and what they say."""

    identity: Dict[str, Any]
    bundle: bytes
    plan_bytes: bytes
    plan: Dict[str, Any]


def prepare(args: Any, logger: logging.Logger) -> Optional[tree.Placed]:
    """Verify the release ``args.contract`` names and unpack it; point ``args`` at the copies.

    On return ``args.contract`` is the verified ``plan.json`` and ``args.bundle`` the verified
    ``bundle.tgz``, both in the unpacked folder, and the result is the folder; the caller then
    calls :func:`note` (inside the run's scope). A dry run unpacks and writes nothing, says what
    it checked, and returns ``None``. Raises :class:`CLIError` with a stable ``apply_release_*``
    event (or the event of the plan check that refused)."""
    release = Path(str(args.contract))
    env = getattr(args, "env", None)
    _refuse_combinations(args)
    signer = signature.signer_from_args(args)
    expected = signature.expected_release(args)
    mode, dry_run = _resolve_mode(args)
    try:
        arc.require_data_filter()
    except arc.PythonTooOld as exc:
        raise CLIError(
            1,
            "apply_release_python_too_old",
            {"error": str(exc), "hint": "Nothing was unpacked or applied."},
        ) from None

    # The signature of release.json first: it pins every other file, so what is checked next
    # (the digests, the plan, the bundle) is checked against a file someone trusted signed.
    signed = _check_signature(release, signer)
    verified = _verified(release)
    if signed is not None:
        signature.require_signed_index(release, verified.objects, signed)
    signature.require_expected_release(release, verified.identity_digest, expected)
    _check_environment(verified.environment, env, release)
    sealed = _read_sealed(release, verified)
    _warn_on_forge_version(sealed.identity, release, logger)

    plan = sealed.plan
    contract = plan.get("contract")
    if not isinstance(contract, dict) or not contract:
        raise _plan_unsupported(release, "its plan.json embeds no contract")
    contract = contract_for_engines(contract)
    _check_kinds(contract, packed=None)
    _check_plan_mode(plan, mode)

    try:
        scanned = arc.scan(sealed.bundle)
    except arc.ArchiveRefused as exc:
        raise _archive_refused(release, "member check", exc) from None
    packed = arc.dbt_trees(scanned.manifest.get("files") or {})
    _check_kinds(contract, packed=set(packed))
    _warn_on_default_duckdb(contract)

    manifest_digest = verified.bundle_digest
    if not manifest_digest:
        raise _archive_refused(release, "bundle digest", "the identity pins no bundle digest")
    _check_bundle_bytes(plan, sealed.bundle, env, logger)
    if dry_run:
        from fluid_build._console import cprint

        cprint(
            f"Dry run of release {verified.identity_digest} from {release}: it is intact, "
            f"sealed for {verified.environment}, its builds may run from a release and its "
            "plan binding holds. Nothing was unpacked or applied."
        )
        return None
    workspace = Path.cwd().resolve()
    try:
        placed = tree.place(
            workspace,
            manifest_digest=manifest_digest,
            bundle=sealed.bundle,
            plan=sealed.plan_bytes,
            contract=contract,
            scanned=scanned,
            check=lambda projects: _check_dbt_projects(packed, projects),
        )
    except arc.PythonTooOld as exc:
        raise CLIError(1, "apply_release_python_too_old", {"error": str(exc)}) from None
    except tree.FolderRefused as exc:
        raise _archive_refused(release, "unpacking", exc, folder=True) from None
    except arc.ArchiveRefused as exc:
        raise _archive_refused(release, "unpacking", exc) from None

    args.contract = str(placed.plan)
    args.bundle = str(placed.bundle)
    from fluid_build._console import cprint

    cprint(
        f"Applying release {verified.identity_digest} from {release}: "
        f"{'reusing' if placed.reused else 'unpacked'} {placed.folder}"
    )
    return placed


def note(placed: tree.Placed, workspace: Optional[Path] = None) -> None:
    """Make the run use the unpacked release: its source contract is in the workspace, each
    build's dbt project is the one unpacked, and the run reads its plan through :func:`reread`.
    Call inside ``applied_bundle_scope``."""
    root = (workspace or Path.cwd()).resolve()
    note_applied_release(root / "contract.fluid.yaml", placed.projects, lambda: reread(placed))


def reread(placed: tree.Placed) -> bytes:
    """The plan copy's bytes, after the plan and bundle copies were read again and found to be
    the verified ones; the run parses exactly these and reads the bundle right after.
    Raises :class:`CLIError` (``apply_release_not_intact``) when a copy changed."""
    try:
        return tree.repin(placed)
    except arc.ArchiveRefused as exc:
        raise CLIError(
            1,
            "apply_release_not_intact",
            {
                "release": str(placed.folder),
                "status": "not-intact",
                "problems": [str(exc)],
                "hint": "A file of the unpacked release changed after it was verified. Nothing "
                "was applied.",
            },
        ) from None


# ---------------------------------------------------------------------------
# The stages
# ---------------------------------------------------------------------------


def _refuse_combinations(args: Any) -> None:
    if getattr(args, "bundle", None):
        raise CLIError(
            2,
            "apply_release_input_conflict",
            {
                "error": "--bundle cannot be combined with a release directory",
                "hint": (
                    "A release holds its own bundle and plan, and the run uses those. Pass the "
                    "release directory alone, or a plan with --bundle."
                ),
            },
        )
    if getattr(args, "no_verify_plan_binding", False):
        raise CLIError(
            2,
            "apply_release_input_conflict",
            {
                "error": "--no-verify-plan-binding cannot be combined with a release directory",
                "hint": (
                    "A release is applied for its verified binding. Apply a plan and a bundle "
                    "directly to waive the check."
                ),
            },
        )


def _resolve_mode(args: Any) -> Tuple[Optional[Any], bool]:
    """``(the apply mode, whether this is a dry run)``. A mode that is none is refused here,
    before anything is unpacked; the modes that apply no plan (reconcile, maintain) are not
    checked against the plan."""
    from fluid_build.forge.core.apply_modes import (
        is_dry_run,
        is_maintain,
        is_reconcile,
        parse_mode,
    )

    try:
        mode = parse_mode(getattr(args, "mode", None))
    except ValueError as exc:
        raise CLIError(1, "apply_mode_invalid", {"error": str(exc)}) from None
    dry_run = bool(getattr(args, "dry_run", False)) or is_dry_run(mode)
    return (None if is_reconcile(mode) or is_maintain(mode) else mode), dry_run


def _check_plan_mode(plan: Dict[str, Any], mode: Optional[Any]) -> None:
    """The mode ``fluid apply`` asks for is the one the plan was made for: the check it makes of
    every plan, made here so a mismatch is reported before anything is written."""
    if mode is None:
        return
    from fluid_build.cli.apply import _check_plan_mode as check

    check(plan, mode)


def _verified(release: Path) -> Any:
    """``verify_release`` of the directory, which must say intact."""
    from fluid_build.api.release import verify_release

    verified = verify_release(release)
    if not verified.intact:
        raise CLIError(
            verified.exit_code,
            "apply_release_not_intact",
            {
                "release": str(release),
                "status": verified.status,
                "problems": list(verified.problems[:_SHOWN_PROBLEMS]),
                "hint": (
                    f"Run `fluid runs verify-release {release}` for the full list. Nothing was "
                    "unpacked or applied."
                ),
            },
        )
    return verified


def _check_signature(release: Path, signer: Optional[signature.Signer]) -> Optional[str]:
    """The sha256 of the signed ``release.json`` once its signature verifies for ``signer``;
    ``None`` when no signature is required."""
    if signer is None:
        return None
    from fluid_build._console import cprint

    signed = signature.verify_signed_index(release, signer)
    cprint(f"The signature of {signature.INDEX_NAME} in {release} verifies for the signer named.")
    return signed


def _check_environment(sealed: Optional[str], env: Optional[str], release: Path) -> None:
    if sealed is not None and sealed == env:
        return
    raise CLIError(
        1,
        "apply_release_env_mismatch",
        {
            "release": str(release),
            "release_env": sealed,
            "requested_env": env,
            "hint": (
                f"The release was sealed for the environment {sealed!r}; pass --env {sealed} "
                "to apply it, or seal one for the environment you mean. Nothing was applied."
            ),
        },
    )


def _warn_on_forge_version(identity: Mapping[str, Any], release: Path, logger: Any) -> None:
    import fluid_build

    sealed = identity.get("forge_version")
    if isinstance(sealed, str) and sealed != fluid_build.__version__:
        logger.warning(
            "apply_release_forge_version_differs: %s was sealed by Forge %s and this is Forge %s; "
            "the plan binding still holds, but the plan was made by another version",
            release,
            sealed[:40],
            fluid_build.__version__,
        )


def _not_intact(release: Path, problem: str) -> CLIError:
    return CLIError(
        1,
        "apply_release_not_intact",
        {
            "release": str(release),
            "status": "not-intact",
            "problems": [problem],
            "hint": "Nothing was unpacked or applied.",
        },
    )


def _read_sealed(release: Path, verified: Any) -> _Sealed:
    """Each of ``release.json``, ``plan.json`` and ``bundle.tgz`` read once; the run uses these
    bytes and never opens the release again.

    Each is the sha256 the verification hashed (so none changed between that check and this
    read), the index's identity is the digest the verification reported (recomputed from the
    identity read here, never taken from the stored string), and the plan and bundle are what
    that identity pins."""
    from fluid_build.api.release import identity_intact
    from fluid_build.forge.core.plan_digest import (
        TOFU_PLAN_FIELD,
        PlanBindingError,
        checked_plan_digest,
    )

    hashed = {str(o.get("path")): o.get("sha256") for o in verified.objects}
    try:
        index_bytes = _read_regular(release / "release.json", _MAX_INDEX_BYTES)
        plan_bytes = _read_regular(release / "plan.json", _MAX_PLAN_BYTES)
        bundle_bytes = _read_regular(release / "bundle.tgz", arc.MAX_TOTAL_BYTES)
    except (OSError, arc.ArchiveRefused) as exc:
        raise _not_intact(
            release, f"release.json, plan.json or bundle.tgz cannot be read ({type(exc).__name__})"
        ) from None
    for name, data in (
        ("release.json", index_bytes),
        ("plan.json", plan_bytes),
        ("bundle.tgz", bundle_bytes),
    ):
        if hashed.get(name) != hashlib.sha256(data).hexdigest():
            raise _not_intact(release, f"{name} changed after the release was verified")
    try:
        index = json.loads(index_bytes)
        plan = json.loads(plan_bytes)
    except (ValueError, RecursionError):
        raise _not_intact(release, "release.json or plan.json is not JSON") from None
    if (
        not isinstance(index, dict)
        or not isinstance(plan, dict)
        or not isinstance(index.get("identity"), dict)
        or not identity_intact(index)
        or index.get("identity_digest") != verified.identity_digest
    ):
        raise _not_intact(
            release, "its identity is not the one that was verified (the identity_digest differs)"
        )
    identity = index["identity"]
    pinned_plan = identity.get("plan")
    if not isinstance(pinned_plan, Mapping):
        raise _plan_unsupported(release, "the release pins no plan")
    pinned_bundle = identity.get("bundle")
    sealed_sha = pinned_bundle.get("sha256") if isinstance(pinned_bundle, Mapping) else None
    try:
        plan_digest = checked_plan_digest(plan)
    except PlanBindingError:
        plan_digest = ""  # the release verification has said why; the plan changed since
    if sealed_sha != "sha256:" + hashlib.sha256(
        bundle_bytes
    ).hexdigest() or plan_digest != pinned_plan.get("plan_digest"):
        raise _not_intact(release, "bundle.tgz or plan.json is not the one the identity pins")
    if plan.get(TOFU_PLAN_FIELD) is not None:
        raise _plan_unsupported(
            release,
            "its plan binds a saved OpenTofu plan, which a release does not carry "
            "(plan.tfplan and its lock file are not part of one)",
        )
    return _Sealed(identity=identity, bundle=bundle_bytes, plan_bytes=plan_bytes, plan=plan)


def _check_bundle_bytes(
    plan: Dict[str, Any], bundle: bytes, env: Optional[str], logger: logging.Logger
) -> None:
    """The plan's digests against the bundle, and the environment the bundle was built for
    against ``--env``: the two checks ``fluid apply`` makes of every bound plan and bundle, made
    here on the bytes that were verified, before anything is unpacked, so a refusal leaves no
    folder behind. The bytes go to a private temporary folder outside the workspace, because
    both checks take a path; the run makes them again on its copies.

    A bundle that cannot be read as an archive is ``apply_release_not_intact`` (the member check
    has read it already, so this is not expected)."""
    from fluid_build.forge.core.plan_digest import PlanBindingError, verify_plan_binding

    try:
        with tempfile.TemporaryDirectory(prefix="fluid-release-") as scratch:
            path = Path(scratch) / "bundle.tgz"
            tree._write(path, bundle)
            verify_plan_binding(plan, bundle_path=path)
            check_bundle_env(str(path), env, logger)
    except PlanBindingError as exc:
        raise CLIError(
            1,
            f"apply_plan_digest_{exc.kind.replace('-', '_')}",
            context={"kind": exc.kind, "error": str(exc)},
        ) from None
    except UNREADABLE as exc:
        raise unreadable_copy("the release's bundle", exc) from None


#: What reading a bundle that is not a gzip tar can raise.
UNREADABLE = (OSError, EOFError, tarfile.TarError, zlib.error, ValueError)


def unreadable_copy(what: str, exc: BaseException) -> CLIError:
    """``apply_release_not_intact`` for a file of a release that cannot be read as the archive it
    was verified to be (a copy replaced after it was pinned)."""
    return CLIError(
        1,
        "apply_release_not_intact",
        {
            "status": "not-intact",
            "problems": [
                f"{what} cannot be read as the archive that was verified ({type(exc).__name__})"
            ],
            "hint": "A file of the unpacked release changed after it was verified. Nothing was "
            "applied.",
        },
    )


def _check_dbt_projects(
    packed: Mapping[str, Mapping[str, str]], projects: Mapping[str, Path]
) -> None:
    """Each dbt project as unpacked (in the working folder, before it is settled) is the packed
    files, read as dbt reads a project: the check ``fluid apply`` makes before it runs dbt, made
    here too so a mismatch stops before the run writes anything. (The run makes it again.)"""
    from fluid_build.build_runners.dbt.project_files import check_project

    for build_id, files in sorted(packed.items()):
        project = projects.get(build_id)
        problem = (
            "its project folder was not laid out"
            if project is None
            else check_project(project, dict(files))
        )
        if problem is not None:
            error = (
                f"the dbt project of build {build_id!r} as unpacked differs from the copy the "
                f"release's bundle packs: {problem}"
            )
            raise CLIError(
                1,
                "apply_plan_digest_bundle_mismatch",
                context={"kind": "bundle-mismatch", "error": error},
            )


def _warn_on_default_duckdb(contract: Mapping[str, Any]) -> None:
    """One line, once, when a dbt build keeps its DuckDB file where dbt puts it by default:
    ``target/dev.duckdb`` of the project, which a release unpacks below its own folder, so
    every release starts with an empty database."""
    from fluid_build.build_runners._release_kinds import build_kind

    for build in contract.get("builds") or []:
        if not isinstance(build, Mapping) or build_kind(build) != "dbt":
            continue
        execution = build.get("execution")
        runtime = execution.get("runtime") if isinstance(execution, Mapping) else None
        runtime = runtime if isinstance(runtime, Mapping) else {}
        platform = str(runtime.get("platform", "local")).strip().lower()
        resources = runtime.get("resources")
        properties = build.get("properties")
        named = (isinstance(resources, Mapping) and resources.get("path")) or (
            isinstance(properties, Mapping) and properties.get("path")
        )
        if platform in ("duckdb", "local") and not named:
            sys.stderr.write(f"warning: {DUCKDB_WARNING}\n")
            return


def _check_kinds(contract: Mapping[str, Any], packed: Optional[Set[str]]) -> None:
    from fluid_build.build_runners._release_kinds import RELEASE_SAFE_KINDS, refused_builds

    refused = refused_builds(contract, packed_dbt=packed)
    if not refused:
        return
    named = ", ".join(f"{build} ({kind})" for build, kind in refused)
    raise CLIError(
        1,
        "apply_release_build_kind_not_supported",
        {
            "builds": [{"build": build, "kind": kind} for build, kind in refused],
            "hint": (
                f"A release runs only builds whose code it carries: {', '.join(sorted(RELEASE_SAFE_KINDS))} "
                f"(a dbt build needs its project packed in the bundle). Refused: {named}. "
                "Apply from the checkout for these builds. Nothing was unpacked or applied."
            ),
        },
    )


def _plan_unsupported(release: Path, why: str) -> CLIError:
    return CLIError(
        1,
        "apply_release_plan_unsupported",
        {
            "release": str(release),
            "error": why,
            "hint": "Seal a release with a plan (`fluid ship --release-dir`). Nothing was applied.",
        },
    )


def _archive_refused(release: Path, stage: str, why: Any, folder: bool = False) -> CLIError:
    hint = (
        "The folder this release is unpacked into is not one fluid apply trusts. Nothing was "
        "applied, and no partial folder is left in .fluid/release/."
        if folder
        else "The bundle in this release is not one that fluid apply unpacks. Nothing was "
        "applied, and no partial folder is left in .fluid/release/."
    )
    return CLIError(
        1,
        "apply_release_archive_refused",
        {"release": str(release), "stage": stage, "error": str(why), "hint": hint},
    )


def _read_regular(path: Path, limit: int) -> bytes:
    """A regular file's bytes, opened without following a link; more than ``limit`` is an error."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path.name} is not a regular file")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise OSError(f"{path.name} is longer than {limit} bytes")
    return data


__all__: List[str] = ["UNREADABLE", "note", "prepare", "reread", "unreadable_copy"]
