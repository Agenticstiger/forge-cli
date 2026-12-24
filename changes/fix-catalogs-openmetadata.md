### Fixed

- **`fluid publish --target openmetadata` sends a table OpenMetadata accepts.** Every request was
  refused: it named no database schema and carried a field the API does not have. The table is the
  one the binding names, with column types and tags in OpenMetadata's words. A table that is there
  already is only added to: what its ingestion and its stewards wrote stays, a data contract of
  theirs included, and the publish names where that differs from the contract. Custom properties
  and tags the server does not have are left out and named, and so is an expose that is a topic
  or has no columns. The requests are checked against
  OpenMetadata's published schema (2.1.2), not against a live server.
- A table another data product published is refused, with both names, once the custom property
  `fluid_product_id` is defined for tables. Without it the publish says that it cannot tell. In
  the same way `fluid_data_contract` marks the data contract forge registered: without that mark
  a data contract that is there is kept, and the publish says so.

### Upgrade notes

- `fluid publish --target openmetadata` needs `FLUID_CATALOG_OPENMETADATA_DATABASE_SCHEMA` (or
  `catalogs.openmetadata.database_schema`): the fully qualified name of the database schema,
  `service.database.schema`. Without all three names a publish and a `--dry-run` fail and send
  nothing, and so they do for an expose whose binding names another schema or database. Like the
  server's address, a project's `.env` file cannot set it.
- Define the custom properties the publish names under Settings > Custom Properties > Tables, all
  of type string, to see the layer, the contract and the other FLUID fields on a table.
