# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The cost-attribution key registry: the one place that names the keys and their value rules.

Every billable resource forge creates carries the same small set of keys, so a cloud bill can be
joined to the data product that caused it:

``fluid_product_id``
    The contract's id, exactly as written. A contract with no ``id`` gets neither this key nor the hash (no
    name, no placeholder: either would put several products under one): :data:`NO_ID_REASON`.
``fluid_product_hash``
    The SHA-256 of the UTF-8 bytes of the exact contract id, with no normalisation, cut to its
    first 12 lowercase hex characters (:func:`product_hash`). Lowercase hex, so it is a valid
    label value on every cloud. Cloud rules rewrite an id (GCP lowercases it and turns ``.`` into
    ``_``), so two ids can collapse to one label value; the hash of the exact id never does.
``fluid_env``
    The environment the run resolved, the one that chose the overlay (``--env``). Left out when
    the run resolved none: forge applies no overlay then, so naming one would be untrue.
``fluid_domain``
    The contract's ``domain``, else ``metadata.domain``; left out when it declares neither.

Each cloud writes the same values under its own rules (:func:`aws_tags`, :func:`gcp_labels`,
:func:`snowflake_tags`, :func:`databricks_tags`). Providers call :func:`tags_for` and never spell a
key themselves; ``tests/attribution/test_no_provider_spells_a_key.py`` fails when one does.

The spellings forge wrote before this registry stay, each on the cloud that carried it, for
:data:`LEGACY_KEPT_FOR` (:data:`LEGACY_SPELLINGS`).

