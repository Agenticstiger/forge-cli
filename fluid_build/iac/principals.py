# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Logical principals, and the cloud identities an environment's binding maps them to.

A base contract names principals in ``accessPolicy.grants[].principal`` and
``exposes[].policy.authz.columnRestrictions[].principal``. One contract deploys
to several clouds, so those names are LOGICAL: ``group:data-platform@northwind.example``
stands for "the data platform readers", which is an IAM role ARN on AWS and a
Google group or service account on GCP. The binding, the one part of an expose an
environment's overlay patches, says which: ``binding.principals`` (fluid-schema
0.7.6) maps each logical principal to one identity or a list of them on the
binding's platform. ``[]`` says, explicitly, that the principal has no identity
on that cloud, so nothing is granted to it there.

Rules, the same on every cloud:

* With ``binding.principals`` present, every principal the contract names for the
  expose must be a key in it. An unmapped one is refused (``principal-unmapped``),
  never emitted as written: a placeholder in an access list is either rejected by
  the cloud or, worse, granted to whoever owns that name.
* Without it, the principal is used as written (every contract before this field
  keeps emitting what it emitted, when that was a real identity), except that on
  GCP a placeholder is refused (``principal-placeholder``): a principal in a
  reserved top-level domain (``.example``, ``.test``, ``.invalid``, ``.localhost``:
  RFC 2606 section 2 and RFC 6761), which no real identity can have, and one that
  is not an IAM member at all (no domain, as ``group:data-platform`` or a bare
  ``analysts``, or a prefix IAM does not know, as ``role:analyst``). BigQuery and
  Cloud Storage refuse an access entry for either, so it was never a working grant.
* Every mapped identity is checked for the platform's shape: an IAM member
  (``user:``, ``group:``, ``serviceAccount:``, ``domain:``) on GCP, an IAM ARN on
  AWS (``principal-invalid``). On AWS an unmapped principal must already be an ARN,
  since it can only be matched against the Lake Formation grants' ARNs.
* On Databricks an identity is a bare Unity Catalog principal name (a user's
  email, a group's name, a service principal's application ID). Unmapped, a
  ``user:`` or ``group:`` principal loses its prefix; a ``serviceAccount:`` or
  ``domain:`` one has no counterpart and is refused, as is a reserved-TLD
  placeholder.

Prior art, adapted rather than depended on (none is a library for this):

* ODCS v3 keeps ``roles[]`` at the top of a contract and ``servers[].roles`` on
  each server, so a role is declared once and bound per deployment; the server is
  the part that knows the platform, as the binding is here.
