# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The dbt runner's generated profile carries a contract's text as text.

dbt renders every string of ``profiles.yml`` as Jinja, so a value written as
``{{ env_var('NAME') }}`` is a read of the environment when dbt loads the profile, and
``dbt debug`` and dbt's errors print what it read. The values a contract chooses
(``execution.runtime.resources`` and the properties the profile reads) are written as the
text they are on every platform, a variable the contract names for one is never a credential,
and the secrets the profile names by reference (``env_var('PGPASSWORD')``) are still read by dbt.
dbt also reads a ``DBT_ENV_SECRET_`` variable out of text written in its secret marker, with no
Jinja, so a value that holds the prefix ``DBT_ENV_SECRET`` is refused.
"""

from __future__ import annotations

import contextvars
import json
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List

import jinja2
import pytest
import yaml

from fluid_build.build_runners.dbt.profiles import (
    DbtProfileError,
    _build_generated_dbt_profile,
    _create_temp_dbt_profiles_dir,
)
from fluid_build.build_runners.dbt.runner import _profile_name_value
from tests.build_runners.test_dbt_profile_contract_values import (
    SECRET,
    _build,
    _clean_env,  # noqa: F401  (an autouse fixture: the environment these tests start from)
    _output,
    _shown,
)

pytestmark = pytest.mark.unit

RESOURCES = "execution.runtime.resources"
PROPERTIES = "build.properties"

#: Text dbt would run: read a variable, call it inside text, run a statement, drop a comment.
JINJA = {
    "env_var call": "{{ env_var('AUDIT_X') }}",
    "call inside text": "a{{ env_var('AUDIT_X') ~ 'b' }}c",
    "statement": "{% set x = env_var('AUDIT_X') %}{{ x }}",
    "comment": "{# note #}",
}
#: The same without a quote, for the glue fields that already refuse one.
NO_QUOTES = {"sum": "{{ 7 * 6 }}", "block": "{% if 1 %}x{% endif %}", "comment": "{# note #}"}

#: A name the redactor's rule flags, a name only the dotenv policy's suffix rule flags, and one
#: neither flags that the profile itself reads as a credential (the BigQuery service account key).
CREDENTIAL_NAMES = ["AUDIT_TOKEN", "DATABRICKS_PAT", "GCP_SERVICE_ACCOUNT_JSON"]


@dataclass(frozen=True)
class Position:
    """A place a contract's text reaches the generated profile."""

    platform: str
    source: str
    key: str
    out: str
    #: Other resources the platform needs before it writes this field.
    extra: Dict[str, Any] = field(default_factory=dict)
    env: Dict[str, str] = field(default_factory=dict)
    texts: Dict[str, str] = field(default_factory=lambda: JINJA)
    #: The value the profile holds for a contract value ``text``.
    shape: Callable[[str], str] = lambda text: text

    @property
    def id(self) -> str:
        return f"{self.platform}-{self.source.rsplit('.', 1)[-1]}-{self.key}-{self.out}"


IAM = {"REDSHIFT_IAM_PROFILE": "p"}
#: Without a project the BigQuery profile is refused.
BIGQUERY = {"GOOGLE_CLOUD_PROJECT": "library"}
DATABRICKS = {"DATABRICKS_HOST": "operator.example.com", "DATABRICKS_TOKEN": SECRET}
GLUE = {"texts": NO_QUOTES}

