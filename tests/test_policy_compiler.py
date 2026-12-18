# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Tests for fluid_build/policy/compiler.py — access-policy → IAM bindings."""

import pytest

from fluid_build.policy.compiler import (
    SAFE_BQ_PERMS,
    SAFE_GLUE_PERMS,
    SAFE_S3_PERMS,
    SAFE_SNOWFLAKE_PERMS,
    SnowflakePermissionError,
    _compile_aws_bindings,
    _compile_gcp_bindings,
    _compile_snowflake_bindings,
    compile_policy,
    snowflake_table_privileges,
)


def _contract(platform, fmt, location, grants=None):
    """Build a minimal contract with one expose and one grant."""
    return {
        "accessPolicy": {
            "grants": grants or [{"principal": "user@example.com", "permissions": ["read"]}],
        },
        "exposes": [
            {"binding": {"platform": platform, "format": fmt, "location": location}},
        ],
    }


class TestCompilePolicy:
    def test_no_grants(self):
        bindings, warnings = compile_policy({"accessPolicy": {}})
        assert bindings == []
        assert any("No grants" in w for w in warnings)

    def test_no_access_policy(self):
        bindings, warnings = compile_policy({})
        assert bindings == []

    def test_missing_principal(self):
        contract = {
            "accessPolicy": {"grants": [{"permissions": ["read"]}]},
            "exposes": [
                {
                    "binding": {
                        "platform": "gcp",
                        "format": "bigquery_table",
                        "location": {"dataset": "ds"},
                    }
                }
            ],
        }
        bindings, warnings = compile_policy(contract)
        assert any("missing principal" in w for w in warnings)

    def test_gcp_bigquery(self):
        c = _contract("gcp", "bigquery_table", {"dataset": "my_ds", "project": "proj1"})
        bindings, warnings = compile_policy(c)
        assert len(bindings) == 1
        b = bindings[0]
        assert b["provider"] == "gcp"
        assert b["resource_type"] == "bigquery.dataset"
        assert b["dataset"] == "my_ds"
        assert b["project"] == "proj1"
        assert b["roles"] == SAFE_BQ_PERMS["readData"]

    def test_gcp_bigquery_write(self):
        c = _contract(
            "gcp",
            "bigquery_table",
            {"dataset": "ds", "project": "p"},
            grants=[{"principal": "sa@gcp", "permissions": ["write"]}],
        )
        bindings, _ = compile_policy(c)
        assert bindings[0]["roles"] == SAFE_BQ_PERMS["manage"]

    def test_gcp_gcs(self):
        c = _contract("gcp", "gcs_parquet_files", {"bucket": "my-bucket"})
        bindings, _ = compile_policy(c)
        assert len(bindings) == 1
        assert bindings[0]["resource_type"] == "gcs.bucket"
        assert bindings[0]["bucket"] == "my-bucket"

    def test_aws_s3(self):
        c = _contract("aws", "s3_file", {"bucket": "s3-bkt", "region": "us-east-1"})
        bindings, _ = compile_policy(c)
        assert len(bindings) == 1
        assert bindings[0]["provider"] == "aws"
        assert bindings[0]["resource_type"] == "s3.bucket"
        assert bindings[0]["actions"] == SAFE_S3_PERMS["readData"]

    def test_aws_glue(self):
        c = _contract(
            "aws",
            "iceberg",
            {"bucket": "bkt", "database": "mydb", "table": "tbl", "region": "eu-west-1"},
        )
        bindings, _ = compile_policy(c)
        # Should produce both S3 and Glue bindings
        assert len(bindings) == 2
        types = {b["resource_type"] for b in bindings}
        assert "s3.bucket" in types
        assert "glue.table" in types

    def test_aws_write_permissions(self):
        c = _contract(
            "aws",
            "s3_file",
            {"bucket": "bkt"},
            grants=[{"principal": "role/x", "permissions": ["insert"]}],
        )
        bindings, _ = compile_policy(c)
        assert bindings[0]["actions"] == SAFE_S3_PERMS["manage"]

    def test_snowflake(self):
        c = _contract(
            "snowflake", "snowflake_table", {"database": "DB", "schema": "SCH", "table": "T"}
        )
        bindings, _ = compile_policy(c)
        assert len(bindings) == 1
        b = bindings[0]
        assert b["provider"] == "snowflake"
        assert b["resource_type"] == "snowflake.table"
        assert b["resource_id"] == "DB.SCH.T"
        assert b["grants"] == SAFE_SNOWFLAKE_PERMS["readData"]

    def test_snowflake_schema_only(self):
        c = _contract("snowflake", "snowflake_table", {"database": "DB", "schema": "SCH"})
        bindings, _ = compile_policy(c)
        assert bindings[0]["resource_type"] == "snowflake.schema"
        assert bindings[0]["resource_id"] == "DB.SCH"

    def test_unsupported_platform(self):
        c = _contract("azure", "blob", {"container": "x"})
        bindings, warnings = compile_policy(c)
        assert bindings == []
        assert any("Unsupported" in w for w in warnings)

    def test_multiple_grants(self):
        contract = {
            "accessPolicy": {
                "grants": [
                    {"principal": "a@b.com", "permissions": ["read"]},
                    {"principal": "c@d.com", "permissions": ["write"]},
                ],
            },
            "exposes": [
                {
                    "binding": {
                        "platform": "gcp",
                        "format": "bigquery_table",
                        "location": {"dataset": "ds"},
                    }
                },
            ],
        }
        bindings, _ = compile_policy(contract)
        assert len(bindings) == 2
        principals = {b["principal"] for b in bindings}
        assert principals == {"a@b.com", "c@d.com"}

    def test_no_bindings_warning(self):
        contract = {
            "accessPolicy": {"grants": [{"principal": "x@y.com", "permissions": ["read"]}]},
            "exposes": [{"binding": {"platform": "unknown", "format": "unknown", "location": {}}}],
        }
        _, warnings = compile_policy(contract)
        assert any("No IAM bindings" in w for w in warnings)


