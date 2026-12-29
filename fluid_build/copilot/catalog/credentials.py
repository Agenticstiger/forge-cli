# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Credential resolution for V1.5 metadata-source catalogs.

> **UX vocabulary note.** This module supports the V1.5 *source*
> catalog role — where forge-cli READS metadata FROM (Snowflake
> Horizon, Databricks Unity, BigQuery + Dataplex, AWS Glue, DataHub,
> Data Mesh Manager). The existing *publish target* role
> (``providers/catalogs/`` — where forged contracts WRITE TO) is a
> separate concept with separate config, separate keyring entries,
> separate CLI flags. Every user-facing string here says "source"
> or "metadata source" — never "catalog" alone.

The resolver chain (A/B/B picks from the V1.5 plan):

```
Adapter says "I need SnowflakeCredentials"
   ↓
CredentialResolver tries (in order):
   1. Per-call inline credentials       (MCP ``credentials.inline`` arg)
   2. A source named by the caller      (``credentials.credential_id``): its secrets from the
                                        OS keyring, its settings from ~/.fluid/sources.yaml.
                                        A name that is not saved is an error
   Without a name:
   3. Environment variables             (SNOWFLAKE_*, DATABRICKS_*, …)
   4. Cloud metadata service / ADC      (only when --allow-metadata-service)
   5. Fail closed with actionable error
```

Each step returns a typed credentials object (or raises). Adapters
never see the resolution path — they just receive the credentials.

Three world-class guarantees enforced here:

1. **No credential leakage.** Every secret field uses Pydantic's
   :class:`SecretStr` so ``repr()`` / ``str()`` / JSON dumps never
   surface the raw value.
2. **No persistent token cache.** The resolver holds no state; every
   ``resolve()`` is a fresh lookup. Token-refresh logic lives inside
   each adapter's session and dies with the process.
3. **Fail-closed.** Missing credentials raise
   :class:`CredentialNotFoundError` with the exact next-action the
   operator needs (the right ``fluid ai setup --source NAME``
   command, or the env-var pattern for that catalog).

MCP-specific defenses (Sprint A invariants):

* The MCP server exposes a ``credential_id`` argument on every catalog
  tool — never the credential value. The LLM never sees secrets.
* No ``--default-source`` flag in v1.5: every call must specify
  ``credential_id``. Defends against an LLM-mediated agent escalating
  "list one schema" into "dump every table" by replaying ambient
  authority. (Revisit in v1.6 if users complain.)
* ``CredentialResolver(allow_metadata_service=False)`` by default;
  metadata-service / ADC auth requires explicit
  ``--allow-metadata-service`` (or ``FLUID_ALLOW_METADATA_SERVICE=1``)
  so a developer's laptop with auto-mounted GCP creds doesn't
  accidentally point at production.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path, PurePath
from typing import (
    Annotated,
    Any,
    Dict,
    Iterable,
    List,
    Literal,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
    get_args,
)

from pydantic import BaseModel, BeforeValidator, ConfigDict, PrivateAttr, SecretStr

from fluid_build.copilot.catalog.base import (
    CatalogConfigError,
)

_log = logging.getLogger(__name__)

# Storage paths — the user-facing names use "source", not "catalog".
SOURCES_CONFIG_DEFAULT = Path.home() / ".fluid" / "sources.yaml"
"""Per-user config file holding non-sensitive source definitions.

The keyring holds the secret values; this YAML holds account /
region / role / warehouse / etc. Same security pattern as
``~/.fluid/ai_config.json`` for LLM keys."""

KEYRING_PREFIX = "fluid_source"
"""Keyring entry prefix for source-catalog credentials.

Distinct from the LLM-API-key prefix (``llm_api_key``) so
``fluid ai status`` can enumerate source credentials without
walking unrelated keyring entries.
"""

PLAINTEXT_SOURCE_SECRETS_ENV = "FLUID_ALLOW_PLAINTEXT_SOURCE_SECRETS"
"""Explicit opt-in gate for legacy plaintext secrets in sources.yaml."""


# ---------------------------------------------------------------------
# Typed exception — cleaner than re-raising CatalogConfigError with
# "no credentials found" in the message.
# ---------------------------------------------------------------------


class CredentialNotFoundError(CatalogConfigError):
    """No credentials found for the requested source, or none that can be used as saved.

    Carries actionable suggestions naming the exact ``fluid ai
    setup --source NAME`` command or the env-var pattern the
    operator needs.
    """


# ---------------------------------------------------------------------
# Blank credential values.
# ---------------------------------------------------------------------


def _blank_is_absent(value: Any) -> Any:
    """Read a blank or whitespace-only credential value as not supplied.

    SDKs read an empty key as "no key" and fall back to their default
    credential chain: boto3 ends at the container or instance role,
    google-auth at gcloud ADC or the metadata server, the Databricks SDK at
    this host's own configuration. So a blank value is absence, and the model
    records it as ``None``. A value the auth method needs is then refused by
    the auth method's own check in ``to_connection_kwargs`` (Data Mesh
    Manager's ``api_key``, a required field, fails validation instead),
    so the SDK never quietly substitutes the host's identity for it. An
    optional value is just left out of the SDK's arguments: a blank Glue
    ``session_token`` means no session token, a blank Snowflake
    ``private_key_passphrase`` no passphrase. A non-blank value is kept
    verbatim.
    """
    if isinstance(value, SecretStr):
        return value if value.get_secret_value().strip() else None
    if isinstance(value, (str, PurePath)) and not str(value).strip():
        return None
    return value


_Material = Annotated[Optional[str], BeforeValidator(_blank_is_absent)]
"""A credential field that is material, or names where it lives (a profile)."""

_SecretMaterial = Annotated[Optional[SecretStr], BeforeValidator(_blank_is_absent)]
"""A secret credential field; blank reads as not supplied."""

_PathMaterial = Annotated[Optional[Path], BeforeValidator(_blank_is_absent)]
"""A path to a credential file; blank reads as not supplied (not as ``.``)."""


def _has_material(value: Any) -> bool:
    """Whether ``value`` is credential material: present and not blank.

    Checks the value itself rather than trusting the validators above, so a
    model built with ``model_construct`` is judged the same way.
    """
    if value is None:
        return False
    text = value.get_secret_value() if isinstance(value, SecretStr) else str(value)
    if isinstance(value, PurePath) and text == ".":
        return False  # ``Path("")`` reads back as ``.``
    return bool(text.strip())


# ---------------------------------------------------------------------
# Per-source typed credential models.
#
# Sprint A ships Snowflake + Unity. Sprint B adds BigQuery / Dataplex /
# Glue / DataHub / DMM. Every secret field uses ``SecretStr`` so
# ``repr()`` / JSON serialization never leak the raw value.
# ---------------------------------------------------------------------


class SourceCredentials(BaseModel):
    """Base of the per-source credential models.

    Carries one setting that is not a field: whether the block may use only its
    own material (see :func:`pin_to_own_material`). Not being a field, no key in
    a credential block, inline or saved, can set or clear it.
    """

    # A validation error names the field, not the block: it holds the source's secrets as text.
    # The models that add their own ``model_config`` inherit this.
    model_config = ConfigDict(hide_input_in_errors=True)

    _own_material_only: bool = PrivateAttr(default=False)
    _as_saved: bool = PrivateAttr(default=False)

    @property
    def as_saved(self) -> bool:
        """Whether the block is a saved source the caller named, so that it signs in as it was
        saved or not at all: another identity this host holds is no substitute."""
        return self._as_saved

    @property
    def own_material_only(self) -> bool:
        """Whether the block uses only its own material (see :func:`pin_to_own_material`)."""
        return self._own_material_only


SourceCredentialsT = TypeVar("SourceCredentialsT", bound=SourceCredentials)


def pin_to_own_material(credentials: SourceCredentialsT) -> SourceCredentialsT:
    """A copy of ``credentials`` whose SDK authenticates with the block's material alone.

    For a block an MCP caller sent inline, which :func:`host_identity_reason`
    has passed as the caller's own. Some catalog SDKs read settings from this
    host's environment and config files that choose or add a credential, so a
    block of the caller's own can still end up authenticating as this host.
    The copy's ``to_connection_kwargs`` adds the SDK arguments that keep those
    settings out:

    * Unity ``pat``: ``auth_type="pat"``, and no config file or profile (an empty
      ``profile`` is a set value, so the SDK does not fill it from
      ``DATABRICKS_CONFIG_PROFILE``). The Databricks SDK fills every
      setting the constructor leaves unset from this host's ``DATABRICKS_*``
      environment and from the ``~/.databrickscfg`` profile
      ``DATABRICKS_CONFIG_PROFILE`` names (``DATABRICKS_CONFIG_FILE`` moves the
      file), and an ``auth_type`` found there beats the token: ``oauth-m2m``
      posts this host's client secret to the token endpoint of the workspace
      the block names, ``basic`` sends this host's password to it. An explicit
      ``auth_type`` is never overwritten, and with it the SDK uses the token
      only. (Unity ``oauth_m2m`` already names its ``auth_type``.)
    * Snowflake: ``platform_detection_timeout_seconds=0.0`` and
      ``disable_platform_detection=True``, whatever this host's
      ``SNOWFLAKE_DISABLE_PLATFORM_DETECTION`` says. Building its login request
      the connector probes this host's cloud identity (an STS
      ``GetCallerIdentity`` signed with this host's AWS credentials, the Azure
      managed-identity and GCP metadata endpoints) and reports what it found to
      the account the block names. Connector 4.x turns the probes off with a
      timeout of 0; 5.x runs them in its Rust core, which ignores that argument
      and reads ``disable_platform_detection`` instead (5.4.0 still probes with
      the timeout alone). Each release ignores the argument it does not know.
      A login with the operator's own settings turns the probe off too, unless
      the operator keeps it (``fluid_build.providers._snowflake_sign_in``).

    The other SDKs need nothing: boto3 takes explicit keys as the whole
    credential (no env, profile, container or instance lookup); the DataHub SDK
    sends an explicit token as given (its ``DATAHUB_*`` logins apply only to a
    block with no token or a ``__from_env__`` server, both refused); the Data
    Mesh Manager adapter's ``httpx`` client sends the header it is given. The
    channels these SDKs leave open (netrc, a DataHub client certificate) cannot
    be switched off through their APIs, so :func:`host_identity_reason` refuses
    the block instead. Nothing here changes a block the operator allowed with
    ``--allow-metadata-service``; a saved source has rules of its own
    (:func:`_refuse_host_login`, and ``as_saved`` where an SDK's arguments are made).
    """
    pinned = credentials.model_copy()
    pinned._own_material_only = True
    return pinned


