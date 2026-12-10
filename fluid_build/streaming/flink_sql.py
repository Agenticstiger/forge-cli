# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A closed subset of FLUID SQL/1, printed as Flink SQL for a managed job's row rules.

A managed Flink job checks a column rule row by row, so the predicate runs inside the
job. Only a predicate whose every node is in the subset below is printed; anything else
is reported as one that does not compile, and the caller refuses the rule or says it is
not enforced. The printer reads the checked :mod:`fluid_build.fluid_sql` tree, never the
rule's text, so no contract text reaches the SQL: identifiers pass ``validate_ident`` and
literals ``quote_ansi_string_literal`` (the renderer pattern of ``fluid_sql._render``).

The subset: column references (top level only), number, string, date and boolean literals
(and ``-`` on a number), comparison, ``IN``, ``BETWEEN``, ``IS [NOT] NULL``, ``AND``,
``OR``, ``NOT``, and a regular-expression match whose pattern is in the safe subset
:func:`check_regex` reads. FLUID SQL/1 is two-valued, so every comparison, ``IN``,
``BETWEEN`` and regular-expression test is printed as ``COALESCE(p, FALSE)``: a NULL
operand is FALSE there, and ``NOT``, ``AND`` and ``OR`` only ever see TRUE or FALSE, which
makes ``p`` and ``NOT p`` exact complements (the pattern of ``fluid_sql._render``).

Numbers are compared exactly only where Flink agrees with the evaluator: ``int``, ``long``
and ``decimal`` columns against decimal literals. A ``float`` or ``double`` column has no
exact value, so a rule on one is outside the subset. The CI job
``tests/integration/test_flink_rules_live.py`` evaluates every conformance vector whose
tree lies in the subset on Flink and compares the answer with the evaluator. A vector that
differs fails it, and the fix is to narrow the printer so the construct raises
:class:`Unsupported`: the vector then leaves the set the job tests (and NULL inputs are among
the cases, so a difference in how a NULL is read shows there).
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Iterator, Mapping, Sequence

from fluid_build import fluid_sql as fs
from fluid_build.fluid_sql import _nodes as n
from fluid_build.providers._sql_safety import quote_ansi_string_literal, validate_ident
from fluid_build.streaming.types import LogicalType

#: The column kinds a predicate may name, and the FLUID SQL/1 type each is read as. A
#: float or double has no exact value, a timestamp's text depends on the session's time
#: zone, and the rest have no FLUID SQL/1 type.
_DECLARED = {
    "string": "string",
    "int": "int",
    "long": "bigint",
    "boolean": "boolean",
    "date": "date",
}
#: The most digits a number literal may have: Flink widens the other side of a comparison
#: to hold it, and a DECIMAL has at most 38.
MAX_LITERAL_DIGITS = 18
#: Most items in an ``IN`` list and longest regular expression, so a rule stays a bounded
#: amount of SQL.
MAX_IN_ITEMS = 1000
MAX_PATTERN_CHARS = 512
_MAX_REPEAT = 1000
_MAX_GROUP_DEPTH = 8


class Unsupported(ValueError):
    """The predicate is outside the subset; the message says what and why."""


@dataclass(frozen=True)
class RegexMatch(n.Node):
    """``column`` holds a match of ``pattern`` anywhere in it (Java ``find``, as Flink's
    ``REGEXP``): a node of this module's, not of FLUID SQL/1."""

    column: n.Column
    pattern: str

    def children(self) -> Iterator[n.Node]:
        yield self.column


def column_model(fields: Sequence[tuple[str, LogicalType]]) -> fs.Model:
    """The output's top-level columns as FLUID SQL/1 sees them; a kind outside the subset
    has no type, so a text that names it is refused with that reason."""
    columns: dict[str, fs.Column] = {}
    for name, dtype in fields:
        declared = (
            f"decimal({dtype.precision},{dtype.scale})"
            if dtype.kind == "decimal"
            else _DECLARED.get(dtype.kind, "")
        )
        columns[name] = fs.Column(
            name=name, declared=declared, type=fs.column_type(declared) if declared else None
        )
    return fs.Model(name="output", columns=columns)


def parse_predicate(text: str, model: fs.Model) -> n.Node:
    """``text`` read as a FLUID SQL/1 predicate over ``model`` and checked; ``Unsupported``
    when it is not one, or names something outside the subset."""
    try:
        tree = fs.parse(text)
        fs.check(tree, model, fs.PREDICATE)
    except fs.FluidSqlError as exc:
        raise Unsupported(f"it is not a FLUID SQL/1 predicate over the output ({exc})") from None
    return tree


