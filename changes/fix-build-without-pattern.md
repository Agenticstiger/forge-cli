### Fixed

- **`fluid verify` reads a build without a `pattern` as the schema does.** The default is
  `hybrid-reference`: a pipeline outside forge-cli writes the table, so one that is not there yet is
  reported as information. `fluid verify` failed on it, unless the pattern was written down. A build
  with `engine: sql` and no pattern is still one that forge-cli runs, and its missing table a
  failure. This holds for a missing table only. A BigQuery or Glue table that is there and empty, and
  an Iceberg table on Glue whose `qos.freshnessSLO` cannot be shown because no write is recorded,
  are excused only when the build has a reference pattern written down, as before: forge-cli may
  have run the build.

### Upgrade notes

- `fluid verify` no longer fails for a missing table when the only build that writes it has no
  `pattern` and an engine other than `sql`. If forge-cli runs that build, write its pattern, such
  as `pattern: embedded-logic`, or use `--require-every-port`, which fails for a table that is not
  there. `--strict` still fails when no table of the contract could be verified.
- An empty BigQuery or Glue table of such a build still fails `fluid verify --strict`. If a pipeline
  outside forge-cli fills it later, write `pattern: hybrid-reference`.
