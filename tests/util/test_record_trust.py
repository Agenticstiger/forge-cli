# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A run record is evidence only if this machine's own key vouches for it."""

from __future__ import annotations

import json
import os
import stat
import time

import pytest

from fluid_build.paths import user_store_dir
from fluid_build.util import record_trust
from fluid_build.util.record_trust import (
    RecordTrustError,
    can_keep,
    is_trusted,
    latest,
    remember_latest,
    sign,
)

RECORD = {"run_id": "bed-watering", "facets": {"note": {"path": "s3://garden/beds/1", "count": 3}}}
posix = pytest.mark.skipif(os.name == "nt", reason="uid and mode checks are POSIX only")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FLUID_USER_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(record_trust, "_warned_unsigned", False)
    return tmp_path / "home"


def _folder():
    return user_store_dir().parent / "trust"


def test_a_signed_record_is_trusted_and_survives_a_round_trip_through_json():
    signed = sign(RECORD)
    assert signed["trust"]["alg"] == "hmac-sha256" and "trust" not in RECORD
    assert is_trusted(signed)
    assert is_trusted(json.loads(json.dumps(signed)))
    assert is_trusted(sign(signed))  # signing again replaces the field


def test_verifying_never_creates_the_key(home):
    assert not is_trusted(RECORD)
    assert not is_trusted({**RECORD, "trust": {"alg": "hmac-sha256", "mac": "0" * 64}})
    assert not home.exists()


def test_the_key_is_made_by_the_first_sign_and_kept(home):
    sign(RECORD)
    key = (_folder() / "record.key").read_bytes()
    sign(RECORD)
    assert (_folder() / "record.key").read_bytes() == key and len(key) == 32
    assert [p.name for p in _folder().iterdir()] == ["record.key"]


@posix
def test_the_folder_and_the_key_are_owner_only():
    sign(RECORD)
    assert stat.S_IMODE(_folder().stat().st_mode) == 0o700
    assert stat.S_IMODE((_folder() / "record.key").stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "tamper",
    [
        lambda r: r["facets"]["note"].update(path="s3://garden/beds/2"),
        lambda r: r["facets"]["note"].update(count=4),
        lambda r: r.update(extra=1),
        lambda r: r.pop("facets"),
    ],
)
def test_a_tampered_record_is_not_trusted(tamper):
    signed = json.loads(json.dumps(sign(RECORD)))
    tamper(signed)
    assert not is_trusted(signed)


@pytest.mark.parametrize(
    "field",
    [
        None,
        "x",
        {},
        {"alg": "md5", "mac": "0" * 64},
        {"alg": "hmac-sha256", "mac": "zz"},
        {"alg": "hmac-sha256"},
    ],
)
def test_a_missing_or_malformed_field_is_not_trusted(field):
    signed = sign(RECORD)
    if field is None:
        signed.pop("trust")
    else:
        signed["trust"] = field
    assert not is_trusted(signed)
    assert not is_trusted("not a record")


def test_a_record_signed_under_another_home_is_not_trusted(tmp_path, monkeypatch):
    signed = sign(RECORD)
    monkeypatch.setenv("FLUID_USER_HOME", str(tmp_path / "elsewhere"))
    sign({"other": 1})  # that machine has a key of its own
    assert not is_trusted(signed)


@posix
def test_a_key_folder_that_others_can_reach_is_refused_and_nothing_is_trusted():
    signed = sign(RECORD)
    _folder().chmod(0o755)
    with pytest.raises(RecordTrustError, match="0700"):
        sign(RECORD)
    assert not is_trusted(signed)


@posix
def test_a_key_file_that_others_can_reach_is_refused():
    signed = sign(RECORD)
    (_folder() / "record.key").chmod(0o644)
    with pytest.raises(RecordTrustError, match="0600"):
        sign(RECORD)
    assert not is_trusted(signed)


@posix
def test_a_key_folder_that_is_a_link_is_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    _folder().parent.mkdir(parents=True)
    _folder().symlink_to(real)
    with pytest.raises(RecordTrustError, match="is a link"):
        sign(RECORD)
    assert not (real / "record.key").exists()


@posix
def test_a_key_file_that_is_a_link_is_refused(tmp_path):
    sign(RECORD)
    other = tmp_path / "other.key"
    other.write_bytes(b"k" * 32)
    other.chmod(0o600)
    (_folder() / "record.key").unlink()
    (_folder() / "record.key").symlink_to(other)
    with pytest.raises(RecordTrustError):
        sign(RECORD)


@posix
def test_a_key_folder_of_another_account_is_refused(monkeypatch):
    sign(RECORD)
    monkeypatch.setattr(os, "getuid", lambda: os.stat(_folder()).st_uid + 1)
    with pytest.raises(RecordTrustError, match="another account"):
        sign(RECORD)


