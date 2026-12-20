# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Before a build on Snowflake, ``fluid apply`` warns when the build's role reads masked data.

A column restriction or row filter covers only the roles it names. A build that runs as a role
holding one (directly, or through another role such as ``SYSADMIN``) reads the masked values and
the filtered rows and writes them into what it builds. The check opens the session the build
would, asks ``IS_ROLE_IN_SESSION`` for each covered role, warns, and never fails the apply. No
Snowflake session is opened here: the connection is a fake. The live proof is
``tests/iac/test_snowflake_build_role_live.py``.
"""

from __future__ import annotations

import argparse
import json
import logging
from typing import Any, Dict, List, Optional

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli import _snowflake_build_role as build_role

pytestmark = pytest.mark.unit

ANALYSTS = "GARDEN_ANALYSTS"
VISITORS = "GARDEN_VISITORS"


def _contract(builds: Optional[List[Dict[str, Any]]] = None, **authz: Any) -> Dict[str, Any]:
    authz = authz or {
        "columnRestrictions": [
            {"principal": f"role:{ANALYSTS}", "columns": ["HOLDER_PHONE"], "access": "deny"}
        ],
        "rowFilters": [{"principal": f"role:{VISITORS}", "where": "BED = 'NORTH'"}],
    }
    return {
        "fluidVersion": "0.7.7",
        "id": "garden.plots",
        "exposes": [
            {
                "exposeId": "plots",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "GARDEN", "schema": "ALLOTMENTS", "table": "PLOTS"},
                },
                "contract": {
                    "schema": [
                        {"name": "PLOT_ID", "type": "integer"},
                        {"name": "HOLDER_PHONE", "type": "string"},
                        {"name": "BED", "type": "string"},
                    ]
                },
                "policy": {"authz": authz},
            }
        ],
        "builds": builds if builds is not None else [_sql("plots")],
    }


def _dbt(build_id: str, role: Optional[str] = None, platform: str = "snowflake") -> Dict[str, Any]:
    runtime: Dict[str, Any] = {"platform": platform}
    if role:
        runtime["resources"] = {"role": role}
    return {
        "id": build_id,
        "engine": "dbt-snowflake",
        "properties": {"model": "plots"},
        "execution": {"runtime": runtime},
    }


def _sql(build_id: str, role: Optional[str] = None, platform: str = "snowflake") -> Dict[str, Any]:
    runtime: Dict[str, Any] = {"platform": platform}
    if role:
        runtime["resources"] = {"role": role}
    return {
        "id": build_id,
        "engine": "sql",
        "pattern": "embedded-logic",
        "properties": {"sql": "CREATE OR REPLACE TABLE GARDEN.ALLOTMENTS.PLOTS AS SELECT 1 AS X"},
        "execution": {"runtime": runtime},
    }


class FakeSession:
    """The connection the check opens: its role, the roles it holds, and what it was asked."""

    opened: List[Dict[str, Any]] = []
    resolved_with: List[Any] = []
    extra_params: Dict[str, Any] = {}
    closed: int = 0
    current_role = "SHED_BUILDER"
    held: set = set()
    refuse: Optional[str] = None

    def __init__(self, **params: Any) -> None:
        FakeSession.opened.append(params)
        self.role = params.get("role")

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *exc: Any) -> None:
        FakeSession.closed += 1

    def execute(self, sql: str, params: Optional[List[Any]] = None) -> List[tuple]:
        if self.refuse and (sql.startswith(self.refuse) or self.refuse == self.role):
            raise RuntimeError("Object GARDEN.ALLOTMENTS.PLOTS does not exist for SHED_BUILDER")
        if sql == "SELECT CURRENT_ROLE()":
            return [(self.role or FakeSession.current_role,)]
        if sql.startswith("SELECT IS_ROLE_IN_SESSION"):
            role = str((params or [""])[0]).strip('"')
            return [(role in FakeSession.held,)]
        raise AssertionError(f"unexpected statement {sql}")


@pytest.fixture
def session(monkeypatch: pytest.MonkeyPatch) -> type:
    FakeSession.opened, FakeSession.closed = [], 0
    FakeSession.resolved_with, FakeSession.extra_params = [], {}
    monkeypatch.delenv("SNOWFLAKE_ROLE", raising=False)
    FakeSession.current_role, FakeSession.held, FakeSession.refuse = "SHED_BUILDER", set(), None

    def params(**kwargs: Any) -> Dict[str, Any]:
        # What the credential chain resolves: none of it may reach the output.
        FakeSession.resolved_with.append(kwargs.get("contract"))
        return {
            "account": "garden-shed-acct",
            "user": "GARDENER",
            "warehouse": "SHED_WH",
            "database": "GARDEN",
            "schema": "ALLOTMENTS",
            # A key pair, as the build runner's service user signs in: it asks no one.
            "private_key_path": "/keys/gardener.p8",
            **FakeSession.extra_params,
        }

    monkeypatch.setattr("fluid_build.providers.snowflake.util.config.get_connection_params", params)
    monkeypatch.setattr(
        "fluid_build.providers.snowflake.connection.SnowflakeConnection", FakeSession
    )
    monkeypatch.setattr(engine, "after_builds", lambda *a, **k: None)
    monkeypatch.setattr("fluid_build.build_runners.run_builds_from_args", lambda *a, **k: 0)
    monkeypatch.setattr(
        "fluid_build.cli._snowflake_after_build.snowflake_governance_after_build",
        lambda *a, **k: 0,
    )
    return FakeSession


def _args(**options: Any) -> argparse.Namespace:
    return argparse.Namespace(**{"dry_run": False, "build_id": None, **options})


def _run(contract: Dict[str, Any], **options: Any) -> int:
    return engine.build_after_apply(_args(**options), logging.getLogger("test"), contract, {})


def _out(capsys: pytest.CaptureFixture[str]) -> str:
    return " ".join(capsys.readouterr().out.split())


@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
def test_a_build_whose_role_holds_a_covered_role_is_warned_about(
    session: type, capsys: pytest.CaptureFixture[str], dry_run: bool
) -> None:
    session.held = {ANALYSTS}
    assert _run(_contract(), dry_run=dry_run) == 0
    out = _out(capsys)
    assert f"Warning: build plots runs on Snowflake as SHED_BUILDER, which holds {ANALYSTS}" in out
    assert f"exposes[plots] column HOLDER_PHONE (covers {ANALYSTS})" in out
    assert "policy.authz.rowFilters[0]" not in out  # the session does not hold its role
    assert "Fix: run the build as a role no column restriction or row filter covers" in out
    assert f"leave SHED_BUILDER out of the grants of {ANALYSTS}" in out
    assert session.closed == len(session.opened) == 1


def test_each_restriction_the_session_falls_under_is_named(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS, VISITORS}
    _run(_contract())
    out = _out(capsys)
    assert f"holds {ANALYSTS}, {VISITORS}" in out
    assert f"exposes[plots] column HOLDER_PHONE (covers {ANALYSTS})" in out
    assert f"exposes[plots] policy.authz.rowFilters[0] (covers {VISITORS})" in out


def test_a_build_whose_role_holds_no_covered_role_is_not_warned_about(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _run(_contract()) == 0
    assert "Warning:" not in _out(capsys)
    assert len(session.opened) == 1


@pytest.mark.parametrize(
    "contract",
    [
        pytest.param(_contract(columnRestrictions=[], rowFilters=[]), id="no-restriction"),
        pytest.param(_contract(builds=[]), id="no-build"),
        pytest.param(_contract(builds=[_sql("plots", platform="duckdb")]), id="build-elsewhere"),
        pytest.param(
            {**_contract(), "exposes": [{**_contract()["exposes"][0], "binding": {}}]},
            id="not-snowflake",
        ),
    ],
)
def test_no_session_is_opened_unless_a_restricted_expose_meets_a_snowflake_build(
    session: type, capsys: pytest.CaptureFixture[str], contract: Dict[str, Any]
) -> None:
    assert _run(contract) == 0
    assert session.opened == []
    assert "not checked" not in _out(capsys)


def test_only_the_selected_build_is_checked(session: type) -> None:
    contract = _contract(builds=[_sql("plots"), _sql("beds", role="BED_LOADER")])
    _run(contract, build_id="beds")
    assert [p.get("role") for p in session.opened] == ["BED_LOADER"]


def test_each_role_the_builds_run_as_is_one_session(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS}
    contract = _contract(builds=[_sql("plots"), _sql("beds", role="BED_LOADER"), _sql("paths")])
    _run(contract)
    assert sorted(str(p.get("role")) for p in session.opened) == ["BED_LOADER", "None"]
    out = _out(capsys)
    assert "Warning: build plots, paths runs on Snowflake as SHED_BUILDER" in out
    assert "Warning: build beds runs on Snowflake as BED_LOADER" in out


def test_the_warning_shows_no_account_user_or_warehouse(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS}
    _run(_contract())
    out = _out(capsys)
    for value in ("garden-shed-acct", "GARDENER", "SHED_WH"):
        assert value not in out


def test_a_dbt_build_carries_the_profiles_caveat(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS}
    _run(_contract(builds=[_dbt("plots")]))
    out = _out(capsys)
    assert "A dbt project's own profiles.yml can name another role" in out


def test_an_sql_build_has_no_dbt_caveat(session: type, capsys: pytest.CaptureFixture[str]) -> None:
    session.held = {ANALYSTS}
    _run(_contract())
    assert "profiles.yml" not in _out(capsys)


@pytest.mark.parametrize("refused", ["SELECT CURRENT_ROLE", "SELECT IS_ROLE_IN_SESSION"])
def test_a_session_that_cannot_be_read_is_not_checked_and_is_closed(
    session: type, capsys: pytest.CaptureFixture[str], refused: str
) -> None:
    session.refuse = refused
    assert _run(_contract()) == 0
    out = _out(capsys)
    assert "was not checked:" in out
    assert "does not exist" not in out  # the server's words are not shown
    assert session.closed == 1


def test_a_sign_in_that_fails_is_not_checked_and_the_apply_goes_on(
    session: type, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(**params: Any) -> Any:
        raise ConnectionError("250001: could not connect to garden-shed-acct")

    monkeypatch.setattr("fluid_build.providers.snowflake.connection.SnowflakeConnection", refused)
    assert _run(_contract()) == 0
    out = _out(capsys)
    assert "was not checked: ConnectionError." in out
    assert "garden-shed-acct" not in out


def _events(caplog: pytest.LogCaptureFixture) -> List[Dict[str, Any]]:
    found = []
    for record in caplog.records:
        try:
            event = json.loads(record.getMessage())
        except ValueError:
            continue
        if event.get("message") == build_role.EVENT:
            found.append(event)
    return found


def test_the_warning_is_logged_as_an_event(session: type, caplog: pytest.LogCaptureFixture) -> None:
    session.held = {ANALYSTS, VISITORS}
    with caplog.at_level(logging.DEBUG, logger="test"):
        _run(_contract())
    (event,) = _events(caplog)
    assert event["current_role"] == "SHED_BUILDER"
    assert event["held"] == [ANALYSTS, VISITORS]
    assert event["restrictions"] == [
        {"expose": "plots", "what": "column HOLDER_PHONE", "held": [ANALYSTS]},
        {"expose": "plots", "what": "policy.authz.rowFilters[0]", "held": [VISITORS]},
    ]


def test_the_event_carries_no_credential_or_connection_field(
    session: type, caplog: pytest.LogCaptureFixture
) -> None:
    session.held = {ANALYSTS}
    with caplog.at_level(logging.DEBUG, logger="test"):
        _run(_contract(builds=[_sql("plots", role="BED_LOADER")]))
    (event,) = _events(caplog)
    assert set(event) == {
        "time",
        "level",
        "name",
        "message",
        "current_role",
        "held",
        "restrictions",
    }
    text = json.dumps(event)
    for value in ("garden-shed-acct", "GARDENER", "SHED_WH", '"GARDEN"', "ALLOTMENTS"):
        assert value not in text


def test_plan_notes_a_restricted_expose_and_a_snowflake_build() -> None:
    (note,) = build_role.build_role_notes(_contract())
    assert f"holding {ANALYSTS}, {VISITORS}" in note
    assert "fluid apply in a build mode (amend-and-build, replace-and-build) checks" in note


@pytest.mark.parametrize(
    "contract",
    [
        _contract(columnRestrictions=[], rowFilters=[]),
        _contract(builds=[_sql("plots", platform="duckdb")]),
        _contract(columnRestrictions=[{"principal": "group:visitors", "columns": ["BED"]}]),
    ],
    ids=["no-restriction", "no-snowflake-build", "principal-with-no-role"],
)
def test_plan_has_no_note_otherwise(contract: Dict[str, Any]) -> None:
    assert build_role.build_role_notes(contract) == []


def test_fluid_plan_prints_the_note(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import yaml

    import fluid_build.cli as cli_mod
    from fluid_build.cli.plan import run as plan_run

    monkeypatch.chdir(tmp_path)
    contract = _contract()
    contract.update(
        kind="DataProduct",
        name="Garden plots",
        domain="garden",
        metadata={"owner": {"team": "allotments"}},
    )
    contract["exposes"][0]["kind"] = "table"
    (tmp_path / "contract.fluid.yaml").write_text(yaml.safe_dump(contract), encoding="utf-8")
    argv = ["plan", "contract.fluid.yaml", "--out", "plan.json"]
    plan_run(cli_mod.build_parser().parse_args(argv), logging.getLogger("test"))
    out = _out(capsys)
    assert f"Note: a build that runs on Snowflake as a role holding {ANALYSTS}" in out


def test_the_session_names_no_database_schema_or_warehouse(session: type) -> None:
    """Only who the session is matters, and the build's objects may not exist yet (a dry run):
    a session that had to use them would not open."""
    _run(_contract(builds=[_sql("plots", role="BED_LOADER")]))
    (params,) = session.opened
    assert params == {
        "account": "garden-shed-acct",
        "user": "GARDENER",
        "role": "BED_LOADER",
        "private_key_path": "/keys/gardener.p8",
        "login_timeout": 10,
        "network_timeout": 10,
    }


def test_an_sql_build_signs_in_with_the_contract_settings_and_its_own_role(session: type) -> None:
    session.extra_params = {"role": "SETTINGS_ROLE"}
    _run(_contract())
    (params,) = session.opened
    assert params["role"] == "SETTINGS_ROLE"
    assert session.resolved_with[0] is not None


@pytest.mark.parametrize(
    ("build", "environ", "role"),
    [
        pytest.param(_dbt("plots", role="BED_LOADER"), "ENV_ROLE", "BED_LOADER", id="resources"),
        pytest.param(_dbt("plots"), "ENV_ROLE", "ENV_ROLE", id="snowflake-role"),
        pytest.param(_dbt("plots"), None, None, id="default-role"),
    ],
)
def test_a_dbt_build_signs_in_as_its_generated_profile_does(
    session: type,
    monkeypatch: pytest.MonkeyPatch,
    build: Dict[str, Any],
    environ: Optional[str],
    role: Optional[str],
) -> None:
    """The profile forge generates reads the environment and the build's resources only: its
    role is resources.role, else SNOWFLAKE_ROLE, else none (the user's default role)."""
    if environ:
        monkeypatch.setenv("SNOWFLAKE_ROLE", environ)
    # A role the settings would give (SF_ROLE, a keyring): the generated profile never reads it.
    session.extra_params = {"role": "SETTINGS_ROLE"}
    _run(_contract(builds=[build]))
    (params,) = session.opened
    assert params.get("role") == role
    assert session.resolved_with == [None]


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(
            {"id": "s", "engine": "python", "properties": {"script": "x.py"}}, id="script"
        ),
        pytest.param({"id": "s", "engine": "dlt", "pattern": "acquisition"}, id="dlt"),
        pytest.param({"id": "s", "engine": "spark", "properties": {}}, id="spark"),
        pytest.param(
            {"id": "s", "engine": "dbt", "properties": {"model": "m"}}, id="dbt-no-platform"
        ),
        pytest.param({"id": "s", "engine": "dbt-snowflake"}, id="dbt-snowflake-no-platform"),
        pytest.param(_dbt("s", platform="duckdb"), id="dbt-duckdb"),
        # The runner sends a Spark job to Spark ahead of inline SQL, its SQL included.
        pytest.param(
            {
                **_sql("s"),
                "engine": "spark",
                "properties": {"sql": "SELECT 1", "parameters": {"spark": {"app": "plots.py"}}},
            },
            id="spark-with-sql",
        ),
    ],
)
def test_a_build_forge_does_not_sign_in_for_is_not_checked(
    session: type, capsys: pytest.CaptureFixture[str], build: Dict[str, Any]
) -> None:
    """A script, an acquisition or a job signs in on its own; a dbt build on no platform uses
    a local profile, or the project's own."""
    session.held = {ANALYSTS}
    assert _run(_contract(builds=[build])) == 0
    assert session.opened == []
    assert "Warning:" not in _out(capsys)


