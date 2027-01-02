# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Made-up YAML texts of contracts of 0.7.7, for the tests of ``fluid contract upgrade``.

Each has rules about data in every place, often parts of the other extensions too, comments of
every kind, and now and then flow style, anchors, CRLF, an odd indent, no final newline or a
byte order mark. The writer knows which
lines belong to a part that moves, so a test can say that every other line is still there.
"""

from __future__ import annotations

import json
import random
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Set

import yaml

#: Members that move into an extension, wherever they stand.
_MOVES = {"invariants", "identifierFormat", "sharedAttribute", "lifecycle", "minChildren"}
_MOVES |= {"package", "stream", "mapping", "spark", "protobuf", "topic", "registry"}
_MOVES |= {"alerts", "poolPerOutputTable", "taskRunner", "maintenance", "computeClass"}
_MOVES |= {"audience", "clearance", "contributorKey", "sensitiveSums", "perturbation"}
_MOVES |= {"placeholders", "profile", "producer", "changes"}
#: Members that go, or turn into ``{}``, when all they hold has moved.
_HOLDERS = {"dq", "rules", "contract", "properties", "parameters", "iceberg"}
_HOLDERS |= {"execution", "runtime", "resources", "orchestration", "airflow"}
_HOLDERS |= {"policy", "privacy", "masking", "sink"}
#: The masks that stand in an extension, in a list with those of the core.
DISTORTING = ("scale", "shift", "permute")


def _moves_out(listed: str, entry: Any) -> bool:
    """Whether ``entry`` of the list ``listed`` stands in a list of an extension afterwards."""
    if not isinstance(entry, dict):
        return False
    if listed == "masking":
        return entry.get("strategy") in DISTORTING
    return listed == "rules" and entry.get("type") == "condition"


@dataclass(frozen=True)
class Written:
    text: str
    #: The numbers of the lines of ``text``, from 0, that an upgrade may change or move.
    movable: Set[int]


def comments(text: str) -> "Counter[str]":
    """The comments of a text that this module wrote: each is ``# note N``."""
    return Counter(re.findall(r"# note \d+", text))


class _Writer:
    def __init__(self, rng: random.Random) -> None:
        self.rng = rng
        self.lines: List[str] = []
        self.movable: Set[int] = set()
        self.step = rng.choice([1, 2, 2, 2, 3, 4])
        self.dash_step = rng.choice([0, self.step, 2])
        self.flow = rng.choice([0.0, 0.0, 0.0, 0.05, 0.25])
        self.anchors = rng.random() < 0.15
        self.named: Dict[str, str] = {}
        self.count = 0

    def note(self) -> str:
        self.count += 1
        return f"# note {self.count}"

    def line(self, text: str, moves: bool) -> None:
        if moves:
            self.movable.add(len(self.lines))
        self.lines.append(text)

    def trailing(self) -> str:
        return " " * self.rng.randint(1, 3) + self.note() if self.rng.random() < 0.2 else ""

    def above(self, col: int, moves: bool) -> None:
        while self.rng.random() < 0.15:
            self.line(" " * col + self.note(), moves)

    def scalar(self, value: Any) -> str:
        if not isinstance(value, str):
            return json.dumps(value)
        style = self.rng.choice(["plain", "plain", "double", "single"])
        if style == "single":
            return "'" + value.replace("'", "''") + "'"
        if style == "plain" and re.fullmatch(r"[A-Za-z][A-Za-z0-9_./ <>=-]*[A-Za-z0-9]", value):
            if yaml.safe_load(value) == value:
                return value
        return json.dumps(value)

    def flowed(self, value: Any) -> str:
        return yaml.safe_dump(value, default_flow_style=True, width=10**9, sort_keys=False).strip()

    def mapping(self, value: Dict[str, Any], col: int, moves: bool, dash: str = "") -> None:
        keys = list(value)
        if self.rng.random() < 0.3:
            self.rng.shuffle(keys)
        for number, key in enumerate(keys):
            # The contract's own ``privacy`` is a part; that of an output's policy holds some.
            whole = (key == "privacy" and not col) or value[key] == "data_profile"
            inside = moves or key in _MOVES or whole
            start = dash if dash and not number else " " * col
            if not (dash and not number):
                if self.rng.random() < 0.05:
                    self.line("", moves)
                self.above(col, inside or key in _HOLDERS)
            self.member(key, value[key], start, col, inside)

    def member(self, key: str, value: Any, start: str, col: int, moves: bool) -> None:
        head = f"{start}{key}:"
        header = moves or key in _HOLDERS
        if key == "fluidVersion":
            self.line(f"{head} {self.scalar(value)}{self.trailing()}", True)
            return
        if not isinstance(value, (dict, list)) or not value:
            if key in ("check", "description") and self.rng.random() < 0.3:
                self.line(f"{head} {self.rng.choice(['|-', '>-'])}{self.trailing()}", moves)
                self.line(" " * (col + self.step) + str(value), moves)
            else:
                self.line(f"{head} {self.scalar(value)}{self.trailing()}", header)
            return
        if self.anchors and key == "identifierFormat":
            seen = self.named.get(json.dumps(value))
            if seen:
                self.line(f"{head} *{seen}{self.trailing()}", moves)
                return
            self.named[json.dumps(value)] = name = f"a{len(self.named)}"
            head = f"{head} &{name}"
        if self.rng.random() < self.flow and key not in ("exposes",):
            text = self.flowed(value)
            if ", " in text and self.rng.random() < 0.15:
                first, rest = text.split(", ", 1)
                self.line(f"{head} {first},  {self.note()}", header)
                self.line(" " * (col + self.step + 2) + rest, header)
            else:
                self.line(f"{head} {text}{self.trailing()}", header)
            return
        self.line(f"{head}{self.trailing()}", header)
        if isinstance(value, dict):
            self.mapping(value, col + self.step, moves)
        else:
            self.sequence(key, value, col + self.dash_step, moves)

    def sequence(self, key: str, values: List[Any], col: int, moves: bool) -> None:
        for value in values:
            inside = moves or _moves_out(key, value)
            self.above(col, inside)
            dash = " " * col + "- "
            if not isinstance(value, dict):
                self.line(f"{dash}{self.scalar(value)}{self.trailing()}", inside)
            elif self.rng.random() < self.flow:
                self.line(f"{dash}{self.flowed(value)}{self.trailing()}", inside)
            else:
                self.mapping(value, col + 2, inside, dash)
            if self.rng.random() < 0.07:
                self.line(" " * (col + 2) + self.note(), inside)


