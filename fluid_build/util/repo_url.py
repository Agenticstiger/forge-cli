# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A repository address without the credentials it can carry.

A clone URL can hold a token: ``https://x-access-token:<token>@host/...``,
``https://<token>@host/...`` or a query parameter. Anything that records the address of a
repository (a publish request, an attestation, a run record) writes it through
:func:`strip_credentials`, so there is one rule for what an address keeps.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import urlsplit, urlunsplit


def strip_credentials(text: str) -> Optional[str]:
    """``text`` (a repository address) with any credential removed, or None when none remains.

    For a URL with a scheme the whole userinfo (up to the last ``@``, so a password that holds
    an ``@`` leaves no tail), the query and the fragment are dropped (pip's
    ``remove_auth_from_url`` drops the userinfo the same way). The scp form ``user@host:path``
    cannot carry a password, so it is kept unless the part before ``@`` holds a ``:``.
    """
    if "://" in text:
        try:
            parts = urlsplit(text)
        except ValueError:
            return None
        netloc = parts.netloc.rpartition("@")[2]
        return urlunsplit((parts.scheme, netloc, parts.path, "", "")) or None
    user, at, rest = text.partition("@")
    if at and ":" in user:
        return rest or None
    return text
