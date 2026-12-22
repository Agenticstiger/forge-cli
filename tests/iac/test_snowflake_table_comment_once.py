# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A Snowflake module build works out the contract's part of its table comments once.

Every table's COMMENT carries the product's description, its classification and, up to 50 KB,
the whole contract as YAML, all through the secret redactor. The YAML, the contract's secret
values and each redacted comment are worked out once per build and shared by its tables, so a
build grows with its tables, not with their square. The comments are the bytes that one comment
per table gives, and every one of them is masked.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List

import pytest

from fluid_build.cli._common import resolve_env_templates_in_contract
from fluid_build.iac import build_module, contract_record
from fluid_build.iac.providers import snowflake
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from tests._growth_support import assert_linear_growth

# The first line of every table comment of the product these tests build.
MARKER = "FLUID product: garden.plots\n\n"
INLINE = "INLINE_GARDEN_SECRET_7f3k"
FROM_ENV = "ENV_GARDEN_SECRET_q81z"
HELD_BACK = "HELD_GARDEN_SECRET_w52m"


def _plot(index: int, columns: int = 2, comment: str = "") -> Dict[str, Any]:
    binding: Dict[str, Any] = {
        "platform": "snowflake",
        "format": "snowflake_table",
        "location": {"database": "GARDEN", "schema": "CORE", "table": f"PLOT_{index}"},
    }
    if comment:
        binding["properties"] = {"comment": comment}
    schema = [
        {"name": f"bed_{j}", "type": "string", "description": f"Bed {j} of plot {index}, each week"}
        for j in range(columns)
    ]
    return {"exposeId": f"plot_{index}", "binding": binding, "contract": {"schema": schema}}


def _contract(plots: int, columns: int = 2, **extra: Any) -> Dict[str, Any]:
    contract: Dict[str, Any] = {
        "id": "garden.plots",
        "fluidVersion": "0.7.7",
        "domain": "garden",
        "metadata": {"description": "Garden plots.", "layer": "Gold"},
        "exposes": [
            _plot(i, columns, comment=f"Plot {i} of the north beds." if i % 4 == 1 else "")
            for i in range(plots)
        ],
    }
    contract.update(extra)
    return contract


def _module(contract: Dict[str, Any]) -> str:
    return build_module(SnowflakeIacPlugin(), contract)


def _comments(text: str) -> Dict[str, str]:
    tables = json.loads(text)["resource"]["snowflake_table"]
    return {body["name"]: body["comment"] for body in tables.values()}


