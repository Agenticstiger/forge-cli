# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The ``attribution`` block of ``plan.json`` and ``MANIFEST.json``.

The block is what lets a reader of the bill check forge's work without running forge: the key set
and the value each cloud was given, every billable resource with the keys it carries, and every
resource that cannot carry them, with the reason. It is built from the same IaC emitters
``fluid apply`` runs, so it describes what apply would create, not what a doc says it should.

``attribution-1.json`` (``fluid_build/schemas``) is its JSON Schema. The block only gains fields
within version 1.
"""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar
from functools import lru_cache
from importlib import resources as importlib_resources
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

from fluid_build.attribution import carriers
from fluid_build.attribution import keys as attr_keys

#: The block's version, and the URL its ``$schema`` names.
BLOCK_VERSION = "1.0"
SCHEMA_URL = "https://agenticstiger.github.io/forge_docs/schemas/attribution-1.json"
SCHEMA_RESOURCE = "attribution-1.json"

#: The IaC plugin that emits each cloud's resources.
_PLUGIN_OF_CLOUD = {c: c for c in attr_keys.CLOUDS}


@lru_cache(maxsize=1)
def block_schema() -> Dict[str, Any]:
    """The JSON Schema of the block, as committed under ``fluid_build/schemas``."""
    text = (
        importlib_resources.files("fluid_build.schemas")
        .joinpath(SCHEMA_RESOURCE)
        .read_text(encoding="utf-8")
    )
    return json.loads(text)


def _carried(body: Mapping[str, Any], field: str) -> Dict[str, str]:
    value = body.get(field)
    return {str(k): v for k, v in value.items()} if isinstance(value, Mapping) else {}


def _attribution_subset(cloud: str, carried: Mapping[str, Any]) -> Dict[str, Any]:
    """The canonical keys ``carried`` holds. The deprecated spellings are listed once, under
    ``deprecated``, not on every line (a Glue parameter named like one holds a document)."""
    known = {
        attr_keys.snowflake_tag_name(k) if cloud == "snowflake" else k
        for k in attr_keys.CANONICAL_KEYS
    }
    return {k: carried[k] for k in sorted(carried) if k in known}


def _association_tags(
    cloud: str, resources: Mapping[str, Mapping[str, Mapping[str, Any]]]
) -> List[Tuple[str, Dict[str, str]]]:
    """``(serialised body, {key: value})`` per association resource, for reference matching."""
    out: List[Tuple[str, Dict[str, str]]] = []
    tag_names: Dict[str, str] = {}
    for tag_type in carriers.DEFINITION_TYPES.get(cloud, ()):
        for name, body in (resources.get(tag_type) or {}).items():
            tag_names[name] = str(body.get("name") or name)
    for assoc_type in carriers.ASSOCIATION_TYPES.get(cloud, ()):
        for body in (resources.get(assoc_type) or {}).values():
            if not isinstance(body, Mapping):
                continue
            key = body.get("tag_key") or body.get("key")
            if key is None:
                tag_id = str(body.get("tag_id") or "")
                for name, tag_name in tag_names.items():
                    if f"snowflake_tag.{name}." in tag_id:
                        key = tag_name
            value = body.get("tag_value", body.get("value"))
            if key is not None and value is not None:
                out.append((json.dumps(body, sort_keys=True, default=str), {str(key): str(value)}))
    return out


def _expects_legacy(cloud: str, field: str, resource_type: str = "") -> bool:
    """Whether a carrier holds the deprecated spellings too.

    They stay where forge wrote them: tags, labels and custom tags, and Snowflake's tag
    associations. A Glue table's parameters and a Unity Catalog tag never had them.
    """
    if resource_type in carriers.LEGACY_EXEMPT.get(cloud, {}):
        return False
    return field in (carriers.FIELD_TAGS, carriers.FIELD_LABELS, carriers.FIELD_CUSTOM_TAGS) or (
        cloud == "snowflake"
    )


def classify_resources(
    cloud: str,
    resources: Mapping[str, Mapping[str, Mapping[str, Any]]],
    values: Optional[attr_keys.AttributionValues] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Sort one plugin's emitted resources into carriers, non-carriers and the unclassified.

    ``resources`` is ``plugin.emit(...)``: resource type to ``{name: body}``. A carrier line lists
    the attribution keys it carries (``tags``) and the keys ``values`` names that it lacks
    (``missing``). A
    resource type the carrier table does not know is returned under ``unclassified``: the block
    shows the gap and the cross-provider test fails on it.
    """
    associations = _association_tags(cloud, resources)
    # Snowflake tags live in a schema the product itself creates: with none, nothing is tagged.
    no_tag_home = cloud == "snowflake" and not resources.get("snowflake_tag")
    billable: List[Dict[str, Any]] = []
    uncarried: List[Dict[str, Any]] = []
    unclassified: List[Dict[str, Any]] = []
    for rtype in sorted(resources):
        for name in sorted(resources[rtype]):
            body = resources[rtype][name]
            address = f"{rtype}.{name}"
            field = carriers.carrier_field(cloud, rtype)
            if field is not None:
                if field == carriers.FIELD_ASSOCIATION:
                    ref = f"{rtype}.{name}."
                    carried: Dict[str, Any] = {}
                    for text, tag in associations:
                        if ref in text:
                            carried.update(tag)
                else:
                    carried = _carried(body if isinstance(body, Mapping) else {}, field)
                line = {
                    "provider": cloud,
                    "type": rtype,
                    "address": address,
                    "carrier": field,
                    "tags": _attribution_subset(cloud, carried),
                }
                line["missing"] = list(
                    attr_keys.missing_keys(
                        cloud, carried, values, legacy=_expects_legacy(cloud, field, rtype)
                    )
                )
                if values is not None and values.product_id is None:
                    line["reason"] = attr_keys.NO_ID_REASON
                elif line["missing"] and no_tag_home:
                    line["reason"] = NO_TAG_HOME_REASON
                billable.append(line)
                continue
            reason = carriers.cannot_carry_reason(cloud, rtype)
            if reason is not None:
                uncarried.append(
                    {"provider": cloud, "type": rtype, "address": address, "reason": reason}
                )
            else:
                unclassified.append({"provider": cloud, "type": rtype, "address": address})
    return {"billable": billable, "uncarried": uncarried, "unclassified": unclassified}


