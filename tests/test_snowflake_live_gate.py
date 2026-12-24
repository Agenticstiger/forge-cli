# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for ``scripts/snowflake_live_gate.py``, the release gate for the live Snowflake tests.

The gate decides whether a release has been proven against a real account, so each rule it
states is pinned here with a fake connection: no account, no tofu, no network. The rules:

* every live harness names its objects from the run's family, so the sweep can be exact;
* a skipped or failed live test, or a live file that proved nothing, fails the gate;
* the sweep runs last, also after a failure or an interrupt, and drops only what carries the
  run's family and the session role owns;
* nothing it prints or writes holds a credential or an account id;
* a live test file the gate does not know about fails this suite.
"""

from __future__ import annotations

import errno
import getpass
import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import types
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pytest

_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _ROOT / "scripts" / "snowflake_live_gate.py"
_spec = importlib.util.spec_from_file_location("snowflake_live_gate", _SCRIPT)
assert _spec and _spec.loader
gate = importlib.util.module_from_spec(_spec)
sys.modules["snowflake_live_gate"] = gate
_spec.loader.exec_module(gate)
_REAL_RUN_TIER = gate.run_tier  # the fixtures below replace it on the module
_REAL_PREFLIGHT = gate.preflight

_GATE_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

RUN = "3F9A1C"
FAMILY = f"FLUID_GATE_{RUN}"
ROLE = "FLUID_IACTEST"
# Test values only: the secrets a leak check looks for.
SECRET = "sentinel-passphrase-value"  # pragma: allowlist secret
ACCOUNT = "SENTINELORG-SENTINELACCT"


# ---------------------------------------------------------------------------
# A connection that answers SHOW and DROP the way the gate reads them
# ---------------------------------------------------------------------------

_SHOW = re.compile(r"SHOW (DATABASES|ROLES|WAREHOUSES|EXTERNAL VOLUMES) LIKE '(.*)'")
_GRANTS = re.compile(r'SHOW GRANTS ON EXTERNAL VOLUME "(.*)"')
_DROP = re.compile(r'DROP (DATABASE|ROLE|WAREHOUSE|EXTERNAL VOLUME) IF EXISTS "(.*)"')
_KIND_OF = {
    "DATABASE": "DATABASES",
    "ROLE": "ROLES",
    "WAREHOUSE": "WAREHOUSES",
    "EXTERNAL VOLUME": "EXTERNAL VOLUMES",
}
_KINDS = tuple(_KIND_OF.values())


def _like(name: str, pattern: str) -> bool:
    """Snowflake's LIKE: ``%`` any run, ``_`` any one character, ignoring case."""
    regex = "".join(".*" if c == "%" else "." if c == "_" else re.escape(c) for c in pattern)
    return re.fullmatch(regex, name, re.IGNORECASE) is not None


class _Cursor:
    def __init__(self, conn: "_Conn") -> None:
        self.conn = conn
        self.description: Any = None
        self._rows: List[Tuple[Any, ...]] = []

    def execute(self, sql: str) -> None:
        self.conn.statements.append(sql)
        self.description, self._rows = None, []
        if any(part in sql for part in self.conn.fail_on):
            raise RuntimeError(f"cannot read on account {ACCOUNT}")
        show, grants, drop = _SHOW.fullmatch(sql), _GRANTS.fullmatch(sql), _DROP.fullmatch(sql)
        if sql == "SELECT CURRENT_ROLE()":
            self.description, self._rows = [("CURRENT_ROLE()",)], [(self.conn.role,)]
        elif sql.startswith("SELECT IS_ROLE_IN_SESSION("):
            asked = re.findall(r"IS_ROLE_IN_SESSION\('(\w+)'\)", sql)
            self.description = [(f"IS_ROLE_IN_SESSION('{name}')",) for name in asked]
            self._rows = [tuple(name in self.conn.in_session for name in asked)]
        elif show:
            kind, pattern = show.group(1), show.group(2)
            matching = [o for o in self.conn.objects[kind] if _like(o[0], pattern)]
            if kind == "EXTERNAL VOLUMES":  # the listing has no owner column
                self.description = [("name",), ("allow_writes",), ("comment",)]
                self._rows = [(name, "true", "") for name, _owner in matching]
            else:
                self.description = [("created_on",), ("name",), ("owner",)]
                self._rows = [("2026-12-17", name, owner) for name, owner in matching]
        elif grants:
            name = grants.group(1).replace('""', '"')
            self.description = [("privilege",), ("granted_on",), ("name",), ("grantee_name",)]
            self._rows = [("USAGE", "EXTERNAL_VOLUME", name, "A_READER")] + [
                ("OWNERSHIP", "EXTERNAL_VOLUME", name, owner)
                for volume, owner in self.conn.objects["EXTERNAL VOLUMES"]
                if volume == name
            ]
        elif drop:
            name = drop.group(2).replace('""', '"')
            if name in self.conn.interrupt:
                raise KeyboardInterrupt  # a second Ctrl-C that reaches the drop
            if name in self.conn.refuse:
                raise RuntimeError(f"insufficient privileges on account {ACCOUNT}")
            group = _KIND_OF[drop.group(1)]
            self.conn.objects[group] = [o for o in self.conn.objects[group] if o[0] != name]

    def fetchall(self) -> List[Tuple[Any, ...]]:
        return list(self._rows)

    def close(self) -> None:
        return None


class _Conn:
    def __init__(self, objects: Dict[str, List[Tuple[str, str]]], role: str = ROLE) -> None:
        self.objects = {kind: list(objects.get(kind, [])) for kind in _KINDS}
        self.role = role
        self.statements: List[str] = []
        self.refuse: set = set()
        self.interrupt: set = set()
        self.fail_on: set = set()  # statements that raise: any text found in the SQL
        self.in_session: set = set()  # roles that reach the session through grants
        self.closed = False

    def cursor(self) -> _Cursor:
        return _Cursor(self)

    def close(self) -> None:
        self.closed = True

    def names(self, kind: str) -> List[str]:
        return [name for name, _owner in self.objects[kind]]


def _account() -> Dict[str, List[Tuple[str, str]]]:
    return {
        "DATABASES": [
            (f"{FAMILY}_AB12CD_0123456789", ROLE),  # the IaC tier's database
            (f"{FAMILY}_LIVE_0A0A0A", ROLE),  # the shared helper's
            (f"{FAMILY}_POLICY_ABCDEF", ROLE),  # the policy test's
            (f"{FAMILY}_POLICY_FFFFFF", "SOMEONE_ELSE"),  # another role's: not ours to drop
            ("FLUID_GATE_77AA00_LIVE_000000", ROLE),  # another run
            (f"{FAMILY}XYZ", ROLE),  # LIKE lists it, the family does not own it
            ("FLUID_IACTEST_3F9A1C_0123456789", ROLE),  # a lane's own run
            ("LIBRARY_ARCHIVE", ROLE),
        ],
        "ROLES": [(f"{FAMILY}_LIVE_0A0A0A_READER", ROLE), ("FLUID_IACTEST", "ACCOUNTADMIN")],
        "WAREHOUSES": [(f"{FAMILY}_LIVE_HP_WH_01234567", ROLE), ("FLUID_IACTEST_WH", "SYSADMIN")],
    }


def _connect(conn: _Conn):
    return lambda _environ: conn


# ---------------------------------------------------------------------------
# One family names every object of a run
# ---------------------------------------------------------------------------


class TestTheRunsFamily:
    @pytest.mark.parametrize("bad", ["", "3f9a1c", "3F9A1", "3F9A1CD", "3F9A1G", "../x", "3F9A1C%"])
    def test_a_run_id_is_six_upper_case_hex_digits(self, bad):
        with pytest.raises(ValueError):
            gate.family_for(bad)

    def test_a_new_run_id_is_accepted_by_the_family_rule(self):
        for _ in range(20):
            assert gate.family_for(gate.new_run()).startswith("FLUID_GATE_")

    def test_every_harness_names_its_objects_from_the_family(self, monkeypatch):
        """The names the three harnesses build all start with ``<family>_``, which is what lets
        the sweep be exact: it drops the family and touches nothing of a lane's own run."""
        from tests._infrastructure import live_snowflake
        from tests.iac._live_names import LiveNames

        env = gate.run_environment({"PATH": "/bin"}, RUN)
        assert env["FLUID_IAC_LIVE_SNOWFLAKE"] == "1"
        for name in ("FLUID_SNOWFLAKE_TEST_PREFIX", "FLUID_POLICY_LIVE_DB_PREFIX"):
            assert env[name].startswith(f"{FAMILY}_")

        iac = LiveNames.for_this_process(env)
        for database in (iac.snowflake_database(), iac.snowflake_database("CAPPROBE")):
            assert database.startswith(f"{FAMILY}_")
        # the external volume is account level: its name comes from the contract id
        from fluid_build.providers._iceberg_catalog import iceberg_external_volume_name

        volume = iceberg_external_volume_name({"id": iac.iceberg_contract_id()})
        assert volume.startswith(f"{FAMILY}_") and volume.endswith("_VOL")

        monkeypatch.setenv("FLUID_SNOWFLAKE_TEST_PREFIX", env["FLUID_SNOWFLAKE_TEST_PREFIX"])
        assert live_snowflake.database_name().startswith(f"{FAMILY}_")
        assert live_snowflake.name_prefix().startswith(f"{FAMILY}_")
        # the policy test names its database through its own helper
        from tests.policy.test_policy_snowflake_live import scratch_database_name

        monkeypatch.setenv("FLUID_POLICY_LIVE_DB_PREFIX", env["FLUID_POLICY_LIVE_DB_PREFIX"])
        assert scratch_database_name().startswith(f"{FAMILY}_")

    def test_the_policy_and_happy_path_helpers_name_their_objects_from_the_family(
        self, monkeypatch
    ):
        """The names are built by helpers the live tests call, so these checks fail when a
        helper stops using the run's prefix; the calls themselves are checked below."""
        import ast

        from tests.policy import test_policy_snowflake_live as policy
        from tests.providers import test_snowflake_live_happy_path as happy

        env = gate.run_environment({"PATH": "/bin"}, RUN)
        for name in ("FLUID_SNOWFLAKE_TEST_PREFIX", "FLUID_POLICY_LIVE_DB_PREFIX"):
            monkeypatch.setenv(name, env[name])

        database = policy.scratch_database_name()
        assert re.fullmatch(f"{FAMILY}_POLICY_[0-9A-F]{{6}}", database)
        assert policy.scratch_database_name() != database  # a fresh token each time
        monkeypatch.delenv("FLUID_POLICY_LIVE_DB_PREFIX")
        assert policy.scratch_database_name().startswith("FLUID_POLICYTEST_")

        for name in (happy.warehouse_name("0A1B2C3D"), happy.database_name("0A1B2C3D")):
            assert name.startswith(f"{FAMILY}_") and name.endswith("_0A1B2C3D")
        assert happy.warehouse_name("0A1B2C3D") != happy.database_name("0A1B2C3D")
        assert happy.schema_name("0A1B2C3D") == "HP_0A1B2C3D"  # inside the family's database

        def _called(path: Path, function: str, helpers: set) -> set:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            node = next(
                n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function
            )
            return {
                n.func.id
                for n in ast.walk(node)
                if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in helpers
            }

        assert _called(
            _ROOT / "tests/providers/test_snowflake_live_happy_path.py",
            "test_snowflake_live_happy_path",
            {"warehouse_name", "database_name", "schema_name"},
        ) == {"warehouse_name", "database_name", "schema_name"}
        iceberg = _ROOT / "tests/iac/test_iac_snowflake_live.py"
        assert "iceberg_contract_id" in iceberg.read_text(encoding="utf-8")
        assert _called(
            _ROOT / "tests/policy/test_policy_snowflake_live.py",
            "session",
            {"scratch_database_name"},
        ) == {"scratch_database_name"}

    def test_the_account_is_derived_from_the_organization_and_account_names(self):
        env = gate.run_environment(
            {
                "SNOWFLAKE_ORGANIZATION_NAME": "SENTINELORG",
                "SNOWFLAKE_ACCOUNT_NAME": "SENTINELACCT",
            },
            RUN,
        )
        assert env["SNOWFLAKE_ACCOUNT"] == ACCOUNT

    def test_an_explicit_account_is_left_alone(self):
        base = {
            "SNOWFLAKE_ACCOUNT": "explicit-account",
            "SNOWFLAKE_ORGANIZATION_NAME": "SENTINELORG",
            "SNOWFLAKE_ACCOUNT_NAME": "SENTINELACCT",
        }
        assert gate.run_environment(base, RUN)["SNOWFLAKE_ACCOUNT"] == "explicit-account"
        assert "SNOWFLAKE_ACCOUNT" not in gate.run_environment({}, RUN)

    def test_the_run_environment_keeps_the_callers_settings_and_caps_threads(self):
        env = gate.run_environment({"SNOWFLAKE_USER": "someone", "OMP_NUM_THREADS": "4"}, RUN)
        assert env["SNOWFLAKE_USER"] == "someone"
        assert env["OMP_NUM_THREADS"] == "4"  # an operator's own cap stands
        assert env["MKL_NUM_THREADS"] == "1"


class TestTheCodeUnderTest:
    @pytest.fixture
    def installed(self, tmp_path):
        """Another ``fluid_build``, as an old install in the environment would be."""
        package = tmp_path / "site" / "fluid_build"
        package.mkdir(parents=True)
        (package / "__init__.py").write_text("", encoding="utf-8")
        return str(package.parent)

    def test_this_checkout_comes_before_another_install(self, installed):
        env = gate.run_environment({**os.environ, "PYTHONPATH": installed}, RUN)

        assert env["PYTHONPATH"].split(os.pathsep) == [str(_ROOT), installed]
        assert gate.forge_from_elsewhere(env) == []

    def test_a_subprocess_that_would_import_the_other_install_is_named(self, installed):
        env = {**os.environ, "PYTHONPATH": installed}

        assert gate.forge_from_elsewhere(env) == ["a subprocess"]


# ---------------------------------------------------------------------------
# The sweep
# ---------------------------------------------------------------------------


