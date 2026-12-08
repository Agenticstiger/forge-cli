# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Known answers for the parameters a distortion derives from a secret.

The recipe: scrypt (N=2**14, r=8, p=1, the domain tag ``fluid-distortion/v1`` as salt, 32
bytes out) stretches the secret once, and each parameter is one HKDF-Expand block (RFC 5869,
SHA-256) over an info string made of the domain tag, then the kind (``scale/tail/family``,
``scale/magnitude/family``, ``shift/days``, ``permute/level``) and its parts, each with a
4-byte big-endian length in front. A scale factor is the inverse CDF of the mirrored triangle
over the default 5 % to 15 % band, a shift is whole days in the default 3 to 60 band, and a
permutation sorts the levels on their keyed blocks.

The literals below were computed once, independently of this package, with ``hashlib`` and
``hmac`` from that recipe, for the fixed secret, family and product ids named here. A later
edit of an info string, the salt, the cost or the product keying changes what a landing writes
for everyone who keeps the same secret, so it must fail here, loudly.
"""

from __future__ import annotations

import copy
import hashlib
from decimal import Decimal
from typing import Dict, List, Optional

import pytest

from fluid_build.distortion import _apply, _draws, _keys
from tests.distortion import _gym, _world

pytestmark = pytest.mark.unit

SECRET = "known-answer-secret-0123456789-abcdefghijklmnop"  # pragma: allowlist secret
FAMILY = "money"
PRODUCT = "gym.dues"
OTHER_PRODUCT = "gym.other"
LEVELS = ["basic", "plus", "premium", "family", "student"]


@pytest.fixture(scope="module")
def key() -> _keys.DistortionKey:
    return _keys.DistortionKey(SECRET.encode("utf-8"))


def test_the_secret_is_long_enough_for_the_tests_to_mean_something() -> None:
    assert len(SECRET.encode()) >= _keys.MIN_SECRET_BYTES


def test_a_derived_block_is_the_documented_scrypt_then_hkdf_expand(key) -> None:
    assert key.derive("scale/tail/family", FAMILY).hex() == (
        "013a6481f48db1ca1982e8ef639a9f10716d8f9b9a9e0cc53e195c10b3919ba1"  # pragma: allowlist secret
    )
    assert key.derive("shift/days", "a", "b").hex() == (
        "f907edc490a29983e671db6b9963a9541954ebe3cbf691bcca5947a98dc26c78"  # pragma: allowlist secret
    )


@pytest.mark.parametrize(
    "product, factor, days",
    [(PRODUCT, "0.915337864", -54), (OTHER_PRODUCT, "0.901473051", 52)],
)
def test_the_named_family_draws_are_pinned(key, product, factor, days) -> None:
    keys = _targets(product, family=FAMILY)
    assert keys["dues.amount"] == f"scale:{len(product)}:{product}:named:money"
    assert keys["dues.paid_on"] == f"shift:{len(product)}:{product}:named:money"
    assert _draws.scale_factor(key, keys["dues.amount"]) == Decimal(factor)
    assert _draws.shift_days(key, keys["dues.paid_on"]) == days


def test_the_named_family_permutation_is_pinned(key) -> None:
    keys = _targets(PRODUCT, family=FAMILY)
    assert keys["account.plan_tier"] == "permute:8:gym.dues:named:money"
    assert _draws.permutation(key, keys["account.plan_tier"], LEVELS) == {
        "basic": "student",
        "family": "family",
        "plus": "basic",
        "premium": "plus",
        "student": "premium",
    }


def test_a_draw_depends_on_the_family_key_down_to_the_last_character(key) -> None:
    keys = _targets(PRODUCT, family="moneyy")
    assert keys["dues.amount"] == "scale:8:gym.dues:named:moneyy"
    assert _draws.scale_factor(key, keys["dues.amount"]) == Decimal("1.098511586")


# -- the product id keys every family -----------------------------------------------------------


def _targets(product: str, family: Optional[str] = None) -> Dict[str, str]:
    """The family key of every distorted column of the gym contract, from a real plan; with
    ``family``, the scale, shift and permute columns below carry ``params.family``."""
    doc = copy.deepcopy(_world.contract())
    doc["id"] = product
    if family is not None:
        named = {("dues", "amount"), ("dues", "paid_on"), ("account", "plan_tier")}
        for expose in doc["exposes"]:
            for rule in expose["policy"]["privacy"].get("masking", []):
                if (expose["exposeId"], rule["column"]) in named:
                    rule["params"] = {"family": family}
    plan = _apply.DistortionPlan.build(doc, environ={_keys.DEFAULT_SECRET_ENV: SECRET})
    assert plan is not None
    return {f"{e}.{c}": t.family.key for (e, c), t in plan.targets.items()}


def test_the_product_id_is_in_the_key_of_every_family_length_prefixed() -> None:
    for product in (PRODUCT, OTHER_PRODUCT):
        keys = _targets(product)
        assert keys["dues.amount"] == f"scale:{len(product)}:{product}:derived:dues.amount"
        assert keys["account.plan_tier"] == (
            f"permute:{len(product)}:{product}:derived:account.plan_tier"
        )
        assert keys["dues.paid_on"] == f"shift:{len(product)}:{product}:derived:account.joined_on"


@pytest.mark.parametrize(
    "product, factor, days, mapping",
    [
        (
            PRODUCT,
            "0.943598724",
            -58,
            {
                "basic": "family",
                "family": "plus",
                "plus": "student",
                "premium": "basic",
                "student": "premium",
            },
        ),
        (
            OTHER_PRODUCT,
            "1.077965051",
            -56,
            {
                "basic": "plus",
                "family": "student",
                "plus": "basic",
                "premium": "premium",
                "student": "family",
            },
        ),
    ],
)
def test_each_product_id_draws_its_own_pinned_parameters_from_the_same_secret(
    key, product, factor, days, mapping
) -> None:
    keys = _targets(product)
    assert _draws.scale_factor(key, keys["dues.amount"]) == Decimal(factor)
    assert _draws.shift_days(key, keys["dues.paid_on"]) == days
    assert _draws.permutation(key, keys["account.plan_tier"], LEVELS) == mapping


# -- the stretch runs once per secret source ----------------------------------------------------


@pytest.fixture
def scrypt_calls(monkeypatch):
    stretches: List[bytes] = []
    real = hashlib.scrypt
    monkeypatch.setattr(
        hashlib, "scrypt", lambda secret, **kw: stretches.append(secret) or real(secret, **kw)
    )
    return stretches


def test_scrypt_runs_once_for_one_secret_across_families_and_exposes(scrypt_calls) -> None:
    doc = copy.deepcopy(_world.contract())
    plan = _apply.DistortionPlan.build(doc, environ={_keys.DEFAULT_SECRET_ENV: SECRET})
    assert plan is not None
    families = {t.family.key for t in plan.targets.values()}
    exposes = {t.expose for t in plan.targets.values()}
    assert len(families) >= 3 and len(exposes) >= 3
    assert len(scrypt_calls) == 1


def test_scrypt_runs_once_for_each_distinct_secret_source(scrypt_calls) -> None:
    doc = copy.deepcopy(_world.contract())
    for rule in _gym.expose(doc, "dues")["policy"]["privacy"]["masking"]:
        if rule["column"] == "amount":
            rule["params"] = {
                "secretEnv": "FLUID_DISTORTION_GYM_AMOUNT"
            }  # pragma: allowlist secret
    environ = {
        _keys.DEFAULT_SECRET_ENV: SECRET,
        "FLUID_DISTORTION_GYM_AMOUNT": "another-known-answer-secret-0123456789-abcdef",  # pragma: allowlist secret
    }
    plan = _apply.DistortionPlan.build(doc, environ=environ)
    assert plan is not None
    assert len(scrypt_calls) == 2
