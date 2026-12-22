# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The one seam between ``fluid profile`` and FLUX's statistic registry.

The profiler and the fidelity check share one implementation of every statistic, so that real and synthetic numbers are formed the same
way. FLUX keeps that implementation in ``flux-stats``, the registry flux-engine
releases as a distribution of its own (ADR 0009): one definition per statistic,
with the pure function that forms it and its canonical spelling. The record
reader's pure half lives there too (``flux_stats.reading``: decimal and RFC 3339
parsing, NFC, the refusal of binary floats), so the profiler and the check also
read a value one way.

So this package forms nothing and reads no value itself. It fetches rows
(:mod:`~fluid_build.profiler.sources`), hands every value to
:meth:`StatisticsBackend.read_value`, places it on the grid with
:meth:`StatisticsBackend.encoder` where a statistic needs one, forms every metric
and statistic with the registry's definition, and has the registry read the
finished document back before it is written
(:meth:`StatisticsBackend.check_document`).

This module is the only one in forge-cli that may import the registry, and it
imports it only when a profile runs (:func:`load_backend`), so ``fluid --help``
never loads it. The pattern is Deequ's (one analyzer per metric, run by both its
profiler and its verification suite), as flux-stats' registry itself records.
Everything above this seam takes a :class:`StatisticsBackend`. The tests run it
over flux-stats and over a stand-in (``tests/profiler/_fake_backend.py``) that
writes the same bytes.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import partial
from importlib import import_module
from types import SimpleNamespace
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Dict,
    FrozenSet,
    List,
    Mapping,
    Optional,
    Protocol,
    Sequence,
    Tuple,
    runtime_checkable,
)

from fluid_build.profiler.holding import ROW_KEY

if TYPE_CHECKING:
    from packaging.version import Version

    from fluid_build.profiler._duck_related import HeldGroup
    from fluid_build.profiler.defaults import DeclaredRange

__all__ = [
    "BlockRefused",
    "BundleTextRefused",
    "DeclaredBlock",
    "DeclaredReading",
    "DeclaredStatistic",
    "DocumentRefused",
    "EdgeDecision",
    "EdgeStatistic",
    "FollowEntry",
    "FollowRefused",
    "Grouping",
    "MeasureRefused",
    "MeasuredGroup",
    "MeasuredStatistic",
    "MetricDefinition",
    "ReadRefused",
    "Request",
    "RequestCoarsening",
    "RequestColumn",
    "RequestDateLink",
    "RequestDatePair",
    "RequestEnd",
    "RequestExposure",
    "RequestFact",
    "RequestHistory",
    "RequestLinked",
    "RequestRankCorrelation",
    "RequestRefused",
    "RequestRelationship",
    "RequestTable",
    "RequestTransform",
    "RequestWorkload",
    "StatisticDefinition",
    "StatisticsBackend",
    "StatisticsUnavailable",
    "WITHHELD_ROUNDING",
    "calendar_levels",
    "load_backend",
    "most_calendar_entries",
]


class StatisticsUnavailable(Exception):
    """The statistic registry cannot be loaded, so nothing is read.

    ``command`` is the line that fixes it, which a refusal prints as its next step.
    """

    command: str = ""


class ReadRefused(ValueError):
    """The registry's reader refused a value.

    The message names the column, the row and the value's class, never the
    value: a refusal is printed in the owner's terminal and can travel from there.
    """


class FollowRefused(ValueError):
    """The registry refused the relationships a unit follows (``FLX-5036``).

    The message names the entry, never a value.
    """


class DocumentRefused(ValueError):
    """The registry's profile reader refused a document the profiler built.

    It means the two disagree about the format, so nothing is written. The
    message names where in the document, never a value.
    """


#: The canonical form's refusal of two source keys that read as one key.
_KEY_COLLISION = "FLX-1007"


class BlockRefused(ValueError):
    """The registry's parser refused the fidelity block a Simulation declares.

    ``code`` is the ``FLX-nnnn`` code and the message the registry's own words
    for it, which never quote a record value (the block holds none).
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


class BundleTextRefused(ValueError):
    """The registry's exact-YAML reader or canonical form refused a bundle's text.

    The message names the file and, where the registry gives one, the line and
    column, with the registry's ``FLX-nnnn`` code. It never quotes a value.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{message} ({code})")
        self.code = code


class RequestRefused(ValueError):
    """The registry refused a profile request, or a contract the request is checked against.

    ``code`` is the ``FLX-nnnn`` code (``FLX-5038`` for a request) and the message the
    registry's own words, which name where in the text the problem is and never quote a
    value.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{message} ({code})")
        self.code = code


@dataclass(frozen=True)
class FollowEntry:
    """One relationship a privacy unit follows, and the cap on its children per parent row."""

    parent_table: str
    parent_columns: Tuple[str, ...]
    child_table: str
    child_columns: Tuple[str, ...]
    max_children: int


@dataclass(frozen=True)
class RequestColumn:
    """One column a request lists: its domain, and the metrics and statistics it asks of it."""

    name: str
    domain: str
    metrics: Tuple[str, ...] = ()
    statistics: Tuple[str, ...] = ()


@dataclass(frozen=True)
class RequestRankCorrelation:
    """A rank correlation a table asks for: its definition and the columns it pairs, in order.

    ``definition`` is ``kendallTau/1`` or ``spearmanRho/1``; ``columns`` are two or more
    number or timestamp columns, and the correlation is asked of each unordered pair of
    them, the one listed first first.
    """

    definition: str
    columns: Tuple[str, ...]


@dataclass(frozen=True)
class RequestDatePair:
    """Two timestamp columns of one table: the days from ``start`` to ``end`` are asked for."""

    start: str
    end: str


@dataclass(frozen=True)
class RequestWorkload:
    """Category columns of one table that the consumers' queries read together, and how many do."""

    columns: Tuple[str, ...]
    weight: int


@dataclass(frozen=True)
class RequestHistory:
    """The history of a table a request of format 1-3-0 asks for.

    The entity, start and end are the contract's. ``columns`` are the candidate columns the history
    may track, or ``None`` to leave them to the profiler, which then takes the contract's
    categorical columns of the table other than those three.
    """

    columns: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class RequestTable:
    """One table (an exposeId) a request lists, whether it asks the row count, and its columns.

    ``date_pairs``, ``calendar`` and ``workload`` are additions of request format 1-1-0: the
    pairs of timestamp columns whose days apart are asked for, the timestamp columns whose
    values are asked by month, day of week and hour of week, and the column sets the
    consumers' queries read together. ``rank_correlations`` and ``clique_columns`` are the
    additions of format 1-2-0: the rank correlations asked of the table's column pairs, and
    the columns a profile may relate in pairs or cliques. ``history`` is the addition of format
    1-3-0: the table's history, asked for (a column may also ask ``nullCount/2`` there).
    """

    expose_id: str
    row_count: bool
    columns: Tuple[RequestColumn, ...]
    rank_correlations: Tuple[RequestRankCorrelation, ...] = ()
    clique_columns: Tuple[str, ...] = ()
    date_pairs: Tuple[RequestDatePair, ...] = ()
    calendar: Tuple[str, ...] = ()
    workload: Tuple[RequestWorkload, ...] = ()
    history: Optional[RequestHistory] = None

    def column(self, name: str) -> Optional[RequestColumn]:
        return next((each for each in self.columns if each.name == name), None)


@dataclass(frozen=True)
class RequestEnd:
    """One side of a listed relationship: a table and its key columns."""

    table: str
    columns: Tuple[str, ...]


@dataclass(frozen=True)
class RequestLinked:
    """A child column asked grouped by a column of the parent row its relationship names."""

    column: str
    parent_column: str


@dataclass(frozen=True)
class RequestDateLink:
    """A timestamp column of a relationship's parent and one of its child, asked days apart."""

    parent: str
    child: str


@dataclass(frozen=True)
class RequestExposure:
    """The columns that bound a parent row's active days, over which its children are asked."""

    start: str
    end: Optional[str] = None


@dataclass(frozen=True)
class RequestRelationship:
    """A listed relationship: the statistics asked over each parent's number of children.

    ``dates`` and ``exposure`` are additions of request format 1-1-0: the parent and child
    dates asked days apart, and the parent lifetimes asked as children per active day.
    ``group_by`` are the parent columns the statistics are asked grouped by and ``linked``
    the child columns asked grouped by a parent column (request format 1-2-0).
    """

    parent: RequestEnd
    child: RequestEnd
    statistics: Tuple[str, ...]
    group_by: Tuple[str, ...] = ()
    linked: Tuple[RequestLinked, ...] = ()
    dates: Tuple[RequestDateLink, ...] = ()
    exposure: Tuple[RequestExposure, ...] = ()


@dataclass(frozen=True)
class RequestFact:
    """A listed fact share: the rows of a table that satisfy one of the contract's rules."""

    name: str
    table: str
    rule: str


@dataclass(frozen=True)
class RequestQuery:
    """A consumer query a request of format 1-1-0 asks the rate of, kept whole.

    ``sql`` is the consumers' text and ``unit_sql`` the view text of a unit given as SQL: both are
    untrusted, never shown in a message or a representation, and run only after
    :mod:`fluid_build.profiler.query_rates` has checked them. The unit is the table named by
    ``table`` or the view ``unit_sql`` (exactly one of the two); ``group_by`` names a column of
    the query's rows (format 1-3-0).
    """

    name: str
    sql: str = field(repr=False)
    table: Optional[str] = None
    unit_sql: Optional[str] = field(default=None, repr=False)
    group_by: Optional[str] = None


@dataclass(frozen=True)
class RequestCoarsening:
    """The limits a request asks a coarse release to keep (format 1-5-0); a left-out limit is ``None``."""

    max_bins: Optional[int] = None
    max_levels: Optional[int] = None
    share_step: Optional[str] = None


@dataclass(frozen=True)
class RequestTransform:
    """A column a request asks to be transformed, by kind and never by parameter (format 1-5-0)."""

    table: str
    column: str
    kind: str


