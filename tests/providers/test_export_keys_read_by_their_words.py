# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A key that names a secret is recognised in every export however it is spelled.

A key is read by its words (``password``, ``api_key``). A full-width spelling, a character that
shows nothing inside a word (a zero width space, a soft hyphen) and a combining mark are the same
word to a reader, so each export drops the value under such a key exactly as it does under the plain
key, and writes an ordinary key that is not ASCII as it was.
"""

from __future__ import annotations

import copy
import json
from typing import Any, Callable, Dict

import pytest

from fluid_build.api.catalog_publication import _published_contract
from fluid_build.providers.odcs import OdcsProvider
from fluid_build.providers.odps_standard.provider import BitolOdpsProvider
from fluid_build.providers.opds.opds import OdpsProvider

pytestmark = pytest.mark.unit

_VALUE = "Zq9PwTokX"  # pragma: allowlist secret

_CONTRACT: Dict[str, Any] = {
    "fluidVersion": "0.7.7",
    "kind": "DataProduct",
    "id": "gold.library.loans_v1",
    "name": "Library loans",
    "description": "Books out on loan, per branch.",
    "domain": "library",
    "metadata": {
        "layer": "Gold",
        "owner": {"team": "circulation", "email": "desk@library.example"},
    },
    "exposes": [
        {
            "exposeId": "loans",
            "kind": "table",
            "binding": {
                "platform": "local",
                "format": "parquet",
                "location": {"path": "out/loans.parquet"},
            },
            "contract": {
                "schema": [
                    {"name": "caf\u00e9_total", "type": "string", "required": True},
                    {"name": "\u9867\u5ba2\u540d", "type": "string"},
                ]
            },
        }
    ],
}

#: Where a block can sit in a contract and reach a document.
_PLACES = {
    "an unmapped root key": lambda c, block: c.update({"x-ext": block}),
    "metadata": lambda c, block: c["metadata"].update({"labels": block}),
    "a binding": lambda c, block: c["exposes"][0]["binding"].update({"x": block}),
    "an expose": lambda c, block: c["exposes"][0].update({"x": block}),
    "a column": lambda c, block: c["exposes"][0]["contract"]["schema"][0].update({"labels": block}),
}

#: Every document an export writes from a contract.
_EXPORTS: Dict[str, Callable[[Dict[str, Any]], Any]] = {
    "odcs 3.1.0": lambda c: OdcsProvider(version="v3.1.0").render(c),
    "odcs 3.2.0": lambda c: OdcsProvider(version="v3.2.0").render(c),
    "bitol odps": lambda c: BitolOdpsProvider().render(c),
    "linux foundation odps": lambda c: OdpsProvider().render(c),
    "catalog spec": lambda c: _published_contract(c),
}

#: The plain key, and the ways a reader sees the same word.
_SPELLINGS = {
    "plain": "password",
    "full width": "".join(chr(ord(c) + 0xFEE0) for c in "password"),
    "zero width space": "pas\u200bsword",
    "soft hyphen": "pas\u00adsword",
    "combining accent": "passwo\u0301rd",
    "byte order mark": "\ufeffpassword",
}


def _text(document: Any) -> str:
    return json.dumps(document, ensure_ascii=False, default=str)


def _contract_with(place: str, block: Dict[str, Any]) -> Dict[str, Any]:
    contract = copy.deepcopy(_CONTRACT)
    _PLACES[place](contract, block)
    return contract


@pytest.mark.parametrize("spelling", list(_SPELLINGS), ids=list(_SPELLINGS))
@pytest.mark.parametrize("place", list(_PLACES), ids=list(_PLACES))
def test_no_export_carries_the_value_under_a_key_that_names_a_secret(
    place: str, spelling: str
) -> None:
    key = _SPELLINGS[spelling]
    for name, export in _EXPORTS.items():
        document = export(_contract_with(place, {key: _VALUE, "note": "kept"}))
        assert _VALUE not in _text(document), f"{name} carries the value"


@pytest.mark.parametrize("place", list(_PLACES), ids=list(_PLACES))
def test_an_export_still_carries_an_ordinary_key_next_to_it(place: str) -> None:
    block = {"note": "kept as it was", "caf\u00e9_total": "kept too"}
    for name, export in _EXPORTS.items():
        if name == "linux foundation odps" and place != "an unmapped root key":
            continue  # that document carries an unmapped root key, and no other free-form block
        text = _text(export(_contract_with(place, dict(block))))
        assert "kept as it was" in text and "kept too" in text, name


def test_an_ordinary_key_that_is_not_ascii_is_written_as_it_was() -> None:
    contract = _contract_with(
        "an unmapped root key",
        {"caf\u00e9_total": "a", "\u91d1\u984d": "b", "gr\u00f6\u00dfe": "c", "na\u200bme": "d"},
    )
    for name in ("odcs 3.1.0", "odcs 3.2.0", "bitol odps", "catalog spec"):
        text = _text(_EXPORTS[name](copy.deepcopy(contract)))
        for key in (
            "caf\u00e9_total",
            "\u91d1\u984d",
            "gr\u00f6\u00dfe",
            "na\u200bme",
            "\u9867\u5ba2\u540d",
        ):
            assert key in text, (name, key)