This module is stdlib only: it is imported by the planners and by ``fluid --help``'s neighbours.
"""

from __future__ import annotations

import contextlib
import contextvars
import functools
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

#: The key set, in the order it is written.
KEY_PRODUCT_ID = "fluid_product_id"
KEY_PRODUCT_HASH = "fluid_product_hash"
KEY_ENV = "fluid_env"
KEY_DOMAIN = "fluid_domain"
CANONICAL_KEYS: Tuple[str, ...] = (KEY_PRODUCT_ID, KEY_PRODUCT_HASH, KEY_ENV, KEY_DOMAIN)
#: The keys every resource carries whatever the run and contract say. ``fluid_env`` is left out
#: of a run that resolved no environment and ``fluid_domain`` of a contract that declares none.
ALWAYS_PRESENT_KEYS: Tuple[str, ...] = (KEY_PRODUCT_ID, KEY_PRODUCT_HASH)

#: The clouds a key set is written for.
CLOUDS: Tuple[str, ...] = ("aws", "gcp", "snowflake", "databricks")

#: The hash's length in hex digits: 48 bits, so two products of a ten-thousand-product estate
#: collide with a chance of about two in ten million.
HASH_LENGTH = 12

#: Why a resource of a contract with no ``id`` carries no keys.
NO_ID_REASON = "the contract has no id"

#: How long :data:`LEGACY_SPELLINGS` stay. The release step pins the version.
LEGACY_KEPT_FOR = "two minor releases after the release that adds the attribution keys"

_environment: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "fluid_attribution_environment", default=None
)


@contextlib.contextmanager
def use_environment(env: Optional[str]) -> Iterator[None]:
    """Name the environment every key set built inside the block carries.

    A CLI command wraps its run in this with its ``--env``, so the emitters, which see only the
    resolved contract, write the environment the command was given.
    """
    token = _environment.set(str(env) if env else None)
    try:
        yield
    finally:
        _environment.reset(token)


def set_environment(env: Optional[str]) -> None:
    """Name the environment for the rest of the running command.

    For a command that learns it late (an apply finds its bundle, or the plan's own environment,
    after it started). Only valid inside :func:`environment_scoped`, which restores the
    previous value when the command ends.
    """
    _environment.set(str(env).strip() if env and str(env).strip() else None)


def environment_scoped(resolve: Any) -> Any:
    """A decorator for a command's ``run(args, ...)``: key sets built inside carry the
    environment ``resolve(args)`` returns (``None`` for none)."""

    def decorate(run: Any) -> Any:
        @functools.wraps(run)
        def scoped(args: Any, *rest: Any, **kwargs: Any) -> Any:
            with use_environment(resolve(args)):
                return run(args, *rest, **kwargs)

        return scoped

    return decorate


def command_environment(args: Any) -> Optional[str]:
    """The environment a command was given: ``--env``, else the bundle's own.

    The bundle is ``--bundle``, or the contract argument when that is a bundle. ``None`` when
    neither names one.
    """
    env = getattr(args, "env", None)
    if env and str(env).strip():
        return str(env).strip()
    bundle = getattr(args, "bundle", None)
    contract = getattr(args, "contract", None)
    candidate = bundle or contract
    if not candidate or not str(candidate).endswith((".tgz", ".tar.gz")):
        return None
    try:
        from fluid_build.forge.core.bundle import read_bundle_source

        source = read_bundle_source(Path(str(candidate))) or {}
    except Exception:  # noqa: BLE001 - the environment only labels the keys, it gates nothing
        return None
    return str(source["env"]) if source.get("env") else None


#: :func:`environment_scoped` for a command whose environment is its ``--env``.
environment_from_args = environment_scoped(lambda args: getattr(args, "env", None))


def resolve_environment(explicit: Optional[str] = None) -> Optional[str]:
    """``explicit``, else the running command's environment, else ``None``.

    The command's environment is its ``--env`` (or the bundle's own), the one that chose the
    overlay. Nothing else counts: without it forge applied no overlay and names none.
    """
    for candidate in (explicit, _environment.get()):
        if candidate and str(candidate).strip():
            return str(candidate).strip()
    return None


def product_hash(product_id: str) -> str:
    """The first :data:`HASH_LENGTH` lowercase hex characters of the SHA-256 over the UTF-8 bytes
    of the exact contract id, with no normalisation."""
    return hashlib.sha256(str(product_id).encode("utf-8")).hexdigest()[:HASH_LENGTH]


@dataclass(frozen=True)
class AttributionValues:
    """The key set of one product, before any cloud's value rules apply."""

    product_id: Optional[str]
    product_hash: Optional[str]
    env: Optional[str] = None
    domain: Optional[str] = None

    def as_dict(self) -> Dict[str, str]:
        """The keys to write: no product id or hash for a contract with no id."""
        out: Dict[str, str] = {}
        if self.product_id and self.product_hash:
            out[KEY_PRODUCT_ID] = self.product_id
            out[KEY_PRODUCT_HASH] = self.product_hash
        if self.env:
            out[KEY_ENV] = self.env
        if self.domain:
            out[KEY_DOMAIN] = self.domain
        return out


def attribution_values(contract: Mapping[str, Any], env: Optional[str] = None) -> AttributionValues:
    """The key set a resource of ``contract`` carries.

    The id is the contract's ``id`` exactly as written. The schema requires it, but an emitter
    can be handed a contract that was never validated: with no id there is no key set
    (:data:`NO_ID_REASON`), never a name or a placeholder in its place.
    """
    raw_id = contract.get("id")
    product_id = str(raw_id) if raw_id is not None and str(raw_id).strip() else None
    domain: Optional[str] = None
    metadata = contract.get("metadata")
    for candidate in (
        contract.get("domain"),
        metadata.get("domain") if isinstance(metadata, Mapping) else None,
    ):
        if candidate and str(candidate).strip():
            domain = str(candidate).strip()
            break
    return AttributionValues(
        product_id=product_id,
        product_hash=product_hash(product_id) if product_id is not None else None,
        env=resolve_environment(env),
        domain=domain,
    )


# --------------------------------------------------------------------------- value rules

