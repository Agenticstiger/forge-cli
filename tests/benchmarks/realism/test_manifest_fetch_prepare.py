# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Manifests, fetching by digest and preparing tables, on a fake archive: no network."""

from __future__ import annotations

import copy
import gzip
import hashlib
import io
import json
import random
import stat
import zipfile

import pytest

from benchmarks.realism import fetch, manifest, prepare


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


PLANTS = b"plant;bed;height;sun;shade\nfern;east;12;0;1\nrose;west;40;1;0\nfern;west;8;0;1\nlily (white);east;30;1;0\n"
BEDS = b"bed,height,sun,shade\nnorth,5,1,0\nsouth,90,0,1\n"


def _zip(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries:
            if isinstance(name, zipfile.ZipInfo):
                archive.writestr(name, data)
            else:
                archive.writestr(name, data)
    return buffer.getvalue()


INNER = _zip([("beds.csv", BEDS)])
ARCHIVE = _zip([("plants.csv", PLANTS), ("inner.arc", INNER), ("../escape.csv", b"x")])


def _doc(archive=ARCHIVE, role="development"):
    return {
        "format": "realism-manifest/1",
        "role": role,
        "tables": [
            {
                "name": "garden",
                "credit": {
                    "title": "Garden",
                    "creators": ["A. Gardener"],
                    "year": 2020,
                    "publisher": "A library",
                    "doi": "10.1234/garden",
                    "licence": "CC BY 4.0",
                    "licenceUrl": "https://creativecommons.org/licenses/by/4.0/",
                },
                "archive": {
                    "url": "https://example.org/garden.archive",
                    "sha256": _sha(archive),
                    "maxBytes": 100000,
                },
                "files": {
                    "plants": {
                        "path": ["plants.csv"],
                        "sha256": _sha(PLANTS),
                        "maxBytes": 10000,
                        "format": "csv",
                        "delimiter": ";",
                        "header": True,
                    },
                },
                "split": {"kind": "shuffle", "file": "plants", "seed": 5, "profileShare": 0.5},
                "categoryValues": {"lily (white)": "lily"},
                "columns": [
                    {"name": "plant", "source": "plant", "kind": "category"},
                    {"name": "bed", "source": 1, "kind": "category", "levels": ["east", "west"]},
                    {"name": "height", "source": "height", "kind": "number", "range": [0, 100]},
                    {
                        "name": "light",
                        "source": {"oneHot": ["sun", "shade"]},
                        "kind": "category",
                        "levels": ["sun", "shade"],
                    },
                ],
                "target": "bed",
            }
        ],
    }


def _write(tmp_path, doc, name="m.json"):
    path = tmp_path / name
    path.write_text(json.dumps(doc))
    return path


class _Response:
    def __init__(self, status, body):
        self.status_code = status
        self.body = body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def iter_bytes(self, size):
        for i in range(0, len(self.body), 7):
            yield self.body[i : i + 7]


class _Client:
    def __init__(self, status=200, body=ARCHIVE):
        self.status, self.body, self.calls = status, body, []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def stream(self, method, url):
        self.calls.append((method, url))
        return _Response(self.status, self.body)


def _refuse():
    raise AssertionError("the network was used")


def test_the_committed_development_manifest_loads():
    loaded = manifest.load()
    assert loaded.role == "development" and not loaded.sealed
    assert [t.name for t in loaded.tables] == ["adult", "bank"]
    for table in loaded.tables:
        assert table.credit["licence"] == "CC BY 4.0" and table.credit["doi"].startswith(
            "10.24432/"
        )
        assert table.url.startswith("https://archive.ics.uci.edu/")
    assert len(loaded.table("bank").files["full"].path) == 2


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda t: t["archive"].update(url="http://example.org/x.archive"), "archive/url"),
        (lambda t: t["files"]["plants"].update(path=["../plants.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["a/b.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["a\\b.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=[" plants.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["plants.csv "]), "path"),
        (lambda t: t["files"]["plants"].update(path=["plant\tlist.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["plant\u00a0list.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["plant\nlist.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=[".plants.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(path=["-plants.csv"]), "path"),
        (lambda t: t["files"]["plants"].update(sha256="ABC"), "sha256"),
        (lambda t: t["columns"][3].update(levels=["sun"]), "one level per field"),
        (lambda t: t["columns"][2].pop("range"), "declared range"),
        (lambda t: t.update(target="height"), "not a category"),
        (lambda t: t["files"]["plants"].update(header=False), "needs a header"),
        (lambda t: t["columns"].append({"name": "id", "source": 0, "kind": "category"}), "row key"),
        (lambda t: t["split"].update(file="missing"), "no file"),
    ],
)
def test_a_manifest_that_breaks_a_rule_is_refused(tmp_path, change, message):
    doc = _doc()
    change(doc["tables"][0])
    with pytest.raises(manifest.ManifestError, match=message):
        manifest.load(_write(tmp_path, doc))


def test_fetch_keeps_the_archive_only_when_its_digest_matches(tmp_path):
    table = manifest.load(_write(tmp_path, _doc())).tables[0]
    client = _Client()
    path = fetch.fetch(table, tmp_path / "cache", client=lambda: client)
    assert path.read_bytes() == ARCHIVE and stat.S_IMODE(path.stat().st_mode) == 0o600
    assert client.calls == [("GET", "https://example.org/garden.archive")]
    # a good cached copy is hashed again and used without the network
    assert fetch.fetch(table, tmp_path / "cache", client=_refuse) == path
    # a damaged copy is fetched again
    path.write_bytes(b"damaged")
    assert fetch.fetch(table, tmp_path / "cache", client=lambda: _Client()).read_bytes() == ARCHIVE


@pytest.mark.parametrize(
    "client, message",
    [
        (_Client(body=ARCHIVE + b"x"), "sha256"),
        (_Client(status=404), "answered 404"),
        (_Client(body=b"x" * 100001), "over 100000 bytes"),
    ],
)
def test_a_bad_download_leaves_nothing_behind(tmp_path, client, message):
    table = manifest.load(_write(tmp_path, _doc())).tables[0]
    with pytest.raises(fetch.FetchError, match=message):
        fetch.fetch(table, tmp_path / "cache", client=lambda: client)
    assert list((tmp_path / "cache").iterdir()) == []


def test_a_transport_error_is_a_fetch_error(tmp_path):
    table = manifest.load(_write(tmp_path, _doc())).tables[0]

    def broken():
        raise ConnectionError("down")

    with pytest.raises(fetch.FetchError, match="ConnectionError"):
        fetch.fetch(table, tmp_path / "cache", client=broken)


def _spec(path, data, fmt="csv", max_bytes=10000, **more):
    raw = {"path": path, "sha256": _sha(data), "maxBytes": max_bytes, "format": fmt, **more}
    return manifest._file("f", raw, "t/files/f")


def test_members_are_read_by_name_through_a_nested_archive(tmp_path):
    archive = tmp_path / "a.arc"
    archive.write_bytes(ARCHIVE)
    assert fetch.read_member(archive, _spec(["inner.arc", "beds.csv"], BEDS), "t") == BEDS
    with pytest.raises(fetch.FetchError, match="no member"):
        fetch.read_member(archive, _spec(["missing.csv"], BEDS), "t")
    with pytest.raises(fetch.FetchError, match="sha256"):
        fetch.read_member(archive, _spec(["plants.csv"], BEDS), "t")
    with pytest.raises(fetch.FetchError, match="claims more than"):
        fetch.read_member(archive, _spec(["plants.csv"], PLANTS, max_bytes=10), "t")


def test_a_link_a_directory_and_a_repeated_name_are_refused(tmp_path):
    link = zipfile.ZipInfo("plants.csv")
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    folder = zipfile.ZipInfo("beds/")
    archive = tmp_path / "a.arc"
    archive.write_bytes(_zip([(link, b"/etc/passwd"), (folder, b"")]))
    with pytest.raises(fetch.FetchError, match="is a link"):
        fetch.read_member(archive, _spec(["plants.csv"], b"/etc/passwd"), "t")
    with pytest.raises(fetch.FetchError, match="is a directory"):
        fetch.read_member(archive, _spec(["beds/"], b""), "t")
    twice = tmp_path / "b.arc"
    with pytest.warns(UserWarning):
        twice.write_bytes(_zip([("plants.csv", PLANTS), ("plants.csv", b"other")]))
    with pytest.raises(fetch.FetchError, match="appears 2 times"):
        fetch.read_member(twice, _spec(["plants.csv"], PLANTS), "t")


def test_a_gzip_member_is_bounded_and_checked_after_the_gzip_layer(tmp_path):
    packed = gzip.compress(BEDS, mtime=0)
    archive = tmp_path / "a.arc"
    archive.write_bytes(_zip([("beds.csv.gz", packed)]))
    spec = _spec(["beds.csv.gz"], packed, fmt="csv.gz", gunzippedSha256=_sha(BEDS))
    assert fetch.read_member(archive, spec, "t") == BEDS
    bomb = gzip.compress(b"a" * 50000, mtime=0)
    archive.write_bytes(_zip([("beds.csv.gz", bomb)]))
    small = _spec(["beds.csv.gz"], bomb, fmt="csv.gz", max_bytes=len(bomb) + 1)
    with pytest.raises(fetch.FetchError, match="after gzip"):
        fetch.read_member(archive, small, "t")
    archive.write_bytes(_zip([("beds.csv.gz", packed)]))
    wrong = _spec(["beds.csv.gz"], packed, fmt="csv.gz", gunzippedSha256=_sha(b"x"))
    with pytest.raises(fetch.FetchError, match="after gzip"):
        fetch.read_member(archive, wrong, "t")


def _prepared(tmp_path, doc):
    table = manifest.load(_write(tmp_path, doc)).tables[0]
    archive = tmp_path / "a.arc"
    archive.write_bytes(ARCHIVE)
    members = {
        key: fetch.read_member(archive, spec, table.name) for key, spec in table.files.items()
    }
    return table, prepare.split(table, members)


def test_a_shuffle_split_folds_one_hot_columns_and_maps_values(tmp_path):
    table, (train, holdout) = _prepared(tmp_path, _doc())
    rows = [
        ["fern", "east", 12, "shade"],
        ["rose", "west", 40, "sun"],
        ["fern", "west", 8, "shade"],
        ["lily", "east", 30, "sun"],
    ]
    order = list(range(4))
    random.Random(5).shuffle(order)
    assert train == [rows[i] for i in sorted(order[:2])]
    assert holdout == [rows[i] for i in sorted(order[2:])]
    done = prepare.write(table, train, holdout, tmp_path / "out")
    assert done.rows == {"train": 2, "holdout": 2}
    schema = json.loads(done.schema.read_text())
    assert schema["columns"][0] == {
        "name": "plant",
        "kind": "category",
        "levels": ["fern", "lily", "rose"],
    }
    contract = done.contract.read_text()
    assert "enum('fern','lily','rose')" in contract and '">= 0 and <= 100"' in contract
    assert done.train.read_text().splitlines()[0] == "id,plant,bed,height,light"
    assert stat.S_IMODE(done.train.stat().st_mode) == 0o600


@pytest.mark.parametrize(
    "body, change, message",
    [
        (
            b"plant;bed;height;sun;shade\nfern;east;120;0;1\nrose;west;4;1;0\n",
            None,
            "outside the declared range",
        ),
        (
            b"plant;bed;height;sun;shade\nfern;north;12;0;1\nrose;west;4;1;0\n",
            None,
            "does not declare",
        ),
        (b"plant;bed;height;sun;shade\nfern;east;12;1;1\nrose;west;4;1;0\n", None, "exactly one 1"),
        (
            b"plant;bed;height;sun;shade\nfern;east;1.5;0;1\nrose;west;4;1;0\n",
            None,
            "not an integer",
        ),
        (b"plant;bed;height;sun;shade\nfern;east;12;0\nrose;west;4;1;0\n", None, "fields"),
        (b"plant;bed;height;sun\nfern;east;12;0\n", None, "header names 'shade' 0 times"),
    ],
)
def test_rows_that_break_a_rule_are_refused_by_position(tmp_path, body, change, message):
    archive = _zip([("plants.csv", body)])
    doc = _doc(archive)
    doc["tables"][0]["files"]["plants"]["sha256"] = _sha(body)
    table = manifest.load(_write(tmp_path, doc)).tables[0]
    path = tmp_path / "a.arc"
    path.write_bytes(archive)
    members = {"plants": fetch.read_member(path, table.files["plants"], "garden")}
    with pytest.raises(prepare.PrepareError, match=message) as refused:
        prepare.split(table, members)
    assert "fern" not in str(refused.value) and "north" not in str(refused.value)


def test_a_files_split_and_a_sealed_role(tmp_path):
    doc = copy.deepcopy(_doc(role="sealed"))
    t = doc["tables"][0]
    t["files"]["beds"] = {
        "path": ["inner.arc", "beds.csv"],
        "sha256": _sha(BEDS),
        "maxBytes": 10000,
        "format": "csv",
        "header": True,
    }
    t["split"] = {"kind": "files", "profile": "plants", "holdout": "beds"}
    t["columns"] = [
        {"name": "bed", "source": "bed", "kind": "category"},
        {"name": "height", "source": "height", "kind": "number", "range": [0, 100]},
        {
            "name": "light",
            "source": {"oneHot": ["sun", "shade"]},
            "kind": "category",
            "levels": ["sun", "shade"],
        },
    ]
    t["target"] = "light"
    loaded = manifest.load(_write(tmp_path, doc))
    assert loaded.sealed
    table, (train, holdout) = _prepared(tmp_path, doc)
    assert len(train) == 4 and holdout == [["north", 5, "sun"], ["south", 90, "shade"]]


def test_an_xls_member_reads_its_header_row(tmp_path):
    xlwt = pytest.importorskip("xlwt")
    pytest.importorskip("xlrd")
    book = xlwt.Workbook()
    sheet = book.add_sheet("data")
    rows = [["", "X1", "X2"], ["ID", "AMOUNT", "PAID"], [1, 2000.0, "yes"], [2, 35.0, "no"]]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            sheet.write(r, c, value)
    buffer = io.BytesIO()
    book.save(buffer)
    spec = _spec(["d.xls"], buffer.getvalue(), fmt="xls", headerRow=1)
    header, data = prepare.parse(buffer.getvalue(), spec, "t")
    assert header == ["ID", "AMOUNT", "PAID"]
    assert data == [["1", "2000", "yes"], ["2", "35", "no"]]


def test_a_member_named_with_spaces_is_fetched_and_prepared_through_the_xls_path(tmp_path):
    xlwt = pytest.importorskip("xlwt")
    pytest.importorskip("xlrd")
    book = xlwt.Workbook()
    sheet = book.add_sheet("data")
    rows = [line.split(";") for line in PLANTS.decode().splitlines()]
    for r, row in enumerate(rows):
        for c, value in enumerate(row):
            sheet.write(r, c, int(value) if value.isdigit() else value)
    buffer = io.BytesIO()
    book.save(buffer)
    xls = buffer.getvalue()
    archive = _zip([("garden plot list.xls", xls)])
    doc = _doc(archive)
    doc["tables"][0]["files"]["plants"] = {
        "path": ["garden plot list.xls"],
        "sha256": _sha(xls),
        "maxBytes": 100000,
        "format": "xls",
        "headerRow": 0,
    }
    table = manifest.load(_write(tmp_path, doc)).tables[0]
    path = fetch.fetch(table, tmp_path / "cache", client=lambda: _Client(body=archive))
    members = {key: fetch.read_member(path, spec, table.name) for key, spec in table.files.items()}
    assert members["plants"] == xls
    train, holdout = prepare.split(table, members)
    assert sorted(train + holdout) == sorted(
        [
            ["fern", "east", 12, "shade"],
            ["rose", "west", 40, "sun"],
            ["fern", "west", 8, "shade"],
            ["lily", "east", 30, "sun"],
        ]
    )