class TestSweep:
    def test_drops_the_family_the_session_role_owns_and_reports_the_rest_of_the_family(self):
        conn = _Conn(_account())
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert sorted(result.dropped) == sorted(
            [
                f"{FAMILY}_AB12CD_0123456789",
                f"{FAMILY}_LIVE_0A0A0A",
                f"{FAMILY}_POLICY_ABCDEF",
                f"{FAMILY}_LIVE_0A0A0A_READER",
                f"{FAMILY}_LIVE_HP_WH_01234567",
            ]
        )
        foreign = f"{FAMILY}_POLICY_FFFFFF"
        assert result.left == [f"DATABASE {foreign} (owned by another role, not dropped)"]
        assert not result.clean and conn.closed
        assert sorted(conn.names("DATABASES")) == sorted(
            [
                foreign,
                "FLUID_GATE_77AA00_LIVE_000000",
                f"{FAMILY}XYZ",
                "FLUID_IACTEST_3F9A1C_0123456789",
                "LIBRARY_ARCHIVE",
            ]
        )
        assert conn.names("ROLES") == ["FLUID_IACTEST"]
        assert conn.names("WAREHOUSES") == ["FLUID_IACTEST_WH"]
        assert f'DROP DATABASE IF EXISTS "{FAMILY}_LIVE_0A0A0A"' in conn.statements

    def test_an_object_that_cannot_be_dropped_is_left_and_fails_the_sweep(self):
        conn = _Conn(_account())
        stuck = f"{FAMILY}_LIVE_0A0A0A"
        conn.refuse.add(stuck)
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.failed == [(stuck, "RuntimeError")]
        assert stuck in result.left and not result.clean
        assert ACCOUNT not in repr(result)  # the service's message never reaches the result

    def test_a_sign_in_failure_is_reported_by_class_only(self):
        def _refused(_environ):
            raise ConnectionError(f"account {ACCOUNT} is locked")

        result = gate.sweep_family({}, FAMILY, connect=_refused)
        assert not result.clean and "ConnectionError" in result.error
        assert ACCOUNT not in repr(result)

    @pytest.mark.parametrize(
        "family",
        ["FLUID_IACTEST", "FLUID_GATE_", "FLUID_GATE_XYZ", "FLUID_GATE_3f9a1c", "fluid_gate_3F9A1C"]
        + ["FLUID_GATE_3F9A1C%", "FLUID_GATE_3F9A1C_X", "", "%"],
    )
    def test_it_refuses_a_name_that_is_not_a_gate_family(self, family):
        conn = _Conn(_account())
        with pytest.raises(ValueError):
            gate.sweep_family({}, family, connect=_connect(conn))
        assert conn.statements == []

    def test_an_empty_account_is_clean(self):
        conn = _Conn({"DATABASES": [], "ROLES": [], "WAREHOUSES": []})
        assert gate.sweep_family({}, FAMILY, connect=_connect(conn)).clean

    def test_a_name_with_a_double_quote_is_dropped_with_the_quote_doubled(self):
        name = f'{FAMILY}_A"B'
        conn = _Conn({"DATABASES": [(name, ROLE)]})
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert f'DROP DATABASE IF EXISTS "{FAMILY}_A""B"' in conn.statements
        assert result.dropped == [name] and result.clean

    def test_a_lower_or_mixed_case_look_alike_is_never_dropped(self):
        look_alikes = [(f"{FAMILY.lower()}_x", ROLE), (f"Fluid_Gate_{RUN}_y", ROLE)]
        conn = _Conn({"DATABASES": look_alikes, "ROLES": look_alikes})
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.dropped == [] and result.clean
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert conn.names("DATABASES") == [name for name, _ in look_alikes]

    def test_the_drop_order_is_databases_then_external_volumes_roles_warehouses(self):
        conn = _Conn(
            {
                "WAREHOUSES": [(f"{FAMILY}_W", ROLE)],
                "ROLES": [(f"{FAMILY}_R", ROLE)],
                "EXTERNAL VOLUMES": [(f"{FAMILY}_V", ROLE)],
                "DATABASES": [(f"{FAMILY}_D", ROLE)],
            }
        )
        gate.sweep_family({}, FAMILY, connect=_connect(conn))
        drops = [s for s in conn.statements if s.startswith("DROP ")]
        assert drops == [
            f'DROP DATABASE IF EXISTS "{FAMILY}_D"',
            f'DROP EXTERNAL VOLUME IF EXISTS "{FAMILY}_V"',
            f'DROP ROLE IF EXISTS "{FAMILY}_R"',
            f'DROP WAREHOUSE IF EXISTS "{FAMILY}_W"',
        ]

    def test_an_external_volume_is_listed_with_like_and_owned_by_grant(self):
        mine, theirs = f"{FAMILY}_VOL_MINE", f"{FAMILY}_VOL_THEIRS"
        conn = _Conn({"EXTERNAL VOLUMES": [(mine, ROLE), (theirs, "SOMEONE_ELSE")]})
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert f"SHOW EXTERNAL VOLUMES LIKE '{FAMILY}%'" in conn.statements
        assert f'SHOW GRANTS ON EXTERNAL VOLUME "{mine}"' in conn.statements
        assert result.dropped == [mine] and not result.clean
        assert result.left == [f"EXTERNAL VOLUME {theirs} (owned by another role, not dropped)"]
        assert conn.names("EXTERNAL VOLUMES") == [theirs]

    def test_an_interrupt_that_reaches_a_drop_does_not_end_the_sweep(self):
        first, second = f"{FAMILY}_A", f"{FAMILY}_B"
        conn = _Conn({"DATABASES": [(first, ROLE), (second, ROLE)]})
        conn.interrupt.add(first)
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.failed == [(first, "KeyboardInterrupt")]
        assert result.dropped == [second] and result.left == [first] and not result.clean
        assert conn.closed

    def test_a_family_object_of_another_owner_is_not_dropped_and_is_reported(self):
        theirs = [(f"{FAMILY}_A", "SOMEONE_ELSE")]
        conn = _Conn({"DATABASES": theirs, "ROLES": theirs, "WAREHOUSES": theirs})
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert result.dropped == [] and not result.clean
        assert result.left == [
            f"DATABASE {FAMILY}_A (owned by another role, not dropped)",
            f"ROLE {FAMILY}_A (owned by another role, not dropped)",
            f"WAREHOUSE {FAMILY}_A (owned by another role, not dropped)",
        ]
        assert "as the role that made the objects" in gate._sweep_line(result)

    def test_an_object_of_another_owner_without_the_family_is_neither_dropped_nor_reported(self):
        others = [
            ("LIBRARY_ARCHIVE", "SOMEONE_ELSE"),
            (f"{FAMILY.lower()}_x", "SOMEONE_ELSE"),
            ("FLUID_GATE_77AA00_LIVE_000000", "SOMEONE_ELSE"),
            (f"{FAMILY}XYZ", "SOMEONE_ELSE"),
        ]
        conn = _Conn({"DATABASES": others})
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert result.left == [] and result.clean

    def test_an_external_volume_that_cannot_be_dropped_is_left_and_fails_the_sweep(self):
        stuck = f"{FAMILY}_VOL_STUCK"
        conn = _Conn({"EXTERNAL VOLUMES": [(stuck, ROLE)]})
        conn.refuse.add(stuck)
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.left == [stuck] and not result.clean

    @pytest.mark.parametrize("role", ["ACCOUNTADMIN", "ORGADMIN", "securityadmin"])
    def test_a_session_that_is_an_admin_role_drops_nothing_and_fails_the_sweep(self, role):
        conn = _Conn(_account(), role=role)
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert not result.clean and result.dropped == []
        assert "never runs as an admin role" in result.error
        assert "nothing was dropped" in result.error and conn.closed

    def test_a_session_that_reaches_an_admin_role_through_a_grant_drops_nothing(self):
        conn = _Conn(_account())
        conn.in_session = {"SECURITYADMIN"}
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert not result.clean and "SECURITYADMIN" in result.error and conn.closed

    def test_a_role_check_that_cannot_run_is_not_a_clean_sweep(self):
        conn = _Conn(_account())
        conn.fail_on.add("IS_ROLE_IN_SESSION")
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert not [s for s in conn.statements if s.startswith("DROP ")]
        assert not result.clean and "the sweep stopped" in result.error and conn.closed


# ---------------------------------------------------------------------------
# Starting: what stops the gate, said without a value
# ---------------------------------------------------------------------------

_SETTINGS = {
    "SNOWFLAKE_ACCOUNT": ACCOUNT,
    "SNOWFLAKE_USER": "sentinel-user",
    "SNOWFLAKE_ROLE": ROLE,
    "SNOWFLAKE_WAREHOUSE": "SENTINEL_WH",
    "SNOWFLAKE_PRIVATE_KEY_PATH": "/sentinel/key.p8",
    "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE": SECRET,
}


@pytest.fixture()
def tools(monkeypatch):
    """tofu on PATH, a connector module, and a clean tree: what a ready machine has."""
    monkeypatch.setattr(gate.shutil, "which", lambda name: f"/usr/bin/{name}")
    package = types.ModuleType("snowflake")
    package.connector = types.ModuleType("snowflake.connector")  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "snowflake", package)
    monkeypatch.setitem(sys.modules, "snowflake.connector", package.connector)
    monkeypatch.setattr(gate, "git_state", lambda: {"commit": "abc123", "dirty": False})


class TestPreflight:
    def test_a_ready_machine_has_no_problem_and_the_role_is_read(self, tools):
        problems, facts = gate.preflight(
            _SETTINGS, allow_dirty=False, connect=_connect(_Conn(_account()))
        )
        assert problems == [] and facts["role"] == ROLE and facts["commit"] == "abc123"

    def test_missing_settings_are_named_and_no_value_is_printed(self, tools):
        env = {k: v for k, v in _SETTINGS.items() if k not in {"SNOWFLAKE_ROLE", "SNOWFLAKE_USER"}}
        problems, _facts = gate.preflight(env, allow_dirty=False, connect=_connect(_Conn({})))
        text = " ".join(problems)
        assert "SNOWFLAKE_ROLE" in text and "SNOWFLAKE_USER" in text
        assert SECRET not in text and ACCOUNT not in text

    @pytest.mark.parametrize("role", ["ACCOUNTADMIN", "accountadmin", "ORGADMIN", "SECURITYADMIN"])
    def test_an_admin_role_is_refused(self, tools, role):
        conn = _Conn(_account(), role=role)
        problems, _facts = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(conn))
        assert any("admin role" in p for p in problems)

    @pytest.mark.parametrize("admin", ["ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN"])
    def test_an_admin_role_that_reaches_the_session_through_a_grant_is_refused(self, tools, admin):
        conn = _Conn(_account())
        conn.in_session.add(admin)
        problems, facts = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(conn))
        text = " ".join(problems)
        assert admin in text and "secondary roles" in text and facts["role"] == ROLE
        for other in {"ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN"} - {admin}:
            assert other not in text
        assert ACCOUNT not in text and "sentinel-user" not in text and SECRET not in text

    def test_every_admin_role_in_the_session_is_named(self, tools):
        conn = _Conn(_account())
        conn.in_session.update({"ACCOUNTADMIN", "SECURITYADMIN"})
        problems, _facts = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(conn))
        assert "ACCOUNTADMIN" in " ".join(problems) and "SECURITYADMIN" in " ".join(problems)

    def test_no_admin_role_in_the_session_passes_and_asks_about_all_three(self, tools):
        conn = _Conn(_account())
        problems, _facts = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(conn))
        assert problems == []
        asked = [s for s in conn.statements if "IS_ROLE_IN_SESSION" in s]
        assert asked == [
            "SELECT IS_ROLE_IN_SESSION('ACCOUNTADMIN'), IS_ROLE_IN_SESSION('ORGADMIN'), "
            "IS_ROLE_IN_SESSION('SECURITYADMIN')"
        ]

    def test_a_dirty_tree_is_refused_unless_allowed(self, tools, monkeypatch):
        monkeypatch.setattr(gate, "git_state", lambda: {"commit": "abc123", "dirty": True})
        refused, _ = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(_Conn({})))
        assert any("uncommitted" in p for p in refused)
        allowed, facts = gate.preflight(_SETTINGS, allow_dirty=True, connect=_connect(_Conn({})))
        assert allowed == [] and facts["dirty"] is True

    def test_a_missing_tofu_is_named(self, tools, monkeypatch):
        monkeypatch.setattr(gate.shutil, "which", lambda name: None)
        problems, _ = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(_Conn({})))
        assert any("tofu" in p for p in problems)

    def test_a_sign_in_failure_names_the_class_only(self, tools):
        def _refused(_environ):
            raise PermissionError(f"{ACCOUNT} rejected the key {SECRET}")

        problems, _ = gate.preflight(_SETTINGS, allow_dirty=False, connect=_refused)
        text = " ".join(problems)
        assert "PermissionError" in text and ACCOUNT not in text and SECRET not in text


# ---------------------------------------------------------------------------
# Reading what a tier did
# ---------------------------------------------------------------------------

_IAC = gate.Tier("iac", ("tests/iac/test_a.py", "tests/iac/test_b.py"))