@dataclass(frozen=True)
class Request:
    """A profile request as the registry reads it: what a profile may measure and publish.

    ``contract_digest`` is ``None`` when the request names none. ``queries`` are the consumers'
    queries a request of format 1-1-0 asks a rate of, each kept whole. ``weights`` are the
    relative weights a request of format 1-4-0 gives the classes of statistics, as
    ``(class, weight)`` in class name order, and ``asked_classes`` the classes it asks something
    of, in name order: both as flux-stats reads them (PROFILE-REQUEST-SPEC section 9), never
    parsed here. ``tier``, ``coarsening`` and ``transforms`` are the confidentiality asks of
    format 1-5-0 (``full``, no limit and no transform when the request names none);
    ``names_tier`` says whether the document names the ``tier`` key at all, even as ``full``.
    """

    contract_digest: Optional[str]
    fractional_bits: int
    tables: Tuple[RequestTable, ...]
    relationships: Tuple[RequestRelationship, ...] = ()
    facts: Tuple[RequestFact, ...] = ()
    queries: Tuple[RequestQuery, ...] = ()
    weights: Tuple[Tuple[str, int], ...] = ()
    asked_classes: Tuple[str, ...] = ()
    tier: str = "full"
    coarsening: Optional[RequestCoarsening] = None
    transforms: Tuple[RequestTransform, ...] = ()
    names_tier: bool = False

    def table(self, expose_id: str) -> Optional[RequestTable]:
        return next((each for each in self.tables if each.expose_id == expose_id), None)

    @property
    def names_confidentiality(self) -> bool:
        """Whether the request names a ``tier``, ``coarsening`` or ``transforms`` at all."""
        return self.names_tier or self.coarsening is not None or bool(self.transforms)


class MeasureRefused(ValueError):
    """The registry refused a record while forming a declared statistic.

    A null under ``null: fail``, a value outside the declared range or support,
    more distinct members than ``maxCardinality``, a column the table lacks. The
    message names the column and the row, never the value.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code


@dataclass(frozen=True)
class Grouping:
    """How a statistic is grouped when the groups are not the registry's own ``groupBy``.

    A table's statistic grouped by a category column (``groupBy``) or by the bins of a number
    column (``groupByBins``), and a child column's grouped by a column of its parent row
    (``groupByLink``), form their groups from keys the profiler gives each row, since the
    registry's parser reads no such block. ``keys`` is every group key, one a record holds or
    not, sorted; each is a level the contract declares or the lower edge of a public bin, so no
    key comes from a record. ``assigned`` is the key of each row, or ``None`` for a row no group
    holds (a null grouping value, a child no parent row reaches). ``document`` is the key the
    statistic is written with and its value: ``{"groupBy": name}``, ``{"groupByBins": {...}}``
    or ``{"groupByLink": {...}}``.
    """

    form: str
    document: Mapping[str, Any]
    keys: Tuple[str, ...]
    assigned: Sequence[Optional[str]] = field(default=(), compare=False, repr=False)
    #: The same groups as SQL over a read held in DuckDB
    #: (:class:`fluid_build.profiler._duck_related.HeldGroup`), when the records are held there;
    #: ``assigned`` is then brought into Python only if something reads it.
    held: Optional["HeldGroup"] = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class DeclaredStatistic:
    """One statistic the fidelity block asks the profile to carry.

    ``shape`` holds the document keys that say which statistic it is beyond its
    definition and column: ``{"bins": [...]}`` (the declared edges, as decimal
    strings), ``{"levels": [...]}`` (the declared levels in cell order),
    ``{"level": "0.5"}`` (and ``bins`` too, for a ``quantile/2``) or nothing.
    ``columns`` is every column it reads, the ``groupBy`` column included, and
    ``read_as`` the domain each is read in. ``edges`` are the declared bins
    placed on the grid, for a histogram and a ``quantile/2``.
    """

    identifier: str
    kind: str
    column: str
    group_by: Optional[str]
    shape: Mapping[str, Any]
    columns: Tuple[str, ...]
    read_as: Mapping[str, str]
    edges: Tuple[int, ...] = ()
    #: The groups the profiler forms itself (:class:`Grouping`); ``None`` for a statistic the
    #: registry groups, or none.
    grouping: Optional[Grouping] = field(default=None, repr=False, compare=False)
    #: For the level histogram of a foreign key, the positions of the rows whose key is none of its
    #: levels (the registry refuses a value outside the levels it is declared with). They are read
    #: as none, and counted as one more cell, never written, that the output check holds.
    outside: Optional[FrozenSet[int]] = field(default=None, repr=False, compare=False)
    #: The registry's parsed declaration; only the registry's own seam reads it.
    _declaration: Any = field(default=None, repr=False, compare=False)

    @property
    def outside_count(self) -> Optional[int]:
        """The records outside the levels of a key histogram (:attr:`outside`), else ``None``."""
        return None if self.outside is None else len(self.outside)

    @property
    def description(self) -> str:
        """The statistic as a person names it: ``mean/1 of 'amount' by 'market'``."""
        by = f" by {self.group_by!r}" if self.group_by else ""
        return f"{self.identifier} of {self.column!r}{by}"


@dataclass(frozen=True)
class DeclaredBlock:
    """What the fidelity block asks of a profile, read by the registry's own parser.

    ``left_out`` names each declared property that is not answered, with the
    reason. ``every_declared_group`` is set for the block the profiler declares
    from the contract (:mod:`fluid_build.profiler.defaults`): a grouped statistic
    then lists every level its ``groupBy`` declares as a group, one no record holds
    included, so the groups a document lists never depend on the records. That block's
    ``declared_ranges`` are the ranges its histograms cover, as the contract's
    validationRules declare them: each value is checked against its range exactly before
    it is counted, since the bins are rounded outward to the grid. The parsed block
    stays private to this seam, which measures with it.
    """

    fractional_bits: int
    statistics: Tuple[DeclaredStatistic, ...]
    left_out: Tuple[Tuple[str, str], ...] = ()
    every_declared_group: bool = False
    declared_ranges: Mapping[str, "DeclaredRange"] = field(default_factory=dict, compare=False)
    #: Histograms of the columns the block gives only a ladder of quantiles. They are never
    #: written: they hold the public bins a grouping by such a column, or of it, uses.
    structure: Tuple["DeclaredStatistic", ...] = field(default=(), compare=False)
    _block: Any = field(default=None, repr=False, compare=False)

    @property
    def columns(self) -> Tuple[str, ...]:
        """Every column any declared statistic reads, sorted."""
        return tuple(sorted({name for each in self.statistics for name in each.columns}))


def quantile_bin_shown(
    level: Fraction, bins: int, bin_index: int, k: int, below: int, through: int
) -> bool:
    """Whether counts *k*, *below* and *through* still place a ``quantile/2`` group in its bin.

    The test a reader of the document makes of the published counts, kept apart from the rounding
    that made them: ``0 <= below <= through <= k``, no record under the first bin or over the last,
    and the order statistic of the *level* inside the bin (``flux_stats``' own rank rule).
    """
    from flux_stats.fixedpoint import quantile_rank_ok

    if not 0 <= below <= through <= k:
        return False
    if bin_index == 0 and below != 0:
        return False
    if bin_index == bins - 1 and through != k:
        return False
    return bool(
        quantile_rank_ok(
            count=k, level=level, count_strictly_below=below, count_at_or_below=through
        )
    )


@dataclass(frozen=True)
class MeasuredGroup:
    """One group of a declared statistic, formed from its exact records.

    ``document`` is the group as the registry spells it (``group``, ``k`` and the
    statistic's quantities), with every count exact and no ``status``. The other
    fields hold what the disclosure rules read: ``cells`` (a histogram's bin or
    level counts), ``member_holders`` (the records each member of a support is
    held by), ``quantile`` (a ``quantile/1``'s witness, records strictly below
    it, records at or below it) and, for a mean, the group's exact values and
    their grid points. ``statistic`` is the registry's measured group, which the
    check for counts at edges (:meth:`StatisticsBackend.check_edge_counts`) reads.
    """

    key: str
    document: Dict[str, Any]
    k: int
    statistic: Any = field(default=None, repr=False, compare=False)
    cells: Tuple[int, ...] = ()
    member_holders: Tuple[int, ...] = ()
    quantile: Optional[Tuple[Optional[int], int, int]] = None
    values: Tuple[Fraction, ...] = ()
    encoded: Tuple[int, ...] = ()
    #: For a mean of a table that declares a contributor key, each value's contributor, in the
    #: order of ``values`` (:mod:`fluid_build.profiler.holding`); empty when it declares none.
    owners: Tuple[Any, ...] = ()
    #: For a mean counted where its records are held: the :class:`~fluid_build.profiler.disclosure.SumShape`
    #: of its values, of their grid points and of their residues, which its check reads
    #: (:func:`~fluid_build.profiler.disclosure.check_mean_shapes`). ``values`` and ``encoded``
    #: then come into Python only when something else reads them.
    sums: Optional[Tuple[Any, Any, Any]] = field(default=None, compare=False)


@dataclass(frozen=True)
class MeasuredStatistic:
    """A declared statistic over one table: its groups, and the rows no group holds.

    A ``groupBy`` column read under ``null: exclude`` leaves a row whose key is null
    out of every group, while the column's ungrouped figures (its ``count``, its
    ``sum``, an ungrouped mean) still hold the row's value. ``left_out`` is those rows
    measured as one more group, never written, and ``left_out_unread`` says they
    could not be read as the block reads them. A grouped mean or support checks
    them as a group, so its published groups cannot give them back.
    """

    groups: Tuple[MeasuredGroup, ...]
    left_out: Optional[MeasuredGroup] = None
    left_out_unread: bool = False


@dataclass(frozen=True)
class DeclaredReading:
    """What one declared statistic reads of its column, and how, in each of its groups.

    For measuring the statistic where the records are held (DuckDB): ``kind`` is its kind
    (``marginalHistogram``, ``quantile``, ``levelHistogram`` or ``mean``), ``domain`` how the block
    reads the column (``number``, ``timestamp`` or ``category``), ``refuse_null`` whether the
    block refuses a null in it, ``lo`` and ``hi`` the declared range every value must lie in
    (a number's, or a timestamp's in milliseconds), ``fractional_bits`` the block's grid,
    ``edges`` the declared bins on that grid, ``level`` a quantile's level, ``binned`` whether
    a quantile is ``quantile/2`` and ``levels`` a level histogram's cells, in cell order.
    """

    kind: str
    domain: str
    refuse_null: bool
    fractional_bits: int
    lo: Optional[Fraction] = None
    hi: Optional[Fraction] = None
    edges: Tuple[int, ...] = ()
    level: Optional[Fraction] = None
    binned: bool = False
    levels: Tuple[str, ...] = ()


#: Why a count is withheld for its rounding, in the registry's own word
#: (``flux_stats.edge_counts.ROUNDING``; a test keeps the two equal). A caller
#: gives it as the status of a group or cell the profiler's own rounding withheld.
WITHHELD_ROUNDING = "rounding"


@dataclass(frozen=True)
class EdgeStatistic:
    """One statistic of a column that counts records between edges, as measured.

    ``identifier`` is the definition's (``marginalHistogram/1``, ``levelHistogram/1``,
    ``quantile/1`` or ``quantile/2``). ``edges`` are the encoded bin edges of a
    histogram or a ``quantile/2``, ``levels`` a level histogram's declared levels,
    ``groups`` the registry's measured groups (:attr:`MeasuredGroup.statistic`) and
    ``left_out`` the rows a ``groupBy`` null leaves out of every group, measured as one
    more group that is checked and never written. ``group_status`` and ``cell_status``
    hold what the profiler's own checks already withheld, by group key and per cell:
    ``F`` or :data:`WITHHELD_ROUNDING`. ``outside`` is, for a level histogram, the number of
    records (possibly none) whose value is none of its levels: the check counts them as one more
    cell of each group, after the declared levels, that is never written, and its decision has
    only the declared levels' cells.
    """

    identifier: str
    edges: Tuple[int, ...]
    levels: Tuple[str, ...]
    groups: Tuple[Any, ...]
    group_by: Optional[str] = None
    level: Optional[Fraction] = None
    left_out: Any = None
    group_status: Mapping[str, str] = field(default_factory=dict)
    cell_status: Mapping[str, Tuple[str, ...]] = field(default_factory=dict)
    outside: Optional[int] = None


@dataclass(frozen=True)
class EdgeDecision:
    """What the check for counts at edges decided about one :class:`EdgeStatistic`.

    ``group_status`` is ``F`` or ``C`` for each group key (the row left out is not
    among them) and ``cell_status`` the same per cell of each published histogram
    group. ``group_reason`` and ``cell_reason`` say why each withheld value is
    withheld, in the registry's words, and are for the profiler's report alone.
    ``rounded`` holds each published quantile group spelled as the profile writes
    it, its counts already rounded.
    """

    group_status: Mapping[str, str]
    cell_status: Mapping[str, Tuple[str, ...]]
    group_reason: Mapping[str, str]
    cell_reason: Mapping[str, Tuple[str, ...]]
    rounded: Mapping[str, Dict[str, Any]]


@runtime_checkable
class MetricDefinition(Protocol):
    """One registered column metric (``count/1`` ... ``quantiles/1``).

    The shape of ``flux_stats.registry.MetricDefinition``, a frozen dataclass, so
    its attributes are read-only here too (a settable protocol attribute would not
    match it). ``measure`` takes the column's values as read (``None`` for a null)
    and the declared quantile levels; ``spell`` returns the value's canonical
    spelling, ``{"value": ...}`` or ``{"values": {...}}``.
    """

    @property
    def identifier(self) -> str:
        """``<name>/<major>``, for example ``count/1``."""

    @property
    def name(self) -> str:
        """The OpenLineage name, for example ``nullCount``."""

    @property
    def domains(self) -> FrozenSet[str]:
        """The column domains it applies to."""

    def measure(self, values: Sequence[Any], levels: Tuple[Fraction, ...]) -> Any:
        """The metric over *values* (``None`` for a null), at the quantile *levels*."""

    def spell(self, value: Any) -> Dict[str, Any]:
        """The canonical spelling of a value :meth:`measure` returned."""


@runtime_checkable
class StatisticDefinition(Protocol):
    """One registered statistic the fidelity check compares (``mean/1`` ...).

    A ``flux_stats.registry.StatisticDefinition`` measured on no declared shape:
    no bin edges, no levels, no quantile level, which is all an ungrouped
    ``mean/1`` needs. ``measure`` takes one group's values as the registry's own
    measure takes them (for an on-grid statistic, the values
    :meth:`StatisticsBackend.encoder` placed on the grid) and returns the group
    as the fidelity check's ``S`` spells it: ``group``, ``k``, then the
    definition's quantities.
    """

    @property
    def identifier(self) -> str:
        """``<name>/<major>``, for example ``mean/1``."""

    def measure(self, group: str, values: Sequence[Any]) -> Dict[str, Any]:
        """One group's canonical spelling, ``{"group": ..., "k": ..., ...}``."""