* dbt ``grants`` resolve the grantee per target (``{{ target.name }}``), and the
  Terraform modules for BigQuery (terraform-google-modules/bigquery ``access``,
  cloud-foundation-fabric's ``iam`` maps) take the real identities as per-environment
  inputs while the module stays the same: the neutral part and the binding part are
  separate, which is the split ``accessPolicy`` / ``binding.principals`` makes.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Dict, Mapping, Optional, Tuple

from ..providers._access_grants import AWS_ACCOUNT_RE as _AWS_ACCOUNT_RE
from ..providers._access_grants import AWS_IAM_NAMED_RE as _AWS_IAM_NAMED_RE
from ..providers._access_grants import CANONICAL_PREFIXES as _GCP_PREFIXES
from ..providers._access_grants import aws_principal_key, logical_key
from ..util.env_templates import ENV_TEMPLATE_RE
from .access import AccessGrant, _split_principal
from .base import UnsupportedBindingError

#: Top-level domains reserved for documentation and testing: RFC 2606 section 2
#: and RFC 6761 section 6. No registrar issues them, so no identity has one.
RESERVED_TLDS = frozenset({"example", "test", "invalid", "localhost"})

#: An email-shaped IAM member, and a ``domain:`` member.
_GCP_EMAIL_MEMBER_RE = re.compile(r"(user|group|serviceAccount):[^@\s:]+@[A-Za-z0-9.-]+")
_GCP_DOMAIN_MEMBER_RE = re.compile(r"domain:[A-Za-z0-9.-]+")

#: An IAM principal ARN, as ``governance.lakeFormation.grants[].principal`` takes it
#: (the schema's pattern; the rest may carry an ``{{ env.* }}`` template).
#: The name of a SAML provider's user or group may hold spaces.
_AWS_PRINCIPAL_RE = re.compile(
    r"arn:aws[a-z0-9-]*:iam::(?:\S+|[^:\s]+:saml-provider/[^:\s]+:(?:user|group)/\S(?:.*\S)?)"
)

#: A principal of one account: its account, and what it is there.
_AWS_OF_AN_ACCOUNT_RE = re.compile(r"arn:aws[a-z0-9-]*:(?:iam|sts)::([^:]+):(\S.*)")
#: Lake Formation's group of every IAM principal of one account.
_AWS_ALL_OF_AN_ACCOUNT_RE = re.compile(r"(\d{12}):IAMPrincipals", re.IGNORECASE)

#: A user or group that a SAML provider signs in: the provider, the kind and the name.
_AWS_SAML_RE = re.compile(r"(arn:aws[a-z0-9-]*:iam::[^:]+:saml-provider/[^:]+):(user|group)/(.+)")

#: Lake Formation's group of every IAM principal that IAM alone lets in.
AWS_IAM_ALLOWED_PRINCIPALS = "IAM_ALLOWED_PRINCIPALS"

#: An ``{{ env.NAME }}`` template, which ``fluid apply`` resolves before the emitter
#: runs and ``fluid validate`` does not: an identity is checked with each template
#: standing in for one plain segment, so ``serviceAccount:x@{{ env.P }}.iam...``
#: validates as it will emit.
_ENV_TEMPLATE_RE = re.compile(r"\{\{\s*env\.[A-Za-z_][A-Za-z0-9_]*\s*\}\}")

#: Platforms this module resolves identities for. ``LAKEKEEPER`` is a catalog, not
#: a cloud: an Iceberg table cataloged in Lakekeeper is granted there, whatever the
#: binding's platform (``fluid policy apply``, ``policy/lakekeeper.py``).
GCP = "gcp"
AWS = "aws"
DATABRICKS = "databricks"
LAKEKEEPER = "lakekeeper"
SNOWFLAKE = "snowflake"

#: An example identity per platform, for the unmapped-principal remediation.
_EXAMPLE_IDENTITY = {
    GCP: "group:data-platform@yourcompany.com",
    AWS: "arn:aws:iam::<account>:role/<name>",
    DATABRICKS: "data-platform",
    LAKEKEEPER: "role:data-platform",
    SNOWFLAKE: "ANALYST",
}

#: Lakekeeper principal prefixes, lower-cased, to their one spelling. Lakekeeper
#: has users and roles only. A ``group:`` principal names the Lakekeeper role of
#: that name: with OpenFGA, Lakekeeper keeps its own roles and reads no group
#: from the identity provider (Lakekeeper docs, configuration.md, "OpenFGA does
#: not use role providers"). A service account is a user to Lakekeeper.
_LAKEKEEPER_PREFIXES = {
    "user": "user",
    "serviceaccount": "serviceAccount",
    "group": "group",
    "role": "role",
}

#: A control character (a tab or line break among them): no Lakekeeper id, name or
#: e-mail holds one. A space can be there: a user's name is a display name.
_LAKEKEEPER_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f]")

#: Unicode categories no Snowflake role name holds (control, format, surrogate, private use,
#: unassigned, line and paragraph separators).
_NOT_IN_A_ROLE = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})

PrincipalMap = Dict[str, Tuple[str, ...]]


def grant_key(grant: AccessGrant) -> str:
    """The logical key of an ``accessPolicy`` grant (its declared or inferred type)."""
    return f"{grant.principal_type}:{grant.principal}"


