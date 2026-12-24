### Fixed

- **A BigQuery load that was stopped no longer blocks the next one.** For a table with a `TIMESTAMP`
  column, forge may write a copy of the landed Parquet file, `<name>.bq-load.parquet`, and removes
  it after the load. When a run was stopped before that, every later load of that build failed with a
  permission error on `tmp_<name>.bq-load.parquet`, until somebody deleted the copy. The next load
  now replaces it.
