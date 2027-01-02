# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The new text of one file of a contract for ``fluid contract upgrade``: each part that moves
stands where its extension is, and every other byte is kept.

A part moves as whole lines, with the comments that belong to it, and is indented anew. The
result is read back and compared with what the file has to say, so the splicing decides
nothing. It is tried in three ways, the first that says the right thing is taken:

1. the lines are moved (a flow collection that holds a part is written as a block first);
2. each object that takes an extension is written anew;
3. the whole file is written anew.

:func:`comments_of` counts the comments of a text, so what is lost can be said whichever way
was taken.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Iterator, List, Optional, Sequence, Set, Tuple

import yaml

from fluid_build._forge_extensions import Move, pointer
from fluid_build.cli._yaml_text import (
    HEADER_COMMENT,
    SpliceRefused,
    content_end,
    find_node,
    yaml_string,
)
from fluid_build.util.safe_yaml import compose_yaml_safe, load_yaml_safe

__all__ = ["WHOLE_FILE", "comments_of", "differences", "same", "upgrade_yaml", "value_at"]

Path = Tuple[Any, ...]

#: What :func:`upgrade_yaml` names when it wrote the file anew.
WHOLE_FILE = "the whole file"

#: A value written as an alias, after its key.
_ALIAS = re.compile(r"^:[ \t]*\*[^ \t,\[\]{}]+")

#: Ends a line for YAML and not for the line arithmetic here.
_OTHER_BREAKS = ("\x85", "\u2028", "\u2029")

_NOTHING = object()


def same(left: Any, right: Any) -> bool:
    """Whether two documents say the same. Unlike ``==``, ``1``, ``1.0`` and ``True`` differ."""
    return first_difference(left, right) is None


def first_difference(left: Any, right: Any) -> Optional[Path]:
    """The first place where two documents differ; ``None`` when they do not."""
    return next(differences(left, right), None)


def _both_nan(left: Any, right: Any) -> bool:
    """Whether both are NaN. NaN equals nothing, not even itself, and two of them say the
    same."""
    if not (isinstance(left, float) and isinstance(right, float)):
        return False
    return math.isnan(left) and math.isnan(right)


def differences(left: Any, right: Any, path: Path = ()) -> Iterator[Path]:
    """Each place where two documents differ: the value, or the member or entry that only one
    of them has."""
    if isinstance(left, dict) and isinstance(right, dict):
        for key in (*left, *(key for key in right if key not in left)):
            if key not in left or key not in right:
                yield (*path, key)
            else:
                yield from differences(left[key], right[key], (*path, key))
        # ``{1: x}`` and ``{True: x}`` have equal keys.
        if left.keys() == right.keys() and sorted(map(repr, left)) != sorted(map(repr, right)):
            yield path
    elif isinstance(left, list) and isinstance(right, list):
        for index, (one, other) in enumerate(zip(left, right, strict=False)):
            yield from differences(one, other, (*path, index))
        if len(left) != len(right):
            yield (*path, min(len(left), len(right)))
    elif type(left) is not type(right) or not (left == right or _both_nan(left, right)):
        yield path


def value_at(document: Any, path: Path) -> Any:
    """What stands at ``path``, or :data:`_NOTHING`."""
    for step in path:
        try:
            document = document[step]
        except (KeyError, IndexError, TypeError):
            return _NOTHING
    return document


def comments_of(text: str) -> List[str]:
    """Each comment of a YAML text, in order."""
    spans: List[Tuple[int, int]] = []
    for token in yaml.scan(text):
        if not isinstance(token, yaml.ScalarToken):
            continue
        start, end = token.start_mark.index, token.end_mark.index
        if token.style in ("|", ">"):
            # The comment on its header line is a comment; what follows is text.
            newline = text.find("\n", start)
            start = end if newline < 0 else newline
        spans.append((start, end))
    found: List[str] = []
    position, spans_left = 0, iter(spans)
    span = next(spans_left, None)
    while True:
        position = text.find("#", position)
        if position < 0:
            return found
        while span is not None and span[1] <= position:
            span = next(spans_left, None)
        if span is not None and span[0] <= position:
            position = span[1]
        elif position and text[position - 1] not in " \t\r\n\ufeff":
            position += 1
        else:
            newline = text.find("\n", position)
            end = len(text) if newline < 0 else newline
            found.append(text[position:end].rstrip())
            position = end


