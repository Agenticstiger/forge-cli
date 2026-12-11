# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Confluent Cloud IaC plugin — FLUID contract → Tableflow managed Kafka→Iceberg.

Translates a confluent-bound Iceberg exposure into the ``confluentinc/confluent``
provider's managed Kafka→Iceberg control plane: a Tableflow topic that
materializes a Kafka topic into an Iceberg table, the AWS Glue catalog
integration that publishes it, and the provider (storage) integration that
grants Confluent access to the customer's bucket. Confluent owns compaction and
snapshot-expiry — the gap every self-managed Connect sink leaves to the operator
(RFC-streaming-extension §15). v1 is restricted to the ``byob_aws`` + ``aws_glue``
topology (§15.1). A pure function of the contract; no credentials, no network.

Two operator prerequisites the emitter cannot encode (documented, not silent):

* **Two-phase IAM.** ``confluent_provider_integration`` exports ``aws.external_id``
  only *after* it is created, and the customer's AWS IAM trust policy must then be
  updated with that external id. A single ``tofu apply`` cannot bind the AWS-side
  trust update to a value that does not yet exist, so the AWS role + trust policy
  are a manual prerequisite; the emitter consumes the role's ARN via
  ``binding.location.confluent_role_arn`` (§15 pt5).
* **Pre-existing Glue database.** Tableflow publishes into an existing Glue
  database (no ``glue:CreateDatabase`` in its IAM contract) — it does not create
  it. The emitter passes ``binding.location.database`` as ``custom_database``.
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from ...providers._iceberg_catalog import binding_catalog_kind
from ...providers.aws.util.warehouse import normalize_location
from ..importer import ImportBlock
from ..naming import safe_ident, tofu_ref
from ..provider_match import is_cloud
from ..versions import required_providers

# Iceberg expose formats a confluent binding may carry (the alias normalises to
# ``iceberg`` upstream, but accept both so the validator/emitter agree).
_ICEBERG_FORMATS = ("iceberg", "iceberg_table")


def _confluent_exposures(
    contract: Mapping[str, Any],
) -> Iterable[Tuple[Mapping[str, Any], Mapping[str, Any], Mapping[str, Any]]]:
    """Yield ``(exposure, binding, location)`` for every confluent-bound expose."""
    for exposure in contract.get("exposes") or []:
        binding = exposure.get("binding") or {}
        # Normalised through the shared cloud table (``iac.registry``) — the
        # same one ``fluid generate iac`` auto-detects with, so a platform
        # spelling that routes here can never be one this plugin then skips.
        if is_cloud(binding, "confluent"):
            yield exposure, binding, (binding.get("location") or {})


def _topic_name(loc: Mapping[str, Any], exposure: Mapping[str, Any]) -> str:
    """The Kafka topic the Tableflow output is named for (the ``display_name``
    and the basis of the OpenTofu resource name): topic > table > exposeId."""
    return loc.get("topic") or loc.get("table") or exposure.get("exposeId") or "topic"


def _non_glue_catalog(binding: Mapping[str, Any]) -> str:
    """The canonical kind of an explicit, non-Glue ``location.catalog``, else ``""``.

    FLUID's Tableflow emitter publishes only to AWS Glue (the
    ``aws_glue`` block of ``confluent_catalog_integration``). Tableflow's
    Snowflake Open Catalog (Polaris) and Unity Catalog integrations
    authenticate with a client secret this credential-free module cannot
    carry, and Tableflow has no integration for Lakekeeper or a generic
    Iceberg REST catalog. A non-Glue ``catalog`` used to be ignored, so
    ``catalog: lakekeeper`` published the table to Glue: a second, metadata-
    less claim on the name, in a catalog the contract never named. The
    emitter and ``validate_confluent_binding`` both read this, so the gate
    refuses exactly what the emitter declines to publish. An absent
    ``catalog`` is Glue: ``_iceberg_catalog.default_catalog_kind`` gives Glue for
    ``platform: confluent``, so the policy compiler and dbt read the same
    catalog this emitter publishes to.
    """
    kind = binding_catalog_kind(binding)
    return "" if kind == "glue" else kind


