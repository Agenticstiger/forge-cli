# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""fluid bundle — resolve $ref pointers and emit a single bundled contract.

This is the inverse of ``fluid split``.

Previously registered under the hidden alias ``fluid compile`` for backwards
compatibility; that alias was removed when the 11-stage pipeline landed. Use
``fluid bundle`` directly.

Usage:
    fluid bundle contract.fluid.yaml
    fluid bundle contract.fluid.yaml --out contract.bundled.fluid.yaml
    fluid bundle contract.fluid.yaml --env prod --out bundled.yaml
    fluid bundle contract.fluid.yaml --format json --out bundled.json
"""

from __future__ import annotations

import argparse
import functools
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

try:
    import yaml  # type: ignore
except Exception:  # pragma: no cover
    yaml = None

from fluid_build.attribution.keys import environment_from_args

from .._console import shown_error
from ..loader import RefResolutionError, collect_overlay_warnings, contract_has_refs
from ..observability.secret_redactor import SecretRedactingFilter
from ..observability.tracing import traced_stage
from ._logging import OwnLinesOnly, wire_log_wanted

COMMAND = "bundle"


def register(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser(
        COMMAND,
        help="Resolve $ref pointers and emit a single bundled contract",
        description=(
            "Bundle a multi-file FLUID contract into a single document by resolving\n"
            "all $ref pointers.  This is the inverse of 'fluid split'.\n\n"
            "This is useful for:\n"
            "  - Inspecting the fully-resolved contract before apply/validate\n"
            "  - Archiving a snapshot of all fragments as one document\n"
            "  - Sharing a self-contained contract with other tools\n"
            "  - Debugging $ref resolution issues"
        ),
        epilog=(
            "Examples:\n"
            "  fluid bundle contract.fluid.yaml                    # print to stdout\n"
            "  fluid bundle contract.fluid.yaml --out bundled.yaml # write to file\n"
            "  fluid bundle contract.fluid.yaml --env prod         # with overlay\n"
            "  fluid bundle contract.fluid.yaml --format json      # JSON output\n"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "contract",
        nargs="?",
        default=None,
        help=(
            "Path to the root FLUID contract file. When omitted, "
            "auto-finds ``contract.fluid.yaml`` in the current directory."
        ),
    )
    p.add_argument(
        "--out",
        "-o",
        default="-",
        help=(
            "Output path (default: '-', stdout for yaml and json; for tgz, "
            "<contract dir>/<contract id>.fluid.bundle.tgz)"
        ),
    )
    p.add_argument(
        "--env",
        "-e",
        default=None,
        help="Environment overlay to apply after ref resolution",
    )
    p.add_argument(
        "--format",
        "-f",
        choices=["yaml", "json", "tgz"],
        default=None,
        help=(
            "Output format. ``yaml`` (default) and ``json`` emit a single "
            "resolved-contract document. ``tgz`` emits a deterministic "
            "content-addressable bundle with a MANIFEST.json, SHA-256 per "
            "file, a merkle root, and inline SQL/OpenAPI extracted into "
            "sources/ (replaced by {'$source': 'sources/...'} sentinels). "
            "The dbt project of each dbt build is packed under "
            "sources/dbt/<build id>/ (the files dbt reads; never profiles.yml, "
            "target/, logs/ or dbt_packages/), so the plan binds it and "
            "apply refuses a checkout whose files differ. "
            "The tgz format is the canonical input to every downstream "
            "stage of the 11-stage pipeline."
        ),
    )
    p.add_argument(
        "--sign",
        action="store_true",
        default=False,
        help=(
            "Sign the output tgz with Sigstore cosign. Default mode is "
            "keyless OIDC — works on GitHub Actions, GitLab CI, "
            "CircleCI, and GCP WIF out-of-the-box (cosign auto-detects). "
            "For Bitbucket Pipelines / air-gapped / regulatory setups, "
            "pair with ``--sign-key <path-or-kms-uri>``. "
            "Writes one Sigstore bundle, ``<bundle>.sigstore.json`` (the "
            "signature, the certificate in keyless mode, the log proof), "
            "next to the bundle. Requires the ``cosign`` binary on PATH "
            "(sign and verify with the same major version); fails loud if "
            "absent. Ignored for yaml/json output."
        ),
    )
    p.add_argument(
        "--sign-key",
        default=None,
        help=(
            "Keyed-mode signing key reference. Pass a local file path to "
            "a cosign.key OR a KMS URI (awskms://, gcpkms://, azurekms://, "
            "hashivault://, k8s://, pkcs11://, file://). Selects keyed "
            "mode over the default keyless OIDC. Requires COSIGN_PASSWORD "
            "env var for encrypted local keys. Ignored when --sign is "
            "not set."
        ),
    )
    p.add_argument(
        "--attest",
        action="store_true",
        default=False,
        help=(
            "Emit an in-toto v1 Statement with SLSA Provenance v1 "
            "predicate next to the bundle (``<bundle>.intoto.jsonl``). "
            "Records git commit SHA, CI run URL, bundle digest, and "
            "builder identity so verifiers can trace the bundle back "
            "to a specific commit + CI job. Works offline (falls back "
            "to a localhost builder + UUID run-id); full SLSA Level 2 "
            "requires running from a trusted build service. Can be "
            "combined with ``--sign`` to cosign the attestation too."
        ),
    )
    p.set_defaults(cmd=COMMAND, func=run)


def _infer_format(out: str, explicit: str | None) -> str:
    """Determine output format from --format flag, --out extension, or default to YAML.

    ``.tgz`` / ``.tar.gz`` suffixes imply ``--format tgz`` unless the user
    explicitly passed a different format.
    """
    if explicit:
        return explicit
    if out and out != "-":
        lowered = out.lower()
        if lowered.endswith(".tgz") or lowered.endswith(".tar.gz"):
            return "tgz"
        suffix = Path(out).suffix.lower()
        if suffix == ".json":
            return "json"
    return "yaml"


def _serialize(contract: Dict[str, Any], fmt: str) -> str:
    """Serialize a contract dict to YAML or JSON string."""
    if fmt == "json":
        return json.dumps(contract, indent=2, default=str) + "\n"
    if yaml is None:
        raise RuntimeError(
            "YAML output requires PyYAML. Install with: pip install pyyaml\nOr use --format json"
        )
    # Lazy, as the tgz branch's import is: the module is not needed to print --help.
    from fluid_build.forge.core.bundle import ExactDumper

    # ``ExactDumper`` writes a text holding NEL, LS or PS double-quoted with escapes, so the
    # file reads back as the document that was written; any other value is written as before.
    return yaml.dump(
        contract,
        Dumper=ExactDumper,
        default_flow_style=False,
        allow_unicode=True,
        sort_keys=False,
        width=120,
    )


def _json_name(key: Any) -> Optional[str]:
    """The name ``json.dumps`` writes for the mapping key ``key``: a string as it is, and a
    number, a boolean or ``None`` as JSON writes that value (``200``, ``1.5``, ``true``,
    ``null``). ``None`` for any other key, which ``json.dumps`` refuses on its own."""
    if isinstance(key, str):
        return key
    if key is None or isinstance(key, (bool, int, float)):
        return json.dumps(key)
    return None


def _json_name_clash(document: Any) -> Optional[Tuple[str, List[Any], str]]:
    """The first mapping of ``document`` whose keys JSON writes as one name: its JSON
    pointer, those keys, and the name. ``None`` when every mapping can be written.

    YAML keeps ``200`` and ``"200"`` apart (``true`` and ``"true"``, ``null`` and
    ``"null"``), and so does the composed contract; ``json.dumps`` writes each pair as one
    name, twice. RFC 8259 leaves a repeated name to the reader, and every reader of a
    contract refuses one, this bundle's own output included. Iterative, each container
    visited once.
    """
    from ..util.ref_confinement import format_pointer

    seen: Set[int] = set()
    stack: List[Tuple[Any, Tuple[Union[str, int], ...]]] = [(document, ())]
    while stack:
        node, at = stack.pop()
        if not isinstance(node, (dict, list)) or id(node) in seen:
            continue
        seen.add(id(node))
        if isinstance(node, list):
            stack.extend((item, (*at, i)) for i, item in reversed(list(enumerate(node))))
            continue
        names: Dict[str, List[Any]] = {}
        for key in node:
            name = _json_name(key)
            if name is not None:
                names.setdefault(name, []).append(key)
        for name, keys in names.items():
            if len(keys) > 1:
                return format_pointer(at), keys, name
        stack.extend(
            (value, (*at, _json_name(key) or str(key)))
            for key, value in reversed(list(node.items()))
        )
    return None


def _json_name_clash_message(pointer: str, keys: List[Any], name: str) -> str:
    """Why ``--format json`` refuses a contract (:func:`_json_name_clash`), for stderr."""
    from ..util.excerpt import excerpt
    from ..util.masked_values import mask_pointer

    written = " and ".join(excerpt(repr(k) if isinstance(k, str) else json.dumps(k)) for k in keys)
    where = (
        f"the mapping at JSON pointer '{excerpt(mask_pointer(pointer))}'"
        if pointer
        else "the root mapping"
    )
    return (
        f"❌ --format json cannot write this contract: {where} has the keys {written}, "
        f"which JSON writes as one name, {excerpt(json.dumps(name))}; a reader keeps only "
        f"one of them, and fluid refuses the file. Use --format yaml, which keeps them "
        f"apart, or rename one of the keys.\n"
    )


def materialize_contract(
    contract_path: str | Path,
    env: Optional[str],
    logger: logging.Logger,
    *,
    compile_logger: Optional[logging.Logger] = None,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """The document ``fluid bundle <contract> --env <env>`` freezes, and the overlay it merged.

    :func:`fluid_build.loader.compose_contract`, the composition every other
    stage reads: every ``$ref`` resolved, in the overlay too, then the
    ``env`` overlay deep-merged, found by the same candidate search as every
    other stage, with the same loud notice when ``env`` names an overlay that
    does not exist. Nothing else: no alias or ``build:`` -> ``builds:``
    normalisation, and ``{{ env.* }}`` placeholders stay unresolved.
    ``fluid generate artifacts <contract> --env`` calls this too, so its
    artifacts are the ones the bundle would produce.

    Raises what :func:`compose_contract` raises (``FileNotFoundError``,
    :class:`RefResolutionError`, an ``OverlayMergeError`` naming the overlay,
    ...); the caller maps them to its exit codes.
    """
    from .._contract_loader import contract_for_engines, refuse_containers
    from ..loader import compose_contract

    quiet = compile_logger or logger
    quiet.info("compile_start", extra={"path": str(contract_path)})
    composed = compose_contract(contract_path, env, logger=logger)
    quiet.info("compile_done", extra={"path": str(contract_path)})
    # Only the refusals of it: the document stays as it is written.
    refuse_containers(contract_for_engines(composed.document, names=False))
    return composed.document, composed.overlay


def _applied_for(contract_path: str | Path, env: str, source: Dict[str, Any]) -> str:
    """What made the bundled contract the one of ``env``."""
    from ..loader import available_environments, available_overlay_envs

    declared = env in available_environments(contract_path)
    own = declared and env not in available_overlay_envs(contract_path)
    overlay = source.get("overlay")
    if own and not overlay:
        return f"environments.{env} of the contract"
    return f"overlay: {overlay or 'none (base contract)'}"


def bundle_contract_id(compiled: Dict[str, Any]) -> str:
    """The ``contractId`` ``fluid bundle --format tgz`` records for ``compiled``."""
    data_product = compiled.get("dataProduct")
    return str(
        compiled.get("id")
        or compiled.get("name")
        or (data_product.get("id") if isinstance(data_product, dict) else None)
        or ""
    )


def _dbt_projects(
    compiled: Dict[str, Any], contract_path: Path
) -> Optional[Tuple[Dict[str, Any], str]]:
    """The dbt project of each dbt build as the tgz packs it, and the lines that report
    them; ``None`` after saying why they cannot be packed.

    Found as the dbt runner finds it (anchored at this contract, confined to its
    workspace) and read as it is on disk
    (``build_runners/dbt/project_files.py``). Function-local import: the build
    runners stay off the ``--help`` path.
    """
    from fluid_build._contract_loader import _normalize_singular_build_key
    from fluid_build.build_runners.dbt.project_files import (
        DbtProjectFilesError,
        collect_bundle_projects,
    )

    try:
        # The legacy ``build:`` packs too: plan and apply read it as ``builds``. The
        # bundled contract itself stays as authored (this view is a copy).
        projects = collect_bundle_projects(
            _normalize_singular_build_key(compiled), contract_path.resolve()
        )
    except DbtProjectFilesError as e:
        sys.stderr.write(f"❌ Bundle tgz build failed: {shown_error(e)}\n")
        return None
    report = "".join(
        f"   dbt project: {build_id} ({len(files)} files, sources/dbt/{build_id}/)\n"
        for build_id, files in projects.items()
    )
    return projects, report


def _restores_logging_state(fn):
    """Snapshot + restore the loggers ``run`` may mutate.

    When writing a bundle to stdout (``--out -``), ``run`` redirects
    stdout-polluting log output to stderr by adding a handler AND setting
    ``propagate = False`` on the root logger, the caller's logger, and
    ``fluid.loader`` (see the ``out == "-"`` block below). That mutation is
    process-global and previously leaked: a single ``fluid bundle … --out -``
    call left ``root.propagate = False`` (plus an extra stderr handler) in
    place for the rest of the process, silently breaking log propagation for
    every later caller in the same interpreter — including pytest's
    ``caplog``, which captures at the root (the symptom was unrelated tests
    asserting on captured records flaking by run order). One-shot in a real
    CLI process, but corrupting under test runners and any library embedding of the CLI. Snapshotting each affected
    logger's handlers + ``propagate`` on entry and restoring them on exit
    keeps the redirect scoped to the single call.
    """

    @functools.wraps(fn)
    def _wrapper(args: argparse.Namespace, logger: logging.Logger) -> int:
        # Mirror run()'s exact (args, logger) signature, not a variadic
        # form: tests/test_engine.py scans this module's source text for
        # stage fields, so a ``.get`` lookup on a keyword dict here would be
        # mis-read as a phantom stage field.
        affected = [logging.getLogger(), logging.getLogger("fluid.loader")]
        if isinstance(logger, logging.Logger):
            affected.append(logger)
        # De-dupe by identity so a logger that happens to BE root or
        # fluid.loader isn't snapshotted (and restored) twice.
        seen: set[int] = set()
        saved = []
        for lg in affected:
            if id(lg) in seen:
                continue
            seen.add(id(lg))
            saved.append((lg, lg.handlers[:], lg.propagate))
        try:
            return fn(args, logger)
        finally:
            for lg, handlers, propagate in saved:
                lg.handlers[:] = handlers
                lg.propagate = propagate

    return _wrapper


@traced_stage("bundle")
@_restores_logging_state
@environment_from_args
def run(args: argparse.Namespace, logger: logging.Logger) -> int:
    # UX hardening pass — accept the bare ``fluid bundle`` invocation
    # when CWD has a ``contract.fluid.yaml``. Mirrors ``fluid validate``'s
    # ergonomics so the same workflow works across commands.
    from fluid_build.cli._common import CLIError, auto_find_contract

    if not auto_find_contract(args):
        raise CLIError(
            1,
            "contract_required",
            {
                "message": (
                    "No contract path supplied and no ``contract.fluid.yaml`` "
                    "found in the current directory."
                )
            },
        )

    # F1 / F6: validate the operator-supplied contract path (traversal,
    # forbidden system paths, symlink) before it reaches the loader /
    # ``_parse_file``. Covers both the explicit positional arg and an
    # auto-found CWD contract. A missing file is mapped to exit code 2 to
    # preserve ``fluid bundle``'s long-standing "file not found → 2"
    # contract; traversal / forbidden-path rejections still raise.
    from fluid_build.cli.core import FluidCLIError
    from fluid_build.cli.security import validate_cli_path

    try:
        args.contract = str(validate_cli_path(args.contract, mode="read", file_type="contract"))
    except FluidCLIError as exc:
        # ``validate_cli_path`` specialises the slug for contracts; accept
        # both spellings so this branch keeps firing for a missing file.
        if exc.event in ("file_not_found", "contract_file_not_found"):
            sys.stderr.write(f"❌ File not found: {args.contract}\n")
            return 2
        raise

    contract_path = args.contract
    out = args.out
    env = args.env

    # F1: validate the ``--out`` write target (skipped for ``-`` stdout).
    # ``must_exist=False`` — the bundle file does not exist yet.
    if out and out != "-":
        out = str(validate_cli_path(out, mode="write", must_exist=False, file_type="output"))

    # When writing to stdout, move ALL log output to stderr so it doesn't
    # corrupt the YAML/JSON output.  Walk every logger that might write to
    # stdout and replace the handler with a stderr-targeted one.
    if out == "-":
        _stderr_handler = logging.StreamHandler(sys.stderr)
        _stderr_handler.setFormatter(logging.Formatter("%(message)s"))
        # The handler is shared by loggers that do not propagate, so the filter sits on it:
        # the records of every one of them print masked.
        _stderr_handler.addFilter(SecretRedactingFilter())
        if (
            not wire_log_wanted()
        ):  # it goes on the root logger too, where the libraries' lines arrive
            _stderr_handler.addFilter(OwnLinesOnly())
        for _lgr in [logging.getLogger(), logger, logging.getLogger("fluid.loader")]:
            for h in list(_lgr.handlers):
                if getattr(h, "stream", None) is sys.stdout:
                    _lgr.removeHandler(h)
            _lgr.addHandler(_stderr_handler)
            _lgr.propagate = False

    # ``--out`` left out means the same for every contract, fragments/ beside it or not:
    # yaml and json go to stdout, a tgz to ``<contract id>.fluid.bundle.tgz``. (A
    # fragment layout used to get ``contract.bundled.fluid.yaml`` instead, a tgz too,
    # so a pipe received nothing and a later stage read gzip bytes as YAML.)
    contract_dir = Path(contract_path).parent

    fmt = _infer_format(out, args.format)

    # Use a quiet logger for the compile step when writing to stdout,
    # so compile_start/compile_done don't pollute the output.
    _compile_logger = logger
    if out == "-":
        _compile_logger = logging.getLogger("fluid.bundle.quiet")
        _compile_logger.setLevel(logging.WARNING)

    try:
        # Compile (resolve all $ref pointers), then apply the environment
        # overlay on top when requested, with the same loud notice as every
        # other stage when ``--env`` names an overlay that does not exist: a
        # bundle is the root of trust for stages 2-9, so a silently
        # un-overlaid bundle poisons every one of them. A positional overlay
        # patch that lands on another entry is collected, not only logged: a
        # bundle is never re-overlaid, so the tgz MANIFEST records it for
        # ``fluid validate <bundle> --strict`` (pipeline stage 2) to fail on.
        with collect_overlay_warnings() as overlay_warnings:
            compiled, overlay_path = materialize_contract(
                contract_path, env, logger, compile_logger=_compile_logger
            )

    except FileNotFoundError as e:
        sys.stderr.write(f"❌ File not found: {shown_error(e)}\n")
        return 2
    except RefResolutionError as e:
        sys.stderr.write(f"❌ $ref resolution error: {shown_error(e)}\n")
        return 2
    except CLIError:
        raise
    except Exception as e:
        sys.stderr.write(f"❌ Compilation failed: {shown_error(e)}\n")
        return 1

    # The overlay is merged into the bundle for good, so an overlay that changes the contract's
    # privacy block (the data owner's rules for a release, which only the contract itself sets),
    # takes away a tie to a column it lists, or adds an expose or column it was not written for
    # is refused here, in every format, before anything is written. The base is composed without the
    # compile_start/compile_done events: a bundle reports one compile, the one it writes.
    # The bundle records when the overlay left the block and every tie to a column it lists
    # alone, so ``fluid profile`` and ``fluid privacy-audit`` can take it.
    privacy_unchanged = False
    if env:
        from fluid_build.cli import _privacy_overlay
        from fluid_build.loader import compose_contract

        try:
            base = compose_contract(contract_path, None, logger=logger).document
        except Exception as e:
            sys.stderr.write(f"❌ Compilation failed: {shown_error(e)}\n")
            return 1
        refused = _privacy_overlay.overlay_privacy_refusal(env, base, compiled)
        if refused is not None:
            raise CLIError(1, "bundle_privacy_policy_overlay", refused)
        privacy_unchanged = _privacy_overlay.privacy_left_alone(base, compiled)

    # The loader logs a warning the block took at DEBUG only: say it here, once.
    for warning in overlay_warnings:
        logger.warning("%s", warning.message, extra={"event": warning.event})

    # Feedback: tell the user if the contract had nothing to bundle
    # (suppressed for --format tgz — the tgz has fragments regardless of refs)
    if not env and fmt != "tgz" and not contract_has_refs(contract_path):
        sys.stderr.write(
            "ℹ️  Contract has no $ref pointers — already a single file.\n"
            "   Use 'fluid split' first to break it into fragments,\n"
            "   then 'fluid bundle' to reassemble.\n"
        )

    # ── tgz branch: canonical deterministic bundle (stage-1 pipeline output) ──
    if fmt == "tgz":
        from fluid_build.forge.core.bundle import (
            _slug,
            build_bundle_tgz,
            make_bundle_source,
            packet_digest,
            provenance_path,
        )

        # Product-id defaulted output filename. Bundles travel outside the
        # product folder (CI artifact stores, S3, catalog publish). Naming
        # them after the product makes them self-identifying in a shared
        # bin — matches how wheels / npm packages / OCI images are named.
        # Override by passing ``--out <explicit-path>``.
        contract_id_raw = bundle_contract_id(compiled)
        if out == "-":
            if contract_id_raw:
                default_name = f"{_slug(str(contract_id_raw))}.fluid.bundle.tgz"
            else:
                default_name = "contract.fluid.bundle.tgz"
            # The write check an explicit --out gets: a symlink planted at the default
            # name cannot point the write at a forbidden path.
            out = str(
                validate_cli_path(
                    str(contract_dir / default_name),
                    mode="write",
                    must_exist=False,
                    file_type="output",
                )
            )
            sys.stderr.write(
                f"ℹ️  --out not specified; defaulting to {out}\n"
                f"   (derived from contract.id; override with --out <path>)\n"
            )

        # Provenance for the downstream stages: where the source contract
        # lives relative to the bundle (so a relative ``location.path`` is
        # anchored at the contract's directory, as it is when the contract
        # itself is the input) and which environment was applied (so
        # ``plan`` / ``apply`` / ``verify --env X`` can refuse a bundle built
        # for a different one), with the overlay warnings the merge raised (so
        # ``fluid validate <bundle> --strict`` fails on them). Outside the merkle
        # root: the digest still names the contract alone. The env and warnings
        # go into MANIFEST.json; the paths into <bundle>.provenance.json beside
        # it, so the packet's bytes do not depend on --out or the checkout.
        source = make_bundle_source(
            Path(contract_path),
            Path(out),
            env=env,
            overlay_path=overlay_path,
            overlay_warnings=[warning.message for warning in overlay_warnings],
            privacy_unchanged=privacy_unchanged,
        )
        packed = _dbt_projects(compiled, Path(contract_path))
        if packed is None:
            return 1
        dbt_projects, dbt_report = packed
        # The policy the release's compute classes are in, packed under the digest.
        from fluid_build import compute_policy, compute_snapshot
        from fluid_build._contract_loader import _normalize_singular_build_key

        try:
            policy_bytes, policy_warnings = compute_snapshot.take(
                _normalize_singular_build_key(compiled), Path(contract_path), env
            )
        except compute_policy.ComputePolicyError as e:
            sys.stderr.write(f"❌ Bundle tgz build failed: {shown_error(e)}\n")
            return 1
        for policy_warning in policy_warnings:
            logger.warning("%s", policy_warning)
        try:
            digest = build_bundle_tgz(
                compiled,
                Path(out),
                contract_id=str(contract_id_raw),
                source=source,
                dbt_projects=dbt_projects,
                compute_policy=policy_bytes,
            )
        except Exception as e:
            sys.stderr.write(f"❌ Bundle tgz build failed: {shown_error(e)}\n")
            return 1

        packet = packet_digest(Path(out))
        sys.stderr.write(f"✅ Bundle written to {out}\n")
        sys.stderr.write(f"   digest: {digest}\n")
        sys.stderr.write(f"   packet: {packet}\n")
        if provenance_path(Path(out)).is_file():
            sys.stderr.write(f"   provenance: {provenance_path(Path(out)).name}\n")
        sys.stderr.write(dbt_report)
        if policy_bytes is not None:
            sys.stderr.write("   compute policy: fluid.compute.yaml (all its environments)\n")
        if env:
            sys.stderr.write(f"   env: {env} ({_applied_for(contract_path, env, source)})\n")
        if overlay_warnings:
            sys.stderr.write(
                f"   overlay warnings: {len(overlay_warnings)} recorded in the bundle; "
                "`fluid validate --strict` fails on it\n"
            )

        # ── Optional: Sigstore cosign keyless signing ─────────────────
        # Runs after tgz emission so the digest is already stable. A
        # cosign-unavailable or cosign-failed state returns a non-zero
        # exit so CI stops — signing is opt-in; if the operator asked
        # for it, silent skip would be the wrong default.
        if getattr(args, "sign", False):
            from ._signing import cosign_available, sign_bundle, stderr_last_line

            if not cosign_available():
                sys.stderr.write(
                    "❌ --sign requires the cosign binary on PATH.\n"
                    "   Install from https://docs.sigstore.dev/cosign/installation/\n"
                )
                return 2
            key_ref = getattr(args, "sign_key", None)
            try:
                sig_result = sign_bundle(out, key_ref=key_ref)
            except Exception as e:
                sys.stderr.write(f"❌ Cosign signing raised: {shown_error(e)}\n")
                return 1
            if sig_result["exit_code"] != 0:
                sys.stderr.write(
                    f"❌ cosign sign-blob exit {sig_result['exit_code']}: "
                    f"{shown_error(stderr_last_line(sig_result))}\n"
                )
                return 1
            mode = "keyed mode" if sig_result.get("key_mode") == "keyed" else "keyless OIDC"
            sys.stderr.write(
                f"✅ Bundle signed ({mode})\n   sigstore bundle: {sig_result['bundle_path']}\n"
            )

        # ── Optional: SLSA L2 in-toto attestation ─────────────────────
        # Emitted AFTER signing so a combined --sign --attest run
        # signs the bundle AND the attestation carries matching
        # provenance.
        if getattr(args, "attest", False):
            return _attest(args, out, packet, digest, source, env, contract_dir)
        return 0

    # ── yaml / json branch (legacy single-file output) ─────────────────────
    # The output is contract input again: a payload's literal ``$ref`` key,
    # which the composition read from ``$$ref``, is written ``$$ref`` again.
    from ..contract_refs import escape_ref_keys

    document = escape_ref_keys(compiled)
    if fmt == "json":
        # JSON cannot keep apart keys YAML can: refuse here, before a file that
        # every reader of contracts would refuse (or read one key of) is written.
        clash = _json_name_clash(document)
        if clash is not None:
            sys.stderr.write(shown_error(_json_name_clash_message(*clash)))
            return 2
    output = _serialize(document, fmt)

    if out == "-":
        sys.stdout.write(output)
    else:
        from fluid_build.util.own_files import write_text

        # Written where it is named, never through a link (util/own_files makes its folders).
        write_text(out, output)
        sys.stderr.write(f"✅ Bundled contract written to {Path(out)}\n")

    return 0


def _attest(
    args: argparse.Namespace,
    out: str,
    packet: str,
    digest: str,
    source: Dict[str, Any],
    env: Optional[str],
    contract_dir: Path,
) -> int:
    """``--attest``: write ``<bundle>.intoto.jsonl``; 0, or 1 when it cannot.

    The subject is the packet file: its sha256, bare hex as in-toto's digest set
    spells it. The merkle root and the checkout paths the archive no longer holds
    are parameters of the build. The file is JSONL-on-disk; future work can add
    ``cosign attest-blob`` to embed the statement in Rekor's tlog.
    """
    from ._attestation import write_attestation

    sign_key = getattr(args, "sign_key", None)
    if sign_key:
        sign_mode = "keyed"
    else:
        sign_mode = "keyless" if getattr(args, "sign", False) else "none"
    try:
        attest_result = write_attestation(
            out,
            bundle_digest=packet.split(":", 1)[1],
            contract_dir=str(contract_dir),
            extra_external_params={
                "format": "tgz",
                "bundleDigest": digest,
                "sourceContract": source.get("contract") or "",
                "overlay": source.get("overlay") or "",
                "env": env or "",
                "sign_mode": sign_mode,
            },
        )
    except Exception as e:
        sys.stderr.write(f"❌ Attestation write failed: {shown_error(e)}\n")
        return 1
    sys.stderr.write(
        f"✅ Attestation written (SLSA Provenance v1)\n   intoto: {attest_result['path']}\n"
    )
    return 0
