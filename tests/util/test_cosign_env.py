# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What of forge's environment reaches cosign, from each place that starts it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, Dict

import pytest

from fluid_build.build_runners import _signature
from fluid_build.cli import _signing
from fluid_build.credentials.protected_env import ENDPOINT_CREDENTIAL_GROUPS
from fluid_build.util.cosign_env import NOT_FOR_COSIGN, cosign_env
from tests.test_cosign_env_classification import ALL_NAMES, FLAG_DERIVED_NAMES

pytestmark = pytest.mark.unit

_STAYS = {
    "basics": ("PATH", "HOME", "HTTPS_PROXY", "SSL_CERT_FILE", "TMPDIR"),
    "cosign and sigstore": ("COSIGN_PASSWORD", "SIGSTORE_ID_TOKEN", "TUF_ROOT"),
    "AWS KMS": ("AWS_ACCESS_KEY_ID", "AWS_PROFILE", "AWS_WEB_IDENTITY_TOKEN_FILE"),
    "Google KMS": ("GOOGLE_APPLICATION_CREDENTIALS", "CLOUDSDK_CONFIG"),
    "Azure Key Vault": ("AZURE_TENANT_ID", "AZURE_CLIENT_SECRET", "AZURE_FEDERATED_TOKEN_FILE"),
    "Vault": ("VAULT_ADDR", "VAULT_TOKEN", "TRANSIT_SECRET_ENGINE_PATH"),
    "Kubernetes": ("KUBECONFIG",),
    "registries": ("DOCKER_CONFIG", "GITHUB_TOKEN", "REGISTRY_AUTH_FILE"),
    "CI identities": (
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "BUILDKITE_AGENT_ACCESS_TOKEN",
        "CIRCLE_OIDC_TOKEN_V2",
        "SPIFFE_ENDPOINT_SOCKET",
    ),
}
_GOES = {
    "forge's own settings": ("FLUID_API_KEY", "FLUID_VAULT_SHIP_TOKEN"),
    "model providers": ("OPENAI_API_KEY", "AZURE_OPENAI_API_KEY", "GOOGLE_API_KEY")
    + ("OPENROUTER_API_KEY", "DEEPSEEK_API_KEY", "XAI_API_KEY", "CURSOR_API_KEY")
    + ("TOGETHERAI_API_KEY",),
    "data platforms": ("SNOWFLAKE_PASSWORD", "DATABRICKS_TOKEN", "KAFKA_SASL_PASSWORD")
    + ("PGPASSWORD", "DBT_ENV_SECRET_KEY", "MYSQL_PWD", "CLICKHOUSE_PASSWORD")
    + ("DESTINATION__SNOWFLAKE__CREDENTIALS__PASSWORD", "LOANS__CREDENTIALS", "DMM_API_KEY")
    + ("DATAMESH_MANAGER_API_KEY", "CUSTOM_CATALOG_TOKEN", "OPENLINEAGE_API_KEY"),
}


def test_one_of_each_group_goes_and_one_of_each_family_stays(monkeypatch) -> None:
    assert [group for group, _, _ in NOT_FOR_COSIGN] == list(_GOES)
    for names in (*_STAYS.values(), *_GOES.values()):
        for name in names:
            monkeypatch.setenv(name, "x")
    seen = cosign_env()
    assert not {n for names in _STAYS.values() for n in names} - set(seen)
    assert not {n for names in _GOES.values() for n in names} & set(seen)


@pytest.mark.parametrize("name", sorted({*ALL_NAMES, *FLAG_DERIVED_NAMES}))
def test_every_name_cosign_is_known_to_read_stays(monkeypatch, name: str) -> None:
    monkeypatch.setenv(name, "x")
    assert name in cosign_env()


#: The clouds and the code host whose sign-in cosign uses itself.
_ITS_OWN = ("AWS_", "AZURE_", "CLOUDSDK_", "GCLOUD_", "GCP_", "GH_", "GITHUB_", "GOOGLE_")
_ITS_OWN_NAMES = {"IDENTITY_HEADER", "MSI_SECRET"}  # Azure's managed identity


def test_a_credential_forge_learns_to_know_is_looked_at(monkeypatch) -> None:
    """Each one that ``protected_env`` pairs with a service is the cloud's own, or goes."""
    names = {n for group in ENDPOINT_CREDENTIAL_GROUPS for n in group.credentials if "*" not in n}
    for name in names:
        monkeypatch.setenv(name, "x")
    kept = names & set(cosign_env())
    assert {n for n in kept if not n.startswith(_ITS_OWN)} <= _ITS_OWN_NAMES


def test_the_variable_an_image_s_key_names_stays(monkeypatch) -> None:
    """``env://NAME``: cosign reads the key from it. Only that one, and only for that scheme."""
    for name in ("FLUID_IMAGE_KEY", "FLUID_API_KEY"):
        monkeypatch.setenv(name, "x")
    seen = []
    monkeypatch.setattr(_signature.shutil, "which", lambda name: name)
    monkeypatch.setattr(
        _signature.subprocess,
        "run",
        lambda _argv, **how: seen.append({n for n in how["env"] if n.startswith("FLUID_")})
        or SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    verifier = _signature.CosignCliVerifier()
    verifier.verify("image", "env://FLUID_IMAGE_KEY", require_slsa_provenance=True)
    verifier.verify("image", "awskms:///FLUID_IMAGE_KEY")
    assert seen == [{"FLUID_IMAGE_KEY"}, {"FLUID_IMAGE_KEY"}, set()]


def test_each_place_that_starts_cosign_uses_it(monkeypatch) -> None:
    monkeypatch.setenv("SNOWFLAKE_PASSWORD", "x")
    monkeypatch.setenv("AWS_PROFILE", "x")
    seen = []

    def run(_argv: Any, **how: Any) -> Any:
        env: Dict[str, str] = how["env"]
        seen.append(("SNOWFLAKE_PASSWORD" in env, "AWS_PROFILE" in env))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(_signing.subprocess, "run", run)  # the one module both use
    monkeypatch.setattr(_signature.shutil, "which", lambda name: name)
    _signing._run_cosign(["cosign", "version"])
    _signature.CosignCliVerifier().verify("image", "key.pub", require_slsa_provenance=True)
    assert seen == [(False, True)] * 3