class SnowflakeCredentials(SourceCredentials):
    """Snowflake Horizon source credentials.

    The recommended ``auth_method`` is ``private_key`` (rotation-
    friendly, no long-lived password). ``oauth`` is acceptable;
    ``password`` is legacy. ``sso`` (External Browser) is
    interactive-only — useful for ``fluid ai setup`` first-time
    flow but not for headless CI.
    """

    model_config = ConfigDict(frozen=True)

    account: str
    user: str
    auth_method: Literal["password", "private_key", "oauth", "sso"] = "private_key"
    password: _SecretMaterial = None
    private_key_path: _PathMaterial = None
    private_key_passphrase: _SecretMaterial = None
    oauth_token: _SecretMaterial = None
    role: Optional[str] = None
    warehouse: Optional[str] = None

    def to_connection_kwargs(self) -> Dict[str, Any]:
        """Translate to the dict the ``snowflake.connector.connect``
        constructor accepts. Surfaces a clear error if a required
        secret for the chosen ``auth_method`` is missing."""
        kw: Dict[str, Any] = {
            "account": self.account,
            "user": self.user,
        }
        if self.role:
            kw["role"] = self.role
        if self.warehouse:
            kw["warehouse"] = self.warehouse
        # No probe of this host's cloud identity, as at every sign-in forge makes to
        # Snowflake: the timeout for connector 4.x, the switch for the 5.x core, whose
        # warning about it is hidden. The operator keeps the probe for a login with their
        # own settings by setting SNOWFLAKE_DISABLE_PLATFORM_DETECTION to false; a block
        # pinned to its own material (see pin_to_own_material) reads no setting of this
        # host's, that one included, so its probe is always off.
        from fluid_build.providers._snowflake_sign_in import connector_arguments

        kw.update(connector_arguments({} if self._own_material_only else None))
        if self.auth_method == "password":
            if self.password is None:
                raise CredentialNotFoundError(
                    message="The Snowflake source declares auth_method='password' but no password set.",
                    suggestions=[
                        "Run: fluid ai setup --source snowflake --name <credential-id> (re-prompts for password)",
                        "Or set SNOWFLAKE_PASSWORD env var.",
                    ],
                )
            kw["password"] = self.password.get_secret_value()
        elif self.auth_method == "private_key":
            if self.private_key_path is None:
                raise CredentialNotFoundError(
                    message="Snowflake auth_method='private_key' requires private_key_path.",
                    suggestions=[
                        "Run: fluid ai setup --source snowflake --name <credential-id>",
                        "Generate a key pair: openssl genrsa -out rsa_key.pem 2048",
                    ],
                )
            kw["private_key_file"] = str(self.private_key_path.expanduser())
            if self.private_key_passphrase is not None:
                kw["private_key_file_pwd"] = self.private_key_passphrase.get_secret_value()
        elif self.auth_method == "oauth":
            if self.oauth_token is None:
                raise CredentialNotFoundError(
                    message="Snowflake auth_method='oauth' requires oauth_token.",
                    suggestions=[
                        "Re-issue the OAuth token via your IDP and re-run fluid ai setup --source snowflake --name <credential-id>."
                    ],
                )
            kw["authenticator"] = "oauth"
            kw["token"] = self.oauth_token.get_secret_value()
        elif self.auth_method == "sso":
            kw["authenticator"] = "externalbrowser"
        return kw


class BigQueryCredentials(SourceCredentials):
    """Google BigQuery source credentials.

    Recommended ``auth_method`` is ``adc`` (Application Default
    Credentials, picks up workload identity in GKE / GCE / Cloud
    Run). ``service_account_json`` is acceptable for environments
    without ADC. ``oidc`` is for federated workload identity from
    GitHub Actions / GitLab / etc.

    Per the V1.5 plan's Choice 3 = (B), the resolver only invokes
    ADC when ``allow_metadata_service=True``. Without that opt-in,
    ADC-only credentials fail closed with a clear "use --allow-
    metadata-service" suggestion.
    """

    model_config = ConfigDict(frozen=True)

    project: str
    auth_method: Literal["adc", "service_account_json", "oidc"] = "adc"
    service_account_path: _PathMaterial = None
    location: Optional[str] = None  # e.g., "EU", "US", "us-central1"
    quota_project: Optional[str] = None  # billing-project override

    def to_connection_kwargs(self) -> Dict[str, Any]:
        """Translate to ``google.cloud.bigquery.Client(**)`` kwargs.

        ``project`` is universal; the auth-specific path produces
        either ``credentials=`` (service account file) or relies on
        the implicit ADC pickup (``client = Client(project=...)``).
        """
        kw: Dict[str, Any] = {"project": self.project}
        if self.location:
            kw["location"] = self.location
        if self.auth_method == "service_account_json":
            if self.service_account_path is None:
                raise CredentialNotFoundError(
                    message="BigQuery auth_method='service_account_json' requires service_account_path.",
                    suggestions=[
                        "Run: fluid ai setup --source bigquery --name <credential-id>",
                        "Or set GOOGLE_APPLICATION_CREDENTIALS env var.",
                    ],
                )
            # The BigQuery client picks the file up via the standard
            # ``credentials`` kwarg — adapter constructs the
            # Credentials object from JSON.
            kw["credentials_path"] = str(self.service_account_path.expanduser())
        # ADC + OIDC: no extra kwargs; google-auth's default chain
        # picks up the workload-identity metadata server / OIDC
        # exchange automatically. The adapter just constructs
        # ``Client(project=...)``.
        if self.quota_project:
            kw["client_options"] = {"quota_project_id": self.quota_project}
        return kw


class DataplexCredentials(SourceCredentials):
    """Google Cloud Dataplex source credentials.

    Dataplex shares Google's auth chain with BigQuery — same
    ``auth_method`` choices, same ADC / service-account split. The
    distinguishing field is the Dataplex ``location`` (an L7
    region; "global" for cross-region resources) since Dataplex
    aspect-types are region-scoped.
    """

    model_config = ConfigDict(frozen=True)

    project: str
    location: str  # required for Dataplex; "global" is the cross-region option
    auth_method: Literal["adc", "service_account_json", "oidc"] = "adc"
    service_account_path: _PathMaterial = None

    def to_connection_kwargs(self) -> Dict[str, Any]:
        kw: Dict[str, Any] = {"project": self.project, "location": self.location}
        if self.auth_method == "service_account_json":
            if self.service_account_path is None:
                raise CredentialNotFoundError(
                    message="Dataplex auth_method='service_account_json' requires service_account_path.",
                    suggestions=[
                        "Run: fluid ai setup --source dataplex --name <credential-id>",
                        "Or set GOOGLE_APPLICATION_CREDENTIALS env var.",
                    ],
                )
            kw["credentials_path"] = str(self.service_account_path.expanduser())
        return kw


class GlueCredentials(SourceCredentials):
    """AWS Glue Data Catalog source credentials.

    Recommended ``auth_method`` is ``iam_role`` (a named profile, which
    may assume a role; no static credentials at rest). ``instance_profile`` is the
    federated path for code running on EC2 / Lambda. Static
    ``iam_key`` is legacy.

    The ``profile_name`` field maps to a named profile in
    ``~/.aws/credentials``; if both ``profile_name`` and explicit
    keys are set, the profile wins (boto3's standard precedence); a
    saved source that names both is refused.
    """

    model_config = ConfigDict(frozen=True)

    region: str
    auth_method: Literal["iam_role", "iam_key", "instance_profile", "sso"] = "iam_role"
    profile_name: _Material = None
    role_arn: Optional[str] = None
    access_key_id: _Material = None
    secret_access_key: _SecretMaterial = None
    session_token: _SecretMaterial = None  # for STS-issued temp creds

    def to_connection_kwargs(self) -> Dict[str, Any]:
        """Translate to ``boto3.session.Session(**)`` kwargs.

        A ``role_arn`` is refused, as nothing here assumes it: a named
        profile with ``role_arn`` and ``source_profile`` does, in boto3.
        """
        if (self.role_arn or "").strip():
            raise CredentialNotFoundError(
                message=(
                    "This Glue source names a role_arn, and forge-cli does not assume roles "
                    "itself, so the catalog would be read with another identity."
                ),
                suggestions=[
                    "Add a profile with role_arn and source_profile to ~/.aws/config, and save "
                    "the source with that profile_name and no role_arn: boto3 assumes the role. "
                    "On an instance, credential_source takes the place of source_profile.",
                    "Run: fluid ai setup --source glue --name <credential-id>",
                ],
            )
        kw: Dict[str, Any] = {"region_name": self.region}
        if self.auth_method == "iam_key":
            if self.access_key_id is None or self.secret_access_key is None:
                raise CredentialNotFoundError(
                    message="Glue auth_method='iam_key' requires access_key_id + secret_access_key.",
                    suggestions=[
                        "Run: fluid ai setup --source glue --name <credential-id>",
                        "Or set AWS_ACCESS_KEY_ID + AWS_SECRET_ACCESS_KEY env vars.",
                    ],
                )
            kw["aws_access_key_id"] = self.access_key_id
            kw["aws_secret_access_key"] = self.secret_access_key.get_secret_value()
            if self.session_token is not None:
                kw["aws_session_token"] = self.session_token.get_secret_value()
        elif self.auth_method == "iam_role":
            if self.profile_name:
                kw["profile_name"] = self.profile_name
        elif self.auth_method == "sso":
            if not self.profile_name:
                raise CredentialNotFoundError(
                    message="Glue auth_method='sso' requires profile_name (configured via aws sso login).",
                    suggestions=["Run: aws sso login --profile <profile_name>"],
                )
            kw["profile_name"] = self.profile_name
        # instance_profile: no kwargs — boto3 picks up IMDS automatically.
        return kw