class TestIcebergCatalogRouting:
    """An Iceberg expose is granted where its catalog lives.

    Every ``iceberg`` expose used to route to the AWS compiler on any
    platform, so a Lakekeeper table, a Snowflake-managed table and a
    ``platform: local`` table each got a ``glue.table`` grant on a Glue table
    that does not exist (and ``policy-apply`` took ``provider: aws`` from it).
    """

    _LOC = {"bucket": "bkt", "database": "mydb", "table": "tbl", "region": "eu-west-1"}

    @staticmethod
    def _types(bindings):
        return sorted(b["resource_type"] for b in bindings)

    @staticmethod
    def _catalog_warnings(warnings):
        return [w for w in warnings if "cataloged in" in w]

    @pytest.mark.parametrize("catalog", [None, "glue", "GLUE"])
    def test_glue_catalog_keeps_s3_and_glue_grants(self, catalog):
        loc = dict(self._LOC, **({"catalog": catalog} if catalog else {}))
        bindings, warnings = compile_policy(_contract("aws", "iceberg", loc))
        assert self._types(bindings) == ["glue.table", "s3.bucket"]
        assert self._catalog_warnings(warnings) == []

    @pytest.mark.parametrize("catalog", ["iceberg_rest", "polaris", "unity"])
    def test_rest_catalog_on_aws_gets_no_glue_grant(self, catalog):
        loc = dict(self._LOC, catalog=catalog)
        bindings, warnings = compile_policy(_contract("aws", "iceberg", loc))
        # The bucket is still the table's storage; the Glue table does not exist.
        assert self._types(bindings) == ["s3.bucket"]
        (warning,) = self._catalog_warnings(warnings)
        assert "user@example.com" in warning and "['read']" in warning
        assert "not AWS Glue" in warning

    def test_rest_catalog_warning_names_the_canonical_kind(self):
        loc = dict(self._LOC, catalog="LakeKeeper")
        _, warnings = compile_policy(_contract("aws", "iceberg", loc))
        assert "'lakekeeper'" in self._catalog_warnings(warnings)[0]

    def test_rest_catalog_without_bucket_compiles_nothing_and_says_so(self):
        loc = {"database": "mydb", "table": "tbl", "catalog": "lakekeeper"}
        bindings, warnings = compile_policy(_contract("aws", "iceberg", loc))
        assert bindings == []
        assert len(self._catalog_warnings(warnings)) == 1
        assert any("No IAM bindings" in w for w in warnings)

    def test_snowflake_managed_iceberg_gets_snowflake_rbac(self):
        loc = {"database": "DB", "schema": "SCH", "table": "T"}
        bindings, warnings = compile_policy(_contract("snowflake", "iceberg", loc))
        assert self._types(bindings) == ["snowflake.table"]
        assert bindings[0]["grants"] == SAFE_SNOWFLAKE_PERMS["readData"]
        # Snowflake IS the catalog: its grant is the whole enforcement.
        assert self._catalog_warnings(warnings) == []

    def test_external_catalog_on_snowflake_warns_grant_covers_snowflake_only(self):
        loc = {"database": "DB", "schema": "SCH", "table": "T", "catalog": "polaris"}
        bindings, warnings = compile_policy(_contract("snowflake", "iceberg", loc))
        assert self._types(bindings) == ["snowflake.table"]
        (warning,) = self._catalog_warnings(warnings)
        assert "Snowflake readers only" in warning

    @pytest.mark.parametrize("platform", ["local", "azure"])
    def test_non_aws_platform_gets_no_aws_grant(self, platform):
        bindings, warnings = compile_policy(_contract(platform, "iceberg", dict(self._LOC)))
        assert [b for b in bindings if b["provider"] == "aws"] == []
        assert len(self._catalog_warnings(warnings)) == 1

    def test_one_warning_per_grant_and_expose(self):
        grants = [
            {"principal": "a@b.com", "permissions": ["read"]},
            {"principal": "c@d.com", "permissions": ["write"]},
        ]
        loc = dict(self._LOC, catalog="polaris")
        _, warnings = compile_policy(_contract("aws", "iceberg", loc, grants=grants))
        catalog_warnings = self._catalog_warnings(warnings)
        assert len(catalog_warnings) == 2
        assert "a@b.com" in catalog_warnings[0] and "c@d.com" in catalog_warnings[1]

    def test_non_iceberg_format_ignores_the_catalog_key(self):
        loc = dict(self._LOC, catalog="lakekeeper")
        bindings, warnings = compile_policy(_contract("aws", "parquet", loc))
        assert self._types(bindings) == ["glue.table", "s3.bucket"]
        assert self._catalog_warnings(warnings) == []


