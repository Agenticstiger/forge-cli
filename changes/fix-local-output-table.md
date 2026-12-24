### Fixed

- **A local SQL build of several statements lands its rows, and a retry no longer repeats
  them.** SQL such as `CREATE TEMP TABLE s AS ...; SELECT * FROM s`, or a query with a
  comment after its last `;`, failed with a parser error when its rows were kept as a table
  for an expose. After a transient DuckDB error, every statement ran again: an `INSERT`
  ahead of the `SELECT` was applied twice, and the apply reported success.
- `fluid apply` runs the SQL of a local build once when it keeps the rows as a table, as it
  does without `--mode`. The table, the output or preview file and the row count came from
  separate runs. A query with `random()` or `now()` could give each of them
  other values, and SQL that reads the table it replaces wrote a file with its change applied
  twice.

### Upgrade notes

- A transient DuckDB error while the statements of a local SQL build with several
  statements run now fails the apply; it used to run them all again. DuckDB normally
  reads the rows of a last `SELECT` after that, and that read is still retried. A single
  `PIVOT` counts as several statements on DuckDB 1.5, which splits it. Run `fluid apply` again
  after such a failure.