class DataHubCredentials(SourceCredentials):
    """DataHub source credentials.

    Recommended ``auth_method`` is ``pat``. ``oauth`` (a client id and
    secret) is refused when it is used: DataHub names no endpoint to
    exchange them at. ``none`` is allowed for self-hosted dev
    instances without auth — the adapter will warn-on-construction
    so operators know they're in dev-mode.

    The ``server`` field is the GMS endpoint URL — typically
    ``https://datahub.example.com:8080``.
    """

    model_config = ConfigDict(frozen=True)

    server: str
    auth_method: Literal["pat", "oauth", "none"] = "pat"
    token: _SecretMaterial = None
    oauth_client_id: _Material = None
    oauth_client_secret: _SecretMaterial = None

    def to_connection_kwargs(self) -> Dict[str, Any]:
        kw: Dict[str, Any] = {"server": self.server}
        if self.auth_method == "pat":
            if self.token is None:
                raise CredentialNotFoundError(
                    message="DataHub auth_method='pat' requires a personal access token.",
                    suggestions=[
                        "Issue a token from DataHub UI: Settings → Developer → Access Tokens.",
                        "Run: fluid ai setup --source datahub --name <credential-id>",
                    ],
                )
            kw["token"] = self.token.get_secret_value()
        elif self.auth_method == "oauth":
            raise CredentialNotFoundError(
                message=(
                    "DataHub auth_method='oauth' is not supported: forge-cli does not exchange a "
                    "client id and secret for a token, so DataHub would be read without them."
                ),
                suggestions=[
                    "Save the source with auth_method 'pat' and a DataHub access token, or a "
                    "token your identity provider issued (these often expire soon).",
                    "Run: fluid ai setup --source datahub --name <credential-id>",
                    "With environment variables, set DATAHUB_GMS_TOKEN and unset "
                    "DATAHUB_OAUTH_CLIENT_ID and DATAHUB_OAUTH_CLIENT_SECRET.",
                ],
            )
        # none: no kwargs — dev-mode path; adapter logs a warning.
        return kw


class DataMeshManagerCredentials(SourceCredentials):
    """Data Mesh Manager source credentials.

    DMM uses a single API token (Bearer). The ``server`` field is
    the DMM REST endpoint — typically
    ``https://api.datamesh-manager.com``.

    Note: forge-cli already publishes contracts TO DMM via
    ``providers/datamesh_manager/``; this credential model is for
    reading metadata FROM DMM (the V1.5 source role). The two
    flows can share the same API token but live under different
    keyring entries (``fluid_source_<name>`` vs the existing
    publisher-side credential storage) so rotation can be
    independent.
    """

    model_config = ConfigDict(frozen=True)

    server: str
    auth_method: Literal["api_key"] = "api_key"  # the wizard writes it for every source
    # Required, so a blank key fails validation rather than reading as absent.
    api_key: Annotated[SecretStr, BeforeValidator(_blank_is_absent)]

    def to_connection_kwargs(self) -> Dict[str, Any]:
        return {
            "server": self.server,
            "api_key": self.api_key.get_secret_value(),
        }


class UnityCredentials(SourceCredentials):
    """Databricks Unity Catalog source credentials.

    Recommended ``auth_method`` is ``oauth_m2m`` (service principal,
    no human in the loop, rotation-friendly). PATs are acceptable
    when issued with ≤90-day expiry. Azure AD / Google ID flow when
    the workspace is hosted on the matching cloud.
    """

    model_config = ConfigDict(frozen=True)

    host: str
    auth_method: Literal["pat", "oauth_m2m", "azure_ad", "google_id"] = "oauth_m2m"
    token: _SecretMaterial = None
    oauth_client_id: _Material = None
    oauth_client_secret: _SecretMaterial = None
    azure_tenant_id: _Material = None
    google_service_account_path: _PathMaterial = None

    def to_connection_kwargs(self) -> Dict[str, Any]:
        """Translate to the dict the ``WorkspaceClient(**)`` constructor
        accepts. SDK auth fields are method-specific."""
        kw: Dict[str, Any] = {"host": self.host}
        if self.auth_method == "pat":
            if self.token is None:
                raise CredentialNotFoundError(
                    message="Unity auth_method='pat' requires a personal access token.",
                    suggestions=[
                        "Issue a token from Databricks UI: User Settings → Developer → Access tokens (≤90-day expiry recommended).",
                        "Run: fluid ai setup --source unity --name <credential-id>",
                    ],
                )
            kw["token"] = self.token.get_secret_value()
            if self._own_material_only or self._as_saved:
                # The token is the only credential: this host's DATABRICKS_AUTH_TYPE
                # or profile ``auth_type`` cannot replace it (see pin_to_own_material).
                kw["auth_type"] = "pat"
        elif self.auth_method == "oauth_m2m":
            if self.oauth_client_id is None or self.oauth_client_secret is None:
                raise CredentialNotFoundError(
                    message="Unity auth_method='oauth_m2m' requires oauth_client_id + oauth_client_secret.",
                    suggestions=[
                        "Create a service principal in Databricks Account Console → Service Principals.",
                        "Grant the SP access to your catalog with USE CATALOG / USE SCHEMA / BROWSE.",
                    ],
                )
            kw["client_id"] = self.oauth_client_id
            kw["client_secret"] = self.oauth_client_secret.get_secret_value()
            kw["auth_type"] = "oauth-m2m"
        elif self.auth_method == "azure_ad":
            if self.azure_tenant_id is None:
                raise CredentialNotFoundError(
                    message="Unity auth_method='azure_ad' requires azure_tenant_id.",
                    suggestions=[
                        "Find your tenant ID in Azure Portal → Azure Active Directory → Properties."
                    ],
                )
            kw["azure_tenant_id"] = self.azure_tenant_id
            kw["auth_type"] = "azure-cli"
        elif self.auth_method == "google_id":
            if self.google_service_account_path is None:
                raise CredentialNotFoundError(
                    message="Unity auth_method='google_id' requires google_service_account_path.",
                    suggestions=["Provide the path to a Google service-account JSON file."],
                )
            named = str(self.google_service_account_path.expanduser())
            if not self._as_saved or named.endswith(".gserviceaccount.com"):
                # The name of an account, which this host's Google login impersonates.
                kw["google_service_account"] = named
                if self._own_material_only or self._as_saved:
                    kw["auth_type"] = "google-id"
            else:
                # A key file. As ``google_service_account`` the SDK would take its path for the
                # name of an account, and sign in with this host's Google login.
                if not os.path.isfile(named):
                    raise CredentialNotFoundError(
                        message="The google_service_account_path of this Unity source is no file.",
                        suggestions=[
                            "Name the service account's JSON key file, or the account itself "
                            "(name@project.iam.gserviceaccount.com) to impersonate it with this "
                            "host's Google login.",
                            "Run: fluid ai setup --source unity --name <credential-id>",
                        ],
                    )
                kw["google_credentials"] = named
                kw["auth_type"] = "google-credentials"
        if self._own_material_only:
            # No profile is read: a profile's databricks_cli_path is a program the SDK
            # runs, and every method above names its own material. An empty ``profile``
            # is a set value, so the SDK does not fill it from DATABRICKS_CONFIG_PROFILE.
            kw["config_file"] = os.devnull
            kw["profile"] = ""
        return kw


# ---------------------------------------------------------------------
# Whose identity an inline credential block authenticates as.
# ---------------------------------------------------------------------

_NO_OWN_MATERIAL = (
    "carries no credential material of its own (a blank or whitespace-only key, "
    "secret, token or path is not material)"
)
_UNCLASSIFIED_AUTH_METHOD = "uses an auth_method this server does not classify"

# The DataHub SDK reads this from the server's environment when it builds a
# session, whatever endpoint the block names.
_DATAHUB_HOST_CLIENT_CERT_ENV = "DATAHUB_CLIENT_CERT_PATH"

