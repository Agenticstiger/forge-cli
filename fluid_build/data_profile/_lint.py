# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The checks ``fluid validate`` runs on each ``kind: data_profile`` expose.

The JSON Schema (``$defs.exposeProfile``) checks the block's shape: the required fields,
the enums, the decimal-string patterns and the bounds. This module checks what it cannot:
fields refused in one mode or kind, every column the profile reads against the source's
schema and access rules, the order of edges and durations, and the combinations of
families, windows, noise and announcements ``RFC-data-profile-port.md`` refuses.

The disclosure rules follow statistical disclosure control practice (a minimum cell
size, and suppression that must not be undone by differencing two releases), as the
RFC records; this module only checks that a declaration asks for what those rules need.
A message names a field, a column name or a principal from the contract, never a value
of the data.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Set, Tuple

from fluid_build.util.iso_duration import iso_duration_seconds
from fluid_build.util.ref_confinement import format_pointer

#: The expose kind this module checks.
KIND = "data_profile"

_EVENT = "contract_data_profile"

#: Column type bases (``decimal(8,2)`` is ``decimal``) a ``range`` column may have.
_NUMBER_TYPES = frozenset(
    {
        "int",
        "integer",
        "int2",
        "int4",
        "int8",
        "int16",
        "int32",
        "int64",
        "tinyint",
        "smallint",
        "mediumint",
        "bigint",
        "long",
        "longint",
        "float",
        "float4",
        "float8",
        "float32",
        "float64",
        "double",
        "double precision",
        "real",
        "decimal",
        "dec",
        "numeric",
        "number",
        "bignumeric",
        "money",
    }
)

#: Column type bases a ``category`` column may have: text, whose values are labels.
_TEXT_TYPES = frozenset(
    {
        "string",
        "text",
        "varchar",
        "varchar2",
        "nvarchar",
        "char",
        "nchar",
        "character",
        "character varying",
        "enum",
    }
)

#: Column type bases a window or sequence time column may have.
_TIME_TYPES = frozenset(
    {
        "date",
        "datetime",
        "datetime2",
        "smalldatetime",
        "timestamp",
        "timestamptz",
        "timestamp_tz",
        "timestamp_ntz",
        "timestamp_ltz",
        "timestampntz",
    }
)

#: Source sensitivities whose values are identifiers, so never a published label.
_IDENTIFYING = frozenset({"pii", "phi"})

#: Permissions that read (``providers/_access_grants.READ_VERBS``).
_READ_VERBS = frozenset({"read", "select", "query", "admin", "owner"})


@dataclass(frozen=True)
class Finding:
    """One finding: ``severity`` is ``error`` or ``warning``; ``path`` locates it."""

    severity: str
    path: Tuple[Any, ...]
    message: str
    fix: str = ""
    event: str = _EVENT

    @property
    def where(self) -> str:
        out = ""
        for part in self.path:
            out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
        return out

    @property
    def display(self) -> str:
        """The line ``fluid validate`` prints."""
        text = f"{self.where}: {self.message}"
        return f"{text}; {self.fix}" if self.fix else text

    @property
    def pointer(self) -> str:
        return format_pointer(list(self.path))


def _base_type(raw: Any) -> str:
    text = str(raw or "").strip().lower()
    return " ".join(text.split("(", 1)[0].split())


def _decimal(raw: Any) -> Optional[Decimal]:
    if not isinstance(raw, str):
        return None
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    return value if value.is_finite() else None


def _seconds(raw: Any, *, longest: bool = False) -> Optional[int]:
    try:
        return iso_duration_seconds(raw, longest=longest)
    except ValueError:
        return None


def _strings(raw: Any) -> List[str]:
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else []


def _mapping(raw: Any) -> Mapping[str, Any]:
    return raw if isinstance(raw, Mapping) else {}


def _identity(raw: Any) -> str:
    """A principal for comparison: type prefix dropped, case folded (as ``identity_key``)."""
    from fluid_build.providers._access_grants import identity_key

    return identity_key(raw)