POSITIONS = [
    Position("snowflake", RESOURCES, "database", "database"),
    Position("snowflake", RESOURCES, "warehouse", "warehouse"),
    Position("snowflake", RESOURCES, "schema", "schema"),
    Position("snowflake", RESOURCES, "role", "role"),
    Position("bigquery", RESOURCES, "project", "project"),
    Position("bigquery", RESOURCES, "dataset", "dataset", env=BIGQUERY),
    Position("bigquery", RESOURCES, "location", "location", env=BIGQUERY),
    Position("athena", RESOURCES, "s3_staging_dir", "s3_staging_dir"),
    Position("athena", PROPERTIES, "s3_staging_dir", "s3_staging_dir"),
    Position("athena", RESOURCES, "s3_data_dir", "s3_data_dir"),
    Position("athena", PROPERTIES, "s3_data_dir", "s3_data_dir"),
    Position("athena", RESOURCES, "region", "region_name"),
    Position("athena", RESOURCES, "region_name", "region_name"),
    Position("athena", RESOURCES, "database", "database"),
    Position("athena", RESOURCES, "schema", "schema"),
    Position("athena", RESOURCES, "glue_database", "schema"),
    Position("athena", RESOURCES, "aws_profile_name", "aws_profile_name"),
    Position("athena", RESOURCES, "work_group", "work_group"),
    Position("glue", RESOURCES, "role_arn", "role_arn"),
    Position("glue", RESOURCES, "region", "region"),
    Position("glue", RESOURCES, "worker_type", "worker_type"),
    Position("glue", PROPERTIES, "worker_type", "worker_type"),
    Position("glue", RESOURCES, "glue_version", "glue_version"),
    Position("glue", RESOURCES, "schema", "schema", **GLUE),
    Position("glue", RESOURCES, "glue_database", "schema", **GLUE),
    Position("glue", RESOURCES, "location", "location", **GLUE),
    Position("redshift", RESOURCES, "user", "user"),
    Position("redshift", RESOURCES, "database", "dbname"),
    Position("redshift", RESOURCES, "schema", "schema"),
    Position("redshift", RESOURCES, "cluster_id", "cluster_id", env=IAM),
    Position("redshift", RESOURCES, "workgroup", "serverless_work_group", env=IAM),
    Position("redshift", RESOURCES, "region", "region", extra={"cluster_id": "c1"}, env=IAM),
    Position("redshift", RESOURCES, "serverless_work_group", "serverless_work_group", env=IAM),
    Position(
        "redshift",
        RESOURCES,
        "account_id",
        "serverless_acct_id",
        extra={"workgroup": "wg", "region": "us-east-1"},
        env=IAM,
    ),
    Position(
        "redshift",
        RESOURCES,
        "account_id",
        "host",
        extra={"workgroup": "wg", "region": "us-east-1"},
        env=IAM,
        shape=lambda text: f"wg.{text}.us-east-1.redshift-serverless.amazonaws.com",
    ),
    Position(
        "redshift",
        RESOURCES,
        "serverless_acct_id",
        "serverless_acct_id",
        extra={"workgroup": "wg", "region": "us-east-1"},
        env=IAM,
    ),
    Position("postgres", RESOURCES, "user", "user"),
    Position("postgres", RESOURCES, "database", "dbname"),
    Position("postgres", RESOURCES, "schema", "schema"),
    Position("postgres", RESOURCES, "sslmode", "sslmode"),
    Position("postgres", PROPERTIES, "target", "@target"),
    Position("databricks", RESOURCES, "http_path", "http_path", env=DATABRICKS),
    # The other names the same platforms go by.
    Position("gcp", RESOURCES, "dataset", "dataset", env=BIGQUERY),
    Position("aws-athena", RESOURCES, "schema", "schema"),
    Position("aws-glue", RESOURCES, "role_arn", "role_arn"),
    Position("aws", RESOURCES, "schema", "schema"),
    Position("postgresql", RESOURCES, "schema", "schema"),
]

#: Fields the profile reads as numbers: a credential placeholder is refused when the field is read,
#: before the number is.
NUMBERS = [
    ("snowflake", "threads"),
    ("redshift", "port"),
    ("redshift", "retries"),
    ("redshift", "connect_timeout"),
    ("postgres", "port"),
    ("glue", "workers"),
    ("glue", "session_provisioning_timeout_in_seconds"),
]

