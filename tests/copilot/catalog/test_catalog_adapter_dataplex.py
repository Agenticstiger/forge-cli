# Copyright 2025 Agentics Transformation Limited
# SPDX-License-Identifier: Apache-2.0

"""Coverage for :class:`DataplexCatalogAdapter` (V1.5 Sprint B).

The Dataplex adapter reads three Google services from two packages: the catalog and the
business glossary (``dataplex_v1``) and lineage (``datacatalog_lineage_v1``). The stub modules
hold only names the released SDKs export, and the clients take only the arguments the real ones
take: a stub that accepts anything kept this adapter green while it could not start.
"""

from __future__ import annotations

import inspect
import sys
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

from fluid_build.copilot.catalog.base import (
    CatalogConfigError,
    CatalogPermissionError,
)
from fluid_build.copilot.catalog.credentials import (
    CredentialResolver,
    DataplexCredentials,
)
from fluid_build.copilot.catalog.models import CatalogScope


class _Catalog:
    """``CatalogServiceClient`` with the signatures of google-cloud-dataplex."""

    def __init__(self, entries: Any = (), error: Any = None) -> None:
        self.entries = {entry.name: entry for entry in entries}
        self.error = error
        self.calls: list = []

    def list_entries(self, request=None, *, parent=None, retry=None, timeout=None, metadata=()):
        self.calls.append(parent)
        if self.error:
            raise self.error
        return iter(self.entries.values())

    def get_entry(self, request=None, *, name=None, retry=None, timeout=None, metadata=()):
        self.calls.append(request)
        return self.entries[request["name"]]


class _Glossary:
    def __init__(self, terms: Any = None) -> None:
        self.terms = terms or {}

    def list_glossaries(self, request=None, *, parent=None, retry=None, timeout=None, metadata=()):
        return [SimpleNamespace(name=name) for name in self.terms]

    def list_glossary_terms(
        self, request=None, *, parent=None, retry=None, timeout=None, metadata=()
    ):
        return self.terms[parent]


class _Lineage:
    def __init__(self, links: Any = (), error: Any = None) -> None:
        self.links, self.error = links, error

    def search_links(self, request=None, *, retry=None, timeout=None, metadata=()):
        if self.error:
            raise self.error
        end = "target" if "target" in request else "source"
        wanted = request[end]["fully_qualified_name"]
        return [link for link in self.links if getattr(link, end).fully_qualified_name == wanted]


#: What the adapter uses of each SDK module: the client class and its methods.
SDK_SURFACE = {
    "google.cloud.dataplex_v1": {
        "CatalogServiceClient": _Catalog,
        "BusinessGlossaryServiceClient": _Glossary,
    },
    "google.cloud.datacatalog_lineage_v1": {"LineageClient": _Lineage},
}


@pytest.fixture
def sdk(monkeypatch):
    """Install stub modules; ``sdk(catalog=..., glossary=..., lineage=...)`` sets the clients."""

    def install(catalog=None, glossary=None, lineage=None):
        clients = {
            "CatalogServiceClient": catalog or _Catalog(),
            "BusinessGlossaryServiceClient": glossary or _Glossary(),
            "LineageClient": lineage or _Lineage(),
        }
        for name in ("google", "google.cloud"):
            package = ModuleType(name)
            package.__path__ = []
            monkeypatch.setitem(sys.modules, name, package)
        for name, classes in SDK_SURFACE.items():
            module = ModuleType(name)
            for class_name in classes:
                setattr(module, class_name, lambda _client=clients[class_name], **_kw: _client)
            monkeypatch.setitem(sys.modules, name, module)

    return install


ENTRY = "projects/my-proj/locations/EU/entryGroups/@bigquery/entries/"


def _entry(table: str, *, schema: str = "analytics", kind: str = "bigquery-table", fields=()):
    aspects = {}
    if fields:
        # The key holds the number of Google's own project.
        aspects["655216118709.global.schema"] = SimpleNamespace(data={"fields": list(fields)})
    return SimpleNamespace(
        name=f"{ENTRY}{schema}.{table}",
        fully_qualified_name=f"bigquery:my-proj.{schema}.{table}",
        entry_type=f"projects/655216118709/locations/global/entryTypes/{kind}",
        entry_source=SimpleNamespace(description=f"about {table}"),
        aspects=aspects,
    )


