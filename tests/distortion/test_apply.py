# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Applying keyed distortion to records: types kept, the contract's rules held, no parameter
in any output."""

from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

import pytest

duckdb = pytest.importorskip("duckdb")

from fluid_build.distortion import _apply, _draws, _keys  # noqa: E402
from tests.distortion import _gym, _world  # noqa: E402

pytestmark = pytest.mark.unit

ENV = {_keys.DEFAULT_SECRET_ENV: _world.SECRET}


@pytest.fixture
def con():
    c = duckdb.connect()
    _world.load(c)
    yield c
    c.close()


def _plan(doc=None, environ=None, **kw):
    return _apply.DistortionPlan.build(
        doc or _world.contract(), environ=ENV if environ is None else environ, **kw
    )


def _by(rows, index=0):
    return {r[index]: r for r in rows}


class TestRecordsPath:
    def test_amount_keeps_its_type_and_total_still_follows(self, con):
        out = _world.distort(con, _plan())
        types = dict(con.execute("DESCRIBE d_dues").fetchall()[i][:2] for i in range(8))
        assert types["amount"] == "DECIMAL(10,2)"
        assert types["total"] == "DECIMAL(12,2)"
        for row in out["dues"]:
            amount, months, total = row[5], row[6], row[7]
            assert total == (amount * months).quantize(Decimal("0.01"))
        assert [r[5] for r in out["dues"]] != [d[5] for d in _world.DUES]

    def test_club_totals_still_sum_the_dues(self, con):
        out = _world.distort(con, _plan())
        for club in out["club"]:
            assert club[3] == sum(r[5] for r in out["dues"] if r[2] == club[0])

    def test_every_date_order_holds(self, con):
        out = _world.distort(con, _plan())
        clubs, accounts = _by(out["club"]), _by(out["account"])
        for row in out["dues"]:
            assert row[4] >= row[3]
            assert row[4] >= accounts[row[1]][2]
        for account in out["account"]:
            assert account[2] >= clubs[account[1]][2]

    def test_permuted_tier_stays_within_its_levels(self, con):
        out = _world.distort(con, _plan())
        levels = {"basic", "plus", "premium", "family", "student"}
        assert {r[3] for r in out["account"]} <= levels

    def test_one_club_moves_by_one_factor_and_ratios_survive(self, con):
        out = _world.distort(con, _plan())
        for club_id in (1, 2):
            before = [d for d in _world.DUES if d[2] == club_id]
            after = [r for r in out["dues"] if r[2] == club_id]
            ratios = {float(a[5]) / float(b[5]) for a, b in zip(after, before, strict=True)}
            assert max(ratios) - min(ratios) < 0.01
        before = {d[0]: d[5] for d in _world.DUES}
        after = {r[0]: r[5] for r in out["dues"]}
        first = float(after[101]) / float(before[101])
        second = float(after[100]) / float(before[100])
        assert abs(first - second) < 0.01

    def test_two_secrets_give_different_amounts(self, con):
        first = _world.distort(con, _plan())["dues"]
        second = _world.distort(
            con, _plan(environ={_keys.DEFAULT_SECRET_ENV: _world.OTHER_SECRET})
        )["dues"]
        assert [r[5] for r in first] != [r[5] for r in second]

    def test_same_secret_gives_the_same_records(self, con):
        assert _world.distort(con, _plan()) == _world.distort(con, _plan())

    def test_nulls_and_placeholders_stay(self, con):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["schema"][5]["placeholders"] = {"values": ["0.00"]}
        con.execute("UPDATE dues SET amount = NULL WHERE dues_id = 100")
        con.execute("UPDATE dues SET amount = 0, total = 0 WHERE dues_id = 105")
        out = _by(_world.distort(con, _plan(doc))["dues"])
        assert out[100][5] is None
        assert out[105][5] == Decimal("0.00")

    def test_a_window_open_end_stays(self, con):
        doc = _world.contract()
        _gym.expose(doc, "club")["semantics"] = {
            "entities": [{"name": "club", "type": "natural", "expr": "club_id"}],
            "dimensions": [
                {
                    "name": "begins",
                    "type": "time",
                    "expr": "opened_on",
                    "typeParams": {"validityParams": {"isStart": True}},
                },
                {
                    "name": "ends",
                    "type": "time",
                    "expr": "closed_on",
                    "typeParams": {"validityParams": {"isEnd": True, "openEnd": "9999-12-31"}},
                },
            ],
        }
        _gym.expose(doc, "club")["contract"]["schema"].append({"name": "closed_on", "type": "DATE"})
        _gym.expose(doc, "club")["policy"]["privacy"].setdefault("masking", []).append(
            {"column": "closed_on", "strategy": "shift"}
        )
        con.execute("ALTER TABLE club ADD COLUMN closed_on DATE")
        con.execute("UPDATE club SET closed_on = DATE '9999-12-31' WHERE club_id = 1")
        con.execute("UPDATE club SET closed_on = DATE '2030-01-01' WHERE club_id = 2")
        out = _by(_world.distort(con, _plan(doc))["club"])
        assert out[1][4] == dt.date(9999, 12, 31)
        assert out[2][4] != dt.date(2030, 1, 1)

    def test_plan_records_name_columns_kinds_and_families_only(self):
        plan = _plan()
        records = plan.records("dues")
        assert {"column": "dues.amount", "kind": "scale", "family": "dues.amount"} in records
        assert {"column": "dues.total", "kind": "derived", "family": "dues.amount"} in records
        assert {"column": "club.dues_total", "kind": "derived", "family": "dues.amount"} in (
            plan.records("club")
        )
        assert all(set(r) == {"column", "kind", "family"} for r in records)

    def test_a_column_recomputed_only_where_a_condition_holds_is_listed_as_such(self):
        doc = _world.contract()
        invariants = _gym.expose(doc, "dues")["contract"]["invariants"]
        derive = next(each for each in invariants if each.get("derive") == "total")
        derive["when"] = "months > 1"
        records = _plan(doc).records("dues")
        assert {
            "column": "dues.total",
            "kind": "derived_when",
            "family": "dues.amount",
        } in records


class TestNoParameterEscapes:
    def test_records_and_sql_hold_no_factor_offset_or_secret(self, con):
        plan = _plan()
        key = _keys.read_key(_keys.SecretSource(), environ=ENV)
        sql = plan.layer(con, "dues", 'SELECT * FROM "dues"', {"dues": 'SELECT * FROM "dues"'})
        params = [str(_draws.scale_factor(key, plan.targets[("dues", "amount")].family.key))]
        params += [str(_draws.shift_days(key, plan.targets[("dues", "paid_on")].family.key))]
        for text in params + [_world.SECRET]:
            # as a whole token: a generated table name may hold the same digits
            assert not re.search(rf"(?<![\w.]){re.escape(text)}(?![\w.])", sql)
        assert _world.SECRET not in repr(plan.records("dues"))

    def test_an_overflow_names_the_column_and_no_value(self, con):
        con.execute("UPDATE dues SET amount = 99999999.99 WHERE dues_id = 100")
        plan = _plan()
        with pytest.raises(duckdb.Error) as err:
            _world.distort(con, plan)
        text = str(err.value)
        assert "dues.amount" in text
        assert "99999999" not in text


class TestRefusals:
    def test_no_rules_no_plan(self):
        doc = _gym.contract()
        for e in doc["exposes"]:
            e.get("policy", {}).get("privacy", {}).pop("masking", None)
        assert _apply.DistortionPlan.build(doc, environ=ENV) is None

    def test_missing_secret_is_refused_naming_the_variable(self):
        with pytest.raises(_keys.DistortionSecretMissing) as err:
            _plan(environ={})
        assert _keys.DEFAULT_SECRET_ENV in str(err.value)

    def test_permute_without_levels_is_refused(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "VARCHAR"
        with pytest.raises(_apply.DistortionRefused, match="plan_tier"):
            _plan(doc)

    def test_permute_on_two_levels_is_refused_with_a_named_reason(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "enum('basic','plus')"
        with pytest.raises(_apply.DistortionRefused, match="plan_tier") as err:
            _plan(doc)
        assert "two levels" in str(err.value)

    def test_the_two_level_refusal_names_the_column_and_no_level(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "enum('basic','plus')"
        with pytest.raises(_apply.DistortionRefused) as err:
            _plan(doc)
        text = str(err.value)
        assert "account.plan_tier" in text
        assert "basic" not in text and "plus" not in text

    def test_permute_on_three_levels_is_accepted(self):
        doc = _world.contract()
        _gym.expose(doc, "account")["contract"]["schema"][3][
            "type"
        ] = "enum('basic','plus','family')"
        assert _plan(doc) is not None

    @pytest.mark.parametrize("constraint", ["A|B, C", "A,B | C"])
    def test_permute_on_an_enum_read_two_ways_is_refused_with_a_named_reason(self, constraint):
        doc = _world.contract()
        column = _gym.expose(doc, "account")["contract"]["schema"][3]
        column["type"] = "VARCHAR"
        column["validationRules"] = [{"type": "enum", "constraint": constraint}]
        with pytest.raises(_apply.DistortionRefused, match="plan_tier") as err:
            _plan(doc)
        assert "ambiguous" in str(err.value)

    def test_permute_on_an_enum_every_reading_agrees_on_is_accepted(self):
        doc = _world.contract()
        column = _gym.expose(doc, "account")["contract"]["schema"][3]
        column["type"] = "VARCHAR"
        column["validationRules"] = [{"type": "enum", "constraint": "a, b, c"}]
        assert _plan(doc) is not None

    def test_scale_on_a_wide_decimal_is_refused(self):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["schema"][5]["type"] = "DECIMAL(30,2)"
        with pytest.raises(_apply.DistortionRefused, match="dues.amount"):
            _plan(doc)

    def test_scale_on_hugeint_is_refused(self):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["schema"][5]["type"] = "HUGEINT"
        with pytest.raises(_apply.DistortionRefused, match="HUGEINT"):
            _plan(doc)

    def test_two_secrets_in_one_family_are_refused(self):
        doc = _world.contract()
        _gym.expose(doc, "club")["policy"]["privacy"].setdefault("masking", []).append(
            {
                "column": "dues_total",
                "strategy": "scale",
                "params": {"secretEnv": "FLUID_DISTORTION_OTHER"},  # pragma: allowlist secret
            }  # pragma: allowlist secret
        )
        with pytest.raises(_apply.DistortionError, match="different secrets"):
            _plan(doc, environ={**ENV, "FLUID_DISTORTION_OTHER": _world.OTHER_SECRET})

    def test_a_derive_through_a_link_is_refused_naming_the_invariant(self):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["invariants"].append(
            {"id": "club_total_copy", "derive": "months", "expr": "club.dues_total + amount"}
        )
        with pytest.raises(_apply.DistortionRefused, match="club_total_copy"):
            _plan(doc)

    def test_landing_refuses_a_summary_over_a_distorted_column(self):
        with pytest.raises(_apply.DistortionRefused, match="fluid mask"):
            _plan(landed="dues")

    def test_landing_refuses_a_contributor_family_across_exposes(self):
        doc = _world.contract()
        _gym.expose(doc, "club")["contract"]["invariants"].clear()
        named = {"family": "money"}
        _gym.expose(doc, "dues")["policy"]["privacy"]["masking"][0]["params"] = named
        _gym.expose(doc, "club")["policy"]["privacy"].setdefault("masking", []).append(
            {"column": "dues_total", "strategy": "scale", "params": named}
        )
        with pytest.raises(_apply.DistortionRefused, match="fluid mask"):
            _plan(doc, landed="dues")

    def test_landing_without_summaries_is_planned(self):
        doc = _world.contract()
        _gym.expose(doc, "club")["contract"]["invariants"].clear()
        _gym.expose(doc, "club")["policy"]["privacy"].pop("contributorKey")
        _gym.expose(doc, "dues")["policy"]["privacy"].pop("contributorKey")
        _gym.expose(doc, "account")["policy"]["privacy"].pop("contributorKey")
        plan = _plan(doc, landed="dues")
        assert plan is not None and plan.applies_to("dues")


def test_the_two_level_refusal_passes_both_redaction_layers_unchanged():
    """The wording must not read as an assignment (``secret: <name>``): the redactor would
    replace the column name with a placeholder in the logs and the run record."""
    import logging

    from fluid_build.observability.secret_redactor import (
        SecretRedactingFilter,
        redact_secret_text,
    )
    from fluid_build.providers.snowflake.util.logging import redact_string

    doc = _world.contract()
    _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "enum('basic','plus')"
    with pytest.raises(_apply.DistortionRefused) as err:
        _plan(doc)
    text = str(err.value)
    assert "account.plan_tier" in text
    assert redact_secret_text(text) == text
    assert redact_string(text) == text
    for record in (
        logging.makeLogRecord({"msg": text}),
        logging.makeLogRecord({"msg": "refused: %s", "args": (text,)}),
    ):
        SecretRedactingFilter().filter(record)
        assert text in record.getMessage()
        assert "redacted" not in record.getMessage().lower()


class TestBands:
    def test_the_defaults_are_exactly_the_accepted_band(self):
        assert _draws.DEFAULT_SCALE_BAND == _draws.ScaleBand(Decimal("0.05"), Decimal("0.15"))
        assert _draws.DEFAULT_SHIFT_BAND == _draws.ShiftBand(3, 60)

    def test_a_widened_band_holds_every_factor_and_offset(self, con):
        doc = _world.contract()
        widened = {
            "scale": {"minPercent": 5, "maxPercent": 50},
            "shift": {"minDays": 3, "maxDays": 400},
        }
        for expose in doc["exposes"]:
            for rule in (expose.get("policy") or {}).get("privacy", {}).get("masking", []):
                if rule["strategy"] in widened:
                    rule.setdefault("params", {}).update(widened[rule["strategy"]])
        plan = _plan(doc)
        before = {d[0]: d[5] for d in _world.DUES}
        after = {r[0]: r[5] for r in _world.distort(con, plan)["dues"]}
        for key, value in before.items():
            ratio = abs(float(after[key]) / float(value) - 1)
            assert 0.049 <= ratio <= 0.501

    def test_widened_draws_lie_inside_the_band_and_outside_the_hole(self):
        key = _keys.DistortionKey(b"k" * 32)
        band = _draws.ScaleBand(Decimal("0.05"), Decimal("0.5"))
        days = _draws.ShiftBand(3, 400)
        for i in range(200):
            f = _draws.scale_factor(key, f"f{i}", band=band)
            assert 0.05 <= abs(float(f) - 1) <= 0.5
            d = _draws.shift_days(key, f"f{i}", band=days)
            assert 3 <= abs(d) <= 400

    def test_family_members_with_different_bands_are_refused(self):
        doc = _world.contract()
        _gym.expose(doc, "club")["policy"]["privacy"].setdefault("masking", []).append(
            {"column": "dues_total", "strategy": "scale", "params": {"maxPercent": 30}}
        )
        with pytest.raises(_apply.DistortionRefused, match="different bands"):
            _plan(doc)


class TestEnumColumn:
    def test_a_permuted_duckdb_enum_column_keeps_the_case_of_its_labels(self):
        c = duckdb.connect()
        try:
            _world.load(c)
            c.execute("DROP TABLE account")
            c.execute(
                "CREATE TABLE account (account_id INTEGER, club_id INTEGER, joined_on DATE, "
                "plan_tier ENUM('basic','Plus','premium','family','student'))"
            )
            for row in _world.ACCOUNTS:
                tier = row[3] if row[3] != "premium" else "Plus"
                c.execute("INSERT INTO account VALUES (?, ?, ?, ?)", [*row[:3], tier])
            doc = _world.contract()
            _gym.expose(doc, "account")["contract"]["schema"][3][
                "type"
            ] = "enum('basic','Plus','premium','family','student')"
            out = _world.distort(c, _plan(doc))
        finally:
            c.close()
        levels = {"basic", "Plus", "premium", "family", "student"}
        assert {r[3] for r in out["account"]} <= levels


class TestEnumLevelsOfAConstraint:
    """The levels a permute relabels are those the constraint's own syntax lists, read one way."""

    @staticmethod
    def _levels(constraint):
        from fluid_build.data_rules import _model

        doc = _world.contract()
        column = _gym.expose(doc, "account")["contract"]["schema"][3]
        column["type"] = "VARCHAR"
        column["validationRules"] = [{"type": "enum", "constraint": constraint}]
        expose = next(e for e in _model.build(doc) if e.expose_id == "account")
        return _apply.declared_levels(expose, "plan_tier")

    def test_a_comma_list_gives_its_values(self):
        assert self._levels("basic, plus, family") == ("basic", "plus", "family")

    def test_a_pipe_list_gives_its_values_and_no_phantom_whole(self):
        assert self._levels("A|B|C") == ("A", "B", "C")
        assert self._levels("active | ended") == ("active", "ended")

    def test_both_readings_of_a_mixed_constraint_are_levels(self):
        assert set(self._levels("A|B, C")) == {"A|B", "C", "A", "B"}
        assert set(self._levels("A,B | C")) == {"A", "B | C", "B", "C"}

    def test_a_quoted_level_holding_a_comma_stays_one_level(self):
        assert self._levels("'a, b', c") == ("a, b", "c")

    def test_a_quoted_level_holding_a_pipe_stays_one_level(self):
        assert self._levels("'a|b', c") == ("a|b", "c")

    def test_the_verify_side_reads_the_same_set(self):
        from fluid_build.cli import _verify_masking as vm

        doc = _world.contract()
        expose = _gym.expose(doc, "account")
        column = expose["contract"]["schema"][3]
        column["type"] = "VARCHAR"
        column["validationRules"] = [{"type": "enum", "constraint": "A|B|C"}]
        levels, _values, _prefixes = vm._known(expose, "plan_tier")
        assert levels == ("A", "B", "C")
        column["validationRules"] = [{"type": "enum", "constraint": "A|B, C"}]
        levels, _values, _prefixes = vm._known(expose, "plan_tier")
        assert {"A", "B", "C"} <= set(levels)


