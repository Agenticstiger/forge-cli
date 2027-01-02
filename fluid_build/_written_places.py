# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What is said about a contract in the form for the engines, with the places of the file.

A check reads a 0.8 contract with each part at its place of 0.7.7
(:func:`fluid_build._forge_extensions.for_engines`). Its author wrote the part in an extension, so
each JSON Pointer and each written-out place of a finding goes through
:func:`fluid_build._forge_extensions.written_path`. Standard library only, and light:
``fluid validate`` imports it before it needs an extension.

A command that acts reads a 0.8 contract the same way, and its engines name places of 0.7.7 in
what they raise and print. The command line remembers the contract it read (:func:`remember`)
and puts every such text through :func:`said` where it goes out, once.
"""

from __future__ import annotations

import re
from typing import Any, Dict, FrozenSet, List, Mapping, Sequence, Tuple

from fluid_build._schema_versions import from_08_on
from fluid_build.util.named_items import position_of
from fluid_build.util.ref_confinement import format_pointer as json_pointer

_LISTS = ("errors", "warnings", "notes")
#: ``exposes[orders].contract.dq.rules[late]``, ``builds[load].properties.stream``, and
#: ``/exposes/0/contract/dq/rules/1``.
_DOTTED = re.compile(r"(?:exposes|builds)\[[^\]\s]+\](?:\.[A-Za-z_][\w-]*|\[[^\]\s]*\])*")
#: The parts of the contract itself; a URL that holds one of these words is no pointer.
_POINTER = re.compile(
    r"(?:/(?:exposes|builds)/\d+|(?<![\w.~%/-])/(?:alerts|orchestration))(?:/[\w~.-]*[\w~-])*"
)
_SEGMENT = re.compile(r"\[([^\]]*)\]|\.?([A-Za-z_][\w-]*)")
#: A place of 0.7.7 that a message names without saying which expose or build: its extension,
#: and its place in the extension.
_BARE = {
    "contract.invariants": ("DATA_RULES", "invariants"),
    "binding.properties.registry": ("KAFKA", "registry"),
    "binding.properties.topic": ("KAFKA", "topic"),
    "properties.parameters.spark": ("SPARK", "parameters"),
    "parameters.spark": ("SPARK", "parameters"),
    "properties.parameters.flink.management": ("STREAMS", "flinkManagement"),
    "parameters.flink.management": ("STREAMS", "flinkManagement"),
    "properties.package": ("STREAMS", "package"),
    "properties.stream": ("STREAMS", "stream"),
    "properties.mapping": ("STREAMS", "mapping"),
    "properties.sink.changes": ("STREAMS", "changes"),
    "sink.changes": ("STREAMS", "changes"),
}
#: Those of the operations and Snowflake extensions, which a message may name for a contract
#: that has none of them: "set alerts.defaults: false".
_TOOLS = {
    "alerts.routes": ("OPERATIONS", "alerts.routes"),
    "alerts.sla": ("OPERATIONS", "alerts.sla"),
    "alerts.defaults": ("OPERATIONS", "alerts.defaults"),
    "execution.orchestration.airflow.poolPerOutputTable": (
        "OPERATIONS",
        "airflow.poolPerOutputTable",
    ),
    "execution.orchestration.airflow.taskRunner": ("OPERATIONS", "airflow.taskRunner"),
    "orchestration.airflow.poolPerOutputTable": ("OPERATIONS", "airflow.poolPerOutputTable"),
    "orchestration.airflow.taskRunner": ("OPERATIONS", "airflow.taskRunner"),
    "iceberg.maintenance": ("OPERATIONS", "icebergMaintenance"),
    "execution.runtime.resources.computeClass": ("SNOWFLAKE", "computeClass"),
    "resources.computeClass": ("SNOWFLAKE", "computeClass"),
}
_BARE.update(_TOOLS)


def _hints(places: Mapping[str, Tuple[str, str]]) -> "re.Pattern[str]":
    """Each of ``places`` on its own, or behind the ``builds[].`` of a hint."""
    names = "|".join(map(re.escape, sorted(places, key=len, reverse=True)))
    return re.compile(rf"(?<![\w.\]/])((?:builds|exposes)\[\]\.)?({names})(?![\w-])")


_HINT = _hints(_BARE)
_TOOL_HINT = _hints(_TOOLS)


def place(holder: Any, *path: Any) -> str:
    """``path`` below ``holder``, a contract in the form for the engines or one of its outputs, as
    a message names it: where its author wrote it, such as ``contract.dq.rules[1]``."""
    from fluid_build._forge_extensions import written_path

    said = ""
    for step in written_path(holder, path):
        said += f"[{step}]" if isinstance(step, int) else f".{step}" if said else str(step)
    return said


def text(message: str, contract: Any) -> str:
    """``message`` with each place of ``contract``, which has the form for the engines, as its
    author wrote it. For a contract without an extension of Forge, only a 0.8 one is told where
    an alert, an Airflow setting, an upkeep or a compute class stands, and nothing else is
    changed."""
    from fluid_build._forge_extensions import used

    if used(contract):
        return _text(message, contract)
    if isinstance(contract, Mapping) and from_08_on(contract.get("fluidVersion")):
        return _TOOL_HINT.sub(_bare, message)
    return message


def pointer(found: str, contract: Any) -> str:
    """The JSON Pointer ``found`` into ``contract``, in the form for the engines, as one into
    the written contract."""
    from fluid_build._forge_extensions import used

    return _pointer(found, contract) if used(contract) else found


#: Under ``"contract"``, the 0.8 contract that the running command read last, in the form for
#: the engines. A command line runs one command in one process, and a build of it may run in a
#: thread of its own, which has to see the same.
_READ: Dict[str, Any] = {}


def remember(contract: Any) -> None:
    """Keep ``contract``, in the form for the engines, as the one :func:`said` speaks of. A
    contract before 0.8 is not kept: what is said about it stays word for word."""
    from_08 = isinstance(contract, Mapping) and from_08_on(contract.get("fluidVersion"))
    _READ["contract"] = contract if from_08 else None


def forget() -> None:
    """Keep no contract: a new command starts."""
    _READ.clear()


def said(value: Any) -> Any:
    """``value``, a text or an object or list of texts that a command is about to raise or print,
    with each place of the remembered contract as its author wrote it. ``value`` itself when no
    0.8 contract is remembered, and what is no text stays as it is."""
    contract = _READ.get("contract")
    return value if contract is None else _said(value, contract)


def _said(value: Any, contract: Any) -> Any:
    if isinstance(value, str):
        return _text(value, contract)
    if isinstance(value, dict):
        return {key: _said(item, contract) for key, item in value.items()}
    if type(value) in (list, tuple):
        return type(value)(_said(item, contract) for item in value)
    return value


def so_far(result: Any) -> Tuple[FrozenSet[str], ...]:
    """The errors, warnings and notes ``result`` has: what comes after is translated."""
    return tuple(frozenset(getattr(result, name)) for name in _LISTS)


def as_the_author_wrote(result: Any, engines: Any, since: Sequence[FrozenSet[str]]) -> None:
    """Give each finding of ``result`` that :func:`so_far` did not see in ``since``, made on
    ``engines``, the places of the written contract, as :func:`text` does."""
    result.read_for_engines = engines  # for the advice that is added when a report is built
    for name, before in zip(_LISTS, since, strict=True):
        messages: List[str] = getattr(result, name)
        # Not by position: a check may take an earlier error out again, such as one of a schema.
        for position, old in enumerate(messages):
            if old in before:
                continue
            new = messages[position] = text(old, engines)
            if old in result.issue_meta:
                event, at, fix = result.issue_meta.pop(old)
                result.issue_meta[new] = (event, pointer(at, engines), text(fix, engines))
            for tagged in (result.note_parts, result.spec_ids):
                if old in tagged:
                    tagged[new] = tagged.pop(old)


def _pointer(pointer: str, document: Any) -> str:
    """``pointer`` into ``document`` as a pointer into the written contract."""
    from fluid_build._forge_extensions import written_path

    if not pointer.startswith("/"):
        return pointer
    node: Any = document
    path: List[Any] = []
    for raw in pointer[1:].split("/"):
        step: Any = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(node, list) and step.isascii() and step.isdigit():
            step = int(step)
        path.append(step)
        try:
            node = node[step]
        except (KeyError, IndexError, TypeError):
            node = None
    return json_pointer(written_path(document, tuple(path)))


def _text(message: str, document: Any) -> str:
    message = _DOTTED.sub(lambda found: _dotted(found.group(0), document), message)
    message = _POINTER.sub(lambda found: _pointer(found.group(0), document), message)
    return _HINT.sub(_bare, message)


def _bare(found: "re.Match[str]") -> str:
    """A place of :data:`_BARE` as the extension has it."""
    from fluid_build import _forge_extensions

    extension, member = _BARE[found.group(2)]
    return f"{found.group(1) or ''}extensions.{getattr(_forge_extensions, extension)}.{member}"


def _dotted(place: str, document: Any) -> str:
    """``place``, written with dots, as the written contract has it, with the names it gave."""
    from fluid_build._forge_extensions import written_path

    node: Any = document
    path: List[Any] = []
    chosen: List[str] = []
    end = 0
    for segment in _SEGMENT.finditer(place):
        selector, key = segment.groups()
        if key is not None and isinstance(node, Mapping) and key in node:
            step: Any = key
        elif selector and isinstance(node, list) and position_of(node, selector) is not None:
            step = position_of(node, selector)
            chosen.append(selector)
        else:
            break
        path.append(step)
        node = node[step]
        end = segment.end()
    written = written_path(document, tuple(path))
    if written == tuple(path):
        return place
    # The first list is the exposes or builds; the rest pair up from the end, where an entry of a list
    # may have become a member named for it.
    numbers = sum(isinstance(step, int) for step in written)
    names = [*chosen[:1], *chosen[1:][len(chosen) - numbers :]]
    said = ""
    for step in written:
        if isinstance(step, int):
            name = names.pop(0) if names else ""
            said += f"[{step if not name or name.isdigit() else name}]"
        else:
            said += f".{step}" if said else str(step)
    return said + place[end:]
