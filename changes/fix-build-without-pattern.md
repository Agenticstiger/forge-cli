### Fixed

- **`fluid verify` reads a build without a `pattern` as the schema does.** The default is
  `hybrid-reference`: a pipeline outside forge-cli writes the table, so one that is not there yet is
  reported as information. `fluid verify` failed on it, unless the pattern was written down. A build
  with `engine: sql` and no pattern is still one that forge-cli runs, and its missing table a
  failure.

### Upgrade notes

- `fluid verify` no longer fails for a missing table when the only build that writes it has no
  `pattern` and an engine other than `sql`. If forge-cli runs that build, write its pattern, such
  as `pattern: embedded-logic`, or use `--require-every-port`, which fails for a table that is not
  there.