#: Text dbt reads as a secret variable (``SecretRenderer``): its marker around the name of one, and
#: the name of one on its own. The build, the variables it needs, and the profile field that holds it.
MARKER = "$$$DBT_SECRET_START$$$DBT_ENV_SECRET_PW$$$DBT_SECRET_END$$$"
MARKED = {
    "a resource value": (_build("postgres", user=MARKER), {}, "user"),
    "a resource value dbt would escape": (
        _build("snowflake", database="{{ x }}" + MARKER),
        {},
        "database",
    ),
    "a variable the contract names": (
        _build("redshift", schema="{{ env.PICKED }}"),
        {"PICKED": MARKER},
        "schema",
    ),
    "a build property": ({**_build("postgres"), "properties": {"target": MARKER}}, {}, "target"),
    "the environment": (_build("postgres"), {"PGHOST": MARKER}, "host"),
    "the name of a secret variable": (
        _build("bigquery", dataset="DBT_ENV_SECRET_PW"),
        BIGQUERY,
        "dataset",
    ),
    "a value nested in a mapping and a list": (
        _build("bigquery"),
        {**BIGQUERY, "GCP_SERVICE_ACCOUNT_JSON": json.dumps({"outer": {"inner": [MARKER]}})},
        "keyfile_json",
    ),
    # A contract is YAML, and YAML can write bytes (``!!binary``) and a set (``!!set``): the profile
    # writes them as text, so the check reads the text the profile holds.
    "a bytes value": (_build("snowflake", role=MARKER.encode()), {}, "role"),
    "a set value": (_build("snowflake", warehouse={MARKER}), {}, "warehouse"),
}

#: One position of every platform, for the paths that write a file.
FILE_POSITIONS = list({position.platform: position for position in POSITIONS}.values())

TEXT_CASES = [
    pytest.param(position, text, id=f"{position.id}-{label}")
    for position in POSITIONS
    for label, text in position.texts.items()
]


def build_for(position: Position, value: str) -> Dict[str, Any]:
    """The build that writes ``value`` at ``position``."""
    resources = dict(position.extra)
    if position.source == RESOURCES:
        resources[position.key] = value
    build = _build(position.platform, **resources)
    if position.source == PROPERTIES:
        build["properties"] = {position.key: value}
    return build


def carried(profile: Dict[str, Any], position: Position) -> Any:
    """What the profile holds at ``position``."""
    (only,) = profile.values()
    return only["target"] if position.out == "@target" else _output(profile)[position.out]


def rendered_by_dbt(profile: Dict[str, Any]) -> Dict[str, Any]:
    """``profile`` as dbt's own renderer reads it, ``env_var`` included. dbt reads its invocation
    context for that, so it is set in a copy of this context, and no later test runs with it."""
    renderer = pytest.importorskip("dbt.config.renderer")
    context = pytest.importorskip("dbt_common.context")
    copied = contextvars.copy_context()
    copied.run(context.set_invocation_context, os.environ)
    return copied.run(renderer.ProfileRenderer({}).render_data, profile)


def render_like_dbt(value: Any, calls: List[str]) -> str:
    """What dbt renders ``value`` to; ``calls`` collects the variables its ``env_var`` is asked for."""

    def env_var(name: str, default: str = "") -> str:
        calls.append(name)
        return "READ-" + name

    return jinja2.Environment().from_string(str(value)).render(env_var=env_var)


def first_text(position: Position) -> str:
    """The first of the texts that ``position`` takes."""
    return next(iter(position.texts.values()))


def written(build: Dict[str, Any]) -> Dict[str, Any]:
    """The profile ``fluid apply`` writes for ``build``, read back from its file."""
    profiles_dir, temp_dir = _create_temp_dbt_profiles_dir(build, {"profile": "p"})
    try:
        return yaml.safe_load((profiles_dir / "profiles.yml").read_text(encoding="utf-8"))
    finally:
        temp_dir.cleanup()


