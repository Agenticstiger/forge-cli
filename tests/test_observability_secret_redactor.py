# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for central log secret redaction."""

from __future__ import annotations

import logging
import sys
from io import StringIO

import pytest

from fluid_build.cli import _setup_enhanced_logging
from fluid_build.observability.secret_redactor import (
    SecretRedactingFilter,
    forget_known_secrets,
    redact_jose_tokens,
    redact_secret_text,
    register_secrets,
)
from tests._growth_support import assert_linear_growth


@pytest.fixture
def isolated_root_logger():
    root = logging.getLogger()
    original_handlers = list(root.handlers)
    original_filters = list(root.filters)
    original_level = root.level

    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    for log_filter in list(root.filters):
        root.removeFilter(log_filter)

    yield root

    for handler in list(root.handlers):
        root.removeHandler(handler)
        try:
            handler.close()
        except Exception:
            pass
    for log_filter in list(root.filters):
        root.removeFilter(log_filter)

    root.setLevel(original_level)
    for log_filter in original_filters:
        root.addFilter(log_filter)
    for handler in original_handlers:
        root.addHandler(handler)


def test_secret_redacting_filter_redacts_args_form_dict_repr_and_exception_text():
    stream = StringIO()
    logger = logging.getLogger("test.secret_redactor.direct")
    logger.handlers = []
    logger.filters = []
    logger.propagate = False
    logger.setLevel(logging.INFO)

    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)

    logger.info(
        "password=%s payload=%s",
        "hunter2",
        {"oauth_token": "tok-123", "name": "safe-name"},
    )
    logger.info("formatted leak SNOWFLAKE_PASSWORD=hunter2")

    try:
        raise RuntimeError("oauth_token=eyJhbGciOiJIUzI1NiJ9.payload.signature")
    except RuntimeError:
        logger.exception("private_key=super-secret")

    output = stream.getvalue()
    assert "hunter2" not in output
    assert "tok-123" not in output
    assert "super-secret" not in output
    assert "eyJhbGciOiJIUzI1NiJ9.payload.signature" not in output
    assert "safe-name" in output
    assert "***REDACTED***" in output


def test_setup_enhanced_logging_installs_secret_redaction(monkeypatch, isolated_root_logger):
    stream = StringIO()
    monkeypatch.setattr(sys, "stderr", stream)

    _setup_enhanced_logging("INFO", None)
    logging.getLogger("fluid.test").error("AWS_SECRET_ACCESS_KEY=%s", "very-secret")

    output = stream.getvalue()
    assert "very-secret" not in output
    assert "***REDACTED***" in output


def test_filter_preserves_non_sensitive_positional_args():
    """Regression: a sensitive placeholder must not cause unrelated args to
    be redacted. Scalars bound to non-sensitive placeholders stay intact."""
    stream = StringIO()
    logger = logging.getLogger("test.secret_redactor.scoped_positional")
    logger.handlers = []
    logger.filters = []
    logger.propagate = False
    logger.setLevel(logging.INFO)

    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)

    logger.info("user=%s password=%s took=%dms", "alice", "hunter2", 42)

    output = stream.getvalue()
    assert "alice" in output
    assert "42ms" in output
    assert "hunter2" not in output
    assert "password=***REDACTED***" in output


def test_filter_handles_named_placeholder_mapping():
    """Named (``%(name)s``) args are scoped by placeholder adjacency AND by
    mapping key. Sensitive values are redacted; unrelated values stay."""
    stream = StringIO()
    logger = logging.getLogger("test.secret_redactor.scoped_named")
    logger.handlers = []
    logger.filters = []
    logger.propagate = False
    logger.setLevel(logging.INFO)

    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)

    logger.info("auth=%(token)s request_id=%(id)s", {"token": "abc-123", "id": "req-42"})

    output = stream.getvalue()
    assert "abc-123" not in output
    assert "req-42" in output
    assert "auth=***REDACTED***" in output


