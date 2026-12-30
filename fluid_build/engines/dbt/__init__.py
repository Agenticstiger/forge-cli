# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt transformation engine — generates dbt projects from FLUID contracts."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from ..base import (
    GenerationResult,
    Severity,
    TransformationEngine,
    TransformationIntent,
    ValidationIssue,
)
from ..registry import register_engine
from ._capabilities import LEGACY, DbtCapabilities
from .catalogs_yml import generate_catalogs_yml
from .models import generate_models
from .profiles import generate_profiles, misplaced_tables
from .project_yml import generate_project_yml
from .schema_yml import generate_schema_yml
from .sources import generate_sources, generate_sources_from_logical_model

try:
    from fluid_build.util.contract import build_pattern, get_build_engine, get_exposes
except ImportError:  # pragma: no cover

    def get_build_engine(build):
        return build.get("engine") or build.get("type")

    def get_exposes(contract):
        return contract.get("exposes", [])


@register_engine
class DbtEngine(TransformationEngine):
    """Generates a complete dbt project from a FLUID contract."""

    name = "dbt"
    supported_patterns = ("hybrid-reference", "embedded-logic", "multi-stage")
    #: dbt resolves consumes[] into models/sources.yml -- see engines/dbt/sources.py.
    wires_consumes = True

    def generate(
        self,
        contract: Dict[str, Any],
        build: Dict[str, Any],
        *,
        build_index: int = 0,
        schema_context: Optional[Dict[str, Any]] = None,
        transformation_intent: Optional[TransformationIntent] = None,
        workspace_root: Optional[Path] = None,
        output_dir: Optional[Path] = None,
        mesh_hub: Optional[str] = None,
        model_contracts: bool = False,
        tests_key: Optional[str] = None,
        capabilities: Optional[DbtCapabilities] = None,
        own_folder: bool = False,
    ) -> GenerationResult:
        """Generate the dbt project files for one build.

        ``own_folder`` says that ``output_dir`` takes the files of no other build
        (``_exposes.models_beside``).

        ``tests_key`` selects the YAML key data tests attach under —
        ``"tests"`` (legacy, default; the only spelling dbt-core <1.8
        understands) or ``"data_tests"`` (dbt-core >=1.8; required by the
        strict-parsing Fusion engine). Resolved at the CLI layer from the
        detected dbt binary; threaded here as a plain string because
        ``engines/`` must not import ``build_runners`` (import tiering).

        ``capabilities`` says which of the v2-corrected YAML shapes the
        target engine actually honours — see ``_capabilities``. It arrives
        the same way and for the same tiering reason. ``None`` means "we
        could not tell", which resolves to the legacy shapes: those parse on
        every dbt 1.x, and a consumer really running v2 has a v2 binary on
        PATH for the detector to find.
        """
        caps = capabilities if capabilities is not None else LEGACY
        files: GenerationResult = {}

        # dbt_project.yml
        files["dbt_project.yml"] = generate_project_yml(contract, build)

        # catalogs.yml, only when the contract exposes an Iceberg table on an
        # adapter whose shape we have verified. dbt writes the table entry but
        # not the external volume or catalog integration behind it, so this
        # points dbt at what `fluid apply` provisions.
        catalogs_content = generate_catalogs_yml(contract, build)
        if catalogs_content:
            files["catalogs.yml"] = catalogs_content

        # models/sources.yml — when a workspace_root is supplied we walk it
        # looking for upstream contracts so ``sources.yml`` can point at the
        # real database/schema/table rather than env_var placeholders.
        sources_content = generate_sources(
            contract,
            schema_context=schema_context,
            workspace_root=workspace_root,
            tests_key=tests_key,
            capabilities=caps,
            build=build,
        )
        if sources_content:
            files["models/sources.yml"] = sources_content
        elif transformation_intent and transformation_intent.user_data_model:
            logical_sources = generate_sources_from_logical_model(
                transformation_intent.user_data_model
            )
            if logical_sources:
                files["models/sources.yml"] = logical_sources

        # SQL model files. The skeleton casts resolve through the same
        # adapter table as the model-contract ``data_type`` below — the two
        # halves of one generated project must agree or a fresh
        # ``--model-contracts`` project fails its own contract on first run.
        from . import _types as _types

        adapter = _types.adapter_for_build(build, contract)

        from . import _placeholder
        from ._exposes import (
            _dbt_writers,
            models_beside,
            models_named_like_exposes,
            not_of,
            written_beside,
        )
        from ._pins import FolderPins

        absent = not_of(contract, build)
        model_files = generate_models(
            contract,
            build,
            schema_context=schema_context,
            transformation_intent=transformation_intent,
            adapter=adapter,
            elsewhere=absent,
        )
        files.update(model_files)
        if any("fluid_placeholder(" in text for text in model_files.values()):
            files[_placeholder.MACRO_PATH] = _placeholder.MACRO
        if adapter == "bigquery":
            from fluid_build.iac.providers.gcp import bigquery_table_name

            from ._own_place import governed_bigquery_models, governed_bigquery_refusal

            sql_of = {path.rsplit("/", 1)[-1]: text for path, text in model_files.items()}
            for expose_id, expose in governed_bigquery_models(contract, build):
                # A modelling layout names the model after the table.
                own = sql_of.get(f"{expose_id}.sql") or sql_of.get(
                    f"{bigquery_table_name(expose)}.sql", ""
                )
                refusal = governed_bigquery_refusal(expose, expose_id, own)
                if refusal:
                    raise ValueError(refusal)

        # The model names this generation actually wrote. Both schema.yml and
        # semantic_models.yml name their entries after the *expose*, while the
        # intent / multi-stage / embedded-logic emitters name their files from
        # *stage* names -- so on those paths both would describe models nobody
        # emitted. dbt rejects the dangling semantic ref outright but only
        # WARNS on the schema.yml one (NoNodeForYamlKey/dbt1089), which is why
        # that half went unnoticed: the tests it declared silently never ran.
        _emitted_model_names = {
            path.rsplit("/", 1)[-1][: -len(".sql")]
            for path in files
            if path.startswith("models/") and path.endswith(".sql")
        }
        own_place: Set[str] = set()
        if adapter == "bigquery":
            from ._own_place import place_keys

            own_place = {
                path.rsplit("/", 1)[-1][: -len(".sql")]
                for path, sql in files.items()
                if path.startswith("models/") and path.endswith(".sql") and place_keys(sql)
            }
        from ._table_writers import left_to_another_build, say_tables

        # A stage may be named after an expose the build's outputs do not list.
        named = _emitted_model_names & absent
        absent -= _emitted_model_names
        # The models another dbt build or the author put into the same folder keep their
        # entries, which this run writes again. Refusing them is not this run's to do.
        not_written = absent
        beside = models_beside(contract, build, output_dir, own_folder=own_folder)
        kept = models_named_like_exposes(contract, build, output_dir, own_folder=own_folder)
        kept -= beside | _emitted_model_names
        beside |= kept
        _emitted_model_names |= beside
        absent -= beside
        # None of them gets the name of a table that only another build writes. A model of
        # another dbt build in this folder is that build's.
        theirs = frozenset(_dbt_writers(contract, build, own_folder) if beside else ())
        if beside and adapter == "databricks":
            theirs = written_beside(contract, build, own_folder)
        left = left_to_another_build(contract, build, named | (beside - theirs))

        # models/<layer>/schema.yml — per-model dbt tests. We skip this
        # when a modeling technique is set because the staged builder owns
        # the model set under that path; emitting a generic schema.yml here
        # can collide with provider-authored or scaffold-authored model docs.
        from ._databricks_names import names_on_disk, warn_of_layout

        technique = transformation_intent.data_modeling_technique if transformation_intent else None
        layout = technique in {"data_vault_2", "dimensional"}
        pins = FolderPins(contract, build, output_dir, own_folder=own_folder)
        if not layout:
            # ``--model-contracts`` (opt-in): emit dbt model contracts on the
            # expose models. data_type must be adapter-correct (BigQuery has
            # no varchar), so resolve the adapter from the build's platform.
            schema_files = generate_schema_yml(
                contract,
                mesh_hub=mesh_hub,
                model_contracts=model_contracts,
                adapter=adapter,
                tests_key=tests_key,
                capabilities=caps,
                emitted_models=_emitted_model_names,
                build=build,
                elsewhere=absent,
                on_disk=(
                    names_on_disk(output_dir, _emitted_model_names)
                    if adapter == "databricks"
                    else frozenset()
                ),
                own_place=own_place,
                left=left,
                misplaced=misplaced_tables(contract, build) if adapter == "databricks" else {},
                beside=pins.tied_again(files),
            )
            files.update(schema_files)
            # A uniqueness rule over several columns is a forge-owned generic test: the
            # project carries its macro (dbt loads a generic test only from a macro path).
            from ._test_mapping import (
                ACCEPTED_SHARE_MACRO,
                ACCEPTED_SHARE_MACRO_FILE,
                ACCEPTED_SHARE_TEST_NAME,
                UNIQUE_COMBINATION_MACRO,
                UNIQUE_COMBINATION_MACRO_FILE,
                UNIQUE_COMBINATION_TEST_NAME,
            )

            if any(UNIQUE_COMBINATION_TEST_NAME in text for text in schema_files.values()):
                files[f"macros/{UNIQUE_COMBINATION_MACRO_FILE}"] = UNIQUE_COMBINATION_MACRO
            # So is a valid_values rule that allows a share of other values.
            if any(ACCEPTED_SHARE_TEST_NAME in text for text in schema_files.values()):
                files[f"macros/{ACCEPTED_SHARE_MACRO_FILE}"] = ACCEPTED_SHARE_MACRO
        else:
            # DV2 / dimensional techniques own schema.yml themselves: a governed BigQuery
            # table cannot be aliased there, so it must be built by a model named after it.
            # A Snowflake model named after a declared table is pinned to it through
            # dbt_project.yml instead, where dbt reads a model's own entry.
            from ._bigquery_layout import layout_pins as bigquery_layout_pins
            from .project_yml import pin_models
            from .schema_yml import (
                pinned_model_macros,
                refuse_unaliased_governed,
                snowflake_layout_pins,
            )

            refuse_unaliased_governed(
                contract,
                adapter=adapter,
                emitted_models=_emitted_model_names,
                build=build,
                elsewhere=not_written,
            )
            if adapter == "databricks":
                warn_of_layout(contract, emitted_models=_emitted_model_names, elsewhere=not_written)
            layout_pins = (
                snowflake_layout_pins(contract, emitted_models=_emitted_model_names, build=build)
                if adapter == "snowflake"
                else {}
            )
            paths = {
                path.rsplit("/", 1)[-1][: -len(".sql")]: path
                for path in files
                if path.startswith("models/") and path.endswith(".sql")
            }
            table_pins = (
                bigquery_layout_pins(
                    contract,
                    build=build,
                    written=set(paths),
                    beside=beside,
                    own_place=own_place,
                )
                if adapter == "bigquery"
                else layout_pins
            )
            if table_pins:
                files["dbt_project.yml"] = pin_models(
                    files["dbt_project.yml"],
                    {
                        paths[model]: config
                        for model, config in table_pins.items()
                        if model in paths
                    },
                )
            if layout_pins:
                files.update(pinned_model_macros(sorted(layout_pins)))
            if mesh_hub:
                # dependencies.yml is orthogonal to schema.yml, so we still
                # emit it when mesh_hub is set.
                from .schema_yml import _mesh_only_output

                files.update(_mesh_only_output(mesh_hub))

        pins.refuse_untied(files, on_snowflake=adapter == "snowflake", layout=layout)

        # profiles.yml
        profiles_content = generate_profiles(contract, build, output_dir=output_dir)
        if profiles_content:
            files["profiles.yml"] = profiles_content

        # models/semantic_models.yml — MetricFlow bridge from the contract's
        # exposes[*].semantics block (entities/measures/dimensions/metrics).
        # Graceful no-op when no expose carries semantics.
        from .semantic_models import generate_semantic_models

        # Reuses the set computed above, before schema.yml: a semantic model
        # refs ``ref('<exposeId>')`` and dbt rejects the project outright when
        # that node is missing.
        files.update(
            generate_semantic_models(
                contract, emitted_models=_emitted_model_names, elsewhere=absent
            )
        )

        # packages.yml — pin the dbt packages any emitted test/model actually
        # references (dbt_utils / dbt_expectations), so the project passes
        # `dbt deps` + `dbt parse` out of the box. Emitted only when needed;
        # folds into dependencies.yml when --mesh-hub emitted one (dbt forbids
        # the two files coexisting); never clobbers a user-managed file.
        # Runs last so the namespace scan sees every generated file.
        from .packages_yml import inject_package_pins

        inject_package_pins(files, output_dir=output_dir)

        say_tables(files, contract, build, adapter, left, output_dir)
        return files

    def validate(
        self,
        contract: Dict[str, Any],
        build: Dict[str, Any],
    ) -> List[ValidationIssue]:
        from fluid_build.util.dbt_engine import is_dbt_engine

        from . import _types as _types

        issues: List[ValidationIssue] = []

        engine = get_build_engine(build)
        if engine and not is_dbt_engine(engine):
            issues.append(
                ValidationIssue(
                    message=f"Engine '{engine}' is not a dbt variant",
                    severity=Severity.ERROR,
                    field="builds[].engine",
                )
            )
        for is_error, message in _types.engine_issues(build, contract):
            severity = Severity.ERROR if is_error else Severity.WARNING
            issues.append(ValidationIssue(message, severity, field="builds[].engine"))

        pattern = build_pattern(build)
        if pattern not in self.supported_patterns:
            issues.append(
                ValidationIssue(
                    message=f"Pattern '{pattern}' is not supported by the dbt engine",
                    severity=Severity.ERROR,
                    field="builds[].pattern",
                )
            )

        exposes = get_exposes(contract)
        if not exposes:
            issues.append(
                ValidationIssue(
                    message="Contract has no exposes[] — dbt needs at least one output to generate models",
                    severity=Severity.WARNING,
                    field="exposes",
                )
            )

        return issues
