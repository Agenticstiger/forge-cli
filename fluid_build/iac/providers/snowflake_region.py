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
text that is no region name, and a multi-region such as ``EU``, which no single account is in),
two exposes that declare different regions (one account is in one region), and a region written
with a placeholder whose variable name reads as a secret's: :func:`region_findings`. A region the
region tables do not know is a plan note (:func:`region_notices`), not a refusal or a warning: the
plan still compares it with the account's region. An empty region is no region, as the
sovereignty policy reads it.

A region may be written as ``{{ env.NAME }}``. ``fluid validate`` reads the contract as written
and judges such a region once apply has filled it in; the emitter reads the contract filled in,
and cannot tell a value that came from the environment from one written in the contract. So the
emitter, the module's check and the plan's messages show a region only in its canonical spelling,
and only when the region tables know it (:func:`shown_region`): a region name, whatever its
source. Any other region is named by its field (``fluid validate`` shows it as written), and the
module compares it with the account's region by the SHA-256 digests of its region ids
(:func:`_region_postcondition`), so the check, and what ``tofu`` prints when the check fails,
hold none of its text. The table COMMENT carries the contract as its author wrote it, placeholders
and all (``iac/contract_record.py``).
"""

from __future__ import annotations

import copy
import hashlib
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

#: Said instead of a region the emitter does not show (see the module docstring).
_NOT_SHOWN = "its text is not shown here, since it may come from the environment"

#: The account's region id without its region group, upper-cased, as an OpenTofu expression.
_ACCOUNT_REGION_ID = 'reverse(split(".", upper(self.region)))[0]'

#: The qualifiers Snowflake writes after a region id for a deployment in that region
#: (``AWS_US_GOV_WEST_1_FHPLUS``). A region id with any other letters there is not shown.
_KNOWN_QUALIFIERS = frozenset({"FHPLUS", "DOD"})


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


def _template_names(text: Any) -> List[str]:
    """The variable names of ``text``'s ``{{ env.NAME }}`` placeholders, in order, each once."""
    from fluid_build.util.env_templates import ENV_TEMPLATE_RE

    if not isinstance(text, str):
        return []
    return list(dict.fromkeys(m.group(1).strip() for m in ENV_TEMPLATE_RE.finditer(text)))


def names_a_secret(text: Any) -> bool:
    """``text`` holds an ``{{ env.NAME }}`` placeholder whose name reads as a secret's
    (:func:`~fluid_build.observability.secret_redactor.is_credential_variable_name`, the rule that
    keeps such a placeholder unfilled when a contract is rendered)."""
    from fluid_build.observability.secret_redactor import is_credential_variable_name

    return any(is_credential_variable_name(name) for name in _template_names(text))


def _placeholders(text: Any) -> str:
    """``text``'s placeholders, as ``{{ env.A }}, {{ env.B }}``: what a message may show of a
    region that still holds one (a part already filled in is not shown)."""
    return ", ".join("{{ env.%s }}" % name for name in _template_names(text))


def shown_region(region: Any) -> Optional[str]:
    """How a message may show ``region``, or ``None`` when it may not show it.

    A region the region tables know (AWS, Azure or GCP, in either spelling) is shown in its
    canonical spelling: a cloud code as written, a Snowflake region id upper-cased and without its
    region group, with a qualifier only when Snowflake writes one (:data:`_KNOWN_QUALIFIERS`).
    That text is a region name whatever the region's source. Anything else, a region group or
    letters after the region included, is not shown."""
    from fluid_build.policy.sovereignty import (
        is_cloud_region,
        snowflake_region_code,
        snowflake_region_parts,
    )

    if not isinstance(region, str) or region_problem(region) is not None:
        return None
    text = region.strip()
    if not is_cloud_region(str(snowflake_region_code(text)).lower()):
        return None
    parts = snowflake_region_parts(text)
    if parts is None:
        return text  # a cloud code the tables hold: letters, digits and '-'
    cloud, code = parts
    words = code.split("_")
    while len(words) > 1 and words[-1].isalpha() and words[-2][-1:].isdigit():
        if words.pop() not in _KNOWN_QUALIFIERS:
            return None
    return f"{cloud}_{code}"