def test_filter_preserves_custom_object_repr_when_not_sensitive():
    """Non-string, non-container args (custom objects, bools, floats) pass
    through unchanged when their placeholder isn't sensitive."""
    stream = StringIO()
    logger = logging.getLogger("test.secret_redactor.scoped_object")
    logger.handlers = []
    logger.filters = []
    logger.propagate = False
    logger.setLevel(logging.INFO)

    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)

    class _CustomPayload:
        def __repr__(self) -> str:
            return "CustomPayload(ok=True)"

    logger.info("status=%s latency_ms=%s payload=%r", "ok", 17.5, _CustomPayload())

    output = stream.getvalue()
    assert "status=ok" in output
    assert "latency_ms=17.5" in output
    assert "CustomPayload(ok=True)" in output
    assert "***REDACTED***" not in output


# ---------------------------------------------------------------------------
# Exception-object args — ``except X as exc: LOG.warning("... %s", exc)``
# ---------------------------------------------------------------------------


def _exc_logger(name: str) -> tuple[logging.Logger, StringIO]:
    stream = StringIO()
    logger = logging.getLogger(name)
    logger.handlers = []
    logger.filters = []
    logger.propagate = False
    logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.addFilter(SecretRedactingFilter())
    logger.addHandler(handler)
    return logger, stream


def test_filter_redacts_secret_in_positional_exception_arg():
    """An exception object logged as a ``%s`` positional arg
    (``LOG.warning("... %s", exc)`` — the pervasive
    ``except X as exc: ...`` shape) must have credential-shaped substrings
    in its ``str()`` scrubbed. Otherwise the exception body leaks verbatim,
    because an exception is neither a ``str`` nor a container and was
    previously passed through untouched."""
    logger, stream = _exc_logger("test.secret_redactor.exc_positional")

    exc = ValueError("connect failed for host=db1 password=hunter2 retrying")
    logger.warning("read failed: %s", exc)

    output = stream.getvalue()
    assert "hunter2" not in output
    assert "***REDACTED***" in output
    # Benign context around the secret survives (precision-scoped redaction).
    assert "host=db1" in output


def test_filter_redacts_secret_in_named_exception_arg():
    """Same leak via a named (``%(err)s``) mapping arg — the named-arg path
    must scrub the exception body too."""
    logger, stream = _exc_logger("test.secret_redactor.exc_named")

    exc = RuntimeError("auth rejected: password=topsecret123 for user svc")
    logger.warning("call failed: %(err)s", {"err": exc})

    output = stream.getvalue()
    assert "topsecret123" not in output
    assert "***REDACTED***" in output


def test_filter_redacts_secret_in_exception_as_msg():
    """``logger.error(exc)`` binds the exception as ``record.msg`` (no args).
    The message-body redaction path must scrub the exception text too."""
    logger, stream = _exc_logger("test.secret_redactor.exc_as_msg")

    exc = RuntimeError("startup failed: aws_secret_access_key=AbC123secretVALUE")
    logger.error(exc)

    output = stream.getvalue()
    assert "AbC123secretVALUE" not in output
    assert "***REDACTED***" in output


def test_filter_preserves_benign_exception_arg():
    """Negative assertion: an exception whose message carries no secret must
    pass through unchanged — no over-redaction of ordinary error text."""
    logger, stream = _exc_logger("test.secret_redactor.exc_benign")

    exc = FileNotFoundError("no such file: /workspace/orders.model.json")
    logger.warning("read failed: %s", exc)

    output = stream.getvalue()
    assert "no such file: /workspace/orders.model.json" in output
    assert "***REDACTED***" not in output


# ---------------------------------------------------------------------------
# S-010: provider-specific token shapes
# ---------------------------------------------------------------------------


