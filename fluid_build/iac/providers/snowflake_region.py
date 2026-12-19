# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake binding's declared region, checked against the account the module applies to.

``binding.location.region`` names the region the Snowflake account lives in, as Snowflake's
region id (``AWS_EU_CENTRAL_1``, ``PUBLIC.AWS_EU_CENTRAL_1``) or as the cloud's own code
(``eu-central-1``). The sovereignty policy is evaluated on it, but nothing compared it with
the account the module was applied to, so a contract that declared an EU region applied to
an account in any region.

The module now reads the account's region with ``data.snowflake_current_account`` (provider
``snowflakedb/snowflake``, preview feature ``snowflake_current_account_datasource``), whose
``region`` is what ``CURRENT_REGION()`` returns, and a postcondition on that data source fails
the plan when the account is in another region. ``tofu plan`` reads a data source before it
changes anything, so ``fluid apply``, its dry run and a module run by hand all stop there,
whatever the exposes are (a table, a view, an Iceberg table, or a table in a shared database).
:func:`explain_region_failure` turns the plan's error into one line, and ``fluid verify``
compares ``CURRENT_REGION()`` the same way (``cli/_verify_snowflake_platform.py``).

``fluid validate`` and the emitter refuse what the check cannot compare (:func:`region_problem`:
text that is no region name, and a multi-region such as ``EU``, which no single account is in)
and two exposes that declare different regions (one account is in one region):
:func:`region_findings`. Validate also warns about a region the region tables do not know
(:func:`region_warnings`). An empty region is no region, as the sovereignty policy reads it.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Dict, Iterator, List, Mapping, Optional, Tuple

from ..base import UnsupportedBindingError
from ..naming import TofuExpr, safe_ident, tofu_ref
from ..provider_match import is_cloud

#: The data source that reads the account's region.
DATA_SOURCE = "snowflake_current_account"

#: The provider's preview feature that enables :data:`DATA_SOURCE`.
PREVIEW_FEATURE = "snowflake_current_account_datasource"

#: The characters and length a region may have. Nothing else reaches the module: the text is
#: written into an OpenTofu expression and its message. ASCII classes only, so no other
#: script's letters or digits pass.
_REGION_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")

#: A cloud's own region code: parts of letters and digits joined by ``-`` (``eu-central-1``,
#: ``westeurope``, ``europe-west2``).
_CLOUD_CODE = re.compile(r"[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*")

#: A Snowflake region id written with ``-`` for ``_`` (``AWS-EU-CENTRAL-1``): no cloud's code
#: starts with the cloud's name.
_HYPHENATED_ID = re.compile(r"(?:aws|azure|gcp)-", re.IGNORECASE)

#: Letters after a region id qualify a deployment in that region (``AWS_US_GOV_WEST_1_FHPLUS``).
_QUALIFIER = "(?:_[A-Z]+)?"

#: The clouds Snowflake runs in, as its region ids name them.
_CLOUDS = ("AWS", "AZURE", "GCP")

_SPELLINGS = (
    "Snowflake's region id (AWS_EU_CENTRAL_1, with or without its region group) or the "
    "cloud's code (eu-central-1)"
)
_FIX = (
    "Write the region SELECT CURRENT_REGION() shows for the account, or its cloud code, or "
    "remove binding.location.region."
)


def _refusal(message: str, *remediation: str) -> UnsupportedBindingError:
    return UnsupportedBindingError("snowflake-region", message, tuple(remediation))


def _declared_regions(contract: Mapping[str, Any]) -> Iterator[Tuple[str, Any]]:
    """``(label, region)`` for each Snowflake expose that declares a region; a text region
    with its surrounding spaces removed. An empty region declares none."""
    exposes = contract.get("exposes")
    for index, exposure in enumerate(exposes if isinstance(exposes, list) else []):
        if not isinstance(exposure, Mapping):
            continue
        binding = exposure.get("binding")
        if not isinstance(binding, Mapping) or not is_cloud(binding, "snowflake"):
            continue
        location = binding.get("location")
        if not isinstance(location, Mapping):
            continue
        region = location.get("region")
        if isinstance(region, str):
            region = region.strip()
        if region is None or region == "":
            continue
        expose_id = exposure.get("exposeId") or exposure.get("id")
        yield f"exposes[{index if expose_id is None else expose_id}]", region


