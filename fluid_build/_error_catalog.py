# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Central error catalog: stable slugs + curated suggestions + docs URLs.

Every ``CLIError`` (and its ``FluidCLIError`` / ``CopilotGenerationError``
subclasses) is auto-enriched from this catalog at construction time, so a raise
site gets an actionable ``.suggestions`` list and a ``.docs_url`` *for free* —
without editing each of the ~150 raise sites across ``fluid_build/cli``. A
caller may always pass its own ``suggestions`` / ``docs_url`` and those win.

Two things are universal regardless of whether an event is catalogued:

* ``error_slug`` — a stable, uppercase ``ERR_<EVENT>`` code derived from the
  snake_case ``event`` key (the historical stable identity). It is rendered on
  every failure and logged in the structured ``extra``, so CI log parsers and
  dashboards can route on a code that survives across releases.

Design borrowed (adapt) from prior art surveyed in borrow-before-build:

* rustc's stable ``E####`` error-code registry + ``--explain`` (one index of
  codes, each with a doc anchor) — hence the single ``troubleshooting#<slug>``
  doc anchor convention below.
* dbt's "Docs at <URL>" on every failure — hence ``docs_url``.
* the GitHub CLI's actionable next-command hints (``Run `gh auth login` ...``)
  — hence concrete ``fluid <verb>`` suggestions rather than prose.

This module is a **tier-0 shared leaf**: its only intra-package import is the
sibling stdlib-only ``fluid_build._errors`` doc base, so importing it never
lands a heavy dependency on the cold ``fluid --help`` path, and neither ``cli``
nor ``build_runners`` pulls the other in through it. The public home used to be
``fluid_build.cli._error_catalog``; that module is now a backwards-compat
re-export shim.