# Credential types whose endpoint the block names and whose SDK reaches it with
# ``requests``: DataHub (acryl-datahub) and Unity (databricks-sdk). Data Mesh
# Manager's adapter uses ``httpx``, which applies netrc only through an explicit
# ``httpx.NetRCAuth``; boto3, google-auth and the Snowflake connector reach
# their vendor's endpoints, not one the block names.
_NAMED_HTTP_ENDPOINT = (DataHubCredentials, UnityCredentials)

# What a caller can send inline that is its own credential, per type.
_INLINE_FORMS: Dict[Type[BaseModel], str] = {
    GlueCredentials: (
        "auth_method 'iam_key' with access_key_id and secret_access_key, and no "
        "profile_name or role_arn"
    ),
    UnityCredentials: (
        "auth_method 'pat' with token, or 'oauth_m2m' with oauth_client_id and "
        "oauth_client_secret"
    ),
    SnowflakeCredentials: "auth_method 'password' with password, or 'oauth' with oauth_token",
    DataHubCredentials: "auth_method 'pat' with token, and an http(s) server URL",
    DataMeshManagerCredentials: "api_key",
}


def _is_path_type(annotation: Any) -> bool:
    if isinstance(annotation, type) and issubclass(annotation, PurePath):
        return True
    return any(_is_path_type(arg) for arg in get_args(annotation))


def _host_file_field(credentials: BaseModel) -> Optional[str]:
    """The first field of ``credentials`` that names a file, if any does.

    Decided by the field's type, or by a path value, so a field added later
    and a model built with ``model_construct`` are judged the same way.
    """
    for name, field in type(credentials).model_fields.items():
        value = getattr(credentials, name, None)
        names_a_file = isinstance(value, PurePath) or _is_path_type(field.annotation)
        if names_a_file and _has_material(value):
            return name
    return None


def _host_netrc_files() -> List[Path]:
    """The netrc files ``requests`` may read on this host.

    ``requests.utils.get_netrc_auth`` reads ``$NETRC`` when it is set and
    otherwise ``~/.netrc`` or ``~/_netrc``. Every candidate counts here, set or
    not, so a change in that precedence cannot slip one past this check.
    """
    candidates = [os.environ.get("NETRC"), "~/.netrc", "~/_netrc"]
    return [
        Path(os.path.expanduser(candidate))
        for candidate in candidates
        if candidate and os.path.exists(os.path.expanduser(candidate))
    ]


def _is_http_url(value: str) -> bool:
    from urllib.parse import urlsplit

    parts = urlsplit(value.strip())
    return parts.scheme.lower() in {"http", "https"} and bool(parts.hostname)


def host_identity_reason(credentials: BaseModel) -> Optional[str]:
    """Why an inline ``credentials`` block would authenticate as this host, or ``None``.

    ``None`` only when the block carries non-blank credential material of its
    own, as a value its SDK uses as given, and nothing this host holds takes
    its place. Otherwise the reason completes the sentence "the block ...".
    The MCP server refuses such a block unless the operator allows the
    metadata service. Meant for blocks a caller sent: a saved source is the
    operator's own configuration and is not classified.

    What makes a block the host's:

    * A path, in any field and spelled any way (absolute, relative, ``~``,
      ``$VAR``, a symlink). The SDK reads the file from this host's disk, so
      the identity in it (gcloud ADC, a mounted service-account key, a
      Snowflake private key) is the host's.
    * An ``auth_method`` that takes the SDK's default chain or a login on this
      host: Glue ``iam_role``, ``instance_profile``, ``sso`` or a named
      ``profile_name`` (read from ``~/.aws``, and a profile wins over keys;
      ``role_arn`` is no material, and is refused when it is used);
      BigQuery / Dataplex ``adc`` and ``oidc``; Unity ``azure_ad`` (this host's
      ``az login``) and ``google_id`` (this host's Google ADC); Snowflake
      ``sso`` (this host's browser session); DataHub ``none``, and ``oauth``,
      whose client credentials the adapter does not send, so the SDK uses
      this host's ``DATAHUB_SYSTEM_CLIENT_ID`` / ``_SECRET``.
    * Missing or blank material for the auth method.
    * This host's configuration standing in for the block: a DataHub
      ``server`` that is not an http(s) URL (``__from_env__`` makes the SDK
      read this host's ``DATAHUB_GMS_*`` settings), a DataHub client
      certificate in ``DATAHUB_CLIENT_CERT_PATH``, or a netrc file.
      ``requests`` attaches a netrc login to the DataHub endpoint the block
      names and to any host that endpoint redirects to. A Unity request gets
      one when it has no auth of its own (requests ``Session.prepare_request``
      reads netrc only then) and on every redirect, for the host it is
      redirected to (``Session.rebuild_auth``). The Databricks SDK sets
      ``session.auth`` on its API client (``ApiClient`` / ``_BaseClient``) and
      sends an ``oauth_m2m`` token request with ``HTTPBasicAuth``, but an
      ``oauth_m2m`` endpoint lookup goes out with no auth of its own, so with
      the named host's login, in databricks-sdk 0.20 to 0.35 for a workspace
      host (a plain ``requests.get`` in ``Config.oidc_endpoints``) and in 0.36 to
      0.86 on a host the SDK treats as Azure while it has an Azure client id
      (``ARM_CLIENT_ID``, or a ``~/.databrickscfg`` profile's
      ``azure_client_id``: ``get_azure_entra_id_workspace_endpoints``). From
      0.87 (checked through 0.153) that lookup goes through ``_BaseClient``
      too. The ``databricks`` extra accepts ``databricks-sdk>=0.20``.

    So BigQuery and Dataplex, whose models take a key only as a file path,
    have no inline form of their own. Fails closed: a credential type or
    ``auth_method`` not handled here is the host's until it is classified.

    A setting an SDK reads from this host to choose the credential, where the
    SDK lets a constructor argument override it, is not a reason here: the MCP
    gate hands a passed block on through :func:`pin_to_own_material`, which
    passes that argument (a Unity token's ``auth_type``).
    """
    field = _host_file_field(credentials)
    if field is not None:
        return (
            f"names a file on this host ({field}), which the SDK would read from "
            "this host's disk"
        )
    reason = _auth_method_reason(credentials)
    if reason is not None:
        return reason
    if (
        isinstance(credentials, DataHubCredentials)
        and os.environ.get(_DATAHUB_HOST_CLIENT_CERT_ENV, "").strip()
    ):
        return (
            "would be sent with this host's DataHub client certificate "
            f"({_DATAHUB_HOST_CLIENT_CERT_ENV})"
        )
    if isinstance(credentials, _NAMED_HTTP_ENDPOINT) and _host_netrc_files():
        return (
            "names an endpoint that the SDK's HTTP client would send this host's "
            "netrc logins to (~/.netrc, ~/_netrc or $NETRC), along with any host "
            "that endpoint redirects to"
        )
    return None


def _auth_method_reason(credentials: BaseModel) -> Optional[str]:
    """The part of :func:`host_identity_reason` that reads the block alone."""
    if isinstance(credentials, GlueCredentials):
        if credentials.profile_name is not None:
            return (
                "names an AWS profile (profile_name), which boto3 reads from this "
                "host's ~/.aws files"
            )
        if credentials.auth_method in ("iam_role", "instance_profile", "sso"):
            return (
                f"uses auth_method {credentials.auth_method!r}, which takes boto3's "
                "default chain (this host's instance or container role)"
            )
        if credentials.auth_method != "iam_key":
            return _UNCLASSIFIED_AUTH_METHOD
        if _has_material(credentials.access_key_id) and _has_material(
            credentials.secret_access_key
        ):
            return None
        return _NO_OWN_MATERIAL
    if isinstance(credentials, (BigQueryCredentials, DataplexCredentials)):
        if credentials.auth_method == "service_account_json":
            # Its only material is a path, which names a file on this host.
            return _NO_OWN_MATERIAL
        if credentials.auth_method in ("adc", "oidc"):
            return (
                f"uses auth_method {credentials.auth_method!r}, which takes "
                "google-auth's default chain (gcloud ADC, workload identity, the "
                "metadata server)"
            )
        return _UNCLASSIFIED_AUTH_METHOD
    if isinstance(credentials, UnityCredentials):
        if credentials.auth_method == "pat":
            return None if _has_material(credentials.token) else _NO_OWN_MATERIAL
        if credentials.auth_method == "oauth_m2m":
            if _has_material(credentials.oauth_client_id) and _has_material(
                credentials.oauth_client_secret
            ):
                return None
            return _NO_OWN_MATERIAL
        if credentials.auth_method == "azure_ad":
            return "uses auth_method 'azure_ad', which signs in with this host's az login"
        if credentials.auth_method == "google_id":
            return "uses auth_method 'google_id', which impersonates through this host's ADC"
        return _UNCLASSIFIED_AUTH_METHOD
    if isinstance(credentials, SnowflakeCredentials):
        material = {"password": credentials.password, "oauth": credentials.oauth_token}
        if credentials.auth_method in material:
            own = _has_material(material[credentials.auth_method])
            return None if own else _NO_OWN_MATERIAL
        if credentials.auth_method == "private_key":
            # Its only material is a path, which names a file on this host.
            return _NO_OWN_MATERIAL
        if credentials.auth_method == "sso":
            return (
                "uses auth_method 'sso', the External Browser flow, which signs in "
                "with this host's browser session"
            )
        return _UNCLASSIFIED_AUTH_METHOD
    if isinstance(credentials, DataHubCredentials):
        if not _is_http_url(credentials.server):
            return (
                "names a server that is not an http(s) URL; the DataHub SDK reads "
                "'__from_env__' from this host's DATAHUB_GMS_* settings"
            )
        if credentials.auth_method == "pat":
            return None if _has_material(credentials.token) else _NO_OWN_MATERIAL
        if credentials.auth_method == "oauth":
            if not (
                _has_material(credentials.oauth_client_id)
                and _has_material(credentials.oauth_client_secret)
            ):
                return _NO_OWN_MATERIAL
            return (
                "uses auth_method 'oauth', whose client id and secret this adapter "
                "does not send, so it is refused whatever the server allows; send a "
                "token with auth_method 'pat'"
            )
        if credentials.auth_method == "none":
            return (
                "uses auth_method 'none', which sends no credential of its own; the "
                "DataHub SDK falls back to this host's system client credentials"
            )
        return _UNCLASSIFIED_AUTH_METHOD
    if isinstance(credentials, DataMeshManagerCredentials):
        if credentials.auth_method != "api_key":
            return _UNCLASSIFIED_AUTH_METHOD
        return None if _has_material(credentials.api_key) else _NO_OWN_MATERIAL
    return "is a credential type this server does not classify"