#: True while this context builds a block. The filter below drops the records of this context
#: only, so another thread's logs (an error in a server process) are never lost.
_QUIET: ContextVar[bool] = ContextVar("fluid_attribution_quiet", default=False)


class _QuietWhileBuilding(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _QUIET.get()


_QUIET_FILTER = _QuietWhileBuilding()


def _silence_fluid_loggers() -> None:
    """Put the filter on every ``fluid_build`` logger that exists (adding it twice is a no-op)."""
    for name, candidate in list(logging.root.manager.loggerDict.items()):
        if name.startswith("fluid_build") and isinstance(candidate, logging.Logger):
            candidate.addFilter(_QUIET_FILTER)


#: Why a Snowflake object carries no key: the product owns no schema to hold the tags.
NO_TAG_HOME_REASON = (
    "the product creates no schema of its own to hold the tags; a shared or referenced schema "
    "is never tagged, because tag names are fixed and a second product would collide"
)

#: What a cloud whose emitter refused the contract records in the block. A fixed sentence: the
#: block sits under ``planDigest``, so it cannot name the exception or the machine.
REFUSED_REASON = "the emitter refused the contract"

#: Why a cloud has no ``clouds`` entry at all: it is not installed here. Reported to the caller
#: through ``notes`` and never written to the block, so the same contract digests the same on a
#: machine that has the emitter and one that has not.
_NOT_INSTALLED = "the {cloud} emitter is not installed, so its resources are not in the block"


def _emit(
    cloud: str,
    contract: Mapping[str, Any],
    actions: Iterable[Mapping[str, Any]],
) -> Tuple[Optional[Mapping[str, Mapping[str, Mapping[str, Any]]]], Optional[str]]:
    """The plugin's resources for ``contract``, or ``(None, why not)``.

    ``why not`` is :data:`REFUSED_REASON` for a refusal and ``None`` for a missing plugin.
    """
    from fluid_build.iac import get_iac_plugin

    plugin = get_iac_plugin(_PLUGIN_OF_CLOUD[cloud])
    if plugin is None:
        return None, None
    # The emitters warn about plan ops they do not translate; ``fluid apply`` says so when it
    # runs them, so building the block must not repeat that on every ``fluid plan``.
    _silence_fluid_loggers()
    token = _QUIET.set(True)
    try:
        return plugin.emit(contract, list(actions)), None
    except Exception as exc:  # noqa: BLE001 - a refusal here is reported, apply raises it
        return None, REFUSED_REASON
    finally:
        _QUIET.reset(token)


def build_attribution_block(
    contract: Mapping[str, Any],
    actions: Iterable[Mapping[str, Any]] = (),
    env: Optional[str] = None,
    *,
    source: Any = None,
    provider: Optional[str] = None,
    notes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """The ``attribution`` block for ``contract``: what each cloud's emitter would tag.

    Only the emitters of the clouds the contract declares run (:func:`_clouds_to_emit`).

    ``actions`` is the native plan, which an emitter uses for its schedule resources; only the
    emitter of ``provider`` receives it (the others would warn about ops that are not theirs).
    ``source`` is the contract file, bundle or plan the command was given, so a relative path in
    the contract (a dbt repository) resolves as ``apply`` resolves it. ``env`` is the
    environment every emitter writes. The result is deterministic: the same contract, plan and
    environment give the same bytes. What depends on this machine (an emitter that is not
    installed) is appended to ``notes`` and kept out of the block, which ``planDigest`` covers.
    """
    from fluid_build.iac.source import contract_source, source_contract_file

    resolved_env = attr_keys.resolve_environment(env)
    with attr_keys.use_environment(resolved_env), contract_source(source_contract_file(source)):
        return _build(contract, list(actions), resolved_env, provider, notes)


def _clouds_to_emit(contract: Mapping[str, Any], provider: Optional[str]) -> Tuple[str, ...]:
    """The clouds whose emitter builds the block, in :data:`attr_keys.CLOUDS` order.

    Those the contract declares (``binding.platform`` or ``provider`` on an expose, the root
    binding or a build, as ``fluid generate iac`` detects them) and ``provider``. Apply runs no
    other cloud's emitter, so another one's resources would be listed for a bill that never has
    them, and its import and emit would be paid on every plan. A contract that declares no
    platform at all and names no provider gets every cloud's emitter, as the block has no other
    way to tell what it targets, and so does one whose bindings cannot be read.
    """
    from fluid_build.iac.provider_match import detect_clouds

    try:
        named = set(detect_clouds(contract))
    except (AttributeError, TypeError):
        # A binding that is not an object (schema-invalid): each emitter reports it as before.
        return attr_keys.CLOUDS
    if provider:
        named.add(provider)
    if not named:
        return attr_keys.CLOUDS
    return tuple(cloud for cloud in attr_keys.CLOUDS if cloud in named)


def _build(
    contract: Mapping[str, Any],
    actions: List[Mapping[str, Any]],
    env: Optional[str],
    provider: Optional[str],
    notes: Optional[List[str]] = None,
) -> Dict[str, Any]:
    values = attr_keys.attribution_values(contract, env)
    clouds: Dict[str, Any] = {}
    billable: List[Dict[str, Any]] = []
    uncarried: List[Dict[str, Any]] = []
    unclassified: List[Dict[str, Any]] = []
    for cloud in _clouds_to_emit(contract, provider):
        emitted, problem = _emit(cloud, contract, actions if cloud == provider else ())
        if emitted is None:
            if problem is None:
                if notes is not None:
                    notes.append(_NOT_INSTALLED.format(cloud=cloud))
                continue
            clouds[cloud] = {"status": "unavailable", "reason": problem}
            continue
        if not emitted:
            continue
        sorted_lines = classify_resources(cloud, emitted, values)
        billable += sorted_lines["billable"]
        uncarried += sorted_lines["uncarried"]
        unclassified += sorted_lines["unclassified"]
        clouds[cloud] = {
            "status": "emitted",
            "values": attr_keys.canonical_tags(cloud, values),
            "legacy": attr_keys.legacy_tags(cloud, values),
        }
        if cloud == "databricks":
            # A job's and a pipeline's tags use the stricter compute rule (no space, no ``/``),
            # so the values they carry can differ from the Unity Catalog ones above.
            clouds[cloud]["computeValues"] = attr_keys.canonical_tags(cloud, values, compute=True)
            clouds[cloud]["computeLegacy"] = attr_keys.legacy_tags(cloud, values, compute=True)
    block: Dict[str, Any] = {
        "$schema": SCHEMA_URL,
        "version": BLOCK_VERSION,
        "keys": list(attr_keys.CANONICAL_KEYS),
        "product": {k: v for k, v in values.as_dict().items()},
        "deprecated": {
            "note": attr_keys.DEPRECATION_NOTE,
            "keptFor": attr_keys.LEGACY_KEPT_FOR,
            "keys": {
                cloud: [s.key for s in attr_keys.LEGACY_SPELLINGS if s.cloud == cloud]
                for cloud in attr_keys.CLOUDS
            },
        },
        "clouds": clouds,
        "resources": billable,
        "uncarried": uncarried,
    }
    if values.product_id is None:
        block["unattributed"] = attr_keys.NO_ID_REASON
    if unclassified:
        block["unclassified"] = unclassified
    return block


def untagged_warning(block: Mapping[str, Any]) -> Optional[str]:
    """One sentence naming the product when billable resources lack the keys, else ``None``."""
    lines = [line for line in block.get("resources", ()) if line.get("missing")]
    if not lines:
        return None
    product = (block.get("product") or {}).get("fluid_product_id")
    who = f"product {product!r}" if product else "this contract"
    sample = ", ".join(line["address"] for line in lines[:3])
    reasons = sorted({line["reason"] for line in lines if line.get("reason")})
    why = f": {reasons[0]}" if len(reasons) == 1 else ""
    more = f" and {len(lines) - 3} more" if len(lines) > 3 else ""
    return (
        f"{len(lines)} billable resource(s) of {who} will carry no cost-attribution keys "
        f"({sample}{more}){why}"
    )


def block_json(block: Mapping[str, Any]) -> str:
    """The block as canonical JSON (sorted keys, no spaces), the form the digests cover."""
    return json.dumps(block, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


__all__ = [
    "BLOCK_VERSION",
    "NO_TAG_HOME_REASON",
    "REFUSED_REASON",
    "SCHEMA_URL",
    "block_json",
    "block_schema",
    "build_attribution_block",
    "classify_resources",
    "untagged_warning",
]