Adding a new error code: see the "Error codes" checklist in CONTRIBUTING.md.
"""

from __future__ import annotations

import re
from typing import Dict, List, Optional, Tuple

from fluid_build._errors import _DOC_BASE as DOC_BASE  # single source of truth for the docs base
from fluid_build._errors import doc_url


def slug_for(event: str) -> str:
    """Return the stable ``ERR_<EVENT>`` code for an event key.

    Deterministic and release-stable: ``provider_not_specified`` ->
    ``ERR_PROVIDER_NOT_SPECIFIED``. Non-alphanumeric runs collapse to ``_`` so
    the result is always a safe identifier for log routing.
    """
    cleaned = "".join(c if (c.isalnum() or c == "_") else "_" for c in (event or "").strip())
    cleaned = "_".join(part for part in cleaned.split("_") if part)  # squeeze repeats/edges
    return "ERR_" + (cleaned.upper() or "UNKNOWN")


# event key -> (suggestions, optional explicit docs topic).
# When the docs topic is ``None`` the URL defaults to a per-slug anchor on the
# canonical troubleshooting page (``troubleshooting#err_<event>``), which is a
# page that exists today; explicit topics point at other real doc sections.
_GUIDANCE: Dict[str, Tuple[List[str], Optional[str]]] = {
    # ── ODCS export ────────────────────────────────────────────────────────
    "odcs_version_unsupported": (
        [
            "Pass one of the versions the message lists: --odcs-version 3.1.0 or 3.2.0",
            "3.2.0 adds the Iceberg server type; the stage 3 commands write 3.2.0 unless told "
            "otherwise, the other ODCS exports write 3.1.0, which a catalog that validates "
            "v3.1.0 only needs",
        ],
        None,
    ),
    # ── ODPS export ────────────────────────────────────────────────────────
    "odps_lf_version_unsupported": (
        [
            "Pass one of the versions the message lists: --odps-lf-version 4.1 or 4.2",
            "4.2 names the data contract of each data access profile; a consumer that validates "
            "ODPS 4.1 only needs 4.1",
        ],
        None,
    ),
    "odps_bitol_version_unsupported": (
        [
            "Pass one of the versions the message lists: --odps-bitol-version 1.0.0 or 1.1.0",
            "v1.1.0 adds the top-level type, written from metadata.productType",
        ],
        None,
    ),
    # ── doctor ─────────────────────────────────────────────────────────────
    "doctor_preflight_failed": (
        [
            "Run 'fluid doctor --contract contract.fluid.yaml --operation plan'",
            "Compare two saved reports with 'fluid doctor --compare left.json right.json'",
        ],
        None,
    ),
    # ── providers ──────────────────────────────────────────────────────────
    "provider_not_specified": (
        [
            "Pass a provider: --provider aws|databricks|gcp|local|snowflake",
            "Or set the FLUID_PROVIDER environment variable",
            "Run 'fluid providers' to list the available providers",
        ],
        "providers",
    ),
    "provider_not_found": (
        [
            "Run 'fluid providers' to see the available providers",
            "Check the provider name spelling",
            "Install the provider extra, e.g. pip install 'data-product-forge[gcp]'",
        ],
        "providers",
    ),
    "provider_unknown": (
        [
            "Run 'fluid providers' to see the available providers",
            "Valid built-ins: aws, databricks, gcp, local, snowflake",
        ],
        "providers",
    ),
    "provider_load_failed": (
        [
            "The provider is declared but importing it failed (see the WARNING above)",
            "Reinstall the distribution named in the error, or its extra",
            "Run 'fluid providers --debug' for the discovery errors",
        ],
        "providers",
    ),
    "provider_retired": (
        [
            "Run 'fluid providers' to see the available providers",
            "CHANGELOG.md lists it under Removed, with its replacement",
        ],
        "providers",
    ),
    "apply_env_differs_from_plan": (
        [
            "Nothing was applied: the plan and this apply name different environments",
        ],
        None,
    ),
    "opentofu_trashed_not_dropped": (
        [
            "Nothing was planned or applied, and the state is as it was",
            "Run the plan again with a role that may write the state, or run the 'tofu state rm' "
            + "command on the last line below, then run it again",
        ],
        None,
    ),
    "apply_platform_unsupported": (
        [
            (
                "If something outside forge-cli (a source system, a connector, a simulator) "
                "writes that expose's records, add producer: {kind: external} to the expose "
                "(kind topic or stream): forge-cli then applies the rest and leaves the "
                "expose to its producer"
            ),
            (
                "If a job outside forge-cli (a Flink job, say) writes that expose or is that "
                "build, declare the build with engine: flink (or properties.language: "
                "flink_sql) and outputs naming what it writes: forge-cli then leaves both to "
                "the job"
            ),
            (
                "--provider <name> (or FLUID_PROVIDER) applies the whole contract with the "
                "provider you name; the local provider writes no file for a binding it does "
                "not serve: an expose that none of the builds writes is refused "
                "(local_plan_invalid), and a contract with no builds lands nothing"
            ),
        ],
        "providers",
    ),
    "apply_plan_digest_maintenance_actions_changed": (
        [
            "A maintenance action's statements are not the ones the plan bound: the plugin "
            + "that renders them changed since fluid plan. Run fluid plan again with the "
            + "packages apply runs with, then apply that plan",
            "To see what the action runs now, run fluid apply --mode maintain --expose-id "
            + "<expose> --dry-run on the contract",
        ],
        None,
    ),
    "apply_plan_digest_plan_text_unbound": (
        [
            "The digests of the plan do not cover its text as written: an older fluid made the "
            + "plan, or it was edited. Run fluid plan again and apply that plan; for a sealed "
            + "release, seal it again",
            "The refusal names the place, unless the plan's textDigest is another one",
        ],
        None,
    ),
    "plan_keys_collide": (
        [
            "Two keys of one mapping in the contract are the same key in the plan's canonical "
            + "JSON (a number beside the same number in quotes, or two spellings of one text), so "
            + "the plan has no digest. Rename or remove one of them",
        ],
        None,
    ),
    "apply_plan_digest_dbt_project_unbound": (
        [
            (
                "The plan binds no dbt project for a dbt build: it was made by an older fluid, "
                "or fluid plan could not bind the project where it ran. Run fluid plan "
                "again where the dbt project is, then apply that plan"
            ),
            (
                "The refusal names the build and why; a project needs its dbt_project.yml, a "
                "literal repository path and no symbolic link"
            ),
        ],
        None,
    ),
    "apply_plan_digest_dbt_project_missing": (
        [
            (
                "The dbt project a plan binds is not where the build runs it. Run fluid "
                "apply in the checkout fluid plan ran in, or restore the project"
            ),
            (
                "The refusal names the build and the directory it looked in; the plan "
                "records where its contract file was"
            ),
        ],
        None,
    ),
    "apply_plan_digest_dbt_project_changed": (
        [
            (
                "A dbt file changed after fluid plan bound it. The refusal names the "
                "files; run fluid plan again to bind the files as they are now, or restore them"
            ),
            ("Never bypass with --no-verify-plan-binding to run dbt code nobody reviewed"),
        ],
        None,
    ),
    "apply_local_plan_failed": (
        [
            (
                "The local planner could not plan this plan.json's contract; fix the contract "
                "(fluid validate contract.fluid.yaml) and run fluid plan again"
            ),
            "To see the planner's own message, run fluid apply with --debug",
        ],
        None,
    ),
    "provider_blocked_by_policy": (
        [
            "This provider is named in FLUID_PLUGINS_BLOCKLIST, or an "
            "FLUID_PLUGINS_ALLOWLIST is set and does not name it",
            "Run 'fluid plugins --role provider' to see the effective policy",
            "Unset or amend the env var to re-enable it",
        ],
        "providers",
    ),
    "reserved_provider_name": (
        ["Choose a provider name that is not a reserved built-in"],
        "providers",
    ),
    # ── contracts ──────────────────────────────────────────────────────────
    "contract_required": (
        [
            "Pass the contract path: fluid <command> path/to/contract.fluid.yaml",
            "Or run from a directory that contains a single contract.fluid.yaml",
            "Scaffold one with 'fluid init' or 'fluid forge'",
        ],
        None,
    ),
    "contract_not_found": (
        [
            "Check that the contract file path is correct",
            "Ensure the file has a .yaml, .yml, or .json extension",
            "Scaffold one with 'fluid init' or 'fluid forge'",
        ],
        None,
    ),
    "contract_file_not_found": (
        [
            "Check that the contract file path is correct",
            "Run 'ls *.fluid.yaml' to see contracts in the current directory",
        ],
        None,
    ),
    "contract_load_failed": (
        [
            "Verify the YAML/JSON syntax is valid",
            "Check file permissions and that the encoding is UTF-8",
            "Run 'fluid validate <contract>' for a detailed report",
        ],
        None,
    ),
    "dmm_batch_no_contracts": (
        [
            "A folder is searched for files named *.fluid.yaml, *.fluid.yml or *.fluid.json at any depth",
            "Check the folder path, or name the contract files or a glob pattern instead",
        ],
        None,
    ),
    "dmm_batch_duplicate_product": (
        [
            "Give each contract its own product id, or leave the extra copy out of the run",
            "Run 'fluid validate <contract>' on each file named above",
        ],
        None,
    ),
    "dmm_batch_dependency_cycle": (
        [
            "Remove one consumes[] entry from the loop: a product cannot consume a product that consumes it",
            "Run 'fluid dmm publish <folder> --dry-run' again to check the order",
        ],
        None,
    ),
    "dmm_verify_report_unreadable": (
        [
            "Pass a report written by 'fluid verify <contract> --out report.json'",
            "Or pass the folder that holds the reports: files in it that are not verify reports are skipped",
        ],
        None,
    ),
    "dmm_promote_nothing_named": (
        [
            "Name the products to promote: 'fluid dmm promote products/' or 'fluid dmm promote --id <product-id>'",
        ],
        None,
    ),
    "dmm_promote_contract_without_id": (
        [
            "A contract needs a top-level id to name its product; run 'fluid validate <contract>'",
        ],
        None,
    ),
    # ── schema / version ───────────────────────────────────────────────────
    "invalid_schema_version": (
        [
            "Use a supported version (current line: 0.7.x) in fluidVersion or --schema-version",
            "Run 'fluid validate --list-versions' to see the supported versions",
        ],
        "schema-evolution",
    ),
    "schema_version_required": (
        [
            "Name the version: fluid validate --fragment KIND <file> --schema-version <version>",
            "Run 'fluid validate --list-versions' to see the supported versions",
        ],
        "schema-evolution",
    ),
    # ── validate --fragment ────────────────────────────────────────────────
    "fragment_file_required": (
        ["Give the kind, then the file: fluid validate --fragment expose <file>"],
        None,
    ),
    "fragment_bundle_unsupported": (
        ["Validate the bundle without --fragment: fluid validate <bundle>.tgz"],
        None,
    ),
    "fragment_kind_unknown": (
        [
            "Use one of the kinds the error lists, for example: fluid validate --fragment expose <file>"
        ],
        None,
    ),
    "fragment_env_unsupported": (
        [
            "Validate the whole contract with the overlay: fluid validate contract.fluid.yaml --env <env>"
        ],
        None,
    ),
    "fragment_has_pointers": (
        ["Validate the contract that uses the fragment: fluid validate contract.fluid.yaml"],
        None,
    ),
    "validate_probe_unsupported": (
        [
            "Leave --probe out: fluid validate reads the contract only",
            "Check that each secret exists with fluid secrets check <contract> --resolve",
            "Check the identity and the state backend with fluid doctor --contract <contract> "
            + "--operation apply --live",
        ],
        "validate",
    ),
    "validate_report_is_contract": (
        ["Give --report a file of its own, such as runtime/validate-report.json"],
        "validate",
    ),
    "validate_spec_only_scope": (
        ["Name the contract file: fluid validate <contract.fluid.yaml> --spec-only"],
        "validate",
    ),
    "validate_show_schema_scope": (
        ["Name one contract: fluid validate <contract.fluid.yaml> --show-schema"],
        "validate",
    ),
    "diagnostics_scope_unsupported": (
        [
            (
                "Validate one contract at a time: fluid validate <product>/contract.fluid.yaml "
                "--format sarif"
            ),
            "Or drop --diagnostics / --format sarif to validate the workspace or bundle as a whole",
            "Run --list-versions or --show-schema without --format sarif",
        ],
        "validate",
    ),
    "schema_not_available": (
        ["Run 'fluid validate --list-versions' to see the versions this CLI has"],
        "schema-evolution",
    ),
    "contract_version_unknown": (
        [
            "Upgrade data-product-forge to a version that knows the contract's fluidVersion",
            "Run 'fluid validate --list-versions' to see the versions this CLI has",
        ],
        "schema-evolution",
    ),
    "contract_preview_replaced": (
        [
            "Set the contract's fluidVersion to the preview the message names",
            "Run 'fluid validate --list-versions' to see the versions this CLI has",
        ],
        "schema-evolution",
    ),
    "contract_inconsistent": (
        [
            "Fix the place the message names: FLUID asks this of a contract beyond its schema",
            "fluid validate <contract> --spec-only checks the rules of FLUID alone",
        ],
        "validate",
    ),
    "contract_advice": (
        [
            "Nothing has to change: the contract is valid. Follow the advice when what it says "
            + "is not what you meant",
        ],
        "validate",
    ),
    "contract_location_field_not_read": (
        [
            "Remove the field the message names from binding.location: forge-cli does not read "
            + "it for this platform and format",
        ],
        "validate",
    ),
    "contract_reader_option_not_read": (
        [
            "Remove the option the message names from source.reader.options: nothing reads it, so "
            + "the file is read without it",
        ],
        "validate",
    ),
    "contract_tool_part_not_read": (
        [
            "Keep the contract on fluidVersion 0.7.7 until this part is an extension Forge reads",
            "Or remove the part the message names, if the product does not need it",
        ],
        "schema-evolution",
    ),
    "contract_extension_unread": (
        [
            "Write the name of the extension as the message gives it; a small letter for each "
            + "capital one too",
            "If a later data-product-forge has the extension, upgrade to it. A contract that lists "
            + "the extension in requiredExtensions is refused instead of built without it",
        ],
        "schema-evolution",
    ),
    "contract_extension_not_read": (
        [
            "Write the part the message names as the extension's schema says: its place is the "
            + "JSON Pointer in the message",
            "Write each part once, in the extension, not at its place of FLUID 0.7.7 as well",
        ],
        "schema-evolution",
    ),
    "contract_required_extension_unknown": (
        [
            "Upgrade data-product-forge to a version that knows the extension",
            "Ask whoever wrote the contract before you take a requiredExtensions entry out",
        ],
        "schema-evolution",
    ),
    "contract_column_type_not_read": (
        [
            "Write one data type, for example string, decimal(18,4) or array<struct<a:int>>",
            "Take a default or another clause out of the type: the contract has other fields for it",
        ],
        "schema-evolution",
    ),
    "contract_name_unknown": (
        [
            "Write the name as the message gives it: a name is taken exactly as written",
            "For a platform or an engine this data-product-forge does not know, use the tool that does",
        ],
        "schema-evolution",
    ),
    "contract_version_unsupported": (
        [
            "Migrate the contract to the current 0.7.x schema",
            "Pre-0.7 contracts (0.4.0 / 0.5.x) are no longer supported",
        ],
        "schema-evolution",
    ),
    "invalid_min_version": (
        ["Give --min-version a version constraint, for example --min-version '>=0.7.0'"],
        "schema-evolution",
    ),
    "invalid_max_version": (
        ["Give --max-version a version constraint, for example --max-version '<0.8.0'"],
        "schema-evolution",
    ),
    # ── validation ─────────────────────────────────────────────────────────
    "validation_failed": (
        [
            "Run 'fluid validate <contract> --verbose' for the full error list",
            "Check required fields and the schema reference for your fluidVersion",
        ],
        None,
    ),
    "validation_error": (
        ["Run 'fluid validate <contract> --verbose' for details"],
        None,
    ),
    # ── bundle ─────────────────────────────────────────────────────────────
    "bundle_not_found": (
        [
            "Run 'fluid bundle <contract> --format tgz' to produce a bundle first",
            "Check the bundle path you passed",
        ],
        None,
    ),
    "bundle_manifest_invalid": (
        ["Re-create the bundle with 'fluid bundle' — the manifest is malformed"],
        None,
    ),
    "bundle_missing_contract": (
        ["Re-create the bundle with 'fluid bundle' — it has no contract entry"],
        None,
    ),
    # ── diff ───────────────────────────────────────────────────────────────
    "product_id_changed": (
        [
            (
                "If the id changed by mistake, set it back to the baseline's value: the id is "
                "the product's identity, so the contract then stays the same product"
            ),
            (
                "A new id is a second product: the old catalog entry stays, apply state and run "
                "cursors start over, and a consumes[].productId that names the old id keeps "
                "pointing at it"
            ),
            (
                "If the rename is intended, run 'fluid diff <contract> --baseline <baseline>' "
                "without --fail-on-id-change, then update every consumes[].productId that names "
                "the old id and retire the old catalog entry"
            ),
        ],
        None,
    ),
    # ── plan / apply ───────────────────────────────────────────────────────
    "planner_failed": (
        ["Run 'fluid validate <contract>' first to rule out a contract problem"],
        None,
    ),
    "apply_dbt_unwritten_model": (
        [
            "Write the SQL of the model the message names and delete its TODO lines",
            "A project that you generate again holds new placeholders only, and they stop "
            + "too where the table has rows",
        ],
        "apply",
    ),
    "apply_build_identifier_invalid": (
        [
            "Rename the id to fit, for example orders_v1 instead of 1orders, and apply again",
            (
                "A renamed id starts over: its builds get new cursors and watermarks under "
                ".fluid/runs/, and a renamed contract.id gets a new OpenTofu workdir under "
                ".fluid/iac/<provider>/"
            ),
        ],
        None,
    ),
    "apply_build_id_not_found": (
        [
            "Pass one of the available build ids as --build-id: ids match exactly, case included",
            "Run 'fluid apply <contract> --mode amend-and-build' without --build-id to run "
            + "every build",
        ],
        None,
    ),
    "apply_release_not_intact": (
        [
            "The release is not the one release.json describes (a file changed, is missing or "
            + "is linked), or it could not be read, so nothing was unpacked or applied",
            "Run 'fluid runs verify-release <release dir>' for every problem, then seal the "
            + "release again with 'fluid ship --release-dir' or restore the files",
        ],
        None,
    ),
    "apply_release_env_mismatch": (
        [
            "A release is sealed for one environment; pass that environment as --env",
            "To apply to another environment, seal a release for it with "
            + "'fluid ship --env <env> --release-dir <dir>'",
        ],
        None,
    ),
    "apply_release_build_kind_not_supported": (
        [
            "A release runs only builds whose code it carries: inline SQL on the local "
            + "engine, and dbt builds whose project the bundle packs. A Python script, an "
            + "acquisition (Meltano, dlt, Airbyte, DuckDB, Debezium, Kafka Connect), a Spark or "
            + "Flink job, SQL for a warehouse and any other kind read files a release does not "
            + "hold, so none of them runs from one",
            "Apply those builds from the checkout ('fluid apply <contract> --mode "
            + "amend-and-build'), or move them to a contract of their own",
        ],
        None,
    ),
    "signing_config_not_file": (
        [
            "--signing-config (fluid ship) and --trusted-root (fluid apply) take the path of a "
            + "file: the signing config or the trusted root of a Sigstore of your own",
            "Check the path, or leave the flag out to use the public Sigstore (keyless) or no "
            + "service at all (a key)",
        ],
        None,
    ),
    "signing_cosign_version_unknown": (
        [
            "Signing with a key tells cosign 2 and cosign 3 to publish nothing in different "
            + "ways, and 'cosign version' did not say which this is, so nothing was signed",
            "Check that 'cosign version' prints a GitVersion line, or install cosign 3",
        ],
        None,
    ),
    "apply_release_unsigned": (
        [
            "--require-signed wants release.json.sigstore.json beside release.json, a regular "
            + "file; this release has none that can be read",
            "Seal the release with 'fluid ship --release-dir <dir> --sign', or apply without "
            + "--require-signed",
        ],
        None,
    ),
    "apply_release_signature_invalid": (
        [
            "release.json does not verify for the signer named: it changed after it was signed, "
            + "another signer signed it, or another cosign major version wrote the bundle",
            "Run 'cosign verify-blob' on release.json with its bundle for cosign's own reason",
        ],
        None,
    ),
    "apply_release_signature_undecided": (
        [
            "cosign is not on PATH, did not answer in time, or cannot read the signer's key, so "
            + "the signature could not be checked and nothing was applied",
            "Install cosign (https://docs.sigstore.dev), check the signer flags and run again",
        ],
        None,
    ),
    "apply_release_signature_changed": (
        [
            "release.json changed between the check of its signature and the check of the "
            + "release, so the file that was signed is not the file that was verified",
            "Run again on a release nobody is writing to",
        ],
        None,
    ),
    "apply_require_signed_signer": (
        [
            "A keyless signer is named by its identity and its issuer together, each exact "
            + "(--certificate-identity, --certificate-oidc-issuer) or an expression "
            + "(--identity-regexp, --oidc-issuer-regexp); a key is named by --verify-key",
            "The signer flags need --require-signed, and a key and a keyless signer cannot be "
            + "named together",
        ],
        None,
    ),
    "apply_require_signed_input": (
        [
            "--require-signed checks the signature of a sealed release folder; a contract, a "
            + "plan or a bundle carries none",
            "Apply the release folder 'fluid ship --release-dir <dir> --sign' wrote, or leave "
            + "out --require-signed and the flags that name its signer",
        ],
        None,
    ),
    "apply_expect_release_digest": (
        [
            "--expect-release-digest, or FLUID_EXPECT_RELEASE_DIGEST, is sha256: and 64 lowercase "
            + "hex digits. --require-signed needs it: a signature proves who signed a release, not "
            + "that it is the one you mean",
            "Take the digest from the run that sealed the release ('fluid ship --release-dir' "
            + "prints it) or from its approval, not from the folder you apply",
        ],
        None,
    ),
    "apply_expect_release_digest_input": (
        [
            "--expect-release-digest and FLUID_EXPECT_RELEASE_DIGEST name a sealed release; a "
            + "contract, a plan, a bundle or a folder without release.json is none",
            "Apply the release folder 'fluid ship --release-dir <dir>' wrote, or unset the one the "
            + "message names",
        ],
        None,
    ),
    "apply_release_unexpected": (
        [
            "The release is not the one --expect-release-digest (or FLUID_EXPECT_RELEASE_DIGEST) "
            + "names, so nothing was unpacked or applied. An older release of the same signer has "
            + "a good signature too",
            "Apply the release that was approved, or take the digest again from the run that sealed "
            + "this one, not from the folder you apply",
        ],
        None,
    ),
    "apply_release_archive_refused": (
        [
            "The release's bundle holds something fluid apply does not unpack (a link, a "
            + "device, a name that leaves its folder or is outside the allowed ones, a "
            + "duplicate, too many or too large files), is not the bundle its MANIFEST lists, "
            + "or the folder .fluid/release/<digest> already holds other files. A folder it "
            + "unpacks into (.fluid, .fluid/release, or a reused <digest> folder) that is a "
            + "link, belongs to another user or can be written to by its group or by others "
            + "is refused too. Nothing was applied and no partial folder is left",
            "Seal the release again from a clean checkout; if .fluid/release/<digest> holds "
            + "other files, move it away (it is never overwritten or merged into); for a "
            + "folder others can write to, run 'chmod go-w' on it",
        ],
        None,
    ),
    "apply_release_python_too_old": (
        [
            "Unpacking a release needs the extraction filter of PEP 706 in the standard "
            + "library's tarfile, and there is no fallback",
            "Run fluid on Python 3.11.4, 3.12 or later",
        ],
        None,
    ),
    "apply_release_input_conflict": (
        [
            "A release holds its own plan and bundle, and its binding is always checked: "
            + "do not combine it with --bundle or --no-verify-plan-binding",
            "Pass the release directory alone, or apply a plan and a bundle directly",
        ],
        None,
    ),
    "apply_release_plan_unsupported": (
        [
            "The release holds no plan, or a plan that binds a saved OpenTofu plan, which a "
            + "release does not carry",
            "Seal a release that includes its plan with 'fluid ship --release-dir'",
        ],
        None,
    ),
    "apply_spark_rollback_unsafe": (
        [
            "The release moved the stream's checkpoint (properties.stream.checkpoint) and the "
            + "previous config writes the same output, so forge did not start it again: it "
            + "would resume its old checkpoint from before the offsets the new run reached, "
            + "and write those records into the output a second time. The failed run is "
            + "cancelled and the stream is down",
            "To go back on purpose, apply the previous contract again (fluid apply "
            + "<previous contract>) and expect the records between the two checkpoints twice; "
            + "to go on, fix the contract and run fluid apply",
        ],
        None,
    ),
    "apply_spark_no_known_good_config": (
        [
            "The config this release replaced did not end well (its last run failed, was "
            + "cancelled before the apply, or was lost), so it is no config to go back to, "
            + "and the stream is down. Fix the "
            + "contract and run fluid apply",
            "The failed run's outcome names its error; its logs are in the run's runtime",
        ],
        None,
    ),
    "apply_spark_release_failed_earlier": (
        [
            "This config failed its probation on an earlier fluid apply and is not started "
            + "again as it stands: change the contract to fix it, and run fluid apply",
            "When the cause was the environment, not the config, set "
            + "FLUID_SPARK_ACCEPT_FAILED_RELEASE=1 for one fluid apply (the operator's "
            + "environment, not a project .env) to start it again",
        ],
        None,
    ),
    "apply_spark_artifact_read_denied": (
        [
            "Grant the identity that runs fluid apply s3:GetObject on the build's prefix "
            + "(_fluid/spark/<product>/<build>/): forge reads the failed-release marker and the "
            + "job config there, and refused to start anything it cannot check",
            "Also grant s3:ListBucket, scoped to the release prefix (the build's "
            + "_fluid/spark/<product>/<build>/ and nothing wider): without it S3 answers a "
            + "missing object with AccessDenied, and a refused marker cannot be told from a "
            + "missing one",
            "Only the marker refused while the job config reads: set "
            + "FLUID_SPARK_ACCEPT_FAILED_RELEASE=1 for one fluid apply (the operator's "
            + "environment, not a project .env) to start without knowing whether the config "
            + "failed its probation. That override also skips a real failed-release marker, so "
            + "never set it permanently, in a keepalive's environment least of all",
        ],
        None,
    ),
    "output_write_failed": (
        ["Check that the --out path is writable and the parent directory exists"],
        None,
    ),
    "opentofu_engine_install_failed": (
        [
            "Install OpenTofu >= 1.12.0 and ensure 'tofu' is on PATH",
            "See https://opentofu.org/docs/intro/install/",
        ],
        "installation",
    ),
    "opentofu_init_failed": (
        ["Check provider credentials and network access, then retry"],
        "troubleshooting#connectivity",
    ),
    "opentofu_plan_failed": (
        ["Run 'fluid plan <contract>' and inspect the emitted plan for the failing action"],
        None,
    ),
    "opentofu_apply_failed": (
        [
            "OpenTofu records state as it goes, so resources created before the failure are "
            + "normally tracked",
            "Fix the cause named above, then re-run 'fluid apply' to continue",
            "Re-run with --debug to see the raw tofu output",
        ],
        None,
    ),
    "opentofu_adoption_failed": (
        [
            "Check the provider credentials and network access, then re-run 'fluid apply'",
            "The apply stopped before planning: it could not tell whether the object "
            + "exists, and creating over it would replace it",
        ],
        "troubleshooting#connectivity",
    ),
    "table_adoption_requires_flag": (
        [
            "Review the take-over first: 'fluid plan <contract> --tofu --adopt-tables' "
            + "checks each table against the contract and saves the plan",
            "Then apply that plan with 'fluid apply plan.json', or re-run this apply "
            + "with --adopt-tables",
            "A table forge made that names no product (from a contract over 50 KB, before "
            + "forge recorded the id): if it is this product's, add the Glue table parameter "
            + "fluid_product_id=<the contract's id> once, with the table's writers paused, "
            + "through 'aws glue update-table' with --version-id from a fresh 'aws glue "
            + "get-table', so a concurrent commit fails instead of being reverted; or, where "
            + "the run can pass flags and keeps its state, run once with --adopt-tables",
        ],
        None,
    ),
    "table_adoption_mismatch": (
        [
            "Nothing was imported or applied: the tables are as they were",
            "Align exposes[].contract.schema and binding.location with each table named "
            + "above, then re-run with --adopt-tables",
        ],
        None,
    ),
    "table_adoption_unavailable": (
        [
            "Set AWS_ACCOUNT_ID to the account that holds the tables, or run with "
            + "credentials sts:GetCallerIdentity accepts, then re-run with --adopt-tables",
        ],
        "troubleshooting#connectivity",
    ),
    "plan_adopt_tables_needs_tofu": (
        ["Run 'fluid plan <contract> --tofu --adopt-tables'"],
        None,
    ),
    "iceberg_table_update_in_place": (
        [
            "Nothing was applied: the tables are as they were",
            "Change the table through its Iceberg catalog (an ALTER TABLE in Spark or "
            + "Athena): Iceberg's commit updates Glue with the version it read, so a "
            + "concurrent commit fails instead of being reverted",
            "Or change the contract to describe the table as it is",
            "Or pause the table's writers and re-run with --allow-iceberg-update; for a "
            + "saved plan, make it again with 'fluid plan <contract> --tofu' (it leaves the "
            + "table as it is) or add --allow-iceberg-update there",
        ],
        None,
    ),
    "table_parameters_not_kept": (
        [
            "Nothing was applied: the table and its parameters are as they were",
            "Re-run the command: its plan is made again from the table as it is then",
        ],
        None,
    ),
    "maintained_table_not_owned": (
        [
            "Nothing was applied: the table and its access are as they were",
            "To govern a table of another owner, re-run with --adopt-tables",
        ],
        None,
    ),
    "table_projection_not_removed": (
        [
            "Nothing was applied: the table and its parameters are as they were",
            "Re-run the command: its plan is made again from the table as it is then",
        ],
        None,
    ),
    "table_layout_not_kept": (
        [
            "Nothing was applied: the table and its partitions are as they were",
            "Make the plan again; for a saved plan, run 'fluid plan --tofu' again",
        ],
        None,
    ),
    "same_object_destroyed": (
        [
            "Nothing was applied: the live access grants, tags and filters are as they were",
            "Make the plan again; for a saved plan, run 'fluid plan --tofu' again",
        ],
        None,
    ),
    "plan_allow_iceberg_update_needs_tofu": (
        [
            "Run 'fluid plan <contract> --tofu --allow-iceberg-update', or give the flag "
            + "to the 'fluid apply' that plans again"
        ],
        None,
    ),
    "opentofu_region_moved": (
        [
            "If the resources should stay where they are, set the binding's location.region "
            + "to the region the error names",
            "If they should move, empty and remove them there first (tofu destroy in the "
            + "state directory the error names, with AWS_REGION set to the old region), "
            + "then apply again",
        ],
        None,
    ),
    # ── AI / copilot ───────────────────────────────────────────────────────
    "copilot_missing_llm_api_key": (
        [
            "Run 'fluid ai setup' to configure a provider interactively",
            "Or set a provider key: OPENAI_API_KEY / ANTHROPIC_API_KEY / GEMINI_API_KEY",
            "For local models: --llm-provider ollama (no key required)",
            "For keyless authoring: --llm-provider claude-code",
        ],
        "secrets",
    ),
    "copilot_llm_key_withheld": (
        [
            "Export DATABRICKS_API_BASE (your model serving endpoint, https://<workspace>/serving-endpoints) in your shell or CI environment",
            "Or export DATABRICKS_HOST for your own workspace in your shell; it replaces the project's",
            "Or run the command outside this project",
        ],
        "secrets",
    ),
    "copilot_no_llm_provider": (
        [
            "Pass --llm-provider, for example anthropic, openai, gemini or ollama",
            "Or set FLUID_LLM_PROVIDER, or the API key of exactly one provider",
            "Or run 'fluid ai setup' to choose and save a provider",
            "Run 'fluid doctor' to see what forge would select",
        ],
        None,
    ),
    # Optional-dependency gate (fluid_build/_optional.py). The message already
    # carries the exact `pip install` line; these only give the stable slug a
    # curated follow-up and a docs anchor.
    "copilot_litellm_unavailable": (
        ["Run 'fluid doctor' to see which optional packages are installed"],
        None,
    ),
    "mcp_sdk_unavailable": (
        ["Run 'fluid doctor' to see which optional packages are installed"],
        None,
    ),
    # ``fluid scaffold-ide`` refusals. All but the last are raised before the command writes
    # a file; ``refusing_to_overwrite…`` is raised at the first existing file it would write.
    "claude_settings_not_valid_json": (
        [
            "Fix the JSON syntax in the named .claude/settings.json (or settings.local.json)",
            "Re-run: fluid scaffold-ide --target claude-code",
        ],
        None,
    ),
    "claude_settings_unexpected_shape": (
        [
            (
                "The named settings file must be a JSON object; if it has 'hooks', that must be "
                "an object, and 'hooks.PostToolUse' a list of objects"
            ),
            "Fix the file, then re-run: fluid scaffold-ide --target claude-code",
        ],
        None,
    ),
    "claude_settings_links_outside_project": (
        [
            (
                "The named Claude Code settings file is a symlink to a file outside this "
                "project; scaffold-ide would copy that file's content into the project"
            ),
            (
                "Replace the link with a regular file or delete it, then re-run: "
                "fluid scaffold-ide --target claude-code"
            ),
        ],
        None,
    ),
    "scaffold_ide_path_not_in_project": (
        [
            (
                "The named file or folder is, or sits under, a symlink that leads out of this "
                "project; scaffold-ide writes and reads only inside the project"
            ),
            (
                "Replace the link with a regular file or folder, or delete it, then re-run: "
                "fluid scaffold-ide --target <target>"
            ),
        ],
        None,
    ),
    "scaffold_ide_file_not_utf8": (
        [
            "Re-save the named CLAUDE.md or AGENTS.md as UTF-8",
            "Then re-run: fluid scaffold-ide --target <target>",
        ],
        None,
    ),
    "scaffold_ide_block_markers_malformed": (
        [
            (
                "The named CLAUDE.md or AGENTS.md must hold either no scaffold-ide markers or "
                "exactly one '<!-- BEGIN forge-cli scaffold-ide block -->' followed by one "
                "matching END marker"
            ),
            (
                "Delete the stray or duplicate marker lines (the file was left untouched), "
                "then re-run: fluid scaffold-ide --target <target>"
            ),
        ],
        None,
    ),
    "refusing_to_overwrite_existing_file_pass_force_to_override": (
        [
            "Re-run with --force to replace the file: fluid scaffold-ide --target <target> --force",
            "--force keeps the text of CLAUDE.md and AGENTS.md outside the scaffold-ide block",
            "Upgrading? --force also removes the steering files an earlier scaffold-ide wrote",
        ],
        None,
    ),
    "optional_dependency_missing": (
        ["Run 'fluid doctor' to see which optional packages are installed"],
        None,
    ),
    "copilot_missing_llm_model": (
        [
            "Set FLUID_LLM_MODEL or pass --llm-model",
            "Run 'fluid ai setup' to pick a default model",
        ],
        None,
    ),
    "copilot_llm_model_preflight_failed": (
        [
            "Check the provider API key and network connectivity",
            "For Ollama, start the local server and pull the requested model",
            "Pass --llm-model with a known-available model",
        ],
        "troubleshooting#connectivity",
    ),
    "model_not_found": (
        [
            "Run 'fluid ai setup' to pick a model the provider actually serves",
            "List the provider's models, then pass --llm-model <name>",
        ],
        None,
    ),
    # ── contract / loader ──────────────────────────────────────────────────
    "missing_contract": (
        [
            "Pass the contract path: fluid <command> path/to/contract.fluid.yaml",
            "Or run from a directory that contains a single contract.fluid.yaml",
            "Scaffold one with 'fluid init' or 'fluid forge'",
        ],
        None,
    ),
    "loader_import_failed": (
        [
            "Check that the loader module path is importable (on PYTHONPATH)",
            "Verify the module has no syntax/import errors: python -c 'import <module>'",
        ],
        None,
    ),
    "loader_missing_functions": (
        [
            "The loader module must define the required entry-point functions — check its API",
            "Define the expected functions (e.g. load/run) — see the custom-loader docs",
        ],
        None,
    ),
    # ── plan / apply / generate ────────────────────────────────────────────
    # ``fluid generate artifacts`` emit key custom-scaffold
    # (forge/core/custom_scaffold_artifacts.py): the optional engine and its refusals.
    "custom_scaffold_engine_missing": (
        [
            "Install the engine: pip install 'data-product-forge[custom-scaffold]'",
            "Or leave custom-scaffold out of --emit to generate the other artifacts",
        ],
        None,
    ),
    "custom_scaffold_change_request": (
        [
            "Leave custom-scaffold out of --emit on pull and merge request builds: fluid ship "
            "does that by itself",
            "Pass --allow-scaffold-on-change-request only when the build's changes are trusted",
        ],
        None,
    ),
    "custom_scaffold_engine_broken": (
        [
            "The engine is installed but one of its own dependencies is missing or broken: "
            "pip install --force-reinstall 'data-product-forge[custom-scaffold]'",
            "Or leave custom-scaffold out of --emit to generate the other artifacts",
        ],
        None,
    ),
    "custom_scaffold_engine_too_old": (
        ["Upgrade the engine: pip install --upgrade 'data-product-forge[custom-scaffold]'"],
        None,
    ),
    "custom_scaffold_contract_invalid": (
        [
            "Run 'fluid validate <contract>' to list every problem in extensions.customScaffold",
            "Every pattern's use: must name a library the block declares (<library id>:<pattern>)",
        ],
        None,
    ),
    "custom_scaffold_plugin_blocked": (
        [
            "An entrypoint bundle is an installed plugin: the operator allows it in "
            "FLUID_PLUGINS_ALLOWLIST and must not list it in FLUID_PLUGINS_BLOCKLIST",
            "Or name the bundle by a path or git source instead",
        ],
        None,
    ),
    "custom_scaffold_bundle_failed": (
        [
            "Check the library's source: a relative path: source is read from the contract's "
            "directory",
            "A git source with auth needs its host in FLUID_CUSTOM_SCAFFOLD_AUTH_HOSTS and a "
            "secret_ref that starts with FLUID_SCAFFOLD_, both set where the command runs",
        ],
        None,
    ),
    "custom_scaffold_plan_failed": (
        [
            "A pattern failed to render: check the variables it passes and the contract "
            "fields its templates read",
        ],
        None,
    ),
    "custom_scaffold_unsafe_path": (
        [
            "A template's to: path must stay inside the output: no absolute path, no '..'",
            "The scaffold may write regular files only: no links",
        ],
        None,
    ),
    "custom_scaffold_apply_failed": (
        ["Check that --out is a directory this user can write to"],
        None,
    ),
    "custom_scaffold_output_failed": (
        [
            "The engine reported files that differ from what it wrote: re-run; if it repeats, "
            "the bundle's plugin writes outside its plan",
        ],
        None,
    ),
    "custom_scaffold_failed": (
        [
            "Run 'fluid validate <contract>' first to rule out a contract problem",
            "Re-run with --log-level DEBUG to see the engine's own log",
        ],
        None,
    ),
    "generate_pyspark_schema_failed": (
        [
            "Run 'fluid validate <contract>' first to rule out a contract problem",
            "Check that --out is a directory this user can write to",
        ],
        None,
    ),
    "generate_pyspark_schema_foreign_file": (
        [
            "A file with a module's name is already in --out and this command did not write "
            "it, so it is left alone: move it away, or choose another --out",
            "Files this command wrote start with its '# Generated by' line and are replaced "
            "when the contract changes",
        ],
        None,
    ),
    "generate_pyspark_schema_other_product": (
        [
            "A module with this name is already in --out and was generated for another data "
            "product, so it is left alone and nothing is written: give each product its own "
            "--out, for example runtime/pyspark_schema/<product>",
            "Or delete the file if that product no longer uses this --out: this command never "
            "replaces a module another product generated",
        ],
        None,
    ),
    "generate_pyspark_schema_drift": (
        [
            "Run 'fluid generate pyspark-schema <contract> --out <dir>' and commit the "
            "modules it writes",
            "Delete a module listed as no longer in the contract: the command never deletes",
        ],
        None,
    ),
    "generate_iac_failed": (
        [
            "Run 'fluid validate <contract>' first to rule out a contract problem",
            "Re-run with --provider explicitly set if auto-detect picked the wrong cloud",
        ],
        None,
    ),
    "generate_iac_provider_mismatch": (
        [
            "Drop --provider and let the cloud auto-detect from the contract's binding",
            "Or change the contract's exposes[].binding.platform to the cloud you meant "
            "to target — that is how a data product is retargeted, not --provider",
        ],
        None,
    ),
    "generate_iac_empty_module": (
        [
            "Check the contract's exposes[].binding carries the location fields "
            "the target cloud's emitter needs (bucket/dataset/database)",
            "Run 'fluid validate <contract>' — the Iceberg and Confluent binding "
            "gates name the specific field a skipped resource was missing",
            "Pass --allow-empty only if a resource-free module is genuinely intended",
        ],
        None,
    ),
    "generate_iac_aws_account_required": (
        [
            (
                "Set AWS_ACCOUNT_ID to the account the module will be applied in, then re-run "
                "'fluid generate iac' (it never looks the account up in AWS)"
            ),
            "'fluid apply' resolves the account itself and needs no AWS_ACCOUNT_ID",
        ],
        None,
    ),
    "generate_ci_failed": (
        [
            "Check the --system value is a supported CI provider and the contract validates",
            "Run 'fluid validate <contract>', then re-run with a supported "
            "--system (github_actions|gitlab|jenkins|azure_devops|...)",
        ],
        None,
    ),
    "no_builds": (
        [
            "No build runners matched — check the contract's build/transform config",
            "Run 'fluid apply <contract> --mode amend-and-build' only when builds are defined",
        ],
        None,
    ),
    "verify_failed": (
        ["Run 'fluid verify <contract> --verbose' to see which reconciliation check failed"],
        None,
    ),
    # ── policy ─────────────────────────────────────────────────────────────
    "policy_compile_failed": (
        ["Check the agent-policy block in the contract; run 'fluid policy check <contract>'"],
        "sovereignty",
    ),
    "policy_compiler_crashed": (
        [
            (
                "Run 'fluid validate <contract>': policy compile reads accessPolicy and "
                + "exposes without validating them against the contract schema"
            ),
            (
                "If the contract validates, re-run with 'fluid --log-level DEBUG policy compile "
                + "<contract>' to see the compiler's traceback"
            ),
        ],
        "policy-compile#errors",
    ),
    "policy_compile_refused": (
        [
            (
                "List in permissions what the role needs (read, insert, update, delete or "
                + "write); grant ownership, schema privileges and administration in Snowflake "
                + "itself"
            ),
            "Run 'fluid validate <contract>' to see the refusal with the grant's place",
        ],
        "policy-compile#errors",
    ),
    "policy_apply_failed": (
        ["Run 'fluid policy check <contract>' to surface the offending rule before apply"],
        "sovereignty",
    ),
    "sovereignty_violation": (
        [
            "Move the offending binding into an allowed region, or widen "
            "'sovereignty.allowedRegions' in the contract",
            "Run 'fluid validate <contract>' to see the same findings with full detail",
            (
                "Set 'sovereignty.enforcementMode: advisory' to report a region outside "
                + "'allowedRegions' without blocking; a region in 'deniedRegions' blocks in "
                + "every mode"
            ),
            (
                "Pass --no-check-sovereignty to write the plan anyway (logged at WARNING; "
                + "fluid apply keeps its own checks)"
            ),
        ],
        "sovereignty",
    ),
    # ── product authoring ──────────────────────────────────────────────────
    "product_new_failed": (
        [
            "Check the target directory is writable and the productType is valid (SDP/ADP/CDP)",
            "Pick an empty/new target dir and pass --data-product-type SDP|ADP|CDP explicitly",
        ],
        None,
    ),
    "product_add_failed": (
        ["Run 'fluid validate' on the contract first; --type must be source|exposure|dq"],
        None,
    ),
    "credential_variable_refused": (
        [
            "If the value is not a secret, rename the variable the message names outside the "
            + "password/secret/token/key family, in the contract and where it is set",
            "Write a name or a location in the contract itself, and keep a secret out of SQL",
        ],
        "validate",
    ),
    "bucket_is_an_address": (
        [
            "Write the name of the bucket alone in binding.location.bucket (lake, not s3://lake "
            + "and not lake/), and a folder in binding.location.path",
        ],
        "validate",
    ),
    "dbt_warehouse_refused": (
        [
            "Set builds[].execution.runtime.platform on the dbt build the message names to the "
            + "warehouse it writes, or give each warehouse a build of its own with outputs",
        ],
        "validate",
    ),
    "data_profile_binding_refused": (
        [
            "A kind data_profile expose stores JSON profile states, never rows: bind it to "
            + "local, aws or gcp with format: json, so no provider plans it as a table",
            "Run 'fluid validate' on the contract; it names the binding field to change",
        ],
        None,
    ),
    "sink_changes_refused": (
        [
            "A change-data-capture Iceberg sink that writes a table with a key column says what "
            + "it does with each change: sink.changes: apply (applied by the key, deleted rows "
            + "removed) or sink.changes: append (every change a row)",
            "sink.changes: apply works only on the embedded Debezium Server sink forge-cli "
            + "derives; Kafka Connect's Iceberg sink appends every record",
        ],
        None,
    ),
    "masking_unapplied": (
        [
            "Change the build the error names so that the columns are treated, as the error says. "
            + "A duckdb build applies the rules of its first output to all its rows",
            "Run 'fluid validate' on the contract; it names the build, the outputs and the columns",
        ],
        "validate",
    ),
    "product_add_data_profile": (
        [
            "A data_profile expose names its source, columns, statistic families and minimum "
            + "cell size, so product-add cannot write one: add it to exposes[] by hand",
            "Run 'fluid validate' on the contract after adding it; it names every field to fix",
        ],
        None,
    ),
    "product_add_expose_not_found": (
        [
            "The --expose target does not exist in the contract — list exposes with 'fluid status'",
            "Add the expose first, or target an existing exposeId",
        ],
        None,
    ),
    # ── bundle / market ────────────────────────────────────────────────────
    "bundle_source_missing": (
        ["Re-create the bundle with 'fluid bundle' — a referenced source file is absent"],
        None,
    ),
    "bundle_load_failed": (
        ["The bundle is corrupt or truncated — re-create it with 'fluid bundle <contract>'"],
        None,
    ),
    "market_discovery_failed": (
        [
            "Check network access to the marketplace endpoint (FLUID_MARKET_URL)",
            "Bundled blueprints work offline: 'fluid market --blueprints'",
        ],
        "troubleshooting#connectivity",
    ),
    "missing_blueprint_parameter": (
        ["The blueprint requires a parameter — pass it with --param key=value"],
        None,
    ),
    # ── signing / supply-chain ─────────────────────────────────────────────
    "signing_bundle_missing": (
        ["Produce the bundle first ('fluid bundle <contract> --format tgz'), then sign it"],
        "supply-chain",
    ),
    "signing_bundle_not_file": (
        [
            "The signing target must be a bundle file, not a directory",
            "Produce one with 'fluid bundle <contract> --format tgz', then sign that .tgz",
        ],
        "supply-chain",
    ),
    "signing_sigstore_bundle_missing": (
        [
            (
                "Sign the bundle first ('fluid bundle <contract> --format tgz --sign'): it writes "
                "<bundle>.sigstore.json beside it"
            ),
            "Or name the Sigstore bundle with --bundle PATH",
        ],
        "supply-chain",
    ),
    "schedule_sync_verify_flags_need_gate": (
        [
            (
                "Add --verify-signature --bundle <path> to check the bundle before it is pushed, "
                "or drop the --verify-* flags"
            ),
            "Without --verify-signature the --verify-* flags would be ignored and nothing checked",
        ],
        "supply-chain",
    ),
    "signing_identity_not_pinned": (
        [
            (
                "Keyless verification names its signer: pass the certificate identity and OIDC "
                "issuer exactly, or regexps for them, with the flags the error names (for "
                "verify-signature: --certificate-identity / --certificate-oidc-issuer or "
                "--identity-regexp / --oidc-issuer-regexp; for schedule-sync the same with a "
                "--verify- prefix)"
            ),
            "An empty value (an unset CI variable) pins nothing and is refused",
        ],
        "supply-chain",
    ),
    "verify_signature_sig_pem_gone": (
        [
            (
                "fluid bundle --sign writes one Sigstore bundle, <bundle>.sigstore.json; name "
                "another one with --bundle PATH"
            ),
            "A bundle with only .sig/.pem files: sign it again with fluid bundle --sign",
        ],
        "supply-chain",
    ),
    "signing_key_ref_empty": (
        [
            "Provide a signing key reference (e.g. a cosign key or KMS key URI)",
            "See the signing setup in the supply-chain docs",
        ],
        "supply-chain",
    ),
    # ── verify / validate-artifacts ────────────────────────────────────────
    "validate_artifacts_input_missing": (
        ["Pass the generated-artifacts path produced by 'fluid generate artifacts'"],
        None,
    ),
    # ── schedule-sync (Airflow handoff) ────────────────────────────────────
    "schedule_sync_dags_dir_missing": (
        ["Pass --dags-dir pointing at your Airflow DAGs directory"],
        None,
    ),
    "schedule_sync_dags_dir_not_directory": (
        [
            "The --dags-dir value must be an existing directory",
            "Create it (mkdir -p) or point --dags-dir at your Airflow dags/ folder",
        ],
        None,
    ),
    "schedule_sync_unhandled_scheme": (
        ["Use a supported destination scheme (file / scp / git+ssh) for --to"],
        None,
    ),
    # ── schedule-sync --airflow-url (the Airflow check, Airflow 2 and 3) ─────
    "schedule_sync_airflow_flags": (
        [
            "Add --airflow-url <Airflow API server URL> to run the Airflow check, or drop the "
            "--airflow-* / --check-only flags",
            "--airflow-bundle and --airflow-bundle-version need Airflow 3 (DAG bundles)",
        ],
        None,
    ),
    "schedule_sync_airflow_unsupported_scheduler": (
        ["Run the Airflow check with --scheduler airflow, astronomer or composer"],
        None,
    ),
    "schedule_sync_airflow_no_dag_files": (
        ["Point --dags-dir at the DAG files fluid generate schedule wrote"],
        None,
    ),
    "schedule_sync_airflow_bad_url": (
        [
            "Pass --airflow-url as https://<host>[/<prefix>], with no user name, password, "
            "query or fragment",
        ],
        None,
    ),
    "schedule_sync_airflow_insecure_url": (
        [
            "Use an https:// --airflow-url",
            "Or set FLUID_AIRFLOW_ALLOW_INSECURE_HTTP=true in the operator environment where "
            "plain HTTP is intended",
        ],
        None,
    ),
    "schedule_sync_airflow_credentials": (
        [
            "Set FLUID_AIRFLOW_TOKEN_REF (a token) or FLUID_AIRFLOW_CREDENTIAL_REF "
            "(user:password) to a secret reference such as env://NAME, not both",
            "Run fluid secrets check to see why a reference does not resolve",
        ],
        None,
    ),
    "schedule_sync_airflow_unreachable": (
        [
            "Check that the Airflow API server answers at --airflow-url from this machine",
            "A restarting server answers 502/503 for a while: raise --airflow-wait or re-run",
        ],
        None,
    ),
    "schedule_sync_airflow_api_not_found": (
        [
            "Pass the root URL of Airflow's API server (Airflow 2: the webserver); include a "
            "path prefix it is served under",
        ],
        None,
    ),
    "schedule_sync_airflow_api_mismatch": (
        ["Leave --airflow-api at auto, or pass v2 for Airflow 3 and v1 for Airflow 2"],
        None,
    ),
    "schedule_sync_airflow_unsupported_version": (
        ["Check that --airflow-url is an Airflow 2.x or 3.x API server"],
        None,
    ),
    "schedule_sync_airflow_auth_failed": (
        [
            "Check the secret behind FLUID_AIRFLOW_CREDENTIAL_REF or FLUID_AIRFLOW_TOKEN_REF",
            "Airflow 2 takes a password only with airflow.api.auth.backend.basic_auth in "
            "[api] auth_backends; Airflow 3 issues a token from POST /auth/token",
        ],
        None,
    ),
    "schedule_sync_airflow_forbidden": (
        ["Give the Airflow user or token read access to DAGs and import errors (Viewer)"],
        None,
    ),
    "schedule_sync_airflow_redirect": (
        [
            "Pass the URL the redirect points at as --airflow-url; a sign-in page means a "
            "proxy sits in front of Airflow",
        ],
        None,
    ),
    "schedule_sync_airflow_bad_response": (
        ["Check that --airflow-url points at Airflow's API server, not another service"],
        None,
    ),
    "schedule_sync_airflow_import_errors": (
        [
            "Fix the import error the report names, then re-run fluid schedule-sync",
            "Parse the DAG locally against the same Airflow major before pushing",
        ],
        None,
    ),
    "schedule_sync_airflow_not_parsed": (
        [
            "Raise --airflow-wait: Airflow lists new files every dag_dir_list_interval "
            "(Airflow 2) or refresh_interval (Airflow 3), 300 s by default",
            "On an Airflow 3 Git bundle, check that it tracks the branch the push went to",
            "Where a file waits for Airflow's stored source, check that Airflow parses the "
            "folder or bucket the push wrote to",
            "A file forge reads no DAG id from is waited for like a DAG factory when its "
            "import makes any call; move a helper module like that out of --dags-dir "
            "(plugins/, or a package installed with Airflow)",
        ],
        None,
    ),
    "schedule_sync_airflow_unproven": (
        [
            "Let the Airflow user read DAG code (the 'can read on DAG Code' permission with "
            "the FAB auth manager), so the check can compare the source Airflow stores with "
            "the pushed file",
            "On Airflow 2, keep [core] store_dag_code on (the default)",
        ],
        None,
    ),
    # ── rollback ───────────────────────────────────────────────────────────
    "rollback_product_id_empty": (
        ["Pass the product id to roll back: fluid rollback <product-id>"],
        None,
    ),
    # ── fluid test results table / dashboard (Databricks) ──────────────────
    "test_results_table_invalid": (
        [
            "Name the table as catalog.schema.table, e.g. --results-table ops.dq.fluid_test_results",
            "Each part may hold letters, digits and underscores only",
        ],
        None,
    ),
    "test_results_table_in_product_schema": (
        [
            "Put the results table in a schema of its own: every product writes to it, "
            + "and fluid apply owns each product's schema",
            "Create one with CREATE SCHEMA <catalog>.dq, then pass "
            + "--results-table <catalog>.dq.fluid_test_results",
        ],
        None,
    ),
    "test_results_table_mismatch": (
        [
            "The table exists without the fluid test results columns, so nothing was written",
            "Point --results-table at a new table name; forge creates it with the right columns",
        ],
        None,
    ),
    "test_results_write_failed": (
        [
            "Check DATABRICKS_HOST, the token or OAuth client, and DATABRICKS_WAREHOUSE_ID",
            "The schema must exist and this identity needs USE CATALOG, USE SCHEMA, "
            + "CREATE TABLE and MODIFY on it",
            "The test report above is unaffected: rerun fluid test once the write can succeed",
        ],
        None,
    ),
    "test_results_dashboard_needs_table": (
        [
            "--results-dashboard draws the --results-table table: pass both",
        ],
        None,
    ),
    "test_results_table_needs_native_engine": (
        [
            "--results-table records the native engine's per-rule results; drop --engine soda",
            "Or keep --engine soda and its JUnit or JSON output, without --results-table",
        ],
        None,
    ),
    "test_results_table_needs_live_checks": (
        [
            "--results-table records the live checks of a run, and --no-data runs none",
            "Drop --no-data to test and record, or drop --results-table",
        ],
        None,
    ),
    "test_results_dashboard_invalid": (
        [
            "Give a workspace path whose last part is the name, e.g. "
            + "--results-dashboard '/Workspace/Shared/fluid/Data quality'",
            "The path must start with / and have no empty, . or .. parts",
        ],
        None,
    ),
    "test_results_dashboard_path_taken": (
        [
            "Something other than a dashboard already sits at that workspace path",
            "Choose another --results-dashboard path, or move that object away",
        ],
        None,
    ),
    "test_results_dashboard_failed": (
        [
            "The results were written; only the dashboard step failed",
            "This identity needs CAN MANAGE on the dashboard (or write access to its folder) "
            + "and CAN USE on DATABRICKS_WAREHOUSE_ID",
        ],
        None,
    ),
    "test_results_alert_needs_table": (
        [
            "--results-alert watches the --results-table table: pass both",
        ],
        None,
    ),
    "test_results_alert_invalid": (
        [
            "Give a workspace folder only trusted people can edit, e.g. --results-alert "
            + "'/Workspace/Users/<ci identity>/fluid alerts' (the alert runs as the identity "
            + "that runs fluid test)",
            "The folder must start with / and have no empty, . or .. parts",
        ],
        None,
    ),
    "test_results_alert_needs_owner": (
        [
            "The alert emails metadata.owner.email: set it to one address that is a user of "
            + "this workspace",
            "Or drop --results-alert",
        ],
        None,
    ),
    "test_results_alert_product_id": (
        [
            "Give the contract an id of letters, digits, '.', '_' and '-', as fluid validate "
            + "checks: the alert is named after it",
        ],
        None,
    ),
    "test_results_alert_duplicate": (
        [
            "More than one alert of this name sits in that folder, so nothing was changed",
            "Move all but one of them to the trash in the workspace, then rerun fluid test",
        ],
        None,
    ),
    "test_results_alert_list_too_long": (
        [
            "The workspace holds more alerts than forge reads, so it cannot tell whether this "
            + "one exists, and it created nothing",
            "Move alerts you no longer need to the trash, then rerun fluid test",
        ],
        None,
    ),
    "test_results_alert_unsafe_folder": (
        [
            "The alert runs as the identity that runs fluid test and inherits its folder's "
            + "permissions: whoever may edit the folder may change what its query reads and "
            + "whom it emails",
            "Use a folder only that identity can edit, e.g. --results-alert "
            + "'/Workspace/Users/<ci identity>/fluid alerts'; every user holds CAN_MANAGE on "
            + "/Workspace/Shared",
        ],
        None,
    ),
    "test_results_alert_failed": (
        [
            "The results were written; only the alert step failed",
            "metadata.owner.email must be a user of this workspace, and this identity needs "
            + "CAN USE on DATABRICKS_WAREHOUSE_ID",
        ],
        None,
    ),
    # ── apply safety gates ─────────────────────────────────────────────────
    "iceberg_catalog_move_blocked": (
        [
            (
                "Run the printed `tofu state rm` commands: they release the resources from "
                + "this contract's OpenTofu state and touch nothing in the cloud"
            ),
            "Then re-run fluid apply",
            (
                "The released Glue database/table or Snowflake EXTERNAL VOLUME stays in place; "
                + "delete it by hand only if nothing else uses it"
            ),
        ],
        "iceberg-catalog-move",
    ),
}


# ── contract validation findings ───────────────────────────────────────────
# Not CLIError events: each names the check of ``fluid validate`` that found a
# problem in a contract. ``fluid validate --format json`` lists every finding in
# ``issues[]`` with ``code`` = ``slug_for(event)``, ``fix`` = these suggestions and
# ``example`` = ``_EXAMPLES[event]`` (``fluid_build._validation_issues``). Kept in
# their own map, merged below, so the CLIError entries above stay one block.
_VALIDATION_GUIDANCE: Dict[str, Tuple[List[str], Optional[str]]] = {
    # authoring lint: what an unedited template, or a guess, leaves in a contract
    "contract_placeholder_email": (
        [
            "Use the owning team's real address, never a guess; if there is none, delete "
            + "the key (a contract needs no email: metadata.owner.email is optional)",
            "Never make an address up from a team or product name: an example.com, "
            + "company.com, test@ or noreply@ address reaches nobody",
        ],
        "validate",
    ),
    "contract_template_residue": (
        [
            "Replace the starter value with the product's own: an id of <domain>.<name>, "
            + "its owning team, its real build and its real output",
            "Delete what the product does not need, such as the starter's builds or "
            + "semantics, rather than keep the starter's",
        ],
        "validate",
    ),
    "contract_placeholder_value": (
        [
            "Replace the placeholder (TODO, FIXME, TBD, CHANGEME or <...>) with the real "
            + "value, or delete the key when it is optional",
            "When the key is required and nothing gives its value, say so (in your "
            + "report, or to the owner) rather than make one up",
        ],
        "validate",
    ),
    "contract_sdp_joins": (
        [
            "An SDP (Bronze) reads one source as it is: if the product combines sources, set "
            + "metadata.productType to ADP and metadata.layer to Silver",
            "Otherwise read the one source without the join",
        ],
        "validate",
    ),
    "contract_sdp_consumes_products": (
        [
            "An SDP (Bronze) reads source systems, never other data products: if this "
            + "product builds on the product consumes[] names, set metadata.productType to "
            + "ADP and metadata.layer to Silver",
            "Otherwise delete the consumes[] entry and read the source system in the build",
        ],
        "validate",
    ),
    "contract_unrendered_build_step_ref": (
        [
            "Remove buildStepRef: it names a transformations[] step, no command runs a single "
            + "step, and fluid generate schedule runs each build as one fluid apply --build-id task",
            "To run a build after another, list that one in its builds[].dependencies",
        ],
        "validate",
    ),
    # JSON-Schema findings, by the keyword that failed
    "contract_schema_required": (
        [
            "Add the property the message names to the object at the pointer: the schema "
            + "requires it there",
            "fluid validate <contract> --show-schema prints the schema, with the required "
            + "properties of each object",
        ],
        "validate",
    ),
    "contract_schema_unknown_field": (
        [
            "Delete or rename the property the message names: the object at the pointer "
            + "does not take it",
            "Check its spelling and nesting against the schema: fluid validate <contract> "
            + "--show-schema",
        ],
        "validate",
    ),
    "contract_schema_type": (
        [
            "Change the value at the pointer to the type the message names: a string, a "
            + "number, true or false, a list or a mapping",
            "Quote a value YAML would read as another type (yes, no, on, off, 1.0, 02:00)",
        ],
        "validate",
    ),
    "contract_schema_enum": (
        [
            "Use one of the values the message lists, spelled exactly: case matters "
            + "(Bronze, not bronze)",
        ],
        "validate",
    ),
    "contract_schema_pattern": (
        [
            "Rewrite the value at the pointer so it matches the pattern the message shows",
            "A value that ends in a line break fails too: a YAML | block keeps one, |- drops it",
        ],
        "validate",
    ),
    "contract_schema_format": (
        [
            "Write the value in the format the message names (an email address, a date-time "
            + "such as 2026-11-13T02:00:00Z, a URI), or delete the key when it is optional",
        ],
        "validate",
    ),
    "contract_schema_no_variant": (
        [
            "The value at the pointer matches none of the shapes allowed there: compare it "
            + "with the schema (fluid validate <contract> --show-schema) and fix the field "
            + "that differs",
            "For a binding, the platform decides the format and the location fields it needs",
        ],
        "validate",
    ),
    "contract_schema_not_allowed": (
        [
            "Delete the property the message names: this object does not take it, often "
            + "because another property chose a variant without it",
        ],
        "validate",
    ),
    "contract_schema_bounds": (
        [
            "Bring the value at the pointer inside the limit the message names: a minimum "
            + "or maximum, a length, a number of items, or items that must be unique",
        ],
        "validate",
    ),
    "contract_schema_invalid": (
        [
            "Fix the value at the pointer as the message says; fluid validate <contract> "
            + "--show-schema prints the rule it broke",
        ],
        "validate",
    ),
    # streaming types and the managed Flink lane (schema_manager's whole-contract checks)
    "contract_streaming_types": (
        [
            "Give the nested column the type the message asks for: a struct its fields, an "
            + "array its element, a map its key and value, each with a type of its own",
        ],
        "validate",
    ),
    "contract_managed_flink": (
        [
            "Change the build or the expose the message names so the managed Flink lane "
            + "can run it; the message names the field and the value it needs",
        ],
        "validate",
    ),
    "contract_managed_flink_rule_not_enforced": (
        [
            "Nothing to fix for the run to pass: a rule at warn or info severity on a managed "
            + "Flink output is reported as not enforced, and fluid verify reports it as not "
            + "passed at that severity",
            "To have it block, declare it on an expose a batch build writes; a rule at error "
            + "or critical severity on the managed output is refused",
        ],
        "validate",
    ),
    "contract_spark": (
        [
            "Change the Spark build the message names so the forge Spark runner can run it; "
            + "the message names the field and what it needs",
            "A host the operator has not listed is a warning here and a refusal when the job "
            + "is compiled for apply: ask the operator to list it",
        ],
        "validate",
    ),
    "contract_spark_identity": (
        [
            "Leave parameters.spark.executionRoleArn out to have forge create a least-privilege "
            + "role for the build, or ask the operator to list the role in "
            + "FLUID_SPARK_EXECUTION_ROLE_ALLOWLIST",
            "Remove a sparkConf key that loads code, sets credentials or moves the catalog or "
            + "checkpoint; ask the operator to list any other key in FLUID_SPARK_CONF_ALLOWLIST",
        ],
        "validate",
    ),
    # contract rules (fluid validate's checks after JSON Schema)
    "contract_sovereignty": (
        [
            "Move the binding into a region that sovereignty.allowedRegions lists, or widen "
            + "allowedRegions when the data's residency rules allow it",
            "A region in sovereignty.deniedRegions is refused in every enforcement mode",
        ],
        "sovereignty",
    ),
    "contract_agent_policy": (
        [
            "Change exposes[].policy.agentPolicy as the message says: the models and use "
            + "cases it allows or denies must not contradict each other",
        ],
        "validate",
    ),
    "contract_product_type_inconsistent": (
        [
            "Make metadata.productType and metadata.layer agree: SDP with Bronze, ADP with "
            + "Silver, CDP with Gold (or set only one of them)",
        ],
        "validate",
    ),
    "contract_duplicate_id": (
        [
            "Give each output port its own contract id: change or delete the "
            + "exposes[].contract.id the message names",
        ],
        "validate",
    ),
    "contract_sql_stage_order": (
        [
            "Declare each stage after the stages its dependsOn names, so the numbered SQL "
            + "files run in order",
        ],
        "validate",
    ),
    "contract_build_dependencies": (
        [
            "Name a build of this contract in each dependencies[].buildId, and remove one "
            + "entry of a cycle",
        ],
        "validate",
    ),
    "contract_duplicate_build_id": (
        [
            "Give each build its own id: rename the later build the message names (the id "
            + "names the build's run state, its result table and its schedule task)",
        ],
        "validate",
    ),
    "contract_connector_name_clash": (
        [
            "Leave the build whose connector runs as it is (the one that ran last), and set "
            + "connector_name, and for Debezium server_name too, on the other build",
            "Two builds that read one replication slot: give one of them another "
            + "source.connection.slot_name",
        ],
        "validate",
    ),
    "contract_duplicate_expose_id": (
        [
            "Give each expose its own exposeId: rename the later expose the message names "
            + "(the id names the expose's plan action and its output)",
        ],
        "validate",
    ),
    "contract_producer_invalid": (
        [
            "Keep producer: {kind: external} only on an expose of kind topic or stream that "
            + "no build names in outputs: remove the marker, change the expose's kind, or "
            + "remove the expose from the build's outputs, as the message says",
        ],
        "validate",
    ),
    "contract_producer_unclear_writer": (
        [
            "Declare outputs on the build the message names, listing the exposes it writes: "
            + "it then no longer counts as a possible writer of the marked expose",
        ],
        "validate",
    ),
    "contract_kafka_topic": (
        [
            "Fix what the message names in binding.properties.topic or binding.location.topic: "
            + "a topic name of letters, digits, '.', '_' and '-'; typed settings only in the "
            + "block (partitions, replicationFactor, cleanupPolicy, key, config), not in config; "
            + "key columns from contract.schema; one expose per topic",
        ],
        "validate",
    ),
    "contract_topic_grant_not_enforced": (
        [
            "Manage who may read the topic in the broker's own ACLs, and scope the read "
            + "grant's resources to the exposes forge-cli can apply it to "
            + "($.exposes[?(@.exposeId=='<id>')]), or remove it",
        ],
        "validate",
    ),
    "contract_grant_scope_unreadable": (
        [
            "Name each expose the grant is for in resources "
            + "($.exposes[?(@.exposeId=='<id>')]), use $.exposes[*] for every expose, "
            + "or drop resources to grant it on every expose",
        ],
        "validate",
    ),
    "contract_task_runner_misplaced": (
        [
            "Move the block to the build it is for: "
            + "builds[].execution.orchestration.airflow.taskRunner",
        ],
        "validate",
    ),
    "contract_pre_land_hooks_unsupported": (
        [
            "Run the build on the duckdb engine, the only one that runs pre-land hooks today, "
            + "or remove properties.preLand from it once you have decided that no hook should run",
        ],
        "validate",
    ),
    "contract_image_signature_not_checked": (
        [
            "Do what the message says, then remove image_signature from the build",
        ],
        "validate",
    ),
    "contract_dq_rule_not_executed": (
        [
            "Fix what the message names so the rule runs: list each key column once and only "
            + "columns the expose declares, write one rule per column for a freshness rule, "
            + "give an accuracy rule numeric columns only, and use '*' or one numeric column "
            + "for an anomaly_detection rule, with a threshold and an operator (a column list "
            + "is never read as a sequence)",
            "An anomaly_detection rule that names a window judges a load against earlier loads, "
            + "and forge keeps no record of them: remove window to check the row count or the "
            + "column against threshold and operator alone (a row count without a threshold "
            + 'needs one: threshold: 0 with operator ">" asks for rows)',
            "A rule on a warn or info severity is reported as a note and does not fail "
            + "--strict; an error or critical rule is a warning and does",
        ],
        "validate",
    ),
    "contract_composition_violation": (
        [
            "Consume only products of a type this product accepts: SDP takes none, ADP "
            + "takes SDP and ADP, CDP takes SDP, ADP and CDP",
            "Or correct this product's metadata.productType if it was set wrong",
        ],
        "validate",
    ),
    "contract_iceberg_sink": (
        [
            "Fix the streaming Iceberg sink field the message names; the message gives the "
            + "value or the variable it needs",
        ],
        "validate",
    ),
    "contract_secret_ref": (
        [
            "Write the secretRef in its scheme's form (the message gives it), or have the "
            + "operator allow it: the message names the setting (FLUID_SECRET_SCHEMES, "
            + "FLUID_SECRET_PREFIXES or FLUID_ACQUISITION_SECRET_REF_ALLOWLIST)",
        ],
        "validate",
    ),
    "contract_alerts": (
        [
            "Fix the alert route the message names: name the Airflow connection that holds "
            + "the URL, key or password, never the value itself; give an email route its to; "
            + "set alerts.sla for an sla_miss route",
        ],
        "validate",
    ),
    "contract_alert_plugins": (
        [
            "For a plugin's kind, fix the route as the message says, or install the package "
            + "that registers the kind under the fluid_build.alert_notifiers entry points",
            "For an organisation's default routes, fix them in its pack (the "
            + "fluid_build.alert_defaults entry point), let FLUID_PLUGINS_ALLOWLIST load the "
            + "pack, or leave the routes out with alerts.defaults: false",
        ],
        "validate",
    ),
    "contract_iceberg_maintenance": (
        [
            "Fix the exposes[].iceberg.maintenance field the message names: backend spark "
            + "needs a schedule and runs on the engine: spark build that writes the table (name "
            + "it with build when several do); backend glue needs a roleArn and takes whole "
            + "days; orphans and snapshots older than P1D",
            "A table no forge build writes names runtime instead of build: an EMR runtime "
            + "(emr-serverless, emr-ec2 or emr-eks) with its applicationId, clusterId or "
            + "virtualClusterId and an executionRoleArn, or local for a REST-catalog table on "
            + "platform local; removeOrphanFiles then sets olderThan longer than its writer's "
            + "longest commit delay",
        ],
        "validate",
    ),
    "contract_location_path": (
        [
            "Write exposes[].binding.location.path without a '.' or '..' segment: a table's "
            + "location keeps it as written while a listing, a grant or a write resolves it, so "
            + "x/.. reaches the parent of x",
        ],
        "validate",
    ),
    "contract_table_pools": (
        [
            "orchestration.airflow.poolPerOutputTable gives a task one pool, so a build that "
            + "writes several tables cannot be serialized with it: declare one output per build "
            + "(builds[].outputs) or split the build",
        ],
        "validate",
    ),
    "contract_unrendered_orchestration_task": (
        [
            "Remove the task, or run it outside the schedule: the engines render provider_action "
            + "tasks only, and each has code for the operations its message lists, so fluid "
            + "generate schedule refuses a contract that declares another one",
            "To run builds on a schedule instead, remove orchestration.tasks, give each build a "
            + "trigger (builds[].execution.trigger) and let fluid generate schedule write the "
            + "DAG; to order builds, list the earlier one in builds[].dependencies",
        ],
        "validate",
    ),
    "contract_unscheduled_provider_action": (
        [
            "Write the work as orchestration.tasks (provider_action tasks that name an operation, "
            + "such as gcp.bigquery.run_query): forge schedules tasks and builds, never "
            + "providerActions, so fluid generate schedule refuses a contract whose only work "
            + "they are",
            "If nothing has to run on a schedule, remove the orchestration section, or set "
            + "orchestration.engine: none",
        ],
        "validate",
    ),
    "contract_maintenance_actions": (
        [
            "Install the package that registers the action's kind under the "
            + "fluid_build.maintenance_actions entry points, let FLUID_PLUGINS_ALLOWLIST load "
            + "it, or fix the action's options as the message says",
            "Each statement the kind returns must be one DELETE, UPDATE or MERGE whose target "
            + "is the expose's own table, named fluid.<database>.<table>",
        ],
        "validate",
    ),
    "contract_confluent_binding": (
        [
            "Fix the Confluent (Tableflow) binding field the message names; the message gives "
            + "the value it needs",
        ],
        "validate",
    ),
    "contract_databricks_binding": (
        [
            "Fix the Databricks binding or setting the message names (for example, no "
            + "workspace host belongs in the contract)",
        ],
        "validate",
    ),
    "contract_databricks_environment": (
        [
            "Set what the message names (DATABRICKS_WAREHOUSE_ID, or "
            + "FLUID_DATABRICKS_RUN_AS_ALLOWLIST) where `fluid plan` and `fluid apply` run; "
            + "the contract needs no change for it",
        ],
        "validate",
    ),
    "contract_dbt_project_not_checked": (
        [
            "Run `fluid validate` beside the dbt project that builds[].repository names, or "
            + "correct the path if it is mistyped",
        ],
        "validate",
    ),
    "contract_dbt_column_type": (
        [
            "Declare the column the message names with a FLUID type that has the same "
            + "meaning on the build's dbt adapter (string, integer, float, decimal(p,s), "
            + "boolean, date, timestamp), so dbt does not write its catch-all type",
        ],
        "validate",
    ),
    "contract_write_mode": (
        ["Set builds[].properties.source.mode to incremental_append or full_refresh"],
        "validate",
    ),
    "contract_dbt_unwritten_model": (
        ["Write the SQL of the model the message names and delete its TODO lines"],
        "validate",
    ),
    "contract_dbt_table": (
        [
            "Name in builds[].outputs everything that each build writes. If a dbt model would replace "
            + "a table that is not its own, give the model another name and delete its old file, or "
            + "leave it when that is meant: a note stops nothing",
        ],
        "validate",
    ),
    "contract_dbt_warehouse": (
        [
            "Set builds[].execution.runtime.platform on the dbt build the message names to the "
            + "warehouse it writes, or give each warehouse a build of its own with outputs",
        ],
        "validate",
    ),
    "contract_dbt_runtime_platform": (
        [
            "Set builds[].execution.runtime.platform on the dbt build the message names: "
            + "databricks to run it as a Databricks job, or local to run it on this machine",
        ],
        "validate",
    ),
    "contract_bucket_is_an_address": (
        [
            "Write the name of the bucket alone in binding.location.bucket (lake, not s3://lake "
            + "and not lake/), and a folder in binding.location.path",
        ],
        "validate",
    ),
    "contract_iceberg_binding": (
        [
            "Fix the Iceberg binding field the message names: a catalog kind FLUID knows, "
            + "and one storage location per external volume",
        ],
        "validate",
    ),
    "contract_gcp_binding": (
        [
            "Fix the GCP binding field the message names; its remediation is part of the "
            + "message",
        ],
        "validate",
    ),
    "contract_storage_layout": (
        [
            "Fix the binding.location.partitionBy or binding.properties.cluster_by field the "
            + "message names; for a note, register the table's partitions or declare the key "
            + "values Athena projects",
        ],
        "validate",
    ),
    "contract_governance": (
        [
            "Change the governance or access-policy field the message names, or bind the "
            + "expose to a platform that enforces it",
        ],
        "validate",
    ),
    "contract_dq_rule_not_checked": (
        [
            "State what the message names, such as a window or a threshold, so that the rule "
            + "asks the data something",
        ],
        "validate",
    ),
    "contract_not_acted_on": (
        [
            "Upgrade data-product-forge to a version that knows what the message names",
            "Run 'fluid validate --list-versions' to see the versions this CLI has",
        ],
        "schema-evolution",
    ),
    "contract_semantic_view": (
        [
            "Change the semantics field the message names, so that the table gets its Snowflake "
            + "semantic view, or leave it: the table is built without one",
        ],
        "validate",
    ),
    "contract_compute_class": (
        [
            "Name a compute class that fluid.compute.yaml (at the workspace root) defines and "
            + "maps to a warehouse in each environment, or remove computeClass",
        ],
        "validate",
    ),
    "contract_experimental_part": (
        [
            "Nothing is wrong: the part works in the version the contract names. Before you move "
            + "the contract to a later version, read what changed for that part",
        ],
        "validate",
    ),
    "contract_shared_table_restrictions": (
        [
            "Restrict the column in every expose of the table, or bind the expose that stays open "
            + "to a view without it",
        ],
        "validate",
    ),
    "contract_vector_binding": (
        [
            "Fix the pgvector binding field the message names (binding.vectorConfig and the "
            + "columns it reads)",
        ],
        "validate",
    ),
    "contract_continuous_trigger": (
        [
            "Give a batch build a schedule trigger (type: schedule and a cron), or use an "
            + "engine that runs continuously",
        ],
        "validate",
    ),
    "contract_env_placeholder_unset": (
        [
            "Export the variable the message names where fluid apply, diff and generate iac "
            + "run (an empty value counts as unset), or correct the placeholder in the contract",
        ],
        "validate",
    ),
    "contract_credential_variable_in_a_name": (
        [
            "If the value is not a secret, rename the variable the message names outside the "
            + "password/secret/token/key family, in the contract and where it is set",
            "Or write the name or the location in the contract itself",
        ],
        "validate",
    ),
    "contract_credential_variable_in_a_label": (
        [
            "If the value is not a secret, rename the variable the message names outside the "
            + "password/secret/token/key family, in the contract and where it is set",
            "Or write the label's value in the contract itself",
        ],
        "validate",
    ),
    "contract_credential_variable_in_a_setting": (
        [
            "A sign-in belongs under its own key (password, token, user, headers) in "
            + "properties.source.connection, in the engine's connector settings or in its "
            + "deployment.auth. An Iceberg catalog's belongs in properties.sink.catalogAuth, which "
            + "takes the variable's name (credentialEnv, tokenEnv)",
            "A dbt project reads a secret itself, with env_var() in its own profiles.yml, not "
            + "through properties.vars",
            "If the value is not a secret, rename the variable the message names outside the "
            + "password/secret/token/key family, in the contract and where it is set",
        ],
        "validate",
    ),
    "contract_credential_variable_in_sql": (
        [
            "If the value is not a secret, rename the variable the message names outside the "
            + "password/secret/token/key family, in the contract and where it is set",
            "Keep a secret out of the SQL: let the engine sign in with it",
        ],
        "validate",
    ),
    "contract_build_id": (
        [
            "Rename the id the message names: a letter or _ first, then at most 127 letters, "
            + "digits, _, - or .",
        ],
        "validate",
    ),
    "contract_packaging": (
        [
            "Fix the packaging block as the message says; plan, generate iac and apply decide "
            + "from the same block",
        ],
        "validate",
    ),
    "contract_semantics": (
        [
            "Write a measure's expr as the column it aggregates (agg: sum, expr: amount), "
            + "never as an aggregate (SUM(amount)), which aggregates twice",
        ],
        "validate",
    ),
    "contract_privacy": (
        [
            "Name an expose and a column the contract declares in the privacy block, and list "
            + "each sensitive column once",
            "Give maxRho as a number above 0 and at most 1",
        ],
        "validate",
    ),
    "contract_old_form": (
        [
            "Write the value in the current form: an Airflow id of at most 250 characters, a "
            + "version of at most 256, an enum level as words or as a quoted string with its "
            + "own quote doubled",
        ],
        "validate",
    ),
    "contract_data_rules": (
        [
            "Fix the rule the message names: invariants, identifier formats, placeholders and "
            + "shared attributes are written as RFC-data-rules.md says, their texts in FLUID SQL/1",
        ],
        "validate",
    ),
    "contract_data_profile": (
        [
            "Fix the field the message names: a kind data_profile expose has a profile block "
            + "and no contract, reads only columns its source declares and its readers may "
            + "read, and declares noise or differencing: accepted for a snapshot window",
        ],
        "validate",
    ),
    "contract_dq_condition": (
        [
            "Fix the dq rule of type condition the message names: check, when and every summary "
            + "filter are FLUID SQL/1 over the expose's own columns, check may also read a "
            + "summary by name, and a rule with a group reads no column through a relationship",
            "group.by names 1 to 6 and group.orderBy up to 6 plain scalar columns of the "
            + "expose (orderBy: a number, date or timestamp), and a summary is count, sum, min "
            + "or max with at most 8 per group; a summary name is never a column, rows: before "
            + "needs orderBy, and rows tied on every orderBy column come in either order, so "
            + "list enough orderBy columns to make the order total",
            "threshold is the share of covered rows that satisfy check, from 0 to 1, with "
            + "operator >=, >, <=, < or == (never !=, no selector and no window)",
        ],
        "validate",
    ),
    "contract_build_runs_nothing": (
        [
            "The contract is valid: forge-cli runs nothing for this build, and `fluid apply "
            + "--mode amend-and-build` ends with exit 1 because no data was made",
            "If forge-cli should run it, write properties.sql, or name your script in "
            + "properties.model",
        ],
        "validate",
    ),
    "contract_quality_expression": (
        [
            "`fluid test` runs a contract.quality[] expression on local DuckDB, BigQuery and "
            + "Databricks, as one condition over the expose's columns with built-in functions "
            + "only (no aggregate, subquery, user function or comment); a NULL result fails it",
            "On any other platform the rule is reported as not executed at its severity, and for "
            + "a contract of FLUID 0.8.0 as not checked: run the contract where `fluid test` can "
            + "reach the data, or state the check as a rule the platform's own tooling runs",
        ],
        "validate",
    ),
    "contract_quality_gate_unchecked": (
        [
            "A DuckDB build checks not_null with columns, range with a column and a min or max, "
            + "and regex with a column and a pattern: no record is rejected or counted by "
            + "another gate, so check that property where the data is read",
        ],
        "validate",
    ),
    "contract_reference_unresolved": (
        [
            "Name the expose in the reference, <product id>.<expose id>.<column>, when the "
            + "product has several exposes with the column that a local check can open",
            "Otherwise correct the product id and column, and keep the upstream contract under "
            + "the directory holding fluid.workspace.yaml (or list its repository in "
            + "FLUID_UPSTREAM_CONTRACTS)",
        ],
        "validate",
    ),
    "contract_reference_outside_scope": (
        [
            "List the referenced product in consumes[]: a reference reads only the contract's "
            + "own product and the products its consumes[] lists",
            "For a product that consumes nothing (a source-aligned one), the operator can name "
            + "the referenced product in FLUID_QUALITY_REFERENCE_ALLOWLIST (comma-separated "
            + "product ids, set in the environment of the run, not in a project .env file)",
        ],
        "validate",
    ),
    "contract_extension": (
        [
            "Fix the extensions block the message names: the plugin that owns that key "
            + "wrote the message",
        ],
        "validate",
    ),
    "contract_validator_finding": (
        [
            "The validator plugin named in brackets wrote this finding: do what it says, or "
            + "ask that plugin's owner",
        ],
        "validate",
    ),
    "contract_overlay_missing": (
        [
            "Pass --env with the name of an overlay that exists, or add overlays/<env>.yaml "
            + "for this environment",
        ],
        "validate",
    ),
    "contract_workspace_unread": (
        [
            "Run fluid validate on the contract file: it reads the workspace the file is in",
        ],
        "validate",
    ),
    "contract_overlay": (
        [
            "Key the overlay's list entries by id (exposeId, id) instead of position, so "
            + "each patch lands on the entry it means",
        ],
        "validate",
    ),
    "contract_check_failed": (
        [
            "A check crashed, so the contract was NOT checked for what it covers: run "
            + "fluid validate <contract> --verbose and report the error with the contract",
        ],
        "validate",
    ),
    "contract_finding": (
        [
            "Do what the message says at the place it names, then run fluid validate again",
        ],
        "validate",
    ),
}
_GUIDANCE.update(_VALIDATION_GUIDANCE)

#: A minimal example of the fix for an event: the YAML to write (its first line names
#: where it goes when that is not the document root), or the command to run.
#: ``fluid validate --format json`` gives it as an issue's ``example``; every one is
#: valid FLUID and passes the authoring lint (``tests/cli/test_validate_issues.py``).
_OWNER = "metadata:\n  owner:\n    team: sales-data\n"
_CLASSIFIED = "metadata:\n  productType: SDP\n  layer: Bronze\n"
_LOCAL_BINDING = (
    "# exposes[].binding\nplatform: local\nformat: parquet\nlocation:\n"
    "  path: runtime/out/orders_raw.parquet\n"
)
_METADATA = "metadata:\n  productType: SDP\n  layer: Bronze\n  owner:\n    team: sales-data\n"
_EXPOSE = (
    "exposes:\n- exposeId: orders_raw\n  kind: table\n  binding:\n    platform: local\n"
    "    format: parquet\n    location:\n      path: runtime/out/orders_raw.parquet\n"
    "  contract:\n    schema:\n    - name: order_id\n      type: string\n"
)
_CONTRACT = (
    "fluidVersion: {FLUID_VERSION}\nkind: DataProduct\nid: sales.orders_raw\nname: orders_raw\n"
    + _OWNER
    + _EXPOSE
)
_COLUMN = "# exposes[].contract.schema[]\n- name: amount\n  type: decimal(12,2)\n  required: true\n"
_DQ = (
    "# exposes[].contract.dq\nrules:\n- id: order_id_unique\n  type: uniqueness\n"
    "  selector: order_id\n  threshold: 1.0\n  operator: '>='\n  severity: error\n"
)
_BUILD = (
    "# builds[]\n- id: ingest_orders\n  pattern: embedded-logic\n  engine: sql\n"
    "  properties:\n    sql: SELECT * FROM read_csv_auto('data/orders.csv', header=true)\n"
    "  execution:\n    trigger:\n      type: schedule\n      cron: 0 2 * * *\n"
    "    runtime:\n      platform: local\n"
)
_VERBOSE = "fluid validate contract.fluid.yaml --offline --verbose"
_SHOW_SCHEMA = "fluid validate contract.fluid.yaml --offline --show-schema"
#: A schema error's example is the block its pointer is in, written right (first match
#: wins); the event's own example when it is in none of them.
_BLOCK_EXAMPLES: Tuple[Tuple[str, str], ...] = (
    (r"/exposes/\d+/binding(/|\Z)", _LOCAL_BINDING),
    (r"/exposes/\d+/contract/schema(/|\Z)", _COLUMN),
    (r"/exposes/\d+/contract/dq(/|\Z)", _DQ),
    (r"/exposes(/|\Z)", _EXPOSE),
    (r"/builds(/|\Z)", _BUILD),
    (r"/metadata(/|\Z)", _METADATA),
    (r"/fluidVersion\Z", "fluidVersion: {FLUID_VERSION}\n"),
    (r"\Z", _CONTRACT),
)
_EXAMPLES: Dict[str, str] = {
    "contract_placeholder_email": _OWNER,
    "contract_template_residue": (
        "id: sales.orders_raw\nname: orders_raw\ndomain: sales\n" + _OWNER
    ),
    "contract_placeholder_value": (
        "description: Raw orders from the shop's daily CSV export, with types and checks.\n"
    ),
    "contract_sdp_joins": "metadata:\n  productType: ADP\n  layer: Silver\n",
    "contract_sdp_consumes_products": (
        "metadata:\n  productType: ADP\n  layer: Silver\n"
        "consumes:\n- productId: sales.orders_raw\n  exposeId: orders_raw\n"
    ),
    "contract_unrendered_build_step_ref": (
        "builds:\n- id: load\n  dependencies:\n  - buildId: extract\n    condition: success\n"
    ),
    "contract_schema_required": _CONTRACT,
    "contract_schema_unknown_field": _CONTRACT,
    "contract_schema_type": _COLUMN,
    "contract_schema_enum": _CLASSIFIED,
    "contract_schema_pattern": "id: sales.orders_raw\n",
    "contract_schema_format": _OWNER,
    "contract_schema_no_variant": _LOCAL_BINDING,
    "contract_schema_not_allowed": _LOCAL_BINDING,
    "contract_schema_bounds": _DQ,
    "contract_schema_invalid": _SHOW_SCHEMA,
    "contract_streaming_types": _SHOW_SCHEMA,
    "contract_managed_flink": _VERBOSE,
    "contract_managed_flink_rule_not_enforced": _VERBOSE,
    "contract_spark": _VERBOSE,
    "contract_spark_identity": _VERBOSE,
    "contract_sovereignty": "sovereignty:\n  jurisdiction: EU\n  allowedRegions:\n  - europe-west1\n",
    "contract_agent_policy": (
        "exposes:\n- exposeId: orders_raw\n  policy:\n    agentPolicy:\n"
        "      allowedUseCases:\n      - analysis\n      deniedUseCases:\n      - training\n"
    ),
    "contract_product_type_inconsistent": _CLASSIFIED,
    "contract_duplicate_id": (
        "exposes:\n- exposeId: orders_raw\n  contract:\n    id: sales.orders_raw.orders_raw\n"
    ),
    "contract_duplicate_build_id": _BUILD,
    "contract_connector_name_clash": _BUILD,
    "contract_sql_stage_order": _BUILD,
    "contract_build_dependencies": _BUILD,
    "contract_duplicate_expose_id": _EXPOSE,
    "contract_producer_invalid": _VERBOSE,
    "contract_producer_unclear_writer": _BUILD,
    "contract_kafka_topic": _VERBOSE,
    "contract_topic_grant_not_enforced": (
        "accessPolicy:\n  grants:\n  - principal: group:analysts@example.com\n"
        "    permissions: [read]\n"
    ),
    "contract_grant_scope_unreadable": (
        "accessPolicy:\n  grants:\n  - principal: group:analysts@example.com\n"
        "    permissions: [read]\n"
        "    resources: [\"$.exposes[?(@.exposeId=='loans')]\"]\n"
    ),
    "contract_task_runner_misplaced": (
        "builds:\n- id: ingest\n  execution:\n    orchestration:\n      engine: airflow\n"
        "      airflow:\n        dagId: ingest_dag\n        taskRunner:\n          kind: bash\n"
    ),
    "contract_pre_land_hooks_unsupported": (
        "# builds[]\n- id: ingest_orders\n  pattern: acquisition\n  engine: duckdb\n"
        "  properties:\n    source:\n      kind: filesystem\n      mode: full_refresh\n"
        "      connection:\n        uri: data/orders.csv\n      reader:\n        format: csv\n"
        "    sink:\n      format: parquet\n    preLand:\n    - dlp_scan\n"
        "  outputs:\n  - orders_raw\n"
    ),
    "contract_image_signature_not_checked": (
        "# builds[]\n- id: ingest_orders\n  pattern: acquisition\n  engine: airbyte\n"
        "  properties:\n    source:\n      kind: postgres\n      mode: full_refresh\n"
        "      connection:\n        secretRef: env://ORDERS_DATABASE\n      streams:\n      - orders\n"
        "    sink:\n      format: parquet\n    airbyte:\n      deployment:\n"
        "        mode: bring-your-own\n        server_url: https://airbyte.example.com\n"
        "  outputs:\n  - orders_raw\n"
    ),
    "contract_dq_rule_not_executed": (
        "# exposes[].contract.dq\nrules:\n- id: loan_key_unique\n  type: uniqueness\n"
        "  selector: branch_id,loaned_at\n  severity: error\n"
    ),
    "contract_composition_violation": (
        "metadata:\n  productType: ADP\n  layer: Silver\n"
        "consumes:\n- productId: sales.orders_raw\n  exposeId: orders_raw\n"
    ),
    "contract_iceberg_sink": _VERBOSE,
    "contract_secret_ref": _VERBOSE,
    "contract_alerts": _VERBOSE,
    "contract_alert_plugins": _VERBOSE,
    "contract_iceberg_maintenance": _VERBOSE,
    "contract_location_path": (
        "# exposes[].binding\nplatform: aws\nformat: iceberg\nlocation:\n"
        "  bucket: acme-lake\n  path: warehouse/sales/orders/\n"
    ),
    "contract_table_pools": _VERBOSE,
    "contract_unrendered_orchestration_task": (
        "# orchestration.tasks: provider_action tasks only\norchestration:\n  engine: airflow\n"
        "  tasks:\n  - taskId: make_dataset\n    type: provider_action\n"
        "    action: gcp.bigquery.create_dataset\n    params:\n      dataset_id: sales\n"
    ),
    "contract_unscheduled_provider_action": (
        "# instead of providerActions\norchestration:\n  engine: airflow\n  tasks:\n"
        "  - taskId: count_loans\n    type: provider_action\n"
        "    action: gcp.bigquery.run_query\n    params:\n      query: SELECT 1\n"
    ),
    "contract_maintenance_actions": _VERBOSE,
    "contract_confluent_binding": _VERBOSE,
    "contract_databricks_binding": (
        "# exposes[].binding\nplatform: databricks\nformat: delta_table\nlocation:\n"
        "  database: main\n  schema: sales\n  table: orders\n"
    ),
    "contract_databricks_environment": "fluid plan contract.fluid.yaml",
    "contract_dbt_project_not_checked": (
        "# builds[]\n- id: orders_model\n  pattern: hybrid-reference\n  engine: dbt\n"
        "  repository: ./dbt\n  properties: {model: orders}\n"
    ),
    "contract_dbt_column_type": _COLUMN,
    "contract_write_mode": _BUILD,
    "contract_dbt_unwritten_model": _BUILD,
    "contract_dbt_table": (
        "# builds[]\n- id: load_orders\n  engine: python\n  outputs: [raw_orders]\n"
        "- id: orders\n  engine: dbt-snowflake\n  pattern: embedded-logic\n  outputs: [orders]\n"
        "  properties:\n    sql: select * from sales.raw_orders\n"
    ),
    "contract_dbt_warehouse": (
        "# builds[]\n- id: loans_model\n  pattern: hybrid-reference\n  engine: dbt\n"
        "  outputs: [loans]\n  execution:\n    runtime:\n      platform: snowflake\n"
    ),
    "contract_dbt_runtime_platform": (
        "# builds[]\n- id: orders_model\n  pattern: hybrid-reference\n  engine: dbt\n"
        "  outputs: [orders]\n  execution:\n    runtime:\n      platform: databricks\n"
    ),
    "contract_bucket_is_an_address": (
        "# exposes[].binding\nplatform: aws\nformat: parquet\nlocation:\n"
        "  bucket: lake  # not s3://lake/orders\n  path: orders/\n"
    ),
    "contract_iceberg_binding": _VERBOSE,
    "contract_gcp_binding": (
        "# exposes[].binding\nplatform: gcp\nformat: bigquery_table\nlocation:\n"
        "  project: acme-analytics\n  dataset: sales_raw\n  table: orders\n"
    ),
    "contract_governance": _VERBOSE,
    "contract_dq_rule_not_checked": (
        "# exposes[].contract.dq\nrules:\n- id: loans_are_fresh\n  type: freshness\n"
        "  selector: loaned_at\n  window: PT24H\n  severity: error\n"
    ),
    "contract_not_acted_on": "fluidVersion: {FLUID_VERSION}\n",
    "contract_semantic_view": _VERBOSE,
    "contract_credential_variable_in_a_label": (
        "# exposes[]\nlabels:\n  team: beds  # or {{ env.TEAM_NAME }}, not {{ env.TEAM_KEY }}\n"
    ),
    "contract_compute_class": _VERBOSE,
    "contract_storage_layout": (
        "# exposes[].binding\nplatform: aws\nformat: parquet\nlocation:\n"
        "  database: sales\n  table: orders\n  partitionBy: [order_date]\n"
    ),
    "contract_experimental_part": _VERBOSE,
    "contract_shared_table_restrictions": _VERBOSE,
    "contract_vector_binding": _VERBOSE,
    "contract_continuous_trigger": _BUILD,
    "contract_env_placeholder_unset": (
        "# exposes[].binding\nplatform: aws\nformat: parquet\nlocation:\n"
        '  bucket: "{{ env.LAKE_BUCKET }}"  # export LAKE_BUCKET before apply\n'
        "  path: orders/\n"
    ),
    "contract_credential_variable_in_a_name": (
        "# exposes[].binding\nplatform: aws\nformat: parquet\nlocation:\n"
        '  bucket: "{{ env.TEAM_BUCKET }}"  # not {{ env.TEAM_KEY }}\n'
        "  path: orders/\n"
    ),
    "contract_credential_variable_in_a_setting": (
        "# builds[]\n- id: ingest_orders\n  pattern: acquisition\n  engine: duckdb\n"
        "  properties:\n    source:\n      kind: postgres\n      mode: full_refresh\n"
        "      connection:\n        host: db.example.org\n"
        "        password: '{{ env.ORDERS_DB_PASSWORD }}'\n"
        "      streams:\n      - public.orders\n    sink:\n      format: parquet\n"
        "  outputs:\n  - orders_raw\n"
    ),
    "contract_credential_variable_in_sql": (
        "# builds[]\n- id: ingest_orders\n  pattern: embedded-logic\n  engine: sql\n"
        "  properties:\n    sql: SELECT * FROM orders WHERE region = '{{ env.TEAM_REGION }}'\n"
        "  execution:\n    trigger:\n      type: schedule\n      cron: 0 2 * * *\n"
        "    runtime:\n      platform: local\n"
    ),
    "contract_build_id": "id: sales.orders_raw\n",
    "contract_packaging": _VERBOSE,
    "contract_semantics": _VERBOSE,
    "contract_old_form": _VERBOSE,
    "contract_data_rules": _VERBOSE,
    "contract_data_profile": _VERBOSE,
    "contract_dq_condition": _VERBOSE,
    "contract_build_runs_nothing": _VERBOSE,
    "contract_quality_expression": _VERBOSE,
    "contract_quality_gate_unchecked": _VERBOSE,
    "contract_reference_unresolved": _VERBOSE,
    "contract_reference_outside_scope": _VERBOSE,
    "contract_privacy": _VERBOSE,
    "contract_extension": _VERBOSE,
    "contract_column_type_not_read": _VERBOSE,
    "contract_name_unknown": _VERBOSE,
    "contract_validator_finding": _VERBOSE,
    "contract_overlay_missing": "fluid validate contract.fluid.yaml --offline --env prod",
    "contract_overlay": "fluid validate contract.fluid.yaml --offline --env prod",
    "contract_workspace_unread": "fluid validate contract.fluid.yaml",
    "contract_check_failed": _VERBOSE,
    "contract_finding": "fluid validate contract.fluid.yaml --offline",
    # CLIError events that fluid validate also reports as findings
    "invalid_schema_version": "fluidVersion: {FLUID_VERSION}\n",
    "schema_not_available": "fluidVersion: {FLUID_VERSION}\n",
    "contract_version_unsupported": "fluidVersion: {FLUID_VERSION}\n",
    "contract_version_unknown": "fluidVersion: {FLUID_VERSION}\n",
    "contract_preview_replaced": "fluidVersion: {FLUID_VERSION}\n",
    "contract_tool_part_not_read": "fluid validate contract.fluid.yaml --offline",
    "contract_extension_not_read": "fluid validate contract.fluid.yaml --offline",
    "contract_extension_unread": "fluid validate contract.fluid.yaml --offline",
    "contract_inconsistent": "fluid validate contract.fluid.yaml --spec-only",
    "contract_advice": _VERBOSE,
    "contract_location_field_not_read": "fluid validate contract.fluid.yaml --offline",
    "contract_reader_option_not_read": "fluid validate contract.fluid.yaml --offline",
    "validation_error": _VERBOSE,
    "optional_dependency_missing": "fluid doctor",
    "contract_file_not_found": "fluid validate contract.fluid.yaml --offline",
    "contract_load_failed": "fluid validate contract.fluid.yaml --offline",
}


def _docs_url(event: str, topic: Optional[str]) -> str:
    """Build the docs URL for a catalogued event.

    An explicit ``topic`` points at a real doc section; otherwise the URL is a
    per-slug anchor on the canonical troubleshooting page.
    """
    return doc_url(topic)


def suggestions_for(event: str) -> List[str]:
    """Curated suggestions for ``event`` ([] when the event is not catalogued)."""
    entry = _GUIDANCE.get(event)
    return list(entry[0]) if entry else []


def docs_url_for(event: str) -> Optional[str]:
    """Docs URL for ``event`` (``None`` when the event is not catalogued)."""
    entry = _GUIDANCE.get(event)
    return _docs_url(event, entry[1]) if entry else None


def enrich(
    event: str,
    suggestions: Optional[List[str]],
    docs_url: Optional[str],
) -> Tuple[List[str], Optional[str]]:
    """Fill blank ``suggestions`` / ``docs_url`` from the catalog.

    Caller-provided values always win — only empty/absent fields are filled.
    Returns the (possibly enriched) ``(suggestions, docs_url)`` pair.
    """
    if not suggestions:
        suggestions = suggestions_for(event)
    if not docs_url:
        docs_url = docs_url_for(event)
    return list(suggestions or []), docs_url


def catalogued_events() -> List[str]:
    """All event keys with curated guidance (used by the catalog tests)."""
    return list(_GUIDANCE.keys())


def is_catalogued(event: str) -> bool:
    """Whether ``event`` has curated guidance."""
    return event in _GUIDANCE


def fix_for(event: str) -> str:
    """The suggestions for ``event`` as one instruction, each ending in a period."""
    return " ".join(s.rstrip(".") + "." for s in suggestions_for(event))


def _with_version(example: str) -> str:
    """``example`` with the newest stable schema version in it: one typed here goes stale."""
    if "{FLUID_VERSION}" not in example:
        return example
    from fluid_build.schema_manager import FluidSchemaManager  # loaded by validate already

    return example.replace("{FLUID_VERSION}", FluidSchemaManager.latest_bundled_version())


def example_for(event: str, pointer: Optional[str] = None) -> Optional[str]:
    """A minimal example of the fix for ``event``: YAML to write, or a command.

    For a JSON-Schema finding at ``pointer``, the example of the block it is in (a
    binding, a column, a build, ...): the event alone does not say which block it is.
    """
    example = _EXAMPLES.get(event)
    if pointer is not None and event.startswith("contract_schema_"):
        example = next((e for p, e in _BLOCK_EXAMPLES if re.match(p, pointer)), example)
    return None if example is None else _with_version(example)


def block_examples() -> List[str]:
    """The examples a JSON-Schema finding can get by its place (for the catalog tests)."""
    return [_with_version(example) for _pattern, example in _BLOCK_EXAMPLES]


def validation_events() -> List[str]:
    """The events ``fluid validate`` reports a contract finding under (its issues' codes)."""
    return list(_VALIDATION_GUIDANCE.keys())
