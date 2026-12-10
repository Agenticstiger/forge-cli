# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""One reading of the URL scheme of a location.

RFC 3986 (sections 3.1 and 6.2.2.1) makes a scheme case-insensitive: accept any case, hand on
lower case. The schema and the local provider already read ``S3://bucket/key`` as an object, but
the classifiers that decide "object or local path" disagreed: one matched ``s3://`` exactly,
another matched any case, so a contract written ``S3://bucket/out/x.csv`` validated and then
landed as a folder named ``S3:``. Every classifier asks here; the writers that hand a location
on (``lower_scheme``) hand on one spelling.

Stdlib only: imported by the local provider, the build runners, the DuckDB
sandbox and ``fluid verify``.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# RFC 3986: ALPHA *( ALPHA / DIGIT / "+" / "-" / "." ), then "://". At least two characters: no
# store is named by one letter, and ``C://data/out.csv`` is a Windows drive written with two
# slashes (``C:\x`` has none), which a path reads as it always did.
_SCHEME_RE = re.compile(r"^(?P<scheme>[A-Za-z][A-Za-z0-9+.-]+)://")


def url_scheme(location: Any) -> Optional[str]:
    """The lower-cased scheme of a ``scheme://...`` location, else ``None``."""
    match = _SCHEME_RE.match(location) if isinstance(location, str) else None
    return match.group("scheme").lower() if match else None


def lower_scheme(location: Any) -> Any:
    """``location`` with its scheme in lower case; anything that has none is returned as it is."""
    scheme = url_scheme(location)
    if scheme is None:
        return location
    return scheme + location[len(scheme) :]


def has_scheme(location: Any, *schemes: str) -> bool:
    """Whether ``location`` starts ``<scheme>://`` for one of ``schemes`` (given in lower case)."""
    return url_scheme(location) in schemes
