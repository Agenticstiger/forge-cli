# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A saved catalog source signs in as it was saved, or the command stops.

Every test puts another identity in reach (environment variables, a profile, a netrc file).
Names and values are invented; the only address is a closed port of this machine.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
import yaml

from fluid_build.cli.ai_source_setup import _FIELD_PROMPTS
from fluid_build.copilot.catalog import credentials as creds
from fluid_build.copilot.catalog.base import CatalogConfigError
from fluid_build.copilot.catalog.credentials import CredentialResolver
from fluid_build.copilot.catalog.glue import GlueCatalogAdapter, _refuse_another_login
from fluid_build.copilot.catalog.unity import UnityCatalogAdapter

pytestmark = pytest.mark.unit

NOWHERE = "http://127.0.0.1:9"
MODELS = {
    "snowflake": creds.SnowflakeCredentials,
    "unity": creds.UnityCredentials,
    "bigquery": creds.BigQueryCredentials,
    "dataplex": creds.DataplexCredentials,
    "glue": creds.GlueCredentials,
    "datahub": creds.DataHubCredentials,
    "datamesh_manager": creds.DataMeshManagerCredentials,
}


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home, no keyring entry, and none of this machine's own settings."""
    for name in list(os.environ):
        if name.startswith(("AWS_", "DATABRICKS_", "DATAHUB_", "GOOGLE_", "FLUID_", "ARM_")):
            monkeypatch.delenv(name)
    monkeypatch.delenv("NETRC", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "aws-config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "aws-credentials"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lambda *_a: None))
    return tmp_path


def _saved(
    home: Path, source: str, config: Dict[str, Any], secrets: Optional[Dict[str, str]] = None
) -> Any:
    path = home / "sources.yaml"
    entry = {"source_type": source, "config": config}
    path.write_text(yaml.safe_dump({"sources": {"library": entry}}), encoding="utf-8")
    keyring = SimpleNamespace(
        get_password=lambda *_a: json.dumps(secrets) if secrets is not None else None
    )
    return CredentialResolver(sources_config_path=path, keyring_module=keyring).resolve(
        catalog_name=source, credential_type=MODELS[source], credential_id="library"
    )


class TestUnity:
    def test_a_saved_token_is_used_with_another_auth_type_in_the_environment(
        self, home, monkeypatch
    ):
        core = pytest.importorskip("databricks.sdk.core")
        # Else the SDK asks the host about itself, for five minutes when nothing answers.
        monkeypatch.setattr(core.Config, "_resolve_host_metadata", lambda self: None, raising=False)
        monkeypatch.setenv("DATABRICKS_AUTH_TYPE", "oauth-m2m")
        monkeypatch.setenv("DATABRICKS_CLIENT_ID", "other-id")
        monkeypatch.setenv("DATABRICKS_CLIENT_SECRET", "other-value")
        source = _saved(
            home, "unity", {"host": NOWHERE, "auth_method": "pat"}, {"token": "library-token"}
        )
        config = core.Config(**source.to_connection_kwargs())
        assert config.auth_type == "pat"
        assert config.authenticate() == {"Authorization": "Bearer library-token"}

    def test_a_saved_google_key_file_is_the_one_that_is_read(self, home, monkeypatch):
        monkeypatch.setenv("DATABRICKS_TOKEN", "other-token")
        key = home / "library.json"
        key.write_text("{}", encoding="utf-8")
        source = _saved(
            home,
            "unity",
            {"host": NOWHERE, "auth_method": "google_id", "google_service_account_path": str(key)},
        )
        given = source.to_connection_kwargs()
        assert given["auth_type"] == "google-credentials"
        assert given["google_credentials"] == str(key) and "google_service_account" not in given

    def test_an_account_to_impersonate_stays_one(self, home):
        account = "library@project.iam.gserviceaccount.com"
        config = {"host": NOWHERE, "auth_method": "google_id"}
        source = _saved(home, "unity", {**config, "google_service_account_path": account})
        given = source.to_connection_kwargs()
        assert given["google_service_account"] == account and given["auth_type"] == "google-id"

    def test_a_key_file_that_is_not_there_is_named(self, home):
        """By the command too, and not as a connection that failed."""
        pytest.importorskip("databricks.sdk")
        config = {"host": NOWHERE, "auth_method": "google_id"}
        source = _saved(home, "unity", {**config, "google_service_account_path": "a@b.json"})
        with pytest.raises(CatalogConfigError, match="is no file"):
            UnityCatalogAdapter(source)._client()

    @pytest.mark.parametrize("name", ["DATABRICKS_GROUP_ID", "DATABRICKS_DISCOVERY_URL"])
    def test_a_client_is_not_sent_elsewhere_or_as_a_group(self, home, monkeypatch, name):
        monkeypatch.setenv(name, "other-value")
        config = {"host": NOWHERE, "auth_method": "oauth_m2m", "oauth_client_id": "library-id"}
        stored = {"oauth_client_secret": "library-value"}  # pragma: allowlist secret
        with pytest.raises(CatalogConfigError, match=name) as refused:
            _saved(home, "unity", config, stored)
        said = str(refused.value) + " ".join(refused.value.suggestions)
        assert "other-value" not in said and "library-value" not in said

    @pytest.mark.parametrize("method", ["pat", "google_id"])
    def test_a_block_that_was_not_saved_keeps_its_arguments(self, home, method):
        """An inline block the operator let through reads this host's settings, as before."""
        config = {"host": NOWHERE, "auth_method": method, "token": "t"}
        block = creds.UnityCredentials(**config, google_service_account_path="library.json")
        assert "auth_type" not in block.to_connection_kwargs()
        assert "google_credentials" not in block.to_connection_kwargs()


class TestGlue:
    KEYS = {"AWS_ACCESS_KEY_ID": "other-id", "AWS_SECRET_ACCESS_KEY": "other-value"}

    def _client(self, home: Path, method: str) -> Any:
        source = _saved(home, "glue", {"region": "eu-west-1", "auth_method": method})
        return GlueCatalogAdapter(source)._client()

    @pytest.mark.parametrize("method", ["instance_profile", "iam_role"])
    def test_keys_in_the_environment_do_not_take_its_place(self, home, monkeypatch, method):
        pytest.importorskip("boto3")
        for name, value in self.KEYS.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(CatalogConfigError, match="AWS_ACCESS_KEY_ID") as refused:
            self._client(home, method)
        assert "other-" not in str(refused.value) + " ".join(refused.value.suggestions)

    @pytest.mark.parametrize("method", ["instance_profile", "iam_role"])
    def test_a_profile_in_the_environment_does_not_either(self, home, monkeypatch, method):
        pytest.importorskip("boto3")
        (home / "aws-credentials").write_text(
            "[other]\naws_access_key_id = other-id\naws_secret_access_key = other-value\n",
            encoding="utf-8",
        )
        monkeypatch.setenv("AWS_PROFILE", "other")
        with pytest.raises(CatalogConfigError, match="AWS_PROFILE"):
            self._client(home, method)

    def test_the_default_profile_is_not_the_role_of_the_machine(self, home):
        pytest.importorskip("boto3")
        (home / "aws-credentials").write_text(
            "[default]\naws_access_key_id = other-id\naws_secret_access_key = other-value\n",
            encoding="utf-8",
        )
        with pytest.raises(CatalogConfigError, match="shared-credentials-file"):
            self._client(home, "instance_profile")

    @pytest.mark.parametrize("name", ["BOTO_CONFIG", "AWS_CREDENTIAL_FILE"])
    @pytest.mark.parametrize("profile", [None, "library"])
    def test_an_older_key_file_does_not_either(self, home, monkeypatch, name, profile):
        """Also where the named profile holds no login of its own."""
        pytest.importorskip("boto3")
        (home / "aws-config").write_text(
            "[profile library]\nregion = eu-west-1\n", encoding="utf-8"
        )
        keys = home / "older"
        keys.write_text(
            (
                "[Credentials]\naws_access_key_id = other-id\naws_secret_access_key = other-value\n"
                if name == "BOTO_CONFIG"
                else "AWSAccessKeyId=other-id\nAWSSecretKey=other-value\n"
            ),
            encoding="utf-8",
        )
        monkeypatch.setenv(name, str(keys))
        config = {"region": "eu-west-1", **({"profile_name": profile} if profile else {})}
        with pytest.raises(CatalogConfigError, match="another login") as refused:
            GlueCatalogAdapter(_saved(home, "glue", config))._client()
        assert "other-" not in str(refused.value) + " ".join(refused.value.suggestions)

    @pytest.mark.parametrize(
        "source, method, profile, extra, fits",
        [
            ("iam-role", "instance_profile", None, {}, True),
            ("container-role", "instance_profile", None, {}, True),
            ("iam-role", "iam_role", None, {}, True),
            ("iam-role", "iam_role", None, {"AWS_PROFILE": "region-only"}, True),
            ("assume-role-with-web-identity", "instance_profile", None, {}, False),
            (
                "assume-role-with-web-identity",
                "instance_profile",
                None,
                {"AWS_WEB_IDENTITY_TOKEN_FILE": "/pod/token", "AWS_ROLE_ARN": "library"},
                True,
            ),
            (
                "assume-role-with-web-identity",
                "instance_profile",
                None,
                {"AWS_WEB_IDENTITY_TOKEN_FILE": "/pod/token", "AWS_PROFILE": "other"},
                False,
            ),
            ("sso", "sso", "library", {}, True),
            ("assume-role", "iam_role", "library", {}, True),
            ("iam-role", "iam_role", "library", {}, False),
            ("container-role", "sso", "library", {}, False),
            ("shared-credentials-file", "iam_role", None, {"AWS_PROFILE": "default"}, True),
            ("a-newer-name", "iam_role", None, {}, False),
            ("a-newer-name", "instance_profile", None, {}, False),
            ("a-newer-name", "iam_role", "library", {}, False),
        ],
    )
    def test_only_the_saved_login_is_let_through(
        self, home, monkeypatch, source, method, profile, extra, fits
    ):
        for name, value in extra.items():
            monkeypatch.setenv(name, value)
        config = {"region": "eu", "auth_method": method}
        saved = _saved(home, "glue", {**config, **({"profile_name": profile} if profile else {})})
        session = SimpleNamespace(get_credentials=lambda: SimpleNamespace(method=source))
        if fits:
            _refuse_another_login(saved, session)
        else:
            with pytest.raises(CatalogConfigError):
                _refuse_another_login(saved, session)

    def test_no_login_at_all_stops_before_boto3_looks_again(self, home):
        saved = _saved(home, "glue", {"region": "eu", "auth_method": "instance_profile"})
        with pytest.raises(CatalogConfigError, match="no login"):
            _refuse_another_login(saved, SimpleNamespace(get_credentials=lambda: None))

    def test_a_copy_stays_a_saved_source(self, home):
        copy = _saved(home, "glue", {"region": "eu"}).model_copy()
        assert copy.as_saved

    def test_in_lambda_the_environment_holds_the_role(self, home, monkeypatch):
        pytest.importorskip("boto3")
        for name, value in {**self.KEYS, "AWS_LAMBDA_FUNCTION_NAME": "library"}.items():
            monkeypatch.setenv(name, value)
        client = self._client(home, "instance_profile")
        assert client is not None

    def test_a_project_s_env_file_does_not_stand_for_lambda(self, home, monkeypatch):
        """Keys in ``.env`` are a login; that they are the role of a function is not for it to say."""
        pytest.importorskip("boto3")
        pytest.importorskip("dotenv")
        from fluid_build.cli._common import hydrate_dotenv

        named = {**self.KEYS, "AWS_LAMBDA_FUNCTION_NAME": "library"}
        for name in named:
            monkeypatch.setenv(name, "")  # so that what the file sets is taken back
            monkeypatch.delenv(name)
        lines = "".join(f"{name}={value}\n" for name, value in named.items())
        (home / ".env").write_text(lines, encoding="utf-8")
        hydrate_dotenv(home)
        assert os.environ.get("AWS_ACCESS_KEY_ID") == "other-id"
        with pytest.raises(CatalogConfigError, match="AWS_ACCESS_KEY_ID"):
            self._client(home, "instance_profile")

    def test_a_source_without_a_profile_may_use_the_default_one(self, home):
        pytest.importorskip("boto3")
        (home / "aws-credentials").write_text(
            "[default]\naws_access_key_id = library-id\naws_secret_access_key = library-value\n",
            encoding="utf-8",
        )
        client = self._client(home, "iam_role")
        assert client is not None

    def test_a_saved_profile_is_used_whatever_the_environment_holds(self, home, monkeypatch):
        boto3 = pytest.importorskip("boto3")
        (home / "aws-credentials").write_text(
            "[library]\naws_access_key_id = library-id\naws_secret_access_key = library-value\n",
            encoding="utf-8",
        )
        for name, value in {**self.KEYS, "AWS_PROFILE": "other"}.items():
            monkeypatch.setenv(name, value)
        source = _saved(home, "glue", {"region": "eu-west-1", "profile_name": "library"})
        client = GlueCatalogAdapter(source)._client()
        assert client is not None
        session = boto3.session.Session(**source.to_connection_kwargs())
        assert session.get_credentials().access_key == "library-id"

    @pytest.mark.parametrize("keys", [True, False], ids=["keys", "metadata"])
    def test_without_a_source_name_the_environment_signs_in(self, home, monkeypatch, keys):
        pytest.importorskip("boto3")
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        for name, value in (self.KEYS if keys else {}).items():
            monkeypatch.setenv(name, value)
        found = CredentialResolver(allow_metadata_service=True).resolve(
            catalog_name="glue", credential_type=creds.GlueCredentials
        )
        assert found.auth_method == ("iam_key" if keys else "instance_profile")
        client = GlueCatalogAdapter(found)._client()
        assert client is not None


class TestFields:
    @pytest.mark.parametrize(
        "source, config, named",
        [
            ("glue", {"region": "eu-west-1", "profile": "library"}, "profile"),
            (
                "bigquery",
                {"project": "p", "service_account_path": "/k.json"},
                "service_account_path",
            ),
            (
                "dataplex",
                {"project": "p", "location": "eu", "service_account_path": "/k.json"},
                "service_account_path",
            ),
            ("glue", {"region": "eu-west-1", "access_key_id": "library-id"}, "access_key_id"),
        ],
        ids=["unknown", "bigquery", "dataplex", "glue keys"],
    )
    def test_a_field_that_would_not_be_used_is_refused(self, home, source, config, named):
        with pytest.raises(CatalogConfigError, match=named) as refused:
            _saved(home, source, config)
        assert "library-id" not in str(refused.value)

    def test_a_field_beside_the_config_is_refused_too(self, home):
        path = home / "sources.yaml"
        entry = {"source_type": "glue", "config": {"region": "eu"}, "profile_name": "library"}
        path.write_text(yaml.safe_dump({"sources": {"library": entry}}), encoding="utf-8")
        with pytest.raises(CatalogConfigError, match="profile_name"):
            CredentialResolver(sources_config_path=path).resolve(
                catalog_name="glue", credential_type=creds.GlueCredentials, credential_id="library"
            )

    def test_secrets_that_are_no_mapping_are_refused(self, home):
        path = home / "sources.yaml"
        entry = {"source_type": "glue", "config": {"region": "eu"}, "secrets": ["library-value"]}
        path.write_text(yaml.safe_dump({"sources": {"library": entry}}), encoding="utf-8")
        with pytest.raises(CatalogConfigError, match="secrets") as refused:
            CredentialResolver(sources_config_path=path).resolve(
                catalog_name="glue", credential_type=creds.GlueCredentials, credential_id="library"
            )
        assert "library-value" not in str(refused.value) + " ".join(refused.value.suggestions)

    @pytest.mark.parametrize("nested", [True, False])
    @pytest.mark.parametrize("beside", [True, False])
    def test_a_description_is_a_note(self, home, nested, beside):
        config: Dict[str, Any] = {"region": "eu-west-1"}
        entry: Dict[str, Any] = {"source_type": "glue"}
        (entry if beside or not nested else config)["description"] = "of the library"
        entry.update({"config": config} if nested else config)
        path = home / "sources.yaml"
        path.write_text(yaml.safe_dump({"sources": {"library": entry}}), encoding="utf-8")
        found = CredentialResolver(sources_config_path=path).resolve(
            catalog_name="glue", credential_type=creds.GlueCredentials, credential_id="library"
        )
        assert found.region == "eu-west-1"

    def test_the_known_fields_are_named(self, home):
        with pytest.raises(CatalogConfigError) as refused:
            _saved(home, "glue", {"region": "eu-west-1", "profile": "library"})
        said = " ".join(refused.value.suggestions)
        assert "profile_name" in said and "description" in said

    @pytest.mark.parametrize(
        "model", [m for m in MODELS.values() if "auth_method" in m.model_fields]
    )
    def test_every_auth_method_has_its_material(self, model):
        """A new one would refuse all material until it is listed."""
        methods = set(model.model_fields["auth_method"].annotation.__args__)
        assert set(creds._MATERIAL[model]) == methods
        named = {field for fields in creds._MATERIAL[model].values() for field in fields}
        assert named <= set(model.model_fields)

    @pytest.mark.parametrize(
        "source, method",
        [(source, method) for source, methods in _FIELD_PROMPTS.items() for method in methods],
    )
    def test_everything_the_wizard_saves_is_accepted(self, home, source, method):
        config: Dict[str, Any] = {"auth_method": method}
        secrets = {}
        for name, _prompt, secret, _default in _FIELD_PROMPTS[source][method]:
            (secrets if secret else config)[name] = NOWHERE if name in ("server", "host") else "x"
        found = _saved(home, source, config, secrets or None)
        assert found.auth_method == method

    def test_a_secret_left_in_the_keyring_is_no_reason(self, home):
        """The wizard saves a source anew with another method and leaves the old secret."""
        config = {"host": NOWHERE, "auth_method": "azure_ad", "azure_tenant_id": "x"}
        found = _saved(home, "unity", config, {"token": "old-token"})
        assert found.auth_method == "azure_ad"


class TestDataHub:
    @pytest.mark.parametrize("method", ["pat", "none"])
    @pytest.mark.parametrize("entry", ["machine 127.0.0.1", "default"])
    def test_a_netrc_login_for_the_server_does_not_take_its_place(self, home, method, entry):
        netrc = home / ".netrc"
        netrc.write_text(f"{entry} login other password other-value\n", encoding="utf-8")
        netrc.chmod(0o600)
        secrets = {"token": "library-token"} if method == "pat" else None
        with pytest.raises(CatalogConfigError, match="netrc") as refused:
            _saved(home, "datahub", {"server": NOWHERE, "auth_method": method}, secrets)
        assert "other-value" not in str(refused.value) + " ".join(refused.value.suggestions)

    def test_a_netrc_login_for_another_host_is_no_reason(self, home):
        netrc = home / ".netrc"
        netrc.write_text(
            "machine shed.example login other password other-value\n", encoding="utf-8"
        )
        netrc.chmod(0o600)
        config = {"server": NOWHERE, "auth_method": "pat"}
        found = _saved(home, "datahub", config, {"token": "library-token"})
        assert found.auth_method == "pat"

    def test_a_client_certificate_is_not_no_login(self, home, monkeypatch):
        monkeypatch.setenv("DATAHUB_CLIENT_CERT_PATH", str(home / "other.pem"))
        with pytest.raises(CatalogConfigError, match="DATAHUB_CLIENT_CERT_PATH"):
            _saved(home, "datahub", {"server": NOWHERE, "auth_method": "none"})

    def test_a_client_certificate_beside_a_token_is_said_once(self, home, monkeypatch, caplog):
        monkeypatch.setenv("DATAHUB_CLIENT_CERT_PATH", str(home / "other.pem"))
        config = {"server": NOWHERE, "auth_method": "pat"}
        with caplog.at_level("WARNING"):
            found = _saved(home, "datahub", config, {"token": "library-token"})
            assert found.auth_method == "pat"
        assert caplog.text.count("DATAHUB_CLIENT_CERT_PATH") == 1
        assert "library-token" not in caplog.text and "other.pem" not in caplog.text

    def test_no_login_is_not_the_environment_s_login(self, home, monkeypatch):
        monkeypatch.setenv("DATAHUB_AUTH_TYPE", "pat")
        with pytest.raises(CatalogConfigError, match="DATAHUB_AUTH_TYPE"):
            _saved(home, "datahub", {"server": NOWHERE, "auth_method": "none"})

    @pytest.mark.parametrize("server", ["__from_env__", "__from_env__/", " __from_env__ "])
    @pytest.mark.parametrize("method", ["pat", "none"])
    def test_the_server_of_the_environment_is_not_a_saved_one(self, home, method, server):
        """The SDK would send that server the environment's login, or its netrc entry."""
        secrets = {"token": "library-token"} if method == "pat" else None
        with pytest.raises(CatalogConfigError, match="__from_env__"):
            _saved(home, "datahub", {"server": server, "auth_method": method}, secrets)