def principal_map(binding: Mapping[str, Any]) -> Optional[PrincipalMap]:
    """``binding.principals`` as ``{logical key: identities}``, or ``None`` when absent."""
    raw = binding.get("principals") if isinstance(binding, Mapping) else None
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise UnsupportedBindingError(
            "principal-map",
            f"binding.principals must be a mapping of logical principal to identity, got "
            f"{type(raw).__name__}.",
            ("Write binding.principals as {<principal as the contract names it>: <identity>}.",),
        )
    out: PrincipalMap = {}
    for key, value in raw.items():
        name = logical_key(key)
        if not name:
            raise UnsupportedBindingError(
                "principal-map", "binding.principals has an empty key.", ()
            )
        if isinstance(value, str):
            identities: Tuple[str, ...] = (value.strip(),)
        elif isinstance(value, (list, tuple)):
            identities = tuple(str(item).strip() for item in value if isinstance(item, str))
            if len(identities) != len(value):
                identities = identities + ("",)
        else:
            identities = ("",)
        if any(not identity for identity in identities):
            raise UnsupportedBindingError(
                "principal-map",
                f"binding.principals[{name!r}] must be an identity, a list of identities, or "
                "[] for none on this cloud.",
                (),
            )
        out[name] = identities
    return out


def maps_to_nobody(
    raw: Any, mapping: Optional[PrincipalMap], *, fallback: Optional[str] = None
) -> bool:
    """Whether ``mapping`` gives logical principal ``raw`` no identity on this cloud (``[]``), so
    that a grant to it writes nothing. ``fallback`` is :func:`resolve_principal`'s."""
    if mapping is None:
        return False
    identities = mapping.get(logical_key(raw))
    if identities is None and fallback is not None:
        identities = mapping.get(logical_key(fallback))
    return identities == ()


def _reserved_tld(identity: str) -> Optional[str]:
    """The reserved top-level domain ``identity`` ends in, if any."""
    _, _, member = identity.partition(":")
    domain = member.rsplit("@", 1)[-1].strip().rstrip(".").lower()
    tld = domain.rsplit(".", 1)[-1] if domain else ""
    return tld if tld in RESERVED_TLDS else None


def _shape(identity: str) -> str:
    """``identity`` with each ``{{ env.* }}`` template replaced by a plain segment."""
    return _ENV_TEMPLATE_RE.sub("env", identity)


def _gcp_identity(identity: str, *, raw: str, where: str, mapped: bool = True) -> str:
    member = logical_key(identity)
    shape = _shape(member)
    iam_shaped = bool(
        _GCP_EMAIL_MEMBER_RE.fullmatch(shape) or _GCP_DOMAIN_MEMBER_RE.fullmatch(shape)
    )
    if not mapped and not iam_shaped:
        # Unmapped and not an IAM member (no domain, or a prefix IAM does not
        # know, such as ``role:``): it can only be a logical name, and BigQuery
        # and Cloud Storage refuse it at apply. Refused here instead, like a
        # reserved-TLD placeholder.
        raise UnsupportedBindingError(
            "principal-placeholder",
            f"{where}: principal {raw!r} is not a GCP IAM member (user:, group: or "
            "serviceAccount: with an email address, or domain:), and this binding's "
            "binding.principals does not map it, so it can only be a logical name. "
            f"Emitted as written it would be {member!r}, which the cloud refuses.",
            (
                "Map the logical principal in this environment's binding.principals to the "
                "real group or service account it stands for, e.g. "
                f"principals: {{'{raw}': 'group:data-platform@yourcompany.com'}}.",
                "Or write it in accessPolicy as the IAM member itself, e.g. "
                "group:data-platform@yourcompany.com.",
            ),
        )
    if not iam_shaped:
        raise UnsupportedBindingError(
            "principal-invalid",
            f"{where}: principal {raw!r} resolves to {identity!r}, which is not a GCP IAM "
            "member (user:, group:, serviceAccount: or domain:).",
            (
                "Map it in binding.principals to an IAM member such as "
                "group:readers@yourcompany.com or "
                "serviceAccount:pipeline@your-project.iam.gserviceaccount.com.",
            ),
        )
    tld = _reserved_tld(shape)
    if tld:
        raise UnsupportedBindingError(
            "principal-placeholder",
            f"{where}: principal {raw!r} resolves to {member!r}, a placeholder: .{tld} is a "
            "reserved top-level domain (RFC 2606), so no real identity has it, and BigQuery "
            "refuses an access entry for an identity that does not exist.",
            (
                "Map the logical principal in this environment's binding.principals to the "
                "real group or service account it stands for, e.g. "
                f"principals: {{'{raw}': 'group:data-platform@yourcompany.com'}}.",
                "Map it to [] if it has no identity on this cloud; nothing is granted to it.",
            ),
        )
    return member