def test_a_session_that_fails_keeps_the_warnings_of_the_others(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS}
    session.refuse = "BED_LOADER"  # the session of build beds cannot be read
    assert _run(_contract(builds=[_sql("plots"), _sql("beds", role="BED_LOADER")])) == 0
    out = _out(capsys)
    assert "Warning: build plots runs on Snowflake as SHED_BUILDER" in out
    assert "Note: whether build beds reads masked values on Snowflake was not checked:" in out
    assert session.closed == 2


def test_a_browser_sign_in_is_not_started(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.extra_params = {"private_key_path": None, "authenticator": "externalbrowser"}
    assert _run(_contract()) == 0
    assert session.opened == []
    out = _out(capsys)
    assert (
        "was not checked: a browser sign-in (externalbrowser), which this check does not start"
        in out
    )


_ASKS = "which this check does not start: it signs in only with a key pair"
_PASSWORD = "gardener-password-not-a-secret"  # pragma: allowlist secret
_TOKEN = "gardener-token-not-a-secret"  # pragma: allowlist secret
_NO_KEY = {"private_key_path": None}


@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
@pytest.mark.parametrize(
    ("settings", "named"),
    [
        pytest.param(
            {**_NO_KEY, "authenticator": "username_password_mfa", "password": _PASSWORD},
            "an MFA sign-in (username_password_mfa), which asks for an approval",
            id="mfa",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "USERNAME_PASSWORD_MFA", "password": _PASSWORD},
            "an MFA sign-in (username_password_mfa)",
            id="mfa-upper-case",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "oauth_authorization_code"},
            "a browser sign-in (oauth_authorization_code)",
            id="oauth-in-a-browser",
        ),
        pytest.param(
            {**_NO_KEY, "password": _PASSWORD},
            "a password sign-in, for which Snowflake can ask an enrolled user for an MFA approval",
            id="password",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "snowflake", "password": _PASSWORD},
            "a password sign-in",
            id="password-named",
        ),
        # forge's connection sends a password for these, whatever they name: no token, no key.
        pytest.param(
            {**_NO_KEY, "authenticator": "oauth", "password": _PASSWORD},
            "a password sign-in",
            id="oauth-with-no-token",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "SNOWFLAKE_JWT", "password": _PASSWORD},
            "a password sign-in",
            id="key-pair-named-with-no-key",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "OAUTH_CLIENT_CREDENTIALS", "password": _PASSWORD},
            "a password sign-in",
            id="oauth-client-credentials",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "PROGRAMMATIC_ACCESS_TOKEN", "password": _PASSWORD},
            "a password sign-in",
            id="programmatic-access-token",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "https://garden-idp.okta.com", "password": _PASSWORD},
            "a password sign-in",
            id="okta",
        ),
        pytest.param(
            {**_NO_KEY, "authenticator": "https://garden-idp.okta.com"},
            "a sign-in other than a key pair, an OAuth token or workload identity",
            id="okta-with-no-password",
        ),
    ],
)
def test_a_sign_in_that_can_ask_a_person_is_not_started(
    session: type,
    capsys: pytest.CaptureFixture[str],
    settings: Dict[str, Any],
    named: str,
    dry_run: bool,
) -> None:
    """An MFA sign-in, a password (which Snowflake can answer with an MFA push for an enrolled
    user), a browser and anything this does not know are not started: the check would ask the
    person again on every build-mode apply, a dry run included. The notice names the sign-in
    and shows neither the password nor the identity provider's address."""
    session.extra_params = settings
    assert _run(_contract(), dry_run=dry_run) == 0
    assert session.opened == []
    out = _out(capsys)
    assert f"was not checked: {named}" in out
    assert _ASKS in out
    assert _PASSWORD not in out and "okta.com" not in out