def upgrade_yaml(text: str, old: Any, new: Any, moves: Sequence[Move]) -> Tuple[str, List[str]]:
    """``(new_text, anew)``: ``text``, which reads as ``old``, changed so that it reads as
    ``new``; ``anew`` names the parts that were written anew rather than moved.

    Raises:
        SpliceRefused: no way of writing gives ``new``.
    """
    mark = "\ufeff" if text.startswith("\ufeff") else ""
    body = text[len(mark) :]
    for write in (_moved, _owners_anew):
        try:
            written, anew = write(body, old, new, moves)
        except (SpliceRefused, yaml.YAMLError, IndexError, KeyError, ValueError):
            continue
        if _reads_as(written, new):
            return mark + written, anew
    written = _in_the_files_own_way(_dumped(new, flow=False), body)
    if not _reads_as(written, new):
        raise SpliceRefused("the file cannot be written so that it says the same")
    return mark + written, [WHOLE_FILE]


def _reads_as(text: str, document: Any) -> bool:
    try:
        read = load_yaml_safe(text.replace("\r\n", "\n"), unique_keys=True)
    except Exception:  # noqa: BLE001 - a text that does not read is not the right one
        return False
    return same(read, document)


def _newline(text: str) -> str:
    return "\r\n" if "\r\n" in text else "\n"


def _in_the_files_own_way(written: str, original: str) -> str:
    """``written``, which ends its lines with ``\\n``, with the line ends of ``original`` and,
    as it had, a final one or none."""
    written = written.rstrip("\n") if not original.endswith("\n") else written
    return written.replace("\n", _newline(original))


def _dumped(value: Any, *, flow: bool) -> str:
    from fluid_build.cli.forge_contract_fragments import _exact_dumper

    return yaml.dump(  # noqa: S506 - the dumper writes plain data
        value,
        Dumper=_exact_dumper(),
        default_flow_style=flow,
        sort_keys=False,
        allow_unicode=True,
        width=float("inf"),
    )


# ── writing a node anew ──────────────────────────────────────────────────────


def _chain(tree: Any, path: Path) -> List[Tuple[Any, Any, Path]]:
    """``(node, its key, its path)`` from the root to ``path``."""
    return [(*find_node(tree, path[:end]), path[:end]) for end in range(len(path) + 1)]


def _anew(text: str, tree: Any, path: Path, value: Any) -> Tuple[int, int, str]:
    """The edit that writes ``value`` in place of the node at ``path``: flow inside a flow
    collection, a block everywhere else."""
    chain = _chain(tree, path)
    node, key, _ = chain[-1]
    start, end = node.start_mark.index, content_end(text, node)
    if any(above.flow_style for above, _key, _path in chain[:-1]):
        return start, end, _dumped(value, flow=True).strip()
    dumped = _dumped(value, flow=False).rstrip("\n")
    column = node.start_mark.column
    prefix = ""
    if key is not None and node.start_mark.line == key.start_mark.line:
        # "key: {..}": a block goes on the lines below the key.
        column = key.start_mark.column + 2
        while start and text[start - 1] in " \t":
            start -= 1
        prefix = _newline(text) + " " * column
    written = prefix + dumped.replace("\n", _newline(text) + " " * column)
    return start, end, written


def _edited(text: str, edits: Sequence[Tuple[int, int, str]]) -> str:
    for start, end, replacement in sorted(edits, reverse=True):
        text = text[:start] + replacement + text[end:]
    return text


def _version_edits(text: str, tree: Any, old: Any, new: Any) -> List[Tuple[int, int, str]]:
    """The edits of the two members of the root that an upgrade sets."""
    if not isinstance(new, dict):
        return []
    old = old if isinstance(old, dict) else {}  # an overlay that holds comments alone
    edits: List[Tuple[int, int, str]] = []
    if new.get("fluidVersion") != old.get("fluidVersion"):
        node, _key = find_node(tree, ("fluidVersion",))
        quote = node.style if node.style in ("'", '"') else ""
        written = f"{quote}{new['fluidVersion']}{quote}"
        edits.append((node.start_mark.index, node.end_mark.index, written))
    if new.get("requiredExtensions") != old.get("requiredExtensions"):
        edits.append(_list_edit(text, tree, old, new["requiredExtensions"]))
    return edits


