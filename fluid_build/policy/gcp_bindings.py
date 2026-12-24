# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The Google Cloud part of ``bindings.json``: the access that ``fluid apply`` deploys.

Read from the IAM members of the module itself (``iac/providers/gcp.py``), not from a second
mapping of formats and roles, so the report and the deployment cannot differ. ``fluid policy
apply`` changes nothing on Google Cloud: it logs these entries.

An entry is one principal on one resource, with every role it gets there. The principal is the
identity in Google Cloud that ``binding.principals`` maps the contract's to.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

#: ``${google_bigquery_dataset.<name>.dataset_id}``, or the same of a ``data`` source.
_REF_RE = re.compile(r"\$\{(data\.)?(\w+)\.(\w+)\.\w+\}")

#: The members of a principal of the contract. The key's own member is left out: it is
#: BigQuery's service agent, which no grant names.
_MEMBERS = (
    "google_bigquery_dataset_iam_member",
    "google_bigquery_table_iam_member",
    "google_storage_bucket_iam_member",
    "google_data_catalog_policy_tag_iam_member",
    "google_bigquery_datapolicy_data_policy_iam_member",
)

_Bindings = List[Dict[str, Any]]


#: The formats that name a place on Google Cloud by themselves, without a platform.
_FORMATS = frozenset({"bigquery_table", "bigquery_view", "gcs_bucket"})


def is_on_gcp(binding: Any) -> bool:
    """Is what ``binding`` names on Google Cloud?"""
    from ..iac.provider_match import is_cloud

    if is_cloud(binding, "gcp"):
        return True
    return (
        isinstance(binding, Mapping)
        and not binding.get("platform")
        and binding.get("format") in _FORMATS
    )


def not_deployed(binding: Mapping[str, Any], permissions: Any) -> str:
    """Why ``fluid apply`` deploys nothing, or not all, of a grant of ``permissions`` on what
    ``binding`` names, or ``""``."""
    from ..iac.providers.gcp import roles_by_permission

    roles = roles_by_permission(binding)
    if roles is None:
        location = binding.get("location")
        place = [location.get(key) for key in ("warehouse", "bucket")] if location else []
        if "iceberg" in str(binding.get("format")).lower() and "{{" in str(place):
            return ""  # its bucket is what a variable holds
        return "fluid apply deploys no access there. Give the access outside the contract"
    asked = [permissions] if isinstance(permissions, str) else list(permissions or [])
    if not asked:
        return "it names no permission, and fluid apply deploys none for it. Name them"
    none = [str(p) for p in asked if str(p).strip().lower() not in roles]
    if not none:
        return ""
    return (
        f"{', '.join(none)} gives no role there, so fluid apply deploys nothing for it. "
        f"These do: {', '.join(roles)}"
    )


def compile_gcp_bindings(contract: Mapping[str, Any]) -> Tuple[_Bindings, List[str]]:
    """``(bindings, warnings)`` of the contract's exposes on Google Cloud.

    ``fluid apply`` deploys a contract whole or not at all. So one it refuses, for one grant or
    for anything else, has no entry, and the refusal is the warning.

    The contract is judged with its ``{{ env.X }}`` filled in, as apply reads it. Others read
    ``bindings.json``, and a variable's name does not say whether its value is a secret. So the
    entries are taken from the contract with a stand-in for each value (:class:`_StandIns`), and
    only when they are, filled in, exactly the ones that apply deploys."""
    from ..util.env_templates import missing_fields, render_contract

    exposes = [e for e in contract.get("exposes") or [] if isinstance(e, Mapping)]
    if not any(is_on_gcp(expose.get("binding")) for expose in exposes):
        return [], []
    quiet = logging.Logger(f"{__name__}.quiet")
    quiet.disabled = True
    filled = render_contract(contract, unset="defer", logger=quiet)
    if filled == contract:
        bindings, refusal = _compiled(contract)
    else:
        try:
            bindings, refusal = _compiled(filled)
        except Exception as exc:  # noqa: BLE001 - its text can hold a value
            raise RuntimeError(
                f"{type(exc).__name__} with the values of the environment. fluid plan shows it"
            ) from None
        if refusal is not None:
            refusal = f"{refusal[0]}. fluid plan shows the reason, which can hold a value.", ""
        else:
            stand_ins = _StandIns(contract, filled)
            listed = stand_ins.bindings(bindings)
            if listed is None:
                return [], [
                    "The access on GCP cannot be listed without what these variables hold: "
                    f"{', '.join(stand_ins.names)}. fluid plan --tofu shows it."
                ]
            bindings = listed
    if refusal is None:
        return bindings, []
    unset = sorted(missing_fields(contract))
    return [], [
        "fluid apply refuses this contract on GCP, so none of its access is deployed: "
        + (refusal[1] or refusal[0])
        + (f" Not set here, which can be the cause: {', '.join(unset)}." if unset else "")
    ]