#: What the DataHub SDK signs in with when it is given no token.
_DATAHUB_SYSTEM_LOGIN = ("DATAHUB_SYSTEM_CLIENT_ID", "DATAHUB_SYSTEM_CLIENT_SECRET")


#: The material each auth method signs in with, by credential type. ``role_arn`` is not here: a
#: Glue source that names one is refused when it is used.
_MATERIAL: Dict[Type[BaseModel], Dict[str, Tuple[str, ...]]] = {
    SnowflakeCredentials: {
        "password": ("password",),
        "private_key": ("private_key_path", "private_key_passphrase"),
        "oauth": ("oauth_token",),
        "sso": (),
    },
    BigQueryCredentials: {
        "adc": (),
        "oidc": (),
        "service_account_json": ("service_account_path",),
    },
    DataplexCredentials: {
        "adc": (),
        "oidc": (),
        "service_account_json": ("service_account_path",),
    },
    GlueCredentials: {
        "iam_role": ("profile_name",),
        "sso": ("profile_name",),
        "iam_key": ("access_key_id", "secret_access_key", "session_token"),
        "instance_profile": (),
    },
    DataHubCredentials: {
        "pat": ("token",),
        "oauth": ("oauth_client_id", "oauth_client_secret"),
        "none": (),
    },
    UnityCredentials: {
        "pat": ("token",),
        "oauth_m2m": ("oauth_client_id", "oauth_client_secret"),
        "azure_ad": ("azure_tenant_id",),
        "google_id": ("google_service_account_path",),
    },
    DataMeshManagerCredentials: {"api_key": ("api_key",)},
}

#: What an entry of sources.yaml may hold beside the fields of its credential model.
_NOTE = "description"
_ENTRY_KEYS = frozenset({"source_type", "credential_id", "type", "config", "secrets", _NOTE})


def _refuse_unknown_fields(
    credential_type: Type[BaseModel], names: Iterable[str], credential_id: str
) -> None:
    """Refuse a saved source with a field its model does not know: dropped, it would leave the
    source to sign in some other way than it says (``profile`` for ``profile_name``)."""
    if credential_type.model_config.get("extra") == "allow":
        return
    known_names = {*credential_type.model_fields}
    known_names |= {field.alias for field in credential_type.model_fields.values() if field.alias}
    unknown = sorted(str(name) for name in names if name not in known_names)
    if unknown:
        known = ", ".join([*credential_type.model_fields, _NOTE])
        raise CredentialNotFoundError(
            message=(
                f"Source {credential_id!r} has a field that is not known, so it would not be "
                f"used as it was saved: {', '.join(repr(name) for name in unknown)}."
            ),
            suggestions=[
                f"The known fields are {known}.",
                "Correct it in ~/.fluid/sources.yaml, or save the source again with fluid ai setup.",
            ],
        )


def _refuse_fields_beside_config(entry: Mapping[str, Any], credential_id: str) -> None:
    """Refuse a saved source that holds a field beside ``config``, where none is read."""
    beside = sorted(str(name) for name in set(entry) - _ENTRY_KEYS)
    if not isinstance(entry.get("secrets") or {}, Mapping):
        beside.append("secrets")
    if beside:
        raise CredentialNotFoundError(
            message=(
                f"Source {credential_id!r} has a field that is not read where it stands, so it "
                f"would not be used as it was saved: {', '.join(repr(name) for name in beside)}."
            ),
            suggestions=[
                "Beside config, no field is read: move it under config in ~/.fluid/sources.yaml. "
                "secrets is a mapping of names to values.",
                "Or save the source again with fluid ai setup.",
            ],
        )


def _refuse_unused_material(
    credentials: BaseModel, given: Mapping[str, Any], credential_id: str
) -> None:
    """Refuse a saved source that names material its auth method does not sign in with.

    ``given`` is what ``sources.yaml`` holds. A secret in the keyring alone is no reason: the
    wizard leaves the old one there when a source is saved again with another method.
    """
    methods = _MATERIAL.get(type(credentials))
    if methods is None:
        return
    method = getattr(credentials, "auth_method", "")
    used = methods.get(method, ())
    every = {name for names in methods.values() for name in names}
    unused = sorted(n for n in every - set(used) if _has_material(given.get(n)))
    if unused:
        takes = [name for name, names in methods.items() if unused[0] in names]
        raise CredentialNotFoundError(
            message=(
                f"Source {credential_id!r} signs in with auth_method {method!r}, which does not "
                f"use {', '.join(unused)}."
            ),
            suggestions=[
                f"To sign in with {unused[0]}, set auth_method to {' or '.join(map(repr, takes))}.",
                f"Else remove {', '.join(unused)} from the source in ~/.fluid/sources.yaml.",
            ],
        )


def _refused_setting(
    credential_id: str, name: str, what: str, *more: str
) -> CredentialNotFoundError:
    """The refusal of a saved source on a host where the variable ``name`` is set."""
    return CredentialNotFoundError(
        message=(
            f"Source {credential_id!r} would not sign in as it was saved: {name} is set in this "
            f"environment, and the SDK would {what}."
        ),
        suggestions=[
            f"Unset {name} where this runs. For fluid mcp serve that is the environment of the "
            "server, which then has to be restarted.",
            *more,
        ],
    )


#: What the Databricks SDK reads beside the arguments of an ``oauth_m2m`` client, and does with it.
_UNITY_CLIENT_SETTINGS = {
    "DATABRICKS_GROUP_ID": "sign in as that group",
    "DATABRICKS_DISCOVERY_URL": "send the saved client secret to the address found there",
}


def _refuse_host_login(credentials: BaseModel, credential_id: str) -> None:
    """Refuse a saved source on a host that holds a setting its SDK would sign in with instead.

    DataHub: a server that is no address, a netrc entry for the server, and for a source without a login this host's system
    client, OAuth login or certificate. Unity ``oauth_m2m``: a group to sign in as, or another
    address for the client secret. Glue is asked when its session is built (``glue.py``).
    """
    if isinstance(credentials, UnityCredentials) and credentials.auth_method == "oauth_m2m":
        for name, what in _UNITY_CLIENT_SETTINGS.items():
            if os.environ.get(name, "").strip():
                raise _refused_setting(credential_id, name, what)
    if not isinstance(credentials, DataHubCredentials):
        return
    if not _is_http_url(credentials.server):
        # Whatever the login: the netrc entry below is looked up by the server's name.
        raise CredentialNotFoundError(
            message=(
                f"Source {credential_id!r} is saved without the http(s) address of its server. "
                "For '__from_env__' the DataHub SDK takes the server of this environment, and "
                "with it a login that was not saved."
            ),
            suggestions=["Save the source with the address of the server, https://... ."],
        )
    _refuse_netrc_login(credentials, credential_id)
    has_certificate = bool(os.environ.get(_DATAHUB_HOST_CLIENT_CERT_ENV, "").strip())
    if credentials.auth_method != "none":
        if has_certificate:
            _log.warning(
                "Source %r signs in with its token, and the DataHub SDK also presents this "
                "host's certificate (%s).",
                credential_id,
                _DATAHUB_HOST_CLIENT_CERT_ENV,
            )
        return
    token = "Or save the source with an access token (auth_method 'pat')."
    if has_certificate:
        what = "present the certificate it names"
        raise _refused_setting(credential_id, _DATAHUB_HOST_CLIENT_CERT_ENV, what, token)
    if os.environ.get("DATAHUB_AUTH_TYPE", "").strip():
        raise _refused_setting(credential_id, "DATAHUB_AUTH_TYPE", "sign in with it", token)
    if all(name in os.environ for name in _DATAHUB_SYSTEM_LOGIN):
        names = " and ".join(_DATAHUB_SYSTEM_LOGIN)
        raise CredentialNotFoundError(
            message=(
                f"Source {credential_id!r} is saved with auth_method 'none', and the DataHub SDK "
                f"would sign in with {names}, which are set in this environment."
            ),
            suggestions=[
                f"Unset {names} where this runs, to read without a login. For fluid mcp serve "
                "that is the environment of the server, which then has to be restarted.",
                "Or save the source with an access token (auth_method 'pat').",
            ],
        )