@runtime_checkable
class StatisticsBackend(Protocol):
    """What ``fluid profile`` needs from the statistic registry, and nothing more."""

    def metrics(self) -> Tuple[MetricDefinition, ...]:
        """Every registered column metric."""

    def statistics(self) -> Tuple[StatisticDefinition, ...]:
        """Every registered statistic, measured on no declared shape."""

    def encoder(self, fractional_bits: int) -> Callable[[Fraction], int]:
        """The grid of ``2**-fractional_bits`` steps: an exact value to its grid point.

        It rounds toward -infinity, as the fidelity check encodes the values it
        forms ``mean/1`` from (KERNEL-SPEC §12): ``floor(value * 2**fractional_bits)``.
        """

    def read_value(self, domain: str, value: Any, *, column: str, row_index: int) -> Any:
        """Read one raw value of a *domain* column as the fidelity check reads it.

        A number becomes an exact rational, a timestamp integer milliseconds
        since the epoch, a category an NFC string, and a null ``None``. Raises
        :class:`ReadRefused` for a value the reader refuses (a binary float,
        a timestamp with no offset, ...).
        """

    def check_document(self, text: str) -> None:
        """Read *text* back as a profile document; raise :class:`DocumentRefused` if refused."""

    def read_block(
        self, raw_block: Any, contract_document: Mapping[str, Any], expose_id: str
    ) -> DeclaredBlock:
        """Parse a Simulation's fidelity block against the contract's expose.

        Raises :class:`BlockRefused` for a block the grammar refuses, and
        :class:`StatisticsUnavailable` when the registry has no grammar.
        """

    def enum_levels(self, declared_type: str) -> Tuple[str, ...]:
        """The levels a FLUID ``enum(...)`` column type declares, as the registry reads them.

        ``()`` for any other type. Raises :class:`BlockRefused` for a level list the
        registry's grammar refuses (``FLX-3001``).
        """

    def measure(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
    ) -> MeasuredStatistic:
        """Form *statistic* over *rows* (column to raw value), one group per key.

        The rows a ``groupBy`` null leaves out of every group are measured too
        (:attr:`MeasuredStatistic.left_out`). Raises :class:`MeasureRefused` for a
        record the block's declaration refuses.
        """

    def measure_keyed(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
        assigned: Sequence[Optional[str]],
        keys: Sequence[str],
    ) -> MeasuredStatistic:
        """Form a histogram of *statistic*'s column over groups the profiler chose.

        *rows* hold the raw value of the statistic's column, *assigned* the key of the group
        each row belongs to (``None``: no group), and *keys* every group, in this order, one
        no row belongs to included. The rows no group holds are measured as one more group
        (:attr:`MeasuredStatistic.left_out`). Raises :class:`MeasureRefused` for a record the
        block's declaration refuses.
        """

    def count_histogram(
        self, counts: Sequence[int], edges: Sequence[int], fractional_bits: int, group: str = ""
    ) -> MeasuredGroup:
        """``marginalHistogram/1`` over whole numbers, one per unit: one group, keyed *group*.

        *counts* are one value per unit (a parent's number of children), and *edges* the
        bins' whole-number edges, placed on the grid as the registry places any edge.
        """

    def count_cells(
        self, cells: Sequence[int], edges: Sequence[int], fractional_bits: int, group: str = ""
    ) -> MeasuredGroup:
        """``marginalHistogram/1`` from the records already counted per bin: one group, keyed *group*.

        *cells* are the counts of the bins between *edges* (one fewer than the edges). It is
        :meth:`count_histogram` of values that fall in those cells, without placing each record.
        """

    def count_levels(
        self, counts: Sequence[int], levels: Sequence[str], group: str = ""
    ) -> MeasuredGroup:
        """``levelHistogram/1`` from the records already counted per level: one group, keyed *group*.

        *counts* are the records of each level, in *levels* order (one count a level).
        """

    def rank_group(self, identifier: str, pairs: Sequence[Tuple[int, int]]) -> Dict[str, Any]:
        """The ungrouped group of ``kendallTau/1`` or ``spearmanRho/1`` over *pairs*, as spelled.

        *pairs* are the two values of each record whose two values are known, floored onto
        the grid. The group is ``{"group": "", "k": n, "S": ...}`` or ``{..., "A4": ...}``,
        exact, with no ``status``.
        """

    def rank_group_counted(
        self, identifier: str, cells: Sequence[Tuple[int, int, int]]
    ) -> Dict[str, Any]:
        """:meth:`rank_group` over the records *cells* hold, each ``(x, y, records)``.

        The same group :meth:`rank_group` forms over the pairs the cells stand for, each pair
        of grid points as many times as its records.
        """

    def rank_value(self, identifier: str, pairs: Sequence[Tuple[int, int]], floor: int) -> Fraction:
        """The value ``tau`` or ``rho`` of ``kendallTau/1`` or ``spearmanRho/1`` over *pairs*, exact.

        *pairs* are the two values of each record whose two values are known, floored onto the
        grid, and *floor* the statistic's ``rowFloor``, a count of at least 2: the value is
        formed with ``N = max(records, floor)``.
        """

    def rank_sensitivity(self, identifier: str, floor: int) -> Fraction:
        """The L1 and the L2 sensitivity of the value of a rank correlation under one record.

        ``4 / (floor + 1)`` for ``kendallTau/1`` and ``9 / (floor + 1)`` for ``spearmanRho/1``,
        as the registry charges them.
        """

    def follow_reach(self, unit: str, follows: Sequence[FollowEntry]) -> Mapping[str, int]:
        """``m_T`` of every table the followed relationships reach, the *unit* expose included.

        The relationships must form a tree rooted at *unit*, each with a cap of at least 1
        (PROFILE-SPEC section 3a); the registry's reader checks it, and :class:`FollowRefused`
        names the entry (``follows[i]``) that breaks it.
        """

    def bin_cells(
        self, values: Sequence[Any], edges: Sequence[Fraction], fractional_bits: int
    ) -> List[int]:
        """The bin of each value of a number or timestamp column, as ``marginalHistogram/1`` places it.

        *values* are values as :meth:`read_value` returns them (none is ``None``) and *edges* the
        declared bin edges, exact and strictly increasing. Each value and each edge is placed on
        the grid of ``2**-fractional_bits`` steps, and a bin is half-open, ``[e_i, e_{i+1})``,
        except the last, which is closed at the top. A value outside the edges is the caller's to
        refuse: it is placed in the nearest end bin.
        """

    def check_edge_counts(
        self,
        statistics: Sequence[EdgeStatistic],
        *,
        total: int,
        minimum_cell: int,
        zeros_disclosive: bool,
        round_count: Callable[[int], int],
    ) -> Tuple[EdgeDecision, ...]:
        """Apply the output check for counts at a column's edges to all its statistics at once.

        *statistics* are every histogram and quantile of one column, in declaration
        order, and *total* the column's non-null record count. The result holds one
        decision for each. Raises :class:`ValueError` for counts that cannot describe
        one set of records.
        """

    def read_budget(self) -> Any:
        """A fresh budget for reading one bundle's documents, to share across its files."""

    def read_documents(self, text: str, *, name: str, budget: Any) -> Tuple[Mapping[str, Any], ...]:
        """Every mapping document in *text*, read as the FLUX engine reads a bundle.

        A float is the decimal of its source text and a timestamp stays a string. The
        read is bounded by *budget* (aliases, merge keys, digits, depth). Raises
        :class:`BundleTextRefused` for text it refuses, naming *name*.
        """

    def canonicalise(self, value: Any, *, name: str) -> Any:
        """*value* in the engine's canonical form (KERNEL-SPEC 2.1).

        Every key is an NFC string, every string NFC, a decimal its string spelling.
        Raises :class:`BundleTextRefused`, naming *name*, for a value with no canonical form.
        """

    def read_request(self, text: str, *, name: str) -> Request:
        """The profile request in *text*, read whole as flux-stats reads one (FLUX PROFILE-REQUEST-SPEC).

        Raises :class:`RequestRefused` (``FLX-5038``) for text it refuses, naming *name*
        and where in it the problem is, never a value.
        """

    def contract_digest(self, text: str, *, name: str) -> str:
        """The digest a request names its contract by, of the contract in *text*.

        As ``fluxsim init`` takes it: ``sha256:`` and the hex of the RFC 8785 bytes of the
        canonical form of the one FLUID contract the exact YAML reader finds, each decimal
        written as the number the specification's validator reads for it. Raises
        :class:`RequestRefused` for text that holds no such contract, or not exactly one.
        """


