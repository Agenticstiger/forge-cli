# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The inside-only mark is looked for in the first bytes, and the rest read only for an object."""

from __future__ import annotations

import io
import json

import pytest

from fluid_build.util import inside_only

pytestmark = pytest.mark.unit

MARKED = json.dumps({"insideOnly": True}).encode()


class _Counting(io.BytesIO):
    def __init__(self, data: bytes) -> None:
        super().__init__(data)
        self.taken = 0

    def read(self, size=-1):
        chunk = super().read(size)
        self.taken += len(chunk)
        return chunk


def _entry(data: bytes) -> _Counting:
    body = _Counting(data)
    inside_only.check_entry("x/blob.bin", len(data), lambda: body)
    return body


def test_a_large_entry_that_is_not_an_object_is_read_for_its_first_bytes_only():
    body = _entry(b"x" * (6 * 1024 * 1024))
    assert body.taken <= 8192


def test_a_large_array_is_read_for_its_first_bytes_only():
    body = _entry(b"[" + b"1," * (2 * 1024 * 1024) + b"1]")
    assert body.taken <= 8192


@pytest.mark.parametrize("lead", [b"", b"\xef\xbb\xbf", b" \n\t", b"\xef\xbb\xbf" + b" " * 10000])
def test_a_marked_object_is_refused_after_a_mark_and_whitespace(lead):
    data = lead + MARKED
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_entry("x/blob.bin", len(data), lambda: io.BytesIO(data))


def test_a_marked_object_with_a_long_body_is_refused():
    data = json.dumps({"pad": "p" * 100000, "insideOnly": True}).encode()
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_entry("x/blob.bin", len(data), lambda: io.BytesIO(data))


def test_an_object_over_the_cap_is_not_parsed():
    data = b'{"insideOnly": true, "pad": "' + b"p" * (8 * 1024 * 1024) + b'"}'
    inside_only.check_entry("x/blob.bin", len(data), lambda: io.BytesIO(data))
    inside_only.check_entry("x/blob.bin", 10, lambda: io.BytesIO(data))  # a size that lies


def test_a_file_of_whitespace_only_is_not_marked(tmp_path):
    path = tmp_path / "blank.txt"
    path.write_bytes(b" " * (3 * 1024 * 1024))
    inside_only.check_file(path)


def test_check_file_refuses_a_marked_file_by_its_mark(tmp_path):
    path = tmp_path / "notes.txt"
    path.write_bytes(b"\xef\xbb\xbf\n" + MARKED)
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_file(path)


_TEMP_NAMES = [
    "..p.inside-review.json.4242.pending.4242.tmp",
    ".p.inside-review.json.4242.pending",
    "P.INSIDE-REVIEW.JSON.bak",
]


@pytest.mark.parametrize("name", _TEMP_NAMES)
def test_a_pending_or_temporary_copy_of_a_review_is_refused_by_its_name(tmp_path, name):
    path = tmp_path / name
    path.write_bytes(b'{"insideOnly": tru')  # truncated: the content check cannot see the mark
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_file(path)
    with pytest.raises(inside_only.InsideOnlyRefused):
        inside_only.check_entry(f"x/{name}", 18, lambda: io.BytesIO(b'{"insideOnly": tru'))


@pytest.mark.parametrize("name", _TEMP_NAMES)
def test_a_release_refuses_to_copy_a_pending_or_temporary_copy_of_a_review(tmp_path, name):
    from fluid_build.cli import _ship_release

    src = tmp_path / name
    src.write_bytes(b'{"insideOnly": tru')
    with pytest.raises(_ship_release.ReleaseError, match="inside-only"):
        _ship_release._copy(src, tmp_path / "rel" / "copied")
    assert not (tmp_path / "rel").exists()
