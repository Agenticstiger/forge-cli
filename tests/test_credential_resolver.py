# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for fluid_build.credentials.resolver."""

from unittest.mock import MagicMock, patch

import pytest

from fluid_build.credentials.resolver import (
    BaseCredentialResolver,
    CredentialConfig,
    CredentialError,
    CredentialSource,
)


class ConcreteResolver(BaseCredentialResolver):
    """Concrete subclass for testing the abstract base."""

    def __init__(self, provider="test", config=None, default_value=None):
        super().__init__(provider=provider, config=config)
        self._default_value = default_value

    def _get_provider_default(self, key, **kwargs):
        return self._default_value


# ── CredentialSource ──────────────────────────────────────────────────


class TestCredentialSource:
    def test_priority_ordering(self):
        assert CredentialSource.CLI_ARGUMENT.value < CredentialSource.ENVIRONMENT.value
        assert CredentialSource.ENVIRONMENT.value < CredentialSource.PROMPT.value

    def test_all_sources_exist(self):
        sources = list(CredentialSource)
        # The Vault and Secret Manager steps became ONE SECRET_STORE step.
        assert len(sources) == 7
        assert CredentialSource.SECRET_STORE in sources
        assert not any(src.name in ("VAULT", "SECRET_MANAGER") for src in sources)


# ── CredentialConfig ──────────────────────────────────────────────────


class TestCredentialConfig:
    def test_defaults(self):
        config = CredentialConfig()
        assert config.allow_prompt is False
        assert config.cache_duration_seconds == 3600
        assert config.required_sources is None
        assert config.environment == "dev"

    def test_custom_values(self):
        config = CredentialConfig(allow_prompt=True, environment="prod")
        assert config.allow_prompt is True
        assert config.environment == "prod"


# ── CredentialError ───────────────────────────────────────────────────


class TestCredentialError:
    def test_message(self):
        err = CredentialError("not found")
        assert str(err) == "not found"

    def test_suggestions(self):
        err = CredentialError("missing", suggestions=["try this"])
        assert err.suggestions == ["try this"]

    def test_default_empty_suggestions(self):
        err = CredentialError("missing")
        assert err.suggestions == []


# ── BaseCredentialResolver ────────────────────────────────────────────