def _refuse_netrc_login(credentials: DataHubCredentials, credential_id: str) -> None:
    """``requests`` puts a netrc login for the server in the place of the token the SDK sends as
    a header, and sends it where there is none. It is asked as the SDK's session asks it."""
    try:
        from requests.utils import get_netrc_auth
    except ImportError:  # the DataHub SDK needs it, so nothing is sent without it either
        return
    if get_netrc_auth(credentials.server) is None:
        return
    raise CredentialNotFoundError(
        message=(
            f"Source {credential_id!r} would not sign in as it was saved: this host's netrc file "
            "holds a login for its server, and the DataHub SDK would send that one."
        ),
        suggestions=[
            "Remove the entry for this server, or the 'default' entry, from ~/.netrc (~/_netrc, or "
            "the file NETRC names).",
            "Or set NETRC to an empty file where this runs.",
        ],
    )


def selects_host_identity(credentials: BaseModel) -> bool:
    """Whether an inline ``credentials`` block would authenticate as this host.

    See :func:`host_identity_reason`, which also says why.
    """
    return host_identity_reason(credentials) is not None


def inline_credential_forms(credentials: BaseModel) -> Optional[str]:
    """A sentence saying what inline block the caller could send instead.

    ``None`` when the block is already a form of the caller's own and only this
    host's configuration (a netrc file, a DataHub setting) stands in for it, so
    no other block would do. BigQuery and Dataplex have no such form: their
    models take a key only as a file path, which names a file on the server.
    """
    if _host_file_field(credentials) is None and _auth_method_reason(credentials) is None:
        return None
    for credential_type, forms in _INLINE_FORMS.items():
        if isinstance(credentials, credential_type):
            return f"Send {forms}."
    return (
        "This catalog has no such form: its credential model takes a key only as a "
        "file path on the server."
    )


