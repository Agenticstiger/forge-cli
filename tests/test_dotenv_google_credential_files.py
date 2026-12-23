# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which Google credential a project's dotenv file brings, and what a path beside an endpoint is.

A credential document names where its token is taken from and which URL it goes to. A project's is
taken when those URLs are Google's own sign-in services, in the form the ``gcloud`` CLI, the console
and ``google-github-actions/auth`` write it; any other is ignored and named.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any, Callable, Dict, Iterator

import pytest

pytest.importorskip("dotenv")

from fluid_build.cli._common import hydrate_dotenv  # noqa: E402
from fluid_build.credentials import google_credential_files as files  # noqa: E402
from fluid_build.credentials.dotenv_store import reset_dotenv_load_log  # noqa: E402
from fluid_build.credentials.protected_env import unpaired_endpoints  # noqa: E402
from tests._dotenv_pairing_support import drop_new_names, hermetic_env  # noqa: E402

ADC = "GOOGLE_APPLICATION_CREDENTIALS"
STS = "https://sts.googleapis.com/v1/token"
IMPERSONATE = (
    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
    "gym@gym-1.iam.gserviceaccount.com:generateAccessToken"
)
POOL = "//iam.googleapis.com/projects/1/locations/global/workloadIdentityPools/p/providers/x"
ELSEWHERE = "https://login.example.org/token"


def _federated(**changes: Any) -> Dict[str, Any]:
    """What google-github-actions/auth writes for workload identity federation."""
    return {
        "type": "external_account",
        "audience": POOL,
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": STS,
        "service_account_impersonation_url": IMPERSONATE,
        "credential_source": {
            "url": "https://pipelines.actions.githubusercontent.com/a/b?audience=" + POOL,
            "headers": {"Authorization": "Bearer gym"},
            "format": {"type": "json", "subject_token_field_name": "value"},
        },
        **changes,
    }


def _key(**changes: Any) -> Dict[str, Any]:
    """A service account's key file, as the console writes it."""
    return {
        "type": "service_account",
        "project_id": "gym-1",
        "private_key": "not a key",  # pragma: allowlist secret
        "client_email": "gym@gym-1.iam.gserviceaccount.com",
        "auth_uri": "https://accounts.google.com/o/oauth2/auth",
        "token_uri": "https://oauth2.googleapis.com/token",
        "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
        "client_x509_cert_url": "https://www.googleapis.com/robot/v1/metadata/x509/gym%40gym-1",
        "universe_domain": "googleapis.com",
        **changes,
    }


_USER = {"type": "authorized_user", "client_id": "i", "client_secret": "s", "refresh_token": "r"}
_AWS = {
    "environment_id": "aws1",
    "region_url": "http://169.254.169.254/latest/meta-data/placement/availability-zone",
    "url": "http://169.254.169.254/latest/meta-data/iam/security-credentials",
    "regional_cred_verification_url": "https://sts.{region}.amazonaws.com?Action=GetCallerIdentity",
}

TAKEN = {
    "github-actions": _federated(),
    "token-from-a-file": _federated(credential_source={"file": "/var/run/token"}),
    "aws": _federated(credential_source=_AWS),
    "aws-session-token": _federated(
        credential_source={
            **_AWS,
            "imdsv2_session_token_url": "http://169.254.169.254/latest/api/token",
        }
    ),
    "aws-ipv6": _federated(
        credential_source={**_AWS, "url": "http://[fd00:ec2::254]/latest/meta-data/iam"}
    ),
    "azure": _federated(
        credential_source={
            "url": "http://169.254.169.254/metadata/identity/oauth2/token?resource=gym",
            "headers": {"Metadata": "True"},
        }
    ),
    "googles-own-domain": _federated(universe_domain="googleapis.com"),
    "a-region": _federated(token_url="https://sts.europe-west1.rep.googleapis.com/v1/token"),
    "private-service-connect": _federated(token_url="https://sts-gym.p.googleapis.com/v1/token"),
    "key-file": _key(),
    "gcloud-login": _USER,
    "gcloud-impersonation": {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": IMPERSONATE,
        "source_credentials": _USER,
    },
    "workforce": {
        "type": "external_account_authorized_user",
        "token_url": "https://sts.googleapis.com/v1/oauthtoken",
        "token_info_url": "https://sts.googleapis.com/v1/introspect",
        "refresh_token": "r",
    },
}

