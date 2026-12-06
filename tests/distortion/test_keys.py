# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The distortion secret and the parameters derived from it (``fluid_build.distortion._keys``)."""

from __future__ import annotations

import hashlib
import hmac
import pickle

import pytest

from fluid_build.distortion import _keys as k

SECRET = "0123456789abcdef0123456789abcdef-gym"  # pragma: allowlist secret (36 bytes, a test value)


def _expected(secret: bytes, info: bytes) -> bytes:
    """RFC 5869 HKDF with SHA-256: Extract with the domain tag as salt, then one block of Expand."""
    prk = hmac.new(k.DOMAIN_TAG.encode("ascii"), secret, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def _info(*parts: str) -> bytes:
    out = k.DOMAIN_TAG.encode("ascii")
    for part in parts:
        data = part.encode("utf-8")
        out += len(data).to_bytes(4, "big") + data
    return out


class TestDerive:
    def test_matches_hkdf_extract_then_expand(self):
        key = k.DistortionKey(SECRET.encode())
        assert key.derive("scale/magnitude", "dues.amount") == _expected(
            SECRET.encode(), _info("scale/magnitude", "dues.amount")
        )

    def test_parts_are_length_prefixed_so_joins_cannot_collide(self):
        key = k.DistortionKey(SECRET.encode())
        assert key.derive("permute", "a|b", "c") != key.derive("permute", "a", "b|c")
        assert key.derive("permute", "ab", "") != key.derive("permute", "a", "b")

    def test_parts_are_read_in_nfc(self):
        key = k.DistortionKey(SECRET.encode())
        assert key.derive("permute", "café") == key.derive("permute", "café")

    def test_two_secrets_give_different_parameters(self):
        one = k.DistortionKey(SECRET.encode())
        two = k.DistortionKey((SECRET + "-other").encode())
        assert one.derive("shift", "dates") != two.derive("shift", "dates")

    def test_uniform_is_inside_the_open_unit_interval_and_stable(self):
        key = k.DistortionKey(SECRET.encode())
        values = [key.uniform("scale/magnitude", f"f{i}") for i in range(500)]
        assert all(0.0 < v < 1.0 for v in values)
        assert values == [key.uniform("scale/magnitude", f"f{i}") for i in range(500)]
        assert 0.4 < sum(values) / len(values) < 0.6

    def test_below_stays_in_range(self):
        key = k.DistortionKey(SECRET.encode())
        assert {key.below(3, "shift", str(i)) for i in range(200)} == {0, 1, 2}
        with pytest.raises(ValueError):
            key.below(0, "shift", "x")


class TestSecretHygiene:
    def test_repr_names_no_secret(self):
        key = k.DistortionKey(SECRET.encode(), source=k.SecretSource(env="FLUID_DISTORTION_SECRET"))
        text = repr(key) + str(key)
        assert SECRET not in text
        assert "FLUID_DISTORTION_SECRET" in text

    def test_key_cannot_be_pickled(self):
        key = k.DistortionKey(SECRET.encode())
        with pytest.raises(TypeError):
            pickle.dumps(key)

    def test_key_keeps_no_copy_of_the_secret(self):
        key = k.DistortionKey(SECRET.encode())
        held = [getattr(key, name, None) for name in dir(key) if not name.startswith("__")]
        assert not any(
            isinstance(v, (bytes, str))
            and SECRET.encode() in (v if isinstance(v, bytes) else v.encode())
            for v in held
        )


class TestReadSecret:
    def test_reads_the_default_variable(self):
        key = k.read_key(k.SecretSource(), environ={k.DEFAULT_SECRET_ENV: SECRET})
        assert key.derive("shift", "d") == k.DistortionKey(SECRET.encode()).derive("shift", "d")

    def test_unset_variable_is_refused_naming_the_variable(self):
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.read_key(k.SecretSource(env="GYM_DISTORTION_SECRET"), environ={})
        assert "GYM_DISTORTION_SECRET" in str(err.value)

    def test_short_secret_is_refused_without_repeating_it(self):
        short = "too-short-secret-value"
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.read_key(k.SecretSource(), environ={k.DEFAULT_SECRET_ENV: short})
        assert short not in str(err.value)
        assert str(k.MIN_SECRET_BYTES) in str(err.value)

    def test_keyring_entry_is_read_through_the_store(self):
        calls = []

        def fake_get(entry):
            calls.append(entry)
            return SECRET

        key = k.read_key(k.SecretSource(keyring="distortion.gym"), environ={}, keyring_get=fake_get)
        assert calls == ["distortion.gym"]
        assert key.derive("x") == k.DistortionKey(SECRET.encode()).derive("x")

    def test_missing_keyring_entry_is_refused_naming_the_entry(self):
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.read_key(
                k.SecretSource(keyring="distortion.gym"), environ={}, keyring_get=lambda _e: None
            )
        assert "distortion.gym" in str(err.value)
        assert k.KEYRING_SERVICE in str(err.value)

    def test_secret_is_registered_for_exact_value_redaction(self):
        from fluid_build.observability import secret_redactor as sr

        value = "register-me-" + "q" * 40
        k.read_key(
            k.SecretSource(env="GYM_DISTORTION_SECRET"), environ={"GYM_DISTORTION_SECRET": value}
        )
        assert value not in sr.redact_known_values(f"leaked {value} here")

    def test_a_source_names_one_place(self):
        with pytest.raises(ValueError):
            k.SecretSource(env="A_SECRET", keyring="entry")

    def test_bad_variable_name_is_refused_without_echo(self):
        pasted = "not a name but a pasted secret value"
        with pytest.raises(k.DistortionError) as err:
            k.SecretSource(env=pasted)
        assert pasted not in str(err.value)