class TestProviderTokenShapes:
    """SECURITY_REVIEW S-010: add explicit coverage for common third-party
    token shapes. These are high-value targets for secret-scanning — if a
    key leaks anywhere in the log stream, a bare-string pattern match is
    the last line of defense."""

    def _redact(self, text: str) -> str:
        from fluid_build.observability.secret_redactor import redact_secret_text

        return redact_secret_text(text)

    # NOTE ON FIXTURE CONSTRUCTION: the "secret" strings below are
    # assembled from parts at runtime rather than written as literals.
    # GitHub's secret-scanning push protection flags literal Stripe /
    # GitHub token prefixes in source files — even obvious placeholders
    # — so we have to prevent the pattern from appearing in the
    # file-level bytes while keeping the runtime value realistic enough
    # that the redactor's regex still matches.

    def test_stripe_live_key_redacted(self):
        secret = "sk_" + "live" + "_51AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
        out = self._redact(f"using key {secret} for billing")
        assert secret not in out
        assert "***REDACTED***" in out

    def test_stripe_test_key_redacted(self):
        secret = "sk_" + "test" + "_51AbCdEfGhIjKlMnOpQrStUvWxYz"
        out = self._redact(f"charge with {secret}")
        assert secret not in out

    def test_github_classic_token_redacted(self):
        secret = "gh" + "p_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        out = self._redact(f"Authorization: token {secret}")
        assert secret not in out

    def test_github_oauth_token_redacted(self):
        secret = "gh" + "o_" + "abcdefghijklmnopqrstuvwxyz0123456789"
        out = self._redact(f"token {secret}")
        assert secret not in out

    def test_github_fine_grained_pat_redacted(self):
        secret = "github_" + "pat_" + "11ABCDEFG0abcdefghijklmnopqr"
        out = self._redact(f"auth: {secret}")
        assert secret not in out

    def test_api_key_assignment_redacted(self):
        out = self._redact("api_key=XYZ-1234567890-abcd")
        assert "XYZ-1234567890-abcd" not in out
        assert "api_key" in out  # key-name preserved, value redacted
        assert "***REDACTED***" in out

    def test_bearer_token_redacted(self):
        out = self._redact("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.payload.signature")
        assert "eyJhbGciOiJIUzI1NiJ9.payload.signature" not in out

    def test_non_secret_looking_text_passes_through(self):
        safe = "this is a perfectly safe error message with no secrets"
        assert self._redact(safe) == safe


# ---------------------------------------------------------------------------
# Provider API-key shapes (detect-secrets / gitleaks rule prefixes)
# ---------------------------------------------------------------------------


def _redact_global(text: str) -> str:
    from fluid_build.observability.secret_redactor import redact_secret_text

    return redact_secret_text(text)


# Sample provider secrets. Built from parts at runtime: GitHub secret-
# scanning push protection flags literal token prefixes in source files,
# so we keep the realistic prefix out of the file-level bytes while still
# producing a value the redactor's regex matches. The same list is reused
# by the cross-layer symmetry test below.
def _provider_secret_samples() -> dict[str, str]:
    return {
        "openai": "sk-" + "A1b2C3d4E5f6G7h8I9j0K1l2",
        # Modern project-/service-account-scoped OpenAI keys carry hyphens
        # and underscores in the body — the redactor char class must admit
        # them. A ``sk-proj-`` key escaped the original ``[A-Za-z0-9]`` class.
        "openai_project": "sk-proj-" + "A1b2C3-d4E5f6_G7h8I9j0-K1l2M3n4",
        "openai_svcacct": "sk-svcacct-" + "Xy9_aBc-DeF456ghiJKL012mnoPQR",
        "anthropic": "sk-ant-" + "api03-" + "x" * 40,
        "aws_access_key": "AKIA" + "IOSFODNN7EXAMPLE",
        "aws_temp_key": "ASIA" + "IOSFODNN7EXAMPLE",
        "gcp_api_key": "AIza" + "Sy" + "C" * 33,
        "slack_bot": "xox" + "b-" + "1111111111-abcdefghij",
        "slack_user": "xox" + "p-" + "2222222222abcd",
        "huggingface": "hf_" + "q" * 35,
        "replicate": "r8_" + "Z" * 35,
        "gitlab_pat": "glp" + "at-" + "a" + "k" * 24,
        "vercel": "vc_" + "9" * 24,
        "fernet": "gAAAAA" + "B" * 40,
    }


class TestProviderApiKeyShapes:
    """Each provider API-key shape must be masked anywhere in the stream."""

    @pytest.mark.parametrize("name", sorted(_provider_secret_samples()))
    def test_provider_key_redacted(self, name: str):
        secret = _provider_secret_samples()[name]
        out = _redact_global(f"connecting with {secret} now")
        assert secret not in out, f"{name} secret leaked through global redactor"
        assert "***REDACTED***" in out

    def test_anthropic_key_redacted_when_openai_prefix_overlaps(self):
        # ``sk-ant-`` is a strict prefix of the looser OpenAI ``sk-`` shape;
        # the full Anthropic token must be gone, not just the ``sk-...`` tail.
        secret = "sk-ant-" + "api03-" + "z" * 40
        out = _redact_global(f"anthropic={secret}")
        assert secret not in out
        assert "ant-" not in out  # no Anthropic-shaped remnant survives