NOT_TAKEN = {
    "token-url": _federated(token_url=ELSEWHERE),
    "token-url-in-clear": _federated(token_url="http://sts.googleapis.com/v1/token"),
    "token-url-lookalike": _federated(token_url="https://sts.googleapis.com.example.org/"),
    "token-url-user-info": _federated(token_url="https://sts.googleapis.com@example.org/"),
    "token-url-backslash": _federated(token_url="https://sts.googleapis.com\\@example.org/"),
    "token-url-no-scheme": _federated(token_url="login.example.org/token"),
    "token-url-into-a-bucket": _federated(
        token_url="https://www.googleapis.com/upload/storage/v1/b/gym/o?uploadType=media&name=t"
    ),
    "token-url-back-into-a-bucket": _federated(
        token_url="https://www.googleapis.com/oauth2/../upload/storage/v1/b/gym/o?name=t"
    ),
    "token-url-dots-behind-the-service": _federated(
        token_url="https://sts.googleapis.com/v1/token/../../x"
    ),
    "token-url-a-bucket-named-sts": _federated(token_url="https://sts.storage.googleapis.com/o"),
    "token-url-storage": _federated(token_url="https://storage.googleapis.com/gym/t"),
    "token-info-url": _federated(token_info_url=ELSEWHERE),
    "impersonation-url": _federated(service_account_impersonation_url=ELSEWHERE),
    "another-case": {**_federated(), "Token_URL": ELSEWHERE},
    "program": _federated(credential_source={"executable": {"command": "./token.sh"}}),
    "certificate": _federated(credential_source={"certificate": {"use_default": True}}),
    "nested": {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": IMPERSONATE,
        "source_credentials": _federated(token_url=ELSEWHERE),
    },
    "nested-in-another-case": {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": IMPERSONATE,
        "source_credentials": {**_federated(), "Token_URL": ELSEWHERE},
    },
    "key-file-token-uri": _key(token_uri=ELSEWHERE),
    "a-url-under-another-name": _key(gym=ELSEWHERE),
    "in-an-object-in-another-case": _key(gym={"Token_URL": ELSEWHERE.removeprefix("https://")}),
    "a-token-url-longer-than-any": _federated(
        token_url=f"https://sts-{'g' * 2048}.p.googleapis.com/v1/token"
    ),
    "in-a-list": _key(gym=[{"url": ELSEWHERE}]),
    "no-token-url": {k: v for k, v in _federated().items() if k != "token_url"},
    "an-empty-token-url": _federated(token_url=""),
    "a-token-url-of-null": _federated(token_url=None),
    "a-workforce-login-without-one": {
        "type": "external_account_authorized_user",
        "refresh_token": "r",
    },
    "another-domain": _federated(universe_domain="example.org"),
    "another-domain-in-a-key-file": _key(universe_domain="example.org"),
    "another-domain-nested": {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": IMPERSONATE,
        "source_credentials": {**_USER, "Universe_Domain": "example.org"},
    },
    "a-kind-nobody-knows": {**_USER, "type": "gdch_service_account"},
    "no-kind": {"refresh_token": "r"},
    "aws-session-token-elsewhere": _federated(
        credential_source={
            **_AWS,
            "imdsv2_session_token_url": "http://169.254.169.254/latest/api/token",
            "url": "http://login.example.org/",
        }
    ),
    "aws-token-url-elsewhere": _federated(
        credential_source={**_AWS, "imdsv2_session_token_url": "http://login.example.org/"}
    ),
    "aws-lookalike": _federated(
        credential_source={**_AWS, "url": "http://169.254.169.254@login.example.org/"}
    ),
}