def _column(rng: random.Random, name: str, depth: int = 0) -> Dict[str, Any]:
    column: Dict[str, Any] = {"name": name, "type": rng.choice(["string", "integer", "date"])}
    if rng.random() < 0.3:
        column["identifierFormat"] = [{"prefixes": ["LIB-"], "mask": "9999"}]
    if rng.random() < 0.3:
        column["sharedAttribute"] = rng.choice(["branch", "city"])
    if rng.random() < 0.2:
        column["description"] = f"The column {name}"
    if depth < 2 and rng.random() < 0.15:
        column["type"] = "struct"
        column["fields"] = [
            _column(rng, f"{name}_{i}", depth + 1) for i in range(rng.randint(1, 3))
        ]
    return column


def _rule(rng: random.Random, index: int) -> Dict[str, Any]:
    rule: Dict[str, Any] = {"id": f"rule_{index}", "severity": rng.choice(["warn", "error"])}
    if rng.random() < 0.5:
        return {"type": "condition", **rule, "check": f"loan_id > {index}"}
    return {**rule, "type": "uniqueness", "selector": "loan_id"}


def _expose(rng: random.Random, name: str) -> Dict[str, Any]:
    schema = [{"name": "loan_id", "type": "integer"}]
    schema += [_column(rng, f"c{i}") for i in range(rng.randint(0, 4))]
    shape: Dict[str, Any] = {"schema": schema}
    if rng.random() < 0.5:
        shape["invariants"] = [
            {"id": f"inv_{i}", "check": "loan_id > 0"} for i in range(rng.randint(1, 3))
        ]
    if rng.random() < 0.7:
        shape["dq"] = {"rules": [_rule(rng, i) for i in range(rng.randint(1, 5))]}
        if rng.random() < 0.3:
            shape["dq"]["monitoring"] = {"enabled": True}
    expose: Dict[str, Any] = {
        "exposeId": name,
        "kind": "table",
        "binding": {"platform": "local", "format": "csv", "location": {"path": f"out/{name}.csv"}},
        "contract": shape,
    }
    if rng.random() < 0.4:
        entities = [{"name": f"e{i}", "type": "natural"} for i in range(rng.randint(1, 3))]
        for entity in entities:
            if rng.random() < 0.5:
                entity["lifecycle"] = {"activation": "loan_id"}
        ties = [
            {
                "name": f"r{i}",
                "to": "branches",
                "fromColumns": ["loan_id"],
                "toColumns": ["loan_id"],
                "cardinality": "many_to_one",
            }
            for i in range(rng.randint(1, 3))
        ]
        for tie in ties:
            if rng.random() < 0.5:
                tie["minChildren"] = rng.randint(0, 2)
        expose["semantics"] = {"entities": entities, "relationships": ties}
    return expose