@pytest.mark.parametrize(
    "settings",
    [
        pytest.param({}, id="key-pair"),
        pytest.param({"authenticator": "SNOWFLAKE_JWT"}, id="key-pair-named"),
        pytest.param(
            {**_NO_KEY, "authenticator": "oauth", "oauth_token": _TOKEN}, id="oauth-token"
        ),
        pytest.param({**_NO_KEY, "authenticator": "WORKLOAD_IDENTITY"}, id="workload-identity"),
    ],
)
def test_a_sign_in_that_asks_no_one_is_started(
    session: type, capsys: pytest.CaptureFixture[str], settings: Dict[str, Any]
) -> None:
    session.held = {ANALYSTS}
    session.extra_params = settings
    assert _run(_contract()) == 0
    assert len(session.opened) == 1
    assert "Warning: build plots runs on Snowflake as SHED_BUILDER" in _out(capsys)


def _gcp_contract() -> Dict[str, Any]:
    """The same product on BigQuery, built there: nothing of it is on Snowflake."""
    contract = _contract(builds=[_sql("plots", platform="gcp")])
    expose = contract["exposes"][0]
    expose["binding"] = {
        "platform": "gcp",
        "format": "bigquery_table",
        "location": {"project": "garden-proj", "dataset": "allotments", "table": "plots"},
    }
    return contract


