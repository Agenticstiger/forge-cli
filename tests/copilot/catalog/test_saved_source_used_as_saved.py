# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A saved catalog source is used as it was saved, or the command stops.

Each test sets up another identity (environment variables, this host's own) that a silent
fall-back would sign in with, so that falling back would look like success.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Optional

import pytest
import yaml
from pydantic import ValidationError

from fluid_build.cli import main
from fluid_build.cli.ai_source_setup import _AUTH_METHODS, _FIELD_PROMPTS, setup_source
from fluid_build.cli.forge_data_model import _build_catalog_adapter
from fluid_build.cli.mcp.dispatch import McpToolUsageError, _call_tool
from fluid_build.copilot.catalog.base import CatalogConfigError
from fluid_build.copilot.catalog.credentials import (
    CredentialNotFoundError,
    CredentialResolver,
    DataHubCredentials,
    GlueCredentials,
    SourceCredentials,
)
from fluid_build.util.masked_values import mask_emitted

pytestmark = pytest.mark.unit

ROLE = "arn:aws:iam::123456789012:role/library-reader"
SYSTEM = {"DATAHUB_SYSTEM_CLIENT_ID": "host-id", "DATAHUB_SYSTEM_CLIENT_SECRET": "host-value"}
GLUE = {"source_type": "glue", "config": {"region": "eu-west-1", "auth_method": "iam_role"}}
#: Nothing listens there: a read that should have been refused ends on this machine.
NOWHERE = "http://127.0.0.1:9"
SERVER = NOWHERE


@pytest.fixture(autouse=True)
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty home and keyring, and the environment of someone else's sign-in."""
    for name in ("FLUID_ALLOW_METADATA_SERVICE", "DATAHUB_GMS_TOKEN", *SYSTEM):
        monkeypatch.delenv(name, raising=False)
    saved = tmp_path / ".fluid" / "sources.yaml"
    monkeypatch.setattr("fluid_build.copilot.catalog.credentials.SOURCES_CONFIG_DEFAULT", saved)
    monkeypatch.setenv("AWS_REGION", "eu-west-1")
    monkeypatch.setenv("AWS_ENDPOINT_URL", NOWHERE)
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "other-id")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "other-value")
    monkeypatch.setitem(sys.modules, "keyring", SimpleNamespace(get_password=lambda *_a: None))
    return tmp_path


def _save(home: Path, sources: Any) -> Path:
    path = home / ".fluid" / "sources.yaml"
    path.parent.mkdir(exist_ok=True)
    text = sources if isinstance(sources, str) else yaml.safe_dump({"sources": sources})
    path.write_text(text, encoding="utf-8")
    return path


def _glue(name: Optional[str], **resolver: Any) -> Any:
    return CredentialResolver(**resolver).resolve(
        catalog_name="glue", credential_type=GlueCredentials, credential_id=name
    )


def _datahub(home: Path, **config: Any) -> DataHubCredentials:
    entry = {"source_type": "datahub", "config": {"server": SERVER, **config}}
    _save(home, {"catalog": entry})
    return CredentialResolver().resolve(
        catalog_name="datahub", credential_type=DataHubCredentials, credential_id="catalog"
    )


