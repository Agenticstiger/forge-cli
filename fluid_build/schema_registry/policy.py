# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a registry request may go, and with which credential: the existing egress rules.

Nothing new is invented here. A Confluent registry's host goes through the deployment
host policy (``build_runners/_deployment_host_policy.py``, ``FLUID_ACQUISITION_DEPLOYMENT_
HOST_ALLOWLIST``) and a credential through the secret-ref policy (``secrets/policy.py``,
``NAME@host`` in ``FLUID_ACQUISITION_SECRET_REF_ALLOWLIST``), with the severities of
founder decision #818 (2026-11-04):

* a missing operator entry is a WARNING at ``fluid validate`` and an ERROR at plan;
* a non-https credential destination and a link-local host are errors at every stage.

Who sends what:

* ``fluid plan`` reads a consumed Confluent subject from this process with no
  credential. The host keeps the deployment host policy: link-local never, a public
  host only when listed, judged again on the address each request is pinned to.
  A subject with ``auth`` is not read at plan: a contract secret is fetched only by
  apply (``secrets/policy.py::NEVER_RESOLVE_STAGES``), so plan says it did not check it.
* OpenTofu registers a produced Confluent subject with the operator's
  ``SCHEMA_REGISTRY_API_KEY`` / ``SCHEMA_REGISTRY_API_SECRET``, sent to the contract's
  ``url``. So that host must be https, listed, and granted the secret
  (``SCHEMA_REGISTRY_API_SECRET@host``); a loopback registry is this machine and
  needs neither.
* The Glue Schema Registry authenticates with IAM through the AWS SDK: no secret, no
  contract-named host, so no entry.

Messages name hosts and variables, never values.
"""

from __future__ import annotations

from typing import Any, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from .reference import RegistryRef, RegistryShapeError, Subject

#: The variables the confluentinc/confluent provider reads the registry credential from.
TOFU_REGISTRY_SECRET_ENV = "SCHEMA_REGISTRY_API_SECRET"  # pragma: allowlist secret - a name
TOFU_REGISTRY_KEY_ENV = "SCHEMA_REGISTRY_API_KEY"  # pragma: allowlist secret - a name
#: The provider-level registry endpoint OpenTofu registers produced subjects in.
TOFU_REGISTRY_ENDPOINT_ENV = "SCHEMA_REGISTRY_REST_ENDPOINT"

Finding = Tuple[str, str]  # (severity, message), severity "error" | "warning"


def _missing_entry(stage: str) -> str:
    """#818: a missing operator entry warns at validate and refuses everywhere else."""
    return "warning" if stage == "validate" else "error"


def _host(url: str) -> Optional[str]:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def static_host_findings(ref: RegistryRef) -> List[Finding]:
    """What fails at every stage, read from the URL alone: scheme, host, link-local."""
    from fluid_build.build_runners._deployment_host_policy import BAD_NAME, host_verdict

    verdict = host_verdict(ref.url, operator_supplied=True)
    if verdict is None:
        return []
    if verdict.code == "link-local":
        why = (
            f"host {verdict.host!r} is link-local, unspecified or a cloud metadata endpoint; "
            "this is refused even with an allowlist entry"
        )
    elif verdict.code == "scheme":
        why = f"its scheme is {verdict.scheme or 'missing'}; it must be http:// or https://"
    elif verdict.code == "bad-name":
        why = f"host {verdict.host!r} {BAD_NAME}"
    else:
        why = "it has no host"
    return [("error", f"{ref.where}.url: the registry may not be used: {why}")]


def resolved_host_findings(ref: RegistryRef, environ: Optional[Mapping[str, str]]) -> List[Finding]:
    """The DNS-scoped host rule for a request this process sends (plan only)."""
    from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV, host_verdict

    verdict = host_verdict(ref.url, environ=environ)
    if verdict is None:
        return []
    if verdict.code in ("public", "mixed"):
        return [
            (
                "error",
                f"{ref.where}.url: host {verdict.host!r} is public and not in {ALLOWLIST_ENV}. "
                "If this registry is yours, the operator lists its host there (no port).",
            )
        ]
    return static_host_findings(ref)