def _junit(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "tier.xml"
    path.write_text(f'<?xml version="1.0"?><testsuites><testsuite>{body}</testsuite></testsuites>')
    return path


def _case(module: str, name: str, outcome: str = "") -> str:
    return f'<testcase classname="{module}" name="{name}">{outcome}</testcase>'


class TestEvaluate:
    def test_junit_outcomes_are_read(self, tmp_path):
        report = _junit(
            tmp_path,
            _case("tests.iac.test_a", "t1")
            + _case("tests.iac.test_a", "t2", '<skipped message="opt-in"/>')
            + _case("tests.iac.test_a", "t3", "<failure/>")
            + _case("tests.iac.test_a", "t4", "<error/>"),
        )
        cases = gate.read_junit(report)
        assert [c.status for c in cases] == ["passed", "skipped", "failed", "failed"]
        assert cases[1].detail == "opt-in"

    @pytest.mark.parametrize(
        "message, expected",
        [
            (
                'failed on setup with "snowflake.connector.errors.ProgrammingError: 001003"',
                "snowflake.connector.errors.ProgrammingError",
            ),
            ('failed on teardown with "RuntimeError: boom"', "RuntimeError"),
            ('failed on setup with "KeyError"', "KeyError"),
            ("AssertionError: assert 1 == 2", "AssertionError"),
            ("", "error"),
            ("   ", "error"),
            ("12345 is not a class", "error"),
        ],
    )
    def test_the_exception_class_comes_from_the_message_and_never_the_message(
        self, tmp_path, message, expected
    ):
        report = _junit(
            tmp_path,
            f'<testcase classname="tests.iac.test_a" name="t"><error message=\'{message}\'/>'
            "</testcase>",
        )
        case = gate.read_junit(report)[0]
        assert case.status == "failed" and case.error_type == expected
        assert "001003" not in case.error_type and "boom" not in case.error_type

    def test_a_declared_exception_type_wins_over_the_message(self, tmp_path):
        report = _junit(
            tmp_path,
            '<testcase classname="tests.iac.test_a" name="t">'
            '<failure type="ValueError" message="KeyError: x"/></testcase>',
        )
        assert gate.read_junit(report)[0].error_type == "ValueError"

    def test_a_declared_type_that_is_not_a_class_name_is_not_used(self, tmp_path):
        report = _junit(
            tmp_path,
            '<testcase classname="tests.iac.test_a" name="t">'
            '<failure type="not a name!" message="TypeError: x"/></testcase>',
        )
        assert gate.read_junit(report)[0].error_type == "TypeError"

    def test_the_file_attribute_names_the_source_before_the_class_name(self, tmp_path):
        report = _junit(
            tmp_path,
            '<testcase classname="unrelated.module" name="t" file="tests/iac/test_a.py"/>'
            '<testcase classname="tests.iac.test_b.TestB" name="t"/>',
        )
        cases = gate.read_junit(report)
        assert [c.source for c in cases] == ["tests/iac/test_a", "tests/iac/test_b/TestB"]
        assert gate.evaluate(_IAC, cases, allow_skips=False) == []

    def test_every_file_passing_proves_the_tier(self, tmp_path):
        cases = gate.read_junit(
            _junit(tmp_path, _case("tests.iac.test_a", "t") + _case("tests.iac.test_b.TestB", "t"))
        )
        assert gate.evaluate(_IAC, cases, allow_skips=False) == []

    def test_a_skipped_live_test_fails_the_tier(self, tmp_path):
        cases = gate.read_junit(
            _junit(
                tmp_path,
                _case("tests.iac.test_a", "t")
                + _case("tests.iac.test_b", "t")
                + _case("tests.iac.test_b", "u", '<skipped message="provider registry outage"/>'),
            )
        )
        problems = gate.evaluate(_IAC, cases, allow_skips=False)
        assert len(problems) == 1 and "skipped" in problems[0] and "registry outage" in problems[0]
        assert gate.evaluate(_IAC, cases, allow_skips=True) == []

    def test_a_file_that_contributed_no_passing_test_fails_the_tier(self, tmp_path):
        cases = gate.read_junit(
            _junit(
                tmp_path,
                _case("tests.iac.test_a", "t")
                + _case("tests.iac.test_b", "t", '<skipped message="no credential"/>'),
            )
        )
        problems = gate.evaluate(_IAC, cases, allow_skips=True)
        assert problems == ["tests/iac/test_b.py contributed no passing test"]

    def test_a_longer_file_name_does_not_stand_in_for_the_file(self, tmp_path):
        cases = gate.read_junit(
            _junit(
                tmp_path,
                _case("tests.iac.test_a", "t") + _case("tests.iac.test_b_extra", "t"),
            )
        )
        assert "tests/iac/test_b.py contributed no passing test" in gate.evaluate(
            _IAC, cases, allow_skips=False
        )

    def test_a_failure_is_counted(self, tmp_path):
        cases = gate.read_junit(
            _junit(
                tmp_path,
                _case("tests.iac.test_a", "t")
                + _case("tests.iac.test_b", "t")
                + _case("tests.iac.test_b", "u", "<failure/>"),
            )
        )
        assert gate.evaluate(_IAC, cases, allow_skips=False) == ["1 test(s) failed"]


# ---------------------------------------------------------------------------
# The whole run
# ---------------------------------------------------------------------------


_FOUND = (
    "tests/iac/test_x_live.py",
    "tests/iac/test_y_live.py",
    "tests/cli/test_z_live.py",
    "tests/policy/test_w_live.py",
)
_TIERS = ["policy", "cli", "iac"]  # quick folders first, as the gate orders them


def _result(name: str, *, ok: bool = True) -> Any:
    return gate.TierResult(
        name,
        (f"tests/{name}.py",),
        returncode=0 if ok else 1,
        seconds=1.0,
        passed=3 if ok else 1,
        failed=0 if ok else 2,
        problems=[] if ok else ["2 test(s) failed"],
        log=f"{name}.log",
    )


@pytest.fixture()
def run(monkeypatch, tmp_path):
    """``main`` with the tiers and the sweep replaced; returns what they were asked."""
    seen: Dict[str, Any] = {
        "tiers": [],
        "sweeps": [],
        "pytest_args": [],
        "timeouts": [],
        "out_dirs": [],
        "allow_skips": [],
        "events": [],
    }
    behaviour: Dict[str, Any] = {
        "tier": lambda tier: _result(tier.name),
        "sweep": gate.SweepResult(FAMILY),
        "elsewhere": [],
    }

    def _preflight(environ, allow_dirty, connect=None):
        seen["allow_dirty"] = allow_dirty
        return [], {"commit": "abc123", "dirty": False, "role": ROLE}

    monkeypatch.setattr(gate, "preflight", _preflight)
    monkeypatch.setattr(gate, "new_run", lambda: RUN)
    monkeypatch.setattr(gate, "forge_from_elsewhere", lambda _env: behaviour["elsewhere"])
    monkeypatch.setattr(gate, "discover", lambda *a, **k: (list(_FOUND), []))

    def _tier(tier, env, out_dir, *, allow_skips, pytest_args=(), timeout=None):
        seen["tiers"].append(tier.name)
        seen["out_dirs"].append(out_dir)
        seen["allow_skips"].append(allow_skips)
        seen["timeouts"].append(timeout)
        seen["pytest_args"].append(list(pytest_args))
        seen["env"] = env
        return behaviour["tier"](tier)

    def _sweep(environ, family, **_kw):
        seen["sweeps"].append(family)
        seen["events"].append("sweep")
        seen["handlers_in_sweep"] = {n: signal.getsignal(n) for n in _GATE_SIGNALS}
        if "on_sweep" in behaviour:
            behaviour["on_sweep"]()
        return behaviour["sweep"]

    monkeypatch.setattr(gate, "SETTLE_SECONDS", 7)
    monkeypatch.setattr(gate, "_settle", lambda seconds: seen["events"].append(("settle", seconds)))

    monkeypatch.setattr(gate, "run_tier", _tier)
    monkeypatch.setattr(gate, "sweep_family", _sweep)
    seen["conn"] = _Conn(_account())  # what the role check of ``--sweep-only`` signs in to
    monkeypatch.setattr(gate, "open_connection", lambda _environ: seen["conn"])
    for name, value in _SETTINGS.items():
        monkeypatch.setenv(name, value)
    seen["behaviour"] = behaviour
    seen["dir"] = tmp_path
    return seen


def _main(run: Dict[str, Any], *args: str) -> int:
    return gate.main(["--report-dir", str(run["dir"]), *args])


class TestTheGate:
    def test_every_tier_passing_and_a_clean_sweep_pass(self, run, capsys):
        assert _main(run) == 0
        assert run["tiers"] == _TIERS
        assert run["sweeps"] == [FAMILY]
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "passed" and report["family"] == FAMILY
        assert report["commit"] == "abc123" and len(report["tiers"]) == len(_TIERS)

    def test_a_full_default_run_records_what_was_selected_and_is_passed(self, run, capsys):
        assert _main(run) == 0
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "passed"
        assert report["selected_tiers"] == _TIERS and report["all_tiers"] == _TIERS
        assert report["pytest_args"] == []
        assert report["allow_skips"] is False and report["allow_dirty"] is False
        out = capsys.readouterr().out
        assert f"Snowflake live gate {RUN}: passed" in out and "options:" not in out

    def test_the_same_tiers_in_another_order_are_still_a_full_run(self, run):
        assert _main(run, "--tier", "iac", "--tier", "cli", "--tier", "policy") == 0
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "passed" and report["selected_tiers"] == [
            "iac",
            "cli",
            "policy",
        ]

    @pytest.mark.parametrize(
        "args, reasons",
        [
            (["--tier", "policy", "--tier", "cli"], "tiers policy, cli"),
            (["--", "-k", "region"], "extra pytest arguments"),
            (["--allow-skips"], "skips allowed"),
            (
                ["--tier", "iac", "--allow-skips", "--", "-x"],
                "tiers iac; extra pytest arguments; skips allowed",
            ),
        ],
    )
    def test_a_narrowed_run_is_partial_and_still_exits_0(self, run, capsys, args, reasons):
        assert _main(run, *args) == 0
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "partial"
        assert f"Snowflake live gate {RUN}: partial ({reasons})" in capsys.readouterr().out

    def test_a_narrowed_run_records_the_selection_the_arguments_and_the_options(self, run):
        _main(run, "--tier", "cli", "--allow-skips", "--allow-dirty", "--", "-k", "region")
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["selected_tiers"] == ["cli"] and report["all_tiers"] == _TIERS
        assert report["pytest_args"] == ["-k", "region"]
        assert report["allow_skips"] is True and report["allow_dirty"] is True

    @pytest.mark.parametrize(
        "dirty, reason",
        [(True, "uncommitted changes"), (None, "git state unknown")],
    )
    def test_a_dirty_run_that_was_allowed_is_partial_not_passed(
        self, run, monkeypatch, capsys, dirty, reason
    ):
        """The report names a commit: a tree that differs from it proves nothing about it."""
        monkeypatch.setattr(
            gate,
            "preflight",
            lambda environ, allow_dirty, connect=None: (
                [],
                {"commit": "abc123", "dirty": dirty, "role": ROLE},
            ),
        )
        assert _main(run, "--allow-dirty") == 0
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "partial" and report["dirty"] is dirty
        assert f"Snowflake live gate {RUN}: partial ({reason})" in capsys.readouterr().out

    def test_the_allow_dirty_flag_on_a_clean_tree_is_still_passed(self, run):
        assert _main(run, "--allow-dirty") == 0
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "passed" and report["dirty"] is False

    def test_a_dirty_run_that_fails_is_failed_not_partial(self, run, monkeypatch):
        monkeypatch.setattr(
            gate,
            "preflight",
            lambda environ, allow_dirty, connect=None: (
                [],
                {"commit": "abc123", "dirty": True, "role": ROLE},
            ),
        )
        run["behaviour"]["tier"] = lambda tier: _result(tier.name, ok=False)
        assert _main(run, "--allow-dirty") == 1
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed"

    def test_a_narrowed_run_that_fails_is_failed_not_partial(self, run):
        run["behaviour"]["tier"] = lambda tier: _result(tier.name, ok=False)
        assert _main(run, "--tier", "cli") == 1
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed"

    def test_the_options_in_play_are_printed_once_before_the_first_tier(self, run, capsys):
        _main(run, "--tier", "cli", "--allow-skips", "--allow-dirty", "--", "-k", "region")
        lines = [line for line in capsys.readouterr().out.splitlines() if "options:" in line]
        assert lines == [
            "options: tiers cli; pytest arguments -k region; skips allowed; dirty tree allowed"
        ]

    def test_a_pytest_argument_that_holds_a_sensitive_value_is_scrubbed_in_the_options_line(
        self, run, capsys
    ):
        _main(run, "--", f"--basetemp=/tmp/{ACCOUNT}")
        out = capsys.readouterr().out
        assert "options: pytest arguments" in out and ACCOUNT not in out

    def test_allow_skips_and_allow_dirty_reach_the_tiers_and_the_preflight(self, run):
        _main(run)
        assert run["allow_skips"] == [False] * len(_TIERS) and run["allow_dirty"] is False
        run["allow_skips"].clear()
        _main(run, "--allow-skips", "--allow-dirty")
        assert run["allow_skips"] == [True] * len(_TIERS) and run["allow_dirty"] is True

    def test_a_relative_report_dir_is_resolved_before_the_tiers_run(
        self, run, monkeypatch, tmp_path
    ):
        monkeypatch.chdir(tmp_path)
        assert gate.main(["--report-dir", "relative-out"]) == 0
        expected = (tmp_path / "relative-out" / RUN).resolve()
        assert [d.resolve() for d in run["out_dirs"]] == [expected] * len(_TIERS)
        assert all(d.is_absolute() for d in run["out_dirs"])
        assert (expected / "report.json").is_file()

    def test_the_run_directory_is_private(self, run):
        old = os.umask(0)
        try:
            assert _main(run) == 0
        finally:
            os.umask(old)
        assert (run["dir"] / RUN).stat().st_mode & 0o777 == 0o700

    def test_a_failed_tier_fails_the_gate_and_the_sweep_still_runs(self, run):
        run["behaviour"]["tier"] = lambda tier: _result(tier.name, ok=tier.name != "cli")
        assert _main(run) == 1
        assert run["sweeps"] == [FAMILY]
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed"

    def test_an_interrupt_still_sweeps_writes_the_report_and_returns_130(self, run, capsys):
        def _interrupt(tier):
            raise KeyboardInterrupt

        run["behaviour"]["tier"] = _interrupt
        assert _main(run) == 130
        assert run["sweeps"] == [FAMILY]
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed"
        assert "interrupted" in capsys.readouterr().out

    def test_an_interrupt_after_passing_tiers_is_not_a_pass(self, run):
        def _second_tier_interrupts(tier):
            if tier.name == "cli":
                raise KeyboardInterrupt
            return _result(tier.name)

        run["behaviour"]["tier"] = _second_tier_interrupts
        assert _main(run) == 130
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed" and len(report["tiers"]) == 1

    def test_after_an_interrupt_the_gate_waits_before_the_first_listing(self, run):
        def _interrupt(tier):
            raise KeyboardInterrupt

        run["behaviour"]["tier"] = _interrupt
        assert _main(run) == 130
        assert run["events"] == [("settle", 7), "sweep"]

    def test_after_a_tier_that_was_stopped_the_gate_waits_before_the_first_listing(self, run):
        def _timed_out(tier):
            result = _result(tier.name, ok=False)
            result.stopped = True
            return result

        run["behaviour"]["tier"] = _timed_out
        assert _main(run) == 1
        assert run["events"] == [("settle", 7), "sweep"]

    def test_a_normal_run_does_not_wait(self, run):
        assert _main(run) == 0
        assert run["events"] == ["sweep"]

    def test_a_hangup_is_handled_like_an_interrupt_and_the_handler_is_restored(self, run):
        found = signal.getsignal(signal.SIGHUP)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)  # a worker started under nohup ignores it
        try:
            before = signal.getsignal(signal.SIGHUP)
            seen: Dict[str, Any] = {}

            def _hung_up(tier):
                handler = signal.getsignal(signal.SIGHUP)
                seen["installed"] = handler is not before
                handler(signal.SIGHUP, None)

            run["behaviour"]["tier"] = _hung_up
            assert _main(run) == 130
            assert seen["installed"] and run["sweeps"] == [FAMILY]
            assert signal.getsignal(signal.SIGHUP) is before
        finally:
            signal.signal(signal.SIGHUP, found)

    def test_the_sweep_runs_with_interrupt_terminate_and_hangup_ignored_and_they_are_restored(
        self, run
    ):
        before = {n: signal.getsignal(n) for n in _GATE_SIGNALS}

        def _interrupt(tier):
            raise KeyboardInterrupt

        run["behaviour"]["tier"] = _interrupt
        assert _main(run) == 130
        assert run["handlers_in_sweep"] == {n: signal.SIG_IGN for n in _GATE_SIGNALS}
        assert {n: signal.getsignal(n) for n in _GATE_SIGNALS} == before

    def test_a_second_real_signal_during_the_sweep_does_not_cut_it_or_the_report_short(self, run):
        class _SecondSignalReachedTheSweep(Exception):
            pass

        def _raises(_number, _frame):
            raise _SecondSignalReachedTheSweep

        def _interrupt(tier):
            raise KeyboardInterrupt

        def _signals_arrive():
            for number in _GATE_SIGNALS:
                os.kill(os.getpid(), number)

        previous = {n: signal.signal(n, _raises) for n in (signal.SIGINT,)}
        try:
            run["behaviour"]["tier"] = _interrupt
            run["behaviour"]["on_sweep"] = _signals_arrive
            assert _main(run) == 130
            assert signal.getsignal(signal.SIGINT) is _raises  # put back for the caller
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["sweep"]["family"] == FAMILY and run["sweeps"] == [FAMILY]

    def test_an_interrupt_with_a_dirty_sweep_exits_3_and_says_how_to_rerun_it(self, run, capsys):
        def _interrupt(tier):
            raise KeyboardInterrupt

        run["behaviour"]["tier"] = _interrupt
        run["behaviour"]["sweep"] = gate.SweepResult(FAMILY, left=[f"{FAMILY}_LIVE_0A0A0A"])
        assert _main(run) == 3
        out = capsys.readouterr().out
        assert "interrupted" in out
        assert (
            f"rerun the sweep: python scripts/snowflake_live_gate.py --sweep-only {FAMILY}" in out
        )

    def test_an_interrupt_with_a_clean_sweep_exits_130_and_says_how_to_rerun_it(self, run, capsys):
        def _interrupt(tier):
            raise KeyboardInterrupt

        run["behaviour"]["tier"] = _interrupt
        assert _main(run) == 130
        out = capsys.readouterr().out
        assert (
            f"rerun the sweep: python scripts/snowflake_live_gate.py --sweep-only {FAMILY}" in out
        )

    def test_a_sweep_that_could_not_run_exits_3_and_says_how_to_rerun_it(self, run, capsys):
        run["behaviour"]["sweep"] = gate.SweepResult(FAMILY, error="could not sign in to sweep")
        assert _main(run) == 3
        assert f"--sweep-only {FAMILY}" in capsys.readouterr().out

    def test_a_clean_run_and_a_failed_test_with_a_clean_sweep_print_no_rerun_hint(
        self, run, capsys
    ):
        assert _main(run) == 0
        run["behaviour"]["tier"] = lambda tier: _result(tier.name, ok=False)
        assert _main(run) == 1
        assert "rerun the sweep" not in capsys.readouterr().out

    def test_a_terminate_signal_is_handled_like_an_interrupt_and_the_handler_is_restored(self, run):
        before = signal.getsignal(signal.SIGTERM)
        seen: Dict[str, Any] = {}

        def _terminated(tier):
            handler = signal.getsignal(signal.SIGTERM)
            seen["installed"] = handler is not before
            handler(signal.SIGTERM, None)

        run["behaviour"]["tier"] = _terminated
        assert _main(run) == 130
        assert seen["installed"] and run["sweeps"] == [FAMILY]
        assert signal.getsignal(signal.SIGTERM) is before

    @pytest.mark.parametrize("error", [ET.ParseError("no element found"), RuntimeError("boom")])
    def test_a_tier_that_raises_fails_the_gate_and_the_sweep_still_runs(self, run, capsys, error):
        def _raises(tier):
            raise error

        run["behaviour"]["tier"] = _raises
        assert _main(run) == 1
        assert run["sweeps"] == [FAMILY] and run["tiers"] == _TIERS
        shown = capsys.readouterr()
        assert type(error).__name__ in shown.out and "boom" not in shown.out + shown.err
        assert "Traceback" not in shown.out + shown.err
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed" and len(report["tiers"]) == len(_TIERS)

    def test_a_tier_that_raises_and_a_sweep_that_leaves_an_object_exit_with_3(self, run):
        def _raises(tier):
            raise RuntimeError("boom")

        run["behaviour"]["tier"] = _raises
        run["behaviour"]["sweep"] = gate.SweepResult(FAMILY, left=[f"{FAMILY}_LIVE_0A0A0A"])
        assert _main(run) == 3

    def test_a_preflight_that_raises_names_the_class_only_and_exits_with_2(
        self, run, monkeypatch, capsys
    ):
        def _raises(environ, allow_dirty, connect=None):
            raise RuntimeError(f"account {ACCOUNT} said no")

        monkeypatch.setattr(gate, "preflight", _raises)
        assert _main(run) == 2
        shown = capsys.readouterr()
        assert "RuntimeError" in shown.err and ACCOUNT not in shown.out + shown.err
        assert "Traceback" not in shown.err and run["tiers"] == [] and run["sweeps"] == []

    def test_the_tier_timeout_is_given_to_every_tier_in_seconds(self, run):
        assert _main(run) == 0
        assert run["timeouts"] == [3600] * len(_TIERS)
        run["timeouts"].clear()
        assert _main(run, "--tier-timeout", "2") == 0
        assert run["timeouts"] == [120] * len(_TIERS)

    def test_a_leftover_after_the_sweep_fails_the_gate_with_its_own_code(self, run, capsys):
        run["behaviour"]["sweep"] = gate.SweepResult(FAMILY, left=[f"{FAMILY}_LIVE_0A0A0A"])
        assert _main(run) == 3
        assert f"{FAMILY}_LIVE_0A0A0A" in capsys.readouterr().out

    def test_a_gate_that_cannot_start_runs_and_sweeps_nothing(self, run, monkeypatch, capsys):
        monkeypatch.setattr(
            gate, "preflight", lambda environ, allow_dirty, connect=None: (["no tofu"], {})
        )
        assert _main(run) == 2
        assert run["tiers"] == [] and run["sweeps"] == []
        assert "no tofu" in capsys.readouterr().err

    def test_tier_selects_and_pytest_arguments_follow_the_double_dash(self, run):
        assert _main(run, "--tier", "iac", "--tier", "policy", "--", "-k", "region") == 0
        assert run["tiers"] == ["iac", "policy"]
        assert run["pytest_args"] == [["-k", "region"]] * 2

    def test_the_harnesses_get_the_family_through_the_environment(self, run):
        _main(run, "--tier", "policy")
        assert run["env"]["FLUID_POLICY_LIVE_DB_PREFIX"] == f"{FAMILY}_POLICY"

    def test_a_run_that_would_test_other_code_does_not_start(self, run, capsys):
        run["behaviour"]["elsewhere"] = ["a subprocess"]

        assert _main(run) == 2

        assert run["tiers"] == [] and run["sweeps"] == []
        said = capsys.readouterr().err
        assert "a subprocess would import fluid_build from outside this checkout" in said

    def test_an_unknown_tier_is_refused(self, run, capsys):
        assert _main(run, "--tier", "nope") == 2
        assert run["tiers"] == [] and "nope" in capsys.readouterr().err

    def test_a_run_where_every_tier_raised_is_not_a_pass(self, run):
        run["behaviour"]["tier"] = lambda tier: (_ for _ in ()).throw(RuntimeError("boom"))
        assert _main(run) == 1
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["verdict"] == "failed"

    def test_sweep_only_sweeps_the_named_family(self, run, capsys):
        assert _main(run, "--sweep-only", FAMILY) == 0
        assert run["sweeps"] == [FAMILY] and run["tiers"] == []
        run["behaviour"]["sweep"] = gate.SweepResult(FAMILY, left=["x"])
        assert _main(run, "--sweep-only", RUN.lower()) == 3
        assert f"rerun the sweep: python scripts/snowflake_live_gate.py --sweep-only {FAMILY}" in (
            capsys.readouterr().out
        )

    @pytest.mark.parametrize("role", ["ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN"])
    def test_sweep_only_under_an_admin_role_refuses_before_it_sweeps(self, run, role, capsys):
        run["conn"].role = role
        assert _main(run, "--sweep-only", FAMILY) == 2
        shown = capsys.readouterr()
        assert run["sweeps"] == [] and role in shown.err and "admin role" in shown.err
        assert ACCOUNT not in shown.out + shown.err and "sentinel-user" not in shown.out + shown.err
        assert "/sentinel/key.p8" not in shown.out + shown.err

    @pytest.mark.parametrize("admin", ["ACCOUNTADMIN", "ORGADMIN", "SECURITYADMIN"])
    def test_a_granted_admin_role_stops_the_gate_with_exit_2_before_any_tier(
        self, run, tools, monkeypatch, admin, capsys
    ):
        conn = _Conn(_account())
        conn.in_session.add(admin)
        monkeypatch.setattr(
            gate,
            "preflight",
            lambda environ, allow_dirty, connect=None: _REAL_PREFLIGHT(
                environ, allow_dirty=allow_dirty, connect=_connect(conn)
            ),
        )
        assert _main(run) == 2
        assert admin in capsys.readouterr().err
        assert run["tiers"] == [] and run["sweeps"] == []

    def test_sweep_only_refuses_a_granted_admin_role_too(self, run, capsys):
        run["conn"].in_session.add("SECURITYADMIN")
        assert _main(run, "--sweep-only", FAMILY) == 2
        assert "SECURITYADMIN" in capsys.readouterr().err and run["sweeps"] == []

    def test_sweep_only_names_the_class_of_a_sign_in_failure_and_does_not_sweep(
        self, run, monkeypatch, capsys
    ):
        def _refused(_environ):
            raise ConnectionError(f"account {ACCOUNT} is locked")

        monkeypatch.setattr(gate, "open_connection", _refused)
        assert _main(run, "--sweep-only", FAMILY) == 2
        shown = capsys.readouterr()
        assert run["sweeps"] == [] and "ConnectionError" in shown.err
        assert ACCOUNT not in shown.out + shown.err

    @pytest.mark.parametrize("bad", ["FLUID_IACTEST", "FLUID_GATE_", "%", "FLUID_GATE_ZZZZZZ"])
    def test_sweep_only_refuses_a_name_that_is_not_a_gate_family(self, run, bad, capsys):
        assert _main(run, "--sweep-only", bad) == 2
        assert run["sweeps"] == []

    def test_list_prints_every_tier_and_every_exclusion(self, run, capsys, monkeypatch):
        monkeypatch.setitem(
            gate.EXCLUDED, "tests/cli/test_b_cannot_run_here.py", "it reads a table nobody holds"
        )
        assert gate.main(["--list"]) == 0
        out = capsys.readouterr().out
        assert all(name in out for name in _TIERS) and all(path in out for path in _FOUND)
        assert gate.MARK_EXPRESSION in out
        for path, reason in gate.EXCLUDED.items():
            assert path in out and reason in out
        assert run["tiers"] == [] and run["sweeps"] == []

    def test_a_gate_that_finds_no_live_test_does_not_pass_by_running_nothing(
        self, run, monkeypatch, capsys
    ):
        monkeypatch.setattr(gate, "discover", lambda *a, **k: ([], []))
        assert _main(run) == 2
        assert run["tiers"] == [] and run["sweeps"] == []
        assert "no live test" in capsys.readouterr().err

    def test_a_collection_error_is_not_read_as_no_test(self, run, monkeypatch, capsys):
        monkeypatch.setattr(gate, "discover", lambda *a, **k: ([], ["pytest could not collect"]))
        assert _main(run) == 2
        assert "could not collect" in capsys.readouterr().err

    def test_nothing_printed_or_written_holds_a_credential_or_the_account(self, run, capsys):
        _main(run)
        shown = capsys.readouterr()
        written = (run["dir"] / RUN / "report.json").read_text()
        for text in (shown.out, shown.err, written):
            for secret in (SECRET, ACCOUNT, "sentinel-user", "/sentinel/key.p8", "SENTINEL_WH"):
                assert secret not in text


