### Fixed

- **`from-source --source dataplex` starts.** It asked the Google SDK for two client classes that
  do not exist. Tables now come with their columns, dataset and description, `--schema` and
  `--tables` choose among them, and the lineage and glossary clients are made only by the calls
  that need them. Lineage needs the package `google-cloud-datacatalog-lineage`, and says so.

### Upgrade notes

- `fluid forge data-model from-source` stops when the catalog lists no columns for a table, and
  names the table. It wrote a model without columns before. Name the other tables with
  `--tables`, or add the schema in the catalog.