#: AWS tag keys hold up to 128 characters and values up to 256, from letters, digits, spaces and
#: ``_ . : / = + - @`` (ASCII ``@``). Python's ``\w`` is Unicode-aware and so is AWS: it accepts
#: Unicode letters and digits, so those stay. Databricks Unity Catalog tags follow the same rule;
#: Databricks compute tags are stricter (:func:`databricks_compute_value`).
_AWS_DISALLOWED = re.compile(r"[^\w .:/=+\-@]", re.UNICODE)
AWS_VALUE_MAX = 256
#: GCP label values hold up to 63 characters from lowercase letters, digits, ``_`` and ``-``.
_GCP_DISALLOWED = re.compile(r"[^a-z0-9_-]")
GCP_VALUE_MAX = 63
#: A Snowflake tag value holds up to 256 characters, any of them.
SNOWFLAKE_VALUE_MAX = 256
#: A Databricks tag value holds up to 256 characters.
DATABRICKS_VALUE_MAX = 256
#: Databricks compute tags (a job's or a pipeline's ``tags``) land on cloud resource tags, and the
#: Databricks pages disagree on spaces and ``/`` (one says AWS refuses both, another allows them).
#: Forge writes only what every page accepts: letters, digits and ``_ . : = + - @``.
_COMPUTE_DISALLOWED = re.compile(r"[^\w.:=+\-@]", re.UNICODE)


def aws_value(value: Any) -> str:
    """``value`` as an AWS tag value: disallowed characters become ``_``, at most 256 characters."""
    return _AWS_DISALLOWED.sub("_", str(value))[:AWS_VALUE_MAX]


def gcp_value(value: Any) -> str:
    """``value`` as a GCP label value: lowercase, ``[a-z0-9_-]``, at most 63 characters."""
    return _GCP_DISALLOWED.sub("_", str(value).lower())[:GCP_VALUE_MAX]


def snowflake_value(value: Any) -> str:
    """``value`` as a Snowflake tag value: at most 256 characters, otherwise as written."""
    return str(value)[:SNOWFLAKE_VALUE_MAX]


def databricks_value(value: Any) -> str:
    """``value`` as a Databricks tag value: AWS characters, at most 256."""
    return _AWS_DISALLOWED.sub("_", str(value))[:DATABRICKS_VALUE_MAX]


def databricks_compute_value(value: Any) -> str:
    """``value`` as a Databricks compute-tag value: no space and no ``/``, at most 256."""
    return _COMPUTE_DISALLOWED.sub("_", str(value))[:DATABRICKS_VALUE_MAX]


_VALUE_RULES = {
    "aws": aws_value,
    "gcp": gcp_value,
    "snowflake": snowflake_value,
    "databricks": databricks_value,
}


def snowflake_tag_name(key: str) -> str:
    """The Snowflake tag a key becomes: its upper-case spelling (``FLUID_PRODUCT_ID``)."""
    return key.upper()


# --------------------------------------------------------------------------- legacy spellings


@dataclass(frozen=True)
class LegacySpelling:
    """A key forge wrote before this registry, kept on one cloud until the removal release."""

    cloud: str
    key: str
    #: What it names: ``id`` (the contract id as written), ``ident`` (the id as an OpenTofu
    #: identifier, the old ``fluid_contract`` value) or ``hyphenated`` (dots turned into hyphens).
    value_of: str
    #: Where forge wrote it.
    path: str


LEGACY_SPELLINGS: Tuple[LegacySpelling, ...] = (
    LegacySpelling("aws", "fluid_contract", "ident", "OpenTofu emitter"),
    LegacySpelling("aws", "fluid:contract:id", "id", "native planner"),
    LegacySpelling("aws", "fluid:contract_id", "id", "native scheduler"),
    LegacySpelling("gcp", "fluid_contract", "ident", "OpenTofu emitter"),
    LegacySpelling("gcp", "fluid_contract_id", "id", "native planner"),
    LegacySpelling("gcp", "fluid-contract-id", "hyphenated", "native scheduler"),
    LegacySpelling("snowflake", "FLUID_CONTRACT_ID", "id", "native metadata"),
    LegacySpelling("databricks", "fluid_product", "id", "OpenTofu emitter"),
)