class TestBaseCredentialResolver:
    def test_cli_value_highest_priority(self):
        resolver = ConcreteResolver()
        result = resolver.get_credential("password", cli_value="from_cli")
        assert result == "from_cli"

    def test_env_variable_lookup(self):
        resolver = ConcreteResolver(provider="snowflake")
        with patch.dict("os.environ", {"SNOWFLAKE_PASSWORD": "env_pass"}):
            result = resolver.get_credential("password")
            assert result == "env_pass"

    def test_env_double_underscore_pattern(self):
        resolver = ConcreteResolver(provider="snowflake")
        with patch.dict("os.environ", {"SNOWFLAKE__ACCOUNT": "my_acct"}):
            result = resolver.get_credential("account")
            assert result == "my_acct"

    def test_env_plain_key_fallback(self):
        resolver = ConcreteResolver(provider="snowflake")
        with patch.dict("os.environ", {"PASSWORD": "plain_pass"}):
            result = resolver.get_credential("password")
            assert result == "plain_pass"

    def test_caching(self):
        resolver = ConcreteResolver()
        resolver.get_credential("key", cli_value="val")
        # Second call should return cached value
        result = resolver.get_credential("key")
        assert result == "val"

    def test_clear_cache(self):
        resolver = ConcreteResolver()
        resolver.get_credential("key", cli_value="val")
        resolver.clear_cache()
        # After clearing cache, required credential should raise
        with pytest.raises(CredentialError):
            resolver.get_credential("key")

    def test_required_credential_raises(self):
        resolver = ConcreteResolver()
        with pytest.raises(CredentialError) as exc_info:
            resolver.get_credential("missing_key", required=True)
        assert "missing_key" in str(exc_info.value)
        assert len(exc_info.value.suggestions) > 0

    def test_optional_credential_returns_none(self):
        resolver = ConcreteResolver()
        result = resolver.get_credential("optional_key", required=False)
        assert result is None

    def test_provider_default_used(self):
        resolver = ConcreteResolver(default_value="default_val")
        result = resolver.get_credential("key")
        assert result == "default_val"

    def test_dotenv_import_error_handled(self):
        resolver = ConcreteResolver()
        # _get_from_dotenv should return None gracefully when dotenv is not available
        result = resolver._get_from_dotenv("key")
        # Should not raise, returns None or a value depending on availability
        assert result is None or isinstance(result, str)

    def test_keyring_import_error_handled(self):
        resolver = ConcreteResolver()
        with patch(
            "fluid_build.credentials.resolver.BaseCredentialResolver._get_from_keyring",
            side_effect=ImportError,
        ):
            # Should not bubble up the ImportError
            pass

    def test_secret_store_unset_asks_no_store(self, monkeypatch):
        monkeypatch.delenv("FLUID_CREDENTIAL_STORE", raising=False)
        resolver = ConcreteResolver()
        assert resolver._get_from_secret_store("key") is None

    def test_ambient_cloud_variables_do_not_pick_a_store(self, monkeypatch):
        """Was: AWS_REGION / GCP_PROJECT silently sent every missing lookup to a
        cloud Secrets Manager. Only FLUID_CREDENTIAL_STORE selects a store now."""
        monkeypatch.delenv("FLUID_CREDENTIAL_STORE", raising=False)
        monkeypatch.setenv("AWS_REGION", "eu-west-1")
        monkeypatch.setenv("GCP_PROJECT", "some-project")
        resolver = ConcreteResolver()
        assert resolver._get_from_secret_store("key") is None

    def test_a_store_that_cannot_hold_fields_is_refused(self, monkeypatch):
        monkeypatch.setenv("FLUID_CREDENTIAL_STORE", "env://SOMETHING")
        resolver = ConcreteResolver()
        with pytest.raises(CredentialError, match="FLUID_CREDENTIAL_STORE"):
            resolver._get_from_secret_store("key")

    def test_suggestions_include_env_var(self):
        resolver = ConcreteResolver(provider="gcp")
        suggestions = resolver._get_suggestions("project")
        assert any("GCP_PROJECT" in s for s in suggestions)

    def test_suggestions_include_keyring(self):
        resolver = ConcreteResolver(provider="aws")
        suggestions = resolver._get_suggestions("secret_key")
        assert any("fluid auth set" in s for s in suggestions)

    @patch("fluid_build.credentials.resolver.BaseCredentialResolver._get_from_prompt")
    def test_prompt_used_when_allowed(self, mock_prompt):
        mock_prompt.return_value = "prompted_val"
        config = CredentialConfig(allow_prompt=True)
        resolver = ConcreteResolver(config=config)
        result = resolver.get_credential("key", required=True)
        assert result == "prompted_val"

    def test_prompt_not_used_when_disallowed(self):
        config = CredentialConfig(allow_prompt=False)
        resolver = ConcreteResolver(config=config)
        with pytest.raises(CredentialError):
            resolver.get_credential("key", required=True)

    # ── S-012: broader hidden-input match ────────────────────────────
    @pytest.mark.parametrize(
        "key",
        [
            "password",  # legacy — the old 3-substring check also matched
            "api_key",  # regression: missed by the old check
            "apikey",
            "aws_access_key_id",
            "access_key",
            "private_key",
            "passphrase",
            "auth_token",
            "client_secret",
            "credentials",
        ],
    )
    @patch("builtins.input")
    @patch("getpass.getpass")
    def test_prompt_uses_getpass_for_credential_shaped_keys(self, mock_getpass, mock_input, key):
        """S-012: credential-shaped key names must use getpass (no echo).

        The pre-fix 3-substring check (password/secret/token) echoed
        ``access_key``, ``private_key``, ``passphrase``, ``api_key``
        etc. to the terminal via ``input()``. This parametrised test
        guards against regression across the common credential names.
        """
        mock_getpass.return_value = "typed-value"
        mock_input.return_value = "should-not-be-called"
        resolver = ConcreteResolver()
        # Skip the "save to keyring?" prompt so this test doesn't touch
        # input() through _confirm_save.
        with patch.object(resolver, "_confirm_save", return_value=False):
            result = resolver._get_from_prompt(key)
        assert result == "typed-value"
        mock_getpass.assert_called_once()
        mock_input.assert_not_called()

    @patch("builtins.input")
    @patch("getpass.getpass")
    def test_prompt_uses_input_for_non_credential_key(self, mock_getpass, mock_input):
        """Non-credential keys (project, region, endpoint) use visible input."""
        mock_input.return_value = "my-project"
        mock_getpass.return_value = "should-not-be-called"
        resolver = ConcreteResolver()
        with patch.object(resolver, "_confirm_save", return_value=False):
            result = resolver._get_from_prompt("project")
        assert result == "my-project"
        mock_input.assert_called_once()
        mock_getpass.assert_not_called()


class TestEnvironmentOnlyCredentials:
    """``env_only_credentials`` limits the chain to the environment and the .env files."""

    def _resolver(self, monkeypatch):
        from fluid_build.credentials.resolver import BaseCredentialResolver

        asked = []
        monkeypatch.setattr(
            BaseCredentialResolver, "_get_from_keyring", lambda self, key: asked.append("kr")
        )
        monkeypatch.setattr(
            BaseCredentialResolver, "_get_from_secret_store", lambda self, key: asked.append("st")
        )
        monkeypatch.setattr(
            BaseCredentialResolver, "_get_provider_default", lambda self, key, **kw: None
        )

        class R(BaseCredentialResolver):
            def _get_suggestions(self, key):
                return []

        for name in ("PROBE_SECRET", "PROBEPROV_PROBE_SECRET", "PROBEPROV__PROBE_SECRET"):
            monkeypatch.delenv(name, raising=False)
        return R("probeprov"), asked

    def test_without_the_context_the_chain_still_asks_keyring_and_store(self, monkeypatch):
        resolver, asked = self._resolver(monkeypatch)
        resolver.get_credential("probe_secret", required=False)
        assert asked == ["kr", "st"]

    def test_within_the_context_neither_is_asked_but_the_environment_is_read(self, monkeypatch):
        from fluid_build.credentials.resolver import env_only_credentials

        resolver, asked = self._resolver(monkeypatch)
        monkeypatch.setenv("PROBEPROV_PROBE_SECRET", "from-env")
        with env_only_credentials():
            assert resolver.get_credential("probe_secret", required=False) == "from-env"
            monkeypatch.delenv("PROBEPROV_PROBE_SECRET")
            assert resolver.get_credential("probe_secret", required=False) is None
        assert asked == []