class TestFernetAndPemRedaction:
    """Fernet tokens and multiline PEM private-key blocks."""

    def test_fernet_token_redacted(self):
        token = "gAAAAA" + "C" * 60
        out = _redact_global(f"decrypt token {token}")
        assert token not in out
        assert "***REDACTED***" in out

    def test_pem_private_key_block_redacted_inline(self):
        pem = (
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEAsecretkeymaterialhere\n"
            "abcdefghijklmnopqrstuvwxyz0123456789\n"
            "-----END RSA PRIVATE KEY-----"
        )
        out = _redact_global(f"loaded key:\n{pem}\ndone")
        assert "secretkeymaterialhere" not in out
        assert "MIIEowIBAAKCAQEA" not in out
        assert "***REDACTED***" in out

    def test_pem_private_key_redacted_in_multiline_exception_text(self):
        """SECURITY: a PEM block embedded in a traceback must be scrubbed
        across line boundaries via the ``exc_text`` path of the filter."""
        stream = StringIO()
        logger = logging.getLogger("test.secret_redactor.pem_traceback")
        logger.handlers = []
        logger.filters = []
        logger.propagate = False
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(logging.Formatter("%(message)s"))
        handler.addFilter(SecretRedactingFilter())
        logger.addHandler(handler)

        pem = (
            "-----BEGIN EC PRIVATE KEY-----\n"
            "MHcCAQEEILeakedEcKeyMaterialThatMustBeScrubbed\n"
            "-----END EC PRIVATE KEY-----"
        )
        try:
            raise RuntimeError(f"failed to parse key:\n{pem}")
        except RuntimeError:
            logger.exception("key load failed")

        output = stream.getvalue()
        assert "LeakedEcKeyMaterialThatMustBeScrubbed" not in output
        assert "MHcCAQEEIL" not in output


class TestTwoSegmentJwt:
    """An ``eyJ``-anchored two-segment (header.payload) JWT — no signature."""

    def test_two_segment_jwt_redacted(self):
        # header.payload only — would NOT match the 3-segment ``_JWT_RE``.
        jwt = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiJ1c2VyMSJ9"
        out = _redact_global(f"id_token={jwt}")
        assert jwt not in out
        assert "***REDACTED***" in out

    def test_three_segment_jwt_still_redacted(self):
        jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyMSJ9.c2lnbmF0dXJlSGVyZQ"
        out = _redact_global(f"bearer {jwt}")
        assert jwt not in out


class TestSensitiveKeyParts:
    """Newly added substring-match key parts must mark a mapping key
    sensitive (``connection_string``, ``bearer``, ``jwt`` etc.)."""

    @pytest.mark.parametrize(
        "key",
        [
            "connection_string",
            "db_connection_string",
            "bearer",
            "bearer_token",
            "jwt",
            "id_jwt",
            "credential",
            "service_credential",
            "aws_access_key",
            "aws_access_key_id",
            "aws_secret_key",
            "azure_sas_token",
        ],
    )
    def test_new_key_part_marks_key_sensitive(self, key: str):
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_value,
        )

        assert is_sensitive_key_name(key) is True
        redacted = redact_value({key: "leaked-value-here"})
        assert redacted[key] == "***REDACTED***"


class TestAssignmentRegexBacktrackingBound:
    """The assignment regex quantifiers are upper-bounded so an adversarial
    log line cannot trigger catastrophic backtracking."""

    @pytest.mark.parametrize(
        "shape",
        [
            lambda size: "a_" * 300 + "password" + " " * size + ":" + "x" * size,
            lambda size: 'password="x ' * size,
        ],
        ids=["padding and value", "unclosed quotes"],
    )
    def test_adversarial_assignment_line_completes_quickly(self, shape):
        # A catastrophic-backtracking regression grows faster than the input: each
        # line grows sixteen-fold and the cost must stay near linear. The second line
        # is one a lazy value that lost its upper bound would read to its end from
        # every key.
        assert_linear_growth(shape, _redact_global, small=200, rounds=2)