def _list_edit(text: str, tree: Any, old: Any, listed: List[str]) -> Tuple[int, int, str]:
    """The edit that makes ``requiredExtensions`` of the root say ``listed``: the names that a
    list lacks are put at its end; a list that is new stands below ``fluidVersion``, or at the
    end of a file that has none, such as an overlay."""
    newline = _newline(text)
    if "requiredExtensions" in old:
        node, _key = find_node(tree, ("requiredExtensions",))
        there = old["requiredExtensions"]
        if not isinstance(there, list) or not there or listed[: len(there)] != there:
            raise SpliceRefused("the list of requiredExtensions changes")
        added = [yaml_string(name) for name in listed[len(there) :]]
        if node.flow_style:
            at = node.end_mark.index - 1  # before "]"
            return at, at, "".join(f", {name}" for name in added)
        dash = " " * node.start_mark.column
        lines = "".join(f"{dash}- {name}{newline}" for name in added)
        last = text.find("\n", content_end(text, node))
        if last < 0:
            return len(text), len(text), newline + lines.rstrip("\r\n")
        return last + 1, last + 1, lines
    if "fluidVersion" in old:
        _node, key = find_node(tree, ("fluidVersion",))
        column, at = key.start_mark.column, text.find("\n", key.end_mark.index)
        at = len(text) if at < 0 else at + 1
    else:
        if tree is not None and tree.flow_style:
            raise SpliceRefused("the file is written as one flow collection")
        column = tree.value[0][0].start_mark.column if tree is not None else 0
        at = len(text)
    written = ["requiredExtensions:"] + [f"- {yaml_string(name)}" for name in listed]
    block = "".join(f"{' ' * column}{line}{newline}" for line in written)
    if at == len(text) and text and not text.endswith("\n"):
        block = newline + block.rstrip("\r\n")
    return at, at, block


def _owners_anew(text: str, old: Any, new: Any, moves: Sequence[Move]) -> Tuple[str, List[str]]:
    """Each object that takes an extension written anew; the rest of the text is kept."""
    tree = compose_yaml_safe(text)
    owners = sorted({move.owner for move in moves}, key=len)
    # One owner inside another is written with it.
    outer = [o for o in owners if not any(o[:end] in owners for end in range(len(o)))]
    edits = [_anew(text, tree, owner, value_at(new, owner)) for owner in outer]
    if () not in outer:
        edits += _version_edits(text, tree, old, new)
    return _edited(text, edits), [pointer(owner) or WHOLE_FILE for owner in outer]


# ── moving lines ─────────────────────────────────────────────────────────────


def _blockified(text: str, old: Any, moves: Sequence[Move]) -> Tuple[str, List[str]]:
    """``text`` with no flow collection on the way to a part or to its extension."""
    tree = compose_yaml_safe(text)
    found: Set[Path] = set()
    for move in moves:
        for way in (move.source[:-1], (*move.owner, "extensions")):
            if value_at(old, way) is _NOTHING:
                way = way[:-1]
            flow = [path for node, _key, path in _chain(tree, way) if _is_flow(node)]
            if flow:
                found.add(flow[0])
    if () in found:
        raise SpliceRefused("the contract is written as one flow collection")
    outer = sorted(
        (p for p in found if not any(p[:end] in found for end in range(len(p)))),
        key=pointer,
    )
    edits = [_anew(text, tree, path, value_at(old, path)) for path in outer]
    return _edited(text, edits), [pointer(path) for path in outer]


def _is_flow(node: Any) -> bool:
    return isinstance(node, (yaml.MappingNode, yaml.SequenceNode)) and bool(node.flow_style)


def _moved(text: str, old: Any, new: Any, moves: Sequence[Move]) -> Tuple[str, List[str]]:
    if "\r" in text.replace("\r\n", "") or any(c in text for c in _OTHER_BREAKS):
        raise SpliceRefused("the contract ends lines with a bare CR, NEL, LS or PS")
    text, anew = _blockified(text, old, moves)
    return _Lines(text, old, new, moves).moved(), anew


def _bare(line: str) -> str:
    return line.rstrip("\r\n")