def _stream_build(rng: random.Random) -> Dict[str, Any]:
    """A build with some of the parts of the streams, Spark, operations and Snowflake
    extensions."""
    properties: Dict[str, Any] = {"sql": "SELECT loan_id FROM raw_loans"}
    if rng.random() < 0.6:
        stream: Dict[str, Any] = {"kind": "kafka", "topic": "loans", "format": "json"}
        stream["schema"] = [{"name": "loan_id", "type": "integer"}]
        properties["stream"] = stream
        if rng.random() < 0.5:
            properties["mapping"] = {"columns": [{"name": "loan_id", "from": "loan_id"}]}
    if rng.random() < 0.6:
        properties["parameters"] = {"spark": {"runtime": "local"}}
        if rng.random() < 0.3:
            properties["parameters"]["shuffle"] = 4
    build: Dict[str, Any] = {
        "id": "ingest",
        "pattern": "embedded-logic",
        "engine": "spark",
        "properties": properties,
    }
    execution: Dict[str, Any] = {}
    if rng.random() < 0.5:
        execution["runtime"] = {"resources": {"computeClass": "small"}}
        if rng.random() < 0.5:
            execution["runtime"]["platform"] = "snowflake"
    if rng.random() < 0.4:
        runner = {"taskRunner": {"kind": "bash"}}
        execution["orchestration"] = {"engine": "airflow", "airflow": runner}
    if execution:
        build["execution"] = execution
    return build


def _topic(rng: random.Random) -> Dict[str, Any]:
    """An output that is a Kafka topic, with its settings."""
    properties: Dict[str, Any] = {"topic": {"partitions": 3}}
    if rng.random() < 0.5:
        properties["registry"] = {"kind": "glue", "registryName": "library"}
    return {
        "exposeId": "events",
        "kind": "stream",
        "binding": {
            "platform": "kafka",
            "format": "kafka_topic",
            "location": {"topic": "loans"},
            "properties": properties,
        },
        "contract": {"schema": [{"name": "loan_id", "type": "integer", "protobuf": {"field": 1}}]},
    }


def _other_parts(rng: random.Random, contract: Dict[str, Any]) -> None:
    """Parts of the extensions beside the rules about data, in some of the contracts."""
    if rng.random() < 0.3:
        contract["alerts"] = {"routes": [{"name": "team", "kind": "slack"}]}
    if rng.random() < 0.3:
        pools = {"poolPerOutputTable": True}
        contract["orchestration"] = {"engine": "airflow", "airflow": pools}
    if rng.random() < 0.3:
        upkeep = {"backend": "glue", "roleArn": "arn:aws:iam::123456789012:role/upkeep"}
        contract["exposes"][0]["iceberg"] = {"maintenance": upkeep}
    if rng.random() < 0.4:
        contract["builds"] = [_stream_build(rng)]
    if rng.random() < 0.3:
        contract["exposes"].append(_topic(rng))


def mask(rng: random.Random, column: str) -> Dict[str, Any]:
    """A mask of ``column``: of the core, or one that distorts, with its settings or without."""
    strategy = rng.choice(["hash", "mask", "tokenize", *DISTORTING, *DISTORTING])
    made: Dict[str, Any] = {"column": column, "strategy": strategy}
    if strategy == "shift" and rng.random() < 0.5:
        made["params"] = {"family": f"f_{column}", "maxDays": rng.randint(60, 400)}
    elif strategy == "mask" and rng.random() < 0.5:
        made["params"] = {"keepLast": rng.randint(0, 4)}
    return made


def protect(rng: random.Random, contract: Dict[str, Any]) -> None:
    """Masks, consumers, rules for releases, placeholders, a data profile and an outside
    producer, in some of the contracts."""
    for expose in contract["exposes"]:
        if rng.random() < 0.5:
            columns = [column["name"] for column in expose["contract"]["schema"]]
            rng.shuffle(columns)
            privacy: Dict[str, Any] = {
                "masking": [mask(rng, name) for name in columns[: rng.randint(1, 4)]]
            }
            if rng.random() < 0.3:
                privacy["contributorKey"] = ["loan_id"]
            if rng.random() < 0.3:
                privacy["sensitiveSums"] = "suppress"
            expose["policy"] = {"privacy": privacy}
            if rng.random() < 0.3:
                expose["policy"]["classification"] = "Confidential"
        for column in expose["contract"]["schema"]:
            if column["type"] == "string" and rng.random() < 0.3:
                column["placeholders"] = {"values": ["TBD"], "mustBeLessThan": 9}
        if expose["kind"] == "stream" and rng.random() < 0.5:
            expose["producer"] = {"kind": "external", "system": "the desk"}
    if rng.random() < 0.3:
        contract["privacy"] = {"formalDpRequired": False, "minimumCell": rng.randint(10, 90)}
    if rng.random() < 0.5:
        contract["consumers"] = [consumer(rng, number) for number in range(rng.randint(1, 3))]
    if rng.random() < 0.3:
        contract["exposes"].append(_profile())