def check_tree(node: n.Node, model: fs.Model) -> None:
    """Refuse a tree (built here or parsed) that is outside the subset or ill-typed."""
    try:
        fs.check(_strip_for_check(node), model, fs.PREDICATE)
    except fs.FluidSqlError as exc:
        raise Unsupported(f"it is ill-typed for the output ({exc})") from None
    for part in _walk(node):
        if isinstance(part, RegexMatch):
            kind = model.columns.get(part.column.name)
            if kind is None or kind.type is None or kind.type.type.kind != "string":
                raise Unsupported(
                    f"a regular expression needs a string column, not {part.column.name}"
                )
            check_regex(part.pattern)


def _walk(node: n.Node) -> Iterator[n.Node]:
    yield node
    for child in node.children():
        yield from _walk(child)


def _strip_for_check(node: n.Node) -> n.Node:
    """The tree with each regular-expression test read as TRUE, for FLUID SQL/1's checker."""
    if isinstance(node, RegexMatch):
        return n.Bool(value=True)
    if isinstance(node, n.And):
        return n.And(left=_strip_for_check(node.left), right=_strip_for_check(node.right))
    if isinstance(node, n.Or):
        return n.Or(left=_strip_for_check(node.left), right=_strip_for_check(node.right))
    if isinstance(node, n.Not):
        return n.Not(operand=_strip_for_check(node.operand))
    return node


def print_predicate(node: n.Node, model: fs.Model) -> str:
    """The Flink SQL boolean expression for ``node``: TRUE or FALSE for every row, never NULL.

    Raises :class:`Unsupported` for a node outside the subset.
    """
    check_tree(node, model)
    return _predicate(node)


def _name(column: n.Column) -> str:
    if column.relationship is not None:
        raise Unsupported(f"{column.relationship}.{column.name} reads another table")
    try:
        return f"`{validate_ident(column.name)}`"
    except ValueError:
        raise Unsupported("a column name that is not a plain identifier") from None


def _number(text: str) -> str:
    digits = sum(1 for c in text if c.isdigit())
    if digits > MAX_LITERAL_DIGITS:
        raise Unsupported(f"a number with more than {MAX_LITERAL_DIGITS} digits")
    return text


def _value(node: n.Node) -> str:
    if isinstance(node, n.Column):
        return _name(node)
    if isinstance(node, n.Number):
        return _number(node.text)
    if isinstance(node, n.Neg) and isinstance(node.operand, n.Number):
        return f"(-{_number(node.operand.text)})"
    if isinstance(node, n.String):
        return quote_ansi_string_literal(node.value)
    if isinstance(node, n.Date):
        return f"DATE '{node.text}'"
    if isinstance(node, n.Bool):
        return "TRUE" if node.value else "FALSE"
    raise Unsupported(f"{type(node).__name__} is outside the subset")


def _predicate(node: n.Node) -> str:
    if isinstance(node, n.And):
        return f"({_predicate(node.left)} AND {_predicate(node.right)})"
    if isinstance(node, n.Or):
        return f"({_predicate(node.left)} OR {_predicate(node.right)})"
    if isinstance(node, n.Not):
        return f"NOT ({_predicate(node.operand)})"
    if isinstance(node, n.Compare):
        return f"COALESCE(({_value(node.left)} {node.op} {_value(node.right)}), FALSE)"
    if isinstance(node, n.In):
        if len(node.items) > MAX_IN_ITEMS:
            raise Unsupported(f"an IN list of more than {MAX_IN_ITEMS} values")
        items = ", ".join(_value(item) for item in node.items)
        word = "NOT IN" if node.negated else "IN"
        return f"COALESCE(({_value(node.left)} {word} ({items})), FALSE)"
    if isinstance(node, n.Between):
        word = "NOT BETWEEN" if node.negated else "BETWEEN"
        return (
            f"COALESCE(({_value(node.left)} {word} {_value(node.low)} AND {_value(node.high)}), "
            "FALSE)"
        )
    if isinstance(node, n.IsNull):
        return f"({_value(node.operand)} IS {'NOT ' if node.negated else ''}NULL)"
    if isinstance(node, n.Bool):
        return "TRUE" if node.value else "FALSE"
    if isinstance(node, n.Column):
        return f"COALESCE({_name(node)}, FALSE)"
    if isinstance(node, RegexMatch):
        return f"COALESCE(REGEXP({_name(node.column)}, {quote_ansi_string_literal(node.pattern)}), FALSE)"
    raise Unsupported(f"{type(node).__name__} is outside the subset")