def _aws_identity(identity: str, *, raw: str, where: str, mapped: bool = True) -> str:
    if not _AWS_PRINCIPAL_RE.fullmatch(_shape(identity)):
        raise UnsupportedBindingError(
            "principal-invalid",
            f"{where}: principal {raw!r} resolves to {identity!r}, which is not an IAM "
            "principal ARN (arn:aws:iam::<account>:role/<name> or :user/<name>).",
            ("Map it in binding.principals to the IAM role or user ARN it stands for.",),
        )
    return identity


def _databricks_identity(identity: str, *, raw: str, where: str, mapped: bool = True) -> str:
    """A Unity Catalog principal: a user's email, a group's name, or a service
    principal's application ID, written bare. Unity Catalog takes the name with no
    type prefix, so an unmapped ``user:`` / ``group:`` principal loses its prefix,
    while a service account or domain has no Unity Catalog counterpart to fall to.
    """
    head, sep, rest = identity.partition(":")
    prefix = head.strip().lower() if sep else ""
    name = identity.strip()
    if prefix in _GCP_PREFIXES:
        if mapped:
            raise UnsupportedBindingError(
                "principal-invalid",
                f"{where}: principal {raw!r} maps to {identity!r}. A Databricks identity is "
                "the bare principal name, with no type prefix.",
                (f"Map it to {rest.strip()!r} instead.",),
            )
        if prefix not in ("user", "group"):
            raise UnsupportedBindingError(
                "principal-unmapped",
                f"{where}: principal {raw!r} is a {head.strip()} principal, which has no Unity "
                "Catalog counterpart, and this binding's binding.principals does not map it.",
                (
                    "Map it in binding.principals to the Databricks service principal's "
                    "application ID, or to a group name.",
                ),
            )
        name = rest.strip()
    domain = name.rsplit("@", 1)[-1].strip().rstrip(".").lower() if "@" in name else ""
    tld = domain.rsplit(".", 1)[-1] if domain else ""
    if not name or any(ch.isspace() and ch != " " for ch in name) or tld in RESERVED_TLDS:
        raise UnsupportedBindingError(
            "principal-placeholder",
            f"{where}: principal {raw!r} resolves to {name!r}, which cannot be a Databricks "
            "principal"
            + (f" (.{tld} is a reserved top-level domain, RFC 2606)" if tld else "")
            + ".",
            (
                "Map it in this environment's binding.principals to the real user, group or "
                "service principal, e.g. principals: {'" + raw + "': 'data-platform'}.",
                "Map it to [] if it has no identity on Databricks; nothing is granted to it.",
            ),
        )
    return name


def snowflake_role(identity: str) -> Optional[str]:
    """The role ``identity`` names, as Snowflake stores it, or ``None`` if it names none.

    ``ANALYST`` and ``role:ANALYST`` give ``ANALYST`` (an unquoted name is stored upper case),
    and ``"Mixed Case"`` gives ``Mixed Case`` (a quoted name keeps its case). A quoted name
    holding a quote, or a control, format (a bidi override among them) or line separator
    character, is no role: it could make a statement written with it read as another.
    """
    text = identity.strip()
    if text.lower().startswith("role:"):
        text = text[len("role:") :].strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        inner = text[1:-1]
        # No quote inside: the provider writes the name into a statement, and a role with a
        # quote in its name is rarer than a name that reads as another statement.
        if (
            inner
            and '"' not in inner
            and not any(unicodedata.category(c) in _NOT_IN_A_ROLE for c in inner)
        ):
            return inner
        return None
    if (
        text
        and all(c.isascii() and (c.isalnum() or c in "_$") for c in text)
        and (text[0].isalpha() or text[0] == "_")
    ):
        return text.upper()
    return None


