# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A release whose request holds no weights is the release it was before weights were read.

Each case draws a release of the fixtures with a fixed seed and builds its record, and the sha256
of the profile's bytes and of the record's bytes (as :func:`~fluid_build.profiler.dp.record.
write_record` writes them) must equal the digests the release made before the budget could be
split by weights. The versions a record names are those of the installed packages, so they are
set to fixed text before the digest is taken; every other byte is the release's own.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from typing import Any, Callable, Dict, Tuple

import pytest

from fluid_build.profiler.dp import follow_release as fr
from fluid_build.profiler.dp import release
from fluid_build.profiler.dp.record import ReleaseRecord
from tests.profiler._fake_backend import FakeBackend
from tests.profiler.dp import _follow_data as fd
from tests.profiler.dp import _garden_data as garden
from tests.profiler.dp import _gym_data as gym
from tests.profiler.dp import _release_data as data
from tests.profiler.dp import _release_run as run

pytestmark = pytest.mark.unit

pytest.importorskip("flux_stats.noise")

PRODUCER = "https://example.test/producer"
REQUEST_BYTES = b"the request a release was made from\n"
VERSIONS = {"forge-cli": "pinned", "flux-stats": "pinned", "opendp": None}


def _record_bytes(record: ReleaseRecord) -> bytes:
    pinned = replace(record, versions=VERSIONS)
    text = json.dumps(pinned.to_document(), sort_keys=True, indent=2, ensure_ascii=False) + "\n"
    return text.encode("utf-8")


def _digests(canonical: bytes, record: ReleaseRecord) -> Tuple[str, str]:
    return (
        hashlib.sha256(canonical).hexdigest(),
        hashlib.sha256(_record_bytes(record)).hexdigest(),
    )


def _single(plan: release.ReleasePlan, drawn: release.Release) -> Tuple[str, str]:
    record = release.build_record(
        plan, drawn, run.SEED, request_bytes=REQUEST_BYTES, contract_digest=None
    )
    return _digests(drawn.canonical, record)


def _follow(plan: fr.FollowReleasePlan, drawn: fr.FollowRelease, seed: bytes) -> Tuple[str, str]:
    record = fr.build_follow_record(
        plan, drawn, seed, request_bytes=REQUEST_BYTES, contract_digest=None
    )
    return _digests(drawn.canonical, record)


def _orders_keyed() -> Tuple[str, str]:
    plan = run.keyed_plan()
    drawn = run.draw(
        plan,
        data.orders(),
        cliques=None,
        select=run.choose,
        structure=run.keep,
        producer=PRODUCER,
    )
    return _single(plan, drawn)


def _orders_rows() -> Tuple[str, str]:
    plan = run.rows_plan(rho="0.25")
    drawn = run.draw(plan, data.orders(), producer=PRODUCER)
    return _single(plan, drawn)


def _loans_dates_and_nulls() -> Tuple[str, str]:
    from tests.profiler import test_release_dates_nulls as loans

    plan = loans._plan()
    backend = FakeBackend()
    encoded = release.encode_rows(plan, loans._columns(loans.loans(), loans.LOAN_COLUMNS), backend)
    drawn = release.draw(plan, encoded, run.SEED, backend, cliques=(), producer=PRODUCER)
    return _single(plan, drawn)


def _accounts_followed() -> Tuple[str, str]:
    backend = FakeBackend()
    plan = fd.plan(backend, asked=fd.request(backend, rich=True))
    drawn = fd.draw(
        plan, fd.tables(), backend, select=run.choose, structure=run.keep, producer=PRODUCER
    )
    return _follow(plan, drawn, fd.SEED)


def _gym_history() -> Tuple[str, str]:
    plan = gym.follow_plan(gym.request(history={}, null_counts=("access",)))
    drawn, _ = gym.draw(plan)
    return _follow(plan, drawn, gym.SEED)


def _garden_references() -> Tuple[str, str]:
    plan = garden.follow_plan()
    drawn, _ = garden.draw(plan)
    return _follow(plan, drawn, garden.SEED)


def _capped(cap: int, case: Callable[[], Tuple[str, str]]) -> Tuple[str, str]:
    """*case* drawn with a cell cap of *cap*, which leaves the last added parts out."""
    from fluid_build.profiler.dp import selection

    held = selection.MOST_RELEASE_CELLS
    selection.MOST_RELEASE_CELLS = cap
    try:
        return case()
    finally:
        selection.MOST_RELEASE_CELLS = held


def _gym_queries_single() -> Tuple[str, str]:
    pytest.importorskip("sqlglot")
    pytest.importorskip("duckdb")
    from fluid_build.profiler import sources
    from tests.profiler.dp import _gym_queries as gq

    backend = FakeBackend()
    asked = gq.asked(gq.PLUS_ROWS, gq.FULL_PLUS_VIEW, gq.FULL_BY_TIER_QUERY)
    plan = release.plan_release(
        gym.CONTRACT,
        backend.read_request(json.dumps(asked), name="gym.profile-request.yml"),
        backend,
        unit=gym.TABLE,
        rho=release.parse_rho("1"),
    )
    rows = gym.versions()
    read = sources.SourceColumns(
        description="rows",
        row_count=len(rows),
        values={name: [row[name] for row in rows] for name in gym.VERSION_COLUMNS},
    )
    encoded = release.encode_rows(plan, read, backend)
    drawn = release.draw(plan, encoded, gym.SEED, backend, cliques=(), producer=PRODUCER)
    record = release.build_record(
        plan, drawn, gym.SEED, request_bytes=REQUEST_BYTES, contract_digest=None
    )
    return _digests(drawn.canonical, record)