#: The loggers of the emitter are these and the ones under them.
_EMITTER_LOGGERS = ("fluid_build.iac", "fluid_build.providers")
_SILENCE = threading.RLock()  # two at once would put back each other's levels


@contextmanager
def _emitter_silent() -> Iterator[None]:
    """Without the emitter's log lines, which can hold a value. Every other logger still writes.

    The warning of a masked description is written to the logger of the command line, so there
    only that line is left out, and it is said again to the next caller."""
    from ..iac import published_texts

    caller, left_out = threading.get_ident(), []

    def other(record: logging.LogRecord) -> bool:
        if record.thread != caller or record.pathname != published_texts.__file__:
            return True
        left_out.append(record.name)
        return False

    with _SILENCE:
        under = tuple(f"{name}." for name in _EMITTER_LOGGERS)
        own_level = [
            logger
            for name, logger in list(logging.root.manager.loggerDict.items())
            if name.startswith(under) and isinstance(logger, logging.Logger) and logger.level
        ]
        loggers = [*map(logging.getLogger, _EMITTER_LOGGERS), *own_level]
        levels = [logger.level for logger in loggers]
        published_texts.LOG.addFilter(other)
        try:
            for logger in loggers:
                logger.setLevel(logging.CRITICAL + 1)
            yield
        finally:
            for logger, level in zip(loggers, levels, strict=True):
                logger.setLevel(level)
            published_texts.LOG.removeFilter(other)
            if left_out:
                published_texts.forget_warnings()


def _compiled(contract: Mapping[str, Any]) -> Tuple[_Bindings, Optional[Tuple[str, str]]]:
    """The entries of ``contract``, or why ``fluid apply`` refuses it: which refusal it is, and
    its text."""
    from .._errors import ResidencyViolationError, SovereigntyViolationError
    from ..iac.base import UnsupportedBindingError
    from ..iac.packaging import PackagingError

    metadata = contract.get("metadata")
    if isinstance(metadata, Mapping) and "policies" in metadata:
        # In no schema, so ``fluid apply`` takes no contract with them; the module reads them.
        kept = {key: value for key, value in metadata.items() if key != "policies"}
        contract = {**contract, "metadata": kept}
    try:
        with _emitter_silent():
            return _bindings(contract), None
    except (
        UnsupportedBindingError,
        PackagingError,
        SovereigntyViolationError,
        ResidencyViolationError,
    ) as exc:
        return [], (str(getattr(exc, "kind", None) or type(exc).__name__), str(exc))


_PLACEHOLDER_RE = re.compile(r"\{\{.*?\}\}")
_PRINCIPAL_RE = re.compile(r"(?i)\s*(user|group|serviceaccount|domain)\s*:\s*(\S+)\s*")
#: Fields that say what an expose is. They stand in no entry, and no stand-in can take their place.
_SAYS_WHAT_IT_IS = frozenset({"platform", "format", "catalog", "kind", "type", "mode"})