class TestSentinelsAreComparedAsTypedValues:
    def test_a_decimal_placeholder_written_without_its_scale_stays(self, con):
        doc = _world.contract()
        _gym.expose(doc, "dues")["contract"]["schema"][5]["placeholders"] = {"values": ["-1"]}
        con.execute("UPDATE dues SET amount = -1, total = -1 WHERE dues_id = 105")
        out = _by(_world.distort(con, _plan(doc))["dues"])
        assert out[105][5] == Decimal("-1.00")
        assert out[100][5] != Decimal("30.00")

    def test_a_timestamp_window_open_end_written_as_a_date_stays(self, con):
        doc = _world.contract()
        club = _gym.expose(doc, "club")
        club["semantics"] = {
            "entities": [{"name": "club", "type": "natural", "expr": "club_id"}],
            "dimensions": [
                {
                    "name": "begins",
                    "type": "time",
                    "expr": "opened_on",
                    "typeParams": {"validityParams": {"isStart": True}},
                },
                {
                    "name": "ends",
                    "type": "time",
                    "expr": "closed_at",
                    "typeParams": {"validityParams": {"isEnd": True, "openEnd": "9999-12-31"}},
                },
            ],
        }
        club["contract"]["schema"].append({"name": "closed_at", "type": "TIMESTAMP"})
        club["policy"]["privacy"].setdefault("masking", []).append(
            {"column": "closed_at", "strategy": "shift"}
        )
        con.execute("ALTER TABLE club ADD COLUMN closed_at TIMESTAMP")
        con.execute("UPDATE club SET closed_at = TIMESTAMP '9999-12-31 00:00:00' WHERE club_id = 1")
        con.execute("UPDATE club SET closed_at = TIMESTAMP '2030-01-01 08:30:00' WHERE club_id = 2")
        out = _by(_world.distort(con, _plan(doc))["club"])
        assert out[1][4] == dt.datetime(9999, 12, 31)
        assert out[2][4] != dt.datetime(2030, 1, 1, 8, 30)


def test_the_landing_refusal_for_two_levels_names_the_column_and_no_level():
    from fluid_build.build_runners import _masking

    doc = _world.contract()
    _gym.expose(doc, "account")["contract"]["schema"][3]["type"] = "enum('basic','plus')"
    with pytest.raises(_masking.MaskingPolicyError) as err:
        _masking._distortion_plan(doc, "account", {"FLUID_DISTORTION_SECRET": "x" * 32})
    text = str(err.value)
    assert "plan_tier" in text and "basic" not in text and "plus" not in text
