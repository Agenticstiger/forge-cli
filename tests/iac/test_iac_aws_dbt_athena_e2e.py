# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""dbt-athena against the Glue catalog that the AWS plugin writes, with real OpenTofu and moto.

Iceberg-in-Glue is the mesh interface: dbt-athena reads the tables the plugin declares. Proven
here with the real adapter:

* the profile ``profiles.py::_build_generated_dbt_profile`` writes has every key the adapter
  needs, and ``dbt parse`` accepts it;
* ``dbt compile`` writes the name the plugin gives the table into the model's query, which dbt
  takes from the project and does not look up;
* the adapter's own listing of the Glue database finds the Iceberg table ``tofu apply`` made.

No query runs: moto has no engine behind Athena. What Athena returns is proven on real AWS
(``test_iac_aws_real_e2e.py``).

Skipped unless ``dbt-athena-community``, ``tofu`` and moto's ``server`` extra are installed;
``iac-tests.yml`` Stage 1 installs them and fails if this file only skipped.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict

import pytest
import yaml

from fluid_build.build_runners.dbt.profiles import _build_generated_dbt_profile
from fluid_build.iac import runner
from tests.iac.conftest import aws_iceberg_contract
from tests.iac.test_iac_aws_apply_engine_moto import _boto
from tests.iac.test_iac_lakeformation_tags_moto import (  # noqa: F401 - two are fixtures
    _applied,
    _emit,
    _have_moto_server,
    _init,
    _write,
    moto_endpoint,
    tofu_env,
)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.provider,
    pytest.mark.aws,
    pytest.mark.slow,
]


def _have_dbt_athena() -> bool:
    try:
        import dbt.adapters.athena  # noqa: F401
        from dbt.cli.main import dbtRunner  # noqa: F401

        return True
    except Exception:  # noqa: BLE001
        return False


_HAVE_DBT_ATHENA = _have_dbt_athena()
_DBT_SKIP_REASON = "needs dbt-athena-community + dbt-core installed in the venv"
_NO_CATALOG = runner.tofu_path() is None or not _have_moto_server()
_CATALOG_SKIP_REASON = "needs `tofu` on PATH + moto server extra (pip install 'moto[glue,server]')"


# ---------------------------------------------------------------------------
# Helpers — build a minimal dbt project on disk
# ---------------------------------------------------------------------------


def _athena_runtime_resources(bucket: str, *, glue_database: str) -> Dict[str, Any]:
    """The ``build.execution.runtime.resources`` block a contract authors to
    target dbt-athena. Matches the Phase 0 profile generator's input shape.
    """
    return {
        "s3_staging_dir": f"s3://{bucket}/athena-staging/",
        "s3_data_dir": f"s3://{bucket}/iceberg/{glue_database}/",
        "region": "us-east-1",
        "schema": glue_database,  # Athena uses the Glue database as schema
    }


def _generate_profile(profile_name: str, bucket: str, *, glue_database: str) -> Dict[str, Any]:
    """Emit a dbt-athena profile from a synthetic contract build block.

    Goes through the production profile generator (``_build_generated_dbt_profile``)
    so the profile dict is exactly what ``fluid apply --mode amend-and-build``
    would write at runtime.
    """
    build = {
        "execution": {
            "runtime": {
                "platform": "athena",
                "resources": _athena_runtime_resources(bucket, glue_database=glue_database),
            }
        },
        "properties": {},
    }
    profile = _build_generated_dbt_profile(build, {"profile": profile_name})
    assert profile is not None, "profile generator returned None for platform=athena"
    return profile


