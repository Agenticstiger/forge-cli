# AGENTS.md — AI Agent Integration Guide

> How AI agents, LLMs, and copilots should interact with FLUID Forge and the data products it governs.

---

## What Is FLUID Forge?

FLUID Forge is a **contract-driven build system for declarative data products**. You write a single `contract.fluid.yaml` that declares your data product — transformations, schemas, quality rules, access policies, observability, and AI governance — and the CLI compiles it into validated, planned, executable deployments across any supported cloud.

One contract. Any provider. Full governance. Zero boilerplate.

### The 11-Stage Pipeline

Every contract is delivered through an 11-stage pipeline. Each stage is a hard gate: a non-zero exit halts the sequence. Stages 1 to 9 are structural (schema mutation + description + plan binding); stages 10 and 11 are publication + distribution.

```
┌──────────────── STRUCTURAL ─────────────────┐  ┌─ PUBLICATION ──┐
  1. bundle → 2. validate → 3. generate-artifacts  ↓               ↓
       ↓                                           10. publish
  4. validate-artifacts → 5. diff (drift gate)      ↓
       ↓                                           11. schedule-sync
  6. plan → 7. apply → 8. policy-apply → 9. verify     (Path A only)
└─────────────────────────────────────────────┘  └────────────────┘
```

| # | Command | What it does |
|---|---|---|
| 1 | `fluid bundle contract.fluid.yaml --format tgz` | Deterministic tgz + `MANIFEST.json` (SHA-256 merkle root). Root of trust for every downstream stage. |
| 2 | `fluid validate <bundle.tgz>` | Extension-routed: schema (JSON-Schema) + sqlglot (embedded SQL) + openapi-spec-validator (OpenAPI ports), then every contract-level check `fluid validate <contract>` runs, on the resolved contract (`cli/validate.py::_bundle_contract_rule_issues`; a note is an `info` row). A new check goes into `FluidSchemaManager.check_whole_contract`, `_run_contract_rules` or `_run_plugin_checks`: anywhere else it does not reach a bundle. `tests/test_bundle_validate_parity.py` reads the source of both paths and fails on a check call or a finding added to the file path alone. |
| 3 | `fluid generate artifacts <bundle.tgz>` | Fanout: ODCS + Bitol ODPS + Open Data Product Specification (each at its newest version unless `--odcs-version`, `--odps-bitol-version` or `--odps-lf-version` says another) + schedule DAGs + policy bindings. Writes a unified MANIFEST. (`--emit opds` accepted as a deprecated letter-swap alias of `--emit odps`.) |
| 4 | `fluid validate-artifacts dist/artifacts/` | Re-verifies SHA-256 + per-format schema validators. OPA `conftest` integration for policy tests. |
| 5 | `fluid diff --exit-on-drift --env <env>` | Compares live warehouse schema against contract and, for a cloud contract whose apply state is reachable (same workdir/`FLUID_STATE_BACKEND` as apply), refreshes that OpenTofu state: a resource changed outside the apply is drift, what the next apply will change is pending. Hard gate — no plan against an unknown baseline. |
| 6 | `fluid plan --out runtime/plan.json --html` | Emits `bundleDigest` + `planDigest` binding fields: integrity against accident, not authenticity (unkeyed SHA-256 that anyone who can write `plan.json` can recompute). `fluid apply` verifies both before any DDL. |
| 7 | `fluid apply --mode <mode> --env <env>` | Six apply modes: `dry-run`, `create-only`, `amend` (default), `amend-and-build`, `replace`, `replace-and-build`. Destructive modes (`replace*`) require `--allow-data-loss` outside dev. A seventh, `reconcile`, deploys nothing (below). |
| 8 | `fluid policy-apply dist/artifacts/policy/bindings.json --mode enforce` | Enforces IAM/GRANT bindings. Runs AFTER apply (GRANTs need target objects) + BEFORE verify. A `provider: lakekeeper` binding (an Iceberg table with `location.catalog: lakekeeper`) goes to Lakekeeper's management API (`policy/lakekeeper_apply.py`): it reads the table's direct grants, sends only the difference and owns `describe`/`select`/`modify` there, never ownership. The operator-only `FLUID_LAKEKEEPER_*` references sign it in, and `FLUID_LAKEKEEPER_NAMESPACE_ALLOWLIST` (`<warehouse>/<namespace prefix>`, unset allows none) bounds which tables it may change. `--mode check` reads only. |
| 9 | `fluid verify --strict --env <env>` | Post-apply reconciliation. Catches silent DDL coercions (`TIMESTAMP_NTZ→LTZ`, length truncations, constraint drops). |
| 10 | `fluid publish --target <name> [--target <name>]... --env <env>` | Multi-target catalog publisher: `command-center`, `datamesh-manager`, `datahub`, `marketplace`, etc. `--target` is repeatable; accepts `NAME:endpoint` override. There is no default target: with neither `--target` nor `--catalog` it exits 1 and lists the targets. With `FLUID_COMMAND_CENTER_ENABLED` off a Command Center target is refused before any request, and a Command Center publish with no credential fails before the health check. `--env` loads the overlay as `apply --env` does. Command Center: `is_public` only for a contract classified `public`; after each write whose contract changed, `POST /api/v1/contracts/sync` records the version with git provenance (`GIT_COMMIT`/`GIT_URL`/`GIT_BRANCH`, else the repo); `--dry-run --format json` prints the request bodies and derived lineage edges without a network call; a set-but-blank `FLUID_CC_ORG_ID` fails (`cc_organization_id_blank`). |
| 11 | `fluid schedule-sync --scheduler <name>` | Path-A DAG push to MWAA / Composer / Astronomer / Prefect / Dagster / self-hosted Airflow. Path-B schedules (EventBridge / Snowflake Tasks / MWAA) are applied in stage 7 via `SchedulePlanner`. |

### Apply Mode Matrix

| Mode | DDL | DML | Existing data |
|---|---|---|---|
| `dry-run` | render only | — | untouched |
| `create-only` | `CREATE IF NOT EXISTS` + fail-if-exists | — | untouched |
| `amend` (default) | `ALTER ADD COLUMN IF NOT EXISTS`; views `CREATE OR REPLACE` | — | preserved; new cols NULL |
| `amend-and-build` | same as `amend` | `dbt run` + `dbt test` | preserved; transforms refreshed |
| `replace` | `CREATE OR REPLACE TABLE` | — | **dropped**; no backup |
| `replace-and-build` | same as `replace` | `dbt run --full-refresh` | **dropped**; rebuilt |

`--mode reconcile [--build-id <stream>]` runs no `tofu`, no DDL and no build, and refuses a `plan.json`: it keeps the contract's always-on Spark streams running with the config the last apply deployed (the job config it uploaded, and the config hash its runs carry). A stream that died starts again on its checkpoint within `execution.retries.maxAttempts` restarts per rolling hour (5 by default, at most 10); drift, a spent budget or nothing deployed starts nothing and exits 1; a run cancelled through the runtime is left stopped. A keepalive (a scheduler task every few minutes, with `--build-id <stream>`) keeps a stream up; `fluid generate schedule` renders one as an Airflow DAG for a stream that declares `execution.retries`. A plain `fluid apply` restarts a dead stream under the same budget. EMR Serverless and EMR on EKS retry failed runs themselves, so forge never restarts a FAILED run there; Glue's job is emitted with MaxRetries 0, so forge restarts Glue streams as it does EMR on EC2 and local ones. Code: `build_runners/spark/_reconcile.py`, `cli/_spark_apply.py::reconcile_only`.

`--allow-data-loss` is required for `replace*` in every environment: the gate would let an empty target in `dev` pass, but the apply does not count the target's rows. `--no-verify-plan-binding` is an emergency DR waiver for plan-binding checks (logged at WARNING level so audit trails catch it).

The `replace` rows describe what the native planners plan. No apply runs those plans today (the native apply of aws, gcp and snowflake is retired, and `local` takes no snapshot), so no backup is made and `fluid rollback` restores only what an earlier release recorded. On the OpenTofu engine (aws, gcp, snowflake, confluent) `replace` emits the same module as `amend` and adds the data-loss gate; a table is replaced only where `tofu` plans it, and on GCP its row access policies and table grants are recreated with it (`replace_triggered_by`). A BigQuery table is never recreated to replace its rows: the planner's replace and `fluid rollback` run a `WRITE_TRUNCATE_DATA` query job into the existing table (a `CREATE OR REPLACE TABLE` drops its row access policies and policy tags), and the pre-replace backup is a `CREATE SNAPSHOT TABLE … CLONE`. dbt's `table` materialisation still recreates a governed table (known gap; `docs/governance-parity.md`). See `docs/apply.md`.

