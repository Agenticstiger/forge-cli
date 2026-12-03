# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Empirical privacy checks of synthetic records, run where the records live.

``fluid privacy-audit`` reads the records a profile was released from (the training
table), the synthetic records generated from that profile and, optionally, real
records the profile never read (the holdout), and states each check as an audit
entry. ``checks`` holds the two checks written here, ``membership`` the one that
runs SynthEval, and ``document`` the entries and their text.

Nothing in this package prints or logs: what leaves is the entries, and a refusal
that names a column, a row number or a file, never a value or a count.
"""

from __future__ import annotations
