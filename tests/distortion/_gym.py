# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A gym's clubs, accounts and monthly dues, for the keyed distortion tests.

``dues.amount`` is the sensitive monetary column. A club's ``dues_total`` sums its dues, a due's
``total`` is its amount times the months it covers, every payment falls on or after the start of
its period and after the account joined, and an account joins on or after its club opened.
"""

from __future__ import annotations

import copy
from typing import Any, Dict

import yaml

CONTRACT: Dict[str, Any] = yaml.safe_load("""
fluidVersion: "0.7.7"
kind: DataProduct
id: gym.dues
name: Gym dues
metadata:
  owner:
    team: gym-team
exposes:
  - exposeId: club
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/club.parquet }
    policy:
      privacy:
        contributorKey: [club_id]
    contract:
      schema:
        - { name: club_id, type: INT, required: true }
        - { name: region, type: "enum('north','south')", required: true }
        - { name: opened_on, type: DATE, required: true }
        - { name: dues_total, type: "DECIMAL(14,2)", required: true }
      invariants:
        - id: dues_total_from_dues
          derive: dues_total
          aggregate: { function: sum, column: amount, from: dues, via: club, ifNone: 0 }
  - exposeId: account
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/account.parquet }
    policy:
      privacy:
        contributorKey: [club_id]
        masking:
          - { column: plan_tier, strategy: permute }
    contract:
      schema:
        - { name: account_id, type: INT, required: true }
        - { name: club_id, type: INT, required: true }
        - { name: joined_on, type: DATE, required: true }
        - name: plan_tier
          type: "enum('basic','plus','premium','family','student')"
          required: true
          sensitivity: confidential
      invariants:
        - id: joined_after_opening
          check: joined_on >= club.opened_on
    semantics:
      relationships:
        - { name: club, to: club, fromColumns: [club_id], toColumns: [club_id], cardinality: many_to_one }
  - exposeId: dues
    kind: table
    binding:
      platform: local
      format: parquet
      location: { path: ./out/dues.parquet }
    policy:
      privacy:
        contributorKey: [club_id]
        masking:
          - { column: amount, strategy: scale }
          - { column: paid_on, strategy: shift }
    contract:
      schema:
        - { name: dues_id, type: INT, required: true }
        - { name: account_id, type: INT, required: true }
        - { name: club_id, type: INT, required: true }
        - { name: period_start, type: DATE, required: true }
        - { name: paid_on, type: DATE, required: true }
        - { name: amount, type: "DECIMAL(10,2)", required: true, sensitivity: confidential }
        - { name: months, type: INT, required: true }
        - { name: total, type: "DECIMAL(12,2)", required: true }
      invariants:
        - id: paid_after_period_start
          check: paid_on >= period_start
        - id: paid_after_joining
          check: paid_on >= account.joined_on
        - id: total_from_amount
          derive: total
          expr: ROUND(amount * months, 2)
    semantics:
      relationships:
        - { name: account, to: account, fromColumns: [account_id], toColumns: [account_id], cardinality: many_to_one }
        - { name: club, to: club, fromColumns: [club_id], toColumns: [club_id], cardinality: many_to_one }
""")


def contract() -> Dict[str, Any]:
    """A fresh copy of :data:`CONTRACT`, for a test to change."""
    return copy.deepcopy(CONTRACT)


def expose(doc: Dict[str, Any], expose_id: str) -> Dict[str, Any]:
    return next(e for e in doc["exposes"] if e["exposeId"] == expose_id)
