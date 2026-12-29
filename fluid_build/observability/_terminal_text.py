# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Text with terminal control sequences, read the ways a person sees it, for the redactors.

A control sequence next to a secret hides it from a pattern that a person still reads: the
final ``m`` of a colour (``\\x1b[31mPASSWORD=``) is glued to the key, so ``\\b`` fails; an
8-bit CSI (``\\x9b31m``) does the same; a key split by a sequence (``pass\\x1b[0mword=``) is no
key to a pattern. A terminal shows each as the plain key and its value.

So a redactor reads the text four ways: as written (the raw text, where a control character
still separates two words), as a terminal shows it (every sequence acted on, the byte after a
lone ``ESC`` included), as a viewer shows it that drops only what it knows (the byte after
a lone ``ESC`` read as text: ``\\x1bPASSWORD`` is ``PASSWORD`` there and ``ASSWORD`` on a
terminal), and as strip-ansi shows it (ansi-regex's own pattern, which eats that byte but
opens no string: ``\\x1bPpassword=`` is ``password=`` there). :func:`redact_through_readings` masks, in the text as written, every secret any
reading shows. Only the secret's characters are replaced: a sequence between two of them
stays (a value split by one comes out as two placeholders around it), so the text changes
only where a secret was. Where a pass's output fits the text more than one way (a kept
separator that also occurs inside a masked value), every character some fit masks is
masked: such a separator can go too, a secret never stays.

Borrowed:

- the sequence shapes and the order they are tried in, from ansi-regex 6.6.0 (MIT,
  https://github.com/chalk/ansi-regex): a CSI is ``ESC [`` or ``\\x9b``, parameter bytes, then
  intermediate bytes, then a final byte; a string's payload stops at BEL, CAN, SUB, ESC and
  every C1 control, so an unterminated one cannot swallow the sequences after it. Its
  two-byte escape (``ESC`` then a letter) eats the ``P`` of ``\\x1bPASSWORD``; the viewer
  reading here is what keeps that letter.
- what a terminal does, from the DEC parser vte 0.15.0 implements (Apache-2.0 or MIT,
  https://github.com/alacritty/vte, after https://vt100.net/emu/dec_ansi_parser): ``ESC``
  then a byte from 0x30 to 0x7E is one escape, ``ESC`` then 0x20-0x2F bytes and a final is
  another, a C0 control inside a CSI is run and does not end it, and a CSI with a misplaced
  byte is ignored up to its final byte.
- matching on a reading and masking the original through a per-character map back, as
  gitleaks' decoded segments (MIT, detect/codec/segment.go) and the alignments of Hugging Face
  tokenizers' ``NormalizedString`` (Apache-2.0) do.

Stdlib only, and imported only for a text that holds ESC, a C1 control or a character that
renders as nothing, or whose two readings by name are joined (:func:`mask_what_either_masks`), so the ``fluid --help`` path does not load it.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from collections.abc import Callable, Iterable
from typing import NamedTuple

from fluid_build.observability.secret_redactor import INVISIBLE_CHARS

# Every control character a sequence below does not take, ``ESC`` on its own included, except
# the ones that are whitespace to a pattern too (tab, line feed, vertical tab, form feed,
# carriage return). A text is read here only when it holds ESC or a C1 control
# (``secret_redactor._holds_terminal_sequence``); its lone controls then go too.
LONE_CONTROL_CLASS = r"[\x00-\x08\x0e-\x1f\x7f-\x9f]"
# The characters that render as nothing (Unicode format characters and the other
# default-ignorable code points, ``secret_redactor.INVISIBLE_CHARS``): every reading drops them,
# as a viewer, a terminal and strip-ansi show ``pass<U+200B>word=`` as ``password=``.
INVISIBLE_CLASS = "[" + INVISIBLE_CHARS + "]"
# The ST that ends a control string: ``ESC \`` or ``\x9c``.
_ST = r"(?:\x1b\\|\x9c)"

# The terminal, after vte. A CSI is ``ESC [`` or ``\x9b``, its parameter and intermediate bytes
# in any order (a byte out of place makes a terminal ignore the sequence up to its final byte),
# the C0 controls a terminal runs inside it (all but CAN, SUB and ESC, which end it) and DEL,
# which it ignores, then the final byte; without one it ends where those bytes end. A string
# (OSC, DCS, SOS, PM, APC, by a 7-bit or a C1 introducer) ends at BEL or ST, and stops short of
# CAN, SUB, ESC, a C1 control and a line end: a terminal would read on, but ending early only
# shows this reading more text. ``ESC``, intermediate bytes and a final byte (``ESC ( B``), and
# ``ESC`` with one final byte (``ESC c``, ``ESC P`` with no string after it), are escapes.
_TERMINAL_RE = re.compile(
    "|".join(
        (
            r"(?P<csi>(?:\x1b\[|\x9b)[\x00-\x17\x19\x1c-\x3f\x7f]*[\x40-\x7e]?)",
            r"(?:\x1b[\]^_PX]|[\x90\x98\x9d\x9e\x9f])[^\x07\x18\x1a\x1b\x80-\x9f\n\r]*"
            rf"(?:\x07|{_ST})?",
            r"\x1b(?:[\x20-\x2f]+[\x30-\x7e]?|[\x30-\x7e])",
            LONE_CONTROL_CLASS,
            INVISIBLE_CLASS,
        )
    )
)
# A viewer that drops what it knows, after ansi-regex 6.6.0: a CSI with its parameter bytes,
# then its intermediate bytes, then a final byte; an OSC ended by BEL or ST; a PM or APC ended by
# ST. Its two-byte escape is left out on purpose: a lone ``ESC`` goes, and the byte after it
# stays text (``ESC P`` and ``ESC X`` open no string here).
_VIEWER_RE = re.compile(
    "|".join(
        (
            r"(?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]",
            rf"(?:\x1b\]|\x9d)[^\x07\x18\x1a\x1b\x80-\x9f]*(?:\x07|{_ST})",
            rf"(?:\x1b[\^_]|[\x90\x98\x9e\x9f])[^\x18\x1a\x1b\x80-\x9f]*{_ST}",
            LONE_CONTROL_CLASS,
            INVISIBLE_CLASS,
        )
    )
)
# A terminal runs a C0 control met inside a CSI: these still move the cursor, so they stay as
# the separators they are to a pattern.
_RUN_INSIDE = frozenset("\t\n\x0b\x0c\r")


Span = tuple[int, int]


class Reading(NamedTuple):
    """One way to read a text: what is shown, and where each shown character came from.

    The shown text is runs copied from the text as written. ``starts[k]`` is where run ``k``
    starts in ``text`` and ``origins[k]`` where it starts in the text as written: one entry a
    run, not one a character, so a long log costs a list as long as its sequences.
    """

    text: str
    starts: list[int]
    origins: list[int]

    def origin(self, index: int) -> int:
        """The index, in the text as written, of character ``index`` of ``text``."""
        run = bisect_right(self.starts, index) - 1
        return self.origins[run] + index - self.starts[run]

    def pieces(self, start: int, end: int) -> list[Span]:
        """The spans of the text as written that characters ``start`` to ``end`` of ``text``
        came from: one a run, so a sequence between two runs is in none of them."""
        out: list[Span] = []
        run = bisect_right(self.starts, start) - 1
        while start < end:
            run_end = self.starts[run + 1] if run + 1 < len(self.starts) else len(self.text)
            stop = min(end, run_end)
            origin = self.origins[run] + start - self.starts[run]
            out.append((origin, origin + stop - start))
            start, run = stop, run + 1
        return out

    def before(self, at: int, width: int) -> str:
        """Up to ``width`` shown characters that come before index ``at`` of the text as written."""
        run = bisect_left(self.origins, at) - 1
        if run < 0:
            return ""
        run_end = self.starts[run + 1] if run + 1 < len(self.starts) else len(self.text)
        end = min(self.starts[run] + at - self.origins[run], run_end)
        return self.text[max(0, end - width) : end]


def _read(text: str, sequences: re.Pattern[str]) -> Reading:
    shown: list[str] = []
    starts: list[int] = []
    origins: list[int] = []
    length = 0

    def keep(start: int, end: int) -> None:
        nonlocal length
        shown.append(text[start:end])
        starts.append(length)
        origins.append(start)
        length += end - start

    at = 0
    for match in sequences.finditer(text):
        start, end = match.span()
        if start > at:
            keep(at, start)
        if match.lastgroup == "csi":
            for index in range(start, end):
                if text[index] in _RUN_INSIDE:
                    keep(index, index + 1)
        at = end
    if at < len(text):
        keep(at, len(text))
    return Reading("".join(shown), starts, origins)


# What strip-ansi shows: ansi-regex 6.6.0's pattern itself (index.js, MIT), matches removed
# and nothing else. Its two-byte escape eats the letter after a bare ESC (``\x1bPpassword=``
# reads ``password=``) and its Linux palette rule eats ``ESC ] R``: a log viewer that pipes
# through it shows text neither reading above does. Digits are spelled ``0-9``: Python's
# ``\d`` would take every Unicode digit, JavaScript's takes ASCII only.
# ansi-regex (https://github.com/chalk/ansi-regex, index.js at tag v6.6.0) is distributed under
# the MIT license:
#
#   Copyright (c) Sindre Sorhus <sindresorhus@gmail.com> (https://sindresorhus.com)
#
#   Permission is hereby granted, free of charge, to any person obtaining a copy of this
#   software and associated documentation files (the "Software"), to deal in the Software
#   without restriction, including without limitation the rights to use, copy, modify, merge,
#   publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons
#   to whom the Software is furnished to do so, subject to the following conditions:
#
#   The above copyright notice and this permission notice shall be included in all copies or
#   substantial portions of the Software.
#
#   THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED,
#   INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR
#   PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE
#   FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR
#   OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER
#   DEALINGS IN THE SOFTWARE.
_STRIP_ANSI_RE = re.compile(
    "|".join(
        (
            rf"\x1b\](?:P[0-9A-Fa-f]{{7}}|R)(?:\x07|{_ST})?",
            rf"(?:\x1b\]|\x9d)[^\x07\x18\x1a\x1b\x80-\x9f]*(?:\x07|{_ST})",
            rf"(?:\x1b[PX^_k]|[\x90\x98\x9e\x9f])[^\x18\x1a\x1b\x80-\x9f]*{_ST}",
            r"(?:\x1b\[|\x9b)[\x30-\x3f]*[\x20-\x2f]*[\x40-\x7e]",
            r"\x1b(?:[\x20-\x2f]+[\x30-\x7e]|[0-9A-PR-TZcf-oq-uy=><~|}])",
            # not ansi-regex's: the characters that render as nothing, as the readings above drop
            INVISIBLE_CLASS,
        )
    )
)
_READERS = (_VIEWER_RE, _TERMINAL_RE, _STRIP_ANSI_RE)


def readings(text: str) -> tuple[Reading, ...]:
    """``text`` as a viewer, a terminal and strip-ansi show it, each once.

    Two agree only when they keep the same characters, not merely the same text: an OSC
    that holds a line break is dropped whole by the viewer and cut at the break by the
    terminal, so equal text can come from different characters, and each must be masked.
    """
    out: list[Reading] = []
    for reader in _READERS:
        reading = _read(text, reader)
        if reading not in out:
            out.append(reading)
    return tuple(out)


def _merged(spans: Iterable[Span]) -> list[Span]:
    """``spans`` sorted, with the ones that overlap or touch joined."""
    out: list[Span] = []
    for start, end in sorted(spans):
        if out and start <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


def _outside(kept: Iterable[Span], length: int) -> list[Span]:
    """The non-empty spans of ``[0, length)`` that no span in ``kept`` covers."""
    out: list[Span] = []
    at = 0
    for start, end in _merged(span for span in kept if span[0] < span[1]):
        if start > at:
            out.append((at, start))
        at = max(at, end)
    if at < length:
        out.append((at, length))
    return out


def _placements(
    before: str, after: str, placeholder: str
) -> tuple[list[str], list[int], list[int]] | None:
    """Read ``after`` as ``before`` with spans replaced by ``placeholder``.

    The runs of ``after`` between its placeholders are text the redactor kept, in order: the
    first run starts ``before``, the last ends it. Returns ``(runs, earliest, latest)``, the
    earliest and the latest index in ``before`` each run can start at, or ``None`` when
    ``after`` cannot be read that way (or two placeholders overlap, so which one the redactor
    wrote is unclear).
    """
    width = len(placeholder)
    hits: list[int] = []
    at = after.find(placeholder)
    while at != -1:
        if hits and at < hits[-1] + width:
            return None
        hits.append(at)
        at = after.find(placeholder, at + 1)
    if not hits:
        return None
    runs = [after[: hits[0]]]
    runs += [after[a + width : b] for a, b in zip(hits, hits[1:], strict=False)]
    runs.append(after[hits[-1] + width :])
    last = len(runs) - 1
    if not (before.startswith(runs[0]) and before.endswith(runs[last])):
        return None
    earliest = [0] * len(runs)
    at = len(runs[0])
    for i in range(1, last):
        found = before.find(runs[i], at)
        if found < 0:
            return None
        earliest[i] = found
        at = found + len(runs[i])
    earliest[last] = len(before) - len(runs[last])
    if earliest[last] < at:
        return None
    latest = list(earliest)
    end = earliest[last]
    for i in range(last - 1, 0, -1):
        found = before.rfind(runs[i], len(runs[0]), end)
        if found < 0:
            return None
        latest[i] = found
        end = found
    return runs, earliest, latest


def _changed_region(before: str, after: str, placeholder: str) -> Span:
    """The span of ``before`` between the text ``after`` shares with it at either end, clamped
    to the first and the last placeholder: the fallback when ``after`` reads no other way."""
    limit = min(len(before), len(after))
    prefix = 0
    while prefix < limit and before[prefix] == after[prefix]:
        prefix += 1
    first = after.find(placeholder)
    if first != -1:
        prefix = min(prefix, first)
    suffix = 0
    while suffix < limit - prefix and before[-1 - suffix] == after[-1 - suffix]:
        suffix += 1
    last = after.rfind(placeholder)
    if last != -1:
        suffix = min(suffix, len(after) - last - len(placeholder))
    return (prefix, len(before) - suffix)


def masked_spans(before: str, after: str, placeholder: str) -> tuple[list[Span], list[Span]]:
    """The spans of ``before`` that ``after`` (a redactor's output for it) replaced with
    ``placeholder``: ``(may, sure)``.

    A redactor's output is its input with spans replaced by its placeholder. When the kept runs
    fit ``before`` one way only, both lists are those spans (an empty one where a placeholder
    was added). When they fit several ways (a run that also occurs inside a secret), ``may``
    holds every character some fit masks and ``sure`` the ones every fit masks. A diff would
    match the placeholder's own letters against a secret's (a value holding ``ED`` would keep
    them), so the placeholders are the anchors.
    """
    if after == before:
        return [], []
    placed = _placements(before, after, placeholder)
    if placed is None:
        return [_changed_region(before, after, placeholder)], []
    runs, earliest, latest = placed
    if earliest == latest:
        spans = [(earliest[i] + len(runs[i]), earliest[i + 1]) for i in range(len(runs) - 1)]
        return spans, list(spans)
    surely_kept = [(latest[i], earliest[i] + len(runs[i])) for i in range(len(runs))]
    maybe_kept = [(earliest[i], latest[i] + len(runs[i])) for i in range(len(runs))]
    return _outside(surely_kept, len(before)), _outside(maybe_kept, len(before))


def _mask(text: str, spans: Iterable[Span], placeholder: str) -> str:
    out: list[str] = []
    at = 0
    for start, end in _merged(spans):
        out.append(text[at:start])
        out.append(placeholder)
        at = end
    out.append(text[at:])
    return "".join(out)


def mask_what_either_masks(text: str, readings: Iterable[str], placeholder: str) -> str:
    """``text`` with each character masked that one of ``readings`` masks, each a redactor's output
    for ``text``. Where a reading fits ``text`` in more than one way, what any fit masks is masked.
    A redactor may put a mark in quotes of its own, so a mark is looked for without the quotes
    around it; the ones that ``text`` has there stay."""
    spans: list[Span] = []
    for reading in readings:
        for quote in "\"'":
            reading = reading.replace(quote + placeholder + quote, placeholder)
        spans += masked_spans(text, reading, placeholder)[0]

    def in_quotes(start: int, end: int) -> bool:
        return end - start > 1 and text[start] in "\"'" and text[start] == text[end - 1]

    joined = [(a + 1, b - 1) if in_quotes(a, b) else (a, b) for a, b in _merged(spans)]
    return _mask(text, joined, placeholder)


def redact_through_readings(text: str, core: Callable[[str], str], placeholder: str) -> str:
    """``core(text)``, with every secret ``core`` masks in a reading of ``text`` masked too.

    ``core`` is a redactor whose output is its input with spans replaced by ``placeholder``.
    A reading whose pass shows what the same reading of ``core(text)`` shows found nothing
    new; when no reading found anything, the result is ``core(text)`` itself, byte for byte.
    Otherwise the characters each reading masked, and every span ``core(text)`` masked, are
    replaced in ``text``, run by run: a sequence between two masked characters stays (a value
    split by one comes out as two placeholders around it), so every sequence the text as
    written holds outside a value ``core`` masked as written is kept.
    """
    shown = core(text)
    pieces: list[Span] = []
    seen: list[Reading] = []
    for reader in _READERS:
        reading = _read(text, reader)
        if reading in seen:
            continue
        seen.append(reading)
        masked = core(reading.text)
        if masked == reading.text or masked == _read(shown, reader).text:
            continue
        may, _ = masked_spans(reading.text, masked, placeholder)
        for start, end in may:
            pieces.extend(reading.pieces(start, end))
    if not pieces:
        return shown
    may, _ = masked_spans(text, shown, placeholder)
    return _mask(text, may + pieces, placeholder)