def consumer(rng: random.Random, number: int) -> Dict[str, Any]:
    made: Dict[str, Any] = {"name": f"reader_{number}", "type": "application"}
    if rng.random() < 0.7:
        made["audience"] = rng.choice(["internal", "external"])
    if rng.random() < 0.7:
        made["clearance"] = rng.choice(["public", "internal", "confidential", "restricted"])
    return made


def _profile() -> Dict[str, Any]:
    return {
        "exposeId": "out_profile",
        "kind": "data_profile",
        "version": "1.0.0",
        "binding": {"platform": "local", "format": "json", "location": {"path": "out/profile"}},
        "profile": {
            "source": "out_0",
            "window": {"mode": "snapshot"},
            "columns": [{"name": "loan_id", "domain": "range", "edges": ["0", "9"]}],
            "families": ["histogram"],
            "disclosure": {"minCellSize": 10, "differencing": "accepted"},
        },
    }


def _environment(rng: random.Random, outputs: List[str]) -> Dict[str, Any]:
    """An entry of the ``environments`` block: the owner, and where some outputs are."""
    entry: Dict[str, Any] = {}
    if rng.random() < 0.5:
        entry["metadata"] = {"owner": {"team": rng.choice(["library", "operations"])}}
    changed = [name for name in outputs if rng.random() < 0.6]
    rng.shuffle(changed)
    if changed:
        entry["exposes"] = []
    for name in changed:
        change: Dict[str, Any] = {"exposeId": name, "labels": {"shift": "night"}}
        if rng.random() < 0.7:
            place = {"path": f"out/prod/{name}.csv"}
            change["binding"] = {"platform": "local", "format": "csv", "location": place}
        entry["exposes"].append(change)
    return entry


def _capture_build() -> Dict[str, Any]:
    """An acquisition build that applies changes, which a tool has to know."""
    return {
        "id": "capture",
        "pattern": "acquisition",
        "engine": "debezium",
        "capabilities": ["cdc", "streaming"],
        "properties": {
            "source": {
                "kind": "postgres",
                "connection": {"host": "db", "port": 5432, "database": "library", "user": "u"},
                "mode": "cdc",
                "streams": ["public.loans"],
            },
            "sink": {"format": "iceberg", "changes": "apply"},
        },
        "outputs": ["out_0"],
    }


def written_contract(rng: random.Random, capture: bool = False) -> Written:
    """A contract of 0.7.7 as a person might have written it, with something that moves. With
    ``capture`` it has a build that applies changes too."""
    first = _expose(rng, "out_0")
    first["contract"].setdefault("invariants", [{"id": "always", "check": "loan_id > 0"}])
    contract: Dict[str, Any] = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "library.loans",
        "name": "Library loans",
        "metadata": {"layer": "Bronze", "owner": {"team": "library"}},
        "exposes": [first] + [_expose(rng, f"out_{i}") for i in range(1, rng.randint(1, 3))],
    }
    if rng.random() < 0.4:
        outputs = [expose["exposeId"] for expose in contract["exposes"]]
        contract["environments"] = {
            name: _environment(rng, outputs) for name in ("prod", "dev", "1")[: rng.randint(1, 3)]
        }
    _other_parts(rng, contract)  # after the block, which changes none of what it adds
    protect(rng, contract)
    if capture:
        contract.setdefault("builds", []).append(_capture_build())
    writer = _Writer(rng)
    if rng.random() < 0.3:
        writer.line(writer.note(), False)
        if "alerts" in contract:  # a comment right above a part moves with it
            writer.line("", False)
    if rng.random() < 0.1:
        writer.line("---", False)
    writer.mapping(contract, 0, False)
    if rng.random() < 0.2:
        writer.line(writer.note(), False)
    newline = "\r\n" if rng.random() < 0.2 else "\n"
    text = newline.join(writer.lines) + ("" if rng.random() < 0.15 else newline)
    if rng.random() < 0.1:
        text = "\ufeff" + text
    return Written(text, writer.movable)
