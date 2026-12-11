# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""``contract.invariants[]``, the dq rules of ``type: condition``, and the other rules about
valid data ``compile_rules`` writes, judged by ``fluid test``.

:func:`~fluid_build.data_rules._judge.judge_rules` counts each rule's covered and violating
rows on a connection the caller holds and says whether the count meets the rule's band. This
module is the provider side of that call: it reads the verdicts back as one check per rule
(``checks[]``, junit and the totals count them like any other), and lists the rules a platform
cannot judge one by one as **not executed**, at each rule's own severity, so a declared rule
never reads green unrun.

A rule is judged with the FLUID SQL/1 the contract's own validator accepted, written for the
engine by ``compile_rules``: no contract text reaches the engine as SQL. The query for each rule
is a single aggregate over the exposes it reads, so the caps a provider puts on its connection
(a timeout, a byte cap) bound it.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable, List, Mapping, Optional, Sequence

from fluid_build import fluid_sql as fs
from fluid_build.data_rules import _judge
from fluid_build.data_rules._compile import Rule, compile_rules

from .quality_engine import ENGINE_NAMES, QualityCheckResult

#: The dialect a rule is listed with when nothing runs it: every dialect lists the same ids.
LISTING_DIALECT = "duckdb"

_OPERATOR_WORDS = {
    "mustBe": "equal",
    "mustBeLessThan": "be below",
    "mustBeLessOrEqualTo": "be at most",
    "mustBeGreaterThan": "be above",
    "mustBeGreaterOrEqualTo": "be at least",
    "mustBeBetween": "be between",
}

_NOT_EXECUTED_REASONS = {
    _judge.DUPLICATE_ID: (
        "two rules in one expose share its id, so none of them is judged",
        "Give each rule its own id",
    ),
    _judge.REFUSED_BY_VALIDATOR: (
        "the validator refuses the declaration",
        "Run fluid validate on the contract and fix what it reports",
    ),
    _judge.NO_TABLE: (
        "no table of this run holds an expose the rule reads",
        "Bind every expose the rule reads to a table or file this run can read",
    ),
    _judge.UNSUPPORTED: (
        "forge writes no exact SQL for it",
        "Rewrite the rule in FLUID SQL/1, or check it where it can run",
    ),
    _judge.NO_DIALECT: (
        "its binding has no FLUID SQL/1 dialect",
        "Bind the expose to a platform forge writes SQL for",
    ),
}


def declared_rules(contract: Mapping[str, Any]) -> List[Rule]:
    """Every rule about valid data ``contract`` declares, in contract order (none below
    ``fluidVersion`` 0.7.7, where the fields do not exist)."""
    return compile_rules(contract, dialect=LISTING_DIALECT)


#: What a condition's band of violating percent says as a satisfied share: the band operator
#: read for the share of covered rows that satisfy the check (``100 - value``).
_SHARE_WORDS = {
    "mustBeLessOrEqualTo": "at least",
    "mustBeLessThan": "above",
    "mustBeGreaterOrEqualTo": "at most",
    "mustBeGreaterThan": "below",
    "mustBe": "exactly",
}


def is_condition(rule: Rule) -> bool:
    """Whether ``rule`` is a dq rule of ``type: condition`` (reported under that type)."""
    return rule.kind == "condition"


def rule_type_of(rule: Rule) -> str:
    """The ``rule_type`` of a rule's check row: ``condition``, else ``invariant``."""
    return "condition" if is_condition(rule) else "invariant"


def _share_text(rule: Rule) -> str:
    """A condition's expected share of satisfying rows, from its band (exact decimals)."""
    band = rule.band
    word = _SHARE_WORDS.get(band.operator) if band is not None else None
    if band is None or word is None or isinstance(band.value, (list, tuple)):
        return "no band declared"
    share = format((Decimal(100) - Decimal(repr(band.value))).normalize(), "f")
    return f"the share of covered rows that satisfy it must be {word} {share}%"


def _band_text(rule: Rule) -> str:
    band = rule.band
    if band is None:
        return "no band declared"
    if is_condition(rule):
        return _share_text(rule)
    unit = "% of the covered rows" if band.unit == "percent" else " row(s)"
    if isinstance(band.value, (list, tuple)) and len(band.value) == 2:
        value = f"{band.value[0]} and {band.value[1]}"
    else:
        value = str(band.value)
    return f"the violating share must {_OPERATOR_WORDS.get(band.operator, band.operator)} {value}{unit}"


def _label(rule: Rule) -> str:
    kind = "Condition rule" if is_condition(rule) else "Invariant"
    return f"{kind} '{rule.id}' on '{rule.expose}'"


def _not_executed(
    rule: Rule, key: str, reason: str, fix: str, *, severity: Optional[str] = None
) -> QualityCheckResult:
    return QualityCheckResult(
        rule_id=key,
        rule_type=rule_type_of(rule),
        selector=rule.column or "",
        passed=False,
        severity=severity or rule.severity,
        message=f"{_label(rule)} was not executed: {reason}. {fix}.",
        expected=_band_text(rule),
        actual="not executed",
    )


def _informational(rule: Rule, key: str) -> QualityCheckResult:
    """A rule declared with no band: nothing is judged, and it is never counted as passed."""
    return QualityCheckResult(
        rule_id=key,
        rule_type=rule_type_of(rule),
        selector=rule.column or "",
        passed=False,
        severity="info",
        message=f"{_label(rule)} is declared with no band, so nothing is judged.",
        expected=_band_text(rule),
        actual="informational",
    )