#: What ``fluid_product_id`` replaces, for a deprecation notice: every old spelling, once each.
LEGACY_KEY_NAMES: Tuple[str, ...] = tuple(dict.fromkeys(s.key for s in LEGACY_SPELLINGS))

DEPRECATION_NOTE = (
    "The contract-id keys forge wrote before the attribution registry ("
    + ", ".join(LEGACY_KEY_NAMES)
    + ") are deprecated: fluid_product_id and fluid_product_hash replace them, and each cloud "
    f"keeps its old spelling for {LEGACY_KEPT_FOR}."
)


def _ident(value: str) -> str:
    # The OpenTofu identifier the old ``fluid_contract`` tag carried. Imported at call time: the
    # iac package is not a dependency of this module.
    from fluid_build.iac.naming import safe_ident

    return safe_ident(value)


def _legacy_value(spelling: LegacySpelling, values: AttributionValues) -> str:
    if spelling.value_of == "ident":
        return _ident(values.product_id)
    if spelling.value_of == "hyphenated":
        return values.product_id.replace(".", "-")
    return values.product_id


def _rule(cloud: str, compute: bool) -> Callable[[Any], str]:
    return databricks_compute_value if compute and cloud == "databricks" else _VALUE_RULES[cloud]


def legacy_tags(cloud: str, values: AttributionValues, *, compute: bool = False) -> Dict[str, str]:
    """The deprecated spellings ``cloud`` still carries, with the values forge gave them."""
    if values.product_id is None:
        return {}
    rule = _rule(cloud, compute)
    return {s.key: rule(_legacy_value(s, values)) for s in LEGACY_SPELLINGS if s.cloud == cloud}


# --------------------------------------------------------------------------- the key sets


def canonical_tags(
    cloud: str, values: AttributionValues, *, compute: bool = False
) -> Dict[str, str]:
    """The key set of ``values`` written under ``cloud``'s rules, without the old spellings.

    ``compute`` selects Databricks' compute-tag rule (a job or a pipeline) over the Unity Catalog one.
    """
    rule = _rule(cloud, compute)
    out = {key: rule(value) for key, value in values.as_dict().items()}
    if cloud == "snowflake":
        return {snowflake_tag_name(key): value for key, value in out.items()}
    return out


def tags_for(
    cloud: str,
    contract: Mapping[str, Any],
    env: Optional[str] = None,
    *,
    legacy: bool = True,
    compute: bool = False,
) -> Dict[str, str]:
    """The tags (labels, custom tags) one resource of ``contract`` carries on ``cloud``.

    The canonical key set plus, for :data:`LEGACY_KEPT_FOR`, the old spellings of that cloud. A provider merges this under its own keys and never writes one of these itself.
    """
    if cloud not in _VALUE_RULES:
        raise ValueError(f"no attribution rules for cloud {cloud!r}; known: {', '.join(CLOUDS)}")
    values = attribution_values(contract, env)
    out = canonical_tags(cloud, values, compute=compute)
    if legacy:
        out.update(legacy_tags(cloud, values, compute=compute))
    return out


def aws_tags(contract: Mapping[str, Any], env: Optional[str] = None) -> Dict[str, str]:
    """:func:`tags_for` on AWS: tag keys and values."""
    return tags_for("aws", contract, env)


def gcp_labels(contract: Mapping[str, Any], env: Optional[str] = None) -> Dict[str, str]:
    """:func:`tags_for` on GCP: label keys and values."""
    return tags_for("gcp", contract, env)


def snowflake_tags(contract: Mapping[str, Any], env: Optional[str] = None) -> Dict[str, str]:
    """:func:`tags_for` on Snowflake: tag names (upper case) and values."""
    return tags_for("snowflake", contract, env)