def _snowflake_identity(identity: str, *, raw: str, where: str, mapped: bool = True) -> str:
    """A Snowflake account role, written bare (``ANALYST``) or as ``role:ANALYST``.

    Snowflake grants and policies name roles. A principal the binding does not map is only
    taken as written when it already says ``role:``: a user or a group of the contract is not a
    role, and writing one into a grant would name whichever role has that name.
    """
    if not mapped and not identity.strip().lower().startswith("role:"):
        raise UnsupportedBindingError(
            "principal-unmapped",
            f"{where}: principal {raw!r} names no Snowflake role, and this binding's "
            "binding.principals does not map it.",
            (
                f"Map it in binding.principals to a role: {{'{raw}': 'ANALYST'}}.",
                "Or write the principal as role:<NAME>: it is then the role as written.",
            ),
        )
    role = snowflake_role(identity)
    if role is None:
        raise UnsupportedBindingError(
            "principal-invalid",
            f"{where}: principal {raw!r} maps to {identity!r}, which is not a Snowflake role name.",
            (
                "Write the role as ANALYST, role:ANALYST, or in double quotes when its name "
                "has lower case or spaces.",
                "Map it to [] if it has no role on Snowflake; nothing is granted to it.",
            ),
        )
    return role


def _lakekeeper_identity(identity: str, *, raw: str, where: str, mapped: bool = True) -> str:
    """A Lakekeeper principal: ``user:``, ``serviceAccount:``, ``role:`` or ``group:``.

    A user is its Lakekeeper id (``oidc~<subject>``), its name or its e-mail; a role
    is its name or its id. Which one exists is checked against the catalog by
    ``fluid policy apply``, which reads only. ``domain:`` has no Lakekeeper
    counterpart, and a reserved-TLD address is a placeholder no identity has.
    """
    head, sep, rest = identity.partition(":")
    prefix = _LAKEKEEPER_PREFIXES.get(head.strip().lower()) if sep else None
    name = rest.strip()
    if prefix is None or not name or _LAKEKEEPER_BAD_CHARS.search(name):
        state = "maps to" if mapped else "is"
        raise UnsupportedBindingError(
            "principal-invalid" if mapped else "principal-unmapped",
            f"{where}: principal {raw!r} {state} {identity!r}, which is not a Lakekeeper "
            "principal (user:, serviceAccount:, role: or group:, then an id, name or e-mail).",
            (
                "Map it in binding.principals to the Lakekeeper user or role it stands for, "
                "e.g. principals: {'" + raw + "': 'role:data-platform'} or "
                "{'" + raw + "': 'user:oidc~<subject>'}.",
                "Map it to [] if it has no identity in Lakekeeper; nothing is granted to it.",
            ),
        )
    tld = _reserved_tld(f"{prefix}:{name}") if "@" in name else None
    if tld:
        raise UnsupportedBindingError(
            "principal-placeholder",
            f"{where}: principal {raw!r} resolves to {identity!r}, a placeholder: .{tld} is a "
            "reserved top-level domain (RFC 2606), so no Lakekeeper user has that e-mail.",
            (
                "Map it in this environment's binding.principals to the real Lakekeeper user "
                "or role, e.g. principals: {'" + raw + "': 'role:data-platform'}.",
                "Map it to [] if it has no identity in Lakekeeper; nothing is granted to it.",
            ),
        )
    return f"{prefix}:{name}"