# ---------------------------------------------------------------------------
# Running one tier
# ---------------------------------------------------------------------------

_ONE = gate.Tier("policy", ("tests/policy/test_p.py",))
_PASSING = (
    '<?xml version="1.0"?><testsuites><testsuite>'
    '<testcase classname="tests.policy.test_p" name="t"/></testsuite></testsuites>'
)


def _stub_pytest(monkeypatch, *, returncode=0, xml=_PASSING, raises=None, log="", leaked=False):
    """Replace the pytest child: write the JUnit file the command names, return a code."""
    seen: Dict[str, Any] = {"stopped": 0}

    def _run(cmd, **kwargs):
        assert cmd[0] != sys.executable, "pytest must be started with Popen, in its own group"
        return types.SimpleNamespace(returncode=0, stdout="", stderr="")  # git, tofu

    class _Proc:
        pid = 4242

        def __init__(self, cmd, **kwargs):
            seen["cmd"], seen["kwargs"] = list(cmd), kwargs
            if kwargs.get("stdout") is not None and log:
                kwargs["stdout"].write(log)
            report = next(a.split("=", 1)[1] for a in cmd if a.startswith("--junitxml="))
            if xml is not None:
                Path(report).write_text(xml)

        def wait(self, timeout=None):
            seen["timeout"] = timeout
            if raises is not None:
                raise raises
            return returncode

    # The fake pid names no real group: nothing is left running after it, and none is signalled.
    monkeypatch.setattr(gate, "_wait_group_gone", lambda proc, pgid, seconds: not leaked)
    monkeypatch.setattr(gate.subprocess, "run", _run)
    monkeypatch.setattr(gate.subprocess, "Popen", _Proc)
    monkeypatch.setattr(gate, "_stop_group", lambda proc: seen.update(stopped=seen["stopped"] + 1))
    return seen