#: The most digits a number may need written out without an exponent: the
#: engine's declared-number rule (flux-engine ``concordance/predicate.py``
#: ``require_number_length``), which flux-stats' ``exact()`` takes too since
#: 0.6.0, so this pre-check can be dropped.
#: The fidelity check reads values inside a declared range; a profile declares
#: none, so the seam bounds a number before flux-stats builds its exact value:
#: building ``1E+99999999`` takes minutes and gigabytes. A sum longer than the
#: 1,000 digits flux-stats spells, or a value below 1 with 1,000 fraction digits
#: (spelled with its leading zero), is refused by the document check instead,
#: before anything is written.
_MAX_DIGITS = 1000
_INT_LIMIT: int = 10**_MAX_DIGITS  # annotated: int ** int is Any to mypy


def _too_many_digits(value: Any) -> bool:
    """Whether *value* is a finite number needing more than :data:`_MAX_DIGITS` digits.

    Counted as flux-stats counts, without building the number: an int by its
    size, a decimal by its coefficient and exponent, a zero as one digit.
    Anything that is not a finite number is left to flux-stats' reader, which
    refuses it by its class.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return abs(value) >= _INT_LIMIT
    if isinstance(value, str):
        try:
            value = Decimal(value)
        except InvalidOperation:
            return False
    if not isinstance(value, Decimal):
        return False
    _, digits, exponent = value.as_tuple()
    if not isinstance(exponent, int) or not any(digits):  # NaN, infinity or zero
        return False
    span = len(digits) + exponent if exponent >= 0 else max(len(digits), -exponent)
    return span > _MAX_DIGITS


@dataclass(frozen=True)
class _Column:
    """A column as flux-stats' value readers take one.

    ``read_exact`` reads its name and domain (``flux_stats.reading.ValueColumn``)
    and ``category`` its name alone (``NamedColumn``). Neither reads a declared
    range or support, which a profile does not have: checking a value against a
    declared range is the fidelity check's step (``encode_value``).
    """

    name: str
    domain: Any = None


class _Statistic:
    """A :class:`StatisticDefinition` over one of flux-stats' definitions.

    It measures with no declared shape (``flux_stats.Parameters()``) and spells
    the group as the registry's ``GroupStatistic.to_document`` does, so the
    group is the one the fidelity check's ``S`` would write for the same values.
    """

    def __init__(self, definition: Any, parameters: Any) -> None:
        self._definition = definition
        self._parameters = parameters

    @property
    def identifier(self) -> str:
        identifier: str = self._definition.identifier
        return identifier

    def measure(self, group: str, values: Sequence[Any]) -> Dict[str, Any]:
        state = self._definition.measure(group, values, self._parameters)
        spelled: Dict[str, Any] = state.to_document(self._definition.kind)
        return spelled


def _held_reading_kind(statistic: DeclaredStatistic, keyed: bool) -> Optional[bool]:
    """Whether a held read can measure *statistic* (:meth:`StatisticsBackend.declared_reading`):
    ``None`` when it cannot, else whether the registry groups it by a column of its block
    (``groupBy``), which it then reads beside the statistic's own."""
    by_registry = keyed and statistic.grouping is None and statistic.group_by is not None
    grouped = (
        statistic.grouping is None and statistic.group_by is None
        if keyed
        else statistic.group_by is not None or statistic.grouping is not None
    )
    if (
        grouped
        or statistic.outside is not None
        or statistic.kind not in ("marginalHistogram", "quantile", "levelHistogram", "mean")
        or len(statistic.columns) != (2 if by_registry else 1)
    ):
        return None
    return by_registry


