### Fixed

- **A Snowflake expose bound as `format: iceberg` is an Iceberg table.** It used to be a plain table
  end to end: the module created a `snowflake_table`, and the generated dbt model did not name its
  catalog, so dbt built a plain table too. Now:
  - an Iceberg table in Snowflake's own catalog is a `snowflake_iceberg_table` on the external volume
    the binding gives: the one the module creates from `location.warehouse` or `location.bucket`, the
    one named in `binding.icebergConfig.properties.external_volume`, or Snowflake's own storage when
    that name is `SNOWFLAKE_MANAGED`. What the build changes in its columns, base location, external
    volume and catalog stays as the build made it, and `fluid verify` reports a table that is not
    Iceberg, or that sits on another volume or catalog than the contract declares;
  - the table carries the expose's grants and tags; its grants name the `ICEBERG TABLE` object type,
    so a second apply changes nothing;
  - its columns take the types an Iceberg table holds: a string or binary at the one length Snowflake
    takes for it, a time or timestamp to the microsecond. The table names Snowflake as its catalog,
    which Snowflake needs for a table on an external volume;
  - the generated dbt model of such an expose names its `catalogs.yml` catalog (`catalog_name`), and
    `catalogs.yml` no longer names an external volume that nothing creates;
  - an Iceberg expose in a Glue or REST catalog gets no table from the module: the build creates it
    through the catalog-linked database, which forge does not create, and `fluid validate` says so.
    Such an expose that an `accessPolicy` grant covers is refused, since the grant would apply to
    nothing;
  - an embedded-logic dbt build that writes several Snowflake tables with its one model is refused
    when one of them is Iceberg, since that model would build it as a plain table;
  - a dbt build of an Iceberg table on Snowflake's own storage is refused before dbt runs when the
    installed dbt-snowflake is older than 1.13, which sets a base location Snowflake refuses there.

### Upgrade notes

- **A plain table made for a Snowflake Iceberg expose is not replaced in one apply** (see Fixed). For
  an Iceberg table in Snowflake's own catalog, `fluid plan` and `fluid apply` name the table and the
  data-loss gate stops the apply; under `--allow-data-loss` the apply refuses it too, because one
  apply cannot replace a table by an Iceberg table of the same name. Copy its rows if you need them,
  drop it (`DROP TABLE "<DATABASE>"."<SCHEMA>"."<TABLE>"`, as the note prints it), then apply again;
  the build fills the new table. For a Glue or REST catalog, the plain table an earlier release made
  is dropped under `--allow-data-loss`, and the build writes the table through a catalog-linked
  database you create first (`LINKED_CATALOG`).
- A dbt build of an Iceberg table on `SNOWFLAKE_MANAGED` storage needs dbt-snowflake 1.13 or later.
- A Snowflake Iceberg expose in Snowflake's own catalog cannot declare a column `timestamp_tz`,
  `json`, `variant`, `object`, `struct`, `map`, `array`, `geography` or `geometry`: an Iceberg
  table has no such column, and `fluid validate` refuses it and names the type to declare instead:
  `timestamp_ltz` for `timestamp_tz` (it keeps the instant and drops the offset), `string` for `json`,
  `variant`, `object`, `struct`, `map` and `array`, `string` or `binary` for `geography` and `geometry`. A
  plain table (`format: snowflake_table`) keeps every type. A declared string or binary length, or a time
  scale above 6, is written as the Iceberg table holds it, with a warning.