def _gym_queries_followed() -> Tuple[str, str]:
    pytest.importorskip("sqlglot")
    pytest.importorskip("duckdb")
    from tests.profiler.dp import _gym_queries as gq

    plan = gym.follow_plan(gq.asked(*gq.EVERY, history={}))
    drawn, _ = gym.draw(plan)
    return _follow(plan, drawn, gym.SEED)


CASES: Dict[str, Callable[[], Tuple[str, str]]] = {
    "loans with the cell cap leaving a column out": lambda: _capped(232, _loans_dates_and_nulls),
    "gym queries of one table": _gym_queries_single,
    "gym history and queries followed": _gym_queries_followed,
    "gym history and queries followed, the cap leaving queries out": lambda: _capped(
        249, _gym_queries_followed
    ),
    "orders keyed, cliques chosen": _orders_keyed,
    "orders by row": _orders_rows,
    "loans with date pairs and nullable columns": _loans_dates_and_nulls,
    "accounts followed, with relationships, links, ranks and clique columns": _accounts_followed,
    "gym history with a null count": _gym_history,
    "garden history that writes a public table whole": _garden_references,
}

#: The digests the release made before any weight was read: ``(profile, record)``.
PINNED: Dict[str, Tuple[str, str]] = {
    "gym history and queries followed": (
        "273e93c4ef7ebaa7967dd4097c9fc7015885366465c864703c8ce399d9567190",  # pragma: allowlist secret
        "a6ebf3d9b92a02e45699f3007a7df8d7bdad6f8fef5c7423c60e0b729cb6a8bb",  # pragma: allowlist secret
    ),
    "gym history and queries followed, the cap leaving queries out": (
        "a9c8953258270b1524a4c3b0eb9c8c9b9c6c57fb996391bd3301270959847dcc",  # pragma: allowlist secret
        "78ef309597ab241ea3485bb3333b4f5ec750a27c25a542add6aaf1d4ca030ed7",  # pragma: allowlist secret
    ),
    "gym queries of one table": (
        "92191cdb9c7b73316f4832447416f8936a91513db40c10e717f2ca7df85cf0c5",  # pragma: allowlist secret
        "6d0b58404e8918c3606446773aabe1a876c2868466642ae37f534f0b3bcce2d0",  # pragma: allowlist secret
    ),
    "loans with the cell cap leaving a column out": (
        "0f7f40ca48e1d688091046573d8c0a0ead47f7a91637f772176b5b8a3491fe46",  # pragma: allowlist secret
        "dff1f1bf53c0371678daeb305788d16eeb05d5aa1b02afce00dadb112bd085ac",  # pragma: allowlist secret
    ),
    "accounts followed, with relationships, links, ranks and clique columns": (
        "6280868e1427a162de00c54f2bbc03c106d40cbbdc7efab0ab54be3cfe2afb22",  # pragma: allowlist secret
        "eae1241d44f91b4d8a5af7a6c05670d1d601adb97082ecc27591b5845cbc23e9",  # pragma: allowlist secret
    ),
    "garden history that writes a public table whole": (
        "516de799c25afb9cb0a12ec8439cec399d2b5931ec5e922bb1a031fce5e6fb7a",  # pragma: allowlist secret
        "3631355eadab24ae22c648791466c6b073db2494870bdcdf4127ae06b55f0c1a",  # pragma: allowlist secret
    ),
    "gym history with a null count": (
        "c35f5ab7e9e97926d1378d939d57e28083fcff54096940c6a7e6be74101493f4",  # pragma: allowlist secret
        "3b8f466ad2da26c7c1a2444461ee4fd1db01814780a4f1c79ed75fda3ce9bc7c",  # pragma: allowlist secret
    ),
    "loans with date pairs and nullable columns": (
        "bb1456489a0a3c85c2fbed22feccbd39c9a77f020700d9473874abfa90b9ba1f",  # pragma: allowlist secret
        "055ece64bf093511b32d8e406524bf867ed7e9a8fa499338a840aaad0e38a85f",  # pragma: allowlist secret
    ),
    "orders by row": (
        "05e1982129d98146c659691d69ef56d377d147006f4b23b6080430e56243eff0",  # pragma: allowlist secret
        "abb3cae0a8e98f0964671b0ec716bd8b4d51123b6b8dd6091bf46135af66cf3b",  # pragma: allowlist secret
    ),
    "orders keyed, cliques chosen": (
        "ad108823f478d7923d969aef921142b6ae46600bf5060b475a7b3e7af59959ac",  # pragma: allowlist secret
        "8c854765b52ecc27367b760cc23ebc41fabe00203eb3bd447d976b72c8d33399",  # pragma: allowlist secret
    ),
}


def _pinned_version(distribution: str) -> str:
    return "pinned"


@pytest.mark.parametrize("case", sorted(CASES))
def test_a_release_without_weights_writes_the_bytes_it_wrote_before(
    case: str, monkeypatch: Any
) -> Any:
    # A release that chooses its cliques names the installed OpenDP in the profile (None when
    # it is not installed), so the version is set to fixed text here as the record's are.
    monkeypatch.setattr(release, "_version", _pinned_version)
    monkeypatch.setattr(fr, "_version", _pinned_version)
    assert CASES[case]() == PINNED[case]
