### Fixed

- **A `binding.location.bucket` written as an address is refused, with the name to write.**
  `s3://lake`, `gs://lake`, `abfss://lake@...`, `arn:aws:s3:::lake`, `lake/raw` and a name with
  a space at an end passed `fluid validate`, and forge put its own scheme in front: a sink
  pointed at `s3://s3://lake/...`. For a Glue table, `fluid generate iac` already stopped.
  `fluid validate` now reports it (`contract_bucket_is_an_address`), and `fluid plan`,
  `fluid apply` and `fluid generate iac` stop (`bucket_is_an_address`). A `{{ env.NAME }}` is
  judged by its value where the variable is set, and `fluid validate` leaves it alone.

### Upgrade notes

- **Some of these spellings worked and have to be corrected**: a bucket with a slash at its end
  (`lake/`) or with a folder (`lake/raw`) for a duckdb build, an Iceberg sink, a Snowflake volume
  and a BigQuery Iceberg table, and a space around the name for an Iceberg sink and a BigQuery
  Iceberg table. The rule holds on every platform, also for an expose that does not read the field.
- Write the name alone and put a folder at the start of `location.path`, as the message says. A
  table without a `path` is in `<database>/<table>/` on AWS: `bucket: lake/raw` becomes
  `bucket: lake` and `path: raw/<database>/<table>/`.
- **A Snowflake volume or a BigQuery Iceberg table that exists would move**, since its address
  has the slash of `lake/` in it (`gs://lake//orders`). To leave it where it is, also write that
  address in `location.warehouse`; the message gives it.