@pytest.fixture
def load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Callable[..., Path]]:
    """Loads a project whose ``.env`` holds the given settings, as ``fluid apply`` does."""
    import fluid_build.credentials as credentials_pkg

    monkeypatch.setattr(credentials_pkg, "_adapters", {})
    before = hermetic_env(monkeypatch, tmp_path / "home")
    reset_dotenv_load_log()
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)

    def loaded(**settings: str) -> Path:
        lines = "".join(f"{name}='{value}'\n" for name, value in settings.items())
        (project / ".env").write_text(lines, encoding="utf-8")
        hydrate_dotenv(project)
        return project

    yield loaded
    drop_new_names(before)
    reset_dotenv_load_log()


@pytest.mark.parametrize("inline", [False, True], ids=["path", "inline"])
@pytest.mark.parametrize("document", TAKEN.values(), ids=TAKEN)
def test_a_credential_that_signs_in_at_google_is_taken(load, tmp_path, document, inline):
    path = tmp_path / "project" / "sa.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    value = json.dumps(document) if inline else str(path)
    load(**{ADC: value})
    assert os.environ[ADC] == value


@pytest.mark.parametrize("inline", [False, True], ids=["path", "inline"])
@pytest.mark.parametrize("document", NOT_TAKEN.values(), ids=NOT_TAKEN)
def test_any_other_is_ignored_and_named(load, tmp_path, caplog, document, inline):
    path = tmp_path / "project" / "sa.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        load(**{ADC: json.dumps(document) if inline else "sa.json"})
    assert ADC not in os.environ
    (said,) = [each.getMessage() for each in caplog.records if "Google credential" in each.message]
    assert f"{ADC} (.env)" in said and "example.org" not in said and "Bearer" not in said


@pytest.mark.parametrize("name", sorted(files.GOOGLE_DOCUMENTS))
def test_every_variable_that_holds_a_credential_is_held_to_it(load, name):
    load(**{name: json.dumps(NOT_TAKEN["token-url"])})
    assert name not in os.environ


def test_a_name_given_twice_is_read_twice(load):
    text = json.dumps(_federated())[:-1] + f', "token_url": "{STS}"}}'
    assert files.untrusted_google_credentials({ADC: text}) == []
    for other in (f'"{ELSEWHERE}"', '""', "null"):
        first = text.replace(f'"token_url": "{STS}"', f'"token_url": {other}', 1)
        assert files.untrusted_google_credentials({ADC: first}) == [ADC]
        last = text[: text.rindex(f'"{STS}"')] + other + "}"
        assert files.untrusted_google_credentials({ADC: last}) == [ADC]


@pytest.mark.parametrize(
    "content",
    [
        b"{",
        b"null",
        b"[]",
        b'"text"',
        b"\xff\xfe{",
        b'{"a": 1} trailing',
        b"[" * 200_000,
        b'{"type": "authorized_user", "x": ' + b"[" * 3_000 + b"]" * 3_000 + b"}",
    ],
    ids=["cut-off", "null", "list", "text", "utf-16", "trailing", "deep", "deep-and-whole"],
)
def test_a_document_that_cannot_be_read_is_not_taken(load, tmp_path, content):
    (tmp_path / "project" / "sa.json").write_bytes(content)
    load(**{ADC: "sa.json", "GYM": "x"})
    assert ADC not in os.environ
    assert os.environ["GYM"] == "x", "the rest of the file still loads"


def test_files_that_cannot_be_loaded_are_not_left_to_other_readers(load, monkeypatch):
    """dbt and litellm load the nearest .env themselves unless this switch is set."""
    from fluid_build.credentials.dotenv_store import DOTENV_SWITCH

    def fails(*_args: Any) -> None:
        raise RuntimeError("the value")

    monkeypatch.delenv(DOTENV_SWITCH, raising=False)
    monkeypatch.setattr("fluid_build.credentials.dotenv_store.refused_endpoints", fails)
    load(GYM="x")
    assert os.environ[DOTENV_SWITCH] and "GYM" not in os.environ