def _width(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _is_comment(line: str) -> bool:
    return line.lstrip().startswith("#")


@dataclass
class _Part:
    """The lines of one part that moves."""

    first: int
    #: Just past the last line.
    end: int
    #: The column of its key or of its dash.
    column: int
    #: The node of its key; ``None`` for an item of a list.
    key: Optional[Any]
    #: The column of the key of the list that holds an item.
    list_column: int
    #: Whether it is the first member of an item of a list: its line holds the dash.
    after_dash: bool


class _Lines:
    """The text of one file as lines, and what an upgrade cuts out of them and puts in."""

    def __init__(self, text: str, old: Any, new: Any, moves: Sequence[Move]) -> None:
        self.text, self.old, self.new, self.moves = text, old, new, moves
        self.newline = _newline(text)
        self.lines = [line + "\n" for line in text.split("\n")]
        self.lines[-1] = self.lines[-1][:-1]
        if not self.lines[-1]:
            self.lines.pop()
        self.tree = compose_yaml_safe(text)
        self.cut: Set[int] = set()
        self.replaced: Dict[int, str] = {}
        #: Before which line what is put in, with the order among those of one line.
        self.put: Dict[int, List[Tuple[Tuple[int, int], List[str]]]] = {}
        self.step = self._step()

    def _step(self) -> int:
        """How far the file indents a mapping below its key."""
        pending = [self.tree]
        while pending:
            node = pending.pop(0)
            if isinstance(node, yaml.SequenceNode):
                pending.extend(node.value)
            elif isinstance(node, yaml.MappingNode):
                for key, value in node.value:
                    if isinstance(value, yaml.MappingNode) and not value.flow_style:
                        step = value.start_mark.column - key.start_mark.column
                        if step > 0:
                            return int(step)
                    pending.append(value)
        return 2

    def moved(self) -> str:
        parts = {move: self._part(move.source) for move in self.moves}
        # Comments between two parts that follow each other belong to the first.
        before: Optional[_Part] = None
        for part in sorted(parts.values(), key=lambda p: p.first):
            while before and part.first < before.end and _is_comment(self.lines[part.first]):
                part.first += 1
            before = part
        held = [line for part in parts.values() for line in range(part.first, part.end)]
        if len(held) != len(set(held)):
            raise SpliceRefused("two parts stand on the same lines")
        carried = self._empty_holders(set(held))
        owners: Dict[Path, List[Move]] = {}
        for move in self.moves:
            owners.setdefault(move.owner, []).append(move)
        # Where each extension goes is found before anything is cut.
        for owner, moves in owners.items():
            self._put_extensions(owner, moves, parts, carried)
        for move, part in parts.items():
            self.cut.update(range(part.first, part.end))
            # A value may move and leave another one: ``kind: other`` of a data profile.
            stays = value_at(self.new, move.source) if part.key is not None else _NOTHING
            line = ""
            if stays is not _NOTHING:
                line = _dumped({move.source[-1]: stays}, flow=False).rstrip("\n")
            if part.after_dash:
                line = f"{' ' * (part.column - 2)}- {line}".rstrip()
            elif line:
                line = " " * part.column + line
            if line:
                self.put.setdefault(part.first, []).append(((1, 0), [line + self.newline]))
        return self._assembled()

    def _assembled(self) -> str:
        out: List[str] = []
        for number in range(len(self.lines) + 1):
            for _order, chunk in sorted(self.put.get(number, []), key=lambda item: item[0]):
                out.extend(chunk)
            if number < len(self.lines) and number not in self.cut:
                out.append(self.replaced.get(number, self.lines[number]))
        out = [
            line if line.endswith("\n") or number == len(out) - 1 else line + self.newline
            for number, line in enumerate(out)
        ]
        written = "".join(out)
        tree = compose_yaml_safe(written)
        edits = _version_edits(written, tree, self.old, self.new)
        written = _edited(written, edits)
        if not self.text.endswith("\n"):
            written = written.rstrip("\r\n")
        return written

    # ── where a part is ──

    def _part(self, path: Path) -> _Part:
        chain = _chain(self.tree, path)
        node, key, _ = chain[-1]
        parent, parent_key, _ = chain[-2]
        if any(above.flow_style for above, _key, _path in chain[:-1]):
            raise SpliceRefused("a part stands in a flow collection")
        list_column, after_dash = 0, False
        if key is None:
            column = parent.start_mark.column
            start = self._dash_line(node.start_mark.line, column)
            list_column = parent_key.start_mark.column
        else:
            column, start = key.start_mark.column, key.start_mark.line
            before = self.lines[start][:column]
            if before.strip():
                if before.strip() != "-" or not before.endswith("- "):
                    raise SpliceRefused("a part does not start its line")
                after_dash = True
        # An alias is the node of its anchor, which stands elsewhere: "key: *name" is one line.
        if key is not None and node.start_mark.index < key.start_mark.index:
            last = start
        else:
            last = self._last_line(node)
        if last < start:
            raise SpliceRefused("an item of a list is an alias")
        first = start if after_dash else self._comments_above(start, column)
        end = last + 1
        while end < len(self.lines) and _is_comment(self.lines[end]):
            if _width(self.lines[end]) <= column:
                break
            end += 1
        return _Part(first, end, column, key, list_column, after_dash)

    def _dash_line(self, line: int, column: int) -> int:
        while line >= 0:
            text = self.lines[line]
            if text[column : column + 1] == "-" and not text[:column].strip():
                return line
            line -= 1
        raise SpliceRefused("an item of a list has no dash of its own")

    def _last_line(self, node: Any) -> int:
        """The line of the last character of ``node``'s content, which nothing may follow."""
        end = content_end(self.text, node)
        line = self.text.count("\n", 0, max(end - 1, 0))
        newline = self.text.find("\n", end - 1)
        rest = self.text[end : len(self.text) if newline < 0 else newline].strip()
        rest = _ALIAS.sub("", rest).strip()  # the value of the last member
        if rest and not rest.startswith("#"):
            raise SpliceRefused("something follows a part on its line")
        return line

    def _comments_above(self, start: int, column: int) -> int:
        """The first line of the comments right above line ``start`` that belong to it."""
        first = start
        while first and _is_comment(self.lines[first - 1]):
            if _width(self.lines[first - 1]) < column:
                break
            first -= 1
        before = first
        while before and (
            not self.lines[before - 1].strip() or _is_comment(self.lines[before - 1])
        ):
            before -= 1
        # Indented further than the part and after a value, they end that value; after
        # the "key:" that holds the part they are about the part.
        if before and _width(self.lines[before - 1]) >= column:
            previous = HEADER_COMMENT.sub("", _bare(self.lines[before - 1])).rstrip()
            if not previous.endswith(":"):
                while first < start and _width(self.lines[first]) > column:
                    first += 1
        return first

    # ── what a part leaves behind ──

    def _empty_holders(self, moved: Set[int]) -> Dict[Path, List[str]]:
        """Cut each object or list that holds nothing once its parts are gone, as the new
        document has it, and return its comments by its path."""
        holders: Set[Path] = set()
        for move in self.moves:
            holders.update(
                move.source[:end] for end in range(len(move.owner) + 1, len(move.source))
            )
        carried: Dict[Path, List[str]] = {}
        done: Set[int] = set()
        for path in sorted(holders, key=len, reverse=True):
            after = value_at(self.new, path)
            node, key = find_node(self.tree, path)
            if after is _NOTHING:
                if key is None:
                    raise SpliceRefused("an item of a list empties")
                column, line_of_key = key.start_mark.column, key.start_mark.line
                before = self.lines[line_of_key][:column]
                # "- iceberg:": the first member of an item of a list, whose dash stays.
                after_dash = before.strip() == "-" and before.endswith("- ")
                if before.strip() and not after_dash:
                    raise SpliceRefused("what empties does not start its line")
                if after_dash:
                    first = line_of_key
                    dash = [" " * (column - 2) + "-" + self.newline]
                    self.put.setdefault(line_of_key, []).append(((1, 0), dash))
                else:
                    first = self._comments_above(line_of_key, column)
                found = carried.setdefault(path, [])
                for number in range(first, self._last_line(node) + 1):
                    if number in moved or number in done:
                        continue
                    line = _bare(self.lines[number])
                    if not line.strip():
                        continue
                    if number == key.start_mark.line:
                        comment = HEADER_COMMENT.search(line, key.end_mark.column)
                        rest = line[key.end_mark.column : comment.start() if comment else None]
                        if rest.strip() != ":":
                            raise SpliceRefused("what empties holds something that stays")
                        if comment:
                            found.append(comment.group(0).lstrip())
                    elif _is_comment(line):
                        found.append(line.lstrip())
                    elif not (line.strip().endswith(":") or line.strip() == "-"):
                        raise SpliceRefused("what empties holds something that stays")
                    done.add(number)
                    self.cut.add(number)
            elif isinstance(after, dict) and not after and value_at(self.old, path):
                if key is None:
                    raise SpliceRefused("an item of a list empties")
                # "contract:" with nothing below would be null; an overlay may keep it.
                number = key.start_mark.line
                line, column = self.lines[number], key.end_mark.column
                colon = line.index(":", column) + 1
                self.replaced[number] = line[:colon] + " {}" + line[colon:]
        return carried

    # ── the extension ──

    def _put_extensions(
        self,
        owner: Path,
        moves: Sequence[Move],
        parts: Dict[Move, _Part],
        carried: Dict[Path, List[str]],
    ) -> None:
        node, _key = find_node(self.tree, owner)
        column = node.start_mark.column
        if not isinstance(node, yaml.MappingNode) or node.flow_style:
            raise SpliceRefused("what takes the extension is no block mapping")
        if self.text[node.start_mark.index : node.start_mark.index + 1] in ("&", "!"):
            raise SpliceRefused("what takes the extension has an anchor or a tag")
        block: List[str] = []
        held = value_at(self.old, (*owner, "extensions"))
        if held is _NOTHING:
            block.append(self._line(column, "extensions:"))
            names = column + self.step
        else:
            existing, _key = find_node(self.tree, (*owner, "extensions"))
            if not isinstance(held, dict) or not held or existing.flow_style:
                raise SpliceRefused("the extensions there are no block mapping")
            names = existing.start_mark.column
        extensions = value_at(self.new, (*owner, "extensions"))
        for name in dict.fromkeys(move.target[1] for move in moves):
            block.append(self._line(names, f"{yaml_string(name)}:"))
            for member, value in extensions[name].items():
                ours = [m for m in moves if m.target[1:3] == (name, member)]
                if ours:
                    block += self._member(ours, parts, carried, names + self.step, member)
                else:  # the places of the entries in their list
                    flowed = _dumped(value, flow=True).strip()
                    block.append(self._line(names + self.step, f"{yaml_string(member)}: {flowed}"))
        end = self._last_line(node) + 1
        while end < len(self.lines) and _is_comment(self.lines[end]):
            if _width(self.lines[end]) <= column:
                break
            end += 1
        self.put.setdefault(end, []).append(((0, -column), block))

    def _line(self, column: int, content: str) -> str:
        return " " * column + content + self.newline

    def _member(
        self,
        moves: Sequence[Move],
        parts: Dict[Move, _Part],
        carried: Dict[Path, List[str]],
        column: int,
        member: str,
    ) -> List[str]:
        """One member of an extension: the lines of what moves into it."""
        block: List[str] = []
        # The comments of what emptied go above the first part that stood in it.
        above: List[str] = []
        for move in moves:
            for end in range(len(move.owner) + 1, len(move.source)):
                above += carried.pop(move.source[:end], [])
        block += [self._line(column, comment) for comment in above]
        single = len(moves[0].target) == 3
        if not single:
            block.append(self._line(column, f"{yaml_string(member)}:"))
        for move in moves:
            part = parts[move]
            if single:  # ``maintenance`` is ``icebergMaintenance`` in its extension
                other = part.key is not None and move.source[-1] != member
                block += self._shifted(part, column, yaml_string(member) if other else None)
            elif part.key is None:  # an item of a list
                offset = max(part.column - part.list_column, 0)
                block += self._shifted(part, column + offset, None)
            else:  # kept by the name of its entry
                key = yaml_string(str(move.target[3]))
                if not same(yaml.safe_load(key), move.target[3]):
                    key = _dumped({move.target[3]: 0}, flow=False).rsplit(":", 1)[0]
                block += self._shifted(part, column + self.step, key)
        return block

    def _shifted(self, part: _Part, column: int, rename: Optional[str]) -> List[str]:
        """The lines of ``part``, indented to ``column``, under the key ``rename``."""
        lines = self.lines[part.first : part.end]
        if part.key is not None:
            at = part.key.start_mark.line - part.first
            line = lines[at]
            end = part.key.end_mark.column
            name = rename if rename is not None else line[part.column : end]
            lines[at] = " " * part.column + name + line[end:]
        delta = column - part.column
        out = []
        for line in lines:
            if not line.endswith("\n"):
                line += self.newline
            if delta > 0 and _bare(line):
                line = " " * delta + line
            elif delta < 0:
                line = line[min(-delta, _width(line)) :]
            out.append(line)
        return out
