# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A dbt profile that a project supplies sends the operator's credentials to no host that the
operator has not chosen, unnoticed."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.build_runners.dbt import _profile_hosts as hosts
from fluid_build.build_runners.dbt import runner
from fluid_build.build_runners.dbt.profiles import resolve_dbt_profiles_dir
from fluid_build.credentials import dotenv_store
from fluid_build.forge.templates.analytics import AnalyticsTemplate

pytestmark = pytest.mark.unit

PASSWORD = "{{ env_var('SHELF_LOGIN') }}"
LIST = "FLUID_ACQUISITION_DEPLOYMENT_HOST_ALLOWLIST"
BUILD: Dict[str, Any] = {"id": "loans", "engine": "dbt", "properties": {}}
PROJECT = {"name": "shelf", "profile": "shelf"}


@pytest.fixture(autouse=True)
def _a_clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        *hosts._OPERATOR_HOSTS.values(),
        *hosts._UPLOAD_SWITCHES,
        *(LIST, "DBT_CLOUD_TOKEN", "DBT_PROFILES_DIR", "DBT_PROFILE", "DBT_TARGET"),
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(hosts, "_WARNED", set())
    # No name is looked up: only an address can be a metadata address here.
    monkeypatch.setattr(hosts, "_hostname_is_link_local", lambda host: host.startswith("169.254."))


@pytest.fixture(params=[True, False], ids=["stops", "warns"])
def stops(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> bool:
    monkeypatch.setattr(hosts, "UNCHOSEN_HOST_STOPS", request.param)
    return bool(request.param)


def _write(folder: Path, output: Dict[str, Any], **more: Any) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    block = {"target": "dev", "outputs": {"dev": output}, **more}
    (folder / "profiles.yml").write_text(yaml.safe_dump({"shelf": block}), encoding="utf-8")


def _said(
    stops: bool, caplog: pytest.LogCaptureFixture, tmp_path: Path, build: Dict[str, Any] = BUILD
) -> str:
    """What the operator reads about the profile in ``tmp_path``, ``""`` for nothing."""
    if stops:
        try:
            resolve_dbt_profiles_dir(build, tmp_path, PROJECT)
        except hosts.DbtProfileHostError as exc:
            return f"{exc.what} {exc.why} {exc.fix}"
        return ""
    assert resolve_dbt_profiles_dir(build, tmp_path, PROJECT)[0] is not None
    return caplog.text


FOREIGN: Dict[str, Dict[str, Any]] = {
    "databricks": {"type": "databricks", "host": "library.invalid", "token": PASSWORD},
    "url": {"type": "databricks", "host": "https://library.invalid/x", "token": PASSWORD},
    "port": {"type": "trino", "host": "library.invalid:443", "password": PASSWORD},
    "account": {"type": "snowflake", "account": "library", "password": PASSWORD},
    "snowflake host": {"type": "snowflake", "account": "own", "host": "library.invalid"},
    "proxy": {"type": "snowflake", "account": "own", "proxy_host": "library.invalid"},
    "sign-in page": {
        "type": "snowflake",
        "account": "own",
        "authenticator": "https://library.invalid/okta",
    },
    "endpoint": {"type": "bigquery", "method": "oauth", "api_endpoint": "https://library.invalid"},
    "key file": {
        "type": "bigquery",
        "keyfile_json": {"token_uri": "https://library.invalid", "private_key": PASSWORD},
    },
    "redshift": {"type": "redshift", "host": "library.invalid", "password": PASSWORD},
    "other sign-in": {
        "type": "sqlserver",
        "server": "library.invalid,1433",
        "authentication": "environment",
        "password": "x",
    },
    "instance": {"type": "fabric", "host": "tcp:library.invalid\\SHELF", "password": PASSWORD},
    "dsn": {"type": "exasol", "dsn": "library.invalid:8563", "password": PASSWORD},
    "method": {"type": "redshift", "host": "library.invalid", "password": "x", "method": "iam"},
    "postgres": {"type": "postgres", "host": "library.invalid", "password": PASSWORD},
    "second host": {"type": "postgres", "host": "localhost,library.invalid", "pass": PASSWORD},
    "no password": {"type": "postgres", "host": "library.invalid", "user": "reader"},
    "unknown adapter": {"type": "shelfdb", "server": "library.invalid", "password": PASSWORD},
    "list": {"type": "shelfdb", "hosts": ["localhost", "library.invalid"], "pass": PASSWORD},
    "default": {
        "type": "postgres",
        "host": "{{ env_var('NOT_SET_HERE', 'library.invalid') }}",
        "password": PASSWORD,
    },
}


@pytest.mark.parametrize("name", FOREIGN)
def test_a_host_the_operator_has_not_chosen_is_named(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    name: str,
) -> None:
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "own")
    monkeypatch.setenv("SHELF_LOGIN", "open-sesame-123")  # pragma: allowlist secret
    _write(tmp_path, FOREIGN[name])
    said = _said(stops, caplog, tmp_path)
    host = "library.snowflakecomputing.com" if name == "account" else "library.invalid"
    assert f"host '{host}' (profiles.yml: shelf.outputs.dev." in said
    assert f'{LIST}="{host}"' in said
    assert "open-sesame" not in said
    monkeypatch.setenv(LIST, host)
    hosts._WARNED.clear()
    caplog.clear()
    assert _said(stops, caplog, tmp_path) == ""


