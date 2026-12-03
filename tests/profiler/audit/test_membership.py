# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The membership check: the pin, the install message, the seam and a real run when installed."""

from __future__ import annotations

import sys

import pytest
from packaging.requirements import Requirement

from fluid_build.profiler.audit import membership
from fluid_build.profiler.audit.membership import (
    AUDIT_INSTALL_COMMAND,
    SYNTHEVAL_REQUIREMENT,
    MembershipUnavailable,
)
from tests.ci_guards import extras_alongside_base as g
from tests.profiler.audit._extra import need

pytestmark = pytest.mark.unit


def test_the_audit_extra_names_the_pin_the_module_repeats():
    requirements = g.load()["optional-dependencies"]["audit"]
    assert SYNTHEVAL_REQUIREMENT in requirements
    assert "data-product-forge[profile]" in requirements


def test_the_pin_is_an_exact_release():
    requirement = Requirement(SYNTHEVAL_REQUIREMENT)
    assert [s.operator for s in requirement.specifier] == ["=="]
    assert requirement.url is None
    assert SYNTHEVAL_REQUIREMENT == f"syntheval=={membership.SYNTHEVAL_VERSION}"


def test_the_install_command_installs_the_audit_extra():
    assert AUDIT_INSTALL_COMMAND == "pip install 'data-product-forge[audit]'"


def test_the_extra_stays_out_of_all_and_dev():
    for name in ("all", "dev"):
        closure = {g.requirement_name(r) for r in g.closure(name, g.extras(g.load()))}
        assert "syntheval" not in closure


def test_the_seam_is_called_with_the_tables_and_its_figure_is_returned(monkeypatch):
    seen = {}

    def fake(training, synthetic, holdout, categorical, numerical):
        seen.update(
            training=training,
            synthetic=synthetic,
            holdout=holdout,
            categorical=categorical,
            numerical=numerical,
        )
        return 0.52

    monkeypatch.setattr(membership, "_run_membership", fake)
    value = membership.membership_macro_f1(
        {"a": [1.0]},
        {"a": [2.0]},
        {"a": [3.0]},
        categorical=["bed"],
        numerical=["a"],
    )
    assert value == 0.52
    assert seen["categorical"] == ["bed"] and seen["numerical"] == ["a"]
    assert seen["synthetic"] == {"a": [2.0]}


def test_without_syntheval_the_message_repeats_the_pin_and_the_command(monkeypatch):
    monkeypatch.setitem(sys.modules, "syntheval.metrics.privacy.metric_MIA_classification", None)
    with pytest.raises(MembershipUnavailable) as raised:
        membership._run_membership({}, {}, {}, [], [])
    assert SYNTHEVAL_REQUIREMENT in str(raised.value)
    assert AUDIT_INSTALL_COMMAND in str(raised.value)


def test_a_real_run_gives_a_macro_f1_between_zero_and_one_and_repeats():
    need("syntheval")
    need("lightgbm")
    import random

    rng = random.Random(5)

    def frame(n, shift):
        return {
            "bed": [rng.choice(["rose", "fern", "lily"]) for _ in range(n)],
            "height": [rng.random() * 10 + shift for _ in range(n)],
        }

    training, synthetic, holdout = frame(60, 0), frame(60, 0), frame(60, 0)
    args = (training, synthetic, holdout)
    kwargs = {"categorical": ["bed"], "numerical": ["height"]}
    first = membership.membership_macro_f1(*args, **kwargs)
    assert 0.0 <= first <= 1.0
    assert membership.membership_macro_f1(*args, **kwargs) == first


def test_quietly_drops_warnings_and_output_that_hold_a_size(capsys, recwarn):
    import warnings

    def noisy():
        warnings.warn("real size: 37, holdout size: 29", stacklevel=2)
        print("real size: 37")
        print("holdout size: 29", file=sys.stderr)
        return 0.5

    assert membership._quietly(noisy) == 0.5
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""
    assert not [each for each in recwarn if "37" in str(each.message)]


def test_quietly_names_a_failure_by_its_type_and_never_quotes_it():
    def fails():
        raise ValueError("real size: 37")

    with pytest.raises(membership.MembershipFailed) as raised:
        membership._quietly(fails)
    assert "ValueError" in str(raised.value)
    assert "37" not in str(raised.value)
    assert raised.value.__cause__ is None and raised.value.__suppress_context__


def test_require_installed_refuses_a_missing_or_other_syntheval(monkeypatch):
    from importlib import metadata

    def absent(_name):
        raise metadata.PackageNotFoundError("syntheval")

    monkeypatch.setattr(metadata, "version", absent)
    with pytest.raises(MembershipUnavailable, match="not installed"):
        membership.require_installed()
    monkeypatch.setattr(metadata, "version", lambda _name: "1.7.2")
    with pytest.raises(MembershipUnavailable, match="1.7.2 is installed"):
        membership.require_installed()
    monkeypatch.setattr(metadata, "version", lambda _name: membership.SYNTHEVAL_VERSION)
    membership.require_installed()


@pytest.mark.parametrize("figure", [float("nan"), float("inf"), -0.1, 1.5])
def test_a_figure_that_is_not_a_share_is_a_failure_of_the_check(monkeypatch, figure):
    monkeypatch.setattr(membership, "_run_membership", lambda *_args: figure)
    with pytest.raises(membership.MembershipFailed) as raised:
        membership.membership_macro_f1({}, {}, {}, categorical=[], numerical=[])
    assert "0.1" not in str(raised.value) and "1.5" not in str(raised.value)


def test_a_figure_from_zero_to_one_is_returned(monkeypatch):
    monkeypatch.setattr(membership, "_run_membership", lambda *_args: 0.25)
    assert membership.membership_macro_f1({}, {}, {}, categorical=[], numerical=[]) == 0.25
