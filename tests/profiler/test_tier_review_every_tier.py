# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The owner's review file on every release tier.

The records are a gym's dues (``tests/profiler/_gym.py``). A coarse profile rounds counts to a
share of their group, merges bins and folds levels; the review file says how far each statistic
it releases lies from the figure measured on the same records. A statistic the profile withholds
is not in it, and no byte of the profile or a bundle holds a distance.
"""

from __future__ import annotations

import json
import stat
from fractions import Fraction

import pytest
import yaml

from fluid_build.cli import main
from fluid_build.profiler import document, review, sources
from tests.profiler import _gym
from tests.profiler.test_tier_distorted import contract, resolve, rows, secret  # noqa: F401

pytestmark = pytest.mark.unit

AMOUNT = "/tables/dues/columns/amount/statistics/0"
CLUB = "/tables/dues/columns/club/statistics/0"


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    (work / "contract.fluid.yaml").write_text(yaml.safe_dump(contract()), encoding="utf-8")
    _gym.write(work, rows())
    return work


@pytest.fixture
def reads(monkeypatch):
    found = []
    real = sources.read_columns

    def counting(*args, **kwargs):
        found.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(sources, "read_columns", counting)
    return found


def _run(*args):
    return main(
        [
            "profile",
            "--allow-non-dp-release",
            "contract.fluid.yaml",
            "--source",
            "dues.ndjson",
            *args,
        ]
    )


def _distances(path):
    body = json.loads(path.read_text())
    return body, {each["at"]: each["relativeDistance"] for each in body["distances"]}


# -- the default path, and when none is written ----------------------------------------------------


def test_a_coarse_profile_writes_a_review_file_beside_it(workspace):
    assert _run("--tier", "coarse", "--out", "p.json") == 0
    path = workspace / "p.inside-review.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    body, found = _distances(path)
    assert set(body) == {"insideOnly", "profileDigest", "distances"}
    assert body["insideOnly"] is True
    assert body["profileDigest"] == document.digest_of((workspace / "p.json").read_bytes())
    assert [each["at"] for each in body["distances"]] == sorted(found)
    assert all(len(text.split(".")[1]) == 6 for text in found.values())


def test_coarse_counts_rounded_and_bins_merged_have_a_distance(workspace):
    assert _run("--tier", "coarse", "--out", "p.json") == 0
    _, found = _distances(workspace / "p.inside-review.json")
    profile = json.loads((workspace / "p.json").read_text())
    columns = profile["tables"]["dues"]["columns"]
    # merged bins: the profile holds at most five bins of a column the contract declares finer
    assert len(columns["amount"]["statistics"][0]["bins"]) - 1 <= 5
    # folded levels: twelve clubs, ten listed and the rest as other
    assert "other" in columns["club"]["statistics"][0]["levels"]
    assert AMOUNT in found and CLUB in found
    assert Fraction(found[CLUB]) > 0


def test_a_statistic_the_coarse_profile_withholds_is_not_in_the_review_file(workspace):
    assert _run("--tier", "coarse", "--out", "p.json") == 0
    _, found = _distances(workspace / "p.inside-review.json")
    profile = json.loads((workspace / "p.json").read_text())
    withheld = [
        each["at"]
        for each in profile["confidentiality"]["sensitiveStatistics"]
        if not review.is_released(resolve(profile, each["at"]))
    ]
    assert withheld, "the gym's coarse profile withholds a sum, an extreme and a null count"
    assert not set(withheld) & set(found)
    assert "/tables/dues/columns/amount/metrics/sum" not in found


def test_a_full_profile_writes_no_review_file_unless_review_out_is_given(workspace):
    assert _run("--tier", "full", "--out", "p.json") == 0
    assert not list(workspace.glob("*.inside-review.json"))
    assert _run("--tier", "full", "--out", "q.json", "--review-out", "mine.inside-review.json") == 0
    body, found = _distances(workspace / "mine.inside-review.json")
    assert body["insideOnly"] is True
    assert body["profileDigest"] == document.digest_of((workspace / "q.json").read_bytes())
    # a count rounded to the base 5 lies a distance from the exact count of the same records, as
    # on a coarse profile
    assert found and any(text != "0.000000" for text in found.values())
    assert all(len(text.split(".")[1]) == 6 for text in found.values())


@pytest.mark.parametrize("tier", ["coarse", "distorted", "coarse,distorted"])
def test_review_out_goes_where_it_says_on_every_tier(workspace, tier):
    assert _run("--tier", tier, "--out", "p.json", "--review-out", "mine.inside-review.json") == 0
    assert (workspace / "mine.inside-review.json").is_file()
    assert not (workspace / "p.inside-review.json").exists()


def test_a_review_out_without_a_tier_is_refused_before_reading_by_name(workspace, reads, capsys):
    assert _run("--out", "p.json", "--review-out", "r.inside-review.json") == 1
    assert "profile_review_needs_tier" in " ".join(capsys.readouterr().out.split())
    assert reads == []
    assert not (workspace / "p.json").exists()


def test_no_tier_and_no_review_out_writes_no_review_file(workspace):
    assert _run("--out", "p.json") == 0
    assert not list(workspace.glob("*.inside-review.json"))


def test_a_coarse_review_path_is_checked_before_reading(workspace, reads, capsys):
    assert _run("--tier", "coarse", "--out", "p.json", "--review-out", "r.txt") == 1
    assert "profile_review_name" in " ".join(capsys.readouterr().out.split())
    assert reads == []


def test_a_coarse_refusal_is_still_before_any_read(workspace, reads, capsys):
    built = contract()
    built["exposes"][0]["contract"]["schema"][2]["type"] = "enum('other', 'a')"
    (workspace / "contract.fluid.yaml").write_text(yaml.safe_dump(built), encoding="utf-8")
    assert _run("--tier", "coarse", "--out", "p.json") == 1
    assert reads == []
    assert not list(workspace.glob("*.inside-review.json"))


def test_a_distorted_review_keeps_its_content(workspace):
    assert _run("--tier", "distorted", "--out", "p.json") == 0
    body, found = _distances(workspace / "p.inside-review.json")
    assert found
    assert any(at.startswith("/tables/dues/columns/amount/") for at in found)
    assert set(body) == {"insideOnly", "profileDigest", "distances"}


def test_both_tiers_list_the_counts_of_a_column_and_the_distortion_of_a_scaled_one(workspace):
    assert _run("--tier", "coarse,distorted", "--out", "p.json") == 0
    _, found = _distances(workspace / "p.inside-review.json")
    assert CLUB in found
    assert any(at.startswith("/tables/dues/columns/amount/") for at in found)


# -- nothing released holds a distance -------------------------------------------------------------


@pytest.mark.parametrize("tier", ["coarse", "distorted", "coarse,distorted"])
def test_no_released_byte_holds_a_distance_or_the_reviews_digest(workspace, tier):
    assert _run("--tier", tier, "--out", "p.json") == 0
    profile = (workspace / "p.json").read_text()
    review_text = (workspace / "p.inside-review.json").read_text()
    body, found = _distances(workspace / "p.inside-review.json")
    assert "insideOnly" not in profile and "inside-review" not in profile
    assert "profileDigest" not in profile and "relativeDistance" not in profile
    assert body["profileDigest"] not in profile
    assert f'"profileDigest": "{body["profileDigest"]}"' in review_text
    for text in found.values():
        assert f'"{text}"' not in profile


def test_a_bundle_of_the_profiles_directory_leaves_the_review_file_out_or_refuses(workspace):
    from fluid_build.forge.core.bundle import write_tgz
    from fluid_build.util.inside_only import InsideOnlyRefused

    assert _run("--tier", "coarse", "--out", "p.json") == 0
    path = workspace / "p.inside-review.json"
    with pytest.raises(InsideOnlyRefused):
        write_tgz(workspace / "a.tgz", {"x/p.inside-review.json": path.read_bytes()})
    with pytest.raises(InsideOnlyRefused):
        write_tgz(workspace / "b.tgz", {"x/notes.json": path.read_bytes()})
    write_tgz(workspace / "c.tgz", {"x/p.json": (workspace / "p.json").read_bytes()})


def test_a_sealed_archive_and_a_release_copy_refuse_a_written_review_file(workspace):
    from fluid_build.cli import _release_archive, _ship_release

    assert _run("--tier", "coarse", "--out", "p.json") == 0
    written = workspace / "p.inside-review.json"
    release = workspace / "release"
    release.mkdir()
    (release / "release.json").write_text("{}", encoding="utf-8")
    (release / "kept.json").write_bytes(written.read_bytes())
    with pytest.raises(_release_archive.ArchiveError, match="inside-only"):
        _release_archive.write_archive(release, str(workspace / "out.tgz"))
    for copy in (
        lambda: _ship_release._copy(written, workspace / "staging" / "x.json"),
        lambda: _ship_release._copy_hashed(written, workspace / "staging" / "y.json"),
        lambda: _ship_release._copy(release / "kept.json", workspace / "staging" / "z.json"),
    ):
        with pytest.raises(_ship_release.ReleaseError, match="inside-only"):
            copy()


# -- the distance of counts ------------------------------------------------------------------------


def _histogram(bins, counts, k=100, **more):
    group = {"group": "", "k": k, "binCounts": list(counts), "status": "F"}
    return {"definition": "marginalHistogram/1", "bins": list(bins), "groups": [group], **more}


def _levels(levels, counts, k=100):
    group = {"group": "", "k": k, "levelCounts": list(counts), "status": "F"}
    return {"definition": "levelHistogram/1", "levels": list(levels), "groups": [group]}


def test_a_rounded_count_is_compared_with_the_measured_one():
    released = _histogram(["0", "10"], [100])
    measured = _histogram(["0", "10"], [120])
    assert review.count_distance(released, measured) == Fraction(20, 120)


def test_merged_bins_are_compared_with_the_sum_of_the_bins_they_hold():
    released = _histogram(["0", "20", "40"], [100, 60])
    measured = _histogram(["0", "10", "20", "30", "40"], [40, 50, 30, 30])
    # 40 + 50 = 90 against 100, and 30 + 30 = 60 against 60
    assert review.count_distance(released, measured) == Fraction(10, 90)


def test_folded_levels_are_compared_with_the_sum_of_the_levels_they_hold():
    released = _levels(["a", "b", "other"], [50, 40, 30])
    measured = _levels(["a", "b", "c", "d"], [50, 40, 10, 10])
    assert review.count_distance(released, measured) == Fraction(10, 20)


def test_a_cell_withheld_on_either_side_adds_no_distance():
    released = _histogram(["0", "10", "20"], [100, None])
    measured = _histogram(["0", "10", "20"], [100, 7])
    assert review.count_distance(released, measured) == 0
    cut = _histogram(["0", "10", "20"], [100, None])
    assert review.count_distance(_histogram(["0", "10", "20"], [100, 70]), cut) == 0


def test_a_statistic_that_cannot_be_matched_is_the_farthest_distance():
    released = _histogram(["0", "15", "30"], [10, 10])
    measured = _histogram(["0", "10", "20", "30"], [5, 5, 10])
    assert review.count_distance(released, measured) == 1
    assert review.count_distance(_levels(["a"], [3]), None) == 1


def test_a_statistic_with_no_count_is_a_distance_of_zero():
    node = {"definition": "sum/1", "status": "F", "value": 5}
    assert review.count_distance(node, node) == 0


def test_only_a_released_statistic_is_released():
    assert review.is_released({"definition": "count/1", "status": "F", "value": 3})
    assert not review.is_released({"definition": "sum/1", "status": "D"})
    assert review.is_released(_levels(["a"], [3]))
    withheld = _levels(["a"], [3])
    withheld["groups"][0]["status"] = "C"
    assert not review.is_released(withheld)


def test_a_distance_is_written_as_the_same_six_places_everywhere():
    assert review.format_distance(Fraction(1, 3)) == "0.333333"
    body = json.loads(review.build("sha256:x", {"/b": Fraction(1), "/a": Fraction(0)}))
    assert [each["at"] for each in body["distances"]] == ["/a", "/b"]
    assert body["insideOnly"] is True


# -- the counts of a distorted release are measured as on every other tier -------------------------


def test_a_distorted_profile_measures_its_counts_exactly_as_every_other_tier_does(workspace):
    # 1203 payments: the count rounded to the base 5 lies a distance from the exact count
    _gym.write(workspace, rows(1203))
    count = "/tables/dues/columns/amount/metrics/count"
    found = {}
    for tier in ("coarse", "distorted", "coarse,distorted"):
        assert _run("--tier", tier, "--out", f"{tier[:3]}.json") == 0
        _, found[tier] = _distances(workspace / f"{tier[:3]}.inside-review.json")
    assert Fraction(found["coarse"][count]) > 0
    assert Fraction(found["distorted"][count]) > 0
    assert found["distorted"][count] == found["coarse"][count]


@pytest.mark.parametrize("tier", ["coarse", "distorted", "coarse,distorted"])
def test_every_tier_lists_each_released_sensitive_statistic(workspace, tier):
    _gym.write(workspace, rows(1203))
    assert _run("--tier", tier, "--out", "p.json") == 0
    _, found = _distances(workspace / "p.inside-review.json")
    released = json.loads((workspace / "p.json").read_text())
    listed = []
    for entry in released["confidentiality"]["sensitiveStatistics"]:
        node = review.resolve(released, entry["at"])
        if node is not None and review.is_released(node):
            listed.append(entry["at"])
    assert listed
    assert [at for at in listed if at not in found] == []