class _HeldForms:
    """The statistics a backend forms from counts made where the records are held (DuckDB).

    Part of :class:`_FluxStatsBackend`, which gives it the registry (:meth:`_fidelity`), the
    measuring of a group from rows (:meth:`_measured`) and the registry's refusal (``_refused``).
    """

    _refused: Any

    def _fidelity(self) -> Any:
        raise NotImplementedError

    def _measured(self, *args: Any) -> MeasuredGroup:
        raise NotImplementedError

    def rank_group_counted(
        self, identifier: str, cells: Sequence[Tuple[int, int, int]]
    ) -> Dict[str, Any]:
        try:
            from flux_stats.rank_correlation import KENDALL_TAU_ID, RANK_DEFINITIONS
            from flux_stats.registry import GroupStatistic
        except ImportError:
            raise _needs_newer("a rank correlation") from None

        from fluid_build.profiler import _duck_ranks

        definition = RANK_DEFINITIONS[identifier]
        k = sum(count for _, _, count in cells)
        if identifier == KENDALL_TAU_ID:
            state = GroupStatistic(group="", k=k, rank_s=_duck_ranks.kendall_s_cells(cells))
        else:
            state = GroupStatistic(group="", k=k, rank_a4=_duck_ranks.spearman_a4_cells(cells))
        spelled: Dict[str, Any] = state.to_document(definition)
        return spelled

    def declared_reading(
        self, block: DeclaredBlock, statistic: DeclaredStatistic, *, keyed: bool = False
    ) -> Optional[DeclaredReading]:
        """How *statistic* reads its column, when it is one a held read can be measured for.

        ``None`` for a grouped statistic, one the profiler groups or reads with records outside
        its levels, one that reads two columns, and every kind but a marginal histogram, a
        quantile, a level histogram and a mean: those are measured from rows (:meth:`measure`).
        With *keyed*, the statistic is a grouped one instead, grouped by the profiler
        (:attr:`DeclaredStatistic.grouping`, measured by :meth:`measure_keyed`) or by a column of
        its block (``groupBy``), and how it reads its column in every group is given.
        """
        by_registry = _held_reading_kind(statistic, keyed)
        if by_registry is None:
            return None
        grammar = self._fidelity()
        parsed = block._block
        declaration = statistic._declaration
        if declaration is None or (
            declaration.group_by_bins is not None
            if by_registry
            else declaration.grouped  # grouped by bins, say
        ):
            return None
        column = parsed.columns[statistic.column]
        refuse_null = column.null_policy is grammar.reading.NullPolicy.FAIL
        bits = parsed.grid.fractional_bits
        if statistic.kind == "levelHistogram":
            return DeclaredReading(
                kind=statistic.kind,
                domain="category",
                refuse_null=refuse_null,
                fractional_bits=bits,
                levels=tuple(grammar.reading.level_cells(column)),
            )
        domain = column.domain.value
        if domain not in ("number", "timestamp") or (
            statistic.kind == "mean" and domain != "number"
        ):
            return None
        interval = column.interval
        edges = tuple(parsed.grid.quantise(edge, subject="bin edge") for edge in declaration.bins)
        binned = statistic.kind == "quantile" and bool(declaration.bins)
        if statistic.kind == "marginalHistogram" or binned:
            if len(edges) < 2:
                return None
        return DeclaredReading(
            kind=statistic.kind,
            domain=domain,
            refuse_null=refuse_null,
            fractional_bits=bits,
            lo=Fraction(interval.lo),
            hi=Fraction(interval.hi),
            edges=edges,
            level=None if declaration.level is None else Fraction(declaration.level),
            binned=binned,
        )

    def declared_groups(
        self, block: DeclaredBlock, statistic: DeclaredStatistic
    ) -> Optional[Tuple[str, Tuple[str, ...], bool, bool]]:
        """How the registry groups *statistic* by a column of the block (``groupBy``): that
        column, its declared levels, whether it refuses a null, and whether every declared
        level is a group (:attr:`DeclaredBlock.every_declared_group`); ``None`` for any other.
        """
        if statistic.group_by is None or statistic.grouping is not None:
            return None
        declaration = statistic._declaration
        if declaration is None or declaration.group_by_bins is not None:
            return None
        grammar = self._fidelity()
        by = block._block.columns[statistic.group_by]
        refuse_null = by.null_policy is grammar.reading.NullPolicy.FAIL
        return (
            statistic.group_by,
            tuple(by.support_values),
            refuse_null,
            bool(block.every_declared_group),
        )

    def measured_from_counts(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        fields: Mapping[str, Any],
        listed: Optional[Callable[[], MeasuredStatistic]] = None,
    ) -> MeasuredStatistic:
        """The ungrouped *statistic* whose one group holds *fields*, as :meth:`measure` forms it.

        *fields* are the registry's group quantities (``k``, ``bin_counts``, ``level_counts``, a
        quantile's witness and ranks, a ``quantile/2``'s bin and its two counts, a mean's
        ``sum_x`` with ``sums``, the shapes of its sums), counted where the records are held;
        the group is spelled and read here as :meth:`_measured` does. *listed* measures the
        statistic from rows, for a mean's values should anything read them.
        """
        return MeasuredStatistic((self._counted_group(statistic, "", fields, listed),))

    def measured_keyed_from_counts(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        groups: Sequence[Tuple[str, Optional[Mapping[str, Any]]]],
        left_out: Optional[Mapping[str, Any]],
        listed: Optional[Callable[[], MeasuredStatistic]] = None,
    ) -> MeasuredStatistic:
        """The profiler-grouped *statistic* as :meth:`measure_keyed` forms it, from counts.

        *groups* holds each group key, in key order, with its quantities as
        :meth:`measured_from_counts` takes them, or ``None`` for a group no record is in.
        *left_out* holds the quantities of the records that hold a value and are in no group,
        or ``None`` when there are none. A mean's quantities hold ``sums``, the shapes of its
        sums, and *listed* measures the statistic from rows, for its values and grid points
        should anything read them.
        """
        grammar = self._fidelity()
        parsed = block._block
        declaration = statistic._declaration
        measured: List[MeasuredGroup] = []
        try:
            for key, fields in groups:
                if fields is None:  # as the registry measures a group of no record
                    measured.append(
                        self._measured(grammar, parsed, declaration, statistic, (), key, ())
                    )
                else:
                    measured.append(self._counted_group(statistic, key, fields, listed))
        except self._refused as error:
            raise MeasureRefused(error.code.code, error.detail or error.code.title) from None
        if left_out is None:
            return MeasuredStatistic(tuple(measured))
        hidden = self._counted_group(statistic, "", left_out, listed, left_out=True)
        return MeasuredStatistic(tuple(measured), hidden)

    def _counted_group(
        self,
        statistic: DeclaredStatistic,
        key: str,
        fields: Mapping[str, Any],
        listed: Optional[Callable[[], MeasuredStatistic]] = None,
        *,
        left_out: bool = False,
    ) -> MeasuredGroup:
        """One group, keyed *key*, of *statistic* holding the quantities *fields*."""
        from flux_stats.registry import GroupStatistic

        grammar = self._fidelity()
        definition = grammar.fidelity.definition_for_property(statistic._declaration)
        quantities = dict(fields)
        sums = quantities.pop("sums", None)
        state = GroupStatistic(group=key, **quantities)
        spelled: Dict[str, Any] = state.to_document(definition)
        group = MeasuredGroup(key=key, document=spelled, k=state.k, statistic=state)
        if sums is not None:
            if listed is None:
                raise ValueError("a mean counted where it is held needs its rows to fall back to")
            from fluid_build.profiler._lazy import ReadWhenAsked

            def listed_group() -> MeasuredGroup:
                measured = listed()
                if left_out:
                    if measured.left_out is None:
                        raise AssertionError("the records left out were counted where held")
                    return measured.left_out
                for each in measured.groups:
                    if each.key == key:
                        return each
                raise AssertionError("a group counted where held is a group measured from rows")

            return replace(
                group,
                values=ReadWhenAsked(lambda: listed_group().values),  # type: ignore[arg-type]
                encoded=ReadWhenAsked(lambda: listed_group().encoded),  # type: ignore[arg-type]
                sums=sums,
            )
        if statistic.kind in ("marginalHistogram", "levelHistogram"):
            group = replace(group, cells=tuple(state.cell_counts(statistic.kind)))
        elif statistic.kind == "quantile" and not definition.binned:
            ranks = (state.quantile_witness, state.quantile_below, state.quantile_at_or_below)
            group = replace(group, quantile=ranks)
        return group