class TestSnowflakeIcebergGrants:
    """A Snowflake Iceberg table is granted in Snowflake, plus in Glue when Glue is its
    catalog; a grant that compiles to nothing there says so, naming the expose."""

    _LOC = TestIcebergCatalogRouting._LOC
    _types = staticmethod(TestIcebergCatalogRouting._types)

    @pytest.mark.parametrize(
        "extra, glue_id, types",
        [
            (
                {"glue_database": "lake_sales"},
                "lake_sales.ORDERS",
                ["glue.table", "snowflake.table"],
            ),
            # The bucket, when the binding names it, is the table's storage.
            ({"bucket": "bkt"}, "ANALYTICS.ORDERS", ["glue.table", "s3.bucket", "snowflake.table"]),
        ],
        ids=["glue-database", "database-and-bucket"],
    )
    def test_snowflake_iceberg_in_glue_gets_snowflake_rbac_and_a_glue_grant(
        self, extra, glue_id, types
    ):
        """Snowflake readers are granted in Snowflake; every other engine reads the table
        through Glue, whose database is ``glue_database``, else ``database``, as the dbt
        catalogs config names it. The table used to get one AWS grant on a Glue table named
        after the Snowflake database, and no Snowflake grant."""
        loc = {"database": "ANALYTICS", "schema": "PUB", "table": "ORDERS", "catalog": "glue"}
        loc.update(extra, region="AWS_EU_CENTRAL_1")
        bindings, warnings = compile_policy(_contract("snowflake", "iceberg", loc))
        assert self._types(bindings) == types
        by_type = {b["resource_type"]: b for b in bindings}
        assert by_type["snowflake.table"]["resource_id"] == "ANALYTICS.PUB.ORDERS"
        assert by_type["snowflake.table"]["grants"] == ["SELECT"]
        glue = by_type["glue.table"]
        assert (glue["resource_id"], glue["table"]) == (glue_id, "ORDERS")
        assert glue["actions"] == SAFE_GLUE_PERMS["readData"]
        # The Snowflake account's region says nothing about where the Glue catalog is.
        assert glue["region"] is None
        assert warnings == []

    @pytest.mark.parametrize(
        "loc",
        [
            {"schema": "SCH", "table": "T"},
            {"schema": "SCH", "table": "T", "catalog": "snowflake"},
            {"schema": "SCH", "table": "T", "catalog": "polaris"},
            {"schema": "SCH", "table": "T", "catalog": "glue", "glue_database": "shelf_db"},
        ],
        ids=["default-catalog", "snowflake-managed", "external", "glue"],
    )
    def test_a_snowflake_iceberg_grant_without_a_database_says_none_was_compiled(self, loc):
        """A sibling expose's binding used to hide it: the global "No IAM bindings"
        warning only fires when the whole file is empty."""
        contract = _contract("snowflake", "iceberg", loc)
        contract["exposes"][0]["exposeId"] = "shelf"
        contract["exposes"].append(
            {
                "exposeId": "raw",
                "binding": {
                    "platform": "aws",
                    "format": "s3_file",
                    "location": {"bucket": "raw-bkt"},
                },
            }
        )
        bindings, warnings = compile_policy(contract)
        assert "snowflake.table" not in self._types(bindings)
        (warning,) = [w for w in warnings if "'shelf'" in w]
        assert "names no binding.location.database" in warning
        assert "no Snowflake grant was compiled for user@example.com (SELECT)" in warning

    @pytest.mark.parametrize("platform, types", [("aws", []), ("local", [])])
    def test_a_snowflake_managed_table_on_another_platform_gets_no_snowflake_grant(
        self, platform, types
    ):
        """Its location is not a Snowflake table's, so no Snowflake grant is compiled from
        it, and it says so. Nor a grant on its bucket: that would reach the files around
        Snowflake's own access control, row access and masking."""
        loc = dict(self._LOC, catalog="snowflake")
        bindings, warnings = compile_policy(_contract(platform, "iceberg", loc))
        assert self._types(bindings) == types
        (warning,) = [w for w in warnings if "managed by Snowflake" in w]
        assert f"bound to platform '{platform}'" in warning
        assert "no Snowflake grant was compiled for user@example.com ['read']" in warning