def _one_comment_per_table(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every table works out its comment from the contract alone, as each did before."""
    built = snowflake._build_horizon_table_comment

    def alone(contract: Any, **kwargs: Any) -> str:
        kwargs.pop("shared", None)
        return built(contract, **kwargs)

    monkeypatch.setattr(snowflake, "_build_horizon_table_comment", alone)


class TestOncePerBuild:
    def test_a_build_writes_the_contract_as_yaml_once_and_reads_its_secrets_once(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        contract = _contract(12)
        dumps: List[Any] = []
        reads: List[Any] = []
        passes: List[str] = []
        dump, collect, redact = (
            contract_record.yaml.safe_dump,
            snowflake.collect_secret_values,
            snowflake.mask_record_text,
        )

        def counted_dump(data: Any, *args: Any, **kwargs: Any) -> Any:
            if data == contract:
                dumps.append(data)
            return dump(data, *args, **kwargs)

        def counted_collect(payload: Any, *args: Any, **kwargs: Any) -> Any:
            reads.append(payload)
            return collect(payload, *args, **kwargs)

        def counted_redact(text: str, *args: Any, **kwargs: Any) -> str:
            passes.append(text)
            return redact(text, *args, **kwargs)

        monkeypatch.setattr(contract_record.yaml, "safe_dump", counted_dump)
        monkeypatch.setattr(snowflake, "collect_secret_values", counted_collect)
        monkeypatch.setattr(snowflake, "mask_record_text", counted_redact)
        comments = _comments(_module(contract))

        assert len(comments) == 12
        assert len(dumps) == 1
        assert len(reads) == 1
        # Plots 1, 5 and 9 carry their own comment; the other nine read the same and share a pass.
        assert len(passes) == len(set(passes)) == 4
        assert len(set(comments.values())) == 4

    def test_a_holder_made_for_another_contract_is_not_used(self) -> None:
        other = _contract(2, domain="orchard")
        held = snowflake._ContractComment(_contract(2))
        comment = snowflake._build_horizon_table_comment(other, shared=held)
        assert comment == snowflake._build_horizon_table_comment(other)
        # The YAML is the comment's own contract's, not the holder's.
        assert "domain: orchard" in comment.split("FLUID contract:", 1)[1]
        assert "domain: garden" not in comment


class TestSameBytes:
    @pytest.mark.parametrize(
        ("plots", "columns", "holds_yaml"),
        [(8, 2, True), (6, 100, False)],
        ids=["the contract in the comment", "a contract past the comment's 50 KB"],
    )
    def test_the_comments_are_the_bytes_one_comment_per_table_gives(
        self, monkeypatch: pytest.MonkeyPatch, plots: int, columns: int, holds_yaml: bool
    ) -> None:
        contract = _contract(plots, columns, extensions={"loader": {"password": INLINE}})
        shared = _module(contract)
        _one_comment_per_table(monkeypatch)
        assert _module(contract) == shared
        comments = _comments(shared)
        assert len(comments) == plots
        assert all(("FLUID contract:" in c) is holds_yaml for c in comments.values())
        assert comments["PLOT_1"].startswith(MARKER + "Plot 1 of the north beds.")
        assert comments["PLOT_0"].startswith(MARKER + "Garden plots.")


class TestMasked:
    def test_every_tables_comment_masks_the_contracts_secrets(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("GARDEN_LOADER", FROM_ENV)
        monkeypatch.setenv("GARDEN_PASSWORD", HELD_BACK)
        written = _contract(
            15,
            description=f"Garden plots, loaded with {INLINE}.",
            extensions={
                "loader": {"password": INLINE, "token": "{{ env.GARDEN_LOADER }}"},
                "sync": {"note": "{{ env.GARDEN_PASSWORD }}"},
            },
        )
        written["metadata"]["description"] = f"Garden plots, loaded with {FROM_ENV}."
        # A table's own comment holds a secret too, so its comment is masked apart from the rest.
        written["exposes"][2]["binding"]["properties"] = {"comment": f"Plot 2, by {INLINE}."}
        contract = resolve_env_templates_in_contract(json.loads(json.dumps(written)))
        # The environment fills the token in; a placeholder named like a secret stays as written.
        assert contract["extensions"]["loader"]["token"] == FROM_ENV
        assert contract["extensions"]["sync"]["note"] == "{{ env.GARDEN_PASSWORD }}"

        text = _module(contract)
        comments = _comments(text)
        assert len(comments) == 15
        for comment in comments.values():
            assert "FLUID contract:" in comment
            assert "***REDACTED***" in comment
            for secret in (INLINE, FROM_ENV, HELD_BACK):
                assert secret not in comment
        for secret in (INLINE, FROM_ENV, HELD_BACK):
            assert secret not in text
        assert comments["PLOT_2"].startswith(MARKER + "Plot 2, by ***REDACTED***.")
        assert comments["PLOT_0"].startswith(MARKER + "Garden plots, loaded with ***REDACTED***.")


def test_a_shared_holder_masks_a_secret_inside_another_the_longest_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inner, outer = "GARDEN_KEY_9q", "GARDEN_KEY_9q_AND_MORE_4z"
    contract = _contract(4, extensions={"loader": {"password": inner}, "sync": {"password": outer}})
    contract["exposes"][1]["binding"]["properties"] = {"comment": f"Plot 1, by {outer}."}
    contract["metadata"]["description"] = f"Garden plots, by {outer} and {inner}."
    shared = _module(contract)
    for comment in _comments(shared).values():
        assert inner not in comment and "_AND_MORE_4z" not in comment
    _one_comment_per_table(monkeypatch)
    assert _module(contract) == shared


def test_the_cost_of_a_build_grows_with_its_tables_not_their_square() -> None:
    """Above the comment's 50 KB the contract is no longer in the comment, so what is left per
    table is the table's own part: eight times the tables cost about eight times as much. Each
    table working out the whole contract again costs about 64 times as much."""
    assert "FLUID contract:" not in _comments(_module(_contract(20, 30)))["PLOT_0"]
    assert_linear_growth(lambda plots: _contract(plots, 30), _module, small=20, factor=8, rounds=2)