@pytest.mark.parametrize(("position", "text"), TEXT_CASES)
def test_contract_text_is_written_as_text(
    position: Position, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in position.env.items():
        monkeypatch.setenv(name, value)
    calls: List[str] = []

    profile = _build_generated_dbt_profile(build_for(position, text), {"profile": "p"})

    assert render_like_dbt(carried(profile, position), calls) == position.shape(text)
    assert calls == []


@pytest.mark.parametrize("position", POSITIONS, ids=lambda position: position.id)
def test_plain_values_are_written_as_before(
    position: Position, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in position.env.items():
        monkeypatch.setenv(name, value)

    profile = _build_generated_dbt_profile(build_for(position, "plain_value"), {"profile": "p"})

    assert carried(profile, position) == position.shape("plain_value")


@pytest.mark.parametrize("position", FILE_POSITIONS, ids=lambda position: position.platform)
def test_the_written_profile_reads_back_as_the_text(
    position: Position, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in position.env.items():
        monkeypatch.setenv(name, value)
    text = first_text(position)
    calls: List[str] = []

    profile = written(build_for(position, text))

    assert render_like_dbt(carried(profile, position), calls) == position.shape(text)
    assert calls == []


@pytest.mark.parametrize("position", FILE_POSITIONS, ids=lambda position: position.platform)
def test_dbt_reads_the_written_profile_as_the_text(
    position: Position, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The profile as dbt itself reads it: the contract's text, and nothing it names read."""
    for name, value in {**position.env, "AUDIT_X": SECRET}.items():
        monkeypatch.setenv(name, value)
    text = first_text(position)

    profile = rendered_by_dbt(written(build_for(position, text)))

    assert carried(profile, position) == position.shape(text)


@pytest.mark.parametrize(
    ("platform", "env", "key", "variable"),
    [
        ("snowflake", {"SNOWFLAKE_PASSWORD": SECRET}, "password", "SNOWFLAKE_PASSWORD"),
        ("redshift", {}, "password", "REDSHIFT_PASSWORD"),
        ("postgres", {}, "password", "PGPASSWORD"),
        ("databricks", DATABRICKS, "token", "DATABRICKS_TOKEN"),
    ],
)
def test_the_profile_still_reads_its_secrets_by_reference(
    platform: str, env: Dict[str, str], key: str, variable: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls: List[str] = []

    profile = written(_build(platform))

    render_like_dbt(_output(profile)[key], calls)
    assert calls == [variable]


def test_a_variable_that_holds_jinja_is_written_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """A variable may resolve to Jinja of its own (a CI branch name)."""
    monkeypatch.setenv("BRANCH_SCHEMA", JINJA["env_var call"])
    calls: List[str] = []

    profile = _build_generated_dbt_profile(
        _build("snowflake", schema="{{ env.BRANCH_SCHEMA }}"), {"profile": "p"}
    )

    assert render_like_dbt(_output(profile)["schema"], calls) == JINJA["env_var call"]
    assert calls == []


@pytest.mark.parametrize("name", CREDENTIAL_NAMES)
@pytest.mark.parametrize("position", POSITIONS, ids=lambda position: position.id)
def test_a_credential_placeholder_is_refused_where_the_profile_writes_it(
    position: Position, name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for var, value in {**position.env, name: SECRET}.items():
        monkeypatch.setenv(var, value)

    with pytest.raises(DbtProfileError) as caught:
        _build_generated_dbt_profile(
            build_for(position, "{{ env." + name + " }}"), {"profile": "p"}
        )

    shown = _shown(caught.value)
    assert caught.value.extras == {
        "field": f"{position.source}.{position.key}",
        "variables": [name],
    }
    assert name in shown
    assert SECRET not in shown


@pytest.mark.parametrize("where", ["resources", "properties"])
@pytest.mark.parametrize("platform", ["duckdb", "local"])
def test_a_credential_in_a_database_path_is_refused_with_the_paths_own_advice(
    platform: str, where: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A database path has a guard of its own (it knows MotherDuck names and the apply log), and
    the field check leaves it to that guard, so the advice is about the path."""
    monkeypatch.setenv("AUDIT_TOKEN", SECRET)
    path = "{{ env.AUDIT_TOKEN }}.duckdb"
    build = _build(platform, path=path) if where == "resources" else _build(platform)
    if where == "properties":
        build["properties"] = {"path": path}

    with pytest.raises(DbtProfileError) as caught:
        _build_generated_dbt_profile(build, {"profile": "p"})

    assert "target/dev.duckdb" in _shown(caught.value)
    assert SECRET not in _shown(caught.value)


@pytest.mark.parametrize(
    ("variable", "value", "key", "text"),
    [
        ("PARTITION_KEY", "customer_id", "schema", "analytics_customer_id"),
        ("DATABRICKS_PAT", "analytics", "database", "analytics"),
        ("AUDIT_TOKEN", "analytics", "schema", "analytics_mirror"),
    ],
    ids=["a key name", "a suffix-only name", "a name the redactor flags"],
)
def test_the_refusal_is_by_name_not_by_a_value_that_appears_in_a_field(
    variable: str, value: str, key: str, text: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A variable named like a credential also holds ordinary configuration; a contract that
    writes the same text in a field has not named the variable."""
    monkeypatch.setenv(variable, value)

    profile = _build_generated_dbt_profile(_build("snowflake", **{key: text}), {"profile": "p"})

    assert _output(profile)[key] == text


@pytest.mark.parametrize(
    "name",
    ["{{ env_var('MY_AWS_PROFILE') }}", 'say "{{ x }}"', "caf\u00e9 {{ x }}", "a\\{{ b }}"],
    ids=["env_var call", "quote", "non-ascii", "backslash"],
)
def test_the_container_check_reads_a_profile_name_that_holds_jinja_as_the_text_it_is(
    name: str,
) -> None:
    """The profile writes that text as a literal, so dbt names the AWS profile with it: the check
    that a container has the profile sees the same name, not a template it cannot read."""
    profile = written(_build("athena", aws_profile_name=name))

    seen = _profile_name_value(_output(profile)["aws_profile_name"], {"MY_AWS_PROFILE": "prod"})

    assert seen == name


@pytest.mark.parametrize(("platform", "key"), NUMBERS)
def test_a_credential_placeholder_is_refused_in_a_number_too(
    platform: str, key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AUDIT_TOKEN", SECRET)

    with pytest.raises(DbtProfileError) as caught:
        _build_generated_dbt_profile(
            _build(platform, **{key: "{{ env.AUDIT_TOKEN }}"}), {"profile": "p"}
        )

    assert caught.value.extras["variables"] == ["AUDIT_TOKEN"]
    assert SECRET not in _shown(caught.value)


def test_a_credential_placeholder_is_refused_in_the_profile_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("AUDIT_TOKEN", SECRET)
    build = {**_build("postgres"), "properties": {"profile": "{{ env.AUDIT_TOKEN }}"}}

    with pytest.raises(DbtProfileError) as caught:
        _build_generated_dbt_profile(build, {})

    assert caught.value.extras["field"] == "build.properties.profile"


@pytest.mark.parametrize(("build", "env", "field"), list(MARKED.values()), ids=list(MARKED))
def test_text_dbt_reads_as_a_secret_variable_is_refused_wherever_it_comes_from(
    build: Dict[str, Any], env: Dict[str, str], field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in {**env, "DBT_ENV_SECRET_PW": SECRET}.items():
        monkeypatch.setenv(name, value)

    with pytest.raises(DbtProfileError) as caught:
        _build_generated_dbt_profile(build, {"profile": "p"})

    shown = _shown(caught.value)
    assert caught.value.extras == {"field": field}
    assert SECRET not in shown
    assert "DBT_ENV_SECRET_PW" not in shown


def test_a_field_the_profile_does_not_write_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AUDIT_TOKEN", SECRET)

    profile = _build_generated_dbt_profile(
        _build("snowflake", database="d", note="{{ env.AUDIT_TOKEN }}"), {"profile": "p"}
    )

    assert SECRET not in yaml.safe_dump(profile)