class TestGcpBindingsInternal:
    def test_bigquery_no_dataset(self):
        bindings = []
        _compile_gcp_bindings(bindings, "bigquery_table", {}, "user@a.com", ["read"])
        assert bindings == []  # no dataset → no binding

    def test_gcs_no_bucket(self):
        bindings = []
        _compile_gcp_bindings(bindings, "gcs_file", {}, "user@a.com", ["read"])
        assert bindings == []


class TestAwsBindingsInternal:
    def test_no_bucket(self):
        bindings = []
        _compile_aws_bindings(bindings, "s3_file", {}, "user@a.com", ["read"])
        assert bindings == []

    def test_database_alias(self):
        bindings = []
        _compile_aws_bindings(bindings, "iceberg", {"dataset": "myds"}, "user@a.com", ["read"])
        # dataset should alias to database
        glue = [b for b in bindings if b["resource_type"] == "glue.table"]
        assert len(glue) == 1
        assert glue[0]["database"] == "myds"

    def test_glue_false_emits_only_the_s3_statement(self):
        bindings = []
        loc = {"bucket": "bkt", "database": "db", "table": "t"}
        _compile_aws_bindings(bindings, "iceberg", loc, "user@a.com", ["read"], glue=False)
        assert [b["resource_type"] for b in bindings] == ["s3.bucket"]