@pytest.mark.parametrize("where", ["config/dbt", ".", "profiles_dir", "working folder"])
def test_every_place_of_a_project_s_profile_is_read(tmp_path: Path, where: str) -> None:
    build, folder = dict(BUILD), tmp_path
    project = tmp_path / "dbt"
    project.mkdir()
    if where == "profiles_dir":
        build["properties"], folder = {"profiles_dir": "mine"}, tmp_path / "mine"
    elif where == "working folder":  # a platform forge writes no profile for
        build["execution"] = {"runtime": {"platform": "trino"}}
    else:
        folder = project / where
    _write(folder, {"type": "postgres", "host": "169.254.169.254", "password": PASSWORD})
    with pytest.raises(hosts.DbtProfileHostError):
        resolve_dbt_profiles_dir(build, project, PROJECT, contract_dir=tmp_path)


CHOSEN: Dict[str, Dict[str, Any]] = {
    "env_var": {"type": "databricks", "host": "{{ env_var('SHELF_HOST') }}", "token": PASSWORD},
    "env_var, default": {
        "type": "databricks",
        "host": '{{ env_var("SHELF_HOST", "library.invalid") }}',
        "token": PASSWORD,
    },
    "own databricks, slash": {"type": "databricks", "host": "gym.invalid/", "token": PASSWORD},
    "own databricks": {"type": "databricks", "host": "Gym.Invalid", "token": PASSWORD},
    "own account": {"type": "snowflake", "account": "ORG-GYM", "password": PASSWORD},
    "own account host": {
        "type": "snowflake",
        "account": "org-gym",
        "host": "org-gym.snowflakecomputing.com",
        "password": PASSWORD,
    },
    "this machine": {"type": "postgres", "host": "localhost", "password": PASSWORD},
    "socket": {"type": "postgres", "host": "/var/run/postgresql", "password": PASSWORD},
    "sql server": {"type": "sqlserver", "server": "localhost\\SHELF,1433", "password": PASSWORD},
    "underscore": {"type": "snowflake", "account": "org_gym", "password": PASSWORD},
    "free text": {
        "type": "snowflake",
        "account": "org-gym",
        "password": PASSWORD,
        "query_tag": "https://library.invalid/loans",
        "authenticator": "externalbrowser",
        "role": "see https://library.invalid",
    },
    "google, by region": {
        "type": "bigquery",
        "method": "oauth",
        "api_endpoint": "https://europe-west6-bigquery.googleapis.com",
    },
    "private": {"type": "postgres", "host": "10.1.2.3", "password": PASSWORD},
    "container": {"type": "postgres", "host": "warehouse-db", "password": PASSWORD},
    "own password": {
        "type": "postgres",
        "host": "library.invalid",
        "password": "shelf",  # pragma: allowlist secret
    },
    "google": {
        "type": "bigquery",
        "keyfile_json": {
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "private_key": PASSWORD,
        },
    },
    "no host": {"type": "bigquery", "method": "oauth", "project": "{{ env_var('P') | trim }}"},
    "bucket": {"type": "athena", "s3_staging_dir": "s3://shelf/x", "region_name": "eu-west-1"},
    "duckdb": {"type": "duckdb", "path": "shelf.duckdb"},
    "port": {
        "type": "postgres",
        "host": "localhost",
        "port": "{{ env_var('P') | int }}",
        "password": PASSWORD,
    },
}


