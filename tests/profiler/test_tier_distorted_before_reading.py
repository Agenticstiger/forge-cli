# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""What a distorted profile refuses before it reads a record, and by name afterwards.

The records are a gym's dues (``tests/profiler/_gym.py``).
"""

from __future__ import annotations

import json

import pytest

from fluid_build.distortion._draws import shift_days
from fluid_build.distortion._keys import DistortionKey
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ExposeSource, ProfileError, profile_exposes
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import (
    DISTORTED,
    contract,
    rows,
    secret,
)  # noqa: F401

pytestmark = pytest.mark.unit


def _with_a_loose_number():
    built = contract()
    built["exposes"][0]["contract"]["schema"].append({"name": "visits", "type": "number"})
    return built


def test_an_unmasked_number_without_precision_is_refused_before_any_record_is_read(
    tmp_path, no_reading
):
    data = rows(300)
    for each in data:
        each["visits"] = "12.5"
    with pytest.raises(ProfileError) as refused:
        _gym.profile(_with_a_loose_number(), _gym.write(tmp_path, data), release=DISTORTED)
    assert refused.value.event == "profile_distorted_type"
    assert "dues.visits" in str(refused.value)
    assert refused.value.context.get("read") == "nothing: no record was read"


@pytest.mark.parametrize(("index", "edge"), [(1, "9999-12-31"), (3, "0001-01-01")])
def test_a_shifted_date_that_leaves_the_date_range_is_refused_naming_the_column(
    tmp_path, monkeypatch, index, edge
):
    # The secret is pinned, and the test asserts the direction its shift takes: a forward shift
    # leaves the range past 9999-12-31, a backward one before 0001-01-01.
    text = f"gym-profile-secret-{index}-0123456789abcdef-0123456789"
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", text)
    days = shift_days(DistortionKey(text.encode()), "dues.paid_on")
    assert (days > 0) == (edge == "9999-12-31")
    data = rows(300)
    data[5]["paid_on"] = edge
    with pytest.raises(ProfileError) as refused:
        _gym.profile(contract(), _gym.write(tmp_path, data), release=DISTORTED)
    assert refused.value.event == "profile_distorted_refused"
    assert "dues.paid_on" in str(refused.value)
    assert "date range" in str(refused.value)
    assert "source" not in str(refused.value).lower()
    assert refused.value.context == {"written": "nothing"}
    assert edge not in str(refused.value)


def test_a_scale_that_overflows_the_declared_decimal_is_refused_naming_the_column(
    tmp_path, monkeypatch
):
    # every secret whose factor is above one pushes a figure at the declared maximum past it
    secret = "gym-profile-secret-1-0123456789abcdef-0123456789"  # pragma: allowlist secret
    monkeypatch.setenv("FLUID_DISTORTION_SECRET", secret)
    data = rows(300)
    for each in data:
        each["amount"] = "99999999.99"
    built = contract()
    built["exposes"][0]["contract"]["schema"][0]["validationRules"][0][
        "constraint"
    ] = ">= 0 and <= 99999999.99"
    with pytest.raises(ProfileError) as refused:
        _gym.profile(built, _gym.write(tmp_path, data), release=DISTORTED)
    assert refused.value.event == "profile_distorted_refused"
    assert "dues.amount" in str(refused.value)
    assert "does not fit" in str(refused.value)
    assert "nothing was written" in str(refused.value)
    assert "99999999" not in str(refused.value)
    assert refused.value.context == {"written": "nothing"}


_REQUEST_URL = (
    "https://agenticstiger.github.io/flux/engine/spec/profile-request/1-5-0/FluxProfileRequest.json"
)


def _members_and_dues(*, dues_shifted: bool = False):
    def table(expose_id, columns, masking):
        entry = {
            "exposeId": expose_id,
            "kind": "table",
            "contract": {"schema": columns},
            "policy": {"privacy": {"masking": masking}},
        }
        return entry

    built = {
        "fluidVersion": "0.7.7",
        "kind": "DataProduct",
        "id": "gym.members",
        "exposes": [
            table(
                "members",
                [
                    {"name": "member_id", "type": "int"},
                    {"name": "joined", "type": "date", "sensitivity": "confidential"},
                ],
                [{"column": "joined", "strategy": "shift"}],
            ),
            table(
                "dues",
                [
                    {"name": "due_id", "type": "int"},
                    {"name": "member_id", "type": "int"},
                    {"name": "paid_on", "type": "date", "sensitivity": "confidential"},
                ],
                [{"column": "paid_on", "strategy": "shift"}] if dues_shifted else [],
            ),
        ],
    }
    built["exposes"][1]["semantics"] = {
        "relationships": [
            {
                "name": "paid_by",
                "to": "members",
                "fromColumns": ["member_id"],
                "toColumns": ["member_id"],
                "cardinality": "many_to_one",
            }
        ]
    }
    return built


def _asked_dates():
    text = json.dumps(
        {
            "_schemaURL": _REQUEST_URL,
            "tables": {
                "members": {
                    "rowCount": True,
                    "columns": {
                        "member_id": {"domain": "number"},
                        "joined": {"domain": "timestamp"},
                    },
                },
                "dues": {
                    "rowCount": True,
                    "columns": {
                        "member_id": {"domain": "number"},
                        "paid_on": {"domain": "timestamp"},
                    },
                },
            },
            "relationships": [
                {
                    "parent": {"table": "members", "columns": ["member_id"]},
                    "child": {"table": "dues", "columns": ["member_id"]},
                    "statistics": ["marginalHistogram/1"],
                    "dates": [{"parent": "joined", "child": "paid_on"}],
                }
            ],
            "transforms": [{"table": "members", "column": "joined", "kind": "shift"}],
        }
    )
    return load_backend().read_request(text, name="dues.yml")


def _profile_members(tmp_path, *, strict: bool):
    rows = {
        "members": [{"member_id": n, "joined": f"2026-01-{1 + n % 28:02d}"} for n in range(300)],
        "dues": [
            {"due_id": n, "member_id": n % 300, "paid_on": f"2026-02-{1 + n % 28:02d}"}
            for n in range(600)
        ],
    }
    paths = {}
    for name, each in rows.items():
        paths[name] = tmp_path / f"{name}.ndjson"
        paths[name].write_text("".join(json.dumps(row) + "\n" for row in each), encoding="utf-8")
    return profile_exposes(
        _members_and_dues(),
        [ExposeSource(name, str(path)) for name, path in paths.items()],
        backend=load_backend(),
        request=_asked_dates(),
        release=DISTORTED,
        strict=strict,
    )


def test_strict_refuses_before_reading_dates_the_masking_rules_move_apart(tmp_path, no_reading):
    with pytest.raises(ProfileError) as refused:
        _profile_members(tmp_path, strict=True)
    assert refused.value.event == "profile_request_not_formed"
    named = " ".join(f"{why} {what}" for why, what in refused.value.context.items())
    assert "dates members.joined to dues.paid_on" in named
    assert "moved its two dates apart" in named
    assert refused.value.context.get("read") == "nothing: no record was read"


def test_without_strict_dates_moved_apart_are_named_not_measured(tmp_path):
    result = _profile_members(tmp_path, strict=False)
    text = " | ".join(f"{what} {why}" for what, why in result.not_measured)
    assert "dates members.joined to dues.paid_on" in text
    assert "moved its two dates apart" in text
