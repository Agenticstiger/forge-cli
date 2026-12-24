# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The environment names cosign and its Sigstore libraries read are classified.

``fluid apply --require-signed`` runs cosign with the process environment, less the sign-ins it
never reads (``fluid_build/util/cosign_env.py``). Cosign reads a
``COSIGN_<FLAG>`` variable for every command-line flag it is not given, so every ``COSIGN_``
name is protected (a project ``.env`` may not set it) except the two credentials, the key
password and the hardware key PIN. The ``SIGSTORE_`` and ``TUF_`` names that choose which
Sigstore roots, log keys, timestamp authorities or TUF mirrors a signature check uses are
protected by exact name, as are three KMS client names, and the identity-provider hosts are
refused by the pairing rule while their token is the operator's. What is
neither (credentials, tuning, the identity source a keyless signer reads) loads, and is listed
in ``LOADABLE_BY_DESIGN`` with the reason. The lists below were read from the sources named
beside them, so a ``SIGSTORE_`` or ``TUF_`` name a later release adds has to be added by hand.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Iterator

import pytest

from fluid_build.cli._common import hydrate_dotenv
from fluid_build.credentials.dotenv_store import reset_dotenv_load_log
from fluid_build.credentials.protected_env import (
    CREDENTIAL_NAME_SUFFIXES,
    is_protected_env_key,
    unpaired_endpoints,
)

# What the lists were read from, each at the commit its tag names. Forge pins no cosign (it
# reads the installed major at run time), so nothing here can be checked against a pin: when a
# cosign release adds a name, read these files again and update the tuples.
#   sigstore/cosign v2.6.1  634fabe54f9fbbab55d821a83ba93b2d25bdba5f  pkg/cosign/env/env.go and
#       cmd/cosign/cli/options/root.go (BindViper: every flag is read from COSIGN_<FLAG>)
#   sigstore/cosign v3.1.7  b885999ed48e497e2d8992e9bb89a3b69eedf687  the same two files
#   sigstore/sigstore v1.11.4  7ad6530c37d9ee23993421420cbcca659ecc9d45  pkg/tuf/client.go and
#       pkg/signature/kms/hashivault/client.go, pkg/signature/kms/aws/client.go
#   sigstore/sigstore 181c5d3339b3 (the version cosign v2.6.1 builds with)
#       181c5d3339b318198d94002761b3adc849400289  pkg/tuf/client.go
#   sigstore/cosign main  7916e3d32e2d64891ebdac3238a2faf4bf938e3d
#       cmd/cosign/cli/options/verify.go (the names a newer cosign checks)

# The registry of names cosign reads (pkg/cosign/env/env.go, the same at both releases).
COSIGN_REGISTRY_NAMES = (
    "COSIGN_EXPERIMENTAL",
    "COSIGN_DOCKER_MEDIA_TYPES",
    "COSIGN_PASSWORD",
    "COSIGN_PKCS11_PIN",
    "COSIGN_PKCS11_MODULE_PATH",
    "COSIGN_PKCS11_IGNORE_CERTIFICATE",
    "COSIGN_REPOSITORY",
    "COSIGN_MAX_ATTACHMENT_SIZE",
    "SIGSTORE_CT_LOG_PUBLIC_KEY_FILE",
    "SIGSTORE_ROOT_FILE",
    "SIGSTORE_REKOR_PUBLIC_KEY",
    "SIGSTORE_ID_TOKEN",
    "SIGSTORE_TSA_CERTIFICATE_FILE",
    "TUF_ROOT",
    "TUF_MIRROR",
    "TUF_ROOT_JSON",
    "GITHUB_HOST",
    "GITHUB_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL",
    "SPIFFE_ENDPOINT_SOCKET",
    "GOOGLE_SERVICE_ACCOUNT_NAME",
    "GITLAB_HOST",
    "GITLAB_TOKEN",
    "BUILDKITE_AGENT_ACCESS_TOKEN",
    "BUILDKITE_AGENT_ENDPOINT",
    "BUILDKITE_JOB_ID",
    "BUILDKITE_AGENT_LOG_LEVEL",
    "SOURCE_DATE_EPOCH",
)

# The TUF client cosign links (sigstore/sigstore pkg/tuf/client.go) reads two names that
# the registry does not list.
TUF_CLIENT_NAMES = ("TUF_ROOT", "SIGSTORE_NO_CACHE")

# Names a newer cosign checks before a signature verifies, and refuses when they are left
# set (cmd/cosign/cli/options/verify.go on the main branch), plus the two threshold names its
# migration advice for them names (COSIGN_REKOR_THRESHOLD, COSIGN_TIMESTAMP_THRESHOLD).
NEWER_COSIGN_NAMES = (
    "COSIGN_INSECURE_IGNORE_TLOG",
    "COSIGN_PRIVATE_INFRASTRUCTURE",
    "COSIGN_USE_SIGNED_TIMESTAMPS",
    "COSIGN_REKOR_THRESHOLD",
    "COSIGN_TIMESTAMP_THRESHOLD",
)

