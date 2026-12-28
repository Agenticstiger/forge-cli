# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The document of the Open Data Product Specification 4.3 **development draft**, not released.

The draft can name a FLUID contract and its build. The document holds:

* ``product.contract.default``: the FLUID contract of the product (``scope: product``), with
  the address the caller publishes it at and, for a build archive the caller gives, that
  archive's address and the SHA-256 of its bytes;
* one contract profile for each output (``scope: data``), whose ``id`` is the output's
  contract id. A reader finds the ``exposeId`` of a data access profile by that id;
* the data access, service levels and quality targets the contract states, and nothing else.

No address is made up: each comes from the caller or the contract. Each written value is
marked in the mapping report as ``declared`` (the contract says it), ``inferred`` (worked out
from a part of the contract that says something else), ``supplied`` (the caller gives it) or
``default`` (the specification requires it and nobody states it);
``observed``, a measurement, is never written, since an export reads no data. What the
document does not hold is listed with the reason, part by part.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from fluid_build.providers.base import ProviderError
from fluid_build.util.contract import expose_contract_id, get_contract_version

from .opds import (
    _FILE_FORMATS,
    _PORT_TYPE_BY_FORMAT,
    _date_or_none,
    _description_text,
    _is_written,
    _json_pointer_part,
    _leave_out_builds,
    _leave_out_outputs,
    _names_a_profile,
    _required_fields,
    _to_date,
    _unique_key,
    safe_url,
    sanitize,
)
from .statements import _pointer_part, leave_out, quality_targets, service_levels
from .versions import DRAFT_VERSION, declared_version, schema_url

if TYPE_CHECKING:
    from .opds import OdpsProvider

_NO_FIELD = "The export has no field for it."
_BUILD = "How the product is built stays in the FLUID contract, which its profile links."
_ROOT_REASONS = {
    "kind": "The specification always describes one data product.",
    "domain": "It is kept with the legal data holder, which the contract does not name.",
    "builds": _BUILD,
    "build": _BUILD,
}
_NOT_THE_STATUS = "The status of the document does not come from it."
_METADATA_REASONS = {
    "status": _NOT_THE_STATUS,
    "visibility": "The visibility given to the export is written instead.",
    "productType": "It sorts products by their place in a data mesh. The type says something else.",
    "sla": "It is not a field of the contract.",
}
_OUTPUT_REASONS = {
    "version": "The specification has a version of the product, not of an output.",
    "kind": "The specification has no field for the kind of an output.",
}
_NOT_AN_ADDRESS = "A path or a table name is not an address for consumers."
_NOT_IN_THE_ADDRESS = "accessURL holds the address alone. This part of the location is not added."
_TEAM = "A team is not the legal data holder."
_NO_LEGAL_NAME = (
    "The legal data holder is written with the legal name of an organization, which the "
    "contract does not give."
)
_MISSING = "The contract does not say it, and the specification requires it."
_CREDENTIAL = "It can hold a credential."
_METADATA_REASONS.update(
    {
        "createdAt": "FLUID does not say what was created.",
        "language": "It is not a field of the contract. --language names the language.",
        "tags": "The tags of the contract itself are written. These are not added to them.",
    }
)

#: Why a part is left out, by where it is. The first that matches the whole place wins.
_REASONS: Tuple[Tuple[str, str], ...] = (
    *((f"/{key}", why) for key, why in _ROOT_REASONS.items()),
    *((f"/metadata/{key}", why) for key, why in _METADATA_REASONS.items()),
    ("/metadata/owner/team", _TEAM),
    ("/lifecycle/state", _NOT_THE_STATUS),
    *((rf"/exposes/\d+/{key}", why) for key, why in _OUTPUT_REASONS.items()),
    (r"/exposes/\d+/binding/platform", "The specification has no field for the platform."),
    (r"/exposes/\d+/binding/format", "The list of formats of the specification does not take it."),
    (r"/exposes/\d+/binding/location/.+", _NOT_IN_THE_ADDRESS),
    (
        r"/exposes/\d+/binding/properties/compression",
        "The specification names none, gzip and zstd only.",
    ),
    (
        r"/exposes/\d+/contract/schema",
        "The specification does not list columns. The contract profile leads there.",
    ),
    (r".*/rules/\d+/id", "A quality target of the specification has no id."),
    (r".*/rules/\d+/severity", "A quality target of the specification has no severity."),
)