class _FluxStatsBackend(_HeldForms):
    """The :class:`StatisticsBackend` over ``flux-stats``."""

    def __init__(self) -> None:
        # The package first: when it is missing, this is the import that fails,
        # even with one of its submodules still in sys.modules.
        from flux_stats import Parameters, canonical, definitions, edge_counts, exact_yaml, metrics
        from flux_stats.errors import FluxError
        from flux_stats.fixedpoint import Grid
        from flux_stats.profile import load_profile_text
        from flux_stats.reading import ValueDomain, category, read_exact

        self._metrics = metrics
        self._parameters = Parameters
        self._statistics = tuple(_Statistic(each, Parameters()) for each in definitions())
        self._grid = Grid
        self._refused = FluxError
        self._load_profile_text = load_profile_text
        self._category = category
        self._read_exact = read_exact
        self._value_domain = ValueDomain
        self._edge_counts = edge_counts
        self._exact_yaml = exact_yaml
        self._canonical = canonical
        self._columns: Dict[Tuple[str, str], _Column] = {}
        self._grammar: Any = None

    def metrics(self) -> Tuple[MetricDefinition, ...]:
        registered: Tuple[MetricDefinition, ...] = tuple(self._metrics())
        return registered

    def statistics(self) -> Tuple[StatisticDefinition, ...]:
        return self._statistics

    def encoder(self, fractional_bits: int) -> Callable[[Fraction], int]:
        quantise: Callable[[Fraction], int] = self._grid(fractional_bits).quantise
        return quantise

    def read_value(self, domain: str, value: Any, *, column: str, row_index: int) -> Any:
        if value is None:
            return None
        key = (domain, column)
        shape = self._columns.get(key)
        if shape is None:
            # ValueDomain(domain) raises ValueError for a domain with no reader.
            kind = None if domain == "category" else self._value_domain(domain)
            shape = self._columns[key] = _Column(column, kind)
        if domain == "number" and _too_many_digits(value):
            # Worded as flux-stats will word it, and with no digit count: the count
            # would tell the number's magnitude.
            raise ReadRefused(
                f"column {column!r} row {row_index}: value class 'over-long number' (FLX-5005)"
            )
        try:
            if domain == "category":
                return self._category(value, shape, row_index=row_index)
            exact = self._read_exact(value, shape, row_index=row_index)
        except self._refused as error:
            raise _read_refused(error, column, row_index) from None
        # A timestamp reads as a whole number of milliseconds since the epoch.
        return int(exact) if domain == "timestamp" else exact

    def read_budget(self) -> Any:
        return self._exact_yaml.ReadBudget()

    def read_documents(self, text: str, *, name: str, budget: Any) -> Tuple[Mapping[str, Any], ...]:
        try:
            documents: Tuple[Mapping[str, Any], ...] = self._exact_yaml.load_documents(
                text, name=name, budget=budget
            )
        except self._refused as error:
            raise BundleTextRefused(error.code.code, error.detail or error.code.title) from None
        return documents

    def canonicalise(self, value: Any, *, name: str) -> Any:
        try:
            return self._canonical.canonicalise(value)
        except self._refused as error:
            # FLX-1007 names the key two source keys read as, and a bundle key may
            # hold anything, so only the code's title is said for it.
            detail = (
                error.code.title
                if error.code.code == _KEY_COLLISION
                else (error.detail or error.code.title)
            )
            raise BundleTextRefused(error.code.code, f"{name}: {detail}") from None

    def read_request(self, text: str, *, name: str) -> Request:
        try:
            from flux_stats.request import load_request_text

            asked = load_request_text(text, name=name)
        except ImportError as error:
            raise _unavailable(error) from None
        except self._refused as error:
            raise RequestRefused(error.code.code, error.detail or error.code.title) from None
        return Request(
            contract_digest=asked.contract_digest,
            fractional_bits=asked.fractional_bits,
            tables=tuple(
                RequestTable(
                    expose_id=table.expose_id,
                    row_count=table.row_count,
                    columns=tuple(
                        RequestColumn(
                            name=column.name,
                            domain=column.domain,
                            metrics=tuple(column.metrics),
                            statistics=tuple(column.statistics),
                        )
                        for column in table.columns
                    ),
                    rank_correlations=tuple(
                        RequestRankCorrelation(each.definition, tuple(each.columns))
                        for each in _asked(table, "rank_correlations")
                    ),
                    clique_columns=tuple(_asked(table, "clique_columns")),
                    date_pairs=tuple(
                        RequestDatePair(each.start, each.end)
                        for each in _asked(table, "date_pairs")
                    ),
                    calendar=tuple(_asked(table, "calendar")),
                    workload=tuple(
                        RequestWorkload(tuple(each.columns), each.weight)
                        for each in _asked(table, "workload")
                    ),
                    history=_history_asked(table),
                )
                for table in asked.tables
            ),
            relationships=tuple(
                RequestRelationship(
                    parent=RequestEnd(link.parent.table, tuple(link.parent.columns)),
                    child=RequestEnd(link.child.table, tuple(link.child.columns)),
                    statistics=tuple(link.statistics),
                    group_by=tuple(_asked(link, "group_by")),
                    linked=tuple(
                        RequestLinked(each.column, each.parent_column)
                        for each in _asked(link, "linked")
                    ),
                    dates=tuple(
                        RequestDateLink(each.parent, each.child) for each in _asked(link, "dates")
                    ),
                    exposure=tuple(
                        RequestExposure(each.start, each.end) for each in _asked(link, "exposure")
                    ),
                )
                for link in asked.relationships
            ),
            facts=tuple(RequestFact(fact.name, fact.table, fact.rule) for fact in asked.facts),
            queries=tuple(
                RequestQuery(
                    query.name,
                    query.sql,
                    table=query.unit.table,
                    unit_sql=query.unit.sql,
                    group_by=query.group_by,
                )
                for query in _asked(asked, "queries")
            ),
            weights=tuple((str(name), int(weight)) for name, weight in _asked(asked, "weights")),
            asked_classes=_asked_classes(asked),
            tier=getattr(asked, "tier", "full"),
            coarsening=_coarsening_asked(getattr(asked, "coarsening", None)),
            transforms=tuple(
                RequestTransform(each.table, each.column, each.kind)
                for each in _asked(asked, "transforms")
            ),
            names_tier=self._names_tier(text, name),
        )

    def _names_tier(self, text: str, name: str) -> bool:
        """Whether the request document names the ``tier`` key (read from its text, not from
        the default a request that leaves it out is given)."""
        try:
            from flux_stats.request import REQUEST_LIMITS

            documents = self._exact_yaml.load_documents(
                text, name=name, budget=self._exact_yaml.ReadBudget(REQUEST_LIMITS)
            )
        except (ImportError, self._refused):
            return False
        return any(isinstance(each, Mapping) and "tier" in each for each in documents)

    def contract_digest(self, text: str, *, name: str) -> str:
        import hashlib

        import rfc8785

        try:
            documents = self._exact_yaml.load_documents(
                text, name=name, budget=self._exact_yaml.ReadBudget()
            )
            contracts = [
                each for each in documents if isinstance(each, Mapping) and "exposes" in each
            ]
            if len(contracts) != 1:
                raise RequestRefused(
                    "FLX-3105",
                    f"{name} holds {len(contracts)} FLUID contracts; a request names exactly one",
                )
            # A decimal is written as the number the specification's validator reads, as
            # `fluxsim init` writes the digest; every other document keeps the string form.
            canonical = rfc8785.dumps(
                self._canonical.canonicalise(contracts[0], decimals_as_numbers=True)
            )
        except self._refused as error:
            raise RequestRefused(error.code.code, error.detail or error.code.title) from None
        return "sha256:" + hashlib.sha256(canonical).hexdigest()

    def check_document(self, text: str) -> None:
        try:
            self._load_profile_text(text)
        except self._refused as error:
            raise DocumentRefused(str(error)) from None

    def _fidelity(self) -> Any:
        """The registry's fidelity grammar and the readers it measures with, loaded once.

        ``flux_stats.fidelity`` is newer than the rest of the registry (flux-stats
        0.6.1 and older lack it), so it is imported when a ``--bundle`` asks for it.
        """
        if self._grammar is None:
            try:
                # By name, so a flux-stats that lacks the module raises here.
                fidelity = import_module("flux_stats.fidelity")
                reading = import_module("flux_stats.reading")
                fixedpoint = import_module("flux_stats.fixedpoint")
                from flux_stats.registry import definition as definition_named
                from flux_stats.spelling import render_exact
            except ImportError as error:
                missing = error.name or "flux_stats.fidelity"
                raise StatisticsUnavailable(
                    "--bundle reads the fidelity block with flux-stats, and the installed "
                    f"flux-stats lacks {missing}. It needs {FLUX_STATS_REQUIREMENT}"
                ) from None
            self._grammar = SimpleNamespace(
                fidelity=fidelity,
                reading=reading,
                fixedpoint=fixedpoint,
                definition_named=definition_named,
                render_exact=render_exact,
            )
        return self._grammar

    def enum_levels(self, declared_type: str) -> Tuple[str, ...]:
        grammar = self._fidelity()
        try:
            levels: Tuple[str, ...] = grammar.fidelity.declared_enum_values(declared_type)
        except self._refused as error:
            raise BlockRefused(error.code.code, error.detail or error.code.title) from None
        return levels

    def read_block(
        self, raw_block: Any, contract_document: Mapping[str, Any], expose_id: str
    ) -> DeclaredBlock:
        grammar = self._fidelity()
        try:
            expose = grammar.fidelity.expose_from_contract(contract_document, expose_id)
            parsed = grammar.fidelity.parse_fidelity_block(raw_block, expose=expose)
        except self._refused as error:
            raise BlockRefused(error.code.code, error.detail or error.code.title) from None
        except (TypeError, ValueError, AttributeError) as error:
            raise BlockRefused(
                "FLX-5030",
                f"the fidelity block is not in a form the grammar reads ({type(error).__name__})",
            ) from None
        statistics: List[DeclaredStatistic] = []
        left_out: List[Tuple[str, str]] = []
        seen = set()
        for index, declaration in enumerate(parsed.properties):
            kind = declaration.kind.value
            if declaration.bins:
                self._refuse_off_grid_bins(grammar, parsed, index, declaration.bins)
            if kind == "correlation":
                first, second = declaration.columns
                left_out.append((f"correlation of {first!r} and {second!r}", _CORRELATION_LEFT_OUT))
                continue
            statistic = self._declared(grammar, parsed, declaration)
            key = (
                statistic.identifier,
                statistic.column,
                statistic.group_by,
                repr(sorted(statistic.shape.items())),
            )
            if key not in seen:
                seen.add(key)
                statistics.append(statistic)
        return DeclaredBlock(
            fractional_bits=parsed.encoding.fractional_bits,
            statistics=tuple(statistics),
            left_out=tuple(left_out),
            _block=parsed,
        )

    def _refuse_off_grid_bins(self, grammar: Any, parsed: Any, index: int, bins: Any) -> None:
        """Refuse bins the fidelity check could not compare, before a record is read.

        The check bins a record exactly only where every edge is a grid point and the
        edges strictly increase, and refuses any other (``FLX-5004``), so the profile
        applies the registry's own rule. Edges that fall to one grid point would also
        leave the output check over a column with no partition to read. The message
        names the property and the edge's place, never a value.
        """
        try:
            grammar.fixedpoint.epsilon_marginal_histogram(parsed.grid, bins)
        except self._refused as error:
            detail = error.detail or error.code.title
            raise BlockRefused(error.code.code, f"properties[{index}]: {detail}") from None

    @staticmethod
    def _declared(grammar: Any, parsed: Any, declaration: Any) -> DeclaredStatistic:
        """One property of the parsed block as the statistic a profile carries for it."""
        kind: str = declaration.kind.value
        column: str = declaration.columns[0]
        group_by: Optional[str] = declaration.group_by
        shape: Dict[str, Any] = {}
        edges: Tuple[int, ...] = ()
        categorical = kind in ("support", "levelHistogram")
        if kind == "marginalHistogram":
            shape["bins"] = [grammar.render_exact(edge) for edge in declaration.bins]
        elif kind == "levelHistogram":
            shape["levels"] = list(grammar.reading.level_cells(parsed.columns[column]))
        elif kind == "quantile":
            shape["level"] = grammar.render_exact(declaration.level)
            if declaration.bins:  # a quantile that declares bins is quantile/2
                shape["bins"] = [grammar.render_exact(edge) for edge in declaration.bins]
        if declaration.bins and kind in ("marginalHistogram", "quantile"):
            # As the fidelity check places them: it forms a group on these edges.
            edges = tuple(
                parsed.grid.quantise(edge, subject="bin edge") for edge in declaration.bins
            )
        names = (column,) if group_by is None else (column, group_by)
        read_as = {column: "category" if categorical else parsed.columns[column].domain.value}
        if group_by is not None:
            read_as[group_by] = "category"
        return DeclaredStatistic(
            identifier=grammar.fidelity.definition_for_property(declaration).identifier,
            kind=kind,
            column=column,
            group_by=group_by,
            shape=shape,
            columns=names,
            read_as=read_as,
            edges=edges,
            _declaration=declaration,
        )

    def measure(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
    ) -> MeasuredStatistic:
        grammar = self._fidelity()
        parsed = block._block
        declaration = statistic._declaration
        try:
            by = parsed.columns[statistic.group_by] if statistic.group_by else None
            # A group's key is published even when the group is withheld, so every key
            # must be a level the block declares: a key read from the records would
            # publish a record's value. flux-stats refuses an undeclared key for a level
            # histogram only and groups the other properties by whatever the rows hold;
            # the engine's synthetic rows hold declared levels alone, so a check loses
            # no group it could compare.
            keys = grammar.reading.group_keys(rows, by, declared_only=True)
            if block.every_declared_group and by is not None:
                # A declared level no record holds is a group of none, so the groups listed
                # are the declared levels whatever the records hold; the check for counts
                # at edges withholds such a group with its siblings.
                present = {key for key, _ in keys}
                keys = sorted(
                    [*keys, *((level, []) for level in by.support_values if level not in present)]
                )
            groups = tuple(
                self._measured(grammar, parsed, declaration, statistic, rows, key, indices)
                for key, indices in keys
            )
        except self._refused as error:
            raise MeasureRefused(error.code.code, error.detail or error.code.title) from None
        grouped = {index for _, indices in keys for index in indices}
        return self._with_left_out(grammar, block, statistic, rows, groups, grouped)

    def measure_keyed(
        self,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
        assigned: Sequence[Optional[str]],
        keys: Sequence[str],
    ) -> MeasuredStatistic:
        grammar = self._fidelity()
        parsed = block._block
        declaration = statistic._declaration
        members: Dict[str, List[int]] = {key: [] for key in keys}
        for index, key in enumerate(assigned):
            if key is not None:
                members[key].append(index)
        try:
            groups = tuple(
                self._measured(grammar, parsed, declaration, statistic, rows, key, members[key])
                for key in keys
            )
        except self._refused as error:
            raise MeasureRefused(error.code.code, error.detail or error.code.title) from None
        grouped = {index for indices in members.values() for index in indices}
        return self._with_left_out(grammar, block, statistic, rows, groups, grouped)

    def _with_left_out(
        self,
        grammar: Any,
        block: DeclaredBlock,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
        groups: Tuple[MeasuredGroup, ...],
        grouped: "set[int]",
    ) -> MeasuredStatistic:
        """*groups*, with the rows of *rows* that hold a value and are in no group as one more."""
        # A row that holds a value of the statistic's column and is in no group: the
        # column's ungrouped figures hold it, and the groups do not.
        outside = [
            index
            for index, row in enumerate(rows)
            if index not in grouped and row.get(statistic.column) is not None
        ]
        if not outside:
            return MeasuredStatistic(groups)
        try:
            left_out = self._measured(
                grammar, block._block, statistic._declaration, statistic, rows, "", outside
            )
        except self._refused:
            # Never written, so not refused either: the profile cannot vouch for rows
            # the block's reading refuses, and the caller withholds the groups.
            return MeasuredStatistic(groups, left_out_unread=True)
        return MeasuredStatistic(groups, left_out)

    @staticmethod
    def _measured(
        grammar: Any,
        parsed: Any,
        declaration: Any,
        statistic: DeclaredStatistic,
        rows: Sequence[Mapping[str, Any]],
        key: str,
        indices: Sequence[int],
    ) -> MeasuredGroup:
        state = grammar.fidelity.measure_group(
            rows, indices, key, declaration, parsed.columns, parsed.grid
        )
        kind = statistic.kind
        # By definition, not by kind: a kind spells a quantile as quantile/1, and
        # refuses a group a quantile/2 formed.
        definition = grammar.fidelity.definition_for_property(declaration)
        spelled: Dict[str, Any] = state.to_document(definition)
        group = MeasuredGroup(key=key, document=spelled, k=state.k, statistic=state)
        if kind in ("marginalHistogram", "levelHistogram"):
            return replace(group, cells=tuple(state.cell_counts(kind)))
        if kind == "support":
            return replace(group, member_holders=tuple(state.support_counts))
        if kind == "quantile":
            if definition.binned:
                return group
            ranks = (state.quantile_witness, state.quantile_below, state.quantile_at_or_below)
            return replace(group, quantile=ranks)
        # A mean: the same indices, read as the block reads them, so the null policy
        # and the range check are the block's.
        column = parsed.columns[statistic.column]
        reading = grammar.reading
        values = reading.read_column(
            rows, indices, column, partial(reading.read_exact, column=column)
        )
        encoded = reading.read_column(
            rows, indices, column, partial(reading.encode_value, column=column, grid=parsed.grid)
        )
        owners: Tuple[Any, ...] = ()
        if indices and ROW_KEY in rows[indices[0]]:
            # the rows of the one table carry their contributor: the records the mean read
            read_at = reading.read_column(
                rows, indices, column, lambda _value, row_index: row_index
            )
            owners = tuple(rows[at][ROW_KEY] for at in read_at)
        return replace(group, values=tuple(values), encoded=tuple(encoded), owners=owners)

    def count_cells(
        self, cells: Sequence[int], edges: Sequence[int], fractional_bits: int, group: str = ""
    ) -> MeasuredGroup:
        from flux_stats.registry import GroupStatistic

        if len(cells) != len(edges) - 1:
            raise ValueError("a histogram holds one cell between each two edges")
        histogram = self._fidelity().definition_named("marginalHistogram/1")
        state = GroupStatistic(group=group, k=sum(cells), bin_counts=tuple(cells))
        spelled: Dict[str, Any] = state.to_document(histogram)
        return MeasuredGroup(
            key=group,
            document=spelled,
            k=state.k,
            statistic=state,
            cells=tuple(state.cell_counts("marginalHistogram")),
        )

    def count_levels(
        self, counts: Sequence[int], levels: Sequence[str], group: str = ""
    ) -> MeasuredGroup:
        from flux_stats.registry import GroupStatistic

        if len(counts) != len(levels):
            raise ValueError("a level histogram holds one count for each level")
        histogram = self._fidelity().definition_named("levelHistogram/1")
        state = GroupStatistic(group=group, k=sum(counts), level_counts=tuple(counts))
        spelled: Dict[str, Any] = state.to_document(histogram)
        return MeasuredGroup(
            key=group,
            document=spelled,
            k=state.k,
            statistic=state,
            cells=tuple(state.cell_counts("levelHistogram")),
        )

    def count_histogram(
        self, counts: Sequence[int], edges: Sequence[int], fractional_bits: int, group: str = ""
    ) -> MeasuredGroup:
        grammar = self._fidelity()
        grid = self._grid(fractional_bits)
        histogram = grammar.definition_named("marginalHistogram/1")
        encoded = tuple(grid.quantise(Fraction(edge), subject="bin edge") for edge in edges)
        state = histogram.measure(
            group,
            [grid.quantise(Fraction(count), subject="count") for count in counts],
            self._parameters(edges=encoded),
        )
        spelled: Dict[str, Any] = state.to_document(histogram)
        return MeasuredGroup(
            key=group,
            document=spelled,
            k=state.k,
            statistic=state,
            cells=tuple(state.cell_counts("marginalHistogram")),
        )

    def rank_group(self, identifier: str, pairs: Sequence[Tuple[int, int]]) -> Dict[str, Any]:
        try:
            from flux_stats.rank_correlation import RANK_DEFINITIONS
        except ImportError:
            raise _needs_newer("a rank correlation") from None

        definition = RANK_DEFINITIONS[identifier]
        state = definition.measure("", list(pairs), self._parameters())
        spelled: Dict[str, Any] = state.to_document(definition)
        return spelled

    def rank_value(self, identifier: str, pairs: Sequence[Tuple[int, int]], floor: int) -> Fraction:
        try:
            ranks = import_module("flux_stats.rank_correlation")
        except ImportError:
            raise _needs_newer("a rank correlation") from None

        if identifier == ranks.KENDALL_TAU_ID:
            return Fraction(ranks.kendall_tau(ranks.kendall_s(pairs), len(pairs), floor))
        if identifier == ranks.SPEARMAN_RHO_ID:
            return Fraction(ranks.spearman_rho(ranks.spearman_a4(pairs), len(pairs), floor))
        raise KeyError(identifier)

    def rank_sensitivity(self, identifier: str, floor: int) -> Fraction:
        try:
            from flux_stats.rank_correlation import rank_sensitivity
        except ImportError:
            raise _needs_newer("a rank correlation") from None

        return Fraction(rank_sensitivity(identifier, floor))

    def follow_reach(self, unit: str, follows: Sequence[FollowEntry]) -> Mapping[str, int]:
        try:
            from flux_stats.noise import reach_of, read_follows
        except ImportError:
            raise _needs_newer("--follow") from None

        where = "follows"
        listed = [
            {
                "parent": {"table": each.parent_table, "columns": list(each.parent_columns)},
                "child": {"table": each.child_table, "columns": list(each.child_columns)},
                "maxChildren": each.max_children,
            }
            for each in follows
        ]
        try:
            reached = reach_of(unit, read_follows(listed, where), where)
        except self._refused as error:
            raise FollowRefused(error.detail or error.code.title) from None
        return {table: int(count) for table, count in reached.items()}

    def bin_cells(
        self, values: Sequence[Any], edges: Sequence[Fraction], fractional_bits: int
    ) -> List[int]:
        # flux_stats.definitions.bin_index takes the first bin whose upper edge is above the
        # value; with the inner edges that is the number of them at or below the value, and
        # tests/profiler/test_release_seam.py keeps the two equal at every edge.
        from bisect import bisect_right

        grid = self._grid(fractional_bits)
        inner = [grid.quantise(Fraction(edge), subject="bin edge") for edge in edges[1:-1]]
        return [bisect_right(inner, grid.quantise(Fraction(v), subject="value")) for v in values]

    def check_edge_counts(
        self,
        statistics: Sequence[EdgeStatistic],
        *,
        total: int,
        minimum_cell: int,
        zeros_disclosive: bool,
        round_count: Callable[[int], int],
    ) -> Tuple[EdgeDecision, ...]:
        edges = self._edge_counts
        grammar = self._fidelity()
        asked = []
        for each in statistics:
            groups = tuple(each.groups)
            group_status = dict(each.group_status)
            levels = each.levels
            cell_status = dict(each.cell_status)
            if each.left_out is not None:
                # The row a groupBy null leaves out: counted, never published, and under a
                # key no declared level can be.
                groups += (replace(each.left_out, group=_LEFT_OUT_KEY),)
                group_status[_LEFT_OUT_KEY] = _LEFT_OUT_STATUS
            if each.outside is not None:
                levels, groups, cell_status = _with_outside_cell(each, groups, cell_status)
            asked.append(
                edges.EdgeStatistic(
                    identifier=each.identifier,
                    edges=each.edges,
                    levels=levels,
                    groups=groups,
                    group_by=each.group_by,
                    level=each.level,
                    group_status=group_status,
                    cell_status=cell_status,
                )
            )
        try:
            decisions = edges.check_edge_counts(
                asked,
                total=total,
                minimum_cell=minimum_cell,
                zeros_disclosive=zeros_disclosive,
                round_count=round_count,
            )
        except self._refused as error:
            # The registry's words may give counts; its code alone says what it refused.
            raise ValueError(error.code.code) from None
        return tuple(
            self._decided(grammar, each, decision)
            for each, decision in zip(statistics, decisions, strict=True)
        )

    @staticmethod
    def _decided(grammar: Any, each: EdgeStatistic, decision: Any) -> EdgeDecision:
        """The registry's decision without the row left out, with each quantile group spelled.

        A level histogram's cell for the records outside its levels (:attr:`EdgeStatistic.outside`)
        is dropped too: it is the last cell of each group, and never written.
        """
        definition = grammar.definition_named(each.identifier)
        drop = each.outside is not None

        def kept(values: Mapping[str, Any]) -> Dict[str, Any]:
            return {key: value for key, value in values.items() if key != _LEFT_OUT_KEY}

        def cells(values: Mapping[str, Any]) -> Dict[str, Any]:
            return {
                key: value[:-1] if drop else value
                for key, value in values.items()
                if key != _LEFT_OUT_KEY
            }

        return EdgeDecision(
            group_status=kept(decision.group_status),
            cell_status=cells(decision.cell_status),
            group_reason=kept(decision.group_reason),
            cell_reason=cells(decision.cell_reason),
            rounded={
                key: _spelled(group, definition)
                for key, group in decision.rounded.items()
                if key != _LEFT_OUT_KEY
            },
        )


