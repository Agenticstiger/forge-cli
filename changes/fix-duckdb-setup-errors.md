### Fixed

- **A DuckDB source that cannot be set up fails its own build, with a run record.** A sqlite
  source without a path, a file outside the directories a build may use, and a refused
  `connection.s3` or `connection.azure` block stopped the whole apply: no run record, no
  OpenLineage `FAIL` event, and the builds after it did not run, with or without `--fail-fast`.
  A bucket or a secret that the operator's policy refuses still stops the apply.
- **A sqlite source is attached read-only**, as Postgres and MySQL sources are. A path where no
  database is no longer creates an empty one: the build fails and names the path.
- **A schema check that could not run says so.** When the columns of a source could not be
  read, the check against the declared schema was skipped without a word. It is now one warning,
  `schema_gate_skipped`, with the build, its streams and the type of the error.
