# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""The built-in clouds are named when ``fluid_build.iac`` loads and imported on first use.

``fluid validate`` reaches ``fluid_build.iac`` for the helpers that check a contract, and the
package used to import and instantiate all five cloud plugins (about 70 ms) whatever the
contract named. These tests pin the other behaviour: a cloud's module loads when something reads
its plugin, and nothing else changes: the names, their order, the allow/block policy, and the
dict-like table that tests and plugins read and write.

Each import check runs in a fresh interpreter: the test process has every cloud loaded already.
"""

from __future__ import annotations

import json
import operator
import os
import subprocess
import sys
import textwrap

import pytest

from fluid_build.iac import registry as iac_registry

pytestmark = [pytest.mark.unit]

CLOUDS = ["aws", "confluent", "databricks", "gcp", "kafka", "snowflake"]
CLOUD_MODULES = [f"fluid_build.iac.providers.{cloud}" for cloud in CLOUDS]


def _fresh(code: str, **env: str):
    """Run ``code`` in a clean interpreter and return its last stdout line decoded as JSON."""
    keep = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT", "USERPROFILE")
    child_env = {k: os.environ[k] for k in keep if k in os.environ}
    child_env["PYTHONNOUSERSITE"] = "1"
    child_env.update(env)
    out = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(code)],
        capture_output=True,
        text=True,
        check=True,
        env=child_env,
    ).stdout.splitlines()
    return json.loads(out[-1])


_LOADED = "sorted(m for m in sys.modules if m.startswith('fluid_build.iac.providers.'))"


def test_importing_the_package_loads_no_cloud_module():
    loaded = _fresh(f"""
        import json, sys
        import fluid_build.iac
        print(json.dumps({_LOADED}))
        """)
    assert loaded == []


def test_the_clouds_are_named_without_being_loaded():
    seen = _fresh(f"""
        import json, sys
        from fluid_build.iac import IAC_PLUGINS, known_iac_platforms
        from fluid_build.iac.registry import IacProviderChoices, reserved_iac_names
        choices = IacProviderChoices()
        print(json.dumps({{
            "names": list(IAC_PLUGINS),
            "known": known_iac_platforms(),
            "in": "aws" in IAC_PLUGINS,
            "choice": "snowflake" in choices,
            "reserved": all(c in reserved_iac_names() for c in ["aws", "gcp", "snowflake"]),
            "size": len(IAC_PLUGINS),
            "loaded": {_LOADED},
        }}))
        """)
    assert seen["names"] == CLOUDS
    assert seen["known"] == CLOUDS
    assert seen["in"] and seen["choice"] and seen["reserved"]
    assert seen["size"] == len(CLOUDS)
    assert seen["loaded"] == []


@pytest.mark.parametrize("cloud", CLOUDS)
def test_reading_one_cloud_loads_that_cloud_alone(cloud):
    seen = _fresh(f"""
        import json, sys
        from fluid_build.iac import get_iac_plugin
        first = get_iac_plugin({cloud!r})
        again = get_iac_plugin({cloud!r})
        print(json.dumps({{
            "same": first is again,
            "class": type(first).__name__,
            "loaded": {_LOADED},
        }}))
        """)
    assert seen["same"] is True
    assert seen["class"].lower().startswith(cloud)
    modules = [m for m in seen["loaded"] if m.count(".") == 3]
    assert [m for m in modules if m in CLOUD_MODULES] == [f"fluid_build.iac.providers.{cloud}"]


def test_a_blocked_cloud_is_never_listed_or_imported():
    seen = _fresh(
        f"""
        import json, sys
        from fluid_build.iac import IAC_PLUGINS, get_iac_plugin, known_iac_platforms
        print(json.dumps({{
            "names": list(IAC_PLUGINS),
            "known": known_iac_platforms(),
            "plugin": get_iac_plugin("snowflake") is None,
            "loaded": {_LOADED},
        }}))
        """,
        FLUID_PLUGINS_BLOCKLIST="snowflake",
    )
    assert seen["names"] == [c for c in CLOUDS if c != "snowflake"]
    assert "snowflake" not in seen["known"]
    assert seen["plugin"] is True
    assert "fluid_build.iac.providers.snowflake" not in seen["loaded"]


def test_an_allowlist_keeps_the_other_clouds_unlisted():
    seen = _fresh(
        """
        import json
        from fluid_build.iac import IAC_PLUGINS
        print(json.dumps(list(IAC_PLUGINS)))
        """,
        FLUID_PLUGINS_ALLOWLIST="gcp",
    )
    assert seen == ["gcp"]


def test_concurrent_first_reads_build_one_plugin():
    seen = _fresh("""
        import json, threading
        from fluid_build.iac import IAC_PLUGINS
        got, barrier = [], threading.Barrier(8)
        def read():
            barrier.wait()
            got.append(IAC_PLUGINS["aws"])
        threads = [threading.Thread(target=read) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        print(json.dumps({"one": len({id(p) for p in got}) == 1, "n": len(got)}))
        """)
    assert seen == {"one": True, "n": 8}


class TestTheTableInProcess:
    """The table is read and written like a dict by tests, plugins and the registry itself."""

    @pytest.fixture(autouse=True)
    def _restore(self):
        before = dict(iac_registry.IAC_PLUGINS)
        yield
        iac_registry.IAC_PLUGINS.clear()
        iac_registry.IAC_PLUGINS.update(before)

    def test_it_lists_the_clouds_in_registration_order_with_their_plugins(self):
        table = iac_registry.IAC_PLUGINS
        assert list(table)[: len(CLOUDS)] == CLOUDS
        assert [type(table[c]).__module__ for c in CLOUDS] == CLOUD_MODULES

    def test_a_snapshot_restores_after_clear(self):
        table = iac_registry.IAC_PLUGINS
        snapshot = dict(table)
        table.clear()
        assert len(table) == 0 and "aws" not in table and table.get("aws") is None
        table.update(snapshot)
        assert dict(table) == snapshot
        assert table["aws"] is snapshot["aws"]

    def test_a_missing_name_is_a_key_error_and_get_gives_the_default(self):
        table = iac_registry.IAC_PLUGINS
        with pytest.raises(KeyError):
            operator.getitem(table, "nosuchcloud")
        sentinel = object()
        assert table.get("nosuchcloud", sentinel) is sentinel

    def test_a_plugin_can_replace_a_cloud_and_be_removed(self):
        table = iac_registry.IAC_PLUGINS
        fake = object()
        table["aws"] = fake
        assert table["aws"] is fake
        popped = table.pop("aws")
        assert popped is fake
        assert "aws" not in table
        table["aws"] = fake
        del table["aws"]
        popped_again = table.pop("aws", None)
        assert popped_again is None

    def test_a_cloud_registered_by_location_is_listed_and_loads_on_first_read(self, monkeypatch):
        monkeypatch.setattr(iac_registry, "_INTREE", dict(iac_registry._INTREE))
        iac_registry.register_builtin_iac_plugin(
            "tinycloud", "fluid_build.iac.providers.confluent", "ConfluentIacPlugin"
        )
        assert "tinycloud" in iac_registry.IAC_PLUGINS
        assert type(iac_registry.IAC_PLUGINS["tinycloud"]).__name__ == "ConfluentIacPlugin"

    def test_a_blocked_cloud_registered_by_location_is_skipped(self, monkeypatch):
        monkeypatch.setenv("FLUID_PLUGINS_BLOCKLIST", "tinycloud")
        monkeypatch.setattr(iac_registry, "_INTREE", dict(iac_registry._INTREE))
        iac_registry.register_builtin_iac_plugin(
            "tinycloud", "fluid_build.iac.providers.confluent", "ConfluentIacPlugin"
        )
        assert "tinycloud" not in iac_registry.IAC_PLUGINS
        assert "tinycloud" not in iac_registry._INTREE

    def test_a_cloud_that_cannot_be_imported_fails_when_read_not_when_listed(self, monkeypatch):
        monkeypatch.setattr(iac_registry, "_INTREE", dict(iac_registry._INTREE))
        iac_registry.register_builtin_iac_plugin(
            "ghostcloud", "fluid_build.iac.providers.nosuch", "X"
        )
        assert "ghostcloud" in iac_registry.IAC_PLUGINS
        with pytest.raises(ModuleNotFoundError):
            iac_registry.IAC_PLUGINS["ghostcloud"]

    def test_the_reset_restores_a_cloud_an_override_replaced_that_was_never_loaded(
        self, monkeypatch
    ):
        """``reset_iac_plugin_cache`` puts back the built-in as it was registered: still unloaded."""
        monkeypatch.setattr(iac_registry, "_INTREE", dict(iac_registry._INTREE))
        iac_registry.register_builtin_iac_plugin(
            "tinycloud", "fluid_build.iac.providers.confluent", "ConfluentIacPlugin"
        )
        replacement = object()
        iac_registry.IAC_PLUGINS["tinycloud"] = replacement
        iac_registry.IAC_ENTRYPOINT_PLUGINS.add("tinycloud")
        iac_registry.reset_iac_plugin_cache()
        assert iac_registry.IAC_PLUGINS["tinycloud"] is not replacement
        assert type(iac_registry.IAC_PLUGINS["tinycloud"]).__name__ == "ConfluentIacPlugin"


def test_a_broken_built_in_fails_loudly_when_read_and_can_be_deleted(monkeypatch):
    monkeypatch.setattr(iac_registry, "_INTREE", dict(iac_registry._INTREE))
    before = dict(iac_registry.IAC_PLUGINS)
    iac_registry.register_builtin_iac_plugin("ghost", "fluid_build.iac.providers.nosuch", "X")
    try:
        with pytest.raises(ModuleNotFoundError):
            iac_registry.IAC_PLUGINS.get("ghost")
        with pytest.raises(ModuleNotFoundError):
            iac_registry.get_iac_plugin("ghost")
        del iac_registry.IAC_PLUGINS["ghost"]
        assert "ghost" not in iac_registry.IAC_PLUGINS
    finally:
        iac_registry.IAC_PLUGINS.clear()
        iac_registry.IAC_PLUGINS.update(before)