def _plaintext_source_secrets_allowed() -> bool:
    return os.environ.get(PLAINTEXT_SOURCE_SECRETS_ENV, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _path_is_private(path: Path) -> bool:
    """True when ``path`` is not group/world-accessible.

    SECURITY_REVIEW B6: the POSIX-permission check (``st_mode & 0o077``)
    is meaningless on Windows — ``st_mode`` there carries no POSIX
    group/other bits, so the bitwise-AND is always 0 and the gate would
    spuriously *pass* (report "private") for files an NTFS ACL leaves
    world-readable. Windows access control is ACL-based, not POSIX-bit
    based; ``chmod 600`` has no equivalent. On Windows we therefore skip
    the POSIX-bit gate entirely and return ``True`` (the plaintext-secret
    gate degrades to the ``FLUID_ALLOW_PLAINTEXT_SOURCE_SECRETS`` opt-in
    alone — ACL hardening is the operator's responsibility there). On
    POSIX the original check stands.
    """
    if os.name == "nt":
        _log.debug(
            "fluid.copilot.catalog.credentials.posix_perm_check_skipped: "
            "%s — Windows has no POSIX mode bits; ACL hardening is the "
            "operator's responsibility.",
            path,
        )
        return True
    try:
        return (path.stat().st_mode & 0o077) == 0
    except OSError:
        return False


# Type variable for resolver methods that operate over any credential
# class. The bound is ``BaseModel`` rather than a custom protocol so
# new credential types Sprint B introduces (BigQuery, Glue, …) work
# without re-declaring the bound.
CredentialT = TypeVar("CredentialT", bound=BaseModel)


def _databricks_env_auth_type() -> str:
    """The auth type the environment's Databricks credential signs in with, as ``fluid
    apply`` decides it (``iac/providers/databricks_auth.py::resolve_workspace_auth``).

    A profile named next to the environment's token or client, two credentials, or a
    host the credential may not be sent to is refused as there, as a
    :class:`CredentialNotFoundError` carrying the refusal's kind and fix, so every
    catalog caller shows it as it shows a missing credential. An MCP caller sees that
    text too, so it carries the kind and the fix, which name variables; the reason,
    which can quote the host or the profile, stays in the server's debug log.
    """
    from ...iac.base import UnsupportedBindingError
    from ...iac.providers.databricks_auth import resolve_workspace_auth

    try:
        return resolve_workspace_auth(os.environ).auth_type
    except UnsupportedBindingError as exc:
        _log.debug("Databricks environment credential refused: %s", exc)
        raise CredentialNotFoundError(
            message=f"The environment's Databricks credential is refused ({exc.kind}).",
            suggestions=list(exc.remediation),
        ) from None


# ---------------------------------------------------------------------
# Resolver
# ---------------------------------------------------------------------


_REPAIR_SOURCES = (
    "Repair ~/.fluid/sources.yaml on the machine that runs this: it is a YAML file with a mapping "
    "under sources, and the user that runs this must be able to read it."
)


def sources_file_is_unreadable(path: Path) -> bool:
    """Whether the file of saved sources exists and holds no mapping of sources that can be read.
    An empty file, or one without sources, is readable."""
    if not path.exists():
        return False
    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 - whatever stops the read is the answer
        return True
    if data is None:
        return False
    return not isinstance(data, Mapping) or not isinstance(data.get("sources") or {}, Mapping)


class CredentialResolver:
    """Resolve typed source credentials by name.

    Construction takes one knob — ``allow_metadata_service`` —
    matching the plan's A/B/B "Choice 3 = (B) opt-in via flag". When
    ``False`` (the default), the cloud-metadata-service path is
    silently skipped and the resolver falls through to "fail closed"
    rather than picking up ambient cloud authority that might widen
    the user's access scope unexpectedly.

    Design note: the resolver is a small, pure-Python class with no
    network calls and no SDK imports. SDK auth (Snowflake connector,
    Databricks SDK) is the adapter's responsibility — the resolver
    just produces the typed credentials object the adapter consumes.
    """

    def __init__(
        self,
        *,
        sources_config_path: Optional[Path] = None,
        allow_metadata_service: bool = False,
        keyring_module: Optional[Any] = None,
    ) -> None:
        # Tolerate either ``Path`` or ``str`` from callers — tests
        # often pass strings; production callers pass Path. Coerce
        # to Path so ``.expanduser`` always works.
        if sources_config_path is None:
            self.sources_config_path = SOURCES_CONFIG_DEFAULT.expanduser()
        else:
            self.sources_config_path = Path(sources_config_path).expanduser()
        self.allow_metadata_service = bool(
            allow_metadata_service or os.environ.get("FLUID_ALLOW_METADATA_SERVICE") == "1"
        )
        # ``keyring_module`` is injectable so tests can stub the OS
        # keyring without importing the real one. Production code
        # passes ``None`` and the helper does a lazy import.
        self._keyring = keyring_module

    # -----------------------------------------------------------------
    # Public entry point
    # -----------------------------------------------------------------

    def resolve(
        self,
        *,
        catalog_name: str,
        credential_type: Type[CredentialT],
        credential_id: Optional[str] = None,
        inline_credentials: Optional[Mapping[str, Any]] = None,
    ) -> CredentialT:
        """Resolve typed credentials for ``catalog_name``.

        Raises :class:`CredentialNotFoundError` (a
        :class:`CatalogConfigError` subclass) when no source
        matches. The error message names the exact next-action the
        operator needs.

        Parameters
        ----------
        catalog_name:
            Catalog identifier (``"snowflake"`` / ``"unity"`` / etc.).
            Used to scope env-var lookup + audit-trail context.
        credential_type:
            Pydantic class (e.g. :class:`SnowflakeCredentials`) the
            resolver must return.
        credential_id:
            Saved-source name. When provided, the resolver looks the
            name up in the keyring + ``sources.yaml``, and nowhere
            else: a name that is not saved is an error.
        inline_credentials:
            Per-call literal credentials dict. Highest priority —
            used by tests and one-shot CLI invocations that pass
            credentials directly.
        """
        # 1. Per-call inline.
        if inline_credentials:
            try:
                return credential_type.model_validate(inline_credentials)
            except Exception as exc:
                raise CatalogConfigError(
                    message=f"Inline {catalog_name} credentials failed validation: {exc}",
                    suggestions=[
                        "Check field names match the credential model "
                        f"({credential_type.__name__}).",
                    ],
                    original_error=exc,
                ) from exc

        # 2. By credential_id → keyring + sources.yaml merge.
        if credential_id is not None:
            from_storage = (
                self._from_storage(
                    credential_id=credential_id,
                    catalog_name=catalog_name,
                    credential_type=credential_type,
                )
                if str(credential_id).strip()
                else None
            )
            if from_storage is None:
                # The caller named the identity to use: another one is no answer.
                raise self._no_saved_source_error(catalog_name, credential_id)
            _refuse_host_login(from_storage, credential_id)
            if isinstance(from_storage, SourceCredentials):
                from_storage._as_saved = True
            return from_storage

        # 3. Environment variables (catalog-specific, no credential_id needed).
        from_env = self._from_env(catalog_name, credential_type)
        if from_env is not None:
            return from_env

        # 4. Cloud metadata service / ADC — only when explicitly allowed.
        if self.allow_metadata_service:
            from_metadata = self._from_metadata_service(catalog_name, credential_type)
            if from_metadata is not None:
                return from_metadata

        # 5. Fail closed.
        raise self._not_found_error(
            catalog_name=catalog_name,
            credential_id=credential_id,
            credential_type=credential_type,
        )

    # -----------------------------------------------------------------
    # Resolution sources
    # -----------------------------------------------------------------

    def _from_storage(
        self,
        *,
        credential_id: str,
        catalog_name: str,
        credential_type: Type[CredentialT],
    ) -> Optional[CredentialT]:
        """Load non-sensitive config from ``sources.yaml`` and merge
        secret fields from the OS keyring.

        Returns ``None`` if the credential_id isn't present in
        either store.
        """
        # Non-sensitive config from YAML.
        non_sensitive = self._load_yaml_entry(credential_id)
        # Secret fields from keyring.
        secret_fields = self._load_keyring_entry(credential_id)

        if non_sensitive is None and secret_fields is None:
            return None

        merged: Dict[str, Any] = {}
        yaml_secret_fields: Dict[str, Any] = {}
        if non_sensitive is not None:
            # Sanity: the entry should declare the catalog type matching
            # the request — otherwise the operator might be looking up
            # a Snowflake credential under a Unity catalog by mistake.
            stored_type = non_sensitive.get("source_type")
            if stored_type and stored_type != catalog_name:
                raise CatalogConfigError(
                    message=(
                        f"Source {credential_id!r} is registered as "
                        f"{stored_type!r} but resolution requested {catalog_name!r}."
                    ),
                    suggestions=[
                        f"Use a credential_id whose source_type matches '{catalog_name}'.",
                        "Run: fluid ai status — to see configured sources and their types.",
                    ],
                )
            # Two accepted shapes:
            #   1. nested: {source_type, config: {...}, secrets: {...}}
            #   2. flat:   {source_type, <field>: <value>, ...}
            # Detect shape by presence of ``config``/``secrets`` keys.
            has_nested = "config" in non_sensitive or "secrets" in non_sensitive
            if has_nested:
                merged.update(non_sensitive.get("config") or {})
                _refuse_fields_beside_config(non_sensitive, credential_id)
            else:
                # Flat shape — pull every key except shape-control keys
                # into the merged config and treat keys whose name
                # *contains* a secret-bearing token as legacy secrets so
                # the same plaintext-gate applies.  Substring match (not
                # exact) so we catch every Pydantic ``SecretStr`` field
                # name across adapters: ``password``, ``oauth_token``,
                # ``aws_secret_access_key``, ``oauth_client_secret``,
                # ``private_key_passphrase``, ``refresh_token``,
                # ``api_key`` etc.  The reserved set below is the only
                # exception (``source_type`` etc.).
                #
                # Trade-off (intentional, documented):
                #
                # The substring detection is name-based, not value-based.
                # Field names that DON'T contain one of the
                # ``_SECRET_TOKENS`` substrings — for example AWS's
                # ``access_key_id`` (an account identifier, but not a
                # secret in the IAM sense), Snowflake's ``account``
                # (a host hint), or any unknown adapter field that
                # happens to be sensitive in some deployment but is
                # named neutrally — will land in the non-sensitive
                # ``config`` bucket and bypass the plaintext gate.
                # That's accepted because:
                #
                # 1. The Pydantic credential models annotate every
                #    *secret* field as :class:`SecretStr`; sensitive
                #    values that pass through the resolver still get
                #    the ``repr()`` / serialisation guard from Pydantic.
                # 2. The keyring path (the recommended one) doesn't
                #    use this gate at all — secrets there live in
                #    encrypted-at-rest OS storage.
                # 3. ``FLUID_ALLOW_PLAINTEXT_SOURCE_SECRETS`` plus
                #    chmod 600 is the operator's explicit opt-in to
                #    "yes, my YAML can hold secrets"; the gate's job
                #    is to refuse the obvious cases by default, not
                #    to inspect arbitrary values for entropy.
                #
                # Adapter authors adding a new secret-bearing field
                # whose name doesn't already match one of
                # ``_SECRET_TOKENS`` should extend the tuple below.
                _RESERVED = _ENTRY_KEYS
                _SECRET_TOKENS = (
                    "password",
                    "passphrase",
                    "secret",
                    "token",
                    "private_key",
                    "api_key",
                    "credential",
                )

                def _looks_secret(key_name: str) -> bool:
                    lowered = key_name.lower()
                    return any(tok in lowered for tok in _SECRET_TOKENS)

                for key, value in non_sensitive.items():
                    if key in _RESERVED:
                        continue
                    if _looks_secret(key):
                        yaml_secret_fields.setdefault(key, value)
                    else:
                        merged[key] = value
            explicit_secrets = non_sensitive.get("secrets")
            if isinstance(explicit_secrets, Mapping) and explicit_secrets:
                yaml_secret_fields.update(dict(explicit_secrets))
            # Apply the plaintext gate uniformly for any secrets
            # discovered in the YAML (whether from the explicit
            # ``secrets:`` block or harvested from the flat shape).
            if yaml_secret_fields:
                if not _plaintext_source_secrets_allowed():
                    raise CatalogConfigError(
                        message=(
                            f"Source {credential_id!r} stores secrets in sources.yaml. "
                            "Refusing plaintext source secrets by default."
                        ),
                        suggestions=[
                            "Move the secret fields to the OS keyring: fluid ai setup --source <catalog> --name <credential-id>",
                            f"For a local legacy fallback only, set {PLAINTEXT_SOURCE_SECRETS_ENV}=1.",
                        ],
                    )
                if not _path_is_private(self.sources_config_path):
                    raise CatalogConfigError(
                        message=(
                            f"Source {credential_id!r} stores plaintext secrets but "
                            f"{self.sources_config_path} is not chmod 600."
                        ),
                        suggestions=[
                            f"Run: chmod 600 {self.sources_config_path}",
                            "Prefer moving secrets to the OS keyring with fluid ai setup --source <catalog> --name <credential-id>.",
                        ],
                    )
        merged.pop(_NOTE, None)
        if yaml_secret_fields:
            merged.update(yaml_secret_fields)
        _refuse_unknown_fields(credential_type, merged, credential_id)
        given = dict(merged)
        if secret_fields is not None:
            merged.update(secret_fields)

        try:
            credentials = credential_type.model_validate(merged)
        except Exception as exc:
            raise CatalogConfigError(
                message=(
                    f"Stored credentials for source {credential_id!r} failed validation: {exc}"
                ),
                suggestions=[
                    (
                        _REPAIR_SOURCES
                        if sources_file_is_unreadable(self.sources_config_path)
                        else f"Save it again: fluid ai setup --source {catalog_name} --name <name>"
                    ),
                ],
                original_error=exc,
            ) from exc
        _refuse_unused_material(credentials, given, credential_id)
        return credentials

    def _load_yaml_entry(self, credential_id: str) -> Optional[Dict[str, Any]]:
        """Read one entry from ``~/.fluid/sources.yaml``.

        File shape::

            sources:
              snowflake-prod:
                source_type: snowflake
                config:
                  account: abc-xyz
                  user: ANALYST
                  auth_method: private_key
                  private_key_path: ~/.snowflake/rsa_key.p8
                  role: ANALYST_RW
                  warehouse: ANALYTICS_XS

        ``config`` carries non-sensitive fields only. Secret fields
        (passwords, tokens) live in the OS keyring under the same
        ``credential_id``.
        """
        if not self.sources_config_path.is_file():
            return None
        try:
            import yaml

            data = yaml.safe_load(self.sources_config_path.read_text(encoding="utf-8"))
        except Exception as exc:  # pragma: no cover — defensive
            _log.warning(
                # Not the error's own text: YAML quotes the line it stops at.
                "fluid.copilot.catalog.credentials.sources_yaml_unreadable: %s%s",
                type(exc).__name__,
                f" at line {mark.line + 1}" if (mark := getattr(exc, "problem_mark", None)) else "",
            )
            return None
        if not isinstance(data, Mapping):
            return None
        sources = data.get("sources")
        if not isinstance(sources, Mapping):
            return None
        entry = sources.get(credential_id)
        if not isinstance(entry, Mapping):
            return None
        return dict(entry)

    def _load_keyring_entry(self, credential_id: str) -> Optional[Dict[str, Any]]:
        """Look up the secret-fields dict from the OS keyring.

        Stored as a JSON string under
        ``fluid_source_<credential_id>``. Missing entries return
        ``None`` (not an error — the YAML may carry the full
        non-sensitive config and no secrets are needed for that auth
        method, e.g., Snowflake ``sso`` / Unity ``azure_ad`` with
        external login).
        """
        keyring = self._keyring
        if keyring is None:
            try:
                import keyring as _keyring  # type: ignore

                keyring = _keyring
            except ImportError:
                # No keyring available — not fatal; YAML alone might
                # carry enough config for some auth methods.
                _log.debug(
                    "fluid.copilot.catalog.credentials.keyring_unavailable: "
                    "credential %s — skipping keyring lookup.",
                    credential_id,
                )
                return None
        try:
            raw = keyring.get_password(KEYRING_PREFIX, credential_id)
        except Exception as exc:  # pragma: no cover — keyring backends vary
            _log.debug(
                "fluid.copilot.catalog.credentials.keyring_error: %r — %s",
                credential_id,
                exc,
            )
            return None
        if not raw:
            return None
        try:
            decoded = json.loads(raw)
        except json.JSONDecodeError:
            _log.warning(
                "fluid.copilot.catalog.credentials.keyring_corrupt: %r — "
                "entry isn't valid JSON. Save the source again with fluid ai setup.",
                credential_id,
            )
            return None
        return decoded if isinstance(decoded, Mapping) else None

    def _from_env(
        self, catalog_name: str, credential_type: Type[CredentialT]
    ) -> Optional[CredentialT]:
        """Construct credentials from catalog-specific env vars.

        Returns ``None`` when the minimum-required env vars for the
        catalog aren't set. A project or region alone is not a
        credential: the ambient-identity modes it would select (Glue
        ``instance_profile``, BigQuery / Dataplex ``adc``) are returned
        only when ``allow_metadata_service`` is on. Each catalog has its own minimum set
        defined inline below. We deliberately don't return a
        partially-populated object — fail-fast on missing inputs is
        the world-class contract.
        """
        if catalog_name == "snowflake":
            account = os.environ.get("SNOWFLAKE_ACCOUNT")
            user = os.environ.get("SNOWFLAKE_USER")
            if not account or not user:
                return None
            password = os.environ.get("SNOWFLAKE_PASSWORD")
            private_key_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH")
            if private_key_path:
                auth_method: Any = "private_key"
                fields: Dict[str, Any] = {
                    "account": account,
                    "user": user,
                    "auth_method": auth_method,
                    "private_key_path": Path(private_key_path),
                }
                pk_passphrase = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE")
                if pk_passphrase:
                    fields["private_key_passphrase"] = pk_passphrase
            elif password:
                fields = {
                    "account": account,
                    "user": user,
                    "auth_method": "password",
                    "password": password,
                }
            else:
                # Account + user with no auth material — not enough to
                # construct a usable credential. Fall through.
                return None
            role = os.environ.get("SNOWFLAKE_ROLE")
            if role:
                fields["role"] = role
            warehouse = os.environ.get("SNOWFLAKE_WAREHOUSE")
            if warehouse:
                fields["warehouse"] = warehouse
            return credential_type.model_validate(fields)

        if catalog_name == "unity":
            host = os.environ.get("DATABRICKS_HOST")
            if not host:
                return None
            token = os.environ.get("DATABRICKS_TOKEN")
            client_id = os.environ.get("DATABRICKS_CLIENT_ID")
            client_secret = os.environ.get("DATABRICKS_CLIENT_SECRET")
            if not token and not (client_id and client_secret):
                return None
            auth_type = _databricks_env_auth_type()
            if client_id and client_secret and auth_type != "pat":
                fields = {
                    "host": host,
                    "auth_method": "oauth_m2m",
                    "oauth_client_id": client_id,
                    "oauth_client_secret": client_secret,
                }
            else:
                fields = {
                    "host": host,
                    "auth_method": "pat",
                    "token": token,
                }
            # The environment's own token or client: the host's profile and auth type
            # cannot replace it (see pin_to_own_material).
            return pin_to_own_material(credential_type.model_validate(fields))

        if catalog_name == "bigquery":
            project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")
            if not project:
                return None
            sa_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            fields: Dict[str, Any] = {"project": project}
            if sa_path:
                fields["auth_method"] = "service_account_json"
                fields["service_account_path"] = Path(sa_path)
            elif self.allow_metadata_service:
                # ADC carries no credential of its own: google-auth's
                # default chain fills it in from the host (gcloud ADC
                # file, GCE / GKE metadata server). That is the
                # metadata-service fallback, so it needs the opt-in.
                fields["auth_method"] = "adc"
            else:
                return None
            location = os.environ.get("GOOGLE_CLOUD_LOCATION")
            if location:
                fields["location"] = location
            return credential_type.model_validate(fields)

        if catalog_name == "dataplex":
            project = os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")
            location = os.environ.get("DATAPLEX_LOCATION") or os.environ.get(
                "GOOGLE_CLOUD_LOCATION"
            )
            if not project or not location:
                return None
            sa_path = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            fields = {"project": project, "location": location}
            if sa_path:
                fields["auth_method"] = "service_account_json"
                fields["service_account_path"] = Path(sa_path)
            elif self.allow_metadata_service:
                # Same host-identity fallback as BigQuery above.
                fields["auth_method"] = "adc"
            else:
                return None
            return credential_type.model_validate(fields)

        if catalog_name == "glue":
            region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION")
            if not region:
                return None
            profile = os.environ.get("AWS_PROFILE")
            access_key = os.environ.get("AWS_ACCESS_KEY_ID")
            secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY")
            session_token = os.environ.get("AWS_SESSION_TOKEN")
            fields = {"region": region}
            if access_key and secret_key:
                fields["auth_method"] = "iam_key"
                fields["access_key_id"] = access_key
                fields["secret_access_key"] = secret_key
                if session_token:
                    fields["session_token"] = session_token
            elif profile:
                fields["auth_method"] = "iam_role"
                fields["profile_name"] = profile
            elif self.allow_metadata_service:
                # Bare region with no credentials: boto3's default chain
                # supplies the host's identity (instance / container role,
                # default profile). That is the metadata-service fallback,
                # so it needs the opt-in.
                fields["auth_method"] = "instance_profile"
            else:
                return None
            return credential_type.model_validate(fields)

        if catalog_name == "datahub":
            server = os.environ.get("DATAHUB_GMS_HOST") or os.environ.get("DATAHUB_SERVER")
            if not server:
                return None
            token = os.environ.get("DATAHUB_GMS_TOKEN") or os.environ.get("DATAHUB_TOKEN")
            client_id = os.environ.get("DATAHUB_OAUTH_CLIENT_ID")
            client_secret = os.environ.get("DATAHUB_OAUTH_CLIENT_SECRET")
            fields = {"server": server}
            if client_id and client_secret:
                fields["auth_method"] = "oauth"
                fields["oauth_client_id"] = client_id
                fields["oauth_client_secret"] = client_secret
            elif token:
                fields["auth_method"] = "pat"
                fields["token"] = token
            else:
                # No-auth dev path. Adapter warns on construction.
                fields["auth_method"] = "none"
            return credential_type.model_validate(fields)

        if catalog_name == "datamesh_manager":
            server = os.environ.get("DMM_API_URL") or os.environ.get("DATAMESH_MANAGER_SERVER")
            api_key = os.environ.get("DMM_API_KEY") or os.environ.get("DATAMESH_MANAGER_API_KEY")
            if not server or not api_key:
                return None
            return credential_type.model_validate({"server": server, "api_key": api_key})

        return None

    def _from_metadata_service(
        self, catalog_name: str, credential_type: Type[CredentialT]
    ) -> Optional[CredentialT]:
        """Stub for v1.5 Sprint B. Returns ``None`` until the cloud-
        metadata-service paths land per-catalog.

        The Sprint B implementation will:

        * BigQuery / Dataplex: invoke ``google.auth.default()`` to
          pick up GCE / GKE workload-identity / ADC.
        * Glue: invoke boto3's default credential chain (instance
          profile, EC2 metadata, ECS task role).
        * Snowflake / Unity: no metadata-service path; only static
          + OAuth.
        """
        return None

    # -----------------------------------------------------------------
    # Error construction
    # -----------------------------------------------------------------

    def _no_saved_source_error(
        self, catalog_name: str, credential_id: str
    ) -> CredentialNotFoundError:
        """The error for a ``credential_id`` that neither store holds. An MCP client may read
        it, so the suggestions repeat no name, and the file's own path goes to the log."""
        message = f"No saved source is named {credential_id!r}."
        if sources_file_is_unreadable(self.sources_config_path):
            _log.warning("The saved sources cannot be read: %s", self.sources_config_path)
            return CredentialNotFoundError(
                message=f"{message} ~/.fluid/sources.yaml cannot be read, so it may be saved there.",
                suggestions=[_REPAIR_SOURCES],
            )
        return CredentialNotFoundError(
            message=message,
            suggestions=[
                "Run: fluid ai status, to see the sources saved in ~/.fluid/sources.yaml. An MCP "
                "server reads the file of the user it runs as.",
                f"Or save it: fluid ai setup --source {catalog_name} --name <name>",
                "To read with the environment variables or the cloud identity of this machine, "
                "name no source on the command line, or save a source whose auth_method takes "
                "this machine's own login (adc for Google Cloud, instance_profile for the role of "
                "an AWS machine).",
            ],
        )

    def _not_found_error(
        self,
        *,
        catalog_name: str,
        credential_id: Optional[str],
        credential_type: Type[CredentialT],
    ) -> CredentialNotFoundError:
        """Raise a helpful "credentials not found" error.

        The suggestions list names BOTH the wizard path AND the
        env-var path so operators have a clear next-action regardless
        of which workflow they prefer.
        """
        if credential_id:
            label = f"source {credential_id!r}"
        else:
            label = f"any {catalog_name} source"
        suggestions = [
            f"Run: fluid ai setup --source {catalog_name} --name {credential_id or '<credential-id>'}  "
            f"(interactive wizard for {catalog_name})",
            f"Or set the {catalog_name} env vars (see "
            f"https://agenticstiger.github.io/forge_docs/cli/catalogs/"
            f"{catalog_name.replace('_', '-')}.html).",
        ]
        if not self.allow_metadata_service and catalog_name in {
            "bigquery",
            "dataplex",
            "glue",
        }:
            suggestions.append(
                "Or pass --allow-metadata-service to use cloud workload identity (ADC / IAM)."
            )
        return CredentialNotFoundError(
            message=f"No credentials resolved for {label}.",
            suggestions=suggestions,
        )


__all__ = [
    "SOURCES_CONFIG_DEFAULT",
    "KEYRING_PREFIX",
    "CredentialNotFoundError",
    "CredentialResolver",
    # Per-catalog typed credentials.
    "SnowflakeCredentials",
    "UnityCredentials",
    "BigQueryCredentials",
    "DataplexCredentials",
    "GlueCredentials",
    "DataHubCredentials",
    "DataMeshManagerCredentials",
    "SourceCredentials",
    # Whether an inline credential block authenticates as this host (the MCP
    # inline gate), why, and what the caller can send instead; and the copy of
    # a passed block that keeps this host's SDK settings out of it.
    "host_identity_reason",
    "inline_credential_forms",
    "pin_to_own_material",
    "selects_host_identity",
]