def databricks_tags(contract: Mapping[str, Any], env: Optional[str] = None) -> Dict[str, str]:
    """:func:`tags_for` on Databricks: Unity Catalog tag keys and values."""
    return tags_for("databricks", contract, env)


#: The label the scheduled Cloud Run service has always carried its domain under (hyphenated,
#: unlike the registry's ``fluid_domain``), kept so a bill line joined on it keeps matching.
GCP_SERVICE_DOMAIN_LABEL = "fluid-domain"
GCP_SERVICE_DOMAIN_UNKNOWN = "unknown"


def gcp_service_domain_label(contract: Mapping[str, Any]) -> Dict[str, str]:
    """``{"fluid-domain": <domain>}`` under GCP's label rule, ``unknown`` when there is none.

    The domain is the registry's: the top-level ``domain``, else ``metadata.domain``.
    """
    domain = attribution_values(contract).domain
    value = gcp_value(domain) if domain else GCP_SERVICE_DOMAIN_UNKNOWN
    return {GCP_SERVICE_DOMAIN_LABEL: value}


def databricks_compute_tags(
    contract: Mapping[str, Any], env: Optional[str] = None
) -> Dict[str, str]:
    """:func:`tags_for` on Databricks compute (a job, a pipeline): the stricter compute-tag rule."""
    return tags_for("databricks", contract, env, compute=True)


def key_set(
    cloud: str, values: Optional[AttributionValues] = None, *, legacy: bool = True
) -> Tuple[str, ...]:
    """The key names a resource on ``cloud`` is expected to carry.

    ``fluid_product_id`` and ``fluid_product_hash`` always; ``fluid_env`` and ``fluid_domain``
    when ``values`` has them.
    """
    names = list(ALWAYS_PRESENT_KEYS)
    if values is not None and values.product_id is not None:
        names = list(values.as_dict())
    elif values is not None:
        # No id: the product keys and the old spellings are required (and missing), the
        # environment and domain only when named.
        legacy = False
        names = list(ALWAYS_PRESENT_KEYS) + [k for k in values.as_dict() if k not in names]
    keys_out = [snowflake_tag_name(k) if cloud == "snowflake" else k for k in names]
    if legacy:
        keys_out += [s.key for s in LEGACY_SPELLINGS if s.cloud == cloud]
    return tuple(keys_out)


def missing_keys(
    cloud: str,
    carried: Mapping[str, Any],
    values: Optional[AttributionValues] = None,
    *,
    legacy: bool = True,
) -> Tuple[str, ...]:
    """The keys of :func:`key_set` that ``carried`` lacks, in key-set order."""
    return tuple(k for k in key_set(cloud, values, legacy=legacy) if k not in carried)


__all__ = [
    "ALWAYS_PRESENT_KEYS",
    "CANONICAL_KEYS",
    "CLOUDS",
    "DEPRECATION_NOTE",
    "LEGACY_KEPT_FOR",
    "NO_ID_REASON",
    "LEGACY_KEY_NAMES",
    "LEGACY_SPELLINGS",
    "AttributionValues",
    "LegacySpelling",
    "attribution_values",
    "aws_tags",
    "aws_value",
    "canonical_tags",
    "GCP_SERVICE_DOMAIN_LABEL",
    "GCP_SERVICE_DOMAIN_UNKNOWN",
    "gcp_service_domain_label",
    "databricks_compute_tags",
    "databricks_compute_value",
    "databricks_tags",
    "databricks_value",
    "command_environment",
    "environment_from_args",
    "environment_scoped",
    "gcp_labels",
    "gcp_value",
    "key_set",
    "legacy_tags",
    "missing_keys",
    "product_hash",
    "resolve_environment",
    "set_environment",
    "snowflake_tag_name",
    "snowflake_tags",
    "snowflake_value",
    "tags_for",
    "use_environment",
]