class _StandIns:
    """A contract with a word of its own for each value of the environment.

    The words have the shape the emitter asks for (an identity, a ``gs://`` address), so the
    module is the one of the filled contract, and each word leads back to its placeholder. A
    placeholder has one word wherever it stands: two tables in ``{{ env.X }}`` are in one dataset.
    Two that hold one value here have two, since they can differ where the contract is applied. The
    ``sovereignty`` and ``encryption`` settings are left out: they decide whether apply refuses,
    which was asked before, and no entry holds them."""

    def __init__(self, contract: Mapping[str, Any], filled: Mapping[str, Any]) -> None:
        #: ``{word: (placeholder, value)}``.
        self._words: Dict[str, Tuple[str, str]] = {}
        self._contract = self._walk(contract, filled, "")

    @property
    def names(self) -> List[str]:
        written = " ".join(placeholder for placeholder, _value in self._words.values())
        return sorted(set(re.findall(r"env\.(\w+)", written)))

    def bindings(self, deployed: _Bindings) -> Optional[_Bindings]:
        """The entries with their placeholders, ``None`` when they are not ``deployed`` once
        each word is its value again. Those that only the values make one stay apart, each as
        the contract writes it."""
        try:
            found, refusal = _compiled(self._contract)
        except Exception:  # noqa: BLE001 - a field that no stand-in can take the place of
            return None
        if refusal is not None:
            return None
        real: _Bindings = []
        _merge(real, self._put(found, 1))
        if _sorted(real) != _sorted(deployed):
            return None
        listed: _Bindings = []
        _merge(listed, self._put(found, 0))
        return listed

    def _put(self, bindings: _Bindings, which: int) -> _Bindings:
        if not self._words:
            return bindings
        words = re.compile("|".join(sorted(map(re.escape, self._words), key=len, reverse=True)))

        def put(value: Any) -> Any:
            if not isinstance(value, str):
                return value
            return words.sub(lambda match: self._words[match.group(0)][which], value)

        return [{key: put(value) for key, value in entry.items()} for entry in bindings]

    def _new(self, placeholder: str, value: str, shape: str = "{}") -> str:
        for word, known in self._words.items():
            if known == (placeholder, value) and re.fullmatch(shape.format(r"fluidenv\d+x"), word):
                return word
        word = shape.format(f"fluidenv{len(self._words)}x")
        self._words[word] = (placeholder, value)
        return word

    def _walk(self, written: Any, filled: Any, key: str) -> Any:
        if isinstance(written, Mapping):
            # A principal's name is no field's, whatever it is.
            return {
                name: self._walk(item, filled[name], "" if key == "principals" else str(name))
                for name, item in written.items()
                if name not in ("sovereignty", "encryption")
            }
        if isinstance(written, list):
            return [self._walk(a, b, key) for a, b in zip(written, filled, strict=True)]
        if not isinstance(written, str) or written == filled or key in _SAYS_WHAT_IT_IS:
            return filled
        if _PLACEHOLDER_RE.fullmatch(written.strip()):
            return self._whole(written.strip(), filled)
        return _PLACEHOLDER_RE.sub(
            lambda match: self._part(match.group(0), written[: match.start()]), written
        ).strip()

    def _whole(self, placeholder: str, value: str) -> str:
        principal = _PRINCIPAL_RE.fullmatch(value)
        if principal:
            kind = principal.group(1).lower().replace("serviceaccount", "serviceAccount")
            shape = f"{kind}:{{}}.org" if kind == "domain" else f"{kind}:{{}}@fluidenv.org"
            return self._new(placeholder, f"{kind}:{principal.group(2)}", shape)
        address = re.fullmatch(r"(\w+)://([^/]+)(/.*)?", value)
        if address:
            scheme, bucket, path = address.groups()
            place = f"{scheme}://{self._new(placeholder, bucket)}"
            inner = (path or "").strip("/")
            return f"{place}/{self._new(placeholder, inner)}" if inner else place
        return self._word(placeholder, value)

    def _word(self, placeholder: str, value: str, before: str = "") -> str:
        """The word for ``value``, which stands after the text ``before``."""
        if re.fullmatch(r"\S+@\S+", value):
            service = value.lower().endswith(".gserviceaccount.com")
            host = "fluidenv.iam.gserviceaccount.com" if service else "fluidenv.org"
            return self._new(placeholder, value, f"{{}}@{host}")
        if before.endswith("@"):
            return self._new(placeholder, value, "{}.org")
        inner = value.strip("/")
        if not inner:
            return value
        start = value.index(inner)
        return value[:start] + self._new(placeholder, inner) + value[start + len(inner) :]

    def _part(self, placeholder: str, before: str) -> str:
        from ..util.env_templates import render_contract

        quiet = logging.Logger(f"{__name__}.quiet")
        quiet.disabled = True
        value = render_contract([placeholder], unset="defer", logger=quiet)[0]
        return placeholder if value == placeholder else self._word(placeholder, value, before)