@posix
def test_a_key_that_cannot_be_made_gives_the_record_back_unsigned_with_one_warning(home, caplog):
    home.mkdir(mode=0o500)
    if os.access(home, os.W_OK):
        pytest.skip("the folder stays writable (running as root)")
    try:
        with caplog.at_level("WARNING", logger=record_trust.LOG.name):
            first, second = sign(RECORD), sign(RECORD)
    finally:
        home.chmod(0o700)
    assert "trust" not in first and first == second == RECORD
    assert [r.levelname for r in caplog.records].count("WARNING") == 1
    assert not is_trusted(first)


# --- the latest record id this machine signed, per scope -------------------------------------


def test_the_latest_id_is_kept_per_scope_and_only_ever_rises():
    assert latest("a") is None
    assert remember_latest("a", "02") and latest("a") == "02"
    assert remember_latest("a", "01") and latest("a") == "02"  # a lower id changes nothing
    assert remember_latest("a", "03") and latest("a") == "03"
    assert latest("b") is None
    assert [p.name for p in _folder().iterdir() if p.name.startswith(".")] == []  # no temp left


def test_reading_the_latest_id_never_creates_anything(home):
    assert latest("a") is None
    assert not home.exists()


@posix
def test_the_mark_file_is_owner_only():
    remember_latest("a", "02")
    (mark,) = _folder().glob("latest-*.json")
    assert stat.S_IMODE(mark.stat().st_mode) == 0o600


def test_a_mark_that_was_edited_or_belongs_to_another_scope_or_key_is_no_mark(
    tmp_path, monkeypatch
):
    remember_latest("a", "02")
    (mark,) = _folder().glob("latest-*.json")
    saved = mark.read_text()
    edited = json.loads(saved)
    edited["run_id"] = "01"
    mark.write_text(json.dumps(edited))
    assert latest("a") is None
    mark.write_text(saved)
    assert latest("a") == "02"
    mark.rename(mark.with_name(mark.name.replace(mark.name[7:39], "0" * 32)))  # as another scope's
    assert latest("a") is None
    monkeypatch.setenv("FLUID_USER_HOME", str(tmp_path / "elsewhere"))
    assert latest("a") is None


def test_no_mark_is_kept_when_no_key_can_be_made(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv("FLUID_USER_HOME", str(blocker / "home"))
    assert remember_latest("a", "02") is False and latest("a") is None


def test_can_keep_makes_the_key_and_proves_a_file_can_be_written_beside_it():
    assert can_keep() is True
    assert (_folder() / "record.key").exists()
    assert [p.name for p in _folder().iterdir()] == ["record.key"]  # the probe is gone


@posix
def test_can_keep_is_false_when_the_folder_cannot_be_written(home):
    sign(RECORD)
    _folder().chmod(0o500)
    try:
        if os.access(_folder(), os.W_OK):
            pytest.skip("the folder stays writable (running as root)")
        assert can_keep() is False
    finally:
        _folder().chmod(0o700)


def test_can_keep_is_false_when_no_key_can_be_made(tmp_path, monkeypatch):
    blocker = tmp_path / "a-file"
    blocker.write_text("x")
    monkeypatch.setenv("FLUID_USER_HOME", str(blocker / "home"))
    assert can_keep() is False


def test_two_writers_of_one_mark_are_serialised_by_a_lock_file(monkeypatch):
    remember_latest("a", "02")
    (mark,) = _folder().glob("latest-*.json")
    lock = mark.with_name(f".{mark.name}.lock")
    lock.write_text("")
    monkeypatch.setattr(record_trust, "_LOCK_WAIT", 0.2)
    assert remember_latest("a", "09") is False and latest("a") == "02"  # held: not overtaken
    os.utime(lock, (1, 1))  # a writer that died long ago
    assert remember_latest("a", "09") is True and latest("a") == "09"
    assert not lock.exists()


def test_a_record_nested_too_deep_to_check_is_not_trusted():
    deep = {"trust": {"alg": "hmac-sha256", "mac": "0" * 64}, "a": None}
    node = deep
    for _ in range(100_000):
        node["a"] = {"a": None}
        node = node["a"]
    sign({})
    assert is_trusted(deep) is False


def test_a_lock_dated_in_the_future_is_taken_over(monkeypatch):
    remember_latest("a", "02")
    (mark,) = _folder().glob("latest-*.json")
    lock = mark.with_name(f".{mark.name}.lock")
    lock.write_text("")
    future = time.time() + 3600  # left behind before the clock went back
    os.utime(lock, (future, future))
    monkeypatch.setattr(record_trust, "_LOCK_WAIT", 0.2)
    assert remember_latest("a", "09") is True and latest("a") == "09"


def test_a_signed_document_of_another_kind_is_no_mark():
    remember_latest("a", "02")
    (mark,) = _folder().glob("latest-*.json")
    mark.write_text(json.dumps(sign({"scope": "a", "run_id": "02"})))  # signed, but no mark
    assert latest("a") is None