def _scaffold_dbt_project(
    root: Path,
    *,
    profile_name: str,
    profile: Dict[str, Any],
    glue_database: str,
    glue_table: str,
    model_sql: str,
) -> tuple[Path, Path]:
    """Write a minimal dbt project + profiles dir.

    Returns ``(project_dir, profiles_dir)``. The project has one model and
    a ``sources.yml`` declaring the Glue table as a source so ``dbt compile``
    resolves it through the catalog.
    """
    profiles_dir = root / "dbt_profiles"
    profiles_dir.mkdir()
    (profiles_dir / "profiles.yml").write_text(yaml.safe_dump(profile), encoding="utf-8")

    project_dir = root / "dbt_project"
    project_dir.mkdir()
    (project_dir / "dbt_project.yml").write_text(
        yaml.safe_dump(
            {
                "name": "fluid_iac_test",
                "profile": profile_name,
                "version": "1.0.0",
                "config-version": 2,
                "model-paths": ["models"],
                "models": {"fluid_iac_test": {"+materialized": "view"}},
            }
        ),
        encoding="utf-8",
    )
    models_dir = project_dir / "models"
    models_dir.mkdir()
    (models_dir / "sources.yml").write_text(
        yaml.safe_dump(
            {
                "version": 2,
                "sources": [
                    {
                        "name": glue_database,
                        "schema": glue_database,
                        "tables": [{"name": glue_table}],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (models_dir / "events_view.sql").write_text(model_sql, encoding="utf-8")
    return project_dir, profiles_dir


def _dbt_invoke(args: list, project_dir: Path, profiles_dir: Path, endpoint: str):
    """Invoke dbt in-process with every AWS endpoint at ``endpoint``.

    Returns the ``dbtRunnerResult`` so the caller can assert ``.success``
    and ``.exception``. dbt-athena reads AWS endpoints from boto3, which
    honours ``AWS_ENDPOINT_URL_*`` overrides — set those so every call
    goes to moto instead of real AWS.
    """
    import os

    from dbt.cli.main import dbtRunner

    saved_env = {
        k: os.environ.get(k)
        for k in (
            "AWS_ACCESS_KEY_ID",
            "AWS_SECRET_ACCESS_KEY",
            "AWS_SESSION_TOKEN",
            "AWS_DEFAULT_REGION",
            "AWS_REGION",
            "AWS_ENDPOINT_URL",
            "AWS_ENDPOINT_URL_S3",
            "AWS_ENDPOINT_URL_ATHENA",
            "AWS_ENDPOINT_URL_GLUE",
            "AWS_ENDPOINT_URL_STS",
            "DBT_PROFILES_DIR",
        )
    }
    os.environ.update(
        {
            "AWS_ACCESS_KEY_ID": "test",
            "AWS_SECRET_ACCESS_KEY": "test",
            "AWS_DEFAULT_REGION": "us-east-1",
            "AWS_REGION": "us-east-1",
            "AWS_ENDPOINT_URL": endpoint,
            "AWS_ENDPOINT_URL_S3": endpoint,
            "AWS_ENDPOINT_URL_ATHENA": endpoint,
            "AWS_ENDPOINT_URL_GLUE": endpoint,
            "AWS_ENDPOINT_URL_STS": endpoint,
            "DBT_PROFILES_DIR": str(profiles_dir),
        }
    )
    os.environ.pop("AWS_SESSION_TOKEN", None)  # dummy creds; no real session
    try:
        runner = dbtRunner()
        return runner.invoke(args + ["--project-dir", str(project_dir)])
    finally:
        for k, v in saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


# ---------------------------------------------------------------------------
# Layer A — profile shape against the real dbt-athena adapter (offline-friendly)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not _HAVE_DBT_ATHENA, reason=_DBT_SKIP_REASON)
def test_generated_profile_carries_every_dbt_athena_required_key():
    """The profile dict the production generator emits has every key
    dbt-athena's :class:`AthenaCredentials` requires — proves there's no
    drift between the Phase 0 generator and the live adapter."""
    profile = _generate_profile("fluid_iac_test", "fluid-dbt-bucket", glue_database="silver")
    output = profile["fluid_iac_test"]["outputs"]["dev"]
    # Required by dbt-athena-community 1.10:
    for key in ("type", "s3_staging_dir", "region_name", "database", "schema", "threads"):
        assert key in output, f"dbt-athena profile missing required key {key!r}"
    assert output["type"] == "athena"
    # Iceberg-aware path: ``s3_data_dir`` is what dbt-athena uses as the
    # default ``external_location`` for Iceberg materialisations.
    assert output["s3_data_dir"].startswith("s3://"), output


@pytest.mark.skipif(not _HAVE_DBT_ATHENA, reason=_DBT_SKIP_REASON)
def test_dbt_parse_accepts_generated_profile(tmp_path):
    """``dbt parse`` validates ``profiles.yml`` against the adapter's
    credentials schema. A parse success proves the generated profile
    dict is shape-valid for dbt-athena-community."""
    profile_name = "fluid_iac_test"
    profile = _generate_profile(profile_name, "fluid-dbt-bucket", glue_database="silver")
    project_dir, profiles_dir = _scaffold_dbt_project(
        tmp_path,
        profile_name=profile_name,
        profile=profile,
        glue_database="silver",
        glue_table="events",
        model_sql="select 1 as one",
    )
    # ``parse`` does not connect to Athena — it just validates YAML and
    # builds the manifest. A clean parse means the profile shape is good.
    result = _dbt_invoke(["parse"], project_dir, profiles_dir, endpoint="http://127.0.0.1:9")
    assert result.success, f"dbt parse failed: {result.exception}"


# ---------------------------------------------------------------------------
# Layer B and C: dbt over a table that ``tofu apply`` made
# ---------------------------------------------------------------------------

_LISTS_THE_TABLE = """{% macro list_catalog() %}
  {% set schema = api.Relation.create(database='awsdatacatalog', schema='garden') %}
  {% set found = adapter.list_relations_without_caching(schema) | map(attribute='identifier') %}
  {% set names = found | list %}
  {% if names != ['beds'] %}
    {{ exceptions.raise_compiler_error('the catalog lists ' ~ names) }}
  {% endif %}
{% endmacro %}
"""


@pytest.fixture
def garden(
    moto_endpoint: str,  # noqa: F811 - the fixture
    tofu_env: Dict[str, str],  # noqa: F811 - the fixture
    tmp_path: Path,
) -> tuple[Path, Path]:
    """A dbt project whose source is the Iceberg table ``garden.beds``, applied to moto."""
    contract = aws_iceberg_contract("garden-lake", database="garden", table="beds", cid="garden")
    workdir = tmp_path / "tofu"
    _write(_emit(contract, moto_endpoint), workdir, moto_endpoint)
    _init(workdir, tofu_env)
    _applied(workdir, tofu_env)
    made = _boto("glue", moto_endpoint).get_table(DatabaseName="garden", Name="beds")
    assert made["Table"]["Parameters"]["table_type"] == "ICEBERG"
    project_dir, profiles_dir = _scaffold_dbt_project(
        tmp_path,
        profile_name="garden",
        profile=_generate_profile("garden", "garden-lake", glue_database="garden"),
        glue_database="garden",
        glue_table="beds",
        model_sql="select * from {{ source('garden', 'beds') }}\n",
    )
    (project_dir / "macros").mkdir()
    (project_dir / "macros" / "list_catalog.sql").write_text(_LISTS_THE_TABLE, encoding="utf-8")
    return project_dir, profiles_dir


_NEEDS_BOTH = [
    pytest.mark.skipif(not _HAVE_DBT_ATHENA, reason=_DBT_SKIP_REASON),
    pytest.mark.skipif(_NO_CATALOG, reason=_CATALOG_SKIP_REASON),
]


class TestOverAnAppliedTable:
    pytestmark = _NEEDS_BOTH

    def test_a_model_compiles_to_the_table(
        self, garden: tuple[Path, Path], moto_endpoint: str  # noqa: F811 - the fixture
    ) -> None:
        project_dir, profiles_dir = garden

        result = _dbt_invoke(["compile"], project_dir, profiles_dir, moto_endpoint)

        assert result.success, f"dbt compile failed: {result.exception}"
        (compiled,) = (project_dir / "target" / "compiled").rglob("events_view.sql")
        assert '"awsdatacatalog"."garden"."beds"' in compiled.read_text(encoding="utf-8")

    def test_the_adapter_lists_the_table(
        self, garden: tuple[Path, Path], moto_endpoint: str  # noqa: F811 - the fixture
    ) -> None:
        project_dir, profiles_dir = garden

        result = _dbt_invoke(
            ["run-operation", "list_catalog"], project_dir, profiles_dir, moto_endpoint
        )

        assert result.success, f"dbt run-operation failed: {result.exception}"


# ---------------------------------------------------------------------------
# Layer D — dbt-glue profile shape (mirrors Layer A for the alternate adapter)
# ---------------------------------------------------------------------------


def test_generated_dbt_glue_profile_carries_required_keys():
    """The dbt-glue profile branch produces a profile with every key the
    aws-samples ``dbt-glue`` adapter expects.

    dbt-glue is not installed by default (the adapter's Spark deps are
    heavy), so this is a dict-shape assertion rather than a live parse.
    Phase 0 unit tests already cover individual field correctness; this
    test pins the full surface in one place.
    """
    build = {
        "execution": {
            "runtime": {
                "platform": "glue",
                "resources": {
                    "role_arn": "arn:aws:iam::000000000000:role/GlueInteractive",
                    "region": "us-east-1",
                    "schema": "silver_dbt",
                    "workers": 5,
                    "worker_type": "G.1X",
                },
            }
        },
        "properties": {},
    }
    profile = _build_generated_dbt_profile(build, {"profile": "iac_glue"})
    assert profile is not None
    output = profile["iac_glue"]["outputs"]["dev"]
    for key in (
        "type",
        "role_arn",
        "region",
        "schema",
        "workers",
        "worker_type",
        "session_provisioning_timeout_in_seconds",
    ):
        assert key in output, f"dbt-glue profile missing required key {key!r}"
    assert output["type"] == "glue"
    # Canonical worker_type values; G.1X is the safe default in our generator.
    assert output["worker_type"] in ("Standard", "G.1X", "G.2X")
    # The upstream sample defaults timeout to 20 s; our generator bumps to
    # 240 s because 20 s is too low for cold interactive sessions.
    assert output["session_provisioning_timeout_in_seconds"] >= 60