class TestRunTier:
    def test_the_mark_expression_is_exactly_the_live_selection(self):
        assert (
            gate.MARK_EXPRESSION
            == "integration and snowflake and not emulated and not emulated_heavy"
        )

    def test_the_command_selects_by_marks_and_writes_a_report_without_a_cache(
        self, monkeypatch, tmp_path
    ):
        seen = _stub_pytest(monkeypatch)
        result = gate.run_tier(_ONE, {"PATH": "/bin"}, tmp_path, allow_skips=False)
        cmd = seen["cmd"]
        assert cmd[cmd.index(gate.MARK_EXPRESSION) - 1] == "-m"
        assert f"--junitxml={tmp_path / 'policy.xml'}" in cmd
        assert cmd[cmd.index("-p") + 1] == "no:cacheprovider"
        assert "tests/policy/test_p.py" in cmd
        assert result.ok and result.passed == 1

    def test_the_child_gets_a_fixed_width_and_no_colour(self, monkeypatch, tmp_path):
        seen = _stub_pytest(monkeypatch)
        gate.run_tier(_ONE, {"PATH": "/bin", "COLUMNS": "500"}, tmp_path, allow_skips=False)
        env = seen["kwargs"]["env"]
        assert env["COLUMNS"] == "120" and env["NO_COLOR"] == "1" and env["PATH"] == "/bin"

    def test_a_missing_report_is_a_problem(self, monkeypatch, tmp_path):
        _stub_pytest(monkeypatch, returncode=3, xml=None)
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False)
        log = tmp_path / "policy.log"
        assert not result.ok
        assert result.problems == [gate.scrub(f"pytest wrote no report (exit 3); see {log}", {})]

    def test_a_missing_report_points_to_the_log_relative_to_the_repository(
        self, monkeypatch, tmp_path
    ):
        _stub_pytest(monkeypatch, returncode=1, xml=None)
        monkeypatch.setattr(gate, "ROOT", tmp_path)
        out_dir = tmp_path / "build" / "gate" / "3F9A1C"
        result = gate.run_tier(_ONE, {}, out_dir, allow_skips=False)
        assert result.problems == [
            "pytest wrote no report (exit 1); see build/gate/3F9A1C/policy.log"
        ]

    def test_the_child_starts_in_its_own_session_so_its_group_can_be_stopped(
        self, monkeypatch, tmp_path
    ):
        seen = _stub_pytest(monkeypatch)
        gate.run_tier(_ONE, {}, tmp_path, allow_skips=False)
        assert seen["kwargs"]["start_new_session"] is True and seen["stopped"] == 0

    def test_the_tiers_own_directory_is_private_when_it_is_created(self, monkeypatch, tmp_path):
        _stub_pytest(monkeypatch)
        old = os.umask(0)
        try:
            gate.run_tier(_ONE, {}, tmp_path / "a" / "b", allow_skips=False)
        finally:
            os.umask(old)
        assert (tmp_path / "a" / "b").stat().st_mode & 0o777 == 0o700

    def test_an_exit_code_of_2_with_no_other_problem_is_a_problem(self, monkeypatch, tmp_path):
        _stub_pytest(monkeypatch, returncode=2)
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False)
        assert not result.ok and result.problems == ["pytest exited 2"]

    def test_a_tier_that_runs_too_long_fails_with_a_timed_out_problem(self, monkeypatch, tmp_path):
        seen = _stub_pytest(monkeypatch, raises=subprocess_timeout())
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False, timeout=90)
        assert seen["timeout"] == 90 and seen["stopped"] == 1
        assert not result.ok and any("timed out" in p for p in result.problems)
        assert result.returncode == 1 and result.stopped

    def test_an_interrupt_stops_the_group_and_is_raised_again(self, monkeypatch, tmp_path):
        seen = _stub_pytest(monkeypatch, raises=KeyboardInterrupt())
        with pytest.raises(KeyboardInterrupt):
            gate.run_tier(_ONE, {}, tmp_path, allow_skips=False)
        assert seen["stopped"] == 1

    def test_a_problem_that_carries_a_skip_reason_is_scrubbed(self, monkeypatch, tmp_path):
        xml = (
            '<testsuites><testsuite><testcase classname="tests.policy.test_p" name="t">'
            f'<skipped message="no access for {ACCOUNT}"/></testcase></testsuite></testsuites>'
        )
        _stub_pytest(monkeypatch, xml=xml)
        env = {"SNOWFLAKE_ACCOUNT": ACCOUNT}
        result = gate.run_tier(_ONE, env, tmp_path, allow_skips=False)
        assert result.problems and ACCOUNT not in " ".join(result.problems)


# A tier command that is not pytest: a leader that starts a grandchild, each of which records its
# pid and the signals it receives. ``stubborn`` ignores SIGINT and SIGTERM.
_GROUP_HELPER = """
import os, signal, subprocess, sys, time

record, mode = sys.argv[1], sys.argv[2]


def note(text):
    fd = os.open(record, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
    os.write(fd, (text + chr(10)).encode())
    os.close(fd)


def watch(role):
    def handler(number, _frame):
        note("signal " + role + " " + signal.Signals(number).name)
        if mode != "stubborn":
            os._exit(0)

    signal.signal(signal.SIGINT, handler)
    signal.signal(signal.SIGTERM, handler)
    note("ready " + role + " " + str(os.getpid()))


if len(sys.argv) > 3:
    watch("grandchild")
    while True:
        time.sleep(0.05)
subprocess.Popen([sys.executable, __file__, record, mode, "child"])
watch("leader")
while True:
    time.sleep(0.05)
"""


def _group_tier(monkeypatch, tmp_path, mode="plain", ready_first=True):
    """Make ``run_tier`` start the helper above; returns the file the processes write to."""
    helper = tmp_path / "group_helper.py"
    helper.write_text(_GROUP_HELPER)
    record = tmp_path / "record.txt"
    monkeypatch.setattr(
        gate,
        "_pytest_command",
        lambda tier, report, args: [sys.executable, str(helper), str(record), mode],
    )
    monkeypatch.setattr(gate, "STOP_GRACE_INT", 2.0)
    monkeypatch.setattr(gate, "STOP_GRACE_TERM", 2.0)

    if ready_first:
        # The tier's time starts once both helper processes have installed their handlers, so
        # a slow start on a busy machine cannot turn a timeout into a stop before they are
        # ready. (A test that interrupts the tier waits for them itself.)
        real_popen = subprocess.Popen

        def _popen_when_ready(*args, **kwargs):
            proc = real_popen(*args, **kwargs)
            _wait_until_ready(record)
            return proc

        monkeypatch.setattr(gate.subprocess, "Popen", _popen_when_ready)
    return record


def _lines(record: Path) -> List[str]:
    return record.read_text().splitlines() if record.exists() else []


def _wait_until_ready(record: Path, count: int = 2, seconds: float = 10.0) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if len([line for line in _lines(record) if line.startswith("ready ")]) >= count:
            return
        time.sleep(0.02)
    raise AssertionError("the helper processes did not start")


def _pids(record: Path) -> List[int]:
    return [int(line.split()[2]) for line in _lines(record) if line.startswith("ready ")]


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


class TestStoppingTheProcessGroup:
    """Real processes: a stopped tier leaves no process behind for the sweep to race."""

    def test_a_timeout_stops_the_leader_and_its_grandchild_with_sigint_first(
        self, monkeypatch, tmp_path
    ):
        record = _group_tier(monkeypatch, tmp_path)
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False, timeout=0.5)
        assert result.stopped and not result.ok
        assert any("timed out" in problem for problem in result.problems)
        leader, grandchild = _pids(record)
        assert _gone(leader) and _gone(grandchild)
        signals = [line for line in _lines(record) if line.startswith("signal ")]
        assert sorted(signals) == ["signal grandchild SIGINT", "signal leader SIGINT"]

    def test_an_interrupt_stops_the_whole_group_and_is_raised_again(self, monkeypatch, tmp_path):
        record = _group_tier(monkeypatch, tmp_path, ready_first=False)

        def _interrupt(_number, _frame):
            raise KeyboardInterrupt

        def _after_start():
            _wait_until_ready(record)
            os.kill(os.getpid(), signal.SIGUSR1)

        previous = signal.signal(signal.SIGUSR1, _interrupt)
        watcher = threading.Thread(target=_after_start)
        watcher.start()
        try:
            with pytest.raises(KeyboardInterrupt):
                gate.run_tier(_ONE, {}, tmp_path, allow_skips=False, timeout=30)
        finally:
            watcher.join()
            signal.signal(signal.SIGUSR1, previous)
        leader, grandchild = _pids(record)
        assert _gone(leader) and _gone(grandchild)
        signals = [line for line in _lines(record) if line.startswith("signal ")]
        assert sorted(signals) == ["signal grandchild SIGINT", "signal leader SIGINT"]

    def test_a_group_that_ignores_sigint_and_sigterm_is_killed_after_both_graces(
        self, monkeypatch, tmp_path
    ):
        record = _group_tier(monkeypatch, tmp_path, mode="stubborn")
        monkeypatch.setattr(gate, "STOP_GRACE_INT", 0.4)
        monkeypatch.setattr(gate, "STOP_GRACE_TERM", 0.4)
        started = time.monotonic()
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False, timeout=0.5)
        assert result.stopped and time.monotonic() - started >= 0.5 + 0.8
        leader, grandchild = _pids(record)
        assert _gone(leader) and _gone(grandchild)
        for role in ("leader", "grandchild"):
            seen = [line for line in _lines(record) if line.startswith(f"signal {role} ")]
            assert seen == [f"signal {role} SIGINT", f"signal {role} SIGTERM"]

    def test_the_default_graces_are_long_enough_for_a_fixture_teardown(self):
        assert gate.STOP_GRACE_INT == 90 and gate.STOP_GRACE_TERM == 30
        assert gate.SETTLE_SECONDS == 30


def subprocess_timeout() -> Exception:
    return gate.subprocess.TimeoutExpired(cmd="pytest", timeout=1)


# ---------------------------------------------------------------------------
# What is printed: no account, user, key path or home path
# ---------------------------------------------------------------------------

_LEAKY = {
    "SNOWFLAKE_ACCOUNT": ACCOUNT,
    "SNOWFLAKE_USER": "sentinel-user",
    "SNOWFLAKE_PRIVATE_KEY_PATH": "/sentinel/key.p8",
}


class TestScrub:
    def test_every_identifying_value_is_replaced(self, monkeypatch):
        monkeypatch.setenv("HOME", "/sentinel-home/someone")
        monkeypatch.setattr(getpass, "getuser", lambda: "sentinel-login")
        environ = {
            **_LEAKY,
            "SNOWFLAKE_ORGANIZATION_NAME": "SENTINELORG",
            "SNOWFLAKE_ACCOUNT_NAME": "SENTINELACCT",
        }
        text = (
            f"{ACCOUNT} SENTINELORG SENTINELACCT sentinel-user /sentinel/key.p8 "
            "sentinel-login /sentinel-home/someone/work"
        )
        out = gate.scrub(text, environ)
        for value in (
            ACCOUNT,
            "SENTINELORG",
            "SENTINELACCT",
            "sentinel-user",
            "/sentinel/key.p8",
            "sentinel-login",
            "/sentinel-home/someone",
        ):
            assert value not in out
        assert out.count("<redacted>") >= 7

    def test_the_account_derived_from_organization_and_name_is_replaced(self):
        environ = {"SNOWFLAKE_ORGANIZATION_NAME": "ORGX", "SNOWFLAKE_ACCOUNT_NAME": "ACCTY"}
        assert gate.scrub("signed in to ORGX-ACCTY", environ) == "signed in to <redacted>"

    def test_a_key_path_shorter_than_four_characters_is_left_alone(self):
        short = {"SNOWFLAKE_PRIVATE_KEY_PATH": "a/b"}  # pragma: allowlist secret
        assert gate.scrub("a/b and /k", short) == "a/b and /k"
        assert gate.scrub("x /ab.p8", {"SNOWFLAKE_PRIVATE_KEY_PATH": "/ab.p8"}) == "x <redacted>"

    def test_a_lower_case_host_and_an_upper_case_user_are_hidden(self):
        environ = {**_LEAKY, "SNOWFLAKE_ACCOUNT": ACCOUNT}
        text = f"{ACCOUNT.lower()}.snowflakecomputing.com refused SENTINEL-USER"
        out = gate.scrub(text, environ)
        assert "sentinel" not in out.lower()
        assert out == "<redacted>.snowflakecomputing.com refused <redacted>"

    @pytest.mark.parametrize(
        "configured, shown",
        [
            ("sentinel_org-sentinel_acct", "SENTINEL-ORG-SENTINEL-ACCT.snowflakecomputing.com"),
            ("sentinel-org-sentinel-acct", "sentinel_org_sentinel_acct is locked"),
            ("SENTINEL_ORG", "sentinel-org.eu-west-1"),
            ("sentinel-org", "SENTINEL_ORG.eu-west-1"),
        ],
    )
    def test_an_account_is_hidden_with_hyphens_for_underscores_and_the_reverse(
        self, configured, shown
    ):
        out = gate.scrub(shown, {"SNOWFLAKE_ACCOUNT": configured})
        assert "sentinel" not in out.lower() and "<redacted>" in out

    def test_the_organization_and_account_name_are_hidden_in_either_spelling(self):
        environ = {"SNOWFLAKE_ORGANIZATION_NAME": "SENT_ORG", "SNOWFLAKE_ACCOUNT_NAME": "SENT_ACCT"}
        out = gate.scrub("sent-org-sent-acct and sent_org and SENT-ACCT", environ)
        assert "sent" not in out.lower()

    @pytest.mark.parametrize(
        "name",
        [
            "SNOWFLAKE_PRIVATE_KEY_PASSPHRASE",
            "PRIVATE_KEY_PASSPHRASE",
            "SNOWFLAKE_PASSWORD",
            "SNOWFLAKE_OAUTH_TOKEN",
            "SNOWFLAKE_TOKEN",
            "SNOWFLAKE_PAT",
            "SNOWFLAKE_PASSCODE",
            "SNOWFLAKE_OAUTH_CLIENT_SECRET",
        ],
    )
    def test_a_credential_value_is_hidden_wherever_it_appears(self, name):
        value = "sentinel-credential-value"  # pragma: allowlist secret
        out = gate.scrub(f"AssertionError: bad {value} and {value.upper()}", {name: value})
        assert "sentinel-credential" not in out.lower() and out.count("<redacted>") == 2

    def test_a_value_shorter_than_four_characters_is_left_alone(self):
        assert gate.scrub("a cat sat", {"SNOWFLAKE_USER": "cat"}) == "a cat sat"

    def test_text_with_nothing_to_hide_is_unchanged(self):
        assert gate.scrub("3 passed in 2s", {}) == "3 passed in 2s"