def _sorted(bindings: _Bindings) -> List[str]:
    return sorted(
        json.dumps({**entry, "roles": sorted(entry["roles"])}, sort_keys=True) for entry in bindings
    )


def _bindings(contract: Mapping[str, Any]) -> _Bindings:
    from ..iac import get_iac_plugin

    plugin: Any = get_iac_plugin("gcp")
    module = {"": plugin.emit(contract, []), "data.": plugin.emit_data(contract, [])}
    bindings: _Bindings = []
    for kind in _MEMBERS:
        for _name, body in sorted((module[""].get(kind) or {}).items()):
            entry = {**_resource(kind, body, module), "principal": body["member"]}
            condition = body.get("condition")
            if condition:
                entry["condition"] = condition["expression"]
            _merge(bindings, [{"provider": "gcp", **entry, "roles": [body["role"]]}])
    return bindings


def _merge(bindings: _Bindings, more: _Bindings) -> None:
    """Add ``more``: the roles of one principal on one resource are one entry."""
    for entry in more:
        same = {k: v for k, v in entry.items() if k != "roles"}
        for there in bindings:
            if {k: v for k, v in there.items() if k != "roles"} == same:
                there["roles"] = list(dict.fromkeys([*there["roles"], *entry["roles"]]))
                break
        else:
            bindings.append(entry)


def _resource(kind: str, body: Mapping[str, Any], module: Mapping[str, Any]) -> Dict[str, Any]:
    """What a member is on, by the names Google Cloud knows it by."""
    if kind == "google_storage_bucket_iam_member":
        bucket = _named(body["bucket"], "name", module)
        return {"resource_type": "gcs.bucket", "resource_id": bucket, "bucket": bucket}
    if kind == "google_data_catalog_policy_tag_iam_member":
        tag = _name(body["policy_tag"])
        return _on_a_tag("datacatalog.policy_tag", tag, module)
    if kind == "google_bigquery_datapolicy_data_policy_iam_member":
        policy = module[""]["google_bigquery_datapolicy_data_policy"][_name(body["data_policy_id"])]
        return _on_a_tag("bigquery.data_policy", _name(policy["policy_tag"]), module)
    project: Optional[str] = body.get("project")
    dataset = _named(body["dataset_id"], "dataset_id", module)
    place = {"project": project, "dataset": dataset}
    parts = [project, dataset]
    if kind == "google_bigquery_table_iam_member":
        place["table"] = _named(body["table_id"], "table_id", module)
        parts.append(place["table"])
    return {
        "resource_type": "bigquery.table" if "table" in place else "bigquery.dataset",
        "resource_id": ".".join(str(part) for part in parts if part),
        **place,
    }


def _on_a_tag(kind: str, tag: str, module: Mapping[str, Any]) -> Dict[str, Any]:
    """What a member on the policy tag ``tag``, or on its masking policy, is on: the columns of
    the one table that carries it."""
    shown = module[""]["google_data_catalog_policy_tag"][tag]["display_name"]
    for body in module[""]["google_bigquery_table"].values():
        if f"google_data_catalog_policy_tag.{tag}.name" in str(body.get("schema")):
            place = {
                "project": body.get("project"),
                "dataset": _named(body["dataset_id"], "dataset_id", module),
                "table": body["table_id"],
            }
            where = ".".join(str(part) for part in place.values() if part)
            return {"resource_type": kind, "resource_id": f"{where}: {shown}", **place}
    return {"resource_type": kind, "resource_id": shown}


def _name(ref: Any) -> str:
    """The name of the module's resource that ``ref`` refers to."""
    match = _REF_RE.fullmatch(str(ref))
    return match.group(3) if match else str(ref)


def _named(value: Any, attribute: str, module: Mapping[str, Any]) -> str:
    """``value``, or what the resource of the module that it refers to is called."""
    ref = _REF_RE.fullmatch(str(value))
    if not ref:
        return str(value)
    source, kind, name = ref.groups()
    return str(((module[source or ""].get(kind) or {}).get(name) or {}).get(attribute) or value)