class _Expose:
    """One ``kind: data_profile`` expose being checked."""

    def __init__(
        self,
        contract: Mapping[str, Any],
        index: int,
        expose: Mapping[str, Any],
        exposes: Sequence[Any],
    ) -> None:
        self.contract = contract
        self.index = index
        self.expose = expose
        self.exposes = exposes
        self.profile = _mapping(expose.get("profile"))
        self.findings: List[Finding] = []
        self.source_schema: Dict[str, Mapping[str, Any]] = {}
        self.source: Mapping[str, Any] = {}

    # -- reporting ---------------------------------------------------------------------

    def error(self, where: Tuple[Any, ...], message: str, fix: str = "") -> None:
        self.findings.append(Finding("error", ("exposes", self.index) + where, message, fix))

    def warn(self, where: Tuple[Any, ...], message: str, fix: str = "") -> None:
        self.findings.append(Finding("warning", ("exposes", self.index) + where, message, fix))

    # -- the checks ------------------------------------------------------------------

    def check(self) -> List[Finding]:
        if "contract" in self.expose:
            self.error(
                ("contract",),
                "a data_profile expose has no contract block: what it serves is the profile "
                "state format, fixed by the spec",
                "remove the contract block and declare what is profiled under profile",
            )
        if not self.profile:
            return self.findings
        if not self._source():
            return self.findings
        columns = self._columns()
        families = set(_strings(self.profile.get("families")))
        self._entity(columns)
        self._families(columns, families)
        self._group_by(columns)
        self._pairs(columns)
        self._sequence(columns, families)
        self._window()
        self._disclosure()
        self._announce()
        self._restrictions(columns)
        return self.findings

    def _source(self) -> bool:
        """``profile.source`` names a non-profile expose of this contract with a schema."""
        name = self.profile.get("source")
        if not isinstance(name, str):
            return False
        found = [
            item
            for item in self.exposes
            if isinstance(item, Mapping) and item.get("exposeId") == name
        ]
        if not found:
            self.error(
                ("profile", "source"),
                f"names {name!r}, which is not an exposeId of this contract",
                "name an expose of this contract: a profile describes only data its own "
                "product owns",
            )
            return False
        source = found[0]
        if source.get("kind") == KIND:
            self.error(
                ("profile", "source"),
                f"names {name!r}, which is itself a data_profile",
                "profile the expose the other profile describes",
            )
            return False
        schema = _mapping(source.get("contract")).get("schema")
        if not isinstance(schema, list) or not schema:
            self.error(
                ("profile", "source"),
                f"names {name!r}, which has no contract.schema to profile",
                "declare the source's columns in its contract.schema",
            )
            return False
        self.source = source
        for column in schema:
            if isinstance(column, Mapping) and isinstance(column.get("name"), str):
                self.source_schema.setdefault(column["name"], column)
        return True

    def _known(self, where: Tuple[Any, ...], name: Any, what: str) -> bool:
        if not isinstance(name, str):
            return False
        if name not in self.source_schema:
            self.error(
                where,
                f"{what} {name!r} is not a column of the source " f"{self.profile.get('source')!r}",
                "name a column of the source's contract.schema",
            )
            return False
        return True

    def _type(self, name: str) -> str:
        return _base_type(self.source_schema[name].get("type"))

    def _columns(self) -> Dict[str, str]:
        """``{column: domain}`` for each profiled column that is in the source, once."""
        out: Dict[str, str] = {}
        raw = self.profile.get("columns")
        for i, column in enumerate(raw if isinstance(raw, list) else []):
            if not isinstance(column, Mapping):
                continue
            where = ("profile", "columns", i)
            name, domain = column.get("name"), column.get("domain")
            if isinstance(name, str) and name in out:
                self.error(where + ("name",), f"profiles {name!r} twice", "list each column once")
                continue
            if not self._known(where + ("name",), name, "column"):
                continue
            if domain == "range":
                if self._type(name) not in _NUMBER_TYPES:
                    self.error(
                        where + ("domain",),
                        f"range needs a numeric column, and {name!r} is "
                        f"{self.source_schema[name].get('type')!r}",
                        "profile it as a category, or bucket a numeric column",
                    )
                self._edges(where, column)
            elif domain == "category":
                for key in ("edges", "resolution"):
                    if key in column:
                        self.error(
                            where + (key,),
                            f"a category column has no {key}: its categories are counted "
                            "as they occur",
                            f"remove {key}, or make the column a range",
                        )
                if self._type(name) not in _TEXT_TYPES:
                    self.error(
                        where + ("domain",),
                        f"category needs a text column, and {name!r} is "
                        f"{self.source_schema[name].get('type')!r}",
                        "bucket a numeric column as a range",
                    )
                sensitivity = str(self.source_schema[name].get("sensitivity") or "").lower()
                if sensitivity in _IDENTIFYING:
                    self.error(
                        where + ("domain",),
                        f"{name!r} is marked sensitivity: {sensitivity} on the source, so its "
                        "labels would be identifiers",
                        "bucket it as a range, use it as profile.entity, or leave it out",
                    )
            else:
                continue
            out[name] = domain
        return out

    def _edges(self, where: Tuple[Any, ...], column: Mapping[str, Any]) -> None:
        edges = column.get("edges")
        values = [_decimal(edge) for edge in edges] if isinstance(edges, list) else []
        if not values or any(value is None for value in values):
            return  # the schema reports a missing or malformed edge
        for i in range(1, len(values)):
            if values[i] <= values[i - 1]:
                self.error(
                    where + ("edges", i),
                    "edges must strictly increase",
                    "list each edge once, from the lowest to the highest",
                )
                return
        if "resolution" not in column:
            return
        resolution = _decimal(column.get("resolution"))
        if resolution is None:
            return
        if resolution <= 0:
            self.error(
                where + ("resolution",),
                "resolution must be above 0",
                'give the step values are rounded to, such as "0.01"',
            )
            return
        for i, value in enumerate(values):
            if value % resolution != 0:
                self.error(
                    where + ("edges", i),
                    "every edge must be a multiple of the column's resolution",
                    "move the edge to a multiple of resolution, or make resolution finer",
                )
                return

    def _entity(self, columns: Mapping[str, str]) -> None:
        entity = self.profile.get("entity")
        if entity is None:
            return
        if not self._known(("profile", "entity"), entity, "entity"):
            return
        published = set(columns)
        published.update(_strings(self.profile.get("groupBy")))
        for pair in self.profile.get("pairs") or []:
            published.update(_strings(pair))
        published.add(_mapping(self.profile.get("sequence")).get("activity"))
        if entity in published:
            self.error(
                ("profile", "entity"),
                f"{entity!r} is the privacy unit, which is never published, and the profile "
                "also profiles it",
                "remove it from columns, groupBy, pairs and sequence.activity, or name "
                "another entity",
            )

    def _families(self, columns: Mapping[str, str], families: Set[str]) -> None:
        ranges = [name for name, domain in columns.items() if domain == "range"]
        for family in ("moments", "quantiles"):
            if family in families and not ranges and columns:
                self.error(
                    ("profile", "families"),
                    f"{family} applies to range columns, and the profile has none",
                    f"add a range column, or remove {family}",
                )
        if "moments" in families:
            raw = self.profile.get("columns")
            for i, column in enumerate(raw if isinstance(raw, list) else []):
                if (
                    isinstance(column, Mapping)
                    and column.get("domain") == "range"
                    and "resolution" not in column
                ):
                    self.error(
                        ("profile", "columns", i),
                        "moments sums rounded values, and this range column has no resolution",
                        'add resolution, the step values are rounded to, such as "0.01"',
                    )
        if "quantiles" in families and not self.profile.get("quantiles"):
            self.error(
                ("profile", "families"),
                "quantiles needs the probabilities in profile.quantiles",
                'add profile.quantiles, such as ["0.5", "0.9"]',
            )
        if self.profile.get("quantiles") and "quantiles" not in families:
            self.warn(
                ("profile", "quantiles"),
                "is declared, and the quantiles family is not, so no quantile is computed",
                "add quantiles to families, or remove profile.quantiles",
            )

    def _group_by(self, columns: Mapping[str, str]) -> None:
        for i, name in enumerate(self.profile.get("groupBy") or []):
            if isinstance(name, str) and columns.get(name) != "category":
                self.error(
                    ("profile", "groupBy", i),
                    f"{name!r} is not a category column of the profile",
                    "group by a column listed in profile.columns with domain: category",
                )

    def _pairs(self, columns: Mapping[str, str]) -> None:
        for i, pair in enumerate(self.profile.get("pairs") or []):
            names = _strings(pair)
            if len(names) == 2 and names[0] == names[1]:
                self.error(
                    ("profile", "pairs", i),
                    "pairs two different columns; a column's own sum of squares is in moments",
                    "name two different range columns",
                )
                continue
            for j, name in enumerate(names):
                if columns.get(name) != "range":
                    self.error(
                        ("profile", "pairs", i, j),
                        f"{name!r} is not a range column of the profile",
                        "pair two columns listed in profile.columns with domain: range",
                    )

    def _sequence(self, columns: Mapping[str, str], families: Set[str]) -> None:
        sequence = self.profile.get("sequence")
        wanted = sorted(families & {"transitions", "dwell"})
        if not wanted:
            if sequence is not None:
                self.warn(
                    ("profile", "sequence"),
                    "is declared, and neither transitions nor dwell is, so it is not used",
                    "add transitions or dwell to families, or remove sequence",
                )
            return
        if self.profile.get("entity") is None:
            self.error(
                ("profile", "families"),
                f"{' and '.join(wanted)} order each entity's events, and the profile has no "
                "entity",
                "set profile.entity to the column that identifies whose events they are",
            )
        if not isinstance(sequence, Mapping):
            self.error(
                ("profile", "families"),
                f"{' and '.join(wanted)} need profile.sequence",
                "add sequence with the activity and time columns",
            )
            return
        activity, time = sequence.get("activity"), sequence.get("time")
        if isinstance(activity, str) and columns.get(activity) != "category":
            self.error(
                ("profile", "sequence", "activity"),
                f"{activity!r} is not a category column of the profile, so its labels would "
                "escape the minimum cell size",
                "list the activity column in profile.columns with domain: category",
            )
        if self._known(("profile", "sequence", "time"), time, "time column"):
            if self._type(time) not in _TIME_TYPES:
                self.error(
                    ("profile", "sequence", "time"),
                    f"{time!r} is not a date or timestamp column",
                    "order events by a date or timestamp column",
                )
        edges = sequence.get("dwellEdges")
        if "dwell" in families and edges is None:
            self.error(
                ("profile", "sequence"),
                "dwell needs dwellEdges, the buckets of the time between two events",
                "add dwellEdges, such as [PT0S, PT1H, P1D]",
            )
        if isinstance(edges, list):
            seconds = [_seconds(edge) for edge in edges]
            for i, value in enumerate(seconds):
                if value is None:
                    self.error(
                        ("profile", "sequence", "dwellEdges", i),
                        "is not an ISO 8601 duration",
                        "write a duration such as PT1H or P1D",
                    )
                    return
                if i and value <= seconds[i - 1]:  # type: ignore[operator]
                    self.error(
                        ("profile", "sequence", "dwellEdges", i),
                        "dwellEdges must strictly increase",
                        "list each duration once, from the shortest to the longest",
                    )
                    return

    def _window(self) -> None:
        window = _mapping(self.profile.get("window"))
        mode = window.get("mode")
        if mode == "snapshot":
            for key in ("column", "length"):
                if key in window:
                    self.error(
                        ("profile", "window", key),
                        "a snapshot window profiles the whole source at each refresh and has "
                        f"no {key}",
                        f"remove {key}, or use mode: tumbling",
                    )
            return
        if mode != "tumbling":
            return
        column = window.get("column")
        if self._known(("profile", "window", "column"), column, "window column"):
            if self._type(column) not in _TIME_TYPES:
                self.error(
                    ("profile", "window", "column"),
                    f"{column!r} is not a date or timestamp column",
                    "cut windows on a date or timestamp column",
                )
        if "length" not in window:
            return
        length = _seconds(window.get("length"), longest=True)
        if length is None or length == 0:
            self.error(
                ("profile", "window", "length"),
                "is not an ISO 8601 duration above zero",
                "write a duration such as P1D or P7D",
            )
            return
        slo = _mapping(self.expose.get("qos")).get("freshnessSLO")
        if slo is None:
            return
        freshness = _seconds(slo)
        if freshness is not None and freshness <= length:
            self.error(
                ("qos", "freshnessSLO"),
                f"must be longer than the window length {window.get('length')}: a window is "
                "published when it closes, so the newest state is at least that old just "
                "before the next one lands",
                "set freshnessSLO above the window length, such as the length plus one day",
            )

    def _disclosure(self) -> None:
        disclosure = _mapping(self.profile.get("disclosure"))
        noise = disclosure.get("noise")
        mode = _mapping(self.profile.get("window")).get("mode")
        if mode == "snapshot" and noise is None and disclosure.get("differencing") != "accepted":
            self.error(
                ("profile", "window", "mode"),
                "a snapshot counts the same rows again at every refresh, so two states can be "
                "subtracted to recover rows the minimum cell size suppressed",
                "use mode: tumbling, declare disclosure.noise, or write "
                "disclosure.differencing: accepted",
            )
        if not isinstance(noise, Mapping):
            return
        where = ("profile", "disclosure", "noise")
        epsilon = _decimal(noise.get("epsilon"))
        if epsilon is not None and epsilon <= 0:
            self.error(where + ("epsilon",), "must be above 0", 'give a value such as "0.5"')
        if noise.get("mechanism") == "laplace" and "delta" in noise:
            self.error(
                where + ("delta",),
                "the laplace mechanism has no delta",
                "remove delta, or use mechanism: gaussian",
            )
        budget = _decimal(_mapping(noise.get("budget")).get("epsilon"))
        if budget is not None and epsilon is not None and budget < epsilon:
            self.error(
                where + ("budget", "epsilon"),
                "is below the epsilon one state spends, so no state could be published",
                "raise budget.epsilon to at least epsilon",
            )
        if self.profile.get("entity") is not None and "maxRowsPerEntity" not in noise:
            self.error(
                where,
                "noise with an entity needs maxRowsPerEntity, which bounds each entity's "
                "contribution",
                "add maxRowsPerEntity",
            )

    def _announce(self) -> None:
        if self.profile.get("announce") != "summary":
            return
        disclosure = _mapping(self.profile.get("disclosure"))
        reasons = []
        if _mapping(self.profile.get("window")).get("mode") == "snapshot":
            reasons.append("a snapshot window")
        if disclosure.get("noise") is not None:
            reasons.append("noise")
        if disclosure.get("differencing") == "accepted":
            reasons.append("differencing: accepted")
        if reasons:
            self.error(
                ("profile", "announce"),
                f"summary publishes exact counts to lineage readers, refused with "
                f"{' and '.join(reasons)}: published again for the same rows they could be "
                "subtracted",
                "use announce: commitment",
            )

    # -- access ----------------------------------------------------------------------

    def _read(self) -> Iterator[Tuple[Tuple[Any, ...], str]]:
        """``(path, column)`` for every column the profile reads and publishes from."""
        for i, column in enumerate(self.profile.get("columns") or []):
            if isinstance(column, Mapping) and isinstance(column.get("name"), str):
                yield ("profile", "columns", i, "name"), column["name"]
        for i, name in enumerate(self.profile.get("groupBy") or []):
            if isinstance(name, str):
                yield ("profile", "groupBy", i), name
        for i, pair in enumerate(self.profile.get("pairs") or []):
            for j, name in enumerate(_strings(pair)):
                yield ("profile", "pairs", i, j), name
        window = _mapping(self.profile.get("window"))
        if isinstance(window.get("column"), str):
            yield ("profile", "window", "column"), window["column"]
        sequence = _mapping(self.profile.get("sequence"))
        for key in ("activity", "time"):
            if isinstance(sequence.get(key), str):
                yield ("profile", "sequence", key), sequence[key]

    def _readers(self) -> Optional[Dict[str, str]]:
        """Who reads this profile, ``{identity: principal as written}``: its
        ``policy.authz.readers`` and every principal an ``accessPolicy`` read grant may reach
        it through. ``None`` when that cannot be read as written, which refuses every
        restricted column."""
        from fluid_build.providers._access_grants import read_grant_scope

        found: Dict[str, str] = {}
        authz = _mapping(_mapping(self.expose.get("policy")).get("authz"))
        readers = authz.get("readers")
        if readers is not None and not isinstance(readers, list):
            return None
        for reader in _strings(readers):
            if reader.strip():
                found.setdefault(_identity(reader), reader.strip())
        policy = self.contract.get("accessPolicy")
        if policy is None:
            return found
        if not isinstance(policy, Mapping):
            return None
        grants = policy.get("grants")
        if grants is None:
            return found
        if not isinstance(grants, list):
            return None
        expose_id = self.expose.get("exposeId")
        for grant in grants:
            if not isinstance(grant, Mapping):
                continue
            principal = grant.get("principal")
            if not isinstance(principal, str) or not principal.strip():
                continue
            verbs = grant.get("permissions")
            verbs = {str(v).strip().lower() for v in verbs} if isinstance(verbs, list) else set()
            if not verbs & _READ_VERBS:
                continue
            scope = read_grant_scope(grant.get("resources"))
            # A grant whose scope cannot be read may reach this expose: count its principal.
            # A condition narrows rows, never columns, so a conditional reader still reads.
            if scope.covers(expose_id) or scope.unevaluable:
                found.setdefault(_identity(principal), principal.strip())
        return found

    def _restrictions(self, columns: Mapping[str, str]) -> None:
        """Refuse each column the profile reads (``entity`` aside: it is only counted) that
        the source's ``policy.authz.columnRestrictions`` keeps from a reader of the profile."""
        authz = _mapping(_mapping(self.source.get("policy")).get("authz"))
        raw = authz.get("columnRestrictions")
        if not isinstance(raw, list) or not raw:
            return
        allowed: Dict[str, Set[str]] = {}
        denied: Dict[str, Set[str]] = {}
        for restriction in raw:
            if not isinstance(restriction, Mapping):
                continue
            target = allowed if restriction.get("access") == "allow" else denied
            who = _identity(restriction.get("principal"))
            for name in _strings(restriction.get("columns")):
                target.setdefault(name, set()).add(who)
        readers = self._readers()
        seen: Set[str] = set()
        for where, name in self._read():
            if name in seen or (name not in allowed and name not in denied):
                continue
            seen.add(name)
            if readers is None:
                self.error(
                    where,
                    f"{name!r} is restricted on the source, and who reads this profile cannot "
                    "be read from its policy and the accessPolicy grants",
                    "write policy.authz.readers as a list and accessPolicy.grants as a list",
                )
                continue
            blocked = sorted(
                written
                for reader, written in readers.items()
                if reader in denied.get(name, ())
                or (name in allowed and reader not in allowed[name])
            )
            if blocked:
                self.error(
                    where,
                    f"{name!r} is restricted on the source {self.profile.get('source')!r} for "
                    f"{', '.join(blocked)}, who read this profile",
                    "leave the column out of the profile, or narrow the profile's readers to "
                    "principals that may read it",
                )


