### Fixed

- **A local Iceberg table that another engine writes is reported as not checked.** A Spark build on
  `runtime: local` writes its table through a catalog, so there is no `<path>.parquet` to read.
  `fluid test` reports `Table not checked: <expose> is written by the Spark build through its
  catalog; forge reads no schema from it`, says its quality checks and rules are not run, and does
  not count the table as compared. `fluid verify` names the same reason for the skip, so a run with
  `--require-every-port` fails and names the expose. A build of another engine outside the local
  writer gets the same note, worded "outside the local writer". A local Iceberg table the local
  writer publishes is read from its landed Parquet file and checked against its publish state.

### Upgrade notes

- A Spark-written local Iceberg expose is reported as not checked in `fluid test`, and the skip in
  `fluid verify` names the reason; neither reads `<path>.parquet`.
