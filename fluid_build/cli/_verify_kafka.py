# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``fluid verify`` of a Kafka topic expose: the schema its registry subject holds.

Read only, and no Kafka client in core: the broker is never dialled here (only ``tofu`` talks
to it, in ``fluid apply`` and in ``fluid diff --provider kafka`` / ``fluid verify
--state-drift``, which compare the topic's settings with the apply's refreshed state). What
verify can read without a client of its own is the registry, over the read-only REST client
the consumed-subject check uses (``schema_registry/clients.py``): the latest version of the
topic's value subject, compared with the columns ``contract.schema`` declares. Both sides
pass through the registry's format first (``compare.normalize``), so what is compared is what
the format can carry.

A topic with no registry block has nothing readable: ``unsupported``, saying where its
settings are compared. The credential is the operator's ``SCHEMA_REGISTRY_API_KEY`` and
``SCHEMA_REGISTRY_API_SECRET``, and goes only to the registry the operator named in
``SCHEMA_REGISTRY_REST_ENDPOINT``: a contract that names another registry is read without it.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from fluid_build.cli.console import cprint, cprint_literal

#: What a result's ``kind`` says, for the renderer.
KIND = "kafka_topic"


def is_kafka_topic_binding(binding: Any) -> bool:
    """A ``platform: kafka`` binding of ``format: kafka_topic`` (the shape the kafka plugin owns)."""
    from fluid_build.iac.provider_match import is_cloud

    return (
        isinstance(binding, Mapping)
        and is_cloud(binding, "kafka")
        and str(binding.get("format") or "").lower() == "kafka_topic"
    )


def _same_host(a: Optional[str], b: Optional[str]) -> bool:
    if not a or not b:
        return False
    host_a, host_b = urlsplit(a), urlsplit(b)
    return (host_a.hostname or "").lower() == (host_b.hostname or "").lower() and (
        host_a.port == host_b.port
    )


def _credential(url: str, environ: Mapping[str, str]) -> Optional[str]:
    """``key:secret`` of the operator, only for the registry the operator named."""
    from fluid_build.schema_registry.policy import (
        TOFU_REGISTRY_ENDPOINT_ENV,
        TOFU_REGISTRY_KEY_ENV,
        TOFU_REGISTRY_SECRET_ENV,
    )

    key, secret = environ.get(TOFU_REGISTRY_KEY_ENV), environ.get(TOFU_REGISTRY_SECRET_ENV)
    if not (key and secret) or not _same_host(environ.get(TOFU_REGISTRY_ENDPOINT_ENV), url):
        return None
    return f"{key}:{secret}"


def _unsupported(topic: str, why: str) -> Dict[str, Any]:
    return {
        "status": "unsupported",
        "target": topic,
        "error": (
            f"{why}. The topic's settings are compared with the apply's state by "
            "`fluid verify --state-drift` and `fluid diff --provider kafka`; verify dials no broker."
        ),
    }


def _shape(column: Mapping[str, Any]) -> str:
    """A column without its name and nullability: its type with every nested field and element."""
    import json

    return json.dumps(
        {k: v for k, v in column.items() if k not in ("name", "required")},
        sort_keys=True,
        default=str,
    )


def _shown(column: Mapping[str, Any]) -> str:
    """The type as a message shows it: the bare type name, or the nested shape when it has one."""
    nested = {k: v for k, v in column.items() if k not in ("name", "required", "type")}
    return str(column.get("type")) if not nested else _shape(column)


def _diff(declared: List[Mapping[str, Any]], registered: List[Mapping[str, Any]]) -> Dict[str, Any]:
    """Columns the contract declares against the ones the subject holds, by name."""
    held = {str(c["name"]): c for c in registered}
    wanted = {str(c["name"]): c for c in declared}
    matching: List[str] = []
    missing: List[Dict[str, Any]] = []
    types: List[Dict[str, Any]] = []
    modes: List[Dict[str, Any]] = []
    for name, column in wanted.items():
        found = held.get(name)
        if found is None:
            missing.append({"field": name, "expected": {"type": column.get("type")}})
            continue
        matching.append(name)
        if _shape(found) != _shape(column):
            types.append({"field": name, "expected": _shown(column), "actual": _shown(found)})
        if bool(found.get("required")) != bool(column.get("required")):
            modes.append(
                {
                    "field": name,
                    "expected": "required" if column.get("required") else "nullable",
                    "actual": "required" if found.get("required") else "nullable",
                }
            )
    extra = [
        {"field": name, "actual": {"type": column.get("type")}}
        for name, column in held.items()
        if name not in wanted
    ]
    return {
        "matching": matching,
        "missing": missing,
        "extra": extra,
        "type_mismatches": types,
        "mode_mismatches": modes,
        "total_expected": len(wanted),
        "total_actual": len(held),
    }