def _make_adapter() -> Any:
    from fluid_build.copilot.catalog.dataplex import DataplexCatalogAdapter

    return DataplexCatalogAdapter(
        credentials=DataplexCredentials(project="my-proj", location="EU", auth_method="adc")
    )


class TestFromResolver:
    def test_inline_credentials_construct_adapter(self):
        from fluid_build.copilot.catalog.dataplex import DataplexCatalogAdapter

        resolver = CredentialResolver(sources_config_path="/tmp/none.yaml")
        adapter = DataplexCatalogAdapter.from_resolver(
            resolver,
            inline_credentials={
                "project": "p",
                "location": "EU",
                "auth_method": "adc",
            },
        )
        assert adapter.name == "dataplex"


class TestLazyImport:
    def test_module_loads_without_sdk(self):
        from fluid_build.copilot.catalog import dataplex as adapter_mod

        assert adapter_mod.DataplexCatalogAdapter is not None

    def test_method_call_without_sdk_raises_typed_config_error(self, monkeypatch):
        # Build the adapter BEFORE installing the import-blocker so the
        # fluid-side module imports cleanly. The blocker only triggers
        # when ``adapter._client()`` lazy-imports the Google SDK.
        adapter = _make_adapter()

        monkeypatch.setitem(sys.modules, "google.cloud.dataplex_v1", None)
        with pytest.raises(CatalogConfigError) as exc_info:
            adapter._client("catalog")
        assert "google-cloud-dataplex" in exc_info.value.message
        joined = " ".join(exc_info.value.suggestions or [])
        assert "[gcp]" in joined


class TestAuditContext:
    def test_only_non_sensitive_fields(self):
        from fluid_build.copilot.catalog.dataplex import DataplexCatalogAdapter

        adapter = DataplexCatalogAdapter(
            credentials=DataplexCredentials(
                project="my-proj",
                location="EU",
                auth_method="service_account_json",
                service_account_path="/etc/sa.json",
            )
        )
        ctx = adapter.audit_context()
        assert ctx["catalog_name"] == "dataplex"
        assert ctx["project"] == "my-proj"
        assert ctx["location"] == "EU"
        assert ctx["auth_method"] == "service_account_json"


class TestClients:
    def test_tables_need_neither_lineage_nor_glossary(self, sdk, monkeypatch):
        sdk(catalog=_Catalog([_entry("orders")]))
        monkeypatch.setitem(sys.modules, "google.cloud.datacatalog_lineage_v1", None)
        del sys.modules["google.cloud.dataplex_v1"].BusinessGlossaryServiceClient

        assert [t.name for t in _make_adapter().list_tables(CatalogScope())] == ["orders"]

    def test_a_client_is_made_once(self, sdk):
        sdk()
        adapter = _make_adapter()

        assert adapter._client("catalog") is adapter._client("catalog")

    def test_a_missing_lineage_package_is_named_by_the_lineage_call(self, sdk, monkeypatch):
        sdk()
        monkeypatch.setitem(sys.modules, "google.cloud.datacatalog_lineage_v1", None)

        with pytest.raises(CatalogConfigError) as refused:
            _make_adapter().get_lineage("bigquery:my-proj.analytics.orders")
        assert "google-cloud-datacatalog-lineage" in refused.value.message

    def test_a_class_the_sdk_lacks_is_named_and_is_no_sign_in_problem(self, sdk):
        sdk()
        del sys.modules["google.cloud.dataplex_v1"].BusinessGlossaryServiceClient

        with pytest.raises(CatalogConfigError) as refused:
            _make_adapter().list_glossary_terms(CatalogScope())
        assert "BusinessGlossaryServiceClient" in refused.value.message
        assert "gcloud" not in " ".join(refused.value.suggestions)

    @pytest.mark.parametrize("module", sorted(SDK_SURFACE))
    def test_the_stubs_match_the_installed_sdk(self, module):
        """Runs where the SDK is installed: every class and every argument used is real."""
        real = pytest.importorskip(module)
        for class_name, stub in SDK_SURFACE[module].items():
            for method, function in vars(stub).items():
                if method.startswith("_"):
                    continue
                actual = inspect.signature(getattr(getattr(real, class_name), method)).parameters
                assert list(inspect.signature(function).parameters) == list(actual), method


