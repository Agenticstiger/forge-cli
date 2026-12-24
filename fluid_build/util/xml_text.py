# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Text for an XML report that a CI server reads.

``xml.etree`` writes a character that XML 1.0 forbids as it is, or as a character reference that
is no better, and a parser then refuses the whole file. pytest's ``bin_xml_escape`` (MIT) spells
such characters out, and so does this module. Standard library only.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Match

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

#: What XML 1.0 does not take, and the control characters it only advises against (0x7f to 0x9f),
#: because a report may go to a terminal as well.
_NOT_FOR_XML = re.compile(r"[^\t\n\x20-\x7e\xa0-\ud7ff\ue000-\ufffd\U00010000-\U0010ffff]")


def _spelled(match: Match[str]) -> str:
    code = ord(match.group())
    return f"\\x{code:02x}" if code < 0x100 else f"U+{code:04X}"


def xml_text(text: str) -> str:
    """``text`` with each such character spelled, ``\\x1b`` or ``U+D800``. Mask it before: a
    spelled character ends in one that belongs to a word, and can hide the word after it."""
    return _NOT_FOR_XML.sub(_spelled, text.replace("\r\n", "\n"))


def make_readable(root: Element) -> None:
    """:func:`xml_text` for every text and attribute value below ``root``, in place."""
    for element in root.iter():
        if element.text:
            element.text = xml_text(element.text)
        for name, value in element.attrib.items():
            element.set(name, xml_text(value))
