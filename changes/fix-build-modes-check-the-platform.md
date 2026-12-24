### Fixed

- **`fluid apply --mode amend-and-build` and `replace-and-build` refuse an expose they cannot
  land.** An inline-SQL build on the local engine wrote a local file for an expose on a
  platform it does not write to, and exited 0. The expose is refused before its SQL runs,
  with `--dry-run` too, and the error names it, its platform and what to do. An `s3://`
  path, a local file, a BigQuery table and a `pgvector` expose land as before, and so does
  what a dbt project or an acquisition build writes.

### Upgrade notes

- For an inline-SQL build on the local engine, an expose on `kafka`, `confluent`,
  `kubernetes`, `postgres`, `other` or a platform forge-cli does not know is refused now,
  unless its path is written as an `s3://` URI. Bind it as `local` to keep the file, or land
  it with an engine that writes to the platform.