class TestTables:
    def test_the_scope_picks_tables_and_views_of_its_schema(self, sdk):
        catalog = _Catalog(
            [
                _entry("orders"),
                _entry("orders_v", kind="bigquery-view"),
                _entry("analytics", kind="bigquery-dataset"),
                _entry("events", kind="cloud-bigtable-instance"),
                _entry("salaries", schema="hr"),
            ]
        )
        sdk(catalog=catalog)

        tables = _make_adapter().list_tables(CatalogScope(schema_name="analytics"))

        assert [t.name for t in tables] == ["orders", "orders_v"]
        assert {(t.database, t.schema_name) for t in tables} == {("my-proj", "analytics")}
        assert tables[0].fqn == f"{ENTRY}analytics.orders"
        assert tables[0].description == "about orders"
        assert catalog.calls == ["projects/my-proj/locations/EU/entryGroups/@bigquery"]

    def test_named_tables_and_another_entry_group(self, sdk):
        catalog = _Catalog([_entry("orders"), _entry("customers")])
        sdk(catalog=catalog)

        tables = _make_adapter().list_tables(CatalogScope(catalog="@custom", tables=["customers"]))

        assert [t.name for t in tables] == ["customers"]
        assert catalog.calls[0].endswith("/entryGroups/@custom")

    def test_a_table_has_the_columns_of_its_schema_aspect(self, sdk):
        fields = [
            {"name": "order_id", "dataType": "STRING", "mode": "REQUIRED", "description": "key"},
            {"name": "amount", "metadataType": "NUMBER", "mode": "NULLABLE"},
            {"name": "notes", "dataType": "STRING", "mode": "REPEATED"},
        ]
        catalog = _Catalog([_entry("orders", fields=fields)])
        sdk(catalog=catalog)

        table = _make_adapter().get_table(f"{ENTRY}analytics.orders")

        assert (table.name, table.schema_name, table.database) == ("orders", "analytics", "my-proj")
        assert [(c.name, c.data_type, c.nullable, c.description) for c in table.columns] == [
            ("order_id", "STRING", False, "key"),
            ("amount", "NUMBER", True, None),
            ("notes", "ARRAY<STRING>", True, None),
        ]
        assert catalog.calls == [{"name": f"{ENTRY}analytics.orders", "view": "ALL"}]

    def test_permission_denied_names_the_role(self, sdk):
        sdk(catalog=_Catalog(error=Exception("PERMISSION_DENIED: roles/dataplex.metadataReader")))

        with pytest.raises(CatalogPermissionError) as refused:
            _make_adapter().list_tables(CatalogScope())
        assert "roles/dataplex" in " ".join(refused.value.suggestions or [])


class TestLineageAndGlossary:
    @staticmethod
    def _link(source: str, target: str) -> SimpleNamespace:
        return SimpleNamespace(
            source=SimpleNamespace(fully_qualified_name=source),
            target=SimpleNamespace(fully_qualified_name=target),
        )

    def test_lineage_is_asked_by_the_fully_qualified_name(self, sdk):
        orders = "bigquery:my-proj.analytics.orders"
        links = [self._link("bigquery:raw.orders", orders), self._link(orders, "bigquery:mart.x")]
        sdk(catalog=_Catalog([_entry("orders")]), lineage=_Lineage(links))

        lineage = _make_adapter().get_lineage(f"{ENTRY}analytics.orders")

        assert [ref.fqn for ref in lineage.upstream] == ["bigquery:raw.orders"]
        assert [ref.fqn for ref in lineage.downstream] == ["bigquery:mart.x"]

    def test_lineage_is_empty_when_its_api_is_off(self, sdk):
        sdk(lineage=_Lineage(error=Exception("Lineage API not enabled")))

        lineage = _make_adapter().get_lineage("bigquery:my-proj.analytics.orders")

        assert (lineage.upstream, lineage.downstream) == ([], [])

    def test_the_terms_of_every_glossary_are_listed(self, sdk):
        term = SimpleNamespace(name="g/1/terms/churn", display_name="Churn", description="Left.")
        sdk(glossary=_Glossary({"g/1": [term], "g/2": []}))

        (found,) = _make_adapter().list_glossary_terms(CatalogScope())

        assert (found.term, found.definition) == ("Churn", "Left.")
