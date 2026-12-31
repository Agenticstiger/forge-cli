### Changed

- **AWS: for a contract of FLUID 0.8.0, `fluid test` reports a quality rule as "not
  checked".** It runs no quality rule on Athena yet. Such a rule is no pass and it stops no
  run, so check it on local DuckDB, BigQuery or Databricks, or in Athena yourself. For a
  contract of 0.7 such a rule still fails as "not executed".
- **The warning about DuckDB 2.0 says first what to do.** For contracts that you wrote
  yourself, nothing. For contracts of other people, install `duckdb<2`, or set
  `FLUID_DUCKDB_PATH_CHECK=strict`. The check itself is unchanged.
- **The OPDS export reads the quality rules of a contract of FLUID 0.8.0 as that version
  defines them.** A `valid_values` rule without a `threshold` is written as 100 percent. A
  rule that is not checked, such as an `accuracy` rule or a rule with a `window`, is left
  out, and the export says why.

### Fixed

- **A DuckDB build whose stream is a path, such as `./data/people.csv`, can queue a rejected
  record.** It stopped with `FileNotFoundError`. The file in `.fluid/dlq/<run-id>/` is then
  named after the stream with `/` written as `%2F`, and `fluid runs logs` finds it. A stream
  such as `../orders` or `/tmp/orders` no longer writes outside that folder. This repairs a
  known issue of 0.57.0.
- **`fluid test` on AWS looks for a table in the region of its binding.** It looked in
  `us-east-1` unless you passed `--region`, and said that the table does not exist. The
  region is now `--region`, else the one the bindings name, else `AWS_REGION` or
  `AWS_DEFAULT_REGION` as for `fluid apply`, else `us-east-1`.
- **`fluid test` on Snowflake finds a column that the contract writes in lower case.**
  `fluid apply` creates `loan_id` as `LOAN_ID`, as every client does that quotes no name.
  Each quality rule asked for `"loan_id"` and ended with "was not executed: the snowflake
  engine failed". A table whose columns are stored in lower case is read as before.
- **The errors for failed streams and for too many rejected records name a command that
  exists.** They named `fluid logs` and `fluid apply --replay`; it is `fluid runs logs`, and
  the build runs again as it ran before.
- **The refusal of a Debezium or Kafka Connect build that names no `outputs`, beside one
  other build, says that naming the `outputs` of one of the two ends it.**

### Upgrade notes

- **Breaking: on AWS, a `fluid test` that passed can now fail** when the table is in
  `us-east-1` and not in the region your binding names, or in `AWS_REGION` or
  `AWS_DEFAULT_REGION` where the binding names none. A region with a space or a line break
  around it is now refused, as `fluid apply` refuses it. Pass `--region` to say where to
  look.
