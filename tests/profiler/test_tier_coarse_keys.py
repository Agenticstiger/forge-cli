# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A sensitive foreign key into a public table, under ``--tier coarse``.

The keys of the referenced table are the levels of the key's histogram. A coarse profile lists at
most ``maxLevels`` of them, the most frequent, and folds the others into ``other``.
"""

from __future__ import annotations

import pytest

from fluid_build.profiler import confidentiality as conf
from fluid_build.profiler._stats import load_backend
from fluid_build.profiler.runner import ExposeSource, profile_exposes
from tests.profiler import test_reference_key_histograms as garden

pytestmark = pytest.mark.unit

COARSE = conf.Release(("coarse",), conf.DEFAULT_COARSENING)


def _coarse_profile(tmp_path, keys, per_species, **kinds):
    built = garden.contract(**kinds)
    for column in built["exposes"][1]["contract"]["schema"]:
        if column["name"] == "species_id":
            column["sensitivity"] = "confidential"
    return profile_exposes(
        built,
        [
            ExposeSource(
                garden.CATALOGUE,
                garden.write(tmp_path / "catalogue.ndjson", garden.catalogue_rows(keys)),
            ),
            ExposeSource(
                garden.PLANT,
                garden.write(tmp_path / "plant.ndjson", garden.plant_rows(keys, per_species)),
            ),
        ],
        backend=load_backend(),
        release=COARSE,
    )


def test_a_sensitive_key_into_a_table_of_more_keys_than_the_limit_lists_the_top_levels_and_other(
    tmp_path,
):
    keys = garden.species(14)
    counts = [60 - 2 * n for n in range(14)]
    result = _coarse_profile(tmp_path, keys, counts)
    entry = garden.histogram(result)
    assert entry is not None
    assert len(entry["levels"]) == conf.DEFAULT_COARSENING.max_levels + 1
    assert entry["levels"] == sorted([*keys[:10], conf.OTHER])


def test_a_sensitive_whole_number_key_is_folded_as_the_text_it_is_counted_by(tmp_path):
    keys = garden.species(14, whole=True)
    result = _coarse_profile(tmp_path, keys, [60 - 2 * n for n in range(14)], key_type="integer")
    entry = garden.histogram(result)
    assert entry is not None
    assert len(entry["levels"]) == conf.DEFAULT_COARSENING.max_levels + 1
    assert conf.OTHER in entry["levels"]