def _templated_contract() -> Dict[str, Any]:
    """The Snowflake product with its platform written as a template the apply resolves."""
    contract = _contract()
    binding = contract["exposes"][0]["binding"]
    binding["platform"] = "{{ env.FLUID_PLATFORM }}"
    del binding["format"]
    return contract


@pytest.fixture
def no_file_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The contract file is never read again: the apply's contract is in hand."""
    monkeypatch.setattr(
        engine, "load_contract_with_overlay", lambda *a, **k: pytest.fail("read the file again")
    )
    # BigQuery's own step after a dbt build is not under test here.
    monkeypatch.setattr(engine, "bigquery_governance_after_dbt", lambda *a, **k: 0)


@pytest.mark.parametrize("dry_run", [False, True], ids=["apply", "dry-run"])
@pytest.mark.parametrize(
    ("contract", "provider"),
    [
        pytest.param(_gcp_contract, None, id="bigquery-contract"),
        pytest.param(_gcp_contract, "gcp", id="provider-named-gcp"),
    ],
)
def test_an_apply_that_is_not_on_snowflake_signs_in_to_nothing(
    session: type,
    no_file_read: None,
    capsys: pytest.CaptureFixture[str],
    contract: Any,
    provider: Optional[str],
    dry_run: bool,
) -> None:
    assert _run(contract(), dry_run=dry_run, provider=provider) == 0
    assert session.opened == [] and session.resolved_with == []
    assert "not checked" not in _out(capsys)


