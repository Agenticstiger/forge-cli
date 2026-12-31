# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The fields of ``binding.location`` that this package reads, by platform, for FLUID 0.8.

The 0.8 schema has one set of location fields for every platform, so a contract can write one
that nothing reads, such as ``branch`` on an AWS table: it would be ignored without a word.
``fluid validate`` names such a field, and the commands that plan or apply refuse it. A
contract of 0.7 is not judged.

``tests/test_location_fields.py`` holds :data:`READ` to the code: it reads the source of each
platform's modules and fails on a field that is read there and missing here, on one listed here
that nothing reads, and on a field of the schema that is in neither.

Snowflake and Databricks are not listed: their emitters have their own lists and refuse a field
they do not read, for every version. A platform nothing here plans or applies, and one an
installed plugin serves, are not judged either.
"""

from __future__ import annotations

from typing import Any, Dict, FrozenSet, List, Mapping, Tuple

from ._spec_results import has_rules
from ._tool_parts import pointer

#: What each platform's code reads, whatever the format.
READ: Dict[str, FrozenSet[str]] = {
    "aws": frozenset(
        "bucket catalog database dataset external_schema glue_database host iam_role_arn "
        "namespace partitionBy path region schema stream table uri warehouse workgroup".split()
    ),
    "gcp": frozenset(
        "account bucket catalog database dataset partitionBy path project region schema subscription "
        "table topic uri warehouse".split()
    ),
    "confluent": frozenset(
        "bucket catalog confluent_role_arn database environment_id host kafka_cluster_id "
        "partitionBy path region schema table topic uri warehouse".split()
    ),
    # The kit writes a topic with a schema and a table: a dataset is named from them.
    "kafka": frozenset("database host region schema table topic".split()),
    "local": frozenset(
        "bucket catalog database dataset host partitionBy path region schema table uri "
        "warehouse".split()
    ),
}
#: What a format adds on every platform listed: its readers ask the format, not the platform.
_ICEBERG = frozenset(
    "bucket catalog database glue_database iam_role_arn partitionBy path project region table "
    "uri warehouse".split()
)
READ_BY_FORMAT: Dict[str, FrozenSet[str]] = {
    "iceberg": _ICEBERG,
    "iceberg_table": _ICEBERG,
    "kafka_topic": frozenset({"host", "topic"}),
    "pubsub_topic": frozenset({"subscription", "topic"}),
    "http_api": frozenset({"baseUrl"}),
    "grpc_api": frozenset({"baseUrl"}),
}


def platform_of(binding: Mapping[str, Any]) -> str:
    """The key of :data:`READ` for ``binding``, or ``""`` for a platform that is not judged."""
    from .iac.provider_match import PROVIDER_ALIASES

    name = str(binding.get("platform") or "").strip().lower()
    name = PROVIDER_ALIASES.get(name, name)
    return name if name in READ else ""


def unread(contract: Any) -> List[Tuple[str, str]]:
    """``(pointer, message)`` for each location field of a 0.8 contract that nothing reads."""
    if not has_rules(contract):
        return []
    found: List[Tuple[str, str]] = []
    exposes = contract.get("exposes")
    for index, expose in enumerate(exposes if isinstance(exposes, list) else []):
        binding = expose.get("binding") if isinstance(expose, Mapping) else None
        location = binding.get("location") if isinstance(binding, Mapping) else None
        if not isinstance(location, Mapping):
            continue
        platform = platform_of(binding)
        if not platform:
            continue
        fmt = str(binding.get("format") or "").strip().lower()
        read = READ[platform] | READ_BY_FORMAT.get(fmt, frozenset())
        for field, value in location.items():
            if field in read or value in (None, "", [], {}):
                continue
            where = f"exposes[{index}].binding.location.{field}"
            found.append(
                (
                    pointer(("exposes", index, "binding", "location", field)),
                    f"{where}: nothing in forge-cli reads this field for platform {platform!r} "
                    f"and format {fmt[:64]!r}, so it would be ignored. Remove it. What is read "
                    f"there: {', '.join(sorted(read))}.",
                )
            )
    return found
