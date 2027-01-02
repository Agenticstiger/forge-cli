### Fixed

- **An append no longer changes a value without a word.** An `incremental_append` of the DuckDB engine
  writes a Parquet file anew, and the wider type of a column counts for the earlier rows and for the
  new ones. With one `3.5` in the new rows, whole numbers became `DOUBLE`, which holds not every one
  above 2^53: `9007199254740993` became `9007199254740992`, and the run ended with success. Times and
  one number in the new rows made `JSON` of the earlier times, which then had quotes. From FLUID 0.8
  on such a run stops, and leaves the file and the position as they were. Before 0.8 it goes on with
  a warning (`duckdb.append.changes_values`), or stops where the schema check stopped it so far. Both
  name the column, both types and the number of changed values. Where the values stay the same, such
  as small whole numbers, or an object that only gets a new field, the append lands as before.