def _leaky_junit() -> str:
    detail = f"{ACCOUNT} user sentinel-user key /sentinel/key.p8"
    return (
        '<?xml version="1.0"?><testsuites><testsuite>'
        '<testcase classname="tests.policy.test_p" name="test_ok"/>'
        '<testcase classname="tests.policy.test_p" name="test_bad">'
        f'<failure message="AssertionError: {detail}">trace {detail}</failure></testcase>'
        '<testcase classname="tests.policy.test_p" name="test_skip">'
        f'<skipped message="cannot reach {detail}"/></testcase>'
        "</testsuite></testsuites>"
    )


class TestScrubBeforeTruncating:
    def _skip_report(self, tmp_path, message: str) -> Path:
        return _junit(
            tmp_path,
            f'<testcase classname="tests.policy.test_p" name="t"><skipped message="{message}"/>'
            "</testcase>",
        )

    def test_a_value_split_by_the_200_character_cut_leaves_no_fragment(self, tmp_path):
        report = self._skip_report(tmp_path, "x" * 195 + ACCOUNT)
        detail = gate.read_junit(report, {"SNOWFLAKE_ACCOUNT": ACCOUNT})[0].detail
        assert "SENTI" not in detail and len(detail) == 200 and detail.startswith("x" * 195)

    def test_a_split_value_is_hidden_in_what_a_tier_reports(self, monkeypatch, tmp_path):
        xml = (
            '<testsuites><testsuite><testcase classname="tests.policy.test_p" name="t">'
            f'<skipped message="{"x" * 193 + "sentinel-user"}"/></testcase></testsuite></testsuites>'
        )
        _stub_pytest(monkeypatch, xml=xml)
        env = {"SNOWFLAKE_USER": "sentinel-user"}
        result = gate.run_tier(_ONE, env, tmp_path, allow_skips=False)
        assert result.problems and "sentin" not in " ".join(result.problems)

    def test_a_split_value_is_hidden_in_the_failures_that_are_printed(self, capsys, tmp_path):
        report = self._skip_report(tmp_path, "x" * 190 + "SENTINEL-USER and more")
        (tmp_path / "policy.xml").write_text(report.read_text())
        result = gate.TierResult("policy", ("tests/policy/test_p.py",), 1, 1.0)
        gate._print_failures(tmp_path, result, {"SNOWFLAKE_USER": "sentinel-user"})
        out = capsys.readouterr().out
        assert "sentin" not in out.lower() and "<redacted>" in out


class TestWhatTheGateScrubs:
    """The two places ``_run_gate`` prints problems: dropping either scrub call must fail."""

    def test_the_problems_that_stop_the_gate_are_scrubbed(self, run, monkeypatch, capsys):
        monkeypatch.setattr(
            gate,
            "preflight",
            lambda environ, allow_dirty, connect=None: (
                [f"sign-in failed for {ACCOUNT.lower()} as SENTINEL-USER with {SECRET}"],
                {},
            ),
        )
        assert _main(run) == 2
        err = capsys.readouterr().err
        for value in (ACCOUNT, "sentinel-user", SECRET):
            assert value not in err.lower() and value not in err
        assert "<redacted>" in err

    def test_the_problems_of_a_tier_are_scrubbed(self, run, capsys):
        def _leaky(tier):
            result = _result(tier.name, ok=False)
            result.problems = [f"{ACCOUNT.lower()} said no to SENTINEL-USER, passphrase {SECRET}"]
            return result

        run["behaviour"]["tier"] = _leaky
        assert _main(run) == 1
        out = capsys.readouterr().out
        for value in (ACCOUNT, "sentinel-user", SECRET):
            assert value not in out.lower() and value not in out
        assert "<redacted>" in out