#: The key and status the row a ``groupBy`` null leaves out is checked under: no
#: declared level can start with a NUL, and the status is never ``F``.
_LEFT_OUT_KEY = "\x00left out"
_LEFT_OUT_STATUS = "left out"

#: The level and status of the cell that counts the records outside a level histogram's levels.
_OUTSIDE_LEVEL = "\x00outside"
_OUTSIDE_STATUS = "outside the levels"


def _with_outside_cell(
    each: EdgeStatistic, groups: Tuple[Any, ...], cell_status: Dict[str, Tuple[str, ...]]
) -> Tuple[Tuple[str, ...], Tuple[Any, ...], Dict[str, Tuple[str, ...]]]:
    """The levels, groups and cell statuses of *each* with one more cell for the records outside.

    The cell comes last in the group, and is withheld before the check, which then withholds the
    cells that would give it back, as it does for any withheld cell. It is there whether or not a
    record is outside, a cell of none when none is, so the check's decision never depends on
    whether there is one beyond what its count says.
    """
    count = each.outside or 0
    extended = []
    for group in groups:
        if group.group == _LEFT_OUT_KEY:
            extended.append(group)
            continue
        extended.append(
            replace(group, k=group.k + count, level_counts=(*group.level_counts, count))
        )
        shown = cell_status.get(group.group, ("F",) * len(each.levels))
        cell_status[group.group] = (*shown, _OUTSIDE_STATUS)
    return (*each.levels, _OUTSIDE_LEVEL), tuple(extended), cell_status