class Unavailable(Exception):
    """The registry subject cannot be read: ``status`` is ``unsupported`` (nothing to read) or
    ``error`` (could not look), and ``absent`` is true when the subject is not registered."""

    def __init__(self, status: str, message: str, *, absent: bool = False) -> None:
        super().__init__(message)
        self.status = status
        self.absent = absent


@dataclass
class Registered:
    """The latest version of a topic's value subject, beside the columns the contract declares."""

    topic: str
    ref: Any
    held: Any
    data_format: str
    #: Both sides as the registry's format carries them (``compare.normalize``).
    declared: List[Mapping[str, Any]]
    registered: List[Mapping[str, Any]]


def _confluent_client(url: str, secret: Optional[str]) -> Any:
    """The read-only registry client; it holds a credential only when there is one."""
    from fluid_build.schema_registry.clients import ConfluentRegistry

    return ConfluentRegistry(url) if secret is None else ConfluentRegistry(url, credential=secret)


def _readable_subject(
    expose_name: str, expose: Mapping[str, Any], contract: Mapping[str, Any], env: Mapping[str, str]
) -> Tuple[Any, str]:
    """``(subject, registry format)`` of the topic's Confluent value subject, if it may be read.

    Raises:
        Unavailable: no such subject is declared, the egress rules refuse its registry, or its
            format is neither json nor avro.
    """
    from fluid_build.schema_registry.policy import subject_findings
    from fluid_build.schema_registry.reference import RegistryShapeError, produced_subjects
    from fluid_build.schema_registry.schemas import registry_format

    try:
        subjects = [
            s
            for s in produced_subjects(contract)
            if s.owner == str(expose.get("exposeId") or expose_name)
        ]
    except RegistryShapeError as exc:
        raise Unavailable("error", str(exc)) from None
    subject = next((s for s in subjects if s.ref.kind == "confluent"), None)
    if subject is None:
        raise Unavailable("unsupported", "No Confluent registry subject is declared for this topic")
    blocked = [m for _severity, m in subject_findings(subject, stage="plan", environ=env)]
    if blocked:
        # The egress rules say this registry is not read from here: not checked, as before.
        raise Unavailable("unsupported", "Not read: " + "; ".join(blocked))
    expected = registry_format(subject.format)
    if expected is None:
        raise Unavailable(
            "unsupported", f"The topic's format {subject.format!r} is not json or avro"
        )
    return subject, expected


def read_registered(
    expose_name: str,
    expose: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
    environ: Optional[Mapping[str, str]] = None,
    open_client: Optional[Callable[[str, Optional[str]], Any]] = None,
) -> Registered:
    """Read the value subject of one topic expose, read only.

    ``open_client(url, credential)`` replaces the read-only registry client (tests).

    Raises:
        Unavailable: nothing to read, the egress rules refuse the registry, or it could not
            be read or understood.
    """
    from fluid_build.schema_registry.clients import RegistryError, parse_schema
    from fluid_build.schema_registry.compare import normalize
    from fluid_build.schema_registry.schemas import UnsupportedSchema, writer_columns

    env = os.environ if environ is None else environ
    location = (expose.get("binding") or {}).get("location") or {}
    topic = str(location.get("topic") or expose_name)
    subject, expected = _readable_subject(expose_name, expose, contract, env)
    ref = subject.ref
    client = (open_client or _confluent_client)(str(ref.url), _credential(str(ref.url), env))
    try:
        held = client.get_version(ref.subject, "latest")
        if held.data_format != expected:
            raise Unavailable(
                "error",
                f"subject {ref.subject!r} version {held.version} holds a {held.data_format} "
                f"schema, and the topic's format reads {expected}",
            )
        registered = writer_columns(parse_schema(held.schema), held.data_format)[0]
        declared = normalize(list(subject.columns), expected)
    except RegistryError as exc:
        absent = exc.code in (40401, 40402) or exc.code == 404
        raise Unavailable(
            "error", f"subject {ref.subject!r} could not be read: {exc}", absent=absent
        ) from None
    except (UnsupportedSchema, ValueError, KeyError, TypeError) as exc:
        raise Unavailable(
            "error",
            f"subject {ref.subject!r} could not be compared ({type(exc).__name__}: {exc})",
        ) from None
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()
    return Registered(topic, ref, held, expected, declared, registered)