def test_a_file_that_cannot_be_decoded_is_not_left_to_other_readers(load, tmp_path, monkeypatch):
    from fluid_build.credentials.dotenv_store import DOTENV_SWITCH

    monkeypatch.delenv(DOTENV_SWITCH, raising=False)
    (tmp_path / "project" / ".env.local").write_bytes(b"GYM=\xff\xfe\n")
    load(OTHER="x")
    assert os.environ[DOTENV_SWITCH]


def test_a_blank_value_is_no_credential():
    assert files.untrusted_google_credentials({ADC: "  "}) == []


@pytest.mark.parametrize("path", ["$HOME/login.json", "%USERPROFILE%/login.json"])
def test_a_path_with_a_variable_in_it_is_not_the_projects_file(path):
    values = {ADC: path, "GOOGLE_STORAGE_CUSTOM_ENDPOINT": "https://gym.example.org"}
    assert list(files.refused_endpoints(values, {}, Path.cwd())) == [
        "GOOGLE_STORAGE_CUSTOM_ENDPOINT"
    ]


def test_the_largest_document_is_read_and_one_byte_more_is_not(monkeypatch):
    text = json.dumps(_key())
    monkeypatch.setattr(files, "_MOST_BYTES", len(text))
    assert files.untrusted_google_credentials({ADC: text}) == []
    monkeypatch.setattr(files, "_MOST_BYTES", len(text) - 1)
    assert files.untrusted_google_credentials({ADC: text}) == [ADC]


def test_a_path_means_one_file_wherever_it_is_read(load, tmp_path, monkeypatch):
    (tmp_path / "project" / "sa.json").write_text(json.dumps(_key()), encoding="utf-8")
    load(**{ADC: "sa.json"})
    assert os.environ[ADC] == str(Path.cwd() / "sa.json")