#: Containers whose parts are looked at one by one, whatever else names them: an entry for a
#: whole output or binding says something about a profile, not that every part of it is told.
_OPENED = re.compile(
    r"(?:/metadata(?:/owner)?|/lifecycle|/exposes(?:/\d+(?:/binding|/contract)?)?)?"
)
_RULE = re.compile(r"/exposes/\d+/contract/(?:dq|quality)/rules/\d+")
#: The parts of a rule that its quality targets are made of.
_RULE_PARTS = ("type", "selector", "threshold", "operator", "description")
_LANGUAGE = re.compile(r"[a-z]{2}")


@dataclass(frozen=True)
class DraftOptions:
    """What the caller says that the contract does not."""

    contract_url: Optional[str] = None
    #: ``exposeId`` to the address of that output's ODCS contract. An output it names has a
    #: profile of type ODCS; every other output has one of type FLUID, which points at the
    #: FLUID contract, since the export knows of no ODCS contract for it.
    odcs_urls: Mapping[str, str] = field(default_factory=dict)
    build: Optional[Path] = None
    build_url: Optional[str] = None
    visibility: Optional[str] = None
    status: Optional[str] = None
    product_type: Optional[str] = None
    #: The language of the names and descriptions, two small letters. FLUID has no field for it.
    language: Optional[str] = None


