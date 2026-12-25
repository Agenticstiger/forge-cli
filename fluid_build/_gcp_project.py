# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Which settings name the Google Cloud project, and the location of a dataset, in one place.

The project that the credentials belong to is none of them. It is the project of whoever is
signed in, not the one the contract is for, and OpenTofu's provider does not read it either.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any, NamedTuple, Optional

#: What ``terraform-provider-google`` reads, in its order: where ``tofu apply`` creates what the
#: contract gives no project.
TOFU_PROJECT_ENV = (
    "GOOGLE_PROJECT",
    "GOOGLE_CLOUD_PROJECT",
    "GCLOUD_PROJECT",
    "CLOUDSDK_CORE_PROJECT",
)
#: What forge's own planner and generators read. ``FLUID_PROJECT`` comes last, so that they name
#: the project that OpenTofu, which does not know it, creates things in.
PROJECT_ENV = (*TOFU_PROJECT_ENV, "FLUID_PROJECT")

#: The project of one dbt run. The ``profiles.yml`` of a generated project reads it before the
#: project it was written with, and ``fluid apply`` sets it from the contract that it applies.
DBT_PROJECT_ENV = "FLUID_DBT_PROJECT"
#: The location of a dataset whose binding names no region, in the module of ``fluid apply``
#: (``iac/providers/gcp_governance.py``, ``dataset_location``).
DEFAULT_LOCATION = "US"
#: What dbt profiles read for the location when neither the build nor a binding names one.
GCP_REGION_ENV = "GCP_REGION"
#: The same as :data:`DBT_PROJECT_ENV`, for the location of the BigQuery datasets.
DBT_LOCATION_ENV = "FLUID_DBT_LOCATION"


def project_from_env() -> Optional[str]:
    """The first of :data:`PROJECT_ENV` that is set and not empty."""
    return next((os.environ[name] for name in PROJECT_ENV if os.environ.get(name)), None)


def project_of_the_exposes(contract: Mapping[str, Any]) -> Optional[str]:
    """The project that the contract's exposes on Google Cloud name, if it is one and the same."""
    from fluid_build.iac.provider_match import is_cloud

    named = set()
    for expose in contract.get("exposes") or []:
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if isinstance(location, Mapping) and location.get("project") and is_cloud(binding, "gcp"):
            named.add(str(location["project"]))
    project = named.pop() if len(named) == 1 else None
    return None if project is None or "{{" in project else project


def tables_of_the_build(
    contract: Mapping[str, Any], build: Mapping[str, Any]
) -> list[Mapping[str, Any]]:
    """The ``binding.location`` of each BigQuery table and view of ``build``: among the exposes
    its ``outputs`` name, else among all."""
    from fluid_build.util.contract import get_expose_id

    outputs = build.get("outputs") or []
    exposes = _bound_exposes(contract)
    return _bigquery_tables([e for e in exposes if get_expose_id(e) in outputs] or exposes)


class SeveralLocations(ValueError):
    """dbt runs in one location, and the contract gives the datasets of the build more than one."""

    def __init__(self, what: str, fix: str) -> None:
        super().__init__(what)
        self.what, self.fix = what, fix