class TestWhatIsPrinted:
    def _run_through_main(self, run, monkeypatch, capsys):
        for name, value in _LEAKY.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("COLUMNS", "500")
        monkeypatch.setattr(gate, "run_tier", _REAL_RUN_TIER)
        monkeypatch.setattr(gate, "discover", lambda *a, **k: (["tests/policy/test_p.py"], []))
        log = f"FAILED tests/policy/test_p.py::test_bad - AssertionError: {ACCOUNT}\n"
        _stub_pytest(monkeypatch, returncode=1, xml=_leaky_junit(), log=log)
        code = _main(run, "--tier", "policy")
        return code, capsys.readouterr()

    def test_failures_and_skips_come_from_the_report_without_the_message(
        self, run, monkeypatch, capsys
    ):
        code, shown = self._run_through_main(run, monkeypatch, capsys)
        assert code == 1
        assert "FAILED tests/policy/test_p.py::test_bad (AssertionError)" in shown.out
        assert "SKIPPED tests/policy/test_p.py::test_skip: cannot reach" in shown.out

    def test_no_account_user_or_key_path_reaches_the_terminal(self, run, monkeypatch, capsys):
        _code, shown = self._run_through_main(run, monkeypatch, capsys)
        for text in (shown.out, shown.err):
            for secret in (ACCOUNT, "sentinel-user", "/sentinel/key.p8"):
                assert secret not in text
        assert "<redacted>" in shown.out

    def test_the_report_is_shown_relative_to_the_repository_when_inside_it(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(gate, "ROOT", tmp_path)
        assert gate._display_path(tmp_path / "build" / "r.json") == "build/r.json"
        elsewhere = Path("/elsewhere/r.json")
        assert gate._display_path(elsewhere) == str(elsewhere)


# ---------------------------------------------------------------------------
# The commit under test
# ---------------------------------------------------------------------------


class TestGitState:
    def _git(self, monkeypatch, *, head="abc123\n", status="", missing=False):
        def _fake(cmd, **kwargs):
            if missing:
                raise FileNotFoundError("git")
            return types.SimpleNamespace(stdout=head if cmd[1] == "rev-parse" else status)

        monkeypatch.setattr(gate.subprocess, "run", _fake)

    def test_a_clean_tree_names_its_commit(self, monkeypatch):
        self._git(monkeypatch)
        assert gate.git_state() == {"commit": "abc123", "dirty": False}

    def test_a_tree_with_changes_is_dirty(self, monkeypatch):
        self._git(monkeypatch, status=" M scripts/x.py\n")
        assert gate.git_state() == {"commit": "abc123", "dirty": True}

    def test_a_machine_without_git_knows_neither(self, monkeypatch):
        self._git(monkeypatch, missing=True)
        assert gate.git_state() == {"commit": None, "dirty": None}


# ---------------------------------------------------------------------------
# Finding the live tests, and a live test cannot be left out
# ---------------------------------------------------------------------------


class TestDiscovery:
    def test_only_files_that_name_the_snowflake_mark_are_candidates(self, tmp_path):
        tests = tmp_path / "tests" / "iac"
        tests.mkdir(parents=True)
        (tests / "test_live.py").write_text("pytestmark = [pytest.mark.snowflake]\n")
        (tests / "test_other.py").write_text("def test_x():\n    pass\n")
        (tests / "helper.py").write_text("pytest.mark.snowflake\n")  # not a test file
        assert gate.candidate_files(tmp_path) == ["tests/iac/test_live.py"]

    def _collected(self, monkeypatch, stdout: str, returncode: int = 0):
        calls: List[List[str]] = []

        def _fake(cmd, **kwargs):
            calls.append(list(cmd))
            return types.SimpleNamespace(returncode=returncode, stdout=stdout, stderr="")

        monkeypatch.setattr(gate.subprocess, "run", _fake)
        monkeypatch.setattr(gate, "candidate_files", lambda root=gate.ROOT: ["tests/a/test_a.py"])
        return calls

    def test_the_files_come_from_what_pytest_collects_with_the_marks(self, monkeypatch):
        calls = self._collected(
            monkeypatch,
            "tests/iac/test_b.py::test_1\ntests/iac/test_b.py::test_2[x]\n"
            "tests/cli/test_a.py::test_1\n\nthree tests collected\n",
        )
        files, problems = gate.discover()
        assert files == ["tests/cli/test_a.py", "tests/iac/test_b.py"] and problems == []
        assert "--collect-only" in calls[0] and gate.MARK_EXPRESSION in calls[0]

    def test_collection_ignores_the_repos_addopts_and_asks_for_node_ids(self, monkeypatch):
        calls = self._collected(monkeypatch, "tests/iac/test_b.py::test_1\n")
        gate.discover()
        cmd = calls[0]
        assert cmd[cmd.index("-o") + 1] == "addopts="
        assert "-q" in cmd and "-qq" not in cmd

    def test_only_node_id_lines_are_read(self, monkeypatch):
        self._collected(
            monkeypatch,
            "tests/iac/test_b.py: 3\ntests/iac/test_b.py::test_1\n"
            "other/test_c.py::test_1\nthree tests collected\n",
        )
        assert gate.discover()[0] == ["tests/iac/test_b.py"]

    def test_an_excluded_file_is_not_run(self, monkeypatch):
        excluded = "tests/cli/test_b_cannot_run_here.py"
        monkeypatch.setitem(gate.EXCLUDED, excluded, "it reads a table the account does not hold")
        self._collected(monkeypatch, f"{excluded}::test_1\ntests/cli/test_a.py::test_1\n")
        assert gate.discover()[0] == ["tests/cli/test_a.py"]

    def test_a_collection_error_is_a_problem_not_an_empty_list(self, monkeypatch):
        self._collected(monkeypatch, "", returncode=2)
        files, problems = gate.discover()
        assert files == [] and "could not collect" in problems[0]

    def test_nothing_collected_is_an_empty_list_without_a_problem(self, monkeypatch):
        self._collected(monkeypatch, "", returncode=5)
        assert gate.discover() == ([], [])

    def test_the_output_port_tier_runs_after_the_quick_folders_and_before_iac(self):
        tiers = gate.group_tiers(
            [
                "tests/iac/test_b.py",
                "tests/output_ports/test_drivers_snowflake.py",
                "tests/fluid_sql/test_snowflake_oracle.py",
                "tests/policy/test_p.py",
            ]
        )
        assert [t.name for t in tiers] == ["policy", "fluid_sql", "output_ports", "iac"]

    def test_tiers_are_the_folders_under_tests_quick_ones_first(self):
        tiers = gate.group_tiers(
            [
                "tests/iac/test_b.py",
                "tests/zeta/test_z.py",
                "tests/cli/test_a.py",
                "tests/iac/test_a.py",
                "tests/test_top.py",
                "tests/policy/test_p.py",
            ]
        )
        assert [t.name for t in tiers] == ["policy", "cli", "iac", "tests", "zeta"]
        assert tiers[2].files == ("tests/iac/test_b.py", "tests/iac/test_a.py")

    @pytest.mark.slow
    def test_the_real_tree_gives_the_known_live_files(self):
        """Collection against the repository itself: the marks, the expression and the
        candidates agree on what is live."""
        files, problems = gate.discover()
        assert problems == []
        assert {
            "tests/iac/test_iac_snowflake_live.py",
            "tests/iac/test_iac_snowflake_apply_engine.py",
            "tests/policy/test_policy_snowflake_live.py",
            "tests/cli/test_verify_snowflake_governance_live.py",
            "tests/cli/test_doctor_live_snowflake.py",
            "tests/fluid_sql/test_snowflake_oracle.py",
            "tests/providers/test_snowflake_live_happy_path.py",
            "tests/output_ports/test_drivers_snowflake.py",
        } <= set(files)


#: Files that name the live gates without being live tests: the harness and its own tests, and the
#: guard that knows a live test by its gate, since no CI job runs one.
_HELPERS = {
    "tests/iac/conftest.py",
    "tests/test_ci_tofu_tests_run.py",
    "tests/test_snowflake_live_gate.py",
    "tests/iac/test_live_harness.py",
}
_LIVE_TEXT = ("FLUID_IAC_LIVE_SNOWFLAKE", "LIVE_SNOWFLAKE_ENABLED", "live_snowflake")
_FIXTURE_PARAM = re.compile(r"def test_\w+\([^)]*\b(?:sf_connection|live_db)\b")
_KEY_FILE_FROM_ENV = re.compile(
    r"""os\.(?:environ\[|environ\.get\(|getenv\()\s*["']SNOWFLAKE_PRIVATE_KEY_PATH["']"""
)


def _is_live(path: Path, text: str) -> bool:
    rel = path.relative_to(_ROOT).as_posix()
    if rel in _HELPERS or rel.startswith("tests/_infrastructure/") or "/_live_" in rel:
        return False
    return (
        any(marker in text for marker in _LIVE_TEXT)
        or bool(_FIXTURE_PARAM.search(text))
        or bool(_KEY_FILE_FROM_ENV.search(text))
    )


def _live_files() -> List[str]:
    found = []
    for path in sorted((_ROOT / "tests").rglob("*.py")):
        if _is_live(path, path.read_text(encoding="utf-8", errors="replace")):
            found.append(path.relative_to(_ROOT).as_posix())
    return found


class TestNoLiveFileIsLeftOut:
    def test_every_file_that_signs_in_for_real_carries_both_marks_or_is_excluded(self):
        """The gate finds live tests by ``integration`` and ``snowflake``; a live file without
        them would pass every run and never be proven."""
        unmarked = []
        for rel in _live_files():
            text = (_ROOT / rel).read_text(encoding="utf-8", errors="replace")
            if rel not in gate.EXCLUDED and not (
                "mark.snowflake" in text and "mark.integration" in text
            ):
                unmarked.append(rel)
        assert not unmarked, (
            f"{unmarked} sign in to Snowflake for real but do not carry both "
            "@pytest.mark.integration and @pytest.mark.snowflake, so the release gate "
            "(scripts/snowflake_live_gate.py) would not run them: add the marks, or add the "
            "file to EXCLUDED there with the reason it cannot run"
        )

    @pytest.mark.slow
    def test_every_such_file_is_actually_collected_by_the_gate(self):
        """Text is not proof: the marks must sit on the tests, which collection shows."""
        found, problems = gate.discover()
        assert problems == []
        missing = [p for p in _live_files() if p not in found and p not in gate.EXCLUDED]
        assert not missing, (
            f"{missing} read the live switch but the gate collects no test from them: check "
            "that each live test carries @pytest.mark.integration and @pytest.mark.snowflake"
        )

    def test_every_exclusion_exists_and_says_why(self):
        for path, reason in gate.EXCLUDED.items():
            assert (_ROOT / path).is_file(), f"{path} is excluded but does not exist"
            assert len(reason.split()) >= 4, f"{path} is excluded without a reason"

    def test_the_guard_sees_the_files_it_is_meant_to_see(self):
        """It is not green because it looks at nothing."""
        live = set(_live_files())
        assert {
            "tests/iac/test_iac_snowflake_live.py",
            "tests/policy/test_policy_snowflake_live.py",
            "tests/cli/test_verify_snowflake_governance_live.py",
        } <= live

    def test_a_new_live_file_would_be_caught(self):
        probe = _ROOT / "tests" / "iac" / "test_a_probe_live.py"
        assert _is_live(probe, "def test_x(live_db, sf_connection):\n    pass\n")
        assert _is_live(probe, 'os.environ["SNOWFLAKE_PRIVATE_KEY_PATH"]')
        assert not _is_live(probe, "def test_x(tmp_path):\n    pass\n")


# ---------------------------------------------------------------------------
# Every live test honours the one switch the gate sets
# ---------------------------------------------------------------------------

_SIGN_IN = {
    "SNOWFLAKE_ORGANIZATION_NAME": "SENTINELORG",
    "SNOWFLAKE_ACCOUNT_NAME": "SENTINELACCT",
    "SNOWFLAKE_USER": "sentinel-user",
    "SNOWFLAKE_WAREHOUSE": "SENTINEL_WH",
    "SNOWFLAKE_PRIVATE_KEY_PATH": "/sentinel/key.p8",
}


def _skipif_of(relative: str, monkeypatch, *, switch: str):
    """``(condition, reason)`` of a live module's ``skipif`` when it is imported with the
    sign-in settings above, the account given as organization and name only."""
    pytest.importorskip("snowflake.connector")
    for name in list(__import__("os").environ):
        if name.startswith("SNOWFLAKE_") or name == "FLUID_IAC_LIVE_SNOWFLAKE":
            monkeypatch.delenv(name)
    for name, value in _SIGN_IN.items():
        monkeypatch.setenv(name, value)
    if switch:
        monkeypatch.setenv("FLUID_IAC_LIVE_SNOWFLAKE", switch)
    path = _ROOT / relative
    spec = importlib.util.spec_from_file_location(f"_probe_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    mark = next(m for m in module.pytestmark if m.name == "skipif")
    return mark.args[0], mark.kwargs["reason"]


class TestTheSwitch:
    @pytest.mark.parametrize("value", ["1", "true", "YES", " on "])
    def test_the_switch_is_on_for_the_truthy_values(self, monkeypatch, value):
        from tests._infrastructure import live_snowflake

        monkeypatch.setenv("FLUID_IAC_LIVE_SNOWFLAKE", value)
        assert live_snowflake.switch_is_on() is True

    @pytest.mark.parametrize("value", [None, "", "0", "false", "no", "off", "2"])
    def test_the_switch_is_off_otherwise_and_the_skip_reason_says_so(self, monkeypatch, value):
        from tests._infrastructure import live_snowflake

        if value is None:
            monkeypatch.delenv("FLUID_IAC_LIVE_SNOWFLAKE", raising=False)
        else:
            monkeypatch.setenv("FLUID_IAC_LIVE_SNOWFLAKE", value)
        assert live_snowflake.switch_is_on() is False
        assert "FLUID_IAC_LIVE_SNOWFLAKE=1" in (live_snowflake.skip_reason() or "")

    @pytest.mark.parametrize(
        "relative",
        [
            "tests/policy/test_policy_snowflake_live.py",
            "tests/providers/test_snowflake_live_happy_path.py",
        ],
    )
    def test_a_live_module_skips_without_the_switch_and_names_it(self, monkeypatch, relative):
        condition, reason = _skipif_of(relative, monkeypatch, switch="")
        assert condition is True and "FLUID_IAC_LIVE_SNOWFLAKE" in reason

    @pytest.mark.parametrize(
        "relative",
        [
            "tests/policy/test_policy_snowflake_live.py",
            "tests/providers/test_snowflake_live_happy_path.py",
        ],
    )
    def test_a_live_module_runs_with_the_switch_and_the_account_as_organization_and_name(
        self, monkeypatch, relative
    ):
        condition, _reason = _skipif_of(relative, monkeypatch, switch="1")
        assert not condition

    def test_a_missing_setting_skips_the_test_and_names_it(self, monkeypatch):
        from tests.iac import test_iac_snowflake_live as module

        monkeypatch.delenv("SNOWFLAKE_WAREHOUSE", raising=False)
        with pytest.raises(pytest.skip.Exception, match="SNOWFLAKE_WAREHOUSE is not set"):
            module._setting("SNOWFLAKE_WAREHOUSE")
        monkeypatch.setenv("SNOWFLAKE_WAREHOUSE", "WH")
        assert module._setting("SNOWFLAKE_WAREHOUSE") == "WH"

    def test_the_iac_live_tests_read_the_warehouse_and_role_through_the_helper(self):
        source = (_ROOT / "tests/iac/test_iac_snowflake_live.py").read_text(encoding="utf-8")
        assert _environment_reads(source, _GATE_SETTINGS) == []

    @pytest.mark.parametrize(
        "snippet",
        [
            "os.environ['SNOWFLAKE_ROLE']",
            'os.environ["SNOWFLAKE_WAREHOUSE"]',
            'os.environ["""SNOWFLAKE_ROLE"""]',
            "os.environ.get('SNOWFLAKE_ROLE')",
            'os.environ.get("SNOWFLAKE_WAREHOUSE", "WH")',
            "os.getenv('SNOWFLAKE_ROLE', None)",
            'getenv("SNOWFLAKE_WAREHOUSE")',
            'environ["SNOWFLAKE_ROLE"]',
            'os.environ.pop("SNOWFLAKE_ROLE")',
        ],
    )
    def test_the_environment_guard_sees_every_way_to_read_a_setting(self, snippet):
        assert len(_environment_reads(f"x = {snippet}\n", _GATE_SETTINGS)) == 1

    @pytest.mark.parametrize(
        "snippet",
        [
            "os.environ[name]",
            "os.environ.get(name)",
            '_setting("SNOWFLAKE_ROLE")',
            'os.environ["SNOWFLAKE_USER"]',
            'monkeypatch.setenv("SNOWFLAKE_ROLE", "R")',
        ],
    )
    def test_the_environment_guard_leaves_the_helper_and_other_settings_alone(self, snippet):
        assert _environment_reads(f"x = {snippet}\n", _GATE_SETTINGS) == []

    def test_the_happy_path_checks_its_cleanup_after_the_drops_not_inside_the_finally(self):
        import ast

        path = _ROOT / "tests/providers/test_snowflake_live_happy_path.py"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Try):
                inside = [n for stmt in node.finalbody for n in ast.walk(stmt)]
                assert not [
                    n for n in inside if isinstance(n, ast.Assert)
                ], "an assertion in a finally block can hide the error that is being raised"

    def test_the_happy_path_asserts_that_its_database_and_warehouse_are_gone_after_the_drops(self):
        path = _ROOT / "tests/providers/test_snowflake_live_happy_path.py"
        assert _asserts_after_the_drops(path.read_text(encoding="utf-8")) >= 2

    def test_the_cleanup_guard_counts_only_assertions_after_a_try_that_drops(self):
        with_asserts = (
            "def t():\n    try:\n        pass\n    finally:\n"
            "        conn.execute(f'DROP DATABASE IF EXISTS {d}')\n"
            "    assert not a\n    assert not b\n"
        )
        assert _asserts_after_the_drops(with_asserts) == 2
        assert _asserts_after_the_drops(with_asserts.replace("    assert not b\n", "")) == 1
        without = with_asserts.split("    assert not a")[0]
        assert _asserts_after_the_drops(without) == 0
        inside = (
            "def t():\n    try:\n        pass\n    finally:\n"
            "        conn.execute(f'DROP DATABASE IF EXISTS {d}')\n        assert not a\n"
        )
        assert _asserts_after_the_drops(inside) == 0
        assert _asserts_after_the_drops("def t():\n    assert x\n") == 0


_GATE_SETTINGS = frozenset({"SNOWFLAKE_WAREHOUSE", "SNOWFLAKE_ROLE"})


def _environment_reads(source: str, names: Any) -> List[Tuple[int, str]]:
    """``(line, name)`` of every read of one of ``names`` from the process environment:
    ``environ[...]``, ``environ.get/pop/setdefault(...)`` and ``getenv(...)``, in any quote style.
    """
    import ast

    def _is_environ(node: ast.AST) -> bool:
        return (isinstance(node, ast.Attribute) and node.attr == "environ") or (
            isinstance(node, ast.Name) and node.id == "environ"
        )

    found = []
    for node in ast.walk(ast.parse(source)):
        key = None
        if isinstance(node, ast.Subscript) and _is_environ(node.value):
            key = node.slice
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            if isinstance(func, ast.Attribute) and (
                (func.attr in {"get", "pop", "setdefault"} and _is_environ(func.value))
                or func.attr == "getenv"
            ):
                key = node.args[0]
            elif isinstance(func, ast.Name) and func.id == "getenv":
                key = node.args[0]
        if isinstance(key, ast.Constant) and key.value in names:
            found.append((node.lineno, key.value))
    return found


def _asserts_after_the_drops(source: str) -> int:
    """How many assertions follow, in the same block, a ``try`` whose ``finally`` drops."""
    import ast

    count = 0
    for node in ast.walk(ast.parse(source)):
        body = getattr(node, "body", None)
        if not isinstance(body, list):
            continue
        for index, statement in enumerate(body):
            if isinstance(statement, ast.Try) and any(
                "DROP " in ast.unparse(final) for final in statement.finalbody
            ):
                count += sum(isinstance(later, ast.Assert) for later in body[index + 1 :])
    return count


class TestTheMakeTarget:
    def test_the_target_runs_the_script_with_the_projects_python(self):
        makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
        match = re.search(r"^snowflake-live-gate:[^\n]*\n((?:[^\n]+\n)+)", makefile, re.MULTILINE)
        assert match, "no snowflake-live-gate target in the Makefile"
        assert "scripts/snowflake_live_gate.py" in match.group(1)
        assert "$(ARGS)" in match.group(1)

    def test_the_gate_replaces_the_shell_so_a_signal_sent_to_make_reaches_it(self):
        makefile = (_ROOT / "Makefile").read_text(encoding="utf-8")
        match = re.search(r"^snowflake-live-gate:[^\n]*\n((?:[^\n]+\n)+)", makefile, re.MULTILINE)
        assert match and re.search(
            r"exec \$\$vp scripts/snowflake_live_gate\.py", match.group(1)
        ), "a shell that waits for the gate does not pass SIGTERM on to it"


# ---------------------------------------------------------------------------
# A terminal or a pipe that goes away must not end the run before the sweep
# ---------------------------------------------------------------------------


class _DeadTerminal:
    """What a closed terminal looks like: every write fails with EIO."""

    def write(self, _text: str) -> int:
        raise OSError(errno.EIO, "Input/output error")

    def flush(self) -> None:
        raise OSError(errno.EIO, "Input/output error")


class TestOutputThatFails:
    def test_a_write_that_fails_is_dropped(self):
        gate._say("anything", file=_DeadTerminal())

    def test_a_closed_pipe_is_dropped_and_what_follows_goes_nowhere(self):
        reader, writer = os.pipe()
        os.close(reader)
        stream = os.fdopen(writer, "w")
        try:
            gate._say("first", file=stream)  # EPIPE
            gate._say("second", file=stream)  # the stream now ends in /dev/null
        finally:
            stream.close()

    def test_a_terminal_closed_during_a_tier_does_not_stop_the_sweep_or_the_report(
        self, run, monkeypatch
    ):
        def hang_up(tier):
            monkeypatch.setattr(sys, "stdout", _DeadTerminal())
            raise KeyboardInterrupt  # SIGHUP reaches the run as an interrupt

        run["behaviour"]["tier"] = hang_up
        assert _main(run) == 130
        assert run["sweeps"] == [FAMILY]
        report = json.loads((run["dir"] / RUN / "report.json").read_text())
        assert report["sweep"]["left"] == [] and report["verdict"] == "failed"


# ---------------------------------------------------------------------------
# What is still running when pytest has ended
# ---------------------------------------------------------------------------

_LEADER_THAT_LEAVES_A_CHILD = """
import pathlib, shutil, subprocess, sys
pidfile, passing, report = sys.argv[1:4]
child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pathlib.Path(pidfile).write_text(str(child.pid))
shutil.copy(passing, report)
"""


class TestWhatOutlivesPytest:
    def test_a_process_left_in_the_group_is_stopped_and_fails_the_tier(self, monkeypatch, tmp_path):
        script, passing, pidfile = (tmp_path / n for n in ("leader.py", "ok.xml", "child.pid"))
        script.write_text(_LEADER_THAT_LEAVES_A_CHILD)
        passing.write_text(_PASSING)
        monkeypatch.setattr(
            gate,
            "_pytest_command",
            lambda tier, report, args: [
                sys.executable,
                str(script),
                str(pidfile),
                str(passing),
                str(report),
            ],
        )
        monkeypatch.setattr(gate, "LEFTOVER_GRACE", 0.2)
        monkeypatch.setattr(gate, "STOP_GRACE_INT", 5.0)
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False, timeout=30)
        # The JUnit file says passed and pytest exited 0: only the process left behind fails it.
        assert result.passed == 1 and result.returncode == 0
        assert result.stopped and not result.ok
        assert result.problems == ["a process of the tier was still running after pytest ended"]
        assert _gone(int(pidfile.read_text()))

    def test_a_tier_that_leaves_nothing_behind_is_not_stopped(self, monkeypatch, tmp_path):
        seen = _stub_pytest(monkeypatch)
        result = gate.run_tier(_ONE, {}, tmp_path, allow_skips=False)
        assert result.ok and not result.stopped and seen["stopped"] == 0

    def test_a_leftover_makes_the_run_wait_before_it_sweeps(self, run):
        left = _result("iac", ok=False)
        left.stopped = True
        run["behaviour"]["tier"] = lambda tier: left if tier.name == "iac" else _result(tier.name)
        assert _main(run) == 1
        assert ("settle", 7) in run["events"] and run["sweeps"] == [FAMILY]