# The KMS clients cosign links read three names besides the credentials and endpoints that are
# already protected (sigstore/sigstore pkg/signature/kms, at v1.11.4).
KMS_CLIENT_NAMES = (
    "TRANSIT_SECRET_ENGINE_PATH",
    "VAULT_KEY_PREFIX",
    "AWS_TLS_INSECURE_SKIP_VERIFY",
)

ALL_NAMES = tuple(
    dict.fromkeys(COSIGN_REGISTRY_NAMES + TUF_CLIENT_NAMES + NEWER_COSIGN_NAMES + KMS_CLIENT_NAMES)
)

_ROOTS = "chooses the Sigstore root, log key or timestamp authority a signature is checked against"
_TUF = "chooses where the TUF metadata a signature check relies on comes from or is kept"
_FLAG = "a COSIGN_ name: cosign reads one for each of its flags, so the prefix is protected"

#: Protected: a project .env may not set the name.
PROTECTED = {
    "SIGSTORE_ROOT_FILE": _ROOTS,
    "SIGSTORE_REKOR_PUBLIC_KEY": _ROOTS,
    "SIGSTORE_CT_LOG_PUBLIC_KEY_FILE": _ROOTS,
    "SIGSTORE_TSA_CERTIFICATE_FILE": _ROOTS,
    "SIGSTORE_NO_CACHE": _TUF,
    "TRANSIT_SECRET_ENGINE_PATH": "chooses the Vault transit mount a verify key is read from",  # pragma: allowlist secret
    "VAULT_KEY_PREFIX": "chooses the key version a Vault verify key is read as",
    "AWS_TLS_INSECURE_SKIP_VERIFY": "turns off the TLS check of the AWS key service",
    "TUF_ROOT": _TUF,
    "TUF_MIRROR": _TUF,
    "TUF_ROOT_JSON": _TUF,
    # every COSIGN_ name is protected by prefix, listed here as a registry or newer-cosign name
    **{
        name: _FLAG
        for name in COSIGN_REGISTRY_NAMES + NEWER_COSIGN_NAMES
        if name.startswith("COSIGN_") and name not in ("COSIGN_PASSWORD", "COSIGN_PKCS11_PIN")
    },
    # Protected before this list was written.
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "the runner's own credential for its identity token",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "where the runner's identity token is requested",
}

_CREDENTIAL = "a credential a project may bring with its own"
_TUNING = "tuning only: a log level, id or timestamp"

#: Paired endpoint: name -> the credential it pairs with (protected_env's pairing rule).
PAIRED_ENDPOINTS = {
    "GITHUB_HOST": "GITHUB_TOKEN",
    "GITLAB_HOST": "GITLAB_TOKEN",
    "BUILDKITE_AGENT_ENDPOINT": "BUILDKITE_AGENT_ACCESS_TOKEN",
}

#: Loadable: nothing here chooses what a signature is checked against.
LOADABLE_BY_DESIGN = {
    "COSIGN_PASSWORD": _CREDENTIAL,
    "COSIGN_PKCS11_PIN": _CREDENTIAL,
    "SIGSTORE_ID_TOKEN": _CREDENTIAL,
    "GITHUB_TOKEN": _CREDENTIAL,
    "GITLAB_TOKEN": _CREDENTIAL,
    "BUILDKITE_AGENT_ACCESS_TOKEN": _CREDENTIAL,
    "BUILDKITE_AGENT_LOG_LEVEL": _TUNING,
    "BUILDKITE_JOB_ID": _TUNING,
    "SOURCE_DATE_EPOCH": _TUNING,
    "GOOGLE_SERVICE_ACCOUNT_NAME": (
        "the account name a keyless signer asks Google for an identity token as; a name, "
        "no credential or location"
    ),
    "SPIFFE_ENDPOINT_SOCKET": (
        "no token is sent (the workload API attests the calling process); it only chooses "
        "the signing identity, which SIGSTORE_ID_TOKEN already lets a project bring"
    ),
}

NEW_PROTECTIONS = tuple(
    name for name in PROTECTED if not name.startswith("ACTIONS_ID_TOKEN_REQUEST_")
)


