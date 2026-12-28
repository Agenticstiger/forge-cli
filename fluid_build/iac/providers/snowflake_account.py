# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake binding's declared account, checked against the account the module applies to.

``binding.location.account`` (or ``binding.properties.account``) names the Snowflake account a
binding lives in, and ``fluid verify`` signs in to it. The apply engine never read it: the
module is applied to the account the provider's own settings name (``SNOWFLAKE_ACCOUNT``, or a
profile), so a contract that named one account could be applied to another.

Two checks, one per way Snowflake names an account (Snowflake's account identifier rules,
https://docs.snowflake.com/en/user-guide/admin-account-identifier):

* **An account locator** (``xy12345``, ``xy12345.eu-central-1``, ``xy12345.us-east-2.aws``,
  ``xy12345.west-europe.azure``, ``xy12345.us-central1.gcp``). The module reads the account it
  is connected to with ``data.snowflake_current_account``, the data source the region check
  reads (``snowflake_region.py``): ``CURRENT_ACCOUNT()``, which is the locator, and
  ``CURRENT_REGION()``. A postcondition fails the plan when the locator differs, or, when the
  declared account has a region, the account is in another region of that cloud.
  ``tofu plan`` reads a data source before it changes anything, so ``fluid apply``, its dry run
  and a module run by hand all stop there. For an apply of a saved plan the engine plans this
  data source before it applies.
* **An organization-account name** (``shelforg-main``, also written
  ``shelforg-main.snowflakecomputing.com``). The data source does not return the organization
  or the account name, so the module cannot compare it. :func:`check_session` compares it,
  before ``tofu`` starts, with the name the provider is given: ``SNOWFLAKE_ORGANIZATION_NAME`` and
  ``SNOWFLAKE_ACCOUNT_NAME``, else the ones the profile the provider reads holds
  (:func:`profile_name`). When the provider is given no name (the settings hold a locator, or the
  profile cannot be read safely), the check says so and passes: it is never silent.

Which spellings are one account (each pinned by ``tests/iac/test_snowflake_account_equivalence.py``,
near misses included):

* Case does not matter: Snowflake reads an identifier without regard to case, and host names are
  case-insensitive.
* In an organization-account name the organization holds letters and digits only, and the
  account name letters, digits and ``_``, never ``-``. Snowflake accepts the name with each ``_``
  of the account name written ``-`` (the form in the account's URL), so those two are one
  account; a different organization, a different account name, or a hyphen moved from one part
  to the other are not.
* A host (``<account>.snowflakecomputing.com``), a ``https://`` URL of it, an ``app-`` prefix and
  a ``.privatelink`` suffix name the same account as the identifier without them, and a segment
  after an organization-account name (a cloud, a region) is not part of the name: the connector
  reads the account the same way, and the name alone is compared. The China domain
  (``snowflakecomputing.cn``) is not read, as the connector does not read it: it is refused.
* A locator is letters and digits (no ``_``). The same locator in another region is another
  account when the declared account names a region; a declared locator with no region names no
  region, and is compared by locator only, as the host that omits the region is the AWS US West
  (Oregon) one and the settings may name the locator with the region it is in.
* The cloud segment selects the cloud of the region (``us-east-2.aws`` is ``AWS_US_EAST_2``,
  ``west-europe.azure`` is ``AZURE_WESTEUROPE``, ``us-central1.gcp`` is ``GCP_US_CENTRAL1``); a
  region with no cloud segment is an AWS region.
* An organization-account name and a locator may name one account, which nothing here can tell:
  each is compared by its own check.

The checks hold no text of an account, and neither does the output of a failed check or a refusal:
the contract this reads is filled in from the environment, and ``tofu`` prints a failed condition's
source line and message. The data block matches the declared locator by SHA-256 digest; a refusal
names the field and the settings, and the account is the one written at that field of the
contract. (The table comment the module writes records the contract as its author wrote it, so
an account given as a placeholder stays a placeholder there. A plan run by hand prints ``tofu``'s
own diagnostic, which holds the account the session is in.)

A Glue Iceberg binding names the AWS account id in ``location.account`` (the Glue catalog's id),
which is no Snowflake account: the checks read no account from the ``location`` of an Iceberg
binding that Snowflake's own catalog does not hold, whatever the value looks like.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple
from urllib.parse import urlsplit

from ..base import UnsupportedBindingError
from ..naming import TofuExpr, tofu_ref
from ..provider_match import is_cloud
from .snowflake_region import (
    DATA_SOURCE,
    account_data_key,
    has_template,
    names_a_secret,
    region_digest_condition,
    region_problem,
)

#: The account locator the data source returns, upper-cased, as an OpenTofu expression.
_LIVE_LOCATOR = "upper(self.account)"

_CLOUDS = frozenset({"aws", "azure", "gcp"})
_HOST = re.compile(r"\.snowflakecomputing\.com$", re.IGNORECASE)
_ORG = re.compile(r"[A-Za-z][A-Za-z0-9]*")
_ACCOUNT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*")
_LOCATOR = re.compile(r"[A-Za-z0-9]+")

_SETTINGS = "SNOWFLAKE_ACCOUNT, SNOWFLAKE_ORGANIZATION_NAME and SNOWFLAKE_ACCOUNT_NAME"
_FIX = (
    f"Point the Snowflake settings ({_SETTINGS}) at the account the contract names at that field, "
    "or correct binding.location.account in the contract."
)


#: How each refusal of another account ends. ``fluid diff`` applies nothing to begin with and
#: says in its place that the state was not compared (``cli/_diff_state.py``).
NOT_APPLIED = "Nothing was applied."


def _refusal(message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError("snowflake-account", message, tuple(remediation))


@dataclass(frozen=True)
class Account:
    """A declared account, read as Snowflake's identifier rules read it. ``kind`` is ``org``
    (an organization-account name: ``org`` and ``name``) or ``locator`` (``locator``, with a
    ``region`` and its ``cloud`` when the account has them). Lower case throughout; a ``name`` is
    written with ``_``."""

    kind: str
    org: str = ""
    name: str = ""
    locator: str = ""
    region: str = ""
    cloud: str = ""

    def region_id(self) -> str:
        """The Snowflake region id of ``region`` in ``cloud`` (``AWS_US_EAST_2``), or ``""``."""
        if not self.region:
            return ""
        if self.cloud == "azure":
            return "AZURE_" + self.region.replace("-", "").upper()
        return f"{(self.cloud or 'aws').upper()}_" + self.region.replace("-", "_").upper()


def _host_free(raw: str) -> List[str]:
    """``raw``'s dot-separated segments, lower case, without a scheme, a path, a user, an
    ``snowflakecomputing.com`` host, an ``app-`` prefix or a ``.privatelink`` suffix: what the
    connector reads (``providers.snowflake.util.config``)."""
    value = raw.strip()
    if "://" in value:
        parts = urlsplit(value)
        value = parts.netloc or parts.path
    value = value.split("@")[-1]
    for cut in ("/", "?", "#"):
        value = value.split(cut, 1)[0]
    value = _HOST.sub("", value.rstrip(".")).strip()
    if value.lower().startswith("app-"):
        value = value[4:]
    segments = [s.lower() for s in value.split(".")]
    if segments and segments[-1] == "privatelink":
        segments = segments[:-1]
    return segments


def parse_account(account: Any) -> Account:
    """``account`` as Snowflake's identifier rules read it. A :class:`ValueError` for text that
    is no account identifier (the reason does not hold the text)."""
    from fluid_build.providers.snowflake.util.config import normalize_account_identifier

    if not isinstance(account, str) or not account.strip():
        raise ValueError("not text")
    # What the connector accepts is the floor: it reads the account for ``fluid verify``.
    try:
        accepted = normalize_account_identifier(account)
    except ValueError:
        raise ValueError("the connector reads no such identifier") from None
    if not accepted:
        raise ValueError("blank")
    segments = _host_free(account)
    if not segments or not segments[0]:
        raise ValueError("no account name")
    cloud = ""
    if len(segments) > 1 and segments[-1] in _CLOUDS:
        cloud = segments.pop()
    first = segments[0]
    if "-" in first:
        # A segment after an organization-account name is no part of it: the connector reads
        # the account the same way, so the name alone is compared.
        org, _, name = first.partition("-")
        if not (_ORG.fullmatch(org) and _ACCOUNT_NAME.fullmatch(name)):
            raise ValueError(
                "an organization holds letters and digits, an account name letters, digits and _"
            )
        return Account("org", org=org, name=name.replace("-", "_"))
    if not _LOCATOR.fullmatch(first):
        raise ValueError("an account locator is letters and digits")
    if len(segments) > 2:
        raise ValueError("an account locator takes one region")
    region = segments[1] if len(segments) == 2 else ""
    if region:
        problem = region_problem(region, show=False)
        if problem is not None:
            raise ValueError("the region of the locator is no region name")
    elif cloud:
        raise ValueError("a cloud with no region")
    return Account("locator", locator=first, region=region, cloud=cloud)


def _snowflake_bindings(
    contract: Mapping[str, Any],
) -> Iterator[Tuple[str, Mapping[str, Any], Any]]:
    """``(label, binding, location)`` for the contract's own Snowflake binding and each expose's,
    in the order the connector reads them (``providers.snowflake.util.config``). An expose's
    ``location`` is its binding's, else the expose's own (the older shape the connector still
    reads)."""
    binding = contract.get("binding")
    if isinstance(binding, Mapping) and is_cloud(binding, "snowflake"):
        yield "binding", binding, binding.get("location")
    exposes = contract.get("exposes")
    for index, exposure in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        expose_id = exposure.get("exposeId") or exposure.get("id")
        yield (
            f"exposes[{index if expose_id is None else expose_id}].binding",
            binding,
            binding.get("location") or exposure.get("location"),
        )


def _names_a_cloud_account(binding: Mapping[str, Any]) -> bool:
    """The binding's ``location.account`` is the AWS account of its Glue catalog, not a Snowflake
    account: an Iceberg binding that Snowflake's own catalog does not hold (by its shape: the
    catalog it names, never by what the value looks like)."""
    from .snowflake_platform import is_snowflake_cataloged, is_snowflake_iceberg

    return is_snowflake_iceberg(binding) and not is_snowflake_cataloged(binding)


def declared_accounts(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(label, account)`` for each Snowflake binding that names an account, as written:
    ``location.account``, else ``properties.account`` (the connector's order). A blank account
    names none."""
    for label, binding, location in _snowflake_bindings(contract):
        properties = binding.get("properties")
        sources: List[Tuple[str, Any]] = []
        if isinstance(location, Mapping) and not _names_a_cloud_account(
            {**binding, "location": location}
        ):
            sources.append(("location", location.get("account")))
        if isinstance(properties, Mapping):
            sources.append(("properties", properties.get("account")))
        for where, value in sources:
            if isinstance(value, bool) or value is None:
                continue
            if isinstance(value, (int, float)):
                value = str(value)
            if isinstance(value, str) and not value.strip():
                continue
            yield f"{label}.{where}.account", value
            break


def account_problem(account: Any) -> Optional[str]:
    """``None`` when ``account`` is an account identifier Snowflake's rules (and the connector)
    accept, or still holds a placeholder (apply fills it in), else why not, as the end of a
    sentence that starts with the field. The text is never shown."""
    if isinstance(account, str) and has_template(account):
        return None
    try:
        parse_account(account)
    except ValueError as exc:
        return f"not a Snowflake account identifier ({exc})"
    return None


def account_findings(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """The refusals for the accounts the contract's Snowflake bindings name: one that is no
    account identifier, one written with a placeholder whose variable name reads as a secret's,
    and two names that cannot be one account.

    A placeholder is judged once apply has filled it in (validate reads the contract as
    written; :func:`account_postconditions` reads it rendered), except a secret-named one, which
    is never filled in. An organization-account name and a locator may be one account written
    two ways, which no check here can tell, so only two names of the same form differ."""
    refusals: List[UnsupportedBindingError] = []
    orgs: Dict[Tuple[str, str], str] = {}
    locators: Dict[str, Dict[str, str]] = {}
    for label, account in declared_accounts(contract):
        if names_a_secret(account):
            refusals.append(
                _refusal(
                    f"{label} is written with a variable whose name reads as a secret's. fluid "
                    "never fills one into a contract field.",
                    "Write the account, or name a variable whose name does not read as a "
                    "secret's.",
                )
            )
            continue
        problem = account_problem(account)
        if problem is not None:
            refusals.append(
                _refusal(
                    f"{label} is {problem}. It names the Snowflake account: an "
                    "<organization>-<account> name, an account locator (xy12345, "
                    "xy12345.eu-central-1) or the account's snowflakecomputing.com host.",
                    "Write the account as Snowflake shows it, or remove it.",
                )
            )
            continue
        if has_template(account):
            continue
        parsed = parse_account(account)
        if parsed.kind == "org":
            orgs.setdefault((parsed.org, parsed.name), label)
        else:
            regions = locators.setdefault(parsed.locator, {})
            if parsed.region:
                regions.setdefault(parsed.region_id(), label)
    # A locator with no region may be in any region, so it fits beside one that names a region.
    if len(orgs) > 1 or len(locators) > 1 or any(len(r) > 1 for r in locators.values()):
        refusals.append(
            _refusal(
                "The contract's Snowflake bindings name different accounts, but the module "
                "applies to one Snowflake account.",
                "Name the same account on every Snowflake binding, or split the exposes into "
                "products that apply to their own account.",
            )
        )
    return refusals


def _parsed_declarations(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Account]]:
    """``(label, account)`` for each declared account that is filled in and an identifier."""
    for label, account in declared_accounts(contract):
        if has_template(account) or account_problem(account) is not None:
            continue
        yield label, parse_account(account)


def org_account_declarations(contract: Mapping[str, Any]) -> List[Tuple[str, Account]]:
    """``(label, account)`` for each declared organization-account name: the names the data
    source cannot compare (:func:`check_session` does)."""
    return [(label, a) for label, a in _parsed_declarations(contract) if a.kind == "org"]


def _digest(text: str) -> str:
    """The SHA-256 of ``text`` in lower-case hex, as OpenTofu's ``sha256()`` gives it."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _locator_condition(account: Account) -> str:
    """The OpenTofu expression that holds when the session's account is ``account``'s locator
    and, when it has a region, is in that region of that cloud. A value the account does not
    report (null) fails it."""
    condition = f'contains(["{_digest(account.locator.upper())}"], sha256({_LIVE_LOCATOR}))'
    if account.region:
        condition = f"({condition}) && ({region_digest_condition(account.region_id())})"
    return f"try({condition}, false)"


def _locator_postcondition(account: Account) -> Dict[str, Any]:
    return {
        "condition": tofu_ref(_locator_condition(account)),
        "error_message": TofuExpr(
            "The contract declares a binding.location.account (not written in this module), "
            "but the Snowflake session is connected to a different account. Point the "
            f"Snowflake settings ({_SETTINGS}) at the account the contract names, or correct "
            "binding.location.account in the contract."
        ),
    }


def account_postconditions(contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """One check per declared locator-form account (the same account twice is one check).

    Raises the first :func:`account_findings` refusal, so what the check cannot compare never
    reaches the module, and refuses an account still written as ``{{ env.NAME }}``: the module is
    written from the rendered contract."""
    refusals = account_findings(contract)
    if refusals:
        raise refusals[0]
    checks: List[Dict[str, Any]] = []
    seen = set()
    for label, account in declared_accounts(contract):
        if has_template(account):
            raise _refusal(
                f"{label} still holds a placeholder when the module is written, so the "
                "account cannot be checked.",
                "Set the variable it names, or write the account.",
            )
        parsed = parse_account(account)
        if parsed.kind != "locator" or parsed in seen:
            continue
        seen.add(parsed)
        checks.append(_locator_postcondition(parsed))
    return checks


def emit_account_data(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``{"snowflake_current_account": {<key>: {...}}}`` with the account checks as the data
    source's postconditions (the block the region check uses; ``merge_data`` joins them), or
    ``{}`` when no binding names a locator-form account."""
    checks = account_postconditions(contract)
    if not checks:
        return {}
    return {DATA_SOURCE: {account_data_key(contract): {"lifecycle": {"postcondition": checks}}}}


#: Largest profile file read: the provider's own limit is 10 MB, a profile that names an account
#: is far smaller, and a file this size is not one to parse here.
_MAX_PROFILE_BYTES = 1_000_000


def _profile_path(env: Mapping[str, str]) -> Path:
    """The file the provider reads its profile from: ``SNOWFLAKE_CONFIG_PATH``, else
    ``~/.snowflake/config``."""
    return Path(str(env.get("SNOWFLAKE_CONFIG_PATH") or "").strip() or "~/.snowflake/config")


def profile_name(env: Mapping[str, str]) -> Optional[Tuple[str, str]]:
    """``(organization, account name)`` the profile the provider reads holds, or ``None``: the
    file is missing, too large, readable by group or others (the provider refuses such a file
    too), not TOML, or the profile has no pair. The provider reads the section
    ``SNOWFLAKE_PROFILE``, else ``default``, with the keys ``organization_name`` and
    ``account_name`` (``organizationname`` and ``accountname`` in the legacy format). Reads only
    those two keys, and never shows a value."""
    try:
        import tomllib
    except ImportError:  # Python 3.10
        try:
            import tomli as tomllib  # type: ignore[no-redef]
        except ImportError:
            return None
    try:
        path = _profile_path(env).expanduser()
        info = path.stat()
        if not path.is_file() or info.st_size > _MAX_PROFILE_BYTES:
            return None
        if os.name != "nt" and info.st_mode & 0o077:
            return None
        with path.open("rb") as handle:
            data = tomllib.load(handle)
    except (OSError, ValueError, RuntimeError, tomllib.TOMLDecodeError):
        # RuntimeError: no home directory for ``~user``, or (RecursionError is one) a file
        # nested too deep for the parser.
        return None
    section = data.get(str(env.get("SNOWFLAKE_PROFILE") or "").strip() or "default")
    if not isinstance(section, dict):
        return None
    org = section.get("organization_name") or section.get("organizationname")
    name = section.get("account_name") or section.get("accountname")
    if isinstance(org, str) and isinstance(name, str) and org.strip() and name.strip():
        return org.strip(), name.strip()
    return None


def _pair_account(org: str, name: str) -> Optional[Account]:
    """The organization-account name of the pair the provider is given.

    The provider joins the two fields as they are, so the organization is taken as written (an
    ``app-`` prefix is part of it here, though it is dropped from a declared name) and the name
    side is read the way the plugin's overlay leaves it: ``SNOWFLAKE_ACCOUNT`` is split at its first
    ``-`` and the rest of the text is kept, so ``org-acct.privatelink`` is the pair
    ``(org, acct.privatelink)`` and a locator with a hyphenated region (``xy12345.eu-central-1``)
    is a pair whose organization holds a dot. ``None`` for a pair that does not read as an
    organization-account name."""
    org = org.strip()
    if not _ORG.fullmatch(org):
        return None
    # What follows the name (``.privatelink``, a cloud) is no part of it, as in a declared name.
    first = name.strip().lower().split(".")[0]
    if not _ACCOUNT_NAME.fullmatch(first):
        return None
    return Account("org", org=org.lower(), name=first.replace("-", "_"))


def session_name(env: Mapping[str, str]) -> Optional[Account]:
    """The organization-account name the provider is given: ``env`` (``tofu``'s environment,
    after the plugin's overlay) first, field by field, and the profile the provider reads for
    what ``env`` leaves out (:func:`profile_name`). ``None`` when the name is not known: the
    settings hold no readable organization and account name, or the profile cannot be read
    safely."""
    org = str(env.get("SNOWFLAKE_ORGANIZATION_NAME") or "").strip()
    name = str(env.get("SNOWFLAKE_ACCOUNT_NAME") or "").strip()
    if not (org and name):
        profile = profile_name(env)
        if profile is not None:
            org, name = org or profile[0], name or profile[1]
    return _pair_account(org, name) if org and name else None


def _same_name(declared: Account, session: Account) -> bool:
    return declared.org == session.org and declared.name == session.name


@dataclass(frozen=True)
class NotCompared:
    """A declared organization-account name that could not be compared with the account the
    provider is given: the field, spelled by the caller, and why. Neither holds an account."""

    label: str
    reason: str


def _not_compared_reason(env: Mapping[str, str]) -> str:
    if (
        str(env.get("SNOWFLAKE_ORGANIZATION_NAME") or "").strip()
        and str(env.get("SNOWFLAKE_ACCOUNT_NAME") or "").strip()
    ):
        return "the Snowflake settings do not hold a readable organization and account name"
    try:
        has_profile = _profile_path(env).expanduser().is_file()
    except (OSError, RuntimeError):
        has_profile = False
    if has_profile:
        return (
            "the profile the provider reads could not be read safely (it must be readable by "
            "you only) or holds no organization and account name, and the environment gives none"
        )
    return (
        "the provider is given no organization and account name: set SNOWFLAKE_ORGANIZATION_NAME "
        "and SNOWFLAKE_ACCOUNT_NAME, or keep them in a profile only you can read"
    )


def check_session(contract: Mapping[str, Any], env: Mapping[str, str]) -> List[NotCompared]:
    """Refuse a declared organization-account name that is not the account the provider is given
    (:func:`session_name`), before ``tofu`` plans: the data source cannot compare such a name
    (see the module docstring). Returns the declared names it could not compare (the provider is
    given no organization-account name), one :class:`NotCompared` each; ``[]`` when each declared
    name was compared, and for a contract that declares none. The refusal names the field and the
    settings, not the account."""
    declared = org_account_declarations(contract)
    if not declared:
        return []
    live = session_name(env)
    if live is None:
        reason = _not_compared_reason(env)
        return [NotCompared(label, reason) for label, _ in declared]
    for label, account in declared:
        if not _same_name(account, live):
            raise _refusal(
                f"{label} names a different account from the one the Snowflake settings "
                f"({_SETTINGS}) name. {NOT_APPLIED}",
                _FIX,
            )
    return []


#: The postcondition's message as ``tofu plan`` prints it: wrapped in human output and one JSON
#: string with ``-json``, hence ``\s+``.
_FAILURE_RE = re.compile(
    r"The\s+contract\s+declares\s+a\s+binding\.location\.account\s+\(not\s+written\s+in\s+this"
    r"\s+module\),\s+but\s+the\s+Snowflake\s+session\s+is\s+connected\s+to\s+a\s+different"
    r"\s+account"
)


def explain_account_failure(output: str) -> Optional[UnsupportedBindingError]:
    """One clean line for a plan that failed the account check, whatever else it reported, else
    ``None``. The other results were read from the wrong account, and ``tofu``'s own output of
    this failure holds the account of the session (``self.account``), so none of it is shown."""
    if _FAILURE_RE.search(output or "") is None:
        return None
    return _refusal(
        "the contract declares a binding.location.account, but the Snowflake session is "
        f"connected to a different account. {NOT_APPLIED}",
        _FIX,
    )


__all__ = [
    "Account",
    "NotCompared",
    "account_findings",
    "account_postconditions",
    "account_problem",
    "check_session",
    "declared_accounts",
    "emit_account_data",
    "explain_account_failure",
    "org_account_declarations",
    "parse_account",
    "profile_name",
    "session_name",
]