def is_known_region(region: Any) -> bool:
    """``region`` may be shown (:func:`shown_region`)."""
    return shown_region(region) is not None


def region_problem(region: Any, *, show: bool = True) -> Optional[str]:
    """``None`` when the check can compare ``region`` with the account's region: Snowflake's
    region id, with or without its group, or a cloud's code. Else why it cannot, as the end of
    a sentence that starts with the field. ``show=False`` leaves the region's text out, for a
    caller that reads the contract filled in from the environment."""
    from fluid_build.policy.sovereignty import is_multi_region, snowflake_region_parts

    if not isinstance(region, str):
        return f"not text ({type(region).__name__})"
    text = region.strip()
    shown = repr(text[:70]) + ", " if show else ""
    hidden = "" if show else f" ({_NOT_SHOWN}; fluid validate shows it as written)"
    if not _REGION_TEXT.fullmatch(text):
        return f"{shown}{'which is ' if show else ''}no region name{hidden}"
    if snowflake_region_parts(text) is not None:
        return None
    if is_multi_region(text):
        return (
            f"{shown}a multi-region or dual-region{hidden}: it spans several regions, but a "
            "Snowflake account is in one region, which the plan compares"
        )
    if _HYPHENATED_ID.match(text):
        return f"{shown}a Snowflake region id written with '-' for '_'{hidden}"
    if not _CLOUD_CODE.fullmatch(text):
        return f"{shown}{'which is ' if show else ''}no region name{hidden}"
    return None


def _same_region_key(region: str) -> str:
    """What two spellings of one region share: the cloud's code, lower case."""
    from fluid_build.policy.sovereignty import snowflake_region_code

    return str(snowflake_region_code(region)).lower()


def _secret_refusal(label: str, region: str) -> UnsupportedBindingError:
    return _refusal(
        f"{label}.binding.location.region is written with {_placeholders(region)}, a variable "
        "whose name reads as a secret's. fluid never fills one into a region: the region is "
        "written into the module and shown in the plan.",
        "Write the region, or name a variable whose name does not read as a secret's: the "
        "rule that keeps credential-named variables out of a rendered contract matches words "
        "such as password, secret, token, key and auth in it.",
    )


def region_findings(
    contract: Mapping[str, Any], *, rendered: bool = False
) -> List[UnsupportedBindingError]:
    """The refusals for the declared regions of ``contract``'s Snowflake exposes.

    A region with an ``{{ env.NAME }}`` placeholder is judged once apply has filled it in
    (validate reads the contract as written; :func:`region_postconditions` reads it rendered),
    except one whose variable name reads as a secret's, which is never filled in and is refused
    here, by its placeholder. ``rendered=True`` is the emitter's reading of the contract filled
    in: a region is then shown only when the region tables know it (:func:`is_known_region`).
    """
    refusals: List[UnsupportedBindingError] = []
    declared: Dict[str, Tuple[str, str]] = {}
    for label, region in _declared_regions(contract):
        if names_a_secret(region):
            refusals.append(_secret_refusal(label, region))
            continue
        if has_template(region):
            continue
        problem = region_problem(region, show=not rendered)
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
        named = "; ".join(
            f"{label} declares {_shown(region, rendered)}" for label, region in declared.values()
        )
        refusals.append(
            _refusal(
                f"The Snowflake exposes declare different regions ({named}), but the module "
                "applies to one Snowflake account, which is in one region.",
                "Declare the same binding.location.region on every Snowflake expose, or split "
                "the exposes into products that apply to their own account.",
            )
        )
    return refusals