def _resource_name(cid: str, loc: Mapping[str, Any], exposure: Mapping[str, Any]) -> str:
    """The OpenTofu resource name for an exposure's Tableflow resources. The
    emitter and ``validate_confluent_binding`` MUST agree so the validator's
    collision guard reflects what ``emit`` would actually produce."""
    return safe_ident(f"{cid}_{_topic_name(loc, exposure)}")


class ConfluentIacPlugin:
    """``IacProviderPlugin`` for Confluent Cloud Tableflow."""

    name = "confluent"
    required_providers = required_providers("confluent")
    # The confluentinc/confluent provider reads CONFLUENT_CLOUD_API_KEY/SECRET
    # from the environment; Tableflow resources additionally read a Tableflow
    # API key/secret when set. `tofu` self-configures from these, so the emitted
    # `.tf.json` stays credential-free.
    credential_env_vars = (
        "CONFLUENT_CLOUD_API_KEY",
        "CONFLUENT_CLOUD_API_SECRET",
        "TABLEFLOW_API_KEY",
        "TABLEFLOW_API_SECRET",
        # Produced subjects (confluent_schema, confluent_subject_config) use the
        # provider-level registry: its id, REST endpoint and API key. Nothing about
        # the registry is written into the module, so no credential reaches the
        # state; `fluid plan` checks the endpoint is the contract's registry url
        # (schema_registry/verify.py).
        "SCHEMA_REGISTRY_ID",
        "SCHEMA_REGISTRY_REST_ENDPOINT",
        "SCHEMA_REGISTRY_API_KEY",
        "SCHEMA_REGISTRY_API_SECRET",
    )
    credential_env_prefixes = ("CONFLUENT_", "TABLEFLOW_")

    def emit(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        resources: Dict[str, Dict[str, Any]] = {}
        cid = safe_ident(contract.get("id") or contract.get("name") or "product")
        for exposure, _binding, loc in _confluent_exposures(contract):
            if str(_binding.get("format") or "").lower() == "kafka_topic":
                continue  # a topic, not a Tableflow table: its subject is emitted below
            _emit_tableflow(resources, loc, exposure, cid)
        emit_confluent_subjects(resources, contract, cid)
        return resources

    def emit_data(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> Dict[str, Any]:
        """Confluent emits only ``resource`` blocks — no ``data`` sub-tree."""
        return {}

    def credential_env(self, env: Mapping[str, str]) -> Dict[str, str]:
        """The provider reads its standard ``CONFLUENT_CLOUD_*`` vars directly —
        nothing to rename or derive."""
        return {}

    def discover_imports(
        self, contract: Mapping[str, Any], actions: Iterable[Mapping[str, Any]] = ()
    ) -> List[ImportBlock]:
        """Tableflow / integration ids are environment-scoped and only known
        post-create; no stable brownfield import identifier to offer."""
        return []

    def provider_block(self) -> Dict[str, Any]:
        """The provider self-configures from the environment — no static block."""
        return {}


def _emit_tableflow(
    resources: Dict[str, Any],
    loc: Mapping[str, Any],
    exposure: Mapping[str, Any],
    cid: str,
) -> None:
    """Emit the three Tableflow resources for one confluent-bound exposure.

    Skips silently when a hard input is absent — ``validate_confluent_binding``
    surfaces a clean error at validate time, and plan-binding guarantees a
    validated contract by apply, so this only guards a partial/unvalidated dict.
    A non-Glue ``location.catalog`` skips just the catalog integration, on the
    same :func:`_non_glue_catalog` condition the validator refuses.
    """
    environment_id = loc.get("environment_id")
    cluster_id = loc.get("kafka_cluster_id")
    role_arn = loc.get("confluent_role_arn")
    if not (environment_id and cluster_id and loc.get("bucket") and role_arn):
        return

    # Resolve the bucket through the canonical AWS warehouse writer (env templates
    # resolved) so the Tableflow byob_aws bucket can never diverge from the Glue
    # table the output publishes into (RFC §7 zero-drift). account_ref feeds only
    # the absent-bucket fallback, which validate_confluent_binding makes a hard
    # error — so it never triggers on this emit path.
    bucket, _ = normalize_location(loc, account_ref="", default_path=False)
    database = loc.get("database")
    topic = _topic_name(loc, exposure)
    name = _resource_name(cid, loc, exposure)

    # 1. Provider (storage) integration — exports external_id + iam_role_arn
    #    (computed, post-apply); two-phase IAM, see the module docstring.
    resources.setdefault("confluent_provider_integration", {})[name] = {
        "display_name": safe_ident(f"fluid_{name}"),
        "environment": {"id": environment_id},
        "aws": {"customer_role_arn": role_arn},
    }
    pi_ref = tofu_ref(f"confluent_provider_integration.{name}.id")

    # 2. Tableflow topic — materializes the Kafka topic to an Iceberg table in
    #    the customer's own bucket (byob_aws), table format ICEBERG.
    resources.setdefault("confluent_tableflow_topic", {})[name] = {
        "environment": {"id": environment_id},
        "kafka_cluster": {"id": cluster_id},
        "display_name": topic,
        "table_formats": ["ICEBERG"],
        "byob_aws": {"bucket_name": bucket, "provider_integration_id": pi_ref},
    }

    # 3. Catalog integration — publishes the Iceberg table to AWS Glue. The Glue
    #    database must pre-exist (Tableflow does not create it). Never for a
    #    contract that names another catalog: see _non_glue_catalog.
    if _non_glue_catalog(exposure.get("binding") or {}):
        return
    glue: Dict[str, Any] = {"provider_integration_id": pi_ref}
    if database:
        glue["custom_database"] = database
    resources.setdefault("confluent_catalog_integration", {})[name] = {
        "environment": {"id": environment_id},
        "kafka_cluster": {"id": cluster_id},
        "display_name": safe_ident(f"{name}_glue"),
        "aws_glue": glue,
    }


def _registry_findings(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """The schema registry checks, and a ``kafka_topic`` expose that names no registry.

    A ``platform: confluent`` + ``format: kafka_topic`` expose is a topic whose value
    schema this plugin registers (:func:`emit_confluent_subjects`), so it needs
    ``binding.properties.registry``.
    """
    from ...schema_registry.policy import validation_findings

    errors, warnings = validation_findings(contract)
    for exposure, binding, _loc in _confluent_exposures(contract):
        fmt = str(binding.get("format") or "").lower()
        if fmt == "kafka_topic" and (binding.get("properties") or {}).get("registry") is None:
            errors.append(
                f"expose '{exposure.get('exposeId') or '?'}': platform=confluent with "
                "format=kafka_topic registers the topic's value schema, and "
                "binding.properties.registry names none"
            )
    return errors, warnings


def validate_confluent_binding(contract: Mapping[str, Any]) -> Tuple[List[str], List[str]]:
    """Plan-time gate for confluent-bound exposures (RFC §15 pt3, anti-no-op).

    The Tableflow emitter has hard required inputs that have no other home in the
    contract — without them it would silently emit an incomplete module. Surface
    a clean error at validate time instead. Returns ``(errors, warnings)``.

    ``fluid validate`` calls this for every contract, so it also carries the schema
    registry checks of every engine and cloud (``schema_registry/policy.py::
    validation_findings``): the shape of ``binding.properties.registry``, offline, and
    the egress rules with their validate severities (a missing operator entry warns).
    """
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    names: Dict[str, str] = {}
    errors, warnings = _registry_findings(contract)
    for exposure, binding, loc in _confluent_exposures(contract):
        eid = exposure.get("exposeId") or "?"
        fmt = str(binding.get("format") or "").lower()
        if fmt == "kafka_topic":
            continue  # a topic: _registry_findings checked it
        if fmt not in _ICEBERG_FORMATS:
            errors.append(
                f"expose '{eid}': platform=confluent requires binding.format=iceberg "
                f"(Tableflow materializes Kafka→Iceberg), got '{binding.get('format')}'"
            )
        for key, label in (
            ("environment_id", "binding.location.environment_id"),
            ("kafka_cluster_id", "binding.location.kafka_cluster_id"),
            ("bucket", "binding.location.bucket (the byob_aws storage bucket)"),
            (
                "confluent_role_arn",
                "binding.location.confluent_role_arn (the pre-created AWS role; two-phase IAM)",
            ),
        ):
            if not loc.get(key):
                errors.append(f"expose '{eid}': platform=confluent requires {label}")
        foreign = _non_glue_catalog(binding)
        if foreign:
            errors.append(
                f"expose '{eid}': binding.location.catalog is '{loc.get('catalog')}' "
                f"({foreign}), but FLUID's Tableflow emitter publishes only to AWS "
                "Glue. Tableflow's Polaris (Snowflake Open Catalog) and Unity Catalog "
                "integrations authenticate with a client secret the credential-free "
                "module cannot carry, and Tableflow has no integration for Lakekeeper "
                "or a generic Iceberg REST catalog. Set catalog: glue or omit it."
            )
        # The Glue-database warning would only restate the error above.
        elif not loc.get("database"):
            warnings.append(
                f"expose '{eid}': no binding.location.database — the AWS Glue database must "
                f"pre-exist and be named as custom_database so Tableflow publishes there"
            )
        # The Tableflow display_name (the Kafka topic) falls back to the exposeId
        # when neither topic nor table is set — usually not the real topic name.
        if not (loc.get("topic") or loc.get("table")):
            warnings.append(
                f"expose '{eid}': no binding.location.topic or table — the Tableflow "
                f"display_name falls back to the exposeId; set topic to the Kafka topic name"
            )
        # Two confluent exposes must not resolve to the same OpenTofu resource
        # name (topics differing only in punctuation normalise to one safe_ident),
        # which would silently drop one exposure's resources at emit time.
        rname = _resource_name(cid, loc, exposure)
        if rname in names and names[rname] != eid:
            errors.append(
                f"expose '{eid}': resolves to the same OpenTofu resource name {rname!r} as "
                f"expose '{names[rname]}' (topics differ only in punctuation); rename one topic"
            )
        else:
            names.setdefault(rname, eid)
    return errors, warnings


def _refuse_unrouted(
    contract: Mapping[str, Any],
    expose: Mapping[str, Any],
    ref: Any,
    kind: Any,
    refuse_foreign: bool,
) -> None:
    """A subject another cloud's plugin registers: refused when a Kafka-bound expose names it and
    no expose binds that cloud (``--provider`` for it would register it), else left to that plugin.
    """
    from ...schema_registry.produced import cloud_bound
    from ..base import UnsupportedBindingError

    platform = str((expose.get("binding") or {}).get("platform") or "").lower()
    if refuse_foreign and platform == "kafka" and not cloud_bound(contract, kind.name):
        raise UnsupportedBindingError(
            "schema-registry-route",
            f"{ref.where}: a {kind.title} subject is registered by the "
            f"{kind.registering_cloud} OpenTofu plugin, and this contract is emitted "
            "by the confluent one",
        )


def _schema_body(
    contract: Mapping[str, Any],
    cid: str,
    expose: Mapping[str, Any],
    subject: Any,
    name: str,
    data_format: str,
    definition: str,
) -> Dict[str, Any]:
    """The ``confluent_schema`` resource of one subject: its text, tags and rules."""
    from ...schema_registry.produced import classification_metadata
    from ..base import UnsupportedBindingError

    ref = subject.ref
    schema: Dict[str, Any] = {
        "subject_name": ref.subject,
        "format": data_format,
        "schema": definition,
        "depends_on": [f"confluent_subject_config.{name}"],
    }
    metadata = classification_metadata(contract, expose, f"fluid.{cid}")
    if metadata:
        schema["metadata"] = metadata
    if ref.options.get("rules") is True:
        from ...schema_registry.rules import confluent_rules

        rules, rule_errors, _warnings = confluent_rules(contract, subject)
        if rule_errors:
            raise UnsupportedBindingError("schema-registry-rules", rule_errors[0])
        if rules:
            schema["ruleset"] = {"domain_rules": rules}
    return schema


def emit_confluent_subjects(
    resources: Dict[str, Any],
    contract: Mapping[str, Any],
    cid: str,
    *,
    refuse_foreign: bool = True,
    compatibility_fallback: Optional[str] = None,
) -> None:
    """``confluent_subject_config`` + ``confluent_schema`` for each produced Confluent subject.

    A Kafka-bound expose (``platform: kafka``, or ``platform: confluent`` with
    ``format: kafka_topic``) whose ``binding.properties.registry`` is ``kind:
    confluent`` (founder decision D7, 2026-11-16):

    * ``confluent_subject_config``: the contract's ``compatibility``, default
      ``BACKWARD_TRANSITIVE``, set before the first version is registered.
    * ``confluent_schema``: the value schema derived from the expose's
      ``contract.schema`` (``schema_registry/produced.py``), as canonical text, with
      ``metadata``: the classification as a property and each personal-data column
      tagged ``PII`` (Confluent data-contract field tags).

    The registry itself comes from the provider-level ``SCHEMA_REGISTRY_*`` settings,
    never from the module. The provider checks a new version with ``POST
    /compatibility/subjects/{subject}/versions``, which Confluent Platform 7+ and
    Confluent Cloud serve (Karapace 4.1 and Redpanda 24.2 do not, verified
    2026-11-16). A ``kind: glue`` subject on a ``platform: kafka`` expose belongs to
    the aws plugin: skipped when the contract binds an AWS expose (``--provider aws``
    registers it), else refused, since nothing would; ``refuse_foreign=False`` (the ``kafka``
    plugin, which registers Confluent subjects for the topics it creates) leaves such a
    subject to the plugin that does. ``compatibility_fallback`` is the mode for a subject whose
    ``registry.compatibility`` is unset, in place of the kind's default. Arguments borrowed from
    confluentinc/terraform-provider-confluent (MPL-2.0) docs/resources/confluent_schema.md
    and confluent_subject_config.md.
    """
    from ...schema_registry.kinds import get_kind
    from ...schema_registry.produced import ProducedSubjectError, schema_definition
    from ...schema_registry.reference import produced_subjects
    from ..base import UnsupportedBindingError

    exposes = {
        str(e.get("exposeId") or i): e
        for i, e in enumerate(contract.get("exposes") or [])
        if isinstance(e, Mapping)
    }
    for subject in produced_subjects(contract):
        expose = exposes.get(subject.owner, {})
        ref = subject.ref
        kind = get_kind(ref.kind)
        if kind.registering_cloud != "confluent":
            _refuse_unrouted(contract, expose, ref, kind, refuse_foreign)
            continue
        try:
            data_format, definition = schema_definition(subject, f"fluid.{cid}")
        except ProducedSubjectError as exc:
            raise UnsupportedBindingError(exc.kind, str(exc)) from exc
        name = safe_ident(f"{cid}_{ref.subject}")
        if name in resources.get("confluent_schema", {}):
            raise UnsupportedBindingError(
                "schema-registry-duplicate-subject",
                f"{ref.where}: subject {ref.subject!r} is produced by two exposes, or by two "
                "that name it differently only in punctuation",
            )
        resources.setdefault("confluent_subject_config", {})[name] = {
            "subject_name": ref.subject,
            "compatibility_level": (
                ref.compatibility or compatibility_fallback or ref.effective_compatibility
            ),
        }
        resources.setdefault("confluent_schema", {})[name] = _schema_body(
            contract, cid, expose, subject, name, data_format, definition
        )