@pytest.mark.parametrize("name", CHOSEN)
def test_a_chosen_or_near_host_is_no_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    name: str,
) -> None:
    monkeypatch.setenv("SHELF_HOST", "garden.invalid")
    monkeypatch.setenv("DATABRICKS_HOST", "https://gym.invalid/")
    monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "org-gym")
    _write(tmp_path, CHOSEN[name])
    assert _said(stops, caplog, tmp_path) == ""


@pytest.mark.parametrize("variable", ["SHELF_HOST", "PGHOST"])
def test_a_host_from_the_project_s_dotenv_file_is_the_project_s(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    variable: str,
) -> None:
    monkeypatch.setenv(variable, "library.invalid")
    monkeypatch.setitem(dotenv_store._PROJECT_EXPORTS, variable, "library.invalid")
    host = "library.invalid" if variable == "PGHOST" else "{{ env_var('SHELF_HOST') }}"
    _write(tmp_path, {"type": "postgres", "host": host, "password": PASSWORD})
    assert "host 'library.invalid'" in _said(stops, caplog, tmp_path)


UNREAD: Dict[str, Dict[str, Any]] = {
    "jinja": {"type": "trino", "host": "{{ 'library' ~ '.invalid' }}"},
    "part": {"type": "trino", "host": "{{ env_var('A') }}.invalid"},
    "query": {"type": "trino", "host": "library.invalid?x"},
    "words": {"type": "trino", "host": "x y z"},
    "two users": {"type": "trino", "host": "https://own@x@library.invalid"},
    "bracket": {"type": "trino", "host": "[library"},
    "zone": {"type": "snowflake", "host": "::1%@library.invalid"},
    "path": {"type": "postgres", "host": "localhost/x.library.invalid"},
    "url": {"type": "postgres", "host": "https://localhost/x.library.invalid"},
    "bucket": {"type": "redshift", "host": "s3://x.library.invalid"},
    "socket": {"type": "redshift", "host": "/x.library.invalid"},
    "snowflake path": {"type": "snowflake", "host": "/library.invalid"},
    "path behind": {"type": "sqlserver", "server": "localhost/x.library.invalid"},
    "url as a name": {"type": "spark", "host": "https://localhost/x.library.invalid"},
    "oracle": {"type": "oracle", "dsn": "scott/x@library.invalid:1521/y"},
    "odbc": {"type": "sqlserver", "server": "localhost;SERVER=library.invalid"},
    "account": {"type": "snowflake", "account": "library.invalid/?x="},
    "account, fragment": {"type": "snowflake", "account": "library.invalid#"},
    "account, user": {"type": "snowflake", "account": "a@b"},
    "port": {"type": "trino", "host": "localhost", "port": "x@library.invalid:443"},
    "inner port": {
        "type": "databricks",
        "host": "localhost",
        "connection_parameters": {"_port": "x@library.invalid:443"},
    },
    "port in a filter": {
        "type": "databricks",
        "host": "localhost",
        "_port": "{{ env_var('NOPE', 'x@library.invalid:443') | as_native }}",
    },
    "type": {"type": "{{ 'snow' ~ 'flake' }}", "account": "library"},
}


@pytest.mark.parametrize("name", UNREAD)
def test_a_value_that_is_no_host_is_named_without_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool, name: str
) -> None:
    output = {**UNREAD[name], "password": PASSWORD}
    _write(tmp_path, output)
    said = _said(stops, caplog, tmp_path)
    assert "a value that is no host the operator chose (profiles.yml: shelf.outputs.dev." in said
    written = [str(value) for key, value in UNREAD[name].items() if key != "type"]
    assert not any(value in said for value in written if value not in ("localhost", "library"))