@pytest.mark.parametrize("permissions", [None, 5, [["write"]], [{"verb": "write"}]])
@pytest.mark.parametrize(
    "platform, fmt, location",
    [
        ("snowflake", "snowflake_table", {"database": "DB", "schema": "S", "table": "T"}),
        ("snowflake", "iceberg", {"schema": "S", "table": "T"}),
        ("local", "iceberg", {"path": "shelves/t", "catalog": "snowflake"}),
    ],
    ids=["snowflake-table", "iceberg-without-database", "snowflake-managed-elsewhere"],
)
def test_schema_invalid_permissions_compile_to_a_read_or_a_warning(
    permissions, platform, fmt, location
):
    """The schema refuses such permissions; an expose bound to Snowflake refuses them too, by
    name, with a database or without one, and a table Snowflake manages elsewhere compiles
    nothing."""
    grant = {"principal": "role:LIBRARIAN", "permissions": permissions}
    if platform == "snowflake":
        with pytest.raises(SnowflakePermissionError):
            compile_policy(_contract(platform, fmt, location, [grant]))
        return
    bindings, _ = compile_policy(_contract(platform, fmt, location, [grant]))
    assert [b["grants"] for b in bindings] == []


class TestSnowflakeBindingsInternal:
    def test_no_database(self):
        bindings = []
        _compile_snowflake_bindings(bindings, "snowflake_table", {}, "user@a.com", ["read"])
        assert bindings == []

    def test_write_grants(self):
        bindings = []
        _compile_snowflake_bindings(
            bindings, "snowflake_table", {"database": "DB"}, "role:LIBRARIAN", ["write"]
        )
        assert bindings[0]["grants"] == SAFE_SNOWFLAKE_PERMS["manage"]


class TestSnowflakePrivileges:
    """A Snowflake grant carries exactly the data privileges its verbs need.

    Any of insert, update, delete or write used to compile to INSERT, UPDATE, DELETE
    and SELECT, so a grant that asks to read, insert and update could also delete.
    SELECT comes with read, update and delete: Snowflake refuses an UPDATE or a DELETE
    by a role without it, and runs an INSERT without it.
    """

    @pytest.mark.parametrize(
        "permissions, privileges",
        [
            (["read"], ["SELECT"]),
            (["read", "select", "insert", "update"], ["INSERT", "UPDATE", "SELECT"]),
            (["insert"], ["INSERT"]),
            (["update"], ["UPDATE", "SELECT"]),
            (["delete"], ["DELETE", "SELECT"]),
            (["write"], ["INSERT", "UPDATE", "DELETE", "SELECT"]),
            (["update", "insert", "write", "delete"], ["INSERT", "UPDATE", "DELETE", "SELECT"]),
        ],
        ids=[
            "read",
            "read-insert-update",
            "insert",
            "update",
            "delete",
            "write",
            "every-write-verb",
        ],
    )
    def test_a_grant_carries_the_privileges_its_verbs_name(self, permissions, privileges):
        grant = {"principal": "role:LIBRARIAN"}
        if permissions is not None:
            grant["permissions"] = permissions
            assert snowflake_table_privileges(permissions) == privileges
        loc = {"database": "DB", "schema": "SCH", "table": "T"}
        bindings, _ = compile_policy(_contract("snowflake", "snowflake_table", loc, [grant]))
        assert [b["grants"] for b in bindings] == [privileges]

    @pytest.mark.parametrize(
        "permissions",
        [["query", "admin"], ["manage"], ["create"], [], None],
        ids=["admin", "manage", "create", "empty", "absent"],
    )
    def test_verbs_with_no_table_privilege_are_refused(self, permissions):
        grant = {"principal": "role:LIBRARIAN"}
        if permissions is not None:
            grant["permissions"] = permissions
        loc = {"database": "DB", "schema": "SCH", "table": "T"}
        with pytest.raises(SnowflakePermissionError):
            compile_policy(_contract("snowflake", "snowflake_table", loc, [grant]))