# ---------------------------------------------------------------------------
# Cross-layer symmetry: the global SecretRedactingFilter and the Snowflake
# provider-local redact_string MUST cover the same provider-key shapes.
# This is the contract that keeps the two redaction layers in lock-step
# (CLAUDE.md: "two parallel redaction layers ... extend both").
# ---------------------------------------------------------------------------


class TestRedactionLayerSymmetry:
    """Both redaction layers must mask every provider-key shape."""

    @pytest.mark.parametrize("name", sorted(_provider_secret_samples()))
    def test_both_layers_mask_provider_secret(self, name: str):
        from fluid_build.providers.snowflake.util.logging import redact_string

        secret = _provider_secret_samples()[name]
        line = f"observed credential {secret} in payload"

        global_out = _redact_global(line)
        snowflake_out = redact_string(line)

        assert secret not in global_out, f"{name} leaked through global redactor"
        assert secret not in snowflake_out, f"{name} leaked through Snowflake redactor"

    def test_both_layers_mask_pem_private_key_block(self):
        from fluid_build.providers.snowflake.util.logging import redact_string

        pem = (
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAAABG5vbmVMUSTBEGONE\n"
            "-----END OPENSSH PRIVATE KEY-----"
        )
        line = f"key:\n{pem}\nend"
        assert "MUSTBEGONE" not in _redact_global(line)
        assert "MUSTBEGONE" not in redact_string(line)

    def test_both_layers_preserve_key_name_on_assignment(self):
        """Both layers redact only the value of ``password=...`` and keep
        the ``password`` key name (the Snowflake named-group fix)."""
        from fluid_build.providers.snowflake.util.logging import redact_string

        global_out = _redact_global("password=hunter2")
        snowflake_out = redact_string("password=hunter2")

        assert "hunter2" not in global_out
        assert "hunter2" not in snowflake_out
        # key name survives in both
        assert global_out.startswith("password=")
        assert snowflake_out == "password=[REDACTED]"


# ---------------------------------------------------------------------------
# Redaction-symmetry gap closure: shapes the SNOWFLAKE twin already masked
# but the GLOBAL filter missed (CLAUDE.md "extend both"). Each gap has a
# previously-leaking positive + a couple of negative (no-over-redaction)
# assertions. The Snowflake side is pinned in
# tests/providers/test_snowflake_util_logging.py.
# ---------------------------------------------------------------------------