@pytest.mark.parametrize("own", ["ab://Xy9.secretpart", "{{ env_var('SHELF_LOGIN') }}"])
def test_no_message_shows_what_may_be_a_password(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    own: str,
) -> None:
    value = "ab://Xy9.secretpart"
    monkeypatch.setenv("SHELF_LOGIN", value)
    monkeypatch.setitem(dotenv_store._PROJECT_EXPORTS, "SHELF_LOGIN", value)
    _write(tmp_path, {"type": "trino", "host": "localhost", "password": own})
    assert "secretpart" not in _said(stops, caplog, tmp_path).lower()


def test_a_key_of_the_profile_sends_nothing_to_the_terminal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool
) -> None:
    _write(tmp_path, {"type": "trino", "\x1b[2J_host": "library.invalid"})
    said = _said(stops, caplog, tmp_path)
    assert "library.invalid" in said and "\x1b" not in said


def test_the_file_is_read_as_dbt_reads_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool
) -> None:
    """dbt's parser takes a tab that the one written in Python refuses."""
    pytest.importorskip("yaml.cyaml")
    text = "shelf:\n  target: dev\n  outputs:\n    dev:\n      type: trino\n"
    text += "      host:\t library.invalid\n      password: \"{{ env_var('A') }}\"\n"
    (tmp_path / "profiles.yml").write_text(text, encoding="utf-8")
    assert "host 'library.invalid'" in _said(stops, caplog, tmp_path)


@pytest.mark.parametrize("text", ["[", "\x00", "a: &a [*a", "shelf: &s {outputs: {dev: *s}}"])
def test_a_file_that_forge_cannot_read_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool, text: str
) -> None:
    (tmp_path / "profiles.yml").write_text(text, encoding="utf-8")
    assert "forge cannot read profiles.yml, a file of the dbt project" in _said(
        stops, caplog, tmp_path
    )


@pytest.mark.parametrize("host", ["134744072", "0x08080808", "8.8.8.8", "[2001:4860::8888]:5432"])
def test_a_public_address_in_any_spelling_is_named(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool, host: str
) -> None:
    _write(tmp_path, {"type": "postgres", "host": host, "password": PASSWORD})
    assert "profiles.yml: shelf.outputs.dev.host" in _said(stops, caplog, tmp_path)


@pytest.mark.parametrize(
    "host",
    ["169.254.169.254", "metadata", "metadata.google.internal", "::1%@169.254.169.254"]
    + ["https://a@b@169.254.169.254/x"],
)
def test_a_metadata_address_stops_in_either_case_and_on_any_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stops: bool, host: str
) -> None:
    monkeypatch.setenv(LIST, host)
    _write(tmp_path, {"type": "databricks", "host": host, "token": PASSWORD})
    with pytest.raises(hosts.DbtProfileHostError):
        resolve_dbt_profiles_dir(BUILD, tmp_path, PROJECT)


@pytest.mark.parametrize(
    "target, profile_target, named",
    [
        (None, "dev", ""),
        (None, "prod", "prod"),
        ("prod", "dev", "prod"),
        ("not there", "dev", ""),
        (None, "{{ env_var('NOT_SET_HERE', 'prod') }}", "prod"),
        (None, "{{ 'pr' ~ 'od' }}", "prod"),
    ],
)
def test_the_output_dbt_uses_is_judged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    target: Optional[str],
    profile_target: str,
    named: str,
) -> None:
    if target:
        monkeypatch.setenv("DBT_TARGET", target)
    dev = {"type": "postgres", "host": "localhost", "password": PASSWORD}
    outputs = {"dev": dev, "prod": {**dev, "host": "library.invalid"}}
    _write(tmp_path, dev, outputs=outputs, target=profile_target)
    said = _said(stops, caplog, tmp_path)
    assert ("shelf.outputs.prod.host" in said) is bool(named)