_SCOPED_TO_A = "$.exposes[?(@.exposeId=='a')]"


def _table_expose(expose_id):
    return {
        "exposeId": expose_id,
        "binding": {
            "platform": "snowflake",
            "format": "snowflake_table",
            "location": {"database": "db", "schema": "s", "table": expose_id},
        },
    }


def _topic_expose(expose_id):
    return {
        "exposeId": expose_id,
        "binding": {"platform": "kafka", "format": "kafka_topic", "location": {"topic": "orders"}},
    }


def _lakekeeper_expose(expose_id):
    """A Lakekeeper table on AWS: its bucket gets an S3 grant from the IAM compiler and
    its table a Lakekeeper grant from ``policy/lakekeeper.py``."""
    return {
        "exposeId": expose_id,
        "binding": {
            "platform": "aws",
            "format": "iceberg",
            "location": {
                "catalog": "lakekeeper",
                "uri": "https://lakekeeper.example.com/catalog",
                "warehouse": "wh",
                "database": "curated",
                "table": expose_id,
                "bucket": f"bkt-{expose_id}",
            },
        },
    }


def _grant(principal="group:x@example.com", **extra):
    return {"principal": principal, "permissions": ["read"], **extra}


def _two_tables(*grants, exposes=None):
    """Exposes ``a`` (table ``db.s.a``) and ``b`` (``db.s.b``), unless ``exposes`` is given."""
    return {
        "accessPolicy": {"grants": list(grants)},
        "exposes": exposes or [_table_expose("a"), _table_expose("b")],
    }


def _granted(bindings):
    return [(b["principal"], b["resource_id"]) for b in bindings]