def file_digest(path: Path) -> str:
    """The SHA-256, as lowercase hex, of the bytes of the file at ``path``."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _address(value: str, option: str) -> str:
    """``value`` when it is an address the document may hold, else a refusal that does not
    quote it: an address can carry a password or a token."""
    text = str(value).strip()
    try:
        scheme = urlsplit(text).scheme.lower()
    except ValueError:
        scheme = ""
    if scheme not in ("http", "https") or safe_url(text) != text:
        raise ProviderError(
            f"{option} takes an http or https address without a user, password or query."
        )
    return text


def _check(options: DraftOptions, expose_ids: List[str]) -> None:
    if options.language is not None and not _LANGUAGE.fullmatch(options.language):
        raise ProviderError("--language takes two small letters, such as de.")
    if options.contract_url:
        _address(options.contract_url, "--contract-url")
    for name, url in options.odcs_urls.items():
        if name not in expose_ids:
            raise ProviderError(f"--odcs-url names no output of the contract: {name[:80]!r}")
        _address(url, "--odcs-url")
    if options.build_url:
        _address(options.build_url, "--build-url")
    if options.build is None:
        return
    if not options.build_url:
        raise ProviderError("--build needs --build-url: a checksum is of the file at that address.")
    if not options.build.is_file() or not options.build.name.endswith((".tgz", ".tar.gz")):
        raise ProviderError("--build takes the .tgz file that is published at --build-url.")


class _Report:
    """Where each written value comes from, and what was not written."""

    def __init__(self, left_out: List[Dict[str, str]]) -> None:
        self.values: List[Dict[str, str]] = []
        self.left_out = left_out

    def mark(self, at: str, mark: str, source: str = "", note: str = "") -> None:
        entry = {"at": at, "mark": mark}
        if source:
            entry["from"] = source
        if note:
            entry["note"] = note
        self.values.append(entry)


def build_draft(
    provider: "OdpsProvider",
    contract: Mapping[str, Any],
    options: DraftOptions,
    left_out: List[Dict[str, str]],
    defaulted: List[Dict[str, str]],
    values: List[Dict[str, str]],
) -> Dict[str, Any]:
    """The draft document of ``contract``. ``values`` and ``left_out`` take the mapping report,
    ``defaulted`` each required value that nobody states."""
    if not contract.get("id"):
        raise ProviderError("Contract missing required 'id' field")
    exposes = [
        (index, expose)
        for index, expose in enumerate(contract.get("exposes") or [])
        if isinstance(expose, Mapping)
    ]
    _check(options, [str(expose.get("exposeId") or "") for _, expose in exposes])
    metadata = contract.get("metadata")
    metadata = metadata if isinstance(metadata, Mapping) else {}
    lang = options.language or "en"

    report = _Report(left_out)
    product: Dict[str, Any] = {
        "details": {lang: _details(contract, metadata, options, lang, report, defaulted)}
    }
    if options.language is not None:
        report.mark(f"/product/details/{lang}", "supplied")
    else:
        why = "FLUID has no field for a language. --language names it."
        report.mark(f"/product/details/{lang}", "default", note=why)
        defaulted.append({"field": "language", "value": lang, "why": why})
    product["contract"], profile_of = _contract_profiles(
        provider, contract, exposes, options, report, defaulted
    )
    _statements(provider, contract, product, report)
    data_access = _data_access(provider, contract, profile_of, lang, report)
    if data_access:
        product["dataAccess"] = data_access
    _data_holder(provider, metadata, product, lang, report)
    _account(contract, report)

    product = sanitize(product)
    # A value the checks dropped from the document is left out, not written.
    for entry in report.values:
        if _holds(product, entry["at"]):
            values.append(entry)
        else:
            leave_out(left_out, entry.get("from") or entry["at"], _CREDENTIAL)
    return {
        "schema": schema_url(DRAFT_VERSION),
        "version": declared_version(DRAFT_VERSION),
        "product": product,
    }


def _holds(product: Any, pointer: str) -> bool:
    node: Any = {"product": product}
    for part in pointer.split("/")[1:]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, Mapping) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return False
    return True


def _details(
    contract: Mapping[str, Any],
    metadata: Mapping[str, Any],
    options: DraftOptions,
    lang: str,
    report: _Report,
    defaulted: List[Dict[str, str]],
) -> Dict[str, Any]:
    at = f"/product/details/{lang}"
    details: Dict[str, Any] = {}

    def put(key: str, value: Any, mark: str, source: str = "", note: str = "") -> None:
        details[key] = value
        report.mark(f"{at}/{key}", mark, source, note)

    name = contract.get("name")
    if isinstance(name, str) and name:
        put("name", name, "declared", "/name")
    else:
        put("name", contract["id"], "inferred", "/id", "The contract has no name.")
    put("productID", contract["id"], "declared", "/id")

    described = contract.get("description")
    text = _description_text(described)
    if text:
        source = "/description/purpose" if isinstance(described, Mapping) else "/description"
        put("description", text, "declared", source)
    if isinstance(described, Mapping):
        for part in ("usage", "limitations"):
            if part in described:
                leave_out(report.left_out, f"/description/{part}", _NO_FIELD)

    given = {
        "visibility": options.visibility,
        "status": options.status,
        "type": options.product_type,
    }
    for key, stated, source, fallback, why in _required_fields(contract, metadata):
        if given[key]:
            put(key, given[key], "supplied")
        elif stated:
            # The status of a lifecycle state and the type of a kind are worked out; so is a
            # status word the export reads as another one.
            said = stated if source == "/metadata/visibility" else metadata.get("status")
            as_said = source not in ("/lifecycle/state", "/kind") and said == stated
            put(key, stated, "declared" if as_said else "inferred", source)
        else:
            put(key, fallback, "default", note=why)
            defaulted.append({"field": key, "value": fallback, "why": why})

    tags, source = contract.get("tags"), "/tags"
    if not tags:
        tags, source = metadata.get("tags"), "/metadata/tags"
    if isinstance(tags, list) and tags:
        put("tags", list(tags), "declared", source)
        for number, tag in enumerate(tags):
            if isinstance(tag, str) and not _is_written(tag):
                leave_out(report.left_out, f"{source}/{number}", _CREDENTIAL)
    version = get_contract_version(contract)
    if version:
        source = "/version" if contract.get("version") else "/metadata/version"
        put("productVersion", version, "declared", source)
    proposition = metadata.get("value_proposition")
    if isinstance(proposition, str) and proposition:
        put("valueProposition", proposition, "declared", "/metadata/value_proposition")
    for key, held in (("created", "created_at"), ("updated", "updated_at")):
        if held not in metadata:
            continue
        when = _date_or_none(_to_date(metadata[held]))
        if when:
            put(key, when, "declared", f"/metadata/{held}")
        else:
            leave_out(report.left_out, f"/metadata/{held}", "It is not a date.")
    return details


def _contract_profiles(
    provider: "OdpsProvider",
    contract: Mapping[str, Any],
    exposes: List[Tuple[int, Mapping[str, Any]]],
    options: DraftOptions,
    report: _Report,
    defaulted: List[Dict[str, str]],
) -> Tuple[Dict[str, Dict[str, Any]], Dict[int, str]]:
    """``product.contract`` and, for each output (by ``id()``), the name of its profile."""
    at = "/product/contract/default"
    fluid_version = contract.get("fluidVersion")
    default: Dict[str, Any] = {"scope": "product", "type": "FLUID"}
    if fluid_version:
        default["version"] = str(fluid_version)
        report.mark(f"{at}/version", "declared", "/fluidVersion")
    default["id"] = str(contract["id"])
    report.mark(f"{at}/id", "declared", "/id")
    if options.contract_url:
        default["url"] = options.contract_url.strip()
        report.mark(f"{at}/url", "supplied")
    else:
        why = "No address of the FLUID contract was given, so its profile has no url."
        leave_out(report.left_out, "/", why)
    if options.build_url:
        default["buildURL"] = options.build_url.strip()
        report.mark(f"{at}/buildURL", "supplied")
    if options.build is not None:
        default["hashType"] = "SHA-256"
        default["checksum"] = file_digest(options.build)
        report.mark(f"{at}/checksum", "supplied")

    profiles = {"default": default}
    profile_of: Dict[int, str] = {}
    taken = {"default"}
    ids: Dict[str, int] = {}
    for index, expose in exposes:
        expose_id = str(expose.get("exposeId") or "")
        contract_of = expose_contract_id(contract, expose)
        # A reader joins by this id, so it is written whole or not at all.
        if not contract_of or sanitize(contract_of) != contract_of:
            why = "It has no contract id that can be written, so it has no contract profile."
            leave_out(report.left_out, f"/exposes/{index}", why)
            continue
        if contract_of in ids:
            raise ProviderError(
                f"exposes[{ids[contract_of]}] and exposes[{index}] have the same contract id, "
                "so a reader could not tell them apart."
            )
        ids[contract_of] = index
        name = expose_id if expose_id and _names_a_profile(expose_id) else f"port{index + 1}"
        key = _unique_key(name, taken)
        profile_of[id(expose)] = key
        odcs = expose_id in options.odcs_urls
        profile: Dict[str, Any] = {"scope": "data", "type": "ODCS" if odcs else "FLUID"}
        version = provider.odcs_contract_version if odcs else fluid_version
        at = f"/product/contract/{_pointer_part(key)}"
        if version:
            profile["version"] = str(version)
            if not odcs:
                report.mark(f"{at}/version", "declared", "/fluidVersion")
            elif provider.odcs_version_given:
                report.mark(f"{at}/version", "supplied")
            else:
                why = "The export does not read that contract. --odcs-version names its version."
                report.mark(f"{at}/version", "default", note=why)
                entry = {"field": "version of the ODCS profiles", "value": str(version), "why": why}
                if entry not in defaulted:
                    defaulted.append(entry)
        profile["id"] = contract_of
        declared = expose.get("contract")
        own = isinstance(declared, Mapping) and declared.get("id")
        source = f"/exposes/{index}/contract/id" if own else f"/exposes/{index}/exposeId"
        report.mark(f"{at}/id", "declared", source)
        url = options.odcs_urls[expose_id] if odcs else options.contract_url
        if url:
            profile["url"] = url.strip()
            report.mark(f"{at}/url", "supplied")
        profiles[key] = profile
    return profiles, profile_of


def _statements(
    provider: "OdpsProvider",
    contract: Mapping[str, Any],
    product: Dict[str, Any],
    report: _Report,
) -> None:
    outputs = provider._outputs(contract)
    for block, derive in (("SLA", service_levels), ("dataQuality", quality_targets)):
        sources: List[Tuple[str, str]] = []
        declarative = derive(outputs, report.left_out, _is_written, sources)
        if declarative:
            product[block] = {"declarative": declarative}
        for place, source in sources:
            report.mark(f"/product/{block}/declarative/{place}", "declared", source)
    _leave_out_builds(contract, report.left_out)


def _data_access(
    provider: "OdpsProvider",
    contract: Mapping[str, Any],
    profile_of: Dict[int, str],
    lang: str,
    report: _Report,
) -> Dict[str, Dict[str, Any]]:
    """``product.dataAccess``: how each output is read, linked to its contract profile."""
    exposes = contract.get("exposes") or []
    index_of = {id(expose): index for index, expose in enumerate(exposes)}
    data_access: Dict[str, Dict[str, Any]] = {}
    profiles = provider._data_access_profiles(exposes)
    _leave_out_outputs(exposes, profiles, report.left_out)
    for key, expose, built in profiles:
        source = f"/exposes/{index_of[id(expose)]}"
        at = f"/product/dataAccess/{_pointer_part(key)}"
        item: Dict[str, Any] = {}
        for named in ("title", "exposeId"):
            value = expose.get(named)
            if isinstance(value, str) and value:
                item["name"] = {lang: value}
                report.mark(f"{at}/name/{lang}", "declared", f"{source}/{named}")
                break
        described = _description_text(expose.get("description"))
        if described:
            item["description"] = {lang: described}
            report.mark(f"{at}/description/{lang}", "declared", f"{source}/description")

        binding = expose.get("binding")
        binding = binding if isinstance(binding, Mapping) else {}
        fmt = str(binding.get("format") or "").lower()
        item["outputPortType"] = built["outputPortType"]
        # A Delta table is not a database table: that it is read with SQL is worked out.
        says_it = fmt in _FILE_FORMATS or fmt in _PORT_TYPE_BY_FORMAT
        if says_it or (fmt.endswith("_table") and fmt != "delta_table"):
            report.mark(f"{at}/outputPortType", "declared", f"{source}/binding/format")
        else:
            report.mark(f"{at}/outputPortType", "inferred", f"{source}/binding")
        if "format" in built:
            item["format"] = built["format"]
            held = "binding/format" if binding.get("format") else "format"
            report.mark(f"{at}/format", "declared", f"{source}/{held}")
        if "compression" in built:
            item["compression"] = built["compression"]
            own = str(binding.get("compression") or "").strip().lower() == built["compression"]
            held = "binding/compression" if own else "binding/properties/compression"
            report.mark(f"{at}/compression", "declared", f"{source}/{held}")

        url, place = _consumer_address(binding.get("location"))
        if url:
            item["accessURL"] = url
            report.mark(f"{at}/accessURL", "declared", f"{source}/binding/location{place}")
        elif binding.get("location"):
            leave_out(report.left_out, f"{source}/binding/location", _NOT_AN_ADDRESS)
        if id(expose) in profile_of:
            pointer = _json_pointer_part(profile_of[id(expose)])
            item["contract"] = {"$ref": f"#/product/contract/{pointer}"}
        data_access[key] = item
    return data_access


def _consumer_address(location: Any) -> Tuple[Optional[str], str]:
    """The address a consumer reads at, when the location states one: an http(s) URL."""
    candidates = [("", location)]
    if isinstance(location, Mapping):
        candidates = [(f"/{name}", location.get(name)) for name in ("baseUrl", "url")]
    for place, value in candidates:
        if isinstance(value, str) and value.strip().lower().startswith(("http://", "https://")):
            safe = safe_url(value.strip())
            if safe:
                return safe, place
    return None, ""


def _data_holder(
    provider: "OdpsProvider",
    metadata: Mapping[str, Any],
    product: Dict[str, Any],
    lang: str,
    report: _Report,
) -> None:
    owner = metadata.get("owner")
    holder = provider._extract_data_holder_info(owner, lang) if owner else {}
    named = owner if isinstance(owner, Mapping) else {}
    if not holder:
        for key in ("name", "email", "description"):
            if key in named:
                leave_out(report.left_out, f"/metadata/owner/{key}", _NO_LEGAL_NAME)
        return
    product["dataHolder"] = holder
    if "email" in named and "email" not in holder[lang]:
        leave_out(report.left_out, "/metadata/owner/email", "It is not an email address.")
    organization = str(named.get("organization") or "").strip()
    sources = {
        "legalName": "organization" if organization else "org",
        "contactName": "name",
        "email": "email",
        "description": "description",
    }
    for key in holder[lang]:
        at = f"/product/dataHolder/{lang}/{key}"
        report.mark(at, "declared", f"/metadata/owner/{sources[key]}")


def _why_left_out(at: str) -> str:
    return next((why for place, why in _REASONS if re.fullmatch(place, at)), _NO_FIELD)


def _leave_unread(left_out: List[Dict[str, str]], node: Any, at: str, read: set) -> None:
    """List what of ``node``, the part of the contract at ``at``, nothing in ``read`` holds:
    the whole part when nothing of it is, else each of its own parts in turn."""
    parts: List[Tuple[Any, Any]] = []
    if isinstance(node, Mapping):
        parts = list(node.items())
    elif isinstance(node, list):
        parts = list(enumerate(node))
    if not (parts and _OPENED.fullmatch(at)):
        if at in read:
            return
        if not (parts and any(source.startswith(f"{at}/") for source in read)):
            leave_out(left_out, at, _why_left_out(at))
            return
    for key, child in parts:
        # A key is contract text too, and the report quotes it.
        if sanitize(str(key)) != str(key):
            leave_out(left_out, f"{at}/***", _NO_FIELD)
            continue
        _leave_unread(left_out, child, f"{at}/{_pointer_part(str(key))}", read)


def _account(contract: Mapping[str, Any], report: _Report) -> None:
    """List every part of the contract that nothing above wrote or listed."""
    # How the product is built is listed whole, beside what is said about its schedules.
    for key in ("builds", "build"):
        if key in contract:
            leave_out(report.left_out, f"/{key}", _BUILD)
    read = {entry["from"] for entry in report.left_out}
    for entry in report.values:
        source = entry.get("from")
        if not source:
            continue
        if _RULE.fullmatch(source):
            read.update(f"{source}/{part}" for part in _RULE_PARTS)
        else:
            read.add(source)
    # The id of an output names its profiles.
    exposes = contract.get("exposes") or []
    read.update(f"/exposes/{index}/exposeId" for index in range(len(exposes)))
    _leave_unread(report.left_out, contract, "", read)
