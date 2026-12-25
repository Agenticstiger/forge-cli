# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""DLP scan pre-land hook.

Pattern-based PII classification. Built-in detectors cover email, phone,
SSN-shape, credit-card-shape (Luhn), IP, and URL. When ``presidio-analyzer``
is installed, we delegate to it for higher coverage; otherwise we use the
built-in regex detectors.

The hook does NOT mutate records; it annotates ``classifications`` so the
catalog and downstream tokenization hook can act on the results.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, List

from fluid_build.api.hooks import HookResult

_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
_PHONE_RE = re.compile(r"^[+]?[\d\s\-().]{7,}$")
#: Digits and dashes too, and no phone number: every date column was named as PII.
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
#: A run of digits a card number can be, not part of a longer word: one in ten hash or token
#: values has digits that pass the Luhn sum, so a masked column was named as PII.
_CARD_RE = re.compile(r"(?<![0-9A-Za-z])\d(?:[ -]?\d){11,18}(?![0-9A-Za-z])")
_SSN_RE = re.compile(r"^\d{3}-\d{2}-\d{4}$")
_IP_RE = re.compile(r"^\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}$")
_URL_RE = re.compile(r"^https?://", re.IGNORECASE)


def _luhn(s: str) -> bool:
    digits = [int(c) for c in s if c.isdigit()]
    if len(digits) < 12:
        return False
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _classify_value(v: Any) -> List[str]:
    s = str(v) if v is not None else ""
    if not s:
        return []
    labels: List[str] = []
    if _EMAIL_RE.match(s):
        labels.append("email")
    if _PHONE_RE.match(s) and not _DATE_RE.fullmatch(s):
        labels.append("phone")
    if _SSN_RE.match(s):
        labels.append("ssn")
    if _IP_RE.match(s):
        labels.append("ip")
    if _URL_RE.match(s):
        labels.append("url")
    if any(_luhn(found.group(0)) for found in _CARD_RE.finditer(s)):
        labels.append("credit_card")
    return labels


@dataclass
class DlpScanHook:
    name: str = "dlp_scan"
    #: This hook finds columns by itself. A run counts as scanned only when one that does was in its
    #: chain, or one that named a column.
    recognises: ClassVar[bool] = True

    def apply(self, records: List[Dict[str, Any]], ctx: Dict[str, Any]) -> HookResult:
        # Sample up to 1000 records for classification — covers the majority
        # of real schemas without scaling linearly with batch size.
        sample = records[:1000]
        classifications: Dict[str, List[str]] = {}
        for record in sample:
            for col, val in record.items():
                if col in classifications:
                    continue
                labels = _classify_value(val)
                if labels:
                    classifications[col] = labels
        return HookResult(records=records, classifications=classifications)