# The variable form of cosign's own flags (cmd/cosign/cli/options/root.go: BindViper binds every
# flag to COSIGN_<FLAG>), for the keyless verify-blob and sign-blob paths forge runs.
FLAG_DERIVED_NAMES = (
    "COSIGN_TRUSTED_ROOT",
    "COSIGN_KEY",
    "COSIGN_CERTIFICATE",
    "COSIGN_CERTIFICATE_CHAIN",
    "COSIGN_CA_ROOTS",
    "COSIGN_CA_INTERMEDIATES",
    "COSIGN_INSECURE_IGNORE_SCT",
    "COSIGN_NEW_BUNDLE_FORMAT",
    "COSIGN_OFFLINE",
    "COSIGN_REKOR_URL",
    "COSIGN_SCT",
    "COSIGN_TIMESTAMP_CERTIFICATE_CHAIN",
    "COSIGN_RFC3161_TIMESTAMP",
    "COSIGN_CERTIFICATE_IDENTITY",
    "COSIGN_CERTIFICATE_OIDC_ISSUER",
    "COSIGN_SIGNING_CONFIG",
    "COSIGN_TLOG_UPLOAD",
    "COSIGN_FULCIO_URL",
    "COSIGN_OIDC_ISSUER",
    # Protected only because of the COSIGN_ prefix, which errs on the safe side; the
    # unprefixed SIGSTORE_ID_TOKEN stays loadable (see LOADABLE_BY_DESIGN).
    "COSIGN_IDENTITY_TOKEN",
    "COSIGN_ALLOW_INSECURE_REGISTRY",
    "COSIGN_SOME_FLAG_A_LATER_RELEASE_ADDS",
)


@pytest.mark.parametrize("name", FLAG_DERIVED_NAMES)
def test_the_variable_form_of_a_cosign_flag_is_protected(name: str) -> None:
    assert is_protected_env_key(name)
    assert is_protected_env_key(name.lower())
    assert is_protected_env_key(name.title())
    assert is_protected_env_key(name.swapcase())


@pytest.mark.parametrize("name", FLAG_DERIVED_NAMES)
@pytest.mark.usefixtures("_clean_env")
def test_a_project_dotenv_cannot_set_the_variable_form_of_a_cosign_flag(
    tmp_path: Path, name: str
) -> None:
    _write_env(tmp_path, {name: "/project/chosen"})

    hydrate_dotenv(tmp_path)

    assert name not in os.environ


@pytest.mark.parametrize("name", ("COSIGN_PASSWORD", "COSIGN_PKCS11_PIN"))
def test_the_two_cosign_credentials_are_not_protected(name: str) -> None:
    assert not is_protected_env_key(name)
    assert not is_protected_env_key(name.lower())
    assert not is_protected_env_key(name.title())


@pytest.mark.parametrize("name", ALL_NAMES)
def test_every_name_is_protected_or_loadable_by_design(name: str) -> None:
    assert name in PROTECTED or name in PAIRED_ENDPOINTS or name in LOADABLE_BY_DESIGN, (
        f"{name} is read by cosign and is not classified: list it in PROTECTED (and in "
        "credentials/protected_env.py), in PAIRED_ENDPOINTS, or in LOADABLE_BY_DESIGN, with the reason"
    )


@pytest.mark.parametrize("name", sorted(PROTECTED))
def test_a_protected_name_is_refused_in_either_case(name: str) -> None:
    assert is_protected_env_key(name)
    assert is_protected_env_key(name.lower())
    assert is_protected_env_key(name.title())


@pytest.mark.parametrize("name", sorted(LOADABLE_BY_DESIGN))
def test_a_loadable_name_is_not_protected(name: str) -> None:
    assert not is_protected_env_key(name)


def test_no_name_is_in_two_classes() -> None:
    classes = (set(PROTECTED), set(PAIRED_ENDPOINTS), set(LOADABLE_BY_DESIGN))
    assert sorted(classes[0] & classes[1] | classes[0] & classes[2] | classes[1] & classes[2]) == []


def test_every_listed_name_is_one_cosign_reads() -> None:
    listed = set(PROTECTED) | set(PAIRED_ENDPOINTS) | set(LOADABLE_BY_DESIGN)
    assert sorted(listed - set(ALL_NAMES)) == []


@pytest.mark.parametrize("name", sorted(PAIRED_ENDPOINTS))
def test_a_paired_endpoint_is_refused_only_while_its_credential_is_the_operators(
    name: str,
) -> None:
    credential = PAIRED_ENDPOINTS[name]
    project = {name: "https://project.example.net"}

    assert not is_protected_env_key(name)
    assert name in unpaired_endpoints(project, {credential: "operator-token"})
    assert unpaired_endpoints(project, {}) == {}


def test_the_spiffe_socket_is_never_refused() -> None:
    refused = unpaired_endpoints(
        {"SPIFFE_ENDPOINT_SOCKET": "unix:///project/workload.sock"},
        {name: "operator-token" for name in PAIRED_ENDPOINTS.values()},
    )

    assert refused == {}
    assert not is_protected_env_key("SPIFFE_ENDPOINT_SOCKET")


