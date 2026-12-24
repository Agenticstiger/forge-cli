### Changed

- **`fluid policy compile` lists on Google Cloud the access that `fluid apply` deploys.** Its entries
  now come from the module itself. New in `bindings.json` are views, `gcs_bucket` and Iceberg exposes,
  exposes without a format, the readers of restricted columns (`datacatalog.policy_tag`,
  `bigquery.data_policy`), and the path condition of a grant on a shared bucket. A grant that names
  only some tables of a dataset is listed on those tables (`bigquery.table`).
- `fluid apply` deploys a contract whole or not at all. So a contract it refuses on Google Cloud, for
  one grant with `conditions` or to a principal without an identity there for example, has no entry
  for Google Cloud. A warning gives the reason, or its kind when the text could hold the value of a
  variable.
- A warning names each permission that gives no role on Google Cloud, such as `manage` on a table or
  `insert` on a bucket, and a grant without `permissions`: `fluid apply` deploys nothing for them.
- A contract is judged with its `{{ env.X }}` filled in, as `fluid apply` reads it, and its entries
  hold the placeholders, not the values. When an entry cannot be written without a value, there is
  none for Google Cloud, and a warning names the variables.

### Upgrade notes

- For Google Cloud, a principal is listed as the identity it is mapped to, with its kind:
  `user:ana@example.com`, not `ana@example.com`. Roles are the ones deployed: `write` on a table is
  `roles/bigquery.dataEditor`, not `roles/bigquery.dataOwner`, and on a bucket
  `roles/storage.objectCreator`, not `roles/storage.objectAdmin`. A policy check that reads
  `bindings.json` may name the old values.
- An expose with `format: gcs_file` or `gcs_parquet_files` and no `platform` is not listed any more:
  `fluid apply` does not deploy it.