def test_a_platform_written_as_a_template_is_checked_as_it_resolves(
    session: type,
    no_file_read: None,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("FLUID_PLATFORM", "snowflake")
    session.held = {ANALYSTS}
    assert _run(_templated_contract()) == 0
    assert len(session.opened) == 1
    assert "Warning: build plots runs on Snowflake as SHED_BUILDER" in _out(capsys)


def test_the_reapply_after_a_build_follows_the_resolved_provider(
    monkeypatch: pytest.MonkeyPatch, no_file_read: None
) -> None:
    """A platform written as a template counts as it resolves: a Snowflake one is applied again
    after the build, so a table the build recreated gets back what it lost."""
    from fluid_build.cli import _snowflake_after_build as after

    applied: List[Any] = []
    monkeypatch.setattr(engine, "apply_again_after_build", lambda *a, **k: applied.append(1) or 0)
    monkeypatch.setenv("FLUID_PLATFORM", "snowflake")
    log = logging.getLogger("test")
    assert after.snowflake_governance_after_build(_args(), log, _gcp_contract()) == 0
    assert after.snowflake_governance_after_build(_args(provider="gcp"), log, _gcp_contract()) == 0
    assert applied == []
    assert after.snowflake_governance_after_build(_args(), log, _templated_contract()) == 0
    assert applied == [1]


def test_a_row_filter_is_numbered_as_the_contract_numbers_it(session: type) -> None:
    contract = _contract(
        rowFilters=["not a filter", {"principal": f"role:{VISITORS}", "where": "BED = 'N'"}]
    )
    (restriction,) = build_role.restrictions(contract)
    assert restriction.what == "policy.authz.rowFilters[1]"


@pytest.mark.parametrize("builds", [5, [{"engine": 5}], [{"engine": ["x"]}], [{"pattern": 5}]])
def test_plan_notes_survive_a_contract_they_cannot_read(builds: Any) -> None:
    contract = _contract()
    contract["builds"] = builds
    assert build_role.build_role_notes(contract) == []


# -- names from the contract or the server, as the terminal shows them -------------------------

#: A right-to-left override, which makes a terminal show the text after it reversed, and a bell.
RLO, BEL = "\u202e", "\x07"
_SPELLED_EXPOSE = "plo\\u202ets\\x07"
_SPELLED_COLUMN = "HOLDER\\u202e_PHONE\\x07"


def _odd_names() -> Dict[str, Any]:
    """An expose, its build and a restricted column whose names hold ``RLO`` and ``BEL``."""
    expose_id, column = f"plo{RLO}ts{BEL}", f"HOLDER{RLO}_PHONE{BEL}"
    contract = _contract(
        builds=[_sql(expose_id)],
        columnRestrictions=[
            {"principal": f"role:{ANALYSTS}", "columns": [column], "access": "deny"}
        ],
    )
    contract["exposes"][0]["exposeId"] = expose_id
    contract["exposes"][0]["contract"]["schema"][1]["name"] = column
    return contract


def test_the_warning_spells_what_a_terminal_would_not_show_as_written(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    session.held = {ANALYSTS}
    session.current_role = f"SHED{RLO}BUILDER"
    assert _run(_odd_names()) == 0
    out = _out(capsys)
    assert RLO not in out and BEL not in out
    assert f"Warning: build {_SPELLED_EXPOSE} runs on Snowflake as SHED\\u202eBUILDER" in out
    assert f"exposes[{_SPELLED_EXPOSE}] column {_SPELLED_COLUMN} (covers {ANALYSTS})" in out
    assert "leave SHED\\u202eBUILDER out of the grants" in out


def test_a_note_that_a_build_was_not_checked_spells_its_name(
    session: type, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused(**params: Any) -> Any:
        raise ConnectionError("250001: could not connect")

    monkeypatch.setattr("fluid_build.providers.snowflake.connection.SnowflakeConnection", refused)
    assert _run(_odd_names()) == 0
    out = _out(capsys)
    assert RLO not in out and BEL not in out
    assert f"whether build {_SPELLED_EXPOSE} reads masked values" in out


def test_the_event_keeps_each_name_as_written_and_escapes_it(
    session: type, caplog: pytest.LogCaptureFixture
) -> None:
    session.held = {ANALYSTS}
    session.current_role = f"SHED{RLO}BUILDER"
    with caplog.at_level(logging.DEBUG, logger="test"):
        _run(_odd_names())
    (record,) = [r for r in caplog.records if build_role.EVENT in r.getMessage()]
    assert RLO not in record.getMessage() and BEL not in record.getMessage()
    (event,) = _events(caplog)
    assert event["current_role"] == f"SHED{RLO}BUILDER"
    assert event["restrictions"][0]["expose"] == f"plo{RLO}ts{BEL}"
    assert event["restrictions"][0]["what"] == f"column HOLDER{RLO}_PHONE{BEL}"


def test_the_plan_note_spells_a_role_name(monkeypatch: pytest.MonkeyPatch) -> None:
    covered = [build_role.Restriction("plots", "column BED", (f"BED{RLO}_READERS{BEL}",))]
    monkeypatch.setattr(build_role, "restrictions", lambda contract: covered)
    (note,) = build_role.build_role_notes(_contract())
    assert RLO not in note and BEL not in note
    assert "holding BED\\u202e_READERS\\x07 (directly" in note


def test_a_name_the_terminal_cannot_write_does_not_fail_the_apply(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    """A lone surrogate, which a JSON contract can hold, cannot be written as UTF-8: printed as
    it is, it raised from the warning and failed the apply, which the check must never do."""
    session.held = {ANALYSTS}
    contract = _odd_names()
    contract["exposes"][0]["exposeId"] = "plots\ud800"
    assert _run(contract) == 0
    assert "exposes[plots\\ud800]" in _out(capsys)


def test_a_line_break_in_a_name_cannot_start_a_line_of_the_warning(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    """A line break in a name is kept, as a typed error keeps it, but the line after it starts
    deeper than the warning's own lines: it cannot pose as another restriction."""
    session.held = {ANALYSTS}
    contract = _odd_names()
    column = "HOLDER\n  - exposes[shed]"
    contract["exposes"][0]["contract"]["schema"][1]["name"] = column
    contract["exposes"][0]["policy"]["authz"]["columnRestrictions"][0]["columns"] = [column]
    assert _run(contract) == 0
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("      - exposes[shed] (covers") for line in lines)
    assert not any(line.startswith("  - exposes[shed]") for line in lines)


def test_the_warning_spells_what_a_typed_error_spells(
    session: type, capsys: pytest.CaptureFixture[str]
) -> None:
    from tests.test_typed_error_text_spelled import HOSTILE, SPELLED

    session.held = {ANALYSTS}
    contract = _odd_names()
    contract["exposes"][0]["contract"]["schema"][1]["name"] = HOSTILE
    contract["exposes"][0]["policy"]["authz"]["columnRestrictions"][0]["columns"] = [HOSTILE]
    assert _run(contract) == 0
    assert f"column {SPELLED} (covers {ANALYSTS})" in _out(capsys)


def test_a_line_break_in_a_role_name_sits_deeper_than_the_plans_own_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``fluid plan`` prints its own items two columns in (``  - ...``): a role name's next line
    starts four columns in."""
    covered = [build_role.Restriction("plots", "column BED", ("BED_READERS\n- shed",))]
    monkeypatch.setattr(build_role, "restrictions", lambda contract: covered)
    (note,) = build_role.build_role_notes(_contract())
    assert "BED_READERS\n    - shed (directly" in note