def _shown(region: str, rendered: bool) -> str:
    """``region`` as a message may show it: as written when the contract is read as written,
    else in its canonical spelling when the region tables know it (:func:`shown_region`), else a
    phrase that names no text."""
    if not rendered:
        return region
    return shown_region(region) or f"a region the region tables do not know ({_NOT_SHOWN})"


def region_notices(contract: Mapping[str, Any]) -> List[str]:
    """A plan note for each declared region the region tables do not know. It may be newer
    than the tables, so it is neither refused nor a ``fluid validate`` warning; the plan still
    compares it with the account's region. The note names the field, not the region: the
    contract it reads is filled in from the environment."""
    notices: List[str] = []
    for label, region in _declared_regions(contract):
        if has_template(region) or region_problem(region) is not None:
            continue
        if not is_known_region(region):
            notices.append(
                f"{label}.binding.location.region names a region the AWS, Azure and GCP "
                f"region tables do not know ({_NOT_SHOWN}), so no jurisdiction is read from "
                "it. The plan still stops unless the Snowflake account's region (SELECT "
                "CURRENT_REGION()) is this one."
            )
    return notices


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
    ids, qualified = _candidate_ids(declared)
    return "^(?:" + "|".join(ids) + ")" + ("" if qualified else _QUALIFIER) + "$"


def _candidate_ids(declared: str) -> Tuple[List[str], bool]:
    """``(ids, qualified)``: the region ids, without the group and upper-cased, an account in
    ``declared`` reports, and whether ``declared`` names a qualifier itself (then a qualified
    deployment of the region is not matched). See :func:`account_region_ids`."""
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
    return ids, qualified


def _region_postcondition(declared: str) -> Dict[str, Any]:
    """The check that the account is in ``declared``: its region id, without the group,
    is one of :func:`_candidate_ids` (with one qualifier after it, unless ``declared`` names one).

    A region :func:`shown_region` shows is matched by :func:`_pattern_condition` and named in the
    message, in that spelling. Any other region is matched by :func:`_digest_condition`, which
    gives the same verdict, and is not named: it may come from the environment, and ``tofu``
    prints the condition's source line and the message when the check fails. ``declared``
    passed :func:`region_problem`, so neither it nor the pattern carries a quote, a backslash or
    template syntax."""
    shown = shown_region(declared)
    if shown is not None:
        return {
            "condition": tofu_ref(_pattern_condition(declared)),
            "error_message": TofuExpr(
                f"The contract declares binding.location.region {shown}, but the Snowflake "
                "account is in ${self.region}. Point the Snowflake settings at an account in "
                f"{shown}, or correct binding.location.region."
            ),
        }
    return {
        "condition": tofu_ref(_digest_condition(declared)),
        "error_message": TofuExpr(
            f"The contract declares binding.location.region ({_UNKNOWN_DECLARED}), but the "
            "Snowflake account is in ${self.region}. Point the Snowflake settings at an "
            "account in the declared region, or correct binding.location.region."
        ),
    }


def _pattern_condition(declared: str) -> str:
    """The OpenTofu expression that holds when ``self.region`` is in ``declared``: the account's
    region id, without its group, matches :func:`account_region_ids`. A region the account does
    not report (null) fails it (``can``)."""
    return f'can(regex("{account_region_ids(declared)}", {_ACCOUNT_REGION_ID}))'


def _digest_condition(declared: str) -> str:
    """:func:`_pattern_condition`'s verdict without ``declared``'s text: the account's region id,
    without its group, or that id with one trailing ``_`` and letters dropped (the pattern's
    optional qualifier, unless ``declared`` names one), has the SHA-256 digest of one of
    :func:`_candidate_ids`. A region the account does not report (null) fails it (``try``)."""
    ids, qualified = _candidate_ids(declared)
    digests = "[" + ", ".join(f'"{_digest(i)}"' for i in ids) + "]"
    condition = f"contains({digests}, sha256({_ACCOUNT_REGION_ID}))"
    if not qualified:
        unqualified = f'replace({_ACCOUNT_REGION_ID}, "/_[A-Z]+$/", "")'
        condition += f" || contains({digests}, sha256({unqualified}))"
    return f"try({condition}, false)"