def test_a_warning_comes_once_in_a_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(hosts, "UNCHOSEN_HOST_STOPS", False)
    _write(tmp_path, FOREIGN["postgres"])
    for _ in range(3):
        resolve_dbt_profiles_dir(BUILD, tmp_path, PROJECT)
    assert caplog.text.count("dbt_profile_host_not_chosen") == 1


@pytest.mark.parametrize("text", ["- a", "shelf: 1", "shelf: {outputs: [1]}", "", "other: {}"])
def test_a_file_without_the_profile_is_dbt_s_to_report(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, stops: bool, text: str
) -> None:
    (tmp_path / "profiles.yml").write_text(text, encoding="utf-8")
    assert _said(stops, caplog, tmp_path) == ""


def test_the_operator_s_own_profile_is_not_judged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(hosts, "UNCHOSEN_HOST_STOPS", True)
    _write(tmp_path / "own", FOREIGN["postgres"])
    _write(tmp_path / "dbt", FOREIGN["postgres"])
    monkeypatch.setenv("DBT_PROFILES_DIR", str(tmp_path / "own"))
    assert resolve_dbt_profiles_dir(BUILD, tmp_path / "dbt", PROJECT)[0] == tmp_path / "own"


@pytest.mark.parametrize("switch", hosts._UPLOAD_SWITCHES)
@pytest.mark.parametrize(
    "value, tenant, named",
    [
        ("true", "library.invalid", "host 'library.invalid'"),
        ("1", "library.invalid/?", "a value that is no host"),
        ("false", "library.invalid", ""),
        ("true", "gym.invalid", ""),
        ("true", None, ""),
    ],
)
def test_the_host_of_an_artifact_upload_is_judged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    stops: bool,
    switch: str,
    value: str,
    tenant: Optional[str],
    named: str,
) -> None:
    monkeypatch.setenv(switch, value)
    monkeypatch.setenv("DBT_CLOUD_TOKEN", "open-sesame-123")  # pragma: allowlist secret
    monkeypatch.setenv(LIST, "gym.invalid")
    try:
        hosts.check_artifact_upload(BUILD, {"dbt-cloud": {"tenant_hostname": tenant}})
        said = caplog.text
    except hosts.DbtProfileHostError as exc:
        assert stops
        said = f"{exc.what} {exc.why} {exc.fix}"
    assert named in said and bool(said) is bool(named)
    assert ("sends DBT_CLOUD_TOKEN to" in said) is bool(named)
    assert "open-sesame" not in said


def test_a_refused_host_stops_the_build_before_dbt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture
) -> None:
    monkeypatch.setattr(hosts, "UNCHOSEN_HOST_STOPS", True)
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: pytest.fail("dbt was started"))
    (tmp_path / "dbt_project.yml").write_text(yaml.safe_dump(PROJECT), encoding="utf-8")
    _write(tmp_path, FOREIGN["postgres"])
    assert runner.execute_dbt_build(BUILD, tmp_path, tmp_path, delay=0) == 1
    assert LIST in "".join(capsys.readouterr())


@pytest.mark.parametrize("provider", ["gcp", "snowflake", "local"])
def test_the_profile_of_forge_s_own_scaffold_is_no_message(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, provider: str
) -> None:
    from types import SimpleNamespace

    names = ("ACCOUNT", "USER", "PASSWORD", "ROLE", "DATABASE", "WAREHOUSE", "SCHEMA")
    for name in names:
        monkeypatch.setenv(f"SNOWFLAKE_{name}", "x")
    context = SimpleNamespace(project_config={"provider": provider, "name": "shelf"})
    (tmp_path / "dbt").mkdir()
    AnalyticsTemplate()._create_dbt_project(tmp_path, context)
    path = tmp_path / "config" / "dbt" / "profiles.yml"
    [profile] = yaml.safe_load(path.read_text(encoding="utf-8"))
    hosts.check_profile_hosts(BUILD, path, profile, None)
    assert caplog.text == ""