On Databricks a dbt build with `execution.runtime.platform: databricks` runs as the job `fluid apply` provisions. `amend-and-build` and `replace-and-build` start a run of the job this apply's OpenTofu state holds (found by its `fluid_product` / `fluid_build` tags), wait for it, and fail with the task's error and the end of dbt's output; `replace-and-build` adds `--full-refresh` for that run only. The job's settings, schedule and pause state are never written; `amend` and `create-only` only provision it, and a continuous job is never started. The wait is capped by `FLUID_DATABRICKS_RUN_TIMEOUT_SECONDS` (an hour, or the job's own limits plus 15 minutes); at the cap, on Ctrl-C and on SIGTERM or SIGHUP (unless ignored, as under `nohup`) the run is cancelled, while a run that cannot be read five times in a row is left alone. To build an estate in lineage order, provision every product in parallel with `--mode amend`, then run `--mode amend-and-build` level by level; the second apply plans no change. Code: `build_runners/_databricks_job_run.py`. An apply whose state does not hold the job or the owner alert (a new checkout, a rebuilt CI agent) looks for both in the workspace by their names before it plans (`iac/providers/databricks_lost_state.py`, which `fluid verify` reads the lists through): one that this run's identity made is imported; several, one that only another identity made, a job without this product's and build's tags, or an alert whose summary names another product stop the run before it changes anything; an apply that has its state looks for nothing. After every apply, each file under `<test path>/fluid_dq/` of the uploaded project that the contract does not write is deleted, since `dbt build` runs every one.

The job also runs the contract's DQ rules (`exposes[].contract.dq.rules` of each expose the build writes) as dbt tests: one singular test per check, `<test path>/fluid_dq/<model>/<rule id>.sql`, uploaded beside the project, so `dbt build` runs each after its model and a failing `error`/`critical` rule fails the run; the run report prints each rule's result. `util/dq_checks.py` reads the rules once for every engine (`read_rules` → `DqCheck` / `DqRefusal`), a `valid_values` rule's allowed values through `quality_engine.value_domain` as `fluid test` reads them; `iac/providers/databricks_dbt_tests.py` renders them. A rule no test can run, a Git source with rules, a missing model or source, a test name the project uses, and a selection that skips the model are refused at `fluid validate`, `fluid generate iac` and `fluid apply`. `fluid plan` refuses them as well (it builds the module apply would, in memory) but its plan lists no tests.

A build with `engine: lakeflow` (schema 0.7.7) is a Lakeflow Declarative Pipeline: `pattern: embedded-logic`, `properties.sql` the dataset's SELECT. `iac/providers/databricks_lakeflow.py` writes the pipeline's source (a materialized view with the expose's columns and comments, one `CONSTRAINT <rule id> EXPECT` per row-level rule: info/warn `EXPECT`, error `DROP ROW`, critical `FAIL UPDATE`; one private check view per uniqueness, freshness or `labels.references` rule) and emits one serverless `databricks_pipeline` per build, its source as a workspace file. Rules are read by the shared `util/dq_checks.py::read_rules`. The pipeline owns its table: `databricks.py` emits no `databricks_sql_table` for it, grants its readers `SELECT` on the schema, and refuses masks, row filters, write grants, partitions, expire, another writer and a shared schema; Unity Catalog keys, data quality monitors, metric views and the Genie space leave a pipeline's table out: they are set up at or right after `tofu apply`, before the pipeline's first update creates the table (`databricks.py::_tables_before_build`; `fluid validate` warns). `--mode amend-and-build` starts an update of the pipeline the applied state holds (by its `fluid_product` / `fluid_build` tags), waits, prints the event log's per-rule counts and sets the table's tags (`build_runners/_databricks_pipeline_run.py`). Pins: `tests/iac/test_iac_databricks_lakeflow.py`, `tests/build_runners/test_databricks_pipeline_run.py`.

A Databricks expose that asks for data quality monitoring (an SLO, a freshness or completeness block or rule), in a contract with `metadata.owner.email`, gets one `databricks_alert_v2` that emails the owner when the table's latest verdict in `system.data_quality_monitoring.table_results` is `Unhealthy` (`iac/providers/databricks_alerts.py`). Every name forge-cli gives a Databricks object is built in `iac/providers/databricks_names.py`, and carries what the object serves, so one product deployed to two schemas of one workspace gets two of each: the alert is `fluid <catalog>.<schema>.<table> data quality`, a dbt job or a Lakeflow pipeline `fluid <product> <build> (<target>)` (its schema, or its table), and the upload folder `/.fluid/<product>/<target>/<build>` below the applying identity's home (the target is the job's catalog.schema, the pipeline's catalog.schema.table), each part with its digest. The state of an apply is per product id, so deployments that live side by side keep one workdir each (`--workspace-dir`). `fluid test --results-alert` keeps its alert as `fluid <product>: failed checks (<results table>)`, and renames one an earlier release made under the product's name in the same folder, in place, on its next run. An older forge-cli named all of them after the product alone; the next apply renames the alert, the job and the pipeline in place and replaces the upload folders (a path is ForceNew; no table data, so the data-loss gate does not count it). Recipients come from `metadata.owner.email` only: an `observability.onBreach[]` entry that emails the owner is mapped, any other is refused. A dbt job with no `execution.notifications` emails the owner on failure. The alert runs as the apply identity; forge-cli never grants on `system`, so the apply notice gives the GRANT an admin runs. `fluid verify` checks it as the `owner_alerts` dimension: missing, duplicate, paused, another recipient, unable to evaluate, or another query, source column, comparison, threshold, aggregation or schedule than the apply sets fail; in breach, a part the workspace does not serve or another SQL warehouse warn. An alert someone moved to the workspace trash is still read as present by the provider (1.140.0 through 1.146.0), which cannot change or delete it there: before each plan, `fluid apply` and `fluid plan --tofu` read the alerts in the state (the optional plugin capability `trashed_in_state`, `databricks_alerts.trashed_in_state`) and `tofu state rm` a trashed one (`_apply_opentofu_engine._drop_trashed`), so the plan creates it again; a dry run only says so and writes no state. Pins: `tests/iac/test_iac_databricks_alerts.py`, `tests/iac/test_iac_databricks_alerts_fake_e2e.py`, `tests/iac/test_iac_databricks_trashed_alerts.py`, `tests/cli/test_verify_databricks_alerts.py`.

`fluid apply <release dir> --env <env>` applies from a sealed release (`fluid ship --release-dir`: a directory with `release.json`) in a working folder that holds no checkout. In this order, each stage refusing before the next writes anything: the combinations with `--bundle` and `--no-verify-plan-binding` and a Python without `tarfile.data_filter` (`apply_release_input_conflict`, `apply_release_python_too_old`); with `--require-signed`, the signature of `release.json` verifies for the signer named (`cli/_release_signature.py`: `release.json` and its `release.json.sigstore.json` are each read once, without following a link, and cosign checks a private copy, as an argument list and never a shell; a missing or unreadable signature is `apply_release_unsigned`, one that does not verify `apply_release_signature_invalid`, no answer from cosign `apply_release_signature_undecided` (exit 2); the signer is a key (`--verify-key`) or a keyless identity and issuer together, each exact or an expression, and never one of the two alone, `apply_require_signed_signer`; the flags are refused on a plan or a bundle, `apply_require_signed_input`), before anything else of the release is read; `verify_release` must say intact (`apply_release_not_intact`, exit 1, or 2 when undecided); its recomputed identity digest must be the one `--expect-release-digest` or `FLUID_EXPECT_RELEASE_DIGEST` names (the flag wins; `--require-signed` needs one and it is compared without it too, where it names the plan, the bundle and the environment and only a signature covers every byte of `release.json`; missing with `--require-signed`, empty or malformed is `apply_expect_release_digest`, exit 2; another release is `apply_release_unexpected`, exit 1, and the message leaves out the digest it found so that nobody copies it into the flag; on an input that is no release folder it is refused, never ignored, `apply_expect_release_digest_input`, exit 2); the release's environment must be `--env` (`apply_release_env_mismatch`; another Forge version only warns); `release.json`, `plan.json` and `bundle.tgz` are each read once (`_apply_release._read_sealed`), each the sha256 the verification hashed, with the identity digest recomputed from the identity read and the plan and bundle the bytes it pins, and nothing opens the release folder again; every build of the plan's contract must be a kind that may run from a release, an allow list in `build_runners/_release_kinds.py` (inline SQL on the local engine, and dbt with its project packed in the bundle; an unknown kind is refused with its engine named, `apply_release_build_kind_not_supported`); the plan's mode must be the mode asked for (`apply_plan_mode_mismatch`); every bundle member passes `cli/_apply_release_archive.py::scan` (regular files and folders only, names under `MANIFEST.json`, `contract.resolved.*` and `sources/dbt/`, so a bundle with `sources/sql/` or `sources/openapi/` fragments is refused, no duplicate or lookalike names, at most as many members as `fluid bundle` writes, one constant `bundle.MAX_BUNDLE_MEMBERS`, 64 MiB a file, 256 MiB in all). `--dry-run` and `--mode dry-run` stop here, with the plan's digests and the bundle's environment checked on the bytes: nothing is unpacked or written. Otherwise the bundle is unpacked with `tarfile`'s `data` filter and no fallback into `<workspace>/.fluid/release/<manifest digest>/` (`cli/_apply_release_tree.py::place`: a partial folder, removed on any failure and on SIGTERM (exit 143), and those of dead runs removed by the next run only when nothing in them was written for 15 minutes (a pid means nothing in another container); a folder removed under a run is a refusal that says to run again; then one rename; an existing folder reused only when it is the same files, dbt's `target` and `logs` aside; `.fluid`, `.fluid/release` and a reused folder must not be links, must be the user's own and not group or other writable, and nothing inside may be a link or a file with a second name (dbt writes through one), and a project whose `dbt_project.yml` moves `target-path` or `log-path` is refused on reuse with that said; two builds whose dbt folders differ only by case or Unicode form are refused; `apply_release_archive_refused`); the plan's digests and the bundle's environment are checked on the bytes before anything is unpacked, and each dbt project against the packed files in the working folder before it is renamed, so a refusal leaves no `.fluid/release/<digest>` and no `runtime/`. The run then reads the verified copies of `plan.json` and `bundle.tgz` kept there, read again against the verified bytes right before (`_apply_release_tree.repin`, the plan parsed from those bytes), and `_contract_loader.note_applied_release` makes every source contract the workspace root (so outputs, `runtime/` and `.fluid/` stay in the working folder, which a container must mount) and every dbt project the unpacked one (`resolve_dbt_project_path`); a path the plan records is never read. A dbt build whose DuckDB file is not named in the contract keeps it in the unpacked project (`target/dev.duckdb`), so each release folder holds its own database, which a second run of the same release keeps (`dbt` runs with `--no-partial-parse` and, before it starts, only its derived files `partial_parse.msgpack`, `manifest.json`, `semantic_manifest.json`, `compiled/` and `run/` are removed from `target/`, never following a link: `build_runners/dbt/_derived.py`): the kept `target/dev.duckdb` is the user's own state, and its contents, persisted macros included, can change what models compute; apply prints "this release's dbt DuckDB file lives in the release folder; name a path in the contract to keep it across releases". Trust: a release's dbt project code runs unsandboxed (a model hook can write anywhere the user can), inline SQL is sandboxed, and `verify-release` proves a release is self-consistent, not who made it (anyone can re-seal a changed plan and bundle as intact without a key), so apply releases only from a source you trust, or sign it: `fluid ship --release-dir DIR --sign [--sign-key REF]` signs `release.json` with cosign into `release.json.sigstore.json` beside it, before the folder is renamed into place (a signing failure publishes nothing), and `fluid apply DIR --require-signed` requires that signature. One signature covers the plan, the bundle and the identity, because `release.json` pins each by digest, and the digests are still checked against the signed file afterwards (a release.json replaced between the two reads is `apply_release_signature_changed`). The signature file is not listed in `release.json`, which it signs, and `--release-to` does not upload it, so `--sign` with `--release-to` is refused before any stage runs (a published release would be unsigned). What a signature publishes: signing with a key (`--sign-key`) writes to no transparency log and asks no timestamp authority, because `_signing.sign_blob` gives cosign 3 a signing config that names no service (cosign 2: `--tlog-upload=false`), and `verify_blob` checks a key with `--insecure-ignore-tlog`, so a keyed run asks no Sigstore service; this is the one default of every key-mode signature (`--sign-key` of `fluid ship`, `fluid bundle`, `fluid runs receipt record` and `fluid runs deploy`). Keyless signing uses the public Sigstore, which records the signer's identity and the digest of `release.json` for good; `--signing-config FILE` (ship) and `--trusted-root FILE` (apply) name a Sigstore of your own. A keyless signer needs the identity and the issuer together; an expression that matches any text (`.*`) is refused, and one should be anchored with `^` and `$`. A cosign that cannot reach its trust material is undecided (exit 2), not invalid. `--require-signed` has no exemption by environment: an unsigned release is refused for every `--env`. Without the flags nothing changes. A signature proves who signed this `release.json`, not which release was meant: an older release the same signer signed verifies too, so `--require-signed` needs the digest `fluid ship` printed (never one read from the folder that is applied), and it proves nothing about files `release.json` does not pin. Sign and verify with the same cosign major version. Tests: `tests/cli/test_apply_release_*.py`, `tests/build_runners/test_release_kinds.py`, `tests/build_runners/test_dbt_release_parse_artefacts.py`.

### Plan-Binding (Terraform-Style "Apply Consumes Exact Plan")

Stage 6 `fluid plan` emits two cryptographic fields in `plan.json`:
- `bundleDigest` — SHA-256 merkle root of the input bundle's MANIFEST. When input is a `.tgz` this pins the exact bundle.
- `planDigest`: SHA-256 over the plan body (digest fields masked), taken over text in Unicode NFC. A plan with other text also carries `textDigest`, the digest of its text as written, under `planDigest`, so the two together cover the text as written. `checked_plan_digest` (`plan_digest.py`) is the one check, and every command that accepts or reports a plan digest calls it (`fluid apply` on both engines and from a release, `fluid runs verify-release`, sealing and the journal of `fluid ship`; `--no-verify-plan-binding` waives it for a plan, never for a release); when the text is not covered the kind is `plan-text-unbound`. Two keys that canonical JSON writes alike are refused (`CollidingKeysError`). A contract digest (`compute_contract_digest`) is one value over the text as written, and refuses only two keys that become one text (`1` and `"1"`). `planDigest` catches an accidental edit or a stale plan between stages 6 and 7. It is unkeyed, so it is integrity against accident, not authenticity: it does not show who made the plan, and a deliberate change can recompute it.
- `contentDigest`: SHA-256 over the plan body as `planDigest` takes it, but without `contract_metadata.source_path` and `source_contract` (absolute paths) and `textDigest`, and over the text as written. The same contract planned in two checkouts, by the same version with the same options and environment, has one value (`compute_content_digest`), so it is the digest to compare between checkouts and runners; not for `--tofu` plans, nor a plan of a contract file with one of its bundle. It stands under `planDigest` and binds nothing itself; `checked_plan_digest` checks it when the plan has one. What is left out is part of the format: a version that leaves out another field refuses the plans of one that does not, and the other way round. Write a new absolute path only into those two fields, or not into the plan. Should another place ever have to stay out, it gets a second field beside this one, and `contentDigest` keeps its rule.
- `dbtProjects`: the files dbt reads in each dbt build's project (`{build id: {"digest", "files"}}`), under `planDigest`. From a bundle it is the bundle's copy; from a contract file `fluid plan` reads the checkout (`collect_plan_projects`) and does not fail over a project it cannot bind (it records `{"unbound": why}` and warns), except for a dbt build that runs as a Databricks job from a local `repository`: the plan reads that project as the upload does, so a missing project, a symbolic link, an unreadable file or a project over the upload's limits fails the plan (exit 1, `unsupported_binding`), as apply would there. `fluid apply plan.json` checks the checkout against it before anything runs, and the dbt runner and the Databricks upload re-check.

Stage 7 `fluid apply` re-verifies both before any DDL **or build**, on both engine paths, then checks the plan was generated for the requested `--mode` (so `fluid plan --mode X` must match `fluid apply --mode X`). Mismatch → hard-fail with stable events:
- `apply_plan_digest_bundle_mismatch` — bundle was swapped after plan ran
- `apply_plan_digest_plan_tamper` — plan body edited since stage 6
- `apply_plan_digest_dbt_project_{unbound,missing,changed}`: a dbt build's project is not bound by the plan, is not where the build runs it, or differs from the files `fluid plan` recorded
- `apply_plan_mode_mismatch` — plan generated for a different mode
- `apply_build_id_requires_build_mode` — `--build-id` with a mode that runs no build

Generated pipelines therefore compute ONE effective mode for stages 6 and 7: `APPLY_MODE` (default `amend`), or `amend-and-build` when `APPLY_BUILD_ID` is set, passed as `fluid plan --mode` and `fluid apply --mode` alike (`_APPLY_EFFECTIVE_MODE_SH` in `pipeline_systems/_base.py`; the Jenkins template mirrors it).

### Environment and anchoring across stages

- `fluid bundle --env <env>` freezes the overlay-applied contract and records `source: {contract, env, overlay}` in `MANIFEST.json`, plus `overlayWarnings` when the merge raised a warning `--strict` fails on (outside the merkle root; `contract` is relative to the bundle's directory and is only trusted when, with the recorded env's overlay applied, it declares the bundled contract's `id`, so an overlay may rename the product). Every later stage given `--env` on a bundle refuses a different env with `bundle_env_mismatch` (a bundle built without `--env` is accepted for `--env dev` when no dev overlay exists); `fluid validate` reports it as a `BUNDLE-ENV-MISMATCH` finding, and each recorded overlay warning as an `OVERLAY-WARNING` one. `fluid generate artifacts` takes `--env` too, and on a raw contract materialises it with the same code as `fluid bundle --env`.
- A relative `exposes[].binding.location.path` resolves against the SOURCE contract's directory in every writer and reader (build runners, the local provider, `fluid verify`), whatever directory the command runs from. For a bundle or a bundle-made plan that is the contract the MANIFEST records (`plan.json` carries it as `contract_metadata.source_contract`).
- A local Iceberg expose (`platform: local` or unset, `format: iceberg`) is landed as Parquet and then published into `<location.database>.<location.table>` through an Iceberg REST catalogue (`catalog` rest, lakekeeper, polaris or unity; the `[iceberg]` extra), one snapshot per run: `providers/local/iceberg_publish.py` decides, `iceberg_writer()` is the one writer seam, and `local_refusal` is the one text every place that refuses says (`local_iceberg_unsupported`). Each catalogue is asked before any action runs. No catalogue credential is sent, only storage settings are taken from the catalogue server, and a Spark or streaming-sink build keeps writing its own table.
- `--env` naming no overlay logs a WARNING (`overlay_not_found`, listing the overlays that exist); `dev` with none is the base contract (INFO).
- `fluid apply --state-backend` defaults from `FLUID_STATE_BACKEND`; an explicit empty `--state-backend ""` forces local state. A `FLUID_STATE_BACKEND` that names only a bucket (`s3://bucket`, `gcs://bucket`) keys every contract's state apart (S3 key `fluid/<id>/terraform.tfstate`, GCS prefix `fluid/<id>`, the id exactly as written), packaging block or not, because one CI job applies every product with it. Not `safe_ident(id)`: it folds `.` and `-` into `_`, so distinct valid ids would share a state; an id outside the FLUID identifier grammar is refused (`apply_state_backend_invalid`). Without `--env` the flag keeps its old default: `fluid/<safe_ident(id)>/terraform.tfstate` for a contract with a `packaging` block, the shared `fluid/terraform.tfstate` otherwise (with `--env` the latter takes the variable's key; see "OpenTofu state per environment"). A key or prefix in either one is used as given. The apply output's `state:` line prints the resolved object (`remote: s3://bucket/key (from FLUID_STATE_BACKEND)`), and given back as `--state-backend` that value selects the same state. A bucket name outside `[A-Za-z0-9._-]` is refused without being echoed. Generated pipelines never pass `--state-backend` (a test holds them to it), so the variable's per-contract keys apply. State on an S3-compatible store (MinIO, Ceph, SeaweedFS) works with the store named in the operator's `AWS_ENDPOINT_URL_S3` (else `AWS_ENDPOINT_URL`; any other `AWS_ENDPOINT_URL_<SERVICE>` is not read, `AWS_IGNORE_CONFIGURED_ENDPOINT_URLS=true` turns it off, an AWS host is no custom store): `runner.tofu_init` then adds `-backend-config` flags for `use_path_style`, the three `skip_*` checks OpenTofu has no environment variable for, and a default region when nothing names one (every custom endpoint is addressed by path), so the emitted module and the `parse_backend` block do not change (`iac/s3_endpoint.py`). A URL with credentials, a query or a fragment, or a scheme other than http(s), is refused without being shown, and `http` to a host that is not loopback warns. The workdir records the endpoint its state was initialised at (`s3-endpoint.json`): the same endpoint with a changed switch set reconfigures, never together with `-force-copy`; another endpoint under the same bucket and key is refused (tofu would read an empty state and plan everything as new); a workdir with no record adopts what is set. The AWS provider reads the same variable, so resources on real AWS S3 beside state on such a store need another route.

### Install-Mode (Generated Jenkinsfiles)

`fluid generate ci --system jenkins --install-mode {pypi,dev-source}` picks how the GENERATED Jenkinsfile installs fluid at build time:

- **`pypi`** (default, production) — stage 0 creates `$WORKSPACE/.fluid-venv` (`python3 -m venv`; PEP 668 agents refuse a bare `pip install`), installs `FLUID_PACKAGE_SPEC` into it with `"$FLUID_VENV/bin/python" -m pip`, and every stage runs `fluid` from it (`FLUID_VENV` and `PATH` in the pipeline's `environment {}`; stage 0 fails if `PATH` does not find that `fluid` first). Exposes 4 build-time Jenkins params so operators swap TestPyPI / private mirror / another version from the "Build with Parameters" dialog, each passed to pip as ONE argument (`--index-url=<value>`, `--` before the spec):
  - `FLUID_PACKAGE_SPEC` (default: the forge-cli that generated the file with the extras the contract's bindings need across its base and every overlay, e.g. `data-product-forge[aws,gcp,local]==X.Y.Z`; `fluid generate ci --fluid-package-spec` sets another)
  - `FLUID_PIP_INDEX_URL` (e.g. `https://test.pypi.org/simple/`)
  - `FLUID_PIP_EXTRA_INDEX_URL` (fallback for transitive deps)
  - `FLUID_ALLOW_PRERELEASE` (pip `--pre` for alpha/rc releases)
- **`dev-source`** (lab/contributor) — sets `PYTHONPATH=/forge-cli-src` so imports resolve LIVE from a bind-mounted forge-cli checkout. Fails LOUD with the exact docker-compose line to add if the mount is missing — no silent fallback to PyPI.

### The generated Jenkinsfile

- **Contract and workdir.** Generated from the repository root, `CONTRACT` defaults to the path given and the stages run at the checkout root; generated from the contract's directory (as `make pipelines` does), every `sh` starts `cd "<that directory>" && set -eu` and `CONTRACT` defaults to the file name. A contract outside the current directory is named from its repository root.
- **One table of parameters.** Every `parameters {}` default is also the fallback every shell read of that parameter uses (`${NAME:-default}`, or `${NAME-default}` where blank is meaningful: `APPLY_BUILD_ID`, `SCHEDULER*`, the index URLs), because Jenkins runs a job's first build, and its first after a restart re-seeded the job from job-dsl/JCasC, with no parameters exported. Stage toggles' `when {}` fall back the same way.
- **The chain.** Stage 1 `fluid bundle --env`; stages 2, 3, 5, 6 and 9 read `runtime/bundle.tgz`; stage 6 plans for `APPLY_MODE`, stage 7 applies `runtime/plan.json --bundle runtime/bundle.tgz` in that mode (never rewritten), with `--build-id` only when the mode is `*-and-build`. A `dry-run` build writes nothing: after a dry-run apply stage 8 checks the bindings instead of enforcing them, and stages 9, 10 and 11 are skipped. Stage 10 is `fluid publish <contract> --env <env> --format json --target=<each of PUBLISH_TARGETS>` (a word carrying an endpoint, `name:https://...`, is refused: the agent's catalog credential would go to it), its document archived as `runtime/publish-report.json`. The workspace is removed with the core `deleteDir()` in `post { cleanup }`.
- **Generator defaults** (safe unless given): `--fluid-env-default` (dev; the FLUID_ENV parameter's default and every stage's `${FLUID_ENV:-<env>}` fallback, so a build with no parameters, or one an upstream trigger starts with the defaults, runs in that env; refused unless both `fluid generate artifacts --env` and `fluid publish --env` accept it, by the CLI and by a `PipelineConfig` built directly alike), `--apply-mode-default` (dry-run), `APPLY_BUILD_ID` = the contract's build when it has exactly one, `--publish-stage-default`, `--default-publish-target` (the parameter's default too), `--schedule-sync-default`, `--scheduler-default`, `--scheduler-destination-default` (the shared DAG root, absolute or a URL; stage 11 passes `--delete-scope product`), `--diff-last-applied` (stage 5 gets `--last-applied` from the plan the last successful build applied for the same env, via the copyartifact plugin: `copyArtifacts` from `lastSuccessful()` and `copyArtifactPermission` for the job itself; off by default so the file needs only `workflow-aggregator` and `git`). The banner and the `fluid generate ci` output list the plugins.
- **It compiles on Jenkins, and CI proves it.** The approval is `milestone(ordinal: 1, ...)`, `input`, `milestone(ordinal: 2, ...)` (the pipeline-milestone-step plugin's own idiom: a named milestone needs its `ordinal`; the file sets `disableConcurrentBuilds()`, so builds queue and the milestones order nothing unless the job allows concurrent builds, when the build that passes the second aborts every older build still waiting). The header lists the plugins and says which ones `workflow-aggregator` and `git` do not bring (`JenkinsTemplate.required_plugins`). `tests/integration/test_jenkins_declarative_linter_live.py` posts every shape in `tests/forge/core/pipeline_systems/jenkins_shapes.py` to a throwaway Jenkins' declarative linter (the `jenkins-declarative-linter` job of `integration-emulated-heavy.yml`: image by digest, plugins pinned in `tests/integration/jenkins/`); add a shape there when the generator gains a new branch.

---

## For AI Coding Agents (Copilot, Cursor, Cline, Kiro, Claude Code, etc.)

> **Quick start for any agentic IDE.** Run `fluid scaffold-ide --target {kiro|cursor|claude-code|cline|generic}` in your data-product repo. It installs the FLUID Agent Skills (`fluid_build/agent_skills/skills/`), a short always-loaded index, hooks, and MCP server config for your IDE so its agent can drive `fluid` natively. The same skills install as a Claude Code plugin (`/plugin install fluid@forge-cli` after `/plugin marketplace add Agenticstiger/forge-cli`) or with `npx skills add Agenticstiger/forge-cli`. Their reference sheets are generated (`python scripts/gen_agent_skill_references.py`; `tests/agent_skills` fails on drift), and `tests/agent_evals/` measures them against no skills and `fluid forge` AI mode, on Claude Code and Codex (opt-in, marker `agent_eval`). See [AGENT_IDE.md](AGENT_IDE.md) for the full walkthrough.

### Project Structure

```
forge-cli/
├── fluid_build/              # Python package — the CLI
│   ├── cli/                  # Command implementations (argparse-based)
│   │   ├── bundle.py         # Stage 1 — deterministic tgz + MANIFEST
│   │   ├── validate.py       # Stage 2 — extension-routed validators
│   │   ├── generate_artifacts.py  # Stage 3 — ODCS/ODPS/schedule/policy fanout
│   │   ├── validate_artifacts.py  # Stage 4 — SHA-256 re-verify + per-format validators
│   │   ├── diff.py           # Stage 5 — drift gate
│   │   ├── plan.py           # Stage 6 — emits bundleDigest + planDigest
│   │   ├── apply.py          # Stage 7 — 6-mode matrix + plan-binding verification
│   │   ├── policy_apply.py   # Stage 8 — IAM/GRANT enforcement
│   │   ├── verify.py         # Stage 9 — post-apply reconciliation
│   │   ├── publish.py        # Stage 10 — multi-target catalog publisher
│   │   └── schedule_sync.py  # Stage 11 — Path-A DAG push (Phase 7-rest)
│   ├── providers/            # Provider plugins: local, gcp, aws, snowflake, odps, odcs
│   │   ├── aws/plan/schedule.py    # SchedulePlanner — Path-B (EventBridge/MWAA) via stage 6
│   ├── build_runners/        # dbt + python script runners (extracted from legacy cli/execute.py)
│   ├── forge/                # AI-assisted project creation engine
│   │   └── core/
│   │       ├── bundle.py     # Phase 2 — tgz builder + MANIFEST + fragment extraction
│   │       ├── plan_digest.py    # Phase 6B — bundleDigest + planDigest helpers
│   │       ├── apply_modes.py    # Phase 6A — 6-mode enum + data-loss gate
│   │       └── pipeline_templates.py  # 7-system CI generator (Jenkins 11-stage + install-mode)
│   ├── policy/               # Policy compiler, agent policy, sovereignty
│   ├── blueprints/           # Enterprise blueprint registry
│   ├── credentials/          # Credential resolution (keyring, dotenv, encrypted)
│   ├── schemas/              # FLUID JSON Schema versions (0.7.1, 0.7.2, 0.7.3, 0.7.4 latest)
│   ├── templates/            # Init templates (hello-world, customer-360, etc.)
│   └── tools/                # Diagnostic utilities
├── tests/                    # Pytest suite — unit, integration, provider-specific
├── scripts/                  # Smoke scripts — smoke_phase_6b.py, smoke_a1.py
├── examples/                 # Progressive learning examples (01-hello-world → customer360)
├── docs/                     # Documentation site source
├── pyproject.toml            # Package metadata, dependencies, tool configs
├── Makefile                  # Developer ergonomics — `make setup`, `make test`, `make build`
└── AGENTS.md                 # This file
```

### Key Entry Points

| What | Where |
|------|-------|
| CLI entrypoint | `fluid_build/cli/__init__.py` → `main()` |
| Command implementations | `fluid_build/cli/*.py` (one per 11-stage step, plus supporting commands) |
| Provider plugins (planning) | `fluid_build/providers/{local,gcp,aws,snowflake,odps,odcs}/` — `plan()` emits abstract actions |
| **IaC emitter (apply)** | `fluid_build/iac/` — modular OpenTofu plugin registry. `cli/_apply_opentofu_engine.py` compiles the contract to `main.tf.json` and shells `tofu` for cloud providers. `cli/generate_iac.py` is `fluid generate iac` for review-only emit. One plugin per cloud at `iac/providers/{aws,gcp,snowflake}.py` (dbt-adapter pattern). |
| Path-B schedulers | `fluid_build/providers/aws/plan/schedule.py` (EventBridge/MWAA/Lambda/Step-Functions via stage 6 `SchedulePlanner`) |
| Airflow DAGs | `fluid_build/schedulers/airflow/` is the one renderer. `render_dag()` (`__init__.py`, operators in `_operators.py`) renders a contract's `orchestration` section for gcp/aws/snowflake; `fluid_apply.py` renders each build as one `fluid apply --mode amend-and-build --build-id` task, a forge Spark build included (its build phase starts the run and waits; a stream that is not `availableNow` gets no DAG). Builds that `builds[].dependencies` link share one DAG (`scheduled_dags()`: the graph and the schedule; `render_build_task()`: the one function that writes a build's node), on the one trigger they declare: a cron, `trigger.datasets` (`dataset`), or both (`schedule_and_dataset`). Every task declares its build's exposes as Airflow asset `outlets`: each expose's logical asset `x-fluid://<productId>/<exposeId>`, `/<env>` last for the DAGs of a `--env`, the env of `dag_id_for` (`_assets.logical_asset_uri`, whatever its binding; a `{productId, exposeId}` dataset of any product resolves to it, so a producer and its consumers are generated with the same `--env`) and, where the binding names one, its storage asset, named as Airflow's providers name the storage (`_assets.py`); the table pool reads the storage outlets only, and the check for DAGs that start each other reads both (`BuildTask.declared_outlets`). `.github/workflows/airflow-dag-load.yml` loads the generated DAGs in Airflow 2.6, 2.11 and 3.x. `--task-kind container|kubernetes` (flags of `fluid generate schedule` and `fluid generate artifacts`, read by `_container.py`) makes each task a DockerOperator or KubernetesPodOperator that runs the same `fluid apply` in an image named by digest: names only, values read at run time or from a Secret, `render_build_task(runner=...)` the one switch. Only the kind, the image and the release may also come from a build's `execution.orchestration.airflow.taskRunner` (or an overlay): `task_plan_from_args` resolves one runner per build, a flag beats the contract, `--task-kind bash` turns it off, the cluster fields stay flags, a DAG file holds one image, and an image the contract names must match the operator's `FLUID_SCHEDULE_IMAGE_ALLOWLIST` (`_image_policy.py`, whole-component match, an entry without a registry host such as `acme/tool` names `docker.io/acme/tool` as Docker reads it and a private registry needs a dot, a port or `localhost`, deny unless listed; `--task-image` exempt; the match is on the registry path, not the digest, so whoever can push to a listed path can have a contract run that image). `task_plan_from_args` is the one planner: `generate schedule` and `generate artifacts` both call it, for every `--emit` set, before anything is written or cleared. A `release` (`taskRunner.release` or `--task-release DIR`, an absolute path inside the image, kinds container and kubernetes) makes the apply task run `fluid apply <release> --env E --mode amend-and-build --build-id B --yes` from that sealed release and adds the one verify task `fluid runs verify-release <release>` before it (`TASK_RELEASE`); `--task-verify-release` alone still verifies first and applies the checkout, and naming two folders is refused. The release task runs `fluid apply RELEASE_DIR` (shipped in the same release) with `--ensure-opentofu`: for a sealed or offline run, bake OpenTofu into the image; otherwise the task downloads the pinned, checksum-verified version at run time. Every build of a DAG that applies a release must run in the same runner with the same release, so a bash build beside one is refused. A release is refused with kind bash, with a keepalive or maintenance task (they need the checkout), and for another scheduler. A Spark stream that declares `execution.retries` gets a keepalive DAG whose task runs `fluid apply --mode reconcile --build-id <stream>` every 5 minutes (`KEEPALIVE_APPLY_ARGS`). `fluid generate schedule`, `fluid export --engine airflow` and `fluid generate-airflow` (a deprecated alias of the first) all come through it. Task variables go through `codegen_utils.unique_task_identifiers`. |
| Contract schemas | `fluid_build/schemas/*.json` (0.7.2 is latest; `SchemaManager.latest_bundled_version()` is the dynamic lookup) |
| Policy engine | `fluid_build/policy/` (compiler, agent_policy, sovereignty, guardrails) |
| Plan-binding helpers | `fluid_build/forge/core/plan_digest.py`: `inject_digests`, `verify_plan_binding`, `PlanBindingError`; `build_runners/dbt/project_files.py`: `collect_plan_projects`, `collect_bundle_projects` |
| Apply mode matrix | `fluid_build/forge/core/apply_modes.py` — `ApplyMode` enum + `check_data_loss_gate` + `resolve_mode_with_build_alias` |
| Bundle builder | `fluid_build/forge/core/bundle.py` — deterministic tgz + MANIFEST + fragment extraction + `$source` sentinel |
| Build runners | `fluid_build/build_runners/{dbt,python}/` — extracted from legacy `cli/execute.py` in Phase 1 |
| Masking at landing | `fluid_build/build_runners/_masking.py`: the DuckDB runner applies `exposes[].policy.privacy.masking[]` inside the COPY (file, S3, BigQuery staging, DLQ); string-strategy secrets only from env (`FLUID_PII_HASH_SECRET`, `FLUID_PII_TOKENIZATION_KEY`, `FLUID_PII_ENCRYPTION_SECRET_KEY`, or `params.saltEnv`/`keyEnv`, which must name a variable in the `FLUID_PII_` namespace (`^FLUID_PII_[A-Z0-9_]{1,118}$`); a project `.env` cannot set any of them), held in UDF closures, never in SQL; an unappliable rule refuses the build. Only the string strategies are UDFs, and a DuckDB without numpy refuses a build that has one (its `create_function` needs numpy; `[local]` names it, and the refusal names the extra); `scale`, `shift` and `permute` are SQL layers and need no numpy. Those three keep a column's type and live in `fluid_build/distortion/`; their secret is `FLUID_DISTORTION_SECRET` (or the variable `params.secretEnv` names, which must be in the `FLUID_DISTORTION_` namespace (`^FLUID_DISTORTION_[A-Z0-9_]{1,100}$`), or a `distortion.`-prefixed `params.secretKeyring` entry), at least 32 bytes. `fluid mask` (`fluid_build/cli/mask_cmd.py`) applies the same rules to records you already hold. `cli/_verify_masking.py` is stage 9's shape check (local DuckDB, Athena in the count query) |
| FLUX profiler (`fluid profile`, `[profile]` extra) | `fluid_build/profiler/`: reads each expose's records where they live, every expose of one call into one document (`runner.profile_exposes`; the CLI pairs `--source <exposeId>=<location>` and `--table <exposeId>=<table>` with repeated `--expose`) (`sources.py`: an NDJSON slice as flux-engine reads one; CSV/Parquet and postgres/mysql/sqlite through the DuckDB sandbox and `cli/discover/_jdbc_introspect.attach_jdbc_source`), applies ACRO's output checks (`disclosure.py`) and writes a PROFILE-SPEC document, format 1-0-0 to 1-6-0 (1-1-0 once it holds a `quantile/2`, 1-6-0 once a history holds structural pairs or a private release states its cover; the request formats read go up to 1-4-0) (`document.py`, RFC 8785, digest `sha256:`): the OpenLineage column metrics, plus an ungrouped `mean/1` per number column on the document's grid (`--fractional-bits`, default 16), published only where the column's `count` and `sum` are (`disclosure.check_mean`). Without `--bundle` it declares, from the contract alone, a fidelity block of the statistics `fluxsim init` reads (`defaults.py`: a `levelHistogram/1` over every level of an `enum(...)` column (a `boolean`, `bool` or `bit` column is read as the levels `false` and `true`, an enum of those two), a `marginalHistogram/1` over a `validationRules` range of two ends inside the type (each value checked against the range exactly, `DeclaredRange`), else `quantile/2` on a ladder fixed by the type for numbers and dates, grouped level histograms per categorical `semantics.dimensions` level, at most `defaults.MOST_GROUPED_CELLS` cells per column; `DeclaredBlock.every_declared_group` lists every declared level as a group) and answers it through the same path; `tests/profiler/test_disclosure_oracle.py` enumerates every tiny world to show no new statistic pins a protected count, which is why a column never gets a histogram and quantiles together and why `runner._counted_levels` / `_binned_numbers` withhold `distinctCount`, and a declared range's `sum`, `min`, `max` and `quantiles`. A `semantics.relationships` entry between two exposes of one call gets children per parent in the document's `relationships[]` (`runner._children_per_parent`, bins `runner.CHILDREN_EDGES`, the parent as unit, its own `check_edge_counts` call), and the child's foreign key withholds its `distinctCount`, `sum`, `min`, `max` and `quantiles` and forms no `mean/1`; `runner._audited_children` then withholds every cell the strongest reader could work out: the numbers of parents, children and null-key parents known exactly, the check's own rule included (`disclosure.pinned_children_cells`, a witness search that errs toward withholding); the key columns of a counted relationship take no default statistic (`runner._relationship_keys`), since a key's own histogram or quantiles would count each parent's children. With `--bundle DIR` it answers the fidelity block of DIR's one Simulation instead: `bundle.py` reads `*.flux.yml` as the engine does (flux-stats' `flux_stats.exact_yaml` and `flux_stats.canonical`, through the seam, one `ReadBudget` per bundle), flux-stats' `flux_stats.fidelity` parses the block (no parser here), and each declared property's statistic is formed per group on the block's grid, every group and cell output-checked; a quantile with bins is `quantile/2` (the profile then names format 1-1-0), the histograms and quantiles of one column go to flux-stats' `check_edge_counts` in one call (FLUX ADR 0012; `runner._edge_decisions`), a withheld group of a grouped mean or support withholds its siblings under `D`, and a correlation is not answered. With `--request FILE` (a FLUX profile request `fluxsim init --contract` writes; not with `--bundle`, `--env` or `--expose`) it measures what the request lists and nothing else (`request.py`: the file read to a size bound and never through a link, its contract digest checked against the contract file as `fluxsim init` takes it, each table, column and domain checked, then the default statistics filtered to the listed, ungrouped ones, only the listed metrics, `mean/1` and `rowCount`, and children per parent only for a listed declared relationship); each listed item left out is reported as `Not measured` with its reason; a listed fact (a contract rule) is counted by `facts.py` on the table's rows, the extra columns its rule reads being read and never profiled, and written as an `invariants` entry (a `levelHistogram/1` over `false` and `true`, the two counts checked as cells, either withheld withholding both; `runner._fact_entries`), which makes the profile format 1-2-0; a rule over an aggregate, a dependency or a related row is reported as not measured. With `--privacy-unit` (and `--request`, `--rho`, `--release-record`; `--release-table`, `--unit-key`, `--max-rows-per-unit`, `--max-rows-per-cell`, `--rederive`) it releases one table's requested statistics under zero-concentrated differential privacy, a format 1-2-0 profile flux-engine grades P3: the flags, checks, dispatch and report are `cli/_profile_release.py`, the release is `profiler/dp/release.py` over the `dp/` parts (`bounding.py` bounds what a privacy unit contributes, in own-rows, keyed (`--unit-key`) and related (a child table) modes; `selection.py` chooses cliques with OpenDP's AIM from the `[privacy]` extra; `randomness.py` and `discrete_gaussian.py` draw exact discrete Gaussian noise from a seeded source; `consistency.py` makes the noisy tables agree exactly; `record.py` is the owner-only release record that lets `--rederive` draw the same release again inside the data owner's boundary). Only a required enum column's `levelHistogram/1`, a required number, date or timestamp column's `marginalHistogram/1` on public bins and the cliques are released, noisy; every other requested item is named as not released, and nothing that depends on the records (a row, unit, dropped-row, distinct or null count) is printed, logged or recorded outside the noise. Every value is read, and every statistic formed, by FLUX's registry `flux-stats` through the one seam `_stats.py`, which imports it only when a profile runs; never import `flux_engine` here (`tests/profiler/test_boundary.py`). A private release may hold a noisy `nullCount/2`, a noisy history and noisy query rates (format 1-5-0). A private release is the default: a call without `--privacy-unit` is refused before any record is read unless `--allow-non-dp-release` asks for the output-checked profile (the report names it), after the output-checked path's own usage checks (`profile_cmd._refuse_non_dp_unless_allowed`), and the opt-in is refused beside the release's flags (`profile_cmd._refuse_without_formal_privacy`). A request of format 1-4-0 may weigh the classes of statistics it asks, and `--privacy-unit` then splits `--rho` by those weights (`dp/release.py` `weighted_split`; `--class-weights CLASS=N,...` replaces them, `--ignore-request-weights` sets them aside, `--rederive` takes them from the record's `weights` block, which an older fluid refuses). A private release that follows into a table whose history tracks a column with ruled-out moves (`lifecycle.transitions`) writes them as structural pairs and states its cover (`dp/cover.py`: `covers` full or partial with `leavesOut`); records that hold a ruled-out move refuse the profile and the release (`profile_history_move_ruled_out`). A total `--rho` above `dp.release.RHO_CEILING` (1) is refused, a `--rederive` from such a record included, with no flag that lets it through (`check_rho_ceiling`, called by `parse_rho`, `plan_release` and `plan_follow_release`). |
| CI template generator | `fluid_build/forge/core/pipeline_templates.py` — 7-system generator; Jenkins ships the full 11-stage parameterized template with `--install-mode {pypi,dev-source}` |
| Forge (AI creation) | `fluid_build/forge/` (templates, generators, extensions) |
| Log redaction (six layers) | `fluid_build/observability/secret_redactor.py` (the global layer: `SecretRedactingFilter` wired into Python logging); `fluid_build/_console.py::_redact_str`; `fluid_build/providers/{snowflake,local,gcp,aws}/util/logging.py` (see Security Invariants) |
| SQL safety helpers | `fluid_build/providers/_sql_safety.py` — `validate_ident`, `quote_string_literal` (required for every DDL f-string) |
| Test suite | `tests/` — mirrors `fluid_build/` structure; IaC tier 1/2/3 lives at `tests/iac/` |
| Smoke scripts | `scripts/smoke_phase_6b.py` + `scripts/smoke_a1.py` — operator / contributor validation against real Snowflake |

### Development Commands

```bash
make setup          # One-command setup: venv + deps + doctor
make test           # Run pytest suite
make lint           # Ruff + Black check
make fmt            # Auto-format
make build          # Build wheel
make doctor         # Run system diagnostics
make demo           # validate → plan → apply on example contract
```

Hash-pinned lockfile (supply-chain integrity) — generated with
[`uv`](https://docs.astral.sh/uv/pip/compile/), the canonical
pip-tools replacement:

```bash
uv pip compile pyproject.toml --generate-hashes -o requirements.lock.hashed.txt
pip install --require-hashes -r requirements.lock.hashed.txt   # CI / containers
```

Regenerate after every intentional dep bump (pyproject.toml change,
new extra installed). `uv` is dev-time only — not a runtime dep.

### When Modifying Code

- **Recording a change for the release notes**: add a changelog fragment under `changes/`, one file per pull request holding `### <Section>` headings and their bullets (`changes/README.md`), never a line under `## [Unreleased]` in `CHANGELOG.md`. The release pull request runs `python scripts/changelog_fragments.py fold <version>`, which moves `[Unreleased]` and every fragment into the release's section. The `Changelog` check fails a pull request that changes `fluid_build/` without a fragment unless it carries the `skip-changelog` label.
- **Adding a CLI command**: Create `fluid_build/cli/<command>.py`, register in `fluid_build/cli/__init__.py`
- **Adding a provider**: Create `fluid_build/providers/<name>/`, implement `BaseProvider` interface
- **Adding a template**: Create `fluid_build/templates/<name>.j2` or add to `fluid_build/forge/templates/`
- **Adding a policy rule**: Extend validators in `fluid_build/policy/`
- **Modifying the contract schema**: The rules of 0.7.7 are closed (`tests/test_schema_077_closed.py`; its texts may change). A new field goes into 0.8 in the spec repository (`open-data-protocol/fluid`), or under a contract's `extensions` key. For a later version, update `fluid_build/schemas/` and bump `fluidVersion`. Never hardcode the new version as a literal — `SchemaManager.latest_bundled_version()` scans the schemas directory and returns the newest, so fallbacks track future bumps automatically. A `description` on a `not: {required: [field]}` rule is the error message `fluid validate` prints for it (`schema_manager.format_schema_error`), so write it as one: what is refused and what to do instead.
- **Data-product type vocabulary** (v0.7.3+): contracts can use medallion (`metadata.layer ∈ {Bronze, Silver, Gold, Platinum}`) or Data Mesh (`metadata.productType ∈ {SDP, ADP, CDP}`) — they're equivalent. Canonical mapping: **Bronze↔SDP** (Source-Aligned Data Product), **Silver↔ADP** (Aggregated), **Gold↔CDP** (Consumption-Aligned). Either-or-both is accepted; when both are set the validator enforces consistency. Cross-check is duplicated inline at three call sites (`fluid_build/schema.py::_check_metadata`, `fluid_build/schema_manager.py::_validate_with_jsonschema`, `fluid_build/cli/contract_validation.py::_validate_metadata`) — keep them in lockstep when changing the mapping. Provider tag/label propagation in `providers/{aws,gcp,snowflake}` and `forge/core/provider_actions.py` emits both as separate cloud labels (`fluid_layer` + `fluid_product_type`).
- **Adding a new apply mode**: extend `fluid_build/forge/core/apply_modes.py::ApplyMode` enum + `CANONICAL_CHOICES` list + predicates (`is_destructive`, `needs_build`, etc.) + `check_data_loss_gate` if the mode is destructive. The mode must map to a provider-native DDL flavor in `providers/<provider>/actions/*.py`.
- **Changing what `fluid plan` emits**: `plan.json` must carry both `planDigest` and `bundleDigest` (re-run `inject_digests(..., force=True)` after any mutation to the dict; with no bundle it keeps the plan's `dbtProjects`). Actions must carry BOTH `op` and `action_type` fields: apply.py's provider dispatcher reads `op`, display/viz reads `action_type`. Dropping either silently breaks the pipeline.
- **Generating a new CI system template**: extend `fluid_build/forge/core/pipeline_templates.py`. The 11-stage sequence + the `--install-mode {pypi,dev-source}` semantics must be preserved across systems. Jenkins is the reference implementation; GitHub Actions / GitLab / Azure / Bitbucket / CircleCI / Tekton port from it.
- **Adding a new Path-B scheduler**: extend `fluid_build/providers/<provider>/plan/schedule.py` with a `SchedulePlanner`-compatible interface. Stage 6 `fluid plan` invokes it; stage 7 apply executes the resulting actions alongside DDL.
- **Adding a new publish target / catalog backend**: drop a new module under `fluid_build/build_runners/catalog_registrars/<name>.py` that defines a `CatalogRegistrar` (the sync HTTP-level shape — see `datahub.py` as the reference) and ends with a `register_catalog_backend(CatalogBackendSpec(...))` call. The spec declares the canonical name, optional aliases, the registrar factory, and a flat `env_vars` mapping (config key → tuple of accepted env vars). That single file makes the backend visible on both publish surfaces — `fluid publish --target <name>` and contract `properties.catalog.register: [<name>]` — and applies the env-var overrides via `config_manager._apply_catalog_env_overrides`. No edits to `providers/catalogs/__init__.py`, `_catalog.py`, or `publish.py` are required. Command Center (`fluid-command-center`) keeps a custom config shape as a hand-wired `BaseCatalogProvider` subclass under `providers/catalogs/`; Data Mesh Manager is a catalog backend (`build_runners/catalog_registrars/datamesh_manager.py`) reached with `fluid publish --target datamesh-manager`, plus the `fluid datamesh-manager` command, and is not a provider; new backends should prefer the registrar shape unless they truly need the async-native surface. A registrar sends every request through `self._http_client()` and takes `PlannedPublish` (`catalog_registrars/_request_plan.py`) as a base class: `fluid publish --dry-run` then runs its `register_payload` against a recorder and lists the requests, so the preview is what is sent. A registrar with an HTTP call of its own outside `_http_client()` sends something the dry run does not show.
- **Emitting new SQL DDL**: identifiers must go through `fluid_build/providers/_sql_safety.py::validate_ident`; string literals through `quote_string_literal`. Inline `.replace("'", "''")` is considered a regression — it diverges from the central helper.
- **Adding a secret pattern to logs**: extend `fluid_build/observability/secret_redactor.py` AND mirror the addition into every layer: the Snowflake twin `fluid_build/providers/snowflake/util/logging.py::SENSITIVE_PATTERNS`/`SENSITIVE_KEYS`, the local, GCP and AWS twins beside it, and the console sanitiser `fluid_build/_console.py::_redact_str` (it runs the shared redactor, so only a shape of its own `key=value` pattern is added there). A shape that needs a scan, such as the password in URL userinfo, is one function in `secret_redactor.py` that every layer calls, never a copy. Add its rows to `tests/providers/test_redaction_layers_url_userinfo.py`, the table each layer must pass.

### Adding an integration test

Integration tests run in **three stages**, auto-discovered by **pytest marker** — adding a test is just dropping a file with the right marker; no workflow edit is needed.

- **Stage 1 — community (keyless, light).** Every PR, including forks. Drop `tests/providers/test_<x>_emulated*.py`, set `pytestmark = [pytest.mark.integration, pytest.mark.emulated]`, and request a fixture from `tests/_infrastructure/emulator_fixtures.py`: `moto_glue_client` (AWS), `fakesnow_patch` (Snowflake, in-process) or `fakesnow_server_target` (Snowflake over the real wire protocol — the unpatched connector against a local fakesnow server, which is what catches connector-level regressions the in-process patch cannot). `ci.yml`'s `emulated-integration` job runs `pytest -m emulated`. Locally: `pip install -e ".[dev,local,test-emulators]"` then `pytest -m emulated`.
- **Stage 2, admin (heavy emulated).** Docker-based emulators. Set `pytestmark = [pytest.mark.integration, pytest.mark.emulated_heavy]` and use `bigquery_emulator_client` (GCP) or the LocalStack endpoint (`FLUID_LOCALSTACK_ENDPOINT`). `integration-emulated-heavy.yml` runs `pytest -m emulated_heavy` **weekly** (Mondays 05:00 UTC), on `workflow_dispatch`, and on a PR carrying the `ci:integration-emulated` label (use the label to prove a change before it merges). It provisions the GCP emulator compose stack and LocalStack, then `scripts/ci/assert_lane_coverage.py` **fails the lane unless each provisioned area actually contributed a passing test**: emulator tests skip themselves when their emulator is unreachable, so without that check the lane exits 0 having proved nothing. If you add an emulator to this lane, add a matching `--require`. Locally: `pip install -e ".[dev,test-emulators-heavy]"`, `docker compose -f tests/iac/_gcp_emulator/docker-compose.yml up -d`, `FLUID_IAC_LIVE_GCP_EMULATOR=1 pytest -m emulated_heavy` (Docker required).
- **Stage 3 — admin (live).** Real credentials. Drop `tests/providers/test_<x>_live*.py`, mark it `integration` plus the provider marker (`aws` / `gcp` / `snowflake`) — or `live_llm` for an LLM test — and `skipif` on the credential env vars (mirror `tests/providers/test_aws_live_happy_path.py`). AWS and GCP run post-merge in `integration.yml` and, when armed, in `integration-live.yml` (label `ci:integration-live` + the `integration-live` environment). Snowflake does not run in GitHub: see the next item.
- **Snowflake live tests and the release gate.** They run on a person's machine against a test account: no workflow runs them and no repository secret holds the account. A live Snowflake test carries `@pytest.mark.integration` and `@pytest.mark.snowflake`, skips unless `FLUID_IAC_LIVE_SNOWFLAKE=1` (through `tests/_infrastructure/live_snowflake.py` or the fixtures of `tests/iac/conftest.py`), takes every object name from `tests/iac/_live_names.py` or `live_snowflake.name_prefix()`, and drops what it made in its teardown. Besides `FLUID_IAC_LIVE_SNOWFLAKE`, the gate sets `FLUID_IAC_LIVE_NAME_PREFIX`, `FLUID_POLICY_LIVE_DB_PREFIX` and `FLUID_SNOWFLAKE_TEST_PREFIX` so each harness names its objects from the run (the Iceberg volume of the iac tier takes its contract id from `LiveNames.iceberg_contract_id()` for the same reason). The account comes from the environment, as the OpenTofu provider reads it: `SNOWFLAKE_ACCOUNT` (or `SNOWFLAKE_ORGANIZATION_NAME` and `SNOWFLAKE_ACCOUNT_NAME`), `SNOWFLAKE_USER`, `SNOWFLAKE_ROLE`, `SNOWFLAKE_WAREHOUSE`, and a key pair: `SNOWFLAKE_PRIVATE_KEY_PATH`, with `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` for an encrypted key. Never write a value into a file of the repository. Use a service user with a role of its own: the gate refuses ACCOUNTADMIN, SECURITYADMIN and ORGADMIN, also when one reaches the session through a grant or a default secondary role. The role needs CREATE DATABASE, CREATE ROLE, CREATE WAREHOUSE and CREATE EXTERNAL VOLUME ON ACCOUNT, and USAGE on its warehouse; the account must be Enterprise Edition or higher (the masking-policy and row-access-policy live tests skip on Standard, and a skip fails the gate); OpenTofu (`tofu`) must be on PATH. Before a release, run `make snowflake-live-gate` from a clean checkout of the release commit. It finds every live test by its marks, runs them folder by folder, fails on any failed or skipped test, sweeps what the run made (every name starts with `FLUID_GATE_<run>`) and writes a report under `build/snowflake-live-gate/`. `ARGS="--list"` shows what it would run, `ARGS="--tier iac"` runs one folder, and `ARGS="--sweep-only FLUID_GATE_<run>"` cleans up after an interrupted run, and must run as the role that made the objects. The verdict is `passed` for the whole gate only: `--tier`, arguments after `--`, `--allow-skips` and `--allow-dirty` on a tree with uncommitted changes give `partial` (exit code 0), the report records the selection and the options, and an `options:` line names them at the start. A stopped tier loses its whole process group (SIGINT, SIGTERM, SIGKILL), and the sweep and report ignore a second signal. Exit code 3 (objects left, or the sweep could not run) wins over 130 (interrupted). The report directory is created with mode 0700, since the tier logs are not scrubbed. A new live test file needs no other registration: `tests/test_snowflake_live_gate.py` fails when a file reads the live switch but lacks the marks.

Both stages use **separate environments**, so an emulated run can never reach the live credentials. Stage 3 is admin-gated by a maintainer label **and** required-reviewer approval. Stage 2 carries no reviewer rule: it runs unattended on a schedule, and a reviewer gate there only queues runs until they are cancelled, which is exactly how that lane sat dead from 2026-07-13. Its PR path is gated by the `ci:integration-emulated` label, stripped on every push to a same-repository PR by `integration-label-guard.yml` so the vouch is re-earned per push (a fork's run gets no secret, so its label stays); `actionlint.yml` enforces that gate via `scripts/ci/check_env_label_gate.py`, which parses the workflow YAML and fails if ANY job bound to that environment omits the label condition (a grep would pass a third job that dropped it, because the string still appears in the other two). Never give `ci.yml` cloud secrets: fork-PR safety depends on it staying secret-free.

### Code Conventions

- Python 3.11+ target
- Line length: 100 (Ruff + Black)
- Type hints encouraged but not enforced (`mypy` runs with `ignore_missing_imports`)
- Logging via `fluid_build/structured_logging.py` (structured JSON logs)
- Rich console output for user-facing messages
- Test markers: `@pytest.mark.unit`, `@pytest.mark.integration`, `@pytest.mark.gcp`, etc.

### Security Invariants

A 2026-04-16 security review (see `SECURITY_REVIEW.md` if committed, or the PR #28–#33 series) established these invariants. Changes to the listed code paths should preserve them.

- **Six redaction layers stay symmetric.** `observability/secret_redactor.py` is the global layer (`redact_secret_text` and the `SecretRedactingFilter` log filter); `_console.py::_redact_str` is the console sanitiser (it runs the global layer, then its own `key=value` pattern, so a keyword secret still prints as `<redacted>`); `providers/{snowflake,local,gcp,aws}/util/logging.py` are the four provider-local twins. New secret-shaped patterns (JWT, Stripe, GitHub token, provider-specific key names) should land in every one. The password in URL userinfo is one scan, `secret_redactor._redact_url_userinfo`, that all six call: it reads a raw `@` or `/` in a password as the URL parsers do, and is linear in the length of the text. A layer's pattern pass runs through `secret_redactor.redact_through_terminal_readings` (readings in `observability/_terminal_text.py`), so a terminal control sequence next to or inside a secret hides it from neither; a new layer wraps its pass the same way. A JSON document goes out through `_console.cprint_json`, which masks each string of it on its own (`_redact_json_text`, linear in the length of the document). Masked as one text by `cprint`, a `key=value` mask takes the closing quote of a string and the document no longer parses.
- **A report is masked once, before any renderer reads it.** A command that prints, writes or sends text quoting a contract passes its whole report through `util/masked_values.py` first (`mask_printed` for output, `mask_stored` for a record kept on disk or sent), so a new format cannot skip the redactor: `fluid test`, `contract-validation`, `diff`, `policy check`, `validate-artifacts`, `docs`, the validation history and the results table do. A file that is the contract (a bundle, an export, generated code) keeps it as written. A YAML parse error from `util/safe_yaml.py` quotes the masked line or only its place, because PyYAML's snippet can start inside a URL. A refused location names what the contract declares, never what it resolves to, and a directory binding is listed only inside the confinement roots (`build_runners/_embedded_sql_io.py::_is_listable_directory`), so no refusal depends on a path beyond them. `tests/cli/test_no_url_password_in_output.py` runs the commands on a contract with a password in a URL and fails on a new command that is neither driven nor listed.
- **forge reads YAML merge keys and base60 ints one way on every PyYAML release, or refuses the text.** `util/safe_yaml.py::with_forge_rules(loader_cls)` gives a PyYAML safe loader (`yaml.SafeLoader`, `yaml.CSafeLoader` or a subclass) forge's rules, and `SafeLoader = with_forge_rules(yaml.SafeLoader)` is what every forge loader is or subclasses (`load_yaml_safe` gives any loader passed in the rules first, the config loader's `_BudgetedLoader` and the import workflow's `unique_key_loader` are subclasses). The rules: merge keys are copied as PyYAML 6.0.3 copies them; a mapping with more than one merge key (counted by tag) and a merge that brings a mapping twice are refused, because 6.0.3 and 6.0.5 read those differently (yaml/pyyaml#1018) and a check that parses with one release could pass a value a reader on the other acts on; a base60 int of more than 1000 places is refused, as 6.0.5 does (#1036), since it is quadratic to build before 6.0.5. Every document forge accepts builds the tree plain `yaml.SafeLoader` builds on 6.0.3 and 6.0.5, key order included (`tests/test_safe_yaml.py` checks 20,000 seeded random merge documents); 6.0.4 reads a merge list differently (#953) and stays excluded. `tests/_pyyaml_releases.py` holds 6.0.4's and 6.0.5's merge copies and 6.0.3's uncapped int, and the loader tests run under each. About 80 direct `yaml.safe_load` calls still use PyYAML's own rules.
- **Path validation is order-sensitive.** `cli/security.py::validate_input_path` calls `_reject_raw_traversal(raw)` BEFORE `Path.resolve()` (so `..` can't be silently collapsed), then runs `_validate_path_security(resolved)` for forbidden-path checks. `FORBIDDEN_PATHS` is platform-aware via `_build_forbidden_paths()` — macOS includes `/private/etc` because `/etc` resolves there.
- **A path built under a folder is checked where it opens.** A command that takes a folder, a contract or a plan and builds a path under it checks the path with every link followed (`os.path.realpath`) against the folder the same way, and opens the path it checked: `scaffold_composer`, `scaffold_ide._require_inside` (before anything is written, per target), `generate_dbt_tests._require_a_macro_inside`, `artifact_validators._is_inside` (a MANIFEST name that leaves the folder is `MANIFEST-PATH-NOT-INSIDE` and is never read) and the local provider's copy action. A declared local file goes through `providers/_duckdb_sandbox.py` (`declaration_roots`, `confine_declared`, `declared_within`), which `fluid verify` and the reference rules use for the contract's directory and workspace roots. `tests/security/test_declared_paths_stay_inside.py` places a link in each; a new command that writes under a user's folder gets a case there.
- **Secret references fail closed.** A contract `secretRef` resolves only through `secrets/resolve.py::resolve_secret`, after the operator's policy (`secrets/policy.py`) has cleared its scheme, its locator prefix, the stage (only `apply` fetches; `validate`, `plan`, `bundle` and `diff` never do) and every host the value is sent to. Provider credentials from `FLUID_CREDENTIAL_STORE` go through `resolve_credential`: scheme and prefix policy, no stage gate (forge names those keys, and a plan connects with them). Policy names are protected env names, never project files. Values are `SecretStr`, registered with the exact-value redactor, and never appear in a message, a log line or a span. (The Fernet file store this bullet used to describe was retired on 2026-11-15.)
- **`tofu` sees only what it needs, and state can be encrypted.** The `tofu` child gets an allowlisted environment (`iac/credentials.py`): `TF_CLI_ARGS*`, `TF_VAR_*`, `TF_ENCRYPTION` and every unrelated secret stay out. `FLUID_STATE_ENCRYPTION` (a protected name; `aws-kms://`, `gcp-kms://`, `openbao://`, `pbkdf2+<secret ref>`) makes `fluid apply` emit `terraform.encryption` with `enforced = true` for state and plan (`iac/encryption.py`); a passphrase reaches `tofu` only as an ephemeral variable (`TF_VAR_` in its environment), an OpenBao token only as `BAO_TOKEN`, never in `main.tf.json`, the plan or the state. Opt-in (founder, 2026-11-15); `--migrate-state-encryption` encrypts existing state once.
- **Subprocess argv sanitisation.** `cli/auth.py::_sanitize_argv` redacts values of `--password`, `--token`, `--api-key`, `--key-file`, any flag ending in `-secret`/`-key`/`-token`/`-password`/`-passphrase`. Called from `AuthProvider._run_command` before DEBUG-logging the command. The flag rules live in `fluid_build/observability/secret_redactor.py` (`SENSITIVE_FLAGS`, `SENSITIVE_FLAG_SUFFIXES`, `sanitize_argv`), which the ODPS export also uses.
- **`$ref` resolution is confined.** Every external `$ref` goes through `util/ref_confinement.py::confine_ref`: URL schemes (`file://` included) and absolute paths are refused, and the `Path.resolve()`-d target must be `is_relative_to` the ref root — the root contract's directory unless the caller passes `ref_root=` / sets `FLUID_REF_ROOT` (process-wide, so an env root that is not a directory or does not contain the contract is ignored for that contract with a `ref_root_env_ignored` WARNING; an unusable `ref_root=` raises). Nested refs are held to the same root. Bundled OpenAPI fragments have no root, so only `#/...` refs reach openapi-spec-validator. A new `$ref` resolver must call `confine_ref`, not re-implement it.

---

## For AI Agents Consuming Data Products

FLUID contracts include first-class **agent policies** that govern how AI/LLM systems may access, process, and store data. This is the `agentPolicy` block in `contract.fluid.yaml`.

### Agent Policy Schema

```yaml
exposes:
  - exposeId: sales_metrics
    kind: table
    policy:
      agentPolicy:
        # Which models may access this data
        allowedModels:
          - gpt-4
          - claude-3-opus
        deniedModels:
          - llama-3-70b          # No open-source models for this data

        # What the AI may do with the data
        allowedUseCases:
          - inference            # Read-only analysis
          - summarization        # Report generation
          - analysis             # Trend analysis
        deniedUseCases:
          - training             # Never train on this data
          - fine_tuning          # Never fine-tune on this data
          - embedding            # No vector embeddings

        # Operational limits
        maxTokensPerRequest: 8192
        maxTokensPerDay: 1000000

        # Storage and reasoning
        canStore: false          # May the agent persist this data?
        canReason: true          # May the agent do multi-step reasoning?

        # Retention
        retentionPolicy:
          maxRetentionDays: 90
          requireDeletion: true

        # Audit
        auditRequired: true
        purposeLimitation: "Sales reporting only — no customer profiling"
```

### Policy Enforcement Levels

| Level | `allowedModels` | `allowedUseCases` | `canStore` | Example |
|-------|-----------------|-------------------|------------|---------|
| **Blocked** | `[]` (empty) | All denied | `false` | Raw PII, financial transactions |
| **Restricted** | Named models only | Named use cases only | `false` | Internal analytics, HR data |
| **Moderate** | Named models | Broad use cases | `true` with retention | Aggregated metrics, dashboards |
| **Open** | Not specified | Not specified | `true` | Public datasets, market data |

### How Agents Should Respect Policies

The **Fluid MCP output port** (`fluid mcp output-port serve`, NEW in v0.7.4) reads
the contract and enforces `allowedModels`/`deniedModels`,
`allowedUseCases`/`deniedUseCases`, `maxTokensPerRequest`/`maxTokensPerDay`,
PII/PHI row redaction (via column `sensitivity` markers), and
`policy.authz.rowFilters` (each caller reads the rows its verified principal may
read) automatically on every read. When you connect to a fluid data product
through that gateway, the contract is the policy.

Outside the gateway, `fluid apply` writes `policy.authz.rowFilters` into the
warehouse as defence in depth (BigQuery row access policies, Lake Formation data
cells filters, Unity Catalog row filters), so a direct warehouse query (an
analyst with their own credentials) is also gated by the contract.

Defence layers ranked from outer to inner: mTLS proxy (production-only) →
bearer token (`FLUID_MCP_AUTH_TOKEN`) → agentPolicy.allowedModels →
allowedUseCases → row-level filters → cloud-IAM compiled policies.
Drop any one and the others still defend.

1. **Before accessing a data product**, read its `agentPolicy` from the contract
   (or rely on the MCP output port to enforce it for you)
2. **Declare your model identity** at MCP `initialize` so the gateway can check
   `allowedModels` / `deniedModels` — gateways fail-closed when identity is missing
3. **Declare your use case** so the gateway can check `allowedUseCases` /
   `deniedUseCases`
4. **Respect token limits** — honour `maxTokensPerRequest` and `maxTokensPerDay`
   (declarative-only today; runtime enforcement is P2)
5. **Respect storage rules** — unless the block says `canStore: true`, do not
   persist any data beyond the session (advisory). A block that leaves a word
   out gets the schema's default: `canStore` and `canReason` no,
   `retentionPolicy.requireDeletion` yes. The `describe` tool sends the three
   answers as `agentPolicyHints`, each marked `contract` or `FLUID default`
6. **Respect retention** — unless `retentionPolicy.requireDeletion` is `false`,
   delete data after `maxRetentionDays` (declarative-only)
7. **Log access** if `auditRequired: true` — the gateway already writes a
   `data_access` audit event on every decision regardless

### Validating Agent Policies

```bash
# Validate all policies in a contract
fluid policy-check contract.fluid.yaml

# Compile policies to provider-native IAM
fluid policy-compile contract.fluid.yaml

# Run the full agent policy validator
fluid contract-validation contract.fluid.yaml
```

The `AgentPolicyValidator` in `fluid_build/policy/agent_policy.py` checks for:
- Unknown models (warns if not in the known model registry)
- Conflicting allow/deny lists
- Missing required fields for restricted data
- Use case validity against the FLUID schema
- Token limit sanity checks

### A Databricks contract's shape

A table on Databricks is an expose with `binding.platform: databricks` and `binding.format:
delta_table`. `examples/databricks-unity-catalog/` is the smallest complete one.

- `location.database` is the Unity Catalog **catalog**, and `location.schema` and
  `location.table` the schema and table in it. The catalog must exist (it is the workspace's,
  not the product's); `fluid apply` creates the schema and the table. A reader group also needs
  USE CATALOG on the catalog, which an admin of the catalog grants: `fluid apply` never grants
  on a catalog (it prints the GRANT as a notice), and `fluid verify --strict` fails while a
  reader lacks it.
- The workspace and the credential come from the environment only, never the contract:
  `DATABRICKS_HOST` (https), then `DATABRICKS_TOKEN`, or `DATABRICKS_CLIENT_ID` and
  `DATABRICKS_CLIENT_SECRET`, or `DATABRICKS_CONFIG_PROFILE` naming a `databricks auth login`
  profile for that host (`iac/providers/databricks_auth.py` decides which, and refuses two at
  once). `DATABRICKS_WAREHOUSE_ID` names the SQL warehouse the table statements run on;
  `fluid validate` refuses a Databricks table without it.
- `policy.authz.readers` become SELECT grants. A dbt build (`engine: dbt` or `dbt-databricks`)
  with `execution.runtime.platform: databricks` becomes a Databricks job; a Lakeflow pipeline
  is the other build shape (see the 2026-11-12 Databricks job runs notes in CLAUDE.md).
- `fluid doctor --contract ... --live` checks the identity read-only (`current_user.me()`),
  and `fluid diff` and `fluid verify` read the live table.
- There is no `fluid forge` template for Databricks; the example is the shape to start from.

### A Databricks Genie space for a product

A Databricks product can ask for an AI/BI Genie space, where people ask the product's own
example questions in natural language:

```yaml
extensions:
  databricksGenie: {}        # or {title: "Site 360", parentPath: /genie/asset}
```

`fluid apply` creates the space after the tables, masks and row filters, and keeps it in step:
the tables with each column's description, allowed values and synonyms, every metric view over
them, `semantics.labels.ai-example-questions` as sample questions, and one instruction from
`ai-instructions`, `ai-synonyms`, the metrics and the `agentPolicy` (allowed and denied use
cases, purpose limitation). The space never widens access. Genie answers as the person asking,
under their Unity Catalog grants. Prompt matching is never turned on. Only the principals with
`SELECT` get `CAN RUN`. An `agentPolicy` that denies `qa` or `analysis`, or allows neither, refuses the space. The space is
found again by the marker `[fluid-genie:<product id>]` at the end of its description, only in the
deploying identity's own folder or in `parentPath` (one anywhere else is left alone), and removing
the block trashes a space in the identity's own folder.

A product deployed from more than one identity (a laptop and CI) sets `parentPath`: a workspace
folder that a workspace admin creates, with `CAN_MANAGE` only for those identities. The space is
made there and adopted only there, so the identities keep one space. One an earlier apply made
in the identity's own folder is moved in, keeping its conversations. A space inherits its folder's
permissions, so the folder is the trust boundary. `/Shared` is refused offline, because every
workspace user holds `CAN_MANAGE` there. The apply also stops, before `tofu`, on a folder that
does not exist or one where `users` or `account users` can edit or manage. Removing the block, or
changing `parentPath`, leaves the space in the old folder with a note naming it. `fluid plan` lists the space as a
`databricks_genie_space` action, and `fluid generate iac` notes that its module holds none.
Code: `fluid_build/iac/providers/databricks_genie.py`.

### One Genie space over several products (an estate)

```bash
fluid genie apply tower-management/ --estate tower-management --title "Tower Management"
fluid genie remove --estate tower-management
```

`fluid genie apply` takes contract files, globs or folders (searched for `*.fluid.yaml`), and
`--env` and `--dry-run` as `fluid apply` does; each contract passes the same schema and
version gate. Apply the products first: the run checks every table exists and names the
product of one that does not. Genie adds a join of its own for each Unity Catalog foreign key
that touches a table entering a space; the run reads each write back and takes those out, so
a second run changes nothing. The space holds each product's tables
as a product space does, and a join for every foreign key the contracts declare between them
(a column tagged `foreign-key` whose `labels.references` is `<product id>.<column>`), the same
keys `fluid apply` declares in Unity Catalog (`databricks_keys.py`). `CAN RUN` goes only to the
principals that read every table of the estate, because the space describes them all. The space
is found again by `[fluid-genie-estate:<id>]` at the end of its description, in the deploying
identity's own folder, and converges to exactly the contracts given. Code:
`fluid_build/cli/genie.py`, `fluid_build/iac/providers/databricks_genie_estate.py`.

---

## For AI-Assisted Project Creation (Forge)

`fluid forge` opens a mode picker (AI / Compose / Refine / Template / Blank). AI mode runs on the
shipped FLUID skills in `fluid_build/agent_skills/`, the same text a coding agent reads:

```bash
fluid forge                                     # picker: AI / Compose / Refine / Template / Blank
fluid forge --blank                             # no-AI scaffold
fluid forge --template starter                  # template (alias --scaffold)
fluid forge --non-interactive --context intent.txt --target-dir products/orders
fluid forge --refine contract.fluid.yaml --context "add a status column"
fluid forge --from-product products/orders_raw/contract.fluid.yaml --context "daily totals"
fluid forge --yes                               # keep the validated contract without the [Y/n]
```

How AI mode runs (`fluid_build/cli/forge_ai.py`):

- **With a coding agent** (`--llm-provider claude-code|codex|cursor|kiro`, or the one `fluid ai
  setup` saved): an interactive run opens the agent in the workspace with the skills loaded and
  the request as its first prompt, and the agent asks its own questions. A non-interactive run
  drives Claude Code headless. It may read the workspace, edit the one contract file and run
  `fluid validate` on it, exactly (`CLAUDE_ALLOWED_TOOLS` + `agent_rules`). No `fluid` stage
  with an output flag is allowed. Codex, Cursor and Kiro take the one-call path when nobody
  is at the keyboard. `--forge-agent-mode envelope` makes Claude Code one call too.
- **Otherwise** one LLM call (litellm, the `[ai]` extra) whose system prompt is the skills' text.
  Forge runs `fluid validate --offline` and feeds the errors back, at most 3 attempts.
- Either way forge's own gate is `fluid validate --offline`, and each run writes
  `.fluid/agents/<run-id>/cost.json`, which `fluid stats` aggregates.

On #851's eval a coding agent with the skills scored 11/11 and the embedded copilot it replaced
scored 0/9. The copilot's interview, prompt library, response envelope, agent loop, memory,
missions, judge, domain agents and prompt profiles were deleted on 2026-11-13. The multi-agent
fleet under `fluid_build/copilot/agents/` stays: it is the data-model engine behind
`fluid forge data-model *` and `fluid generate transformation`.

litellm is an extra since 0.28.0, not part of the base install: `[litellm]` (alias `[ai]`), or
`[standard]` for AI + MCP. Without it, a litellm-backed `--llm-provider` fails up front with the
install line; the coding-agent providers (`claude-code`, `codex`, `cursor`, `kiro`) and
`--template`/`--blank` forge need no extra. MCP (`fluid mcp serve`, `fluid mcp output-port serve`,
`scaffold-ide`) needs `[mcp]` and OpenLineage emission needs `[lineage]`; all three gate through
`fluid_build/_optional.py`.

When you add code that uses one of them: route it through `require()` / `is_available()`, never a module-scope import. `.[dev]` installs all three, so only `scripts/ci/bare_install_smoke.sh` (the bare wheel, asserting the hints) and `scripts/ci/dep_budget.py` (the base package count per target) see a regression. boto3 no longer arrives through litellm, so AWS paths need `[aws]`.

---

## Data Sovereignty & Guardrails

FLUID contracts support data sovereignty constraints that agents must respect:

```yaml
sovereignty:
  jurisdiction: EU
  residency: strict
  allowedRegions:
    - europe-west1
    - europe-west3
```

The CLI enforces these at plan time — any deployment to a non-allowed region is rejected. AI agents operating on governed data should similarly restrict data movement to allowed jurisdictions.

---

## MCP / Tool Use Integration

FLUID CLI commands are designed to be composable and machine-readable:

```bash
# All commands support --out for structured JSON output
fluid validate contract.fluid.yaml --out validation.json
fluid plan contract.fluid.yaml --out plan.json
fluid apply contract.fluid.yaml --out apply.json

# Graph output for dependency analysis
fluid viz-graph contract.fluid.yaml --format dot
fluid viz-graph contract.fluid.yaml --format json

# Policy reports
fluid policy-check contract.fluid.yaml --out policy-report.json
```

For MCP (Model Context Protocol) tool servers, these JSON outputs can be piped directly into agent tool responses. The structured output includes:
- Validation results with line-level error locations
- Execution plans with resource diffs
- Policy compliance reports with violation severity

---

## Cross-stage run-id, ADP replay, late-arrival, federation (2026-05-02)

These four orthogonal hardening bands landed in one push; the
machinery is described in detail in `CLAUDE.md` under "Recent
architectural changes worth knowing (2026-05-02, world-class hardening)".

### Run-id correlation

Every `fluid <stage>` decorated with `@traced_stage(...)` auto-stamps
`fluid.run_id` on its OTel root span via
`observability/run_id.py::get_or_create_run_id()`. Resolution order:

1. `$FLUID_RUN_ID` env var (operator override / CI injection).
2. `.fluid/run-id.txt` (persisted between stages).
3. Newly generated 12-char hex id (first stage of a run).

All 11 CLI stages now wear the decorator: `bundle, plan, apply,
verify, publish, schedule_sync, validate, diff, generate_artifacts,
validate_artifacts, policy_apply`. Operators query by
`fluid.run_id="..."` to reconstruct a multi-stage run.

### ADP auto-replay (replay marker schema)

`build_runners/_state.py::FileStateStore.set_cursor` detects rewinds,
walks `consumes[]` to find downstream products, writes a JSON marker
at `.fluid/<downstream-product-id>/runtime/replay-pending.json`:

```json
{
  "upstream_product_id": "bronze.crm.customers",
  "upstream_build_id": "main_build",
  "upstream_stream": "default",
  "old_cursor_value": "2026-04-30T00:00:00Z",
  "new_cursor_value": "2026-04-15T00:00:00Z",
  "detected_at": "2026-05-02T12:30:00Z",
  "reason": "upstream cursor rewound from <old> to <new>"
}
```

`fluid status` surfaces the dirty list via `list_dirty_products()`.
`clear_dirty_marker()` runs on `fluid apply --replay` completion.
Single chokepoint integration: every cursor-writing runner
(Kafka-Connect / Debezium / DLT / duckdb / Meltano) benefits without
per-runner wiring.

### Streaming late-arrival (connector config keys + SQL splitter)

`build_runners/_late_arrival.extract_late_arrival_policy` reads
`WatermarkSpec.allowed_lateness` (ISO-8601 duration) and surfaces as
connector config under stable keys:

| Connector config key | Type | Meaning |
|---|---|---|
| `fluid.late_arrival.enabled` | string | `"true"` / `"false"` |
| `fluid.late_arrival.allowed_lateness_seconds` | string | budget in seconds |
| `fluid.late_arrival.side_output_table` | string | `<target>__late_events` |

Wired into `kafka_connect/runner.py` and `debezium/runner.py` (declarative;
SMT / sink-side enforcer reads these keys).

For Python-side runners (duckdb / DLT) where there's no Kafka SMT,
`split_late_events_in_duckdb()` does the actual SQL split:
``rows where event_time < max(event_time) - budget`` move to
``<basename>__late_events.<ext>`` and are deleted from the main file.
Wired into `duckdb/runner.py::_enforce_late_arrival_split`.

### Cross-mesh federation

`forge/federation.py` ships three live-fetch backends called from
`fetch_federated_digest`:

* `_fetch_digest_via_http` — GET `<endpoint>/<product>/<version>/digest`
  returning `sha256:...`.
* `_fetch_digest_via_catalog` — REST GET returning JSON
  `{"digest": "..."}`.
* `_fetch_digest_via_git` — gitpython primary (in-process clone +
  pull); shell-out fallback when gitpython unavailable. Caches
  cloned repos under `~/.cache/fluid/federation-git/<workspace_id>`.

Manifest at `federation/upstreams.yaml`:

```yaml
workspaces:
  - id: telco-billing
    kind: git_registry           # | catalog | http_registry
    endpoint: https://github.com/acme/telco-billing-mesh
    auth:
      mode: github_token         # | basic | oidc | bearer | none
      secret_ref: GITHUB_TOKEN   # env var name; by default sent only to GitHub hosts, over https
```

`secret_ref` names a variable; where its value may be sent is set by the
operator, not by the committed manifest. Every check runs before anything is
sent, and a refusal is reported as an `unreachable` finding:

* `GITHUB_TOKEN` / `GH_TOKEN` go to `github.com`, `api.github.com` and
  `raw.githubusercontent.com` only, unless the operator lists them for
  another host (GitHub Enterprise: `GITHUB_TOKEN@github.acme.internal`).
* Any other variable needs an entry in
  `FLUID_FEDERATION_SECRET_REF_ALLOWLIST`, set by the operator (shell, CI,
  or a `FLUID_SECRETS_FILE` outside the project): `NAME@host`, host without
  a port. A bare `NAME` allows any host. A value set in a project `.env` /
  `.env.*` file is ignored.
* https only: an `http://` or `git://` endpoint whose auth would attach the
  credential is refused; `ssh://` git endpoints are never sent it. git gets
  the token as `http.<endpoint>.extraHeader` appended to
  `GIT_CONFIG_PARAMETERS` in its environment, never in the clone URL.

Full policy, redirect handling and upgrade notes: `docs/FEDERATION.md`.

`validate_federated_consumes` is wired into `cli/apply.py` as a
stage-7 gate. It **warns; it does not abort**. Unlike plan-binding —
which compares two artifacts forge produced itself, so a mismatch means
tampering — this gate's verdict depends on someone else's registry being
reachable and honest, and hard-failing would let another team's outage
block production applies (making `--no-verify-federation` permanent).

Findings are logged at WARNING under the event `apply_consumes_drift`
with a JSON payload shaped like `PlanBindingError`'s, so one log-parser
regex matches both gates:

```json
{"kind": "upstream-mismatch", "violations": [...], "first_violation": "...",
 "counts_by_kind": {...}, "drift_count": 0, "unreachable_count": 0}
```

Each violation carries a `violation_kind`, which separates *the upstream
really changed* from *we could not check it*:

| kind | meaning |
|---|---|
| `drift` | pinned and live digests differ |
| `unreachable` | the fetch failed — the pin was NOT verified |
| `unpinned` | `upstreamWorkspace` set with no `upstreamDigest` |
| `unknown-workspace` | not declared in `federation/upstreams.yaml`, or its row there was refused |
| `not-wired` | no fetcher exists for that workspace `kind` |

`--no-verify-federation` skips the gate entirely and logs at WARNING so
audit trails catch the override. `FLUID_FEDERATION_TIMEOUT_SECONDS`
(default 30s) bounds each git operation so an unresponsive upstream
cannot hang an apply.

### Phase 2.6 — `from-source --source postgres|mysql|sqlite`

`fluid forge data-model from-source --source postgres --uri
postgresql://...` now uses the duckdb-extension scanner via
`cli/discover/_jdbc_introspect.py::introspect_jdbc()`. Supported
shapes:

* `postgresql://user:pass@host:5432/db`
* `postgres://user:pass@host:5432/db` (alias)
* `mysql://user:pass@host:3306/db`
* `sqlite:///path/to/db.sqlite`

The dispatcher in `cli/forge_data_model.py::run_from_source_command`
branches on `args.source ∈ {postgres, postgresql, mysql, sqlite}` to
the JDBC path; everything else goes through the existing catalog
adapter resolver chain.

### File LOC reductions in flight

Top files >1500 LOC are being extracted to natural seams using the
**module-attribute-access indirection pattern** (`_module = original;
... _module._fn(...)`) so test patches on the original module flow
through to the extracted helper. Import the original module at the end of the helper, or inside the
function that uses it, never at the helper's top: the original re-exports
the helper's names, so a top import makes `import <helper>` fail when it
runs first. `tests/test_import_cycles.py` imports every module first, each
in a fresh interpreter. Reductions this session:

* `cli/market.py` — 2614 → 2493 (-121 LOC) via `cli/_market_render.py`
  (format_table_output + format_detailed_output + format_json_output).
* Prior sessions: forge_modes (-1204), auth (-1409), modeler_agent
  (-654), interview (-936), viz_graph (-486), init (-238).

Files still over 1500 LOC (slated for follow-up): `datamesh_manager.py`
(2595), `forge_modes.py` (2459), `init.py` (1920), `ai_setup.py`
(1888), `forge_data_model.py` (1825 — gained ~120 from Phase 2.6),
`apply.py` (~1580 with
the federation gate), `coordinator.py` (1522).

## Plugin extension points (2026-05-12)

The CLI exposes three Python `entry_points` groups that external packages
can register against to extend functionality. All three are discovered via
`importlib.metadata.entry_points()` at runtime; no in-tree plugin manifest
is required. Failure-trap and pre-redaction behavior is consistent across
all three (see `SECURITY.md` for the trust model).

| Group | Hook site | Plugin signature | What it does |
|---|---|---|---|
| `fluid_build.commands` | `cli/bootstrap.py::_register_command_plugins` (from `register_core_commands`) | a callable `(subparsers: argparse._SubParsersAction) -> None`, whatever its name | Add new `fluid <name>` subcommands with `subparsers.add_parser`. Loaded lazily: only when a plugin command is invoked, or by `fluid describe --commands`. A name or alias of a core command, another plugin's name or a repeat is refused (`PluginCommandShadowError`): the plugin is skipped whole with a warning naming it and the command, and the other plugins still load. |
| `fluid_build.extension_validators` | `cli/validate.py::_run_extension_validators` | `validate(extensions_block: Dict, errors: List[str]) -> None` | Validate sub-keys of `contract.extensions`. Errors fold into `ValidationResult`. |
| `fluid_build.apply_hooks` | `cli/apply.py::_run_apply_hooks` | `hook(contract_dir: Path, contract: Dict, errors: List[str]) -> None` | Apply-time invariant checks (e.g. scaffold bundle digest drift). |

**Trust boundary.** Plugins are uncontained Python loaded in-process.
Trust = pip trust. The CLI defends against three failure modes:
(1) plugin exceptions don't crash the CLI (wrapped in `try/except`);
(2) plugin exception text and error messages are pre-scrubbed with
`redact_secret_text` before reaching logs or the errors list; (3) apply
hooks receive `copy.deepcopy(contract)` so a buggy or malicious hook
cannot mutate the contract for the rest of apply. Test pinning lives at
`tests/test_cli_plugin_hooks.py`.

**Override flags.** `fluid apply --force-pattern-drift` downgrades apply
hook errors to warnings (escape hatch for legitimate drift, e.g. a tag
moved underneath you in a development scenario). Nothing else silently
ignores hook output.

The reference plugin for `extension_validators` + `commands` is the
`data-product-forge-custom-scaffold` package; reading its entry-point
declarations in its `pyproject.toml` is the canonical "how to write a
plugin" example.

### Shipping an IaC plugin (an OpenTofu emitter for another platform)

An outside package adds a platform to `fluid generate iac` and `fluid apply`
with an entry point; no forge-cli edit.

```toml
[project.entry-points."fluid_build.iac_providers"]
onprem = "my_pkg.iac:OnPremIacPlugin"
```

- **Interface.** The target is a class (instantiated with no args) or an
  instance implementing `fluid_build.iac.base.IacProviderPlugin`: `name`,
  `required_providers`, `credential_env_vars`, and `emit`, `emit_data`,
  `credential_env`, `discover_imports`, `provider_block`. Optional
  capabilities are listed on that Protocol's docstring; one of them,
  `emit_refusals(contract)`, lets `fluid plan` ask what `emit` would refuse
  without reaching the network, for a plugin whose `emit` cannot be run offline
  (without it the plan builds the module with `emit` and `emit_data`). The
  entry-point name is the platform: `binding.platform: onprem` selects it.
- **Environment.** `tofu` runs with an allowlisted environment
  (`iac/credentials.py`), not a copy of `os.environ`: the process basics,
  proxies, CA bundles, OpenTofu's own settings, and what each plugin declares.
  Declare every variable your provider reads, exact names in
  `credential_env_vars` and whole families in `credential_env_prefixes`
  (`("AWS_",)`); anything else never reaches it.
- **Schema.** `binding.platform` is a closed enum in every shipped schema, so a
  plugin serves a platform the schema admits and no built-in emitter serves
  (`kubernetes`, `postgres`, `kafka`, ...). Opening the enum is a schema change.
- **Loading is lazy and by name** (stevedore `DriverManager` style, via
  `iac.registry.get_iac_plugin`). Nothing is imported at startup, so `fluid
  --help` and `fluid providers` never run plugin code; the plugin is imported
  the first time a contract's platform needs it. `cutover.default_engine` sends
  a platform a plugin serves to the OpenTofu engine.
- **Selecting a plugin platform.** A contract's `binding.platform` is
  auto-detected. The global `fluid --provider` flag is validated against the
  apply-provider registry and accepts built-ins only for now.
- **Policy.** `FLUID_PLUGINS_ALLOWLIST` / `FLUID_PLUGINS_BLOCKLIST` (names match
  case-insensitively, `-` == `_`; the blocklist wins; qualified entries restrict
  nothing) and the reserved names are checked before `ep.load()`.
  `get_plugin_info().requires_cli` (PEP 440) is read from the loaded plugin, so
  it is checked right after the import, with the provider registry's gate: a
  WARNING `provider_version_warning`, and a refusal when
  `FLUID_PLUGIN_STRICT_COMPAT=1`.
- **Reserved names.** An entry point may not claim a built-in platform: `aws`,
  `gcp`, `snowflake`, `confluent`, `databricks`, any alias in
  `iac/provider_match.py::PROVIDER_ALIASES` (`s3`, `glue`, `athena`, `google`,
  `gcs`, `bigquery`, `local`, `duckdb`, ...) or a retired provider name
  (`redshift`, `datamesh_manager`). It is skipped before it is imported, with a
  WARNING `iac_provider_name_reserved` naming the distribution. A plugin's own
  `name` (the Terraform provider's local name) is not reserved.
- **Operator opt-in to replace a built-in.** The operator grants it with a
  distribution-qualified entry in `FLUID_PLUGINS_ALLOWLIST`:
  `<distribution>:<entry-point name>`, e.g. `acme-fluid-aws:aws` (distribution
  names compare PEP 503-normalised, the entry-point name case-insensitively).
  The plugin then loads and replaces the built-in for that platform, with an
  INFO `iac_provider_override_granted`. A bare `aws` cannot grant it (the
  built-in has that name), and qualified entries never make the allowlist
  restrictive: plain names keep their meaning. The distribution is read from the
  installed distribution's real name (`ep.dist.name`, a valid PEP 508 name), not
  its display string. A bare allowlist that omits the name cancels the grant
  (WARNING `iac_provider_grant_cancelled`). A granted override replaces the
  emitter plugin only, not the in-tree validation helpers
  (`iac.providers.gcp._bq_type`, `validate_gcp_binding`, ...) that modules import
  directly.
- **Duplicate names.** Several distributions shipping one reserved name: each
  ungranted claim is warned about and the one granted claim loads. Several
  shipping one non-reserved name: all are refused with one WARNING
  (`iac_provider_name_ambiguous`); block the name with `FLUID_PLUGINS_BLOCKLIST`
  or uninstall the extras.
- **State guard.** Before a destructive apply attributes a state to a cloud,
  every admitted installed plugin is loaded (`state_migration`), so another
  plugin cloud's resources are never mistaken for ambiguous ones.
- **Tests.** `fluid_build.testing` is the kit for testing a plugin from its own
  repository (the forge-cli `tests/` tree is not in the wheel). It uses the
  standard library only, imports no pytest, and nothing in the CLI imports it
  (`tests/testing/test_cold_path.py` pins that). Four modules, each importable alone:
  `http_fake.FakeHttpServer` (a loopback server: a route table where the first
  match wins, `requests`, `unknown` for requests no route matched, `fail_route`,
  `errors`, and HTTPS from an `ssl.SSLContext` you make; it creates no
  certificates), `cli.run_fluid(capture, *argv)` (the real CLI in process, returning
  `(exit code, stdout, stderr)`; `capture` is pytest's `capfd`, or anything with
  `readouterr()`), `env.isolated_env(root, ...)` (its own HOME and working directory,
  the state, provider and plugin-policy variables dropped, restored afterwards;
  `isolated_environ` gives the same mapping for a subprocess) and
  `entry_points.installed_plugin(root, dist, groups, modules)` (a real `.dist-info`
  on `sys.path`, with the IaC and provider registries reset on the way in and out).
  `tests/iac/test_iac_entrypoint_lazy_plugin.py` shows `installed_plugin` in use, and
  `tests/iac/_databricks_cli.py` shows `run_fluid` and `isolated_environ`.

## `fluid test` on Databricks: results table and dashboard (2026-11-12)

- **Live checks.** `providers/databricks_validation.py` reads columns from the Unity
  Catalog tables API and runs the row count and the rules on `DATABRICKS_WAREHOUSE_ID`
  through `providers/databricks/statements.py` (Statement Execution API, `:name`
  parameters, credential-scrubbed errors). Contract types go through
  `util/type_table.sql_type(..., "databricks")` before they are compared.
- **One reading of the rules.** `providers/quality_engine.py` is the native engine, and
  `quality_engine.value_domain` is what a `valid_values` rule allows: the rule's own list,
  else every declaration its column makes (`enum`, `regex`, `range` validationRules, and
  `labels.references`, resolved by the provider's `resolve_reference`; Databricks finds the
  table by its `fluid_product_id` tag, and the local provider reads the referenced product's
  one parquet, CSV or JSON file through `build_runners/_reference_files.py`, which reuses the
  `consumes[]` lookup of `_embedded_sql_io.py` and grants the file with
  `DuckDBAllowlist.with_declared` before the connection locks; a reference it cannot read
  stays "not executed" and says why). A reference reads only a product in the contract's scope
  (`util/column_reference.ReferenceScope`: the contract itself, each `consumes[].productId`, and
  the operator's `FLUID_QUALITY_REFERENCE_ALLOWLIST`); `ContractValidator` passes it to the
  provider as `reference_scope`, each resolver checks the product it would read before any
  statement or file grant, and a provider given no scope reads no other product. `fluid
  validate` warns about a reference outside the scope. A `uniqueness` selector that lists several columns is one
  composite key (`quality_engine.uniqueness_key`: a row with a NULL in any key column leaves both
  counts; a repeated or undeclared column is refused). `util/dq_checks` (`DqCheck.key`), the
  Databricks dbt and Lakeflow lowerings, SodaCL (`duplicate_count(a, b)`), ODCS (one object-level
  `duplicateValues` with `arguments.properties`) and the dbt mapping (`fluid_unique_combination`,
  a forge-owned generic test, macro in `engines/dbt/_test_mapping.py`) read it the same way, and
  `fluid validate` reports (`contract_dq_rule_not_executed`) a rule the native engine cannot
  run: a warning for `error` and `critical` severity, a note for `warn` and `info`, so
  `--strict` and `fluid ship` stop on the finding only for a rule that must block (the Databricks
  dbt job and Lakeflow refuse a rule they cannot lower whatever its severity). A bundle's report
  lists the same finding, as every contract check (see stage 2 above). An `accuracy` or
  `anomaly_detection` rule is a numeric bound (`quality_engine.bound_rule_columns`, one reading
  for the engine, validate, SodaCL, the dbt tests and the Databricks checks): an
  `anomaly_detection` column list (a sequence needs an order column the contract cannot declare),
  and a column the schema declares with a text, date, time, timestamp, boolean or binary type
  (`declared_type_kind`; at run time, one whose MIN or MAX is not an int, float or Decimal) read
  "not executed" as a whole (`passed=False`, `actual="not executed"`, at the rule's severity)
  instead of failing a comparison that never made sense; an unknown or undeclared type is left to
  the data. An `anomaly_detection` rule that names a `window` reads "not executed" on every surface
  (`quality_engine.window_not_applied`, checked first): forge keeps no record of earlier loads to
  judge it against. Validate leaves it alone on an expose Databricks data quality monitoring
  watches, which judges the table against its own history. SodaCL leaves such a rule unmapped (`--engine soda` exits 1), the dbt tests split an
  accuracy list per column and write a model-level sentinel per refused rule,
  `fluid_<kind>_<rule id>` (`_named_after`: two sentinels of one name make dbt refuse the project),
  and `dq_checks` refuses it (an `anomaly_detection` rule stays refused as needing history, so a
  monitored expose still skips it). The SodaCL exporter renders the same reading (a
  reference or a strict bound stays unmapped); the dbt test mapping
  (`engines/dbt/_test_mapping.py`) still has its own. Identifiers are quoted per dialect
  (backticks on Databricks and BigQuery, where `"x"` is a string), string literals through
  `_sql_safety.quote_string_literal_for`. `schema` rules are decided in
  `cli/contract_validation.py::_decide_schema_rules` from the live column comparison.
- **Same cases everywhere.** `cli/_test_cases.py` lists the run's test cases (each rule, then
  each structural category). `--output junit` and `--results-table`
  (`cli/_test_results_databricks.py`) both read it, so Jenkins and the table agree.
- **Ownership.** The results table is created if missing; the catalog and schema never are,
  a product's own schema is refused, and a table without the result columns is never written.
  A run is appended in one statement (its rows bound as one JSON parameter), so it is never
  half-written. Databricks schemas are never served from the validation cache.
  The dashboard (`cli/_test_dashboard_databricks.py`) is found by its workspace path, created,
  PATCHed only when its definition differs, and published without embedded credentials.

## OpenTofu state per environment (2026-12-08)

`fluid apply --env <env>` keeps its state apart from every other environment of the contract:
the workdir is `.fluid/iac/<provider>/<id>/<env>/` and the default remote key
`fluid/<id>/<provider>/<env>/terraform.tfstate` (`iac/backend.py::state_env`, `default_state_key`,
`cli/_apply_opentofu_engine.py::_state_env`, `resolve_state_target`). Rules that took reading several
files to learn:

- **No env, no segment.** A run without `--env` keeps today's workdir and key byte for byte, and the
  environment never joins an explicit key (as the provider never does).
- **An environment never uses the shared legacy key.** A bucket-only `--state-backend` on a contract
  without `packaging` gives `fluid/terraform.tfstate`, shared by every such contract, so with `--env`
  it takes the key `FLUID_STATE_BACKEND` gives (`default_state_key`, id as written; an id outside the
  identifier grammar is refused). The shared key is then an old location
  (`StateTarget.shared_backend`, `backend.is_shared_default`), and a copy of it, or a dry run's
  pending read of it, first needs `state_migration.refuse_undeclared_resources`: this run's module
  planned against it with `-refresh=false -lock=false` and no `-out` (no state written to disk);
  any delete or replace refuses (`state_env_shared_undeclared`), a plan that fails refuses
  (`state_env_shared_unchecked`). Messages carry counts, never an address or `tofu` output.
  `_applied_env` stays tolerant (it feeds the run report and the credential scope); `_state_env`
  is the strict twin (`--env`, else the bundle's, else the applied `plan.json`'s own
  `contract_metadata.env`), and what it cannot read refuses.
- **Ownership is asked, never guessed.** State does not record which environment wrote it, so an
  environment with an empty location and this provider's resources at the old location stops with
  `state_env_owner_unknown`; `--state-owner-env` (hidden on `apply` and `plan`) answers once
  (`iac/state_migration.py::reconcile_env_state`, the copy is the provider move's `_move_state`).
  Never put it in a pipeline. A lookup that cannot read a path asks or refuses, never "no state".
  A "leave" answer is kept at the environment's own location as a state holding only an output
  (`fluid_state_owner`, written by `tofu`; `_record_answer`), so `fluid plan --tofu` answers
  without deploying; that write is applied only if its plan changes no resource (a concurrent
  apply would otherwise be destroyed); a state without resources is never "current". A GCS backend writes an empty
  state just by reading a prefix, so an empty one there never ends the search.
- **The scratch directories of the move carry the run's `terraform.encryption` block**, so an
  encrypted state is copied encrypted and a plaintext one is never copied under an encryption
  setting. A run that carries `--migrate-state-encryption` is an apply, and `fluid plan` has no
  such flag, so its owner question names `fluid apply` for every answer (`_owner_command`).
  The older provider-key move does not (a follow-up).
- **Lineage is proof, object ids are evidence.** A local copy keeps the lineage, so a sibling
  with it means the environment starts empty and a second claim is refused (`same_lineage`). A
  remote copy gets a fresh lineage (OpenTofu writes it into an empty key), and many ids are
  names, so a sibling holding every object of the old state (`shared_objects`) is only named in
  the question: the operator decides, never the code. Messages name environments, locations and
  counts, never ids or attribute values.
- Pins: `tests/iac/test_state_env_key.py`, `test_state_env_owner.py`, `test_state_env_owner_encrypted.py`,
  `test_state_env_owner_moto.py`, `test_state_shared_key_guard.py`,
  `test_state_shared_key_per_env_moto.py`, `test_iac_databricks_env_state_fake_e2e.py` (the state and
  Databricks lanes of `iac-tests.yml`). A host that builds its own explicit key keeps it: forge never alters one.

## `fluid test` runs every declared rule (2026-12-09)

- **`quality[]` is contract SQL behind a guard.** `providers/quality_expressions.py`: the expression is
  parsed with `_row_filters.parse_predicate` in the engine's dialect, refused unless it is one
  condition over declared columns with allowlisted pure scalar functions (per-dialect class lists, no
  aggregate, window, subquery, comment, qualified name or UDF), and what runs is `tree.sql(dialect)`,
  never the raw text. It counts `(<expr>) IS NOT TRUE`, so NULL fails. The caps are constants
  (`DUCKDB_MEMORY_LIMIT`, `DUCKDB_TIMEOUT_SECONDS`, `MAX_BYTES_BILLED`, `STATEMENT_TIMEOUT_SECONDS`),
  never environment variables: a setting beside the contract must not lift the guard's cost cap.
  They apply to expression and invariant queries only; dq queries run as before.
- **Unrunnable means failed at its severity, never passed.** Snowflake (held), AWS, `--engine soda`
  and any platform with no live check report each rule by id as `actual: "not executed"`
  (`contract_validation._expression_rules` and `_validate_invariants` are the shared layer; a new
  provider answers `run_invariants` or is listed not executed).
- **An engine's text never reaches output.** `execute_quality_checks` wraps `execute_fn` so an engine
  error is `_EngineError`; the message (`quality_engine.engine_failure`) is the rule, the engine and the
  class. `RuleNotRunnable` is forge's own text and may be shown. Any other exception names its class
  alone, because the rows it read can be in its text.
- **Invariants.** `providers/quality_invariants.py` reads `judge_rules` back as checks.
  `judge_rules(..., table_of=, skip_on_error=)`: `table_of` maps an expose to a table the caller already
  quoted, and an unlisted expose is skipped (`no-table`); `skip_on_error` makes one failing query a
  skipped entry holding the error's class, never its text.
- **A dq rule of `type: condition`** (`RFC-data-rules.md` 1.7; `data_rules/_condition.py`, `_lint.py`
  `conditions`, `_compile.py` `conditions` and `_group_select`) is a FLUID SQL/1 `check` with a share
  (`threshold`, `operator`, turned into an exact band of violating percent that holds when nothing is
  covered) and an optional `group` (`by`, `orderBy`, up to 8 `count`/`sum`/`min`/`max` summaries over
  `all` the group or the rows `before`, read by `check` as extra columns). It compiles to the same
  counts as an invariant `check`, so `judge_rules`, `fluid test` (local DuckDB, BigQuery, Databricks;
  Snowflake, AWS and `--engine soda` list it as not executed), the dbt bridge and the ODCS mapper take
  it; the typed dq engine, `engines/dbt/_test_mapping.partition_rules` and the ODCS typed mapper skip
  it so a rule is never reported twice. Rows that tie on every `orderBy` column come in either order:
  list enough columns to make the order total when the verdict depends on it. Every group name is a
  declared plain column (`validate_ident`, quoted by `fluid_sql.sql_name`) and every filter is printed
  from its tree; the derived table lists the declared columns the rule reads, never `*`; `orderBy`, `min`
  and `max` take no floating-point column; strings group and compare by the engine's collation
  (PostgreSQL's `min` and `max` use `COLLATE "C"`); a vacuous band's measure meets the band, for
  the ODCS `sql` rule and the masking check alike; a lint refusal is `ERR_CONTRACT_DQ_CONDITION`. Pins:
  `tests/data_rules/test_dq_condition_*.py`, `tests/cli/test_fluid_test_dq_condition.py`.
- **References.** `util/column_reference.py` splits the label at the last dot; the head is read against
  the workspace's products (`interpretations`), and two readings are refused. The local resolver
  (`build_runners/_reference_files.choose_expose`) filters candidates by `unreadable_reason`, which looks
  at the binding only (no stat, no env). `fluid validate` runs the same `choose_expose` after
  `open_workspace`, so the two cannot disagree. Unity Catalog foreign keys (`databricks_keys`) read the
  two-part form only.
- Pins: `tests/providers/test_quality_expressions*.py`, `tests/providers/test_quality_engine_errors.py`,
  `tests/cli/test_fluid_test_declared_rules*.py`, `tests/cli/test_fluid_test_invariants.py`,
  `tests/data_rules/test_judge_table_of.py`, `tests/util/test_column_reference.py`,
  `tests/providers/test_local_reference_expose_forms.py`, `tests/cli/test_validate_reference_check.py`.
  Real BigQuery and Databricks runs belong to a release's live validation; CI rows are fake-backed.

## Object-store allow list, project folder, scheme reading (2026-12-10)

- `FLUID_OBJECT_STORE_ALLOWLIST` (`providers/_object_store_policy.py`) is the operator's list of
  `scheme://bucket` entries a contract may open with the operator's credentials. It is checked at
  the one place object stores are attached (`build_runners/duckdb/runner.py::attach_object_store`,
  `_apply_destination_secret` and the source in `_load_extensions` for the acquisition landing), so
  the DuckDB landing, the embedded-SQL build and `fluid verify` share it. Spark, dbt, Kafka Connect,
  the local Iceberg publish, the Athena verify route and OpenTofu cloud applies do not read it yet. Unset means the contract chooses the bucket. Never add a second object-store attach
  that skips `check_object_store_location`. Contract SQL goes through
  `_duckdb_sandbox.py::_refuse_object_store_url_parameters`, which refuses a `?` or `#` on an
  object-store URL always, list or no list.
- URL schemes in a location are read by `util/location_scheme.py` (`url_scheme`, `lower_scheme`),
  never by `startswith("s3://")`. A writer hands on one spelling (lower case).
- `fluid apply` runs in the contract's folder when it is not under the working directory
  (`cli/apply.py::_project_directory`, the rule is `util/project_location.py`, shared with
  `fluid ship`). Paths the operator typed are made absolute first.
- The local planner keys an expose named like an input table `<id>__expose` (the id stays in
  `payload.expose_id`); a cycle left after the sort raises `plan_dependency_cycle`.
- `ci.yml` and `codeql.yml` carry `merge_group`; `tests/test_ci_merge_group.py` keeps every
  pull-request-only expression in step.

## A topic written outside forge-cli (2026-12-09)

- **`exposes[].producer: {kind: external}` says who writes the records, never who creates the topic.**
  Accepted on `kind: topic` and `stream` only (`PRODUCER_MARKER_KINDS`), refused next to a build
  that names the expose in `outputs` (`schema_manager._validate_producer`). A build with no
  `outputs` does not block it and gets a note.
- **One question, one helper.** `util.contract.written_outside_forge(contract, expose_id)` answers
  "does something outside forge-cli write this expose" (the marker, or a Flink or Lakeflow build that
  names it). `declares_external_producer(expose)` is the marker alone, for a reader that holds one
  expose (the local planner). `builds_writing_expose` and `is_externally_run_build` are build-level
  and do not read the marker: nothing names a marked expose, so there is no build to return.
- **A marked expose is never given a path.** The local planner plans nothing for it and logs no
  placeholder; `build_output_exposes` leaves it out of an undeclared build's guess. Verify reports
  it skipped and diff not checked, never passing.
- Pin: `tests/cli/test_producer_marker.py`.

## Kafka topics through OpenTofu (2026-12-09)

- **`kafka` is a companion cloud.** `provider_match.COMPANION_CLOUDS`: `detect_clouds` (automatic
  resolution) drops it beside another cloud and keeps it alone only for a contract with a
  `binding.properties.topic` block; `detect_cloud_declarations` (what `--provider` is checked against)
  always keeps it, and a companion never contradicts another provider. Adding a plain alias would make
  an MSK contract (aws table plus a `platform: kafka` stream) ambiguous and stop it applying through
  OpenTofu. `--provider kafka` is a second pass with its own state (the provider is a state-key
  segment); `fluid ship` has no provider flag, so `apply` prints the command for a mixed contract.
- **The brokers are the operator's.** `iac/providers/kafka.py` reads `KAFKA_BOOTSTRAP_SERVERS` into the
  provider block (the Mongey provider has no environment default for it), refuses a contract
  `location.host` that is not listed, a metadata or link-local address, `KAFKA_SKIP_VERIFY`, a SASL
  credential without TLS (loopback with `FLUID_KAFKA_ALLOW_PLAINTEXT_LOOPBACK=1` excepted) and any
  mechanism but plain and SCRAM. Exact credential names, no `KAFKA_` prefix (the one plugin whose
  `credential_env_prefixes` is empty); the names that decide where a credential goes are in
  `credentials/protected_env.py`.
- **One place knows the block.** `iac/kafka_topics.py` is read by validate (`schema_manager`), the plugin
  and `provider_match`. The Confluent subject emitter is shared as `emit_confluent_subjects`; the kafka
  plugin registers subjects only when no `platform: confluent` expose lets the confluent plugin do it.
- Pins: `tests/iac/test_iac_kafka.py`, `tests/iac/test_kafka_topic_block.py`.

## Links

- **Documentation**: [https://agenticstiger.github.io/forge_docs/](https://agenticstiger.github.io/forge_docs/)
- **PyPI**: [https://pypi.org/project/data-product-forge](https://pypi.org/project/data-product-forge/)
- **Repository**: [https://github.com/Agenticstiger/forge-cli](https://github.com/Agenticstiger/forge-cli)
- **Agent Policy Examples**: `examples/0.7.1/ai-restricted-data.yaml`
- **Policy Validator Source**: `fluid_build/policy/agent_policy.py`
- **Forge AI mode source**: `fluid_build/cli/forge_ai.py`

---

*FLUID Forge — Declarative Data Products for the Agentic Era*
*Copyright 2024–2026 Agentics Transformation Limited — [fluidhq.io](https://fluidhq.io)*