def has_template(region: Any) -> bool:
    """``region`` still holds an ``{{ env.NAME }}`` placeholder."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    return isinstance(region, str) and ENV_TEMPLATE_RE.search(region) is not None


def region_problem(region: Any) -> Optional[str]:
    """``None`` when the check can compare ``region`` with the account's region: Snowflake's
    region id, with or without its group, or a cloud's code. Else why it cannot, as the end of
    a sentence that starts with the field."""
    from fluid_build.policy.sovereignty import is_multi_region, snowflake_region_parts

    if not isinstance(region, str):
        return f"not text ({type(region).__name__})"
    text = region.strip()
    shown = repr(text[:70])
    if not _REGION_TEXT.fullmatch(text):
        return f"{shown}, which is no region name"
    if snowflake_region_parts(text) is not None:
        return None
    if is_multi_region(text):
        return (
            f"{shown}, a multi-region or dual-region: it spans several regions, but a "
            "Snowflake account is in one region, which the plan compares"
        )
    if _HYPHENATED_ID.match(text):
        return f"{shown}, a Snowflake region id written with '-' for '_'"
    if not _CLOUD_CODE.fullmatch(text):
        return f"{shown}, which is no region name"
    return None


def _same_region_key(region: str) -> str:
    """What two spellings of one region share: the cloud's code, lower case."""
    from fluid_build.policy.sovereignty import snowflake_region_code

    return str(snowflake_region_code(region)).lower()


def region_findings(contract: Mapping[str, Any]) -> List[UnsupportedBindingError]:
    """The refusals for the declared regions of ``contract``'s Snowflake exposes.

    A region with an ``{{ env.NAME }}`` placeholder is judged once apply has filled it in
    (validate reads the contract as written; :func:`region_postconditions` reads it rendered).
    """
    refusals: List[UnsupportedBindingError] = []
    declared: Dict[str, Tuple[str, str]] = {}
    for label, region in _declared_regions(contract):
        if has_template(region):
            continue
        problem = region_problem(region)
        if problem is not None:
            refusals.append(
                _refusal(
                    f"{label}.binding.location.region is {problem}. It names the region the "
                    f"Snowflake account is in: {_SPELLINGS}.",
                    _FIX,
                )
            )
            continue
        declared.setdefault(_same_region_key(region), (label, region))
    if len(declared) > 1:
        named = "; ".join(f"{label} declares {region}" for label, region in declared.values())
        refusals.append(
            _refusal(
                f"The Snowflake exposes declare different regions ({named}), but the module "
                "applies to one Snowflake account, which is in one region.",
                "Declare the same binding.location.region on every Snowflake expose, or split "
                "the exposes into products that apply to their own account.",
            )
        )
    return refusals


def region_warnings(contract: Mapping[str, Any]) -> List[str]:
    """A warning for each declared region the region tables do not know. It may be newer than
    the tables, so it is not refused; the plan still compares it with the account's region."""
    from fluid_build.policy.sovereignty import is_cloud_region, snowflake_region_code

    warnings: List[str] = []
    for label, region in _declared_regions(contract):
        if has_template(region) or region_problem(region) is not None:
            continue
        code = str(snowflake_region_code(region)).lower()
        if not is_cloud_region(code):
            warnings.append(
                f"{label}.binding.location.region is '{region}', which names no region in the "
                "AWS, Azure or GCP region tables. The plan stops unless the Snowflake "
                "account's region (SELECT CURRENT_REGION()) is this one."
            )
    return warnings


def _has_qualifier(code: str) -> bool:
    """``code`` ends in letters after the region's number (``US_GOV_WEST_1_FHPLUS``)."""
    parts = code.split("_")
    return len(parts) > 1 and parts[-1].isalpha() and parts[-2][-1:].isdigit()