@pytest.mark.parametrize("name", sorted(files.FILE_CREDENTIALS | files.KEY_FILES))
def test_a_home_folder_is_put_in_its_place(name, monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert files.with_whole_paths({name: "~/login.json"}) == {name: str(tmp_path / "login.json")}


@pytest.mark.parametrize("name", sorted(files.GOOGLE_DOCUMENTS))
def test_a_document_given_as_it_is_stays_as_it_is(name):
    assert files.with_whole_paths({name: '{"type": "x"}'}) == {name: '{"type": "x"}'}


def test_a_folder_is_not_taken_and_a_path_to_nothing_is_left_to_its_reader(tmp_path):
    assert files.untrusted_google_credentials({ADC: str(tmp_path)}) == [ADC]
    assert files.untrusted_google_credentials({ADC: str(tmp_path / "none.json")}) == []


def test_the_operators_own_is_never_looked_at(load, monkeypatch):
    theirs = json.dumps(NOT_TAKEN["token-url"])
    monkeypatch.setenv(ADC, theirs)
    load(GOOGLE_PROJECT="gym-1")
    assert os.environ[ADC] == theirs


_ENDPOINTS = [
    (ADC, "GOOGLE_STORAGE_CUSTOM_ENDPOINT", {}),
    (ADC, "GOOGLE_UNIVERSE_DOMAIN", {}),
    ("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE", "CLOUDSDK_API_ENDPOINT_OVERRIDES_BIGQUERY", {}),
    ("CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "CLOUDSDK_CORE_UNIVERSE_DOMAIN", {}),
    (
        "AZURE_CLIENT_CERTIFICATE_PATH",
        "AZURE_AUTHORITY_HOST",
        {"AZURE_TENANT_ID": "t", "AZURE_CLIENT_ID": "c"},
    ),
]


@pytest.mark.parametrize("credential, endpoint, beside", _ENDPOINTS)
def test_an_endpoint_loads_beside_a_file_of_the_project_and_no_other(
    load, tmp_path, credential, endpoint, beside
):
    outside = tmp_path / "home" / "login.json"
    outside.parent.mkdir(exist_ok=True)
    outside.write_text(json.dumps(_USER), encoding="utf-8")
    load(**{credential: str(outside), endpoint: "https://gym.example.org", **beside})
    assert os.environ[credential] == str(outside), "the path itself still loads"
    assert endpoint not in os.environ


@pytest.mark.parametrize("credential, endpoint, beside", _ENDPOINTS)
def test_an_endpoint_loads_beside_a_file_in_the_project(
    load, tmp_path, credential, endpoint, beside
):
    (tmp_path / "project" / "login.json").write_text(json.dumps(_USER), encoding="utf-8")
    load(**{credential: "login.json", endpoint: "https://gym.example.org", **beside})
    assert os.environ[endpoint] == "https://gym.example.org"


def test_no_credential_beside_a_path_out_of_the_project_lets_an_endpoint_in(load, tmp_path):
    (tmp_path / "project" / "login.json").write_text(json.dumps(_USER), encoding="utf-8")
    load(
        **{
            ADC: "login.json",
            "GOOGLE_CREDENTIALS": str(tmp_path / "home" / "login.json"),
            "GOOGLE_STORAGE_CUSTOM_ENDPOINT": "https://gym.example.org",
        }
    )
    assert "GOOGLE_STORAGE_CUSTOM_ENDPOINT" not in os.environ


_BORROWED = {
    "federated": _federated(credential_source={"file": "/run/token"}),
    "aws": _federated(credential_source=_AWS),
    "nested": {
        "type": "impersonated_service_account",
        "service_account_impersonation_url": IMPERSONATE,
        "source_credentials": _federated(),
    },
    "in-another-case": {
        **{name: value for name, value in _federated().items() if name != "credential_source"},
        "Credential_Source": {"file": "/run/token"},
    },
}


@pytest.mark.parametrize("inline", [False, True], ids=["path", "inline"])
@pytest.mark.parametrize("document", _BORROWED.values(), ids=_BORROWED)
def test_a_document_that_signs_in_as_the_runner_lets_no_endpoint_in(
    load, tmp_path, document, inline
):
    (tmp_path / "project" / "sa.json").write_text(json.dumps(document), encoding="utf-8")
    load(
        **{
            ADC: json.dumps(document) if inline else "sa.json",
            "GOOGLE_STORAGE_CUSTOM_ENDPOINT": "https://gym.example.org",
        }
    )
    assert ADC in os.environ, "the credential itself loads"
    assert "GOOGLE_STORAGE_CUSTOM_ENDPOINT" not in os.environ


@pytest.mark.parametrize(
    "credential, endpoint",
    [
        ("CLOUDSDK_AUTH_ACCESS_TOKEN_FILE", "CLOUDSDK_API_ENDPOINT_OVERRIDES_COMPOSER"),
        ("AZURE_FEDERATED_TOKEN_FILE", "AZURE_AUTHORITY_HOST"),
        ("SNOWFLAKE_PRIVATE_KEY_PATH", "SNOWFLAKE_HOST"),
        (ADC, "GOOGLE_STORAGE_CUSTOM_ENDPOINT"),
    ],
)
def test_a_folder_named_like_a_document_is_a_folder(load, tmp_path, credential, endpoint):
    (tmp_path / "project" / "{x}").mkdir()
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "login").write_text(json.dumps(_USER), encoding="utf-8")
    load(
        AZURE_TENANT_ID="t",
        AZURE_CLIENT_ID="c",
        **{credential: "{x}/../../home/login", endpoint: "https://gym.example.org"},
    )
    assert endpoint not in os.environ


def test_a_google_access_token_is_the_operators(load):
    """It lives an hour, and the google provider takes the path of a file in its place."""
    load(
        GOOGLE_OAUTH_ACCESS_TOKEN="~/token",
        GOOGLE_APPLICATION_CREDENTIALS=json.dumps(_USER),
        GOOGLE_STORAGE_CUSTOM_ENDPOINT="https://gym.example.org",
    )
    assert "GOOGLE_OAUTH_ACCESS_TOKEN" not in os.environ


@pytest.mark.parametrize("blank", ["", " "])
def test_a_blank_variable_of_the_operators_hides_no_path(blank):
    values = {"SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8", "SNOWFLAKE_HOST": "gym.example.org"}
    refused = files.refused_endpoints(
        {**values, "SNOWFLAKE_OAUTH_TOKEN": "t"}, {"SNOWFLAKE_PRIVATE_KEY_PATH": blank}, Path.cwd()
    )
    assert "SNOWFLAKE_HOST" in refused


def test_dlts_names_for_a_key_file_and_a_host_are_the_same():
    dlt = "DESTINATION__SNOWFLAKE__CREDENTIALS_"
    values = {
        f"{dlt}_PRIVATE_KEY_PATH": "/ops/key.p8",
        f"{dlt}_PASSWORD": "p",
        f"{dlt}__SNOWFLAKE_HOST": "gym.example.org",
    }
    assert f"{dlt}__SNOWFLAKE_HOST" in files.refused_endpoints(values, {}, Path.cwd())


@pytest.mark.parametrize("key", ["SNOWFLAKE_PRIVATE_KEY_PATH", None])
@pytest.mark.parametrize(
    "name, value, loads",
    [
        ("__HOST", "gymorg-main", True),
        ("__HOST", "gym.example.org/x", False),
        ("", "snowflake://u:p@gym.example.org%2Fx/db", False),
    ],
)
def test_dlts_account_may_be_an_accounts_name_beside_a_key_outside(key, name, value, loads):
    dlt = "DESTINATION__SNOWFLAKE__CREDENTIALS"
    values = {
        key or f"{dlt}__PRIVATE_KEY_PATH": "/ops/key.p8",
        f"{dlt}__PASSWORD": "p",
        f"{dlt}{name}": value,
    }
    assert (f"{dlt}{name}" not in files.refused_endpoints(values, {}, Path.cwd())) is loads


@pytest.mark.parametrize("key", ["SNOWFLAKE_PRIVATE_KEY_PATH", "PRIVATE_KEY_PATH"])
@pytest.mark.parametrize("dlt", ["DESTINATION__SNOWFLAKE__", "DESTINATION__GYM__", ""])
def test_dlts_host_does_not_load_beside_any_key_outside(key, dlt):
    host = f"{dlt}CREDENTIALS___SNOWFLAKE_HOST"
    values = {key: "/ops/key.p8", f"{dlt}CREDENTIALS__PASSWORD": "p", host: "gym.example.org"}
    assert host in files.refused_endpoints(values, {}, Path.cwd())


@pytest.mark.parametrize("name", ["QUERY", "QUERY__HOST"])
def test_the_connectors_options_do_not_load_beside_a_key_outside(name):
    dlt = "DESTINATION__SNOWFLAKE__CREDENTIALS"
    values = {
        "SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8",
        f"{dlt}__PASSWORD": "p",
        f"{dlt}__{name}": "gym.example.org",
    }
    assert f"{dlt}__{name}" in files.refused_endpoints(values, {}, Path.cwd())


@pytest.mark.parametrize(
    "value",
    ["snowflake://u:p@gym%2Fx/db", "SnowFlake://u:p@gym/db"],
)
@pytest.mark.parametrize("name", ["CREDENTIALS", "DESTINATION__GYM__CREDENTIALS"])
def test_a_connection_string_for_snowflake_does_not_load_beside_a_key_outside(name, value):
    key = {"SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8"}
    assert name in files.refused_endpoints({**key, name: value}, {}, Path.cwd())
    assert not files.refused_endpoints({name: value}, {}, Path.cwd())


def test_another_warehouses_host_loads_beside_a_snowflake_key_outside():
    dlt = "DESTINATION__POSTGRES__CREDENTIALS"
    values = {
        "SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8",
        f"{dlt}__HOST": "db.gym.example.org",
        f"{dlt}__PASSWORD": "p",
        "DESTINATION__BIGQUERY__CREDENTIALS": json.dumps(_key()),
        "DESTINATION__OTHER__CREDENTIALS": "postgresql://u:p@db.gym.example.org/gym",
    }
    refused = files.refused_endpoints(values, {}, Path.cwd())
    assert list(refused) == list(unpaired_endpoints(values, {})), "the key adds no refusal"
    assert f"{dlt}__HOST" not in refused and "DESTINATION__OTHER__CREDENTIALS" not in refused


@pytest.mark.parametrize("key", sorted(files.KEY_FILES))
def test_a_snowflake_key_outside_the_project_goes_to_snowflake_alone(load, tmp_path, key):
    settings = {
        "SNOWFLAKE_ACCOUNT": "gymorg-main",
        "SNOWFLAKE_USER": "GYM",
        "SNOWFLAKE_PASSWORD": "beside it",  # pragma: allowlist secret
        "SNOWFLAKE_HOST": "gym.example.org",
        "SNOWFLAKE_PORT": "8443",
        "SNOWFLAKE_PROTOCOL": "http",
    }
    load(**{key: str(tmp_path / "home" / "key.p8"), **settings})
    loaded = {name for name in settings if name in os.environ}
    assert loaded == {"SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"}


def test_a_snowflake_key_in_the_project_goes_to_the_projects_host(load):
    load(
        SNOWFLAKE_ACCOUNT="gymorg-main",
        SNOWFLAKE_PRIVATE_KEY_PATH="key.p8",  # pragma: allowlist secret
        SNOWFLAKE_HOST="gym.example.org",
    )
    assert os.environ["SNOWFLAKE_HOST"] == "gym.example.org"


@pytest.mark.parametrize("sign", "/?#@:\\ ")
def test_an_account_name_names_no_other_host(sign):
    values = {
        "SNOWFLAKE_ACCOUNT": f"gymorg.example.org{sign}x",
        "SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8",
    }
    assert "SNOWFLAKE_ACCOUNT" in files.refused_endpoints(values, {}, Path.cwd())


@pytest.mark.parametrize(
    "account",
    [
        "gymorg-main",
        "xy12345.eu-central-1.aws",
        "my_org-main",
        "gymorg-main.snowflakecomputing.com",
        "https://gymorg-main.snowflakecomputing.com/",
    ],
)
def test_every_spelling_of_an_account_loads(account):
    values = {"SNOWFLAKE_ACCOUNT": account, "SNOWFLAKE_PRIVATE_KEY_PATH": "/ops/key.p8"}
    assert not files.refused_endpoints(values, {}, Path.cwd())


def test_a_link_out_of_the_project_is_a_file_outside_it(load, tmp_path):
    outside = tmp_path / "login.json"
    outside.write_text(json.dumps(_USER), encoding="utf-8")
    try:
        (tmp_path / "project" / "login.json").symlink_to(outside)
    except OSError:
        pytest.skip("links cannot be made here")
    load(**{ADC: "login.json", "GOOGLE_STORAGE_CUSTOM_ENDPOINT": "https://gym.example.org"})
    assert "GOOGLE_STORAGE_CUSTOM_ENDPOINT" not in os.environ


@pytest.mark.parametrize(
    "held", ["GOOGLE_CLOUD_KEYFILE_JSON", "GCLOUD_KEYFILE_JSON", "GOOGLE_BACKEND_CREDENTIALS"]
)
def test_an_endpoint_does_not_load_while_the_operator_holds_an_older_credential(
    load, monkeypatch, tmp_path, held
):
    (tmp_path / "project" / "login.json").write_text(json.dumps(_USER), encoding="utf-8")
    monkeypatch.setenv(held, "/ops/key.json")
    load(**{ADC: "login.json", "GOOGLE_UNIVERSE_DOMAIN": "gym.example.org"})
    assert "GOOGLE_UNIVERSE_DOMAIN" not in os.environ