def credential_host_findings(
    ref: RegistryRef, variable: str, stage: str, environ: Optional[Mapping[str, str]]
) -> List[Finding]:
    """A host that receives ``variable``: https, listed, and granted ``variable@host``."""
    from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV, is_listed
    from fluid_build.secrets.policy import ALLOWLIST_ENV as GRANTS_ENV
    from fluid_build.secrets.policy import is_loopback, variable_allowed

    host = _host(ref.url or "")
    if not host or is_loopback(host):
        return []
    findings: List[Finding] = []
    if urlsplit(ref.url or "").scheme != "https":
        findings.append(
            ("error", f"{ref.where}.url: a registry credential is sent over https only")
        )
    severity = _missing_entry(stage)
    if not is_listed(host, environ):
        findings.append(
            (
                severity,
                f"{ref.where}.url: host {host!r} receives the registry credential and is not "
                f"in {ALLOWLIST_ENV}; the operator lists it there (no port)",
            )
        )
    if not variable_allowed(variable, host, environ=environ):
        findings.append(
            (
                severity,
                f"{ref.where}: {variable} may not be sent to {host!r}; the operator grants it "
                f"with {variable}@{host} in {GRANTS_ENV}",
            )
        )
    return findings


def secret_ref_findings(
    ref: RegistryRef,
    stage: str,
    environ: Optional[Mapping[str, str]],
    url: Optional[str] = None,
) -> List[Finding]:
    """A consumed subject's ``auth.secretRef``: https, and the operator's ``NAME@host`` grant.

    ``url`` is where the credential goes (``RegistryKind.credential_url``), the
    registry's ``url`` when not given.
    """
    from fluid_build.secrets.errors import SecretError
    from fluid_build.secrets.policy import (
        check_prefix,
        check_scheme,
        is_loopback,
        refuse_unless_allowed,
    )
    from fluid_build.secrets.ref import parse_secret_ref

    try:
        secret = parse_secret_ref(ref.secret_ref)
    except (SecretError, ValueError):
        return [("error", f"{ref.where}.auth.secretRef: not a secret reference")]
    target = ref.url if url is None else url
    host = _host(target or "")
    findings: List[Finding] = []
    if urlsplit(target or "").scheme != "https" and not is_loopback(host):
        findings.append(
            ("error", f"{ref.where}.url: a registry credential is sent over https only")
        )
    try:
        check_scheme(secret, environ)
        check_prefix(secret, environ)
        refuse_unless_allowed(secret, host=host, environ=environ)
    except SecretError as exc:
        findings.append((_missing_entry(stage), f"{ref.where}.auth.secretRef: {exc}"))
    from fluid_build.build_runners._deployment_host_policy import ALLOWLIST_ENV, is_listed

    if host and not is_loopback(host) and not is_listed(host, environ):
        findings.append(
            (
                _missing_entry(stage),
                f"{ref.where}.url: host {host!r} receives the registry credential and is not "
                f"in {ALLOWLIST_ENV}; the operator lists it there (no port)",
            )
        )
    return findings


def subject_findings(
    subject: Subject, *, stage: str, environ: Optional[Mapping[str, str]] = None
) -> List[Finding]:
    """The egress findings for one subject at ``stage`` (``validate``, ``plan``, ``apply``).

    :func:`floor_findings` first, for every kind, then what the kind adds
    (``RegistryKind.egress_findings``): a kind can add rules, never remove the floor.
    A finding the kind repeats from the floor is listed once.
    """
    from .kinds import get_kind

    findings = floor_findings(subject, stage=stage, environ=environ)
    floor = set(findings)
    kind_findings = get_kind(subject.ref.kind).egress_findings(
        subject, stage=stage, environ=environ
    )
    findings.extend(f for f in kind_findings if f not in floor)
    return findings