class TestGlobalRedactionSymmetryGaps:
    """Gaps the global ``redact_secret_text`` / ``redact_value`` previously
    leaked while the Snowflake-local twin caught them."""

    # -- Gap 1: bare ``passphrase=<value>`` assignment ---------------------
    def test_bare_passphrase_assignment_masked(self):
        # Previously leaked: ``passphrase`` was no name of the assignment rule.
        out = _redact_global("passphrase=SuperSecret123")
        assert "SuperSecret123" not in out
        assert "passphrase" in out  # key name preserved
        assert "***REDACTED***" in out

    def test_passphrase_colon_separator_masked(self):
        out = _redact_global("client_passphrase: hunter2trailing next")
        assert "hunter2trailing" not in out
        assert "***REDACTED***" in out

    def test_passphrase_prose_not_over_redacted(self):
        # No ``=``/``:`` value binding -> nothing to redact.
        safe = "the passphrase policy is documented in the runbook"
        assert _redact_global(safe) == safe

    # -- Gap 2: quoted-JSON ``"credentials": "..."`` -----------------------
    def test_quoted_json_credentials_value_masked(self):
        # Previously leaked: the assignment regex had no optional closing
        # quote before ``:`` so a quoted JSON key slipped past on the text path.
        out = _redact_global('{"credentials": "hunter2secretvalue"}')
        assert "hunter2secretvalue" not in out
        assert "***REDACTED***" in out

    def test_bare_credentials_assignment_masked(self):
        out = _redact_global("credentials=topsecretblob123")
        assert "topsecretblob123" not in out
        assert "credentials" in out

    def test_benign_json_not_over_redacted(self):
        safe = '{"username": "alice", "id": "req-42"}'
        assert _redact_global(safe) == safe

    # -- Gap 3: dict key literally named ``auth`` --------------------------
    def test_auth_dict_key_masked(self):
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_value,
        )

        assert is_sensitive_key_name("auth") is True
        out = redact_value({"auth": "Basic QWxhZGRpbjpvcGVuIHNlc2FtZQ=="})
        assert out["auth"] == "***REDACTED***"

    def test_auth_dict_key_negatives(self):
        from fluid_build.observability.secret_redactor import redact_value

        out = redact_value({"username": "alice", "region": "us-east-1"})
        assert out["username"] == "alice"
        assert out["region"] == "us-east-1"

    # -- Gap 4: dict keys ``conn_str`` / ``connection_url`` ----------------
    def test_conn_str_and_connection_url_dict_keys_masked(self):
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_value,
        )

        assert is_sensitive_key_name("conn_str") is True
        assert is_sensitive_key_name("connection_url") is True
        out = redact_value(
            {
                "conn_str": "Driver={ODBC};Server=h;Pwd=topsecretpw;",
                "connection_url": "jdbc:pg://user:topsecretpw@host/db",  # pragma: allowlist secret
            }
        )
        assert out["conn_str"] == "***REDACTED***"
        assert out["connection_url"] == "***REDACTED***"

    def test_plain_url_key_not_over_redacted(self):
        # ``conn_str`` addition must not broaden to a plain ``url`` key.
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_value,
        )

        assert is_sensitive_key_name("url") is False
        out = redact_value({"url": "https://example.com/page"})
        assert out["url"] == "https://example.com/page"

    # -- Cross-layer symmetry: the two layers must not drift ---------------
    def test_gaps_symmetric_with_snowflake_twin(self):
        from fluid_build.observability.secret_redactor import redact_value
        from fluid_build.providers.snowflake.util.logging import (
            redact_dict,
            redact_string,
        )

        for line, secret in [
            ("passphrase=SuperSecret123", "SuperSecret123"),
            ('{"credentials": "hunter2secretvalue"}', "hunter2secretvalue"),
        ]:
            assert secret not in _redact_global(line)
            assert secret not in redact_string(line)

        for key in ("auth", "conn_str", "connection_url"):
            gv = redact_value({key: "leaked-value-here"})
            sv = redact_dict({key: "leaked-value-here"})
            assert gv[key] == "***REDACTED***"
            assert sv[key] == "[REDACTED]"


class TestDatabricksCredentials:
    """Databricks PAT (gitleaks ``databricks-api-token``) + key-name coverage."""

    @staticmethod
    def _pat(suffix: str = "") -> str:
        return "dapi" + "0123456789abcdef" * 2 + suffix  # runtime-built: push protection

    @pytest.mark.parametrize("suffix", ["", "-3"])
    def test_pat_masked(self, suffix: str) -> None:
        from fluid_build.observability.secret_redactor import redact_secret_text

        pat = self._pat(suffix)
        out = redact_secret_text(f"host auth {pat} ok")
        assert pat not in out
        assert "dapi0123" not in out

    @pytest.mark.parametrize("line", ["dapi0123", "dapi" + "0123456789abcdef"])
    def test_lookalike_untouched(self, line: str) -> None:
        from fluid_build.observability.secret_redactor import redact_secret_text

        assert redact_secret_text(line) == line

    @pytest.mark.parametrize(
        "name",
        ["DATABRICKS_TOKEN", "DATABRICKS_CLIENT_SECRET", "DATABRICKS_PASSWORD", "client_secret"],
    )
    def test_key_names_masked(self, name: str) -> None:
        from fluid_build.observability.secret_redactor import (
            is_sensitive_key_name,
            redact_secret_text,
        )

        assert is_sensitive_key_name(name)
        assert "v4lue-xyz" not in redact_secret_text(f"{name}=v4lue-xyz")
        assert "v4lue-xyz" not in redact_secret_text(f"{name}: v4lue-xyz")
        assert "v4lue-xyz" not in redact_secret_text('{"%s": "v4lue-xyz"}' % name)