def resolve_principal(
    raw: Any,
    mapping: Optional[PrincipalMap],
    *,
    platform: str,
    where: str,
    fallback: Optional[str] = None,
) -> Tuple[str, ...]:
    """The ``platform`` identities logical principal ``raw`` stands for.

    ``mapping`` is :func:`principal_map` of the binding. ``fallback`` is another
    spelling of the same principal to look it up by (a legacy unprefixed grant's
    bare address). Raises :class:`UnsupportedBindingError` for an unmapped
    principal, a placeholder or an identity of the wrong shape; returns ``()``
    for one mapped to ``[]``.
    """
    key = logical_key(raw)
    if mapping is not None:
        identities = mapping.get(key)
        if identities is None and fallback is not None:
            identities = mapping.get(logical_key(fallback))
        if identities is None:
            example = _EXAMPLE_IDENTITY[platform]
            raise UnsupportedBindingError(
                "principal-unmapped",
                f"{where} names principal {key!r}, and this {platform} binding's "
                "binding.principals does not map it to an identity. forge-cli never emits a "
                "logical principal as written once a binding maps principals.",
                (
                    f"Add it to binding.principals in the {platform} overlay: "
                    f"{{'{key}': '{example}'}}.",
                    "Map it to [] if it has no identity on this cloud; nothing is granted to it.",
                ),
            )
    elif platform == GCP:
        # Unmapped: the principal as written, exactly as every contract before
        # ``binding.principals`` emitted it; a placeholder (a reserved TLD, or no
        # IAM member shape at all) is refused.
        split = _split_principal(key)
        identities = (f"{split[1]}:{split[0]}",) if split else (key,)
    else:
        identities = (key,)
    check = {
        GCP: _gcp_identity,
        AWS: _aws_identity,
        DATABRICKS: _databricks_identity,
        LAKEKEEPER: _lakekeeper_identity,
        SNOWFLAKE: _snowflake_identity,
    }[platform]
    mapped = mapping is not None
    return tuple(
        check(identity, raw=key, where=where, mapped=mapped or platform == AWS)
        for identity in identities
    )


def aws_principal_account(identity: Any) -> Optional[str]:
    """The account an AWS principal belongs to (a role, a user, the account itself, a SAML
    provider's user or group), or ``None``. An ``{{ env.* }}`` template in its place is
    returned as written."""
    key = aws_principal_key(identity)
    if _AWS_ACCOUNT_RE.fullmatch(key):
        return key
    owned = _AWS_OF_AN_ACCOUNT_RE.fullmatch(key) or _AWS_ALL_OF_AN_ACCOUNT_RE.fullmatch(key)
    return owned.group(1) if owned else None


def aws_principal_may_hold(principal: Any, identity: Any) -> bool:
    """Whether ``principal`` is a set of principals that may hold ``identity``, another one.

    Everything but one IAM role or user is a set. A whole account holds every role and user in
    it, and the users and groups of its SAML providers, who sign in through one of its roles. A
    SAML user or group may hold any role of the provider's account, since which one its people
    sign in with is not known here, and any group of the same provider, as one person can be
    in both; two users of a provider are two people. ``IAM_ALLOWED_PRINCIPALS`` holds every IAM
    principal; an organization or organizational unit holds accounts this module cannot list,
    and any other form is not known, so each is taken to hold them all.

    ``fluid validate`` reads an ``{{ env.* }}`` template as written. One that leaves open what
    the principal is, or whose account it is in, holds nothing until ``fluid apply`` resolves it.
    """
    key, held = aws_principal_key(principal), aws_principal_key(identity)
    if key == held:
        return False
    templated = ENV_TEMPLATE_RE.search(key) is not None
    if _AWS_IAM_NAMED_RE.fullmatch(ENV_TEMPLATE_RE.sub("env", key)):
        return False
    owned = _AWS_OF_AN_ACCOUNT_RE.fullmatch(key)
    if templated and (owned is None or ENV_TEMPLATE_RE.match(owned.group(2))):
        return False
    account = aws_principal_account(key)
    if account is None:
        return True
    if account != aws_principal_account(held):
        return False
    one, other = _AWS_SAML_RE.fullmatch(key), _AWS_SAML_RE.fullmatch(held)
    if one and other:
        return one.group(1) == other.group(1) and "group" in (one.group(2), other.group(2))
    return True