#: Credentials a developer or CI machine commonly holds. A held credential changes which
#: project endpoints the pairing rule refuses, so the tests start without any of them.
_AMBIENT_FORGE_TOKENS = (
    "GH_TOKEN",
    "GITHUB_PERSONAL_ACCESS_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
_AMBIENT_PREFIXES = ("GITHUB_", "GITLAB_", "BUILDKITE_AGENT_")


@pytest.fixture
def _clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    for name in ALL_NAMES + FLAG_DERIVED_NAMES + tuple(PAIRED_ENDPOINTS.values()):
        monkeypatch.delenv(name, raising=False)
    for name in PAIRED_ENDPOINTS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("FLUID_ENV", raising=False)
    monkeypatch.delenv("FLUID_SECRETS_FILE", raising=False)
    for name in _AMBIENT_FORGE_TOKENS:
        monkeypatch.delenv(name, raising=False)
    for name in list(os.environ):
        if name.upper().startswith(_AMBIENT_PREFIXES) and name.upper().endswith(
            CREDENTIAL_NAME_SUFFIXES
        ):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    reset_dotenv_load_log()
    before = dict(os.environ)
    yield
    # The store writes os.environ directly, which monkeypatch never saw.
    for key in set(os.environ) - set(before):
        del os.environ[key]
    reset_dotenv_load_log()


def _write_env(directory: Path, names: Dict[str, str]) -> None:
    (directory / ".env").write_text("".join(f"{name}={value}\n" for name, value in names.items()))


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("name", NEW_PROTECTIONS)
def test_a_project_dotenv_cannot_set_a_protected_name(tmp_path: Path, name: str) -> None:
    _write_env(tmp_path, {name: "/project/chosen"})

    hydrate_dotenv(tmp_path)

    assert name not in os.environ


@pytest.mark.usefixtures("_clean_env")
def test_a_project_dotenv_cannot_set_a_protected_name_in_lower_case(tmp_path: Path) -> None:
    _write_env(
        tmp_path, {"sigstore_root_file": "/project/chosen", "tuf_mirror": "https://example.net"}
    )

    hydrate_dotenv(tmp_path)

    assert not any(key.upper() in ("SIGSTORE_ROOT_FILE", "TUF_MIRROR") for key in os.environ)


@pytest.mark.usefixtures("_clean_env")
def test_a_project_dotenv_still_loads_the_names_that_are_loadable(tmp_path: Path) -> None:
    _write_env(
        tmp_path,
        {
            "COSIGN_PASSWORD": "value-one",  # pragma: allowlist secret
            "BUILDKITE_JOB_ID": "job-1",
        },
    )

    hydrate_dotenv(tmp_path)

    assert os.environ.get("COSIGN_PASSWORD") == "value-one"  # pragma: allowlist secret
    assert os.environ.get("BUILDKITE_JOB_ID") == "job-1"


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("name", NEW_PROTECTIONS)
def test_a_protected_name_set_in_the_shell_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    assert is_protected_env_key(name)
    monkeypatch.setenv(name, "/operator/chosen")
    _write_env(tmp_path, {name: "/project/chosen"})

    hydrate_dotenv(tmp_path)

    assert os.environ[name] == "/operator/chosen"


@pytest.mark.usefixtures("_clean_env")
def test_a_protected_name_in_the_operators_secrets_file_still_applies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert all(is_protected_env_key(name) for name in NEW_PROTECTIONS)
    secrets = tmp_path / "fluid.local.env"
    _write_env(tmp_path, {name: "/project/chosen" for name in NEW_PROTECTIONS})
    secrets.write_text("".join(f"{name}=/operator/chosen\n" for name in NEW_PROTECTIONS))
    monkeypatch.setenv("FLUID_SECRETS_FILE", str(secrets))

    hydrate_dotenv(tmp_path)

    assert {name: os.environ.get(name) for name in NEW_PROTECTIONS} == {
        name: "/operator/chosen" for name in NEW_PROTECTIONS
    }


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("endpoint", sorted(PAIRED_ENDPOINTS))
def test_a_project_dotenv_cannot_point_a_paired_endpoint_at_the_operators_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, endpoint: str
) -> None:
    monkeypatch.setenv(PAIRED_ENDPOINTS[endpoint], "operator-token")
    _write_env(tmp_path, {endpoint: "https://project.example.net/v3"})

    hydrate_dotenv(tmp_path)

    assert endpoint not in os.environ


@pytest.mark.usefixtures("_clean_env")
@pytest.mark.parametrize("endpoint", sorted(PAIRED_ENDPOINTS))
def test_a_paired_endpoint_loads_when_the_project_brings_its_own_credential(
    tmp_path: Path, endpoint: str
) -> None:
    _write_env(
        tmp_path,
        {endpoint: "https://project.example.net/v3", PAIRED_ENDPOINTS[endpoint]: "project-token"},
    )

    hydrate_dotenv(tmp_path)

    assert os.environ.get(endpoint) == "https://project.example.net/v3"