# -- building a rule's predicate from what a contract declares ------------------------------


def or_null(column: str, passes: n.Node) -> n.Node:
    """A value rule judges a value: a NULL passes it (a missing value is ``required``'s)."""
    return n.Or(left=n.IsNull(operand=n.Column(name=column)), right=passes)


def number_node(text: str) -> n.Node:
    if text.startswith("-"):
        return n.Neg(operand=n.Number(text=text[1:]))
    return n.Number(text=text)


def decimal_text(value: Fraction) -> str:
    """An exact decimal text of ``value``, whose denominator holds only 2 and 5."""
    places = 0
    while (value * 10**places).denominator != 1:
        places += 1
    scaled = abs(value.numerator * 10**places // value.denominator)
    digits = str(scaled).rjust(places + 1, "0")
    sign = "-" if value < 0 else ""
    return f"{sign}{digits[:-places]}.{digits[-places:]}" if places else f"{sign}{digits}"


def literal_node(value: Any) -> n.Node:
    if isinstance(value, bool) or value is None:
        raise Unsupported("a value list holds something other than text or a number")
    if isinstance(value, str):
        return n.String(value=value)
    if isinstance(value, int):
        return n.Number(text=str(value))
    if isinstance(value, float) and value == value and abs(value) != float("inf"):
        return n.Number(text=decimal_text(Fraction(repr(value))))
    raise Unsupported("a value list holds something other than text or a number")


def values_in(column: str, values: Sequence[Any]) -> n.Node:
    if not values:
        raise Unsupported("it lists no values")
    return n.In(left=n.Column(name=column), items=tuple(literal_node(value) for value in values))


def regex_match(column: str, pattern: Any) -> n.Node:
    if not isinstance(pattern, str):
        raise Unsupported("its pattern is not text")
    return RegexMatch(column=n.Column(name=column), pattern=pattern)


def all_of(parts: Sequence[n.Node]) -> n.Node:
    result = parts[0]
    for part in parts[1:]:
        result = n.And(left=result, right=part)
    return result


# -- the regular-expression subset ---------------------------------------------------------
#
# Flink's REGEXP is java.util.regex; the engines a contract's rules also run on use RE2 or
# Python's re. The syntax all of them read alike is small (RE2 wiki, "Syntax": no lookaround,
# backreference, possessive quantifier or atomic group), so a pattern is accepted only when
# a whitelist parser reads all of it: literals, `.`, classes of characters and ranges,
# `\d \w \s` and their negations, `^` and `$`, alternation, groups, and greedy or lazy
# repeats. A repeated group that itself holds a repeat is refused: it can take exponential
# time in a backtracking engine, and the job would stop on it.

_CLASS_ESCAPES = frozenset("dDwWsS")
#: How much work a repeat can add: none (an exact count), one optional pass, a bounded number
#: of passes, or any number. A group repeated more than once that holds such a repeat nests
#: them, which is the shape that backtracks without end.
_OPTIONAL, _MANY, _UNBOUNDED = 1, 2, 3


class _Regex:
    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0

    def peek(self) -> str:
        return self.text[self.at] if self.at < len(self.text) else ""

    def fail(self, why: str) -> Unsupported:
        return Unsupported(f"the regular expression has {why}, which is outside the safe subset")

    def alternation(self, depth: int) -> int:
        """Parse ``a|b|c``; the strongest repeat it holds (see :func:`_repeat_class`)."""
        strongest = self.sequence(depth)
        while self.peek() == "|":
            self.at += 1
            strongest = max(strongest, self.sequence(depth))
        return strongest

    def sequence(self, depth: int) -> int:
        strongest = 0
        while self.peek() not in ("", "|", ")"):
            body, anchor = self.atom(depth)
            repeat = self.quantifier(anchor)
            if repeat >= _MANY and body >= _MANY:
                raise self.fail("a repeated group that holds a repeat")
            strongest = max(strongest, body, repeat)
        return strongest

    def atom(self, depth: int) -> tuple[int, bool]:
        """Parse one atom; (the strongest repeat inside it, whether it is an anchor)."""
        char = self.peek()
        if ord(char) < 32 or ord(char) == 127:
            raise self.fail("a control character")
        if char == "(":
            if depth >= _MAX_GROUP_DEPTH:
                raise self.fail(f"groups nested deeper than {_MAX_GROUP_DEPTH}")
            self.at += 1
            if self.peek() == "?":
                if self.text[self.at : self.at + 2] != "?:":
                    raise self.fail("a group option (lookaround, name or flag)")
                self.at += 2
            inside = self.alternation(depth + 1)
            if self.peek() != ")":
                raise self.fail("an unclosed group")
            self.at += 1
            return inside, False
        if char == "[":
            self.char_class()
            return 0, False
        if char == "\\":
            self.escape()
            return 0, False
        if char in "*+?{":
            raise self.fail("a repeat with nothing to repeat")
        if char in "}]":
            raise self.fail(f"an unmatched {char!r}")
        self.at += 1
        return 0, char in "^$"

    def escape(self) -> None:
        """A backslash and the character after it: a class like ``\\d``, or a punctuation
        character taken literally. Any letter or digit after it is another construct."""
        self.at += 1
        char = self.peek()
        if not char:
            raise self.fail("a trailing backslash")
        if char in _CLASS_ESCAPES or not (char.isalnum() and char.isascii()):
            if ord(char) < 32:
                raise self.fail("a control character")
            self.at += 1
            return
        raise self.fail(f"the escape \\{char}")

    def class_unit(self) -> str | None:
        """One member of a class: a literal character, or ``None`` for ``\\d`` and the like."""
        char = self.peek()
        if char == "\\":
            is_class = self.peek_escape_is_class()
            start = self.at
            self.escape()
            return None if is_class else self.text[start + 1]
        if ord(char) < 32 or ord(char) == 127:
            raise self.fail("a control character")
        self.at += 1
        return char

    def char_class(self) -> None:
        self.at += 1  # [
        if self.peek() == "^":
            self.at += 1
        members = 0
        while True:
            char = self.peek()
            if not char:
                raise self.fail("an unclosed character class")
            if char == "]" and members:
                self.at += 1
                return
            if char in "[]" or self.text[self.at : self.at + 2] == "&&":
                raise self.fail("a nested class, an intersection or a leading ']'")
            low = self.class_unit()
            members += 1
            if self.peek() == "-" and self.text[self.at + 1 : self.at + 2] not in ("]", ""):
                self.at += 1
                if self.peek() in ("[", "]"):
                    raise self.fail("a range that ends at a bracket")
                high = self.class_unit()
                if low is None or high is None:
                    raise self.fail("a range that starts or ends at a class such as \\d")
                if low > high:
                    raise self.fail("a range that runs backwards")

    def peek_escape_is_class(self) -> bool:
        return self.text[self.at + 1 : self.at + 2] in _CLASS_ESCAPES

    def quantifier(self, anchor: bool) -> int:
        """Parse a repeat after an atom, if there is one; its class (0 when there is none)."""
        char = self.peek()
        if char not in ("*", "+", "?", "{"):
            return 0
        if anchor:
            raise self.fail("a repeat after an anchor")
        if char == "{":
            end = self.text.find("}", self.at)
            body = self.text[self.at + 1 : end] if end > 0 else ""
            low, comma, high = body.partition(",")
            if (
                not low.isascii()
                or not low.isdigit()
                or (comma and high and not (high.isascii() and high.isdigit()))
            ):
                raise self.fail("a malformed {n,m} repeat")
            if int(low) > _MAX_REPEAT or (high and int(high) > _MAX_REPEAT):
                raise self.fail(f"a repeat count above {_MAX_REPEAT}")
            if high and int(low) > int(high):
                raise self.fail("a {n,m} repeat with n above m")
            self.at = end + 1
            if not comma:
                repeat = 0  # an exact count is the atom written out
            elif not high:
                repeat = _UNBOUNDED
            else:
                repeat = _OPTIONAL if int(high) <= 1 else _MANY
        else:
            self.at += 1
            repeat = _OPTIONAL if char == "?" else _UNBOUNDED
        if self.peek() == "?":  # lazy
            self.at += 1
        elif self.peek() == "+":
            raise self.fail("a possessive repeat")
        if self.peek() in ("*", "+", "?", "{"):
            raise self.fail("a repeat of a repeat")
        return repeat


def check_regex(pattern: str) -> None:
    """Raise :class:`Unsupported` unless ``pattern`` is wholly in the safe subset."""
    if not isinstance(pattern, str) or not pattern:
        raise Unsupported("the regular expression is empty")
    if len(pattern) > MAX_PATTERN_CHARS:
        raise Unsupported(f"the regular expression is longer than {MAX_PATTERN_CHARS} characters")
    parser = _Regex(pattern)
    parser.alternation(0)
    if parser.peek():
        raise parser.fail("an unmatched ')'")
