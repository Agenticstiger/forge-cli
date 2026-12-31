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
- **A DuckDB build with several such streams writes them.** It stopped with "Cannot open
  file". Each file keeps the folders of its stream inside `out/`, such as
  `out/data/people.csv.csv`. Where the files are named after the streams, a stream with `..`
  in it is refused, and so are two streams that would write one file. A stream that is an
  absolute path writes its file where it did before.
- **`fluid test` on AWS looks for a table in the region of its binding.** It looked in
  `us-east-1` unless you passed `--region`, and said that the table does not exist. The
  region is now `--region`, else the one the bindings name, else `AWS_REGION` or
  `AWS_DEFAULT_REGION` as for `fluid apply`, else `us-east-1`.
- **`fluid test` on Snowflake finds a column that the contract writes in lower case.**
  `fluid apply` creates `loan_id` as `LOAN_ID`, as every client does that quotes no name.
  Each quality rule asked for `"loan_id"` and ended with "was not executed: the snowflake
  engine failed". A table whose columns are stored in lower case is read as before.
- **The errors for failed streams and for too many rejected records lead to the reason.**
  They named `fluid logs` and `fluid apply --replay`, which do not exist. A DuckDB build that
  stops at too many rejected records now says how many there are, which folder holds them and
  which command prints them. For failed streams the error names `fluid runs status`, which
  shows the error of each stream.
- **`fluid runs logs <product> --component dlq` without `--run-id`** prints the rejected
  records of the newest run of that product that has any. It printed that there were none.
- **A contract of the FLUID 0.8.0 preview with a `requiredExtensions` entry fails `fluid
  validate`**, as `plan` and `apply` refused it already. `--spec-only` passes it.
- **A contract of that preview no longer runs a script it never names.** A build without
  `properties.model` could run an `ingest.py` found beside the contract, also with `pattern:
  hybrid-reference` or no pattern. Such a build is valid and `fluid validate` notes it, but
  `fluid apply` runs no script for it.
- **An SQL build without SQL no longer ends in a traceback.** `fluid apply --mode
  amend-and-build` says that there is nothing to run. In a contract of the 0.8.0 preview
  `fluid validate` notes it too.
- **For a contract of that preview, `fluid validate` and `fluid test` say the same about a
  `quality[]` rule on AWS or Snowflake:** it is not checked. That is a note, so `--strict`
  passes, and no failure of `fluid test`.
- **`fluid test` and `fluid contract-validation` no longer warn that the column type
  `enum(...)` is not standard.**
- **`fluid test` no longer fails the types of a CSV or TSV file that has a header and no
  rows.** Such a file has no types, so only the column names are compared.
- **`plan`, `apply` and `generate iac` no longer call a contract of the FLUID 0.8.0 preview
  that is not consistent "schema-invalid".** They say that `fluid validate` reports errors in
  it.
- **The refusal of a Debezium or Kafka Connect build that names no `outputs`, beside one
  other build, says that naming the `outputs` of one of the two ends it.**

### Upgrade notes

- **Breaking: a stream with `..` in it is refused** where the files are named after the
  streams. Name the file without it. Or give the file a build of its own that names it in
  `source.connection.uri`, with a plain name for the stream: every stream of a build reads that
  address.
- **Breaking: in a contract of the FLUID 0.8.0 preview, a script that the contract does not
  name is no longer run.** Where `fluid apply` ran an `ingest.py` beside the contract, name it
  in `properties.model`. `--mode amend-and-build` ends with exit 1 for a build that names
  nothing to run and that no other tool runs; `--allow-skipped-builds` passes it.
- **Breaking: on AWS, a `fluid test` that passed can now fail** when the table is in
  `us-east-1` and not in the region your binding names, or in `AWS_REGION` or
  `AWS_DEFAULT_REGION` where the binding names none. A region with a space or a line break
  around it is now refused, as `fluid apply` refuses it. Pass `--region` to say where to
  look.