def account_region_ids(declared: str) -> str:
    """An RE2 pattern that matches the region id an account in ``declared`` reports, without
    its region group, in upper case (``AWS_EU_CENTRAL_1`` for ``PUBLIC.AWS_EU_CENTRAL_1``).

    ``declared`` as a Snowflake region id matches that id. As a cloud code it matches the id
    of that code in each cloud (``eu-central-1`` is ``AWS_EU_CENTRAL_1``, ``westeurope`` is
    ``AZURE_WESTEUROPE``), in Snowflake's own spelling where it has one
    (``switzerlandnorth`` is ``AZURE_SWITZERLANDN``). A qualified deployment of the region
    (``AWS_US_GOV_WEST_1_FHPLUS``) matches too, unless ``declared`` names a qualifier itself.

    The pattern holds only ``A-Z``, ``0-9``, ``_`` and the regex syntax around them, so it can
    be written into an OpenTofu string as it is. A :class:`ValueError` for what
    :func:`region_problem` refuses.
    """
    from fluid_build.policy.sovereignty import SNOWFLAKE_REGION_SPELLINGS, snowflake_region_parts

    if region_problem(declared) is not None:
        raise ValueError("not a region name")
    text = declared.strip()
    parts = snowflake_region_parts(text)
    if parts is not None:
        cloud, code = parts
        clouds: Tuple[str, ...] = (cloud,)
        qualified = _has_qualifier(code)
    else:
        code = text.upper().replace("-", "_")
        clouds = _CLOUDS
        qualified = False
    codes = {code}
    spelling = SNOWFLAKE_REGION_SPELLINGS.get(code.lower())
    if spelling:
        codes.add(spelling.upper())
    ids = sorted(f"{c}_{n}" for c in clouds for n in codes)
    if not all(re.fullmatch(r"[A-Z0-9_]+", i) for i in ids):
        raise ValueError("not a region name")
    return "^(?:" + "|".join(ids) + ")" + ("" if qualified else _QUALIFIER) + "$"


def _region_postcondition(declared: str) -> Dict[str, Any]:
    """The check that the account is in ``declared``: its region id, without the group,
    matches :func:`account_region_ids`. ``declared`` passed :func:`region_problem`, so neither
    it nor the pattern carries a quote, a backslash or template syntax."""
    pattern = account_region_ids(declared)
    region_id = 'reverse(split(".", upper(self.region)))[0]'
    return {
        "condition": tofu_ref(f'can(regex("{pattern}", {region_id}))'),
        "error_message": TofuExpr(
            f"The contract declares binding.location.region {declared}, but the Snowflake "
            "account is in ${self.region}. Point the Snowflake settings at an account in "
            f"{declared}, or correct binding.location.region."
        ),
    }


def account_data_key(contract: Mapping[str, Any]) -> str:
    """The name of the module's one ``data.snowflake_current_account`` block."""
    cid = safe_ident(contract.get("id") or contract.get("name") or "product")
    return safe_ident(f"{cid}_account")


