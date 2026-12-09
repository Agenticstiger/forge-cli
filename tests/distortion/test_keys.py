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
    """The unstretched chain the key used before: HMAC of the raw secret, then one Expand block."""
    prk = hmac.new(k.DOMAIN_TAG.encode("ascii"), secret, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def _info(*parts: str) -> bytes:
    out = k.DOMAIN_TAG.encode("ascii")
    for part in parts:
        data = part.encode("utf-8")
        out += len(data).to_bytes(4, "big") + data
    return out


def _stretched(secret: bytes) -> bytes:
    """RFC 7914 scrypt, with the domain tag as salt: the one key every parameter expands from."""
    return hashlib.scrypt(secret, salt=k.DOMAIN_TAG.encode("ascii"), n=2**14, r=8, p=1, dklen=32)


class TestStretch:
    def test_a_31_byte_secret_is_refused_with_the_hint_and_a_32_byte_one_is_accepted(self):
        short = b"s" * 31
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.DistortionKey(short)
        assert "secrets.token_urlsafe(32)" in str(err.value)
        assert short.decode() not in str(err.value)
        k.DistortionKey(b"s" * 32)

    def test_derive_is_hmac_over_the_scrypt_stretched_secret(self):
        secret = b"gym-known-answer-0123456789abcdef"  # pragma: allowlist secret
        assert len(secret) == 33
        key = k.DistortionKey(secret)
        info = _info("scale/magnitude", "dues.amount")
        want = hmac.new(_stretched(secret), info + b"\x01", hashlib.sha256).digest()
        assert key.derive("scale/magnitude", "dues.amount") == want

    def test_the_derived_key_is_not_the_unstretched_hmac_chain(self):
        key = k.DistortionKey(SECRET.encode())
        old = _expected(SECRET.encode(), _info("shift", "d"))
        assert key.derive("shift", "d") != old


class TestDerive:
    def test_matches_scrypt_then_hkdf_expand(self):
        key = k.DistortionKey(SECRET.encode())
        want = hmac.new(
            _stretched(SECRET.encode()),
            _info("scale/magnitude", "dues.amount") + b"\x01",
            hashlib.sha256,
        ).digest()
        assert key.derive("scale/magnitude", "dues.amount") == want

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
            k.read_key(k.SecretSource(env="FLUID_DISTORTION_GYM"), environ={})
        assert "FLUID_DISTORTION_GYM" in str(err.value)

    def test_short_secret_is_refused_without_repeating_it(self):
        short = "too-short-secret-value"
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.read_key(k.SecretSource(), environ={k.DEFAULT_SECRET_ENV: short})
        assert short not in str(err.value)
        assert str(k.MIN_SECRET_BYTES) in str(err.value)
        assert "secrets.token_urlsafe(32)" in str(err.value)

    def test_an_unset_an_empty_and_a_short_secret_are_refused_with_one_text(self):
        # a contract names the variable, so the refusal must not say which of the three it met
        name = "FLUID_DISTORTION_GYM"
        undecodable = "gym-secret-" + "\udcff" * 30
        texts = set()
        for environ in ({}, {name: ""}, {name: "tiny"}, {name: "a" * 31}, {name: undecodable}):
            with pytest.raises(k.DistortionSecretMissing) as err:
                k.read_key(k.SecretSource(env=name), environ=environ)
            texts.add(str(err.value))
        assert len(texts) == 1
        (text,) = texts
        assert name in text and str(k.MIN_SECRET_BYTES) in text
        assert "secrets.token_urlsafe(32)" in text

    def test_a_missing_an_empty_and_a_short_keyring_entry_are_refused_with_one_text(self):
        texts = set()
        for held in (None, "", "tiny", "a" * 31):
            with pytest.raises(k.DistortionSecretMissing) as err:
                k.read_key(
                    k.SecretSource(keyring="distortion.gym"),
                    environ={},
                    keyring_get=lambda _entry, held=held: held,
                )
            texts.add(str(err.value))
        assert len(texts) == 1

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
            k.SecretSource(env="FLUID_DISTORTION_GYM"), environ={"FLUID_DISTORTION_GYM": value}
        )
        assert value not in sr.redact_known_values(f"leaked {value} here")

    def test_a_source_names_one_place(self):
        with pytest.raises(ValueError):
            k.SecretSource(env="FLUID_DISTORTION_A", keyring="distortion.a")