class Dataset(NamedTuple):
    """A BigQuery dataset, with what each expose in it says of its region: (expose id, region)."""

    name: str
    #: Whether the module of ``fluid apply`` creates it. It only looks up one of a shared pool.
    created: bool
    exposes: list[tuple[str, Optional[str]]]

    @property
    def region(self) -> Optional[str]:
        """The region as the module writes it: a dataset is created for the first expose that is
        in it, so that one decides. ``None``: not named, and a created one is in ``US``."""
        if self.created:
            return self.exposes[0][1]
        return next((region for _id, region in self.exposes if region), None)

    def refuse_two_regions(self) -> None:
        ours = self.region or DEFAULT_LOCATION
        first = self.exposes[0][0]
        for expose_id, region in self.exposes:
            if not region or region.lower() == ours.lower():
                continue
            if not self.created:
                raise SeveralLocations(
                    f"the bindings name several regions for the BigQuery dataset {self.name!r} "
                    f"({ours}, {region})",
                    "Name the region that the dataset is in, in each binding.location.region.",
                )
            says = f"names {ours}" if self.region else "names no region"
            raise SeveralLocations(
                f"expose {expose_id!r} puts the BigQuery dataset {self.name!r} in {region}, but "
                f"fluid apply creates it in {ours}: expose {first!r}, the first one in it, {says}",
                f"Name the same binding.location.region on {first!r} and {expose_id!r}. BigQuery "
                f"cannot move a dataset: if it is in {ours} already, name {ours}, or copy the "
                "data to a new dataset.",
            )


def datasets_of_the_build(
    contract: Mapping[str, Any], build: Mapping[str, Any], read: Callable[[Any], Optional[str]]
) -> list[Dataset]:
    """The datasets that the BigQuery tables of ``build`` are in. ``read`` reads the region that a
    binding writes. Every expose of the contract counts for the region of a dataset."""
    from fluid_build.iac.packaging import (
        LEGACY,
        ContainerDecision,
        PackagingError,
        resolve_packaging,
    )
    from fluid_build.util.contract import get_expose_id

    try:
        packaging = resolve_packaging(contract)
    except PackagingError:  # the module refuses this contract, and says why
        packaging = LEGACY
    created: dict[str, list[tuple[str, Optional[str]]]] = {}
    looked_up: dict[str, list[tuple[str, Optional[str]]]] = {}
    for expose in _bound_exposes(contract):
        for table in _bigquery_tables([expose]):
            expose_id = get_expose_id(expose)
            decision = packaging.decision_for("dataset", expose_id)
            found = looked_up if decision is ContainerDecision.REFERENCED else created
            written = region_of(table)
            found.setdefault(_dataset(table), []).append(
                (str(expose_id), (read(written) or None) if written else None)
            )
    return [
        Dataset(name, name in created, created.get(name, []) + looked_up.get(name, []))
        for name in dict.fromkeys(_dataset(table) for table in tables_of_the_build(contract, build))
    ]


def location_of(datasets: list[Dataset]) -> Optional[str]:
    """The one location of ``datasets``, ``None`` when no binding names it. Raises
    :class:`SeveralLocations`."""
    places: dict[str, str] = {}
    for dataset in datasets:
        dataset.refuse_two_regions()
        place = dataset.region or (DEFAULT_LOCATION if dataset.created else None)
        if place:
            places.setdefault(place.lower(), f"{dataset.name!r} in {place}")
    if len(places) > 1:
        raise SeveralLocations(
            f"its BigQuery datasets are in several locations ({', '.join(places.values())})",
            "Give each location a build of its own, with its outputs. A dataset whose bindings "
            f"name no region is in {DEFAULT_LOCATION}.",
        )
    return next((dataset.region for dataset in datasets if dataset.region), None)


def region_of(location: Mapping[str, Any]) -> Any:
    """What a ``binding.location`` on Google Cloud writes as its region."""
    return location.get("region") or location.get("location")


def _dataset(table: Mapping[str, Any]) -> str:
    return str(table.get("dataset") or "default")


def _bound_exposes(contract: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    return [
        expose
        for expose in contract.get("exposes") or []
        if isinstance(expose, Mapping) and isinstance(expose.get("binding"), Mapping)
    ]


def _bigquery_tables(exposes: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    from fluid_build.iac.providers.gcp import BIGQUERY_TABLE, BIGQUERY_VIEW, resolve_gcp_target

    bindings = [expose["binding"] for expose in exposes]
    return [
        binding["location"] if isinstance(binding.get("location"), Mapping) else {}
        for binding in bindings
        if resolve_gcp_target(binding) in (BIGQUERY_TABLE, BIGQUERY_VIEW)
    ]