class TestGrantScope:
    """A grant compiles onto the exposes its ``resources`` name, read by
    ``providers._access_grants.read_grant_scope``.

    Every grant used to compile onto every expose, so a grant scoped to one
    table reached ``bindings.json``, and so ``policy-apply``, on all of them.
    """

    @pytest.mark.parametrize(
        "resources", [[_SCOPED_TO_A], _SCOPED_TO_A], ids=["list", "string-is-one-resource"]
    )
    def test_a_scoped_grant_binds_only_the_expose_it_names(self, resources):
        bindings, warnings = compile_policy(_two_tables(_grant(resources=resources)))
        assert _granted(bindings) == [("group:x@example.com", "db.s.a")]
        assert warnings == []

    @pytest.mark.parametrize(
        "every",
        [None, ["$.exposes[*]"], ["$.exposes"], "$.exposes[*]", [_SCOPED_TO_A, "$.exposes"]],
        ids=["no-resources", "star", "bare", "string", "one-and-every"],
    )
    def test_a_grant_for_every_expose_binds_each_one_beside_a_scoped_grant(self, every):
        wide = _grant("group:wide@example.com", **({} if every is None else {"resources": every}))
        narrow = _grant("group:narrow@example.com", resources=["$.exposes[?(@.exposeId=='b')]"])
        bindings, warnings = compile_policy(_two_tables(wide, narrow))
        assert _granted(bindings) == [
            ("group:wide@example.com", "db.s.a"),
            ("group:wide@example.com", "db.s.b"),
            ("group:narrow@example.com", "db.s.b"),
        ]
        assert warnings == []

    @pytest.mark.parametrize(
        "resources, named",
        [
            # The schema's own example of a resources entry: no emitter can evaluate it.
            (["$.exposes[?(@.kind=='table')]"], ["$.exposes[?(@.kind=='table')]"]),
            (["$.exposes[0]"], ["$.exposes[0]"]),
            ([""], [""]),
            ([_SCOPED_TO_A, "$.exposes[0]"], ["$.exposes[0]"]),
            ({"exposeId": "a"}, ["{'exposeId': 'a'}"]),
            ([_SCOPED_TO_A, 5], [repr([_SCOPED_TO_A, 5])]),
            (5, ["5"]),
            # An emptied scope, not a request for every expose (omitting resources is).
            ([], "an empty resources list, which names no expose"),
        ],
        ids=[
            "kind-filter",
            "index",
            "blank",
            "mixed",
            "mapping",
            "non-string-item",
            "number",
            "empty-list",
        ],
    )
    def test_an_unevaluable_scope_binds_nothing_and_names_the_resource(self, resources, named):
        bindings, warnings = compile_policy(_two_tables(_grant(resources=resources)))
        assert bindings == []
        (warning,) = [w for w in warnings if "group:x@example.com" in w]
        assert str(named) in warning
        assert "no binding was compiled" in warning

    def test_an_unevaluable_scope_leaves_the_other_grants_bound(self):
        unclear = _grant("group:unclear@example.com", resources=["$.exposes[0]"])
        bindings, warnings = compile_policy(_two_tables(unclear, _grant(resources=[_SCOPED_TO_A])))
        assert _granted(bindings) == [("group:x@example.com", "db.s.a")]
        assert [w for w in warnings if "group:unclear@example.com" in w]

    def test_an_exposeid_no_expose_has_binds_nothing_there_and_says_so(self):
        grant = _grant(resources=["$.exposes[?(@.exposeId=='c')]", _SCOPED_TO_A])
        bindings, warnings = compile_policy(_two_tables(grant))
        assert _granted(bindings) == [("group:x@example.com", "db.s.a")]
        (warning,) = warnings
        assert "group:x@example.com" in warning and "'c'" in warning

    def test_a_grant_scoped_away_from_a_kafka_topic_says_nothing_about_it(self):
        exposes = [_table_expose("a"), _topic_expose("t")]
        bindings, warnings = compile_policy(
            _two_tables(_grant(resources=[_SCOPED_TO_A]), exposes=exposes)
        )
        assert _granted(bindings) == [("group:x@example.com", "db.s.a")]
        assert warnings == []

    def test_a_grant_covering_a_kafka_topic_still_reports_it_unenforced(self):
        exposes = [_table_expose("a"), _topic_expose("t")]
        grant = _grant(resources=["$.exposes[?(@.exposeId=='t')]"])
        bindings, warnings = compile_policy(_two_tables(grant, exposes=exposes))
        assert bindings == []
        assert [w for w in warnings if "kafka/kafka_topic" in w and "'t'" in w]

    @pytest.mark.parametrize(
        "resources",
        [["$.exposes[?(@.exposeId=='b')]"], "$.exposes[?(@.exposeId=='b')]"],
        ids=["list", "string"],
    )
    def test_a_lakekeeper_table_follows_the_scope_in_both_compilers(self, resources):
        """The S3 grant on the table's bucket (this compiler) and the Lakekeeper grant
        on the table (``policy/lakekeeper.py``) reach the same exposes."""
        exposes = [_lakekeeper_expose("a"), _lakekeeper_expose("b")]
        grant = _grant(resources=resources)
        bindings, _ = compile_policy(_two_tables(grant, exposes=exposes))
        assert sorted((b["provider"], b["resource_id"]) for b in bindings) == [
            ("aws", "bkt-b"),
            ("lakekeeper", "wh/curated.b"),
        ]

    @pytest.mark.parametrize(
        "resources", [["$.exposes[0]"], "", {}, False], ids=["index", "blank", "mapping", "false"]
    )
    def test_an_unevaluable_scope_grants_a_lakekeeper_table_in_neither_compiler(self, resources):
        exposes = [_lakekeeper_expose("a")]
        grant = _grant(resources=resources)
        bindings, warnings = compile_policy(_two_tables(grant, exposes=exposes))
        assert bindings == []
        named = [w for w in warnings if "group:x@example.com" in w]
        assert len(named) == 2  # this compiler's, and Lakekeeper's own
        assert sum(w.startswith("Lakekeeper:") for w in named) == 1