@pytest.mark.parametrize(
    "name",
    [
        "AWS_SECRET_ACCESS_KEY",  # pragma: allowlist secret (a variable name)
        "GYM_AMOUNT_SECRET",  # pragma: allowlist secret (a variable name)
        "GITHUB_TOKEN",
        "FLUID_DISTORTION_",
        "FLUID_DISTORTION",
        "FLUID_DISTORTIONX",
        "FLUID_DISTORTION_" + "A" * 101,
        "fluid_distortion_gym",
        "not a name but a pasted secret value",  # a secret pasted where the name belongs
    ],
)
def test_a_variable_outside_the_distortion_namespace_is_refused_without_echo(name):
    """The operator's other credentials are not a distortion's to read: a contract that names
    one would turn the output into a guessing oracle for it."""
    with pytest.raises(k.DistortionError) as err:
        k.SecretSource(env=name)
    # One fixed text for every name: it holds no part of what was given.
    assert str(err.value) == (
        "the secret's environment variable must be named FLUID_DISTORTION_ followed by upper "
        "case letters, digits and _ ([A-Z0-9_], 1 to 100 characters); the name given is not "
        "repeated here"
    )


@pytest.mark.parametrize(
    "field, name",
    [
        ("env", "FLUID_DISTORTION_SECRET"),
        ("env", "FLUID_DISTORTION_GYM"),
        ("env", "FLUID_DISTORTION_" + "A" * 100),
        ("keyring", "distortion." + "a" * 117),  # 128 characters, the longest entry
    ],
)
def test_a_source_in_its_namespace_is_accepted(field, name):
    assert getattr(k.SecretSource(**{field: name}), field) == name


@pytest.mark.parametrize(
    "entry",
    ["snowflake.password", "gym-entry", "Distortion.gym", "distortion.", "distortion." + "a" * 118],
)
def test_a_keyring_entry_outside_the_distortion_prefix_is_refused_without_echo(entry):
    calls = []
    with pytest.raises(k.DistortionError) as err:
        k.read_key(
            k.SecretSource(keyring=entry),  # pragma: allowlist secret
            environ={},
            keyring_get=lambda e: calls.append(e) or SECRET,
        )
    assert calls == []
    # One fixed text for every entry: it holds no part of what was given. (For the entry
    # ``distortion.`` the text quotes the prefix, so the whole message is compared, not a part.)
    assert str(err.value) == (
        "the secret's keyring entry must start with 'distortion.' and then use letters, "
        "digits and _ . : -; it must not be a secret or the name of another stored "
        "credential, and the name given is not repeated here"
    )


class TestStretchEdges:
    def test_a_fixed_vector_pins_the_salt_the_cost_and_the_expand_step(self):
        secret = b"gym-known-answer-0123456789abcdef"  # pragma: allowlist secret
        want = (  # a derived test vector, not a secret
            "851c212ad8db6fb05926fb76ed6f1350"  # pragma: allowlist secret
            "500ffd2b293cad6281a38800bf93da34"  # pragma: allowlist secret
        )
        assert k.DistortionKey(secret).derive("scale/magnitude", "dues.amount").hex() == want

    def test_a_secret_that_is_not_utf8_text_is_refused_without_its_value(self):
        text = "gym-secret-" + "\udcff" * 30  # what os.environ holds for undecodable bytes
        with pytest.raises(k.DistortionSecretMissing) as err:
            k.read_key(k.SecretSource(), environ={k.DEFAULT_SECRET_ENV: text})
        assert err.value.__cause__ is None and err.value.__suppress_context__
        assert all("gym-secret" not in str(arg) for arg in err.value.args)

    def test_a_python_without_scrypt_gets_a_named_refusal(self, monkeypatch):
        def missing(*_args, **_kwargs):
            raise ValueError("unsupported")

        monkeypatch.setattr(k.hashlib, "scrypt", missing)
        with pytest.raises(k.DistortionError) as err:
            k.DistortionKey(b"s" * 32)
        assert "scrypt" in str(err.value)
        assert err.value.__suppress_context__
