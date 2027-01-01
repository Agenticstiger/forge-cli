# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Where a node of a YAML text stands, and how a scalar is written, by PyYAML's compose marks.

Shared by the two commands that splice a contract's text and keep every other byte:
``fluid split`` (:mod:`fluid_build.cli._split_text`) and ``fluid contract upgrade``
(:mod:`fluid_build.cli._upgrade_text`).
"""

from __future__ import annotations

import re
from typing import Any, Optional, Sequence, Tuple

import yaml

__all__ = [
    "HEADER_COMMENT",
    "SpliceRefused",
    "before_line_break",
    "content_end",
    "double_quoted",
    "find_node",
    "header_comment",
    "yaml_string",
]

#: The comment on a block scalar's header line, the blanks before it included:
#: a ``#`` that follows a blank, so a ``#`` inside a tag is not one. A match
#: starts only where a run of blanks starts: tried from every blank of a long
#: run (a line of blanks with no ``#``), the search took time quadratic in it.
HEADER_COMMENT = re.compile(r"(?<![ \t])[ \t]+#.*$")

#: A line width no scalar reaches: the dumper breaks none over two lines.
_ONE_LINE = 2**31 - 1


class SpliceRefused(Exception):
    """The text cannot be spliced safely; the caller splits the parsed contract instead."""


def find_node(tree: Any, path: Sequence[Any]) -> Tuple[Any, Optional[Any]]:
    """The node at ``path`` and, for a mapping value, its key node."""
    node, key = tree, None
    for part in path:
        if isinstance(node, yaml.MappingNode):
            matches = [(k, v) for k, v in node.value if isinstance(k, yaml.ScalarNode)]
            # The last of duplicate keys is the one the parsed contract kept.
            found = [(k, v) for k, v in matches if k.value == str(part)]
            if not found:
                raise SpliceRefused(f"{part!r} is not where the parsed contract has it")
            key, node = found[-1]
        elif isinstance(node, yaml.SequenceNode) and isinstance(part, int):
            if part >= len(node.value):
                raise SpliceRefused(f"item {part} is not where the parsed contract has it")
            key, node = None, node.value[part]
        else:
            raise SpliceRefused(f"{part!r} is not where the parsed contract has it")
    return node, key


def header_comment(text: str, node: Any) -> str:
    """The comment on a block scalar's header line, as written; ``""`` for none.

    The ref that replaces the scalar keeps it: a text file cannot hold it.
    """
    if not (isinstance(node, yaml.ScalarNode) and node.style in ("|", ">")):
        return ""
    start = node.start_mark.index
    newline = text.find("\n", start)
    header = text[start : len(text) if newline < 0 else newline].rstrip("\r")
    found = HEADER_COMMENT.search(header)
    return found.group(0) if found else ""


def content_end(text: str, node: Any) -> int:
    """Just past the last character of ``node``'s own content."""
    if isinstance(node, yaml.ScalarNode):
        end = node.end_mark.index
        if node.style in ("|", ">"):
            if node.value.endswith("\n\n"):
                # Keep chomping (|+, >+): the blank lines after the text are
                # in its value and in its span; the line break that ends the
                # last of them ends the line of whatever replaces the scalar.
                return before_line_break(text, end)
            # A block scalar's end mark runs over the blank lines after it. Its own last
            # line can end in blanks, or hold nothing else: those are in its value.
            start = node.start_mark.index
            last = node.value.rstrip("\n").rsplit("\n", 1)[-1]
            lines = text[start:end].split("\n")
            while len(lines) > 1 and not lines[-1].strip():
                if last and not last.strip() and lines[-1].rstrip("\r").endswith(last):
                    break
                lines.pop()
            end = start + len("\n".join(lines))
            end -= text.endswith("\r", start, end)
        return end
    if node.flow_style:
        return node.end_mark.index
    if isinstance(node, yaml.MappingNode):
        children = [part for pair in node.value for part in pair]
    else:
        children = list(node.value)
    if not children:
        return node.end_mark.index
    return max(content_end(text, child) for child in children)


def before_line_break(text: str, end: int) -> int:
    """``end``, moved back over the line break just before it (``\\n`` or ``\\r\\n``)."""
    if text.endswith("\r\n", 0, end):
        return end - 2
    if text.endswith("\n", 0, end):
        return end - 1
    return end


def yaml_string(value: str) -> str:
    """``value`` as a YAML scalar: plain when it is safe, quoted otherwise."""
    if value and all(c.isalnum() or c in "._/-" for c in value):
        return value
    return double_quoted(value)


def double_quoted(value: str) -> str:
    """``value`` as a double-quoted YAML scalar, on one line however long it is.

    A value that is all printable keeps its letters that are not ASCII
    (``é``), as the contract had them. One that holds anything else is escaped
    whole, as the single-quoted rule has it: PyYAML would write a bidi control
    (U+202E), a zero-width or soft hyphen, a private-use or unassigned code
    point as it is, and the line would show other text than it holds (Trojan
    Source). NEL, LS and PS are escaped either way, so the value reads back
    exactly.
    """
    return yaml.safe_dump(
        value, default_style='"', width=_ONE_LINE, allow_unicode=value.isprintable()
    ).strip()