def _b64url(raw: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _jose(header: bytes, *rest: bytes) -> str:
    """A compact JOSE token built at runtime, so no literal token sits in the file."""
    return ".".join([_b64url(header), *(_b64url(part) for part in rest)])


_SIGNATURE = bytes(range(32))
_PAYLOAD = b'{"sub":"1234567890","name":"x"}'

#: Each shape the JOSE rule must mask, in both layers and through the logging filter.
_JOSE_TOKENS = {
    "compact JWS": _jose(b'{"alg":"HS256","typ":"JWT"}', _PAYLOAD, _SIGNATURE),
    "header with spaces": _jose(b'{ "alg": "HS256" }', _PAYLOAD, _SIGNATURE),
    "header with newlines": _jose(b'{\n  "alg": "HS256"\n}', _PAYLOAD, _SIGNATURE),
    "JWE, direct encryption (no encrypted key)": _jose(
        b'{"alg":"dir","enc":"A256GCM"}', b"", b"0123456789ab", b"ciphertext here", bytes(16)
    ),
    "JWE with an encrypted key": _jose(
        b'{"alg":"RSA-OAEP","enc":"A256GCM"}', bytes(64), b"0123456789ab", b"ciphertext", bytes(16)
    ),
    "unsecured JWS (empty signature)": _jose(b'{"alg":"none"}', _PAYLOAD, b""),
    "short payload": _jose(b'{"alg":"HS256"}', b"{}", _SIGNATURE),
    "glued after _": "token_" + _jose(b'{"alg":"HS256","typ":"JWT"}', _PAYLOAD, _SIGNATURE),
    "glued after -": "x-" + _jose(b'{"alg":"HS256","typ":"JWT"}', _PAYLOAD, _SIGNATURE),
    "two segments (no signature)": _jose(b'{"alg":"none"}', _PAYLOAD),
    "JWE, direct encryption, header with spaces": _jose(
        b'{ "alg": "dir", "enc": "A256GCM" }', b"", b"0123456789ab", b"ciphertext here", bytes(16)
    ),
    "JWE with a key, header with newlines": _jose(
        b'{\n "alg": "RSA-OAEP", "enc": "A256GCM"\n}', bytes(64), b"0123456789ab", b"ct", bytes(16)
    ),
    "two segments glued after -": "x-" + _jose(b'{"alg":"none"}', _PAYLOAD),
}

#: Fully qualified names the old prefix-agnostic rule masked (three runs of 12+), and
#: the 47-character one it never did (its last part has 11).
_DOTTED_NAMES = [
    "northwind_towers.bronze_smart_meters.smart_meters",
    "northwind_towers.bronze_site_master.site_master",
    "northwind_towers.bronze_smart_meters.smart_meters.reading_timestamp",
    "ANALYTICS_DB.PUBLIC_SCHEMA.CUSTOMER_ORDERS",
    "my-gcp-project.customer_analytics.daily_revenue_summary",
    "my-gcp-project.CustomerAnalytics.DailyRevenueSummary",
    "module.databricks_tables_main.databricks_sql_table.northwind_meters",
    "monkeyJar_inventory.bronze_inventory_x.inventory_items",
]


def _leaked(token: str, out: str) -> list:
    return [part for part in token.split(".") if len(part) >= 8 and part in out]


class TestJoseTokensAndDottedNames:
    """JOSE tokens are masked by their header; a dotted name is never a token."""

    @pytest.fixture(autouse=True)
    def _no_registered_secrets(self):
        # The exact-match registry is process-wide: a literal another test in this
        # worker registered (a base64 key of bytes(range(32)), say) would mask part
        # of these tokens first. The expectations here are the JOSE rule's alone.
        held = sys.modules[redact_secret_text.__module__]._known_secrets
        forget_known_secrets()
        yield
        forget_known_secrets()
        register_secrets(held)

    @pytest.mark.parametrize("name", _DOTTED_NAMES)
    def test_a_fully_qualified_name_survives_every_path(self, name):
        from fluid_build._console import literal_error_text
        from fluid_build.providers.snowflake.util.logging import redact_string

        text = f"databricks.load table={name} rows=340"
        assert redact_secret_text(text) == text
        assert redact_string(text) == text
        assert literal_error_text(text).plain == text

    @pytest.mark.parametrize("name", _DOTTED_NAMES)
    def test_a_fully_qualified_name_survives_the_logging_filter(self, name):
        logger, stream = _exc_logger("test.secret_redactor.dotted_name")
        logger.info("databricks.load table=%s rows=%d deleted=true", name, 340)
        assert stream.getvalue().strip() == f"databricks.load table={name} rows=340 deleted=true"

    @pytest.mark.parametrize("shape", sorted(_JOSE_TOKENS))
    def test_a_jose_token_is_masked_in_both_layers(self, shape):
        from fluid_build.providers.snowflake.util.logging import redact_string

        token = _JOSE_TOKENS[shape]
        line = f"token {token} end"
        assert _leaked(token, redact_secret_text(line)) == []
        assert _leaked(token, redact_string(line)) == []

    @pytest.mark.parametrize("shape", sorted(_JOSE_TOKENS))
    def test_a_jose_token_is_masked_by_the_logging_filter(self, shape):
        token = _JOSE_TOKENS[shape]
        logger, stream = _exc_logger("test.secret_redactor.jose")
        logger.info("refresh returned %s", token)
        assert _leaked(token, stream.getvalue()) == []
        assert "***REDACTED***" in stream.getvalue()

    def test_three_runs_that_are_not_a_token_are_left_alone(self):
        # The old rule's own example of "any three high-entropy runs": base64 of
        # "header123456", "payload123456" and "signature123", whose first part is no
        # JSON object, so it is no JOSE header.
        runs = "aGVhZGVyMTIzNDU2.cGF5bG9hZDEyMzQ1Ng.c2lnbmF0dXJlMTIz"
        assert redact_secret_text(f"id {runs} end") == f"id {runs} end"

    @pytest.mark.parametrize(
        "glued",
        [
            "northwind_towers.x-" + _jose(b'{"alg":"none"}', _PAYLOAD),
            "northwind_towers.bronze_smart_meters.smart_meters.reading.x-"
            + _jose(b'{"alg":"none"}', _PAYLOAD),
            "token_"
            + _jose(b'{ "alg": "dir", "enc": "A256GCM" }', b"", b"0123456789ab", b"ct", b"tag"),
            "x-" + _jose(b'{\n "alg": "HS256"\n}', _PAYLOAD, _SIGNATURE),
        ],
    )
    def test_a_header_glued_anywhere_in_a_run_is_found(self, glued):
        from fluid_build.providers.snowflake.util.logging import redact_string

        for out in (redact_secret_text(f"got {glued} end"), redact_string(f"got {glued} end")):
            assert _leaked(glued.split("x-")[-1].split("token_")[-1], out) == []
        assert redact_secret_text(f"got {glued} end").startswith(
            "got northwind_towers." if glued.startswith("northwind") else "got "
        )

    def test_a_short_json_part_of_a_name_is_no_header(self):
        # e30 is base64url of {}: JSON, but no JOSE header has no alg.
        name = "northwind_towers.e30.daily_revenue_summary"
        assert redact_secret_text(f"loaded {name}") == f"loaded {name}"

    def test_the_words_after_a_token_are_kept(self):
        token = _JOSE_TOKENS["compact JWS"]
        assert redact_secret_text(f"got {token}.Next step") == "got ***REDACTED***.Next step"

    def test_the_snowflake_twin_shares_the_rule(self):
        # The twin runs the global layer's core, which holds the rule.
        from fluid_build.observability import secret_redactor
        from fluid_build.providers.snowflake.util import logging as twin

        assert twin._redact_secret_text is secret_redactor._redact_secret_text
        token = _JOSE_TOKENS["compact JWS"]
        assert twin.redact_string(f"got {token}") == "got [REDACTED]"

    @pytest.mark.parametrize(
        "evil",
        [
            ("a-", 400),
            ("eyJ-", 200),
            ("eyJ_", 200),
            ("eyJ.", 200),
            (("abcdefghijklmn." * 3 + " "), 40),
        ],
    )
    def test_the_scan_stays_linear(self, evil):
        # The ``\b``-anchored rules re-scanned the run from every ``-``, which made
        # the cost quadratic in the length of the text. Each text grows sixteen-fold
        # here and the cost must stay near linear.
        unit, small = evil

        def build(size: int) -> str:
            return unit * size

        assert_linear_growth(build, redact_jose_tokens, small=small, rounds=2)


class TestUrlUserinfoKeepsAMaskedPassword:
    def test_an_already_masked_password_is_left_alone(self):
        assert redact_secret_text("could not use postgres://u:***@db/x") == (
            "could not use postgres://u:***@db/x"
        )

    def test_a_raw_password_is_still_masked(self):
        out = redact_secret_text("could not use postgres://u:hunter2pass@db/x")
        assert "hunter2pass" not in out