#: What one principal is to another (:func:`aws_principal_relation`). ``HOLDS``: a grant to it
#: reaches the other, whoever that is. ``MEMBER``: it belongs to the other, a whole account.
#: ``MAY_SHARE``: one person can come in as both, which only the identity provider knows.
HOLDS, MEMBER, MAY_SHARE = "holds", "member", "may-share"

#: Two users or groups of one SAML provider, of which at least one is a group. A warning: that one
#: group may read and another may not is an ordinary contract. ``HOLDS`` here refuses it instead.
_TWO_OF_A_SAML_PROVIDER = MAY_SHARE


def aws_principal_relation(principal: Any, identity: Any) -> Optional[str]:
    """What ``principal`` is to ``identity``: ``HOLDS``, ``MEMBER``, ``MAY_SHARE`` or ``None``."""
    key, held = aws_principal_key(principal), aws_principal_key(identity)
    account = aws_principal_account(key)
    one = _AWS_IAM_NAMED_RE.fullmatch(ENV_TEMPLATE_RE.sub("env", key))
    saml = aws_principal_is_saml(key)
    whole = held in (account, f"arn:aws:iam::{account}:root")  # the second with a template in it
    if account is not None and whole and (one or saml):
        return MEMBER
    if aws_principal_may_hold(key, held):
        return _TWO_OF_A_SAML_PROVIDER if saml and aws_principal_is_saml(held) else HOLDS
    if one is None or account is None or account != aws_principal_account(held):
        return None
    # The role its people sign in with is not told apart from any other role of the account.
    return MAY_SHARE if one.group(3) == "role" and aws_principal_is_saml(held) else None


def aws_principal_is_saml(identity: Any) -> bool:
    """Whether ``identity`` is a user or group of a SAML provider."""
    return _AWS_SAML_RE.fullmatch(aws_principal_key(identity)) is not None


def member_grant(member: str, template: AccessGrant) -> AccessGrant:
    """``template``'s permissions and scope, granted to IAM member ``member``."""
    head, _, rest = member.partition(":")
    return AccessGrant(
        principal=rest,
        principal_type=_GCP_PREFIXES.get(head.lower(), head),
        permissions=template.permissions,
        resources=template.resources,
    )


def gcp_grants(
    grants: Tuple[AccessGrant, ...], binding: Mapping[str, Any], *, where: str
) -> Tuple[AccessGrant, ...]:
    """``accessPolicy`` grants with each logical principal replaced by its GCP identities.

    Order is kept and duplicates collapse, so the emit stays deterministic.
    """
    mapping = principal_map(binding)
    out: list[AccessGrant] = []
    seen: set[Tuple[str, str, Tuple[str, ...], Tuple[str, ...]]] = set()
    for grant in grants:
        members = resolve_principal(
            grant_key(grant),
            mapping,
            platform=GCP,
            where=where,
            fallback=grant.principal,
        )
        for member in members:
            mapped = member_grant(member, grant)
            dedupe = (mapped.principal, mapped.principal_type, mapped.permissions, mapped.resources)
            if dedupe in seen:
                continue
            seen.add(dedupe)
            out.append(mapped)
    return tuple(out)


__all__ = [
    "AWS",
    "AWS_IAM_ALLOWED_PRINCIPALS",
    "DATABRICKS",
    "GCP",
    "LAKEKEEPER",
    "RESERVED_TLDS",
    "aws_principal_account",
    "aws_principal_is_saml",
    "aws_principal_key",
    "aws_principal_may_hold",
    "aws_principal_relation",
    "HOLDS",
    "MAY_SHARE",
    "MEMBER",
    "gcp_grants",
    "grant_key",
    "logical_key",
    "maps_to_nobody",
    "member_grant",
    "principal_map",
    "resolve_principal",
]