class TestANameThatIsNotSaved:
    @pytest.mark.parametrize("metadata", [False, True])
    def test_it_is_refused_with_another_sign_in_at_hand(self, home, metadata):
        _save(home, {"library": GLUE})
        with pytest.raises(
            CredentialNotFoundError, match="No saved source is named 'libary'"
        ) as no:
            _glue("libary", allow_metadata_service=metadata)
        assert "other-" not in str(no.value) + " ".join(no.value.suggestions)
        assert any("name no source" in line for line in no.value.suggestions)

    def test_without_a_name_the_environment_is_used(self):
        assert _glue(None).auth_method == "iam_key"

    @pytest.mark.parametrize("name", ["", " "])
    def test_an_empty_name_is_a_name(self, name):
        """An unset shell variable, not a wish for the environment."""
        with pytest.raises(CredentialNotFoundError, match="No saved source is named"):
            _glue(name)

    def test_a_saved_name_is_used(self, home):
        _save(home, {"library": GLUE})
        assert _glue("library").auth_method == "iam_role"

    def test_the_command_line_and_the_server_refuse_it(self):
        with pytest.raises(CredentialNotFoundError):
            _build_catalog_adapter(
                source="glue", resolver=CredentialResolver(), credential_id="libary"
            )
        arguments = {
            "kind": "tables",
            "source": "glue",
            "credentials": {"credential_id": "libary"},
            "scope": {"database": "library"},
        }
        with pytest.raises(McpToolUsageError, match="No saved source is named 'libary'"):
            _call_tool("source_catalog", arguments, read_only=True)

    @pytest.mark.parametrize("text", ["sources: [", "- a\n- b\n", "sources: library\n"])
    def test_a_file_that_cannot_be_read_is_named(self, home, text):
        path = _save(home, text)
        with pytest.raises(CredentialNotFoundError, match="cannot be read") as refused:
            _glue("library")
        said = refused.value.message + " ".join(refused.value.suggestions)
        # The wizard would replace the file; an MCP client is not told where it is.
        assert "Repair ~/.fluid/sources.yaml" in said and "fluid ai setup" not in said
        assert str(home) not in said and str(path) not in said

    def test_the_log_does_not_quote_the_line_it_stops_at(self, home, caplog):
        _save(home, "sources:\n  library:\n    password: @library value\n")
        with caplog.at_level("DEBUG"), pytest.raises(CredentialNotFoundError):
            _glue("library")
        assert "at line 3" in caplog.text and "library value" not in caplog.text

    @pytest.mark.parametrize("text", ["sources: [", "- a\n- b\n", "sources: library\n"])
    def test_the_wizard_does_not_replace_such_a_file(self, home, monkeypatch, capsys, text):
        path = _save(home, text)
        monkeypatch.setattr("fluid_build.cli.ai_source_setup.SOURCES_PATH", path)
        assert setup_source("glue", name="library") == 1
        assert path.read_text(encoding="utf-8") == text
        assert "nothing was saved" in "".join(capsys.readouterr())

    def test_the_command_prints_the_way_out(self, tmp_path, monkeypatch, capsys):
        monkeypatch.chdir(tmp_path)
        command = [
            "forge",
            "data-model",
            "from-source",
            "--source",
            "glue",
            "--database",
            "library",
        ]
        assert (
            main([*command, "--credential-id", "libary", "--output", str(tmp_path / "out.yaml")])
            == 1
        )
        said = " ".join("".join(capsys.readouterr()).split())
        assert "No saved source is named 'libary'" in said and "fluid ai status" in said
        assert "unexpected error" not in said.lower()

    def test_a_secret_without_its_settings_says_why(self, home, monkeypatch):
        _save(home, "sources: [")
        keyring = SimpleNamespace(get_password=lambda *_a: '{"token": "library-token"}')
        monkeypatch.setitem(sys.modules, "keyring", keyring)
        with pytest.raises(CatalogConfigError, match="failed validation") as refused:
            CredentialResolver().resolve(
                catalog_name="datahub", credential_type=DataHubCredentials, credential_id="catalog"
            )
        assert "Repair ~/.fluid/sources.yaml" in " ".join(refused.value.suggestions)
        assert "library-token" not in str(refused.value)

    @pytest.mark.parametrize("text", ["", "sources:\n", "sources: {}\n", None])
    def test_an_empty_or_missing_file_is_no_reason(self, home, text):
        if text is not None:
            _save(home, text)
        with pytest.raises(CredentialNotFoundError) as refused:
            _glue("library")
        assert "cannot be read" not in str(refused.value)


class TestAGlueSourceWithARole:
    @pytest.mark.parametrize(
        "how",
        [
            {"auth_method": "iam_role"},
            {"auth_method": "iam_role", "profile_name": "library"},
            {"auth_method": "instance_profile"},
            {"auth_method": "iam_key", "access_key_id": "i", "secret_access_key": "s"},
        ],
        ids=["role", "profile", "instance", "key"],
    )
    def test_it_is_refused_when_it_is_used(self, how):
        with pytest.raises(CatalogConfigError, match="role_arn") as refused:
            GlueCredentials(region="eu-west-1", role_arn=ROLE, **how).to_connection_kwargs()
        assert "source_profile" in " ".join(refused.value.suggestions)

    @pytest.mark.parametrize("none", [None, "", " "])
    def test_without_one_nothing_changes(self, none):
        source = GlueCredentials(region="eu-west-1", profile_name="library", role_arn=none)
        assert source.to_connection_kwargs() == {
            "region_name": "eu-west-1",
            "profile_name": "library",
        }

    def test_no_client_is_built(self, home, monkeypatch):
        built = []
        session = SimpleNamespace(Session=lambda **how: built.append(how))
        monkeypatch.setitem(sys.modules, "boto3", SimpleNamespace(session=session))
        _save(home, {"library": {**GLUE, "config": {**GLUE["config"], "role_arn": ROLE}}})
        adapter = _build_catalog_adapter(
            source="glue", resolver=CredentialResolver(), credential_id="library"
        )
        with pytest.raises(CatalogConfigError, match="role_arn"):
            adapter._client()
        assert built == []


