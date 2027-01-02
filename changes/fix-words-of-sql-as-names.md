### Fixed

- **A DuckDB build takes a column that is named like a word of SQL**, such as `at`, `order` or `end`, as
  the `cursor_field`, in a quality gate, and as the time that tells late rows. An incremental load with
  such a cursor wrote its rows and then failed with a parser error, and in 0.59.0 a second try could
  write them twice. A gate on such a column stopped the run, and late rows were not split off.