#: How the module's message names a declared region the region tables do not know.
_UNKNOWN_DECLARED = "a region the region tables do not know, not written in this module"


def _digest(region_id: str) -> str:
    """The SHA-256 of ``region_id`` in lower-case hex, as OpenTofu's ``sha256()`` gives it."""
    return hashlib.sha256(region_id.encode("utf-8")).hexdigest()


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
    refusals = region_findings(contract, rendered=True)
    if refusals:
        raise refusals[0]
    checks: List[Dict[str, Any]] = []
    seen = set()
    for label, region in _declared_regions(contract):
        if has_template(region):
            raise _refusal(
                f"{label}.binding.location.region still holds {_placeholders(region)} when the "
                "module is written, so the account's region cannot be checked.",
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
#: JSON string with ``-json``, hence ``\s+``. The declared region is its name, or the phrase
#: for one the region tables do not know (group 1 is then empty). The account's region is read
#: up to the dot that ends the sentence; it is cut off when the output is.
_DECLARED = (
    r"The\s+contract\s+declares\s+binding\.location\.region\s+"
    r"(?:\(a\s+region\s+the\s+region\s+tables\s+do\s+not\s+know[^)]*\)|([A-Za-z0-9_.-]+?)),\s+"
)
_FAILURE_RE = re.compile(
    _DECLARED + r"but\s+the\s+Snowflake\s+account\s+is\s+in\s+([A-Za-z0-9_.]+?)\.\s"
)
_FAILURE_START_RE = re.compile(_DECLARED + r"but\s+the\s+Snowflake\b")

#: One per error the plan reports: a ``-json`` diagnostic line, or a human ``Error:`` heading.
_JSON_ERROR_RE = re.compile(r'"@level"\s*:\s*"error"')
#: The blanks and frame characters before ``Error:`` stay on their line, so a long stretch of
#: blank lines is read once and not again from each of its line starts.
_HUMAN_ERROR_RE = re.compile(r"(?m)^(?:[^\S\n]|[│|])*Error:\s")


def _error_count(output: str) -> int:
    return len(_JSON_ERROR_RE.findall(output)) + len(_HUMAN_ERROR_RE.findall(output))


def plan_error_count(output: str) -> int:
    """The number of errors a plan's output reports (``-json`` diagnostics, or human ``Error:``
    headings), for an explainer that answers only when its check is the plan's only error."""
    return _error_count(output or "")


def region_digest_condition(declared: str) -> str:
    """The OpenTofu expression over ``self.region`` that holds when the account is in
    ``declared``, with no text of ``declared`` in it (:func:`_digest_condition`). Raises a
    :class:`ValueError` for what :func:`region_problem` refuses."""
    return _digest_condition(declared)


def explain_region_failure(output: str) -> Optional[UnsupportedBindingError]:
    """One clean line for a plan that failed the region check and reported no other error,
    naming the declared region (when the module names it) and the account's. ``None`` for any
    other output, and when the plan reported other errors too: the whole output is shown then,
    the region error with it."""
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
    if declared:
        named, target = f"binding.location.region {declared}", declared
    else:
        named = (
            "a binding.location.region the region tables do not know (fluid validate shows it "
            "as written)"
        )
        target = "the declared region"
    return _refusal(
        f"the contract declares {named}, but the Snowflake account is {seen}. Nothing was applied.",
        f"Point the Snowflake settings (SNOWFLAKE_ACCOUNT) at an account in {target}, or "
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
    "is_known_region",
    "merge_data",
    "names_a_secret",
    "plan_error_count",
    "region_digest_condition",
    "region_findings",
    "region_notices",
    "region_postconditions",
    "region_problem",
    "shown_region",
]