# ---------------------------------------------------------------------------
# A sweep that cannot read one kind still sweeps the others
# ---------------------------------------------------------------------------


class TestASweepThatCannotReadOneKind:
    def test_a_failed_read_of_the_external_volumes_leaves_the_roles_and_warehouses_swept(self):
        conn = _Conn(_account())
        conn.objects["EXTERNAL VOLUMES"] = [(f"{FAMILY}_VOL", ROLE)]
        conn.fail_on.add("SHOW GRANTS ON EXTERNAL VOLUME")
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.error == "could not list external volumes (RuntimeError)"
        assert f"{FAMILY}_LIVE_0A0A0A_READER" in result.dropped
        assert f"{FAMILY}_LIVE_HP_WH_01234567" in result.dropped
        assert conn.names("ROLES") == ["FLUID_IACTEST"] and not result.clean and conn.closed
        assert ACCOUNT not in repr(result)  # the service's message never reaches the result

    def test_a_failed_read_of_the_roles_leaves_the_warehouses_swept(self):
        conn = _Conn(_account())
        conn.fail_on.add("SHOW ROLES")
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.error == "could not list roles (RuntimeError)"
        assert conn.names("WAREHOUSES") == ["FLUID_IACTEST_WH"]
        assert f"{FAMILY}_LIVE_0A0A0A" in result.dropped and not result.clean

    def test_the_role_cannot_be_read_at_all_stops_the_sweep_by_class(self):
        conn = _Conn(_account())
        conn.fail_on.add("SELECT CURRENT_ROLE()")
        result = gate.sweep_family({}, FAMILY, connect=_connect(conn))
        assert result.error == "the sweep stopped (RuntimeError)" and conn.closed
        assert conn.statements == ["SELECT CURRENT_ROLE()"]


# ---------------------------------------------------------------------------
# Inputs the gate must not misread
# ---------------------------------------------------------------------------


class TestInputsTheGateMustNotMisread:
    @pytest.mark.parametrize("given", ["", " "])
    def test_an_empty_sweep_only_is_refused_and_never_starts_a_full_run(
        self, run, monkeypatch, capsys, given
    ):
        def _no_full_run(*_args, **_kwargs):
            raise AssertionError("an empty --sweep-only started a full run")

        monkeypatch.setattr(gate, "discover", _no_full_run)
        assert _main(run, "--sweep-only", given) == 2
        assert "is not a run id" in capsys.readouterr().err
        assert run["tiers"] == [] and run["sweeps"] == []

    def test_git_that_cannot_answer_is_not_a_clean_tree(self, tools, monkeypatch):
        monkeypatch.setattr(gate, "git_state", lambda: {"commit": None, "dirty": None})
        refused, _ = gate.preflight(_SETTINGS, allow_dirty=False, connect=_connect(_Conn({})))
        assert any("git cannot say" in p and "--allow-dirty" in p for p in refused)
        allowed, facts = gate.preflight(_SETTINGS, allow_dirty=True, connect=_connect(_Conn({})))
        assert allowed == [] and facts["dirty"] is None

    def test_a_skip_that_also_failed_in_its_teardown_is_a_failure_with_its_class(self, tmp_path):
        report = _junit(
            tmp_path,
            _case("tests.iac.test_a", "t1")
            + _case(
                "tests.iac.test_a",
                "t2",
                '<skipped message="opt-in"/>'
                "<error message='failed on teardown with \"RuntimeError: boom\"'>trace</error>",
            ),
        )
        cases = gate.read_junit(report)
        assert [c.status for c in cases] == ["passed", "failed"]
        assert cases[1].error_type == "RuntimeError"
        tier = gate.Tier("iac", ("tests/iac/test_a.py",))
        # Even with skips allowed the tier says why it fails.
        assert gate.evaluate(tier, cases, allow_skips=True) == ["1 test(s) failed"]


# ---------------------------------------------------------------------------
# What reaches the report and the console from outside the repository
# ---------------------------------------------------------------------------

_PEM = "-----BEGIN PRIVATE KEY-----\nMIIsentinelkeybody\n-----END PRIVATE KEY-----"  # pragma: allowlist secret


class TestWhatLeavesTheMachineOrTheRepository:
    @pytest.mark.parametrize("setting", ["SNOWFLAKE_PRIVATE_KEY", "SNOWFLAKE_JWT"])
    def test_an_inline_key_and_a_token_are_hidden_like_the_other_credentials(self, setting):
        value = _PEM if setting == "SNOWFLAKE_PRIVATE_KEY" else "sentinel.jwt.token-value"
        text = gate.scrub(f"the connector said: {value}", {setting: value})
        assert value not in text and "MIIsentinelkeybody" not in text and "<redacted>" in text

    def test_a_missing_report_names_a_log_under_the_home_directory_without_it(
        self, monkeypatch, tmp_path
    ):
        home = tmp_path / "home-sentinel"
        monkeypatch.setenv("HOME", str(home))
        _stub_pytest(monkeypatch, returncode=3, xml=None)
        result = gate.run_tier(_ONE, {}, home / "reports" / RUN, allow_skips=False)
        assert str(home) not in " ".join(result.problems)
        assert result.problems == [
            "pytest wrote no report (exit 3); see <redacted>/reports/3F9A1C/policy.log"
        ]

    def test_the_report_line_hides_the_home_directory_when_the_report_is_outside_the_repo(
        self, run, monkeypatch, capsys
    ):
        monkeypatch.setenv("HOME", str(run["dir"]))
        assert _main(run) == 0
        out = capsys.readouterr().out
        assert str(run["dir"]) not in out
        assert f"report: <redacted>/{RUN}/report.json" in out


# ---------------------------------------------------------------------------
# A gate started with nohup outlives its terminal
# ---------------------------------------------------------------------------


class TestStopHandlers:
    @pytest.fixture()
    def handlers(self):
        """Put back what the three signals had: a worker process can start with any handler."""
        saved = {n: signal.getsignal(n) for n in _GATE_SIGNALS}
        yield
        for number, handler in saved.items():
            signal.signal(number, handler)

    @pytest.mark.parametrize(
        "at_start",
        [
            pytest.param(signal.default_int_handler, id="python-default"),
            pytest.param(signal.SIG_DFL, id="sig-dfl"),
            pytest.param(signal.SIG_IGN, id="sig-ign"),
        ],
    )
    def test_sigterm_and_sighup_end_the_run_like_ctrl_c_and_sigint_is_left_as_found(
        self, handlers, at_start
    ):
        signal.signal(signal.SIGINT, at_start)
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        installed = gate._install_stop_handlers()
        # What it hands back is what it found, to be put back.
        assert installed == {signal.SIGTERM: signal.SIG_DFL, signal.SIGHUP: signal.SIG_DFL}
        for number in installed:
            assert signal.getsignal(number) is gate._terminate
        assert signal.getsignal(signal.SIGINT) is at_start

    def test_a_hangup_that_was_ignored_at_start_stays_ignored(self, handlers):
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # what nohup leaves
        installed = gate._install_stop_handlers()
        assert installed == {signal.SIGTERM: signal.SIG_DFL}
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
        assert signal.getsignal(signal.SIGTERM) is gate._terminate

    @pytest.mark.parametrize(
        "sigint_at_start",
        [
            pytest.param(signal.default_int_handler, id="python-default"),
            pytest.param(signal.SIG_DFL, id="sig-dfl"),
        ],
    )
    def test_a_run_puts_back_the_handlers_it_found(self, run, handlers, sigint_at_start):
        def host_handler(_number, _frame):
            return None

        signal.signal(signal.SIGINT, sigint_at_start)
        signal.signal(signal.SIGTERM, host_handler)
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        assert _main(run) == 0
        assert signal.getsignal(signal.SIGINT) is sigint_at_start
        assert signal.getsignal(signal.SIGTERM) is host_handler
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_DFL


# ---------------------------------------------------------------------------
# What a gate's own output does when its reader is slow, gone or narrow
# ---------------------------------------------------------------------------

_SAYS_AFTER_THE_READER_LEFT = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("gate", sys.argv[1])
gate = importlib.util.module_from_spec(spec)
sys.modules["gate"] = gate
spec.loader.exec_module(gate)
gate._say("first line")
sys.stdout.flush()  # this line is not what the test is about
sys.stdin.readline()  # the test closes the reading end of stdout, then says go
gate._say("verdict line")
gate._say("rerun the sweep line")
sys.exit(3)
"""


class _Recorder:
    """A stream that fails its first write the way a full non-blocking pipe does."""

    def __init__(self) -> None:
        self.written: List[str] = []
        self.failures = 1
        self.fileno_asked = False  # muting a stream asks for its descriptor

    def write(self, text: str) -> int:
        if self.failures:
            self.failures -= 1
            raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")
        self.written.append(text)
        return len(text)

    def flush(self) -> None:
        return None

    def fileno(self) -> int:
        self.fileno_asked = True
        raise OSError(errno.EBADF, "not a real file")


class TestOutputAfterTheReaderLeaves:
    def test_the_exit_code_is_the_gates_when_the_reader_left_after_the_last_line(self, tmp_path):
        script = tmp_path / "says.py"
        script.write_text(_SAYS_AFTER_THE_READER_LEFT)
        proc = subprocess.Popen(
            [sys.executable, "-B", str(script), str(_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        assert select.select([proc.stdout], [], [], 30)[0], "the helper never said its first line"
        assert proc.stdout.readline() == "first line\n"
        proc.stdout.close()  # the reader goes away
        proc.stdin.write("go\n")
        proc.stdin.close()
        err = proc.stderr.read()
        proc.wait(timeout=30)
        # Lines buffered for a reader that left used to fail at exit and turn 3 into 120.
        assert proc.returncode == 3 and "BrokenPipeError" not in err

    def test_a_write_that_fails_for_a_slow_reader_costs_that_line_only(self):
        stream = _Recorder()
        gate._say("lost", file=stream)
        gate._say("kept", file=stream)
        assert "kept" in "".join(stream.written) and "lost" not in "".join(stream.written)
        assert not stream.fileno_asked  # the stream was not muted: its reader is still there

    def test_a_line_the_encoding_cannot_hold_is_said_in_ascii(self):
        import io

        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        gate._say("SKIPPED t: reason \u2192 x", file=stream)
        gate._say("Snowflake live gate: failed", file=stream)
        stream.flush()
        assert raw.getvalue().decode("ascii").splitlines() == [
            "SKIPPED t: reason \\u2192 x",
            "Snowflake live gate: failed",
        ]


class TestTheRecoverySweepIsNotCutShort:
    def test_sweep_only_ignores_the_stop_signals_while_it_sweeps(self, run):
        before = {n: signal.getsignal(n) for n in _GATE_SIGNALS}
        assert _main(run, "--sweep-only", FAMILY) == 0
        assert set(run["handlers_in_sweep"].values()) == {signal.SIG_IGN}
        # ... and puts back what it found.
        assert {n: signal.getsignal(n) for n in _GATE_SIGNALS} == before


# ---------------------------------------------------------------------------
# The report hides what the console hides, and a connection cannot hang for ever
# ---------------------------------------------------------------------------


class TestWhatTheReportAndTheConnectionDo:
    def test_the_report_hides_the_home_directory_in_the_pytest_arguments(
        self, monkeypatch, tmp_path
    ):
        home = tmp_path / "home-sentinel"
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(gate, "_versions", lambda: {})
        path = gate.write_report(
            tmp_path / RUN,
            run=RUN,
            facts={"commit": "abc123", "dirty": False, "role": ROLE},
            results=[],
            sweep=None,
            allow_skips=False,
            allow_dirty=False,
            selected_tiers=[],
            all_tiers=[],
            pytest_args=[f"--basetemp={home}/tmp", "-k", "region"],
            verdict="failed",
        )
        report = json.loads(path.read_text())
        assert report["pytest_args"] == ["--basetemp=<redacted>/tmp", "-k", "region"]
        assert str(home) not in path.read_text()

    def test_every_connection_of_the_gate_has_a_login_and_a_network_timeout(
        self, tools, monkeypatch
    ):
        seen: Dict[str, Any] = {}
        monkeypatch.setattr(
            "tests.iac._live_snowflake.connect_kwargs",
            lambda environ: {"account": "an-account", "user": "a-user"},
        )
        monkeypatch.setattr(
            sys.modules["snowflake.connector"],
            "connect",
            lambda **kwargs: seen.update(kwargs) or "a connection",
            raising=False,
        )
        assert gate.open_connection({}) == "a connection"
        assert seen["login_timeout"] == 60
        assert seen["network_timeout"] == gate.NETWORK_TIMEOUT > 0

    def test_the_sweep_signs_in_with_that_connection(self):
        import inspect

        default = inspect.signature(gate.sweep_family).parameters["connect"].default
        assert default is gate.open_connection