def floor_findings(
    subject: Subject, *, stage: str, environ: Optional[Mapping[str, str]] = None
) -> List[Finding]:
    """The egress rules forge applies to every registry kind, whatever the kind adds.

    A kind's ``egress_findings`` only adds to these, so a kind that returns ``[]``
    still cannot send a contract credential over http, to a link-local host or to an
    ungranted host (review D1 on #926), with the #818 severities:

    * a contract-named ``url``: scheme, host and link-local (:func:`static_host_findings`),
      an error at every stage;
    * a consumed subject's ``auth.secretRef``: the credential URL its kind names
      (``RegistryKind.credential_url``) gets the same host check, then
      :func:`secret_ref_findings` (https, the listed host, the ``NAME@host`` grant: a
      missing entry warns at validate and refuses at plan and apply); a kind that names
      no credential URL is refused;
    * a consumed subject read with no credential: the DNS-scoped host rule at plan
      (:func:`resolved_host_findings`).

    * a produced subject: OpenTofu sends the operator's registry credential
      (``RegistryKind.operator_credential_env``; Confluent: ``SCHEMA_REGISTRY_API_SECRET``)
      to the contract's ``url``, so that host gets :func:`credential_host_findings`
      (https, listed, granted ``<variable>@host``, with the same severities).
    """
    from dataclasses import replace

    from .kinds import get_kind

    ref = subject.ref
    findings = static_host_findings(ref) if ref.url else []
    if findings:
        return findings
    if subject.role == "produced":
        # OpenTofu registers it with the operator's credential, sent to the contract's
        # url: the host must be https, listed and granted <variable>@host (review D3).
        variable = get_kind(ref.kind).operator_credential_env
        if variable and ref.url:
            return credential_host_findings(ref, variable, stage, environ)
        return []
    if subject.role != "consumed":
        return []
    if ref.secret_ref:
        url = get_kind(ref.kind).credential_url(ref)
        if not url:
            return [
                (
                    "error",
                    f"{ref.where}.auth: registry kind {ref.kind!r} names no URL to send the "
                    "credential to, so it is not sent",
                )
            ]
        if url != ref.url:
            findings = static_host_findings(replace(ref, url=url))
            if findings:
                return findings
        return secret_ref_findings(ref, stage, environ, url=url)
    if stage == "plan" and ref.url:
        return resolved_host_findings(ref, environ)
    return []


def validation_findings(
    contract: Mapping[str, Any], *, environ: Optional[Mapping[str, str]] = None
) -> Tuple[List[str], List[str]]:
    """``fluid validate``'s registry checks: shape and egress, offline. ``(errors, warnings)``."""
    from .reference import (
        checked_subjects,
        malformed_produced,
        produced_subjects,
        stray_registries,
    )

    errors: List[str] = list(malformed_produced(contract))
    warnings: List[str] = stray_registries(contract)
    subjects: List[Subject] = []
    for collect in (checked_subjects, produced_subjects):
        try:
            subjects.extend(collect(contract))
        except RegistryShapeError as exc:
            if not errors:
                errors.append(str(exc))
    from .produced import produced_set_errors

    errors.extend(produced_set_errors(contract, [s for s in subjects if s.role == "produced"]))
    for subject in subjects:
        for severity, message in subject_findings(subject, stage="validate", environ=environ):
            (errors if severity == "error" else warnings).append(message)
        if subject.role == "produced":
            from .produced import produced_findings

            more_errors, more_warnings = produced_findings(contract, subject)
            errors.extend(more_errors)
            warnings.extend(more_warnings)
        if subject.ref.options.get("rules") is True:
            from .rules import confluent_rules

            _rules, rule_errors, rule_warnings = confluent_rules(contract, subject)
            errors.extend(rule_errors)
            warnings.extend(rule_warnings)
    return errors, warnings
