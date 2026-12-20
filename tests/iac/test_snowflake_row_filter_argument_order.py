# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""A row filter's policy arguments follow the order the provider lists the table's ``on`` set in.

The table's ``row_access_policy.on`` is a provider set, listed in the order of the decimal text
of ``crc32(name + ";")``. The policy's arguments are positional, so the module numbers them in
that order, or the filter reads the wrong columns.
"""

from __future__ import annotations

import copy
import logging
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple
from unittest import mock

import pytest

from fluid_build.cli import _apply_opentofu_engine as engine
from fluid_build.cli._common import CLIError
from fluid_build.iac import build_module
from fluid_build.iac.base import UnsupportedBindingError
from fluid_build.iac.providers import snowflake_governance as sg
from fluid_build.iac.providers.snowflake import SnowflakeIacPlugin
from fluid_build.iac.versions import PROVIDER_PINS

_VARCHAR = "VARCHAR"
_NUMBER = "NUMBER(38,0)"


def _contract(columns: List[Tuple[str, str]], where: str) -> Dict[str, Any]:
    return {
        "id": "library.visits",
        "accessPolicy": {"grants": [{"principal": "role:volunteer", "permissions": ["read"]}]},
        "exposes": [
            {
                "exposeId": "visits",
                "binding": {
                    "platform": "snowflake",
                    "format": "snowflake_table",
                    "location": {"database": "LIBRARY_DB", "schema": "CIRC", "table": "VISITS"},
                },
                "policy": {
                    "authz": {"rowFilters": [{"principal": "role:volunteer", "where": where}]}
                },
                "contract": {"schema": [{"name": n, "type": t} for n, t in columns]},
            }
        ],
    }


def _emit(contract: Dict[str, Any]) -> Dict[str, Any]:
    return SnowflakeIacPlugin().emit(copy.deepcopy(contract))


def _row(resources: Dict[str, Any]) -> Tuple[str, List[Tuple[str, str]], List[str]]:
    """``(policy name, arguments, the table's on list)``."""
    (policy,) = resources["snowflake_row_access_policy"].values()
    (table,) = resources["snowflake_table"].values()
    (attached,) = table["row_access_policy"]
    arguments = [(a["name"], a["type"]) for a in policy["argument"]]
    return policy["name"], arguments, list(attached["on"])


def _old_numbering(contract: Dict[str, Any]) -> Dict[str, Any]:
    """One emit with the arguments numbered in the alphabetical order of the names."""
    with mock.patch.object(sg, "provider_set_order_key", lambda name: name):
        return _emit(contract)


class TestOrderKey:
    def test_pins_the_hash_text(self) -> None:
        assert sg.provider_set_order_key("BRANCH") == "3935392661"
        assert sg.provider_set_order_key("LEVEL_X") == "850190006"

    def test_sorts_the_hash_as_text_not_as_a_number(self) -> None:
        by_key = sorted(["LEVEL_X", "BRANCH"], key=sg.provider_set_order_key)
        by_number = sorted(["LEVEL_X", "BRANCH"], key=lambda n: int(sg.provider_set_order_key(n)))
        assert by_key == ["BRANCH", "LEVEL_X"]
        assert by_number == ["LEVEL_X", "BRANCH"]

    def test_a_decomposed_name_is_hashed_as_the_provider_receives_it(self) -> None:
        # OpenTofu hands the provider every string in normal form C, so a name written with a
        # combining accent hashes like its composed spelling, and the two sort the same way.
        composed, decomposed = "café", "café"
        assert sg.provider_set_order_key(decomposed) == sg.provider_set_order_key(composed)
        assert sg.provider_set_order_key(composed) == "3634031848"
        assert sorted([decomposed, "region"], key=sg.provider_set_order_key) == [
            decomposed,
            "region",
        ]


class TestPinnedProvider:
    def test_the_order_rule_was_checked_against_this_provider_release(self) -> None:
        lock = Path(sg.__file__).parent / "locks" / "snowflake.terraform.lock.hcl"
        match = re.search(r'^\s*version\s*=\s*"([^"]+)"', lock.read_text(), re.MULTILINE)
        assert match is not None
        pinned = (PROVIDER_PINS["snowflake"]["version"], match.group(1))
        assert pinned == ("~> 2.25.0", "2.25.0"), (
            "provider_set_order_key follows the order the plugin SDK of provider 2.25.0 lists a "
            "set in. Before the provider pin or its lock moves, read that rule again for the new "
            "release and run tests/iac/test_snowflake_row_filter_order_live.py against an account: "
            "a provider that lists the set alphabetically binds a row filter's columns to the "
            "wrong policy arguments again."
        )


class TestRowFilterArguments:
    def test_columns_of_different_types_are_numbered_in_the_providers_order(self) -> None:
        # The module writes the names in upper case: "BRANCH" hashes to 3935392661 and "LEVEL_X"
        # to 850190006, and "3..." sorts before "8..." as text: BRANCH first.
        contract = _contract(
            [("branch", "string"), ("level_x", "integer")], "level_x > 1 AND branch = 'N'"
        )
        _name, arguments, on = _row(_emit(contract))
        assert on == ["BRANCH", "LEVEL_X"]
        assert arguments == [("COL_1", _VARCHAR), ("COL_2", _NUMBER)]

    def test_a_pair_the_provider_lists_against_the_alphabet(self) -> None:
        # Written in upper case, "USER_ID" hashes to 3198426123 and "USERNAME" to 3527180823:
        # USER_ID first, although USERNAME comes first alphabetically.
        contract = _contract(
            [("user_id", "integer"), ("username", "string")], "user_id > 1 AND username = 'a'"
        )
        _name, arguments, on = _row(_emit(contract))
        assert on == ["USER_ID", "USERNAME"]
        assert arguments == [("COL_1", _NUMBER), ("COL_2", _VARCHAR)]

    def test_two_columns_of_one_type_swap_the_name_and_the_order(self) -> None:
        # Written in upper case, "REGION" hashes to 3729485443 and "BRANCH" to 3935392661: REGION
        # first.
        contract = _contract(
            [("branch", "string"), ("region", "string")], "branch = 'NORTH' AND region = 'WEST'"
        )
        name, arguments, on = _row(_emit(contract))
        assert on == ["REGION", "BRANCH"]
        assert arguments == [("COL_1", _VARCHAR), ("COL_2", _VARCHAR)]
        old_name, _old_arguments, old_on = _row(_old_numbering(contract))
        assert old_on == ["BRANCH", "REGION"]
        assert name != old_name
        (policy,) = _emit(contract)["snowflake_row_access_policy"].values()
        assert "COL_2 = 'NORTH'" in policy["body"] and "COL_1 = 'WEST'" in policy["body"]

    def test_a_single_column_filter_is_unchanged(self) -> None:
        contract = _contract([("branch", "string"), ("region", "string")], "branch = 'NORTH'")
        assert _row(_emit(contract)) == _row(_old_numbering(contract))
        name, arguments, on = _row(_emit(contract))
        assert on == ["BRANCH"] and arguments == [("COL_1", _VARCHAR)]
        assert name

    def test_an_order_that_agrees_with_the_alphabet_keeps_its_policy(self) -> None:
        # BOOK_ID hashes before BRANCH as text, so nothing moves for this pair.
        contract = _contract(
            [("BOOK_ID", "integer"), ("BRANCH", "string")], "BOOK_ID > 1 AND BRANCH = 'N'"
        )
        assert _row(_emit(contract)) == _row(_old_numbering(contract))

    def test_masking_policy_names_do_not_depend_on_the_key(self) -> None:
        from tests.iac.test_snowflake_governance import _contract as governed

        contract = governed()
        new = _emit(contract)["snowflake_masking_policy"]
        old = _old_numbering(contract)["snowflake_masking_policy"]
        assert new == old

    def test_a_contract_with_no_row_filter_emits_the_same_module(self) -> None:
        contract = _contract([("branch", "string"), ("region", "string")], "branch = 'N'")
        contract["exposes"][0]["policy"]["authz"].pop("rowFilters")
        assert _emit(contract) == _old_numbering(contract)
        assert "snowflake_row_access_policy" not in _emit(contract)

    def test_the_governance_fixture_without_a_row_filter_is_unchanged(self) -> None:
        from tests.iac.test_snowflake_governance import _contract as governed

        contract = governed()
        contract["exposes"][0]["policy"]["authz"].pop("rowFilters")
        assert _emit(contract) == _old_numbering(contract)


class _Probe:
    """A ``tofu_platform`` that counts how often it is asked."""

    def __init__(self, platform: Optional[str]) -> None:
        self.platform = platform
        self.calls = 0

    def __call__(self) -> Optional[str]:
        self.calls += 1
        return self.platform


_TWO = [("branch", "string"), ("region", "string")]
_TWO_WHERE = "branch = 'N' AND region = 'W'"
_ONE = [("branch", "string")]
_ONE_WHERE = "branch = 'N'"


def _module(columns: List[Tuple[str, str]] = _TWO, where: str = _TWO_WHERE) -> str:
    return build_module(SnowflakeIacPlugin(), _contract(columns, where))


class TestNarrowHost:
    """The provider's order holds for a 64-bit build, so a 32-bit ``tofu`` is refused."""

    @pytest.mark.parametrize(
        "platform", ["linux_386", "windows_386", "freebsd_386", "linux_arm", "linux_mipsle"]
    )
    def test_a_32_bit_build_is_refused_for_a_filter_over_two_columns(self, platform: str) -> None:
        probe = _Probe(platform)
        with pytest.raises(UnsupportedBindingError) as refused:
            SnowflakeIacPlugin().check_host(_module(), probe)
        assert refused.value.kind == "snowflake-row-filter-narrow-host"
        assert "64-bit" in str(refused.value) and platform in str(refused.value)
        assert probe.calls == 1

    @pytest.mark.parametrize(
        "platform",
        [
            "linux_amd64",
            "darwin_arm64",
            "windows_amd64",
            "linux_arm64",
            "freebsd_amd64",
            "linux_ppc64le",
        ],
    )
    def test_a_64_bit_build_is_let_through(self, platform: str) -> None:
        probe = _Probe(platform)
        SnowflakeIacPlugin().check_host(_module(), probe)
        assert probe.calls == 1

    def test_a_filter_over_one_column_never_probes(self) -> None:
        probe = _Probe("linux_386")
        SnowflakeIacPlugin().check_host(_module(_ONE, _ONE_WHERE), probe)
        assert probe.calls == 0

    def test_a_module_with_no_row_filter_never_probes(self) -> None:
        contract = _contract(_TWO, _TWO_WHERE)
        contract["exposes"][0]["policy"]["authz"].pop("rowFilters")
        probe = _Probe("linux_386")
        SnowflakeIacPlugin().check_host(build_module(SnowflakeIacPlugin(), contract), probe)
        assert probe.calls == 0

    @staticmethod
    def _host(monkeypatch: pytest.MonkeyPatch, machine: str, pointer_bytes: int = 8) -> None:
        monkeypatch.setattr(sg, "_host_machine", lambda: machine.lower())
        monkeypatch.setattr(sg, "_host_pointer_bytes", lambda: pointer_bytes)

    @pytest.mark.parametrize("machine", ["x86_64", "AMD64", "arm64", "aarch64", "ppc64le", "s390x"])
    def test_an_unreadable_platform_on_a_known_64_bit_machine_is_let_through(
        self, monkeypatch: pytest.MonkeyPatch, machine: str
    ) -> None:
        self._host(monkeypatch, machine)
        probe = _Probe(None)
        SnowflakeIacPlugin().check_host(_module(), probe)
        assert probe.calls == 1

    @pytest.mark.parametrize("machine", ["i686", "i386", "x86", "armv7l", "mips", "riscv64", ""])
    def test_an_unreadable_platform_on_a_32_bit_or_unknown_machine_is_refused(
        self, monkeypatch: pytest.MonkeyPatch, machine: str
    ) -> None:
        self._host(monkeypatch, machine)
        with pytest.raises(UnsupportedBindingError) as refused:
            SnowflakeIacPlugin().check_host(_module(), _Probe(None))
        assert refused.value.kind == "snowflake-row-filter-narrow-host"
        assert "OpenTofu platform could not be read" in str(refused.value)
        assert "64-bit OpenTofu" in str(refused.value)

    def test_an_unreadable_platform_with_32_bit_pointers_on_a_64_bit_machine_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A 32-bit interpreter on a 64-bit system.
        self._host(monkeypatch, "x86_64", pointer_bytes=4)
        with pytest.raises(UnsupportedBindingError) as refused:
            SnowflakeIacPlugin().check_host(_module(), _Probe(None))
        assert "32-bit pointers" in str(refused.value)

    def test_a_readable_platform_is_judged_by_itself_not_by_this_machine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._host(monkeypatch, "i686", pointer_bytes=4)
        SnowflakeIacPlugin().check_host(_module(), _Probe("linux_amd64"))
        self._host(monkeypatch, "x86_64")
        with pytest.raises(UnsupportedBindingError):
            SnowflakeIacPlugin().check_host(_module(), _Probe("linux_386"))

    def test_a_filter_over_one_column_never_reads_this_machine(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def asked() -> str:
            raise AssertionError("the machine was read")

        monkeypatch.setattr(sg, "_host_machine", asked)
        probe = _Probe(None)
        SnowflakeIacPlugin().check_host(_module(_ONE, _ONE_WHERE), probe)
        assert probe.calls == 0

    @pytest.mark.parametrize("text", ["", "not json", "[]", "null", "{}"])
    def test_text_that_is_not_a_module_is_not_judged(self, text: str) -> None:
        probe = _Probe("linux_386")
        SnowflakeIacPlugin().check_host(text, probe)
        assert probe.calls == 0


class _Reached(Exception):
    """The run got past the host check, to the step after it."""


@pytest.fixture
def steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> List[str]:
    """``_open_engine`` with everything outside the host check stubbed, and the steps it took."""
    taken: List[str] = []
    target = SimpleNamespace(backend=None, origin="default", workdir=tmp_path, encryption=None)

    def emitted(plugin: Any, contract: Any, _target: Any, _logger: Any) -> Tuple[str, List[Any]]:
        taken.append("emit")
        return build_module(plugin, contract), []

    def reached(*_a: Any, **_k: Any) -> None:
        taken.append("lock")
        raise _Reached

    monkeypatch.setattr(engine.runner, "tofu_path", lambda: "/usr/local/bin/tofu")
    monkeypatch.setattr(engine.runner, "require_tofu_version", lambda: None)
    monkeypatch.setattr(engine, "resolve_state_target", lambda *_a, **_k: target)
    monkeypatch.setattr(engine, "emit_module", emitted)
    monkeypatch.setattr(engine, "make_workdir", lambda _target: None)
    monkeypatch.setattr(engine, "write_module", lambda *_a: None)
    monkeypatch.setattr(engine, "write_dependency_lock", reached)
    monkeypatch.setattr(engine.runner, "tofu_init", lambda *_a, **_k: taken.append("init"))
    return taken


def _open(columns: List[Tuple[str, str]], where: str) -> Any:
    args = SimpleNamespace(provider=None)
    return engine._open_engine(
        args, logging.getLogger(__name__), _contract(columns, where), with_report=False
    )


class TestEngineHook:
    def test_the_refusal_is_a_typed_error_of_the_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        eng = SimpleNamespace(plugin=SnowflakeIacPlugin(), module=_module())
        monkeypatch.setattr(engine.runner, "tofu_platform", lambda: "linux_386")
        with pytest.raises(CLIError) as refused:
            engine._refuse_unsupported_host(eng)
        assert refused.value.event == "unsupported_binding"
        assert refused.value.context["kind"] == "snowflake-row-filter-narrow-host"
        assert "64-bit" in refused.value.context["error"]

    def test_a_plugin_without_the_capability_is_left_alone(self) -> None:
        engine._refuse_unsupported_host(SimpleNamespace(plugin=object(), module=_module()))

    def test_the_host_is_checked_after_the_module_is_emitted_and_before_anything_else(
        self, steps: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(engine.runner, "tofu_platform", lambda: "linux_386")
        with pytest.raises(CLIError) as refused:
            _open(_TWO, _TWO_WHERE)
        assert refused.value.context["kind"] == "snowflake-row-filter-narrow-host"
        assert steps == ["emit"]

    def test_a_64_bit_build_goes_on_to_the_next_step(
        self, steps: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(engine.runner, "tofu_platform", lambda: "linux_amd64")
        with pytest.raises(_Reached):
            _open(_TWO, _TWO_WHERE)
        assert steps == ["emit", "lock"]

    def test_a_filter_over_one_column_asks_nothing_of_tofu(
        self, steps: List[str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def asked() -> None:
            raise AssertionError("the platform of tofu was read")

        monkeypatch.setattr(engine.runner, "tofu_platform", asked)
        with pytest.raises(_Reached):
            _open(_ONE, _ONE_WHERE)
        assert steps == ["emit", "lock"]