def _spelled(group: Any, definition: Any) -> Dict[str, Any]:
    """A rounded quantile group as the profile writes it."""
    document: Dict[str, Any] = group.to_document(definition)
    return document


#: Why a correlation is not answered (founder decision, 2026-11-18).
_CORRELATION_LEFT_OUT = (
    "a correlation's moments need the exact record count, which the output checks round"
)


def calendar_levels() -> Mapping[str, Tuple[str, ...]]:
    """The levels of a calendar entry's three histograms, as flux-stats' format fixes them."""
    try:
        from flux_stats.profile import CALENDAR_LEVELS
    except ImportError:
        raise _needs_newer("a calendar") from None
    levels: Mapping[str, Tuple[str, ...]] = CALENDAR_LEVELS
    return levels


def most_calendar_entries() -> int:
    """The most entries a table's ``calendar`` holds (format 1-3-0)."""
    try:
        from flux_stats.profile import MAX_CALENDAR_ENTRIES
    except ImportError:
        raise _needs_newer("a calendar") from None
    return int(MAX_CALENDAR_ENTRIES)


def load_backend() -> StatisticsBackend:
    """Load FLUX's statistic registry, the ``flux-stats`` distribution.

    Raises :class:`StatisticsUnavailable`, before any record is read, when it
    is not installed or cannot be imported.
    """
    try:
        backend = _FluxStatsBackend()
    except ImportError as error:
        raise _unavailable(error) from None
    _require_floor()
    return backend


#: The flux-stats range ``[profile]`` names in ``pyproject.toml``. The CLI cannot read
#: that file once installed, so the install message repeats it;
#: ``tests/profiler/test_flux_stats_pin.py`` keeps the two equal.
#: From 0.9 on flux-stats is versioned by its own formats and API, so the range runs to the
#: next major. 0.11.0 is the first release that holds request format 1-2-0, rank correlations,
#: the follows reach of a release and profile format 1-4-0; 0.13.0 the first that holds request
#: format 1-3-0 and profile format 1-5-0 (noisy history members, ``nullCount/2``, noisy query
#: rates with a unit); 0.15.0 the first that holds profile format 1-6-0 (a tracked column's
#: structural moves), request format 1-4-0 (class weights) and decimal contract digests; 0.16.0
#: the first that holds profile format 1-7-0 (the ``confidentiality`` block) and request format
#: 1-5-0 (tier, coarsening, transforms).
FLUX_STATS_REQUIREMENT = "flux-stats[yaml]>=0.16,<1"
#: The extra carries the range, and pip replaces a copy outside it (the 0.0.1
#: placeholder, or a release newer than this module knows).
FLUX_STATS_INSTALL_COMMAND = "pip install 'data-product-forge[profile]'"
#: The same, for a copy that is installed and older than the floor: ``-U`` replaces it.
FLUX_STATS_UPGRADE_COMMAND = "pip install -U 'data-product-forge[profile]'"


def flux_stats_floor() -> "Version":
    """The lowest flux-stats release :data:`FLUX_STATS_REQUIREMENT` accepts, as the one place it is written."""
    from packaging.requirements import Requirement
    from packaging.version import Version

    for spec in Requirement(FLUX_STATS_REQUIREMENT).specifier:
        if spec.operator == ">=":
            return Version(spec.version)
    raise ValueError("the flux-stats requirement names no floor")


def _require_floor() -> None:
    """Refuse a flux-stats older than the floor, before any record is read.

    A copy left in place by an upgrade of forge without the extra imports fine and fails late,
    after the records are read, with a refusal that does not name the upgrade. A version that
    is missing or cannot be parsed passes through: the import has already succeeded.
    """
    from importlib import metadata

    from packaging.version import InvalidVersion, Version

    try:
        installed = Version(metadata.version("flux-stats"))
    except (metadata.PackageNotFoundError, InvalidVersion):
        return
    floor = flux_stats_floor()
    if Version(installed.base_version) >= floor:  # a pre-release of the floor's line is on it
        return
    error = StatisticsUnavailable(
        "fluid profile forms every statistic with flux-stats, the statistic registry "
        f"FLUX shares with its fidelity check, and flux-stats {installed} is installed; "
        f"it needs >={floor}. Upgrade it with: {FLUX_STATS_UPGRADE_COMMAND}"
    )
    error.command = FLUX_STATS_UPGRADE_COMMAND
    raise error


def _unavailable(error: ImportError) -> StatisticsUnavailable:
    """Say whether ``flux-stats`` is missing, or installed and not importable.

    PyPI's ``flux-stats`` 0.0.1 is a placeholder that installs no ``flux_stats``
    module, so a copy of it leaves a distribution that cannot be imported. The
    message names the installed version rather than calling it missing.
    """
    from importlib import metadata

    try:
        version = metadata.version("flux-stats")
    except metadata.PackageNotFoundError:
        state = "is not installed"
    else:
        state = f"{version} is installed but cannot be imported ({type(error).__name__})"
    return StatisticsUnavailable(
        "fluid profile forms every statistic with flux-stats, the statistic registry "
        f"FLUX shares with its fidelity check, and flux-stats {state}. It needs "
        f"{FLUX_STATS_REQUIREMENT}; install it with: {FLUX_STATS_INSTALL_COMMAND}"
    )


def _asked_classes(request: Any) -> Tuple[str, ...]:
    """The classes of statistics *request* asks something of, as flux-stats names them.

    A reader older than request format 1-4-0 has no classes to name, and a request it accepts
    holds no weights, so it gives none.
    """
    if not hasattr(request, "weights"):
        return ()
    try:
        from flux_stats.request import asked_classes
    except ImportError:
        return ()
    return tuple(asked_classes(request))


def _coarsening_asked(held: Any) -> Optional[RequestCoarsening]:
    """The limits a request reader holds, or ``None`` when it holds none (an earlier reader)."""
    if held is None:
        return None
    return RequestCoarsening(
        max_bins=held.max_bins, max_levels=held.max_levels, share_step=held.share_step
    )


def _asked(owner: Any, name: str) -> Tuple[Any, ...]:
    """What a request reader holds under ``name``, or nothing.

    The asks a request format adds (in 1-1-0 date pairs, a calendar, a workload, a
    relationship's dates and exposure, and queries; in 1-2-0 rank correlations, clique
    columns, grouping and linked statistics) exist only on a reader of that format; an
    earlier reader's objects lack them, and a request it accepts holds none.
    """
    held = getattr(owner, name, None)
    return () if held is None else tuple(held)


def _history_asked(table: Any) -> Optional[RequestHistory]:
    """The history a request reader's table asks for, or ``None``.

    Only a reader of request format 1-3-0 has the member; an earlier reader's tables lack it, and
    a request it accepts asks for no history.
    """
    held = getattr(table, "history", None)
    if held is None:
        return None
    columns = getattr(held, "columns", None)
    return RequestHistory(None if columns is None else tuple(columns))


def _needs_newer(feature: str) -> StatisticsUnavailable:
    """The refusal for a profile feature that needs flux-stats 0.11 (profile format 1-4-0)."""
    from importlib import metadata

    try:
        installed = f"flux-stats {metadata.version('flux-stats')}"
    except metadata.PackageNotFoundError:
        installed = "this flux-stats"
    return StatisticsUnavailable(
        f"{feature} needs flux-stats 0.11 (profile format 1-4-0), and {installed} does not "
        "hold it. Upgrade flux-stats, or leave this option out."
    )


def _read_refused(error: Any, column: str, row_index: int) -> ReadRefused:
    """A :class:`ReadRefused` that names the cell once, then flux-stats' reason and code.

    flux-stats names the cell in a ``FLX-5005`` detail but not in an RFC 3339
    one (``FLX-5022``), and never the value (KERNEL-SPEC §9), so neither does this.
    """
    subject = f"column {column!r} row {row_index}"
    reason = error.detail.removeprefix(f"{subject}: ") or error.code.title
    return ReadRefused(f"{subject}: {reason} ({error.code.code})")