class TestADataHubSource:
    def test_a_client_id_and_secret_are_refused(self):
        source = DataHubCredentials(
            server=SERVER,
            auth_method="oauth",
            oauth_client_id="library-id",
            oauth_client_secret="library-value",  # pragma: allowlist secret
        )
        with pytest.raises(CatalogConfigError, match="'oauth' is not supported") as refused:
            source.to_connection_kwargs()
        said = str(refused.value) + " ".join(refused.value.suggestions)
        assert "'pat'" in said and "library-" not in said

    def test_no_login_is_refused_where_the_host_has_one(self, home, monkeypatch):
        for name, value in SYSTEM.items():
            monkeypatch.setenv(name, value)
        with pytest.raises(CatalogConfigError, match="'none'") as refused:
            _datahub(home, auth_method="none")
        said = str(refused.value) + " ".join(refused.value.suggestions)
        assert all(name in said for name in SYSTEM) and "host-" not in said

    def test_the_server_passes_that_on(self, home, monkeypatch):
        for name, value in SYSTEM.items():
            monkeypatch.setenv(name, value)
        config = {"server": SERVER, "auth_method": "none"}
        _save(home, {"catalog": {"source_type": "datahub", "config": config}})
        arguments = {
            "kind": "tables",
            "source": "datahub",
            "credentials": {"credential_id": "catalog"},
            "scope": {"database": "library"},
        }
        with pytest.raises(McpToolUsageError, match="Unset DATAHUB_SYSTEM_CLIENT_ID"):
            _call_tool("source_catalog", arguments, read_only=True)

    @pytest.mark.parametrize("only", [None, *SYSTEM])
    def test_no_login_is_used_where_the_host_has_none(self, home, monkeypatch, only):
        if only:
            monkeypatch.setenv(only, SYSTEM[only])
        assert _datahub(home, auth_method="none").to_connection_kwargs() == {"server": SERVER}

    def test_a_token_is_used_whatever_the_host_has(self, home, monkeypatch):
        for name, value in SYSTEM.items():
            monkeypatch.setenv(name, value)
        source = DataHubCredentials(server=SERVER, auth_method="pat", token="library-token")
        assert source.to_connection_kwargs()["token"] == "library-token"


def test_no_way_out_is_lost_to_the_redactor(home, monkeypatch):
    """Every message passes it on its way to a terminal or a client."""
    for name, value in SYSTEM.items():
        monkeypatch.setenv(name, value)
    oauth = DataHubCredentials(server=SERVER, auth_method="oauth")
    role = GlueCredentials(region="eu-west-1", role_arn=ROLE)
    for refuse in (
        lambda: _glue("libary"),
        lambda: _datahub(home, auth_method="none"),
        oauth.to_connection_kwargs,
        role.to_connection_kwargs,
    ):
        with pytest.raises(CredentialNotFoundError) as refused:
            refuse()
        for line in (refused.value.message, *refused.value.suggestions):
            assert mask_emitted(line) == line


@pytest.mark.parametrize(
    "model", [cls for cls in SourceCredentials.__subclasses__()], ids=lambda cls: cls.__name__
)
def test_a_validation_error_does_not_print_the_block(model):
    with pytest.raises(ValidationError) as wrong:
        both = {"token": "library-token", "password": "library-token"}  # pragma: allowlist secret
        model.model_validate(both)
    assert "library-token" not in str(wrong.value)


def test_a_name_is_not_repeated_in_a_command():
    with pytest.raises(CredentialNotFoundError) as refused:
        _glue("x; echo done\nRun: this")
    assert "echo" not in " ".join(refused.value.suggestions)
    assert "\n" not in refused.value.message


def test_the_wizard_offers_nothing_that_is_refused():
    assert [method for method, _label, _best in _AUTH_METHODS["datahub"]] == ["pat", "none"]
    assert set(_FIELD_PROMPTS["datahub"]) == {"pat", "none"}
    asked = {field for fields in _FIELD_PROMPTS["glue"].values() for field, *_rest in fields}
    assert "role_arn" not in asked
    for source, methods in _AUTH_METHODS.items():
        assert sum(best for _method, _label, best in methods) == 1, source