def verify_kafka_expose(
    expose_name: str,
    expose: Mapping[str, Any],
    *,
    contract: Mapping[str, Any],
    environ: Optional[Mapping[str, str]] = None,
    open_client: Optional[Callable[[str, Optional[str]], Any]] = None,
) -> Dict[str, Any]:
    """The verify result of one Kafka topic expose."""
    location = (expose.get("binding") or {}).get("location") or {}
    topic = str(location.get("topic") or expose_name)
    try:
        read = read_registered(
            expose_name, expose, contract=contract, environ=environ, open_client=open_client
        )
    except Unavailable as exc:
        if exc.absent:
            # Not registered yet: apply registers it, as ``fluid diff`` says.
            return _unsupported(topic, "The topic's subject is not registered yet")
        if exc.status == "unsupported":
            return _unsupported(topic, str(exc))
        return {"status": "error", "target": topic, "error": str(exc)}
    return _result(topic, read.ref, read.held, _diff(read.declared, read.registered))


def _result(topic: str, ref: Any, held: Any, diff: Mapping[str, Any]) -> Dict[str, Any]:
    from fluid_build.cli._verify_dimensions import schema_dimensions
    from fluid_build.cli.verify import assess_drift_severity

    severity = assess_drift_severity(
        missing_fields=diff["missing"],
        extra_fields=diff["extra"],
        type_mismatches=diff["type_mismatches"],
        mode_mismatches=diff["mode_mismatches"],
        region_match=True,
    )
    dimensions = {
        **schema_dimensions(diff),
        "constraints": {
            "status": "pass" if not diff["mode_mismatches"] else "fail",
            "mismatches": diff["mode_mismatches"],
        },
        "location": {
            "status": "pass",
            "actual": topic,
            "message": (
                f"the registry holds subject {ref.subject!r} version {held.version}; the "
                "broker is not dialled (`fluid verify --state-drift` compares the topic with "
                "the state)"
            ),
        },
    }
    clean = severity["level"] == "SUCCESS"
    return {
        "status": "match" if clean else "mismatch",
        "kind": KIND,
        "target": topic,
        "severity": severity,
        "dimensions": dimensions,
        "metadata": {"subject": ref.subject, "version": held.version},
    }


def _render_structure(structure: Mapping[str, Any]) -> None:
    cprint("\n   🔍 Schema structure")
    if structure.get("status") == "pass":
        cprint_literal(
            f"      ✅ PASS - all {len(structure.get('matching_fields', []))} declared columns "
            "are in the subject"
        )
        return
    missing = ", ".join(str(f["field"]) for f in structure.get("missing_fields", []))
    extra = ", ".join(str(f["field"]) for f in structure.get("extra_fields", []))
    cprint("      ❌ FAIL - the subject and the contract differ")
    if missing:
        cprint_literal(f"         Missing in the subject: {missing}")
    if extra:
        cprint_literal(f"         Extra in the subject: {extra}")


def _render_mismatches(heading: str, dimension: Mapping[str, Any]) -> None:
    cprint(f"\n   🔍 {heading}")
    found = dimension.get("mismatches") or []
    if dimension.get("status") == "pass":
        cprint("      ✅ PASS")
        return
    cprint(f"      ❌ FAIL - {len(found)} mismatch(es)")
    for item in found:
        cprint_literal(
            f"         ≠ {item['field']}: expected {item['expected']}, found {item['actual']}"
        )


def render(result: Mapping[str, Any]) -> None:
    """The console view of one result (a registry is read, so there is no row count)."""
    severity = result.get("severity") or {}
    dimensions = result.get("dimensions") or {}
    metadata = result.get("metadata") or {}
    cprint_literal(
        f"\n   {severity.get('symbol', '⚪')} Severity: {severity.get('level', 'UNKNOWN')} "
        f"(Impact: {severity.get('impact', 'UNKNOWN')})"
    )
    cprint_literal(
        f"   Registry subject: {metadata.get('subject')} (version {metadata.get('version')})"
    )
    _render_structure(dimensions.get("structure") or {})
    _render_mismatches("Data types", dimensions.get("types") or {})
    _render_mismatches("Constraints", dimensions.get("constraints") or {})
    cprint("\n   🔍 Topic")
    cprint_literal(f"      ⚪ {(dimensions.get('location') or {}).get('message', '')}")
    cprint_literal(f"\n   💡 Remediation: {severity.get('remediation', 'UNKNOWN')}")