def _other_kinds(index: int, expose: Mapping[str, Any]) -> Optional[Finding]:
    if "profile" not in expose:
        return None
    return Finding(
        "error",
        ("exposes", index, "profile"),
        f"a profile block belongs to kind: data_profile, and this expose is kind "
        f"{expose.get('kind')!r}",
        "move the block to an expose of kind data_profile, or remove it",
    )


def lint(contract: Mapping[str, Any]) -> List[Finding]:
    """Every finding for the contract's data_profile exposes, in the order of the exposes."""
    raw = contract.get("exposes")
    exposes = raw if isinstance(raw, list) else []
    findings: List[Finding] = []
    sources: Dict[str, List[int]] = {}
    for index, expose in enumerate(exposes):
        if not isinstance(expose, Mapping):
            continue
        if expose.get("kind") != KIND:
            other = _other_kinds(index, expose)
            if other is not None:
                findings.append(other)
            continue
        findings.extend(_Expose(contract, index, expose, exposes).check())
        source = _mapping(expose.get("profile")).get("source")
        if isinstance(source, str):
            sources.setdefault(source, []).append(index)
    for source, indexes in sources.items():
        if len(indexes) > 1:
            for index in indexes[1:]:
                findings.append(
                    Finding(
                        "warning",
                        ("exposes", index, "profile", "source"),
                        f"is the second profile of {source!r}: the sums two profiles of one "
                        "source publish can combine like the margins of one larger table, "
                        "and they are not checked against each other",
                        "profile the source once, with every column and grouping it needs",
                    )
                )
    return findings