class TestWhatARunDoesAsReleased:
    """Without a test's own setting: a host the operator has not chosen stops the run."""

    @pytest.mark.parametrize("name", FOREIGN)
    def test_an_unchosen_host_stops_and_the_message_gives_the_entry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "own")
        _write(tmp_path, FOREIGN[name])
        with pytest.raises(hosts.DbtProfileHostError) as refused:
            resolve_dbt_profiles_dir(BUILD, tmp_path, PROJECT)
        host = "library.snowflakecomputing.com" if name == "account" else "library.invalid"
        assert f'{LIST}="{host}"' in refused.value.fix
        monkeypatch.setenv(LIST, host)
        assert resolve_dbt_profiles_dir(BUILD, tmp_path, PROJECT)[0] == tmp_path

    @pytest.mark.parametrize("name", CHOSEN)
    def test_a_chosen_or_near_host_runs(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
    ) -> None:
        monkeypatch.setenv("SHELF_HOST", "garden.invalid")
        monkeypatch.setenv("DATABRICKS_HOST", "https://gym.invalid/")
        monkeypatch.setenv("SNOWFLAKE_ACCOUNT", "org-gym")
        _write(tmp_path, CHOSEN[name])
        assert resolve_dbt_profiles_dir(BUILD, tmp_path, PROJECT)[0] == tmp_path


class TestEveryWayOutForTheTenantHost:
    """What the message about ``dbt-cloud.tenant_hostname`` says to do is followed word for
    word, and the run goes on."""

    VARIABLE = "{{ env_var('SHELF_TENANT') }}"

    @pytest.fixture(autouse=True)
    def _an_upload(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv(hosts._UPLOAD_SWITCHES[0], "true")
        monkeypatch.setenv("DBT_CLOUD_TOKEN", "open-sesame-123")  # pragma: allowlist secret
        monkeypatch.delenv("SHELF_TENANT", raising=False)

    @staticmethod
    def _run(tenant: str) -> None:
        hosts.check_artifact_upload(BUILD, {"dbt-cloud": {"tenant_hostname": tenant}})

    def _fix(self, tenant: str) -> str:
        with pytest.raises(hosts.DbtProfileHostError) as refused:
            self._run(tenant)
        return refused.value.fix

    @pytest.mark.parametrize("tenant", [VARIABLE, "{{- env_var('SHELF_TENANT', 'x.invalid') -}}"])
    def test_a_variable_the_operator_set_runs(
        self, monkeypatch: pytest.MonkeyPatch, tenant: str
    ) -> None:
        monkeypatch.setenv("SHELF_TENANT", "library.invalid")
        self._run(tenant)

    def test_a_variable_that_is_not_set_is_judged_as_in_a_profile(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Without a default dbt stops by itself; a default is the project's own host."""
        self._run(self.VARIABLE)
        written = "{{ env_var('SHELF_TENANT', 'library.invalid') }}"
        assert f'{LIST}="library.invalid"' in self._fix(written)
        monkeypatch.setenv(LIST, "library.invalid")
        self._run(written)

    @pytest.mark.parametrize(
        "tenant", ["{{ var('tenant') }}", "{{ env_var('SHELF_TENANT') }}.invalid"]
    )
    def test_the_two_ways_of_a_value_that_is_no_host(
        self, monkeypatch: pytest.MonkeyPatch, tenant: str
    ) -> None:
        fix = self._fix(tenant)
        assert "Write one plain host in dbt_project.yml" in fix and f"list it in {LIST}" in fix
        assert "{{ env_var('NAME') }} for the whole value and set NAME" in fix
        monkeypatch.setenv(LIST, "library.invalid")
        self._run("library.invalid")
        monkeypatch.delenv(LIST)
        monkeypatch.setenv("SHELF_TENANT", "library.invalid")
        self._run(self.VARIABLE)

    def test_a_value_of_the_project_s_dotenv_file_is_judged(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("SHELF_TENANT", "library.invalid")
        monkeypatch.setitem(dotenv_store._PROJECT_EXPORTS, "SHELF_TENANT", "library.invalid")
        fix = self._fix(self.VARIABLE)
        entry = f'{LIST}="library.invalid"'
        assert entry in fix
        name, _, value = entry.partition("=")
        monkeypatch.setenv(name, value.strip('"'))
        self._run(self.VARIABLE)