def region_postconditions(contract: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """One check per declared region (the same text twice is one check).

    Raises the first :func:`region_findings` refusal, so what the check cannot compare never
    reaches the module, and refuses a region still written as ``{{ env.NAME }}``: the module is
    written from the rendered contract.
    """
    refusals = region_findings(contract)
    if refusals:
        raise refusals[0]
    checks: List[Dict[str, Any]] = []
    seen = set()
    for label, region in _declared_regions(contract):
        if has_template(region):
            raise _refusal(
                f"{label}.binding.location.region is still {region!r} when the module is "
                "written, so the account's region cannot be checked.",
                "Set the variable it names, or write the region.",
            )
        if region in seen:
            continue
        seen.add(region)
        checks.append(_region_postcondition(region))
    return checks


def emit_account_data(contract: Mapping[str, Any]) -> Dict[str, Any]:
    """``{"snowflake_current_account": {<key>: {...}}}`` with the region checks as the data
    source's postconditions, or ``{}`` when no Snowflake expose declares a region."""
    checks = region_postconditions(contract)
    if not checks:
        return {}
    body = {"lifecycle": {"postcondition": checks}}
    return {DATA_SOURCE: {account_data_key(contract): body}}


def merge_data(*parts: Mapping[str, Any]) -> Dict[str, Any]:
    """The plugin's ``data`` sub-tree from each module's own part (``emit_data``).

    Parts that name the same data source block (one ``data.snowflake_current_account`` serves
    every check on the account) are one block: their ``lifecycle`` pre- and postconditions are
    joined in order. Any other attribute the two give differently is a :class:`ValueError`
    naming the block, so no part can overwrite another's. The parts are not changed.
    """
    merged: Dict[str, Dict[str, Any]] = {}
    for part in parts:
        for data_type, blocks in (part or {}).items():
            into = merged.setdefault(data_type, {})
            for key, body in blocks.items():
                address = f"data.{data_type}.{key}"
                body = _checked_body(body, address)
                if key not in into:
                    into[key] = copy.deepcopy(body)
                else:
                    _join(into[key], body, address)
    return merged


def _checked_body(body: Any, address: str) -> Dict[str, Any]:
    """``body`` as a dict, with a ``lifecycle`` of ``None`` left out; a :class:`ValueError`
    naming the block for a body or a lifecycle that is not a block, or one that sets more
    than pre- and postconditions as lists."""
    if not isinstance(body, Mapping):
        raise ValueError(f"{address}: the block is not a mapping")
    checked = {name: value for name, value in body.items() if name != "lifecycle"}
    lifecycle = body.get("lifecycle")
    if lifecycle is None:
        return checked
    if not isinstance(lifecycle, Mapping):
        raise ValueError(f"{address}: lifecycle is not a block")
    for kind, checks in lifecycle.items():
        if kind not in ("precondition", "postcondition"):
            raise ValueError(f"{address}: a part sets lifecycle.{kind}")
        if not isinstance(checks, list):
            raise ValueError(f"{address}: lifecycle.{kind} is not a list")
    checked["lifecycle"] = lifecycle
    return checked


def _join(into: Dict[str, Any], body: Mapping[str, Any], address: str) -> None:
    for name, value in body.items():
        if name == "lifecycle":
            lifecycle = into.setdefault("lifecycle", {})
            for kind, checks in value.items():
                lifecycle.setdefault(kind, []).extend(copy.deepcopy(checks))
        elif name not in into:
            into[name] = copy.deepcopy(value)
        elif into[name] != value:
            raise ValueError(f"{address}: two parts set {name} differently")


#: The postcondition's message as ``tofu plan`` prints it: wrapped in human output and one
#: JSON string with ``-json``, hence ``\s+``. The account's region is read up to the dot that
#: ends the sentence; it is cut off when the output is.
_FAILURE_RE = re.compile(
    r"The\s+contract\s+declares\s+binding\.location\.region\s+([A-Za-z0-9_.-]+?),\s+but\s+"
    r"the\s+Snowflake\s+account\s+is\s+in\s+([A-Za-z0-9_.]+?)\.\s"
)
_FAILURE_START_RE = re.compile(
    r"The\s+contract\s+declares\s+binding\.location\.region\s+([A-Za-z0-9_.-]+?),\s+but\s+"
    r"the\s+Snowflake\b"
)

#: One per error the plan reports: a ``-json`` diagnostic line, or a human ``Error:`` heading.
_JSON_ERROR_RE = re.compile(r'"@level"\s*:\s*"error"')
_HUMAN_ERROR_RE = re.compile(r"(?m)^[\s│|]*Error:\s")


def _error_count(output: str) -> int:
    return len(_JSON_ERROR_RE.findall(output)) + len(_HUMAN_ERROR_RE.findall(output))


def explain_region_failure(output: str) -> Optional[UnsupportedBindingError]:
    """One clean line for a plan that failed the region check and nothing else, naming the
    declared region and the account's. ``None`` for any other output, and when the plan
    reported other errors too: the whole output is shown then, the region error with it."""
    start = _FAILURE_START_RE.search(output or "")
    if start is None or _error_count(output) > 1:
        return None
    from fluid_build.policy.sovereignty import snowflake_region_code

    declared = start.group(1)
    full = _FAILURE_RE.search(output or "")
    if full:
        live = full.group(2)
        code = str(snowflake_region_code(live))
        seen = f"in {live} ({code})" if code != live else f"in {live}"
    else:
        seen = "in a region the plan output does not show"
    return _refusal(
        f"the contract declares binding.location.region {declared}, but the Snowflake account "
        f"is {seen}. Nothing was applied.",
        f"Point the Snowflake settings (SNOWFLAKE_ACCOUNT) at an account in {declared}, or "
        "correct binding.location.region.",
    )


__all__ = [
    "DATA_SOURCE",
    "PREVIEW_FEATURE",
    "account_data_key",
    "account_region_ids",
    "emit_account_data",
    "explain_region_failure",
    "has_template",
    "merge_data",
    "region_findings",
    "region_postconditions",
    "region_problem",
    "region_warnings",
]