def _condition_result(
    rule: Rule, key: str, covered: int, violating: int, holds: bool
) -> QualityCheckResult:
    """A condition's check row: the covered and satisfied counts, and, for a rule that holds
    because no row was covered, that it holds vacuously."""
    label = _label(rule)
    if covered == 0:
        text = "holds vacuously: no row was covered"
        message, actual = f"{label} {text}", f"0 of 0 covered row(s) satisfy it; {text}"
    else:
        satisfied = covered - violating
        actual = f"{satisfied} of {covered} covered row(s) satisfy it"
        message = (
            f"{label} holds: {actual}, within its band"
            if holds
            else (f"{label}: {actual}, outside its band")
        )
    return QualityCheckResult(
        rule_id=key,
        rule_type="condition",
        selector=rule.column or "",
        passed=holds,
        severity=rule.severity,
        message=message,
        expected=_band_text(rule),
        actual=actual,
    )


def not_executed_results(
    contract: Mapping[str, Any], reason: str, fix: str
) -> List[QualityCheckResult]:
    """Every rule of ``contract`` as a failed, not-executed check at its own severity."""
    rules = declared_rules(contract)
    keys = _judge.rule_keys(rules)
    seen: set[str] = set()
    out: List[QualityCheckResult] = []
    for key, rule in zip(keys, rules, strict=True):
        if key in seen:
            continue
        seen.add(key)
        if _judge._skip_code(rule) == _judge.INFORMATIONAL:
            # No band, so nothing to judge on any platform: the same info line everywhere,
            # never a failure that depends on where the contract runs.
            out.append(_informational(rule, key))
            continue
        out.append(_not_executed(rule, key, reason, fix))
    return out


def results_from_verdicts(
    rules: Sequence[Rule], verdicts: Mapping[str, Mapping[str, Any]], engine: str
) -> List[QualityCheckResult]:
    """One check per rule key, in contract order, from what ``judge_rules`` returned."""
    results: List[QualityCheckResult] = []
    seen: set[str] = set()
    for key, rule in zip(_judge.rule_keys(list(rules)), rules, strict=True):
        if key in seen:
            continue
        seen.add(key)
        verdict = verdicts.get(key) or {"skipped": _judge.UNSUPPORTED}
        code = verdict.get("skipped")
        if code is None:
            covered, violating = verdict["covered"], verdict["violating"]
            holds = bool(verdict["holds"])
            if is_condition(rule):
                results.append(_condition_result(rule, key, covered, violating, holds))
                continue
            results.append(
                QualityCheckResult(
                    rule_id=key,
                    rule_type="invariant",
                    selector=rule.column or "",
                    passed=holds,
                    severity=rule.severity,
                    message=(
                        f"{_label(rule)} holds: {violating} of {covered} row(s) violate it, "
                        "within its band"
                        if holds
                        else f"{_label(rule)}: {violating} of {covered} row(s) violate it, "
                        "outside its band"
                    ),
                    expected=_band_text(rule),
                    actual=f"{violating} violating of {covered} covered",
                )
            )
        elif code == _judge.INFORMATIONAL:
            results.append(_informational(rule, key))
        elif code == _judge.ENGINE_ERROR:
            results.append(
                QualityCheckResult(
                    rule_id=key,
                    rule_type=rule_type_of(rule),
                    selector=rule.column or "",
                    passed=False,
                    severity=rule.severity,
                    message=(
                        f"{_label(rule)} was not executed: the {engine} engine failed "
                        f"({verdict.get('error') or 'an error'}). The engine's own error text "
                        "is not shown because it can quote data values; run the rule's check "
                        "by hand to read it."
                    ),
                    expected=_band_text(rule),
                    actual="not executed",
                )
            )
        else:
            reason, fix = _NOT_EXECUTED_REASONS.get(
                str(code), ("it cannot be judged here", "Check it where it can run")
            )
            if code == _judge.UNSUPPORTED and rule.reason:
                reason = rule.reason
            results.append(_not_executed(rule, key, reason, fix))
    return results


class StatementConnection:
    """The smallest connection :func:`judge_rules` takes: ``execute`` runs a statement through
    ``run`` (a provider's capped runner) and ``fetchall`` returns its rows."""

    def __init__(self, run: Callable[[str], Sequence[Any]]) -> None:
        self._run = run
        self._rows: Sequence[Any] = []

    def execute(self, sql: str) -> "StatementConnection":
        self._rows = []
        self._rows = self._run(sql)
        return self

    def fetchall(self) -> Sequence[Any]:
        return self._rows


def judge(
    connection: Any,
    contract: Mapping[str, Any],
    *,
    dialect: str,
    table_of: Mapping[str, str],
) -> List[QualityCheckResult]:
    """Judge every rule of ``contract`` on ``connection`` and answer one check per rule.

    A rule whose query the engine fails is reported as not executed (class only), and the next
    rule runs. A failure of the whole run (a band with no exact SQL) lists every rule as not
    executed, never as passed.
    """
    engine = ENGINE_NAMES.get(dialect, dialect)
    rules = compile_rules(contract, dialect=dialect)
    if not rules:
        return []
    try:
        verdicts = _judge.judge_rules(
            connection, contract, dialect=dialect, table_of=table_of, skip_on_error=True
        )
    except Exception as exc:  # noqa: BLE001 - reported by class, never by the engine's text
        return not_executed_results(
            contract,
            f"the {engine} check could not be set up ({type(exc).__name__})",
            "Run fluid validate on the contract, or check the rule where it can run",
        )
    return results_from_verdicts(rules, verdicts, engine)


def table_name_of(dialect: str, name: str) -> str:
    """``name`` as a quoted identifier of ``dialect``."""
    return fs.sql_name(dialect, name)


__all__ = [
    "LISTING_DIALECT",
    "StatementConnection",
    "declared_rules",
    "judge",
    "not_executed_results",
    "results_from_verdicts",
    "table_name_of",
]
