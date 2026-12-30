### Fixed

- **A Meltano build no longer loses rows in a local DuckDB file.** Each run replaced the table
  with its own records, while a tap that was given the position of the last run sent only what
  was new. The tap is given no position now, so it reads the whole source, as
  `incremental_merge` already did.
- **A Meltano run that fails keeps the table.** A `full_refresh` that failed left no table,
  because the old one was dropped first.
- **A Meltano build writes every column of its records into a local DuckDB file.** A table had
  the columns of the first record only, so a key that a later record added was dropped without
  a word, in every mode. Such a key that holds text in one record and a number in another is
  kept as text.
- **A DuckDB quality gate no longer drops a row with a NULL.** A `range` or `regex` gate put
  such a row neither in the table nor in the dead-letter file, with exit 0. A NULL passes both
  gates now, as it does for the other engines. Use a `not_null` gate for a column that must
  have a value.
- **A DuckDB build reads the rows its quality gates reject before it writes anything.** When
  they could not be read, it wrote the table, moved the position on and ended with exit 0, and
  those rows were neither in the table nor in the dead-letter file.
- **A DuckDB `incremental_append` no longer adds the same rows again after a dead-letter file
  that could not take the rejected rows.** The run wrote the table and then failed, so the next
  run appended them once more. More rejected rows than `maxRecordsBeforeAbort`, or a file that
  cannot be written, stop the run before the table is written now, so the table stays as it
  was. A rejected row with a date inside a list or a struct reaches the file.

### Changed

- **A Meltano build in `incremental_append`, `incremental_dedup` or `cdc` reads the whole source
  into a local DuckDB file.** Each run takes as long as a full refresh and warns: rows that the
  source no longer has are not in the table. `fluid validate` says the same as a note. Set
  `full_refresh` when that is what you want, or load into a platform that a Singer target
  writes for real increments. In every mode, a source that sends nothing at all leaves the
  table as it is. Nothing changes with a Singer target.
- **Breaking: such a build fails where a full refresh of its source fails**, such as a column
  that holds a number in one record and text in another.
- **Breaking: a Meltano build into a local DuckDB file fails on a key of a later record that
  cannot be a column**, such as a name with a dash. The key was dropped before. Rename it at
  the source.
- **Breaking: a DuckDB build in `incremental_dedup` or `incremental_merge` is refused**, by
  `fluid validate` and before `fluid apply` reads anything. It wrote the rows of a run over the
  file, so a run with nothing new left it empty. Use `incremental_append` or `full_refresh`.
- **Breaking: a DuckDB build fails when the rows its quality gates reject cannot be read.**
  Nothing of the stream is written and its position does not move. The message names the stream
  and the type of the error, not its text. What is wrong with the query itself, such as a
  `regex` gate on a number column, is still reported in DuckDB's words. An error about a value,
  found while the rows are read, is not, because its text would show the value.
- **Breaking: `fluid apply` stops before dbt builds a model that an earlier version wrote and
  nobody has filled in**, on every warehouse. `fluid validate` fails where the project's files
  show that the build runs such a model, and says it as a note where they do not. dbt replaced
  the table of such a model with rows of NULLs, one row, none, or the rows of another model.
  Write the model's SQL and delete its TODO lines. A project that you generate again holds new
  placeholders only, and they stop too where the table has rows. A model in which you wrote SQL
  or a comment is left alone. For a dbt build that runs as a Databricks job, `fluid apply` stops
  where the files show it and warns otherwise.

### Upgrade notes

- **Before a Meltano build moves from a local DuckDB file to a platform with a Singer target:**
  run it once into the local file with this version, or delete
  `.fluid/runs/<contract id>/<build id>/cursors/_singer.json`. An earlier version kept the tap's
  position there, and the new table would lack every row before it.
- **To get lost rows back you need a source that still holds them.** A Meltano build into a
  local DuckDB file, in any mode, or a DuckDB build that you keep in `full_refresh`: run it
  once.
- A DuckDB build that goes on in `incremental_append`, also one whose quality gate dropped rows:
  delete the landed file and the folder `.fluid/runs/<contract id>/<build id>/cursors/`, then
  run it once. Without a position it reads the whole source. Do not change to `full_refresh`
  and back: a DuckDB full refresh leaves the old position, and the next append then adds rows
  a second time.
- A table that dbt replaced: get it back from what the warehouse keeps, before you run anything.
  The upgrade notes of 0.56.0 say how.
- A row with a NULL in a column with a `range` or `regex` gate is in the table now. Where that
  column is a required partition key of a Glue table, the run stops and names it.
